"""Container-free integration tests for native ProcessorService (ADR-0042, R4, S5-4).

Boots :class:`~silvasonic.processor.__main__.ProcessorService` with
``SILVASONIC_DATA_ROOT``, ``SILVASONIC_RUNTIME_PATH``,
``SILVASONIC_HEALTH_HTTP_ENABLED=false``, ``SILVASONIC_REDIS_URL=""``, and a
real ``AF_UNIX`` ``NOTIFY_SOCKET`` — verifying ``READY=1``, ``WATCHDOG=1``,
``STOPPING=1``, atomic ``status.json``, zero listening sockets, zero Redis
connections, and end-to-end journal indexing under ``SILVASONIC_DATA_ROOT``.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import psutil
import pytest
from silvasonic.core.database import migrate
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    dispose_default_engine,
    get_session,
)
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.processor.__main__ import ProcessorService
from sqlalchemy import select, text

_RELEASE_VERSION = "0.13.0+a1b2c3d4"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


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


def _listening_tcp_ports_proc() -> set[int]:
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
    try:
        return {
            (conn.laddr.ip, conn.laddr.port)
            for conn in psutil.Process(os.getpid()).net_connections(kind="inet")
            if conn.status == psutil.CONN_LISTEN
        }
    except psutil.AccessDenied, psutil.NoSuchProcess:
        return None


@pytest.fixture
def notify_dgram_socket() -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM server under a short clone-local path."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="proc-sdn-", dir=tmp_root) as raw_dir:
        sock_path = str(Path(raw_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(sock_path)
            yield server, sock_path


@pytest.mark.integration
class TestNativeProcessorLifecycle:
    """R4 / S5-4: Native systemd ProcessorService boot, notify, zero ports, shutdown."""

    @pytest.fixture(autouse=True)
    async def _reset_db(self) -> Any:
        await dispose_default_engine()
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        yield
        await dispose_default_engine()
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()

    async def test_native_processor_sd_notify_zero_ports_data_root_and_clean_shutdown(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        notify_dgram_socket: tuple[socket.socket, str],
    ) -> None:
        """Full native Processor lifecycle with DATA_ROOT, sd_notify, status.json, zero ports."""
        notify_sock, notify_path = notify_dgram_socket
        unused_port = _free_tcp_port()

        data_root = tmp_path / "data"
        db_dir = data_root / "database"
        db_dir.mkdir(parents=True)
        # Migrate a fresh station SQLite DB at <SILVASONIC_DATA_ROOT>/database/silvasonic.db
        target_db = db_dir / "silvasonic.db"
        migrate.run(target_db)

        ws = data_root / "recorder" / "mic-01"
        raw_dir = ws / "data" / "raw"
        jdir = ws / "journal"
        raw_dir.mkdir(parents=True)
        jdir.mkdir(parents=True)
        (data_root / "processor").mkdir(parents=True)

        stem = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        (raw_dir / f"{stem}.flac").write_bytes(b"journaled-native-flac")
        (jdir / "segments-2027-01-01.jsonl").write_text(
            json.dumps(
                {
                    "v": 1,
                    "segment": stem,
                    "run_id": "1a2b3c4d",
                    "sequence": 0,
                    "started_at": "2027-01-01T06:30:00Z",
                    "clock_synced": True,
                    "frames_lost_before": 0,
                    "files": {
                        "raw": {
                            "name": f"{stem}.flac",
                            "sample_rate_hz": 48000,
                            "channels": 1,
                            "frames": 480000,
                            "size_bytes": 408120,
                            "sha256": "0123456789abcdef" * 4,
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        status_path = runtime_dir / "processor" / "status.json"

        # Configure pure native environment: ONLY SILVASONIC_DATA_ROOT (no SILVASONIC_DB_PATH)
        monkeypatch.delenv("SILVASONIC_DB_PATH", raising=False)
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_PROCESSOR_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_BIRDNET_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_BATS_DIR", raising=False)
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_PROCESSOR_PORT", str(unused_port))
        monkeypatch.setenv("SILVASONIC_HEARTBEAT_INTERVAL_S", "0.2")
        monkeypatch.setenv("SILVASONIC_ENRICHMENT_POLL_INTERVAL_S", "10.0")
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", _RELEASE_VERSION)
        monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
        monkeypatch.setenv("WATCHDOG_USEC", "100000")  # half = 0.05 s
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))

        # Seed microphone directly into <SILVASONIC_DATA_ROOT>/database/silvasonic.db
        async with get_session() as session:
            await session.execute(
                text(
                    "INSERT INTO microphones (hardware_id, name, serial_number, model, hardware, "
                    "workspace_name) VALUES ('mic-01', 'NativeMic', 'SN-1', 'Mic', '{}', 'mic-01')"
                )
            )
            await session.commit()

        loop = asyncio.get_running_loop()
        before_proc = _process_listening_sockets()

        with (
            patch(
                "silvasonic.core.service_context.get_redis_connection",
                new_callable=AsyncMock,
            ) as mock_get_redis,
            patch("silvasonic.core.service_context.Redis") as mock_redis_cls,
        ):
            service = ProcessorService()
            service._settings = service._settings.model_copy(update={"index_interval_s": 0.05})
            task = asyncio.create_task(service._main())
            try:
                # 1. READY=1 arrives strictly after initial atomic status.json is written
                first = await _wait_for_datagram(notify_sock, timeout=5.0)
                assert first == b"READY=1"
                assert status_path.is_file()
                assert not (runtime_dir / "processor" / ".status.json.tmp").exists()

                # 2. WATCHDOG=1 ticks periodically inside WatchdogSec
                await _wait_for_datagram_value(notify_sock, b"WATCHDOG=1", timeout=5.0)

                # 3. Journaled segment is indexed into <SILVASONIC_DATA_ROOT>/database/silvasonic.db
                deadline = loop.time() + 5.0
                indexed_rows: list[Recording] = []
                while loop.time() < deadline:
                    async with get_session() as session:
                        indexed_rows = list((await session.execute(select(Recording))).scalars())
                    if len(indexed_rows) == 1:
                        break
                    await asyncio.sleep(0.05)
                assert len(indexed_rows) == 1
                assert indexed_rows[0].raw_path == f"mic-01/data/raw/{stem}.flac"

                # 4. Atomic status.json validates cleanly against HeartbeatPayload
                payload = HeartbeatPayload.model_validate_json(
                    status_path.read_text(encoding="utf-8")
                )
                assert payload.service == "processor"
                assert payload.instance_id == "processor"
                assert payload.version == _RELEASE_VERSION
                assert payload.health["status"] == "ok"
                assert "indexer" in payload.meta
                assert "janitor" in payload.meta

                # 5. Zero listening TCP ports & zero Redis connection attempts
                assert service._ctx._health_server is None
                assert service._ctx._redis is None
                during_proc = _process_listening_sockets()
                if before_proc is not None and during_proc is not None:
                    assert during_proc - before_proc == set()
                assert unused_port not in _listening_tcp_ports_proc()
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_unbound:
                    verify_unbound.bind(("0.0.0.0", unused_port))
                mock_get_redis.assert_not_awaited()
                mock_redis_cls.from_url.assert_not_called()

                # 6. Real SIGTERM triggers graceful shutdown and emits STOPPING=1
                _drain_datagrams(notify_sock)
                os.kill(os.getpid(), signal.SIGTERM)
                await asyncio.wait_for(task, timeout=5.0)
                after = _drain_datagrams(notify_sock)
                assert b"STOPPING=1" in after
                assert service._enrichment_task is not None
                assert not service._enrichment_task.running
                assert service._maintenance_task is not None
                assert service._maintenance_task.done()
                assert service._upload_task.done()
            finally:
                if not task.done():
                    service._handle_signal(signal.SIGTERM)
                    await asyncio.wait_for(task, timeout=5.0)
                for sig in (signal.SIGTERM, signal.SIGINT):
                    loop.remove_signal_handler(sig)
