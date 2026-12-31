"""Bounded polling budget and stagnant-clock protection (mass1 R12).

Standard library only (Python 3.12+). Every wait loop in ``deploy/provision``
uses :class:`PollBudget` so that:

- a wait always ends when the injected ``monotonic`` deadline expires,
- a wait always ends when ``stop_check`` signals stop,
- a wait cannot spin endlessly if an injected clock stands still (stagnant
  clock detection ends the wait after ``max_stagnant_polls`` unchanged ticks),
- tests can pass an explicit ``max_polls`` round cap so any defect fails fast
  with :class:`PollCapExceededError` instead of growing memory.
"""

from __future__ import annotations

import time
from collections.abc import Callable

#: Default consecutive idle polls with an unchanged clock before a wait ends (R12).
DEFAULT_MAX_STAGNANT_POLLS: int = 64

#: Default upper bound on active-worker stagnant ticks when a fake clock stands still.
DEFAULT_MAX_ACTIVE_STAGNANT_POLLS: int = 10_000


class PollCapExceededError(RuntimeError):
    """Raised when an explicit ``max_polls`` round cap is reached (mass1 R12)."""


class PollBudget:
    """Track deadline, stop flag, round cap, and stagnant-clock guard for a wait loop."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        timeout_s: float | None = None,
        max_polls: int | None = None,
        max_stagnant_polls: int = DEFAULT_MAX_STAGNANT_POLLS,
        max_active_stagnant_polls: int = DEFAULT_MAX_ACTIVE_STAGNANT_POLLS,
        stop_check: Callable[[], bool] | None = None,
    ) -> None:
        """Initialise the poll budget from *monotonic* and optional caps."""
        if max_polls is not None and max_polls < 1:
            raise ValueError(f"max_polls must be >= 1, got {max_polls}")
        self._monotonic = monotonic
        self.start = monotonic()
        self.deadline: float | None = (
            self.start + max(0.0, timeout_s) if timeout_s is not None else None
        )
        self.max_polls = max_polls
        self.max_stagnant_polls = max(1, max_stagnant_polls)
        self.max_active_stagnant_polls = max(1, max_active_stagnant_polls)
        self._stop_check = stop_check
        self.polls = 0
        self.stagnant_polls = 0
        self.active_stagnant_polls = 0
        self.clock_stagnated = False

    def should_stop(self) -> bool:
        """Return True when the external stop flag is set."""
        return bool(self._stop_check is not None and self._stop_check())

    def expired(self) -> bool:
        """Return True when the deadline elapsed or the injected clock stagnated."""
        if self.clock_stagnated:
            return True
        return self.deadline is not None and self._monotonic() >= self.deadline

    def elapsed(self) -> float:
        """Return non-negative elapsed time on the injected clock."""
        return max(0.0, self._monotonic() - self.start)

    def remaining(self) -> float | None:
        """Return remaining seconds until deadline, or ``None`` if unbounded."""
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - self._monotonic())

    def record_poll(self, label: str) -> None:
        """Count one completed poll round and raise :class:`PollCapExceededError` if capped."""
        self.polls += 1
        if self.max_polls is not None and self.polls >= self.max_polls:
            raise PollCapExceededError(
                f"{label}: poll round cap reached ({self.polls}/{self.max_polls})"
            )

    def sleep_and_track(
        self,
        sleep_fn: Callable[[float], None],
        interval_s: float,
        *,
        active_workers: bool = False,
    ) -> bool:
        """Sleep one poll interval and guard against an unchanging injected clock.

        Returns ``False`` when the budget is now expired (deadline or stagnant
        clock), ``True`` otherwise.
        """
        t_before = self._monotonic()
        sleep_fn(interval_s)
        t_after = self._monotonic()
        if t_after <= t_before:
            if active_workers:
                self.active_stagnant_polls += 1
                # Yield a brief real slice so background worker threads make progress
                # instead of burning CPU in a zero-delay spin loop.
                time.sleep(0.001)
                if self.active_stagnant_polls >= self.max_active_stagnant_polls:
                    self.clock_stagnated = True
                    return False
            else:
                self.stagnant_polls += 1
                if self.stagnant_polls >= self.max_stagnant_polls:
                    self.clock_stagnated = True
                    return False
        else:
            self.stagnant_polls = 0
            self.active_stagnant_polls = 0
        return not self.expired()
