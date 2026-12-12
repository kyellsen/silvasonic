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
from sqlalchemy import delete, select
from structlog.testing import capture_logs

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

    async def test_refused_card_stays_connected_visible_in_health_and_does_not_block_siblings(
        self, tmp_path: Path, runtime_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: refused card stays connected, shows in device_scan, never holds siblings."""
        data_root = tmp_path / "data-root"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.delenv("SILVASONIC_RECORDER_CONFIG_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_WORKER_MARKERS_DIR", raising=False)

        upgraded_bad_id = "0869-0389-SN 01"
        async with get_session() as session:
            await ConfigSeeder().seed(session)
            await ProfileBootstrapper().seed(session)
            await ModuleSeeder().seed(session)
            # Pre-existing upgraded row whose USB serial has a space.
            session.add(
                Microphone(
                    hardware_id=upgraded_bad_id,
                    name="Legacy Space Serial Mic",
                    serial_number="SN 01",
                    model="UltraMic 384K",
                    connection_state="connected",
                    enrollment_state="enrolled",
                    enabled=True,
                    profile_slug="ultramic_384_evo",
                    workspace_name="ultramic-384-evo-sn01",
                    hardware={"usb_vendor_id": "0869", "usb_product_id": "0389"},
                )
            )
            await session.commit()

        # Build a real synthetic sysfs tree with:
        # card 1 = valid good mic, card 2 = upgraded refused mic ("SN 01"),
        # card 3 = brand-new refused mic ("BAD/02", no DB row).
        sys_root = tmp_path / "sysfs"
        sound_class = sys_root / "class" / "sound"
        sound_class.mkdir(parents=True)
        usb_bus = sys_root / "bus" / "usb"
        usb_bus.mkdir(parents=True)

        def _add_usb_card(idx: int, bus_path: str, serial: str) -> None:
            usb_dev = sys_root / "devices" / "pci0000:00" / "usb1" / bus_path
            card_dir = usb_dev / f"{bus_path}:1.0" / "sound" / f"card{idx}"
            card_dir.mkdir(parents=True)
            (usb_dev / "subsystem").symlink_to(usb_bus)
            (usb_dev / "uevent").write_text("DEVTYPE=usb_device\n", encoding="utf-8")
            (usb_dev / "idVendor").write_text("0869\n", encoding="utf-8")
            (usb_dev / "idProduct").write_text("0389\n", encoding="utf-8")
            (usb_dev / "serial").write_text(f"{serial}\n", encoding="utf-8")
            (sound_class / f"card{idx}").symlink_to(card_dir)

        _add_usb_card(1, "1-1.1", "TEST0001CAFE")
        _add_usb_card(2, "1-1.2", "SN 01")
        _add_usb_card(3, "1-1.3", "BAD/02")

        cards_file = tmp_path / "cards"
        cards_file.write_text(
            " 1 [GoodMic ]: USB-Audio - UltraMic 384K\n"
            " 2 [SpaceMic]: USB-Audio - UltraMic 384K\n"
            " 3 [SlashMic]: USB-Audio - UltraMic 384K\n",
            encoding="utf-8",
        )

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            device_scanner=DeviceScanner(cards_path=cards_file, sys_sound_path=sound_class),
            profile_matcher=ProfileMatcher(),
            runtime_path=runtime_dir,
            interval=1.0,
            grace_period_s=0.0,
        )
        loop.set_health(health)

        # Two cycles with grace_period_s=0.0 to ensure missing-check runs past grace.
        await loop._reconcile_once()
        await loop._reconcile_once()

        cfg_dir = data_root / "config" / "recorder"
        good_file = cfg_dir / f"{MIC_A.stable_device_id}.json"
        assert good_file.is_file(), "valid sibling mic must still receive its config"

        async with get_session() as session:
            all_mics = {
                m.hardware_id: m
                for m in (await session.execute(select(Microphone))).scalars().all()
            }
        # Existing row for card 2 stays connected (plugged in); no row created for card 3.
        assert upgraded_bad_id in all_mics
        assert all_mics[upgraded_bad_id].connection_state == "connected"
        assert "0869-0389-BAD/02" not in all_mics

        # device_scan is unhealthy and names card and reason.
        ds = health.get_status()["components"]["device_scan"]
        assert ds["healthy"] is False
        assert ds["required"] is False
        assert "card 2 refused: invalid character ' ' in serial" in ds["details"]
        assert "card 3 refused: invalid character '/' in serial" in ds["details"]

        # Refused cards must NOT hold config changes for sibling mics (scan_ok stays True).
        async with get_session() as session:
            good_row = (
                await session.execute(
                    select(Microphone).where(Microphone.hardware_id == MIC_A.stable_device_id)
                )
            ).scalar_one()
            good_row.enabled = False
            await session.commit()

        await loop._reconcile_once()
        assert not good_file.exists(), "sibling mic disable must take effect despite refused cards"

        # Unplug both refused cards -> device_scan recovers and upgraded row turns disconnected.
        cards_file.write_text(" 1 [GoodMic ]: USB-Audio - UltraMic 384K\n", encoding="utf-8")
        await loop._reconcile_once()
        await loop._reconcile_once()

        ds_after = health.get_status()["components"]["device_scan"]
        assert ds_after["healthy"] is True
        assert ds_after["details"] == "ok"

        async with get_session() as session:
            upgraded_after = (
                await session.execute(
                    select(Microphone).where(Microphone.hardware_id == upgraded_bad_id)
                )
            ).scalar_one()
        assert upgraded_after.connection_state == "disconnected"

    async def test_missing_modules_row_preserves_marker_and_logs_once_per_state_change(
        self, tmp_path: Path, runtime_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: missing modules row is 'no information' (keeps marker, logs once); disabled unlinks."""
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

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            device_scanner=_FakeScanner([]),
            profile_matcher=ProfileMatcher(),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        # Cycle 1: seeded birdnet=True, bats=False -> birdnet.enabled created.
        await loop._reconcile_once()
        mod_dir = data_root / "config" / "modules"
        birdnet_marker = mod_dir / "birdnet.enabled"
        bats_marker = mod_dir / "bats.enabled"
        assert birdnet_marker.is_file()
        assert not bats_marker.exists()
        before_bytes = birdnet_marker.read_bytes()
        before_ino = birdnet_marker.stat().st_ino

        # Delete birdnet row from modules -> missing row = no information, NOT disabled.
        async with get_session() as session:
            await session.execute(delete(Module).where(Module.id == "birdnet"))
            await session.commit()

        with capture_logs() as missing_logs:
            await loop._reconcile_once()
            await loop._reconcile_once()

        assert birdnet_marker.is_file()
        assert birdnet_marker.read_bytes() == before_bytes
        assert birdnet_marker.stat().st_ino == before_ino
        assert not bats_marker.exists()

        missing_events = [
            e for e in missing_logs if e["event"] == "worker_markers.module_row_missing"
        ]
        assert len(missing_events) == 1
        assert missing_events[0]["worker"] == "birdnet"
        wm_health = health.get_status()["components"]["worker_markers"]
        assert wm_health["healthy"] is False
        assert "birdnet" in wm_health["details"]

        # Re-insert birdnet row explicitly disabled -> marker is removed and restoration logged once.
        async with get_session() as session:
            session.add(Module(id="birdnet", enabled=False))
            await session.commit()

        with capture_logs() as restored_logs:
            await loop._reconcile_once()
            await loop._reconcile_once()

        assert not birdnet_marker.exists()
        assert not bats_marker.exists()
        restored_events = [
            e for e in restored_logs if e["event"] == "worker_markers.module_row_restored"
        ]
        assert len(restored_events) == 1
        assert restored_events[0]["worker"] == "birdnet"
        assert health.get_status()["components"]["worker_markers"]["healthy"] is True
