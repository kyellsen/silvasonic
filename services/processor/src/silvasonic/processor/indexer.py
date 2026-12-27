"""Indexer — Segment journal ingestion, filesystem polling, and recording registration.

Tails each microphone's daily UTC segment journal
(``{recordings_dir}/{workspace}/journal/segments-YYYY-MM-DD.jsonl``, ADR-0042 §2.7,
B-7, Ruling S-1) incrementally by ``(inode, byte_offset)`` and lists the Recorder
workspace for promoted audio files in ``{recordings_dir}/*/data/processed/*.{flac,wav}``
and ``*/data/raw/*.{flac,wav}``.

Under Ruling S-1 every file promoted into ``data/<stream>/`` has already
completed ``fsync`` and directory sync — ``.buffer/`` is never inspected.
The directory stays the truth for file existence (a journal line whose audio
files are absent on disk never produces a ``recordings`` row); the journal is
the truth for metadata (avoiding ``soundfile`` header decoding for journaled
segments while falling back seamlessly to directory + ``soundfile`` probing
for unjournaled legacy ``.wav`` or ``.buffer/``-rescued ``.flac`` files).
Consecutive journal lines carrying different ``run_id`` values emit the exact
cross-run gap computed from ``started_at``, ``frames``, and ``sample_rate_hz``.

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
import json
import os
import re
import stat
import time
import uuid
from array import array
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, cast

import numpy as np
import soundfile as sf
import structlog
from pydantic import ValidationError
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.rollups import (
    RollupKey,
    confidence_band,
    hour_bucket,
    rollup_upsert,
)
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
from silvasonic.processor.modules.indexer_stats import IndexerStats
from sqlalchemy import Integer, and_, bindparam, delete, or_, select, text, type_coerce, update
from sqlalchemy import cast as sql_cast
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

#: Daily UTC segment journal filename pattern (ADR-0042 §2.7, B-7).
JOURNAL_FILENAME_REGEX = re.compile(r"^segments-(\d{4}-\d{2}-\d{2})\.jsonl$")

#: Highest segment-journal major version this Indexer understands (B-2).
JOURNAL_SUPPORTED_MAJOR = 1

#: Maximum byte length accepted for a single journal line (matches Rust journal.rs).
_MAX_JOURNAL_LINE_BYTES = 1024 * 1024

#: Upper bound on cached compact journal metadata records per workspace.
#: Enforced inline during streaming so restart memory stays O(1) regardless
#: of how many days of journal history or on-disk files exist.
_MAX_UNMATERIALIZED_JOURNAL_ENTRIES = 1024

#: Upper bound on remembered per-run clock re-anchors (O(1) RAM).
_MAX_RUN_REANCHORS = 256

#: Maximum segment length assumed when bounding overlap-guard index seeks.
_OVERLAP_LOOKBACK_US = 3600 * 1_000_000
# Tolerance when checking corrected seq < at_sequence against the same run's
# synced suffix (sequence >= at_sequence): rate-tracked segment starts follow
# the microphone's true rate (up to ±1,000 ppm) while duration stays nominal
# (frames / sample_rate), plus bounded phase pull-in (<= 1 ms/s): up to 2 ms
# per second of segment duration, floored at 20 ms (matching R2 for 10 s).
_SAME_RUN_BOUNDARY_TOLERANCE_US = 20_000
_SAME_RUN_BOUNDARY_TOLERANCE_PPM = 2_000


@dataclass(slots=True)
class _RunReanchor:
    """Clock re-anchor offset observed for one Recorder run (segment-journal v1.1.0)."""

    workspace: str
    run_id: str
    at_sequence: int
    offset_s: float
    rejected: bool = False


class _JournalRecord(NamedTuple):
    """Compact metadata extracted from a validated ``SegmentJournalEntry``.

    Holds only the fields the Indexer uses (~240 B vs ~4.8 KB for a Pydantic
    model), keeping restart memory well inside the Processor's 192 MiB cap.
    """

    segment: str
    run_id: str
    sequence: int
    started_at: datetime
    clock_synced: bool
    frames_lost_before: int
    raw_name: str
    raw_rate_hz: int
    raw_channels: int
    raw_frames: int
    raw_size_bytes: int
    processed_name: str | None
    processed_rate_hz: int
    processed_channels: int
    processed_frames: int
    processed_size_bytes: int
    reanchor_at_sequence: int | None = None
    reanchor_offset_s: float | None = None

    @classmethod
    def from_entry(cls, entry: SegmentJournalEntry) -> _JournalRecord:
        """Build a compact record from a validated :class:`SegmentJournalEntry`."""
        raw = entry.files.raw
        proc = entry.files.processed
        reanchor = entry.clock_reanchor
        return cls(
            segment=entry.segment,
            run_id=entry.run_id,
            sequence=entry.sequence,
            started_at=entry.started_at,
            clock_synced=entry.clock_synced,
            frames_lost_before=entry.frames_lost_before,
            raw_name=raw.name,
            raw_rate_hz=raw.sample_rate_hz,
            raw_channels=raw.channels,
            raw_frames=raw.frames,
            raw_size_bytes=raw.size_bytes,
            processed_name=proc.name if proc is not None else None,
            processed_rate_hz=proc.sample_rate_hz if proc is not None else 0,
            processed_channels=proc.channels if proc is not None else 0,
            processed_frames=proc.frames if proc is not None else 0,
            processed_size_bytes=proc.size_bytes if proc is not None else 0,
            reanchor_at_sequence=reanchor.at_sequence if reanchor is not None else None,
            reanchor_offset_s=reanchor.offset_s if reanchor is not None else None,
        )


#: Maximum number of superseded ``run_id`` values tracked per workspace so late
#: rescue backfills for older runs never emit spurious cross-run gaps.
_MAX_PRIOR_RUN_IDS = 64

#: Maximum overlap tolerated between consecutive clock-synced runs before an
#: unseen earlier-timestamped run is parked as a late rescue backfill.
#: Matches the Rust Recorder's ``verify::TIMELINE_TOLERANCE_S`` (2.0 s
#: ``REANCHOR_DRIFT_THRESHOLD_S`` + 0.5 s rounding).
_SYNCED_OVERLAP_TOLERANCE_S = 2.5


@dataclass(slots=True)
class _SavedRun:
    """High-water snapshot of a single Recorder run."""

    run_id: str
    max_sequence: int
    max_end_at: datetime
    latest_segment: str
    clock_synced: bool


@dataclass(slots=True)
class _TentativeRun:
    """Earlier-timestamped unseen run held until we see whether the active run resumes.

    If the active run writes another line in the same refresh batch
    (``E0, B0, A0, A1, B1``), the tentative run was a late rescue backfill and
    is discarded into ``prior_runs`` without emitting a spurious gap.  If a
    third run arrives or the refresh finishes without the active run returning
    (clock regression on power cut: ``A5, B0`` or ``A5, B0, B800, C0``), the
    tentative run is promoted and its cross-run gap is emitted.
    """

    run: _SavedRun
    pending_gap: _PendingCrossRunGap
    awaiting_reanchor: bool = False


@dataclass(slots=True)
class _RunWatermark:
    """High-water mark of the active run plus bounded superseded run IDs.

    Prevents out-of-order middle-hole completion lines (``A0, A2, A1, B0``)
    from pulling a run's end timestamp backwards, distinguishes late rescue
    backfills (where the active run resumes) from genuine clock regressions
    (where the old run never returns), and bounds ``prior_runs`` to O(1) RAM.
    """

    run_id: str
    max_sequence: int
    max_end_at: datetime
    latest_segment: str
    clock_synced: bool
    prior_runs: OrderedDict[str, None] = field(default_factory=OrderedDict)
    synced_backfills: OrderedDict[str, _PendingCrossRunGap] = field(default_factory=OrderedDict)
    tentative: _TentativeRun | None = None
    earlier_promoted_from: _SavedRun | None = None
    #: Uncorrected gap for an unsynced run that followed a synced run; held until
    #: ``clock_reanchor`` supplies the offset (R5) or dropped if the run ends without one.
    awaiting_reanchor_gap: _PendingCrossRunGap | None = None


def _record_prior_run(wm: _RunWatermark, run_id: str) -> None:
    """Record *run_id* in *wm*'s bounded superseded-run set."""
    wm.prior_runs[run_id] = None
    wm.prior_runs.move_to_end(run_id)
    while len(wm.prior_runs) > _MAX_PRIOR_RUN_IDS:
        wm.prior_runs.popitem(last=False)


def _record_synced_backfill(
    wm: _RunWatermark, run_id: str, pending_gap: _PendingCrossRunGap
) -> None:
    """Park an unseen earlier synced run until/unless it overtakes the active watermark."""
    if run_id not in wm.synced_backfills:
        wm.synced_backfills[run_id] = pending_gap
    wm.synced_backfills.move_to_end(run_id)
    while len(wm.synced_backfills) > _MAX_PRIOR_RUN_IDS:
        wm.synced_backfills.popitem(last=False)


def _retire_synced_backfills(wm: _RunWatermark) -> None:
    """Move parked historical backfills of the outgoing run into ``prior_runs``."""
    for old_backfill_id in wm.synced_backfills:
        _record_prior_run(wm, old_backfill_id)
    wm.synced_backfills.clear()


#: Maximum number of queued intra-run frame-loss alerts held between ``refresh``
#: and ``index_recordings`` so even a pathological journal stays memory-bounded.
_MAX_PENDING_FRAMES_LOST = 4096


class _PendingCrossRunGap(NamedTuple):
    """Cross-run gap queued during ``refresh()`` for emission in ``index_recordings()``."""

    gap: CrossRunGap
    curr_raw_path: str
    check_db_replay: bool


class _PendingFramesLost(NamedTuple):
    """Intra-run frame-loss alert queued during ``refresh()`` for DB-replay filtering."""

    workspace: str
    segment: str
    run_id: str
    sequence: int
    frames_lost_before: int
    raw_path: str
    check_db_replay: bool


