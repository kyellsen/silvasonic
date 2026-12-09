"""Microphones: ``GET /microphones``, ``GET`` and ``PATCH /microphones/{microphone_id}``.

The recording state comes from the database and the Recorders' heartbeats
(``silvasonic.api.activity``).

``PATCH`` is a write (``silvasonic.api.writes``): a merge patch of the four
fields a client sets — name, ``enabled``, ``enrollment_state`` and
``profile_slug`` — conditional on the ``ETag`` of ``GET``, a hash of those
four (:func:`etag_of`).  The Controller reads the row in its one-second
reconcile loop and starts or stops this microphone's Recorder; the API sends
no nudge, as for ``PATCH /modules``.  Nothing else is written: the Controller
owns the connection, the hardware facts and the workspace name.

*   **A profile changes only before the first recording.**  A microphone
    takes any profile the station has whose settings validate
    (``422 unknown_profile``, ``422 invalid_profile``).  Once it has a
    recording, it keeps its profile (``409 profile_assigned``): its
    recordings were made with that profile's settings, and one microphone's
    recordings stay one series.  Before that, a profile is changed only
    while the stored state records nothing — switched off or not enrolled
    (``409 microphone_active``); removing it needs the same and ``ignored``
    (below).  Such a change alters the recording settings, not the
    workspace name or its directory: the Controller's scan claims the name
    once, with the first profile, and it stays the microphone's identity
    (``generate_workspace_name``).  The API never writes it.  The state the
    Recorders report is
    no condition: it is a moment's reading, and a Recorder before its first
    heartbeat would read as idle.
*   **Enrolled needs a profile.**  Enrolling a microphone that has no
    profile, stored or sent along, is ``422 profile_required``: the
    Controller records only enrolled microphones with a profile.
*   **A profile is removed only when ignored.**  A pending microphone
    without a profile is what the scan matches a profile onto and enrols:
    removing one is ``422 ignored_required`` unless the microphone is, or in
    the same change becomes, ``ignored``.

The answer is read inside the write transaction, so once the change is
committed only the audit line follows: no later read can turn a stored
change into an error.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import ValidationError
from silvasonic.api.activity import activity_of
from silvasonic.api.auth import require_role
from silvasonic.api.deps import LiveStatus, Session
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.routes.microphone_profiles import log_unreadable, profile_document
from silvasonic.api.writes import Writers, audit, precondition_required, require_match, write
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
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


@router.get(
    "/microphones",
    response_model=v1.Page[v1.Microphone],
    dependencies=[Depends(require_role("viewer"))],
)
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


#: The fields a client writes, in the order :func:`etag_of` hashes them.
WRITABLE = ("name", "enabled", "enrollment_state", "profile_slug")


def etag_of(microphone: Microphone | v1.Microphone) -> str:
    """A strong ETag of what a client can change on the microphone.

    ``microphones`` keeps no revision, and the Controller's scan rewrites
    the connection, ``last_seen_at`` and the hardware facts every second: a
    tag over those would refuse nearly every change.  So the tag is a hash of
    the four writable fields; another client's change to any of them
    changes it.
    """
    values = [getattr(microphone, field) for field in WRITABLE]
    digest = hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
    return f'"{digest[:20]}"'


@router.get(
    "/microphones/{microphone_id}",
    response_model=v1.Microphone,
    dependencies=[Depends(require_role("viewer"))],
)
async def get_microphone(
    session: Session, heartbeats: LiveStatus, microphone_id: uuid.UUID, response: Response
) -> v1.Microphone:
    """One microphone with its recording state, and the ``ETag`` a change names."""
    statement = _statement().where(Microphone.id == microphone_id)
    items = await _microphones(session, statement, heartbeats)
    if not items:
        raise not_found("microphone", microphone_id)
    response.headers["ETag"] = etag_of(items[0])
    return items[0]


def profile_assigned() -> ApiError:
    """The microphone keeps the profile it has (409, ``profile_assigned``)."""
    return ApiError(
        409,
        "profile_assigned",
        "This microphone has recordings made with its profile's settings; it keeps that profile.",
    )


def microphone_active() -> ApiError:
    """The microphone records as stored: switch it off first (409, ``microphone_active``)."""
    return ApiError(
        409,
        "microphone_active",
        "This microphone is switched on and enrolled; switch it off or set it to pending "
        "before its profile changes.",
    )


async def _profile_changeable(writer: AsyncSession, microphone: Microphone) -> None:
    """Refuse to change a stored profile once there is a recording, or while it records."""
    recorded = await writer.scalar(
        select(Recording.id).where(Recording.microphone_id == microphone.id).limit(1)
    )
    if recorded is not None:
        raise profile_assigned()
    if microphone.enabled and microphone.enrollment_state == "enrolled":
        raise microphone_active()


async def _assignable(writer: AsyncSession, slug: str) -> None:
    """Refuse a profile the station lacks or whose settings do not validate (422)."""
    profile = await writer.get(MicrophoneProfile, slug)
    if profile is None:
        raise invalid_parameter(
            "/profile_slug", "unknown_profile", "The station has no profile of this name."
        )
    try:
        ProfileConfig.model_validate(profile_document(profile))
    except ValidationError as exc:
        log_unreadable(profile.slug, exc)
        raise invalid_parameter(
            "/profile_slug",
            "invalid_profile",
            "The settings of this profile do not validate; no Recorder could start with it.",
        ) from None


async def _judged(
    writer: AsyncSession, microphone: Microphone, update: v1.MicrophoneUpdate
) -> dict[str, Any]:
    """The stored fields the merge patch changes, with their new values, once allowed."""
    changes = {
        field: getattr(update, field)
        for field in WRITABLE
        if field in update.model_fields_set and getattr(update, field) != getattr(microphone, field)
    }
    if "profile_slug" in changes:
        if microphone.profile_slug is not None:
            await _profile_changeable(writer, microphone)
        if changes["profile_slug"] is not None:
            await _assignable(writer, changes["profile_slug"])
    profile = changes.get("profile_slug", microphone.profile_slug)
    enrollment = changes.get("enrollment_state", microphone.enrollment_state)
    if "profile_slug" in changes and profile is None and enrollment != "ignored":
        # A pending microphone without a profile is what the scan matches a
        # profile onto: a removed profile would come back, enrolled.
        raise invalid_parameter(
            "/profile_slug",
            "ignored_required",
            "A profile is removed only from an ignored microphone: change to the right "
            "profile instead, or set enrollment_state to ignored in the same change.",
        )
    if changes.get("enrollment_state") == "enrolled" and profile is None:
        raise invalid_parameter(
            "/enrollment_state",
            "profile_required",
            "A microphone is enrolled with a profile; assign one in the same change.",
        )
    return changes


@router.patch(
    "/microphones/{microphone_id}",
    response_model=v1.Microphone,
    dependencies=[Depends(require_role("operator"))],
)
async def update_microphone(
    update: v1.MicrophoneUpdate,
    writers: Writers,
    heartbeats: LiveStatus,
    microphone_id: uuid.UUID,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> v1.Microphone:
    """Rename a microphone, switch it on or off, enrol it or give it its profile."""
    if if_match is None or not if_match.strip():
        raise precondition_required()
    now = datetime.now(UTC)
    async with write(writers) as writer:
        microphone = await writer.get(Microphone, microphone_id)
        if microphone is None:
            raise not_found("microphone", microphone_id)
        require_match(if_match, etag_of(microphone))
        old = {field: getattr(microphone, field) for field in WRITABLE}
        changes = await _judged(writer, microphone, update)
        for field, value in changes.items():
            setattr(microphone, field, value)
        await writer.flush()
        statement = _statement().where(Microphone.id == microphone_id)
        (answer,) = await _microphones(writer, statement, heartbeats)
    for field, value in sorted(changes.items()):
        audit("microphone", str(microphone_id), field, old[field], value, now)
    response.headers["ETag"] = etag_of(answer)
    return answer
