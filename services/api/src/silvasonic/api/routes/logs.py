"""Logs: ``GET /logs`` and ``GET /logs/stream``, the Tier 2 containers' log lines.

Both read the API's one subscription to the Controller's log forwarder
(``silvasonic.api.logs``): ``/logs`` the lines kept since the API started,
newest first; ``/logs/stream`` the lines as they arrive, as Server-Sent
Events.  The Tier 1 services' own logs are not among them.
"""

from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from silvasonic.api.auth import require_role
from silvasonic.api.deps import LogLines
from silvasonic.api.logs import LogEntry, LogFilter, LogsUnavailableError, TooManyStreamsError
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

router = APIRouter(tags=["Logs"], dependencies=[Depends(require_role("operator"))])

#: Newest first: by the line's place in the order of arrival, descending.
LOG_ORDER = SortOrder("-seq", (), (), (int,))

#: Seconds a client waits before it asks again while the lines cannot be read.
UNAVAILABLE_RETRY_S = 5

#: Seconds a client waits before it opens a stream again when too many are open.
STREAMS_RETRY_S = 30

#: Longest ``q`` accepted.
MAX_QUERY_CHARS = 200

#: Most ``component_id`` values one request may name: each line is matched
#: against every value of every stream.
MAX_COMPONENTS = 20

#: Longest ``component_id`` value accepted.
MAX_COMPONENT_CHARS = 200

MinLevel = Annotated[str | None, Query()]


def logs_unavailable() -> ApiError:
    """The log lines cannot be read now (503, ``log_source_unavailable``)."""
    return ApiError(
        503,
        "log_source_unavailable",
        "The live log lines cannot be read right now.",
        headers={"Retry-After": str(UNAVAILABLE_RETRY_S)},
    )


def too_many_streams() -> ApiError:
    """As many log streams are open as the station allows (429, ``rate_limited``)."""
    return ApiError(
        429,
        "rate_limited",
        "Too many log streams are open; close one or try again later.",
        headers={"Retry-After": str(STREAMS_RETRY_S)},
    )


def log_filter(component_id: list[str] | None, min_level: str | None) -> LogFilter:
    """The filter of the shared parameters ``component_id`` and ``min_level``.

    Raises:
        ApiError: 422 for a level outside the contract's ``LogLevel``, more
            than ``MAX_COMPONENTS`` components or one longer than
            ``MAX_COMPONENT_CHARS``.
    """
    levels = parse_choices("min_level", [min_level] if min_level else None, get_args(v1.LogLevel))
    components = split_list(component_id)
    if len(components) > MAX_COMPONENTS:
        raise invalid_parameter(
            "component_id", "too_many", f"At most {MAX_COMPONENTS} values are accepted."
        )
    if any(len(value) > MAX_COMPONENT_CHARS for value in components):
        raise invalid_parameter(
            "component_id", "too_long", f"A value has at most {MAX_COMPONENT_CHARS} characters."
        )
    return LogFilter(components=tuple(components), min_level=levels[0] if levels else None)


@router.get("/logs", response_model=v1.Page[v1.LogLine])
async def list_logs(
    hub: LogLines,
    component_id: ListParam = None,
    min_level: MinLevel = None,
    q: Annotated[str | None, Query(max_length=MAX_QUERY_CHARS)] = None,
    from_: From = None,
    to: To = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.LogLine]:
    """The log lines kept since the API started, newest first."""
    wanted = log_filter(component_id, min_level)
    check_range(from_, to)
    needle = q.casefold() if q else None
    try:
        entries = hub.recent()
    except LogsUnavailableError as exc:
        raise logs_unavailable() from exc

    def keep(entry: LogEntry) -> bool:
        line = entry.line
        return (
            wanted.matches(line)
            and (from_ is None or line.time >= from_)
            and (to is None or line.time < to)
            and (needle is None or needle in line.message.casefold())
        )

    items, next_cursor = page_of_sorted(
        filter(keep, entries),
        LOG_ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda entry: (-entry.seq,),
    )
    return v1.Page[v1.LogLine](items=[entry.line for entry in items], next_cursor=next_cursor)


@router.get("/logs/stream", response_class=StreamingResponse)
async def stream_logs(
    hub: LogLines,
    component_id: ListParam = None,
    min_level: MinLevel = None,
) -> StreamingResponse:
    """The log lines as they arrive, one ``LogLine`` per SSE message."""
    wanted = log_filter(component_id, min_level)
    try:
        stream = hub.open_stream(wanted)
    except LogsUnavailableError as exc:
        raise logs_unavailable() from exc
    except TooManyStreamsError as exc:
        raise too_many_streams() from exc
    return StreamingResponse(
        stream.events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            # For a proxy that buffers unless told not to; Caddy flushes
            # text/event-stream at once by itself.
            "X-Accel-Buffering": "no",
        },
        # Leaves the hub even if the body was never iterated.
        background=BackgroundTask(stream.close),
    )
