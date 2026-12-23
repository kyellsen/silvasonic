"""Controller statistics tracker for production logging.

Two-phase logging strategy (mirrors Recorder's RecordingStats):

  - **Startup Phase** (configurable, default 5 min): Log device changes and
    reconciliation events individually.
  - **Steady State**: Accumulate stats and emit a single summary log
    every ``summary_interval_s`` seconds (default 5 min).

The summary includes:
  - Reconciliation cycle count + errors
  - Uptime (enriched by ``NativeControllerService`` with Recorder configs,
    worker markers, and DB connectivity)

Design:
  - Thread-safe (reconciler helpers run in ``asyncio.to_thread``)
  - No internal timer — caller polls ``get_summary_if_due()``
  - structlog-native JSON output
"""

from __future__ import annotations

import threading

import structlog
from silvasonic.core.constants import DEFAULT_LOG_STARTUP_S, DEFAULT_LOG_SUMMARY_INTERVAL_S
from silvasonic.core.two_phase import TwoPhaseWindow

log = structlog.get_logger()


class ControllerStats:
    """Track controller reconciliation operations and emit structured log summaries.

    Thread-safe — ``record_*`` methods may be called from ``asyncio.to_thread``
    workers concurrently with the async main loop.

    Args:
        startup_duration_s: Duration of the detailed startup phase.
        summary_interval_s: Interval between steady-state summaries.
    """

    def __init__(
        self,
        *,
        startup_duration_s: float = DEFAULT_LOG_STARTUP_S,
        summary_interval_s: float = DEFAULT_LOG_SUMMARY_INTERVAL_S,
    ) -> None:
        """Initialize the stats tracker."""
        self._lock = threading.Lock()
        self._window = TwoPhaseWindow(
            startup_duration_s=startup_duration_s,
            summary_interval_s=summary_interval_s,
        )

        # Lifetime counters
        self._total_reconcile_cycles: int = 0
        self._total_reconcile_errors: int = 0

        # Per-interval counters (reset each summary)
        self._interval_reconcile_cycles: int = 0
        self._interval_reconcile_errors: int = 0

    @property
    def in_startup_phase(self) -> bool:
        """Return ``True`` if still in the detailed startup phase."""
        return self._window.is_startup_phase

    # ------------------------------------------------------------------
    # Record methods (thread-safe)
    # ------------------------------------------------------------------

    def record_reconcile_cycle(self) -> None:
        """Record a completed reconciliation cycle."""
        with self._lock:
            self._total_reconcile_cycles += 1
            self._interval_reconcile_cycles += 1

    def record_reconcile_error(self) -> None:
        """Record a reconciliation cycle failure."""
        with self._lock:
            self._total_reconcile_errors += 1
            self._interval_reconcile_errors += 1

    # ------------------------------------------------------------------
    # Summary emission
    # ------------------------------------------------------------------

    def get_summary_if_due(self) -> dict[str, object] | None:
        """Return interval stats if the summary interval has elapsed.

        Returns ``None`` if the interval has not elapsed yet.
        The caller is responsible for enriching the summary with live data
        (Recorder configs, worker markers, DB status) and logging it.

        Resets interval counters on each emission.
        """
        # Check phase transition
        if self._window.consume_startup_transition():
            with self._lock:
                total_cycles = self._total_reconcile_cycles
                total_errors = self._total_reconcile_errors
            log.info(
                "controller.startup_phase_complete",
                startup_duration_s=self._window._startup_duration_s,
                total_reconcile_cycles=total_cycles,
                total_reconcile_errors=total_errors,
                summary_interval_s=self._window._summary_interval_s,
            )

        if not self._window.is_summary_due():
            return None

        elapsed = self._window.mark_summary_emitted()

        with self._lock:
            summary: dict[str, object] = {
                "interval_s": round(elapsed, 1),
                "interval_reconcile_cycles": self._interval_reconcile_cycles,
                "interval_reconcile_errors": self._interval_reconcile_errors,
                "total_reconcile_cycles": self._total_reconcile_cycles,
                "total_reconcile_errors": self._total_reconcile_errors,
                "uptime_s": round(self._window.uptime_s, 0),
            }

            # Reset interval
            self._interval_reconcile_cycles = 0
            self._interval_reconcile_errors = 0

        return summary

    def emit_final_summary(self) -> None:
        """Emit a final summary at shutdown."""
        with self._lock:
            log.info(
                "controller.final_summary",
                total_reconcile_cycles=self._total_reconcile_cycles,
                total_reconcile_errors=self._total_reconcile_errors,
                uptime_s=round(self._window.uptime_s, 0),
                pending_cycles_since_last_summary=self._interval_reconcile_cycles,
            )
