"""Microphone profiles: ``GET /microphone-profiles`` — reading only.

A profile is a row of ``microphone_profiles`` (ADR-0016): the Controller
keeps ``slug``, ``name`` and ``description`` in columns and the sections
(``audio``, ``processing``, ``stream``) in ``config``.  Put back together,
the row is validated with the model the Recorder runs on.  A profile that no
longer validates is logged and left out of the list, as a microphone's
``capture`` is then ``null``.  Adding, replacing and deleting a
profile restart recordings and wait for their own decision.
"""

from typing import Any

import structlog
from fastapi import APIRouter, Depends
from pydantic import ValidationError
from silvasonic.api.auth import require_role
from silvasonic.api.deps import Session
from silvasonic.core.database.models import Microphone, MicrophoneProfile
from silvasonic.core.schemas import api as v1
from sqlalchemy import exists, select

logger = structlog.get_logger()

router = APIRouter(tags=["Microphone Profiles"], dependencies=[Depends(require_role("viewer"))])


def profile_document(profile: MicrophoneProfile) -> dict[str, Any]:
    """The stored profile as one document: its sections and the columns beside them."""
    config = profile.config if isinstance(profile.config, dict) else {}
    return {
        **config,
        "slug": profile.slug,
        "name": profile.name,
        "description": profile.description,
    }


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


@router.get("/microphone-profiles", response_model=v1.Page[v1.MicrophoneProfile])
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
