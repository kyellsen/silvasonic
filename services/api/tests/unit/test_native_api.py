"""Unit tests for Station API native readiness (ADR-0042 §2.4, §2.10, S7-2, S7-3, R3).

Verifies:
- ``SILVASONIC_API_HOST`` default (``0.0.0.0`` under E-5) and ``127.0.0.1`` override.
- ``uvicorn.Config`` wired with ``host=settings.API_HOST``, ``log_config=None``, and
  ``access_log=False``.
- Pure-JSON stdlib ``uvicorn``/``uvicorn.error`` logging when ``SILVASONIC_DEVELOPMENT_MODE=false``.
- ``SILVASONIC_DATA_ROOT`` resolution for storage, recordings, and analyzer workspaces.
- ``SILVASONIC_API_CONTRACT_PATH`` and ``SILVASONIC_NETWORK_HELPER_SOCKET`` outside a checkout.
- ``SILVASONIC_LOG_SOURCE`` and ``SILVASONIC_REDIS_URL=""`` wiring for ``FileStatusSource``
  and ``JournaldLogHub``.
- ``StationServer`` ``sd_notify`` callback ordering around startup and shutdown.
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import uvicorn
import yaml
from pydantic import ValidationError
from silvasonic.api import __main__ as entry
from silvasonic.api.app import create_app
from silvasonic.api.contract import load_reserved
from silvasonic.api.deps import API_PREFIX
from silvasonic.api.heartbeats import FileStatusSource, RedisStatusSource
from silvasonic.api.logs import LogHub
from silvasonic.api.logs_journald import JournaldLogHub
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH
from silvasonic.core.schemas.network import DEFAULT_SOCKET

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.unit
class TestNativeApiSettings:
    """Native settings: loopback bind, DATA_ROOT paths, log source, and contract/socket paths."""

    def test_api_host_default_and_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SILVASONIC_API_HOST", raising=False)
        assert ApiSettings().API_HOST == "0.0.0.0"

        monkeypatch.setenv("SILVASONIC_API_HOST", "127.0.0.1")
        assert ApiSettings().API_HOST == "127.0.0.1"

        monkeypatch.setenv("SILVASONIC_API_HOST", "   ")
        assert ApiSettings().API_HOST == "0.0.0.0"

    def test_data_root_path_resolution_and_explicit_overrides(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "SILVASONIC_DATA_ROOT",
            "SILVASONIC_RECORDINGS_DIR",
            "SILVASONIC_API_STORAGE_PATH",
            "SILVASONIC_API_RECORDINGS_PATH",
            "SILVASONIC_API_ANALYZER_WORKSPACES_PATH",
        ):
            monkeypatch.delenv(var, raising=False)

        # Without SILVASONIC_DATA_ROOT, legacy /data/... defaults hold (E-5).
        legacy = ApiSettings()
        assert Path("/data/recorder") == legacy.API_STORAGE_PATH
        assert Path("/data/recorder") == legacy.API_RECORDINGS_PATH
        assert Path("/data") == legacy.API_ANALYZER_WORKSPACES_PATH

        # With SILVASONIC_DATA_ROOT, all three derive via silvasonic.core.paths.
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
        native = ApiSettings()
        assert Path("/var/lib/silvasonic/recorder") == native.API_STORAGE_PATH
        assert Path("/var/lib/silvasonic/recorder") == native.API_RECORDINGS_PATH
        assert Path("/var/lib/silvasonic") == native.API_ANALYZER_WORKSPACES_PATH

        # Empty explicit overrides fall back to SILVASONIC_DATA_ROOT, never Path(".").
        monkeypatch.setenv("SILVASONIC_API_STORAGE_PATH", "   ")
        monkeypatch.setenv("SILVASONIC_API_RECORDINGS_PATH", "")
        monkeypatch.setenv("SILVASONIC_API_ANALYZER_WORKSPACES_PATH", " ")
        empty_override = ApiSettings()
        assert Path("/var/lib/silvasonic/recorder") == empty_override.API_STORAGE_PATH
        assert Path("/var/lib/silvasonic/recorder") == empty_override.API_RECORDINGS_PATH
        assert Path("/var/lib/silvasonic") == empty_override.API_ANALYZER_WORKSPACES_PATH

        # Non-empty explicit overrides win over SILVASONIC_DATA_ROOT.
        monkeypatch.setenv("SILVASONIC_API_STORAGE_PATH", "/mnt/ssd/storage")
        monkeypatch.setenv("SILVASONIC_API_RECORDINGS_PATH", "/mnt/ssd/rec")
        monkeypatch.setenv("SILVASONIC_API_ANALYZER_WORKSPACES_PATH", "/mnt/ssd/analyzers")
        explicit = ApiSettings()
        assert Path("/mnt/ssd/storage") == explicit.API_STORAGE_PATH
        assert Path("/mnt/ssd/rec") == explicit.API_RECORDINGS_PATH
        assert Path("/mnt/ssd/analyzers") == explicit.API_ANALYZER_WORKSPACES_PATH

    def test_compose_pins_analyzer_workspaces_path_over_host_data_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """compose.yml pins all three container data paths against a host DATA_ROOT (L6)."""
        compose = yaml.safe_load((REPO_ROOT / "compose.yml").read_text(encoding="utf-8"))
        api_env: dict[str, str] = compose["services"]["api"]["environment"]

        assert api_env["SILVASONIC_API_RECORDINGS_PATH"] == "/data/recorder"
        assert api_env["SILVASONIC_API_STORAGE_PATH"] == "/data/recorder"
        assert api_env["SILVASONIC_API_ANALYZER_WORKSPACES_PATH"] == "/data"

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
        for key, value in api_env.items():
            monkeypatch.setenv(key, str(value))

        settings = ApiSettings()
        assert Path("/data/recorder") == settings.API_RECORDINGS_PATH
        assert Path("/data/recorder") == settings.API_STORAGE_PATH
        assert Path("/data") == settings.API_ANALYZER_WORKSPACES_PATH

    def test_log_source_and_journalctl_bin_validation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in ("SILVASONIC_LOG_SOURCE", "SILVASONIC_REDIS_URL", "SILVASONIC_JOURNALCTL_BIN"):
            monkeypatch.delenv(var, raising=False)

        # Unset LOG_SOURCE + default Redis URL -> legacy Redis (E-5).
        default = ApiSettings()
        assert default.LOG_SOURCE is None
        assert default.resolved_log_source == "redis"
        assert default.JOURNALCTL_BIN == "journalctl"

        # Empty REDIS_URL -> journald automatically.
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        no_redis = ApiSettings()
        assert no_redis.resolved_log_source == "journald"

        # Contradictory explicit LOG_SOURCE=redis with empty REDIS_URL is refused.
        monkeypatch.setenv("SILVASONIC_LOG_SOURCE", "redis")
        with pytest.raises(ValidationError, match="SILVASONIC_LOG_SOURCE"):
            ApiSettings()

        # Explicit LOG_SOURCE=journald works with or without REDIS_URL.
        monkeypatch.setenv("SILVASONIC_LOG_SOURCE", "journald")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "redis://redis:6379/0")
        assert ApiSettings().resolved_log_source == "journald"

        # Invalid LOG_SOURCE rejected.
        monkeypatch.setenv("SILVASONIC_LOG_SOURCE", "syslog")
        with pytest.raises(ValidationError):
            ApiSettings()

        # Relative JOURNALCTL_BIN rejected; absolute accepted.
        monkeypatch.setenv("SILVASONIC_LOG_SOURCE", "journald")
        monkeypatch.setenv("SILVASONIC_JOURNALCTL_BIN", "./fake-journalctl")
        with pytest.raises(ValidationError, match="SILVASONIC_JOURNALCTL_BIN"):
            ApiSettings()

        monkeypatch.setenv("SILVASONIC_JOURNALCTL_BIN", "/usr/bin/journalctl")
        assert ApiSettings().JOURNALCTL_BIN == "/usr/bin/journalctl"

    def test_contract_path_and_network_helper_socket_outside_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both SILVASONIC_API_CONTRACT_PATH and NETWORK_HELPER_SOCKET work outside git."""
        share_dir = tmp_path / "release" / "share"
        share_dir.mkdir(parents=True)
        contract_copy = share_dir / "openapi.yaml"
        shutil.copy2(REPO_ROOT / "docs" / "api" / "openapi.yaml", contract_copy)

        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_SOCKET", raising=False)
        monkeypatch.setenv("SILVASONIC_API_CONTRACT_PATH", str(contract_copy))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "  ")

        settings = ApiSettings()
        assert contract_copy == settings.API_CONTRACT_PATH
        assert settings.NETWORK_HELPER_SOCKET == DEFAULT_SOCKET
        assert settings.RUNTIME_PATH is None
        reserved = load_reserved(settings.API_CONTRACT_PATH, API_PREFIX)
        assert reserved.reserves("GET", "/api/v1/station/metrics")

        custom_sock = tmp_path / "run" / "nh.sock"
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_SOCKET", str(custom_sock))
        assert custom_sock == ApiSettings().NETWORK_HELPER_SOCKET


