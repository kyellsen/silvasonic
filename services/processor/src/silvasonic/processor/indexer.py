"""Indexer — Filesystem polling and recording registration.

Lists the Recorder workspace for promoted WAV files in
``{recordings_dir}/*/data/processed/*.wav`` and ``*/data/raw/*.wav``,
extracts metadata via ``soundfile``, and registers new recordings in
the ``recordings`` table.

Idempotent: checks for existing entries by ``processed_path`` (dual-stream)
or ``raw_path`` (raw-only) before insert.
Never touches ``.buffer/`` directories (only promoted, complete segments).

``sample_rate_hz`` and ``channels`` are the microphone's native values, read
from the raw file's header; the processed file is the fallback only when the
raw file is missing.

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
from typing import NamedTuple

import soundfile as sf
import structlog
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.processor.modules.indexer_stats import IndexerStats
from sqlalchemy import bindparam, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

# Filename pattern produced by FFmpeg pipeline (v0.6+, ADR-0011):
#   Example:  2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav
#   Named while the clock was unsynchronised: ..._00000000_unsynced.wav
_FILENAME_TIME_FORMAT = "%Y-%m-%dT%H-%M-%S"
_FILENAME_REGEX = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_"
    r"(?P<duration>\d+)s_(?P<run_id>[a-f0-9]{8})_(?P<seq>\d{8})"
    r"(?P<unsynced>_unsynced)?\.wav$"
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
    """Result of a single indexing run."""

    new: int = 0
    skipped: int = 0
    errors: int = 0
    error_details: list[str] = field(default_factory=list)


class Candidate(NamedTuple):
    """A promoted file the Indexer has not seen in the database yet."""

    workspace: str
    stream: str
    name: str

    @property
    def rel_path(self) -> str:
        """Path relative to the recordings directory, as the database stores it."""
        return f"{self.workspace}/data/{self.stream}/{self.name}"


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

    def __init__(self) -> None:
        """Start with nothing known: the first cycle checks every file once."""
        self._directories: dict[tuple[str, str], _StreamDirectory] = {}
        self.broken: set[str] = set()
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
                    names = {name for name in os.listdir(path) if name.endswith(".wav")}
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

    def candidates(self) -> list[Candidate]:
        """Return the files to check against the database, oldest name first.

        The processed file is the primary artifact of a dual-stream segment:
        its raw counterpart is no candidate of its own.  Broken files are left
        out.
        """
        found: list[Candidate] = []
        for (workspace, stream), directory in self._directories.items():
            processed = self._directories.get((workspace, PROCESSED))
            for name in directory.pending:
                if stream == RAW and processed is not None:
                    if name in processed.known:
                        # Indexed through its processed file
                        directory.known.add(name)
                        continue
                    if name in processed.pending:
                        continue
                candidate = Candidate(workspace, stream, name)
                if candidate.rel_path not in self.broken:
                    found.append(candidate)
        for directory in self._directories.values():
            directory.pending -= directory.known
        found.sort(key=lambda c: (c.name, c.workspace, c.stream))
        return found

    def mark_known(self, candidate: Candidate) -> None:
        """Record that ``candidate``'s recording is in the database."""
        for stream in _STREAMS if candidate.stream == PROCESSED else (RAW,):
            directory = self._directories.get((candidate.workspace, stream))
            if directory is not None and (
                stream == candidate.stream or candidate.name in directory.pending
            ):
                directory.known.add(candidate.name)
                directory.pending.discard(candidate.name)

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


async def _already_indexed(session: AsyncSession, rel_paths: list[str]) -> set[str]:
    """Return the paths among ``rel_paths`` that the recordings table already holds.

    A path counts as indexed when it equals a row's ``raw_path`` or
    ``processed_path``.  One query per ``_EXISTS_BATCH_SIZE`` paths, served
    by the indexes on both columns.
    """
    found: set[str] = set()
    for i in range(0, len(rel_paths), _EXISTS_BATCH_SIZE):
        rows = await session.execute(
            text(
                "SELECT raw_path, processed_path FROM recordings "
                "WHERE raw_path IN :paths OR processed_path IN :paths"
            ).bindparams(bindparam("paths", expanding=True)),
            {"paths": rel_paths[i : i + _EXISTS_BATCH_SIZE]},
        )
        for raw_path, processed_path in rows.all():
            found.add(raw_path)
            if processed_path is not None:
                found.add(processed_path)
    return found


