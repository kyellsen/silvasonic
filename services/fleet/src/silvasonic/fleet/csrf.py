"""The CSRF check of the listener for reading and administration (ADR-0034).

The Console runs in a browser that holds the login of the reverse proxy in
front of that listener, and the browser sends that login with every
request, also with one a foreign page starts.  So a request that changes
something must prove that the Console's own code sent it: it carries
``X-Silvasonic-Csrf: 1``, a header no foreign page can set without the
browser asking this server first, which it does not allow.  Without it the
request is refused with ``403`` and code ``csrf_rejected``, as the Station
API does (contract: Authentication).

``POST /reports`` is exempt, as every token request of the Station API is:
it carries a station's token, which a browser never sends by itself.  The
public listener has no such check; it serves nothing a browser could change.
"""

from silvasonic.api.problems import ApiError, problem_response
from silvasonic.fleet.deps import API_PREFIX
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

#: The header the Console sends with every request that changes something.
HEADER = "X-Silvasonic-Csrf"

#: Methods that change nothing and need no header.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Paths authenticated by a station's token, not by the proxy's login.
TOKEN_PATHS = frozenset({f"{API_PREFIX}/reports"})


def _needs_proof(scope: Scope) -> bool:
    return scope["method"] not in SAFE_METHODS and scope["path"] not in TOKEN_PATHS


class CsrfMiddleware:
    """Refuse a request that changes something and lacks ``X-Silvasonic-Csrf: 1``.

    It sits inside :class:`~silvasonic.api.request_id.RequestIdMiddleware`,
    so its refusal carries the request id like every other problem document.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, or answer ``403`` without reading its body."""
        if scope["type"] != "http" or not _needs_proof(scope):
            await self.app(scope, receive, send)
            return
        if Headers(scope=scope).get(HEADER) == "1":
            await self.app(scope, receive, send)
            return
        problem = ApiError(
            403,
            "csrf_rejected",
            f"A request that changes something needs the header {HEADER}: 1.",
        )
        await problem_response(Request(scope), problem)(scope, receive, send)
