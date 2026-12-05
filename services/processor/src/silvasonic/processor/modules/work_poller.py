"""Work poller for discovering pending uploads."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from silvasonic.core.database.models.recordings import Recording, Upload
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.types import UTCDateTime
from silvasonic.processor.modules.audit_logger import CONNECTION_ERROR_KIND
from sqlalchemy import case, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: How long a recording held back after ``max_retries`` failures waits for
#: its next attempt.
RETRY_COOLDOWN = timedelta(hours=6)


@dataclass
class PendingUpload:
    """A recording that needs to be uploaded."""

    recording_id: uuid.UUID
    raw_path: Path
    hardware_id: str
    station_name: str
    started_at: datetime
    profile_slug: str


async def find_pending_uploads(
    session: AsyncSession,
    recordings_dir: Path,
    batch_size: int = 50,
    max_retries: int = 3,
    retry_cooldown: timedelta = RETRY_COOLDOWN,
    now: datetime | None = None,
) -> list[PendingUpload]:
    """Find recordings that haven't been uploaded and haven't been deleted.

    A recording that failed ``max_retries`` times is held back, so a file
    the remote refuses does not block every batch.  Only failures at the
    recording count: an attempt that never reached the remote (``"kind":
    "connection"`` in its ``error_message``) says nothing about it.  A held
    back recording gets another attempt once ``retry_cooldown`` has passed
    since its last counted failure; failing again holds it back again.

    Args:
        session: Active database session.
        recordings_dir: Root of the Recorder workspace.  Prepended to the
            relative ``raw_path`` column to produce absolute paths.
        batch_size: Max number of recordings to return.
        max_retries: Counted failures after which a recording is held back.
        retry_cooldown: How long a held back recording waits for its next attempt.
        now: The current time (tests).

    Returns:
        A list of PendingUpload objects representing recordings to upload.
    """
    now = now if now is not None else datetime.now(UTC)
    # The kind of a failure, read only from a valid JSON error_message
    kind = case(
        (
            func.json_valid(Upload.error_message) == 1,
            func.json_extract(Upload.error_message, "$.kind"),
        )
    )
    # Subquery: failures at the recording, and the last of them
    failed_attempts = (
        select(
            Upload.recording_id,
            func.count().label("attempt_count"),
            func.max(Upload.attempted_at).label("last_failed_at"),
        )
        .where(Upload.success.is_(False))
        .where(kind.is_distinct_from(CONNECTION_ERROR_KIND))
        .group_by(Upload.recording_id)
        .subquery()
    )

    stmt = (
        select(Recording, Microphone.hardware_id, Microphone.profile_slug)
        .join(Microphone, Recording.microphone_id == Microphone.id)
        .outerjoin(failed_attempts, Recording.id == failed_attempts.c.recording_id)
        .where(Recording.uploaded_at.is_(None))
        .where(Recording.deleted_at.is_(None))
        .where(
            # Never failed at the recording, fewer than max_retries times,
            # or held back long enough
            (failed_attempts.c.attempt_count.is_(None))
            | (failed_attempts.c.attempt_count < max_retries)
            | (type_coerce(failed_attempts.c.last_failed_at, UTCDateTime()) <= now - retry_cooldown)
        )
        .order_by(Recording.started_at.asc())
        .limit(batch_size)
    )

    result = await session.execute(stmt)
    rows = result.all()

    pending = []
    for recording, hardware_id, profile_slug in rows:
        if profile_slug is None:
            # The remote path is built from the profile; without one there is none.
            log.warning(
                "work_poller.microphone_without_profile",
                recording_id=str(recording.id),
                hardware_id=hardware_id,
            )
            continue
        pending.append(
            PendingUpload(
                recording_id=recording.id,
                raw_path=recordings_dir / recording.raw_path,
                hardware_id=hardware_id,
                station_name="",  # Caller fills this in
                started_at=recording.started_at,
                profile_slug=profile_slug,
            )
        )

    return pending
