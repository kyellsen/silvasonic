"""Alerts: ``GET /alerts``, what the server found wrong and when it ended.

A station keeps no history of its own alerts, so this list is the place to
look up what was disturbed when: an alert stays after it is resolved, with
the time it was raised and the time it ended.
"""

import uuid

from fastapi import APIRouter, Response
from silvasonic.api.pagination import SortOrder, fetch_page
from silvasonic.api.params import (
    DEFAULT_LIMIT,
    Cursor,
    Limit,
    ListParam,
    parse_choices,
    parse_uuids,
)
from silvasonic.api.problems import ApiError
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import FleetAlert, ResourceRef
from silvasonic.fleet import models
from silvasonic.fleet.deps import Session
from sqlalchemy import ColumnElement, Integer, false, or_, select, type_coerce

router = APIRouter(tags=["Alerts"])

ACTIVE = "active"
ACKNOWLEDGED = "acknowledged"
RESOLVED = "resolved"

#: Every value of the contract's ``AlertState``.
ALERT_STATES = (ACTIVE, ACKNOWLEDGED, RESOLVED)

_RAISED_US = type_coerce(models.Alert.raised_at, Integer())

#: Newest first; the id breaks a tie.
ORDER = SortOrder("-raised_at", (_RAISED_US, models.Alert.id), (True, True), (int, uuid.UUID))


def alert_of(alert: models.Alert) -> FleetAlert:
    """The contract's ``FleetAlert`` of a stored alert."""
    subject = None
    if alert.subject_type is not None and alert.subject_id is not None:
        subject = ResourceRef(type=alert.subject_type, id=alert.subject_id)
    return FleetAlert(
        id=alert.id,
        station_id=alert.station_id,
        code=alert.code,
        # Stored as text; pydantic checks the value against the enum.
        severity=alert.severity,  # ty: ignore[invalid-argument-type]
        state=ACTIVE if alert.resolved_at is None else RESOLVED,
        subject=subject,
        params=dict(alert.params or {}),
        raised_at=alert.raised_at,
        resolved_at=alert.resolved_at,
    )


def state_condition(states: list[str]) -> ColumnElement[bool]:
    """The condition for alerts in one of ``states``.

    Nothing is acknowledged in stage 1, so that state alone matches no alert.
    """
    conditions: list[ColumnElement[bool]] = []
    if ACTIVE in states:
        conditions.append(models.Alert.resolved_at.is_(None))
    if RESOLVED in states:
        conditions.append(models.Alert.resolved_at.is_not(None))
    return or_(*conditions) if conditions else false()


@router.get("/alerts", response_model=v1.Page[FleetAlert])
async def list_alerts(
    session: Session,
    state: ListParam = None,
    station_id: ListParam = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[FleetAlert]:
    """Silent stations and stalled microphones, newest first, resolved ones included."""
    statement = select(models.Alert)
    states = parse_choices("state", state, ALERT_STATES)
    if states:
        statement = statement.where(state_condition(states))
    stations = parse_uuids("station_id", station_id)
    if stations:
        statement = statement.where(models.Alert.station_id.in_(stations))
    items, next_cursor = await fetch_page(
        session,
        statement,
        ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (to_epoch_us(row.Alert.raised_at), row.Alert.id),
        item_of=lambda row: alert_of(row.Alert),
    )
    return v1.Page[FleetAlert](items=items, next_cursor=next_cursor)


@router.post("/alerts/{alert_id}/acknowledge", include_in_schema=False)
async def acknowledge_unavailable(alert_id: uuid.UUID) -> Response:
    """Reserved together with repeated reminders, which acknowledging would stop."""
    raise ApiError(
        404,
        "module_unavailable",
        "Alerts cannot be acknowledged yet: one message is sent when an alert is raised "
        "and one when it is resolved.",
    )
