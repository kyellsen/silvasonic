"""Stations: the list, one station, forgetting one, and its daily detection counts.

A station's state is its last report's until the station falls silent
(ADR-0047 §2.6).  What the report says is stored when it arrives; silence
is a matter of the time of reading, so it is decided here, in SQL for the
filter and by the same :class:`~silvasonic.fleet.judgement.SilenceRule` for
each answer.

The report in an answer is the stored document, as the station sent it:
a field the Station API gains reaches the Console without a new server.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import (
    DEFAULT_LIMIT,
    Cursor,
    From,
    Limit,
    ListParam,
    To,
    check_range,
    parse_choices,
)
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.alerts import AlertCode
from silvasonic.core.schemas.fleet import AlertCounts, FleetStationHead, StationReport
from silvasonic.fleet import models
from silvasonic.fleet.deps import ListeningSince, Now, Session, Settings, WriteSession
from silvasonic.fleet.judgement import DEGRADED, SILENT, STATES, SilenceRule, degraded_reasons
from silvasonic.fleet.reports import timezone_of
from sqlalchemy import (
    ColumnElement,
    and_,
    collate,
    delete,
    exists,
    func,
    not_,
    or_,
    select,
    true,
)

router = APIRouter(tags=["Stations"])

#: The one bucket of the timeline the server can answer: it keeps daily counts.
DAY = "day"

_NAME = collate(models.Station.name, "NOCASE")

#: Stations are listed by name, without regard to case; the id breaks a tie.
ORDER = SortOrder("name", (_NAME, models.Station.id), (False, False), (str, uuid.UUID))


def _active_alerts(severity: str) -> ColumnElement[int]:
    """The number of a station's unresolved alerts of one severity."""
    return (
        select(func.count())
        .select_from(models.Alert)
        .where(
            models.Alert.station_id == models.Station.id,
            models.Alert.resolved_at.is_(None),
            models.Alert.severity == severity,
        )
        .correlate(models.Station)
        .scalar_subquery()
    )


#: Whether a station's ``station.silent`` alert is active.
_SILENT_ALERT = exists().where(
    models.Alert.station_id == models.Station.id,
    models.Alert.code == AlertCode.STATION_SILENT.value,
    models.Alert.resolved_at.is_(None),
)

_STATIONS = select(
    models.Station,
    _active_alerts("critical").label("critical_count"),
    _active_alerts("warning").label("warning_count"),
    _SILENT_ALERT.label("silent_alert"),
)


def silent_condition(rule: SilenceRule) -> ColumnElement[bool]:
    """:meth:`SilenceRule.shown` in SQL: the stations shown as silent."""
    judged = true() if rule.listened else _SILENT_ALERT
    return and_(models.Station.last_report_at <= rule.cutoff, judged)


def state_condition(states: list[str], rule: SilenceRule) -> ColumnElement[bool]:
    """The condition for stations whose state is one of ``states``.

    A station shown as silent is ``silent`` whatever its last report said.
    """
    silent = silent_condition(rule)
    reported = [state for state in states if state != SILENT]
    conditions: list[ColumnElement[bool]] = []
    if SILENT in states:
        conditions.append(silent)
    if reported:
        conditions.append(and_(not_(silent), models.Station.report_state.in_(reported)))
    return or_(*conditions)


def _degraded_reasons_of(station: models.Station, *, state: str) -> list[str]:
    """Server-side reasons when ``state`` is ``degraded``; empty otherwise."""
    if state != DEGRADED or station.report is None:
        return []
    try:
        parsed = StationReport.model_validate(station.report)
    except ValidationError:
        return []
    return degraded_reasons(parsed, clock_offset_s=station.clock_offset_s)


def station_document(row: Any, rule: SilenceRule) -> dict[str, Any]:
    """``FleetStation`` as JSON: the server's own fields and the report as stored."""
    station: models.Station = row.Station
    if station.last_report_at is None:
        silent = False
        state = "pending"
    else:
        silent = rule.shown(station.last_report_at, alerted=bool(row.silent_alert))
        state = SILENT if silent else (station.report_state or "pending")
    head = FleetStationHead(
        id=station.id,
        name=station.name,
        state=state,
        degraded_reasons=_degraded_reasons_of(station, state=state),
        first_report_at=station.first_report_at,
        last_report_at=station.last_report_at,
        silent_since=station.last_report_at if silent else None,
        clock_offset_s=station.clock_offset_s,
        alerts=AlertCounts(critical_count=row.critical_count, warning_count=row.warning_count),
    )
    return head.model_dump(mode="json") | {"report": station.report}


