"""Audit logger for Cloud Sync uploads.

Records upload attempts to the immutable `uploads` table.  A recording is
settled (`recordings.uploaded_at`) by :func:`settle_recording` once the archive
owes nothing more for it (ADR-0040), not by a single upload.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.recordings import Recording, Upload
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

#: ``kind`` in an upload's ``error_message`` of an attempt that never reached
#: the remote (network down, DNS, timeout).
CONNECTION_ERROR_KIND = "connection"

#: ``kind`` of an attempt the target refused for lack of space (quota, full
#: disk).  Like a connection error it says nothing about the recording.
TARGET_FULL_KIND = "target_full"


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
) -> None:
    """Log an upload attempt to the DB.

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
        recording_id=recording_id,
        filename=filename,
        remote_path=remote_path,
        size_bytes=size_bytes,
        success=success,
        error_message=json.dumps(meta),
        stream=stream,
    )
    session.add(upload_record)


async def settle_recording(session: AsyncSession, recording_id: uuid.UUID) -> None:
    """Mark a recording settled: the archive owes nothing more for it.

    Every file the selection wanted is uploaded, or it wanted none.  The
    Janitor may then delete it in Housekeeping and Defensive (ADR-0040 §2.1).
    The session is flushed, not committed.
    """
    stmt = (
        update(Recording).where(Recording.id == recording_id).values(uploaded_at=datetime.now(UTC))
    )
    await session.execute(stmt)