def _log_cross_run_gap(gap: CrossRunGap) -> None:
    """Emit the structured warning for a genuinely new cross-run gap."""
    log.warning(
        "indexer.cross_run_gap",
        workspace=gap.workspace,
        prev_run_id=gap.prev_run_id,
        run_id=gap.run_id,
        prev_segment=gap.prev_segment,
        segment=gap.segment,
        gap_s=gap.gap_s,
    )


def _log_frames_lost(item: _PendingFramesLost) -> None:
    """Emit the structured warning for a genuinely new intra-run frame-loss alert."""
    log.warning(
        "indexer.segment_frames_lost",
        workspace=item.workspace,
        segment=item.segment,
        run_id=item.run_id,
        sequence=item.sequence,
        frames_lost_before=item.frames_lost_before,
    )


def parse_journal_date(filename: str) -> date | None:
    """Parse ``YYYY-MM-DD`` from ``segments-YYYY-MM-DD.jsonl``, or return ``None``."""
    match = JOURNAL_FILENAME_REGEX.fullmatch(filename)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class CrossRunGap:
    """Gap between consecutive journal entries carrying different ``run_id`` values."""

    workspace: str
    prev_run_id: str
    run_id: str
    prev_segment: str
    segment: str
    gap_s: float


@dataclass
class _JournalCursor:
    """Incremental reader state (inode, byte offset, and last-seen stat) for one daily journal."""

    inode: int
    offset: int
    last_seen_size: int = 0
    last_seen_mtime_ns: int = 0

    def is_unchanged(self, st: os.stat_result) -> bool:
        """Return whether *st* matches the file snapshot already processed."""
        return (
            self.inode == st.st_ino
            and self.last_seen_size == st.st_size
            and self.last_seen_mtime_ns == st.st_mtime_ns
        )


def _parse_journal_line(
    raw_line: bytes, workspace: str, journal_file: str
) -> _JournalRecord | None:
    """Parse and validate one complete newline-terminated segment-journal line.

    Tolerates unknown top-level and nested fields within major version 1 (B-2),
    logs and refuses ``v > 1`` without crashing, and verifies that each listed
    filename stem matches ``entry.segment``.
    """
    try:
        line_str = raw_line.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=f"utf8: {exc}",
        )
        return None
    if not line_str:
        return None
    try:
        data = json.loads(line_str)
    except json.JSONDecodeError as exc:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=f"json: {exc.msg}",
        )
        return None
    if not isinstance(data, dict):
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error="expected JSON object",
        )
        return None

    raw_v = data.get("v", 1)
    if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v < 1:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=f"invalid version {raw_v!r}",
        )
        return None
    if raw_v > JOURNAL_SUPPORTED_MAJOR:
        log.warning(
            "indexer.journal_unsupported_version",
            workspace=workspace,
            journal_file=journal_file,
            version=raw_v,
        )
        return None

    try:
        entry = SegmentJournalEntry.model_validate(data)
    except ValidationError as exc:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=str(exc.errors(include_url=False, include_input=False)),
        )
        return None

    raw_stem = entry.files.raw.name.rsplit(".", 1)[0]
    if raw_stem != entry.segment:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=f"raw name {entry.files.raw.name!r} does not match segment {entry.segment!r}",
        )
        return None
    if entry.files.processed is not None:
        proc_stem = entry.files.processed.name.rsplit(".", 1)[0]
        if proc_stem != entry.segment:
            log.warning(
                "indexer.journal_line_invalid",
                workspace=workspace,
                journal_file=journal_file,
                error=(
                    f"processed name {entry.files.processed.name!r} "
                    f"does not match segment {entry.segment!r}"
                ),
            )
            return None
    try:
        _ = entry.started_at + timedelta(
            seconds=entry.files.raw.frames / entry.files.raw.sample_rate_hz
        )
        if entry.files.processed is not None:
            _ = entry.started_at + timedelta(
                seconds=entry.files.processed.frames / entry.files.processed.sample_rate_hz
            )
    except (OverflowError, ValueError) as exc:
        log.warning(
            "indexer.journal_line_invalid",
            workspace=workspace,
            journal_file=journal_file,
            error=f"duration overflow: {exc}",
        )
        return None
    return _JournalRecord.from_entry(entry)


@dataclass
class WavMeta:
    """Metadata extracted from a WAV file."""

    duration_s: float
    sample_rate_hz: int
    channels: int
    size_bytes: int


#: Upper bound for the paths sent in one existence query.
_EXISTS_BATCH_SIZE = 1000

#: Bitmask for unsigned 64-bit per-process SipHash-1-3 filename fingerprints.
_HASH_MASK = (1 << 64) - 1

#: Chunk size for vectorized ``np.searchsorted`` probes during a directory scan.
_SCAN_CHUNK_SIZE = 4096

#: Flush the small unsorted staging set into the sorted ``uint64`` array at this size.
_RECENT_MERGE_LIMIT = 512

#: Maximum unseen files collected straight into ``pending`` during ``refresh()``.
#: Larger unseen bursts (e.g. cold start with tens or hundreds of thousands of
#: files) defer to chunked DB verification in ``index_recordings()`` so peak RAM
#: stays bounded.
_DIRECT_PENDING_LIMIT = 4000


def _name_hash(name: str) -> int:
    """Return an unsigned 64-bit SipHash-1-3 fingerprint of *name* (per-process)."""
    return hash(name) & _HASH_MASK


def _empty_u64() -> np.ndarray[Any, np.dtype[np.uint64]]:
    return np.empty(0, dtype=np.uint64)


