"""Janitor — maintenance of the station database (ADR-0037).

Beside the file retention of :mod:`silvasonic.processor.janitor`, the
Janitor keeps the database file itself in bounds:

*   **Detection retention.**  Unreviewed detections older than
    ``storage.detection_max_age_days`` are deleted, oldest first; reviewed
    detections (``confirmed`` or ``rejected``) and their clips are never
    deleted.  The retention is off while that setting is ``None``.  It
    deletes rows of ``detections`` only; rollups are never touched.  SQLite
    has one writer at a time, so the work is cut into batches of
    ``storage.detection_cleanup_batch_rows``: each batch is one short
    transaction, the Janitor pauses between two batches so that a waiting
    writer (BirdNET, the Indexer) gets the lock, and one Janitor cycle
    stops after ``MAX_BATCHES_PER_CYCLE`` batches.  A backlog is worked off
    over several cycles.

    The audio clip of a detection is staged in its workspace directory before
    the row is deleted (with no transaction open), then unlinked once the
    short ``DELETE ... RETURNING id`` transaction commits—or renamed back if
    the row was reviewed mid-batch or the delete failed.  A row whose clip
    cannot be staged stays, so no clip is left on disk without a row that
    names it, and a reviewed detection never loses its clip.

*   **WAL checkpoint.**  Every ``storage.wal_checkpoint_interval_s`` the
    Janitor runs a passive WAL checkpoint
    (:func:`silvasonic.core.database.maintenance.checkpoint_wal`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import structlog
from silvasonic.core.database.maintenance import WalCheckpointResult, checkpoint_wal
from silvasonic.core.database.types import to_epoch_us
from silvasonic.processor.clips import resolve_clip
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: Opens a session; ``silvasonic.core.database.session.get_session`` in production.
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

#: Batches one Janitor cycle deletes at most.  The file retention of the next
#: cycle waits behind them, so a backlog must not hold a cycle for long.
MAX_BATCHES_PER_CYCLE = 20

#: Pause (seconds) between two batches.  SQLite's lock has no queue: without
#: a gap the Janitor could take it again before a waiting writer notices.
BATCH_PAUSE_S = 0.05

#: A WAL of this size that a checkpoint cannot empty is logged as a warning:
#: some read transaction has been open for a long time.
WAL_SIZE_WARNING_BYTES = 64 * 1024 * 1024

# The last column marks a detection of a recording made while the clock was
# not synchronised (ADR-0011): its started_at can lie far in the past although
# it was written minutes ago.  Such rows are read, so that the batch and its
# cursor stay bounded by LIMIT, but never deleted.
_EXPIRED_COLUMNS = """
    SELECT d.id, d.started_at, d.analyzer, d.clip_path,
           EXISTS (
               SELECT 1 FROM recordings AS r
               WHERE r.id = d.recording_id AND r.clock_synced = 0
           ) AS clock_unsynced
    FROM detections AS d
"""

_SELECT_EXPIRED = text(f"""
    {_EXPIRED_COLUMNS}
    WHERE d.started_at < :cutoff
      AND d.review_state = 'unreviewed'
    ORDER BY d.started_at, d.id
    LIMIT :batch
""")

# The same, continued behind the last row of the previous batch.
_SELECT_EXPIRED_AFTER = text(f"""
    {_EXPIRED_COLUMNS}
    WHERE d.started_at < :cutoff
      AND d.review_state = 'unreviewed'
      AND (d.started_at, d.id) > (:after_started_at, :after_id)
    ORDER BY d.started_at, d.id
    LIMIT :batch
