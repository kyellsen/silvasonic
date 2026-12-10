"""Container-free integration tests for native ServiceContext & SilvaService (ADR-0042).

Verifies real status file writes, real AF_UNIX sd_notify datagrams, zero TCP
listeners when HTTP health is disabled, and zero Redis connection attempts.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import psutil
import pytest
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.core.service import SilvaService
from silvasonic.core.service_context import ServiceContext


def _free_tcp_port() -> int:
    """Pick a currently unused localhost TCP port without keeping it bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _drain_datagrams(server: socket.socket) -> list[bytes]:
    """Read every currently queued datagram without blocking."""
    received: list[bytes] = []
    server.setblocking(False)
    try:
        while True:
            try:
                received.append(server.recv(1024))
            except BlockingIOError:
                break
    finally:
        server.setblocking(True)
    return received


async def _wait_for_datagram(server: socket.socket, timeout: float = 2.0) -> bytes:
    """Await the next datagram on *server* without blocking the event loop."""
    loop = asyncio.get_running_loop()
    server.setblocking(False)
    return await asyncio.wait_for(loop.sock_recv(server, 1024), timeout=timeout)


@pytest.fixture
def notify_socket() -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM server under a short clone-local path."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sdn-", dir=tmp_root) as raw_dir:
        sock_path = str(Path(raw_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(sock_path)
            yield server, sock_path


def _listening_tcp_ports_proc() -> set[int]:
    """Return all TCP ports currently in LISTEN (0A) state from ``/proc/net/tcp*``."""
    ports: set[int] = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not table.is_file():
            continue
        for line in table.read_text(encoding="utf-8").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 4 and fields[3] == "0A":
                ports.add(int(fields[1].rsplit(":", 1)[1], 16))
    return ports


def _process_listening_sockets() -> set[tuple[str, int]] | None:
    """Return this process's listening inet sockets, or ``None`` if restricted by procfs."""
    try:
        return {
            (conn.laddr.ip, conn.laddr.port)
            for conn in psutil.Process(os.getpid()).net_connections(kind="inet")
            if conn.status == psutil.CONN_LISTEN
        }
    except psutil.AccessDenied:
        return None


@pytest.mark.integration
class TestNativeServiceContext:
    """End-to-end native runtime guarantees with zero containers and zero Redis."""

    async def test_health_http_disabled_opens_zero_listening_sockets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        port = _free_tcp_port()
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)

        before_proc = _process_listening_sockets()

        async with ServiceContext(
            service_name="controller",
            service_port=port,
            instance_id="controller",
            redis_url="",
            heartbeat_interval=5.0,
        ) as ctx:
            during_proc = _process_listening_sockets()
            if before_proc is not None and during_proc is not None:
                assert during_proc - before_proc == set()
            assert port not in _listening_tcp_ports_proc()
            assert ctx._health_server is None
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.settimeout(0.5)
                with pytest.raises(OSError):
                    client.connect(("127.0.0.1", port))
            # Binding the exact port succeeds while the service runs, proving it is unbound.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_unbound:
                verify_unbound.bind(("0.0.0.0", port))

    async def test_health_http_enabled_by_default_binds_health_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Positive control for E-5: default behavior still listens on service_port."""
        port = _free_tcp_port()
        monkeypatch.delenv("SILVASONIC_HEALTH_HTTP_ENABLED", raising=False)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)

        async with ServiceContext(
            service_name="controller",
            service_port=port,
            instance_id="controller",
            redis_url="",
            heartbeat_interval=5.0,
        ) as ctx:
            assert ctx._health_server is not None
            assert port in _listening_tcp_ports_proc()

    async def test_status_file_with_version_and_zero_redis_attempts_explicit_empty_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.13.0+a1b2c3d4")
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)

        with (
            patch(
                "silvasonic.core.service_context.get_redis_connection",
                new_callable=AsyncMock,
            ) as mock_get_redis,
            patch("silvasonic.core.service_context.Redis") as mock_redis_cls,
        ):
            async with ServiceContext(
                service_name="processor",
                service_port=_free_tcp_port(),
                instance_id="processor",
                redis_url="",
                heartbeat_interval=5.0,
            ):
                status_file = tmp_path / "processor" / "status.json"
                assert status_file.is_file()
                raw = json.loads(status_file.read_text(encoding="utf-8"))
                assert raw["version"] == "0.13.0+a1b2c3d4"
                payload = HeartbeatPayload.model_validate(raw)
                assert payload.service == "processor"
                assert payload.instance_id == "processor"
                assert payload.version == "0.13.0+a1b2c3d4"

            mock_get_redis.assert_not_awaited()
            mock_redis_cls.from_url.assert_not_called()

    async def test_silvaservice_subclass_omitting_redis_url_writes_status_without_redis(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.13.0+deadbeef")
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)

        class _NativeWorker(SilvaService):
            service_name = "controller"
            service_port = _free_tcp_port()

            def __init__(self) -> None:
                super().__init__(instance_id="controller", heartbeat_interval=5.0)

            async def run(self) -> None:
                self._shutdown_event.set()

        with (
            patch(
                "silvasonic.core.service_context.get_redis_connection",
                new_callable=AsyncMock,
            ) as mock_get_redis,
            patch("silvasonic.core.service_context.Redis") as mock_redis_cls,
        ):
            svc = _NativeWorker()
            await svc._main()

            mock_get_redis.assert_not_awaited()
            mock_redis_cls.from_url.assert_not_called()

        status_file = tmp_path / "controller" / "status.json"
        assert status_file.is_file()
        raw = json.loads(status_file.read_text(encoding="utf-8"))
        assert raw["version"] == "0.13.0+deadbeef"
        assert HeartbeatPayload.model_validate(raw).service == "controller"

    async def test_sd_notify_ready_watchdog_liveness_gating_and_stopping(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        notify_socket: tuple[socket.socket, str],
    ) -> None:
        server, sock_path = notify_socket
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))
        monkeypatch.setenv("NOTIFY_SOCKET", sock_path)
        monkeypatch.setenv("WATCHDOG_USEC", "60000")  # half = 0.03 s
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))
        monkeypatch.delenv("SILVASONIC_RELEASE_VERSION", raising=False)

        instance = f"native-{uuid.uuid4().hex[:6]}"
        status_file = tmp_path / instance / "status.json"
        ctx = ServiceContext(
            service_name="controller",
            service_port=_free_tcp_port(),
            instance_id=instance,
            redis_url="",
            heartbeat_interval=10.0,
        )
        from silvasonic.core import sd_notify

        status_existed_at_ready: list[bool] = []
        real_ready = sd_notify.ready

        def spy_ready() -> bool:
            status_existed_at_ready.append(status_file.is_file())
            return real_ready()

        with patch("silvasonic.core.service_context.sd_notify.ready", side_effect=spy_ready):
            await ctx.setup()
        try:
            # First datagram is READY=1, and status.json was ALREADY on disk before READY=1 fired.
            assert status_existed_at_ready == [True]
            first = await _wait_for_datagram(server)
            assert first == b"READY=1"
            assert status_file.is_file()
            raw = json.loads(status_file.read_text(encoding="utf-8"))
            assert "version" not in raw

            # Watchdog ticks arrive while health.is_live() holds.
            tick = await _wait_for_datagram(server)
            assert tick == b"WATCHDOG=1"

            # Once health.is_live() becomes False, WATCHDOG=1 stops firing.
            ctx.health._liveness_timeout = 0.01
            ctx.health.touch()
            await asyncio.sleep(0.03)
            assert not ctx.health.is_live()
            _drain_datagrams(server)

            await asyncio.sleep(0.1)
            assert _drain_datagrams(server) == []
        finally:
            await ctx.teardown()

        # Graceful teardown emits STOPPING=1 and leaves no stray watchdog ticks.
        after = _drain_datagrams(server)
        assert b"STOPPING=1" in after
        assert b"WATCHDOG=1" not in after
