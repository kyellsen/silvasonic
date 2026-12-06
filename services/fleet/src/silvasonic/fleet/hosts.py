"""The host names the listener for reading and administration answers to.

Without a login in front of it, as on a tailnet address, a foreign page can
make the operator's browser reach that listener under the page's own name:
its DNS answer changes to the listener's address after the page has loaded
(DNS rebinding).  The browser then holds the page and the listener for one
origin, lets the page set any header and read every answer, a new station
token's secret included.  What gives such a request away is its ``Host``
header, which still names the foreign page.  So the listener answers only
the names the operator lists in ``SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES``:
loopback by default, plus the proxy's name or the tailnet name where people
reach it.  Any other ``Host`` is refused with ``400`` and code
``invalid_host``.

``POST /reports`` is exempt, as from the CSRF check: a station sends no
browser's request, and its token is its credential.  The public listener has
no such check.
"""

import contextlib
import ipaddress
from collections.abc import Iterable

from silvasonic.apikit.problems import ApiError, problem_response
from silvasonic.fleet.csrf import is_token_request
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send


def host_name(host: str) -> str:
    """The name in a ``Host`` header, without its port: ``[::1]:8001`` is ``[::1]``."""
    host = host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return host
        # Compressed, as the setting writes it: [0:0::1] is [::1].
        with contextlib.suppress(ValueError):
            return f"[{ipaddress.IPv6Address(host[1:end]).compressed}]"
        return host[: end + 1]
    name, _, _ = host.partition(":")
    return name.rstrip(".")


class HostMiddleware:
    """Refuse a request whose ``Host`` names none of the allowed host names.

    It sits inside :class:`~silvasonic.apikit.request_id.RequestIdMiddleware`,
    so its refusal carries the request id like every other problem document.
    """

    def __init__(self, app: ASGIApp, *, allowed: Iterable[str]) -> None:
        """Wrap ``app``; ``allowed`` are names as :func:`host_name` writes them.

        The settings check them at start
        (:func:`silvasonic.fleet.settings.admin_host_name`); none is empty.
        """
        self.app = app
        self.allowed = frozenset(allowed)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, or answer ``400`` without reading its body."""
        if scope["type"] != "http" or is_token_request(scope):
            await self.app(scope, receive, send)
            return
        if host_name(Headers(scope=scope).get("host", "")) in self.allowed:
            await self.app(scope, receive, send)
            return
        problem = ApiError(
            400,
            "invalid_host",
            "This listener does not answer to this host name; "
            "SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES lists the names it answers to.",
        )
        await problem_response(Request(scope), problem)(scope, receive, send)
