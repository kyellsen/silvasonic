"""Unit tests for native Controller entrypoint, signal safety, and honest watchdog (R4).

Verifies:
- ``python -m silvasonic.controller`` with ``SILVASONIC_DATA_ROOT``,
  ``SILVASONIC_HEALTH_HTTP_ENABLED=false``, and a fake ``NOTIFY_SOCKET`` emits
  ``READY=1``, ``WATCHDOG=1``, and ``STOPPING=1`` (on both ``SIGTERM`` and
  ``SIGINT``), opens zero TCP listening ports, and imports zero Podman or Redis
  modules;
- signal handlers record and return without raising (Chief addendum #5);
- ``WATCHDOG=1`` is sent strictly from reconciliation loop progress and stops
  completely while a scan blocks (Chief addendum #6);
- ``main()`` always runs ``NativeControllerService`` regardless of whether
  ``SILVASONIC_CONTROLLER_MODE`` is unset or still present in the environment (R3).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import ScanResult
from silvasonic.controller.native_service import (
    NativeControllerService,
    _is_native_health_http_enabled,
)
from silvasonic.controller.settings import ControllerSettings
from silvasonic.core.database.migrate import run as migrate_database
from silvasonic.core.schemas.status import HeartbeatPayload

REPO_ROOT = Path(__file__).resolve().parents[4]

FORBIDDEN_NATIVE_MODULES = (
    "podman",
    "redis",
    "silvasonic.core.redis",
    "silvasonic.core.service",
    "silvasonic.core.service_context",
    "silvasonic.core.heartbeat",
    "silvasonic.controller.podman_client",
    "silvasonic.controller.container_manager",
    "silvasonic.controller.container_spec",
    "silvasonic.controller.log_forwarder",
    "silvasonic.controller.nudge_subscriber",
    "silvasonic.controller.start_backoff",
    "silvasonic.controller.reconciler",
)

# Runs ``python -m silvasonic.controller`` in a clean subprocess and dumps
# sys.modules + listening TCP ports on SIGUSR1 before graceful shutdown.
_SUBPROCESS_HARNESS = """
import json, os, pathlib, runpy, signal, sys

try:
    _proc_self_pid = int(os.readlink("/proc/self"))
except (OSError, ValueError):
    _proc_self_pid = os.getpid()
if _proc_self_pid != os.getpid():
    import psutil

    _orig_process_init = psutil.Process.__init__

    def _patched_process_init(self, pid=None):
        _orig_process_init(self, _proc_self_pid if pid is None else pid)

    psutil.Process.__init__ = _patched_process_init

report_path = pathlib.Path(os.environ["SILVASONIC_TEST_REPORT_PATH"])
forbidden = tuple(json.loads(os.environ["SILVASONIC_TEST_FORBIDDEN"]))


def _listening_tcp_sockets():
    inodes = set()
    fd_dir = pathlib.Path("/proc/self/fd")
    if fd_dir.is_dir():
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[8:-1])
    listeners = []
    for table in (pathlib.Path("/proc/self/net/tcp"), pathlib.Path("/proc/self/net/tcp6")):
        if not table.is_file():
            continue
        for line in table.read_text(encoding="utf-8").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 10 and fields[3] == "0A" and fields[9] in inodes:
                addr_hex, port_hex = fields[1].rsplit(":", 1)
                listeners.append([addr_hex, int(port_hex, 16)])
    return listeners


def _dump_snapshot(*_args):
    loaded_forbidden = sorted(m for m in forbidden if m in sys.modules)
    payload = {
        "tcp_listeners": _listening_tcp_sockets(),
        "loaded_forbidden": loaded_forbidden,
    }
    tmp = report_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, report_path)


