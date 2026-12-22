"""Integration test: a client's change to one microphone moves only its Recorder config.

``PATCH /microphones/{microphone_id}`` (the Station API) writes four columns
of one ``microphones`` row: ``name``, ``enabled``, ``enrollment_state`` and
``profile_slug``.  The Controller reads them in its reconcile loop
(``MicrophoneStateEvaluator``) and syncs ``<data_root>/config/recorder/<id>.json``
(``RecorderConfigStore``).  This test writes those columns as the API does, on
a real station database, runs both steps and shows that each change writes or
removes only that microphone's config file and leaves every other microphone's
config file untouched on disk.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import MicrophoneStateEvaluator
from silvasonic.controller.recorder_config import ConfigSyncResult, RecorderConfigStore
from silvasonic.controller.seeder import ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.recorder import RecorderConfig
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]

PROFILE = """
schema_version: "2.0"
slug: {slug}
name: {slug}
description: For the microphone write test.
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
  live_stream_enabled: false
  segment_duration_s: 15
"""


def _device(serial: str, card: int) -> DeviceInfo:
    return DeviceInfo(
        alsa_card_index=card,
        alsa_name="WriteTestMic",
        alsa_device=f"hw:{card},0",
        usb_vendor_id="cafe",
        usb_product_id="f00d",
        usb_serial=serial,
    )


#: The plugged devices: name, USB serial, ALSA card and the profile seeded.
DEVICES = (
    ("a", "WRITE-A", 60, "write_test_a"),
    ("b", "WRITE-B", 61, "write_test_a"),
    ("cheap", "WRITE-C", 62, None),
)

_ID_TO_SHORT = {
    "cafe-f00d-WRITE-A": "a",
    "cafe-f00d-WRITE-B": "b",
    "cafe-f00d-WRITE-C": "cheap",
}


class Station:
    """Three microphones: two recording, one plugged in without a profile."""

    def __init__(self, engine: AsyncEngine, config_dir: Path) -> None:
        """Hold the engine, evaluator, and atomic recorder config store."""
        self.engine = engine
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.evaluator = MicrophoneStateEvaluator()
        self.store = RecorderConfigStore(config_dir)
        self.ids: dict[str, Any] = {}
        self.last_sync = ConfigSyncResult(frozenset(), frozenset(), frozenset())

    async def seed(self, tmp_path: Path) -> None:
        """Two profiles; microphones ``a`` and ``b`` enrolled, ``cheap`` pending."""
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        for slug, rate in (("write_test_a", 48000), ("write_test_b", 96000)):
            (profiles / f"{slug}.yml").write_text(PROFILE.format(slug=slug, rate=rate))
        async with self.sessions() as session:
            await ProfileBootstrapper(profiles_dir=profiles).seed(session)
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
        """Change the columns ``PATCH /microphones/{microphone_id}`` writes."""
        assert set(values) <= {"name", "enabled", "enrollment_state", "profile_slug"}
        async with self.engine.begin() as connection:
            await connection.execute(
                update(Microphone).where(Microphone.id == self.ids[which]).values(**values)
            )

    async def scan(self) -> None:
        """The scan's repository step: every plugged device found again."""
        async with self.sessions() as session:
            for _, serial, card, _ in DEVICES:
                await upsert_microphone(_device(serial, card), session)
                await session.flush()
            await session.commit()

    async def cycle(self) -> dict[str, RecorderConfig]:
        """One reconcile cycle; returns on-disk configs keyed by short name."""
        async with self.sessions() as session:
            configs = await self.evaluator.evaluate(session)
        self.last_sync = self.store.sync(configs, preserve_ids=self.evaluator.failed_hardware_ids)
        return {
            _ID_TO_SHORT[cfg.instance_id]: RecorderConfig.model_validate_json(
                self.store.config_path(cfg.instance_id).read_text(encoding="utf-8")
            )
            for cfg in configs
        }

    def written(self) -> list[str]:
        """Short names of microphones whose config file was written in the last cycle."""
        return sorted(_ID_TO_SHORT[i] for i in self.last_sync.written)

    def removed(self) -> list[str]:
        """Short names of microphones whose config file was removed in the last cycle."""
        return sorted(_ID_TO_SHORT[i] for i in self.last_sync.removed)


@pytest.fixture
async def station(tmp_path: Path, station_db: Path) -> AsyncIterator[Station]:
    """The seeded station after its first cycle: ``a`` and ``b`` have config files."""
    engine = create_station_engine(station_db)
    built = Station(engine, tmp_path / "config" / "recorder")
    await built.seed(tmp_path)
    first = await built.cycle()
    assert sorted(first) == ["a", "b"]
    yield built
    await engine.dispose()


def _revisions(configs: dict[str, RecorderConfig], *names: str) -> dict[str, int]:
    return {name: configs[name].revision for name in names}


class TestOneMicrophoneAtATime:
    """Each change the API can write moves the config file of its microphone only."""

    async def test_enrolling_the_cheap_microphone_starts_only_its_recorder(
        self, station: Station
    ) -> None:
        """A first profile and ``enrolled``: one write after the next scan, no removal."""
        before = await station.cycle()
        await station.write("cheap", profile_slug="write_test_b", enrollment_state="enrolled")
        await station.scan()
        after = await station.cycle()
        assert station.written() == ["cheap"]
        assert station.removed() == []
        assert _revisions(after, "a", "b") == _revisions(before, "a", "b")

    async def test_switching_off_stops_only_its_recorder(self, station: Station) -> None:
        """``enabled: false`` removes that config file at once; others stay untouched."""
        before = await station.cycle()
        await station.write("a", enabled=False)
        after = await station.cycle()
        assert station.removed() == ["a"]
        assert station.written() == []
        assert _revisions(after, "b") == _revisions(before, "b")

        await station.write("a", enabled=True)
        again = await station.cycle()
        assert station.written() == ["a"]
        assert station.removed() == []
        assert again["a"].revision == before["a"].revision + 1
        assert again["a"].model_dump(exclude={"revision"}) == before["a"].model_dump(
            exclude={"revision"}
        )

    async def test_ignoring_stops_only_its_recorder(self, station: Station) -> None:
        """``enrollment_state: ignored`` removes that microphone's config file alone."""
        before = await station.cycle()
        await station.write("b", enrollment_state="ignored")
        after = await station.cycle()
        assert station.removed() == ["b"]
        assert station.written() == []
        assert _revisions(after, "a") == _revisions(before, "a")

    async def test_renaming_touches_no_recorder(self, station: Station) -> None:
        """The display name is not part of any Recorder's configuration."""
        before = await station.cycle()
        await station.write("a", name="Teich")
        after = await station.cycle()
        assert (station.written(), station.removed()) == ([], [])
        assert _revisions(after, "a", "b") == _revisions(before, "a", "b")
