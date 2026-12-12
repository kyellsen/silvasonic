"""Integration tests: unique workspace_name guard in NativeReconciliationLoop (R2b, K-02)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.seeder import ModuleSeeder, ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.recorder import RecorderConfig
from sqlalchemy import select, update

pytestmark = [pytest.mark.integration]

PROFILE = """
schema_version: "2.0"
slug: native_guard
name: native_guard
description: Native workspace name guard profile.
audio:
  sample_rate_hz: 48000
  channels: 1
  sample_format: S16LE
processing:
  gain_db: 0.0
stream:
  raw_enabled: true
  processed_enabled: true
  segment_duration_s: 15
"""

# Two different devices sharing the last 4 serial chars -> colliding base workspace name.
FIRST = DeviceInfo(
    alsa_card_index=60,
    alsa_name="GuardMicA",
    alsa_device="hw:60,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="TEST0001-TEA",
)
SECOND = DeviceInfo(
    alsa_card_index=61,
    alsa_name="GuardMicB",
    alsa_device="hw:61,0",
    usb_vendor_id="19f7",
    usb_product_id="0003",
    usb_serial="TEST0002-TEA",
)


class NativeGuardStation:
    """Real SQLite station testing unique workspace_name assignment under native mode."""

    def __init__(self, data_root: Path, runtime_dir: Path) -> None:
        """Initialize paths, fake scanner, and native reconciler."""
        self.config_dir = data_root / "config" / "recorder"
        self.recorder_dir = data_root / "recorder"
        self.scanner = MagicMock()
        self.scanner.scan.return_value = ScanResult(devices=[FIRST, SECOND])
        self.loop = NativeReconciliationLoop(
            device_scanner=self.scanner,
            recorder_config_dir=self.config_dir,
            recorder_dir=self.recorder_dir,
            worker_markers_dir=data_root / "config" / "modules",
            runtime_path=runtime_dir,
            interval=1.0,
        )

    async def seed(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        (profiles / "native_guard.yml").write_text(PROFILE, encoding="utf-8")
        async with get_session() as session:
            await ProfileBootstrapper(profiles_dir=profiles).seed(session)
            await ModuleSeeder().seed(session)
            await upsert_microphone(
                FIRST, session, profile_slug="native_guard", enrollment_state="enrolled"
            )
            await upsert_microphone(SECOND, session)
            await session.commit()

    async def write(self, device: DeviceInfo, /, **values: Any) -> None:
        async with get_session() as session:
            await session.execute(
                update(Microphone)
                .where(Microphone.hardware_id == device.stable_device_id)
                .values(**values)
            )
            await session.commit()

    async def workspace_name(self, device: DeviceInfo) -> str | None:
        async with get_session() as session:
            row = await session.execute(
                select(Microphone.workspace_name).where(
                    Microphone.hardware_id == device.stable_device_id
                )
            )
            return row.scalar_one()

    async def cycle(self, *, scan: bool | None = True) -> None:
        self.scanner.scan.side_effect = None if scan is not False else DeviceScanError("cards")
        self.loop._scanner = self.scanner if scan is not None else None
        await self.loop._reconcile_once()

    def config_for(self, device: DeviceInfo) -> RecorderConfig | None:
        path = self.config_dir / f"{device.stable_device_id}.json"
        if not path.is_file():
            return None
        return RecorderConfig.model_validate_json(path.read_text(encoding="utf-8"))


@pytest.fixture
async def guard_station(tmp_path: Path, runtime_dir: Path) -> AsyncIterator[NativeGuardStation]:
    station = NativeGuardStation(tmp_path / "guard-data", runtime_dir)
    await station.seed(tmp_path)
    await station.cycle()
    first_cfg = station.config_for(FIRST)
    assert first_cfg is not None
    assert first_cfg.workspace_name == "native-guard-tea"
    yield station


class TestNativeWorkspaceNameGuard:
    """Two microphones with colliding suffixes never share one workspace_name or config."""

    async def test_second_mic_holds_until_scan_claims_numbered_workspace_name(
        self, guard_station: NativeGuardStation
    ) -> None:
        first_before = guard_station.config_for(FIRST)
        assert first_before is not None

        await guard_station.write(SECOND, profile_slug="native_guard", enrollment_state="enrolled")

        # Without a scan (or while scan fails), SECOND is held and FIRST stays untouched.
        await guard_station.cycle(scan=None)
        assert guard_station.config_for(SECOND) is None
        assert guard_station.config_for(FIRST) == first_before

        for _ in range(3):
            await guard_station.cycle(scan=False)
        assert guard_station.config_for(SECOND) is None
        assert guard_station.config_for(FIRST) == first_before

        # Once scan succeeds, SECOND gets its own numbered workspace_name and directory.
        await guard_station.cycle(scan=True)
        assert await guard_station.workspace_name(SECOND) == "native-guard-tea-2"
        second_cfg = guard_station.config_for(SECOND)
        assert second_cfg is not None
        assert second_cfg.workspace_name == "native-guard-tea-2"
        assert (guard_station.recorder_dir / "native-guard-tea-2").is_dir()
        assert guard_station.config_for(FIRST) == first_before
