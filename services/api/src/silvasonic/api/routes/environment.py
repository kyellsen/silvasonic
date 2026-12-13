"""Environment: ``GET /environment/current`` and ``GET /environment/observations`` (ADR-0053 §2.4).

Both operations are gated by the ``weather`` module row in ``modules``: while it
is absent or disabled they answer ``404 module_unavailable`` before parameter
parsing, matching every still-planned operation byte for byte.  All database
queries live in :mod:`silvasonic.api.environment`; this module holds no SQL.
"""

from __future__ import annotations

from datetime import UTC
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime
from silvasonic.api.deps import Session
from silvasonic.api.environment import (
    MAX_WINDOW_BY_BUCKET,
    EnvironmentBucket,
    read_current_environment,
    read_environment_observations,
    weather_module_enabled,
)
from silvasonic.api.station_settings import FALLBACK_TIMEZONE, station_timezone
from silvasonic.apikit.params import (
    ListParam,
    check_range,
    parse_timezone,
    parse_uuids,
    split_list,
)
from silvasonic.apikit.problems import invalid_parameter, module_unavailable
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.quantities import get_quantity


async def require_weather_module(session: Session) -> None:
    """Refuse requests with ``404 module_unavailable`` unless ``weather`` is enabled."""
    if not await weather_module_enabled(session):
        raise module_unavailable()


router = APIRouter(tags=["Environment"], dependencies=[Depends(require_weather_module)])


@router.get("/environment/current", response_model=v1.EnvironmentCurrent)
async def get_current_environment(session: Session) -> v1.EnvironmentCurrent:
    """Newest reading of every available environmental quantity, with station sources."""
    return await read_current_environment(session)


@router.get("/environment/observations", response_model=v1.EnvironmentObservations)
async def get_environment_observations(
    session: Session,
    from_: Annotated[
        AwareDatetime,
        Query(
            alias="from",
            description="Start of the UTC range (inclusive for instant, exclusive for aggregated)",
        ),
    ],
    to: Annotated[
        AwareDatetime,
        Query(
            description="End of the UTC range (exclusive for instant, inclusive for aggregated)",
        ),
    ],
    quantity: ListParam = None,
    source_id: ListParam = None,
    bucket: Annotated[EnvironmentBucket, Query()] = "native",
    timezone: Annotated[str | None, Query()] = None,
) -> v1.EnvironmentObservations:
    """Environmental observations over time for charts, native or aggregated by hour/day."""
    start_utc = from_.astimezone(UTC)
    end_utc = to.astimezone(UTC)
    check_range(start_utc, end_utc)

    max_window = MAX_WINDOW_BY_BUCKET[bucket]
    if end_utc - start_utc > max_window:
        raise invalid_parameter(
            "from",
            "range_too_large",
            f"At most {max_window.days} days per request for bucket={bucket!r}; "
            "narrow 'from' and 'to' or choose a coarser bucket.",
        )

    quantities = list(dict.fromkeys(split_list(quantity)))
    for key in quantities:
        if get_quantity(key) is None:
            raise invalid_parameter(
                "quantity",
                "unknown_quantity",
                f"{key!r} is not in the environmental quantity catalogue.",
            )

    source_ids = list(dict.fromkeys(parse_uuids("source_id", source_id)))

    if bucket == "native":
        if timezone is not None:
            parse_timezone(timezone, FALLBACK_TIMEZONE)
        zone = None
    else:
        zone = parse_timezone(timezone, await station_timezone(session))

    return await read_environment_observations(
        session,
        start=start_utc,
        end=end_utc,
        bucket=bucket,
        zone=zone,
        quantities=quantities,
        source_ids=source_ids,
    )
