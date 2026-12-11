"""Indexer — Filesystem polling and recording registration.

Lists the Recorder workspace for promoted audio files in
``{recordings_dir}/*/data/processed/*.{flac,wav}`` and ``*/data/raw/*.{flac,wav}``,
extracts metadata via ``soundfile``, and registers new recordings in
the ``recordings`` table.

**One row per segment.**  Both streams of a segment carry the same name
(ADR-0011) and the raw stream is always recorded, so a segment is named by
its raw path, ``{workspace}/data/raw/{name}``, whichever file arrives
first.  ``recordings.raw_path`` is unique.  The Recorder promotes the two
files independently, so either may be listed first:

*   A segment is registered once both files are there, or the raw file
    alone where the workspace has no processed files (a raw-only
    microphone).
*   A half that waits longer than ``PAIR_GRACE_S`` for the other is
    registered alone: the raw file without ``processed_path``, or the
    processed file with its own header as the fallback for the native
    values and ``raw_size_bytes = 0``.
*   A file that arrives for a row that lacks it completes that row: the
    processed path, or the raw file's native ``sample_rate_hz``,
    ``channels`` and size.  A row never keeps the processed file's 48 kHz
    because the processed file was seen first.

Never touches ``.buffer/`` directories (only promoted, complete segments).

Cost per cycle: an :class:`IndexerState`, kept by the caller for the life of
the process, remembers per stream directory which files are indexed and the
directory's modification time.  A directory is listed again only when its
modification time changed (a file was promoted or deleted), and the listing
runs in a worker thread with plain names, not ``Path`` objects.  A cycle in
which nothing changed costs one ``stat`` per directory and no query; a cycle
with new files sends one batched existence query for them.  Without that
state, every file on disk is checked again.

Supports both dual-stream microphones (raw + processed) and raw-only
microphones where ``processed_enabled=false`` in the microphone profile.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

import soundfile as sf
import structlog
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.processor.modules.indexer_stats import IndexerStats
from sqlalchemy import bindparam, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

# Filename pattern produced by Recorder pipeline (v0.6+, ADR-0011, ADR-0051):
#   Example:  2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.flac (or legacy .wav)
#   Named while the clock was unsynchronised: ..._00000000_unsynced.flac
_FILENAME_TIME_FORMAT = "%Y-%m-%dT%H-%M-%S"
_AUDIO_SUFFIXES = (".flac", ".wav")
_FILENAME_REGEX = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_"
    r"(?P<duration>\d+)s_(?P<run_id>[a-f0-9]{8})_(?P<seq>\d{8})"
    r"(?P<unsynced>_unsynced)?\.(?:flac|wav)$"
)

#: The two streams of a segment (ADR-0011), each in ``{workspace}/data/{stream}/``.
RAW = "raw"
PROCESSED = "processed"
_STREAMS = (RAW, PROCESSED)

#: A listing taken this soon after the directory's last change is listed
#: again in the next cycle: a file added in the same clock tick as an earlier
#: change leaves the modification time as it was.
_RACY_MTIME_NS = 2_000_000_000

#: A directory is listed again at least this often (seconds), whatever its
#: modification time says.
MAX_LISTING_AGE_S = 60.0

#: How long (seconds) one file of a dual-stream segment waits for the other
#: before its segment is registered with what is there.
PAIR_GRACE_S = 30.0

#: How often (seconds) the files of a workspace whose microphone is not
#: registered are checked again.
UNREGISTERED_RECHECK_S = 60.0


@dataclass
class WavMeta:
    """Metadata extracted from a WAV file."""

    duration_s: float
    sample_rate_hz: int
    channels: int
    size_bytes: int


# Upper bound for the paths sent in one existence query.
_EXISTS_BATCH_SIZE = 1000


@dataclass
class IndexResult:
    """Result of a single indexing run.

    Attributes:
        new: Segments registered.
        completed: Rows that got the file they lacked.
        skipped: Segments already in the database, or of an unregistered microphone.
        waiting: Segments of which one file waits for the other.
        errors: Files that failed, and a database error that ended the cycle.
        error_details: Relative paths of the files that cannot be read.
        database_error: Type of a database error that ended the cycle; its
            files are tried again in the next one.
    """

    new: int = 0
    skipped: int = 0
    errors: int = 0
    error_details: list[str] = field(default_factory=list)
    completed: int = 0
    waiting: int = 0
    database_error: str | None = None


class Candidate(NamedTuple):
    """A promoted file of a workspace's stream."""

    workspace: str
    stream: str
    name: str

    @property
    def rel_path(self) -> str:
        """Path relative to the recordings directory, as the database stores it."""
        return f"{self.workspace}/data/{self.stream}/{self.name}"