def _next_unseen_chunk(
    listing: Any,
    directory: _StreamDirectory,
    limit: int,
) -> list[str]:
    """Read up to *limit* audio filenames not already in *directory*'s known hashes."""
    chunk: list[str] = []
    has_known = directory.has_known
    check_known = directory.known_count > 0
    for entry in listing:
        name = entry.name
        if not name.endswith(_AUDIO_SUFFIXES):
            continue
        if check_known and has_known(name):
            continue
        chunk.append(name)
        if len(chunk) >= limit:
            break
    return chunk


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
    cross_run_gaps: list[CrossRunGap] = field(default_factory=list)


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
    """Compact fingerprint index of one ``{workspace}/data/{stream}`` directory.

    Replaces the former ``known: set[str]`` (~140+ MiB at 250k dual-stream
    segments) with a sorted ``numpy.uint64`` array of 64-bit SipHash-1-3
    fingerprints (8 bytes/file: ~1.9 MiB for 250k files) plus a small staging
    set for O(1) incremental inserts.  A single ``os.scandir`` pass finds every
    new file and compacts out deleted files in C via chunked ``np.searchsorted``
    with zero DB lookups for deletions and one lookup per genuinely new file.
    """

    #: Sorted unique 64-bit hashes of files known to be in the database.
    known_hashes: np.ndarray[Any, np.dtype[np.uint64]] = field(default_factory=_empty_u64)
    #: Unsorted staging buffer of recently added hashes (merged at _RECENT_MERGE_LIMIT).
    recent_hashes: set[int] = field(default_factory=set)
    #: Names on disk awaiting DB verification or registration (typically 0..few).
    pending: set[str] = field(default_factory=set)
    #: True when unseen files exceeded _DIRECT_PENDING_LIMIT and await chunked
    #: streaming DB verification in ``index_recordings()``.
    needs_overflow_reconcile: bool = False
    #: Whether the directory held at least one audio file on its last scan.
    has_files: bool = False
    #: Modification time of the directory at the last listing.
    mtime_ns: int | None = None
    #: Wall-clock time of the last listing, in the clock the file system uses.
    listed_wall_ns: int = 0
    #: Monotonic time of the last listing.
    listed_mono: float = float("-inf")

    @property
    def known_count(self) -> int:
        """Total number of known files tracked for this stream directory."""
        return len(self.known_hashes) + len(self.recent_hashes)

    def _merge_recent(self) -> None:
        """Fold ``recent_hashes`` into the sorted ``known_hashes`` array in place."""
        if not self.recent_hashes:
            return
        n_old = len(self.known_hashes)
        n_new = len(self.recent_hashes)
        merged = np.empty(n_old + n_new, dtype=np.uint64)
        if n_old:
            merged[:n_old] = self.known_hashes
        merged[n_old:] = np.fromiter(self.recent_hashes, dtype=np.uint64, count=n_new)
        merged.sort(kind="heapsort")
        self.known_hashes = merged
        self.recent_hashes.clear()

    def has_known(self, name: str) -> bool:
        """Return whether *name* is in the known-hash index (O(log N), pure memory)."""
        h = _name_hash(name)
        if h in self.recent_hashes:
            return True
        n = len(self.known_hashes)
        if n == 0:
            return False
        idx = int(np.searchsorted(self.known_hashes, np.uint64(h)))
        return idx < n and int(self.known_hashes[idx]) == h

    def add_known(self, name: str) -> None:
        """Record *name* in the known-hash index in O(1) amortized time."""
        h = _name_hash(name)
        if self.has_known(name):
            return
        self.recent_hashes.add(h)
        if len(self.recent_hashes) >= _RECENT_MERGE_LIMIT:
            self._merge_recent()

    def add_known_bulk(self, hashes_buf: array[int]) -> None:
        """Sort and adopt a bulk ``array('Q')`` of hashes with zero extra copy on cold start."""
        if not hashes_buf:
            return
        view = np.frombuffer(hashes_buf, dtype=np.uint64)
        if len(self.known_hashes) == 0 and not self.recent_hashes:
            view.sort(kind="heapsort")
            self.known_hashes = view
            return
        n_old = len(self.known_hashes)
        n_recent = len(self.recent_hashes)
        n_add = len(view)
        merged = np.empty(n_old + n_recent + n_add, dtype=np.uint64)
        if n_old:
            merged[:n_old] = self.known_hashes
        if n_recent:
            merged[n_old : n_old + n_recent] = np.fromiter(
                self.recent_hashes, dtype=np.uint64, count=n_recent
            )
        merged[n_old + n_recent :] = view
        merged.sort(kind="heapsort")
        self.known_hashes = merged
        self.recent_hashes.clear()

    def scan_and_diff(self, path: Path) -> None:
        """Single-pass ``os.scandir`` that finds unseen files and drops deleted hashes."""
        known = self.known_hashes
        n_known = len(known)
        recent = self.recent_hashes
        new_pending: set[str] = set()
        overflow = False
        has_any = False

        if n_known == 0 and not recent:
            with os.scandir(path) as listing:
                for entry in listing:
                    name = entry.name
                    if not name.endswith(_AUDIO_SUFFIXES):
                        continue
                    has_any = True
                    new_pending.add(name)
                    if len(new_pending) > _DIRECT_PENDING_LIMIT:
                        new_pending.clear()
                        overflow = True
                        break
            self.pending = new_pending
            self.needs_overflow_reconcile = overflow
            self.has_files = has_any
            return

        if n_known == 0:
            recent_seen: set[int] = set()
            with os.scandir(path) as listing:
                for entry in listing:
                    name = entry.name
                    if not name.endswith(_AUDIO_SUFFIXES):
                        continue
                    has_any = True
                    h = _name_hash(name)
                    if h in recent:
                        recent_seen.add(h)
                    elif not overflow:
                        new_pending.add(name)
                        if len(new_pending) > _DIRECT_PENDING_LIMIT:
                            new_pending.clear()
                            overflow = True
            self.recent_hashes &= recent_seen
            self.pending = new_pending
            self.needs_overflow_reconcile = overflow
            self.has_files = has_any
            return

        seen = np.zeros(n_known, dtype=np.bool_)
        recent_seen = set()
        chunk_hashes = np.empty(_SCAN_CHUNK_SIZE, dtype=np.uint64)
        chunk_names: list[str] = []
        k = 0

        def _flush(count: int) -> None:
            nonlocal overflow
            sub = chunk_hashes[:count]
            idx = np.searchsorted(known, sub)
            valid = idx < n_known
            hits = np.zeros(count, dtype=np.bool_)
            hits[valid] = known[idx[valid]] == sub[valid]
            seen[idx[hits]] = True
            if not hits.all():
                for pos in np.flatnonzero(~hits):
                    p = int(pos)
                    h = int(sub[p])
                    if recent and h in recent:
                        recent_seen.add(h)
                    elif not overflow:
                        new_pending.add(chunk_names[p])
                        if len(new_pending) > _DIRECT_PENDING_LIMIT:
                            new_pending.clear()
                            overflow = True
            chunk_names.clear()

        with os.scandir(path) as listing:
            for entry in listing:
                name = entry.name
                if not name.endswith(_AUDIO_SUFFIXES):
                    continue
                has_any = True
                chunk_names.append(name)
                chunk_hashes[k] = _name_hash(name)
                k += 1
                if k == _SCAN_CHUNK_SIZE:
                    _flush(k)
                    k = 0
        if k > 0:
            _flush(k)

        if recent:
            self.recent_hashes &= recent_seen
        if not seen.all():
            self.known_hashes = known[seen]
        self.pending = new_pending
        self.needs_overflow_reconcile = overflow
        self.has_files = has_any

    def has_any_files(self) -> bool:
        """Whether this stream directory currently holds any audio files."""
        return self.has_files or self.known_count > 0 or bool(self.pending)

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

    def __init__(
        self,
        pair_grace_s: float = PAIR_GRACE_S,
        *,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        """Start with nothing known: the first cycle checks every file once.

        Args:
            pair_grace_s: How long one file of a dual-stream segment waits
                for the other.
            on_progress: Optional callback invoked during long indexing cycles
                (for example ``health.touch`` to keep the systemd watchdog fresh).
        """
        self._directories: dict[tuple[str, str], _StreamDirectory] = {}
        #: Monotonic time each incomplete segment was first seen.
        self._first_seen: dict[tuple[str, str], float] = {}
        self.pair_grace_s = pair_grace_s
        self.on_progress = on_progress
        self.broken: set[str] = set()
        #: Workspaces whose microphone was not registered, with the monotonic
        #: time of that check: their files wait ``UNREGISTERED_RECHECK_S``.
        self.unregistered: dict[str, float] = {}
        self.listings = 0
        #: Per ``(workspace, journal_filename)`` incremental read cursor.
        self._journal_cursors: dict[tuple[str, str], _JournalCursor] = {}
        #: Per workspace bounded cache of compact journal metadata keyed by ``raw_name``.
        self._journal_entries: dict[str, OrderedDict[str, _JournalRecord]] = {}
        #: Per-workspace active-run high-water mark for cross-run gap calculation.
        self._run_watermarks: dict[str, _RunWatermark] = {}
        #: Cross-run gaps observed during the most recent refresh(es), awaiting emission.
        self._pending_cross_run_gaps: list[_PendingCrossRunGap] = []
        #: Intra-run frame-loss alerts observed during refresh(es), awaiting replay check.
        self._pending_frames_lost: list[_PendingFramesLost] = []
        #: True while streaming a workspace's pre-existing journals on its first scan.
        self._reading_initial_journal: bool = False
        #: Workspaces whose initial cold-start journal scan has completed.
        self._journal_scanned_workspaces: set[str] = set()
        #: Bounded cache of per-run clock re-anchors seen in journals.
        self._run_reanchors: OrderedDict[tuple[str, str], _RunReanchor] = OrderedDict()
        #: Re-anchors awaiting DB correction pass in ``index_recordings``.
        self._pending_reanchors: OrderedDict[tuple[str, str], _RunReanchor] = OrderedDict()

    def _is_entry_cacheable(self, workspace: str, raw_name: str) -> bool:
        """Return whether *raw_name* should enter the bounded in-memory journal cache.

        Runs in O(log N) without allocating set unions across the workspace's files.
        """
        raw_dir = self._directories.get((workspace, RAW))
        proc_dir = self._directories.get((workspace, PROCESSED))
        if (raw_dir is not None and raw_name in raw_dir.pending) or (
            proc_dir is not None and raw_name in proc_dir.pending
        ):
            return True
        if (raw_dir is not None and raw_dir.pending) or (proc_dir is not None and proc_dir.pending):
            return False
        if (raw_dir is not None and raw_dir.needs_overflow_reconcile) or (
            proc_dir is not None and proc_dir.needs_overflow_reconcile
        ):
            return True
        in_known = (raw_dir is not None and raw_dir.has_known(raw_name)) or (
            proc_dir is not None and proc_dir.has_known(raw_name)
        )
        return not in_known

    def _promote_tentative(self, wm: _RunWatermark, *, remember_prev: bool) -> None:
        """Commit a held earlier-timestamped candidate run as the new active run."""
        tentative = wm.tentative
        if tentative is None:
            return
        wm.tentative = None
        if tentative.awaiting_reanchor:
            # Hold uncorrected gap across cycles until clock_reanchor arrives (R5);
            # drop it (report none) if superseded by another run without re-anchoring.
            wm.awaiting_reanchor_gap = tentative.pending_gap if remember_prev else None
        else:
            self._pending_cross_run_gaps.append(tentative.pending_gap)
            wm.awaiting_reanchor_gap = None
        if remember_prev:
            wm.earlier_promoted_from = _SavedRun(
                run_id=wm.run_id,
                max_sequence=wm.max_sequence,
                max_end_at=wm.max_end_at,
                latest_segment=wm.latest_segment,
                clock_synced=wm.clock_synced,
            )
        else:
            wm.earlier_promoted_from = None
        _retire_synced_backfills(wm)
        _record_prior_run(wm, wm.run_id)
        wm.run_id = tentative.run.run_id
        wm.max_sequence = tentative.run.max_sequence
        wm.max_end_at = tentative.run.max_end_at
        wm.latest_segment = tentative.run.latest_segment
        wm.clock_synced = tentative.run.clock_synced

    def _flush_tentative_runs(self) -> None:
        """Promote any tentative earlier-timestamped runs whose prior run did not resume."""
        for wm in self._run_watermarks.values():
            if wm.tentative is not None:
                self._promote_tentative(wm, remember_prev=True)

    def _record_journal_entry(
        self, workspace: str, entry: SegmentJournalEntry | _JournalRecord
    ) -> None:
        """Process a parsed journal entry: update cross-run gap state and bounded cache."""
        record = entry if isinstance(entry, _JournalRecord) else _JournalRecord.from_entry(entry)
        try:
            entry_end = record.started_at + timedelta(
                seconds=record.raw_frames / record.raw_rate_hz
            )
        except (OverflowError, ValueError) as exc:
            log.warning(
                "indexer.journal_line_invalid",
                workspace=workspace,
                segment=record.segment,
                error=f"duration overflow: {exc}",
            )
            return
        wm = self._run_watermarks.get(workspace)
        if wm is None:
            self._run_watermarks[workspace] = _RunWatermark(
                run_id=record.run_id,
                max_sequence=record.sequence,
                max_end_at=entry_end,
                latest_segment=record.segment,
                clock_synced=record.clock_synced,
            )
        elif record.run_id == wm.run_id:
            if wm.tentative is not None:
                # The active run wrote again after an earlier-timestamped unseen run:
                # that proves the tentative run was a late rescue backfill, not a restart.
                _record_prior_run(wm, wm.tentative.run.run_id)
                log.debug(
                    "indexer.journal_late_backfill",
                    workspace=workspace,
                    active_run_id=wm.run_id,
                    backfill_run_id=wm.tentative.run.run_id,
                    segment=wm.tentative.run.latest_segment,
                )
                wm.tentative = None
            if (
                record.clock_synced
                and record.reanchor_offset_s is None
                and wm.awaiting_reanchor_gap is not None
                and wm.awaiting_reanchor_gap.gap.run_id == record.run_id
            ):
                # The run reached clock_synced=True without a clock_reanchor offset
                # (drift below threshold or v1.0 journal): emit the held gap once.
                self._pending_cross_run_gaps.append(wm.awaiting_reanchor_gap)
                wm.awaiting_reanchor_gap = None
            if (record.sequence, entry_end) > (wm.max_sequence, wm.max_end_at):
                wm.max_sequence = record.sequence
                wm.max_end_at = entry_end
                wm.latest_segment = record.segment
                wm.clock_synced = record.clock_synced
        elif wm.tentative is not None and record.run_id == wm.tentative.run.run_id:
            if record.clock_synced and record.reanchor_offset_s is None:
                wm.tentative.awaiting_reanchor = False
            if (record.sequence, entry_end) > (
                wm.tentative.run.max_sequence,
                wm.tentative.run.max_end_at,
            ):
                wm.tentative.run.max_sequence = record.sequence
                wm.tentative.run.max_end_at = entry_end
                wm.tentative.run.latest_segment = record.segment
                wm.tentative.run.clock_synced = record.clock_synced
        elif (
            wm.earlier_promoted_from is not None
            and record.run_id == wm.earlier_promoted_from.run_id
            and record.sequence > wm.earlier_promoted_from.max_sequence
        ):
            # Cross-cycle recovery: the run superseded by an earlier-timestamped backfill
            # at the end of a previous cycle resumed with a higher sequence.
            _record_prior_run(wm, wm.run_id)
            wm.prior_runs.pop(record.run_id, None)
            prev_saved = wm.earlier_promoted_from
            wm.earlier_promoted_from = None
            wm.awaiting_reanchor_gap = None
            wm.run_id = prev_saved.run_id
            wm.max_sequence = record.sequence
            wm.max_end_at = entry_end
            wm.latest_segment = record.segment
            wm.clock_synced = record.clock_synced
            log.debug(
                "indexer.journal_late_backfill",
                workspace=workspace,
                active_run_id=wm.run_id,
                backfill_run_id=next(reversed(wm.prior_runs)),
                segment=record.segment,
            )
        elif record.run_id in wm.prior_runs:
            # Late rescue backfill for an already-superseded run: keep the active
            # run's high-water mark intact and emit no spurious cross-run gap.
            log.debug(
                "indexer.journal_late_backfill",
                workspace=workspace,
                active_run_id=wm.run_id,
                backfill_run_id=record.run_id,
                segment=record.segment,
            )
        elif record.run_id in wm.synced_backfills:
            backfill_cutoff = wm.max_end_at - timedelta(seconds=_SYNCED_OVERLAP_TOLERANCE_S)
            if record.started_at < backfill_cutoff and entry_end <= wm.max_end_at:
                wm.synced_backfills.move_to_end(record.run_id)
                log.debug(
                    "indexer.journal_late_backfill",
                    workspace=workspace,
                    active_run_id=wm.run_id,
                    backfill_run_id=record.run_id,
                    segment=record.segment,
                )
            else:
                # A synced run initially parked below the active watermark has overtaken
                # it (e.g. a restart after an NTP backward step > 2.5 s): promote it now.
                saved_gap = wm.synced_backfills.pop(record.run_id)
                if wm.tentative is not None:
                    self._promote_tentative(wm, remember_prev=False)
                if saved_gap.gap.prev_run_id == wm.run_id:
                    promoted_gap = saved_gap
                else:
                    gap_s = (record.started_at - wm.max_end_at).total_seconds()
                    promoted_gap = _PendingCrossRunGap(
                        gap=CrossRunGap(
                            workspace=workspace,
                            prev_run_id=wm.run_id,
                            run_id=record.run_id,
                            prev_segment=wm.latest_segment,
                            segment=record.segment,
                            gap_s=gap_s,
                        ),
                        curr_raw_path=Candidate(workspace, RAW, record.raw_name).rel_path,
                        check_db_replay=self._reading_initial_journal,
                    )
                self._pending_cross_run_gaps.append(promoted_gap)
                _retire_synced_backfills(wm)
                _record_prior_run(wm, wm.run_id)
                wm.earlier_promoted_from = None
                wm.awaiting_reanchor_gap = None
                wm.run_id = record.run_id
                wm.max_sequence = record.sequence
                wm.max_end_at = entry_end
                wm.latest_segment = record.segment
                wm.clock_synced = record.clock_synced
        elif (
            wm.tentative is None
            and wm.clock_synced
            and record.clock_synced
            and record.started_at < wm.max_end_at - timedelta(seconds=_SYNCED_OVERLAP_TOLERANCE_S)
            and entry_end <= wm.max_end_at
        ):
            # Both runs have NTP-synced clocks and this unseen run sits strictly inside
            # the historical window before the active run's end (beyond the Recorder's
            # 2.5 s timeline drift tolerance): park as a late rescue backfill without
            # emitting a negative gap, while keeping it promotable if a later segment
            # overtakes wm.max_end_at.
            gap_s = (record.started_at - wm.max_end_at).total_seconds()
            _record_synced_backfill(
                wm,
                record.run_id,
                _PendingCrossRunGap(
                    gap=CrossRunGap(
                        workspace=workspace,
                        prev_run_id=wm.run_id,
                        run_id=record.run_id,
                        prev_segment=wm.latest_segment,
                        segment=record.segment,
                        gap_s=gap_s,
                    ),
                    curr_raw_path=Candidate(workspace, RAW, record.raw_name).rel_path,
                    check_db_replay=self._reading_initial_journal,
                ),
            )
            log.debug(
                "indexer.journal_late_backfill",
                workspace=workspace,
                active_run_id=wm.run_id,
                backfill_run_id=record.run_id,
                segment=record.segment,
            )
        else:
            if wm.tentative is not None:
                # A third unseen run arrived without the old active run returning:
                # commit the tentative run first (e.g. A5 -> B0 -> B800 -> C0).
                self._promote_tentative(wm, remember_prev=False)
            gap_s = (record.started_at - wm.max_end_at).total_seconds()
            gap = CrossRunGap(
                workspace=workspace,
                prev_run_id=wm.run_id,
                run_id=record.run_id,
                prev_segment=wm.latest_segment,
                segment=record.segment,
                gap_s=gap_s,
            )
            pending_gap = _PendingCrossRunGap(
                gap=gap,
                curr_raw_path=Candidate(workspace, RAW, record.raw_name).rel_path,
                check_db_replay=self._reading_initial_journal,
            )
            synced_quick_restart = (
                wm.clock_synced
                and record.clock_synced
                and (
                    record.started_at
                    >= wm.max_end_at - timedelta(seconds=_SYNCED_OVERLAP_TOLERANCE_S)
                    or entry_end > wm.max_end_at
                )
            )
            awaiting_reanchor = wm.clock_synced and not record.clock_synced
            if record.started_at < wm.max_end_at and not synced_quick_restart:
                # Could be a clock regression (power cut without RTC) OR a late backfill
                # of an unseen earlier run: hold tentatively until the active run either
                # resumes (backfill) or does not return (genuine clock regression).
                wm.tentative = _TentativeRun(
                    run=_SavedRun(
                        run_id=record.run_id,
                        max_sequence=record.sequence,
                        max_end_at=entry_end,
                        latest_segment=record.segment,
                        clock_synced=record.clock_synced,
                    ),
                    pending_gap=pending_gap,
                    awaiting_reanchor=awaiting_reanchor,
                )
            else:
                if awaiting_reanchor:
                    wm.awaiting_reanchor_gap = pending_gap
                else:
                    self._pending_cross_run_gaps.append(pending_gap)
                    wm.awaiting_reanchor_gap = None
                _retire_synced_backfills(wm)
                _record_prior_run(wm, wm.run_id)
                wm.earlier_promoted_from = None
                wm.run_id = record.run_id
                wm.max_sequence = record.sequence
                wm.max_end_at = entry_end
                wm.latest_segment = record.segment
                wm.clock_synced = record.clock_synced

        if record.reanchor_at_sequence is not None and record.reanchor_offset_s is not None:
            rkey = (workspace, record.run_id)
            existing_reanchor = self._run_reanchors.get(rkey)
            if existing_reanchor is None:
                reanchor = _RunReanchor(
                    workspace=workspace,
                    run_id=record.run_id,
                    at_sequence=record.reanchor_at_sequence,
                    offset_s=record.reanchor_offset_s,
                )
                self._run_reanchors[rkey] = reanchor
                while len(self._run_reanchors) > _MAX_RUN_REANCHORS:
                    self._run_reanchors.popitem(last=False)
                self._pending_reanchors[rkey] = reanchor
            else:
                self._run_reanchors.move_to_end(rkey)
                if not existing_reanchor.rejected:
                    self._pending_reanchors[rkey] = existing_reanchor

            # Adjust any pending unsynced cross-run gap for this run (either parked in
            # the same refresh batch or held across cycles in awaiting_reanchor_gap, R5).
            wm_now = self._run_watermarks.get(workspace)
            reanchor_raw_path = Candidate(workspace, RAW, record.raw_name).rel_path
            if (
                wm_now is not None
                and wm_now.tentative is not None
                and wm_now.tentative.run.run_id == record.run_id
            ):
                pg = wm_now.tentative.pending_gap
                wm_now.tentative.pending_gap = _PendingCrossRunGap(
                    gap=CrossRunGap(
                        workspace=pg.gap.workspace,
                        prev_run_id=pg.gap.prev_run_id,
                        run_id=pg.gap.run_id,
                        prev_segment=pg.gap.prev_segment,
                        segment=pg.gap.segment,
                        gap_s=pg.gap.gap_s + record.reanchor_offset_s,
                    ),
                    curr_raw_path=reanchor_raw_path,
                    check_db_replay=self._reading_initial_journal,
                )
                wm_now.tentative.awaiting_reanchor = False
            elif (
                wm_now is not None
                and wm_now.run_id == record.run_id
                and wm_now.awaiting_reanchor_gap is not None
                and wm_now.awaiting_reanchor_gap.gap.run_id == record.run_id
            ):
                pg = wm_now.awaiting_reanchor_gap
                wm_now.awaiting_reanchor_gap = None
                self._pending_cross_run_gaps.append(
                    _PendingCrossRunGap(
                        gap=CrossRunGap(
                            workspace=pg.gap.workspace,
                            prev_run_id=pg.gap.prev_run_id,
                            run_id=pg.gap.run_id,
                            prev_segment=pg.gap.prev_segment,
                            segment=pg.gap.segment,
                            gap_s=pg.gap.gap_s + record.reanchor_offset_s,
                        ),
                        curr_raw_path=reanchor_raw_path,
                        check_db_replay=self._reading_initial_journal,
                    )
                )

        if record.frames_lost_before > 0:
            if len(self._pending_frames_lost) >= _MAX_PENDING_FRAMES_LOST:
                del self._pending_frames_lost[0]
            self._pending_frames_lost.append(
                _PendingFramesLost(
                    workspace=workspace,
                    segment=record.segment,
                    run_id=record.run_id,
                    sequence=record.sequence,
                    frames_lost_before=record.frames_lost_before,
                    raw_path=Candidate(workspace, RAW, record.raw_name).rel_path,
                    check_db_replay=self._reading_initial_journal,
                )
            )

        key = record.raw_name
        if not self._is_entry_cacheable(workspace, key):
            return

        bucket = self._journal_entries.setdefault(workspace, OrderedDict())
        bucket[key] = record
        bucket.move_to_end(key)
        while len(bucket) > _MAX_UNMATERIALIZED_JOURNAL_ENTRIES:
            bucket.popitem(last=False)

    def _workspaces_with_journal_updates(
        self, recordings_dir: Path, workspaces: list[str]
    ) -> set[str]:
        """Stat-only check for workspaces whose daily journals have unread bytes."""
        updated: set[str] = set()
        for workspace in workspaces:
            jdir = recordings_dir / workspace / "journal"
            try:
                with os.scandir(jdir) as listing:
                    for dirent in listing:
                        if parse_journal_date(dirent.name) is None:
                            continue
                        try:
                            st = os.stat(dirent.path)
                        except OSError:
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        cursor = self._journal_cursors.get((workspace, dirent.name))
                        if cursor is None or not cursor.is_unchanged(st):
                            updated.add(workspace)
                            break
            except OSError:
                continue
        return updated

    def _refresh_journals(self, recordings_dir: Path, workspaces: list[str]) -> None:
        """Tail daily segment journals incrementally with strictly bounded RAM."""
        present_journals: set[tuple[str, str]] = set()

        for workspace in sorted(workspaces):
            is_initial_workspace_scan = workspace not in self._journal_scanned_workspaces
            jdir = recordings_dir / workspace / "journal"
            try:
                with os.scandir(jdir) as listing:
                    daily_files: list[tuple[date, str, Path]] = []
                    for entry in listing:
                        parsed_date = parse_journal_date(entry.name)
                        if parsed_date is not None:
                            daily_files.append((parsed_date, entry.name, Path(entry.path)))
            except FileNotFoundError, NotADirectoryError:
                self._journal_scanned_workspaces.add(workspace)
                continue
            except OSError as exc:
                log.warning(
                    "indexer.journal_dir_unreadable",
                    workspace=workspace,
                    error=repr(exc),
                )
                continue

            daily_files.sort(key=lambda item: (item[0], item[1]))
            workspace_read_failed = False
            for _file_date, fname, jpath in daily_files:
                try:
                    st = os.stat(jpath)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue

                cursor_key = (workspace, fname)
                present_journals.add(cursor_key)
                cursor = self._journal_cursors.get(cursor_key)
                if cursor is not None and cursor.is_unchanged(st):
                    continue
                is_initial_file_read = is_initial_workspace_scan and cursor is None
                if cursor is None or cursor.inode != st.st_ino or st.st_size < cursor.offset:
                    offset = 0
                else:
                    offset = cursor.offset

                if st.st_size == offset:
                    self._journal_cursors[cursor_key] = _JournalCursor(
                        st.st_ino, offset, st.st_size, st.st_mtime_ns
                    )
                    continue

                self._reading_initial_journal = is_initial_file_read
                try:
                    lines_read = 0
                    with jpath.open("rb") as fh:
                        st = os.fstat(fh.fileno())
                        if (
                            cursor is None
                            or cursor.inode != st.st_ino
                            or st.st_size < cursor.offset
                        ):
                            offset = 0
                        fh.seek(offset)
                        while True:
                            raw_line = fh.readline(_MAX_JOURNAL_LINE_BYTES + 1)
                            if not raw_line:
                                break
                            if not raw_line.endswith(b"\n"):
                                if len(raw_line) <= _MAX_JOURNAL_LINE_BYTES:
                                    # Unterminated trailing line at EOF: retry next cycle
                                    break
                                # Oversized line: drain to newline (or stop if unterminated EOF)
                                consumed = len(raw_line)
                                terminated = False
                                while True:
                                    chunk = fh.readline(65536)
                                    if not chunk:
                                        break
                                    consumed += len(chunk)
                                    if chunk.endswith(b"\n"):
                                        terminated = True
                                        break
                                if not terminated:
                                    break
                                offset += consumed
                                log.warning(
                                    "indexer.journal_line_invalid",
                                    workspace=workspace,
                                    journal_file=fname,
                                    error="line exceeds maximum length",
                                )
                                continue

                            offset += len(raw_line)
                            lines_read += 1
                            if self.on_progress is not None and lines_read % 2048 == 0:
                                self.on_progress()
                            parsed = _parse_journal_line(raw_line, workspace, fname)
                            if parsed is not None:
                                self._record_journal_entry(workspace, parsed)
                except OSError as exc:
                    workspace_read_failed = True
                    log.warning(
                        "indexer.journal_read_failed",
                        workspace=workspace,
                        journal_file=fname,
                        error=repr(exc),
                    )
                    continue
                finally:
                    self._reading_initial_journal = False

                self._journal_cursors[cursor_key] = _JournalCursor(
                    st.st_ino, offset, max(st.st_size, offset), st.st_mtime_ns
                )

            if not workspace_read_failed:
                self._journal_scanned_workspaces.add(workspace)

        self._flush_tentative_runs()
        for stale_key in self._journal_cursors.keys() - present_journals:
            del self._journal_cursors[stale_key]

    def _prune_journal_entries(self, workspaces: set[str]) -> None:
        """Drop stale workspaces and already-known entries from the journal cache."""
        for stale_ws in list(self._journal_entries.keys() - workspaces):
            del self._journal_entries[stale_ws]
        for stale_ws in list(self._run_watermarks.keys() - workspaces):
            del self._run_watermarks[stale_ws]
        self._journal_scanned_workspaces &= workspaces

        for workspace, bucket in list(self._journal_entries.items()):
            raw_dir = self._directories.get((workspace, RAW))
            proc_dir = self._directories.get((workspace, PROCESSED))
            for name in list(bucket):
                in_pending = (raw_dir is not None and name in raw_dir.pending) or (
                    proc_dir is not None and name in proc_dir.pending
                )
                in_known = (raw_dir is not None and raw_dir.has_known(name)) or (
                    proc_dir is not None and proc_dir.has_known(name)
                )
                if in_known and not in_pending:
                    del bucket[name]
            while len(bucket) > _MAX_UNMATERIALIZED_JOURNAL_ENTRIES:
                bucket.popitem(last=False)

    def refresh(self, recordings_dir: Path) -> None:
        """List again every stream directory that changed and tail segment journals.

        Blocking file-system work: the Indexer runs it in a worker thread.
        Each changed stream directory is scanned once via ``os.scandir`` against
        its compact sorted ``uint64`` fingerprint index (8 bytes/file) so steady
        and peak RAM stay tightly bounded while finding only genuinely new files
        and compacting deleted files with zero DB lookups.  Under Ruling S-1,
        promoted files in ``data/`` are already fsynced — ``.buffer/`` is never
        inspected.
        """
        now_mono = time.monotonic()
        try:
            workspaces = [entry.name for entry in os.scandir(recordings_dir) if entry.is_dir()]
        except FileNotFoundError:
            workspaces = []

        workspaces_with_journal_updates = self._workspaces_with_journal_updates(
            recordings_dir, workspaces
        )

        present: set[tuple[str, str]] = set()
        for workspace in workspaces:
            force_list = workspace in workspaces_with_journal_updates
            for stream in _STREAMS:
                path = recordings_dir / workspace / "data" / stream
                key = (workspace, stream)
                try:
                    mtime_ns = os.stat(path).st_mtime_ns
                except FileNotFoundError, NotADirectoryError:
                    continue
                present.add(key)
                directory = self._directories.setdefault(key, _StreamDirectory())
                if (
                    not force_list
                    and not directory.needs_overflow_reconcile
                    and directory.is_current(mtime_ns, now_mono)
                ):
                    continue
                listed_wall_ns = time.time_ns()
                try:
                    directory.scan_and_diff(path)
                except OSError:
                    log.warning("indexer.listing_failed", directory=f"{workspace}/data/{stream}")
                    continue
                self.listings += 1
                directory.mtime_ns = mtime_ns
                directory.listed_wall_ns = listed_wall_ns
                directory.listed_mono = now_mono
        for key in self._directories.keys() - present:
            del self._directories[key]

        self._refresh_journals(recordings_dir, workspaces)
        self._prune_journal_entries(set(workspaces))

    def journal_entry(self, workspace: str, filename: str) -> _JournalRecord | None:
        """Return the cached compact journal record for ``(workspace, filename)``, if any."""
        bucket = self._journal_entries.get(workspace)
        return bucket.get(filename) if bucket is not None else None

    def journal_cursor(self, workspace: str, journal_filename: str) -> tuple[int, int] | None:
        """Return ``(inode, byte_offset)`` tracked for a daily journal file, or ``None``."""
        cursor = self._journal_cursors.get((workspace, journal_filename))
        return (cursor.inode, cursor.offset) if cursor is not None else None

    def _peek_pending_cross_run_gaps(self) -> list[_PendingCrossRunGap]:
        """Return queued cross-run gap records without clearing them yet."""
        return list(self._pending_cross_run_gaps)

    def _clear_pending_cross_run_gaps(self) -> None:
        """Clear queued cross-run gap records once DB replay checking has succeeded."""
        self._pending_cross_run_gaps.clear()

    def _peek_pending_frames_lost(self) -> list[_PendingFramesLost]:
        """Return queued frame-loss alerts without clearing them yet."""
        return list(self._pending_frames_lost)

    def _clear_pending_frames_lost(self) -> None:
        """Clear queued frame-loss alerts once DB replay checking has succeeded."""
        self._pending_frames_lost.clear()

    def run_reanchor(self, workspace: str, run_id: str) -> _RunReanchor | None:
        """Return the observed clock re-anchor for ``(workspace, run_id)``, if any."""
        return self._run_reanchors.get((workspace, run_id))

    def _enqueue_reanchor(self, reanchor: _RunReanchor) -> None:
        """Mark a known re-anchor for a DB correction pass."""
        if not reanchor.rejected:
            self._pending_reanchors[(reanchor.workspace, reanchor.run_id)] = reanchor

    def _peek_pending_reanchors(self) -> list[_RunReanchor]:
        """Return pending clock re-anchors awaiting DB correction without clearing them."""
        return list(self._pending_reanchors.values())

    def _clear_pending_reanchor(self, workspace: str, run_id: str) -> None:
        """Mark ``(workspace, run_id)`` as processed for this correction cycle."""
        self._pending_reanchors.pop((workspace, run_id), None)

    def _drain_pending_cross_run_gaps(self) -> list[_PendingCrossRunGap]:
        """Return and clear pending cross-run gap records (with DB-replay flags)."""
        pending = self._pending_cross_run_gaps
        self._pending_cross_run_gaps = []
        return pending

    def drain_cross_run_gaps(self) -> list[CrossRunGap]:
        """Return and clear cross-run gaps detected since the last drain."""
        return [item.gap for item in self._drain_pending_cross_run_gaps()]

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
            dual_stream = processed is not None and processed.has_any_files()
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
                    elif directory.has_known(name):
                        present.add(stream)
                if not new:
                    continue
                key = (workspace, name)
                first_seen[key] = self._first_seen.get(key, now)
                entry = self.journal_entry(workspace, name)
                seg_dual_stream = (
                    entry.processed_name is not None if entry is not None else dual_stream
                )
                found.append(
                    Segment(
                        workspace,
                        name,
                        frozenset(new),
                        frozenset(present),
                        seg_dual_stream,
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
                directory.pending.discard(segment.name)
                directory.add_known(segment.name)
        self._first_seen.pop((segment.workspace, segment.name), None)
        still_pending = any(
            (directory := self._directories.get((segment.workspace, stream))) is not None
            and segment.name in directory.pending
            for stream in _STREAMS
        )
        if not still_pending and (bucket := self._journal_entries.get(segment.workspace)):
            bucket.pop(segment.name, None)

    def is_known(self, rel_path: str) -> bool:
        """Whether the file at ``rel_path`` is known to be indexed."""
        workspace, _, stream, name = rel_path.split("/", 3)
        directory = self._directories.get((workspace, stream))
        return directory is not None and directory.has_known(name)

    def known_count(self, workspace: str, stream: str) -> int:
        """Return the number of known files tracked for ``(workspace, stream)``."""
        directory = self._directories.get((workspace, stream))
        return directory.known_count if directory is not None else 0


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


def parse_run_and_sequence(filename: str) -> tuple[str | None, int | None]:
    """Extract ``(run_id, sequence)`` from a canonical Recorder segment filename."""
    match = _FILENAME_REGEX.match(filename)
    if not match:
        return None, None
    return match.group("run_id"), int(match.group("seq"))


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


def _metadata_from_journal(
    record: _JournalRecord, segment: Segment, streams: frozenset[str]
) -> dict[str, WavMeta] | None:
    """Build ``WavMeta`` from a compact journal record without touching audio files.

    Returns ``None`` if *record* does not cover every requested stream in *streams*,
    signalling the caller to fall back to :func:`_read_metadata`.
    """
    meta: dict[str, WavMeta] = {}
    if RAW in streams:
        if record.raw_name != segment.name:
            return None
        meta[RAW] = WavMeta(
            duration_s=record.raw_frames / record.raw_rate_hz,
            sample_rate_hz=record.raw_rate_hz,
            channels=record.raw_channels,
            size_bytes=record.raw_size_bytes,
        )
    if PROCESSED in streams:
        if record.processed_name != segment.name or record.processed_rate_hz <= 0:
            return None
        meta[PROCESSED] = WavMeta(
            duration_s=record.processed_frames / record.processed_rate_hz,
            sample_rate_hz=record.processed_rate_hz,
            channels=record.processed_channels,
            size_bytes=record.processed_size_bytes,
        )
    return meta


def _load_journal_records_for_day(
    recordings_dir: Path,
    workspace: str,
    day_str: str,
    wanted_names: set[str],
) -> dict[str, _JournalRecord]:
    """Stream one daily journal file on demand, keeping only *wanted_names*.

    Used only when a genuinely unindexed segment on disk was evicted from the
    bounded in-memory cache (for example, a multi-thousand-file backlog).
    """
    fname = f"segments-{day_str}.jsonl"
    if parse_journal_date(fname) is None or not wanted_names:
        return {}
    jpath = recordings_dir / workspace / "journal" / fname
    found: dict[str, _JournalRecord] = {}
    wanted_stems = {name.rsplit(".", 1)[0] for name in wanted_names}
    try:
        with jpath.open("rb") as fh:
            while len(found) < len(wanted_names):
                raw_line = fh.readline(_MAX_JOURNAL_LINE_BYTES + 1)
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    if len(raw_line) <= _MAX_JOURNAL_LINE_BYTES:
                        break
                    while True:
                        chunk = fh.readline(65536)
                        if not chunk or chunk.endswith(b"\n"):
                            break
                    continue
                try:
                    data = json.loads(raw_line.decode("utf-8"))
                except UnicodeDecodeError, json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                seg = data.get("segment")
                if not isinstance(seg, str) or seg not in wanted_stems:
                    continue
                parsed = _parse_journal_line(raw_line, workspace, fname)
                if parsed is not None and parsed.raw_name in wanted_names:
                    found[parsed.raw_name] = parsed
    except OSError:
        return {}
    return found


async def _insert(
    session: AsyncSession,
    segment: Segment,
    microphone_id: uuid.UUID,
    meta: dict[str, WavMeta],
    *,
    started_at: datetime | None = None,
    clock_synced: bool | None = None,
    duration_s: float | None = None,
    run_id: str | None = None,
    sequence: int | None = None,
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
    resolved_started_at = (
        started_at.astimezone(UTC) if started_at is not None else parse_timestamp(segment.name)
    )
    resolved_clock_synced = (
        clock_synced if clock_synced is not None else is_clock_synced(segment.name)
    )
    resolved_duration_s = duration_s if duration_s is not None else (processed or native).duration_s
    if run_id is None or sequence is None:
        parsed_run_id, parsed_seq = parse_run_and_sequence(segment.name)
        resolved_run_id = run_id if run_id is not None else parsed_run_id
        resolved_sequence = sequence if sequence is not None else parsed_seq
    else:
        resolved_run_id = run_id
        resolved_sequence = sequence
    resolved_time_quality = "synced" if resolved_clock_synced else "unsynced"
    statement = (
        sqlite_insert(Recording)
        .values(
            started_at=resolved_started_at,
            microphone_id=microphone_id,
            raw_path=segment.raw_path,
            processed_path=segment.processed_path if processed is not None else None,
            duration_s=resolved_duration_s,
            sample_rate_hz=native.sample_rate_hz,
            channels=native.channels,
            raw_size_bytes=raw.size_bytes if raw is not None else 0,
            processed_size_bytes=processed.size_bytes if processed is not None else 0,
            clock_synced=resolved_clock_synced,
            original_started_at=None,
            time_quality=resolved_time_quality,
            run_id=resolved_run_id,
            sequence=resolved_sequence,
        )
        .on_conflict_do_nothing(index_elements=["raw_path"])
    )
    result = await session.execute(statement)
    await session.commit()
    return cast("CursorResult[Any]", result).rowcount != 0


async def _apply_clock_reanchors(
    session: AsyncSession,
    state: IndexerState,
    microphone_ids: dict[str, uuid.UUID | None],
) -> None:
    """Apply pending ``clock_reanchor`` offsets to pre-sync rows of each run (rc5 R2).

    For each pending re-anchor, updates all ``recordings`` rows of that microphone
    and ``run_id`` with ``sequence < at_sequence``, ``clock_synced = 0``, and
    ``time_quality = 'unsynced'``: preserves the pre-sync timestamp in
    ``original_started_at``, shifts ``started_at`` by ``offset_s``, and marks
    ``time_quality = 'corrected'``.

    Overlap guard: if any corrected interval would overlap a recording of another
    run on the same microphone (or overflow timestamp bounds), none of the run's
    rows are updated — they stay ``unsynced`` and a warning names the run.
    Already-corrected rows are never selected or written a second time.
    """
    pending = state._peek_pending_reanchors()
    if not pending:
        return

    started_us_col = type_coerce(Recording.started_at, Integer())
    ended_us_col = started_us_col + sql_cast(Recording.duration_s * 1_000_000, Integer())

    for reanchor in pending:
        if reanchor.rejected:
            state._clear_pending_reanchor(reanchor.workspace, reanchor.run_id)
            continue

        workspace_name = reanchor.workspace
        if workspace_name not in microphone_ids:
            mic_row = await session.execute(
                select(Microphone.id).where(Microphone.workspace_name == workspace_name).limit(1)
            )
            found = mic_row.fetchone()
            microphone_ids[workspace_name] = found[0] if found is not None else None
            await session.rollback()
        microphone_id = microphone_ids[workspace_name]
        if microphone_id is None:
            # Wait until the microphone is registered before attempting correction.
            continue

        candidates = (
            await session.execute(
                select(
                    Recording.id,
                    Recording.started_at,
                    Recording.duration_s,
                    Recording.sequence,
                )
                .where(
                    Recording.microphone_id == microphone_id,
                    Recording.run_id == reanchor.run_id,
                    Recording.sequence.is_not(None),
                    Recording.sequence < reanchor.at_sequence,
                    Recording.clock_synced.is_(False),
                    Recording.time_quality == "unsynced",
                )
                .order_by(Recording.sequence)
            )
        ).all()

        if not candidates:
            await session.rollback()
            state._clear_pending_reanchor(reanchor.workspace, reanchor.run_id)
            continue

        offset_us = round(reanchor.offset_s * 1_000_000)
        proposed: list[tuple[uuid.UUID, datetime, datetime, int, int]] = []
        overflow = False
        for cand_id, orig_dt, duration_s, _seq in candidates:
            orig_us = to_epoch_us(orig_dt)
            corr_us = orig_us + offset_us
            corr_end_us = corr_us + round(float(duration_s) * 1_000_000)
            try:
                corr_dt = from_epoch_us(corr_us)
            except OverflowError, ValueError:
                overflow = True
                break
            proposed.append((cand_id, orig_dt, corr_dt, corr_us, corr_end_us))

        if overflow:
            await session.rollback()
            reanchor.rejected = True
            state._clear_pending_reanchor(reanchor.workspace, reanchor.run_id)
            log.warning(
                "indexer.clock_reanchor_overlap",
                workspace=reanchor.workspace,
                run_id=reanchor.run_id,
                at_sequence=reanchor.at_sequence,
                offset_s=reanchor.offset_s,
                reason="timestamp_overflow",
            )
            continue

        min_start_us = min(item[3] for item in proposed)
        max_end_us = max(item[4] for item in proposed)
        other_rows = (
            await session.execute(
                select(
                    Recording.run_id,
                    started_us_col.label("start_us"),
                    ended_us_col.label("end_us"),
                ).where(
                    Recording.microphone_id == microphone_id,
                    or_(
                        Recording.run_id.is_(None),
                        Recording.run_id != reanchor.run_id,
                        and_(
                            Recording.run_id == reanchor.run_id,
                            or_(
                                Recording.sequence.is_(None),
                                Recording.sequence >= reanchor.at_sequence,
                            ),
                        ),
                    ),
                    started_us_col < max_end_us,
                    started_us_col >= min_start_us - _OVERLAP_LOOKBACK_US,
                    ended_us_col > min_start_us,
                )
            )
        ).all()

        conflict_run_id: str | None = None
        has_overlap = False
        for _cand_id, _orig_dt, _corr_dt, cand_start, cand_end in proposed:
            same_run_tol_us = max(
                _SAME_RUN_BOUNDARY_TOLERANCE_US,
                round((cand_end - cand_start) * _SAME_RUN_BOUNDARY_TOLERANCE_PPM / 1_000_000),
            )
            for other_run_id, other_start, other_end in other_rows:
                overlap_us = min(cand_end, int(other_end)) - max(cand_start, int(other_start))
                threshold_us = same_run_tol_us if other_run_id == reanchor.run_id else 0
                if overlap_us > threshold_us:
                    has_overlap = True
                    conflict_run_id = other_run_id
                    break
            if has_overlap:
                break

        if has_overlap:
            await session.rollback()
            reanchor.rejected = True
            state._clear_pending_reanchor(reanchor.workspace, reanchor.run_id)
            log.warning(
                "indexer.clock_reanchor_overlap",
                workspace=reanchor.workspace,
                run_id=reanchor.run_id,
                at_sequence=reanchor.at_sequence,
                offset_s=reanchor.offset_s,
                conflicting_run_id=conflict_run_id,
            )
            continue

        updated_ids: list[uuid.UUID] = []
        for cand_id, orig_dt, corr_dt, _cs, _ce in proposed:
            res = cast(
                CursorResult[Any],
                await session.execute(
                    update(Recording)
                    .where(Recording.id == cand_id, Recording.time_quality == "unsynced")
                    .values(
                        original_started_at=orig_dt,
                        started_at=corr_dt,
                        time_quality="corrected",
                    )
                ),
            )
            if res.rowcount:
                updated_ids.append(cand_id)

        shifted_detections = (
            await _shift_detections_for_reanchor(session, microphone_id, updated_ids, offset_us)
            if updated_ids
            else 0
        )
        await session.commit()
        state._clear_pending_reanchor(reanchor.workspace, reanchor.run_id)
        log.info(
            "indexer.clock_reanchor_applied",
            workspace=reanchor.workspace,
            run_id=reanchor.run_id,
            at_sequence=reanchor.at_sequence,
            offset_s=reanchor.offset_s,
            corrected_rows=len(updated_ids),
            shifted_detections=shifted_detections,
        )


async def _shift_detections_for_reanchor(
    session: AsyncSession,
    microphone_id: uuid.UUID,
    recording_ids: list[uuid.UUID],
    offset_us: int,
) -> int:
    """Shift existing detections and re-bucket hourly rollups inside the re-anchor transaction.

    Analyzers compute each detection's ``started_at`` / ``ended_at`` from the
    recording's ``started_at`` at analysis time.  When a pre-NTP recording is
    retroactively re-anchored, shifting its detections by the same ``offset_us``
    keeps ``detection.started_at - recording.started_at`` accurate and moves
    ``detection_rollups`` counts that crossed a UTC hour boundary.
    """
    det_rows = (
        await session.execute(
            select(
                Detection.id,
                Detection.started_at,
                Detection.ended_at,
                Detection.species_id,
                Detection.model_id,
                Detection.confidence,
            ).where(Detection.recording_id.in_(recording_ids))
        )
    ).all()
    if not det_rows:
        return 0

    rollup_decs: Counter[RollupKey] = Counter()
    rollup_incs: Counter[RollupKey] = Counter()
    for det_id, det_start, det_end, species_id, model_id, confidence in det_rows:
        new_start = from_epoch_us(to_epoch_us(det_start) + offset_us)
        new_end = from_epoch_us(to_epoch_us(det_end) + offset_us)
        await session.execute(
            update(Detection)
            .where(Detection.id == det_id)
            .values(started_at=new_start, ended_at=new_end)
        )
        if species_id is None:
            continue
        old_hour = hour_bucket(det_start)
        new_hour = hour_bucket(new_start)
        if old_hour == new_hour:
            continue
        band = confidence_band(float(confidence))
        old_key = RollupKey(
            hour_started_at=old_hour,
            microphone_id=microphone_id,
            species_id=species_id,
            model_id=model_id,
            clock_synced=False,
            confidence_band=band,
        )
        new_key = RollupKey(
            hour_started_at=new_hour,
            microphone_id=microphone_id,
            species_id=species_id,
            model_id=model_id,
            clock_synced=False,
            confidence_band=band,
        )
        rollup_decs[old_key] += 1
        rollup_incs[new_key] += 1

    net_incs: dict[RollupKey, int] = {}
    net_decs: dict[RollupKey, int] = {}
    for key in set(rollup_incs) | set(rollup_decs):
        delta = rollup_incs[key] - rollup_decs[key]
        if delta > 0:
            net_incs[key] = delta
        elif delta < 0:
            net_decs[key] = -delta

    if net_incs:
        await session.execute(rollup_upsert(net_incs))

    for key, dec_count in net_decs.items():
        pk_cond = (
            DetectionRollup.hour_started_at == key.hour_started_at,
            DetectionRollup.microphone_id == key.microphone_id,
            DetectionRollup.species_id == key.species_id,
            DetectionRollup.model_id == key.model_id,
            DetectionRollup.clock_synced == key.clock_synced,
            DetectionRollup.confidence_band == key.confidence_band,
        )
        existing = (
            await session.execute(select(DetectionRollup.detection_count).where(*pk_cond))
        ).scalar_one_or_none()
        if existing is None:
            continue
        if existing <= dec_count:
            await session.execute(delete(DetectionRollup).where(*pk_cond))
        else:
            await session.execute(
                update(DetectionRollup)
                .where(*pk_cond)
                .values(detection_count=DetectionRollup.detection_count - dec_count)
            )

    return len(det_rows)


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


async def _reconcile_overflow_directories(
    session: AsyncSession,
    recordings_dir: Path,
    state: IndexerState,
    result: IndexResult,
    stats: IndexerStats | None,
) -> bool:
    """Stream-verify large unseen stream directories against SQLite in bounded chunks.

    Invoked when a directory's unseen files exceed ``_DIRECT_PENDING_LIMIT``
    (e.g. cold start with tens/hundreds of thousands of files).  Reads at most
    ``_EXISTS_BATCH_SIZE`` filenames at a time from ``os.scandir``, appends
    already-indexed hashes into a compact ``array('Q')``, and retains only
    genuinely unindexed or incomplete filenames in ``directory.pending``.

    Returns:
        ``True`` if every overflow directory finished cleanly, ``False`` on a
        database error (recorded on *result* and retried next cycle).
    """
    now_mono = time.monotonic()
    workspaces = sorted({workspace for workspace, _ in state._directories})
    for workspace in workspaces:
        checked = state.unregistered.get(workspace)
        if checked is not None and now_mono - checked < UNREGISTERED_RECHECK_S:
            continue
        for stream in _STREAMS:
            directory = state._directories.get((workspace, stream))
            if directory is None or not directory.needs_overflow_reconcile:
                continue
            path = recordings_dir / workspace / "data" / stream
            known_buf = array("Q")
            new_pending: set[str] = set()
            stream_skipped = 0
            journal_bucket = state._journal_entries.get(workspace)
            try:
                listing = await asyncio.to_thread(os.scandir, path)
            except OSError:
                log.warning("indexer.listing_failed", directory=f"{workspace}/data/{stream}")
                directory.mtime_ns = None
                continue

            try:
                while True:
                    chunk = await asyncio.to_thread(
                        _next_unseen_chunk, listing, directory, _EXISTS_BATCH_SIZE
                    )
                    if not chunk:
                        break
                    if state.on_progress is not None:
                        state.on_progress()
                    raw_paths = [f"{workspace}/data/raw/{name}" for name in chunk]
                    existing = await _existing_rows(session, raw_paths)
                    await session.rollback()
                    for name in chunk:
                        row = existing.get(f"{workspace}/data/raw/{name}")
                        already_complete = row is not None and (
                            (stream == RAW and row.raw_size_bytes > 0)
                            or (stream == PROCESSED and row.processed_path is not None)
                        )
                        if already_complete and row is not None:
                            known_buf.append(_name_hash(name))
                            if stream == RAW or row.raw_size_bytes == 0:
                                stream_skipped += 1
                            if journal_bucket is not None:
                                journal_bucket.pop(name, None)
                        else:
                            new_pending.add(name)
            except (SQLAlchemyError, SchemaVersionError) as exc:
                await _rollback_quietly(session)
                directory.mtime_ns = None
                result.errors += 1
                result.database_error = type(exc).__name__
                log.warning(
                    "indexer.database_error",
                    raw_path=f"{workspace}/data/{stream}",
                    error_type=result.database_error,
                    error=str(exc.orig) if isinstance(exc, DBAPIError) else str(exc),
                    detail="Directory reconciliation stops for this cycle and resumes next.",
                )
                return False
            finally:
                await asyncio.to_thread(listing.close)

            directory.add_known_bulk(known_buf)
            directory.pending = new_pending
            directory.needs_overflow_reconcile = False

            if stream_skipped > 0:
                result.skipped += stream_skipped
                if stats:
                    for _ in range(stream_skipped):
                        stats.record_skipped()
    return True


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
    if any(d.needs_overflow_reconcile for d in state._directories.values()) and not (
        await _reconcile_overflow_directories(session, recordings_dir, state, result, stats)
    ):
        return result
    pending_gaps = state._peek_pending_cross_run_gaps()
    pending_frames_lost = state._peek_pending_frames_lost()
    if state.on_progress is not None:
        state.on_progress()
    segments = state.segments()
    replay_paths = [item.curr_raw_path for item in pending_gaps if item.check_db_replay] + [
        item.raw_path for item in pending_frames_lost if item.check_db_replay
    ]
    if not segments and not replay_paths:
        state._clear_pending_cross_run_gaps()
        state._clear_pending_frames_lost()
        for item in pending_gaps:
            _log_cross_run_gap(item.gap)
            result.cross_run_gaps.append(item.gap)
        for fl_item in pending_frames_lost:
            _log_frames_lost(fl_item)
        if state._peek_pending_reanchors():
            try:
                await _apply_clock_reanchors(session, state, {})
            except (SQLAlchemyError, SchemaVersionError) as exc:
                await _rollback_quietly(session)
                result.errors += 1
                result.database_error = type(exc).__name__
                log.warning(
                    "indexer.database_error",
                    raw_path="<clock_reanchor>",
                    error_type=result.database_error,
                    error=str(exc.orig) if isinstance(exc, DBAPIError) else str(exc),
                    detail="Clock re-anchor correction stops for this cycle and resumes next.",
                )
        return result

    lookup_paths = [segment.raw_path for segment in segments]
    if replay_paths:
        seen_lookup = set(lookup_paths)
        for path in replay_paths:
            if path not in seen_lookup:
                lookup_paths.append(path)
                seen_lookup.add(path)

    existing = await _existing_rows(session, lookup_paths)
    # Release the read transaction: metadata extraction below must not hold the database write
    # lock (ADR-0037).  Nothing was written.
    await session.rollback()

    # Clear pending journal alerts only after the DB existence check succeeds so a
    # transient DB error (e.g. "database is locked") never drops them (L2).
    state._clear_pending_cross_run_gaps()
    state._clear_pending_frames_lost()

    for item in pending_gaps:
        if item.check_db_replay and item.curr_raw_path in existing:
            log.debug(
                "indexer.cross_run_gap_replayed",
                workspace=item.gap.workspace,
                prev_run_id=item.gap.prev_run_id,
                run_id=item.gap.run_id,
                prev_segment=item.gap.prev_segment,
                segment=item.gap.segment,
                gap_s=item.gap.gap_s,
            )
            continue
        _log_cross_run_gap(item.gap)
        result.cross_run_gaps.append(item.gap)

    for fl_item in pending_frames_lost:
        if fl_item.check_db_replay and fl_item.raw_path in existing:
            log.debug(
                "indexer.segment_frames_lost_replayed",
                workspace=fl_item.workspace,
                segment=fl_item.segment,
                run_id=fl_item.run_id,
                sequence=fl_item.sequence,
                frames_lost_before=fl_item.frames_lost_before,
            )
            continue
        _log_frames_lost(fl_item)

    if not segments:
        if state._peek_pending_reanchors():
            try:
                await _apply_clock_reanchors(session, state, {})
            except (SQLAlchemyError, SchemaVersionError) as exc:
                await _rollback_quietly(session)
                result.errors += 1
                result.database_error = type(exc).__name__
                log.warning(
                    "indexer.database_error",
                    raw_path="<clock_reanchor>",
                    error_type=result.database_error,
                    error=str(exc.orig) if isinstance(exc, DBAPIError) else str(exc),
                    detail="Clock re-anchor correction stops for this cycle and resumes next.",
                )
        return result
    microphone_ids: dict[str, uuid.UUID | None] = {}
    on_demand_day_cache: dict[tuple[str, str], dict[str, _JournalRecord]] = {}
    # Pre-index uncached segments that actually need DB work by (workspace, YYYY-MM-DD)
    uncached_by_day: dict[tuple[str, str], set[str]] = {}
    for seg in segments:
        existing_row = existing.get(seg.raw_path)
        if existing_row is not None and not _lacking(seg, existing_row):
            continue
        if state.journal_entry(seg.workspace, seg.name) is None and len(seg.name) >= 10:
            uncached_by_day.setdefault((seg.workspace, seg.name[:10]), set()).add(seg.name)

    if uncached_by_day:
        # Process backlog segments grouped by (UTC day, workspace) so every
        # (workspace, day) journal is loaded at most once per cycle while
        # keeping at most one day's on-demand lookup dict in memory at a time.
        segments = sorted(
            segments,
            key=lambda seg: (seg.name[:10], seg.workspace, seg.name),
        )

    for segment in segments:
        if state.on_progress is not None:
            state.on_progress()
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

            journal_record = state.journal_entry(segment.workspace, segment.name)
            if journal_record is None and len(segment.name) >= 10:
                day_key = (segment.workspace, segment.name[:10])
                wanted = uncached_by_day.get(day_key)
                if wanted:
                    if day_key not in on_demand_day_cache:
                        # Keep at most one day's lookup dict in memory at a time
                        on_demand_day_cache.clear()
                        on_demand_day_cache[day_key] = await asyncio.to_thread(
                            _load_journal_records_for_day,
                            recordings_dir,
                            segment.workspace,
                            day_key[1],
                            wanted,
                        )
                    journal_record = on_demand_day_cache[day_key].get(segment.name)

            journal_meta = (
                _metadata_from_journal(journal_record, segment, streams)
                if journal_record is not None
                else None
            )
            if journal_meta is not None and journal_record is not None:
                meta = journal_meta
                insert_started_at: datetime | None = journal_record.started_at
                insert_clock_synced: bool | None = journal_record.clock_synced
                insert_run_id: str | None = journal_record.run_id
                insert_sequence: int | None = journal_record.sequence
                insert_duration_s: float | None = (
                    journal_meta[RAW].duration_s
                    if RAW in journal_meta
                    else next(iter(journal_meta.values())).duration_s
                )
            else:
                meta = await asyncio.to_thread(_read_metadata, recordings_dir, segment, streams)
                insert_started_at = None
                insert_clock_synced = None
                insert_run_id = None
                insert_sequence = None
                insert_duration_s = None

            if row is None and microphone_id is not None:
                if not segment.complete:
                    log.warning(
                        "indexer.segment_incomplete",
                        raw_path=segment.raw_path,
                        present=sorted(segment.present),
                        waited_s=round(segment.waited_s, 1),
                    )
                if await _insert(
                    session,
                    segment,
                    microphone_id,
                    meta,
                    started_at=insert_started_at,
                    clock_synced=insert_clock_synced,
                    duration_s=insert_duration_s,
                    run_id=insert_run_id,
                    sequence=insert_sequence,
                ):
                    result.new += 1
                    # If this newly inserted unsynced segment belongs to a run whose
                    # re-anchor was already seen, queue it for the correction pass below.
                    eff_synced = (
                        insert_clock_synced
                        if insert_clock_synced is not None
                        else is_clock_synced(segment.name)
                    )
                    if not eff_synced:
                        eff_run_id, eff_seq = (
                            (insert_run_id, insert_sequence)
                            if insert_run_id is not None and insert_sequence is not None
                            else parse_run_and_sequence(segment.name)
                        )
                        if eff_run_id is not None and eff_seq is not None:
                            known_reanchor = state.run_reanchor(segment.workspace, eff_run_id)
                            if (
                                known_reanchor is not None
                                and not known_reanchor.rejected
                                and eff_seq < known_reanchor.at_sequence
                            ):
                                state._enqueue_reanchor(known_reanchor)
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

    if result.database_error is None and state._peek_pending_reanchors():
        try:
            await _apply_clock_reanchors(session, state, microphone_ids)
        except (SQLAlchemyError, SchemaVersionError) as exc:
            await _rollback_quietly(session)
            result.errors += 1
            result.database_error = type(exc).__name__
            log.warning(
                "indexer.database_error",
                raw_path="<clock_reanchor>",
                error_type=result.database_error,
                error=str(exc.orig) if isinstance(exc, DBAPIError) else str(exc),
                detail="Clock re-anchor correction stops for this cycle and resumes next.",
            )

    return result
