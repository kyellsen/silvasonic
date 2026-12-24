"""Unit tests for the station lifecycle transition table (ADR-0057 §2.7, R2)."""

from datetime import UTC, datetime, timedelta

import pytest
from silvasonic.fleet.lifecycle import (
    DELIVER_QUIET_PERIOD,
    LIFECYCLES,
    Lifecycle,
    can_deliver,
    can_transition,
)

T0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)

ALLOWED_PAIRS = {
    (Lifecycle.PREPARED, Lifecycle.DELIVERED),
    (Lifecycle.PREPARED, Lifecycle.RETIRED),
    (Lifecycle.DELIVERED, Lifecycle.REPORTING),
    (Lifecycle.DELIVERED, Lifecycle.RETIRED),
    (Lifecycle.REPORTING, Lifecycle.RETIRED),
}


@pytest.mark.unit
class TestLifecycleTransitions:
    def test_every_lifecycle_state_is_defined(self) -> None:
        assert set(LIFECYCLES) == {"prepared", "delivered", "reporting", "retired"}

    @pytest.mark.parametrize("source", list(Lifecycle))
    @pytest.mark.parametrize("target", list(Lifecycle))
    def test_full_transition_matrix(self, source: Lifecycle, target: Lifecycle) -> None:
        """Every pair in the 4x4 lifecycle matrix matches ADR-0057 §2.7."""
        expected = (source, target) in ALLOWED_PAIRS
        assert can_transition(source, target) is expected

    def test_deliver_quiet_period_is_five_minutes(self) -> None:
        assert DELIVER_QUIET_PERIOD == timedelta(minutes=5)
        assert can_deliver(last_report_at=None, now=T0) is True
        assert can_deliver(last_report_at=T0 - timedelta(minutes=4, seconds=59), now=T0) is False
        assert can_deliver(last_report_at=T0 - timedelta(minutes=5), now=T0) is True
        assert can_deliver(last_report_at=T0, now=T0) is False