class Segment(NamedTuple):
    """A segment with at least one file the database does not hold yet."""

    workspace: str
    name: str
    #: Streams whose file is on disk and not yet in the database.
    new: frozenset[str]
    #: Streams whose file is on disk.
    present: frozenset[str]
    #: The workspace's processed directory holds files: a dual-stream microphone.
    dual_stream: bool
    #: Seconds since the Indexer first saw this segment incomplete.
    waited_s: float = 0.0

    @property
    def raw_path(self) -> str:
        """The segment's identity: its raw file's path (``recordings.raw_path``)."""
        return Candidate(self.workspace, RAW, self.name).rel_path

    @property
    def processed_path(self) -> str:
        """Where its processed file is, or would be."""
        return Candidate(self.workspace, PROCESSED, self.name).rel_path

    def path(self, stream: str) -> str:
        """The relative path of the file of ``stream``."""
        return Candidate(self.workspace, stream, self.name).rel_path

    @property
    def complete(self) -> bool:
        """Both files are there, or the raw file of a raw-only microphone."""
        return RAW in self.present and (PROCESSED in self.present or not self.dual_stream)


@dataclass
class _StreamDirectory:
    """What the Indexer remembers about one ``{workspace}/data/{stream}`` directory."""

    #: Names of files whose recording is in the database.
    known: set[str] = field(default_factory=set)
    #: Names on disk at the last listing that are not known yet.
    pending: set[str] = field(default_factory=set)
    #: Modification time of the directory at the last listing.
    mtime_ns: int | None = None
    #: Wall-clock time of the last listing, in the clock the file system uses.
    listed_wall_ns: int = 0
    #: Monotonic time of the last listing.
    listed_mono: float = float("-inf")

    def is_current(self, mtime_ns: int, now_mono: float) -> bool:
        """Whether the last listing still holds for a directory with ``mtime_ns``."""
        return (
            mtime_ns == self.mtime_ns
            and self.listed_wall_ns - mtime_ns >= _RACY_MTIME_NS
            and now_mono - self.listed_mono < MAX_LISTING_AGE_S
        )


