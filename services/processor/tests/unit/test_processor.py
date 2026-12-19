"""Unit tests for silvasonic-processor service — 100 % coverage.

Covers the ProcessorService (SilvaService subclass) including:
- Package import
- Service configuration (port from env)
- StorageSettings Pydantic defaults
- load_config() DB reading hook
- run() lifecycle with shutdown event
- get_extra_meta() placeholder
- __main__ guard
"""

import asyncio
import contextlib
import json
import sys
import time
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor.__main__ import ProcessorService
from silvasonic.processor.indexer import IndexerState, IndexResult
from silvasonic.processor.janitor import JanitorResult, RetentionMode


def _make_bare_service() -> Any:
    """Create a bare ProcessorService without triggering SilvaService.__init__.

    Sets up a mock _ctx with a real HealthMonitor so the ``svc.health`` property
    works without type-checker complaints.

    Returns ``Any`` so mock attributes (return_value, assert_called, etc.)
    are accessible without the type checker's ``unresolved-attribute`` errors.
    """
    svc = ProcessorService.__new__(ProcessorService)
    svc._ctx = MagicMock()
    svc._ctx.health = HealthMonitor()
    svc._settings = StorageSettings()
    svc._shutdown_event = asyncio.Event()
    # Phase 3: Indexer attributes
    svc._recordings_dir = Path("/data/recorder")
    svc._total_indexed = 0
    svc._last_indexed_at = None
    svc._reconciled_count = 0
    svc._indexer_state = IndexerState()
    # Phase 4: Janitor attributes
    svc._disk_usage_percent = 0.0
    svc._janitor_mode = RetentionMode.IDLE.value
    svc._files_deleted_total = 0
    svc._cloud_sync_fallback = False
    svc._last_cleanup_at = None
    svc._maintenance_task = None
    svc._janitor_stats = MagicMock()
    # Database maintenance: a checkpoint just ran, so none is due in a test
    # that does not ask for one
    svc._last_wal_checkpoint_at = time.monotonic()
    return svc


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestProcessorEnvSettings:
    """Tests for environment variable overrides."""

    def test_service_port_env_override(self) -> None:
        """service_port respects SILVASONIC_PROCESSOR_PORT at instantiation."""
        svc = _make_bare_service()
        # Simulate __init__ reading env var
        with patch.dict("os.environ", {"SILVASONIC_PROCESSOR_PORT": "7777"}):
            from silvasonic.processor.settings import ProcessorEnvSettings

            cfg = ProcessorEnvSettings()
            svc.service_port = cfg.PROCESSOR_PORT
        assert svc.service_port == 7777

    def test_log_startup_env_override(self) -> None:
        """PROCESSOR_LOG_STARTUP_S respects env override."""
        with patch.dict("os.environ", {"SILVASONIC_PROCESSOR_LOG_STARTUP_S": "120.0"}):
            from silvasonic.processor.settings import ProcessorEnvSettings

            cfg = ProcessorEnvSettings()
            assert cfg.PROCESSOR_LOG_STARTUP_S == 120.0

    def test_log_summary_interval_env_override(self) -> None:
        """PROCESSOR_LOG_SUMMARY_INTERVAL_S respects env override."""
        with patch.dict("os.environ", {"SILVASONIC_PROCESSOR_LOG_SUMMARY_INTERVAL_S": "600.0"}):
            from silvasonic.processor.settings import ProcessorEnvSettings

            cfg = ProcessorEnvSettings()
            assert cfg.PROCESSOR_LOG_SUMMARY_INTERVAL_S == 600.0


# ---------------------------------------------------------------------------
# StorageSettings (Pydantic defaults)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestStorageSettings:
    """Tests for StorageSettings config schema defaults."""

    def test_settings_defaults(self) -> None:
        """StorageSettings() defaults match config/defaults.yml values."""
        s = StorageSettings()
        assert s.warning_percent == 70.0
        assert s.critical_percent == 80.0
        assert s.emergency_percent == 90.0
        assert s.cleanup_interval_s == 60
        assert s.cleanup_batch_files == 50
        assert s.index_interval_s == 2.0
        assert s.detection_max_age_days is None
        assert s.detection_cleanup_batch_rows == 500
        assert s.wal_checkpoint_interval_s == 300

    def test_settings_round_trip(self) -> None:
        """Serialize to JSON → deserialize → identical model."""
        original = StorageSettings()
        serialized = original.model_dump_json()
        restored = StorageSettings(**json.loads(serialized))
        assert restored == original


