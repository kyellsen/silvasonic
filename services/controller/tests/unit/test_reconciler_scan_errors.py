"""A read error of the hardware scan never stops a Recorder (reconciler.py, device_scanner.py).

A card list that cannot be read is unknown, not empty: nothing is written to
the database, so the Recorders of the last good scan stay desired.  A missing
one is started, a hung one recreated, and none is stopped, not even one
without a desired spec; the workers are reconciled as always.  A card whose
identity cannot be read may be any connected microphone: while one is
unknown, no microphone is marked disconnected and no new one is created, and
the cycle goes on for everything else.  Each state is logged when it changes
(damped when it flips) and shown in the optional ``device_scan`` health
component.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.reconciler import (
    SCAN_QUIET_S,
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
from structlog.testing import capture_logs

MIC_ID = "0869-0389-00000000034F"
UNREADABLE = DeviceScanError("/proc/asound/cards: permission denied")


def _spec(name: str, service: str, device_id: str, oom: int) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": device_id,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=oom,
    )


RECORDER = _spec("silvasonic-recorder-mic", "recorder", MIC_ID, -999)
#: A Recorder of a microphone the last good scan did not see
OTHER = _spec("silvasonic-recorder-other", "recorder", "16d0-0b40-ABC", -999)
WORKER = _spec("silvasonic-birdnet", "birdnet", "birdnet", 500)

DEVICE = DeviceInfo(
    alsa_card_index=2,
    alsa_name="UltraMic 384K",
    alsa_device="hw:2,0",
    usb_vendor_id="0869",
    usb_product_id="0389",
    usb_serial="00000000034F",
    usb_bus_path="1-2",
)


def _running(spec: Tier2ServiceSpec) -> dict[str, object]:
    labels = {**spec.labels, "io.silvasonic.config_hash": spec.config_hash}
    return {"name": spec.name, "status": "running", "labels": labels}


class _Evaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    def __init__(self, specs: list[Tier2ServiceSpec]) -> None:
        self.specs = specs
        self.failed_hardware_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Tier2ServiceSpec]:
        return list(self.specs)


class _Podman:
    """The containers Podman lists as running; start and stop change them."""

    def __init__(self, mgr: ContainerManager, running: list[Tier2ServiceSpec]) -> None:
        self.running = {spec.name: _running(spec) for spec in running}
        self.started: list[str] = []
        self.stopped: list[str] = []
        podman: Any = mgr._podman
        # Both listings: the strict one comes with the Podman timeout wagon
        for listing in (podman.list_containers_or_raise, podman.list_managed_containers):
            listing.side_effect = lambda *_a, **_k: list(self.running.values())

    def start(self, spec: Tier2ServiceSpec) -> dict[str, object]:
        self.started.append(spec.name)
        self.running[spec.name] = _running(spec)
        return self.running[spec.name]

    def stop_and_remove(self, name: str, timeout: int = 10) -> bool:
        self.stopped.append(name)
        self.running.pop(name, None)
        return True


class _Clock:
    """Stands in for the ``time`` module in reconciler.py: a monotonic clock set by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@contextmanager
def _database(microphone: MagicMock) -> Generator[AsyncMock]:
    """A session whose query for connected microphones returns ``microphone``."""
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [microphone]
    session.execute = AsyncMock(return_value=result)
    with (
        patch("silvasonic.controller.reconciler.get_session") as get_session,
        patch(
            "silvasonic.controller.reconciler.upsert_microphone",
            new=AsyncMock(return_value=MagicMock(profile_slug=None)),
        ),
    ):
        get_session.return_value.__aenter__ = AsyncMock(return_value=session)
        get_session.return_value.__aexit__ = AsyncMock()
        yield session


@contextmanager
def _world(
    loop: ReconciliationLoop, running: list[Tier2ServiceSpec]
) -> Generator[tuple[_Podman, MagicMock]]:
    """Podman with ``running``, the database, and ``sync_state`` watched."""
    mgr = loop._manager
    podman = _Podman(mgr, running)
    microphone = MagicMock(hardware_id=MIC_ID, connection_state="connected")
    with (
        _database(microphone),
        patch.object(mgr, "start", side_effect=podman.start),
        patch.object(mgr, "stop_and_remove", side_effect=podman.stop_and_remove),
        patch.object(mgr, "sync_state", wraps=mgr.sync_state) as sync,
    ):
        yield podman, sync
    assert microphone.connection_state == "connected", "no microphone marked disconnected"


