"""The loop: one report per interval, dropped and counted when it does not arrive.

Each turn builds a report from what the Station API says now, makes one
attempt to deliver it and returns how long to wait before the next turn.
A report that does not arrive is not kept: the next one is newer, and its
``dropped_count`` says how many were lost since the last that arrived.

Nothing here ends the loop.  A failure of any kind is logged once when it
starts and once when it ends, and the next turn follows.
"""

import random
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from silvasonic.fleet_agent.collect import Collector, utc_text
from silvasonic.fleet_agent.deliver import Courier, Outcome

logger = structlog.get_logger()

#: The interval is stretched or shortened by up to this share, so that a
#: fleet does not answer a restart of its server in one wave.
JITTER = 0.10


def utc_now() -> datetime:
    """The station's clock."""
    return datetime.now(UTC)


class Agent:
    """Builds and delivers reports, turn after turn."""

    def __init__(
        self,
        collector: Collector,
        courier: Courier,
        *,
        interval_s: float,
        new_id: Callable[[], uuid.UUID],
        clock: Callable[[], datetime] = utc_now,
        rng: random.Random | None = None,
    ) -> None:
        """Prepare the loop; :meth:`turn` runs one turn of it.

        Args:
            collector: Reads the Station API.
            courier: Delivers to the fleet server.
            interval_s: Seconds between two reports, before the jitter.
            new_id: Makes the id of a report (a UUIDv7).
            clock: The station's clock.  Tests pass one they can set.
            rng: Source of the jitter.  Tests pass a seeded one.
        """
        self._collector = collector
        self._courier = courier
        self._interval_s = interval_s
        self._new_id = new_id
        self._clock = clock
        self._rng = rng or random.Random()
        #: Reports lost since the last one that arrived.
        self.dropped_count = 0
        #: When a report last arrived.
        self.delivered_at: datetime | None = None
        #: What became of the last report.
        self.last: Outcome | None = None

    def build(self, parts: dict[str, Any], now: datetime) -> dict[str, Any]:
        """A report around ``parts``, with its own id and the count of the lost ones."""
        return {
            "id": str(self._new_id()),
            "sent_at": utc_text(now),
            **parts,
            "dropped_count": self.dropped_count,
        }

    async def turn(self) -> float:
        """Build, deliver and remember one report; return the seconds until the next."""
        now = self._clock()
        parts = await self._collector.collect(now)
        if parts is None:
            # The station's identity has never been read: nothing to report with.
            outcome = Outcome(False, "no_station")
        else:
            outcome = await self._courier.deliver(self.build(parts, now))
        self._remember(outcome, now)
        return self.delay(outcome)

    def _remember(self, outcome: Outcome, now: datetime) -> None:
        previous = self.last
        if outcome.delivered:
            if previous is not None and not previous.delivered:
                logger.info(
                    "fleet_agent.delivering_again",
                    after=previous.reason,
                    dropped_count=self.dropped_count,
                )
            self.dropped_count = 0
            self.delivered_at = now
        else:
            self.dropped_count += 1
            if previous is None or previous.reason != outcome.reason:
                logger.warning(
                    "fleet_agent.not_delivered",
                    reason=outcome.reason,
                    status=outcome.status,
                    code=outcome.code,
                )
        self.last = outcome

    def delay(self, outcome: Outcome) -> float:
        """Seconds until the next turn: the server's wish, or the interval with jitter."""
        if outcome.wait_s is not None:
            return outcome.wait_s
        return self._interval_s * self._rng.uniform(1 - JITTER, 1 + JITTER)