# ---------------------------------------------------------------------------
# ProcessorService.load_config()
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestProcessorLoadConfig:
    """Tests for the load_config() hook (DB reading)."""

    async def test_load_config_reads_db(self) -> None:
        """load_config() reads StorageSettings from the storage settings section."""
        svc = _make_bare_service()

        mock_row = MagicMock()
        mock_row.value = {
            "warning_percent": 65.0,
            "critical_percent": 75.0,
            "emergency_percent": 85.0,
            "cleanup_interval_s": 30,
            "cleanup_batch_files": 25,
            "index_interval_s": 1.0,
        }

        with patch(
            "silvasonic.processor.__main__.get_session",
        ) as mock_session:
            mock_ctx = AsyncMock()
            mock_ctx.get.return_value = mock_row
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await svc.load_config()

        assert svc._settings.warning_percent == 65.0
        assert svc._settings.cleanup_batch_files == 25
        assert svc._settings.index_interval_s == 1.0

    async def test_load_config_refused_field_costs_only_itself(self) -> None:
        """A stored value outside the bounds keeps its value in use; the rest applies."""
        svc = _make_bare_service()
        svc._settings = StorageSettings(detection_cleanup_batch_rows=200)

        mock_row = MagicMock()
        mock_row.value = {
            "warning_percent": 65.0,
            "critical_percent": 75.0,
            "emergency_percent": 85.0,
            "detection_max_age_days": -3,
            "detection_cleanup_batch_rows": 5000,
            "wal_checkpoint_interval_s": 0,
        }

        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch("silvasonic.processor.__main__.log") as mock_log,
        ):
            mock_ctx = AsyncMock()
            mock_ctx.get.return_value = mock_row
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await svc.load_config()

        assert svc._settings.warning_percent == 65.0
        assert svc._settings.wal_checkpoint_interval_s == 0
        assert svc._settings.detection_max_age_days is None
        assert svc._settings.detection_cleanup_batch_rows == 200
        event, *_ = mock_log.error.call_args.args
        assert event == "processor.settings_invalid"
        fields = [item["field"] for item in mock_log.error.call_args.kwargs["errors"]]
        assert fields == ["detection_max_age_days", "detection_cleanup_batch_rows"]
        assert mock_log.error.call_args.kwargs["replaced"] == "fields"

    @pytest.mark.parametrize("stored", [None, [], "storage", 42])
    async def test_load_config_row_without_mapping_keeps_section(self, stored: object) -> None:
        """A row that is no mapping is refused as a whole and logged, not skipped."""
        svc = _make_bare_service()
        in_use = StorageSettings(warning_percent=65.0, critical_percent=75.0)
        svc._settings = in_use

        mock_row = MagicMock()
        mock_row.value = stored

        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch("silvasonic.processor.__main__.log") as mock_log,
        ):
            mock_ctx = AsyncMock()
            mock_ctx.get.return_value = mock_row
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await svc.load_config()

        assert svc._settings == in_use
        event, *_ = mock_log.error.call_args.args
        assert event == "processor.settings_invalid"
        assert mock_log.error.call_args.kwargs["replaced"] == "section"
        assert [item["field"] for item in mock_log.error.call_args.kwargs["errors"]] == [""]

    async def test_load_config_uses_defaults_when_no_row(self) -> None:
        """load_config() keeps Pydantic defaults when DB row is absent."""
        svc = _make_bare_service()
        original_settings = StorageSettings()

        with patch(
            "silvasonic.processor.__main__.get_session",
        ) as mock_session:
            mock_ctx = AsyncMock()
            mock_ctx.get.return_value = None
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await svc.load_config()

        assert svc._settings == original_settings


