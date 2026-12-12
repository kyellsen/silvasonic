"""Integration tests: NativeControllerService lifecycle against real SQLite (R2b)."""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult
from silvasonic.controller.native_service import NativeControllerService
from silvasonic.controller.settings import ControllerSettings
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload

pytestmark = [pytest.mark.integration]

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
        monkeypatch.delenv("SILVASONIC_CONFIG_DIR", raising=False)

        notifications: list[str] = []
        cfg = ControllerSettings(
            CONTROLLER_MODE="native",
            RECONCILE_INTERVAL_S=0.05,
            HEARTBEAT_INTERVAL_S=0.1,
            CONTROLLER_MONITOR_POLL_INTERVAL_S=0.1,
        )
        svc = NativeControllerService(cfg=cfg, device_scanner=_SingleMicScanner([TEST_MIC]))

        with (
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
                        and svc.health.get_status()["components"]
                        .get("database", {})
                        .get("healthy")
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
                beat = HeartbeatPayload.model_validate_json(
                    status_file.read_text(encoding="utf-8")
                )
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