class IndexerState:
    """What the Indexer remembers between cycles, for the life of the process.

    Attributes:
        broken: Relative paths of files that failed metadata extraction.  They
            are skipped for the rest of the process: a corrupt WAV would fail
            and log in every cycle.  After a restart they get one fresh attempt.
        listings: Directory listings taken so far, for tests and diagnosis.
    """

    def __init__(self, pair_grace_s: float = PAIR_GRACE_S) -> None:
        """Start with nothing known: the first cycle checks every file once.

        Args:
            pair_grace_s: How long one file of a dual-stream segment waits
                for the other.
        """
        self._directories: dict[tuple[str, str], _StreamDirectory] = {}
        #: Monotonic time each incomplete segment was first seen.
        self._first_seen: dict[tuple[str, str], float] = {}
        self.pair_grace_s = pair_grace_s
        self.broken: set[str] = set()
        #: Workspaces whose microphone was not registered, with the monotonic
        #: time of that check: their files wait ``UNREGISTERED_RECHECK_S``.
        self.unregistered: dict[str, float] = {}
        self.listings = 0

    def refresh(self, recordings_dir: Path) -> None:
        """List again every stream directory that changed since its last listing.

        Blocking file-system work: the Indexer runs it in a worker thread.
        Files gone from a listed directory are forgotten, so what the state
        holds stays bounded by the disk.  A directory that cannot be read
        keeps its last listing.
        """
        now_mono = time.monotonic()
        try:
            workspaces = [entry.name for entry in os.scandir(recordings_dir) if entry.is_dir()]
        except FileNotFoundError:
            workspaces = []
        present: set[tuple[str, str]] = set()
        for workspace in workspaces:
            for stream in _STREAMS:
                path = recordings_dir / workspace / "data" / stream
                key = (workspace, stream)
                try:
                    mtime_ns = os.stat(path).st_mtime_ns
                except FileNotFoundError, NotADirectoryError:
                    continue
                present.add(key)
                directory = self._directories.setdefault(key, _StreamDirectory())
                if directory.is_current(mtime_ns, now_mono):
                    continue
                listed_wall_ns = time.time_ns()
                try:
                    names = {name for name in os.listdir(path) if name.endswith(_AUDIO_SUFFIXES)}
                except OSError:
                    log.warning("indexer.listing_failed", directory=f"{workspace}/data/{stream}")
                    continue
                self.listings += 1
                directory.known &= names
                directory.pending = names - directory.known
                directory.mtime_ns = mtime_ns
                directory.listed_wall_ns = listed_wall_ns
                directory.listed_mono = now_mono
        for key in self._directories.keys() - present:
            del self._directories[key]

    def segments(self, now: float | None = None) -> list[Segment]:
        """Return the segments with a file to register, oldest name first.

        Broken files are left out, as if they were not there.
        """
        now = time.monotonic() if now is None else now
        found: list[Segment] = []
        first_seen: dict[tuple[str, str], float] = {}
        for workspace in sorted({workspace for workspace, _ in self._directories}):
            checked = self.unregistered.get(workspace)
            if checked is not None and now - checked < UNREGISTERED_RECHECK_S:
                continue
            directories = {
                stream: self._directories.get((workspace, stream)) for stream in _STREAMS
            }
            processed = directories[PROCESSED]
            dual_stream = processed is not None and bool(processed.known or processed.pending)
            names: set[str] = set()
            for directory in directories.values():
                if directory is not None:
                    names |= directory.pending
            for name in names:
                new: set[str] = set()
                present: set[str] = set()
                for stream, directory in directories.items():
                    if directory is None:
                        continue
                    if Candidate(workspace, stream, name).rel_path in self.broken:
                        continue
                    if name in directory.pending:
                        new.add(stream)
                        present.add(stream)
                    elif name in directory.known:
                        present.add(stream)
                if not new:
                    continue
                key = (workspace, name)
                first_seen[key] = self._first_seen.get(key, now)
                found.append(
                    Segment(
                        workspace,
                        name,
                        frozenset(new),
                        frozenset(present),
                        dual_stream,
                        now - first_seen[key],
                    )
                )
        self._first_seen = first_seen
        found.sort(key=lambda segment: (segment.name, segment.workspace))
        return found

    def mark_known(self, segment: Segment, streams: frozenset[str] | None = None) -> None:
        """Record that the database holds ``streams`` (default: all new) of ``segment``."""
        for stream in segment.new if streams is None else streams:
            directory = self._directories.get((segment.workspace, stream))
            if directory is not None:
                directory.known.add(segment.name)
                directory.pending.discard(segment.name)
        self._first_seen.pop((segment.workspace, segment.name), None)

    def is_known(self, rel_path: str) -> bool:
        """Whether the file at ``rel_path`` is known to be indexed."""
        workspace, _, stream, name = rel_path.split("/", 3)
        directory = self._directories.get((workspace, stream))
        return directory is not None and name in directory.known


