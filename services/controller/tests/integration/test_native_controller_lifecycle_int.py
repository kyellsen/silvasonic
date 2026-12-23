"""Integration tests: NativeControllerService lifecycle against real SQLite (R2b)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult
from silvasonic.controller.native_service import NativeControllerService
from silvasonic.controller.settings import ControllerSettings
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload

pytestmark = [pytest.mark.integration]

REPO_ROOT = Path(__file__).resolve().parents[4]

# Boots ``python -m silvasonic.controller`` in a real subprocess with a deterministic
# USB microphone returned by DeviceScanner.scan() so restart & SIGKILL continuity
# can be verified against real SQLite and on-disk config/marker files.
_CONTINUITY_HARNESS = """
import os, runpy
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult

_MIC = DeviceInfo(
    alsa_card_index=3,
    alsa_name="UltraMic 384K",
    alsa_device="hw:3,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="TEST0001CONT",
    usb_bus_path="1-2.1",
)

def _fake_scan(self):
    return ScanResult(devices=[_MIC])

DeviceScanner.scan = _fake_scan
runpy.run_module("silvasonic.controller", run_name="__main__")
"""

TEST_MIC = DeviceInfo(
    alsa_card_index=3,
    alsa_name="UltraMic 384K",
    alsa_device="hw:3,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="TEST0001LIFE",
    usb_bus_path="1-2.1",
)


class _SingleMicScanner(DeviceScanner):
    def __init__(self, devices: list[DeviceInfo]) -> None:
        super().__init__()
        self._devices = list(devices)

    def scan(self) -> ScanResult:
        return ScanResult(devices=list(self._devices))


class TestNativeControllerLifecycleIntegration:
    """Full NativeControllerService boot -> seed -> scan -> config + marker -> stop on SQLite."""

    async def test_native_controller_boot_reconcile_status_and_shutdown(
        self,
        tmp_path: Path,
        station_db: Path,
        runtime_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_root = tmp_path / "station-data"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.13.0+cafebabe")
        monkeypatch.delenv("SILVASONIC_RECORDER_CONFIG_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_WORKER_MARKERS_DIR", raising=False)

        notifications: list[str] = []
        cfg = ControllerSettings(
            RECONCILE_INTERVAL_S=0.05,
            HEARTBEAT_INTERVAL_S=0.1,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=0.1,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_SingleMicScanner([TEST_MIC]))

        with (
            patch("silvasonic.controller.native_service.configure_logging"),
            patch(
                "silvasonic.controller.native_service.sd_notify.ready",
                side_effect=lambda: (notifications.append("READY=1"), True)[1],
            ),
            patch(
                "silvasonic.controller.native_service.sd_notify.stopping",
                side_effect=lambda: (notifications.append("STOPPING=1"), True)[1],
            ),
        ):
            task = asyncio.create_task(svc._main())
            try:
                cfg_file = data_root / "config" / "recorder" / f"{TEST_MIC.stable_device_id}.json"
                birdnet_marker = data_root / "config" / "modules" / "birdnet.enabled"
                status_file = runtime_dir / "controller" / "status.json"

                for _ in range(200):
                    if (
                        cfg_file.is_file()
                        and birdnet_marker.is_file()
                        and status_file.is_file()
                        and svc.health.get_status()["components"].get("database", {}).get("healthy")
                        is True
                    ):
                        break
                    await asyncio.sleep(0.02)

                assert cfg_file.is_file(), "Recorder config file not written"
                parsed_cfg = RecorderConfig.model_validate_json(
                    cfg_file.read_text(encoding="utf-8")
                )
                assert parsed_cfg.instance_id == TEST_MIC.stable_device_id
                assert parsed_cfg.profile_slug == "ultramic_384_evo"
                assert parsed_cfg.output_format == "flac"
                assert (data_root / "recorder" / parsed_cfg.workspace_name).is_dir()

                assert birdnet_marker.is_file()
                assert not (data_root / "config" / "modules" / "bats.enabled").exists()

                assert status_file.is_file()
                beat = HeartbeatPayload.model_validate_json(status_file.read_text(encoding="utf-8"))
                assert beat.service == "controller"
                assert beat.instance_id == "controller"
                assert beat.version == "0.13.0+cafebabe"
                assert "host_resources" in beat.meta

                svc._record_signal(signal.SIGTERM)
                await asyncio.wait_for(task, timeout=5.0)
            finally:
                if not task.done():
                    svc._record_signal(signal.SIGTERM)
                    await asyncio.wait_for(task, timeout=5.0)

        assert notifications == ["READY=1", "STOPPING=1"]

    def test_recorder_config_and_markers_survive_controller_restart_and_sigkill(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        station_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """K-01: SIGTERM restart and SIGKILL leave Recorder config & worker markers untouched.

        Starts a real ``python -m silvasonic.controller`` subprocess against SQLite,
        verifies ``<instance_id>.json`` (revision 1) and ``birdnet.enabled`` are
        written, stops the Controller with ``SIGTERM`` and restarts it, then kills
        it abruptly with ``SIGKILL`` and starts a third Controller. Across every stop,
        crash, and restart, both files keep identical bytes, inode, mtime, and
        revision 1 so a running native Recorder never sees a config removal or reload.
        """
        ro_cwd = tmp_path / "ro-cwd"
        ro_cwd.mkdir()
        ro_cwd.chmod(0o555)
        monkeypatch.chdir(ro_cwd)
        try:
            self._run_restart_and_sigkill_continuity(tmp_path, tmp_path_factory, station_db)
        finally:
            ro_cwd.chmod(0o755)

    def _run_restart_and_sigkill_continuity(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        station_db: Path,
    ) -> None:
        data_root = tmp_path / "station-data"
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir(parents=True)
        logs_dir = tmp_path / "controller-logs"
        logs_dir.mkdir(parents=True)
        instance_id = "0869-0389-TEST0001CONT"
        cfg_file = data_root / "config" / "recorder" / f"{instance_id}.json"
        birdnet_marker = data_root / "config" / "modules" / "birdnet.enabled"

        # Place the AF_UNIX notify socket inside pytest's basetemp (never cwd) with
        # a short name to stay well below Linux's 108-byte sun_path limit.
        sock_parent = tmp_path_factory.getbasetemp()
        if len(str(sock_parent)) > 88 and sock_parent.parent.is_dir():
            sock_parent = sock_parent.parent
        with tempfile.TemporaryDirectory(prefix="sn-", dir=sock_parent) as sock_dir:
            sock_path = str(Path(sock_dir) / "s")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.bind(sock_path)
                sock.settimeout(0.2)

                base_env = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("SILVASONIC_")
                    and k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")
                }
                py_path = (
                    f"{REPO_ROOT / 'packages/core/src'}:{REPO_ROOT / 'services/controller/src'}"
                )
                base_env.update(
                    {
                        "PYTHONPATH": py_path,
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "SILVASONIC_DATA_ROOT": str(data_root),
                        "SILVASONIC_DB_PATH": str(station_db),
                        "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                        "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                        "SILVASONIC_RECONCILE_INTERVAL_S": "0.1",
                        "SILVASONIC_HEARTBEAT_INTERVAL_S": "0.2",
                        "SILVASONIC_CONTROLLER_MONITOR_POLL_INTERVAL_S": "0.5",
                        "NOTIFY_SOCKET": sock_path,
                    }
                )

                def _drain() -> list[bytes]:
                    out: list[bytes] = []
                    sock.setblocking(False)
                    try:
                        while True:
                            try:
                                out.append(sock.recv(1024))
                            except BlockingIOError:
                                break
                    finally:
                        sock.settimeout(0.2)
                    return out

                def _format_logs(stdout_log: Path, stderr_log: Path) -> str:
                    err = stderr_log.read_text(encoding="utf-8", errors="replace")
                    out = stdout_log.read_text(encoding="utf-8", errors="replace")
                    return f"{err}\n{out}"

                run_counter = 0

                def _start_and_wait_ready() -> tuple[subprocess.Popen[bytes], Path, Path]:
                    nonlocal run_counter
                    run_counter += 1
                    stdout_log = logs_dir / f"ctrl_{run_counter}.stdout.log"
                    stderr_log = logs_dir / f"ctrl_{run_counter}.stderr.log"
                    _drain()
                    with stdout_log.open("wb") as out_fh, stderr_log.open("wb") as err_fh:
                        proc = subprocess.Popen(
                            [sys.executable, "-c", _CONTINUITY_HARNESS],
                            env=base_env,
                            stdout=out_fh,
                            stderr=err_fh,
                        )
                    deadline = time.monotonic() + 15.0
                    seen: list[bytes] = []
                    while time.monotonic() < deadline:
                        try:
                            data = sock.recv(1024)
                        except TimeoutError:
                            if proc.poll() is not None:
                                raise AssertionError(
                                    f"Controller exited early ({proc.returncode}): "
                                    f"{_format_logs(stdout_log, stderr_log)}"
                                ) from None
                            continue
                        seen.append(data)
                        if data == b"READY=1":
                            return proc, stdout_log, stderr_log
                    proc.kill()
                    proc.wait(timeout=5.0)
                    raise AssertionError(
                        f"Timed out waiting for READY=1; seen={seen}\n"
                        f"{_format_logs(stdout_log, stderr_log)}"
                    )

                def _wait_for_files() -> None:
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if cfg_file.is_file() and birdnet_marker.is_file():
                            return
                        time.sleep(0.05)
                    raise AssertionError("Controller did not write config and worker marker")

                # 1. Boot Controller #1 -> writes config (rev 1) and birdnet.enabled.
                p1, out1, err1 = _start_and_wait_ready()
                try:
                    _wait_for_files()
                    # Wait for at least one main-loop reconcile cycle.
                    time.sleep(0.3)
                    cfg_bytes = cfg_file.read_bytes()
                    cfg_stat = cfg_file.stat()
                    marker_bytes = birdnet_marker.read_bytes()
                    marker_stat = birdnet_marker.stat()
                    assert json.loads(cfg_bytes)["revision"] == 1

                    # 2. Clean SIGTERM stop leaves both files untouched on disk.
                    p1.send_signal(signal.SIGTERM)
                    p1.wait(timeout=10.0)
                    assert p1.returncode == 0, _format_logs(out1, err1)
                finally:
                    if p1.poll() is None:
                        p1.kill()
                        p1.wait(timeout=5.0)

                assert cfg_file.read_bytes() == cfg_bytes
                assert cfg_file.stat().st_ino == cfg_stat.st_ino
                assert cfg_file.stat().st_mtime_ns == cfg_stat.st_mtime_ns
                assert birdnet_marker.read_bytes() == marker_bytes
                assert birdnet_marker.stat().st_ino == marker_stat.st_ino

                # 3. Boot Controller #2 (restart) -> adopts files without rewriting, then SIGKILL.
                p2, _out2, _err2 = _start_and_wait_ready()
                try:
                    time.sleep(0.3)
                    assert cfg_file.read_bytes() == cfg_bytes
                    assert cfg_file.stat().st_ino == cfg_stat.st_ino
                    assert cfg_file.stat().st_mtime_ns == cfg_stat.st_mtime_ns
                    assert birdnet_marker.read_bytes() == marker_bytes
                    assert birdnet_marker.stat().st_ino == marker_stat.st_ino

                    # Abrupt SIGKILL must leave config and marker intact on disk.
                    p2.kill()
                    p2.wait(timeout=5.0)
                    assert p2.returncode == -signal.SIGKILL
                finally:
                    if p2.poll() is None:
                        p2.kill()
                        p2.wait(timeout=5.0)

                assert cfg_file.read_bytes() == cfg_bytes
                assert cfg_file.stat().st_ino == cfg_stat.st_ino
                assert cfg_file.stat().st_mtime_ns == cfg_stat.st_mtime_ns
                assert birdnet_marker.read_bytes() == marker_bytes
                assert birdnet_marker.stat().st_ino == marker_stat.st_ino

                # 4. Boot Controller #3 after SIGKILL -> adopts without rewrite, exits cleanly.
                p3, out3, err3 = _start_and_wait_ready()
                try:
                    time.sleep(0.3)
                    assert cfg_file.read_bytes() == cfg_bytes
                    assert cfg_file.stat().st_ino == cfg_stat.st_ino
                    assert cfg_file.stat().st_mtime_ns == cfg_stat.st_mtime_ns
                    assert json.loads(cfg_file.read_text(encoding="utf-8"))["revision"] == 1
                    assert birdnet_marker.read_bytes() == marker_bytes
                    assert birdnet_marker.stat().st_ino == marker_stat.st_ino

                    p3.send_signal(signal.SIGTERM)
                    p3.wait(timeout=10.0)
                    assert p3.returncode == 0, _format_logs(out3, err3)
                finally:
                    if p3.poll() is None:
                        p3.kill()
                        p3.wait(timeout=5.0)
