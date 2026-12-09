"""Unit tests for the silvasonic-api package: settings, app factory, entry point."""

import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine


@pytest.mark.unit
class TestPackage:
    """Basic package-level tests."""

    def test_package_importable(self) -> None:
        """Package is importable."""
        import silvasonic.api

        assert silvasonic.api is not None


@pytest.mark.unit
class TestSettings:
    """Infrastructure settings come from SILVASONIC_* variables."""

    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without variables the API listens on 8000 and measures /data/recorder."""
        for name in ("SILVASONIC_API_PORT", "SILVASONIC_API_STORAGE_PATH"):
            monkeypatch.delenv(name, raising=False)
        settings = ApiSettings()
        assert settings.API_PORT == 8000
        assert str(settings.API_STORAGE_PATH) == "/data/recorder"

    def test_environment_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The compose pin and the mount path arrive through the environment."""
        monkeypatch.setenv("SILVASONIC_API_PORT", "8123")
        monkeypatch.setenv("SILVASONIC_API_STORAGE_PATH", "/mnt/recordings")
        settings = ApiSettings()
        assert settings.API_PORT == 8123
        assert str(settings.API_STORAGE_PATH) == "/mnt/recordings"


@pytest.mark.unit
class TestApp:
    """The application factory and its lifespan."""

    def test_no_generated_openapi_document(self, tmp_path: Path) -> None:
        """The contract is the hand-written document; FastAPI publishes none of its own."""
        app = create_app(engine=create_station_engine(tmp_path / "x.db", read_only=True))
        assert app.openapi_url is None
        assert app.docs_url is None

    async def test_healthy_answers_without_database(self, tmp_path: Path) -> None:
        """The container probe does not touch the database."""
        app = create_app(engine=create_station_engine(tmp_path / "missing" / "x.db"))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/healthy")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "service": "api"}

    async def test_healthy_reports_database_schema_mismatch(self, tmp_path: Path) -> None:
        """A refused schema version makes /healthy return 503 with database_schema."""
        from silvasonic.core.database.session import SCHEMA_HEALTH_COMPONENT
        from silvasonic.core.health import report_condition

        app = create_app(engine=create_station_engine(tmp_path / "missing" / "x.db"))
        transport = httpx.ASGITransport(app=app)
        try:
            report_condition(SCHEMA_HEALTH_COMPONENT, "schema version 99, expected 3")
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                degraded = await client.get("/healthy")
                assert degraded.status_code == 503
                body = degraded.json()
                assert body["status"] == "error"
                assert body["service"] == "api"
                assert body["code"] == "database_schema_mismatch"
                assert body["components"]["database_schema"] == {
                    "healthy": False,
                    "details": "schema version 99, expected 3",
                    "required": True,
                }
                report_condition(SCHEMA_HEALTH_COMPONENT, None)
                recovered = await client.get("/healthy")
                assert recovered.status_code == 200
                assert recovered.json() == {"status": "ok", "service": "api"}
        finally:
            report_condition(SCHEMA_HEALTH_COMPONENT, None)

    async def test_lifespan_runs_service_context_and_closes_its_engine(self) -> None:
        """Startup enters ServiceContext; shutdown disposes the engine the app created."""
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=context)
        context.__aexit__ = AsyncMock(return_value=None)
        engine = MagicMock()
        engine.dispose = AsyncMock()
        settings = ApiSettings(API_PORT=8999, REDIS_URL="redis://nowhere:1/0")
        with (
            patch("silvasonic.api.app.ServiceContext", return_value=context) as factory,
            patch("silvasonic.api.app.create_station_engine", return_value=engine),
        ):
            app = create_app(settings)
            async with app.router.lifespan_context(app):
                assert app.state.ctx is context
        factory.assert_called_once()
        assert factory.call_args.kwargs["service_name"] == "api"
        assert factory.call_args.kwargs["service_port"] == 8999
        assert factory.call_args.kwargs["skip_health_server"] is True
        context.health.update_status.assert_called_once_with("main", True, "serving")
        engine.dispose.assert_awaited_once()

    async def test_lifespan_leaves_a_passed_engine_open(self) -> None:
        """An engine handed in (tests) belongs to the caller."""
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=context)
        context.__aexit__ = AsyncMock(return_value=None)
        engine = MagicMock()
        engine.dispose = AsyncMock()
        with patch("silvasonic.api.app.ServiceContext", return_value=context):
            app = create_app(engine=engine)
            async with app.router.lifespan_context(app):
                pass
        engine.dispose.assert_not_awaited()


@pytest.mark.unit
class TestMain:
    """The entry point serves the app with Uvicorn."""

    def test_main_runs_uvicorn_on_the_configured_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``main()`` builds the app and serves it on SILVASONIC_API_PORT."""
        from silvasonic.api import __main__ as entry

        monkeypatch.setenv("SILVASONIC_API_PORT", "8124")
        app = MagicMock()
        with (
            patch.object(entry, "StationServer") as server,
            patch.object(entry, "create_app", return_value=app) as factory,
        ):
            entry.main()
        factory.assert_called_once()
        server.assert_called_once()
        config = server.call_args.args[0]
        assert config.app is app
        assert config.port == 8124
        assert config.host == "0.0.0.0"
        # Bounded below Podman's stop timeout, so the lifespan's shutdown
        # runs before SIGKILL.
        assert config.timeout_graceful_shutdown == entry.GRACEFUL_SHUTDOWN_S
        assert entry.GRACEFUL_SHUTDOWN_S < entry.PODMAN_STOP_TIMEOUT_S == 10
        assert server.call_args.kwargs["before_shutdown"] == app.state.log_hub.end_streams
        server.return_value.run.assert_called_once()

    def test_a_failed_startup_exits_with_uvicorns_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A lifespan or bind that failed exits 3, as ``uvicorn.run`` does, never 0."""
        from silvasonic.api import __main__ as entry

        monkeypatch.setenv("SILVASONIC_API_PORT", "8124")
        with (
            patch.object(entry, "StationServer") as server,
            patch.object(entry, "create_app", return_value=MagicMock()),
        ):
            server.return_value.started = False
            with pytest.raises(SystemExit) as exited:
                entry.main()
        assert exited.value.code == entry.STARTUP_FAILURE == 3

    def test_main_guard(self) -> None:
        """``python -m silvasonic.api`` calls ``main()``."""
        import uvicorn

        def started(server: uvicorn.Server) -> None:
            server.started = True

        with (
            patch("uvicorn.Server.run", autospec=True, side_effect=started) as run,
            patch("silvasonic.api.app.create_station_engine"),
        ):
            runpy.run_module("silvasonic.api", run_name="__main__")
        run.assert_called_once()

    async def test_shutdown_ends_the_log_streams_before_uvicorn_drains(self) -> None:
        """SIGTERM ends the streams first; Uvicorn would wait for them forever."""
        import uvicorn
        from silvasonic.api.__main__ import StationServer

        order: list[str] = []
        server = StationServer(
            uvicorn.Config(MagicMock()), before_shutdown=lambda: order.append("streams")
        )

        async def drain(_self: object, sockets: object = None) -> None:
            order.append("uvicorn")

        with patch.object(uvicorn.Server, "shutdown", drain):
            await server.shutdown()
        assert order == ["streams", "uvicorn"]