def parse_timestamp(filename: str) -> datetime:
    """Parse the recording timestamp from the segment filename.

    Expected format: ``2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav`` (v0.6+)

    Args:
        filename: WAV filename (basename, not full path).

    Returns:
        UTC datetime of segment start.

    Raises:
        ValueError: If filename does not match expected pattern.
    """
    match = _FILENAME_REGEX.match(filename)
    if not match:
        raise ValueError(f"Filename does not match expected pattern: {filename}")

    # For strptime, we strip the mandatory 'Z' suffix
    ts_str = match.group("timestamp")[:-1]

    dt = datetime.strptime(ts_str, _FILENAME_TIME_FORMAT).replace(tzinfo=UTC)

    # Issue warning for Pre-NTP jumps (year < 2020) but allow proceeding for downstreams
    if dt.year < 2020:
        log.warning("indexer.pre_ntp_timestamp", filename=filename, year=dt.year)

    return dt


def is_clock_synced(filename: str) -> bool:
    """Return whether the Recorder named this segment with a synchronised clock.

    A segment carrying the ``_unsynced`` filename suffix (ADR-0011) has a
    timestamp that may be off by however long the device ran without a time
    source (Issue 002).

    Raises:
        ValueError: If filename does not match expected pattern.
    """
    match = _FILENAME_REGEX.match(filename)
    if not match:
        raise ValueError(f"Filename does not match expected pattern: {filename}")
    return match.group("unsynced") is None


def extract_metadata(wav_path: Path) -> WavMeta:
    """Extract metadata from a WAV file.

    Args:
        wav_path: Absolute path to the WAV file.

    Returns:
        WavMeta with duration, sample rate, channels and size.
    """
    info = sf.info(str(wav_path))
    return WavMeta(
        duration_s=info.duration,
        sample_rate_hz=info.samplerate,
        channels=info.channels,
        size_bytes=os.path.getsize(wav_path),
    )


class _ExistingRow(NamedTuple):
    """What the Indexer needs to know of a segment's row."""

    processed_path: str | None
    raw_size_bytes: int


async def _existing_rows(session: AsyncSession, raw_paths: list[str]) -> dict[str, _ExistingRow]:
    """Return the rows of the segments ``raw_paths``, by raw path.

    One query per ``_EXISTS_BATCH_SIZE`` paths, served by the unique index
    on ``raw_path``.
    """
    found: dict[str, _ExistingRow] = {}
    for i in range(0, len(raw_paths), _EXISTS_BATCH_SIZE):
        rows = await session.execute(
            text(
                "SELECT raw_path, processed_path, raw_size_bytes FROM recordings "
                "WHERE raw_path IN :paths"
            ).bindparams(bindparam("paths", expanding=True)),
            {"paths": raw_paths[i : i + _EXISTS_BATCH_SIZE]},
        )
        for raw_path, processed_path, raw_size_bytes in rows.all():
            found[raw_path] = _ExistingRow(processed_path, int(raw_size_bytes or 0))
    return found


class _UnreadableFileError(Exception):
    """The header of one file of a segment could not be read."""

    def __init__(self, rel_path: str) -> None:
        super().__init__(rel_path)
        self.rel_path = rel_path


def _read_metadata(
    recordings_dir: Path, segment: Segment, streams: frozenset[str]
) -> dict[str, WavMeta]:
    """Read the headers of ``segment``'s files of ``streams``.

    Blocking file I/O: the Indexer runs it in a worker thread.

    Raises:
        _UnreadableFileError: Naming the file that failed, from the error.
    """
    meta: dict[str, WavMeta] = {}
    for stream in sorted(streams):
        try:
            meta[stream] = extract_metadata(recordings_dir / segment.path(stream))
        except Exception as exc:
            raise _UnreadableFileError(segment.path(stream)) from exc
    return meta


