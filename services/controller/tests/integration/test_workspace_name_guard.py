"""Integration test: a Recorder never takes another microphone's name or workspace.

The Station API writes ``profile_slug`` in its own transaction; the scan
claims ``workspace_name`` (numbered if another microphone holds the derived
name, K-02).  Between the two, the evaluator used to derive the unnumbered
name, and two specs of one name collapsed into one in ``sync_state``: the
running Recorder of another microphone was restarted and the new
microphone's audio landed in its workspace, in every cycle while the scan
failed (review of the microphone write, H1).

Here two microphones of one profile have serials with the same suffix.  The
whole reconcile cycle runs on a real station database with a mocked Podman,
without a scan, with a failing scan, and with a scan.  The Recorder of the
first microphone is never stopped, and the second never gets its name.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.seeder import ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]

PROFILE = """
schema_version: "2.0"
slug: guard_test
name: guard_test
description: For the workspace name guard test.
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

OTHER = PROFILE.replace("guard_test", "other_test").replace("gain_db: 0.0", "gain_db: 6.0")

# Two models, one dummy-serial suffix: both derive "guard-test-tea".
FIRST = DeviceInfo(
    alsa_card_index=60,
    alsa_name="GuardMicA",
    alsa_device="hw:60,0",
    usb_vendor_id="cafe",
    usb_product_id="f00d",
    usb_serial="GUARDTE-A",
)
CHEAP = DeviceInfo(
    alsa_card_index=61,
    alsa_name="CheapMic",
    alsa_device="hw:61,0",
    usb_vendor_id="beef",
    usb_product_id="0001",
    usb_serial="XXTE-A",
)


class _NoWorkers:
    """No analysis workers: this test is about Recorders."""

    async def evaluate(self, session: Any) -> list[Tier2ServiceSpec]:
        return []


class Station:
    """A station database, a reconcile loop on it, and a Podman that only records."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Wire the loop to the database and the mocked Podman."""
        self.engine = engine
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.scanner = MagicMock()
        self.scanner.scan.return_value = ScanResult(devices=[FIRST, CHEAP])
        self.manager = ContainerManager(MagicMock())
        #: Container name → its labels, as Podman lists them.
        self.running: dict[str, dict[str, object]] = {}
        self.started: list[Tier2ServiceSpec] = []
        self.stopped: list[str] = []
        setattr(self.manager, "start", self._start)  # noqa: B010
        setattr(self.manager, "stop_and_remove", self._stop)  # noqa: B010
        setattr(self.manager, "list_managed", self._list)  # noqa: B010
        self.loop = ReconciliationLoop(
            self.manager,
            device_scanner=self.scanner,
            sys_evaluator=_NoWorkers(),  # ty: ignore[invalid-argument-type]
            interval=1.0,
        )

    def _start(self, spec: Tier2ServiceSpec) -> dict[str, object]:
        self.started.append(spec)
        container = {"name": spec.name, "labels": dict(spec.labels)}
        self.running[spec.name] = container
        return container

    def _stop(self, name: str, timeout: int = 10) -> bool:
        self.stopped.append(name)
        self.running.pop(name, None)
        return True

    def _list(self) -> list[dict[str, object]]:
        return list(self.running.values())

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator[AsyncSession]:
        async with self.sessions() as session:
            yield session

    async def cycle(self, *, scan: bool | None = True) -> None:
        """One full reconcile cycle: with a scan, without one, or with a failing one."""
        self.scanner.scan.side_effect = None if scan is not False else DeviceScanError("cards")
        self.loop._scanner = self.scanner if scan is not None else None
        with patch("silvasonic.controller.reconciler.get_session", self._session):
            await self.loop._reconcile_once()

    async def seed(self, tmp_path: Path) -> None:
        """The profile; the first microphone enrolled, the cheap one plugged in, pending."""
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        (profiles / "guard_test.yml").write_text(PROFILE)
        (profiles / "other_test.yml").write_text(OTHER)
        async with self.sessions() as session:
            await ProfileBootstrapper(profiles_dir=profiles).seed(session)
            await upsert_microphone(
                FIRST, session, profile_slug="guard_test", enrollment_state="enrolled"
            )
            await upsert_microphone(CHEAP, session)
            await session.commit()

    async def write(self, device: DeviceInfo, /, **values: Any) -> None:
        """Change a row in a transaction of its own, as the Station API does."""
        async with self.engine.begin() as connection:
            await connection.execute(
                update(Microphone)
                .where(Microphone.hardware_id == device.stable_device_id)
                .values(**values)
            )

    async def workspace_name(self, device: DeviceInfo) -> str | None:
        """The stored workspace name of a microphone."""
        async with self.sessions() as session:
            row = await session.execute(
                select(Microphone.workspace_name).where(
                    Microphone.hardware_id == device.stable_device_id
                )
            )
            return row.scalar_one()

    def started_for(self, device: DeviceInfo) -> list[str]:
        """Names of the Recorders started for ``device``."""
        return [
            spec.name
            for spec in self.started
            if spec.labels.get("io.silvasonic.device_id") == device.stable_device_id
        ]


