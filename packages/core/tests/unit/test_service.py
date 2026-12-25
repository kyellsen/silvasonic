"""Unit tests for SilvaService, ConfigSchemas, and lazy DB sessions.

Covers the SilvaService base class lifecycle (_setup, _main, _teardown),
signal handling, dying-gasp, load_config hook, get_extra_meta, health
property, settings section schemas (Station/Recording/Storage/Sync/Birdnet), and lazy
session initialization.
"""

import asyncio
import signal
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas.settings import (
    BirdnetSettings,
    RecordingSettings,
    StationSettings,
    StorageSettings,
    SyncSettings,
    TimeWindow,
)

# ===================================================================
# SilvaService
# ===================================================================


def _make_test_service() -> Any:
    """Helper: build a minimal concrete SilvaService subclass."""
    from silvasonic.core.service import SilvaService

    class _Svc(SilvaService):
        service_name = "test"
        service_port = 19998

        async def run(self) -> None:
            """No-op placeholder."""

    return _Svc


@pytest.mark.unit
class TestSilvaService:
    """Tests for the SilvaService base class."""

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_setup_without_redis(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_server: MagicMock,
    ) -> None:
        """Setup completes even when Redis is unavailable."""
        from unittest.mock import ANY

        from silvasonic.core.service import SilvaService

        class TestService(SilvaService):
            """Test service."""

            service_name = "test"
            service_port = 19999

            async def run(self) -> None:
                """No-op."""

        with patch(
            "silvasonic.core.service_context.get_redis_connection",
            new_callable=AsyncMock,
        ) as mock_redis:
            mock_redis.return_value = None

            svc = TestService()
            await svc._setup()

            mock_logging.assert_called_once_with("test")
            mock_health_server.assert_called_once_with(port=19999, monitor=ANY)
            assert svc._ctx.heartbeat is not None
            assert svc._ctx.heartbeat.redis is None
            await svc._ctx.teardown()

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_setup_with_redis(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_server: MagicMock,
    ) -> None:
        """Setup starts heartbeat when Redis is available."""
        from silvasonic.core.service import SilvaService

        class TestService(SilvaService):
            """Test service."""

            service_name = "test"
            service_port = 19999

            async def run(self) -> None:
                """No-op."""

        redis_mock = AsyncMock()
        with patch(
            "silvasonic.core.service_context.get_redis_connection",
            new_callable=AsyncMock,
        ) as mock_conn:
            mock_conn.return_value = redis_mock

            svc = TestService()
            await svc._setup()

            assert svc._ctx.heartbeat is not None
            await svc._teardown()

    def test_run_not_implemented(self) -> None:
        """SilvaService.run() raises NotImplementedError."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        with pytest.raises(NotImplementedError):
            asyncio.run(svc.run())

    def test_handle_signal_sets_event(self) -> None:
        """Signal handler sets the shutdown event."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        assert not svc._shutdown_event.is_set()
        svc._handle_signal(signal.SIGTERM)
        assert svc._shutdown_event.is_set()

    def test_handle_signal_cancels_run_task(self) -> None:
        """Signal handler cancels _run_task when it exists."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        svc._run_task = mock_task

        svc._handle_signal(signal.SIGTERM)

        assert svc._shutdown_event.is_set()
        mock_task.cancel.assert_called_once()

    def test_handle_signal_no_task_does_not_raise(self) -> None:
        """Signal handler works safely when _run_task is None."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        svc._run_task = None
        svc._handle_signal(signal.SIGTERM)
        assert svc._shutdown_event.is_set()

    async def test_dying_gasp_published_on_run_exception(self) -> None:
        """On unexpected crash, dying-gasp heartbeat is published."""
        from silvasonic.core.service import SilvaService

        class _CrashSvc(SilvaService):
            service_name = "crasher"
            service_port = 19997

            async def run(self) -> None:
                raise RuntimeError("boom")

        svc = _CrashSvc()
        mock_heartbeat = AsyncMock()
        mock_rc = MagicMock()
        mock_rc.collect.return_value = {}
        svc._ctx.heartbeat = mock_heartbeat
        svc._ctx.resource_collector = mock_rc

        await svc._publish_dying_gasp(RuntimeError("boom"))

        mock_heartbeat.publish_once.assert_awaited_once()
        status = svc.health.get_status()
        assert status["status"] == "error"

    async def test_dying_gasp_without_heartbeat_does_not_raise(self) -> None:
        """_publish_dying_gasp is safe when Redis is unavailable."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        svc._ctx.heartbeat = None
        svc._ctx.resource_collector = None
        await svc._publish_dying_gasp(RuntimeError("no redis"))

    async def test_load_config_default_is_noop(self) -> None:
        """Default load_config() completes without error."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        await svc.load_config()

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_load_config_called_during_setup(
        self,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
    ) -> None:
        """load_config() is awaited inside _setup()."""
        from silvasonic.core.service import SilvaService

        config_called: list[bool] = []

        class _ConfigSvc(SilvaService):
            service_name = "cfgsvc"
            service_port = 19996

            async def load_config(self) -> None:
                config_called.append(True)

            async def run(self) -> None:
                """No-op."""

        with patch(
            "silvasonic.core.service_context.get_redis_connection",
            new_callable=AsyncMock,
        ) as mock_conn:
            mock_conn.return_value = None
            svc = _ConfigSvc()
            await svc._setup()

        assert config_called == [True]

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_load_config_exception_does_not_abort_setup(
        self,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
    ) -> None:
        """A failing load_config() only logs a warning — setup continues."""
        from silvasonic.core.service import SilvaService

        class _BrokenConfigSvc(SilvaService):
            service_name = "broken"
            service_port = 19995

            async def load_config(self) -> None:
                raise ConnectionError("db unreachable")

            async def run(self) -> None:
                """No-op."""

        with patch(
            "silvasonic.core.service_context.get_redis_connection",
            new_callable=AsyncMock,
        ) as mock_conn:
            mock_conn.return_value = None
            svc = _BrokenConfigSvc()
            await svc._setup()

    def test_get_extra_meta_returns_empty_dict(self) -> None:
        """Default get_extra_meta returns an empty dict."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        assert svc.get_extra_meta() == {}

    def test_health_property_delegates_to_ctx(self) -> None:
        """The health property returns the HealthMonitor from ServiceContext."""
        from silvasonic.core.service import SilvaService

        svc = SilvaService()
        assert svc.health is svc._ctx.health


@pytest.mark.unit
class TestSilvaServiceLifecycle:
    """Tests for SilvaService._main lifecycle."""

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch(
        "silvasonic.core.service_context.get_redis_connection",
        new_callable=AsyncMock,
    )
    async def test_main_lifecycle_normal_shutdown(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
    ) -> None:
        """_main: setup → run → teardown completes for graceful shutdown."""
        from silvasonic.core.service import SilvaService

        mock_redis.return_value = None

        class _QuickSvc(SilvaService):
            service_name = "quick"
            service_port = 19990

            async def run(self) -> None:
                self._shutdown_event.set()

        svc = _QuickSvc()
        await svc._main()

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch(
        "silvasonic.core.service_context.get_redis_connection",
        new_callable=AsyncMock,
    )
    async def test_main_lifecycle_crash_publishes_dying_gasp(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
    ) -> None:
        """_main: crashes in run() trigger dying gasp and re-raise."""
        from silvasonic.core.service import SilvaService

        mock_redis.return_value = None

        class _CrashSvc(SilvaService):
            service_name = "crasher"
            service_port = 19989

            async def run(self) -> None:
                raise RuntimeError("fatal error")

        svc = _CrashSvc()
        with pytest.raises(RuntimeError, match="fatal error"):
            await svc._main()

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch(
        "silvasonic.core.service_context.get_redis_connection",
        new_callable=AsyncMock,
    )
    async def test_main_cancelled_error_on_signal(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
    ) -> None:
        """_main: signal triggers CancelledError path."""
        from silvasonic.core.service import SilvaService

        mock_redis.return_value = None

        class _BlockingSvc(SilvaService):
            service_name = "blocker"
            service_port = 19988

            async def run(self) -> None:
                await asyncio.sleep(3600)

        svc = _BlockingSvc()

        async def cancel_after_start() -> None:
            while svc._run_task is None:
                await asyncio.sleep(0.01)
            svc._handle_signal(signal.SIGTERM)

        _signal_task = asyncio.create_task(cancel_after_start())
        await svc._main()
        assert svc._shutdown_event.is_set()
        assert _signal_task.done()


# ===================================================================
# Config Schemas
# ===================================================================


@pytest.mark.unit
class TestConfigSchemas:
    """Tests for Pydantic settings section schemas."""

    def test_station_settings_defaults(self) -> None:
        """StationSettings has correct defaults; the id is generated by the seeder."""
        s = StationSettings()
        assert s.id is None
        assert s.latitude is None
        assert s.longitude is None
        assert s.name == "Silvasonic MVP"

    def test_recording_settings_defaults(self) -> None:
        """RecordingSettings has correct defaults."""
        s = RecordingSettings()
        assert s.auto_enrollment is True
        assert s.max_microphones == 5

    def test_birdnet_settings_defaults(self) -> None:
        """BirdnetSettings has correct defaults."""
        s = BirdnetSettings()
        assert s.min_confidence == 0.65
        assert s.clip_padding_s == 3.0
        assert s.overlap_s == 0.0
        assert s.sensitivity == 1.0
        assert s.thread_count == 1
        assert s.processing_order == "oldest_first"

    def test_storage_settings_defaults(self) -> None:
        """StorageSettings has correct defaults."""
        s = StorageSettings()
        assert s.warning_percent == 70.0
        assert s.critical_percent == 80.0
        assert s.emergency_percent == 90.0
        assert s.cleanup_interval_s == 60
        assert s.cleanup_batch_files == 50
        assert s.index_interval_s == 2.0
        # ADR-0037: detection retention is off until a horizon is set
        assert s.detection_max_age_days is None
        assert s.detection_cleanup_batch_rows == 500
        assert s.wal_checkpoint_interval_s == 300

    def test_sync_settings_defaults(self) -> None:
        """SyncSettings has correct defaults; the switch lives in modules."""
        s = SyncSettings()
        assert "enabled" not in SyncSettings.model_fields
        assert s.poll_interval_s == 30
        assert s.bandwidth_limit_bytes_per_s == 1_048_576
        assert s.window is None

    def test_sync_settings_window(self) -> None:
        """A window parses from a plain dict."""
        s = SyncSettings.model_validate({"window": {"start": "22:00", "end": "06:00"}})
        assert s.window == TimeWindow(start="22:00", end="06:00")

    def test_station_settings_override(self) -> None:
        """StationSettings accepts overrides and serialises the id as a string."""
        station_id = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        s = StationSettings(id=station_id, latitude=48.13, longitude=11.58, name="München")
        assert s.latitude == 48.13
        assert s.name == "München"
        assert s.model_dump(mode="json")["id"] == str(station_id)

    @pytest.mark.parametrize(
        "values",
        [
            {"latitude": 90.5},
            {"latitude": -91},
            {"longitude": 180.01},
            {"longitude": -200},
            {"latitude": float("nan")},
        ],
    )
    def test_station_location_bounds(self, values: dict[str, float]) -> None:
        """A latitude beyond ±90° or a longitude beyond ±180° is refused."""
        with pytest.raises(ValidationError):
            StationSettings.model_validate(values)
        assert StationSettings(latitude=-90, longitude=180).longitude == 180


@pytest.mark.unit
class TestTimeWindow:
    """TimeWindow accepts HH:MM (24 h) only."""

    @pytest.mark.parametrize("value", ["00:00", "06:30", "23:59"])
    def test_valid(self, value: str) -> None:
        """Wall-clock times within a day pass."""
        assert TimeWindow(start=value, end=value).start == value

    @pytest.mark.parametrize("value", ["24:00", "6:30", "12:60", "12-30", "", "12:30:00"])
    def test_invalid(self, value: str) -> None:
        """Anything else is rejected."""
        with pytest.raises(ValidationError):
            TimeWindow(start=value, end="06:00")


# ===================================================================
# Snapshot Refresh (_refresh_config)
# ===================================================================


def _fake_settings_session(rows: list[dict[str, Any]]) -> AsyncMock:
    """Fake ``get_read_session()`` context for a select over ``settings`` columns.

    Each row is a dict of column values.  The fake answers with the tuple
    of the columns the statement selects, so a test does not depend on
    which column ``_refresh_config()`` compares.  Rows are read at call
    time: a test may change them between two refreshes.
    """

    async def _execute(stmt: Any) -> MagicMock:
        names = [column.name for column in stmt.selected_columns]
        result = MagicMock()
        result.all.return_value = [tuple(row[name] for name in names) for row in rows]
        return result

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_execute)
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _settings_row(section: str, revision: int, updated_at: str) -> dict[str, Any]:
    """Build one fake ``settings`` row."""
    from datetime import datetime

    return {
        "section": section,
        "value": {},
        "revision": revision,
        "updated_at": datetime.fromisoformat(updated_at),
    }


@pytest.mark.unit
class TestRefreshConfig:
    """Tests for SilvaService._refresh_config() staleness check (ADR-0031).

    Covers the behavioral branches:
    1. Short-circuit when no settings sections are declared.
    2. No-op when no revision has changed (staleness cache hit).
    3. Calls load_config() when a revision indicates a change.
    4. Swallows DB errors and keeps the previous configuration.
    5. Retries a failed load_config() on the next refresh.
    6. Sees a change whose updated_at went backwards (clock jump).
    """

    async def test_no_config_sections_returns_immediately(self) -> None:
        """Services without _config_sections skip the DB query entirely."""
        svc_cls = _make_test_service()
        svc = svc_cls()

        assert svc._config_sections == []

        # If it tried to hit the DB, it would raise (no session configured).
        # The fact that it completes means the short-circuit works.
        await svc._refresh_config()

    async def test_unchanged_revisions_skip_load_config(self) -> None:
        """When no revision has changed, load_config() is NOT called."""
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]

        # Pre-seed the cache to simulate a previous successful refresh
        svc._config_revisions = {"test_section": 4}
        rows = [_settings_row("test_section", 4, "2026-01-01T00:00:00+00:00")]
        svc.load_config = AsyncMock()

        with patch(
            "silvasonic.core.database.session.get_read_session",
            return_value=_fake_settings_session(rows),
        ):
            await svc._refresh_config()

        # load_config should NOT have been called — revision identical
        svc.load_config.assert_not_awaited()

    async def test_new_revision_triggers_load_config(self) -> None:
        """When the revision differs from the cache, load_config() IS called."""
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]

        svc._config_revisions = {"test_section": 4}
        rows = [_settings_row("test_section", 5, "2026-01-01T00:00:05+00:00")]
        svc.load_config = AsyncMock()

        with patch(
            "silvasonic.core.database.session.get_read_session",
            return_value=_fake_settings_session(rows),
        ):
            await svc._refresh_config()

        svc.load_config.assert_awaited_once()
        # Cache must be updated to the new revision
        assert svc._config_revisions == {"test_section": 5}

    async def test_first_refresh_always_triggers_load_config(self) -> None:
        """On first call (empty cache), load_config() is always called."""
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["section_a", "section_b"]

        # Cache is empty — first time
        assert svc._config_revisions == {}
        rows = [
            _settings_row("section_a", 1, "2026-04-11T00:00:00+00:00"),
            _settings_row("section_b", 1, "2026-04-11T00:00:00+00:00"),
        ]
        svc.load_config = AsyncMock()

        with patch(
            "silvasonic.core.database.session.get_read_session",
            return_value=_fake_settings_session(rows),
        ):
            await svc._refresh_config()

        svc.load_config.assert_awaited_once()
        assert svc._config_revisions == {"section_a": 1, "section_b": 1}

    async def test_db_error_swallowed_keeps_old_config(self) -> None:
        """DB errors are logged but don't crash — old config persists."""
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]
        svc.load_config = AsyncMock()

        # Simulate DB unreachable
        with patch(
            "silvasonic.core.database.session.get_read_session",
            side_effect=ConnectionError("db down"),
        ):
            # Must NOT raise
            await svc._refresh_config()

        # load_config should not have been called
        svc.load_config.assert_not_awaited()

    async def test_failed_load_config_is_retried_on_next_refresh(self) -> None:
        """A load_config() that fails once is called again on the next refresh.

        The cache must not record the new revision before the load
        succeeded, or the change would be skipped until restart.
        """
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]

        svc._config_revisions = {"test_section": 1}
        rows = [_settings_row("test_section", 2, "2026-01-01T00:00:05+00:00")]
        svc.load_config = AsyncMock(side_effect=[RuntimeError("database is locked"), None])

        with patch(
            "silvasonic.core.database.session.get_read_session",
            return_value=_fake_settings_session(rows),
        ):
            await svc._refresh_config()
            assert svc.load_config.await_count == 1
            assert svc._config_revisions == {"test_section": 1}

            await svc._refresh_config()

        assert svc.load_config.await_count == 2
        assert svc._config_revisions == {"test_section": 2}

    async def test_change_with_older_updated_at_is_picked_up(self) -> None:
        """A change written after the clock jumped back still reloads.

        The row's ``updated_at`` goes backwards, but the database trigger
        has incremented ``revision``.
        """
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]
        rows = [_settings_row("test_section", 1, "2026-06-01T12:00:00+00:00")]
        svc.load_config = AsyncMock()

        with patch(
            "silvasonic.core.database.session.get_read_session",
            return_value=_fake_settings_session(rows),
        ):
            await svc._refresh_config()
            assert svc.load_config.await_count == 1

            # The clock jumped back a month, then the section was edited.
            rows[0] = _settings_row("test_section", 2, "2026-05-01T12:00:00+00:00")
            await svc._refresh_config()

        assert svc.load_config.await_count == 2
        assert svc._config_revisions == {"test_section": 2}

    async def test_repeated_load_failure_is_warned_once(self) -> None:
        """A load_config() that keeps failing warns once, not every iteration.

        The failure is retried on every refresh (the worker loop runs
        every few seconds), so repeats of the same error go to debug, and
        the next successful refresh logs the recovery.
        """
        svc_cls = _make_test_service()
        svc = svc_cls()
        svc._config_sections = ["test_section"]
        rows = [_settings_row("test_section", 2, "2026-01-01T00:00:05+00:00")]
        rejected = ValueError("index_interval_s: must be greater than 0")
        svc.load_config = AsyncMock(side_effect=[rejected, rejected, rejected, None])

        with (
            patch(
                "silvasonic.core.database.session.get_read_session",
                return_value=_fake_settings_session(rows),
            ),
            patch("silvasonic.core.service.logger") as mock_logger,
        ):
            for _ in range(3):
                await svc._refresh_config()
            assert mock_logger.warning.call_count == 1
            assert mock_logger.debug.call_count == 2

            await svc._refresh_config()

        assert svc.load_config.await_count == 4
        assert svc._config_revisions == {"test_section": 2}
        assert mock_logger.warning.call_count == 1
        events = [c.args[0] for c in mock_logger.info.call_args_list]
        assert events == ["config_refreshed", "config_refresh_recovered"]
        assert svc._config_refresh_error is None


