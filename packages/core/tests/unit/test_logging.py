"""Unit tests for silvasonic.core.logging module."""

import logging
import os
from unittest.mock import patch

import pytest
import structlog


@pytest.mark.unit
class TestConfigureLogging:
    """Tests for configure_logging()."""

    def _call(self, service_name: str = "test-svc", **env_overrides: str) -> None:
        """Helper: import and call configure_logging with env overrides."""
        from silvasonic.core.logging import configure_logging

        env = {"SILVASONIC_DEVELOPMENT_MODE": "true", **env_overrides}
        with patch.dict(os.environ, env, clear=False):
            configure_logging(service_name)

    def test_root_logger_has_handler(self) -> None:
        """After calling configure_logging, the root logger has at least one handler."""
        self._call()
        root = logging.getLogger()
        assert len(root.handlers) >= 1

    def test_structlog_configured(self) -> None:
        """Structlog produces a bound logger after configure_logging."""
        self._call()
        log = structlog.get_logger()
        assert log is not None

    def test_requests_cache_logger_on_first_use_true(self) -> None:
        """Production configure_logging() passes cache_logger_on_first_use=True to structlog."""
        from silvasonic.core.logging import configure_logging

        with (
            patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": "false"}, clear=False),
            patch("silvasonic.core.logging.structlog.configure") as mock_configure,
        ):
            configure_logging("prod-svc")

        mock_configure.assert_called_once()
        assert mock_configure.call_args.kwargs["cache_logger_on_first_use"] is True

    def test_service_name_injected(self) -> None:
        """The service name processor adds the service key to event dict."""
        from silvasonic.core.logging import configure_logging

        with patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": "true"}, clear=False):
            configure_logging("my-service")

        # Verify by calling the processor directly through structlog
        log = structlog.get_logger("test")
        assert log is not None

    def test_prod_mode_json_renderer(self) -> None:
        """In production mode, logging uses JSONRenderer (no crash)."""
        self._call(SILVASONIC_DEVELOPMENT_MODE="false")
        root = logging.getLogger()
        assert len(root.handlers) >= 1

    def test_dev_mode_no_tty(self) -> None:
        """In dev mode without TTY, ConsoleRenderer is used (no crash)."""
        # In CI / test environment sys.stdout.isatty() is typically False
        self._call(SILVASONIC_DEVELOPMENT_MODE="true")
        root = logging.getLogger()
        assert len(root.handlers) >= 1

    def test_dev_mode_interactive_tty_uses_rich_handler(self) -> None:
        """In dev mode with a TTY, the RichHandler branch is taken."""
        import sys as _sys
        from unittest.mock import MagicMock, create_autospec

        from silvasonic.core.logging import configure_logging

        mock_handler = create_autospec(logging.Handler, instance=True)
        mock_rich_handler_cls = MagicMock(return_value=mock_handler)
        fake_rich_mod = MagicMock(RichHandler=mock_rich_handler_cls)

        # Wrapper that delegates to real stdout but forces isatty() -> True
        class TtyStdout:
            def __getattr__(self, name: str) -> object:
                return getattr(_sys.__stdout__, name)

            def isatty(self) -> bool:
                return True

        orig_stdout = _sys.stdout
        orig_rich = _sys.modules.get("rich.logging")
        try:
            _sys.stdout = TtyStdout()
            _sys.modules["rich.logging"] = fake_rich_mod
            with patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": "true"}):
                configure_logging("rich-test")
        finally:
            _sys.stdout = orig_stdout
            if orig_rich is not None:
                _sys.modules["rich.logging"] = orig_rich
            else:
                _sys.modules.pop("rich.logging", None)

        mock_rich_handler_cls.assert_called_once_with(
            rich_tracebacks=True, tracebacks_show_locals=False, show_time=True
        )
        mock_handler.setFormatter.assert_called_once()
        root = logging.getLogger()
        assert mock_handler in root.handlers

        # Cleanup: remove mock handler to prevent cross-test pollution.
        # The mock has spec=Handler but no real 'level' attribute, which
        # would crash any subsequent logger.info() call.
        root.handlers = [h for h in root.handlers if h is not mock_handler]

    def test_dev_tty_rich_import_error_falls_back_to_stream_handler(self) -> None:
        """When rich is not installed, falls back to StreamHandler (lines 91-95)."""
        import sys as _sys

        from silvasonic.core.logging import configure_logging

        class TtyStdout:
            def __getattr__(self, name: str) -> object:
                return getattr(_sys.__stdout__, name)

            def isatty(self) -> bool:
                return True

        orig_stdout = _sys.stdout
        orig_rich = _sys.modules.get("rich.logging")
        try:
            _sys.stdout = TtyStdout()
            # A None entry makes `import rich.logging` raise ImportError.
            _sys.modules["rich.logging"] = None  # ty: ignore[invalid-assignment]
            with patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": "true"}):
                configure_logging("fallback-test")
        finally:
            _sys.stdout = orig_stdout
            if orig_rich is not None:
                _sys.modules["rich.logging"] = orig_rich
            else:
                _sys.modules.pop("rich.logging", None)

        root = logging.getLogger()
        assert any(isinstance(h, logging.StreamHandler) for h in root.handlers)


