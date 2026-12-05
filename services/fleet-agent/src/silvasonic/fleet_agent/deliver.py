"""Delivering a report to the fleet server (ADR-0047 §2.2).

One attempt, no queue.  What the answer means for the next attempt is an
:class:`Outcome`; the loop decides when that is.

*   ``204``: delivered.
*   ``401`` (the token is unknown or revoked) and ``409`` (it belongs to
    another station): refused; the next attempt waits 15 minutes.  Nothing
    on the station can fix it, so asking every minute only fills the log.
*   ``429`` and ``503``: refused for now; the next attempt waits as long as
    ``Retry-After`` says.
*   Anything else, a timeout or no connection at all: not delivered; the
    next attempt follows the interval.

The token is never logged.
"""

from dataclasses import dataclass
from typing import Any

import httpx

#: Path of the one operation a station calls.
REPORTS_PATH = "/api/v1/reports"

#: Seconds before the next attempt after the server refused the token.
REFUSED_RETRY_S = 15 * 60.0

#: Bounds of a ``Retry-After`` the agent obeys, in seconds.
MIN_RETRY_AFTER_S = 1.0
MAX_RETRY_AFTER_S = 15 * 60.0


@dataclass(frozen=True)
class Outcome:
    """What became of one report."""

    delivered: bool
    #: Why, in one word: ``delivered``, ``refused``, ``busy``, ``rejected``, ``unreachable``.
    reason: str
    #: Seconds the server asked to wait, or the agent decided to; ``None`` keeps the interval.
    wait_s: float | None = None
    #: The HTTP status, if an answer came.
    status: int | None = None
    #: The ``code`` of the server's problem document, if it sent one.
    code: str | None = None


def retry_after(response: httpx.Response) -> float | None:
    """The seconds of a ``Retry-After`` header, within bounds; ``None`` if absent or a date."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return min(max(seconds, MIN_RETRY_AFTER_S), MAX_RETRY_AFTER_S)


class Courier:
    """Posts reports with the station token."""

    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        """Post through ``client``, whose ``base_url`` is the fleet server."""
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    async def deliver(self, report: dict[str, Any]) -> Outcome:
        """Make one attempt to deliver ``report``."""
        try:
            response = await self._client.post(REPORTS_PATH, json=report, headers=self._headers)
        except httpx.HTTPError:
            return Outcome(False, "unreachable")
        status = response.status_code
        if 200 <= status < 300:
            return Outcome(True, "delivered", status=status)
        code = _problem_code(response)
        if status in (401, 409):
            return Outcome(False, "refused", REFUSED_RETRY_S, status, code)
        if status in (429, 503):
            return Outcome(False, "busy", retry_after(response), status, code)
        return Outcome(False, "rejected", None, status, code)


def _problem_code(response: httpx.Response) -> str | None:
    """The ``code`` of a problem document, for the log; ``None`` if there is none."""
    try:
        body = response.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None