# ---------------------------------------------------------------------------
# Cycle Methods
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestProcessorCycles:
    """Tests for the isolated cycle methods."""

    async def test_reconciliation_audit_success(self) -> None:
        """_run_reconciliation_audit_once updates metric and health on success."""
        svc = _make_bare_service()
        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch(
                "silvasonic.processor.__main__.reconciliation.run_audit",
                new_callable=AsyncMock,
                return_value=5,
            ),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            await svc._run_reconciliation_audit_once()

        assert svc._reconciled_count == 5
        status = svc.health.get_status()
        assert status["components"]["indexer"]["healthy"] is True

    async def test_reconciliation_audit_exception(self) -> None:
        """Exception during reconciliation audit sets health to false."""
        svc = _make_bare_service()
        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch(
                "silvasonic.processor.__main__.reconciliation.run_audit",
                new_callable=AsyncMock,
                side_effect=RuntimeError,
            ),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            await svc._run_reconciliation_audit_once()

        status = svc.health.get_status()
        assert status["components"]["indexer"]["healthy"] is False
        assert "reconciliation_failed" in status["components"]["indexer"]["details"]

    async def test_indexer_cycle_new(self) -> None:
        """_run_indexer_cycle updates metrics when new files are indexed."""
        svc = _make_bare_service()
        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch(
                "silvasonic.processor.__main__.indexer.index_recordings",
                new_callable=AsyncMock,
                return_value=IndexResult(new=3),
            ),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            await svc._run_indexer_cycle(MagicMock())

        assert svc._total_indexed == 3
        status = svc.health.get_status()
        assert status["components"]["indexer"]["healthy"] is True

    async def test_indexer_cycle_errors(self) -> None:
        """_run_indexer_cycle passes its state on and sets unhealthy on errors."""
        svc = _make_bare_service()
        with (
            patch("silvasonic.processor.__main__.get_session") as mock_session,
            patch(
                "silvasonic.processor.__main__.indexer.index_recordings",
                new_callable=AsyncMock,
                return_value=IndexResult(errors=2, error_details=["err1"]),
            ) as index_recordings,
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            await svc._run_indexer_cycle(MagicMock())

        index_recordings.assert_awaited_once_with(
            mock_ctx, svc._recordings_dir, state=svc._indexer_state, stats=ANY
        )
        status = svc.health.get_status()
        assert status["components"]["indexer"]["healthy"] is False

    async def test_indexer_database_error_turns_health_red(self) -> None:
        """A database error while indexing is named in the Indexer's health (P-05)."""
        svc = _make_bare_service()
        with (
            patch("silvasonic.processor.__main__.get_session"),
            patch(
                "silvasonic.processor.__main__.indexer.index_recordings",
                new_callable=AsyncMock,
                return_value=IndexResult(new=2, errors=1, database_error="OperationalError"),
            ),
        ):
            await svc._run_indexer_cycle(MagicMock())

        indexer_status = svc.health.get_status()["components"]["indexer"]
        assert indexer_status["healthy"] is False
        assert "OperationalError" in indexer_status["details"]
        assert svc._total_indexed == 2

    async def test_janitor_cycle_success(self) -> None:
        """_run_janitor_cycle updates metrics when running successfully."""
        svc = _make_bare_service()
        with patch(
            "silvasonic.processor.__main__.janitor.run_cleanup_safe",
            new_callable=AsyncMock,
            return_value=JanitorResult(
                mode=RetentionMode.IDLE, disk_usage_percent=45.5, recordings_deleted=2
            ),
        ):
            await svc._run_janitor_cycle(MagicMock())

        assert svc._disk_usage_percent == 45.5
        assert svc._files_deleted_total == 2
        status = svc.health.get_status()
        assert status["components"]["janitor"]["healthy"] is True

    async def test_janitor_cycle_error_turns_health_red(self) -> None:
        """A cycle that ended on an error is unhealthy and names the error (X-10)."""
        svc = _make_bare_service()
        with patch(
            "silvasonic.processor.__main__.janitor.run_cleanup_safe",
            new_callable=AsyncMock,
            return_value=JanitorResult(
                mode=RetentionMode.DEFENSIVE,
                disk_usage_percent=85.0,
                errors=1,
                error="IntegrityError",
            ),
        ):
            await svc._run_janitor_cycle(MagicMock())

        janitor_status = svc.health.get_status()["components"]["janitor"]
        assert janitor_status["healthy"] is False
        assert "IntegrityError" in janitor_status["details"]

    async def test_janitor_filesystem_fallback_turns_health_red(self) -> None:
        """Deleting past the database is a fault: unhealthy, with the reason named."""
        svc = _make_bare_service()
        with patch(
            "silvasonic.processor.__main__.janitor.run_cleanup_safe",
            new_callable=AsyncMock,
            return_value=JanitorResult(
                mode=RetentionMode.PANIC,
                disk_usage_percent=95.0,
                recordings_deleted=3,
                filesystem_fallback="no_deletable_rows",
            ),
        ):
            await svc._run_janitor_cycle(MagicMock())

        janitor_status = svc.health.get_status()["components"]["janitor"]
        assert janitor_status["healthy"] is False
        assert "filesystem fallback: no_deletable_rows" in janitor_status["details"]
        assert svc._files_deleted_total == 3

    async def test_janitor_cycle_exception(self) -> None:
        """Exception during janitor cycle sets health to false."""
        svc = _make_bare_service()
        with patch(
            "silvasonic.processor.__main__.janitor.run_cleanup_safe",
            new_callable=AsyncMock,
            side_effect=RuntimeError,
        ):
            await svc._run_janitor_cycle(MagicMock())

        status = svc.health.get_status()
        assert status["components"]["janitor"]["healthy"] is False


# ---------------------------------------------------------------------------
# Database maintenance in the Janitor cycle (ADR-0037)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestProcessorDatabaseMaintenance:
    """Detection retention and WAL checkpoint, driven by the Janitor cycle."""

    async def test_janitor_cycle_runs_retention_after_cleanup(self) -> None:
        """A Janitor cycle also runs the detection retention, even after a failure."""
        svc = _make_bare_service()
        svc._run_detection_retention = AsyncMock()
        stats = MagicMock()
        with patch(
            "silvasonic.processor.__main__.janitor.run_cleanup_safe",
            new_callable=AsyncMock,
            side_effect=RuntimeError,
        ):
            await svc._run_janitor_cycle(stats)

        svc._run_detection_retention.assert_awaited_once_with(stats)

    async def test_janitor_follows_the_clock(self) -> None:
        """The cycle runs every cleanup_interval_s; the checkpoint decides on every tick."""
        svc = _make_bare_service()
        svc._settings = StorageSettings(cleanup_interval_s=60)
        svc._run_janitor_cycle = AsyncMock()
        svc._run_wal_checkpoint = AsyncMock()

        for now in (1000.0, 1030.0, 1059.9, 1060.0, 1100.0, 1120.0):
            await svc._run_maintenance_once(now)

        assert svc._run_janitor_cycle.await_count == 3  # at 1000, 1060 and 1120
        assert svc._run_wal_checkpoint.await_count == 6

    async def test_janitor_runs_while_an_indexer_cycle_hangs(self) -> None:
        """The Janitor has its own loop: a slow Indexer cycle does not delay it (P-01)."""
        svc = _make_bare_service()
        svc._env_config = MagicMock(PROCESSOR_LOG_STARTUP_S=0, PROCESSOR_LOG_SUMMARY_INTERVAL_S=300)
        svc._settings = StorageSettings().model_copy(update={"cleanup_interval_s": 0.05})
        svc._refresh_config = AsyncMock()
        svc._run_reconciliation_audit_once = AsyncMock()
        svc._run_detection_retention = AsyncMock()
        svc._run_wal_checkpoint = AsyncMock()
        never = asyncio.Event()
        index_started = asyncio.Event()
        two_cleanups = asyncio.Event()

        async def hanging_index(*_: object, **__: object) -> None:
            index_started.set()
            await never.wait()

        async def record_cleanup(*_: object, **__: object) -> JanitorResult:
            if cleanup.await_count >= 2:
                two_cleanups.set()
            return JanitorResult(mode=RetentionMode.IDLE, disk_usage_percent=10.0)

        cleanup = AsyncMock(side_effect=record_cleanup)
        with (
            patch("silvasonic.processor.__main__.MAINTENANCE_TICK_S", 0.01),
            patch("silvasonic.processor.upload_worker.UploadWorker") as worker,
            patch("silvasonic.processor.__main__.EnrichmentTask") as enrichment,
            patch("silvasonic.processor.__main__.get_session"),
            patch("silvasonic.processor.__main__.indexer.index_recordings", hanging_index),
            patch("silvasonic.processor.__main__.janitor.run_cleanup_safe", cleanup),
        ):
            worker.return_value.run = AsyncMock()
            enrichment.for_analyzers.return_value.stop = AsyncMock()
            task = asyncio.create_task(svc.run())
            try:
                await asyncio.wait_for(index_started.wait(), timeout=2.0)
                await asyncio.wait_for(two_cleanups.wait(), timeout=2.0)
            finally:
                svc._shutdown_event.set()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert cleanup.await_count >= 2
        assert svc._maintenance_task is not None
        assert svc._maintenance_task.done()

    async def test_maintenance_task_is_restarted_if_it_died(self) -> None:
        """A Janitor loop that ended unexpectedly is started again by the main loop."""
        svc = _make_bare_service()

        async def dies() -> None:
            raise SystemError("boom")

        svc._maintenance_task = asyncio.create_task(dies())
        with contextlib.suppress(SystemError):
            await svc._maintenance_task
        svc._run_maintenance = AsyncMock()

        svc._ensure_maintenance_task()
        await svc._maintenance_task

        svc._run_maintenance.assert_awaited_once()

    async def test_retention_is_off_by_default(self) -> None:
        """Without detection_max_age_days no detection is ever deleted."""
        svc = _make_bare_service()
        with patch(
            "silvasonic.processor.__main__.database_maintenance.delete_expired_detections",
            new_callable=AsyncMock,
        ) as mock_delete:
            await svc._run_detection_retention(MagicMock())

        mock_delete.assert_not_awaited()

    async def test_retention_passes_cutoff_and_batch_size(self) -> None:
        """With a horizon set, the cutoff and the batch size reach the retention."""
        svc = _make_bare_service()
        svc._settings = StorageSettings(detection_max_age_days=30, detection_cleanup_batch_rows=200)
        stats = MagicMock()
        outcome = MagicMock(detections_deleted=7, clips_deleted=2, errors=0, complete=True)
        with patch(
            "silvasonic.processor.__main__.database_maintenance.delete_expired_detections",
            new_callable=AsyncMock,
            return_value=outcome,
        ) as mock_delete:
            before = datetime.now(UTC)
            await svc._run_detection_retention(stats)
            after = datetime.now(UTC)

        call = mock_delete.await_args
        assert call is not None
        assert call.args[1] == Path("/data")
        assert call.kwargs["batch_rows"] == 200
        assert before - timedelta(days=30) <= call.kwargs["cutoff"] <= after - timedelta(days=30)
        stats.record_detections_deleted.assert_called_once_with(
            detections_deleted=7, clips_deleted=2, errors=0, complete=True
        )

    @pytest.mark.parametrize("days", [800_000, 10**9, 10**30])
    async def test_retention_with_a_huge_horizon_deletes_nothing(self, days: int) -> None:
        """A horizon past any representable date is off: no crash, no deletion.

        The model caps the horizon at 36500 days, so the value is set past
        its validation: the guard stays for a value that never was validated.
        """
        svc = _make_bare_service()
        svc._settings = StorageSettings.model_construct(detection_max_age_days=days)
        stats = MagicMock()
        with patch(
            "silvasonic.processor.__main__.database_maintenance.delete_expired_detections",
            new_callable=AsyncMock,
        ) as mock_delete:
            await svc._run_detection_retention(stats)

        mock_delete.assert_not_awaited()
        stats.record_detections_deleted.assert_not_called()

    async def test_retention_failure_does_not_escape(self) -> None:
        """A locked database is logged and retried next cycle; the loop goes on."""
        svc = _make_bare_service()
        svc._settings = StorageSettings(detection_max_age_days=30)
        stats = MagicMock()
        with patch(
            "silvasonic.processor.__main__.database_maintenance.delete_expired_detections",
            new_callable=AsyncMock,
            side_effect=RuntimeError("database is locked"),
        ):
            await svc._run_detection_retention(stats)

        stats.record_detections_deleted.assert_not_called()

    async def test_checkpoint_runs_when_due_and_remembers_the_time(self) -> None:
        """First cycle → checkpoint; the attempt time is kept for the next decision."""
        svc = _make_bare_service()
        svc._last_wal_checkpoint_at = None
        with patch(
            "silvasonic.processor.__main__.database_maintenance.run_wal_checkpoint",
            new_callable=AsyncMock,
        ) as mock_checkpoint:
            await svc._run_wal_checkpoint()
            await svc._run_wal_checkpoint()

        mock_checkpoint.assert_awaited_once_with()
        assert svc._last_wal_checkpoint_at is not None

    async def test_checkpoint_not_run_when_switched_off(self) -> None:
        """wal_checkpoint_interval_s = 0 → the Janitor never checkpoints."""
        svc = _make_bare_service()
        svc._last_wal_checkpoint_at = None
        svc._settings = StorageSettings(wal_checkpoint_interval_s=0)
        with patch(
            "silvasonic.processor.__main__.database_maintenance.run_wal_checkpoint",
            new_callable=AsyncMock,
        ) as mock_checkpoint:
            await svc._run_wal_checkpoint()

        mock_checkpoint.assert_not_awaited()

    async def test_checkpoint_failure_does_not_escape(self) -> None:
        """A failed checkpoint waits a full interval before the next attempt."""
        svc = _make_bare_service()
        svc._last_wal_checkpoint_at = None
        with patch(
            "silvasonic.processor.__main__.database_maintenance.run_wal_checkpoint",
            new_callable=AsyncMock,
            side_effect=RuntimeError("database is locked"),
        ) as mock_checkpoint:
            await svc._run_wal_checkpoint()
            await svc._run_wal_checkpoint()

        mock_checkpoint.assert_awaited_once_with()


# ---------------------------------------------------------------------------
# get_extra_meta
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestProcessorGetExtraMeta:
    """Tests for the get_extra_meta() override."""

    def test_extra_meta_has_indexer_and_janitor(self) -> None:
        """get_extra_meta() returns indexer + janitor metrics dict."""
        svc = _make_bare_service()
        meta = svc.get_extra_meta()
        assert "indexer" in meta
        assert meta["indexer"]["total_indexed"] == 0
        assert meta["indexer"]["last_indexed_at"] is None
        assert meta["indexer"]["reconciled_count"] == 0
        assert "janitor" in meta
        assert meta["janitor"]["disk_usage_percent"] == 0.0
        assert meta["janitor"]["current_mode"] == "idle"
        assert meta["janitor"]["files_deleted_total"] == 0


# ---------------------------------------------------------------------------
# __main__ guard
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestMainGuard:
    """Tests for the if __name__ == '__main__' guard."""

    def test_main_guard(self) -> None:
        """The if __name__ == '__main__' guard calls ProcessorService().start()."""
        import runpy

        # Remove cached module to prevent "found in sys.modules" RuntimeWarning,
        # and restore it afterwards so later tests patching silvasonic.processor.__main__
        # target the same module object that ProcessorService was imported from.
        saved = sys.modules.pop("silvasonic.processor.__main__", None)
        try:
            with (
                patch("silvasonic.core.service.SilvaService.start", MagicMock()) as mock_start,
                warnings.catch_warnings(),
            ):
                warnings.simplefilter("ignore", RuntimeWarning)
                runpy.run_module("silvasonic.processor.__main__", run_name="__main__")
                mock_start.assert_called_once()
        finally:
            if saved is not None:
                sys.modules["silvasonic.processor.__main__"] = saved

    def test_main_guard_preserves_module_identity_for_subsequent_patches(self) -> None:
        """Regression: test_main_guard must keep sys.modules['silvasonic.processor.__main__']."""
        before = sys.modules["silvasonic.processor.__main__"]
        self.test_main_guard()
        assert sys.modules.get("silvasonic.processor.__main__") is before
