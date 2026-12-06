"""How long the server has listened, by a clock that does not jump.

The server judges silence only after it has listened for one whole silence
period (:class:`~silvasonic.fleet.judgement.SilenceRule`).  Measured on the
wall clock, a step of that clock breaks the rule: a Raspberry Pi without a
real-time clock starts with the time it was shut down at and is set hours
forward by NTP a little later, and every station's last report then lies
before the cutoff at once.

The time listened is therefore counted on the monotonic clock.  At every
reading the wall clock's advance since the previous reading is compared
with the monotonic clock's; when the two differ by more than
:data:`JUMP_S`, the wall clock has been stepped, and the server counts as
having just started to listen.  Comparing with the previous reading, not
with the start, keeps NTP's slow corrections from adding up to a step
over weeks: the watch reads every 30 seconds.  The reports stored before
the step were received by the old time, so they cannot be judged against
the new one until a whole period has passed.
"""

from collections.abc import Callable
from datetime import datetime, timedelta

import structlog

logger = structlog.get_logger()

#: Seconds the wall clock may drift from the monotonic clock before it counts as stepped.
#: NTP slews smaller differences; a step is what moves it further at once.
JUMP_S = 60.0


class Listening:
    """Since when, by the wall clock, the server has listened without a step of it."""

    def __init__(self, clock: Callable[[], datetime], monotonic: Callable[[], float]) -> None:
        """Start listening now.

        Args:
            clock: The server's wall clock.
            monotonic: Seconds on a clock that is never stepped.
        """
        self._clock = clock
        self._monotonic = monotonic
        self._last_wall = clock()
        self._last_mono = self._start_mono = monotonic()

    def since(self) -> datetime:
        """The wall-clock time the server has listened since.

        The time listened is the monotonic time since the start, or since the
        last step of the wall clock; a step found at this reading makes it zero.
        """
        wall, mono = self._clock(), self._monotonic()
        drift = (wall - self._last_wall).total_seconds() - (mono - self._last_mono)
        if abs(drift) > JUMP_S:
            logger.warning("fleet.clock_stepped", by_s=round(drift))
            self._start_mono = mono
        self._last_wall, self._last_mono = wall, mono
        return wall - timedelta(seconds=mono - self._start_mono)
