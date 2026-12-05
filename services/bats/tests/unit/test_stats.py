"""Unit tests for the bat worker's statistics and two-phase logging."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.bats.stats import BatsStats

RECORDING = uuid.UUID(int=1)


@pytest.mark.unit
class TestCounters:
    """What the worker counts."""

    def test_initial_state(self) -> None:
        stats = BatsStats()
        assert stats.total_analyzed == 0
        assert stats.total_hits == 0
        assert stats.total_errors == 0
        assert stats.total_silent == 0
        assert stats.total_skipped == 0
        assert stats.total_windows == 0
        assert stats.total_windows_analysed == 0
        assert stats.total_duration_s == 0.0

    def test_record_analyzed(self) -> None:
        stats = BatsStats()
        stats.record_analyzed(RECORDING, 0.4, hits=2, windows=19, windows_analysed=5)
        stats.record_analyzed(RECORDING, 0.1, hits=0, windows=19, windows_analysed=0)

        assert stats.total_analyzed == 2
        assert stats.total_hits == 2
        assert stats.total_duration_s == pytest.approx(0.5)
        assert stats.total_windows == 38
        assert stats.total_windows_analysed == 5

    def test_silent_recordings_are_counted(self) -> None:
        """A recording the trigger found empty cost no inference."""
        stats = BatsStats()
        stats.record_analyzed(RECORDING, 0.1, hits=0, windows=19, windows_analysed=0)
        stats.record_analyzed(RECORDING, 0.3, hits=0, windows=19, windows_analysed=2)
        assert stats.total_silent == 1

    def test_record_skipped(self) -> None:
        stats = BatsStats()
        stats.record_skipped(500, "sample_rate_unsupported")
        stats.record_skipped(3, "sample_rate_unsupported")
        assert stats.total_skipped == 503

    def test_record_error(self) -> None:
        stats = BatsStats()
        with patch("silvasonic.bats.stats.log") as log:
            stats.record_error(RECORDING, RuntimeError("boom"))
        assert stats.total_errors == 1
        log.error.assert_called_once()
        assert log.error.call_args.kwargs["error"] == "boom"


@pytest.mark.unit
class TestTwoPhaseLogging:
    """Verbose at start, summaries afterwards (ADR-0030)."""

    def test_startup_phase_logs_each_recording(self) -> None:
        stats = BatsStats(startup_duration_s=1000.0)
        with patch("silvasonic.bats.stats.log") as log:
            stats.record_analyzed(RECORDING, 0.4, hits=1, windows=19, windows_analysed=3)
            stats.record_skipped(4, "sample_rate_unsupported")
        events = [call.args[0] for call in log.info.call_args_list]
        assert events == ["bats.analyzed", "bats.skipped"]

    def test_steady_state_is_quiet_per_recording(self) -> None:
        stats = BatsStats(startup_duration_s=0.0, summary_interval_s=1000.0)
        with patch("silvasonic.bats.stats.log") as log:
            stats.record_analyzed(RECORDING, 0.4, hits=1, windows=19, windows_analysed=3)
            stats.record_skipped(4, "sample_rate_unsupported")
        log.info.assert_not_called()

    def test_summary_reports_what_happened_since_the_last_one(self) -> None:
        stats = BatsStats(startup_duration_s=0.0, summary_interval_s=0.0)
        stats.record_analyzed(RECORDING, 0.4, hits=2, windows=19, windows_analysed=3)
        stats.record_analyzed(RECORDING, 0.1, hits=0, windows=19, windows_analysed=0)
        stats.record_skipped(7, "sample_rate_unsupported")

        with patch("silvasonic.bats.stats.log") as log:
            stats.maybe_emit_summary()
        summary = _event(log, "bats.summary")
        assert summary["analyzed_recent"] == 2
        assert summary["silent_recent"] == 1
        assert summary["skipped_recent"] == 7
        assert summary["hits_recent"] == 2
        assert summary["errors_recent"] == 0
        assert summary["total_analyzed"] == 2

        # Nothing new: no second summary
        with patch("silvasonic.bats.stats.log") as log:
            stats.maybe_emit_summary()
        assert _events(log) == []

    def test_no_summary_before_the_interval_has_passed(self) -> None:
        stats = BatsStats(startup_duration_s=0.0, summary_interval_s=1000.0)
        stats.record_analyzed(RECORDING, 0.4, hits=2, windows=19, windows_analysed=3)
        with patch("silvasonic.bats.stats.log") as log:
            stats.maybe_emit_summary()
        assert "bats.summary" not in _events(log)

    def test_end_of_the_startup_phase_is_logged_once(self) -> None:
        stats = BatsStats(startup_duration_s=0.0, summary_interval_s=1000.0)
        with patch("silvasonic.bats.stats.log") as log:
            stats.maybe_emit_summary()
            stats.maybe_emit_summary()
        assert _events(log) == ["bats.startup_phase_complete"]

    def test_final_summary(self) -> None:
        stats = BatsStats()
        stats.record_analyzed(RECORDING, 0.4, hits=2, windows=19, windows_analysed=3)
        stats.record_skipped(7, "sample_rate_unsupported")
        with patch("silvasonic.bats.stats.log") as log:
            stats.emit_final_summary()
        final = _event(log, "bats.shutdown")
        assert final["total_analyzed"] == 1
        assert final["total_hits"] == 2
        assert final["total_skipped"] == 7
        assert final["total_silent"] == 0


def _events(log: Any) -> list[str]:
    return [call.args[0] for call in log.info.call_args_list]


def _event(log: Any, name: str) -> dict[str, Any]:
    for call in log.info.call_args_list:
        if call.args[0] == name:
            return dict(call.kwargs)
    raise AssertionError(f"{name} was not logged: {_events(log)}")
