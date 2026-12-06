"""Integration test: a client's change to one microphone moves only its Recorder.

``PATCH /microphones/{microphone_id}`` (the Station API) writes four columns
of one ``microphones`` row: ``name``, ``enabled``, ``enrollment_state`` and
``profile_slug``.  The Controller reads them in its reconcile loop
(``MicrophoneStateEvaluator``) and brings the containers in line
(``ContainerManager.sync_state``).  This test writes those columns as the API
does, on a real station database, runs both steps and shows that each change
starts or stops the Recorder of that microphone and leaves every other
Recorder running with its configuration unchanged.  Podman is a mock.

The scan runs only as its repository step (``upsert_microphone`` for each
plugged device), which stores the workspace name a first profile needs.
What it does not cover: the microphones' serials end in distinct suffixes,
and the cheap microphone gets a profile no other one uses.  So it shows
that distinct workspace names stay distinct; it does not show that a
profile assigned before the scan has claimed the microphone's
``workspace_name`` can never take another microphone's container name.
That is a Controller guard of its own, with its own test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.reconciler import MicrophoneStateEvaluator
from silvasonic.controller.seeder import ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import create_station_engine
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


class Station:
    """Three microphones: two recording, one plugged in without a profile."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Hold the engine and the Controller's two steps."""
        self.engine = engine
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.evaluator = MicrophoneStateEvaluator()
        self.manager = ContainerManager(MagicMock())
        self.start, self.stop = MagicMock(), MagicMock()
        # Podman is a mock: the manager's start and stop are recorded instead.
        setattr(self.manager, "start", self.start)  # noqa: B010
        setattr(self.manager, "stop_and_remove", self.stop)  # noqa: B010
        self.ids: dict[str, Any] = {}
        #: What runs: the containers of the last cycle, as Podman lists them.
        self.running: list[dict[str, object]] = []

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

    async def cycle(self) -> dict[str, Tier2ServiceSpec]:
        """One reconcile cycle; the specs by microphone, and what runs afterwards."""
        self.start.reset_mock()
        self.stop.reset_mock()
        async with self.sessions() as session:
            specs = await self.evaluator.evaluate(session)
        self.manager.sync_state(specs, self.running)
        self.running = [{"name": spec.name, "labels": dict(spec.labels)} for spec in specs]
        return {self._name(spec): spec for spec in specs}

    def _name(self, spec: Tier2ServiceSpec) -> str:
        device = spec.labels["io.silvasonic.device_id"]
        return {"cafe-f00d-WRITE-A": "a", "cafe-f00d-WRITE-B": "b", "cafe-f00d-WRITE-C": "cheap"}[
            device
        ]

    def started(self) -> list[str]:
        """The microphones whose Recorder the last cycle started."""
        return [self._name(call.args[0]) for call in self.start.call_args_list]

    def stopped(self) -> list[str]:
        """The containers the last cycle stopped."""
        return [call.args[0] for call in self.stop.call_args_list]


@pytest.fixture
async def station(tmp_path: Path, station_db: Path) -> AsyncIterator[Station]:
    """The seeded station after its first cycle: ``a`` and ``b`` record."""
    engine = create_station_engine(station_db)
    built = Station(engine)
    await built.seed(tmp_path)
    first = await built.cycle()
    assert sorted(first) == ["a", "b"]
    yield built
    await engine.dispose()


def _hashes(specs: dict[str, Tier2ServiceSpec], *names: str) -> dict[str, str]:
    return {name: specs[name].config_hash for name in names}


class TestOneMicrophoneAtATime:
    """Each change the API can write moves the Recorder of its microphone only."""

    async def test_enrolling_the_cheap_microphone_starts_only_its_recorder(
        self, station: Station
    ) -> None:
        """A first profile and ``enrolled``: one start after the next scan, no stop."""
        before = await station.cycle()
        await station.write("cheap", profile_slug="write_test_b", enrollment_state="enrolled")
        await station.scan()
        after = await station.cycle()
        assert station.started() == ["cheap"]
        assert station.stopped() == []
        assert _hashes(after, "a", "b") == _hashes(before, "a", "b")

    async def test_switching_off_stops_only_its_recorder(self, station: Station) -> None:
        """``enabled: false`` stops that Recorder at once; the others keep running."""
        before = await station.cycle()
        stopped_name = before["a"].name
        await station.write("a", enabled=False)
        after = await station.cycle()
        assert station.stopped() == [stopped_name]
        assert station.started() == []
        assert _hashes(after, "b") == _hashes(before, "b")

        await station.write("a", enabled=True)
        again = await station.cycle()
        assert station.started() == ["a"]
        assert station.stopped() == []
        assert again["a"].config_hash == before["a"].config_hash

    async def test_ignoring_stops_only_its_recorder(self, station: Station) -> None:
        """``enrollment_state: ignored`` is a stop of that Recorder alone."""
        before = await station.cycle()
        await station.write("b", enrollment_state="ignored")
        after = await station.cycle()
        assert station.stopped() == [before["b"].name]
        assert station.started() == []
        assert _hashes(after, "a") == _hashes(before, "a")

    async def test_renaming_touches_no_recorder(self, station: Station) -> None:
        """The name is not part of any Recorder's configuration."""
        before = await station.cycle()
        await station.write("a", name="Teich")
        after = await station.cycle()
        assert (station.started(), station.stopped()) == ([], [])
        assert _hashes(after, "a", "b") == _hashes(before, "a", "b")
