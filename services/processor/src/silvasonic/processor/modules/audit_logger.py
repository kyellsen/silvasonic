"""Audit logger for Cloud Sync uploads.

Records upload attempts to the immutable `uploads` table.  A recording is
settled (`recordings.uploaded_at`) by :func:`settle_recording` once the archive
owes nothing more for it (ADR-0040), not by a single upload.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

from silvasonic.core.database.models.recordings import Recording, Upload
from silvasonic.core.ids import uuid7
from sqlalchemy import CursorResult, func, update
from sqlalchemy.ext.asyncio import AsyncSession

#: ``kind`` in an upload's ``error_message`` of an attempt that never reached
#: the remote (network down, DNS, timeout).
CONNECTION_ERROR_KIND = "connection"

#: ``kind`` of an attempt the target refused for lack of space (quota, full
#: disk).  Like a connection error it says nothing about the recording.
TARGET_FULL_KIND = "target_full"

#: ``kind`` of the refusals of a streak that ended the batch: so many
#: recordings in a row refused that the target, not each of them, is the
#: fault (OpenSSH's SFTP server reports a full disk only as "Failure").
#: Written after the fact (:func:`mark_target_failing`); it does not count.
TARGET_FAILING_KIND = "target_failing"

#: Kinds of failed attempts that say nothing about the recording and never
#: count towards the failures that hold it back.
NEUTRAL_KINDS = (CONNECTION_ERROR_KIND, TARGET_FULL_KIND, TARGET_FAILING_KIND)


async def log_upload_attempt(
    session: AsyncSession,
    recording_id: uuid.UUID,
    filename: str,
    remote_path: str,
    size_bytes: int,
    success: bool,
    error_message: str | None,
    duration_s: float,
    connection_error: bool = False,
    *,
    target_full: bool = False,
    stream: str | None = None,
) -> uuid.UUID:
    """Log an upload attempt to the DB and return its id.

    Args:
        session: Active DB session (will be flushed but NOT committed here).
        recording_id: Origin recording PK.
        filename: Base filename of the uploaded file.
        remote_path: Target path on remote storage.
        size_bytes: Bytes transferred or size of the file.
        success: Whether the upload succeeded.
        error_message: Error text if failed.
        duration_s: Time taken for the upload attempt.
        connection_error: The remote could not be reached.  Recorded as
            ``"kind": "connection"``; such an attempt does not count towards
            the failures that hold a recording back from upload.
        target_full: The target refused the file for lack of space.
            Recorded as ``"kind": "target_full"``; it does not count either.
        stream: ``raw`` or ``processed``: which file of the recording.
    """
    # Create the immutable audit log entry
    # We stuff duration into a structured error_message/metadata field since
    # we don't have a dedicated duration_s column to keep the schema simple (KISS).
    meta: dict[str, Any] = {"duration_s": round(duration_s, 2)}
    if error_message:
        meta["error"] = error_message
    if connection_error:
        meta["kind"] = CONNECTION_ERROR_KIND
    elif target_full:
        meta["kind"] = TARGET_FULL_KIND

    upload_record = Upload(
        id=uuid7(),
        recording_id=recording_id,
        filename=filename,
        remote_path=remote_path,
        size_bytes=size_bytes,
        success=success,
        error_message=json.dumps(meta),
        stream=stream,
    )
    session.add(upload_record)
    return upload_record.id


async def mark_target_failing(session: AsyncSession, upload_ids: Sequence[uuid.UUID]) -> None:
    """Re-mark failed attempts as ``"kind": "target_failing"`` (not counted).

    The session is flushed, not committed.
    """
    if not upload_ids:
        return
    stmt = (
        update(Upload)
        .where(Upload.id.in_(list(upload_ids)), Upload.success.is_(False))
        .values(
            error_message=func.json_set(
                func.coalesce(Upload.error_message, "{}"), "$.kind", TARGET_FAILING_KIND
            )
        )
    )
    await session.execute(stmt)


async def settle_recording(
    session: AsyncSession, recording_id: uuid.UUID, *, had_raw: bool, had_processed: bool
) -> bool:
    """Mark a recording settled: the archive owes nothing more for it.

    Every file the selection wanted is uploaded, or it wanted none.  The
    Janitor may then delete it in Housekeeping and Defensive (ADR-0040 §2.1).
    The session is flushed, not committed.

    The selection saw the row as it was when the batch began.  A file the
    Indexer added since may not have gone up: a processed file
    (``had_processed`` false, ``processed_path`` now set) or a raw file
    (``had_raw`` false, ``raw_size_bytes`` now above 0).  Then the row stays
    open, and the next batch sends what is missing.

    Returns:
        Whether the row was settled.
    """
    stmt = update(Recording).where(Recording.id == recording_id)
    if not had_raw:
        stmt = stmt.where(Recording.raw_size_bytes == 0)
    if not had_processed:
        stmt = stmt.where(Recording.processed_path.is_(None))
    result = await session.execute(stmt.values(uploaded_at=datetime.now(UTC)))
    return cast("CursorResult[Any]", result).rowcount != 0
