"""Janitor — Data retention and storage management.

Monitors NVMe disk utilization and enforces an escalating retention policy
(ADR-0011 §6) to prevent storage exhaustion.  The Janitor is the **only**
service authorized to delete files from the Recorder workspace (ADR-0009).

Three escalating modes:

- **Housekeeping** (>70%): Delete settled recordings that every enabled analyzer
  is finished with (``done`` or ``skipped``; ``failed`` and a missing entry wait).
- **Defensive** (>80%): Delete uploaded recordings (analysis state ignored).
- **Panic** (>90%): Delete oldest files regardless of any status.  Should
  the database be unusable, or run out of deletable recordings while the
  disk stays above the emergency threshold (files the Indexer has not
  booked), the oldest segment files are deleted by their mtime instead,
  down to below that threshold (the Panic filesystem fallback).

**Cloud-Sync-Fallback:** When the ``cloud_sync`` module is switched off
(``modules`` row disabled or absent) or no target is set (``sync.remote_type``
empty), the ``uploaded_at IS NOT NULL`` condition is
skipped in Housekeeping and Defensive modes.  This prevents the Janitor from
remaining idle until Panic threshold is reached when the Cloud Sync feature is
disabled.
The fallback is logged at WARNING level once per change, not every cycle.

**Analysis-Fallback:** When no analyzer module (``ANALYZER_MODULES``) is
switched on, new recordings never get an ``analysis_state`` entry, so the
fully-analysed condition is skipped in Housekeeping mode.  The fallback is
logged at WARNING level once per change, not every cycle.

**Batch size:** Deletions are limited to ``cleanup_batch_files`` per cycle
to avoid I/O storms and excessive DB load.

Every deletion sets ``deleted_at`` and ``deletion_reason = 'retention'``.

The Janitor's work on the database file itself, the batched retention of old
detections and the WAL checkpoint (ADR-0037), is in
:mod:`silvasonic.processor.database_maintenance`.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import io
import json
import os
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, NamedTuple

import structlog
from pydantic import ValidationError
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.disk import used_percent, writable_bytes
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor.clips import resolve_clip
from silvasonic.processor.indexer import JOURNAL_SUPPORTED_MAJOR, parse_journal_date
from silvasonic.processor.modules.janitor_stats import JanitorStats
from sqlalchemy import TextClause, bindparam, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: ``recordings.deletion_reason`` for a deletion by the retention policy.
DELETION_REASON_RETENTION = "retention"

#: Longest a Defensive or Panic cycle keeps deleting batch after batch
#: (seconds).  The Janitor runs in its own task, so this bounds how late the
#: detection retention and the next settings refresh of that task come, not
#: the Indexer.
CYCLE_TIME_BUDGET_S = 30.0

#: Pause (seconds) between two batches.  SQLite's lock has no queue: without
#: a gap the Janitor could take it again before a waiting writer notices.
BATCH_PAUSE_S = 0.05

#: Analyzer states with which an analyzer is finished with a recording
#: (silvasonic.core.schemas.analysis).  ``running`` (a claim) and a missing
#: key are not.  Nor is ``failed``: a failure is a fault someone fixes, and the
#: recording should still be there to be analysed again; from Defensive on,
#: space comes first.
FINAL_ANALYSIS_STATES: tuple[str, ...] = ("done", "skipped")

#: The fallback states last logged (``analysis``, ``cloud_sync``), so each is
#: logged once per change.
_logged_fallback: dict[str, bool] = {}

#: Why the Panic filesystem fallback ran: the database could not be used.
FALLBACK_DB_UNAVAILABLE = "db_unavailable"
#: Why the Panic filesystem fallback ran: the database is fine but holds no
#: recording left to delete, while the disk stays above the emergency
#: threshold.  The files that fill it are not indexed (the Indexer is behind
#: or stopped), so only the file system can reach them.
FALLBACK_NO_DELETABLE_ROWS = "no_deletable_rows"


class RetentionMode(StrEnum):
    """Janitor operating mode based on disk utilization."""

    IDLE = "idle"
    HOUSEKEEPING = "housekeeping"
    DEFENSIVE = "defensive"
    PANIC = "panic"


@dataclass
class JanitorResult:
    """Result of a single Janitor cleanup cycle."""

    mode: RetentionMode
    disk_usage_percent: float
    recordings_deleted: int = 0
    errors: int = 0
    cloud_sync_fallback: bool = False
    analysis_fallback: bool = False
    error_details: list[str] = field(default_factory=list)
    #: Type of the error that ended the cycle early (database, or a bug).
    error: str | None = None
    #: Batches deleted and booked, each one short transaction.
    batches: int = 0
    #: Bytes the deleted recordings took, from their rows.
    bytes_freed: int = 0
    #: Why the Panic filesystem fallback ran in this cycle
    #: (``FALLBACK_DB_UNAVAILABLE``, ``FALLBACK_NO_DELETABLE_ROWS``), or ``None``.
    filesystem_fallback: str | None = None
    #: The database pass ended because no recording was left that Panic's
    #: rules may delete.  A pass that fell into Defensive's rules never sets it:
    #: they leave unsettled recordings, which are not the fallback's to take.
    rows_exhausted: bool = False


async def get_disk_usage(path: Path) -> float:
    """Return the use of the filesystem containing *path*, in percent.

    A share of the space the services can write, root's reserve left out
    (:func:`silvasonic.core.disk.used_percent`), as ``GET /storage`` reports it.

    Args:
        path: Any path on the target filesystem.

    Returns:
        Usage percentage (0.0-100.0).
    """
    return used_percent(await asyncio.to_thread(shutil.disk_usage, path))


async def get_disk_writable(path: Path) -> int:
    """Return the bytes the services can fill on the filesystem containing *path*."""
    return writable_bytes(await asyncio.to_thread(shutil.disk_usage, path))


def evaluate_mode(disk_pct: float, settings: StorageSettings) -> RetentionMode:
    """Map disk utilization percentage to a retention mode.

    Args:
        disk_pct: Current disk usage percentage.
        settings: Storage settings with threshold values.

    Returns:
        The active retention mode.
    """
    if disk_pct >= settings.emergency_percent:
        return RetentionMode.PANIC
    if disk_pct >= settings.critical_percent:
        return RetentionMode.DEFENSIVE
    if disk_pct >= settings.warning_percent:
        return RetentionMode.HOUSEKEEPING
    return RetentionMode.IDLE


#: The archive can take files: its module is on and a target is set.
_CLOUD_SYNC_ACTIVE_SQL = text("""
    SELECT coalesce((SELECT enabled FROM modules WHERE id = 'cloud_sync'), 0)
       AND coalesce(
           (SELECT json_extract(value, '$.remote_type') FROM settings WHERE section = 'sync'),
           ''
       ) <> ''
""")


async def is_cloud_sync_enabled(session: AsyncSession) -> bool:
    """Check whether the archive can take files.

    ``True`` only when the ``cloud_sync`` module is switched on **and** the
    ``sync`` section names a target (``remote_type``).  Without a target the
    Upload Worker settles nothing, so waiting for ``uploaded_at`` would hold
    every recording until Panic.  ``False`` triggers the Cloud-Sync-Fallback
    in Housekeeping and Defensive modes.
    """
    result = await session.execute(_CLOUD_SYNC_ACTIVE_SQL)
    row = result.fetchone()
    return bool(row is not None and row[0])


async def enabled_analyzers(session: AsyncSession) -> list[str]:
    """The analyzer modules (``ANALYZER_MODULES``) switched on, sorted by id.

    Empty when every analyzer's ``modules`` row is disabled or absent, which
    triggers the Analysis-Fallback in Housekeeping mode.
    """
    result = await session.execute(
        text("SELECT id FROM modules WHERE enabled AND id IN :ids ORDER BY id").bindparams(
            bindparam("ids", expanding=True)
        ),
        {"ids": list(ANALYZER_MODULES)},
    )
    return [str(row[0]) for row in result.fetchall()]


def _fully_analysed(analyzers: Sequence[str]) -> tuple[str, dict[str, object]]:
    """The condition that every analyzer in ``analyzers`` is finished with a recording.

    Finished means its entry in ``analysis_state`` has a state of
    ``FINAL_ANALYSIS_STATES``.  Entries of analyzers that are switched off do
    not count, and an analyzer without an entry has not seen the recording yet.
    """
    final = ", ".join(f"'{state}'" for state in FINAL_ANALYSIS_STATES)
    conditions = []
    params: dict[str, object] = {}
    for index, analyzer in enumerate(analyzers):
        name = f"analyzer_state_{index}"
        params[name] = f'$."{analyzer}".state'
        conditions.append(f"json_extract(analysis_state, :{name}) IN ({final})")
    return " AND ".join(conditions), params


def _log_cloud_sync_fallback(active: bool, mode: RetentionMode) -> None:
    """Log the Cloud-Sync-Fallback when its state changes, not every cycle."""
    if _logged_fallback.get("cloud_sync", False) == active:
        return
    _logged_fallback["cloud_sync"] = active
    if active:
        log.warning(
            "janitor.cloud_sync_fallback_active",
            mode=mode.value,
            reason="upload_disabled",
            detail=(
                "Cloud sync off or without a target — skipping 'uploaded_at' condition. "
                "Files will be deleted based on analysis state only "
                "(Housekeeping) or age only (Defensive)."
            ),
        )
    else:
        log.info("janitor.cloud_sync_fallback_cleared", mode=mode.value)


def _log_analysis_fallback(active: bool) -> None:
    """Log the Analysis-Fallback when its state changes, not every cycle."""
    if _logged_fallback.get("analysis", False) == active:
        return
    _logged_fallback["analysis"] = active
    if active:
        log.warning(
            "janitor.analysis_fallback_active",
            analyzer_modules=list(ANALYZER_MODULES),
            detail=(
                "No analyzer enabled — skipping the fully-analysed condition in Housekeeping mode."
            ),
        )
    else:
        log.info("janitor.analysis_fallback_cleared", analyzer_modules=list(ANALYZER_MODULES))


class DeletableRecording(NamedTuple):
    """A recording the retention may delete, as raw SQL returns it."""

    id: str
    raw_path: str
    processed_path: str | None
    #: ``raw_size_bytes + processed_size_bytes``: what deleting it frees.
    size_bytes: int = 0
    #: ``started_at`` in epoch microseconds, the first half of the batch cursor.
    started_at_us: int = 0


def _deletable_query(
    mode: RetentionMode, cloud_sync_active: bool, analyzers: Sequence[str], *, after: bool
) -> tuple[TextClause, dict[str, object]]:
    """Build the query for the recordings ``mode`` may delete, oldest first, and its parameters."""
    conditions = ["deleted_at IS NULL"]
    params: dict[str, object] = {}
    # Cloud-Sync-Fallback: without the module the uploaded condition is skipped
    if mode in (RetentionMode.HOUSEKEEPING, RetentionMode.DEFENSIVE) and cloud_sync_active:
        conditions.append("uploaded_at IS NOT NULL")
    # Analysis-Fallback: no analyzer enabled, skip the analysed condition
    if mode == RetentionMode.HOUSEKEEPING and analyzers:
        analysed, params = _fully_analysed(analyzers)
        conditions.append(analysed)
    if after:
        # Continue behind the last row of the previous batch
        conditions.append("(started_at, id) > (:after_started_at, :after_id)")
    where = "\n                  AND ".join(conditions)
    query = text(f"""
                SELECT id, raw_path, processed_path,
                       raw_size_bytes + processed_size_bytes, started_at
                FROM recordings
                WHERE {where}
                ORDER BY started_at ASC, id ASC
                LIMIT :batch
            """)
    return query, params


async def find_deletable(
    session: AsyncSession,
    mode: RetentionMode,
    batch_size: int,
    cloud_sync_active: bool,
    analyzers: Sequence[str] = (),
    after: tuple[int, str] | None = None,
) -> list[DeletableRecording]:
    """Query recordings eligible for deletion in the given mode.

    Args:
        session: Active async DB session.
        mode: Current retention mode.
        batch_size: Maximum rows to return.
        cloud_sync_active: Whether Cloud Sync is enabled.
        analyzers: The analyzers switched on; Housekeeping deletes only
            recordings all of them are finished with.  Empty: no condition.
        after: ``(started_at, id)`` of the last row of the previous batch;
            the batch continues behind it.

    Returns:
        The recordings, sorted oldest first.
    """
    if mode == RetentionMode.IDLE:
        return []
    query, params = _deletable_query(mode, cloud_sync_active, analyzers, after=after is not None)
    params["batch"] = batch_size
    if after is not None:
        params["after_started_at"], params["after_id"] = after
    result = await session.execute(query, params)
    return [
        DeletableRecording(str(row[0]), row[1], row[2], int(row[3] or 0), _epoch_us(row[4]))
        for row in result.fetchall()
    ]


def _epoch_us(value: object) -> int:
    """Return a ``started_at`` read by raw SQL as epoch microseconds."""
    if isinstance(value, datetime):
        return to_epoch_us(value)
    return int(value) if isinstance(value, int | float | str) else 0


def _unlink_recording_files(recordings_dir: Path, raw_path: str, processed_path: str | None) -> int:
    """Remove a recording's raw and processed file; blocking, run in a thread.

    A file that is already gone counts as removed.  A stored path that
    leaves the recordings directory is not touched.

    Raises:
        OSError: A file exists but could not be removed.
    """
    removed = 0
    root = recordings_dir.resolve()
    for rel_path in filter(None, (raw_path, processed_path)):
        full = recordings_dir / rel_path
        if not full.resolve().is_relative_to(root):
            log.warning("janitor.path_outside_workspace", path=rel_path)
            continue
        try:
            full.unlink()
            removed += 1
        except FileNotFoundError:
            pass  # Already deleted, considered success
    return removed


async def delete_files(
    recordings_dir: Path,
    raw_path: str,
    processed_path: str | None,
) -> int:
    """Physically delete raw and processed WAV files from disk.

    Args:
        recordings_dir: Root of the Recorder workspace.
        raw_path: Relative path to raw WAV.
        processed_path: Relative path to processed WAV (``None`` for raw-only microphones).

    Returns:
        Number of files actually removed.
    """
    return await asyncio.to_thread(
        _unlink_recording_files, recordings_dir, raw_path, processed_path
    )


class _Clip(NamedTuple):
    """A detection's clip, as raw SQL returns it."""

    detection_id: str
    recording_id: str
    analyzer: str
    clip_path: str


