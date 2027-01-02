"""A read error of the hardware scan never removes a Recorder config file (native_reconciler.py).

A card list that cannot be read is unknown, not empty: nothing is written to
the database, so the desired Recorders of the last good scan stay desired,
orphan config-file removal is paused (``remove_orphans=False``), and worker
markers are reconciled as always.  A card whose identity cannot be read may be
any connected microphone: while one is unknown, no microphone is marked
disconnected and no new one is created.  Each state is logged when it changes
(damped when it flips) and shown in the optional ``device_scan`` health
component.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.native_reconciler import (
    SCAN_QUIET_S,
    MicrophoneStateEvaluator,
    NativeReconciliationLoop,
)
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_markers import WORKER_MODULES
from silvasonic.core.database.models.system import Module
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from structlog.testing import capture_logs

MIC_ID = "0869-0389-00000000034F"
OTHER_ID = "16d0-0b40-ABC"
UNREADABLE = DeviceScanError("/proc/asound/cards: permission denied")


def _recorder_cfg(instance_id: str, workspace_name: str) -> RecorderConfig:
    return RecorderConfig(
        contract_version=1,
        revision=1,
        instance_id=instance_id,
        profile_slug="ultramic_384_evo",
        workspace_name=workspace_name,
        device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:2,0"),
        audio=RecorderAudioConfig(sample_rate_hz=384_000, channels=1, sample_format="S16LE"),
        output_format="flac",
    )


RECORDER_CFG = _recorder_cfg(MIC_ID, "ultramic-384-evo-034f")
OTHER_CFG = _recorder_cfg(OTHER_ID, "other-abc")

DEVICE = DeviceInfo(
    alsa_card_index=2,
    alsa_name="UltraMic 384K",
    alsa_device="hw:2,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="00000000034F",
    usb_bus_path="1-2",
)


class _Evaluator(MicrophoneStateEvaluator):
    def __init__(self, items: list[RecorderConfig]) -> None:
        super().__init__()
        self.items = items
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[RecorderConfig]:
        return list(self.items)


class _Clock:
    """Stands in for the ``time`` module in native_reconciler.py: a monotonic clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@contextmanager
def _database(
    microphone: MagicMock, *, enabled_workers: list[str] | None = None
) -> Generator[AsyncMock]:
    """A session returning ``microphone`` for connected-mic queries and worker module rows."""
    session = AsyncMock()
    enabled_set = set(enabled_workers or [])

    async def fake_execute(stmt: Any) -> MagicMock:
        res = MagicMock()
        if "modules" in str(stmt):
            res.scalars.return_value.all.return_value = [
                Module(id=w, enabled=(w in enabled_set)) for w in WORKER_MODULES
            ]
        else:
            res.scalars.return_value.all.return_value = [microphone]
        return res

    session.execute = AsyncMock(side_effect=fake_execute)
    with (
        patch("silvasonic.controller.native_reconciler.get_session") as get_session,
        patch(
            "silvasonic.controller.native_reconciler.upsert_microphone",
            new=AsyncMock(return_value=MagicMock(profile_slug=None)),
        ),
    ):
        get_session.return_value.__aenter__ = AsyncMock(return_value=session)
        get_session.return_value.__aexit__ = AsyncMock()
        yield session
    assert microphone.connection_state == "connected", "no microphone marked disconnected"


