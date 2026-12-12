"""Integration test: a Recorder never takes another microphone's workspace name.

The Station API writes ``profile_slug`` in its own transaction; the scan
claims ``workspace_name`` (numbered if another microphone holds the derived
name, K-02).  Between the two, the evaluator holds the second microphone so
two microphones never share a workspace directory.

Here two microphones of one profile have serials with the same suffix.  The
whole reconcile cycle runs on a real station database writing native
``<config_dir>/<instance_id>.json`` files, without a scan, with a failing
scan, and with a scan.  The first microphone's config file is never removed or
rewritten, and the second never gets its workspace name.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.seeder import ProfileBootstrapper
from silvasonic.core.database.models import Microphone
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.recorder import RecorderConfig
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
    """A station database, a reconcile loop on it, and a real RecorderConfigStore."""

    def __init__(self, engine: AsyncEngine, config_dir: Path) -> None:
        """Wire the loop to the database and atomic config store (zero Podman ops)."""
        self.engine = engine
        self.config_dir = config_dir
        self.store = RecorderConfigStore(config_dir)
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.scanner = MagicMock()
        self.scanner.scan.return_value = ScanResult(devices=[FIRST, CHEAP])
        self.manager = MagicMock()
        self.manager.list_managed.return_value = []
        self.manager.sync_state.return_value = set()
        self.loop = ReconciliationLoop(
            self.manager,
            device_scanner=self.scanner,
            sys_evaluator=_NoWorkers(),  # ty: ignore[invalid-argument-type]
            recorder_config_store=self.store,
            interval=1.0,
        )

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

    def config_for(self, device: DeviceInfo) -> RecorderConfig | None:
        """Parse ``<config_dir>/<instance_id>.json`` if present, else ``None``."""
        path = self.store.config_path(device.stable_device_id)
        if not path.is_file():
            return None
        return RecorderConfig.model_validate_json(path.read_text(encoding="utf-8"))

    def active_workspaces(self) -> set[str]:
        """Workspace names across all config files currently on disk."""
        result: set[str] = set()
        if not self.config_dir.is_dir():
            return result
        for p in self.config_dir.glob("*.json"):
            result.add(
                RecorderConfig.model_validate_json(p.read_text(encoding="utf-8")).workspace_name
            )
        return result


@pytest.fixture
async def station(tmp_path: Path, station_db: Path) -> AsyncIterator[Station]:
    """The seeded station after its first cycle: the first microphone has its config file."""
    engine = create_station_engine(station_db)
    built = Station(engine, tmp_path / "workspace" / "config" / "recorder")
    await built.seed(tmp_path)
    await built.cycle()
    first_cfg = built.config_for(FIRST)
    assert first_cfg is not None
    assert first_cfg.workspace_name == "guard-test-tea"
    assert await built.workspace_name(FIRST) == "guard-test-tea"
    yield built
    await engine.dispose()


class TestAProfileFromTheApi:
    """The cheap microphone gets the same profile through the API (review H1, M3)."""

    async def test_it_waits_for_the_scan_and_takes_a_name_of_its_own(
        self, station: Station
    ) -> None:
        first_before = station.config_for(FIRST)
        assert first_before is not None
        await station.write(CHEAP, profile_slug="guard_test", enrollment_state="enrolled")

        await station.cycle(scan=None)  # the API committed after the scan

        assert station.config_for(CHEAP) is None
        assert station.config_for(FIRST) == first_before

        await station.cycle()  # the next scan claims a numbered name

        assert await station.workspace_name(CHEAP) == "guard-test-tea-2"
        cheap_cfg = station.config_for(CHEAP)
        assert cheap_cfg is not None
        assert cheap_cfg.workspace_name == "guard-test-tea-2"
        assert station.config_for(FIRST) == first_before  # never rewritten
        assert station.active_workspaces() == {"guard-test-tea", "guard-test-tea-2"}

    async def test_a_scan_that_keeps_failing_never_hands_it_the_first_name(
        self, station: Station
    ) -> None:
        first_before = station.config_for(FIRST)
        assert first_before is not None
        await station.write(CHEAP, profile_slug="guard_test", enrollment_state="enrolled")

        for _ in range(5):
            await station.cycle(scan=False)

        assert station.config_for(CHEAP) is None
        assert station.config_for(FIRST) == first_before

        await station.cycle()  # the card list can be read again

        cheap_cfg = station.config_for(CHEAP)
        assert cheap_cfg is not None
        assert cheap_cfg.workspace_name == "guard-test-tea-2"
        assert station.config_for(FIRST) == first_before


class TestAStaleName:
    """A stored name of another profile is the microphone's own: it records under it."""

    async def test_it_records_under_its_stored_name_and_takes_nobody_elses(
        self, station: Station
    ) -> None:
        first_before = station.config_for(FIRST)
        assert first_before is not None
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
        cheap_cfg = station.config_for(CHEAP)
        assert cheap_cfg is not None
        assert cheap_cfg.workspace_name == "old-profile-tea"
        assert station.config_for(FIRST) == first_before


