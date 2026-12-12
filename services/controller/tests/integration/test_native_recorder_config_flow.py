"""Integration tests: native Recorder config + worker marker flow against real SQLite (R2b)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.seeder import ConfigSeeder, ModuleSeeder, ProfileBootstrapper
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone, Module
from silvasonic.core.database.session import get_session
from silvasonic.core.health import HealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus
from sqlalchemy import select

pytestmark = [pytest.mark.integration]

MIC_A = DeviceInfo(
    alsa_card_index=1,
    alsa_name="UltraMic 384K",
    alsa_device="hw:1,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="TEST0001CAFE",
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
        super().__init__()
        self.devices = list(devices)

    def scan(self) -> ScanResult:
        return ScanResult(devices=list(self.devices))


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
            segments_promoted=2,
            config_revision=revision,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )
    path.write_text(beat.model_dump_json(), encoding="utf-8")
    return path


class TestNativeRecorderConfigAndMarkerFlow:
    """End-to-end SQLite scan -> match -> upsert -> recorder config + workspace + markers."""

    async def test_full_native_scan_config_workspace_and_worker_markers_flow(
        self, tmp_path: Path, runtime_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_root = tmp_path / "data-root"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.delenv("SILVASONIC_RECORDER_CONFIG_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_WORKER_MARKERS_DIR", raising=False)

        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await ModuleSeeder().seed(session)
            await session.commit()

        scanner = _FakeScanner([MIC_A, MIC_B])
        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=ProfileMatcher(),
            runtime_path=runtime_dir,
            interval=1.0,
            grace_period_s=0.05,
        )
        loop.set_health(health)

        # 1. Both mics enrolled -> config files AND workspace dirs created; birdnet marker created.
        await loop._reconcile_once()

        cfg_dir = data_root / "config" / "recorder"
        rec_dir = data_root / "recorder"
        mod_dir = data_root / "config" / "modules"

        file_a = cfg_dir / f"{MIC_A.stable_device_id}.json"
        file_b = cfg_dir / f"{MIC_B.stable_device_id}.json"
        assert file_a.is_file()
        assert file_b.is_file()

        cfg_a = RecorderConfig.model_validate_json(file_a.read_text(encoding="utf-8"))
        cfg_b = RecorderConfig.model_validate_json(file_b.read_text(encoding="utf-8"))
        assert (rec_dir / cfg_a.workspace_name).is_dir()
        assert (rec_dir / cfg_b.workspace_name).is_dir()
        assert cfg_a.output_format == "flac"
        assert cfg_b.output_format == "flac"

        birdnet_marker = mod_dir / "birdnet.enabled"
        bats_marker = mod_dir / "bats.enabled"
        assert birdnet_marker.is_file()
        assert not bats_marker.exists()
        assert not (mod_dir / "cloud_sync.enabled").exists()
        marker_doc = json.loads(birdnet_marker.read_text(encoding="utf-8"))
        assert marker_doc["contract_version"] == 1
        assert "updated_at" in marker_doc

        # 2. Idle cycle performs zero rewrites to configs or markers.
        ino_a, ino_b = file_a.stat().st_ino, file_b.stat().st_ino
        ino_birdnet = birdnet_marker.stat().st_ino
        with (
            patch("silvasonic.controller.recorder_config.os.replace") as rec_replace,
            patch("silvasonic.controller.worker_markers.os.replace") as mod_replace,
        ):
            await loop._reconcile_once()
            rec_replace.assert_not_called()
            mod_replace.assert_not_called()
        assert (file_a.stat().st_ino, file_b.stat().st_ino) == (ino_a, ino_b)
        assert birdnet_marker.stat().st_ino == ino_birdnet

        # 3. Toggle modules in DB: enable bats, disable birdnet.
        async with get_session() as session:
            birdnet_row = await session.get(Module, "birdnet")
            bats_row = await session.get(Module, "bats")
            assert birdnet_row is not None and bats_row is not None
            birdnet_row.enabled = False
            bats_row.enabled = True
            await session.commit()

        await loop._reconcile_once()
        assert not birdnet_marker.exists()
        assert bats_marker.is_file()

        # 4. Profile update bumps revision only on affected mic.
        async with get_session() as session:
            prof = await session.get(MicProfileDB, "ultramic_384_evo")
            assert prof is not None
            prof.config = {
                **prof.config,
                "processing": {**prof.config.get("processing", {}), "gain_db": 9.0},
            }
            await session.commit()

        await loop._reconcile_once()
        cfg_a2 = RecorderConfig.model_validate_json(file_a.read_text(encoding="utf-8"))
        assert cfg_a2.revision == 2
        assert cfg_a2.processing.gain_db == 9.0
        assert file_b.stat().st_ino == ino_b

        # 5. Fresh status files -> both recorders and status_files health components healthy.
        _write_recording_status(runtime_dir, MIC_A.stable_device_id, revision=2)
        _write_recording_status(runtime_dir, MIC_B.stable_device_id, revision=1)
        await loop._reconcile_once()
        components = health.get_status()["components"]
        assert components["recorders"]["healthy"] is True
        assert components["status_files"]["healthy"] is True

        # 6. Disable MIC_A and unplug MIC_B past grace period -> files removed cleanly.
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

        scanner.devices = []
        await loop._reconcile_once()
        assert file_b.is_file()
        time.sleep(0.08)
        await loop._reconcile_once()
        assert not file_b.exists()