signal.signal(signal.SIGUSR1, _dump_snapshot)
runpy.run_module("silvasonic.controller", run_name="__main__")
"""


@pytest.fixture
def notify_socket_server() -> Iterator[tuple[socket.socket, str]]:
    """Bind a short clone-local AF_UNIX SOCK_DGRAM socket for fake NOTIFY_SOCKET."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ctrl-sdn-", dir=tmp_root) as raw_dir:
        sock_path = str(Path(raw_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(sock_path)
            server.settimeout(0.2)
            yield server, sock_path


def _drain_datagrams(sock: socket.socket) -> list[bytes]:
    received: list[bytes] = []
    sock.setblocking(False)
    try:
        while True:
            try:
                received.append(sock.recv(1024))
            except BlockingIOError:
                break
    finally:
        sock.settimeout(0.2)
    return received


def _wait_for_datagram(
    sock: socket.socket,
    proc: subprocess.Popen[str],
    expected: bytes,
    *,
    timeout_s: float = 15.0,
) -> list[bytes]:
    seen: list[bytes] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            data = sock.recv(1024)
        except TimeoutError:
            if proc.poll() is not None:
                stdout, stderr = proc.communicate(timeout=2.0)
                raise AssertionError(
                    f"Subprocess exited early ({proc.returncode}) before {expected!r}: "
                    f"seen={seen}\nstderr={stderr}\nstdout={stdout}"
                ) from None
            continue
        seen.append(data)
        if data == expected:
            return seen
    raise AssertionError(f"Timed out waiting for {expected!r}; seen={seen}")


@pytest.mark.unit
class TestNativeEntrypointSubprocess:
    """R4: real subprocess execution of controller/__main__.py in native mode."""

    @pytest.mark.parametrize(
        "stop_signal", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"]
    )
    def test_native_entrypoint_lifecycle_zero_tcp_zero_podman_redis(
        self,
        tmp_path: Path,
        notify_socket_server: tuple[socket.socket, str],
        stop_signal: signal.Signals,
    ) -> None:
        sock, sock_path = notify_socket_server
        data_root = tmp_path / "data"
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir(parents=True)
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True)
        migrate_database(db_path)

        cfg_dir = tmp_path / "share-config"
        (cfg_dir / "profiles").mkdir(parents=True)
        (cfg_dir / "defaults.yml").write_text(
            "station:\n  name: Native Test Station\nrecording:\n  auto_enrollment: true\n",
            encoding="utf-8",
        )
        report_path = tmp_path / "snapshot.json"

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("SILVASONIC_")
            and k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")
        }
        py_path = f"{REPO_ROOT / 'packages/core/src'}:{REPO_ROOT / 'services/controller/src'}"
        env.update(
            {
                "PYTHONPATH": py_path,
                "PYTHONDONTWRITEBYTECODE": "1",
                "SILVASONIC_CONTROLLER_MODE": "native",
                "SILVASONIC_DATA_ROOT": str(data_root),
                "SILVASONIC_CONFIG_DIR": str(cfg_dir),
                "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                "SILVASONIC_REDIS_URL": "",
                "SILVASONIC_RECONCILE_INTERVAL_S": "0.1",
                "SILVASONIC_HEARTBEAT_INTERVAL_S": "0.2",
                "SILVASONIC_CONTROLLER_MONITOR_POLL_INTERVAL_S": "0.5",
                "SILVASONIC_RELEASE_VERSION": "0.13.0+deadbeef",
                "NOTIFY_SOCKET": sock_path,
                "WATCHDOG_USEC": "2000000",
                "SILVASONIC_TEST_REPORT_PATH": str(report_path),
                "SILVASONIC_TEST_FORBIDDEN": json.dumps(FORBIDDEN_NATIVE_MODULES),
            }
        )

        proc = subprocess.Popen(
            [sys.executable, "-c", _SUBPROCESS_HARNESS],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_datagram(sock, proc, b"READY=1", timeout_s=15.0)
            _wait_for_datagram(sock, proc, b"WATCHDOG=1", timeout_s=10.0)

            # Verify controller status.json exists and carries host_resources + version.
            status_path = runtime_dir / "controller" / "status.json"
            deadline = time.monotonic() + 5.0
            while not status_path.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert status_path.is_file(), "native controller did not write controller/status.json"
            beat = HeartbeatPayload.model_validate_json(status_path.read_text(encoding="utf-8"))
            assert beat.service == "controller"
            assert beat.instance_id == "controller"
            assert beat.version == "0.13.0+deadbeef"
            assert "host_resources" in beat.meta

            # Worker activation marker for default-enabled birdnet was created under data_root.
            assert (data_root / "config" / "modules" / "birdnet.enabled").is_file()
            assert not (data_root / "config" / "modules" / "bats.enabled").exists()

            # Inspect live TCP ports and imported modules.
            proc.send_signal(signal.SIGUSR1)
            snap_deadline = time.monotonic() + 5.0
            while not report_path.is_file() and time.monotonic() < snap_deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2.0)
                    raise AssertionError(
                        f"Controller exited ({proc.returncode}) before writing snapshot:\n"
                        f"stderr:\n{err}\nstdout:\n{out}"
                    )
                time.sleep(0.02)
            assert report_path.is_file(), "Snapshot was not written on SIGUSR1"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            assert report["tcp_listeners"] == [], f"Unexpected TCP ports: {report['tcp_listeners']}"
            assert report["loaded_forbidden"] == [], (
                f"Forbidden modules loaded in native mode: {report['loaded_forbidden']}"
            )

            # Graceful stop via SIGTERM / SIGINT emits STOPPING=1 and exits 0.
            _drain_datagrams(sock)
            proc.send_signal(stop_signal)
            stdout, stderr = proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5.0)

        assert proc.returncode == 0, f"Subprocess failed ({proc.returncode}): {stderr}\n{stdout}"
        assert b"STOPPING=1" in _drain_datagrams(sock)


