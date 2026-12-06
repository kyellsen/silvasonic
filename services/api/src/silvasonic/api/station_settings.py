"""The stored ``station`` section as the API reads it, and the station's time zone.

One reading for every route: the identity resource, the statistics' local
days and hours, and the upload window of ``GET /sync`` all take the time zone
from here, resolved by core's :func:`station_zone` as the Upload Worker
resolves it.
"""

from typing import Any

import structlog
from silvasonic.core.archive import station_zone
from silvasonic.core.database.models import SettingsSection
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