@pytest.fixture
async def station(tmp_path: Path, station_db: Path) -> AsyncIterator[Station]:
    """The seeded station after its first cycle: the first microphone records.

    Its workspace is ``tmp_path / "workspace"`` (conftest.py: ``_own_workspace``).
    """
    engine = create_station_engine(station_db)
    built = Station(engine)
    await built.seed(tmp_path)
    await built.cycle()
    assert [spec.name for spec in built.started] == ["silvasonic-recorder-guard-test-tea"]
    assert await built.workspace_name(FIRST) == "guard-test-tea"
    yield built
    await engine.dispose()


FIRST_RECORDER = "silvasonic-recorder-guard-test-tea"


class TestAProfileFromTheApi:
    """The cheap microphone gets the same profile through the API (review H1, M3)."""

    async def test_it_waits_for_the_scan_and_takes_a_name_of_its_own(
        self, station: Station
    ) -> None:
        await station.write(CHEAP, profile_slug="guard_test", enrollment_state="enrolled")

        await station.cycle(scan=None)  # the API committed after the scan

        assert station.stopped == []
        assert station.started_for(CHEAP) == []

        await station.cycle()  # the next scan claims a numbered name

        assert await station.workspace_name(CHEAP) == "guard-test-tea-2"
        assert station.started_for(CHEAP) == [f"{FIRST_RECORDER}-2"]
        assert station.stopped == []
        assert station.started_for(FIRST) == [FIRST_RECORDER]  # never restarted
        assert set(station.running) == {FIRST_RECORDER, f"{FIRST_RECORDER}-2"}

    async def test_a_scan_that_keeps_failing_never_hands_it_the_first_name(
        self, station: Station
    ) -> None:
        await station.write(CHEAP, profile_slug="guard_test", enrollment_state="enrolled")

        for _ in range(5):
            await station.cycle(scan=False)

        assert station.stopped == []
        assert station.started_for(CHEAP) == []
        assert station.started_for(FIRST) == [FIRST_RECORDER]

        await station.cycle()  # the card list can be read again

        assert station.started_for(CHEAP) == [f"{FIRST_RECORDER}-2"]
        assert station.stopped == []


class TestAStaleName:
    """A stored name of another profile is the microphone's own: it records under it."""

    async def test_it_records_under_its_stored_name_and_takes_nobody_elses(
        self, station: Station
    ) -> None:
        # The derived name would be the first microphone's.
        await station.write(
            CHEAP,
            profile_slug="guard_test",
            enrollment_state="enrolled",
            workspace_name="old-profile-tea",
        )

        await station.cycle(scan=None)
        await station.cycle(scan=False)
        await station.cycle()

        assert await station.workspace_name(CHEAP) == "old-profile-tea"
        assert station.started_for(CHEAP) == ["silvasonic-recorder-old-profile-tea"]
        assert station.started_for(FIRST) == [FIRST_RECORDER]
        assert station.stopped == []


