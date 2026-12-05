"""Audit logger for Cloud Sync uploads.

Records upload attempts to the immutable `uploads` table and signals the Janitor
by setting `recordings.uploaded_at` upon success.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from silvasonic.core.database.models.recordings import Recording, Upload
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

#: ``kind`` in an upload's ``error_message`` of an attempt that never reached
#: the remote (network down, DNS, timeout).
CONNECTION_ERROR_KIND = "connection"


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
) -> None:
    """Log an upload attempt to the DB and update recording status on success.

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
    """
    # Create the immutable audit log entry
    # We stuff duration into a structured error_message/metadata field since
    # we don't have a dedicated duration_s column to keep the schema simple (KISS).
    meta: dict[str, Any] = {"duration_s": round(duration_s, 2)}
    if error_message:
        meta["error"] = error_message
    if connection_error:
        meta["kind"] = CONNECTION_ERROR_KIND

    upload_record = Upload(
        recording_id=recording_id,
        filename=filename,
        remote_path=remote_path,
        size_bytes=size_bytes,
        success=success,
        error_message=json.dumps(meta),
    )
    session.add(upload_record)

    # If successful, mark the recording as uploaded so Janitor can delete it later
    if success:
        from datetime import UTC, datetime

        stmt = (
            update(Recording)
            .where(Recording.id == recording_id)
            .values(uploaded_at=datetime.now(UTC))
        )
        await session.execute(stmt)
