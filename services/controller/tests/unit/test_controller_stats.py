"""Unit tests for silvasonic.controller.controller_stats module.

Tests the two-phase logging strategy:
  - Startup phase: tracks initial reconciliation cycles before phase transition
  - Steady state: periodic summary logs with reconciliation metrics
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from silvasonic.controller.controller_stats import ControllerStats


@pytest.mark.unit
class TestControllerStatsStartupPhase:
    """Tests for the initial startup-phase window."""

    def test_in_startup_phase_initially(self) -> None:
        """Stats start in startup phase."""
        stats = ControllerStats(startup_duration_s=300.0)
        assert stats.in_startup_phase is True


@pytest.mark.unit
class TestControllerStatsSteadyState:
    """Tests for the periodic summary in steady state."""

    def _make_steady_state_stats(
        self,
        summary_interval_s: float = 300.0,
    ) -> ControllerStats:
        """Create a ControllerStats past startup phase."""
        return ControllerStats(
            startup_duration_s=0.0,
            summary_interval_s=summary_interval_s,
        )

    def test_phase_transition_logged_once(self) -> None:
        """Startup -> steady transition is logged exactly once."""
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.controller.controller_stats.log") as mock_log:
            stats.record_reconcile_cycle()
            # Trigger summary check (which detects phase transition)
            stats.get_summary_if_due()
            # Second call should not log transition again
            stats.get_summary_if_due()

        transition_logs = [
            c
            for c in mock_log.info.call_args_list
            if c[0][0] == "controller.startup_phase_complete"
        ]
        assert len(transition_logs) == 1

    def test_summary_returned_after_interval(self) -> None:
        """Summary dict is returned when interval elapses."""
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.controller.controller_stats.log"):
            stats.record_reconcile_cycle()
            stats.record_reconcile_cycle()
            stats.record_reconcile_error()

            summary = stats.get_summary_if_due()

        assert summary is not None
        assert summary["interval_reconcile_cycles"] == 2
        assert summary["interval_reconcile_errors"] == 1
        assert summary["total_reconcile_cycles"] == 2
        assert summary["total_reconcile_errors"] == 1

    def test_summary_not_returned_before_interval(self) -> None:
        """Summary returns None before interval elapses."""
        stats = self._make_steady_state_stats(summary_interval_s=9999.0)

        with patch("silvasonic.controller.controller_stats.log"):
            stats.record_reconcile_cycle()
            summary = stats.get_summary_if_due()

        assert summary is None

    def test_summary_resets_interval_counters(self) -> None:
        """After emitting summary, interval counters reset to zero."""
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.controller.controller_stats.log"):
            stats.record_reconcile_cycle()
            stats.record_reconcile_error()
            first = stats.get_summary_if_due()

            # Only one more cycle
            stats.record_reconcile_cycle()
            second = stats.get_summary_if_due()

        assert first is not None
        assert second is not None
        assert second["interval_reconcile_cycles"] == 1
        assert second["interval_reconcile_errors"] == 0
        # Totals still accumulate
        assert second["total_reconcile_cycles"] == 2
        assert second["total_reconcile_errors"] == 1

    def test_summary_includes_uptime(self) -> None:
        """Summary includes uptime_s field."""
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.controller.controller_stats.log"):
            stats.record_reconcile_cycle()
            summary = stats.get_summary_if_due()

        assert summary is not None
        assert "uptime_s" in summary
        uptime_s = summary["uptime_s"]
        assert isinstance(uptime_s, float)
        assert uptime_s >= 0


@pytest.mark.unit
class TestControllerStatsReconcileTracking:
    """Tests for reconciliation cycle and error tracking."""

    def test_cycle_count_accumulates(self) -> None:
        """Reconcile cycles accumulate in total counter."""
        stats = ControllerStats(startup_duration_s=9999.0)
        for _ in range(10):
            stats.record_reconcile_cycle()

        with patch("silvasonic.controller.controller_stats.log") as mock_log:
            stats.emit_final_summary()

        final_logs = [
            c for c in mock_log.info.call_args_list if c[0][0] == "controller.final_summary"
        ]
        assert final_logs[0].kwargs["total_reconcile_cycles"] == 10

    def test_error_count_accumulates(self) -> None:
        """Reconcile errors accumulate in total counter."""
        stats = ControllerStats(startup_duration_s=9999.0)
        stats.record_reconcile_error()
        stats.record_reconcile_error()

        with patch("silvasonic.controller.controller_stats.log") as mock_log:
            stats.emit_final_summary()

        final_logs = [
            c for c in mock_log.info.call_args_list if c[0][0] == "controller.final_summary"
        ]
        assert final_logs[0].kwargs["total_reconcile_errors"] == 2


@pytest.mark.unit
class TestControllerStatsFinalSummary:
    """Tests for shutdown final summary."""

    def test_final_summary_emitted(self) -> None:
        """emit_final_summary produces a controller.final_summary log."""
        stats = ControllerStats(startup_duration_s=9999.0)

        with patch("silvasonic.controller.controller_stats.log") as mock_log:
            stats.record_reconcile_cycle()
            stats.record_reconcile_cycle()
            stats.record_reconcile_error()
            stats.emit_final_summary()

        final_logs = [
            c for c in mock_log.info.call_args_list if c[0][0] == "controller.final_summary"
        ]
        assert len(final_logs) == 1

        final = final_logs[0]
        assert final.kwargs["total_reconcile_cycles"] == 2
        assert final.kwargs["total_reconcile_errors"] == 1
        assert "uptime_s" in final.kwargs
        assert "pending_cycles_since_last_summary" in final.kwargs


@pytest.mark.unit
class TestControllerStatsThreadSafety:
    """Basic thread-safety verification."""

    def test_concurrent_operations(self) -> None:
        """Multiple threads can record stats without error."""
        import threading

        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        errors: list[Exception] = []

        def record_many(fn_name: str) -> None:
            try:
                for _ in range(100):
                    if fn_name == "cycle":
                        stats.record_reconcile_cycle()
                    elif fn_name == "error":
                        stats.record_reconcile_error()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=record_many, args=(op,)) for op in ("cycle", "error")]
        with patch("silvasonic.controller.controller_stats.log"):
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        assert len(errors) == 0, f"Exceptions occurred during concurrent execution: {errors}"
        assert stats._total_reconcile_cycles == 100
        assert stats._total_reconcile_errors == 100
