"""The CSRF check of the listener for reading and administration (ADR-0034).

The Console runs in a browser that holds the login of the reverse proxy in
front of that listener, and the browser sends that login with every
request, also with one a foreign page starts.  So a request that changes
something must prove that the Console's own code sent it, in two ways, the
ones ADR-0034 sets for the Station API:

*   It carries ``X-Silvasonic-Csrf: 1``, a header no foreign page can set
    without the browser asking this server first, which it does not allow
    (there is no CORS).
*   The browser says it comes from the same origin: ``Sec-Fetch-Site`` is
    ``same-origin`` or ``none`` (the user's own action), or, from a browser
    that sends no ``Sec-Fetch-Site``, ``Origin`` names the host the request
    went to.  A client that sends neither header, such as ``curl``, is no
    browser a foreign page can steer.

A request that fails either is refused with ``403`` and code
``csrf_rejected``.  A page that reaches the listener under a foreign name
by DNS rebinding passes both, as a same-origin page would; the host check
(:mod:`silvasonic.fleet.hosts`) stops it.

``POST /reports`` is exempt, as every token request of the Station API is:
it carries a station's token, which a browser never sends by itself.  The
public listener has no such check; it serves nothing a browser could change.
"""

from urllib.parse import urlsplit

from silvasonic.apikit.problems import ApiError, problem_response
from silvasonic.fleet.deps import API_PREFIX
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

#: The header the Console sends with every request that changes something.
HEADER = "X-Silvasonic-Csrf"

#: Methods that change nothing and need no proof.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Requests authenticated by a station's token, not by the proxy's login.
TOKEN_REQUESTS = frozenset({("POST", f"{API_PREFIX}/reports")})

#: ``Sec-Fetch-Site`` values of a request the page's own origin, or the user, started.
OWN_SITES = frozenset({"same-origin", "none"})


def is_token_request(scope: Scope) -> bool:
    """Whether the request is one a station's token authenticates."""
    return (scope["method"], scope["path"]) in TOKEN_REQUESTS


def _from_own_origin(headers: Headers) -> bool:
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site.lower() in OWN_SITES
    origin = headers.get("origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == headers.get("host", "").lower()


def _refusal(scope: Scope) -> str | None:
    """Why the request is refused, or ``None``."""
    headers = Headers(scope=scope)
    if headers.get(HEADER) != "1":
        return f"A request that changes something needs the header {HEADER}: 1."
    if not _from_own_origin(headers):
        return "A request that changes something must come from the Console's own origin."
    return None


class CsrfMiddleware:
    """Refuse a request that changes something without proving the Console sent it.

    It sits inside :class:`~silvasonic.apikit.request_id.RequestIdMiddleware`,
    so its refusal carries the request id like every other problem document.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, or answer ``403`` without reading its body."""
        if (
            scope["type"] != "http"
            or scope["method"] in SAFE_METHODS
            or is_token_request(scope)
            or (detail := _refusal(scope)) is None
        ):
            await self.app(scope, receive, send)
            return
        problem = ApiError(403, "csrf_rejected", detail)
        await problem_response(Request(scope), problem)(scope, receive, send)
