"""Integration tests: native per-microphone write isolation against real SQLite (R2b)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner, ScanResult
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.seeder import ModuleSeeder, ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.recorder import RecorderConfig
from sqlalchemy import update

pytestmark = [pytest.mark.integration]

PROFILE = """
schema_version: "2.0"
slug: {slug}
name: {slug}
description: Native per-microphone write isolation profile.
audio:
  sample_rate_hz: {rate}
  channels: 1
  sample_format: S16LE
processing:
  gain_db: 0.0
  chunk_frames: 4096
stream:
  raw_enabled: true
  processed_enabled: true
  segment_duration_s: 15
"""


def _device(serial: str, card: int) -> DeviceInfo:
    return DeviceInfo(
        alsa_card_index=card,
        alsa_name="NativeWriteMic",
        alsa_device=f"hw:{card},0",
        usb_vendor_id="0869",
        usb_product_id="0389",
        usb_serial=serial,
    )


DEVICES = (
    ("a", "NATIVE-A", 60, "native_write_a"),
    ("b", "NATIVE-B", 61, "native_write_a"),
    ("pending", "NATIVE-C", 62, None),
)

_ID_BY_NAME = {name: _device(serial, card).stable_device_id for name, serial, card, _ in DEVICES}


class _StaticScanner(DeviceScanner):
    def __init__(self, devices: list[DeviceInfo]) -> None:
        super().__init__()
        self._devices = devices

    def scan(self) -> ScanResult:
        return ScanResult(devices=list(self._devices))


class NativeStation:
    """Real SQLite station driven exclusively by NativeReconciliationLoop."""

    def __init__(self, data_root: Path, runtime_dir: Path) -> None:
        """Initialize paths and native reconciler."""
        self.data_root = data_root
        self.config_dir = data_root / "config" / "recorder"
        self.recorder_dir = data_root / "recorder"
        self.loop = NativeReconciliationLoop(
            device_scanner=_StaticScanner([_device(s, c) for _, s, c, _ in DEVICES]),
            recorder_config_dir=self.config_dir,
            recorder_dir=self.recorder_dir,
            worker_markers_dir=data_root / "config" / "modules",
            runtime_path=runtime_dir,
            interval=1.0,
        )
        self.ids: dict[str, Any] = {}

    async def seed(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        for slug, rate in (("native_write_a", 48_000), ("native_write_b", 96_000)):
            (profiles / f"{slug}.yml").write_text(
                PROFILE.format(slug=slug, rate=rate), encoding="utf-8"
            )
        async with get_session() as session:
            await ProfileBootstrapper(profiles_dir=profiles).seed(session)
            await ModuleSeeder().seed(session)
            for name, serial, card, slug in DEVICES:
                mic = await upsert_microphone(
                    _device(serial, card),
                    session,
                    profile_slug=slug,
                    enrollment_state="enrolled" if slug else "pending",
                )
                await session.flush()
                self.ids[name] = mic.id
            await session.commit()

    async def write(self, which: str, /, **values: Any) -> None:
        async with get_session() as session:
            await session.execute(
                update(Microphone).where(Microphone.id == self.ids[which]).values(**values)
            )
            await session.commit()

    async def cycle(self) -> None:
        await self.loop._reconcile_once()

    def config_path(self, which: str) -> Path:
        return self.config_dir / f"{_ID_BY_NAME[which]}.json"

    def read_config(self, which: str) -> RecorderConfig | None:
        path = self.config_path(which)
        if not path.is_file():
            return None
        return RecorderConfig.model_validate_json(path.read_text(encoding="utf-8"))


@pytest.fixture
async def native_station(tmp_path: Path, runtime_dir: Path) -> AsyncIterator[NativeStation]:
    station = NativeStation(tmp_path / "native-data", runtime_dir)
    await station.seed(tmp_path)
    await station.cycle()
    assert station.read_config("a") is not None
    assert station.read_config("b") is not None
    assert station.read_config("pending") is None
    yield station


class TestNativeReconcilerWriteIsolation:
    """Changing one microphone writes or removes only that microphone's config file."""

    async def test_enrolling_pending_mic_leaves_siblings_untouched(
        self, native_station: NativeStation
    ) -> None:
        ino_a = native_station.config_path("a").stat().st_ino
        ino_b = native_station.config_path("b").stat().st_ino

        await native_station.write(
            "pending", profile_slug="native_write_b", enrollment_state="enrolled"
        )
        await native_station.cycle()

        cfg_p = native_station.read_config("pending")
        assert cfg_p is not None
        assert cfg_p.profile_slug == "native_write_b"
        assert (native_station.recorder_dir / cfg_p.workspace_name).is_dir()
        assert native_station.config_path("a").stat().st_ino == ino_a
        assert native_station.config_path("b").stat().st_ino == ino_b

    async def test_disabling_one_mic_leaves_sibling_inode_and_revision_intact(
        self, native_station: NativeStation
    ) -> None:
        ino_b = native_station.config_path("b").stat().st_ino
        rev_a_before = (native_station.read_config("a") or pytest.fail("missing a")).revision

        await native_station.write("a", enabled=False)
        await native_station.cycle()

        assert native_station.read_config("a") is None
        assert native_station.config_path("b").stat().st_ino == ino_b

        await native_station.write("a", enabled=True)
        await native_station.cycle()
        cfg_a_after = native_station.read_config("a")
        assert cfg_a_after is not None
        assert cfg_a_after.revision == rev_a_before + 1
        assert native_station.config_path("b").stat().st_ino == ino_b

    async def test_renaming_mic_triggers_zero_config_rewrites(
        self, native_station: NativeStation
    ) -> None:
        ino_a = native_station.config_path("a").stat().st_ino
        ino_b = native_station.config_path("b").stat().st_ino

        await native_station.write("a", name="Forest Edge")
        await native_station.cycle()

        assert native_station.config_path("a").stat().st_ino == ino_a
        assert native_station.config_path("b").stat().st_ino == ino_b
