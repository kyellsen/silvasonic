"""Reconciliation Audit — Split-Brain healing on Processor startup.

Runs once before the Indexer polling loop begins. Streams ``recordings``
rows where ``deleted_at IS NULL`` in bounded keyset-paginated batches along
``ix_recordings_analysis_pending`` and checks their files on disk without
holding all rows or full directory listings in memory.  Rows none of whose
files remains get ``deleted_at`` (now) and ``deletion_reason = 'missing'``
to heal Split-Brain state caused by Panic-Mode blind deletion during DB
outages.

The audit marks a row only when it knows the files are gone (bug hunt
P-04).  A missing, empty or unreadable recordings directory says nothing
about the files: an absent mount, a wrong SELinux label or an I/O error
looks exactly like that, and marking the inventory then would orphan every
file in it.  So:

*   The audit is skipped if the recordings directory cannot be listed, or
    holds nothing while the database expects recordings.
*   Each stream directory is probed for readability once via ``os.scandir``
    and each file is checked with ``os.stat(..., dir_fd=..., follow_symlinks=False)``.
    A directory that is missing or cannot be read leaves its rows unjudged.
*   A row is missing only when none of its files remains; a surviving raw
    or processed file keeps the row, so it can still be uploaded and
    deleted.
*   If every live row would be marked, and there are at least
    ``IMPLAUSIBLE_MIN_ROWS`` of them, nothing is marked: that is a
    workspace that is not the one the database describes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import structlog
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: ``recordings.deletion_reason`` for a file found missing on disk.
DELETION_REASON_MISSING = "missing"

#: From this many live rows on, finding all of them missing is not believed.
IMPLAUSIBLE_MIN_ROWS = 10

#: Live rows fetched and checked per keyset-paginated batch (O(1) RAM).
_SCAN_BATCH = 2000

#: Rows marked per transaction.
_UPDATE_BATCH = 500

#: Rows logged one by one; the rest only in the summary.
_LOGGED_ROWS = 20

_SELECT_LIVE_FIRST = text("""
    SELECT id, processed_path, raw_path, started_at
    FROM recordings
    WHERE deleted_at IS NULL
    ORDER BY started_at ASC, id ASC
    LIMIT :batch
""")

_SELECT_LIVE_AFTER = text("""
    SELECT id, processed_path, raw_path, started_at
    FROM recordings
    WHERE deleted_at IS NULL
      AND (started_at, id) > (:after_started_at, :after_id)
    ORDER BY started_at ASC, id ASC
    LIMIT :batch
