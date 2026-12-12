"""A read error of the hardware scan never removes a Recorder config file (reconciler.py).

A card list that cannot be read is unknown, not empty: nothing is written to
the database, so the desired Recorders of the last good scan stay desired,
orphan config-file removal is paused (``remove_orphans=False``), and workers
are reconciled as always.  A card whose identity cannot be read may be any
connected microphone: while one is unknown, no microphone is marked
disconnected and no new one is created.  Each state is logged when it changes
(damped when it flips) and shown in the optional ``device_scan`` health
component.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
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
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from structlog.testing import capture_logs

MIC_ID = "0869-0389-00000000034F"
OTHER_ID = "16d0-0b40-ABC"
UNREADABLE = DeviceScanError("/proc/asound/cards: permission denied")


def _worker_spec(name: str, service: str, device_id: str) -> Tier2ServiceSpec:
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
        oom_score_adj=500,
    )


def _recorder_cfg(instance_id: str, workspace_name: str) -> RecorderConfig:
    return RecorderConfig(
        contract_version=1,
        revision=1,
        instance_id=instance_id,
        profile_slug="ultramic_384_evo",
        workspace_name=workspace_name,
        device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:2,0"),
        audio=RecorderAudioConfig(sample_rate_hz=384_000, channels=1, sample_format="S16LE"),
        output_format="flac",
    )


RECORDER_CFG = _recorder_cfg(MIC_ID, "ultramic-384-evo-034f")
OTHER_CFG = _recorder_cfg(OTHER_ID, "other-abc")
WORKER = _worker_spec("silvasonic-birdnet", "birdnet", "birdnet")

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
    def __init__(self, items: list[Any]) -> None:
        self.items = items
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Any]:
        return list(self.items)


class _Podman:
    """The worker containers Podman lists as running; start and stop change them."""

    def __init__(self, mgr: ContainerManager, running: list[Tier2ServiceSpec]) -> None:
        self.running = {spec.name: _running(spec) for spec in running}
        self.started: list[str] = []
        self.stopped: list[str] = []
        podman: Any = mgr._podman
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
    """Podman with ``running`` workers, the database, and ``sync_state`` watched."""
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
    """Redis with ``heartbeats`` (worker id -> payload) for the worker heartbeat check."""
    redis = AsyncMock()
    redis.get = AsyncMock(
        side_effect=lambda key: heartbeats.get(key.removeprefix("silvasonic:status:"))
    )
    loop._redis_url = "redis://test"
    with patch("silvasonic.core.redis.get_redis_connection", new=AsyncMock(return_value=redis)):
        yield


def _hung() -> str:
    """A worker heartbeat that never changes: the worker stopped publishing."""
    return json.dumps({"timestamp": 1.0, "health": {"status": "ok"}})


def _loop(
    scans: list[ScanResult | DeviceScanError] | Callable[[], ScanResult],
    config_dir: Path,
    *,
    recorders: list[RecorderConfig] | None = None,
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
        hardware_evaluator=_Evaluator([RECORDER_CFG] if recorders is None else recorders),
        sys_evaluator=_Evaluator(workers or []),
        recorder_config_dir=config_dir,
        interval=1.0,
        grace_period_s=0.0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnreadableCardList:
    async def test_the_recorder_config_stays_and_the_worker_starts(self, tmp_path: Path) -> None:
        """The scan fails every cycle: Recorder config stays written, worker starts."""
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop([UNREADABLE] * 3, config_dir, workers=[WORKER])
        loop._missing_microphones[MIC_ID] = 0.0  # missing long past the grace period
        health = HealthMonitor()
        loop.set_health(health)

        with _world(loop, []) as (podman, sync), capture_logs() as logs:
            for _ in range(3):
                await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert podman.started == [WORKER.name]
        assert podman.stopped == []
        for call in sync.call_args_list:
            desired, _actual = call.args
            assert [spec.name for spec in desired] == [WORKER.name]
        assert loop._failed_cycles == 0
        events = [e["event"] for e in logs]
        assert events.count("reconciler.device_scan_failed") == 1, "logged once, not per cycle"
        component = health.get_status()["components"]["device_scan"]
        assert component["healthy"] is False
        assert "no Recorder stopped" in component["details"]
        assert component["required"] is False

    async def test_a_hung_worker_is_still_removed_during_scan_failure(self, tmp_path: Path) -> None:
        """Worker heartbeat monitoring continues even while hardware scans fail."""
        clock = _Clock()
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop([UNREADABLE] * 3, config_dir, workers=[WORKER])

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _heartbeats(loop, {"birdnet": _hung()}),
            _world(loop, [WORKER]) as (podman, _sync),
        ):
            await loop._run_cycle_once()
            clock.now += loop._stale_timeout_s + 1
            await loop._run_cycle_once()
            assert podman.stopped == [WORKER.name]
            # Removed after sync; next cycle starts it again
            await loop._run_cycle_once()
            assert podman.started == [WORKER.name]

    async def test_orphan_recorder_config_is_not_removed_while_scan_fails(
        self, tmp_path: Path
    ) -> None:
        """Without a card list no orphan config file is deleted; once readable, it is."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        store.write_if_changed(RECORDER_CFG)
        store.write_if_changed(OTHER_CFG)

        loop = _loop([UNREADABLE, UNREADABLE, ScanResult(devices=[DEVICE])], config_dir)

        with _world(loop, []) as (podman, _sync):
            await loop._run_cycle_once()
            await loop._run_cycle_once()
            assert (config_dir / f"{MIC_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()

            # Once the card list is readable again, the orphan config file is removed.
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert not (config_dir / f"{OTHER_ID}.json").exists()
        assert podman.stopped == []
        assert podman.started == []

    async def test_a_scan_that_fails_now_and_then_does_not_reset_the_worker_heartbeat_clock(
        self, tmp_path: Path
    ) -> None:
        """The scan fails once every 30 s; a hung worker is still stale after 45 s."""
        clock = _Clock()
        start = clock.now

        def scan() -> ScanResult:
            if (clock.now - start) % 30 == 0:
                raise UNREADABLE
            return ScanResult(devices=[DEVICE])

        config_dir = tmp_path / "config" / "recorder"
        loop = _loop(scan, config_dir, workers=[WORKER])
        removed_at: list[float] = []

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _heartbeats(loop, {"birdnet": _hung()}),
            _world(loop, [WORKER]) as (podman, _sync),
        ):
            for elapsed in range(0, 51, 5):
                clock.now = start + elapsed
                await loop._run_cycle_once()
                if elapsed == 30:
                    assert loop._heartbeat_seen[WORKER.name][1] == start, "clock kept"
                if podman.stopped and not removed_at:
                    removed_at.append(elapsed)

        assert removed_at == [50], "the first cycle more than 45 s after the last change"

    async def test_readable_again_is_logged_once_and_clears_the_health(
        self, tmp_path: Path
    ) -> None:
        good = ScanResult(devices=[DEVICE])
        loop = _loop([UNREADABLE, UNREADABLE, good, good], tmp_path / "config" / "recorder")
        health = HealthMonitor()
        loop.set_health(health)

        with _world(loop, []), capture_logs() as logs:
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

    async def test_a_scan_that_flips_every_cycle_logs_at_powers_of_two(
        self, tmp_path: Path
    ) -> None:
        """Changes 1, 2, 4, 8 are logged; after a quiet period the next one is again."""
        clock = _Clock()
        loop = _loop(
            [UNREADABLE, ScanResult(devices=[DEVICE])] * 5,
            tmp_path / "config" / "recorder",
        )

        with (
            patch("silvasonic.controller.reconciler.time", new=clock),
            _world(loop, []),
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
    async def test_an_unknown_card_marks_no_microphone_disconnected(self, tmp_path: Path) -> None:
        """The cycle goes on; the Recorder config stays written and nothing is stopped."""
        unknown = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop([unknown] * 3, config_dir)
        health = HealthMonitor()
        loop.set_health(health)

        with (
            _world(loop, []) as (podman, sync),
            patch("silvasonic.controller.reconciler.upsert_microphone") as upsert,
            capture_logs() as logs,
        ):
            for _ in range(3):
                await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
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

    async def test_unknown_cards_preserves_orphan_config_until_known_again(
        self, tmp_path: Path
    ) -> None:
        """L2 / K-01: in container mode too, unknown_cards pauses orphan config removal."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        store.write_if_changed(RECORDER_CFG)
        store.write_if_changed(OTHER_CFG)

        unknown = ScanResult(
            devices=[], unknown_cards=[2], errors={2: "card2: USB device went away"}
        )
        loop = _loop([unknown, unknown, ScanResult(devices=[DEVICE])], config_dir)
        health = HealthMonitor()
        loop.set_health(health)

        with _world(loop, []):
            await loop._run_cycle_once()
            await loop._run_cycle_once()
            assert (config_dir / f"{MIC_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()
            rec_held = health.get_status()["components"]["recorders"]
            assert rec_held["healthy"] is False
            assert "changes held: unidentified card 2" in rec_held["details"]

            # Once no card is unknown, the disabled/unlisted mic's config is removed.
            await loop._run_cycle_once()

        assert (config_dir / f"{MIC_ID}.json").is_file()
        assert not (config_dir / f"{OTHER_ID}.json").exists()
        assert "changes held" not in health.get_status()["components"]["recorders"]["details"]

    @pytest.mark.parametrize("fault", ["scan_error", "unknown_cards"])
    async def test_scan_fault_never_overwrites_existing_recorder_config(
        self, fault: str, tmp_path: Path
    ) -> None:
        """M1 / L2 / K-01: container mode also keeps existing configs untouched on scan fault."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        store.write_if_changed(RECORDER_CFG)
        cfg_path = config_dir / f"{MIC_ID}.json"
        before_bytes = cfg_path.read_bytes()
        before_ino = cfg_path.stat().st_ino

        changed_cfg = RECORDER_CFG.model_copy(
            update={"processing": RECORDER_CFG.processing.model_copy(update={"gain_db": 15.0})}
        )
        fault_outcome: DeviceScanError | ScanResult = (
            UNREADABLE
            if fault == "scan_error"
            else ScanResult(devices=[], unknown_cards=[2], errors={2: "card2: vanished"})
        )
        loop = _loop(
            [fault_outcome, ScanResult(devices=[DEVICE])], config_dir, recorders=[changed_cfg]
        )

        with _world(loop, []):
            await loop._run_cycle_once()
            assert cfg_path.read_bytes() == before_bytes
            assert cfg_path.stat().st_ino == before_ino
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["revision"] == 1

            await loop._run_cycle_once()
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert updated["revision"] == 2
            assert updated["processing"]["gain_db"] == 15.0
