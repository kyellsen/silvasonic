"""Microphones: ``GET /microphones`` and ``GET /microphones/{microphone_id}``.

The recording state comes from the database and the Recorders' heartbeats
(``silvasonic.api.activity``).
"""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import ValidationError
from silvasonic.api.activity import activity_of
from silvasonic.api.deps import LiveStatus, Session
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.problems import not_found
from silvasonic.api.routes.microphone_profiles import log_unreadable, profile_document
from silvasonic.core.database.models import Microphone, MicrophoneProfile, Recording
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.microphones import MicrophoneProfile as ProfileConfig
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Microphones"])


def capture_of(profile: MicrophoneProfile | None) -> v1.CaptureConfig | None:
    """What the assigned profile makes the microphone record, or ``None``.

    ``None`` without a profile, and for one that no longer validates, which
    is logged (``silvasonic.api.routes.microphone_profiles``).
    """
    if profile is None:
        return None
    try:
        config = ProfileConfig.model_validate(profile_document(profile))
    except ValidationError as exc:
        log_unreadable(profile.slug, exc)
        return None
    return v1.CaptureConfig(
        sample_rate_hz=config.audio.sample_rate_hz,
        channels=config.audio.channels,
        sample_format=config.audio.sample_format,
        segment_duration_s=config.stream.segment_duration_s,
        raw_enabled=config.stream.raw_enabled,
        processed_enabled=config.stream.processed_enabled,
        gain_db=config.processing.gain_db,
    )


def _statement() -> Select[*tuple[Any, ...]]:
    last_segment = (
        select(func.max(Recording.started_at))
        .where(Recording.microphone_id == Microphone.id)
        .correlate(Microphone)
        .scalar_subquery()
    )
    return (
        select(Microphone, MicrophoneProfile, last_segment.label("last_segment_at"))
        .outerjoin(MicrophoneProfile, MicrophoneProfile.slug == Microphone.profile_slug)
        .order_by(Microphone.first_seen_at, Microphone.id)
    )


def _item(row: Any, heartbeats: Heartbeats) -> v1.Microphone:
    microphone: Microphone = row.Microphone
    return v1.Microphone(
        id=microphone.id,
        hardware_id=microphone.hardware_id,
        name=microphone.name,
        model=microphone.model,
        serial_number=microphone.serial_number,
        # Stored as text; pydantic checks the value against the enum.
        connection_state=microphone.connection_state,  # ty: ignore[invalid-argument-type]
        first_seen_at=microphone.first_seen_at,
        last_seen_at=microphone.last_seen_at,
        enrollment_state=microphone.enrollment_state,  # ty: ignore[invalid-argument-type]
        enabled=microphone.enabled,
        profile_slug=microphone.profile_slug,
        capture=capture_of(row.MicrophoneProfile),
        recording=activity_of(microphone, _utc(row.last_segment_at), heartbeats),
        hardware=dict(microphone.hardware or {}),
    )


def _utc(value: Any) -> datetime | None:
    """A ``max()`` over a time column may come back as stored: epoch microseconds."""
    if value is None or isinstance(value, datetime):
        return value
    return from_epoch_us(int(value))


async def _microphones(
    session: AsyncSession, statement: Select[*tuple[Any, ...]], heartbeats: Heartbeats
) -> list[v1.Microphone]:
    return [_item(row, heartbeats) for row in (await session.execute(statement)).all()]


@router.get("/microphones", response_model=v1.Page[v1.Microphone])
async def list_microphones(
    session: Session,
    heartbeats: LiveStatus,
    enrollment_state: Annotated[v1.EnrollmentState | None, Query()] = None,
    connection_state: Annotated[v1.ConnectionState | None, Query()] = None,
) -> v1.Page[v1.Microphone]:
    """Every microphone the station has seen; one page, as there are few."""
    statement = _statement()
    if enrollment_state is not None:
        statement = statement.where(Microphone.enrollment_state == enrollment_state)
    if connection_state is not None:
        statement = statement.where(Microphone.connection_state == connection_state)
    items = await _microphones(session, statement, heartbeats)
    return v1.Page[v1.Microphone](items=items, next_cursor=None)


@router.get("/microphones/{microphone_id}", response_model=v1.Microphone)
async def get_microphone(
    session: Session, heartbeats: LiveStatus, microphone_id: uuid.UUID
) -> v1.Microphone:
    """One microphone with its recording state."""
    statement = _statement().where(Microphone.id == microphone_id)
    items = await _microphones(session, statement, heartbeats)
    if not items:
        raise not_found("microphone", microphone_id)
    return items[0]
