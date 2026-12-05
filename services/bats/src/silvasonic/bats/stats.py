"""Statistics of the bat worker and its two-phase logging (ADR-0030)."""

from __future__ import annotations

import uuid

import structlog
from silvasonic.core.constants import DEFAULT_LOG_STARTUP_S, DEFAULT_LOG_SUMMARY_INTERVAL_S
from silvasonic.core.two_phase import TwoPhaseWindow

log = structlog.get_logger()


class BatsStats:
    """Counts what the worker analysed; verbose at start, summaries afterwards."""

    def __init__(
        self,
        startup_duration_s: float = DEFAULT_LOG_STARTUP_S,
        summary_interval_s: float = DEFAULT_LOG_SUMMARY_INTERVAL_S,
    ) -> None:
        """Initialize the counters."""
        self._window = TwoPhaseWindow(
            startup_duration_s=startup_duration_s,
            summary_interval_s=summary_interval_s,
        )

        self.total_analyzed = 0
        self.total_hits = 0
        self.total_errors = 0
        self.total_duration_s = 0.0
        #: Analysis windows of the recordings analysed, and how many of them
        #: the activity trigger let through to the model.
        self.total_windows = 0
        self.total_windows_active = 0
        #: Recordings in which the trigger found no activity at all.
        self.total_silent = 0
        #: Recordings skipped because their sample rate is not the model's.
        self.total_skipped = 0

        self._last_summary_analyzed = 0
        self._last_summary_hits = 0
        self._last_summary_errors = 0
        self._last_summary_silent = 0
        self._last_summary_skipped = 0

    @property
    def is_startup_phase(self) -> bool:
        """Return True if still in the initial verbose startup phase."""
        return self._window.is_startup_phase

    def record_analyzed(
        self,
        recording_id: uuid.UUID,
        duration: float,
        hits: int,
        windows: int,
        windows_active: int,
    ) -> None:
        """Record a successfully analysed recording."""
        self.total_analyzed += 1
        self.total_hits += hits
        self.total_duration_s += duration
        self.total_windows += windows
        self.total_windows_active += windows_active
        if windows_active == 0:
            self.total_silent += 1

        if self.is_startup_phase:
            log.info(
                "bats.analyzed",
                recording_id=recording_id,
                duration_s=round(duration, 2),
                hits=hits,
                windows=windows,
                windows_active=windows_active,
            )

    def record_skipped(self, recordings: int, reason: str) -> None:
        """Record recordings marked as skipped without an analysis."""
        self.total_skipped += recordings
        if self.is_startup_phase:
            log.info("bats.skipped", recordings=recordings, reason=reason)

    def record_gave_up(self) -> None:
        """Count a recording given up on after workers died on it repeatedly."""
        self.total_errors += 1

    def record_error(self, recording_id: uuid.UUID, exc: Exception) -> None:
        """Record a failed analysis."""
        self.total_errors += 1
        log.error("bats.analysis_error", recording_id=recording_id, error=str(exc))

    def maybe_emit_summary(self) -> None:
        """Emit a periodic summary log if in steady state."""
        if self._window.consume_startup_transition():
            log.info(
                "bats.startup_phase_complete",
                startup_duration_s=self._window._startup_duration_s,
                summary_interval_s=self._window._summary_interval_s,
            )

        if not self._window.is_summary_due():
            return

        elapsed = self._window.mark_summary_emitted()

        diff_analyzed = self.total_analyzed - self._last_summary_analyzed
        diff_hits = self.total_hits - self._last_summary_hits
        diff_errors = self.total_errors - self._last_summary_errors
        diff_silent = self.total_silent - self._last_summary_silent
        diff_skipped = self.total_skipped - self._last_summary_skipped

        if diff_analyzed > 0 or diff_errors > 0 or diff_skipped > 0:
            log.info(
                "bats.summary",
                interval_s=round(elapsed, 1),
                analyzed_recent=diff_analyzed,
                silent_recent=diff_silent,
                skipped_recent=diff_skipped,
                hits_recent=diff_hits,
                errors_recent=diff_errors,
                total_analyzed=self.total_analyzed,
                total_hits=self.total_hits,
                total_errors=self.total_errors,
            )

        self._last_summary_analyzed = self.total_analyzed
        self._last_summary_hits = self.total_hits
        self._last_summary_errors = self.total_errors
        self._last_summary_silent = self.total_silent
        self._last_summary_skipped = self.total_skipped

    def emit_final_summary(self) -> None:
        """Emit the lifetime summary before shutdown."""
        log.info(
            "bats.shutdown",
            uptime_s=round(self._window.uptime_s, 1),
            total_analyzed=self.total_analyzed,
            total_silent=self.total_silent,
            total_skipped=self.total_skipped,
            total_hits=self.total_hits,
            total_errors=self.total_errors,
            total_duration_s=round(self.total_duration_s, 2),
        )