async def _find_clips(session: AsyncSession, recording_ids: list[str]) -> list[_Clip]:
    """Read the clips of ``recording_ids``; the transaction ends before returning."""
    if not recording_ids:
        return []
    result = await session.execute(
        text("""
            SELECT id, recording_id, analyzer, clip_path
            FROM detections
            WHERE recording_id IN :ids AND clip_path IS NOT NULL
        """).bindparams(bindparam("ids", expanding=True)),
        {"ids": recording_ids},
    )
    clips = [_Clip(str(row[0]), str(row[1]), row[2], row[3]) for row in result.fetchall()]
    await session.rollback()
    return clips


def _unlink_clips(
    workspace_root: Path, clips: list[_Clip]
) -> tuple[list[str], list[tuple[_Clip, OSError]]]:
    """Remove clip files; blocking, run in a thread.

    A clip lies at ``{workspace_root}/{analyzer}/{clip_path}``.  A clip that
    is already gone counts as removed.  A path outside its own analyzer's
    workspace is refused (:func:`~silvasonic.processor.clips.resolve_clip`):
    nothing is unlinked, the row keeps its ``clip_path``, and the refusal is
    logged and returned as a failure.

    Returns:
        The detection ids whose clip is gone, and the clips that could not
        be removed with their error.
    """
    removed: list[str] = []
    failed: list[tuple[_Clip, OSError]] = []
    for clip in clips:
        full_path = resolve_clip(workspace_root, clip.analyzer, clip.clip_path)
        if full_path is None:
            log.warning(
                "janitor.clip_outside_workspace",
                detection_id=clip.detection_id,
                analyzer=clip.analyzer,
                clip_path=clip.clip_path,
            )
            failed.append((clip, PermissionError("clip path outside its analyzer's workspace")))
            continue
        try:
            full_path.unlink()
            removed.append(clip.detection_id)
        except FileNotFoundError:
            # File already missing, safe to nullify in DB
            removed.append(clip.detection_id)
        except OSError as exc:
            failed.append((clip, exc))
    return removed, failed


async def _book_deletions(
    session: AsyncSession, recording_ids: list[str], detection_ids: list[str]
) -> None:
    """Soft-delete ``recording_ids`` and clear the removed clips in one short transaction."""
    if recording_ids:
        await session.execute(
            text(
                "UPDATE recordings SET deleted_at = :now, deletion_reason = :reason "
                "WHERE id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": recording_ids, "now": datetime.now(UTC), "reason": DELETION_REASON_RETENTION},
        )
    if detection_ids:
        await session.execute(
            text("UPDATE detections SET clip_path = NULL WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": detection_ids},
        )
    await session.commit()


async def soft_delete(
    session: AsyncSession,
    recording_id: uuid.UUID | str,
) -> None:
    """Mark a recording as locally deleted in the database.

    The row is preserved for historical inventory — only ``deleted_at``
    and ``deletion_reason = 'retention'`` are set (Soft Delete pattern).
    """
    await session.execute(
        text("UPDATE recordings SET deleted_at = :now, deletion_reason = :reason WHERE id = :id"),
        {"id": recording_id, "now": datetime.now(UTC), "reason": DELETION_REASON_RETENTION},
    )


#: Most batches of ``cleanup_batch_files`` segments one filesystem fallback
#: run picks from the oldest files, and so may delete.  The walk keeps only
#: that many files in memory, whatever the size of the tree.
FALLBACK_MAX_BATCHES = 20


class _SegmentFile(NamedTuple):
    """A finished segment file the filesystem fallback found."""

    mtime: float
    size: int
    workspace: str
    stem: str


@dataclass
class FallbackOutcome:
    """What one run of the Panic filesystem fallback did."""

    #: Segments deleted (raw and processed of one segment count once).
    segments: int = 0
    #: Bytes the deleted files took.
    bytes_freed: int = 0
    #: The deleted files, relative to the recordings directory, oldest first.
    deleted_paths: list[str] = field(default_factory=list)


def _finished_segment_files(
    recordings_dir: Path,
    streams_of: dict[str, list[Path]],
    totals: list[int],
    *,
    on_progress: Callable[[], None] | None = None,
) -> Iterator[_SegmentFile]:
    """Yield every finished segment file, ``{workspace}/data/{stream}/*.{flac,wav}``.

    One ``scandir`` per directory, one ``lstat`` per file.  A stream
    directory that resolves outside ``recordings_dir`` (a symlink) is
    skipped once, as a whole; a file that is a symlink is skipped.  The
    stream directories found are recorded in ``streams_of`` per workspace,
    and the bytes of all files found are added to ``totals[0]``.  When
    ``on_progress`` is supplied, it is invoked periodically while the walk
    advances so a slow cold-cache Panic walk keeps maintenance liveness green.
    """
    last_progress = time.monotonic()

    def _maybe_touch() -> None:
        nonlocal last_progress
        if on_progress is None:
            return
        now = time.monotonic()
        if now - last_progress >= 0.1:
            on_progress()
            last_progress = now

    root = recordings_dir.resolve()
    try:
        with os.scandir(recordings_dir) as listing:
            workspaces = [entry for entry in listing if entry.is_dir()]
    except OSError:
        return
    for workspace in workspaces:
        _maybe_touch()
        try:
            with os.scandir(Path(workspace.path) / "data") as listing:
                streams = [Path(entry.path) for entry in listing if entry.is_dir()]
        except OSError:
            continue
        for stream_dir in streams:
            try:
                if not stream_dir.resolve().is_relative_to(root):
                    log.warning(
                        "janitor.path_outside_workspace",
                        path=str(stream_dir.relative_to(recordings_dir)),
                    )
                    continue
                entries = os.scandir(stream_dir)
            except OSError:
                continue
            streams_of.setdefault(workspace.name, []).append(stream_dir)
            with entries:
                for entry in entries:
                    _maybe_touch()
                    if entry.name.endswith(".flac"):
                        stem = entry.name[:-5]
                    elif entry.name.endswith(".wav"):
                        stem = entry.name[:-4]
                    else:
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    totals[0] += stat.st_size
                    yield _SegmentFile(stat.st_mtime, stat.st_size, workspace.name, stem)


def _unlink_segment(
    recordings_dir: Path, stream_dirs: list[Path], stem: str, outcome: FallbackOutcome
) -> None:
    """Remove every stream file of one segment and add what went to ``outcome``."""
    removed = False
    for stream_dir in stream_dirs:
        for ext in (".flac", ".wav"):
            path = stream_dir / f"{stem}{ext}"
            try:
                size = path.lstat().st_size
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                log.exception(
                    "janitor.panic_fallback_error", file=str(path.relative_to(recordings_dir))
                )
                continue
            removed = True
            outcome.bytes_freed += size
            outcome.deleted_paths.append(str(path.relative_to(recordings_dir)))
            log.debug("janitor.panic_fallback_deleted", file=outcome.deleted_paths[-1])
    outcome.segments += removed