async def _insert(
    session: AsyncSession,
    segment: Segment,
    microphone_id: uuid.UUID,
    meta: dict[str, WavMeta],
) -> bool:
    """Register ``segment`` with the files in ``meta``; ``False`` if its row exists.

    The raw header carries the microphone's native rate and channels; the
    processed header is the fallback while the raw file is missing.
    """
    raw = meta.get(RAW)
    processed = meta.get(PROCESSED)
    native = raw if raw is not None else processed
    if native is None:  # pragma: no cover - a segment has at least one file
        raise ValueError(f"no file of segment {segment.raw_path}")
    statement = (
        sqlite_insert(Recording)
        .values(
            started_at=parse_timestamp(segment.name),
            microphone_id=microphone_id,
            raw_path=segment.raw_path,
            processed_path=segment.processed_path if processed is not None else None,
            duration_s=(processed or native).duration_s,
            sample_rate_hz=native.sample_rate_hz,
            channels=native.channels,
            raw_size_bytes=raw.size_bytes if raw is not None else 0,
            processed_size_bytes=processed.size_bytes if processed is not None else 0,
            clock_synced=is_clock_synced(segment.name),
        )
        .on_conflict_do_nothing(index_elements=["raw_path"])
    )
    result = await session.execute(statement)
    await session.commit()
    return cast("CursorResult[Any]", result).rowcount != 0


async def _complete(
    session: AsyncSession, segment: Segment, row: _ExistingRow, meta: dict[str, WavMeta]
) -> None:
    """Give ``segment``'s row the files of ``meta`` it lacks.

    A row that gains a file owes it to the archive again: ``uploaded_at`` is
    cleared, so a row settled with its raw file alone goes back to the
    Upload Worker, which sends only the stream not yet uploaded (ADR-0040).
    """
    values: dict[str, object] = {}
    raw = meta.get(RAW)
    processed = meta.get(PROCESSED)
    if raw is not None and row.raw_size_bytes == 0:
        values.update(
            sample_rate_hz=raw.sample_rate_hz,
            channels=raw.channels,
            raw_size_bytes=raw.size_bytes,
        )
    if processed is not None and row.processed_path is None:
        values.update(
            processed_path=segment.processed_path,
            processed_size_bytes=processed.size_bytes,
        )
    if not values:  # pragma: no cover - the caller passes only lacking files
        return
    values["uploaded_at"] = None
    await session.execute(
        update(Recording).where(Recording.raw_path == segment.raw_path).values(**values)
    )
    await session.commit()


async def _rollback_quietly(session: AsyncSession) -> None:
    """End a failed transaction; a second failure there changes nothing."""
    try:
        await session.rollback()
    except Exception:
        log.debug("indexer.rollback_failed", exc_info=True)


def _lacking(segment: Segment, row: _ExistingRow) -> frozenset[str]:
    """The new files of ``segment`` that its existing ``row`` does not hold."""
    lacking: set[str] = set()
    if RAW in segment.new and row.raw_size_bytes == 0:
        lacking.add(RAW)
    if PROCESSED in segment.new and row.processed_path is None:
        lacking.add(PROCESSED)
    return frozenset(lacking)


