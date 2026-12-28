"""System test: scan errors, refused DB, and Controller restarts stop no native Recorder.

Runs the Controller's full ``NativeReconciliationLoop`` (and real
``python -m silvasonic.controller`` subprocesses across ``SIGTERM``, ``SIGKILL``,
and a refused SQLite database) alongside a real native ``silvasonic-recorder``
process with a synthetic sysfs root and mock source. No Podman daemon is required.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from silvasonic.controller.device_scanner import DeviceScanner, UsbInfo
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.seeder import ConfigSeeder, ModuleSeeder, ProfileBootstrapper
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.session import (
    create_station_engine,
    override_engine,
    reset_engine,
)
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ._system_helpers import wait_until
from .conftest import (
    TEST_RUN_ID,
    HwMicConfig,
    require_primary_mic,
    seed_primary_profile,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
]

REPO_ROOT = Path(__file__).resolve().parents[2]
CARD_INDEX = 7
#: Short, so that the test can wait it out: a microphone missing from a
#: readable card list for this long is marked disconnected.
GRACE_PERIOD_S = 1.0

# Boots ``python -m silvasonic.controller`` in a real subprocess whose
# DeviceScanner reads the test's synthetic ``/proc/asound/cards`` file and
# returns the matching synthetic UsbInfo from env vars.
_CONTROLLER_SUBPROCESS_HARNESS = """
import os, runpy
from pathlib import Path
import silvasonic.controller.device_scanner as ds

_CARDS = Path(os.environ["TEST_CARDS_PATH"])
_USB = ds.UsbInfo(
    vendor_id=os.environ["TEST_USB_VID"],
    product_id=os.environ["TEST_USB_PID"],
    serial=os.environ["TEST_USB_SERIAL"],
    bus_path=os.environ["TEST_USB_BUS_PATH"],
)
_ORIG_INIT = ds.DeviceScanner.__init__

def _patched_init(self, cards_path=None):
    _ORIG_INIT(self, cards_path=_CARDS if cards_path is None else cards_path)

ds.DeviceScanner.__init__ = _patched_init
ds._get_usb_info_for_card = lambda _index: _USB
runpy.run_module("silvasonic.controller", run_name="__main__")
"""


def _cards_with(mic: HwMicConfig) -> str:
    """A ``/proc/asound/cards`` that lists one USB microphone."""
    return (
        f" {CARD_INDEX} [r4             ]: USB-Audio - {mic.alsa_contains} test card\n"
        f"                      {mic.name} at usb-0000:00:14.0-3, high speed\n"
    )


NO_CARDS = "--- no soundcards ---\n"


@pytest.fixture
async def station(tmp_path: Path) -> AsyncIterator[tuple[Path, async_sessionmaker[AsyncSession]]]:
    """A database and data root of this test's own behind ``get_session``."""
    data_root = tmp_path / "data"
    (data_root / "database").mkdir(parents=True)

    engine = create_station_engine(data_root / "database" / "silvasonic.db")
    override_engine(engine)
    try:
        yield data_root, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        reset_engine()
        await engine.dispose()


async def _microphones(
    factory: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str]]:
    """Connection state, enrollment state and hardware id of every microphone."""
    async with factory() as session:
        rows = (await session.execute(select(Microphone))).scalars().all()
        return [(m.connection_state, m.enrollment_state, m.hardware_id) for m in rows]


def _events(logs: Sequence[Mapping[str, object]]) -> list[object]:
    return [entry["event"] for entry in logs]