def _filesystem_fallback_sync(
    recordings_dir: Path,
    batch_size: int,
    *,
    reason: str,
    stop_below_percent: float | None,
    time_budget_s: float,
    on_progress: Callable[[], None] | None = None,
) -> FallbackOutcome:
    """The Panic filesystem fallback, blocking; see :func:`filesystem_fallback`."""
    streams_of: dict[str, list[Path]] = {}
    totals = [0]
    walk_iter = (
        _finished_segment_files(recordings_dir, streams_of, totals, on_progress=on_progress)
        if on_progress is not None
        else _finished_segment_files(recordings_dir, streams_of, totals)
    )
    files = heapq.nsmallest(
        batch_size * FALLBACK_MAX_BATCHES * 2,
        walk_iter,
        key=lambda f: f.mtime,
    )
    if on_progress is not None:
        on_progress()
    # One entry per segment, the oldest first by the older of its files
    segments: dict[tuple[str, str], None] = {}
    for f in files:
        segments.setdefault((f.workspace, f.stem), None)
    order = list(segments)

    outcome = FallbackOutcome()
    if not order:
        return outcome
    usage = shutil.disk_usage(recordings_dir)
    writable = writable_bytes(usage)
    if stop_below_percent is not None:
        needed = usage.used - writable * stop_below_percent / 100
        if needed <= 0:
            return outcome  # below the threshold by now (late freeing caught up)
        if totals[0] < needed:
            # Deleting every segment would not get below the threshold: the
            # disk is full of something else, and deleting the newest
            # segments before they are indexed would lose them for nothing.
            log.critical(
                "janitor.disk_full_not_by_recordings",
                reason=reason,
                segment_bytes=totals[0],
                needed_bytes=int(needed),
                detail="Finished segments cannot free enough space; nothing deleted.",
            )
            return outcome

    # The budget bounds deleting, not the walk, and the first batch always runs
    deadline = time.monotonic() + time_budget_s
    for first in range(0, len(order), batch_size):
        for workspace, stem in order[first : first + batch_size]:
            _unlink_segment(recordings_dir, streams_of.get(workspace, []), stem, outcome)
        if on_progress is not None:
            on_progress()
        if stop_below_percent is None:
            break  # one batch
        measured = used_percent(shutil.disk_usage(recordings_dir))
        estimated = (usage.used - outcome.bytes_freed) * 100.0 / max(writable, 1)
        if min(measured, estimated) < stop_below_percent:
            break
        if time.monotonic() >= deadline:
            log.warning(
                "janitor.cycle_budget_used",
                mode=RetentionMode.PANIC.value,
                recordings_deleted=outcome.segments,
                time_budget_s=time_budget_s,
                filesystem_fallback=reason,
            )
            break
    return outcome


async def filesystem_fallback(
    recordings_dir: Path,
    batch_size: int,
    *,
    reason: str = FALLBACK_DB_UNAVAILABLE,
    stop_below_percent: float | None = None,
    time_budget_s: float = CYCLE_TIME_BUDGET_S,
    on_progress: Callable[[], None] | None = None,
) -> FallbackOutcome:
    """Blind cleanup by mtime, past the database.

    Deletes the oldest finished segments across all microphone workspaces,
    sorted by modification time, raw and processed of one segment together.
    This is the last resort of Panic mode when the database is unusable
    (``FALLBACK_DB_UNAVAILABLE``) or has no deletable recording left while
    the disk stays full (``FALLBACK_NO_DELETABLE_ROWS``).

    Only ``{recordings_dir}/{workspace}/data/{stream}/*.{flac,wav}`` is touched: a
    finished segment.  The segment the Recorder is currently writing lies in
    ``{workspace}/.buffer/{stream}/`` until the Recorder promotes it atomically
    to ``data/``, so it is never a candidate.  A directory that resolves outside
    ``recordings_dir`` (a symlink) and a file that is a symlink are skipped.

    The walk keeps the ``2 * batch_size * FALLBACK_MAX_BATCHES`` oldest
    files.  Without ``stop_below_percent`` one batch is deleted.  With it,
    batch after batch until the disk, measured and estimated from the bytes
    freed, is below that threshold, the candidates are used up, or
    ``time_budget_s`` has passed; the budget starts once the candidates are
    chosen and is checked after each batch, so the first batch always runs.
    Should all finished segments together be too few to get below the
    threshold, the disk is full of something else: nothing is deleted, and
    ``janitor.disk_full_not_by_recordings`` is logged.

    Args:
        recordings_dir: Root of the Recorder workspace.
        batch_size: Segments per batch.
        reason: Why the fallback runs, logged when nothing can be deleted.
        stop_below_percent: Disk usage to delete down to; ``None`` deletes one batch.
        time_budget_s: Longest the deleting may take after the first batch.
        on_progress: Optional callback invoked during the walk and after each batch.
    """
    return await asyncio.to_thread(
        _filesystem_fallback_sync,
        recordings_dir,
        batch_size,
        reason=reason,
        stop_below_percent=stop_below_percent,
        time_budget_s=time_budget_s,
        on_progress=on_progress,
    )


#: Paths booked per statement after a filesystem fallback run.
_BOOKING_CHUNK = 500


def _rows_without_files(
    recordings_dir: Path, rows: Sequence[tuple[str, str, str | None]]
) -> list[str]:
    """The ids of ``rows`` none of whose files is on disk; blocking, run in a thread."""
    return [
        recording_id
        for recording_id, raw_path, processed_path in rows
        if not any(
            os.path.lexists(recordings_dir / rel_path)
            for rel_path in (raw_path, processed_path)
            if rel_path
        )
    ]


async def book_fallback_deletions(
    recordings_dir: Path,
    paths: Sequence[str],
    *,
    on_progress: Callable[[], None] | None = None,
) -> int:
    """Book the recordings whose files the filesystem fallback removed.

    A deleted file may have a row: the Indexer booked it after the empty
    query, or the database was unusable for a moment.  Left live, such a row
    would wait at the head of the upload queue with its file gone, and only
    the next Panic pass or the Reconciliation Audit would book it.

    A row counts when its raw or processed path is among ``paths``, and is
    booked only once none of its files is on disk: should one file of the
    pair have resisted the unlink, the row stays live, and the next Panic
    pass handles it by the database's rule (an error while the file stays).
    A booked row ends like any deletion of the retention
    (:func:`_remove_clips_and_book`): its analyzer clips are removed and
    cleared, and it gets ``deletion_reason = 'retention'``.

    Returns:
        The rows booked.

    Raises:
        SQLAlchemyError: The database could not be read or written.
    """
    from silvasonic.core.database.session import get_session

    booked = 0
    query = text(
        "SELECT id, raw_path, processed_path FROM recordings "
        "WHERE deleted_at IS NULL AND (raw_path IN :paths OR processed_path IN :paths)"
    ).bindparams(bindparam("paths", expanding=True))
    async with get_session() as session:
        for first in range(0, len(paths), _BOOKING_CHUNK):
            if on_progress is not None:
                on_progress()
            chunk = list(paths[first : first + _BOOKING_CHUNK])
            rows = [
                (str(row[0]), row[1], row[2])
                for row in (await session.execute(query, {"paths": chunk})).fetchall()
            ]
            await session.rollback()  # no transaction open while touching files
            gone = await asyncio.to_thread(_rows_without_files, recordings_dir, rows)
            if not gone:
                continue
            clips = await _find_clips(session, gone)
            failed = await _remove_clips_and_book(session, recordings_dir, gone, clips)
            for clip, exc in failed:
                log.error(
                    "janitor.delete_error",
                    recording_id=clip.recording_id,
                    error=f"clip {clip.clip_path}: {exc!r}",
                )
            booked += len(gone)
    return booked


async def panic_filesystem_fallback(
    recordings_dir: Path,
    batch_size: int,
    *,
    reason: str = FALLBACK_DB_UNAVAILABLE,
    stop_below_percent: float | None = None,
    time_budget_s: float = CYCLE_TIME_BUDGET_S,
) -> int:
    """Run :func:`filesystem_fallback` and return the number of segments deleted."""
    outcome = await filesystem_fallback(
        recordings_dir,
        batch_size,
        reason=reason,
        stop_below_percent=stop_below_percent,
        time_budget_s=time_budget_s,
    )
    return outcome.segments


async def _remove_clips_and_book(
    session: AsyncSession,
    recordings_dir: Path,
    recording_ids: list[str],
    clips: list[_Clip],
) -> list[tuple[_Clip, OSError]]:
    """End a deletion of the retention: remove the clips, then book both.

    ``recording_ids`` are recordings whose audio files are gone; ``clips``
    were read before (:func:`_find_clips`), with that transaction ended.
    Their clips are removed with no transaction open (ADR-0037), then the
    recordings are soft-deleted and the removed clips cleared in one short
    transaction (:func:`_book_deletions`).  The database pass
    (:func:`_delete_batch`) and the filesystem fallback's booking
    (:func:`book_fallback_deletions`) both end here, so a booked recording
    never keeps its clips.

    Returns:
        The clips that could not be removed, with their error; their rows
        keep ``clip_path``, their recordings are booked all the same.
    """
    wanted = set(recording_ids)
    cleared, failed = await asyncio.to_thread(
        _unlink_clips,
        recordings_dir.parent,
        [clip for clip in clips if clip.recording_id in wanted],
    )
    await _book_deletions(session, recording_ids, cleared)
    return failed


async def _delete_batch(
    session: AsyncSession,
    recordings_dir: Path,
    rows: list[DeletableRecording],
    result: JanitorResult,
    stats: JanitorStats | None,
) -> list[DeletableRecording]:
    """Delete one batch of recordings and book it; return the recordings deleted.

    1. Read the clips of the batch, then end that transaction.
    2. Remove the audio files with no transaction open (ADR-0037).
    3. For each recording whose files are gone, remove its clips and book
       both (:func:`_remove_clips_and_book`).

    A recording whose files cannot be removed stays as it is and counts as
    an error; it never holds up the others.  A clip that cannot be removed
    counts as an error, but its recording is deleted all the same.  Should the
    final transaction fail, the files are already gone: the next cycle finds
    the same rows, counts the missing files as removed and books them.
    """
    clips = await _find_clips(session, [row.id for row in rows])

    def _unlink_batch() -> tuple[
        list[DeletableRecording], list[tuple[DeletableRecording, OSError]]
    ]:
        removed: list[DeletableRecording] = []
        failed: list[tuple[DeletableRecording, OSError]] = []
        for row in rows:
            try:
                _unlink_recording_files(recordings_dir, row.raw_path, row.processed_path)
                removed.append(row)
            except OSError as exc:
                failed.append((row, exc))
        return removed, failed

    removed, failed = await asyncio.to_thread(_unlink_batch)
    failed_clips = await _remove_clips_and_book(
        session, recordings_dir, [row.id for row in removed], clips
    )

    paths = {row.id: row.processed_path or row.raw_path for row in rows}
    failures = [(row.id, repr(exc)) for row, exc in failed]
    failures += [
        (clip.recording_id, f"clip {clip.clip_path}: {exc!r}") for clip, exc in failed_clips
    ]
    for recording_id, error in failures:
        result.errors += 1
        result.error_details.append(paths[recording_id])
        if stats:
            stats.record_error(recording_id, paths[recording_id], error=error)
        else:
            log.error(
                "janitor.delete_error",
                recording_id=recording_id,
                processed_path=paths[recording_id],
                error=error,
            )

    result.recordings_deleted += len(removed)
    for row in removed:
        if stats:
            stats.record_deleted(
                recording_id=row.id,
                processed_path=row.processed_path,
                mode=result.mode.value,
                cloud_sync_fallback=result.cloud_sync_fallback,
            )
        else:
            log.info(
                "janitor.deleted",
                recording_id=row.id,
                processed_path=row.processed_path,
                mode=result.mode.value,
                cloud_sync_fallback=result.cloud_sync_fallback,
            )
    return removed