# ===================================================================
# Lazy DB Session
# ===================================================================


@pytest.mark.unit
class TestLazySessionInit:
    """Verify that importing session.py does NOT create an engine eagerly."""

    def test_import_does_not_create_engine(self) -> None:
        """Importing session module should not trigger engine creation.

        Loads ``session.py`` into an isolated module object instead of calling
        ``importlib.reload(session)``: reloading in place replaces
        ``session._get_engine`` while other modules (e.g. ``maintenance``) keep
        holding the old ``@lru_cache`` function, so ``dispose_default_engine()``
        misses engines they later create.
        """
        import importlib.util

        from silvasonic.core.database import session

        assert session.__file__ is not None
        spec = importlib.util.spec_from_file_location(
            "_silvasonic_test_session_lazy_import", session.__file__
        )
        assert spec is not None
        assert spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)

        assert fresh._get_engine.cache_info().currsize == 0
        assert fresh._get_session_factory.cache_info().currsize == 0

    def test_import_check_keeps_session_and_maintenance_sharing_get_engine(self) -> None:
        """Regression: lazy-import check must not split session._get_engine from maintenance."""
        from silvasonic.core.database import maintenance, session

        before = session._get_engine
        self.test_import_does_not_create_engine()
        assert session._get_engine is before
        assert maintenance._get_engine is session._get_engine

    def test_lazy_factories_are_cached(self) -> None:
        """After first call, subsequent calls return the same cached instance."""
        from unittest.mock import patch as _patch

        from silvasonic.core.database import session

        session._get_engine.cache_clear()
        session._get_session_factory.cache_clear()

        with _patch("silvasonic.core.database.session.create_station_engine") as mock_engine:
            mock_engine.return_value = "fake_engine"
            engine1 = session._get_engine()
            engine2 = session._get_engine()

        assert engine1 is engine2
        mock_engine.assert_called_once()

        session._get_engine.cache_clear()
        session._get_session_factory.cache_clear()


