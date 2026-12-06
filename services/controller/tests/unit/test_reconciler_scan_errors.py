"""A read error of the hardware scan never stops a Recorder (reconciler.py, device_scanner.py).

A card list that cannot be read freezes the Recorders for the cycle: no
microphone is marked disconnected, no Recorder is started, stopped or
removed, and the workers are reconciled as always.  A card whose identity
cannot be read may be any connected microphone: while one is unknown, no
microphone is marked disconnected and no new one is created, and the cycle
goes on for everything else.  Each state is logged when it changes and
shown in the optional ``device_scan`` health component.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanError, ScanResult
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
from structlog.testing import capture_logs

MIC_ID = "0869-0389-00000000034F"

RECORDER = Tier2ServiceSpec(
    image="localhost/silvasonic_recorder:latest",
    name="silvasonic-recorder-mic",
    network="silvasonic-net",
    labels={
        "io.silvasonic.owner": "controller",
        "io.silvasonic.service": "recorder",
        "io.silvasonic.device_id": MIC_ID,
    },
    memory_limit="512m",
    cpu_limit=1.0,
    oom_score_adj=-999,
)


WORKER = Tier2ServiceSpec(
    image="localhost/silvasonic_birdnet:latest",
    name="silvasonic-birdnet",
    network="silvasonic-net",
    labels={
        "io.silvasonic.owner": "controller",
        "io.silvasonic.service": "birdnet",
        "io.silvasonic.device_id": "birdnet",
    },
    memory_limit="1g",
    cpu_limit=1.0,
    oom_score_adj=500,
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


@contextmanager
def _database(microphone: MagicMock) -> Generator[AsyncMock]:
    """A session whose query for connected microphones returns ``microphone``."""
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [microphone]
    session.execute = AsyncMock(return_value=result)
    with patch("silvasonic.controller.reconciler.get_session") as get_session:
        get_session.return_value.__aenter__ = AsyncMock(return_value=session)
        get_session.return_value.__aexit__ = AsyncMock()
        yield session


def _setup(
    scanner: MagicMock, workers: list[Tier2ServiceSpec] | None = None
) -> tuple[ReconciliationLoop, ContainerManager, MagicMock]:
    podman = MagicMock()
    podman.is_connected = True
    podman.list_containers_or_raise.return_value = [_running(RECORDER)]
    podman.list_managed_containers.return_value = [_running(RECORDER)]
    mgr = ContainerManager(podman)
    loop = ReconciliationLoop(
        mgr,
        device_scanner=scanner,
        hardware_evaluator=_Evaluator([RECORDER]),
        sys_evaluator=_Evaluator(workers or []),
        interval=1.0,
        grace_period_s=0.0,
    )
    microphone = MagicMock()
    microphone.hardware_id = MIC_ID
    microphone.connection_state = "connected"
    return loop, mgr, microphone


@pytest.mark.unit
@pytest.mark.asyncio
class TestScanErrors:
    async def test_an_unreadable_card_list_freezes_the_recorder_and_starts_the_worker(
        self,
    ) -> None:
        """The scan fails every cycle: the worker starts, the Recorder is left alone."""
        scanner = MagicMock()
        scanner.scan.side_effect = DeviceScanError("/proc/asound/cards: permission denied")
        loop, mgr, microphone = _setup(scanner, workers=[WORKER])
        # The worker runs once started (the start itself is mocked below).
        # Both listings: the strict one comes with the Podman timeout wagon.
        podman: Any = mgr._podman
        for listing in (podman.list_containers_or_raise, podman.list_managed_containers):
            listing.side_effect = [
                [_running(RECORDER)],
                [_running(RECORDER), _running(WORKER)],
                [_running(RECORDER), _running(WORKER)],
            ]
        loop._missing_microphones[MIC_ID] = 0.0  # missing long past the grace period
        health = HealthMonitor()
        loop.set_health(health)

        with (
            _database(microphone),
            patch.object(mgr, "start") as start,
            patch.object(mgr, "stop_and_remove") as stop,
            patch.object(mgr, "sync_state", wraps=mgr.sync_state) as sync,
            capture_logs() as logs,
        ):
            for _ in range(3):
                await loop._run_cycle_once()

        assert microphone.connection_state == "connected"
        assert [call.args[0].name for call in start.call_args_list] == [WORKER.name]
        stop.assert_not_called()
        for call in sync.call_args_list:
            desired, actual = call.args
            assert [spec.name for spec in desired] == [WORKER.name]
            assert RECORDER.name not in [c["name"] for c in actual], "out of the sync"
        assert loop._failed_cycles == 0, "the cycle ran for the workers"
        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1, "logged once, not per cycle"
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert "Recorders frozen" in component["details"]
        assert component["required"] is False

    async def test_a_running_recorder_with_a_stale_heartbeat_is_not_removed_while_frozen(
        self,
    ) -> None:
        """The heartbeat check does not see a frozen Recorder either."""
        scanner = MagicMock()
        scanner.scan.side_effect = DeviceScanError("/proc/asound/cards: I/O error")
        loop, mgr, microphone = _setup(scanner)

        checked: list[str] = []

        async def drop_all(actual: list[dict[str, object]], _redis: Any) -> list[Any]:
            checked.extend(str(c["name"]) for c in actual)
            return []

        loop._redis_url = "redis://test"
        with (
            _database(microphone),
            patch(
                "silvasonic.core.redis.get_redis_connection",
                new=AsyncMock(return_value=AsyncMock()),
            ),
            patch.object(loop, "_filter_healthy", side_effect=drop_all) as filtered,
            patch.object(mgr, "stop_and_remove") as stop,
        ):
            await loop._run_cycle_once()

        filtered.assert_awaited_once()
        assert RECORDER.name not in checked
        stop.assert_not_called()
        assert loop._failed_cycles == 0

    async def test_the_card_list_readable_again_is_logged_once_and_clears_the_health(
        self,
    ) -> None:
        scanner = MagicMock()
        scanner.scan.side_effect = [
            DeviceScanError("/proc/asound/cards: permission denied"),
            DeviceScanError("/proc/asound/cards: permission denied"),
            ScanResult(devices=[]),
            ScanResult(devices=[]),
        ]
        loop, mgr, microphone = _setup(scanner)
        loop._grace_period_s = 3600.0  # the empty scans start a grace period, no more
        health = HealthMonitor()
        loop.set_health(health)

        with _database(microphone), patch.object(mgr, "stop_and_remove"), capture_logs() as logs:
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

    async def test_an_unknown_card_marks_no_microphone_disconnected(self) -> None:
        """The cycle goes on; the running Recorder stays desired and is not touched."""
        scanner = MagicMock()
        scanner.scan.return_value = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        loop, mgr, microphone = _setup(scanner)
        health = HealthMonitor()
        loop.set_health(health)

        with (
            _database(microphone),
            patch("silvasonic.controller.reconciler.upsert_microphone") as upsert,
            patch.object(mgr, "start") as start,
            patch.object(mgr, "stop_and_remove") as stop,
            patch.object(mgr, "sync_state", wraps=mgr.sync_state) as sync,
            capture_logs() as logs,
        ):
            for _ in range(3):
                await loop._run_cycle_once()

        assert microphone.connection_state == "connected"
        assert MIC_ID not in loop._missing_microphones, "no grace period runs on"
        upsert.assert_not_called()
        start.assert_not_called()
        stop.assert_not_called()
        assert sync.call_count == 3
        assert loop._failed_cycles == 0
        unknown = [e for e in logs if e["event"] == "reconciler.cards_unknown"]
        assert len(unknown) == 1, "logged once, not every cycle"
        assert unknown[0]["unknown_cards"] == [2]
        assert unknown[0]["errors"] == {2: "card2: USB device went away"}
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert component["details"] == "cards not identified: [2]"

    async def test_the_card_known_again_is_the_same_microphone(self) -> None:
        """Once readable, its stable id is the one it had: nothing new, nothing gone."""
        scanner = MagicMock()
        device = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K",
            alsa_device="hw:2,0",
            usb_vendor_id="0869",
            usb_product_id="0389",
            usb_serial="00000000034F",
            usb_bus_path="1-2",
        )
        scanner.scan.side_effect = [
            ScanResult(devices=[], unknown_cards=[2]),
            ScanResult(devices=[device]),
        ]
        loop, mgr, microphone = _setup(scanner)
        upserted = MagicMock(profile_slug=None)

        with (
            _database(microphone),
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new=AsyncMock(return_value=upserted),
            ) as upsert,
            patch.object(mgr, "stop_and_remove") as stop,
            capture_logs() as logs,
        ):
            await loop._run_cycle_once()
            await loop._run_cycle_once()

        assert upsert.await_args is not None
        assert upsert.await_args.args[0].stable_device_id == MIC_ID
        assert microphone.connection_state == "connected"
        stop.assert_not_called()
        assert "reconciler.cards_known_again" in [e["event"] for e in logs]