@pytest.mark.unit
class TestNativeSignalHandlersAndWatchdogHonesty:
    """Chief addendum #5 (signal handlers never raise) and #6 (honest watchdog)."""

    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
    def test_signal_handler_records_and_returns_without_raising(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
    ) -> None:
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        cfg = ControllerSettings()
        svc = NativeControllerService(cfg=cfg)

        # Handler records signal and sets shutdown event without raising.
        assert svc._record_signal(sig) is None
        assert svc._received_signal is sig
        assert svc._shutdown_event.is_set() is True

    async def test_watchdog_stops_completely_when_scan_blocks_and_resumes_on_unblock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Chief addendum #6: WATCHDOG=1 comes only from loop progress, never a side timer."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("WATCHDOG_USEC", "200000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        scan_calls = 0
        blocked_entered = threading.Event()
        release_scan = threading.Event()
        cycle_after_unblock = threading.Event()

        class _BlockingScanner:
            def scan(self) -> ScanResult:
                nonlocal scan_calls
                scan_calls += 1
                # Call 1 = initial scan in load_config();
                # Call 2 = main-loop cycle 1 (completes and emits WATCHDOG=1);
                # Call 3 = main-loop cycle 2 (blocks past WATCHDOG_USEC).
                if scan_calls == 3:
                    blocked_entered.set()
                    release_scan.wait(timeout=10.0)
                    cycle_after_unblock.set()
                return ScanResult(devices=[])

        notifications: list[str] = []

        def record_ready() -> bool:
            notifications.append("READY=1")
            return True

        def record_watchdog() -> bool:
            notifications.append("WATCHDOG=1")
            return True

        def record_stopping() -> bool:
            notifications.append("STOPPING=1")
            return True

        cfg = ControllerSettings(
            RECONCILE_INTERVAL_S=0.02,
            HEARTBEAT_INTERVAL_S=60.0,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=60.0,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_BlockingScanner())  # ty: ignore[invalid-argument-type]

        fake_session = AsyncMock()
        empty_res = MagicMock()
        empty_res.scalars.return_value.all.return_value = []
        fake_session.execute = AsyncMock(return_value=empty_res)

        with (
            patch("silvasonic.controller.native_service.configure_logging"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch("silvasonic.controller.native_service.sd_notify.ready", side_effect=record_ready),
            patch(
                "silvasonic.controller.native_service.sd_notify.watchdog",
                side_effect=record_watchdog,
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.stopping",
                side_effect=record_stopping,
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=fake_session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            task = asyncio.create_task(svc._main())
            try:
                # Wait until cycle 2 blocks inside scan().
                for _ in range(200):
                    if blocked_entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert blocked_entered.is_set(), "Scanner never reached blocking cycle 2"
                assert "READY=1" in notifications
                count_when_blocked = notifications.count("WATCHDOG=1")
                assert count_when_blocked >= 1, "Cycle 1 should have sent WATCHDOG=1"

                # While scan is blocked past WATCHDOG_USEC (0.2s), ZERO WATCHDOG=1 may be sent.
                await asyncio.sleep(0.35)
                assert notifications.count("WATCHDOG=1") == count_when_blocked, (
                    "Side timer must NOT send WATCHDOG=1 while a reconciliation cycle is hung"
                )

                # Unblock scan: cycle 2 finishes, sends WATCHDOG=1 again, then clean shutdown.
                release_scan.set()
                for _ in range(200):
                    if notifications.count("WATCHDOG=1") > count_when_blocked:
                        break
                    await asyncio.sleep(0.01)
                assert notifications.count("WATCHDOG=1") > count_when_blocked

                svc._record_signal(signal.SIGTERM)
                await asyncio.wait_for(task, timeout=5.0)
            finally:
                release_scan.set()
                if not task.done():
                    svc._record_signal(signal.SIGTERM)
                    await asyncio.wait_for(task, timeout=5.0)

        assert notifications[-1] == "STOPPING=1"

    async def test_sigterm_during_blocked_scan_stops_promptly_and_emits_stopping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: SIGTERM during a blocked cycle cancels the cycle and emits STOPPING=1 promptly."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("WATCHDOG_USEC", "200000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        scan_calls = 0
        blocked_entered = threading.Event()
        release_scan = threading.Event()

        class _SlowScanner:
            def scan(self) -> ScanResult:
                nonlocal scan_calls
                scan_calls += 1
                # Call 1 = load_config() initial scan; Call 2 = main-loop cycle 1 blocks for 5 s.
                if scan_calls == 2:
                    blocked_entered.set()
                    release_scan.wait(timeout=5.0)
                return ScanResult(devices=[])

        notifications: list[str] = []

        cfg = ControllerSettings(
            RECONCILE_INTERVAL_S=0.05,
            HEARTBEAT_INTERVAL_S=60.0,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=60.0,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_SlowScanner())  # ty: ignore[invalid-argument-type]

        fake_session = AsyncMock()
        empty_res = MagicMock()
        empty_res.scalars.return_value.all.return_value = []
        fake_session.execute = AsyncMock(return_value=empty_res)

        with (
            patch("silvasonic.controller.native_service.configure_logging"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_service.sd_notify.ready",
                side_effect=lambda: (notifications.append("READY=1"), True)[1],
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.watchdog",
                side_effect=lambda: (notifications.append("WATCHDOG=1"), True)[1],
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.stopping",
                side_effect=lambda: (notifications.append("STOPPING=1"), True)[1],
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=fake_session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            task = asyncio.create_task(svc._main())
            try:
                for _ in range(200):
                    if blocked_entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert blocked_entered.is_set(), "Scanner never reached blocking cycle 1"

                # Signal shutdown while scan() is still blocked on its 5 s wait.
                svc._record_signal(signal.SIGTERM)
                await asyncio.wait_for(task, timeout=1.0)
            finally:
                release_scan.set()
                if not task.done():
                    svc._record_signal(signal.SIGTERM)
                    await asyncio.wait_for(task, timeout=5.0)

        assert "READY=1" in notifications
        assert "WATCHDOG=1" not in notifications
        assert notifications[-1] == "STOPPING=1"

    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
    async def test_signal_during_blocked_initial_scan_stops_promptly_and_emits_stopping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
    ) -> None:
        """L6: SIGTERM/SIGINT during blocked setup (initial scan) exits promptly with STOPPING=1."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("WATCHDOG_USEC", "200000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        blocked_entered = threading.Event()
        release_scan = threading.Event()

        class _BlockedInitialScanner:
            def scan(self) -> ScanResult:
                blocked_entered.set()
                release_scan.wait(timeout=5.0)
                return ScanResult(devices=[])

        notifications: list[str] = []

        cfg = ControllerSettings(
            RECONCILE_INTERVAL_S=0.05,
            HEARTBEAT_INTERVAL_S=60.0,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=60.0,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_BlockedInitialScanner())  # ty: ignore[invalid-argument-type]

        with (
            patch("silvasonic.controller.native_service.configure_logging"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.ready",
                side_effect=lambda: (notifications.append("READY=1"), True)[1],
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.watchdog",
                side_effect=lambda: (notifications.append("WATCHDOG=1"), True)[1],
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.stopping",
                side_effect=lambda: (notifications.append("STOPPING=1"), True)[1],
            ),
        ):
            task = asyncio.create_task(svc._main())
            try:
                for _ in range(200):
                    if blocked_entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert blocked_entered.is_set(), "Initial scan never blocked"

                svc._record_signal(sig)
                await asyncio.wait_for(task, timeout=1.0)
            finally:
                release_scan.set()
                if not task.done():
                    svc._record_signal(sig)
                    await asyncio.wait_for(task, timeout=5.0)

        assert notifications == ["STOPPING=1"]

    async def test_watchdog_emitted_after_every_cycle_so_slow_cycle_under_watchdog_sec_survives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: WATCHDOG=1 fires after every cycle (keeping half-interval wait cap)."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        # WatchdogSec = 10.0 s (half-interval = 5.0 s).
        monkeypatch.setenv("WATCHDOG_USEC", "10000000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        clock = [100.0]
        scan_calls = 0
        watchdog_times: list[float] = []
        observed_wait_caps: list[float] = []

        class _VariableDurationScanner:
            def scan(self) -> ScanResult:
                nonlocal scan_calls
                scan_calls += 1
                # Call 1 = load_config initial scan;
                # Call 2 = cycle 1 (fast at t=100.0);
                # Call 3 = cycle 2 (fast at t=104.0, < half WatchdogSec after cycle 1);
                # Call 4 = cycle 3 (slow: 7.0 s, > half=5.0 s and < whole=10.0 s).
                if scan_calls == 4:
                    clock[0] += 7.0
                return ScanResult(devices=[])

        cfg = ControllerSettings(
            RECONCILE_INTERVAL_S=30.0,
            HEARTBEAT_INTERVAL_S=60.0,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=60.0,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_VariableDurationScanner())  # ty: ignore[invalid-argument-type]

        fake_session = AsyncMock()
        empty_res = MagicMock()
        empty_res.scalars.return_value.all.return_value = []
        fake_session.execute = AsyncMock(return_value=empty_res)

        wait_steps = iter([4.0, 0.5])

        async def _fake_wait_for(awaitable: object, *, timeout: float) -> None:
            observed_wait_caps.append(timeout)
            # Cleanly close the unused shutdown_event.wait() coroutine.
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            step = next(wait_steps, None)
            if step is None:
                svc._record_signal(signal.SIGTERM)
                return
            clock[0] += step
            raise TimeoutError

        def _record_watchdog() -> bool:
            watchdog_times.append(clock[0])
            return True

        class _FakeTime:
            def monotonic(self) -> float:
                return clock[0]

            def time(self) -> float:
                return time.time()

        real_wait_for = asyncio.wait_for
        with (
            patch("silvasonic.controller.native_service.configure_logging"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch("silvasonic.controller.native_service.time", new=_FakeTime()),
            patch(
                "silvasonic.controller.native_service.asyncio.wait_for",
                side_effect=_fake_wait_for,
            ),
            patch("silvasonic.controller.native_service.sd_notify.ready", return_value=True),
            patch(
                "silvasonic.controller.native_service.sd_notify.watchdog",
                side_effect=_record_watchdog,
            ),
            patch("silvasonic.controller.native_service.sd_notify.stopping", return_value=True),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=fake_session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            await real_wait_for(svc._main(), timeout=5.0)

        # Wait interval stays capped at half WatchdogSec (5.0 s < 30.0 s reconcile interval).
        assert observed_wait_caps and all(cap == pytest.approx(5.0) for cap in observed_wait_caps)
        # Every completed cycle emitted WATCHDOG=1, so the 7.0 s slow cycle stays below 10.0 s.
        assert watchdog_times == [100.0, 104.0, 111.5]
        gaps = [b - a for a, b in itertools.pairwise(watchdog_times)]
        assert all(gap < 10.0 for gap in gaps), f"WatchdogSec (10 s) exceeded: {gaps}"

    @pytest.mark.parametrize("legacy_mode", [None, "native", "container"])
    def test_main_always_starts_native_controller_even_with_legacy_mode_env(
        self, monkeypatch: pytest.MonkeyPatch, legacy_mode: str | None
    ) -> None:
        """R3: main() runs NativeControllerService with mode env unset or set."""
        if legacy_mode is None:
            monkeypatch.delenv("SILVASONIC_CONTROLLER_MODE", raising=False)
        else:
            monkeypatch.setenv("SILVASONIC_CONTROLLER_MODE", legacy_mode)
        from silvasonic.controller import __main__ as entry

        with patch.object(entry, "NativeControllerService") as fake_cls:
            entry.main()
        fake_cls.return_value.start.assert_called_once()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, False),
            ("", False),
            ("false", False),
            ("0", False),
            ("true", True),
            ("1", True),
            ("bogus", False),
        ],
    )
    def test_native_health_http_defaults_off_and_honors_env(
        self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: bool
    ) -> None:
        if raw is None:
            monkeypatch.delenv("SILVASONIC_HEALTH_HTTP_ENABLED", raising=False)
        else:
            monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", raw)
        assert _is_native_health_http_enabled() is expected


@pytest.mark.unit
class TestNativeMonitorDatabase:
    """DB connectivity checks update health and log transitions (ported from test_controller)."""

    async def test_database_connected_and_failed_transitions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from structlog.testing import capture_logs

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        cfg = ControllerSettings(CONTROLLER_MONITOR_POLL_INTERVAL_S=0.0)
        svc = NativeControllerService(cfg=cfg)

        with (
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                side_effect=[True, False, True],
            ),
            capture_logs() as logs,
        ):
            await svc._maybe_check_database()
            assert svc.health.get_status()["components"]["database"] == {
                "healthy": True,
                "details": "Connected",
                "required": True,
                "state": "running",
            }
            await svc._maybe_check_database()
            assert svc.health.get_status()["components"]["database"] == {
                "healthy": False,
                "details": "Connection failed",
                "required": True,
                "state": "failed",
            }
            await svc._maybe_check_database()
            assert svc.health.get_status()["components"]["database"] == {
                "healthy": True,
                "details": "Connected",
                "required": True,
                "state": "running",
            }

        assert [e["event"] for e in logs] == [
            "controller.database_connected",
            "controller.database_disconnected",
            "controller.database_reconnected",
        ]

    async def test_initial_database_unreachable_logged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from structlog.testing import capture_logs

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        svc = NativeControllerService(cfg=ControllerSettings())

        with (
            patch(
                "silvasonic.controller.native_service.check_database_connection",
                new_callable=AsyncMock,
                return_value=False,
            ),
            capture_logs() as logs,
        ):
            await svc._maybe_check_database()

        assert svc.health.get_status()["components"]["database"]["healthy"] is False
        assert [e["event"] for e in logs] == ["controller.database_unreachable"]


@pytest.mark.unit
class TestNativeLoadConfig:
    """load_config() decouples seeding from initial scan (K-01, ported from test_controller)."""

    async def test_load_config_calls_seeders_then_initial_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        svc = NativeControllerService(cfg=ControllerSettings())
        svc._reconciliation_loop.scan_and_sync_devices = AsyncMock(return_value=1)

        with (
            patch("silvasonic.controller.native_service.get_session_factory") as mock_factory,
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_seeders,
        ):
            await svc.load_config()

        mock_seeders.assert_awaited_once_with(mock_factory.return_value)
        svc._reconciliation_loop.scan_and_sync_devices.assert_awaited_once()

    async def test_scan_runs_even_if_seeding_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Data Capture Integrity (K-01): hardware scan still runs if seeders raise."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        svc = NativeControllerService(cfg=ControllerSettings())
        svc._reconciliation_loop.scan_and_sync_devices = AsyncMock(return_value=2)

        with (
            patch("silvasonic.controller.native_service.get_session_factory"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                side_effect=RuntimeError("IntegrityError: duplicate key"),
            ),
        ):
            await svc.load_config()

        svc._reconciliation_loop.scan_and_sync_devices.assert_awaited_once()

    async def test_scan_failure_does_not_propagate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """load_config() logs and swallows initial scan errors so the service still starts."""
        from structlog.testing import capture_logs

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        svc = NativeControllerService(cfg=ControllerSettings())
        svc._reconciliation_loop.scan_and_sync_devices = AsyncMock(
            side_effect=OSError("sysfs unavailable"),
        )

        with (
            patch("silvasonic.controller.native_service.get_session_factory"),
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new_callable=AsyncMock,
                return_value=[],
            ),
            capture_logs() as logs,
        ):
            await svc.load_config()

        assert any(e["event"] == "controller.initial_scan_failed" for e in logs)


@pytest.mark.unit
class TestNativeEmitStatusSummary:
    """Periodic summary logs native recorder configs, worker markers, DB state, and stats."""

    def test_emit_status_summary_logs_native_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from structlog.testing import capture_logs

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "run"))
        svc = NativeControllerService(cfg=ControllerSettings())
        svc._db_was_connected = True
        svc._reconciliation_loop._last_desired_recorders = ["0869-0389-TEST0001"]
        svc._reconciliation_loop._last_enabled_workers = ["birdnet"]

        summary: dict[str, object] = {
            "interval_s": 300.0,
            "interval_reconcile_cycles": 300,
            "total_reconcile_cycles": 600,
            "uptime_s": 600.0,
        }
        with capture_logs() as logs:
            svc._emit_status_summary(summary)

        summary_events = [e for e in logs if e["event"] == "controller.summary"]
        assert len(summary_events) == 1
        event = summary_events[0]
        assert event["mode"] == "native"
        assert event["recorder_configs"] == ["0869-0389-TEST0001"]
        assert event["worker_markers"] == ["birdnet"]
        assert event["db_connected"] is True
        assert event["interval_reconcile_cycles"] == 300
        assert event["total_reconcile_cycles"] == 600