async def _delete_in_batches(
    session: AsyncSession,
    recordings_dir: Path,
    settings: StorageSettings,
    result: JanitorResult,
    stats: JanitorStats | None,
    *,
    cloud_sync_active: bool,
    analyzers: Sequence[str],
    time_budget_s: float,
    on_progress: Callable[[], None] | None = None,
) -> None:
    """Delete batches of ``cleanup_batch_files`` recordings, oldest first.

    Housekeeping deletes up to ``cleanup_batch_files`` recordings per cycle;
    a recording that fails does not count towards that.  Defensive and Panic
    must free space faster than recording fills it: they go on batch after
    batch, with a short pause for other writers in between, while the disk
    stays at or above the Defensive threshold.  After each batch the usage
    is measured again and also estimated from the sizes of the recordings
    deleted, whichever is lower: a file system that frees blocks late (btrfs)
    must not make the Janitor delete more than needed.  Should the usage fall
    from Panic into Defensive, the cycle goes on under Defensive's rules.

    A batch continues behind the last row of the previous one, so rows that
    failed are not read again in the same cycle.
    """
    mode = result.mode
    batch_size = settings.cleanup_batch_files
    deadline = time.monotonic() + time_budget_s
    writable = 0  # measured once, when the first batch is booked
    after: tuple[int, str] | None = None

    while True:
        if on_progress is not None:
            on_progress()
        limit = batch_size
        if result.mode == RetentionMode.HOUSEKEEPING:
            limit = batch_size - result.recordings_deleted
        rows = await find_deletable(session, mode, limit, cloud_sync_active, analyzers, after=after)
        # Release the read transaction before touching files (ADR-0037).
        # Nothing was written.
        await session.rollback()
        if not rows:
            # Only Panic's rules see every live row; Defensive's leave unsettled ones
            result.rows_exhausted = mode == RetentionMode.PANIC
            return
        removed = await _delete_batch(session, recordings_dir, rows, result, stats)
        result.batches += 1
        result.bytes_freed += sum(row.size_bytes for row in removed)
        after = (rows[-1].started_at_us, rows[-1].id)
        if not removed:
            # Not one recording of the batch could be removed: the workspace
            # is not writable.  The next cycle tries again.
            return

        if len(rows) < limit:
            result.rows_exhausted = mode == RetentionMode.PANIC
            return  # nothing deletable left
        if result.mode == RetentionMode.HOUSEKEEPING:
            if result.recordings_deleted >= batch_size:
                return
        else:
            writable = writable or await get_disk_writable(recordings_dir)
            measured = await get_disk_usage(recordings_dir)
            estimated = result.disk_usage_percent - result.bytes_freed * 100.0 / max(writable, 1)
            now_mode = evaluate_mode(min(measured, estimated), settings)
            if now_mode not in (RetentionMode.DEFENSIVE, RetentionMode.PANIC):
                return
            if now_mode != mode:
                # Defensive's rules differ: start again from the oldest row
                mode, after = now_mode, None
        if time.monotonic() >= deadline:
            log.warning(
                "janitor.cycle_budget_used",
                mode=mode.value,
                recordings_deleted=result.recordings_deleted,
                time_budget_s=time_budget_s,
            )
            return
        await asyncio.sleep(BATCH_PAUSE_S)


async def _rollback_quietly(session: AsyncSession) -> None:
    """End a failed transaction; a second failure there changes nothing."""
    try:
        await session.rollback()
    except Exception:
        log.debug("janitor.rollback_failed", exc_info=True)


async def run_cleanup(
    session: AsyncSession,
    recordings_dir: Path,
    settings: StorageSettings,
    mode: RetentionMode | None = None,
    disk_pct: float | None = None,
    stats: JanitorStats | None = None,
    *,
    time_budget_s: float = CYCLE_TIME_BUDGET_S,
    on_progress: Callable[[], None] | None = None,
) -> JanitorResult:
    """Execute one Janitor cleanup cycle.

    1. Measure disk usage.
    2. Evaluate retention mode.
    3. Find deletable recordings (DB query).
    4. Physically delete files with no transaction open, then soft-delete
       them in one short transaction (:func:`_delete_batch`).
    5. Housekeeping stops after ``cleanup_batch_files`` recordings.
       Defensive and Panic go on batch after batch until the disk is below
       their threshold, nothing deletable is left or ``time_budget_s`` has
       passed (:func:`_delete_in_batches`).

    A database error ends the cycle: it is logged, counted and named in
    ``JanitorResult.error``; batches booked before it stay booked.  In Panic
    mode :func:`run_cleanup_safe` then falls back to the file system.

    Args:
        session: Database session
        recordings_dir: Root directory for recordings
        settings: Active StorageSettings with thresholds and batch size
        mode: Optional pre-evaluated retention mode
        disk_pct: Optional pre-evaluated disk usage percentage
        stats: Two-Phase Logging stats object.
        time_budget_s: Longest a Defensive or Panic cycle keeps deleting.
        on_progress: Optional callback invoked on each retention batch.

    Returns:
        JanitorResult with mode, deletions, and error counts.
    """
    if disk_pct is None:
        disk_pct = await get_disk_usage(recordings_dir)
    if mode is None:
        mode = evaluate_mode(disk_pct, settings)

    result = JanitorResult(mode=mode, disk_usage_percent=disk_pct)

    if mode == RetentionMode.IDLE:
        return result

    log.info(
        "janitor.cycle_start",
        mode=mode.value,
        disk_usage_percent=round(disk_pct, 1),
        batch_size=settings.cleanup_batch_files,
    )

    try:
        # Check Cloud Sync availability (for Housekeeping/Defensive fallback)
        cloud_sync_active = await is_cloud_sync_enabled(session)
        if mode in (RetentionMode.HOUSEKEEPING, RetentionMode.DEFENSIVE):
            result.cloud_sync_fallback = not cloud_sync_active
            _log_cloud_sync_fallback(result.cloud_sync_fallback, mode)

        # Check analyzer availability (for the Housekeeping Analysis-Fallback)
        analyzers: list[str] = []
        if mode == RetentionMode.HOUSEKEEPING:
            analyzers = await enabled_analyzers(session)
            result.analysis_fallback = not analyzers
            _log_analysis_fallback(result.analysis_fallback)

        await _delete_in_batches(
            session,
            recordings_dir,
            settings,
            result,
            stats,
            cloud_sync_active=cloud_sync_active,
            analyzers=analyzers,
            time_budget_s=time_budget_s,
            on_progress=on_progress,
        )
    except SQLAlchemyError as exc:
        await _rollback_quietly(session)
        result.errors += 1
        result.error = type(exc).__name__
        log.error(
            "janitor.db_error",
            mode=mode.value,
            error_type=result.error,
            recordings_deleted=result.recordings_deleted,
            detail="Database error during cleanup; the cycle ends, booked batches stay.",
            exc_info=True,
        )

    log.info(
        "janitor.cycle_complete",
        mode=mode.value,
        recordings_deleted=result.recordings_deleted,
        batches=result.batches,
        bytes_freed=result.bytes_freed,
        errors=result.errors,
        disk_usage_percent=round(disk_pct, 1),
        cloud_sync_fallback=result.cloud_sync_fallback,
        analysis_fallback=result.analysis_fallback,
    )

    return result


def filesystem_fallback_reason(
    result: JanitorResult, settings: StorageSettings, disk_pct_after: float
) -> str | None:
    """Why the Panic filesystem fallback must run after this cycle, or ``None``.

    Only in Panic mode, and only when the database could not free space:

    - ``FALLBACK_DB_UNAVAILABLE``: the cycle ended with a database error
      before one recording was deleted.
    - ``FALLBACK_NO_DELETABLE_ROWS``: the database worked, its pass deleted
      what it could and ran out of deletable recordings
      (``JanitorResult.rows_exhausted``), and the disk is still at or above
      ``emergency_percent`` (``disk_pct_after``).  What fills it is not
      indexed: a stopped Indexer, or one workspace it does not index, must
      not leave the Recorder a full disk, however many recordings of the
      other microphones it still indexes.

    A Panic pass that still had rows when its budget ran out needs no
    fallback: the next cycle comes back for more.

    Args:
        result: The finished cycle.
        settings: Storage settings with the emergency threshold.
        disk_pct_after: Disk usage measured after the cycle.
    """
    if result.mode != RetentionMode.PANIC:
        return None
    if result.error is not None:
        return FALLBACK_DB_UNAVAILABLE if result.recordings_deleted == 0 else None
    if result.rows_exhausted and disk_pct_after >= settings.emergency_percent:
        return FALLBACK_NO_DELETABLE_ROWS
    return None


