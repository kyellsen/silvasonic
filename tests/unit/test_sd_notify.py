"""Unit tests for silvasonic.core.sd_notify (ADR-0042 §2.4, §2.10)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def unix_dgram_server() -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM filesystem socket under a short clone-local path."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sdn-", dir=tmp_root) as raw_dir:
        sock_path = str(Path(raw_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(sock_path)
            server.settimeout(2.0)
            yield server, sock_path


@pytest.fixture
def abstract_dgram_server() -> Iterator[tuple[socket.socket, str]]:
    """Bind a real Linux abstract AF_UNIX SOCK_DGRAM socket."""
    name = f"silvasonic-sdn-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(f"\0{name}")
        server.settimeout(2.0)
        yield server, f"@{name}"


@pytest.mark.unit
class TestSdNotifyDatagrams:
    """Real AF_UNIX datagram reception on filesystem and Linux abstract sockets."""

    def test_filesystem_socket_receives_all_notifications(
        self,
        monkeypatch: pytest.MonkeyPatch,
        unix_dgram_server: tuple[socket.socket, str],
    ) -> None:
        from silvasonic.core import sd_notify

        server, sock_path = unix_dgram_server
        monkeypatch.setenv("NOTIFY_SOCKET", sock_path)

        assert sd_notify.ready() is True
        assert server.recv(1024) == b"READY=1"

        assert sd_notify.watchdog() is True
        assert server.recv(1024) == b"WATCHDOG=1"

        assert sd_notify.status("capturing audio") is True
        assert server.recv(1024) == b"STATUS=capturing audio"

        assert sd_notify.stopping() is True
        assert server.recv(1024) == b"STOPPING=1"

    def test_abstract_socket_maps_at_prefix_to_nul(
        self,
        monkeypatch: pytest.MonkeyPatch,
        abstract_dgram_server: tuple[socket.socket, str],
    ) -> None:
        from silvasonic.core import sd_notify

        server, notify_addr = abstract_dgram_server
        monkeypatch.setenv("NOTIFY_SOCKET", notify_addr)

        assert sd_notify.ready() is True
        assert server.recv(1024) == b"READY=1"

        assert sd_notify.watchdog() is True
        assert server.recv(1024) == b"WATCHDOG=1"

        assert sd_notify.status("idle") is True
        assert server.recv(1024) == b"STATUS=idle"

        assert sd_notify.stopping() is True
        assert server.recv(1024) == b"STOPPING=1"

    def test_status_sanitizes_newlines_to_prevent_key_injection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        abstract_dgram_server: tuple[socket.socket, str],
    ) -> None:
        from silvasonic.core import sd_notify

        server, notify_addr = abstract_dgram_server
        monkeypatch.setenv("NOTIFY_SOCKET", notify_addr)

        assert sd_notify.status("line1\nREADY=1\r\nSTOPPING=1") is True
        received = server.recv(1024)
        assert received.startswith(b"STATUS=")
        assert b"\n" not in received
        assert b"\r" not in received


@pytest.mark.unit
class TestSdNotifyNoOp:
    """Clean no-op returning False when NOTIFY_SOCKET is absent, invalid, or unreachable."""

    def test_unset_notify_socket_is_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)

        assert sd_notify.ready() is False
        assert sd_notify.watchdog() is False
        assert sd_notify.stopping() is False
        assert sd_notify.status("running") is False

    @pytest.mark.parametrize("value", ["", "   ", "relative/path.sock", "@", "/"])
    def test_invalid_or_empty_notify_socket_returns_false(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("NOTIFY_SOCKET", value)

        assert sd_notify.ready() is False
        assert sd_notify.watchdog() is False
        assert sd_notify.stopping() is False
        assert sd_notify.status("running") is False

    def test_missing_socket_path_returns_false_without_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.core import sd_notify

        missing = f"/nonexistent-silvasonic-{uuid.uuid4().hex}.sock"
        monkeypatch.setenv("NOTIFY_SOCKET", missing)

        assert sd_notify.ready() is False

    def test_notify_uses_bounded_blocking_send_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Send uses a short blocking timeout rather than non-blocking drop on full queue."""
        from silvasonic.core import sd_notify

        monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock

        with patch("silvasonic.core.sd_notify.socket.socket", return_value=mock_sock):
            assert sd_notify.ready() is True

        mock_sock.setblocking.assert_not_called()
        mock_sock.settimeout.assert_called_once_with(sd_notify.SEND_TIMEOUT_S)
        assert 0.0 < sd_notify.SEND_TIMEOUT_S <= 2.0
        mock_sock.sendto.assert_called_once_with(b"READY=1", "/run/systemd/notify")

    def test_notify_returns_false_on_send_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A timed-out send returns False cleanly without raising."""
        from silvasonic.core import sd_notify

        monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        mock_sock.sendto.side_effect = TimeoutError("timed out")

        with patch("silvasonic.core.sd_notify.socket.socket", return_value=mock_sock):
            assert sd_notify.ready() is False


@pytest.mark.unit
class TestWatchdogUsec:
    """WATCHDOG_USEC parsing and WATCHDOG_PID filtering per sd_watchdog_enabled(3)."""

    def test_unset_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.delenv("WATCHDOG_USEC", raising=False)
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        assert sd_notify.watchdog_usec() is None

    @pytest.mark.parametrize("raw", ["", "   ", "0", "-1000", "abc", "12.5"])
    def test_invalid_or_non_positive_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("WATCHDOG_USEC", raw)
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        assert sd_notify.watchdog_usec() is None

    def test_valid_without_watchdog_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("WATCHDOG_USEC", "60000000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        assert sd_notify.watchdog_usec() == 60_000_000

    def test_valid_with_matching_watchdog_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("WATCHDOG_USEC", "30000000")
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))

        assert sd_notify.watchdog_usec() == 30_000_000

    def test_mismatched_watchdog_pid_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("WATCHDOG_USEC", "30000000")
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid() + 1))

        assert sd_notify.watchdog_usec() is None

    def test_invalid_watchdog_pid_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import sd_notify

        monkeypatch.setenv("WATCHDOG_USEC", "30000000")
        monkeypatch.setenv("WATCHDOG_PID", "not-a-pid")

        assert sd_notify.watchdog_usec() is None


@pytest.mark.unit
class TestSdNotifyStdlibOnly:
    """sd_notify uses only Python stdlib with zero third-party dependencies."""

    def test_import_loads_no_third_party_libraries(self) -> None:
        code = (
            "import sys, silvasonic.core.sd_notify\n"
            "forbidden = ('pydantic', 'structlog', 'sqlalchemy', 'redis', 'psutil', 'httpx')\n"
            "print(sorted(name for name in forbidden if name in sys.modules))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "packages/core/src")}
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert proc.stdout.strip() == "[]"
