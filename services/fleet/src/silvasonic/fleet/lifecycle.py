"""Station lifecycle state machine (ADR-0057 §2.7).

Pure transition rules with no database access:

*   ``prepared`` -> ``delivered`` (when no report arrived within five minutes)
    or ``retired``.
*   ``delivered`` -> ``reporting`` (on first report after delivery) or
    ``retired``.
*   ``reporting`` -> ``retired``.
*   ``retired`` is final.
"""

from datetime import datetime, timedelta
from enum import StrEnum


class Lifecycle(StrEnum):
    """Where a station stands in its life on the fleet server."""

    PREPARED = "prepared"
    DELIVERED = "delivered"
    REPORTING = "reporting"
    RETIRED = "retired"


#: Every lifecycle value, as query parameters accept them.
LIFECYCLES: tuple[str, ...] = tuple(state.value for state in Lifecycle)

#: Minimum silence before a ``prepared`` station may be marked ``delivered``.
DELIVER_QUIET_PERIOD = timedelta(minutes=5)

#: Window within which a returning board serial counts as a flip (ADR-0057 §2.3).
DUPLICATE_FLIP_WINDOW = timedelta(minutes=15)

#: Allowed transitions by source lifecycle (ADR-0057 §2.7).
ALLOWED_TRANSITIONS: dict[Lifecycle, frozenset[Lifecycle]] = {
    Lifecycle.PREPARED: frozenset({Lifecycle.DELIVERED, Lifecycle.RETIRED}),
    Lifecycle.DELIVERED: frozenset({Lifecycle.REPORTING, Lifecycle.RETIRED}),
    Lifecycle.REPORTING: frozenset({Lifecycle.RETIRED}),
    Lifecycle.RETIRED: frozenset(),
}


def can_transition(source: Lifecycle | str, target: Lifecycle | str) -> bool:
    """Whether ``source -> target`` is listed in ADR-0057 §2.7."""
    return Lifecycle(target) in ALLOWED_TRANSITIONS[Lifecycle(source)]


def can_deliver(*, last_report_at: datetime | None, now: datetime) -> bool:
    """Whether a station may be marked ``delivered`` at ``now``.

    Refused when a report arrived within :data:`DELIVER_QUIET_PERIOD` (five
    minutes), because the device is still switched on at the bench.
    """
    return last_report_at is None or now - last_report_at >= DELIVER_QUIET_PERIOD