async def run_cleanup_safe(
    recordings_dir: Path,
    settings: StorageSettings,
    stats: JanitorStats | None = None,
    *,
    time_budget_s: float = CYCLE_TIME_BUDGET_S,
    on_progress: Callable[[], None] | None = None,
) -> JanitorResult:
    """Top-level entry point with DB-failure protection.

    Runs :func:`run_cleanup` and reports every failure: the result counts
    it in ``errors`` and names its type in ``error``, so the Janitor's
    health turns red.  In **Panic** mode, if the database could not free
    space (:func:`filesystem_fallback_reason`), falls back to
    filesystem-based blind cleanup and names why in
    ``JanitorResult.filesystem_fallback``.  In non-Panic modes a failed
    cycle is skipped (no data loss risk).

    Args:
        recordings_dir: Root directory path
        settings: Active configuration
        stats: Two-Phase Logging stats object.
        time_budget_s: Longest a Defensive or Panic cycle keeps deleting; the
            filesystem fallback has a budget of its own of the same length.
        on_progress: Optional callback invoked on each retention or fallback batch.

    Returns:
        JanitorResult.
    """
    from silvasonic.core.database.session import get_session

    disk_pct = await get_disk_usage(recordings_dir)
    mode = evaluate_mode(disk_pct, settings)

    if mode == RetentionMode.IDLE:
        return JanitorResult(mode=mode, disk_usage_percent=disk_pct)

    try:
        async with get_session() as session:
            result = await run_cleanup(
                session,
                recordings_dir,
                settings,
                mode=mode,
                disk_pct=disk_pct,
                stats=stats,
                time_budget_s=time_budget_s,
                on_progress=on_progress,
            )
    except Exception as exc:
        log.error(
            "janitor.cycle_failed",
            mode=mode.value,
            disk_usage_percent=round(disk_pct, 1),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        result = JanitorResult(
            mode=mode, disk_usage_percent=disk_pct, errors=1, error=type(exc).__name__
        )

    disk_pct_after = disk_pct
    if mode == RetentionMode.PANIC and result.error is None and result.rows_exhausted:
        disk_pct_after = await get_disk_usage(recordings_dir)
    reason = filesystem_fallback_reason(result, settings, disk_pct_after)

    if reason == FALLBACK_DB_UNAVAILABLE:
        log.critical(
            "janitor.db_unavailable_panic_fallback",
            reason=reason,
            disk_usage_percent=round(disk_pct, 1),
            error_type=result.error,
            detail="Database unusable during PANIC — falling back to mtime cleanup.",
        )
    elif reason == FALLBACK_NO_DELETABLE_ROWS:
        log.critical(
            "janitor.no_deletable_rows_panic_fallback",
            reason=reason,
            disk_usage_percent=round(disk_pct_after, 1),
            emergency_percent=settings.emergency_percent,
            recordings_deleted=result.recordings_deleted,
            detail=(
                "The database has no deletable recording left while the disk stays "
                "above the emergency threshold (unindexed files: is the Indexer behind, "
                "or a workspace not indexed?) — falling back to mtime cleanup."
            ),
        )
    if reason is not None:
        result.filesystem_fallback = reason
        outcome = await filesystem_fallback(
            recordings_dir,
            settings.cleanup_batch_files,
            reason=reason,
            stop_below_percent=settings.emergency_percent,
            time_budget_s=time_budget_s,
            on_progress=on_progress,
        )
        result.recordings_deleted += outcome.segments
        result.bytes_freed += outcome.bytes_freed
        rows_booked: int | None = 0
        if outcome.deleted_paths:
            try:
                rows_booked = await book_fallback_deletions(
                    recordings_dir, outcome.deleted_paths, on_progress=on_progress
                )
            except Exception as exc:
                # The next Panic pass or the Reconciliation Audit books them
                rows_booked = None
                log.error(
                    "janitor.fallback_booking_failed",
                    reason=reason,
                    files=len(outcome.deleted_paths),
                    error_type=type(exc).__name__,
                )
        log.warning(
            "janitor.panic_fallback_complete",
            reason=reason,
            segments_deleted=outcome.segments,
            bytes_freed=outcome.bytes_freed,
            rows_booked=rows_booked,
            oldest_file=outcome.deleted_paths[0] if outcome.deleted_paths else None,
            newest_file=outcome.deleted_paths[-1] if outcome.deleted_paths else None,
        )
        return result

    if result.error is None:
        return result

    log.warning(
        "janitor.db_unavailable_skipped",
        mode=mode.value,
        disk_usage_percent=round(disk_pct, 1),
        error_type=result.error,
        detail=f"Cleanup failed during {mode.value}; trying again next cycle (no data loss).",
    )
    return result


# ---------------------------------------------------------------------------
# Closed-day segment journal pruning (Ruling E-3, ADR-0042 §2.10)
# ---------------------------------------------------------------------------

#: Forensic buffer (days) kept before a closed past-day segment journal may be
#: pruned: only journals with ``UTC date < today_utc - 7 days`` are eligible.
JOURNAL_RETENTION_BUFFER_DAYS = 7

#: Maximum ``recordings.raw_path`` parameters sent in one ORM lookup batch.
_JOURNAL_DB_QUERY_CHUNK = 500


@dataclass
class JournalPruneResult:
    """Outcome of a closed-day segment journal pruning pass (Ruling E-3)."""

    pruned: int = 0
    kept_within_buffer: int = 0
    kept_audio_on_disk: int = 0
    kept_unindexed: int = 0
    kept_not_deleted: int = 0
    skipped_foreign: int = 0
    skipped_unreadable: int = 0
    skipped_truncated: int = 0
    errors: int = 0
    pruned_files: list[str] = field(default_factory=list)


#: How often (seconds) an unchanged ``kept_not_deleted`` journal is re-checked
#: against SQLite.  A file modification invalidates the memo immediately.
JOURNAL_DB_RECHECK_INTERVAL_S = 3600.0

#: How often (seconds) an unchanged ``kept_unindexed`` journal is re-checked
#: against SQLite (at most once per 24 h; audio is already gone from disk so
#: unindexed rows will not appear during normal retention).
JOURNAL_UNINDEXED_RECHECK_INTERVAL_S = 86400.0

#: Maximum age (seconds) of the per-workspace audio-date cache before re-listing
#: ``data/{raw,processed}`` even if directory ``mtime_ns`` looks unchanged.
_AUDIO_DATE_CACHE_MAX_AGE_S = 60.0

#: Safety window (nanoseconds) matching ``IndexerState`` for same-tick mtime races.
_AUDIO_DATE_RACY_MTIME_NS = 2_000_000_000

_AUDIO_SUFFIXES = (".flac", ".wav")

_JournalRefusalVerdict = Literal[
    "foreign",
    "unreadable",
    "truncated",
    "kept_unindexed",
    "kept_not_deleted",
]


@dataclass(slots=True)
class _WorkspaceAudioDatesCache:
    """Cached ``YYYY-MM-DD`` dates currently present in ``data/{raw,processed}``."""

    raw_mtime_ns: int | None
    proc_mtime_ns: int | None
    listed_wall_ns: int
    listed_mono: float
    dates: frozenset[str]


@dataclass(slots=True)
class _JournalMemoEntry:
    """Memoized refusal verdict for one unchanged ``journal/`` entry."""

    inode: int
    size: int
    mtime_ns: int
    verdict: _JournalRefusalVerdict
    checked_mono: float
    warned: bool = True


class JournalPruneState:
    """Process-lifetime memo for :func:`prune_closed_journals`.

    Caches workspace audio-date sets by stream-directory ``mtime_ns`` and
    per-file refusal verdicts by ``(inode, size, mtime_ns)`` so unchanged
    kept/refused journals are neither re-parsed nor re-warned on every 60 s
    Janitor cycle.
    """

    def __init__(
        self,
        db_recheck_interval_s: float = JOURNAL_DB_RECHECK_INTERVAL_S,
        unindexed_recheck_interval_s: float = JOURNAL_UNINDEXED_RECHECK_INTERVAL_S,
    ) -> None:
        """Initialize an empty prune memo with the given DB re-check intervals."""
        self.db_recheck_interval_s = db_recheck_interval_s
        self.unindexed_recheck_interval_s = unindexed_recheck_interval_s
        self._dir_audio_dates: dict[str, _WorkspaceAudioDatesCache] = {}
        self._file_memos: dict[tuple[str, str], _JournalMemoEntry] = {}

    def memo_matches(
        self, key: tuple[str, str], st: os.stat_result, now_mono: float
    ) -> _JournalMemoEntry | None:
        """Return an active memo for *key* if *st* is unchanged and still fresh."""
        memo = self._file_memos.get(key)
        if memo is None:
            return None
        if (memo.inode, memo.size, memo.mtime_ns) != (st.st_ino, st.st_size, st.st_mtime_ns):
            return None
        if (
            memo.verdict == "kept_not_deleted"
            and now_mono - memo.checked_mono >= self.db_recheck_interval_s
        ):
            return None
        if (
            memo.verdict == "kept_unindexed"
            and now_mono - memo.checked_mono >= self.unindexed_recheck_interval_s
        ):
            return None
        return memo

    def already_warned(
        self,
        key: tuple[str, str],
        inode: int,
        size: int,
        mtime_ns: int,
        verdict: _JournalRefusalVerdict,
    ) -> bool:
        """Return whether the exact same file identity and refusal already logged."""
        memo = self._file_memos.get(key)
        return (
            memo is not None
            and memo.warned
            and memo.verdict == verdict
            and (memo.inode, memo.size, memo.mtime_ns) == (inode, size, mtime_ns)
        )

    def record_memo(
        self,
        key: tuple[str, str],
        inode: int,
        size: int,
        mtime_ns: int,
        verdict: _JournalRefusalVerdict,
        now_mono: float,
    ) -> None:
        """Store or refresh a refusal memo for *key*."""
        self._file_memos[key] = _JournalMemoEntry(
            inode=inode,
            size=size,
            mtime_ns=mtime_ns,
            verdict=verdict,
            checked_mono=now_mono,
            warned=True,
        )

    def forget(self, key: tuple[str, str]) -> None:
        """Remove a memo entry (for example after the file was pruned)."""
        self._file_memos.pop(key, None)

    def prune_absent(
        self, present_workspaces: set[str], present_keys: set[tuple[str, str]]
    ) -> None:
        """Drop stale entries for removed workspaces or deleted journal files."""
        for stale_ws in list(self._dir_audio_dates.keys() - present_workspaces):
            del self._dir_audio_dates[stale_ws]
        for stale_key in list(self._file_memos.keys() - present_keys):
            del self._file_memos[stale_key]


def _apply_memo_counter(verdict: _JournalRefusalVerdict, result: JournalPruneResult) -> None:
    """Increment the matching ``JournalPruneResult`` counter for a memoized verdict."""
    if verdict == "foreign":
        result.skipped_foreign += 1
    elif verdict == "unreadable":
        result.skipped_unreadable += 1
    elif verdict == "truncated":
        result.skipped_truncated += 1
    elif verdict == "kept_unindexed":
        result.kept_unindexed += 1
    elif verdict == "kept_not_deleted":
        result.kept_not_deleted += 1


def _dir_mtime_ns(path: Path) -> int | None:
    """Return directory ``st_mtime_ns``, or ``None`` if absent or unreadable."""
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _workspace_audio_dates(
    workspace: str,
    ws_path: Path,
    state: JournalPruneState | None,
    now_mono: float,
) -> frozenset[str]:
    """Return ``YYYY-MM-DD`` date prefixes of audio files currently in ``data/{raw,processed}``.

    Used as a cheap O(1)-per-day short-circuit before reading or parsing closed
    journals whose day still has audio on disk.  Cached by stream-directory
    ``mtime_ns`` when *state* is provided.
    """
    raw_dir = ws_path / "data" / "raw"
    proc_dir = ws_path / "data" / "processed"
    raw_mtime_ns = _dir_mtime_ns(raw_dir)
    proc_mtime_ns = _dir_mtime_ns(proc_dir)

    if state is not None:
        cached = state._dir_audio_dates.get(workspace)
        if (
            cached is not None
            and cached.raw_mtime_ns == raw_mtime_ns
            and cached.proc_mtime_ns == proc_mtime_ns
            and now_mono - cached.listed_mono < _AUDIO_DATE_CACHE_MAX_AGE_S
            and (
                raw_mtime_ns is None
                or cached.listed_wall_ns - raw_mtime_ns >= _AUDIO_DATE_RACY_MTIME_NS
            )
            and (
                proc_mtime_ns is None
                or cached.listed_wall_ns - proc_mtime_ns >= _AUDIO_DATE_RACY_MTIME_NS
            )
        ):
            return cached.dates

    listed_wall_ns = time.time_ns()
    dates: set[str] = set()
    for stream_dir in (raw_dir, proc_dir):
        try:
            with os.scandir(stream_dir) as listing:
                for entry in listing:
                    name = entry.name
                    if len(name) >= 10 and name.endswith(_AUDIO_SUFFIXES):
                        dates.add(name[:10])
        except OSError:
            continue

    frozen = frozenset(dates)
    if state is not None:
        state._dir_audio_dates[workspace] = _WorkspaceAudioDatesCache(
            raw_mtime_ns=raw_mtime_ns,
            proc_mtime_ns=proc_mtime_ns,
            listed_wall_ns=listed_wall_ns,
            listed_mono=now_mono,
            dates=frozen,
        )
    return frozen


@dataclass(frozen=True, slots=True)
class _JournalFileRef:
    """Lightweight stat snapshot of one past-day journal file awaiting inspection."""

    workspace: str
    filename: str
    path: Path
    rel_path: str
    inode: int
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class _JournalCandidate:
    """A single past-day journal file that passed local safety, parse, and disk checks."""

    workspace: str
    filename: str
    path: Path
    rel_path: str
    inode: int
    size: int
    mtime_ns: int
    raw_paths: tuple[str, ...]
    processed_paths: tuple[str, ...]


def _parse_and_check_closed_journal(
    raw: bytes,
    recordings_dir: Path,
    workspace: str,
    filename: str,
    result: JournalPruneResult,
    *,
    on_progress: Callable[[], None] | None = None,
) -> tuple[
    Literal["ok", "kept_audio_on_disk", "truncated", "unreadable"],
    tuple[str, ...],
    tuple[str, ...],
]:
    """Stream-validate a closed journal and short-circuit on the first audio file on disk.

    Decodes one line at a time via ``io.BytesIO`` without allocating a full-file
    UTF-8 copy or ``splitlines()`` list, and discards each ``SegmentJournalEntry``
    immediately after extracting its relative paths.  Any empty, unterminated,
    unreadable, malformed, or unsupported-version file is refused and logged —
    never guessed at, never deleted.
    """
    if len(raw) == 0:
        log.warning(
            "janitor.journal_truncated",
            workspace=workspace,
            file=filename,
            reason="empty_file",
        )
        result.skipped_truncated += 1
        return ("truncated", (), ())
    if not raw.endswith(b"\n"):
        log.warning(
            "janitor.journal_truncated",
            workspace=workspace,
            file=filename,
            reason="missing_trailing_newline",
        )
        result.skipped_truncated += 1
        return ("truncated", (), ())

    raw_paths_set: dict[str, None] = {}
    proc_paths_set: dict[str, None] = {}
    for line_no, raw_line in enumerate(io.BytesIO(raw), start=1):
        if on_progress is not None and line_no % 2048 == 0:
            on_progress()
        try:
            stripped = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error=f"utf8: {exc}",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())
        if not stripped:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error="blank_line",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error=f"json: {exc.msg}",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())
        if not isinstance(data, dict):
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error="expected JSON object",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())

        raw_v = data.get("v", 1)
        if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v < 1:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error=f"invalid version {raw_v!r}",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())
        if raw_v > JOURNAL_SUPPORTED_MAJOR:
            log.warning(
                "janitor.journal_unsupported_version",
                workspace=workspace,
                file=filename,
                line=line_no,
                version=raw_v,
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())

        try:
            entry = SegmentJournalEntry.model_validate(data)
        except ValidationError as exc:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error=str(exc.errors(include_url=False, include_input=False)),
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())

        raw_stem = entry.files.raw.name.rsplit(".", 1)[0]
        if raw_stem != entry.segment:
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error="raw filename stem mismatch",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())
        if (
            entry.files.processed is not None
            and entry.files.processed.name.rsplit(".", 1)[0] != entry.segment
        ):
            log.warning(
                "janitor.journal_unreadable",
                workspace=workspace,
                file=filename,
                line=line_no,
                error="processed filename stem mismatch",
            )
            result.skipped_unreadable += 1
            return ("unreadable", (), ())

        raw_rel = f"{workspace}/data/raw/{entry.files.raw.name}"
        if os.path.lexists(recordings_dir / raw_rel):
            log.debug(
                "janitor.journal_kept_audio_on_disk",
                workspace=workspace,
                file=filename,
                reason="referenced_audio_present",
            )
            result.kept_audio_on_disk += 1
            return ("kept_audio_on_disk", (), ())
        raw_paths_set[raw_rel] = None

        if entry.files.processed is not None:
            proc_rel = f"{workspace}/data/processed/{entry.files.processed.name}"
            if os.path.lexists(recordings_dir / proc_rel):
                log.debug(
                    "janitor.journal_kept_audio_on_disk",
                    workspace=workspace,
                    file=filename,
                    reason="referenced_audio_present",
                )
                result.kept_audio_on_disk += 1
                return ("kept_audio_on_disk", (), ())
            proc_paths_set[proc_rel] = None

    if not raw_paths_set:  # pragma: no cover - non-empty raw with trailing newline has >= 1 line
        log.warning(
            "janitor.journal_truncated",
            workspace=workspace,
            file=filename,
            reason="no_entries",
        )
        result.skipped_truncated += 1
        return ("truncated", (), ())
    return ("ok", tuple(raw_paths_set), tuple(proc_paths_set))