@pytest.mark.unit
class TestHoldUnhealthy:
    """A service that cannot work stays up, unhealthy, until it is stopped."""

    async def test_reports_the_component_and_waits_for_shutdown(self) -> None:
        """Unhealthy with its reason, and back only once the shutdown event is set."""
        svc = _make_test_service()()
        asyncio.get_running_loop().call_later(0.05, svc._shutdown_event.set)

        await svc.hold_unhealthy("service", "model file missing")

        assert svc._shutdown_event.is_set(), "returned before it was stopped"
        component = svc.health.get_status()["components"]["service"]
        assert component["healthy"] is False
        assert component["details"] == "model file missing"

    async def test_does_not_spin_under_a_patched_sleep(self) -> None:
        """It waits on the event itself: a test's patched ``asyncio.sleep`` changes nothing."""
        svc = _make_test_service()()
        asyncio.get_running_loop().call_later(0.05, svc._shutdown_event.set)

        with (
            patch("asyncio.sleep", new=AsyncMock()) as sleep,
            patch.object(svc.health, "touch", wraps=svc.health.touch) as touch,
        ):
            await svc.hold_unhealthy("service", "model file missing")

        sleep.assert_not_awaited()
        assert touch.call_count == 1

    async def test_touches_the_watchdog_while_it_holds(self) -> None:
        """The liveness probe stays live, so the health endpoint names the component."""
        svc = _make_test_service()()
        asyncio.get_running_loop().call_later(0.05, svc._shutdown_event.set)

        with (
            patch("silvasonic.core.service.HOLD_TOUCH_INTERVAL_S", 0.01),
            patch.object(svc.health, "touch", wraps=svc.health.touch) as touch,
        ):
            await svc.hold_unhealthy("service", "model file missing")

        assert touch.call_count >= 2
        assert svc.health.is_live()

    async def test_a_held_service_stays_live_past_the_liveness_limit(self) -> None:
        """Its heartbeat says error and ``live``: the Controller keeps a held worker.

        ``silvasonic.controller.reconciler`` keeps an analysis worker in error
        only while ``live`` is true; a hold that let the watchdog lapse would
        have it replaced every two minutes.
        """
        svc = _make_test_service()()
        svc.health._liveness_timeout = 0.03
        asyncio.get_running_loop().call_later(0.15, svc._shutdown_event.set)

        with patch("silvasonic.core.service.HOLD_TOUCH_INTERVAL_S", 0.01):
            await svc.hold_unhealthy("service", "model file missing")

        status = svc.health.get_status()
        assert (status["status"], status["live"]) == ("error", True)