def _read_metadata(wav_path: Path, raw_file: Path | None) -> tuple[WavMeta, WavMeta | None]:
    """Read the indexed file's header and, if given and present, the raw file's.

    Blocking file I/O: the Indexer runs it in a worker thread.
    """
    meta = extract_metadata(wav_path)
    if raw_file is None or not raw_file.exists():
        return meta, None
    return meta, extract_metadata(raw_file)


async def index_recordings(
    session: AsyncSession,
    recordings_dir: Path,
    *,
    state: IndexerState | None = None,
    stats: IndexerStats | None = None,
) -> IndexResult:
    """List the workspace and register new WAV files in the recordings table.

    Idempotent: existing entries (by ``processed_path`` or ``raw_path``
    for raw-only microphones) are skipped.

    Uses ``microphones.workspace_name`` to resolve the filesystem directory
    name to the microphone's ``id``.

    Each new recording is committed on its own, so a failing file never
    rolls back the ones indexed before it in the same cycle.  Directory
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
        IndexResult with counts of new, skipped, and errored files.
    """
    result = IndexResult()
    state = state if state is not None else IndexerState()
    await asyncio.to_thread(state.refresh, recordings_dir)
    candidates = state.candidates()
    if not candidates:
        return result

    in_db = await _already_indexed(session, [c.rel_path for c in candidates])
    # Release the read transaction: metadata extraction below must not hold the database write
    # lock (ADR-0037).  Nothing was written.
    await session.rollback()
    microphone_ids: dict[str, uuid.UUID | None] = {}

    for candidate in candidates:
        rel_path = candidate.rel_path

        if rel_path in in_db:
            state.mark_known(candidate)
            result.skipped += 1
            if stats:
                stats.record_skipped()
            continue

        try:
            workspace_name = candidate.workspace

            # Resolve microphone: look up by workspace_name (cross-service contract)
            if workspace_name not in microphone_ids:
                microphone_row = await session.execute(
                    select(Microphone.id)
                    .where(Microphone.workspace_name == workspace_name)
                    .limit(1)
                )
                row = microphone_row.fetchone()
                microphone_ids[workspace_name] = row[0] if row is not None else None
                await session.rollback()  # release the lock before file I/O
            microphone_id = microphone_ids[workspace_name]
            if microphone_id is None:
                result.skipped += 1
                if stats:
                    stats.record_skipped()
                log.info(
                    "indexer.microphone_not_registered",
                    file=rel_path,
                    workspace_name=workspace_name,
                )
                continue

            timestamp = parse_timestamp(candidate.name)
            clock_synced = is_clock_synced(candidate.name)

            # Resolve file paths for both streams
            if candidate.stream == RAW:
                # Raw-only microphone: no processed file
                rel_raw = rel_path
                rel_processed = None
                raw_file = None
            else:
                # Dual-stream microphone: processed is primary, derive raw
                rel_processed = rel_path
                rel_raw = Candidate(workspace_name, RAW, candidate.name).rel_path
                raw_file = recordings_dir / rel_raw
            meta, raw_meta = await asyncio.to_thread(
                _read_metadata, recordings_dir / rel_path, raw_file
            )
            if candidate.stream == RAW:
                raw_size_bytes = meta.size_bytes
                processed_size_bytes = 0
                native = meta
            else:
                processed_size_bytes = meta.size_bytes
                # The raw header carries the microphone's native rate
                native = raw_meta if raw_meta is not None else meta
                raw_size_bytes = raw_meta.size_bytes if raw_meta is not None else 0

            # Insert new recording
            await session.execute(
                insert(Recording).values(
                    started_at=timestamp,
                    microphone_id=microphone_id,
                    raw_path=rel_raw,
                    processed_path=rel_processed,
                    duration_s=meta.duration_s,
                    sample_rate_hz=native.sample_rate_hz,
                    channels=native.channels,
                    raw_size_bytes=raw_size_bytes,
                    processed_size_bytes=processed_size_bytes,
                    clock_synced=clock_synced,
                )
            )
            await session.commit()
            state.mark_known(candidate)
            result.new += 1
            if stats:
                stats.record_indexed(
                    rel_path=rel_path,
                    microphone_id=microphone_id,
                    duration_s=meta.duration_s,
                )
            else:
                log.info(
                    "indexer.indexed",
                    file=rel_path,
                    microphone_id=str(microphone_id),
                    duration_s=meta.duration_s,
                )

        except Exception:
            await session.rollback()
            result.errors += 1
            result.error_details.append(rel_path)
            state.broken.add(rel_path)
            if stats:
                stats.record_error(rel_path)
            else:
                log.exception("indexer.error", file=rel_path)

    return result