def _discover_prunable_journal_files_sync(
    recordings_dir: Path,
    cutoff_date: date,
    result: JournalPruneResult,
    *,
    state: JournalPruneState | None = None,
    now_mono: float | None = None,
    on_progress: Callable[[], None] | None = None,
) -> list[_JournalFileRef]:
    """Stat-only discovery of closed past-day journals awaiting line validation.

    Holds only lightweight :class:`_JournalFileRef` metadata (~200 B per file)
    — never reads journal contents or accumulates per-segment path tuples.
    """
    refs: list[_JournalFileRef] = []
    if not recordings_dir.exists():
        if state is not None:
            state.prune_absent(set(), set())
        return refs
    root = recordings_dir.resolve()
    scan_mono = time.monotonic() if now_mono is None else now_mono

    try:
        with os.scandir(recordings_dir) as listing:
            workspaces = sorted(
                (entry.name, Path(entry.path)) for entry in listing if entry.is_dir()
            )
    except OSError:
        return refs

    present_workspaces: set[str] = set()
    present_keys: set[tuple[str, str]] = set()

    for workspace, ws_path in workspaces:
        present_workspaces.add(workspace)
        jdir = ws_path / "journal"
        try:
            jdir_lstat = os.lstat(jdir)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("janitor.journal_dir_unreadable", workspace=workspace, error=repr(exc))
            result.skipped_unreadable += 1
            continue

        dir_key = (workspace, "")
        present_keys.add(dir_key)
        if state is not None:
            dir_memo = state.memo_matches(dir_key, jdir_lstat, scan_mono)
            if dir_memo is not None:
                _apply_memo_counter(dir_memo.verdict, result)
                continue

        try:
            jdir_resolved = jdir.resolve()
        except OSError as exc:
            log.warning("janitor.journal_dir_unreadable", workspace=workspace, error=repr(exc))
            result.skipped_unreadable += 1
            if state is not None:
                state.record_memo(
                    dir_key,
                    jdir_lstat.st_ino,
                    jdir_lstat.st_size,
                    jdir_lstat.st_mtime_ns,
                    "unreadable",
                    scan_mono,
                )
            continue
        if stat.S_ISLNK(jdir_lstat.st_mode) or not jdir_resolved.is_relative_to(root):
            log.warning(
                "janitor.journal_outside_workspace",
                workspace=workspace,
                path=str(jdir),
            )
            result.skipped_foreign += 1
            if state is not None:
                state.record_memo(
                    dir_key,
                    jdir_lstat.st_ino,
                    jdir_lstat.st_size,
                    jdir_lstat.st_mtime_ns,
                    "foreign",
                    scan_mono,
                )
            continue
        if not stat.S_ISDIR(jdir_lstat.st_mode):
            log.warning(
                "janitor.journal_foreign_file",
                workspace=workspace,
                file="journal",
                reason="not_a_directory",
            )
            result.skipped_foreign += 1
            if state is not None:
                state.record_memo(
                    dir_key,
                    jdir_lstat.st_ino,
                    jdir_lstat.st_size,
                    jdir_lstat.st_mtime_ns,
                    "foreign",
                    scan_mono,
                )
            continue

        try:
            with os.scandir(jdir) as listing:
                dir_entries = sorted(listing, key=lambda e: e.name)
        except OSError as exc:
            log.warning("janitor.journal_dir_unreadable", workspace=workspace, error=repr(exc))
            result.skipped_unreadable += 1
            continue

        dates_with_audio: frozenset[str] | None = None

        for dirent in dir_entries:
            fname = dirent.name
            jpath = Path(dirent.path)
            entry_key = (workspace, fname)
            present_keys.add(entry_key)

            try:
                lstat = os.lstat(jpath)
            except OSError as exc:
                log.warning(
                    "janitor.journal_unreadable",
                    workspace=workspace,
                    file=fname,
                    error=repr(exc),
                )
                result.skipped_unreadable += 1
                continue

            if state is not None:
                memo = state.memo_matches(entry_key, lstat, scan_mono)
                if memo is not None:
                    _apply_memo_counter(memo.verdict, result)
                    continue

            if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
                log.warning(
                    "janitor.journal_foreign_file",
                    workspace=workspace,
                    file=fname,
                    reason="symlink_or_non_file",
                )
                result.skipped_foreign += 1
                if state is not None:
                    state.record_memo(
                        entry_key,
                        lstat.st_ino,
                        lstat.st_size,
                        lstat.st_mtime_ns,
                        "foreign",
                        scan_mono,
                    )
                continue

            file_date = parse_journal_date(fname)
            if file_date is None:
                log.warning(
                    "janitor.journal_foreign_file",
                    workspace=workspace,
                    file=fname,
                    reason="unexpected_name",
                )
                result.skipped_foreign += 1
                if state is not None:
                    state.record_memo(
                        entry_key,
                        lstat.st_ino,
                        lstat.st_size,
                        lstat.st_mtime_ns,
                        "foreign",
                        scan_mono,
                    )
                continue

            if file_date >= cutoff_date:
                result.kept_within_buffer += 1
                continue

            # Cheap audio-date short-circuit: if any audio file for this UTC day
            # still exists in data/{raw,processed}, skip reading/parsing completely.
            if dates_with_audio is None:
                dates_with_audio = _workspace_audio_dates(workspace, ws_path, state, scan_mono)
                if on_progress is not None:
                    on_progress()
            if file_date.isoformat() in dates_with_audio:
                log.debug(
                    "janitor.journal_kept_audio_on_disk",
                    workspace=workspace,
                    file=fname,
                    reason="audio_present_for_day",
                )
                result.kept_audio_on_disk += 1
                continue

            if on_progress is not None:
                on_progress()
            refs.append(
                _JournalFileRef(
                    workspace=workspace,
                    filename=fname,
                    path=jpath,
                    rel_path=f"{workspace}/journal/{fname}",
                    inode=lstat.st_ino,
                    size=lstat.st_size,
                    mtime_ns=lstat.st_mtime_ns,
                )
            )

    if state is not None:
        state.prune_absent(present_workspaces, present_keys)

    return refs


