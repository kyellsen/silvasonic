from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from silvasonic.processor.modules.janitor_stats import JanitorStats

REC_A = uuid.UUID(int=100)
REC_B = uuid.UUID(int=101)
REC_C = uuid.UUID(int=200)


@pytest.mark.unit
class TestJanitorStatsStartupPhase:
    def test_startup_logs_every_deleted(self) -> None:
        stats = JanitorStats(startup_duration_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_deleted(REC_A, "proc1.wav", "housekeeping", False)
            stats.record_deleted(REC_B, None, "defensive", True)

        info_calls = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.deleted"]
        assert len(info_calls) == 2

        assert info_calls[0].kwargs["recording_id"] == str(REC_A)
        assert info_calls[0].kwargs["mode"] == "housekeeping"
        assert info_calls[0].kwargs["cloud_sync_fallback"] is False

        assert info_calls[1].kwargs["recording_id"] == str(REC_B)
        assert info_calls[1].kwargs["processed_path"] is None
        assert info_calls[1].kwargs["cloud_sync_fallback"] is True

    def test_error_tracking(self) -> None:
        stats = JanitorStats(startup_duration_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_error(REC_C, "proc.wav", error="PermissionError()")

        error_calls = [
            c for c in mock_log.error.call_args_list if c[0][0] == "janitor.delete_error"
        ]
        assert len(error_calls) == 1
        assert error_calls[0].kwargs["recording_id"] == str(REC_C)
        assert error_calls[0].kwargs["processed_path"] == "proc.wav"
        assert error_calls[0].kwargs["error"] == "PermissionError()"
        assert stats.total_errors == 1


@pytest.mark.unit
class TestJanitorStatsSteadyState:
    def _make_steady_state_stats(self, summary_interval_s: float = 300.0) -> JanitorStats:
        return JanitorStats(startup_duration_s=0.0, summary_interval_s=summary_interval_s)

    def test_steady_state_does_not_log_individual_deleted(self) -> None:
        stats = self._make_steady_state_stats(summary_interval_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_deleted(REC_A, "f.wav", "housekeeping", False)

        deleted_logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.deleted"]
        assert len(deleted_logs) == 0

    def test_phase_transition_logged_once(self) -> None:
        stats = self._make_steady_state_stats(summary_interval_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.maybe_emit_summary("housekeeping", 50.0, False)
            stats.maybe_emit_summary("housekeeping", 50.0, False)

        transition_logs = [
            c for c in mock_log.info.call_args_list if c[0][0] == "janitor.startup_phase_complete"
        ]
        assert len(transition_logs) == 1

    def test_summary_emitted_after_interval(self) -> None:
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_deleted(REC_A, "f.wav", "housekeeping", False)
            stats.record_error(REC_B, "f2.wav")
            stats.maybe_emit_summary("defensive", 85.5, True)

        summary_logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.summary"]
        assert len(summary_logs) >= 1

        last = summary_logs[-1]
        assert last.kwargs["mode"] == "defensive"
        assert last.kwargs["disk_usage_percent"] == 85.5
        assert last.kwargs["deleted_recent"] == 1
        assert last.kwargs["errors_recent"] == 1
        assert last.kwargs["total_deleted"] == 1
        assert last.kwargs["cloud_sync_fallback"] is True

    def test_summary_not_emitted_if_no_changes(self) -> None:
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.processor.modules.janitor_stats.log"):
            stats.maybe_emit_summary("housekeeping", 50.0, False)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.maybe_emit_summary("housekeeping", 50.0, False)

        summary_logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.summary"]
        assert len(summary_logs) == 0

    def test_summary_resets_interval_counters(self) -> None:
        stats = self._make_steady_state_stats(summary_interval_s=0.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_deleted(REC_A, "f.wav", "housekeeping", False)
            stats.maybe_emit_summary("housekeeping", 50.0, False)

            stats.record_deleted(REC_B, "f2.wav", "housekeeping", False)
            stats.record_deleted(REC_C, "f3.wav", "housekeeping", False)
            stats.maybe_emit_summary("housekeeping", 50.0, False)

        summary_logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.summary"]
        assert len(summary_logs) >= 2

        last = summary_logs[-1]
        assert last.kwargs["deleted_recent"] == 2
        assert last.kwargs["total_deleted"] == 3


@pytest.mark.unit
class TestJanitorStatsFinalSummary:
    def test_final_summary_emitted(self) -> None:
        stats = JanitorStats(startup_duration_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_deleted(REC_A, "f.wav", "h", False)
            stats.record_error(REC_B, "f2.wav")
            stats.emit_final_summary()

        final_logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.shutdown"]
        assert len(final_logs) == 1

        final = final_logs[0]
        assert final.kwargs["total_deleted"] == 1
        assert final.kwargs["total_errors"] == 1


@pytest.mark.unit
class TestJanitorStatsDetectionRetention:
    def test_startup_logs_a_cycle_that_deleted(self) -> None:
        stats = JanitorStats(startup_duration_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_detections_deleted(
                detections_deleted=120, clips_deleted=3, errors=0, complete=True
            )
            stats.record_detections_deleted(
                detections_deleted=0, clips_deleted=0, errors=0, complete=True
            )

        logs = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.detections_deleted"]
        assert len(logs) == 1
        assert logs[0].kwargs["detections_deleted"] == 120
        assert logs[0].kwargs["clips_deleted"] == 3
        assert stats.total_detections_deleted == 120

    def test_steady_state_reports_detections_in_summary_only(self) -> None:
        stats = JanitorStats(startup_duration_s=0.0, summary_interval_s=0.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_detections_deleted(
                detections_deleted=40, clips_deleted=0, errors=1, complete=False
            )
            stats.maybe_emit_summary("idle", 42.0, False)

        single = [
            c for c in mock_log.info.call_args_list if c[0][0] == "janitor.detections_deleted"
        ]
        assert single == []
        summary = [c for c in mock_log.info.call_args_list if c[0][0] == "janitor.summary"][-1]
        assert summary.kwargs["detections_deleted_recent"] == 40
        assert summary.kwargs["total_detections_deleted"] == 40
        assert summary.kwargs["errors_recent"] == 1

    def test_final_summary_names_deleted_detections(self) -> None:
        stats = JanitorStats(startup_duration_s=9999.0)

        with patch("silvasonic.processor.modules.janitor_stats.log") as mock_log:
            stats.record_detections_deleted(
                detections_deleted=5, clips_deleted=0, errors=0, complete=True
            )
            stats.emit_final_summary()

        final = next(c for c in mock_log.info.call_args_list if c[0][0] == "janitor.shutdown")
        assert final.kwargs["total_detections_deleted"] == 5
