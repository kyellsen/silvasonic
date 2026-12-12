"""Serving media files: audio of recordings, clips of detections, species pictures.

Every file lives in a workspace another service writes, mounted read-only
here (Consumer Principle).  The database names it by a path relative to that
workspace; :func:`resolve` refuses one that would leave it.

The API only opens files for reading and takes no lock: the Recorder writes
its segments elsewhere and promotes them by renaming, and the Indexer records
a segment only after that.  A file is opened before the response starts, so
the Janitor may delete it while it is being sent: the open descriptor keeps
its content until the last byte is out.

Range requests (RFC 9110 §14) are served for a single range, which is what
audio players ask for.  A malformed range, or several, is ignored and the
whole file sent, as the RFC allows; a range beyond the end is a ``416``
problem document.  ``ETag`` and ``If-None-Match`` spare a phone the second
download of a file it has.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import anyio
from anyio import to_thread
from fastapi import Request
from silvasonic.apikit.problems import ApiError
from starlette.responses import Response, StreamingResponse

#: Bytes read from disk per chunk of a response.
CHUNK_BYTES = 64 * 1024

#: A recording never changes once indexed: a client may keep it.
IMMUTABLE = "private, max-age=31536000, immutable"

#: A species picture may be replaced by a better one.
REVALIDATE_DAILY = "private, max-age=86400"

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")

#: An analyzer's name is the directory of its workspace; nothing else is followed.
_ANALYZER_NAME = re.compile(r"^[a-z0-9_]+$")

#: Stored basenames allowed in ``Content-Disposition`` (ASCII, 1-200 chars, no trailing newline).
_SAFE_FILENAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")

#: Audio types the station stores (ADR-0051), by file extension.
AUDIO_TYPES: Mapping[str, str] = {
    ".flac": "audio/flac",
    ".wav": "audio/wav",
}


def audio_media_type(path: Path) -> str:
    """Return the HTTP media type for a recording or clip (``audio/flac`` or ``audio/wav``)."""
    return AUDIO_TYPES.get(path.suffix.lower(), "audio/wav")


def audio_extension(path: Path) -> str:
    """Return the canonical audio extension for ``path`` (``.flac`` or ``.wav``)."""
    suffix = path.suffix.lower()
    return suffix if suffix in AUDIO_TYPES else ".wav"


def stored_basename(relative: str | None) -> str | None:
    """Return the final component of ``relative``, or ``None`` if empty or ending in ``/``."""
    if not relative or relative.endswith("/"):
        return None
    return posixpath.basename(relative)


def clip_download_name(
    recording_raw_path: str | None, start_ms: int, end_ms: int, ext: str
) -> str | None:
    """Build ``<stem>_clip_<start_ms>-<end_ms><ext>`` when the stored recording basename is safe."""
    name = stored_basename(recording_raw_path)
    if not name or not _SAFE_FILENAME.match(name):
        return None
    stem = Path(name).stem
    if not stem:
        return None
    return f"{stem}_clip_{start_ms}-{end_ms}{ext}"


def inline_disposition(filename: str | None, *, fallback: str) -> str:
    """Return ``inline; filename="..."`` using ``filename`` when safe, else ``fallback``."""
    chosen = filename if filename and _SAFE_FILENAME.match(filename) else fallback
    return f'inline; filename="{chosen}"'


#: Picture types the station stores (``wiki_enricher``), by file extension.
IMAGE_TYPES: Mapping[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def media_unavailable(what: str) -> ApiError:
    """The entry exists but its file is gone (410, ``media_unavailable``)."""
    return ApiError(410, "media_unavailable", f"The {what} is no longer stored on the station.")


def resolve(base: Path, relative: str) -> Path | None:
    """The file ``relative`` names inside ``base``, or ``None`` if it leaves ``base``."""
    root = base.resolve()
    candidate = (root / relative).resolve()
    return candidate if candidate.is_relative_to(root) and candidate != root else None


def analyzer_workspace(base: Path, analyzer: str) -> Path | None:
    """The workspace of ``analyzer`` under ``base``, or ``None`` for an odd name."""
    return base / analyzer if _ANALYZER_NAME.match(analyzer) else None


@dataclass(frozen=True)
class OpenFile:
    """A file opened for reading, with its size and version."""

    handle: anyio.AsyncFile[bytes]
    size: int
    etag: str


async def open_file(path: Path) -> OpenFile | None:
    """Open ``path`` for reading; ``None`` if it does not exist (any more)."""
    try:
        handle = await anyio.open_file(path, "rb")
    except FileNotFoundError, IsADirectoryError, NotADirectoryError:
        return None
    raw: IO[bytes] = handle.wrapped
    stat = await to_thread.run_sync(os.fstat, raw.fileno())
    return OpenFile(handle, stat.st_size, f'"{stat.st_size:x}-{stat.st_mtime_ns:x}"')


def requested_range(request: Request, file: OpenFile) -> tuple[int, int] | None:
    """The single byte range ``[start, end)`` asked for, or ``None`` for the whole file.

    Raises:
        ApiError: 416 if the range starts beyond the end of the file.
    """
    header = request.headers.get("range")
    if header is None:
        return None
    if_range = request.headers.get("if-range")
    if if_range is not None and if_range != file.etag:
        return None  # the client's copy is of another version
    match = _RANGE.match(header.strip())
    if match is None:
        return None  # malformed or several ranges: send everything
    first, last = match.groups()
    if not first:
        if not last or int(last) == 0:
            return None
        start, end = max(file.size - int(last), 0), file.size
    else:
        start = int(first)
        end = min(int(last) + 1, file.size) if last else file.size
        if last and int(last) < start:
            return None
    if start >= file.size:
        raise ApiError(
            416,
            "range_not_satisfiable",
            f"The file has {file.size} bytes.",
            headers={"Content-Range": f"bytes */{file.size}"},
        )
    return start, end


async def _chunks(file: OpenFile, start: int, length: int) -> AsyncIterator[bytes]:
    try:
        await file.handle.seek(start)
        remaining = length
        while remaining > 0:
            data = await file.handle.read(min(CHUNK_BYTES, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data
    finally:
        await file.handle.aclose()


async def file_response(
    request: Request,
    path: Path,
    media_type: str,
    *,
    missing: ApiError,
    cache_control: str = IMMUTABLE,
) -> Response:
    """Send the file at ``path``, whole or one range of it.

    Args:
        request: The request, for ``Range``, ``If-Range`` and ``If-None-Match``.
        path: The file, already resolved inside its workspace.
        media_type: Its ``Content-Type``.
        missing: The error to answer if the file is not there, or empty: an
            empty file is no media (a segment a power cut left unwritten).
        cache_control: How long a client may keep it.
    """
    file = await open_file(path)
    if file is None:
        raise missing
    if file.size == 0:
        await file.handle.aclose()
        raise missing
    headers = {
        "Accept-Ranges": "bytes",
        "ETag": file.etag,
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
    }
    try:
        if file.etag in request.headers.get("if-none-match", ""):
            await file.handle.aclose()
            return Response(status_code=304, headers=headers)
        span = requested_range(request, file)
    except BaseException:
        await file.handle.aclose()
        raise

    if span is None:
        start, end, status = 0, file.size, 200
    else:
        (start, end), status = span, 206
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{file.size}"
    headers["Content-Length"] = str(end - start)
    if request.method == "HEAD":
        await file.handle.aclose()
        return Response(status_code=status, headers=headers, media_type=media_type)
    return StreamingResponse(
        _chunks(file, start, end - start),
        status_code=status,
        headers=headers,
        media_type=media_type,
    )