def _inspect_single_journal_sync(
    recordings_dir: Path,
    ref: _JournalFileRef,
    result: JournalPruneResult,
    *,
    state: JournalPruneState | None = None,
    now_mono: float | None = None,
    on_progress: Callable[[], None] | None = None,
) -> _JournalCandidate | None:
    """Read and validate one closed past-day journal file in O(1)-journal RAM."""
    scan_mono = time.monotonic() if now_mono is None else now_mono
    entry_key = (ref.workspace, ref.filename)
    if on_progress is not None:
        on_progress()
    try:
        raw = ref.path.read_bytes()
    except OSError as exc:
        log.warning(
            "janitor.journal_unreadable",
            workspace=ref.workspace,
            file=ref.filename,
            error=repr(exc),
        )
        result.skipped_unreadable += 1
        if state is not None:
            state.record_memo(
                entry_key,
                ref.inode,
                ref.size,
                ref.mtime_ns,
                "unreadable",
                scan_mono,
            )
        return None

    status, raw_paths, proc_paths = _parse_and_check_closed_journal(
        raw,
        recordings_dir,
        ref.workspace,
        ref.filename,
        result,
        on_progress=on_progress,
    )
    if status in ("truncated", "unreadable"):
        if state is not None:
            state.record_memo(
                entry_key,
                ref.inode,
                ref.size,
                ref.mtime_ns,
                status,
                scan_mono,
            )
        return None
    if status == "kept_audio_on_disk":
        return None

    return _JournalCandidate(
        workspace=ref.workspace,
        filename=ref.filename,
        path=ref.path,
        rel_path=ref.rel_path,
        inode=ref.inode,
        size=ref.size,
        mtime_ns=ref.mtime_ns,
        raw_paths=raw_paths,
        processed_paths=proc_paths,
    )


def _unlink_verified_journals_sync(
    recordings_dir: Path,
    verified: Sequence[_JournalCandidate],
    result: JournalPruneResult,
    *,
    state: JournalPruneState | None = None,
    on_progress: Callable[[], None] | None = None,
) -> None:
    """Re-verify stat identity and audio absence, then unlink ONLY journal files."""
    root = recordings_dir.resolve()
    for cand in verified:
        if on_progress is not None:
            on_progress()
        try:
            lstat = os.lstat(cand.path)
        except FileNotFoundError:
            if state is not None:
                state.forget((cand.workspace, cand.filename))
            continue
        except OSError as exc:
            log.warning(
                "janitor.journal_prune_error",
                workspace=cand.workspace,
                file=cand.filename,
                error=repr(exc),
            )
            result.errors += 1
            continue

        if (
            not stat.S_ISREG(lstat.st_mode)
            or not cand.path.resolve().is_relative_to(root)
            or lstat.st_ino != cand.inode
            or lstat.st_size != cand.size
            or lstat.st_mtime_ns != cand.mtime_ns
        ):
            log.warning(
                "janitor.journal_modified_during_prune",
                workspace=cand.workspace,
                file=cand.filename,
            )
            continue

        if any(os.path.lexists(recordings_dir / rel) for rel in cand.raw_paths) or any(
            os.path.lexists(recordings_dir / rel) for rel in cand.processed_paths
        ):
            log.debug(
                "janitor.journal_kept_audio_on_disk",
                workspace=cand.workspace,
                file=cand.filename,
            )
            result.kept_audio_on_disk += 1
            continue

        try:
            cand.path.unlink()
        except FileNotFoundError:
            if state is not None:
                state.forget((cand.workspace, cand.filename))
            continue
        except OSError as exc:
            log.warning(
                "janitor.journal_prune_error",
                workspace=cand.workspace,
                file=cand.filename,
                error=repr(exc),
            )
            result.errors += 1
            continue

        if state is not None:
            state.forget((cand.workspace, cand.filename))
        result.pruned += 1
        result.pruned_files.append(cand.rel_path)
        log.info(
            "janitor.journal_pruned",
            workspace=cand.workspace,
            file=cand.filename,
            segments=len(cand.raw_paths),
        )


async def _verify_and_prune_single_candidate(
    session: AsyncSession,
    recordings_dir: Path,
    cand: _JournalCandidate,
    result: JournalPruneResult,
    *,
    on_progress: Callable[[], None] | None = None,
    state: JournalPruneState | None = None,
    now_mono: float | None = None,
) -> None:
    """Verify every segment of one candidate is indexed and deleted, then unlink it."""
    check_mono = time.monotonic() if now_mono is None else now_mono
    if on_progress is not None:
        on_progress()
    unindexed = 0
    still_live = 0
    for i in range(0, len(cand.raw_paths), _JOURNAL_DB_QUERY_CHUNK):
        chunk = list(cand.raw_paths[i : i + _JOURNAL_DB_QUERY_CHUNK])
        stmt = select(Recording.raw_path, Recording.deleted_at).where(Recording.raw_path.in_(chunk))
        rows = (await session.execute(stmt)).all()
        chunk_state = {str(raw_path): deleted_at for raw_path, deleted_at in rows}
        for raw_path_str in chunk:
            if raw_path_str not in chunk_state:
                unindexed += 1
            elif chunk_state[raw_path_str] is None:
                still_live += 1
    # End the read transaction before touching disk (ADR-0037).
    await session.rollback()

    entry_key = (cand.workspace, cand.filename)
    if unindexed > 0:
        already = state is not None and state.already_warned(
            entry_key, cand.inode, cand.size, cand.mtime_ns, "kept_unindexed"
        )
        log_fn = log.debug if already else log.warning
        log_fn(
            "janitor.journal_kept_unindexed",
            workspace=cand.workspace,
            file=cand.filename,
            unindexed_segments=unindexed,
        )
        if state is not None:
            state.record_memo(
                entry_key,
                cand.inode,
                cand.size,
                cand.mtime_ns,
                "kept_unindexed",
                check_mono,
            )
        result.kept_unindexed += 1
        return

    if still_live > 0:
        already = state is not None and state.already_warned(
            entry_key, cand.inode, cand.size, cand.mtime_ns, "kept_not_deleted"
        )
        log_fn = log.debug if already else log.info
        log_fn(
            "janitor.journal_kept_not_deleted",
            workspace=cand.workspace,
            file=cand.filename,
            live_segments=still_live,
        )
        if state is not None:
            state.record_memo(
                entry_key,
                cand.inode,
                cand.size,
                cand.mtime_ns,
                "kept_not_deleted",
                check_mono,
            )
        result.kept_not_deleted += 1
        return

    if on_progress is not None:
        on_progress()
    await asyncio.to_thread(
        _unlink_verified_journals_sync,
        recordings_dir,
        (cand,),
        result,
        state=state,
        on_progress=on_progress,
    )


async def prune_closed_journals(
    session: AsyncSession,
    recordings_dir: Path,
    *,
    now: datetime | None = None,
    buffer_days: int = JOURNAL_RETENTION_BUFFER_DAYS,
    on_progress: Callable[[], None] | None = None,
    state: JournalPruneState | None = None,
) -> JournalPruneResult:
    """Prune verified closed past-day segment journals (Ruling E-3, ADR-0042 §2.10).

    Processes candidate journals one file at a time (parse -> chunked DB verify
    -> immediate unlink) so RAM stays strictly bounded at O(1) journal regardless
    of how many closed days exist across all microphones.

    A ``<workspace>/journal/segments-YYYY-MM-DD.jsonl`` file is removed **only**
    when ALL of the following hold:

    1. ``YYYY-MM-DD`` is strictly before ``today_utc - buffer_days`` (default 7).
    2. The file is a regular non-symlink file inside ``<workspace>/journal/``,
       readable, non-empty, newline-terminated, and every line is a valid
       ``v == 1`` :class:`SegmentJournalEntry`.
    3. Every audio file (``raw`` and optional ``processed``) referenced by the
       journal is already gone from disk.
    4. Every segment referenced by the journal exists in ``recordings`` with
       ``deleted_at IS NOT NULL``.

    Never removes any audio file, today's UTC journal, or any foreign,
    unreadable, or truncated file.
    """
    current_utc = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff_date = current_utc.date() - timedelta(days=buffer_days)
    result = JournalPruneResult()
    now_mono = time.monotonic()

    refs = await asyncio.to_thread(
        _discover_prunable_journal_files_sync,
        recordings_dir,
        cutoff_date,
        result,
        state=state,
        now_mono=now_mono,
        on_progress=on_progress,
    )
    for ref in refs:
        cand = await asyncio.to_thread(
            _inspect_single_journal_sync,
            recordings_dir,
            ref,
            result,
            state=state,
            now_mono=now_mono,
            on_progress=on_progress,
        )
        if cand is None:
            continue
        await _verify_and_prune_single_candidate(
            session,
            recordings_dir,
            cand,
            result,
            on_progress=on_progress,
            state=state,
            now_mono=now_mono,
        )
    return result


