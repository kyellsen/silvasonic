"""Microphone profiles: CRUD on ``/microphone-profiles`` and ``/{profile_slug}``.

A profile is a row of ``microphone_profiles`` (ADR-0016): the Controller
keeps ``slug``, ``name`` and ``description`` in columns and the sections
(``audio``, ``processing``, ``stream``, plus ``manufacturer`` / ``model``) in
``config``.  Put back together, the row is validated with the model the
Recorder runs on.  Built-in profiles are read-only (``409``), and a profile
assigned to any microphone cannot be deleted (``409``).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from silvasonic.api.audit import record_audit
from silvasonic.api.auth import (
    RequireAdmin,
    client_ip_for_log,
    request_id_of,
    require_role,
)
from silvasonic.api.deps import EventFeed, Session, Settings
from silvasonic.api.writes import Writers, audit, write
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.database.models import Microphone, MicrophoneProfile
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.microphones import MicrophoneProfile as ProfileConfig
from sqlalchemy import exists, select

logger = structlog.get_logger()

router = APIRouter(tags=["Microphone Profiles"])

#: Contract ``Slug`` pattern (``docs/api/openapi.yaml``).
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
SLUG_MAX_LENGTH = 100


def profile_document(profile: MicrophoneProfile) -> dict[str, Any]:
    """The stored profile as one document: its sections and the columns beside them."""
    config = profile.config if isinstance(profile.config, dict) else {}
    return {
        **config,
        "slug": profile.slug,
        "name": profile.name,
        "description": profile.description,
    }


def _stored_config(body: ProfileConfig) -> dict[str, Any]:
    """The JSON ``config`` column stored beside ``slug``, ``name`` and ``description``."""
    return body.model_dump(mode="json", exclude={"slug", "name", "description"})


def _validate_slug(slug: str) -> None:
    if len(slug) > SLUG_MAX_LENGTH or not SLUG_PATTERN.fullmatch(slug):
        raise invalid_parameter(
            "/slug",
            "invalid_format",
            "Slug must use lowercase letters, digits, hyphens or underscores (max 100 chars).",
        )


def _validate_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise invalid_parameter("/name", "missing", "Name must not be empty.")
    return cleaned


def log_unreadable(slug: str, exc: ValidationError) -> None:
    """Log a profile that does not validate.

    The fields at fault, not the message: it may quote the stored values.
    """
    logger.warning(
        "api.profile_unreadable",
        profile_slug=slug,
        fields=[".".join(str(part) for part in error["loc"]) for error in exc.errors()],
    )


def profile_of(row: Any) -> v1.MicrophoneProfile | None:
    """One row as the contract shows it, or ``None`` if its profile does not validate."""
    profile: MicrophoneProfile = row.MicrophoneProfile
    try:
        return v1.MicrophoneProfile.model_validate(
            {**profile_document(profile), "built_in": profile.built_in, "in_use": row.in_use}
        )
    except ValidationError as exc:
        log_unreadable(profile.slug, exc)
        return None


@router.get(
    "/microphone-profiles",
    response_model=v1.Page[v1.MicrophoneProfile],
    dependencies=[Depends(require_role("viewer"))],
)
async def list_microphone_profiles(session: Session) -> v1.Page[v1.MicrophoneProfile]:
    """Built-in and custom profiles, by slug; one page, as there are few."""
    in_use = exists().where(Microphone.profile_slug == MicrophoneProfile.slug)
    rows = (
        await session.execute(
            select(MicrophoneProfile, in_use.label("in_use")).order_by(MicrophoneProfile.slug)
        )
    ).all()
    items = [item for row in rows if (item := profile_of(row)) is not None]
    return v1.Page[v1.MicrophoneProfile](items=items, next_cursor=None)


@router.post(
    "/microphone-profiles",
    response_model=v1.MicrophoneProfile,
    status_code=201,
)
async def create_microphone_profile(
    body: ProfileConfig,
    principal: RequireAdmin,
    request: Request,
    writers: Writers,
    settings: Settings,
    event_hub: EventFeed,
) -> v1.MicrophoneProfile:
    """Add a custom microphone profile."""
    _validate_slug(body.slug)
    name = _validate_name(body.name)
    now = datetime.now(UTC)

    async with write(writers) as db:
        existing = await db.get(MicrophoneProfile, body.slug)
        if existing is not None:
            raise ApiError(409, "conflict", f"Profile {body.slug!r} already exists.")

        profile = MicrophoneProfile(
            slug=body.slug,
            name=name,
            description=body.description,
            config=_stored_config(body),
            built_in=False,
        )
        db.add(profile)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="microphone_profile.created",
            target_type="microphone_profile",
            target_id=profile.slug,
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={
                "slug": profile.slug,
                "name": profile.name,
                "sample_rate_hz": body.audio.sample_rate_hz,
            },
            occurred_at=now,
        )
        result = v1.MicrophoneProfile.model_validate(
            {**profile_document(profile), "built_in": False, "in_use": False}
        )

    audit("microphone_profile", profile.slug, "created", None, profile.name, now)
    event_hub.publish(
        "microphone_profile.created",
        subject=v1.ResourceRef(type="microphone_profile", id=profile.slug),
        data={"slug": profile.slug, "name": profile.name},
        time=now,
    )
    return result


@router.get(
    "/microphone-profiles/{profile_slug}",
    response_model=v1.MicrophoneProfile,
    dependencies=[Depends(require_role("viewer"))],
)
async def get_microphone_profile(
    profile_slug: str,
    session: Session,
) -> v1.MicrophoneProfile:
    """Return one microphone profile by slug."""
    in_use = exists().where(Microphone.profile_slug == MicrophoneProfile.slug)
    row = (
        await session.execute(
            select(MicrophoneProfile, in_use.label("in_use")).where(
                MicrophoneProfile.slug == profile_slug
            )
        )
    ).one_or_none()
    if row is None:
        raise not_found("microphone_profile", profile_slug)
    item = profile_of(row)
    if item is None:
        raise ApiError(
            409,
            "profile_invalid",
            f"The stored microphone profile {profile_slug!r} does not validate.",
        )
    return item


@router.put(
    "/microphone-profiles/{profile_slug}",
    response_model=v1.MicrophoneProfile,
)
async def replace_microphone_profile(
    profile_slug: str,
    body: ProfileConfig,
    principal: RequireAdmin,
    request: Request,
    writers: Writers,
    settings: Settings,
    event_hub: EventFeed,
) -> v1.MicrophoneProfile:
    """Replace a custom microphone profile; built-in profiles are read-only (409)."""
    _validate_slug(body.slug)
    if body.slug != profile_slug:
        raise invalid_parameter(
            "/slug",
            "slug_mismatch",
            "Body slug must match the path profile_slug.",
        )
    name = _validate_name(body.name)
    now = datetime.now(UTC)

    async with write(writers) as db:
        profile = await db.get(MicrophoneProfile, profile_slug)
        if profile is None:
            raise not_found("microphone_profile", profile_slug)
        if profile.built_in:
            raise ApiError(409, "conflict", f"Built-in profile {profile_slug!r} is read-only.")

        old_name = profile.name
        profile.name = name
        profile.description = body.description
        profile.config = _stored_config(body)

        in_use = bool(
            (
                await db.execute(select(exists().where(Microphone.profile_slug == profile_slug)))
            ).scalar_one()
        )
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="microphone_profile.updated",
            target_type="microphone_profile",
            target_id=profile_slug,
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={
                "slug": profile_slug,
                "name": profile.name,
                "sample_rate_hz": body.audio.sample_rate_hz,
            },
            occurred_at=now,
        )
        result = v1.MicrophoneProfile.model_validate(
            {**profile_document(profile), "built_in": False, "in_use": in_use}
        )

    audit("microphone_profile", profile_slug, "replaced", old_name, profile.name, now)
    event_hub.publish(
        "microphone_profile.updated",
        subject=v1.ResourceRef(type="microphone_profile", id=profile_slug),
        data={"slug": profile_slug, "name": profile.name},
        time=now,
    )
    return result


@router.delete(
    "/microphone-profiles/{profile_slug}",
    status_code=204,
)
async def delete_microphone_profile(
    profile_slug: str,
    principal: RequireAdmin,
    request: Request,
    writers: Writers,
    settings: Settings,
    event_hub: EventFeed,
) -> None:
    """Delete a custom microphone profile that no microphone uses."""
    now = datetime.now(UTC)

    async with write(writers) as db:
        profile = await db.get(MicrophoneProfile, profile_slug)
        if profile is None:
            raise not_found("microphone_profile", profile_slug)
        if profile.built_in:
            raise ApiError(409, "conflict", f"Built-in profile {profile_slug!r} is read-only.")
        in_use = bool(
            (
                await db.execute(select(exists().where(Microphone.profile_slug == profile_slug)))
            ).scalar_one()
        )
        if in_use:
            raise ApiError(
                409,
                "conflict",
                f"Profile {profile_slug!r} is currently assigned to a microphone.",
            )

        old_name = profile.name
        await db.delete(profile)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="microphone_profile.deleted",
            target_type="microphone_profile",
            target_id=profile_slug,
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"slug": profile_slug, "name": old_name},
            occurred_at=now,
        )

    audit("microphone_profile", profile_slug, "deleted", old_name, None, now)
    event_hub.publish(
        "microphone_profile.deleted",
        subject=v1.ResourceRef(type="microphone_profile", id=profile_slug),
        data={"slug": profile_slug},
        time=now,
    )