""")

_DELETE_DETECTIONS = text(
    "DELETE FROM detections WHERE id IN :ids AND review_state = 'unreviewed' RETURNING id"
).bindparams(bindparam("ids", expanding=True))


class ExpiredDetection(NamedTuple):
    """A detection past the retention horizon, as raw SQL returns it."""

    id: str
    started_at_us: int
    analyzer: str
    clip_path: str | None
    #: The recording was made with an unsynchronised clock: the row is kept.
    clock_unsynced: bool = False


@dataclass
class DetectionRetentionResult:
    """What one detection-retention cycle did.

    Attributes:
        detections_deleted: Rows removed from ``detections``.
        clips_deleted: Clip files removed from the analyzer workspaces.
        batches: Batches processed, each one short transaction.
        errors: Detections kept because their clip could not be removed.
        kept_clock_unsynced: Expired-looking detections kept because their
            recording was made with an unsynchronised clock.
        complete: ``False`` when the cycle stopped at its batch limit and
            expired detections remain for the next cycle.
    """

    detections_deleted: int = 0
    clips_deleted: int = 0
    batches: int = 0
    errors: int = 0
    kept_clock_unsynced: int = 0
    complete: bool = False


def detection_cutoff(now: datetime, max_age_days: int | None) -> datetime | None:
    """Return the time before which detections are expired.

    ``None`` means the retention is off: no setting, ``0`` (the model's
    "never delete"), or a horizon so large that the cutoff lies before the
    first representable date.  No detection is that old, so treating such a
    horizon as off deletes nothing it would have deleted.  The model caps the
    horizon at 36500 days, which never overflows; this check stays for
    settings built past its validation.  A negative number of days, which the
    model refuses, is off as well: it would put the cutoff in the future and
    delete every detection.
    """
    if max_age_days is None or max_age_days <= 0:
        return None
    try:
        return now - timedelta(days=max_age_days)
    except OverflowError:
        return None


def is_checkpoint_due(interval_s: float, last_checkpoint_at: float | None, now: float) -> bool:
    """Decide whether the Janitor checkpoints the WAL in this cycle.

    Args:
        interval_s: ``storage.wal_checkpoint_interval_s``; ``0`` switches
            the Janitor's checkpoint off.  A negative interval, which the
            model refuses, is off as well rather than due on every cycle.
        last_checkpoint_at: Monotonic time of the last attempt, ``None``
            before the first one.
        now: Monotonic time now.

    Returns:
        ``True`` on the first cycle after start, which also checkpoints a WAL
        left behind by a crash, and whenever the interval has passed.
    """
    if interval_s <= 0:
        return False
    if last_checkpoint_at is None:
        return True
    return now - last_checkpoint_at >= interval_s


async def find_expired_detections(
    session: AsyncSession,
    cutoff: datetime,
    batch_rows: int,
    after: tuple[int, str] | None = None,
) -> list[ExpiredDetection]:
    """Read the next batch of expired detections, oldest first.

    The transaction ends before the function returns: nothing was written,
    and the caller touches files next.

    Args:
        session: Database session.
        cutoff: Detections that started before this are expired.
        batch_rows: Maximum rows to return.
        after: ``(started_at, id)`` of the last row of the previous batch;
            the batch continues behind it.
    """
    params: dict[str, Any] = {"cutoff": to_epoch_us(cutoff), "batch": batch_rows}
    if after is None:
        result = await session.execute(_SELECT_EXPIRED, params)
    else:
        params["after_started_at"], params["after_id"] = after
        result = await session.execute(_SELECT_EXPIRED_AFTER, params)
    rows = [
        ExpiredDetection(row[0], row[1], row[2], row[3], bool(row[4])) for row in result.fetchall()
    ]
    await session.rollback()
    return rows


async def delete_clips(
    workspace_root: Path, rows: Sequence[ExpiredDetection]
) -> tuple[int, set[str]]:
    """Remove the clip files of ``rows`` from the analyzer workspaces.

    A clip lies at ``{workspace_root}/{analyzer}/{clip_path}``.  A clip that
    is already gone counts as removed.  A path outside its own analyzer's
    workspace is not touched and is logged: it names no clip
    (:func:`~silvasonic.processor.clips.resolve_clip`).

    Returns:
        The number of files removed, and the ids of the detections whose
        clip could not be removed.
    """
    with_clip = [row for row in rows if row.clip_path]
    if not with_clip:
        return 0, set()

    def _unlink_sync() -> tuple[int, set[str]]:
        removed = 0
        failed: set[str] = set()
        first_error: tuple[str, str] | None = None
        for row in with_clip:
            full_path = resolve_clip(workspace_root, row.analyzer, str(row.clip_path))
            if full_path is None:
                # Never unlinked; the row goes, the file it named stays.
                log.warning(
                    "janitor.detection_clip_outside_workspace",
                    detection_id=row.id,
                    analyzer=row.analyzer,
                    clip_path=row.clip_path,
                )
                continue
            try:
                full_path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                failed.add(row.id)
                first_error = first_error or (str(full_path), repr(exc))
        if first_error is not None:
            # One line per batch, not per file: a read-only workspace fails
            # every clip, in every cycle.
            log.warning(
                "janitor.detection_clips_not_deleted",
                count=len(failed),
                first_clip_path=first_error[0],
                first_error=first_error[1],
            )
        return removed, failed

    return await asyncio.to_thread(_unlink_sync)


async def stage_clips(
    workspace_root: Path, rows: Sequence[ExpiredDetection]
) -> tuple[dict[str, tuple[Path, Path]], set[str]]:
    """Stage clip files for deletion by atomically renaming them in place.

    Staging runs before the ``DELETE`` transaction with no database lock open.
    If the workspace is read-only or a file cannot be moved, its detection id
    is returned in ``failed`` so its row stays in the database.  After
    ``DELETE ... RETURNING id`` commits, :func:`finalize_clips` unlinks staged
    clips whose rows were deleted and restores any whose rows stayed (for
    instance because they were reviewed mid-batch).

    Returns:
        A mapping ``detection_id -> (original_path, staged_path)``, and the
        ids of detections whose clip could not be staged.
    """
    with_clip = [row for row in rows if row.clip_path]
    if not with_clip:
        return {}, set()

    def _stage_sync() -> tuple[dict[str, tuple[Path, Path]], set[str]]:
        staged: dict[str, tuple[Path, Path]] = {}
        failed: set[str] = set()
        first_error: tuple[str, str] | None = None
        for row in with_clip:
            full_path = resolve_clip(workspace_root, row.analyzer, str(row.clip_path))
            if full_path is None:
                log.warning(
                    "janitor.detection_clip_outside_workspace",
                    detection_id=row.id,
                    analyzer=row.analyzer,
                    clip_path=row.clip_path,
                )
                continue
            staged_path = full_path.with_name(f".{row.id}.deleting")
            try:
                full_path.rename(staged_path)
                staged[row.id] = (full_path, staged_path)
            except FileNotFoundError:
                try:
                    if staged_path.exists():
                        staged[row.id] = (full_path, staged_path)
                except OSError as exc:
                    failed.add(row.id)
                    first_error = first_error or (str(staged_path), repr(exc))
            except OSError as exc:
                failed.add(row.id)
                first_error = first_error or (str(full_path), repr(exc))
        if first_error is not None:
            log.warning(
                "janitor.detection_clips_not_deleted",
                count=len(failed),
                first_clip_path=first_error[0],
                first_error=first_error[1],
            )
        return staged, failed

    return await asyncio.to_thread(_stage_sync)


async def finalize_clips(staged: dict[str, tuple[Path, Path]], deleted_ids: set[str]) -> int:
    """Unlink staged clips whose rows were deleted; restore all others.

    Runs after the ``DELETE`` transaction commits (or on failure, in a
    ``finally`` block) with no database transaction open.

    Returns:
        The number of staged clip files unlinked.
    """
    if not staged:
        return 0

    def _finalize_sync() -> int:
        removed = 0
        unlink_failed = 0
        first_unlink_error: tuple[str, str] | None = None
        for detection_id, (original_path, staged_path) in staged.items():
            if detection_id in deleted_ids:
                try:
                    staged_path.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    unlink_failed += 1
                    first_unlink_error = first_unlink_error or (str(staged_path), repr(exc))
            else:
                try:
                    staged_path.rename(original_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    log.warning(
                        "janitor.detection_clip_restore_failed",
                        detection_id=detection_id,
                        staged_path=str(staged_path),
                        original_path=str(original_path),
                        error=repr(exc),
                    )
        if first_unlink_error is not None:
            log.warning(
                "janitor.detection_clips_not_deleted",
                count=unlink_failed,
                first_clip_path=first_unlink_error[0],
                first_error=first_unlink_error[1],
            )
        return removed

    return await asyncio.to_thread(_finalize_sync)


async def delete_unreviewed_detections(session: AsyncSession, ids: Sequence[str]) -> set[str]:
    """Delete unreviewed detections in ``ids`` in one transaction and commit it.

    Returns:
        The set of detection ids that were actually deleted.
    """
    result = await session.execute(_DELETE_DETECTIONS, {"ids": list(ids)})
    deleted = {str(row[0]) for row in result.fetchall()}
    await session.commit()
    return deleted


async def delete_detections(session: AsyncSession, ids: Sequence[str]) -> int:
    """Delete the unreviewed detections ``ids`` in one transaction and commit it.

    Returns:
        The number of rows deleted.
    """
    return len(await delete_unreviewed_detections(session, ids))


async def delete_expired_detections(
    session_factory: SessionFactory,
    workspace_root: Path,
    *,
    cutoff: datetime,
    batch_rows: int,
    max_batches: int = MAX_BATCHES_PER_CYCLE,
    pause_s: float = BATCH_PAUSE_S,
    on_progress: Callable[[], None] | None = None,
) -> DetectionRetentionResult:
    """Delete detections that started before ``cutoff``, in short batches.

    Per batch: read the expired rows and end that transaction, stage their
    clips in place with no transaction open, delete still-unreviewed rows in
    a second short ``DELETE ... RETURNING id`` transaction, and finally unlink
    staged clips for deleted rows while restoring any clip whose row stayed
    (for instance because it was reviewed mid-batch).  Between two batches the
    function sleeps ``pause_s``.  A batch of which no clip could be staged
    ends the cycle early.

    Detections of a recording made with an unsynchronised clock are never
    deleted: their ``started_at`` says nothing about their age.  Reviewed
    detections (``confirmed`` or ``rejected``) and their clips are never
    deleted either: only ``unreviewed`` detections age out.

    Args:
        session_factory: Opens a database session.
        workspace_root: Parent of the analyzer workspaces (``/data``).
        cutoff: Detections that started before this are deleted.
        batch_rows: Rows per batch; ``StorageSettings`` holds
            ``detection_cleanup_batch_rows`` to 1..1000.
        max_batches: Batches after which the cycle stops.
        pause_s: Pause between two batches.
        on_progress: Optional callback invoked on each batch (e.g. ``health.touch``).

    Returns:
        The counts of this cycle; ``complete`` tells whether it reached the
        end of the expired detections.
    """
    result = DetectionRetentionResult()
    after: tuple[int, str] | None = None

    for batch_number in range(max_batches):
        if on_progress is not None:
            on_progress()
        if batch_number:
            await asyncio.sleep(pause_s)

        staged: dict[str, tuple[Path, Path]] = {}
        deleted_ids: set[str] = set()
        failed: set[str] = set()
        rows: list[ExpiredDetection] = []
        deletable: list[ExpiredDetection] = []
        ids: list[str] = []
        try:
            async with session_factory() as session:
                rows = await find_expired_detections(session, cutoff, batch_rows, after)
                if not rows:
                    result.complete = True
                    break

                deletable = [row for row in rows if not row.clock_unsynced]
                staged, failed = await stage_clips(workspace_root, deletable)
                ids = [row.id for row in deletable if row.id not in failed]
                if ids:
                    deleted_ids = await delete_unreviewed_detections(session, ids)
        finally:
            clips_deleted = await finalize_clips(staged, deleted_ids)

        result.batches += 1
        result.detections_deleted += len(deleted_ids)
        result.clips_deleted += clips_deleted
        result.errors += len(failed)
        result.kept_clock_unsynced += len(rows) - len(deletable)
        if deletable and not ids:
            # Not one clip of the batch could be staged: the workspace is
            # not writable.  The next cycle tries again.
            break
        # Continue behind this batch, so rows that had to stay are not read again.
        after = (rows[-1].started_at_us, rows[-1].id)
        if len(rows) < batch_rows:
            result.complete = True
            break

    return result


async def run_wal_checkpoint() -> WalCheckpointResult:
    """Run a passive checkpoint of the station database's WAL, and log it.

    An incomplete checkpoint is normal while something reads.  It becomes a
    warning once the WAL has grown past ``WAL_SIZE_WARNING_BYTES``.
    """
    result = await checkpoint_wal()
    if not result.complete and result.wal_size_bytes >= WAL_SIZE_WARNING_BYTES:
        log.warning(
            "janitor.wal_checkpoint_blocked",
            wal_size_bytes=result.wal_size_bytes,
            wal_frames=result.wal_frames,
            checkpointed_frames=result.checkpointed_frames,
            detail="A long read transaction keeps the WAL from being checkpointed.",
        )
    else:
        log.debug(
            "janitor.wal_checkpoint",
            complete=result.complete,
            wal_size_bytes=result.wal_size_bytes,
        )
    return result