""")


def _epoch_us(value: object) -> int:
    """Return a ``started_at`` read by raw SQL as epoch microseconds."""
    if isinstance(value, datetime):
        return to_epoch_us(value)
    return int(value) if isinstance(value, int | float | str) else 0


def _check_recordings_root(recordings_dir: Path, row_hint: int) -> bool:
    """Verify the recordings root exists, is readable, and is non-empty."""
    try:
        entries = os.listdir(recordings_dir)
    except OSError as exc:
        log.error(
            "reconciliation.recordings_dir_unreadable",
            recordings_dir=str(recordings_dir),
            error=repr(exc),
            rows=row_hint,
        )
        return False
    if not entries and row_hint:
        log.error(
            "reconciliation.recordings_dir_empty",
            recordings_dir=str(recordings_dir),
            rows=row_hint,
            detail="Recordings directory is empty although recordings are live: not mounted?",
        )
        return False
    return True


def _find_missing_batch(
    recordings_dir: Path,
    rows: list[tuple[object, str | None, str | None]],
    unreadable_dirs: set[str],
) -> list[tuple[object, str | None]]:
    """Return ``(id, display_path)`` for rows in *rows* none of whose files is on disk.

    Blocking: probes each referenced directory once with ``os.scandir`` and
    checks each file via ``os.stat(..., dir_fd=..., follow_symlinks=False)``
    in O(1) memory without reading full directory listings.
    """
    dir_fds: dict[str, int | None] = {}

    def _open_dir(directory: str) -> int | None:
        if directory in unreadable_dirs:
            return None
        if directory in dir_fds:
            return dir_fds[directory]
        dir_path = recordings_dir / directory
        try:
            with os.scandir(dir_path):
                pass
            fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            unreadable_dirs.add(directory)
            dir_fds[directory] = None
            log.warning(
                "reconciliation.directory_unreadable",
                directory=directory,
                error=repr(exc),
            )
            return None
        dir_fds[directory] = fd
        return fd

    def present(rel_path: str) -> bool | None:
        """Whether the file is there; ``None`` if its directory or entry cannot be read."""
        directory, _, name = rel_path.rpartition("/")
        fd = _open_dir(directory)
        if fd is None:
            return None
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
            return True
        except FileNotFoundError, NotADirectoryError:
            return False
        except OSError as exc:
            log.warning(
                "reconciliation.file_unreadable",
                path=rel_path,
                error=repr(exc),
            )
            return None

    missing: list[tuple[object, str | None]] = []
    try:
        for row_id, processed_path, raw_path in rows:
            found = [present(path) for path in (processed_path, raw_path) if path is not None]
            if found and all(state is False for state in found):
                missing.append((row_id, processed_path or raw_path))
    finally:
        for fd in dir_fds.values():
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
    return missing


async def run_audit(
    session: AsyncSession,
    recordings_dir: Path,
    *,
    on_progress: Callable[[], None] | None = None,
) -> int:
    """Reconcile database state with filesystem.

    Streams live recordings (``deleted_at IS NULL``) in bounded batches along
    ``ix_recordings_analysis_pending``.  For each row, checks whether any of
    its files (``processed_path``, ``raw_path``) is still on disk.  If none
    is, sets ``deleted_at`` and ``deletion_reason = 'missing'``.  File checks
    run in a worker thread with no DB transaction open; marks commit in short
    transactions.

    Args:
        session: Active async DB session.
        recordings_dir: Root of the Recorder workspace.
        on_progress: Optional callback invoked after each scanned and updated batch.

    Returns:
        Number of rows reconciled (marked as deleted).
    """
    total_checked = 0
    missing_ids: list[object] = []
    logged_missing: list[tuple[object, str | None]] = []
    unreadable_dirs: set[str] = set()
    root_checked = False
    after: tuple[int, object] | None = None

    while True:
        if after is None:
            result = await session.execute(_SELECT_LIVE_FIRST, {"batch": _SCAN_BATCH})
        else:
            result = await session.execute(
                _SELECT_LIVE_AFTER,
                {
                    "batch": _SCAN_BATCH,
                    "after_started_at": after[0],
                    "after_id": after[1],
                },
            )
        raw_rows = result.fetchall()
        # Release the read transaction before touching the filesystem (ADR-0037).
        await session.rollback()

        if not raw_rows:
            break

        if not root_checked:
            root_checked = True
            if not await asyncio.to_thread(_check_recordings_root, recordings_dir, len(raw_rows)):
                log.info(
                    "reconciliation.completed",
                    total_checked=len(raw_rows),
                    reconciled=0,
                )
                return 0

        batch = [(row[0], row[1], row[2]) for row in raw_rows]
        total_checked += len(batch)
        batch_missing = await asyncio.to_thread(
            _find_missing_batch, recordings_dir, batch, unreadable_dirs
        )
        for row_id, display_path in batch_missing:
            missing_ids.append(row_id)
            if len(logged_missing) < _LOGGED_ROWS:
                logged_missing.append((row_id, display_path))

        if on_progress is not None:
            on_progress()

        if len(raw_rows) < _SCAN_BATCH:
            break
        last = raw_rows[-1]
        after = (_epoch_us(last[3]), last[0])

    if missing_ids and len(missing_ids) == total_checked and total_checked >= IMPLAUSIBLE_MIN_ROWS:
        log.error(
            "reconciliation.implausible",
            rows=total_checked,
            detail=(
                "Every live recording's files are gone: the workspace is not the one the "
                "database describes. Nothing is marked."
            ),
        )
        missing_ids = []
        logged_missing = []

    for row_id, display_path in logged_missing:
        log.warning(
            "reconciliation.file_missing",
            recording_id=str(row_id),
            file=display_path,
            reason="reconciliation",
        )

    if missing_ids:
        now = datetime.now(UTC)
        update = text(
            "UPDATE recordings SET deleted_at = :now, deletion_reason = :reason WHERE id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        for i in range(0, len(missing_ids), _UPDATE_BATCH):
            await session.execute(
                update,
                {
                    "ids": missing_ids[i : i + _UPDATE_BATCH],
                    "now": now,
                    "reason": DELETION_REASON_MISSING,
                },
            )
            await session.commit()
            if on_progress is not None:
                on_progress()

    log.info(
        "reconciliation.completed",
        total_checked=total_checked,
        reconciled=len(missing_ids),
    )

    return len(missing_ids)