@pytest.mark.unit
class TestSilvaServiceNativeMode:
    """Subclasses omitting ``redis_url`` still disable Redis via ``SILVASONIC_REDIS_URL=''``."""

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_subclass_omitting_redis_url_respects_empty_env(
        self,
        mock_get_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        mock_hs: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from silvasonic.core.service import SilvaService

        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")

        class _NativeController(SilvaService):
            service_name = "controller"
            service_port = 9100

            def __init__(self) -> None:
                super().__init__(instance_id="controller")

            async def run(self) -> None:
                self._shutdown_event.set()

        svc = _NativeController()
        assert svc._ctx.redis_url is None

        await svc._setup()
        try:
            mock_get_redis.assert_not_awaited()
            mock_hs.assert_not_called()
            assert svc._ctx._redis_retry_task is None
            assert svc._ctx.heartbeat is not None
            assert svc._ctx.heartbeat.redis is None
        finally:
            await svc._teardown()

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_first_status_file_includes_get_extra_meta(
        self,
        mock_rc: MagicMock,
        mock_log: MagicMock,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The initial status.json of a SilvaService subclass already carries get_extra_meta."""
        import json

        from silvasonic.core.service import SilvaService

        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))

        class _MetaRecorder(SilvaService):
            service_name = "recorder"
            service_port = 9500

            def get_extra_meta(self) -> dict[str, Any]:
                return {"recording": {"active": False, "restarts": 0}}

            async def run(self) -> None:
                self._shutdown_event.set()

        svc = _MetaRecorder(instance_id="rec-01", heartbeat_interval=10.0)
        await svc._setup()
        try:
            status_file = tmp_path / "rec-01" / "status.json"
            assert status_file.is_file()
            raw = json.loads(status_file.read_text(encoding="utf-8"))
            assert "recording" in raw["meta"]
            assert "resources" in raw["meta"]
            assert raw["meta"]["recording"] == {"active": False, "restarts": 0}
        finally:
            await svc._teardown()