@pytest.mark.timeout(120)
class TestScanErrorRecovery:
    """Step 1 of a reconcile cycle against a card list that turns unreadable."""

    async def test_unreadable_card_list_preserves_config_and_keeps_native_recorder_recording(
        self,
        tmp_path: Path,
        station: tuple[Path, async_sessionmaker[AsyncSession]],
        native_recorder: Callable[..., NativeRecorderProcess],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Readable, unreadable, readable again, then empty.

        1. The card list names a microphone: Controller enrolls it and writes
           ``<data_root>/config/recorder/<id>.json``; the native Recorder
           transitions from ``standby/no_config`` to ``recording``.
        2. The card list disappears: the config file stays untouched past the
           grace period, the microphone stays connected, and the native
           Recorder keeps recording without interruption.
        3. The card list returns: ``reconciler.device_scan_recovered``, config
           file stays at ``revision=1``, and the Recorder stays in the same run.
        4. The card list is readable and empty: after the grace period the
           microphone is marked disconnected, the Controller removes the config
           file, and the native Recorder transitions cleanly to ``standby``.
        """
        mic = require_primary_mic()
        data_root, factory = station
        runtime_root = tmp_path / "runtime"
        sysfs_root = tmp_path / "sysfs"

        serial = f"SCAN{TEST_RUN_ID.upper()}"
        instance_id = f"{mic.vid}-{mic.pid}-{serial}"
        usb = UsbInfo(
            vendor_id=mic.vid,
            product_id=mic.pid,
            serial=serial,
            bus_path="1-3",
        )
        monkeypatch.setattr(
            "silvasonic.controller.device_scanner._get_usb_info_for_card",
            lambda _index: usb,
        )

        async with factory() as session:
            await ConfigSeeder(defaults_path=seed_test_defaults(tmp_path)).seed(session)
            await ProfileBootstrapper(profiles_dir=seed_primary_profile(tmp_path)).seed(session)
            await ModuleSeeder().seed(session)
            await session.commit()

        cards = tmp_path / "cards"
        cards.write_text(_cards_with(mic), encoding="utf-8")

        config_store = RecorderConfigStore(
            data_root / "config" / "recorder",
            recorder_dir=data_root / "recorder",
        )
        health_monitor = RecorderHealthMonitor(runtime_root)
        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            recorder_config_store=config_store,
            recorder_health=health_monitor,
            worker_markers_dir=data_root / "config" / "modules",
            runtime_path=runtime_root,
            device_scanner=DeviceScanner(cards_path=cards),
            profile_matcher=ProfileMatcher(),
            interval=1.0,
            grace_period_s=GRACE_PERIOD_S,
        )
        loop.set_health(health)

        # Start native Recorder in standby (no config file yet, as udev+systemd starts it).
        recorder = native_recorder(
            instance_id=instance_id,
            workspace_name="pending",
            data_root=data_root,
            runtime_root=runtime_root,
            sysfs_root=sysfs_root,
            card_index=CARD_INDEX,
            vendor_id=mic.vid,
            product_id=mic.pid,
            serial=serial,
            bus_path="1-3",
            write_config=False,
            fast_mock=True,
        )
        recorder.wait_for_state("standby", reason="no_config", timeout=15.0)

        def scan_health() -> dict[str, Any]:
            component: dict[str, Any] = health.get_status()["components"]["device_scan"]
            return component

        # 1. Readable: scan, match, enroll, write config file -> native Recorder starts recording.
        await loop._reconcile_once()
        connected = [("connected", "enrolled", instance_id)]
        assert await _microphones(factory) == connected
        cfg_path = data_root / "config" / "recorder" / f"{instance_id}.json"
        assert cfg_path.is_file(), "Controller did not write Recorder config file"
        cfg_before = cfg_path.read_text(encoding="utf-8")
        assert scan_health()["healthy"] is True

        rec_beat = recorder.wait_for_state("recording", timeout=15.0)
        assert rec_beat.recorder is not None
        first_start_count = rec_beat.recorder.start_count

        # 2. Unreadable: config file stays untouched past grace period; Recorder keeps recording.
        cards.unlink()
        with capture_logs() as logs:
            await loop._reconcile_once()
            time.sleep(GRACE_PERIOD_S + 0.5)
            await loop._reconcile_once()
        assert cfg_path.is_file(), "Controller removed config file during scan failure"
        assert cfg_path.read_text(encoding="utf-8") == cfg_before
        assert await _microphones(factory) == connected
        assert _events(logs).count("reconciler.device_scan_failed") == 1
        assert scan_health()["healthy"] is False
        assert "no Recorder stopped" in str(scan_health()["details"])
        assert recorder.is_running
        still_recording = recorder.read_status()
        assert still_recording is not None and still_recording.recorder is not None
        assert still_recording.recorder.state == "recording"
        assert still_recording.recorder.start_count == first_start_count

        # 3. Readable again: recovery logged once, config unchanged, same recording run kept.
        cards.write_text(_cards_with(mic), encoding="utf-8")
        with capture_logs() as logs:
            await loop._reconcile_once()
        assert _events(logs).count("reconciler.device_scan_recovered") == 1
        assert cfg_path.read_text(encoding="utf-8") == cfg_before
        assert await _microphones(factory) == connected
        assert scan_health() == {
            "healthy": True,
            "details": "ok",
            "required": False,
            "state": "running",
        }
        assert recorder.is_running

        # 4. Readable and empty: after grace period, microphone disconnected & config removed.
        cards.write_text(NO_CARDS, encoding="utf-8")
        await loop._reconcile_once()
        time.sleep(GRACE_PERIOD_S + 0.5)
        with capture_logs() as logs:
            await loop._reconcile_once()
        assert "reconciler.device_disconnected" in _events(logs)
        assert [state for state, _, _ in await _microphones(factory)] == ["disconnected"]
        assert not cfg_path.exists(), "Controller left config file behind for unplugged microphone"

        # Native Recorder observes config removal and returns to standby cleanly.
        standby_beat = recorder.wait_for_state("standby", reason="no_config", timeout=15.0)
        assert standby_beat.recorder is not None
        assert standby_beat.recorder.state == "standby"
        wait_until("Recorder still alive in standby", lambda: recorder.is_running, timeout=2.0)
        assert recorder.stop(timeout=15.0) == 0

    def test_refused_database_and_controller_restart_keep_native_recorder_recording(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Real Controller SIGTERM, SIGKILL, restart, and refused DB never interrupt a Recorder.

        Runs real ``python -m silvasonic.controller`` subprocesses alongside a live
        native ``silvasonic-recorder`` process:
        1. Controller #1 seeds SQLite, writes ``<id>.json`` (rev 1) and
           ``birdnet.enabled``, and the live Recorder transitions to ``recording``.
        2. Controller #1 stops cleanly on ``SIGTERM``; config and marker stay
           untouched and the Recorder keeps recording with unchanged ``start_count``.
        3. Controller #2 restarts, adopts config without rewrite, and is killed
           abruptly with ``SIGKILL``; the live Recorder keeps recording uninterrupted.
        4. Controller #3 restarts after ``SIGKILL``, adopts config without rewrite,
           and stops cleanly on ``SIGTERM``; the Recorder keeps the same run.
        5. SQLite ``user_version`` advances ahead of ``SCHEMA_VERSION`` (refused DB);
           Controller #4 boots, logs ``database.schema_version_refused``, marks
           ``database`` unhealthy, leaves config and marker untouched, and the live
           Recorder keeps recording uninterrupted until stopped cleanly.
        """
        mic = require_primary_mic()
        data_root = tmp_path / "data"
        (data_root / "database").mkdir(parents=True)
        db_path = data_root / "database" / "silvasonic.db"
        runtime_root = tmp_path / "runtime"
        runtime_root.mkdir(parents=True)
        sysfs_root = tmp_path / "sysfs"
        logs_dir = tmp_path / "controller-logs"
        logs_dir.mkdir(parents=True)

        seed_config_dir = tmp_path / "seed-config"
        seed_config_dir.mkdir(parents=True)
        seed_test_defaults(seed_config_dir)
        seed_primary_profile(seed_config_dir)

        serial = f"CONT{TEST_RUN_ID.upper()}"
        instance_id = f"{mic.vid}-{mic.pid}-{serial}"
        cards = tmp_path / "cards"
        cards.write_text(_cards_with(mic), encoding="utf-8")

        cfg_path = data_root / "config" / "recorder" / f"{instance_id}.json"
        birdnet_marker = data_root / "config" / "modules" / "birdnet.enabled"
        controller_status_path = runtime_root / "controller" / "status.json"

        recorder = native_recorder(
            instance_id=instance_id,
            workspace_name="pending",
            data_root=data_root,
            runtime_root=runtime_root,
            sysfs_root=sysfs_root,
            card_index=CARD_INDEX,
            vendor_id=mic.vid,
            product_id=mic.pid,
            serial=serial,
            bus_path="1-4",
            write_config=False,
            fast_mock=True,
        )
        recorder.wait_for_state("standby", reason="no_config", timeout=15.0)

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
                        "SILVASONIC_DB_PATH": str(db_path),
                        "SILVASONIC_RUNTIME_PATH": str(runtime_root),
                        "SILVASONIC_CONFIG_DIR": str(seed_config_dir),
                        "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                        "SILVASONIC_RECONCILE_INTERVAL_S": "0.1",
                        "SILVASONIC_HEARTBEAT_INTERVAL_S": "0.2",
                        "SILVASONIC_CONTROLLER_MONITOR_POLL_INTERVAL_S": "0.2",
                        "NOTIFY_SOCKET": sock_path,
                        "TEST_CARDS_PATH": str(cards),
                        "TEST_USB_VID": mic.vid,
                        "TEST_USB_PID": mic.pid,
                        "TEST_USB_SERIAL": serial,
                        "TEST_USB_BUS_PATH": "1-4",
                    }
                )

                def _drain() -> None:
                    sock.setblocking(False)
                    try:
                        while True:
                            try:
                                sock.recv(1024)
                            except BlockingIOError:
                                break
                    finally:
                        sock.settimeout(0.2)

                def _read_logs(stdout_log: Path, stderr_log: Path) -> str:
                    err = stderr_log.read_text(encoding="utf-8", errors="replace")
                    out = stdout_log.read_text(encoding="utf-8", errors="replace")
                    return f"{err}\n{out}"

                run_idx = 0

                def _start_controller() -> tuple[subprocess.Popen[bytes], Path, Path]:
                    nonlocal run_idx
                    run_idx += 1
                    out_log = logs_dir / f"ctrl_{run_idx}.stdout.log"
                    err_log = logs_dir / f"ctrl_{run_idx}.stderr.log"
                    _drain()
                    with out_log.open("wb") as out_fh, err_log.open("wb") as err_fh:
                        proc = subprocess.Popen(
                            [sys.executable, "-c", _CONTROLLER_SUBPROCESS_HARNESS],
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
                                    f"Controller #{run_idx} exited early ({proc.returncode}): "
                                    f"{_read_logs(out_log, err_log)}"
                                ) from None
                            continue
                        seen.append(data)
                        if data == b"READY=1":
                            return proc, out_log, err_log
                    proc.kill()
                    proc.wait(timeout=5.0)
                    raise AssertionError(
                        f"Controller #{run_idx} timed out waiting for READY=1; seen={seen}\n"
                        f"{_read_logs(out_log, err_log)}"
                    )

                def _assert_untouched_and_recording(
                    cfg_bytes: bytes,
                    cfg_stat: os.stat_result,
                    marker_bytes: bytes,
                    marker_stat: os.stat_result,
                    expected_start_count: int,
                ) -> None:
                    assert cfg_path.is_file()
                    assert cfg_path.read_bytes() == cfg_bytes
                    assert cfg_path.stat().st_ino == cfg_stat.st_ino
                    assert cfg_path.stat().st_mtime_ns == cfg_stat.st_mtime_ns
                    assert birdnet_marker.is_file()
                    assert birdnet_marker.read_bytes() == marker_bytes
                    assert birdnet_marker.stat().st_ino == marker_stat.st_ino
                    assert recorder.is_running
                    beat = recorder.read_status()
                    assert beat is not None and beat.recorder is not None
                    assert beat.recorder.state == "recording"
                    assert beat.recorder.start_count == expected_start_count

                # 1. Controller #1 writes config & marker; live Recorder enters recording.
                p1, out1, err1 = _start_controller()
                try:
                    wait_until(
                        "Controller writes Recorder config and worker marker",
                        lambda: cfg_path.is_file() and birdnet_marker.is_file(),
                        timeout=15.0,
                    )
                    rec_beat = recorder.wait_for_state("recording", timeout=15.0)
                    assert rec_beat.recorder is not None
                    first_start_count = rec_beat.recorder.start_count

                    time.sleep(0.35)
                    cfg_bytes = cfg_path.read_bytes()
                    cfg_stat = cfg_path.stat()
                    marker_bytes = birdnet_marker.read_bytes()
                    marker_stat = birdnet_marker.stat()
                    assert json.loads(cfg_bytes)["revision"] == 1

                    # 2. Clean SIGTERM stop leaves Recorder recording uninterrupted.
                    p1.send_signal(signal.SIGTERM)
                    p1.wait(timeout=10.0)
                    assert p1.returncode == 0, _read_logs(out1, err1)
                finally:
                    if p1.poll() is None:
                        p1.kill()
                        p1.wait(timeout=5.0)

                _assert_untouched_and_recording(
                    cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                )

                # 3. Controller #2 restarts, adopts config, then dies abruptly via SIGKILL.
                p2, _out2, _err2 = _start_controller()
                try:
                    time.sleep(0.35)
                    _assert_untouched_and_recording(
                        cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                    )
                    p2.kill()
                    p2.wait(timeout=5.0)
                    assert p2.returncode == -signal.SIGKILL
                finally:
                    if p2.poll() is None:
                        p2.kill()
                        p2.wait(timeout=5.0)

                _assert_untouched_and_recording(
                    cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                )

                # 4. Controller #3 recovers after SIGKILL without rewriting config or interrupting.
                p3, out3, err3 = _start_controller()
                try:
                    time.sleep(0.35)
                    _assert_untouched_and_recording(
                        cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                    )
                    p3.send_signal(signal.SIGTERM)
                    p3.wait(timeout=10.0)
                    assert p3.returncode == 0, _read_logs(out3, err3)
                finally:
                    if p3.poll() is None:
                        p3.kill()
                        p3.wait(timeout=5.0)

                # 5. Database becomes refused (newer schema version): Controller #4 refuses it,
                #    marks database unhealthy, leaves config & marker intact, Recorder keeps going.
                raw = sqlite3.connect(db_path, isolation_level=None)
                try:
                    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
                finally:
                    raw.close()

                p4, out4, err4 = _start_controller()
                try:

                    def _db_marked_unhealthy() -> bool:
                        if not controller_status_path.is_file():
                            return False
                        try:
                            beat = HeartbeatPayload.model_validate_json(
                                controller_status_path.read_text(encoding="utf-8")
                            )
                        except Exception:
                            return False
                        db_comp = beat.health.get("components", {}).get("database", {})
                        return db_comp.get("healthy") is False

                    wait_until(
                        "Controller #4 marks refused database unhealthy",
                        _db_marked_unhealthy,
                        timeout=10.0,
                    )
                    time.sleep(0.35)
                    _assert_untouched_and_recording(
                        cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                    )

                    p4.send_signal(signal.SIGTERM)
                    p4.wait(timeout=10.0)
                    assert p4.returncode == 0, _read_logs(out4, err4)
                finally:
                    if p4.poll() is None:
                        p4.kill()
                        p4.wait(timeout=5.0)

                assert "database.schema_version_refused" in _read_logs(out4, err4)
                _assert_untouched_and_recording(
                    cfg_bytes, cfg_stat, marker_bytes, marker_stat, first_start_count
                )

        assert recorder.stop(timeout=15.0) == 0
