"""Silvasonic Processor — Data ingestion & storage retention (ADR-0019).

The Processor is an **immutable Tier 1** service responsible for:
- **Indexer:** Scans Recorder workspace for promoted WAV files, extracts
  metadata, and registers them in the ``recordings`` table.
- **Janitor:** Monitors disk utilization and enforces the escalating
  retention policy to prevent storage exhaustion (ADR-0011 §6).  It also
  keeps the database file in bounds: batched retention of old detections
  and a regular WAL checkpoint (ADR-0037).

Inherits the full ``SilvaService`` managed lifecycle: structured logging,
health monitoring, Redis heartbeats with liveness watchdog, and graceful
shutdown.
"""

import asyncio
import contextlib
import inspect
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from silvasonic.core.database.session import get_session
from silvasonic.core.enrichment.enrichment_task import (
    POLL_INTERVAL_S as DEFAULT_ENRICHMENT_POLL_INTERVAL_S,
)
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.paths import analyzer_dir
from silvasonic.core.schemas.settings import StorageSettings, valid_section
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent
from silvasonic.core.service import SilvaService
from silvasonic.processor import database_maintenance, indexer, janitor, reconciliation
from silvasonic.processor.indexer import IndexerState
from silvasonic.processor.janitor import RetentionMode
from silvasonic.processor.settings import ProcessorEnvSettings

if TYPE_CHECKING:
    from silvasonic.processor.modules.indexer_stats import IndexerStats
    from silvasonic.processor.modules.janitor_stats import JanitorStats

log = structlog.get_logger()

#: How often (seconds) the Janitor's loop looks at what is due.
MAINTENANCE_TICK_S = 1.0

#: Longest wait between two liveness watchdog touches inside sleep intervals.
#: Keeps ``HealthMonitor.is_live()`` (60 s) and systemd ``WatchdogSec=120s``
#: well inside their windows even if ``index_interval_s`` is raised.
WATCHDOG_TOUCH_INTERVAL_S = 15.0


