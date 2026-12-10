"""The stored ``station`` section as the API reads and writes it, and its time zone.

One reading for every route: the identity resource, the statistics' local
days and hours, and the upload window of ``GET /sync`` all take the time zone
from here, resolved by core's :func:`station_zone` as the Upload Worker
resolves it.  Both ``PATCH /station`` and first-time station claim
(:func:`silvasonic.api.auth.setup.claim_station`) validate and persist station
metadata through :func:`validate_station_update` and
:func:`apply_station_update` here.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import ValidationError
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.apikit.problems import ApiError, field_errors, invalid_parameter
from silvasonic.core.archive import station_zone
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.settings import StationSettings, valid_section
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

#: The time zone of local days and hours while the station has none set.
FALLBACK_TIMEZONE = "UTC"


def settings_of(value: Any) -> StationSettings:
    """The stored ``station`` section, each field the model refuses at its default.

    Core's rule for every service (:func:`valid_section`): a stored value the
    model refuses — a latitude beyond ±90°, say — costs that field alone, so
    the station's routes answer instead of failing, and an unusable location
    shows as a missing one.  The API runs on no earlier value, so a refused
    field takes the default, as a service does at its first start.
    """
    settings, rejected = valid_section(StationSettings, value, None)
    if rejected:
        # Field names only: a refused value may be anything the row holds.
        logger.warning(
            "api.station_settings_invalid", fields=sorted({field.field for field in rejected})
        )
    return settings


def validate_station_update(
    update: v1.StationUpdate | Mapping[str, Any],
    *,
    pointer_prefix: str = "",
) -> v1.StationUpdate:
    """Validate a station merge patch with the exact rules of ``PATCH /station``."""
    if isinstance(update, v1.StationUpdate):
        validated = update
    else:
        try:
            validated = v1.StationUpdate.model_validate(dict(update))
        except ValidationError as exc:
            prefix = tuple(part for part in pointer_prefix.strip("/").split("/") if part)
            prefixed = [
                {**err, "loc": ("body", *prefix, *err.get("loc", ()))} for err in exc.errors()
            ]
            raise ApiError(
                422,
                "validation_failed",
                "The request has an invalid parameter.",
                errors=field_errors(prefixed),
            ) from exc

    if "language" in validated.model_fields_set and validated.language != STATION_LANGUAGE:
        raise invalid_parameter(
            f"{pointer_prefix}/language",
            "not_allowed",
            f"The station speaks {STATION_LANGUAGE!r} until it keeps a language of its own.",
        )
    return validated


def station_update_changes(update: v1.StationUpdate, stored: StationSettings) -> dict[str, Any]:
    """The stored fields the merge patch changes, with their new values."""
    new: dict[str, Any] = {}
    if "name" in update.model_fields_set:
        new["name"] = update.name
    if "timezone" in update.model_fields_set:
        new["timezone"] = update.timezone
    if "location" in update.model_fields_set:
        location = update.location
        if location is None:
            new |= {"latitude": None, "longitude": None}
        else:
            new |= {"latitude": location.latitude, "longitude": location.longitude}
    return {field: value for field, value in new.items() if getattr(stored, field) != value}


async def apply_station_update(
    session: AsyncSession,
    update: v1.StationUpdate | Mapping[str, Any],
    *,
    row: SettingsSection | None = None,
    stored: StationSettings | None = None,
    validated: bool = False,
    create_if_missing: bool = False,
    now: datetime | None = None,
    pointer_prefix: str = "",
) -> tuple[StationSettings, dict[str, Any]]:
    """Validate and apply a ``StationUpdate`` to the ``station`` settings row.

    Returns ``(stored_before, changes)``.  When ``row`` already exists and no
    field changes, the row is left untouched so its ``revision`` does not move.
    Callers that already validated *update* (``validated=True``) or already
    decoded *row* via :func:`settings_of` (*stored*) avoid duplicate validation
    and duplicate ``api.station_settings_invalid`` warnings (L-6).
    """
    checked = (
        update
        if validated and isinstance(update, v1.StationUpdate)
        else validate_station_update(update, pointer_prefix=pointer_prefix)
    )
    target = row if row is not None else await session.get(SettingsSection, "station")
    if target is None:
        if not create_if_missing:
            raise LookupError("Station settings section does not exist.")
        created = StationSettings(id=uuid7())
        changes = station_update_changes(checked, created)
        base = created.model_dump(mode="json")
        session.add(
            SettingsSection(
                section="station",
                value={**base, **changes},
                updated_at=now or datetime.now(UTC),
            )
        )
        return created, changes

    current = stored if stored is not None else settings_of(target.value)
    changes = station_update_changes(checked, current)
    updates: dict[str, Any] = dict(changes)
    if create_if_missing and current.id is None:
        updates["id"] = str(uuid7())
    if updates:
        # A new dict: the JSON column notices assignment, not mutation.
        target.value = {**target.value, **updates}
        if now is not None:
            target.updated_at = now
    return current, changes


async def station_settings(session: AsyncSession) -> StationSettings:
    """The station's settings; the defaults before the Controller seeds them."""
    row = await session.get(SettingsSection, "station")
    return settings_of(row.value) if row is not None else StationSettings()


async def station_timezone(session: AsyncSession) -> str:
    """The IANA time zone of local days and hours: the station's, else UTC.

    A stored name the time zone database cannot load is logged and replaced
    by UTC (core's :func:`station_zone`), so a request that names no time
    zone never fails on it.
    """
    name = (await station_settings(session)).timezone
    _, problem = station_zone(name)
    if problem == "unknown_timezone":
        logger.warning("api.station_timezone_unknown", timezone=name)
    return FALLBACK_TIMEZONE if name is None or problem is not None else name
