"""System test: scan errors, refused DB, and Controller restarts stop no native Recorder.

Runs the Controller's full ``NativeReconciliationLoop`` (real ``DeviceScanner``
on a cards file, real ``ProfileMatcher``, real ``MicrophoneStateEvaluator``,
real ``RecorderConfigStore``, and real ``RecorderHealthMonitor``) against its
own SQLite database alongside a real native ``silvasonic-recorder`` process
with a synthetic sysfs root and mock source. No Podman daemon is required.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from silvasonic.controller.device_scanner import DeviceScanner, UsbInfo
from silvasonic.controller.native_reconciler import CycleAbortedError, NativeReconciliationLoop
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.seeder import ConfigSeeder, ModuleSeeder, ProfileBootstrapper
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.session import (
    SCHEMA_HEALTH_COMPONENT,
    create_station_engine,
    override_engine,
    reset_engine,
)
from silvasonic.core.health import HealthMonitor, report_condition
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

CARD_INDEX = 7
#: Short, so that the test can wait it out: a microphone missing from a
#: readable card list for this long is marked disconnected.
GRACE_PERIOD_S = 1.0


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
        assert scan_health() == {"healthy": True, "details": "ok", "required": False}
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

    async def test_refused_database_and_controller_restart_keep_native_recorder_recording(
        self,
        tmp_path: Path,
        station: tuple[Path, async_sessionmaker[AsyncSession]],
        native_recorder: Callable[..., NativeRecorderProcess],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A refused DB and a fresh Controller restart never interrupt a running Recorder."""
        mic = require_primary_mic()
        data_root, factory = station
        db_path = data_root / "database" / "silvasonic.db"
        runtime_root = tmp_path / "runtime"
        sysfs_root = tmp_path / "sysfs"

        serial = f"CONT{TEST_RUN_ID.upper()}"
        instance_id = f"{mic.vid}-{mic.pid}-{serial}"
        usb = UsbInfo(vendor_id=mic.vid, product_id=mic.pid, serial=serial, bus_path="1-4")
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

        def _make_loop() -> NativeReconciliationLoop:
            return NativeReconciliationLoop(
                recorder_config_dir=data_root / "config" / "recorder",
                recorder_dir=data_root / "recorder",
                worker_markers_dir=data_root / "config" / "modules",
                runtime_path=runtime_root,
                device_scanner=DeviceScanner(cards_path=cards),
                profile_matcher=ProfileMatcher(),
                interval=1.0,
                grace_period_s=GRACE_PERIOD_S,
            )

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

        # 1. Controller reconciles -> writes config -> Recorder starts recording.
        loop1 = _make_loop()
        await loop1._reconcile_once()
        cfg_path = data_root / "config" / "recorder" / f"{instance_id}.json"
        assert cfg_path.is_file()
        cfg_bytes = cfg_path.read_bytes()
        cfg_ino = cfg_path.stat().st_ino
        rec_beat = recorder.wait_for_state("recording", timeout=15.0)
        assert rec_beat.recorder is not None
        first_start_count = rec_beat.recorder.start_count

        # 2. Fresh Controller instance (restart) adopts config without rewrite; Recorder untouched.
        loop2 = _make_loop()
        await loop2._reconcile_once()
        assert cfg_path.read_bytes() == cfg_bytes
        assert cfg_path.stat().st_ino == cfg_ino
        still = recorder.read_status()
        assert still is not None and still.recorder is not None
        assert still.recorder.state == "recording"
        assert still.recorder.start_count == first_start_count

        # 3. Database becomes refused (newer schema version): Controller aborts cycle,
        #    config file stays untouched, and Recorder keeps recording uninterrupted.
        raw = sqlite3.connect(db_path, isolation_level=None)
        try:
            raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        finally:
            raw.close()

        refused_engine = create_station_engine(db_path)
        override_engine(refused_engine)
        try:
            with pytest.raises(CycleAbortedError):
                await loop2._reconcile_once()
        finally:
            await refused_engine.dispose()
            report_condition(SCHEMA_HEALTH_COMPONENT, None)

        assert cfg_path.is_file()
        assert cfg_path.read_bytes() == cfg_bytes
        assert cfg_path.stat().st_ino == cfg_ino
        assert recorder.is_running
        after_refusal = recorder.read_status()
        assert after_refusal is not None and after_refusal.recorder is not None
        assert after_refusal.recorder.state == "recording"
        assert after_refusal.recorder.start_count == first_start_count
        assert recorder.stop(timeout=15.0) == 0
