"""Integration tests: Controller config-file lever and status-file health (rc2 R1).

Exercises real SQLite DB, DeviceScanner, ProfileMatcher, MicrophoneStateEvaluator,
RecorderConfigStore, RecorderHealthMonitor, and ReconciliationLoop with a fake
ContainerManager asserting zero Podman calls for any Recorder.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone, SettingsSection
from silvasonic.core.database.session import get_session
from silvasonic.core.health import HealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus
from sqlalchemy import select

MIC_A = DeviceInfo(
    alsa_card_index=1,
    alsa_name="UltraMic 384K",
    alsa_device="hw:1,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="00000000CAFE",
    usb_bus_path="1-1.2",
)
MIC_B = DeviceInfo(
    alsa_card_index=2,
    alsa_name="RODE NT-USB",
    alsa_device="hw:2,0",
    usb_vendor_id="19f7",
    usb_product_id="0003",
    usb_serial=None,
    usb_bus_path="1-3.2",
)


class _FakeScanner(DeviceScanner):
    def __init__(self, devices: list[DeviceInfo]) -> None:
        self.devices = list(devices)

    def scan(self) -> ScanResult:
        return ScanResult(devices=list(self.devices))


class _NoWorkers(SystemWorkerEvaluator):
    async def evaluate(self, session: Any) -> list[Any]:
        return []


def _write_recording_status(runtime: Path, instance_id: str, *, revision: int = 1) -> Path:
    inst_dir = runtime / instance_id
    inst_dir.mkdir(parents=True, exist_ok=True)
    path = inst_dir / STATUS_FILE
    beat = HeartbeatPayload(
        service="recorder",
        instance_id=instance_id,
        timestamp=time.time(),
        health={"status": "ok", "live": True, "components": {}},
        activity="recording",
        meta={},
        interval_s=10.0,
        recorder=RecorderStatus(
            state="recording",
            start_count=1,
            frames_dropped=0,
            segments_promoted=5,
            config_revision=revision,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )
    path.write_text(beat.model_dump_json(), encoding="utf-8")
    return path


@pytest.mark.integration
class TestRecorderConfigLeverFlow:
    """End-to-end DB + scanner + reconciler → config files + status health without Podman."""

    async def test_two_mics_profile_change_disable_and_unplug_flow(
        self, tmp_path: Path, runtime_dir: Path
    ) -> None:
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await session.commit()

        config_dir = tmp_path / "workspace" / "config" / "recorder"
        scanner = _FakeScanner([MIC_A, MIC_B])
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=ProfileMatcher(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            grace_period_s=0.05,
        )
        loop.set_health(health)

        # 1. Both plugged microphones are enrolled and get two distinct config files.
        await loop._reconcile_once()

        file_a = config_dir / f"{MIC_A.stable_device_id}.json"
        file_b = config_dir / f"{MIC_B.stable_device_id}.json"
        assert file_a.is_file()
        assert file_b.is_file()

        cfg_a = RecorderConfig.model_validate_json(file_a.read_text(encoding="utf-8"))
        cfg_b = RecorderConfig.model_validate_json(file_b.read_text(encoding="utf-8"))
        assert cfg_a.revision == 1
        assert cfg_b.revision == 1
        assert cfg_a.instance_id == MIC_A.stable_device_id
        assert cfg_b.instance_id == MIC_B.stable_device_id
        assert cfg_a.device.kind == "usb_serial"
        assert cfg_b.device.kind == "usb_port"
        assert cfg_a.output_format == "flac"
        assert cfg_b.output_format == "flac"

        # Controller passed ZERO Recorder specs or containers to Podman.
        assert mgr.sync_state.call_args.args == ([], [])
        mgr.stop_and_remove.assert_not_called()

        # 2. Second cycle with unchanged state writes neither file.
        ino_a, ino_b = file_a.stat().st_ino, file_b.stat().st_ino
        with patch("silvasonic.controller.recorder_config.os.replace") as mock_replace:
            await loop._reconcile_once()
            mock_replace.assert_not_called()
        assert (file_a.stat().st_ino, file_b.stat().st_ino) == (ino_a, ino_b)

        # 3. Profile change updates only MIC_A and bumps revision to 2.
        async with get_session() as session:
            prof = await session.get(MicProfileDB, "ultramic_384_evo")
            assert prof is not None
            updated_cfg = dict(prof.config)
            updated_cfg["processing"] = {**updated_cfg.get("processing", {}), "gain_db": 6.0}
            prof.config = updated_cfg
            await session.commit()

        await loop._reconcile_once()
        cfg_a2 = RecorderConfig.model_validate_json(file_a.read_text(encoding="utf-8"))
        assert cfg_a2.revision == 2
        assert cfg_a2.processing.gain_db == 6.0
        assert file_b.stat().st_ino == ino_b

        # 4. Write fresh status files -> Controller health reports 2 recording.
        _write_recording_status(runtime_dir, MIC_A.stable_device_id, revision=2)
        _write_recording_status(runtime_dir, MIC_B.stable_device_id, revision=1)
        await loop._reconcile_once()
        assert health.get_status()["components"]["recorders"]["healthy"] is True
        assert "2 recording" in health.get_status()["components"]["recorders"]["details"]

        # 5. Disable MIC_A -> file_a removed, file_b untouched.
        async with get_session() as session:
            row_a = (
                await session.execute(
                    select(Microphone).where(Microphone.hardware_id == MIC_A.stable_device_id)
                )
            ).scalar_one()
            row_a.enabled = False
            await session.commit()

        await loop._reconcile_once()
        assert not file_a.exists()
        assert file_b.is_file()

        # 6. Unplug MIC_B -> stays during grace period, removed once grace expires.
        scanner.devices = []
        await loop._reconcile_once()
        assert file_b.is_file()

        time.sleep(0.08)
        await loop._reconcile_once()
        assert not file_b.exists()

        # Still zero Recorder specs or containers passed to Podman across the entire lifecycle.
        assert mgr.sync_state.call_args_list
        assert all(c.args == ([], []) for c in mgr.sync_state.call_args_list)
        mgr.stop_and_remove.assert_not_called()
        # No non-dot config files or stray temp files remain in config_dir.
        assert [p for p in config_dir.iterdir() if not p.name.startswith(".")] == []
        assert [p for p in config_dir.iterdir() if p.name.endswith(".tmp")] == []

    async def test_stale_malformed_and_missing_status_never_restart_or_remove_config(
        self, tmp_path: Path, runtime_dir: Path
    ) -> None:
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await session.commit()

        config_dir = tmp_path / "workspace" / "config" / "recorder"
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        mono_now = 100.0
        recorder_health = RecorderHealthMonitor(
            runtime_dir,
            freshness=Freshness(monotonic=lambda: mono_now),
        )
        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            device_scanner=_FakeScanner([MIC_A]),
            profile_matcher=ProfileMatcher(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            recorder_health=recorder_health,
            interval=1.0,
        )
        loop.set_health(health)

        # Missing status file
        await loop._reconcile_once()
        file_a = config_dir / f"{MIC_A.stable_device_id}.json"
        assert file_a.is_file()
        assert health.get_status()["components"]["recorders"]["healthy"] is False
        assert "missing" in health.get_status()["components"]["recorders"]["details"]

        # Malformed status file
        status_path = runtime_dir / MIC_A.stable_device_id / STATUS_FILE
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text("{corrupt", encoding="utf-8")
        await loop._reconcile_once()
        assert file_a.is_file()
        assert health.get_status()["components"]["recorders"]["healthy"] is False
        assert "malformed" in health.get_status()["components"]["recorders"]["details"]

        # Valid status file becomes healthy, then turns stale on the monotonic clock
        _write_recording_status(runtime_dir, MIC_A.stable_device_id)
        await loop._reconcile_once()
        assert health.get_status()["components"]["recorders"]["healthy"] is True

        mono_now += 40.0  # past 3 * 10 s TTL
        await loop._reconcile_once()
        assert file_a.is_file()
        assert health.get_status()["components"]["recorders"]["healthy"] is False
        assert "stale" in health.get_status()["components"]["recorders"]["details"]

        # Zero Recorder specs or containers passed to Podman across all unhealthy transitions.
        assert mgr.sync_state.call_args_list
        assert all(c.args == ([], []) for c in mgr.sync_state.call_args_list)
        mgr.stop_and_remove.assert_not_called()

    async def test_replug_reactivates_same_device_with_bumped_revision(
        self, tmp_path: Path, runtime_dir: Path
    ) -> None:
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await session.commit()

        config_dir = tmp_path / "workspace" / "config" / "recorder"
        scanner = _FakeScanner([MIC_A])
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=ProfileMatcher(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            grace_period_s=0.05,
        )

        # Plug in -> revision 1
        await loop._reconcile_once()
        file_a = config_dir / f"{MIC_A.stable_device_id}.json"
        assert RecorderConfig.model_validate_json(file_a.read_text()).revision == 1

        # Unplug -> grace expires -> removed
        scanner.devices = []
        await loop._reconcile_once()
        time.sleep(0.08)
        await loop._reconcile_once()
        assert not file_a.exists()

        # Replug -> file returns with revision 2
        scanner.devices = [MIC_A]
        await loop._reconcile_once()
        assert file_a.is_file()
        assert RecorderConfig.model_validate_json(file_a.read_text()).revision == 2

    async def test_auto_enrollment_disabled_keeps_pending_and_writes_no_config(
        self, tmp_path: Path, runtime_dir: Path
    ) -> None:
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await session.flush()
            rec = await session.get(SettingsSection, "recording")
            assert rec is not None
            rec.value = {**rec.value, "auto_enrollment": False}
            await session.commit()

        config_dir = tmp_path / "workspace" / "config" / "recorder"
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            device_scanner=_FakeScanner([MIC_A]),
            profile_matcher=ProfileMatcher(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        await loop._reconcile_once()

        async with get_session() as session:
            row = (
                await session.execute(
                    select(Microphone).where(Microphone.hardware_id == MIC_A.stable_device_id)
                )
            ).scalar_one()
            assert row.enrollment_state == "pending"
        assert not (config_dir / f"{MIC_A.stable_device_id}.json").exists()

    async def test_unknown_usb_device_gets_generic_fallback_and_writes_config(
        self, tmp_path: Path, runtime_dir: Path
    ) -> None:
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await session.commit()

        unknown = DeviceInfo(
            alsa_card_index=4,
            alsa_name="Generic USB Mic",
            alsa_device="hw:4,0",
            usb_vendor_id="1234",
            usb_product_id="abcd",
            usb_serial="UNKNOWN99",
            usb_bus_path="1-4",
        )
        config_dir = tmp_path / "workspace" / "config" / "recorder"
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            device_scanner=_FakeScanner([unknown]),
            profile_matcher=ProfileMatcher(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        await loop._reconcile_once()

        cfg_file = config_dir / f"{unknown.stable_device_id}.json"
        assert cfg_file.is_file()
        cfg = RecorderConfig.model_validate_json(cfg_file.read_text())
        assert cfg.profile_slug == "generic_usb"
        assert cfg.output_format == "flac"
