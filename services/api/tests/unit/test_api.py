"""Unit tests for the silvasonic-api package: settings, app factory, clock check, entry point."""

import ast
import ctypes
import ipaddress
import runpy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError
from silvasonic.api import app as api_app
from silvasonic.api.app import clock_is_synchronized, create_app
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

    def test_auth_and_lifespan_setting_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Auth middleware, fleet token and retention settings have safe defaults."""
        for name in (
            "SILVASONIC_API_TRUSTED_PROXIES",
            "SILVASONIC_API_FLEET_TOKEN_PATH",
            "SILVASONIC_API_AUTH_BODY_MAX_BYTES",
            "SILVASONIC_API_RETENTION_INTERVAL_S",
        ):
            monkeypatch.delenv(name, raising=False)
        settings = ApiSettings()
        assert settings.API_TRUSTED_PROXIES == ""
        assert settings.trusted_proxy_networks == ()
        assert settings.API_FLEET_TOKEN_PATH is None
        assert settings.API_AUTH_BODY_MAX_BYTES == 65_536
        assert settings.API_RETENTION_INTERVAL_S == 3600.0

    def test_trusted_proxies_from_env_empty_one_and_two_networks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SILVASONIC_API_TRUSTED_PROXIES parses empty, one, and two entries (M-4)."""
        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "")
        assert ApiSettings().trusted_proxy_networks == ()

        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "10.0.0.0/8")
        assert ApiSettings().trusted_proxy_networks == (ipaddress.ip_network("10.0.0.0/8"),)

        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "127.0.0.1, fd7a:115c:a1e0::/48")
        assert ApiSettings().trusted_proxy_networks == (
            ipaddress.ip_network("127.0.0.1/32"),
            ipaddress.ip_network("fd7a:115c:a1e0::/48"),
        )

    @pytest.mark.parametrize(
        "bad_value", ["not-an-ip", "*", "127.0.0.1,", "10.0.0.1/8", "localhost"]
    )
    def test_invalid_trusted_proxies_names_setting(
        self, monkeypatch: pytest.MonkeyPatch, bad_value: str
    ) -> None:
        """An invalid SILVASONIC_API_TRUSTED_PROXIES refuses config naming the setting (M-4)."""
        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", bad_value)
        with pytest.raises(ValidationError, match="SILVASONIC_API_TRUSTED_PROXIES"):
            ApiSettings()

    def test_fleet_token_path_empty_env_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Empty SILVASONIC_API_FLEET_TOKEN_PATH env value resolves to None, not Path('.')."""
        monkeypatch.setenv("SILVASONIC_API_FLEET_TOKEN_PATH", "   ")
        assert ApiSettings().API_FLEET_TOKEN_PATH is None
        monkeypatch.setenv("SILVASONIC_API_FLEET_TOKEN_PATH", "/run/silvasonic/fleet-agent.token")
        assert Path("/run/silvasonic/fleet-agent.token") == ApiSettings().API_FLEET_TOKEN_PATH

    def test_body_limit_and_retention_interval_bounds(self) -> None:
        """Body limit stays within 1 KiB..1 MiB and retention interval must be strictly positive."""
        with pytest.raises(ValidationError):
            ApiSettings(API_AUTH_BODY_MAX_BYTES=512)
        with pytest.raises(ValidationError):
            ApiSettings(API_AUTH_BODY_MAX_BYTES=2_000_000)
        with pytest.raises(ValidationError):
            ApiSettings(API_RETENTION_INTERVAL_S=0.0)
        with pytest.raises(ValidationError):
            ApiSettings(API_RETENTION_INTERVAL_S=-5.0)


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

    async def test_lifespan_runs_service_context_and_closes_its_engine(self) -> None:
        """Startup enters ServiceContext; shutdown disposes read-only and auth engines."""
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=context)
        context.__aexit__ = AsyncMock(return_value=None)
        read_engine = MagicMock()
        read_engine.dispose = AsyncMock()
        auth_engine = MagicMock()
        auth_engine.dispose = AsyncMock()
        settings = ApiSettings(API_PORT=8999, REDIS_URL="redis://nowhere:1/0")
        with (
            patch("silvasonic.api.app.ServiceContext", return_value=context) as factory,
            patch(
                "silvasonic.api.app.create_station_engine",
                side_effect=[read_engine, auth_engine],
            ) as engine_factory,
        ):
            app = create_app(settings)
            async with app.router.lifespan_context(app):
                assert app.state.ctx is context
                assert app.state.auth_writers is not None
        factory.assert_called_once()
        assert factory.call_args.kwargs["service_name"] == "api"
        assert factory.call_args.kwargs["service_port"] == 8999
        assert factory.call_args.kwargs["skip_health_server"] is True
        from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent

        context.health.update_status.assert_called_once_with(
            HealthComponent.MAIN, True, "serving", state=ComponentHealthState.RUNNING
        )
        assert engine_factory.call_count == 2
        assert engine_factory.call_args_list[0].kwargs.get("read_only") is True
        assert engine_factory.call_args_list[1].kwargs.get("read_only", False) is False
        read_engine.dispose.assert_awaited_once()
        auth_engine.dispose.assert_awaited_once()

    async def test_lifespan_leaves_a_passed_engine_open(self) -> None:
        """An engine handed in (tests) belongs to the caller and is reused for auth_writers."""
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=context)
        context.__aexit__ = AsyncMock(return_value=None)
        engine = MagicMock()
        engine.dispose = AsyncMock()
        with patch("silvasonic.api.app.ServiceContext", return_value=context):
            app = create_app(engine=engine)
            async with app.router.lifespan_context(app):
                assert app.state.auth_writers is not None
        engine.dispose.assert_not_awaited()


@pytest.mark.unit
class TestClockSynchronized:
    """API's own read-only adjtimex(2) clock check (R3, Addendum #9)."""

    @pytest.mark.parametrize(
        ("return_code", "maxerror", "expected"),
        [
            (0, 0, True),
            (0, 15_999_999, True),
            (0, 16_000_000, False),
            (0, 20_000_000, False),
            (-1, 0, False),
        ],
    )
    def test_adjtimex_thresholds_and_eperm_fail_safe(
        self,
        monkeypatch: pytest.MonkeyPatch,
        return_code: int,
        maxerror: int,
        expected: bool,
    ) -> None:
        """Synchronised iff adjtimex >= 0 and maxerror < 16,000,000 us; < 0 (EPERM) is False."""

        def fake_adjtimex(ptr: Any) -> int:
            struct_obj = ctypes.cast(ptr, ctypes.POINTER(api_app._Timex)).contents
            assert struct_obj.modes == 0  # strictly read-only
            struct_obj.maxerror = maxerror
            return return_code

        monkeypatch.setattr(api_app, "_adjtimex", lambda: fake_adjtimex)
        assert clock_is_synchronized() is expected

    def test_adjtimex_unavailable_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing adjtimex symbol returns False fail-safe without wall-clock fallback."""
        monkeypatch.setattr(api_app, "_adjtimex", lambda: None)
        assert clock_is_synchronized() is False

    def test_api_package_never_imports_recorder(self) -> None:
        """Nothing under services/api/src imports silvasonic.recorder (Addendum #9)."""
        api_src = Path(__file__).resolve().parents[2] / "src" / "silvasonic" / "api"
        offenders: list[str] = []
        for py_file in sorted(api_src.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "silvasonic.recorder" or alias.name.startswith(
                            "silvasonic.recorder."
                        ):
                            offenders.append(f"{py_file.name}: import {alias.name}")
                elif (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and (
                        node.module == "silvasonic.recorder"
                        or node.module.startswith("silvasonic.recorder.")
                    )
                ):
                    offenders.append(f"{py_file.name}: from {node.module}")
        assert offenders == []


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
        assert config.proxy_headers is False
        # Bounded below Podman's stop timeout, so the lifespan's shutdown
        # runs before SIGKILL.
        assert config.timeout_graceful_shutdown == entry.GRACEFUL_SHUTDOWN_S
        assert entry.GRACEFUL_SHUTDOWN_S < entry.PODMAN_STOP_TIMEOUT_S == 10
        assert server.call_args.kwargs["before_shutdown"] == app.state.log_hub.end_streams
        server.return_value.run.assert_called_once()

    def test_invalid_trusted_proxies_refuses_start_without_traceback(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Invalid SILVASONIC_API_TRUSTED_PROXIES prints a clear error and exits 3 (M-4)."""
        from silvasonic.api import __main__ as entry

        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "definitely-not-an-ip")
        with pytest.raises(SystemExit) as exited:
            entry.main()
        assert exited.value.code == entry.STARTUP_FAILURE == 3
        stderr = capsys.readouterr().err
        assert "SILVASONIC_API_TRUSTED_PROXIES" in stderr
        assert "Traceback" not in stderr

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
