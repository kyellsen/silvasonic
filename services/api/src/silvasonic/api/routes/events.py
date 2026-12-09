"""Events: ``GET /events`` and ``GET /events/stream``."""

from __future__ import annotations

from typing import Annotated, cast, get_args

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import StreamingResponse
from silvasonic.api.auth import require_role
from silvasonic.api.deps import EventFeed
from silvasonic.api.events import EventEntry, EventFilter, TooManyEventStreamsError
from silvasonic.apikit.pagination import SortOrder, page_of_sorted
from silvasonic.apikit.params import (
    DEFAULT_LIMIT,
    Cursor,
    From,
    Limit,
    ListParam,
    To,
    check_range,
    parse_choices,
    split_list,
)
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.schemas import api as v1
from starlette.background import BackgroundTask

router = APIRouter(tags=["Events"], dependencies=[Depends(require_role("viewer"))])

#: Newest first: by arrival sequence, descending.
EVENT_ORDER = SortOrder("-seq", (), (), (int,))

#: Seconds a client waits before reopening a stream after hitting the stream limit.
STREAMS_RETRY_S = 30

#: Maximum number of ``type`` patterns accepted in one request.
MAX_TYPES = 20

#: Maximum length of one ``type`` pattern.
MAX_TYPE_CHARS = 100

MinSeverity = Annotated[str | None, Query()]


def _too_many_streams() -> ApiError:
    return ApiError(
        429,
        "rate_limited",
        "Too many event streams are open; close one or try again later.",
        headers={"Retry-After": str(STREAMS_RETRY_S)},
    )


def _event_filter(types: list[str] | None, min_severity: str | None = None) -> EventFilter:
    severities = parse_choices(
        "min_severity", [min_severity] if min_severity else None, get_args(v1.Severity.__value__)
    )
    parsed_types = split_list(types)
    if len(parsed_types) > MAX_TYPES:
        raise invalid_parameter("type", "too_many", f"At most {MAX_TYPES} values are accepted.")
    if any(len(value) > MAX_TYPE_CHARS for value in parsed_types):
        raise invalid_parameter(
            "type", "too_long", f"A value has at most {MAX_TYPE_CHARS} characters."
        )
    return EventFilter(
        types=tuple(parsed_types),
        min_severity=cast(v1.Severity, severities[0]) if severities else None,
    )


@router.get("/events", response_model=v1.Page[v1.Event])
async def list_events(
    hub: EventFeed,
    type: ListParam = None,
    min_severity: MinSeverity = None,
    from_: From = None,
    to: To = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.Event]:
    """What happened on the station, newest first."""
    wanted = _event_filter(type, min_severity)
    check_range(from_, to)
    entries = hub.recent()

    def keep(entry: EventEntry) -> bool:
        ev = entry.event
        return (
            wanted.matches(ev)
            and (from_ is None or ev.time >= from_)
            and (to is None or ev.time < to)
        )

    items, next_cursor = page_of_sorted(
        filter(keep, entries),
        EVENT_ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda entry: (-entry.seq,),
    )
    return v1.Page[v1.Event](items=[entry.event for entry in items], next_cursor=next_cursor)


@router.get("/events/stream", response_class=StreamingResponse)
async def stream_events(
    hub: EventFeed,
    type: ListParam = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """Live station events as Server-Sent Events."""
    wanted = _event_filter(type)
    try:
        stream = hub.open_stream(wanted, last_event_id=last_event_id)
    except TooManyEventStreamsError as exc:
        raise _too_many_streams() from exc
    return StreamingResponse(
        stream.events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
        background=BackgroundTask(stream.close),
    )
