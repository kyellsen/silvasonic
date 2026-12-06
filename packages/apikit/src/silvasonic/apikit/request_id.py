"""``X-Request-Id`` on every response (contract: Tracing).

A client may send its own request ID; one that is not a short token of safe
characters is replaced, so it cannot inject anything into logs or headers.
"""

import re

import structlog
from silvasonic.core.ids import uuid7
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-Id"

_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def request_id_from(headers: Headers) -> str:
    """Return the client's request ID if it is safe, else a new UUIDv7."""
    supplied = headers.get(HEADER)
    if supplied is not None and _SAFE_ID.match(supplied):
        return supplied
    return str(uuid7())


class RequestIdMiddleware:
    """Give every HTTP request an ID and return it in ``X-Request-Id``.

    The ID is kept in ``request.state.request_id`` and bound to the log
    context for the request's lifetime.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Assign the ID, then add it to the response headers."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = request_id_from(Headers(scope=scope))
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[HEADER] = request_id
            await send(message)

        with structlog.contextvars.bound_contextvars(request_id=request_id):
            await self.app(scope, receive, send_with_id)