@pytest.mark.unit
class TestNativeAppWiring:
    """``create_app`` selects ``FileStatusSource`` and ``JournaldLogHub`` without Redis."""

    def test_empty_redis_url_uses_file_status_source_and_journald_log_hub(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SILVASONIC_RUNTIME_PATH", raising=False)
        monkeypatch.delenv("SILVASONIC_LOG_SOURCE", raising=False)

        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(ApiSettings(REDIS_URL=""), engine=engine)
        assert isinstance(app.state.status_source, FileStatusSource)
        assert app.state.status_source._path == CONTAINER_RUNTIME_PATH
        assert isinstance(app.state.log_hub, JournaldLogHub)

        app_rt = create_app(ApiSettings(REDIS_URL="", RUNTIME_PATH=tmp_path), engine=engine)
        assert isinstance(app_rt.state.status_source, FileStatusSource)
        assert app_rt.state.status_source._path == tmp_path
        assert isinstance(app_rt.state.log_hub, JournaldLogHub)

    def test_explicit_journald_log_source_wires_journald_hub(self, tmp_path: Path) -> None:
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(
            ApiSettings(LOG_SOURCE="journald", JOURNALCTL_BIN="/usr/bin/journalctl"),
            engine=engine,
        )
        assert isinstance(app.state.log_hub, JournaldLogHub)
        assert app.state.log_hub._journalctl_bin == "/usr/bin/journalctl"

    def test_default_settings_keep_legacy_redis_sources_for_e5(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SILVASONIC_LOG_SOURCE", raising=False)
        monkeypatch.delenv("SILVASONIC_REDIS_URL", raising=False)
        monkeypatch.delenv("SILVASONIC_RUNTIME_PATH", raising=False)

        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(ApiSettings(), engine=engine)
        assert isinstance(app.state.status_source, RedisStatusSource)
        assert type(app.state.log_hub) is LogHub


@pytest.mark.unit
class TestUvicornNativeConfigAndSdNotify:
    """Loopback bind, ``log_config=None``, pure-JSON Uvicorn logs, and ``sd_notify`` hooks."""

    def test_main_wires_api_host_log_config_none_access_log_false_and_notify_hooks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_API_HOST", "127.0.0.1")
        monkeypatch.setenv("SILVASONIC_API_PORT", "8125")
        app = MagicMock()
        with (
            patch.object(entry, "configure_uvicorn_logging") as configure_logs,
            patch.object(entry, "StationServer") as server,
            patch.object(entry, "create_app", return_value=app),
        ):
            entry.main()
        configure_logs.assert_called_once_with()
        config = server.call_args.args[0]
        assert config.host == "127.0.0.1"
        assert config.port == 8125
        assert config.log_config is None
        assert config.access_log is False
        assert config.proxy_headers is False
        assert app.state.defer_sd_notify_ready is True
        assert callable(server.call_args.kwargs["on_started"])
        assert callable(server.call_args.kwargs["on_stopping"])

    def test_configure_uvicorn_logging_emits_pure_json_in_production_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import structlog

        saved_structlog = structlog.get_config()
        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        saved_level = root_logger.level
        monkeypatch.setenv("SILVASONIC_DEVELOPMENT_MODE", "false")
        try:
            entry.configure_uvicorn_logging()

            logging.getLogger("uvicorn").info("uvicorn root message")
            logging.getLogger("uvicorn.error").info(
                "Started server process [%d]", 42, extra={"color_message": "Started 42"}
            )
            logging.getLogger("uvicorn.asgi").warning("asgi warning")
            logging.getLogger("uvicorn.access").info("127.0.0.1 - GET /healthy 200")
        finally:
            structlog.configure(**saved_structlog)
            root_logger.handlers[:] = saved_handlers
            root_logger.setLevel(saved_level)

        captured = capsys.readouterr()
        assert captured.err == ""
        lines = [line for line in captured.out.splitlines() if line.strip()]
        assert len(lines) == 3
        parsed = [json.loads(line) for line in lines]
        assert [rec["logger"] for rec in parsed] == [
            "uvicorn",
            "uvicorn.error",
            "uvicorn.asgi",
        ]
        assert all(rec["service"] == "api" for rec in parsed)
        assert parsed[1]["event"] == "Started server process [42]"

    async def test_station_server_calls_on_started_only_after_started_and_on_stopping_first(
        self,
    ) -> None:
        order: list[str] = []

        async def fake_startup(self_srv: uvicorn.Server, sockets: object = None) -> None:
            order.append("uvicorn_startup")
            self_srv.started = True

        async def fake_shutdown(_self: object, sockets: object = None) -> None:
            order.append("uvicorn_shutdown")

        server = entry.StationServer(
            uvicorn.Config(MagicMock(), log_config=None, access_log=False),
            before_shutdown=lambda: order.append("end_streams"),
            on_started=lambda: order.append("sd_ready"),
            on_stopping=lambda: order.append("sd_stopping"),
        )
        with (
            patch.object(uvicorn.Server, "startup", fake_startup),
            patch.object(uvicorn.Server, "shutdown", fake_shutdown),
        ):
            await server.startup()
            await server.shutdown()
        assert order == [
            "uvicorn_startup",
            "sd_ready",
            "sd_stopping",
            "end_streams",
            "uvicorn_shutdown",
        ]

        # If startup never sets self.started = True, on_started must NOT fire.
        not_started_calls: list[str] = []

        async def fake_failed_startup(self_srv: uvicorn.Server, sockets: object = None) -> None:
            self_srv.started = False

        failed_server = entry.StationServer(
            uvicorn.Config(MagicMock(), log_config=None, access_log=False),
            before_shutdown=lambda: None,
            on_started=lambda: not_started_calls.append("ready"),
        )
        with patch.object(uvicorn.Server, "startup", fake_failed_startup):
            await failed_server.startup()
        assert not_started_calls == []

    @pytest.mark.parametrize(
        ("env_updates", "expected_field", "secret_value"),
        [
            (
                {"SILVASONIC_API_TRUSTED_PROXIES": "secret-not-an-ip-1234"},
                "SILVASONIC_API_TRUSTED_PROXIES",
                "secret-not-an-ip-1234",
            ),
            (
                {"SILVASONIC_API_PORT": "secret-port-9999"},
                "SILVASONIC_API_PORT",
                "secret-port-9999",
            ),
            (
                {"SILVASONIC_JOURNALCTL_BIN": "./secret-rel-bin"},
                "SILVASONIC_JOURNALCTL_BIN",
                "secret-rel-bin",
            ),
            (
                {"SILVASONIC_LOG_SOURCE": "secret-log-backend"},
                "SILVASONIC_LOG_SOURCE",
                "secret-log-backend",
            ),
        ],
    )
    def test_settings_failure_in_prod_emits_single_json_line_without_values(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        env_updates: dict[str, str],
        expected_field: str,
        secret_value: str,
    ) -> None:
        """With DEVELOPMENT_MODE=false, invalid settings emit 1 JSON line with no values (L4)."""
        monkeypatch.setenv("SILVASONIC_DEVELOPMENT_MODE", "false")
        for key, value in env_updates.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(SystemExit) as exited:
            entry.main()
        assert exited.value.code == entry.STARTUP_FAILURE == 3

        captured = capsys.readouterr()
        assert captured.out == ""
        lines = [line for line in captured.err.splitlines() if line.strip()]
        assert len(lines) == 1, f"expected single JSON line on stderr, got: {captured.err!r}"
        record = json.loads(lines[0])
        assert record["event"] == "api.invalid_configuration"
        assert record["level"] == "error"
        assert record["service"] == "api"
        assert record["logger"] == "silvasonic.api"
        assert "timestamp" in record
        errors = record["errors"]
        assert isinstance(errors, list) and errors
        assert any(err["field"] == expected_field and err["message"] for err in errors)
        assert secret_value not in captured.err
        assert "Traceback" not in captured.err