def _record_a_segment(tmp_path: Path, workspace: str) -> Path:
    """A segment the Indexer has not listed yet, as the Recorder leaves it."""
    stream = tmp_path / "workspace" / "recorder" / workspace / "data" / "raw"
    stream.mkdir(parents=True, exist_ok=True)
    segment = stream / "2026-12-06T10-00-00Z_15s_1a2b3c4d_00000000.flac"
    segment.write_bytes(b"fLaC")
    return segment


class TestAProfileChange:
    """A changed profile never moves the workspace name, and never leaves the mic standing."""

    async def _switch_off_change_switch_on(self, station: Station) -> None:
        await station.write(FIRST, enabled=False)
        await station.cycle()
        assert station.config_for(FIRST) is None
        await station.write(FIRST, profile_slug="other_test")
        await station.cycle()
        await station.write(FIRST, enabled=True)
        await station.cycle()

    async def test_without_recordings(self, station: Station) -> None:
        await self._switch_off_change_switch_on(station)

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        cfg = station.config_for(FIRST)
        assert cfg is not None
        assert cfg.workspace_name == "guard-test-tea"
        assert cfg.profile_slug == "other_test"
        assert cfg.revision == 2

    async def test_with_segments_not_indexed_yet(self, station: Station, tmp_path: Path) -> None:
        segment = _record_a_segment(tmp_path, "guard-test-tea")

        await self._switch_off_change_switch_on(station)

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        cfg = station.config_for(FIRST)
        assert cfg is not None
        assert cfg.workspace_name == "guard-test-tea"
        assert (tmp_path / "workspace" / "recorder" / cfg.workspace_name) == segment.parents[2]

    async def test_while_recording(self, station: Station) -> None:
        """Hot profile change bumps revision in place without changing workspace_name."""
        await station.write(FIRST, profile_slug="other_test")

        for _ in range(3):
            await station.cycle()

        assert await station.workspace_name(FIRST) == "guard-test-tea"
        cfg = station.config_for(FIRST)
        assert cfg is not None
        assert cfg.workspace_name == "guard-test-tea"
        assert cfg.profile_slug == "other_test"
        assert cfg.revision == 2

    async def test_a_removed_profile_keeps_the_name(self, station: Station) -> None:
        """A removed profile frees no workspace name."""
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
        assert station.config_for(CHEAP) is None

    async def test_a_pending_microphone_is_still_enrolled(self, station: Station) -> None:
        async with station.sessions() as session:
            mic = await upsert_microphone(
                CHEAP, session, profile_slug="guard_test", enrollment_state="enrolled"
            )
            await session.commit()

        assert (mic.enrollment_state, mic.profile_slug) == ("enrolled", "guard_test")
        assert mic.workspace_name == "guard-test-tea-2"
