"""System test: a card list that cannot be read stops no Recorder.

The other system tests run ``ReconciliationLoop`` without a ``DeviceScanner``,
so step 1 of a cycle (rescan the hardware) never runs in them.  This one runs
the whole cycle against a real Podman: a real ``DeviceScanner`` on a card list
file, the real ``ProfileMatcher`` and ``MicrophoneStateEvaluator`` on a
database of its own, and a Recorder the Controller starts itself.

Two things are faked, because the machine that runs this has no USB
microphone: what sysfs says about the card (``_get_usb_info_for_card``), and
the Recorder's source (the mock source, no ``/dev/snd``).

Skip conditions:
- Podman socket not available
- Recorder image not built
"""

from __future__ import annotations

import contextlib
import subprocess
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    RestartPolicy,
    Tier2ServiceSpec,
    build_recorder_spec,
)
from silvasonic.controller.device_scanner import DeviceScanner, UsbInfo
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper
from silvasonic.core.database.models.profiles import MicrophoneProfile
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import (
    create_station_engine,
    override_engine,
    reset_engine,
)
from silvasonic.core.health import HealthMonitor
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ._system_helpers import PODMAN_CLI_TIMEOUT_S, wait_until
from .conftest import (
    PODMAN_SOCKET,
    RECORDER_IMAGE,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    HwMicConfig,
    require_primary_mic,
    require_recorder_image,
    seed_primary_profile,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

OWNER = f"controller-test-{TEST_RUN_ID}"
RECORDER_NAME = f"silvasonic-recorder-scan-test-{TEST_RUN_ID}"
CARD_INDEX = 7
#: Short, so that the test can wait it out: a microphone missing from a
#: readable card list for this long is marked disconnected.
GRACE_PERIOD_S = 1.0


def _cards_with(mic: HwMicConfig) -> str:
    """A ``/proc/asound/cards`` that lists one USB microphone."""
    return (
        f" {CARD_INDEX} [r4             ]: USB-Audio - {mic.alsa_contains} test card\n"
        f"                      {mic.name} at usb-0000:00:14.0-3, high speed\n"
    )


NO_CARDS = "--- no soundcards ---\n"


def _mock_source_spec(microphone: Microphone, profile: MicrophoneProfile) -> Tier2ServiceSpec:
    """The Recorder spec the Controller builds, made runnable without a microphone."""
    spec = build_recorder_spec(microphone, profile)
    runnable = spec.model_copy(
        update={
            "image": RECORDER_IMAGE,
            "name": RECORDER_NAME,
            "environment": {**spec.environment, "SILVASONIC_RECORDER_MOCK_SOURCE": "true"},
            "labels": {**spec.labels, "io.silvasonic.owner": OWNER},
            "devices": [],
            "group_add": [],
            "privileged": False,
            # A killed Recorder stays down until the Controller starts it
            "restart_policy": RestartPolicy(name="no", max_retry_count=0),
            "memory_limit": "128m",
            "cpu_limit": 1.0,
        }
    )
    runnable.labels["io.silvasonic.config_hash"] = runnable.config_hash
    return runnable


@pytest.fixture
async def station(
    tmp_path: Path, system_network: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A database of this test's own behind ``get_session``, and the Controller's environment.

    Not the shared ``station_db``: the reconciler marks every connected
    microphone it does not see, and starts a Recorder for every enrolled one.
    """
    workspace = tmp_path / "workspace"
    (workspace / "database").mkdir(parents=True)
    monkeypatch.setenv("SILVASONIC_NETWORK", system_network)
    monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(workspace))
    monkeypatch.delenv("SILVASONIC_RECORDER_WORKSPACE_LOCAL", raising=False)

    engine = create_station_engine(workspace / "database" / "silvasonic.db")
    override_engine(engine)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        reset_engine()
        # While the loop still runs: aiosqlite's threads report to it
        await engine.dispose()


async def _microphones(
    factory: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str]]:
    """Connection state, enrollment state and hardware id of every microphone."""
    async with factory() as session:
        rows = (await session.execute(select(Microphone))).scalars().all()
        return [(m.connection_state, m.enrollment_state, m.hardware_id) for m in rows]


def _events(logs: Sequence[Mapping[str, object]]) -> list[object]:
    return [entry["event"] for entry in logs]


@pytest.mark.timeout(120)
class TestScanErrorRecovery:
    """Step 1 of a reconcile cycle against a card list that turns unreadable."""

    async def test_unreadable_card_list_keeps_and_restarts_the_recorder(
        self,
        tmp_path: Path,
        station: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Readable, unreadable, readable again, then empty.

        1. The card list names a microphone: it is enrolled and its Recorder
           starts.
        2. The card list is gone: the Recorder keeps running, untouched, and
           the microphone stays connected, also past the grace period.
        3. Killed from outside while the card list is still gone, the
           Recorder is started again.
        4. The card list is back: ``device_scan_recovered``, the Recorder is
           adopted as it is.
        5. The card list is readable and empty: now the microphone is marked
           disconnected and its Recorder stopped.  That is the difference
           between "nothing plugged in" and "cannot tell".
        """
        require_recorder_image()
        mic = require_primary_mic()

        # sysfs has no such card on this machine: say what it would say
        usb = UsbInfo(
            vendor_id=mic.vid,
            product_id=mic.pid,
            serial=f"scan-{TEST_RUN_ID}",
            bus_path="1-3",
        )
        monkeypatch.setattr(
            "silvasonic.controller.device_scanner._get_usb_info_for_card", lambda _index: usb
        )
        monkeypatch.setattr(
            "silvasonic.controller.reconciler.build_recorder_spec", _mock_source_spec
        )

        async with station() as session:
            await ConfigSeeder(defaults_path=seed_test_defaults(tmp_path)).seed(session)
            await ProfileBootstrapper(profiles_dir=seed_primary_profile(tmp_path)).seed(session)
            await session.commit()

        cards = tmp_path / "cards"
        cards.write_text(_cards_with(mic))

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=OWNER)
            health = HealthMonitor()
            loop = ReconciliationLoop(
                mgr,
                device_scanner=DeviceScanner(cards_path=cards),
                profile_matcher=ProfileMatcher(),
                interval=1.0,
                grace_period_s=GRACE_PERIOD_S,
            )
            loop.set_health(health)

            def scan_health() -> dict[str, object]:
                component: dict[str, object] = health.get_status()["components"]["device_scan"]
                return component

            def recorder_id() -> object:
                info = mgr.get(RECORDER_NAME)
                assert info is not None, "the Recorder is gone"
                assert info.get("status") == "running", f"the Recorder is {info.get('status')}"
                return info["id"]

            # 1. Readable: scan, match, enroll, start
            await loop._reconcile_once()
            connected = [("connected", "enrolled", f"{mic.vid}-{mic.pid}-scan-{TEST_RUN_ID}")]
            assert await _microphones(station) == connected
            first_id = recorder_id()
            assert scan_health()["healthy"] is True

            # 2. Unreadable: nothing is stopped, nothing is marked, also past the grace period
            cards.unlink()
            with capture_logs() as logs:
                await loop._reconcile_once()
                time.sleep(GRACE_PERIOD_S + 0.5)
                await loop._reconcile_once()
            assert recorder_id() == first_id, "the Recorder was replaced while the scan failed"
            assert await _microphones(station) == connected
            assert "container_manager.stopping_orphaned" not in _events(logs)
            assert _events(logs).count("reconciler.device_scan_failed") == 1
            assert scan_health()["healthy"] is False
            assert "no Recorder stopped" in str(scan_health()["details"])

            # 3. Killed from outside: started again although the scan still fails
            killed = subprocess.run(
                ["podman", "kill", RECORDER_NAME],
                capture_output=True,
                text=True,
                timeout=PODMAN_CLI_TIMEOUT_S,
            )
            assert killed.returncode == 0, killed.stderr
            wait_until(
                "the killed Recorder to end",
                lambda: (mgr.get(RECORDER_NAME) or {}).get("status") != "running",
                timeout=PODMAN_CLI_TIMEOUT_S,
                poll_interval=0.2,
            )
            await loop._reconcile_once()
            second_id = recorder_id()
            assert second_id != first_id, "the killed Recorder was not started again"
            assert await _microphones(station) == connected

            # 4. Readable again: said once, and the running Recorder is kept
            cards.write_text(_cards_with(mic))
            with capture_logs() as logs:
                await loop._reconcile_once()
            assert _events(logs).count("reconciler.device_scan_recovered") == 1
            assert recorder_id() == second_id
            assert await _microphones(station) == connected
            assert scan_health() == {"healthy": True, "details": "ok", "required": False}

            # 5. Readable and empty: this, and only this, takes the microphone away
            cards.write_text(NO_CARDS)
            await loop._reconcile_once()
            time.sleep(GRACE_PERIOD_S + 0.5)
            with capture_logs() as logs:
                await loop._reconcile_once()
            assert "reconciler.device_disconnected" in _events(logs)
            assert [state for state, _, _ in await _microphones(station)] == ["disconnected"]
            assert mgr.get(RECORDER_NAME) is None, "the Recorder of an unplugged microphone runs"
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(RECORDER_NAME).remove(force=True)
            client.close()
