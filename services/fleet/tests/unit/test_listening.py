"""The time listened, by a clock that does not jump (review finding 5)."""

from datetime import UTC, datetime, timedelta

import pytest
from silvasonic.fleet.listening import JUMP_S, Listening
from structlog.testing import capture_logs

T0 = datetime(2027, 1, 1, 6, tzinfo=UTC)


class Clocks:
    """A wall clock and a monotonic clock that the test moves apart."""

    def __init__(self) -> None:
        """Both clocks at the start."""
        self.wall = T0
        self.mono = 1000.0

    def pass_(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds

    def step(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)

    def listening(self) -> Listening:
        return Listening(lambda: self.wall, lambda: self.mono)


@pytest.mark.unit
class TestListening:
    def test_without_a_step_it_listens_since_the_start(self) -> None:
        clocks = Clocks()
        listening = clocks.listening()
        for _ in range(120):
            clocks.pass_(30)
            assert listening.since() == T0

    @pytest.mark.parametrize("seconds", [3 * 3600, -3 * 3600, JUMP_S + 1, -(JUMP_S + 1)])
    def test_a_step_starts_the_listening_again(self, seconds: float) -> None:
        clocks = Clocks()
        listening = clocks.listening()
        clocks.pass_(3600)
        clocks.step(seconds)

        with capture_logs() as logs:
            since = listening.since()

        assert since == clocks.wall
        assert [log["event"] for log in logs] == ["fleet.clock_stepped"]
        clocks.pass_(30)
        assert listening.since() == clocks.wall - timedelta(seconds=30)

    def test_a_step_is_told_once(self) -> None:
        clocks = Clocks()
        listening = clocks.listening()
        clocks.step(3600)
        with capture_logs() as logs:
            listening.since()
            listening.since()
        assert len(logs) == 1

    def test_corrections_below_the_limit_never_add_up_to_a_step(self) -> None:
        """NTP slews a fast or slow clock: 0.5 ms per second, for weeks."""
        clocks = Clocks()
        listening = clocks.listening()
        since = listening.since()
        for _ in range(4 * 24 * 120):  # four days of readings every 30 seconds
            clocks.pass_(30)
            clocks.step(30 * 0.0005)
            since = listening.since()
        assert since == T0 + timedelta(seconds=4 * 24 * 3600 * 0.0005)
