"""Reconciliation Audit — Split-Brain healing on Processor startup.

Runs once before the Indexer polling loop begins. Queries all ``recordings``
rows where ``deleted_at IS NULL`` and checks their files on disk.  Rows
none of whose files remains get ``deleted_at`` (now) and
``deletion_reason = 'missing'`` to heal Split-Brain state caused by
Panic-Mode blind deletion during DB outages.

The audit marks a row only when it knows the files are gone (bug hunt
P-04).  A missing, empty or unreadable recordings directory says nothing
about the files: an absent mount, a wrong SELinux label or an I/O error
looks exactly like that, and marking the inventory then would orphan every
file in it.  So:

*   The audit is skipped if the recordings directory cannot be listed, or
    holds nothing while the database expects recordings.
*   A row is judged by listing the directories of its files.  A directory
    that is missing or cannot be read leaves its rows unjudged.
*   A row is missing only when none of its files remains; a surviving raw
    or processed file keeps the row, so it can still be uploaded and
    deleted.
*   If every live row would be marked, and there are at least
    ``IMPLAUSIBLE_MIN_ROWS`` of them, nothing is marked: that is a
    workspace that is not the one the database describes.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: ``recordings.deletion_reason`` for a file found missing on disk.
DELETION_REASON_MISSING = "missing"

#: From this many live rows on, finding all of them missing is not believed.
IMPLAUSIBLE_MIN_ROWS = 10

#: Rows marked per transaction.
_UPDATE_BATCH = 500

#: Rows logged one by one; the rest only in the summary.
_LOGGED_ROWS = 20


def _find_missing(
    recordings_dir: Path, rows: list[tuple[object, str | None, str | None]]
) -> list[object]:
    """Return the ids of the rows none of whose files is on disk.

    Blocking: one listing per directory of the rows' files; the audit runs
    it in a worker thread.  Returns nothing if the recordings directory
    cannot be trusted (see the module docstring).
    """
    try:
        entries = os.listdir(recordings_dir)
    except OSError as exc:
        log.error(
            "reconciliation.recordings_dir_unreadable",
            recordings_dir=str(recordings_dir),
            error=repr(exc),
            rows=len(rows),
        )
        return []
    if not entries and rows:
        log.error(
            "reconciliation.recordings_dir_empty",
            recordings_dir=str(recordings_dir),
            rows=len(rows),
            detail="Recordings directory is empty although recordings are live: not mounted?",
        )
        return []

    listings: dict[str, set[str] | None] = {}

    def present(rel_path: str) -> bool | None:
        """Whether the file is there; ``None`` if its directory cannot be read."""
        directory, _, name = rel_path.rpartition("/")
        if directory not in listings:
            try:
                listings[directory] = set(os.listdir(recordings_dir / directory))
            except OSError as exc:
                listings[directory] = None
                log.warning(
                    "reconciliation.directory_unreadable",
                    directory=directory,
                    error=repr(exc),
                )
        names = listings[directory]
        return None if names is None else name in names

    missing: list[object] = []
    for row_id, processed_path, raw_path in rows:
        found = [present(path) for path in (processed_path, raw_path) if path is not None]
        if found and all(state is False for state in found):
            missing.append(row_id)
    return missing


async def run_audit(
    session: AsyncSession,
    recordings_dir: Path,
    *,
    on_progress: Callable[[], None] | None = None,
) -> int:
    """Reconcile database state with filesystem.

    For each recording where ``deleted_at IS NULL``, check whether any of
    its files (``processed_path``, ``raw_path``) is still on disk.  If none
    is, set ``deleted_at`` and ``deletion_reason = 'missing'``.  The checks
    run in a worker thread, the marks in short transactions.

    Args:
        session: Active async DB session.
        recordings_dir: Root of the Recorder workspace.
        on_progress: Optional callback invoked after scanning and each update batch.

    Returns:
        Number of rows reconciled (marked as deleted).
    """
    result = await session.execute(
        text("""
            SELECT id, processed_path, raw_path
            FROM recordings
            WHERE deleted_at IS NULL
        """)
    )
    rows = [(row[0], row[1], row[2]) for row in result.fetchall()]
    # Release the read transaction: checking every file on disk must not hold the database write
    # lock (ADR-0037).  Nothing was written.
    await session.rollback()

    missing = await asyncio.to_thread(_find_missing, recordings_dir, rows)
    if on_progress is not None:
        on_progress()

    if missing and len(missing) == len(rows) and len(rows) >= IMPLAUSIBLE_MIN_ROWS:
        log.error(
            "reconciliation.implausible",
            rows=len(rows),
            detail=(
                "Every live recording's files are gone: the workspace is not the one the "
                "database describes. Nothing is marked."
            ),
        )
        missing = []

    paths = {row_id: processed_path or raw_path for row_id, processed_path, raw_path in rows}
    for row_id in missing[:_LOGGED_ROWS]:
        log.warning(
            "reconciliation.file_missing",
            recording_id=str(row_id),
            file=paths[row_id],
            reason="reconciliation",
        )

    if missing:
        now = datetime.now(UTC)
        update = text(
            "UPDATE recordings SET deleted_at = :now, deletion_reason = :reason WHERE id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        for i in range(0, len(missing), _UPDATE_BATCH):
            await session.execute(
                update,
                {
                    "ids": missing[i : i + _UPDATE_BATCH],
                    "now": now,
                    "reason": DELETION_REASON_MISSING,
                },
            )
            await session.commit()
            if on_progress is not None:
                on_progress()

    log.info(
        "reconciliation.completed",
        total_checked=len(rows),
        reconciled=len(missing),
    )

    return len(missing)
