"""Container-free integration tests for native fleet-agent lifecycle (ADR-0042, S9-1, S9-2).

Boots :class:`~silvasonic.fleet_agent.__main__.FleetAgentService` against real
local loopback HTTP stand-ins (``127.0.0.1``) for the Station API and fleet
receiver, with systemd ``CREDENTIALS_DIRECTORY/fleet-token``,
``SILVASONIC_HEALTH_HTTP_ENABLED=false``, ``SILVASONIC_REDIS_URL=""``, and a
real ``AF_UNIX`` ``NOTIFY_SOCKET``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psutil
import pytest
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.fleet_agent.__main__ import FleetAgentService

from ..conftest import PATHS

_CRED_TOKEN = "sft_" + "n" * 43
_DECOY_ENV_TOKEN = "sft_" + "z" * 43
_RELEASE_VERSION = "0.13.0+a1b2c3d4"

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def _unrelated_tcp_listener() -> Generator[int]:
    """Open a TCP LISTEN socket in a separate process, emulating a sibling xdist worker."""
    code = (
        "import socket, sys\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.bind(('127.0.0.1', 0))\n"
        "s.listen(1)\n"
        "print(s.getsockname()[1], flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line, "unrelated listener subprocess did not print its bound port"
        yield int(line)
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=5.0)


def _drain_datagrams(server: socket.socket) -> list[bytes]:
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


async def _wait_for_datagram(server: socket.socket, timeout: float = 5.0) -> bytes:
    loop = asyncio.get_running_loop()
    server.setblocking(False)
    return await asyncio.wait_for(loop.sock_recv(server, 1024), timeout=timeout)


async def _wait_for_datagram_value(
    server: socket.socket, expected: bytes, *, timeout: float = 5.0
) -> list[bytes]:
    seen: list[bytes] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {expected!r}; saw {seen!r}")
        msg = await _wait_for_datagram(server, timeout=remaining)
        seen.append(msg)
        if msg == expected:
            return seen


def _start_fake_station_api(example: dict[str, Any]) -> tuple[ThreadingHTTPServer, int]:
    documents = {part: copy.deepcopy(example[part]) for part in PATHS}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = urlsplit(self.path).path.removeprefix("/api/v1")
            part = next((name for name, known in PATHS.items() if known == path), None)
            if part is None:
                self.send_response(404)
                self.end_headers()
                return
            document: Any = copy.deepcopy(documents[part])
            if part in ("microphones", "alerts"):
                document = {"items": document, "next_cursor": None}
            body = json.dumps(document).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _start_fake_fleet_receiver() -> tuple[
    ThreadingHTTPServer, int, list[tuple[str | None, dict[str, Any]]], threading.Event
]:
    received: list[tuple[str | None, dict[str, Any]]] = []
    got_report = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            auth = self.headers.get("Authorization")
            if urlsplit(self.path).path == "/api/v1/reports":
                received.append((auth, json.loads(raw.decode("utf-8"))))
                got_report.set()
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, received, got_report


@pytest.fixture
def notify_dgram_socket() -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM server under a short clone-local path."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fa-sdn-", dir=tmp_root) as raw_dir:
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
    except psutil.AccessDenied, psutil.NoSuchProcess:
        return None


async def _wait_for_status(
    status_path: Path,
    predicate: Any,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_payload: dict[str, Any] | None = None
    while loop.time() < deadline:
        if status_path.is_file():
            try:
                last_payload = json.loads(status_path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                last_payload = None
            if last_payload is not None and predicate(last_payload):
                return last_payload
        await asyncio.sleep(0.05)
    raise AssertionError(f"status.json never satisfied predicate; last={last_payload!r}")


async def _wait_for_event(event: threading.Event, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not event.is_set():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


@pytest.mark.integration
@pytest.mark.usefixtures("clear_fleet_env")
class TestNativeFleetAgentLifecycle:
    """Native systemd fleet-agent: LoadCredential, sd_notify, zero ports, loopback."""

    async def test_native_boot_delivers_report_notifies_systemd_and_binds_zero_ports(
        self,
        tmp_path: Path,
        example: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        notify_dgram_socket: tuple[socket.socket, str],
    ) -> None:
        notify_sock, notify_path = notify_dgram_socket
        station_server, station_port = _start_fake_station_api(example)
        fleet_server, fleet_port, received, got_report = _start_fake_fleet_receiver()
        unused_agent_port = _free_tcp_port()

        cred_dir = tmp_path / "creds"
        cred_dir.mkdir()
        cred_file = cred_dir / "fleet-token"
        cred_file.write_text(f"{_CRED_TOKEN}\n", encoding="utf-8")
        cred_file.chmod(0o600)

        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        status_path = runtime_dir / "fleet-agent" / "status.json"

        for key in _PROXY_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", _DECOY_ENV_TOKEN)
        monkeypatch.setenv("SILVASONIC_FLEET_URL", f"http://127.0.0.1:{fleet_port}")
        monkeypatch.setenv("SILVASONIC_FLEET_ALLOW_HTTP", "true")
        monkeypatch.setenv("SILVASONIC_FLEET_STATION_API_URL", f"http://127.0.0.1:{station_port}")
        monkeypatch.setenv("SILVASONIC_FLEET_AGENT_PORT", str(unused_agent_port))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", _RELEASE_VERSION)
        monkeypatch.setenv("SILVASONIC_HEARTBEAT_INTERVAL_S", "0.2")
        monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
        monkeypatch.setenv("WATCHDOG_USEC", "100000")  # half = 0.05 s
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))

        loop = asyncio.get_running_loop()
        before_proc = _process_listening_sockets()
        service = FleetAgentService()
        task = asyncio.create_task(service._main())
        try:
            # 1. READY=1 arrives strictly after initial status.json is written.
            first = await _wait_for_datagram(notify_sock, timeout=5.0)
            assert first == b"READY=1"
            assert status_path.is_file()

            # 2. WATCHDOG=1 ticks periodically inside WatchdogSec.
            await _wait_for_datagram_value(notify_sock, b"WATCHDOG=1", timeout=5.0)

            # 3. One report reaches the local fake fleet receiver using the credential token.
            assert await _wait_for_event(got_report, timeout=5.0), (
                "fleet-agent did not deliver a report in time"
            )
            assert len(received) == 1
            auth_header, report = received[0]
            assert auth_header == f"Bearer {_CRED_TOKEN}"
            assert report["station"]["id"] == example["station"]["id"]
            assert report["station"]["location"]["elevation_m"] is None
            assert report["dropped_count"] == 0
            # Stage 2 keeps fleet-report protocol_version emission unchanged (ADR-0042 §5 #9).
            assert "protocol_version" not in report

            # 4. Atomic status.json carries version and delivered metadata without temp debris.
            status_doc = await _wait_for_status(
                status_path,
                lambda doc: doc.get("meta", {}).get("last_outcome") == "delivered",
                timeout=5.0,
            )
            payload = HeartbeatPayload.model_validate(status_doc)
            assert payload.service == "fleet-agent"
            assert payload.instance_id == "fleet-agent"
            assert payload.version == _RELEASE_VERSION
            assert payload.health["status"] == "ok"
            assert payload.meta["dropped_count"] == 0
            assert not (runtime_dir / "fleet-agent" / ".status.json.tmp").exists()

            # 5. Zero listening TCP ports opened by fleet-agent (tolerant of sibling listeners).
            with _unrelated_tcp_listener():
                assert service._ctx._health_server is None
                assert service._ctx._redis is None
                during_proc = _process_listening_sockets()
                if before_proc is not None and during_proc is not None:
                    assert during_proc - before_proc == set()
                assert unused_agent_port not in _listening_tcp_ports_proc()
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_unbound:
                    verify_unbound.bind(("0.0.0.0", unused_agent_port))

            # 6. Real SIGTERM triggers graceful shutdown and emits STOPPING=1.
            _drain_datagrams(notify_sock)
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5.0)
            after = _drain_datagrams(notify_sock)
            assert b"STOPPING=1" in after
        finally:
            if not task.done():
                service._handle_signal(signal.SIGTERM)
                await asyncio.wait_for(task, timeout=5.0)
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
            station_server.shutdown()
            station_server.server_close()
            fleet_server.shutdown()
            fleet_server.server_close()

    async def test_native_boot_with_invalid_credential_degrades_in_status_json_without_crashing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        notify_dgram_socket: tuple[socket.socket, str],
    ) -> None:
        notify_sock, notify_path = notify_dgram_socket
        fleet_server, fleet_port, received, _ = _start_fake_fleet_receiver()
        unused_agent_port = _free_tcp_port()
        bad_secret = "invalid_invented_secret_token_999"

        cred_dir = tmp_path / "creds"
        cred_dir.mkdir()
        (cred_dir / "fleet-token").write_text(f"{bad_secret}\n", encoding="utf-8")

        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        status_path = runtime_dir / "fleet-agent" / "status.json"

        for key in _PROXY_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", _DECOY_ENV_TOKEN)
        monkeypatch.setenv("SILVASONIC_FLEET_URL", f"http://127.0.0.1:{fleet_port}")
        monkeypatch.setenv("SILVASONIC_FLEET_ALLOW_HTTP", "true")
        monkeypatch.setenv("SILVASONIC_FLEET_AGENT_PORT", str(unused_agent_port))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", _RELEASE_VERSION)
        monkeypatch.setenv("SILVASONIC_HEARTBEAT_INTERVAL_S", "10.0")
        monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
        monkeypatch.setenv("WATCHDOG_USEC", "100000")
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))

        loop = asyncio.get_running_loop()
        before_proc = _process_listening_sockets()
        service = FleetAgentService()
        task = asyncio.create_task(service._main())
        try:
            assert await _wait_for_datagram(notify_sock, timeout=5.0) == b"READY=1"
            assert status_path.is_file()

            # Initial status.json written before READY=1 already reports the degraded reason.
            raw_status = status_path.read_text(encoding="utf-8")
            assert bad_secret not in raw_status
            payload = HeartbeatPayload.model_validate_json(raw_status)
            assert payload.version == _RELEASE_VERSION
            assert payload.health["status"] == "ok"
            fleet_component = payload.health["components"]["fleet"]
            assert fleet_component["healthy"] is False
            assert fleet_component["details"].startswith("not configured: TOKEN")

            await _wait_for_datagram_value(notify_sock, b"WATCHDOG=1", timeout=5.0)
            assert not task.done(), "degraded fleet-agent must stay alive, never crash-loop"
            with _unrelated_tcp_listener():
                assert service._ctx._health_server is None
                during_proc = _process_listening_sockets()
                if before_proc is not None and during_proc is not None:
                    assert during_proc - before_proc == set()
                assert unused_agent_port not in _listening_tcp_ports_proc()
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_unbound:
                    verify_unbound.bind(("0.0.0.0", unused_agent_port))
            assert received == []

            _drain_datagrams(notify_sock)
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5.0)
            after = _drain_datagrams(notify_sock)
            assert b"STOPPING=1" in after
        finally:
            if not task.done():
                service._handle_signal(signal.SIGTERM)
                await asyncio.wait_for(task, timeout=5.0)
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
            fleet_server.shutdown()
            fleet_server.server_close()