@router.get("/stations")
async def list_stations(
    session: Session,
    settings: Settings,
    now: Now,
    listening_since: ListeningSince,
    state: ListParam = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> JSONResponse:
    """Every station that has reported, with its last report, ordered by name."""
    rule = SilenceRule.at(now, listening_since=listening_since, silent_after=settings.silent_after)
    statement = _STATIONS
    states = parse_choices("state", state, STATES)
    if states:
        statement = statement.where(state_condition(states, rule))
    items, next_cursor = await fetch_page(
        session,
        statement,
        ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (row.Station.name, row.Station.id),
        item_of=lambda row: station_document(row, rule),
    )
    return JSONResponse({"items": items, "next_cursor": next_cursor})


@router.get("/stations/{station_id}")
async def get_station(
    session: Session,
    settings: Settings,
    now: Now,
    listening_since: ListeningSince,
    station_id: uuid.UUID,
) -> JSONResponse:
    """One station with its last report."""
    row = (await session.execute(_STATIONS.where(models.Station.id == station_id))).first()
    if row is None:
        raise not_found("station", station_id)
    rule = SilenceRule.at(now, listening_since=listening_since, silent_after=settings.silent_after)
    return JSONResponse(station_document(row, rule))


@router.delete("/stations/{station_id}", status_code=204, response_class=Response)
async def delete_station(
    request: Request, session: WriteSession, station_id: uuid.UUID
) -> Response:
    """Forget a station: its reports, daily counts, alerts and tokens go with it.

    The tokens are deleted with the station, so its next report is refused
    and it needs a new token to appear again.
    """
    deleted = await session.execute(
        delete(models.Station).where(models.Station.id == station_id).returning(models.Station.id)
    )
    if deleted.first() is None:
        raise not_found("station", station_id)
    await session.commit()
    request.app.state.alert_drops.forget(station_id)
    return Response(status_code=204)


@router.get("/stations/{station_id}/stats/detections/timeline", response_model=v1.DetectionTimeline)
async def get_detection_timeline(
    session: Session,
    station_id: uuid.UUID,
    bucket: Annotated[str, Query()],
    from_: From = None,
    to: To = None,
) -> v1.DetectionTimeline:
    """Detections and species per day, as the station counted them.

    The station's ``GET /stats/detections/timeline``, answered from the days
    it reported.  A day it never reported is left out.
    """
    if bucket != DAY:
        raise invalid_parameter(
            "bucket", "not_supported", "The fleet server keeps daily counts: bucket must be 'day'."
        )
    check_range(from_, to)
    station = await session.get(models.Station, station_id)
    if station is None:
        raise not_found("station", station_id)
    statement = (
        select(models.DailyCount)
        .where(models.DailyCount.station_id == station_id)
        .order_by(models.DailyCount.day_start)
    )
    if from_ is not None:
        statement = statement.where(models.DailyCount.day_start >= from_)
    if to is not None:
        statement = statement.where(models.DailyCount.day_start < to)
    days = (await session.execute(statement)).scalars()
    return v1.DetectionTimeline(
        bucket=DAY,
        timezone=timezone_of(station.report),
        items=[
            v1.TimelineBucket(
                start=day.day_start,
                detection_count=day.detection_count,
                species_count=day.species_count,
            )
            for day in days
        ],
    )


@router.api_route(
    "/stations/{station_id}/{resource:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def station_resource_unavailable(station_id: uuid.UUID, resource: str) -> Response:
    """Any other station path: the fleet server holds no such resource.

    A station resource keeps its path under ``/stations/{station_id}/`` when
    the fleet server serves it.  Stage 1 serves the daily timeline alone;
    the history of reports (``/reports``) is reserved.
    """
    raise ApiError(
        404,
        "module_unavailable",
        f"The fleet server holds no '{resource}' of a station.",
    )
