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
import heapq
import os
import shutil
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

import structlog
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.disk import used_percent, writable_bytes
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor.clips import resolve_clip
from silvasonic.processor.modules.janitor_stats import JanitorStats
from sqlalchemy import TextClause, bindparam, text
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
) -> Iterator[_SegmentFile]:
    """Yield every finished segment file, ``{workspace}/data/{stream}/*.wav``.

    One ``scandir`` per directory, one ``lstat`` per file.  A stream
    directory that resolves outside ``recordings_dir`` (a symlink) is
    skipped once, as a whole; a file that is a symlink is skipped.  The
    stream directories found are recorded in ``streams_of`` per workspace,
    and the bytes of all files found are added to ``totals[0]``.
    """
    root = recordings_dir.resolve()
    try:
        with os.scandir(recordings_dir) as listing:
            workspaces = [entry for entry in listing if entry.is_dir()]
    except OSError:
        return
    for workspace in workspaces:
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
) -> FallbackOutcome:
    """The Panic filesystem fallback, blocking; see :func:`filesystem_fallback`."""
    streams_of: dict[str, list[Path]] = {}
    totals = [0]
    files = heapq.nsmallest(
        batch_size * FALLBACK_MAX_BATCHES * 2,
        _finished_segment_files(recordings_dir, streams_of, totals),
        key=lambda f: f.mtime,
    )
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
) -> FallbackOutcome:
    """Blind cleanup by mtime, past the database.

    Deletes the oldest finished segments across all microphone workspaces,
    sorted by modification time, raw and processed of one segment together.
    This is the last resort of Panic mode when the database is unusable
    (``FALLBACK_DB_UNAVAILABLE``) or has no deletable recording left while
    the disk stays full (``FALLBACK_NO_DELETABLE_ROWS``).

    Only ``{recordings_dir}/{workspace}/data/{stream}/*.wav`` is touched: a
    finished segment.  The segment FFmpeg is writing lies in
    ``{workspace}/.buffer/{stream}/`` until the Recorder's promoter moves it
    to ``data/`` complete (``silvasonic.recorder.ffmpeg_pipeline``), so it is
    never a candidate.  A directory that resolves outside ``recordings_dir``
    (a symlink) and a file that is a symlink are skipped.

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
    """
    return await asyncio.to_thread(
        _filesystem_fallback_sync,
        recordings_dir,
        batch_size,
        reason=reason,
        stop_below_percent=stop_below_percent,
        time_budget_s=time_budget_s,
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


async def book_fallback_deletions(recordings_dir: Path, paths: Sequence[str]) -> int:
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
        )
        result.recordings_deleted += outcome.segments
        result.bytes_freed += outcome.bytes_freed
        rows_booked: int | None = 0
        if outcome.deleted_paths:
            try:
                rows_booked = await book_fallback_deletions(recordings_dir, outcome.deleted_paths)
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
