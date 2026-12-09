"""Alerts: ``GET /alerts``, the conditions that need attention now.

Derived on every request from the sources of ``GET /station/status``
(``silvasonic.api.alerts``); the station stores no alerts, so only
``active`` ones exist, and asking for ``acknowledged`` or ``resolved`` ones
gives an empty page.
"""

from datetime import UTC, datetime
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Query
from silvasonic.api.alerts import (
    ALERT_ORDER,
    SEVERITY_RANK,
    alerts_of,
    conditions,
    sort_key,
)
from silvasonic.api.auth import require_role
from silvasonic.api.deps import AlertsSeen, Host, LiveStatus, Outcomes, Session, Settings
from silvasonic.api.routes.station import read_station
from silvasonic.apikit.pagination import page_of_sorted
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, Limit, ListParam, parse_choices
from silvasonic.core.schemas import api as v1

router = APIRouter(tags=["Events"], dependencies=[Depends(require_role("viewer"))])


@router.get("/alerts", response_model=v1.Page[v1.Alert])
async def list_alerts(
    session: Session,
    settings: Settings,
    heartbeats: LiveStatus,
    seen: AlertsSeen,
    outcomes: Outcomes,
    host: Host,
    state: ListParam = None,
    min_severity: Annotated[str | None, Query()] = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.Alert]:
    """The active alerts, most urgent first, then newest."""
    states = parse_choices("state", state, get_args(v1.AlertState))
    floor = parse_choices("min_severity", [min_severity] if min_severity else None, SEVERITY_RANK)
    now = datetime.now(UTC)
    reading = await read_station(session, settings, heartbeats, outcomes, host)
    # Every condition passes through ``alerts_of``, filtered or not, so the
    # first-seen times stay those of the conditions, not of the requests.
    alerts = alerts_of(conditions(reading.facts), reading.station.id, seen, now)
    if states and "active" not in states:
        alerts = []
    if floor:
        alerts = [a for a in alerts if SEVERITY_RANK[a.severity] <= SEVERITY_RANK[floor[0]]]
    items, next_cursor = page_of_sorted(
        alerts, ALERT_ORDER, limit=limit, cursor=cursor, key_of=sort_key
    )
    return v1.Page[v1.Alert](items=items, next_cursor=next_cursor)