def _record_a_segment(tmp_path: Path, workspace: str) -> Path:
    """A segment the Indexer has not listed yet, as the Recorder leaves it."""
    stream = tmp_path / "workspace" / "recorder" / workspace / "data" / "raw"
    stream.mkdir(parents=True, exist_ok=True)
    segment = stream / "2026-12-06T10-00-00Z_15s_1a2b3c4d_00000000.wav"
    segment.write_bytes(b"RIFF")
    return segment


class TestAProfileChange:
    """A changed profile never moves the name, and never leaves the microphone standing."""

    async def _switch_off_change_switch_on(self, station: Station) -> None:
        await station.write(FIRST, enabled=False)
        await station.cycle()
        assert station.stopped == [FIRST_RECORDER]
        await station.write(FIRST, profile_slug="other_test")
        await station.cycle()
        await station.write(FIRST, enabled=True)
        await station.cycle()

    async def test_without_recordings(self, station: Station) -> None:
        await self._switch_off_change_switch_on(station)

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        assert station.started_for(FIRST) == [FIRST_RECORDER, FIRST_RECORDER]
        assert station.started[-1].labels["io.silvasonic.profile"] == "other_test"
        assert set(station.running) == {FIRST_RECORDER}

    async def test_with_segments_not_indexed_yet(self, station: Station, tmp_path: Path) -> None:
        segment = _record_a_segment(tmp_path, "guard-test-tea")

        await self._switch_off_change_switch_on(station)

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        assert station.started_for(FIRST) == [FIRST_RECORDER, FIRST_RECORDER]
        # The Recorder started under the new profile writes into the directory
        # that holds the segment, in Podman's view and the Controller's.
        restarted = [
            spec
            for spec in station.started
            if spec.labels.get("io.silvasonic.device_id") == FIRST.stable_device_id
        ][-1]
        (workspace,) = [m for m in restarted.mounts if m.target == "/app/workspace"]
        assert Path(workspace.source) == segment.parents[2]
        assert Path(workspace.controller_source or "") == segment.parents[2]

    async def test_while_recording(self, station: Station) -> None:
        """The race the API cannot see: the Recorder restarts with the new config."""
        await station.write(FIRST, profile_slug="other_test")

        for _ in range(3):
            await station.cycle()

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        assert station.stopped == [FIRST_RECORDER]
        assert station.started_for(FIRST) == [FIRST_RECORDER, FIRST_RECORDER]
        assert FIRST_RECORDER in station.running

    async def test_a_removed_profile_keeps_the_name(self, station: Station) -> None:
        """A removed profile frees no name.

        The claim never freed one, so this does not tell the identity change
        from the code before it; it guards against a design that would.
        """
        await station.write(FIRST, enabled=False)
        await station.cycle()
        await station.write(FIRST, profile_slug=None, enrollment_state="pending")
        await station.cycle()

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        # Nobody else inherits the name and the segments under it.
        await station.write(CHEAP, profile_slug="guard_test", enrollment_state="enrolled")
        await station.cycle()
        assert await station.workspace_name(CHEAP) == "guard-test-tea-2"


class TestTheScanRespectsIgnored:
    """An ``ignored`` set through the API is not undone by a profile match (review L1)."""

    async def test_an_ignored_microphone_stays_ignored(self, station: Station) -> None:
        await station.write(CHEAP, enrollment_state="ignored")

        async with station.sessions() as session:
            mic = await upsert_microphone(
                CHEAP, session, profile_slug="guard_test", enrollment_state="enrolled"
            )
            await session.commit()

        assert (mic.enrollment_state, mic.profile_slug) == ("ignored", None)
        await station.cycle()
        assert station.started_for(CHEAP) == []

    async def test_a_pending_microphone_is_still_enrolled(self, station: Station) -> None:
        async with station.sessions() as session:
            mic = await upsert_microphone(
                CHEAP, session, profile_slug="guard_test", enrollment_state="enrolled"
            )
            await session.commit()

        assert (mic.enrollment_state, mic.profile_slug) == ("enrolled", "guard_test")
        assert mic.workspace_name == "guard-test-tea-2"