class ProcessorService(SilvaService):
    """Processor service — data ingestion and storage retention.

    Class Attributes:
        service_name: ``"processor"``
        service_port: Default ``9200``, overridden by ``SILVASONIC_PROCESSOR_PORT``.
    """

    service_name = "processor"
    service_port = 9200  # Static default — overridden in __init__

    def __init__(self) -> None:
        """Initialize with settings from environment."""
        self._env_config = ProcessorEnvSettings()
        self.service_port = self._env_config.PROCESSOR_PORT
        super().__init__(
            instance_id="processor",
            redis_url=self._env_config.REDIS_URL,
            heartbeat_interval=self._env_config.HEARTBEAT_INTERVAL_S,
        )
        # Runtime config from DB — loaded in load_config(), defaults until then
        self._settings = StorageSettings()
        self._recordings_dir = Path(self._env_config.RECORDINGS_DIR)
        self._processor_dir = Path(self._env_config.PROCESSOR_DIR)
        self._birdnet_dir = Path(self._env_config.BIRDNET_DIR)
        self._bats_dir = Path(self._env_config.BATS_DIR)
        self._enrichment_poll_interval_s: float = self._env_config.ENRICHMENT_POLL_INTERVAL_S
        self._enrichment_task: EnrichmentTask | None = None

        # Indexer metrics (reported in heartbeat)
        self._total_indexed: int = 0
        self._last_indexed_at: datetime | None = None
        self._reconciled_count: int = 0
        # Known files, directory listings and broken files, kept across cycles
        self._indexer_state = IndexerState(on_progress=self._touch_main_loop)

        # Per-loop liveness timestamps (M2): only the main loop advances
        # HealthMonitor.touch(), gated on background maintenance progress.
        self._maintenance_progress_at: float | None = None
        self._maintenance_stalled: bool = False

        # Janitor metrics (reported in heartbeat)
        self._disk_usage_percent: float = 0.0
        self._janitor_mode: str = RetentionMode.IDLE.value
        self._cloud_sync_fallback: bool = False
        self._files_deleted_total: int = 0
        # Monotonic time of the last Janitor cycle's start
        self._last_cleanup_at: float | None = None
        # Process-lifetime memo for E-3 closed-day journal pruning
        self._journal_prune_state = janitor.JournalPruneState()
        # Monotonic time of the last WAL checkpoint attempt (ADR-0037)
        self._last_wal_checkpoint_at: float | None = None
        self._maintenance_task: asyncio.Task[None] | None = None

        # Snapshot Refresh: monitor storage settings and tuning (ADR-0031)
        self._config_sections = ["storage"]

    async def load_config(self) -> None:
        """Read StorageSettings from the ``storage`` settings section (ADR-0023).

        Called by ``SilvaService._setup()`` before ``run()``.  Best-effort:
        if the DB is unreachable the base class logs a warning and the
        service starts with Pydantic defaults.  A stored value the model
        refuses costs only its own field, which keeps its value in use, the
        default at the first load (core's ``valid_section``); the Processor
        logs ``processor.settings_invalid`` with the field names and the
        model's messages.  A row that is no mapping is refused as a whole
        the same way and keeps the section in use.
        """
        from silvasonic.core.database.models.system import SettingsSection

        async with get_session() as session:
            row = await session.get(SettingsSection, "storage")
            if row is not None:
                settings, rejected = valid_section(StorageSettings, row.value, self._settings)
                if rejected:
                    log.error(
                        "processor.settings_invalid",
                        section="storage",
                        errors=[{"field": item.field, "error": item.error} for item in rejected],
                        replaced="section"
                        if any(not item.field for item in rejected)
                        else "fields",
                    )
                self._settings = settings
                log.info(
                    "processor.config_loaded",
                    warning_percent=self._settings.warning_percent,
                    critical_percent=self._settings.critical_percent,
                    emergency_percent=self._settings.emergency_percent,
                    cleanup_interval_s=self._settings.cleanup_interval_s,
                    index_interval_s=self._settings.index_interval_s,
                )
            else:
                log.info("processor.config_using_defaults")

    def get_extra_meta(self) -> dict[str, Any]:
        """Service-specific heartbeat metadata (ADR-0019 §2.4)."""
        extra = {
            "indexer": {
                "total_indexed": self._total_indexed,
                "last_indexed_at": (
                    self._last_indexed_at.isoformat() if self._last_indexed_at else None
                ),
                "reconciled_count": self._reconciled_count,
            },
            "janitor": {
                "disk_usage_percent": round(self._disk_usage_percent, 1),
                "current_mode": self._janitor_mode,
                "files_deleted_total": self._files_deleted_total,
            },
        }

        # Upload Worker metrics
        if hasattr(self, "_upload_worker"):
            uw = self._upload_worker.stats
            extra["cloud_sync"] = {
                "total_pending": uw.total_pending,
                "uploaded_count": uw.uploaded_count,
                "failed_count": uw.failed_count,
                "last_upload_at": uw.last_upload_at,
            }

        enrichment = getattr(self, "_enrichment_task", None)
        if enrichment is not None:
            extra["enrichment"] = {
                "running": enrichment.running,
                "pending": len(enrichment.pending_items),
            }

        return extra

    def _touch_maintenance(self) -> None:
        """Record forward progress in the background Janitor/maintenance loop."""
        self._maintenance_progress_at = time.monotonic()
        if getattr(self, "_maintenance_stalled", False):
            self._maintenance_stalled = False
            log.info("processor.maintenance_resumed")

    def _touch_main_loop(self) -> None:
        """Advance the process liveness watchdog from the main loop only.

        Refuses to refresh ``HealthMonitor`` if the background maintenance task
        has started and stalled beyond ``liveness_timeout`` without reporting
        progress, so neither a hung Indexer nor a hung Janitor can keep
        ``WATCHDOG=1`` alive.
        """
        maint_at = getattr(self, "_maintenance_progress_at", None)
        if maint_at is not None:
            raw_timeout = getattr(self.health, "_liveness_timeout", 60.0)
            timeout_s = float(raw_timeout) if isinstance(raw_timeout, int | float) else 60.0
            elapsed = time.monotonic() - maint_at
            if elapsed >= timeout_s:
                if not getattr(self, "_maintenance_stalled", False):
                    self._maintenance_stalled = True
                    log.error(
                        "processor.maintenance_stalled",
                        stalled_s=round(elapsed, 2),
                        liveness_timeout_s=timeout_s,
                    )
                return
        self.health.touch()

    async def _run_reconciliation_audit_once(self) -> None:
        """Run Reconciliation Audit once on startup (Split-Brain healing)."""
        self._touch_main_loop()
        try:
            async with get_session() as session:
                self._reconciled_count = await reconciliation.run_audit(
                    session,
                    self._recordings_dir,
                    on_progress=self._touch_main_loop,
                )
            self.health.update_status(
                HealthComponent.INDEXER,
                True,
                "reconciliation_complete",
                state=ComponentHealthState.RUNNING,
            )
        except Exception:
            log.exception("processor.reconciliation_failed")
            self.health.update_status(
                HealthComponent.INDEXER,
                False,
                "reconciliation_failed",
                state=ComponentHealthState.FAILED,
            )
        self._touch_main_loop()

    async def _run_indexer_cycle(self, stats: IndexerStats) -> None:
        """Run one cycle of the Indexer."""
        try:
            async with get_session() as session:
                result = await indexer.index_recordings(
                    session,
                    self._recordings_dir,
                    state=self._indexer_state,
                    stats=stats,
                )
            if result.new > 0:
                self._total_indexed += result.new
                self._last_indexed_at = datetime.now(UTC)
            if result.database_error is not None:
                self.health.update_status(
                    HealthComponent.INDEXER,
                    False,
                    f"database error: {result.database_error}",
                    state=ComponentHealthState.FAILED,
                )
            elif result.new > 0:
                self.health.update_status(
                    HealthComponent.INDEXER,
                    True,
                    f"indexed {result.new} new",
                    state=ComponentHealthState.RUNNING,
                )
            elif result.errors > 0:
                self.health.update_status(
                    HealthComponent.INDEXER,
                    False,
                    f"{result.errors} errors",
                    state=ComponentHealthState.FAILED,
                )
            else:
                self.health.update_status(
                    HealthComponent.INDEXER, True, state=ComponentHealthState.IDLE
                )
            # Broken files are skipped from now on; log when the list grows
            if result.error_details:
                log.info(
                    "processor.errored_files_blacklisted",
                    count=len(self._indexer_state.broken),
                )
        except Exception:
            log.exception("processor.indexer_error")
            self.health.update_status(
                HealthComponent.INDEXER, False, "error", state=ComponentHealthState.FAILED
            )

    async def _run_journal_pruning(self) -> None:
        """Prune closed past-day segment journals past the 7-day forensic buffer (E-3)."""
        try:
            await janitor.prune_closed_journals_safe(
                self._recordings_dir,
                on_progress=self._touch_maintenance,
                state=getattr(self, "_journal_prune_state", None),
            )
        except Exception:
            log.exception("processor.journal_pruning_error")

    async def _run_janitor_cycle(self, stats: JanitorStats) -> None:
        """Run one Janitor cycle: file retention, journal pruning, then detection retention."""
        self._touch_maintenance()
        try:
            jr = await janitor.run_cleanup_safe(
                self._recordings_dir,
                self._settings,
                stats=stats,
                on_progress=self._touch_maintenance,
            )
            self._disk_usage_percent = jr.disk_usage_percent
            self._janitor_mode = jr.mode.value
            self._cloud_sync_fallback = jr.cloud_sync_fallback
            self._files_deleted_total += jr.recordings_deleted
            # Deleting past the database is a fault even when it works
            healthy = jr.errors == 0 and jr.filesystem_fallback is None
            detail = f"{jr.mode.value} - deleted {jr.recordings_deleted}"
            if jr.error is not None:
                detail += f", error: {jr.error}"
            elif jr.errors:
                detail += f", {jr.errors} errors"
            if jr.filesystem_fallback is not None:
                detail += f", filesystem fallback: {jr.filesystem_fallback}"
            self.health.update_status(
                HealthComponent.JANITOR,
                healthy,
                detail,
                state=ComponentHealthState.RUNNING if healthy else ComponentHealthState.FAILED,
            )
        except Exception:
            log.exception("processor.janitor_error")
            self.health.update_status(
                HealthComponent.JANITOR, False, "error", state=ComponentHealthState.FAILED
            )
        await self._run_journal_pruning()
        await self._run_detection_retention(stats)

    async def _run_maintenance_once(self, now: float) -> None:
        """Run whatever of the Janitor's work is due at monotonic time ``now``.

        The Janitor cycle runs every ``storage.cleanup_interval_s``, counted
        from the start of the previous one; the WAL checkpoint every
        ``storage.wal_checkpoint_interval_s``.  Both follow the clock, not the
        Indexer: a slow Indexer cycle delays neither.
        """
        if (
            self._last_cleanup_at is None
            or now - self._last_cleanup_at >= self._settings.cleanup_interval_s
        ):
            self._last_cleanup_at = now
            await self._run_janitor_cycle(self._janitor_stats)
        await self._run_wal_checkpoint()
        self._touch_maintenance()
        self._janitor_stats.maybe_emit_summary(
            mode=self._janitor_mode,
            disk_usage_percent=self._disk_usage_percent,
            cloud_sync_fallback=self._cloud_sync_fallback,
        )

    async def _run_maintenance(self) -> None:
        """The Janitor's own loop, beside the Indexer's, until shutdown.

        Wakes every ``MAINTENANCE_TICK_S`` and runs what is due, so a changed
        interval takes effect within a tick.  A failure never ends the loop.
        """
        while not self._shutdown_event.is_set():
            try:
                await self._run_maintenance_once(time.monotonic())
            except Exception:
                log.exception("processor.maintenance_error")
            await self._wait_for_shutdown(MAINTENANCE_TICK_S)

    async def _wait_for_shutdown(self, seconds: float) -> None:
        """Sleep ``seconds``, or less if shutdown is requested."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=seconds)

    async def _wait_for_shutdown_touching(self, seconds: float) -> None:
        """Sleep ``seconds`` or until shutdown, touching the liveness watchdog meanwhile."""
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        while not self._shutdown_event.is_set():
            self._touch_main_loop()
            remaining = until - loop.time()
            if remaining <= 0:
                return
            await self._wait_for_shutdown(min(remaining, WATCHDOG_TOUCH_INTERVAL_S))

    def _ensure_maintenance_task(self) -> None:
        """Start the Janitor's loop, or start it again if it ended unexpectedly."""
        task = self._maintenance_task
        if task is not None and not task.done():
            return
        if task is not None and not task.cancelled() and task.exception() is not None:
            log.error("processor.maintenance_task_died", error=repr(task.exception()))
        self._touch_maintenance()
        self._maintenance_task = asyncio.create_task(self._run_maintenance())

    async def _run_detection_retention(self, stats: JanitorStats) -> None:
        """Delete detections past ``storage.detection_max_age_days`` (ADR-0037).

        Off while that setting is ``None``.  A failure is logged and retried
        in the next Janitor cycle; it never stops the loop.
        """
        try:
            cutoff = database_maintenance.detection_cutoff(
                datetime.now(UTC), self._settings.detection_max_age_days
            )
            if cutoff is None:
                return
            result = await database_maintenance.delete_expired_detections(
                get_session,
                self._recordings_dir.parent,
                cutoff=cutoff,
                batch_rows=self._settings.detection_cleanup_batch_rows,
                on_progress=self._touch_maintenance,
            )
        except Exception:
            log.exception("processor.detection_retention_error")
            return
        stats.record_detections_deleted(
            detections_deleted=result.detections_deleted,
            clips_deleted=result.clips_deleted,
            errors=result.errors,
            complete=result.complete,
        )

    async def _run_wal_checkpoint(self) -> None:
        """Checkpoint the WAL every ``storage.wal_checkpoint_interval_s`` (ADR-0037)."""
        now = time.monotonic()
        if not database_maintenance.is_checkpoint_due(
            self._settings.wal_checkpoint_interval_s, self._last_wal_checkpoint_at, now
        ):
            return
        self._last_wal_checkpoint_at = now
        self._touch_maintenance()
        try:
            await database_maintenance.run_wal_checkpoint()
        except Exception:
            log.exception("processor.wal_checkpoint_error")
        self._touch_maintenance()

    async def run(self) -> None:
        """Main service loop — Reconciliation Audit + Indexer polling.

        1. Run Reconciliation Audit once on startup (Split-Brain healing).
        2. Start the UploadWorker as a background task.
        3. Start the Janitor's own loop (:meth:`_run_maintenance`).
        4. Periodic Indexer loop: scan workspace, register new recordings.
        """
        self._maintenance_progress_at = None
        self._maintenance_stalled = False
        if self._indexer_state.on_progress is None:
            self._indexer_state.on_progress = self._touch_main_loop
        self.health.update_status(
            HealthComponent.PROCESSOR, True, state=ComponentHealthState.RUNNING
        )
        self._touch_main_loop()

        # Initialize Upload Worker
        from silvasonic.processor.modules.indexer_stats import IndexerStats
        from silvasonic.processor.modules.janitor_stats import JanitorStats
        from silvasonic.processor.modules.upload_stats import UploadStats
        from silvasonic.processor.upload_worker import UploadWorker

        upload_stats = UploadStats(
            startup_duration_s=self._env_config.PROCESSOR_LOG_STARTUP_S,
            summary_interval_s=self._env_config.PROCESSOR_LOG_SUMMARY_INTERVAL_S,
        )
        self._indexer_stats = IndexerStats(
            startup_duration_s=self._env_config.PROCESSOR_LOG_STARTUP_S,
            summary_interval_s=self._env_config.PROCESSOR_LOG_SUMMARY_INTERVAL_S,
        )
        self._janitor_stats = JanitorStats(
            startup_duration_s=self._env_config.PROCESSOR_LOG_STARTUP_S,
            summary_interval_s=self._env_config.PROCESSOR_LOG_SUMMARY_INTERVAL_S,
        )
        self._upload_worker = UploadWorker(
            get_session,
            self.health,
            self._recordings_dir,
            stats=upload_stats,
            on_progress=lambda: None,
        )

        # --- Phase 1: Reconciliation Audit (once on startup) ---
        await self._run_reconciliation_audit_once()

        # Start Upload Worker in background
        self._upload_task = asyncio.create_task(self._upload_worker.run())

        # Start multi-analyzer species portrait enrichment in background (ADR-0042 §2.10)
        birdnet_dir = getattr(self, "_birdnet_dir", analyzer_dir("birdnet"))
        bats_dir = getattr(self, "_bats_dir", analyzer_dir("bats"))
        poll_interval_s = getattr(
            self, "_enrichment_poll_interval_s", DEFAULT_ENRICHMENT_POLL_INTERVAL_S
        )
        self._enrichment_task = EnrichmentTask.for_analyzers(
            [("birdnet", birdnet_dir), ("bats", bats_dir)],
            poll_interval_s=poll_interval_s,
        )
        self._enrichment_task.start()

        # --- Phase 2: Janitor on its own clock, Indexer polling loop ---
        log.info(
            "processor.indexer_started",
            interval=self._settings.index_interval_s,
            recordings_dir=str(self._recordings_dir),
        )
        log.info(
            "processor.janitor_started",
            interval=self._settings.cleanup_interval_s,
            batch_size=self._settings.cleanup_batch_files,
        )

        try:
            while not self._shutdown_event.is_set():
                # --- Snapshot Refresh: reload storage settings and tuning (ADR-0031) ---
                await self._refresh_config()
                self._ensure_maintenance_task()

                # --- Indexer (every cycle) ---
                await self._run_indexer_cycle(self._indexer_stats)
                self._indexer_stats.maybe_emit_summary()

                self._touch_main_loop()
                await self._wait_for_shutdown_touching(self._settings.index_interval_s)
        finally:
            if self._enrichment_task is not None:
                await self._enrichment_task.stop()
            if self._maintenance_task is not None:
                self._maintenance_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._maintenance_task
            if hasattr(self, "_upload_worker"):
                stop_result = self._upload_worker.stop()
                if inspect.isawaitable(stop_result):
                    await stop_result
            if hasattr(self, "_upload_task") and not self._upload_task.done():
                self._upload_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._upload_task

        # Emit final shutdown summaries
        self._indexer_stats.emit_final_summary()
        self._janitor_stats.emit_final_summary()


if __name__ == "__main__":
    ProcessorService().start()