def _loop(
    scans: list[ScanResult | DeviceScanError] | Callable[[], ScanResult],
    tmp_path: Path,
    *,
    recorders: list[RecorderConfig] | None = None,
) -> NativeReconciliationLoop:
    """A native loop whose scanner returns or raises ``scans`` in turn."""
    scanner = MagicMock()
    scanner.scan.side_effect = scans
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    return NativeReconciliationLoop(
        device_scanner=scanner,
        hardware_evaluator=_Evaluator([RECORDER_CFG] if recorders is None else recorders),
        recorder_config_dir=tmp_path / "config" / "recorder",
        recorder_dir=tmp_path / "recorder",
        worker_markers_dir=tmp_path / "config" / "modules",
        runtime_path=runtime,
        interval=1.0,
        grace_period_s=0.0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnreadableCardList:
    async def test_the_recorder_config_stays_and_the_worker_marker_syncs(
        self, tmp_path: Path
    ) -> None:
        """The scan fails every cycle: Recorder config stays written, worker marker synced."""
        config_dir = tmp_path / "config" / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        loop = _loop([UNREADABLE] * 3, tmp_path)
        loop._missing_microphones[MIC_ID] = 0.0  # missing long past the grace period
        health = HealthMonitor()
        loop.set_health(health)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone, enabled_workers=["birdnet"]), capture_logs() as logs:
            for _ in range(3):
                await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert (markers_dir / "birdnet.enabled").is_file()
        assert not (markers_dir / "bats.enabled").exists()
        assert loop._failed_cycles == 0
        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1, "logged once, not per cycle"
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert "no Recorder stopped" in component["details"]
        assert component["required"] is False

    async def test_orphan_recorder_config_is_not_removed_while_scan_fails(
        self, tmp_path: Path
    ) -> None:
        """Without a card list no orphan config file is deleted; once readable, it is."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(RECORDER_CFG)
        store.write_if_changed(OTHER_CFG)

        loop = _loop([UNREADABLE, UNREADABLE, ScanResult(devices=[DEVICE])], tmp_path)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone):
            await loop._run_cycle_once()
            await loop._run_cycle_once()
            assert (config_dir / f"{MIC_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()

            # Once the card list is readable again, the orphan config file is removed.
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert not (config_dir / f"{OTHER_ID}.json").exists()

    async def test_readable_again_is_logged_once_and_clears_the_health(
        self, tmp_path: Path
    ) -> None:
        good = ScanResult(devices=[DEVICE])
        loop = _loop([UNREADABLE, UNREADABLE, good, good], tmp_path)
        health = HealthMonitor()
        loop.set_health(health)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone), capture_logs() as logs:
            for _ in range(4):
                await loop._run_cycle_once()

        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1
        assert events.count("reconciler.device_scan_recovered") == 1
        assert health.get_status()["components"]["device_scan"] == {
            "healthy": True,
            "details": "ok",
            "required": False,
            "state": "running",
        }

    async def test_a_scan_that_flips_every_cycle_logs_at_powers_of_two(
        self, tmp_path: Path
    ) -> None:
        """Changes 1, 2, 4, 8 are logged; after a quiet period the next one is again."""
        clock = _Clock()
        loop = _loop([UNREADABLE, ScanResult(devices=[DEVICE])] * 5, tmp_path)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with (
            patch("silvasonic.controller.native_reconciler.time", new=clock),
            _database(microphone),
            capture_logs() as logs,
        ):
            for _ in range(8):
                clock.now += 1
                await loop._run_cycle_once()
            clock.now += SCAN_QUIET_S
            await loop._run_cycle_once()

        changes = [
            (e["event"], e["changes"])
            for e in logs
            if e["event"] in ("reconciler.device_scan_failed", "reconciler.device_scan_recovered")
        ]
        assert changes == [
            ("reconciler.device_scan_failed", 1),
            ("reconciler.device_scan_recovered", 2),
            ("reconciler.device_scan_recovered", 4),
            ("reconciler.device_scan_recovered", 8),
            ("reconciler.device_scan_failed", 1),
        ]


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnknownCards:
    async def test_an_unknown_card_marks_no_microphone_disconnected(self, tmp_path: Path) -> None:
        """The cycle goes on; the Recorder config stays written and nothing is stopped."""
        unknown = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop([unknown] * 3, tmp_path)
        health = HealthMonitor()
        loop.set_health(health)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with (
            _database(microphone),
            patch("silvasonic.controller.native_reconciler.upsert_microphone") as upsert,
            capture_logs() as logs,
        ):
            for _ in range(3):
                await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert MIC_ID not in loop._missing_microphones, "no grace period runs on"
        upsert.assert_not_called()
        assert loop._failed_cycles == 0
        logged = [e for e in logs if e["event"] == "reconciler.cards_unknown"]
        assert len(logged) == 1, "logged once, not every cycle"
        assert logged[0]["unknown_cards"] == [2]
        assert logged[0]["errors"] == {2: "card2: USB device went away"}
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert component["details"] == "cards not identified: [2]"

    async def test_unknown_cards_preserves_orphan_config_until_known_again(
        self, tmp_path: Path
    ) -> None:
        """L2 / K-01: unknown_cards pauses orphan config removal until card is known again."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(RECORDER_CFG)
        store.write_if_changed(OTHER_CFG)

        unknown = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        loop = _loop([unknown, unknown, ScanResult(devices=[DEVICE])], tmp_path)
        health = HealthMonitor()
        loop.set_health(health)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone):
            await loop._run_cycle_once()
            await loop._run_cycle_once()
            assert (config_dir / f"{MIC_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()
            rec_held = health.get_status()["components"]["recorders"]
            assert rec_held["healthy"] is False
            assert "changes held: unidentified card 2" in rec_held["details"]

            # Once no card is unknown, the disabled/unlisted mic's config is removed.
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert not (config_dir / f"{OTHER_ID}.json").exists()
        assert "changes held" not in health.get_status()["components"]["recorders"]["details"]

    @pytest.mark.parametrize("fault", ["scan_error", "unknown_cards"])
    async def test_scan_fault_never_overwrites_existing_recorder_config(
        self, fault: str, tmp_path: Path
    ) -> None:
        """M1 / L2 / K-01: existing configs stay untouched on scan fault."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(RECORDER_CFG)
        cfg_path = config_dir / f"{MIC_ID}.json"
        before_bytes = cfg_path.read_bytes()
        before_ino = cfg_path.stat().st_ino

        changed_cfg = RECORDER_CFG.model_copy(
            update={"processing": RECORDER_CFG.processing.model_copy(update={"gain_db": 15.0})}
        )
        fault_outcome: DeviceScanError | ScanResult = (
            UNREADABLE
            if fault == "scan_error"
            else ScanResult(devices=[], unknown_cards=[2], errors={2: "card2: vanished"})
        )
        loop = _loop(
            [fault_outcome, ScanResult(devices=[DEVICE])], tmp_path, recorders=[changed_cfg]
        )
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone):
            await loop._run_cycle_once()
            assert cfg_path.read_bytes() == before_bytes
            assert cfg_path.stat().st_ino == before_ino
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["revision"] == 1

            await loop._run_cycle_once()
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert updated["revision"] == 2
            assert updated["processing"]["gain_db"] == 15.0


@pytest.mark.unit
@pytest.mark.asyncio
class TestNoSoundCardAtAllR9:
    """R9: no /proc/asound without sysfs cards is healthy and quiet; grace period holds."""

    async def test_no_sound_card_is_healthy_and_logs_no_warning_or_error(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.controller.device_scanner import DeviceScanner

        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)
        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_Evaluator([]),
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=runtime,
            interval=1.0,
            grace_period_s=3.0,
        )
        health = HealthMonitor()
        loop.set_health(health)

        session = AsyncMock()

        async def fake_execute(stmt: Any) -> MagicMock:
            res = MagicMock()
            if "modules" in str(stmt):
                res.scalars.return_value.all.return_value = [
                    Module(id=w, enabled=False) for w in WORKER_MODULES
                ]
            else:
                res.scalars.return_value.all.return_value = []
            return res

        session.execute = AsyncMock(side_effect=fake_execute)
        with (
            patch("silvasonic.controller.native_reconciler.get_session") as get_session,
            capture_logs() as logs,
        ):
            get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            get_session.return_value.__aexit__ = AsyncMock()
            await loop._run_cycle_once()

        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is True
        assert component["details"] == "ok"
        warn_or_err = [e for e in logs if e.get("log_level") in ("warning", "error", "critical")]
        assert warn_or_err == [], f"unexpected warnings/errors: {warn_or_err}"

    async def test_running_recorder_not_stopped_by_single_empty_reading(
        self, tmp_path: Path
    ) -> None:
        """R9: one absent-/proc/asound reading starts grace period and stops no Recorder."""
        from silvasonic.controller.device_scanner import DeviceScanner

        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)
        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(RECORDER_CFG)
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        clock = _Clock()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_Evaluator([RECORDER_CFG]),
            recorder_config_dir=config_dir,
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=runtime,
            interval=1.0,
            grace_period_s=3.0,
        )
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with (
            patch("silvasonic.controller.native_reconciler.time", new=clock),
            _database(microphone),
        ):
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert MIC_ID in loop._missing_microphones
        assert microphone.connection_state == "connected"

    async def test_absent_asound_with_sysfs_card_is_scan_error_and_stops_no_recorder(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.controller.device_scanner import DeviceScanner

        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        (sys_sound / "card0").mkdir(parents=True)
        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(RECORDER_CFG)
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_Evaluator([RECORDER_CFG]),
            recorder_config_dir=config_dir,
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=runtime,
            interval=1.0,
            grace_period_s=0.0,
        )
        health = HealthMonitor()
        loop.set_health(health)
        microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")

        with _database(microphone):
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert "no Recorder stopped" in component["details"]

    async def test_native_service_initial_scan_quiet_without_sound_cards(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.controller.device_scanner import DeviceScanner
        from silvasonic.controller.native_service import NativeControllerService

        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)
        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        session = AsyncMock()

        async def fake_execute(stmt: Any) -> MagicMock:
            res = MagicMock()
            if "modules" in str(stmt):
                res.scalars.return_value.all.return_value = [
                    Module(id=w, enabled=False) for w in WORKER_MODULES
                ]
            else:
                res.scalars.return_value.all.return_value = []
            return res

        session.execute = AsyncMock(side_effect=fake_execute)

        with (
            patch(
                "silvasonic.controller.native_service.run_all_seeders",
                new=AsyncMock(return_value=[]),
            ),
            patch("silvasonic.controller.native_service.get_session_factory"),
            patch("silvasonic.controller.native_reconciler.get_session") as get_session,
            patch(
                "silvasonic.controller.native_service.recorder_config_dir",
                return_value=tmp_path / "config" / "recorder",
            ),
            patch(
                "silvasonic.controller.native_service.recorder_dir",
                return_value=tmp_path / "recorder",
            ),
            patch(
                "silvasonic.controller.native_service.worker_markers_dir",
                return_value=tmp_path / "config" / "modules",
            ),
            patch(
                "silvasonic.controller.native_service.data_root",
                return_value=tmp_path,
            ),
            capture_logs() as logs,
        ):
            get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            get_session.return_value.__aexit__ = AsyncMock()
            svc = NativeControllerService(device_scanner=scanner)
            await svc.load_config()

        warn_or_err = [e for e in logs if e.get("log_level") in ("warning", "error", "critical")]
        assert warn_or_err == [], f"unexpected warnings/errors: {warn_or_err}"
        assert any(
            e.get("event") == "controller.initial_scan" and e.get("devices_found") == 0
            for e in logs
        )