@contextmanager
def _heartbeats(loop: ReconciliationLoop, heartbeats: dict[str, str]) -> Generator[None]:
    """Redis with ``heartbeats`` (device id → payload) for the heartbeat check."""
    redis = AsyncMock()
    redis.get = AsyncMock(
        side_effect=lambda key: heartbeats.get(key.removeprefix("silvasonic:status:"))
    )
    loop._redis_url = "redis://test"
    with patch("silvasonic.core.redis.get_redis_connection", new=AsyncMock(return_value=redis)):
        yield


def _hung() -> str:
    """A heartbeat that never changes: its Recorder stopped publishing."""
    return json.dumps({"timestamp": 1.0, "health": {"status": "ok"}})


def _loop(
    scans: list[ScanResult | DeviceScanError] | Callable[[], ScanResult],
    *,
    recorders: list[Tier2ServiceSpec] | None = None,
    workers: list[Tier2ServiceSpec] | None = None,
) -> ReconciliationLoop:
    """A loop whose scanner returns or raises ``scans`` in turn."""
    scanner = MagicMock()
    scanner.scan.side_effect = scans
    podman = MagicMock()
    podman.is_connected = True
    return ReconciliationLoop(
        ContainerManager(podman),
        device_scanner=scanner,
        hardware_evaluator=_Evaluator([RECORDER] if recorders is None else recorders),
        sys_evaluator=_Evaluator(workers or []),
        interval=1.0,
        grace_period_s=0.0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnreadableCardList:
    async def test_the_recorder_stays_desired_and_the_worker_starts(self) -> None:
        """The scan fails every cycle: nothing is stopped, the worker starts."""
        loop = _loop([UNREADABLE] * 3, workers=[WORKER])
        loop._missing_microphones[MIC_ID] = 0.0  # missing long past the grace period
        health = HealthMonitor()
        loop.set_health(health)

        with _world(loop, [RECORDER]) as (podman, sync), capture_logs() as logs:
            for _ in range(3):
                await loop._run_cycle_once()

        assert podman.started == [WORKER.name]
        assert podman.stopped == []
        for call in sync.call_args_list:
            desired, actual = call.args
            assert [spec.name for spec in desired] == [RECORDER.name, WORKER.name]
            assert RECORDER.name in [c["name"] for c in actual]
        assert loop._failed_cycles == 0
        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1, "logged once, not per cycle"
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert "no Recorder stopped" in component["details"]
        assert component["required"] is False

    async def test_a_hung_recorder_is_recreated(self) -> None:
        """The heartbeat check runs on: a stale Recorder is stopped and started again."""
        clock = _Clock()
        loop = _loop([UNREADABLE] * 2)

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _heartbeats(loop, {MIC_ID: _hung()}),
            _world(loop, [RECORDER]) as (podman, _sync),
        ):
            await loop._run_cycle_once()
            clock.now += loop._stale_timeout_s + 1
            await loop._run_cycle_once()

        assert podman.stopped == [RECORDER.name]
        assert podman.started == [RECORDER.name]
        assert RECORDER.name in podman.running

    @pytest.mark.parametrize(
        "why",
        [
            # Podman's on-failure gave up: the container is exited, not listed as running
            pytest.param("exited after its retries", id="exited"),
            pytest.param("removed", id="removed"),
        ],
    )
    async def test_a_recorder_that_is_gone_is_started(self, why: str) -> None:
        loop = _loop([UNREADABLE])

        with _world(loop, []) as (podman, _sync):
            await loop._run_cycle_once()

        assert podman.started == [RECORDER.name], why
        assert podman.stopped == []

    async def test_a_running_recorder_without_a_desired_spec_is_not_stopped(self) -> None:
        """Without a card list nothing says its microphone is gone; once readable, it is."""
        loop = _loop([UNREADABLE, UNREADABLE, ScanResult(devices=[DEVICE])])

        with _world(loop, [RECORDER, OTHER]) as (podman, sync):
            await loop._run_cycle_once()
            await loop._run_cycle_once()
            assert podman.stopped == []
            for call in sync.call_args_list:
                _desired, actual = call.args
                assert OTHER.name not in [c["name"] for c in actual], "hidden from the sync"

            await loop._run_cycle_once()

        assert podman.stopped == [OTHER.name], "an orphan once the card list is readable"
        assert podman.started == []

    async def test_a_scan_that_fails_now_and_then_does_not_reset_the_heartbeat_clock(
        self,
    ) -> None:
        """The scan fails once every 30 s; a hung Recorder is still stale after 45 s."""
        clock = _Clock()
        start = clock.now

        def scan() -> ScanResult:
            if (clock.now - start) % 30 == 0:
                raise UNREADABLE
            return ScanResult(devices=[DEVICE])

        loop = _loop(scan)
        removed_at: list[float] = []

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _heartbeats(loop, {MIC_ID: _hung()}),
            _world(loop, [RECORDER]) as (podman, _sync),
        ):
            for elapsed in range(0, 51, 5):
                clock.now = start + elapsed
                await loop._run_cycle_once()
                if elapsed == 30:
                    assert loop._heartbeat_seen[RECORDER.name][1] == start, "clock kept"
                if podman.stopped and not removed_at:
                    removed_at.append(elapsed)

        assert removed_at == [50], "the first cycle more than 45 s after the last change"
        assert podman.started == [RECORDER.name]

    async def test_readable_again_is_logged_once_and_clears_the_health(self) -> None:
        good = ScanResult(devices=[DEVICE])
        loop = _loop([UNREADABLE, UNREADABLE, good, good])
        health = HealthMonitor()
        loop.set_health(health)

        with _world(loop, [RECORDER]), capture_logs() as logs:
            for _ in range(4):
                await loop._run_cycle_once()

        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1
        assert events.count("reconciler.device_scan_recovered") == 1
        assert health.get_status()["components"]["device_scan"] == {
            "healthy": True,
            "details": "ok",
            "required": False,
        }

    async def test_a_scan_that_flips_every_cycle_logs_at_powers_of_two(self) -> None:
        """Changes 1, 2, 4, 8 are logged; after a quiet period the next one is again."""
        clock = _Clock()
        loop = _loop([UNREADABLE, ScanResult(devices=[DEVICE])] * 5)

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _world(loop, [RECORDER]),
            capture_logs() as logs,
        ):
            for _ in range(8):
                clock.now += 1
                await loop._run_cycle_once()
            clock.now += SCAN_QUIET_S
            await loop._run_cycle_once()

        changes = [
            (e["event"], e["changes"])
            for e in logs
            if e["event"] in ("reconciler.device_scan_failed", "reconciler.device_scan_recovered")
        ]
        assert changes == [
            ("reconciler.device_scan_failed", 1),
            ("reconciler.device_scan_recovered", 2),
            ("reconciler.device_scan_recovered", 4),
            ("reconciler.device_scan_recovered", 8),
            ("reconciler.device_scan_failed", 1),
        ]


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnknownCards:
    async def test_an_unknown_card_marks_no_microphone_disconnected(self) -> None:
        """The cycle goes on; the running Recorder stays desired and is not touched."""
        unknown = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        loop = _loop([unknown] * 3)
        health = HealthMonitor()
        loop.set_health(health)

        with (
            _world(loop, [RECORDER]) as (podman, sync),
            patch("silvasonic.controller.reconciler.upsert_microphone") as upsert,
            capture_logs() as logs,
        ):
            for _ in range(3):
                await loop._run_cycle_once()

        assert MIC_ID not in loop._missing_microphones, "no grace period runs on"
        upsert.assert_not_called()
        assert podman.started == []
        assert podman.stopped == []
        assert sync.call_count == 3
        assert loop._failed_cycles == 0
        logged = [e for e in logs if e["event"] == "reconciler.cards_unknown"]
        assert len(logged) == 1, "logged once, not every cycle"
        assert logged[0]["unknown_cards"] == [2]
        assert logged[0]["errors"] == {2: "card2: USB device went away"}
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert component["details"] == "cards not identified: [2]"