async def index_recordings(
    session: AsyncSession,
    recordings_dir: Path,
    *,
    state: IndexerState | None = None,
    stats: IndexerStats | None = None,
) -> IndexResult:
    """List the workspace and register new segments in the recordings table.

    Idempotent: a segment's row is found by its raw path; a file that row
    already holds is skipped, a file it lacks completes it.

    Uses ``microphones.workspace_name`` to resolve the filesystem directory
    name to the microphone's ``id``.

    Each segment is committed on its own, so a failing file never rolls
    back the segments registered before it in the same cycle.  Directory
    listings and header reads run in worker threads, so a large workspace
    never blocks the event loop.

    Args:
        session: Active DB session
        recordings_dir: Base directory for the workspace
        state: What the caller remembers between cycles (known files,
            directory listings, broken files); updated in place.  ``None``
            checks every file on disk against the database.
        stats: Two-Phase Logging stats object

    Returns:
        IndexResult with counts of new, completed, skipped, waiting and errored segments.
    """
    result = IndexResult()
    state = state if state is not None else IndexerState()
    await asyncio.to_thread(state.refresh, recordings_dir)
    segments = state.segments()
    if not segments:
        return result

    existing = await _existing_rows(session, [segment.raw_path for segment in segments])
    # Release the read transaction: metadata extraction below must not hold the database write
    # lock (ADR-0037).  Nothing was written.
    await session.rollback()
    microphone_ids: dict[str, uuid.UUID | None] = {}

    for segment in segments:
        row = existing.get(segment.raw_path)
        if row is not None:
            streams = _lacking(segment, row)
            if not streams:
                state.mark_known(segment)
                result.skipped += 1
                if stats:
                    stats.record_skipped()
                continue
        elif not segment.complete and segment.waited_s < state.pair_grace_s:
            # One file of the pair is promoted, the other will follow
            result.waiting += 1
            continue
        else:
            streams = segment.present

        microphone_id: uuid.UUID | None = None
        try:
            if row is None:
                # Resolve microphone: look up by workspace_name (cross-service contract)
                workspace_name = segment.workspace
                if workspace_name not in microphone_ids:
                    microphone_row = await session.execute(
                        select(Microphone.id)
                        .where(Microphone.workspace_name == workspace_name)
                        .limit(1)
                    )
                    found = microphone_row.fetchone()
                    microphone_ids[workspace_name] = found[0] if found is not None else None
                    await session.rollback()  # release the lock before file I/O
                microphone_id = microphone_ids[workspace_name]
                if microphone_id is None:
                    result.skipped += 1
                    if stats:
                        stats.record_skipped()
                    # Once per workspace, not per file and cycle (P-15)
                    if workspace_name not in state.unregistered:
                        log.info(
                            "indexer.microphone_not_registered",
                            file=segment.raw_path,
                            workspace_name=workspace_name,
                        )
                    state.unregistered[workspace_name] = time.monotonic()
                    continue
                if state.unregistered.pop(workspace_name, None) is not None:
                    log.info("indexer.microphone_registered", workspace_name=workspace_name)

            meta = await asyncio.to_thread(_read_metadata, recordings_dir, segment, streams)
            if row is None and microphone_id is not None:
                if not segment.complete:
                    log.warning(
                        "indexer.segment_incomplete",
                        raw_path=segment.raw_path,
                        present=sorted(segment.present),
                        waited_s=round(segment.waited_s, 1),
                    )
                if await _insert(session, segment, microphone_id, meta):
                    result.new += 1
                    if stats:
                        stats.record_indexed(
                            rel_path=segment.raw_path,
                            microphone_id=microphone_id,
                            duration_s=next(iter(meta.values())).duration_s,
                        )
                    else:
                        log.info(
                            "indexer.indexed",
                            file=segment.raw_path,
                            microphone_id=str(microphone_id),
                        )
                else:
                    result.skipped += 1
            elif row is not None:
                await _complete(session, segment, row, meta)
                result.completed += 1
                log.info(
                    "indexer.segment_completed", raw_path=segment.raw_path, added=sorted(streams)
                )
            state.mark_known(segment)

        except (SQLAlchemyError, SchemaVersionError) as exc:
            # "database is locked", "database or disk is full", or the session
            # refusing a database that was migrated meanwhile (ADR-0039, a
            # RuntimeError SQLAlchemy does not wrap): the files are fine.  They
            # stay pending and are tried again next cycle (P-05); the rest of
            # this cycle would meet the same error.
            await _rollback_quietly(session)
            result.errors += 1
            result.database_error = type(exc).__name__
            log.warning(
                "indexer.database_error",
                raw_path=segment.raw_path,
                error_type=result.database_error,
                error=str(exc.orig) if isinstance(exc, DBAPIError) else str(exc),
                detail="Indexing stops for this cycle and resumes in the next.",
            )
            break
        except Exception as exc:
            await _rollback_quietly(session)
            if isinstance(exc, _UnreadableFileError) and isinstance(
                exc.__cause__, FileNotFoundError
            ):
                # Gone between listing and reading (the Janitor, a Panic
                # cleanup): the next listing forgets it.
                continue
            # A file that cannot be read is broken alone: its partner may
            # still be registered on its own once the grace period is over.
            if isinstance(exc, _UnreadableFileError):
                broken = [exc.rel_path]
            else:
                broken = [segment.path(stream) for stream in sorted(streams)]
            result.errors += 1
            result.error_details.extend(broken)
            state.broken.update(broken)
            if stats:
                stats.record_error(broken[0])
            else:
                log.exception("indexer.error", file=broken[0])

    return result