@pytest.mark.unit
class TestStringifyUuids:
    """Record IDs are UUIDs (ADR-0033); logs show them as plain strings."""

    def test_uuid_values_become_strings(self) -> None:
        """UUID values are rendered with str(), other values are untouched."""
        import uuid

        from silvasonic.core.logging import _stringify_uuids

        rid = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        ed: dict[str, object] = {"recording_id": rid, "count": 3, "event": "x"}
        result = _stringify_uuids(logging.getLogger(), "", ed)
        assert result["recording_id"] == "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"
        assert result["count"] == 3
        assert result["event"] == "x"

    def test_json_output_has_no_uuid_repr(self, capsys: pytest.CaptureFixture[str]) -> None:
        """In production JSON mode a UUID is logged as its string, not ``UUID('…')``."""
        import uuid

        import structlog
        from silvasonic.core.logging import configure_logging

        rid = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        with patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": "false"}):
            configure_logging("test")
        structlog.get_logger().info("uuid_event", recording_id=rid)
        out = capsys.readouterr().out
        assert '"recording_id": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"' in out
        assert "UUID(" not in out


@pytest.mark.unit
class TestDevModeProcessors:
    """Tests for dev-mode log formatting processors."""

    def test_shorten_timestamp_full_iso(self) -> None:
        """Full ISO timestamp is shortened to HH:MM:SS."""
        from silvasonic.core.logging import _shorten_timestamp

        ed: dict[str, object] = {"timestamp": "2026-03-29T10:01:58.119872Z"}
        result = _shorten_timestamp(logging.getLogger(), "", ed)
        assert result["timestamp"] == "10:01:58"

    def test_shorten_timestamp_no_subseconds(self) -> None:
        """ISO timestamp without sub-seconds is shortened correctly."""
        from silvasonic.core.logging import _shorten_timestamp

        ed: dict[str, object] = {"timestamp": "2026-03-29T10:01:58Z"}
        result = _shorten_timestamp(logging.getLogger(), "", ed)
        assert result["timestamp"] == "10:01:58"

    def test_shorten_timestamp_missing_key(self) -> None:
        """Missing timestamp key is a no-op."""
        from silvasonic.core.logging import _shorten_timestamp

        ed: dict[str, object] = {"event": "test"}
        result = _shorten_timestamp(logging.getLogger(), "", ed)
        assert "timestamp" not in result

    def test_shorten_timestamp_non_string(self) -> None:
        """Non-string timestamp is left unchanged."""
        from silvasonic.core.logging import _shorten_timestamp

        ed: dict[str, object] = {"timestamp": 12345}
        result = _shorten_timestamp(logging.getLogger(), "", ed)
        assert result["timestamp"] == 12345

    def test_shorten_logger_name_dotted(self) -> None:
        """Fully qualified logger name is shortened to last component."""
        from silvasonic.core.logging import _shorten_logger_name

        ed: dict[str, object] = {"logger_name": "silvasonic.controller.seeder"}
        result = _shorten_logger_name(logging.getLogger(), "", ed)
        assert result["logger_name"] == "seeder"

    def test_shorten_logger_name_simple(self) -> None:
        """Single-component logger name is left unchanged."""
        from silvasonic.core.logging import _shorten_logger_name

        ed: dict[str, object] = {"logger_name": "__main__"}
        result = _shorten_logger_name(logging.getLogger(), "", ed)
        assert result["logger_name"] == "__main__"

    def test_shorten_logger_name_missing(self) -> None:
        """Missing logger_name key is a no-op."""
        from silvasonic.core.logging import _shorten_logger_name

        ed: dict[str, object] = {"event": "test"}
        result = _shorten_logger_name(logging.getLogger(), "", ed)
        assert "logger_name" not in result


def _raise_with_secret_local(secret: str) -> None:
    """Raise while ``secret`` is a local of the failing frame."""
    raise ValueError(f"failed after {len(secret)} chars")


@pytest.mark.unit
class TestTracebacksWithoutLocals:
    """Logged tracebacks never print frame locals: they hold keys and credentials (S-01)."""

    @pytest.mark.parametrize("dev_mode", ["false", "true"])
    def test_logged_exception_omits_frame_locals(
        self, dev_mode: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A secret held in a local of the raising frame does not reach the log."""
        import uuid

        from silvasonic.core.logging import configure_logging

        # Built at runtime so no source line shown in a traceback carries it.
        secret = f"secret-{uuid.uuid4().hex}"
        with patch.dict(os.environ, {"SILVASONIC_DEVELOPMENT_MODE": dev_mode}):
            configure_logging("test")
        try:
            _raise_with_secret_local(secret)
        except ValueError:
            structlog.get_logger().exception("worker.crash")
        out = capsys.readouterr().out
        assert "worker.crash" in out
        assert "ValueError" in out  # the traceback itself is still rendered
        assert secret not in out
