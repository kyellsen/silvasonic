"""Microphones: ``GET /microphones`` and ``GET /microphones/{microphone_id}``."""

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Query
from pydantic import ValidationError
from silvasonic.api.deps import Session
from silvasonic.api.problems import not_found
from silvasonic.core.database.models import Microphone, MicrophoneProfile, Recording
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.microphones import MicrophoneProfile as ProfileConfig
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

router = APIRouter(tags=["Microphones"])


def capture_of(config: Mapping[str, Any] | None, slug: str | None) -> v1.CaptureConfig | None:
    """What the assigned profile makes the microphone record, or ``None``.

    ``microphone_profiles.config`` holds the full profile (ADR-0016); one that
    no longer validates is logged and shown as no capture configuration.
    """
    if config is None:
        return None
    try:
        profile = ProfileConfig.model_validate(config)
    except ValidationError as exc:
        logger.warning("api.profile_unreadable", profile_slug=slug, error=str(exc))
        return None
    return v1.CaptureConfig(
        sample_rate_hz=profile.audio.sample_rate_hz,
        channels=profile.audio.channels,
        sample_format=profile.audio.sample_format,
        segment_duration_s=profile.stream.segment_duration_s,
        raw_enabled=profile.stream.raw_enabled,
        processed_enabled=profile.stream.processed_enabled,
        gain_db=profile.processing.gain_db,
    )


def activity_of(microphone: Microphone, last_segment_at: datetime | None) -> v1.RecordingActivity:
    """The recording state the database can tell.

    A microphone that is switched off, not enrolled or disconnected is
    ``stopped`` (the contract's definition).  Whether any other one records
    right now is in the Recorder's heartbeat, which this step does not read:
    its state is ``unknown``.
    """
    stopped = (
        not microphone.enabled
        or microphone.enrollment_state != "enrolled"
        or microphone.connection_state != "connected"
    )
    return v1.RecordingActivity(
        state="stopped" if stopped else "unknown", last_segment_at=last_segment_at
    )


def _statement() -> Select[*tuple[Any, ...]]:
    last_segment = (
        select(func.max(Recording.started_at))
        .where(Recording.microphone_id == Microphone.id)
        .correlate(Microphone)
        .scalar_subquery()
    )
    return (
        select(Microphone, MicrophoneProfile.config, last_segment.label("last_segment_at"))
        .outerjoin(MicrophoneProfile, MicrophoneProfile.slug == Microphone.profile_slug)
        .order_by(Microphone.first_seen_at, Microphone.id)
    )


def _item(row: Any) -> v1.Microphone:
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
        capture=capture_of(row.config, microphone.profile_slug),
        recording=activity_of(microphone, _utc(row.last_segment_at)),
        hardware=dict(microphone.hardware or {}),
    )


def _utc(value: Any) -> datetime | None:
    """A ``max()`` over a time column may come back as stored: epoch microseconds."""
    if value is None or isinstance(value, datetime):
        return value
    return from_epoch_us(int(value))


async def _microphones(
    session: AsyncSession, statement: Select[*tuple[Any, ...]]
) -> list[v1.Microphone]:
    return [_item(row) for row in (await session.execute(statement)).all()]


@router.get("/microphones", response_model=v1.Page[v1.Microphone])
async def list_microphones(
    session: Session,
    enrollment_state: Annotated[v1.EnrollmentState | None, Query()] = None,
    connection_state: Annotated[v1.ConnectionState | None, Query()] = None,
) -> v1.Page[v1.Microphone]:
    """Every microphone the station has seen; one page, as there are few."""
    statement = _statement()
    if enrollment_state is not None:
        statement = statement.where(Microphone.enrollment_state == enrollment_state)
    if connection_state is not None:
        statement = statement.where(Microphone.connection_state == connection_state)
    return v1.Page[v1.Microphone](items=await _microphones(session, statement), next_cursor=None)


@router.get("/microphones/{microphone_id}", response_model=v1.Microphone)
async def get_microphone(session: Session, microphone_id: uuid.UUID) -> v1.Microphone:
    """One microphone with its recording state."""
    items = await _microphones(session, _statement().where(Microphone.id == microphone_id))
    if not items:
        raise not_found("microphone", microphone_id)
    return items[0]