async def prune_closed_journals_safe(
    recordings_dir: Path,
    *,
    now: datetime | None = None,
    buffer_days: int = JOURNAL_RETENTION_BUFFER_DAYS,
    on_progress: Callable[[], None] | None = None,
    state: JournalPruneState | None = None,
) -> JournalPruneResult:
    """Run :func:`prune_closed_journals`, opening a DB session lazily only on valid candidates."""
    from silvasonic.core.database.session import get_session

    current_utc = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff_date = current_utc.date() - timedelta(days=buffer_days)
    result = JournalPruneResult()
    now_mono = time.monotonic()

    refs = await asyncio.to_thread(
        _discover_prunable_journal_files_sync,
        recordings_dir,
        cutoff_date,
        result,
        state=state,
        now_mono=now_mono,
        on_progress=on_progress,
    )
    if not refs:
        return result

    try:
        async with contextlib.AsyncExitStack() as stack:
            session: AsyncSession | None = None
            for ref in refs:
                cand = await asyncio.to_thread(
                    _inspect_single_journal_sync,
                    recordings_dir,
                    ref,
                    result,
                    state=state,
                    now_mono=now_mono,
                    on_progress=on_progress,
                )
                if cand is None:
                    continue
                if session is None:
                    session = await stack.enter_async_context(get_session())
                await _verify_and_prune_single_candidate(
                    session,
                    recordings_dir,
                    cand,
                    result,
                    on_progress=on_progress,
                    state=state,
                    now_mono=now_mono,
                )
    except Exception as exc:
        result.errors += 1
        log.warning(
            "janitor.journal_pruning_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
    return result


# ---------------------------------------------------------------------------
# Targeted path removal (ADR-0044 §5.6 thinning, A-29)
# ---------------------------------------------------------------------------


@dataclass
class RemovePathsResult:
    """Outcome of removing an explicit list of recording files via the Janitor."""

    recordings_deleted: int = 0
    bytes_freed: int = 0
    deleted_recording_ids: list[str] = field(default_factory=list)
    skipped_unindexed: list[str] = field(default_factory=list)
    skipped_protected: list[str] = field(default_factory=list)
    skipped_in_buffer: list[str] = field(default_factory=list)
    skipped_kept: list[str] = field(default_factory=list)
    errors: int = 0
    error_details: list[str] = field(default_factory=list)


def _normalize_rel_recording_path(recordings_dir: Path, raw_entry: str) -> str | None:
    """Return POSIX path relative to ``recordings_dir``, or ``None`` if outside."""
    root = recordings_dir.resolve()
    p = Path(raw_entry)
    candidate = p if p.is_absolute() else recordings_dir / p
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return resolved.relative_to(root).as_posix()


def _is_finished_segment_relpath(rel_path: str) -> bool:
    """Return True iff *rel_path* points to a finished audio file under ``<ws>/data/<stream>/``."""
    parts = Path(rel_path).parts
    if len(parts) < 4:
        return False
    if parts[1] != "data" or parts[2] not in ("raw", "processed"):
        return False
    if ".buffer" in parts:
        return False
    name = parts[-1]
    return name.endswith(_AUDIO_SUFFIXES)


def _matches_kept(recordings_dir: Path, rel_path: str, kept_roots: Sequence[Path]) -> bool:
    """Return True if *rel_path* resolves equal to or below any kept path."""
    if not kept_roots:
        return False
    try:
        resolved = (recordings_dir / rel_path).resolve()
    except OSError:
        return True
    return any(resolved == kept or resolved.is_relative_to(kept) for kept in kept_roots)


def _has_running_analysis(analysis_state: object) -> bool:
    """Return True if any analyzer entry in ``analysis_state`` is currently running."""
    if not isinstance(analysis_state, dict):
        return False
    for entry in analysis_state.values():
        if isinstance(entry, dict) and entry.get("state") == "running":
            return True
    return False


async def remove_recordings_by_paths(
    session: AsyncSession,
    recordings_dir: Path,
    paths: Sequence[str],
    *,
    keep_paths: Sequence[Path] = (),
    batch_size: int = 50,
) -> RemovePathsResult:
    """Remove eligible recordings matching *paths* through the Janitor's deletion flow.

    Used by conversion tail thinning (ADR-0044 §5.6, A-29) so audio files are
    removed together with their analyzer clips and soft-deleted in the database
    without leaving rows pointing at missing files.

    Never deletes:
    - files inside ``.buffer/`` or outside ``<workspace>/data/{raw,processed}/``;
    - files equal to or below any path in *keep_paths* (checked on both raw and
      processed paths of each matched recording);
    - unindexed files (no live ``recordings`` row);
    - protected recordings (any reviewed detection ``review_state != 'unreviewed'``,
      or an analyzer currently in ``state == 'running'``).
    """
    outcome = RemovePathsResult()
    if not paths:
        return outcome

    root = recordings_dir.resolve()
    resolved_keeps: list[Path] = []
    for kp in keep_paths:
        cand = (kp if kp.is_absolute() else recordings_dir / kp).resolve()
        if not cand.exists():
            raise ValueError(
                f"--keep path does not exist: {kp} (resolved to {cand}); "
                "refusing to delete recordings"
            )
        resolved_keeps.append(cand)
    kept_roots = tuple(resolved_keeps)

    candidates: list[str] = []
    seen_inputs: set[str] = set()
    for raw_entry in paths:
        rel = _normalize_rel_recording_path(root, raw_entry)
        if rel is None or not _is_finished_segment_relpath(rel):
            outcome.skipped_in_buffer.append(raw_entry)
            continue
        if rel in seen_inputs:
            continue
        seen_inputs.add(rel)
        if _matches_kept(root, rel, kept_roots):
            outcome.skipped_kept.append(rel)
            continue
        candidates.append(rel)

    if not candidates:
        return outcome

    @dataclass(slots=True)
    class _MatchedRow:
        rec_id: uuid.UUID
        raw_path: str
        processed_path: str | None
        size_bytes: int
        started_at_us: int
        analysis_state: object

    matched_rows: dict[uuid.UUID, _MatchedRow] = {}
    matched_paths: set[str] = set()
    for first in range(0, len(candidates), _BOOKING_CHUNK):
        chunk = candidates[first : first + _BOOKING_CHUNK]
        stmt = select(
            Recording.id,
            Recording.raw_path,
            Recording.processed_path,
            Recording.raw_size_bytes,
            Recording.processed_size_bytes,
            Recording.started_at,
            Recording.analysis_state,
        ).where(
            Recording.deleted_at.is_(None),
            or_(Recording.raw_path.in_(chunk), Recording.processed_path.in_(chunk)),
        )
        for rec_id, raw_p, proc_p, raw_sz, proc_sz, started_at, analysis_st in (
            await session.execute(stmt)
        ).all():
            matched_rows[rec_id] = _MatchedRow(
                rec_id=rec_id,
                raw_path=raw_p,
                processed_path=proc_p,
                size_bytes=int(raw_sz) + int(proc_sz),
                started_at_us=to_epoch_us(started_at),
                analysis_state=analysis_st,
            )
            matched_paths.add(raw_p)
            if proc_p is not None:
                matched_paths.add(proc_p)

    for rel in candidates:
        if rel not in matched_paths:
            outcome.skipped_unindexed.append(rel)

    if not matched_rows:
        await session.rollback()
        return outcome

    row_ids = list(matched_rows)
    reviewed_ids: set[uuid.UUID] = set()
    for first in range(0, len(row_ids), _BOOKING_CHUNK):
        id_chunk = row_ids[first : first + _BOOKING_CHUNK]
        det_stmt = select(Detection.recording_id).where(
            Detection.recording_id.in_(id_chunk),
            Detection.review_state != "unreviewed",
        )
        for rec_id in (await session.execute(det_stmt)).scalars().all():
            reviewed_ids.add(rec_id)
    # Release read transaction before touching disk (ADR-0037).
    await session.rollback()

    eligible: list[DeletableRecording] = []
    for rec_id, row in matched_rows.items():
        if _matches_kept(root, row.raw_path, kept_roots) or (
            row.processed_path is not None and _matches_kept(root, row.processed_path, kept_roots)
        ):
            outcome.skipped_kept.append(row.raw_path)
            continue
        if rec_id in reviewed_ids or _has_running_analysis(row.analysis_state):
            outcome.skipped_protected.append(row.raw_path)
            continue
        eligible.append(
            DeletableRecording(
                id=rec_id.hex,
                raw_path=row.raw_path,
                processed_path=row.processed_path,
                size_bytes=row.size_bytes,
                started_at_us=row.started_at_us,
            )
        )

    if not eligible:
        return outcome

    step = max(1, batch_size)
    janitor_res = JanitorResult(mode=RetentionMode.PANIC, disk_usage_percent=0.0)
    for first in range(0, len(eligible), step):
        batch = eligible[first : first + step]
        removed = await _delete_batch(session, root, batch, janitor_res, stats=None)
        for item in removed:
            outcome.deleted_recording_ids.append(item.id)
            outcome.bytes_freed += item.size_bytes
    outcome.recordings_deleted = janitor_res.recordings_deleted
    outcome.errors = janitor_res.errors
    outcome.error_details = list(janitor_res.error_details)
    return outcome


async def _run_remove_paths_cli(
    db_path: Path,
    recordings_dir: Path,
    paths_file: Path,
    keep_paths: Sequence[Path],
    batch_size: int,
) -> RemovePathsResult:
    """Open *db_path* and run :func:`remove_recordings_by_paths` for the CLI."""
    from silvasonic.core.database.session import create_station_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker

    raw_paths = json.loads(paths_file.read_text(encoding="utf-8"))
    if not isinstance(raw_paths, list) or not all(isinstance(item, str) for item in raw_paths):
        raise ValueError("paths file must contain a JSON array of path strings")

    engine = create_station_engine(db_path)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            return await remove_recordings_by_paths(
                session,
                recordings_dir,
                raw_paths,
                keep_paths=keep_paths,
                batch_size=batch_size,
            )
    finally:
        await engine.dispose()


def _cli_main(argv: Sequence[str] | None = None) -> int:
    """Minimal CLI entrypoint for ``python -m silvasonic.processor.janitor``."""
    import argparse
    import sys
    from dataclasses import asdict

    # Keep stdout strictly for the JSON response; route structured logs to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

    parser = argparse.ArgumentParser(prog="silvasonic.processor.janitor")
    sub = parser.add_subparsers(dest="command", required=True)
    p_rm = sub.add_parser(
        "remove-paths",
        help="Remove eligible recordings matching a JSON list of paths.",
    )
    p_rm.add_argument("--db-path", type=Path, required=True)
    p_rm.add_argument("--recordings-dir", type=Path, required=True)
    p_rm.add_argument("--paths-file", type=Path, required=True)
    p_rm.add_argument("--keep", type=Path, action="append", default=[])
    p_rm.add_argument("--batch-size", type=int, default=50)

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "remove-paths":
        res = asyncio.run(
            _run_remove_paths_cli(
                db_path=args.db_path,
                recordings_dir=args.recordings_dir,
                paths_file=args.paths_file,
                keep_paths=args.keep,
                batch_size=args.batch_size,
            )
        )
        print(json.dumps(asdict(res), indent=2))
        return 0 if res.errors == 0 else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())
