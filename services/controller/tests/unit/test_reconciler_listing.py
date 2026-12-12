"""A cycle whose Podman listing failed aborts (reconciler.py).

A listing that failed or timed out is not "nothing runs": the cycle aborts
before ``sync_state``, so no container is stopped, replaced or removed and
no short run is counted.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller import reconciler as reconciler_module
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import PodmanUnavailableError
from silvasonic.controller.reconciler import (
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from structlog.testing import capture_logs


def _spec(name: str, service: str) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": name,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=500,
    )


WORKER = _spec("silvasonic-bats", "bats")
RECORDER_CFG = RecorderConfig(
    contract_version=1,
    revision=1,
    instance_id="0869-0389-00000000CAFE",
    profile_slug="ultramic_384_evo",
    workspace_name="ultramic-384-evo-cafe",
    device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:1,0"),
    audio=RecorderAudioConfig(sample_rate_hz=48_000, channels=1, sample_format="S16LE"),
    output_format="flac",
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


@contextmanager
def _no_database() -> Generator[None]:
    with patch("silvasonic.controller.reconciler.get_session") as session:
        session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        session.return_value.__aexit__ = AsyncMock()
        yield


def _loop(mgr: Any, config_dir: Path) -> ReconciliationLoop:
    return ReconciliationLoop(
        mgr,
        hardware_evaluator=_Evaluator([RECORDER_CFG]),
        sys_evaluator=_Evaluator([WORKER]),
        recorder_config_dir=config_dir,
        interval=1.0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestFailedListing:
    async def test_no_worker_is_stopped_and_recorder_config_still_synced(
        self, tmp_path: Path
    ) -> None:
        podman = MagicMock()
        podman.is_connected = True
        listings: list[Any] = [
            [_running(WORKER)],
            PodmanUnavailableError("read timed out"),
            [_running(WORKER)],
        ]
        podman.list_containers_or_raise.side_effect = listings
        mgr = ContainerManager(podman)
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop(mgr, config_dir)
        health = HealthMonitor()
        loop.set_health(health)
        stats = MagicMock()
        loop.set_stats(stats)

        with (
            _no_database(),
            patch.object(mgr, "start") as start,
            patch.object(mgr, "stop_and_remove") as stop,
            patch.object(mgr, "sync_state", wraps=mgr.sync_state) as sync,
            capture_logs() as logs,
        ):
            await loop._run_cycle_once()
            await loop._run_cycle_once()  # the listing fails
            assert loop._failed_cycles == 1
            await loop._run_cycle_once()

        assert (config_dir / f"{RECORDER_CFG.instance_id}.json").is_file()
        start.assert_not_called()
        stop.assert_not_called()
        podman.containers.get.assert_not_called()
        assert sync.call_count == 2, "the failed cycle never reached sync_state"
        assert loop._backoff.short_runs() == {}
        events = [e["event"] for e in logs]
        assert "reconciler.listing_failed" in events
        assert "reconciler.short_run" not in events
        assert "reconciler.start_held" not in events
        stats.record_reconcile_error.assert_called_once()
        stats.record_container_start.assert_not_called()
        stats.record_container_stop.assert_not_called()
        assert loop._failed_cycles == 0

    async def test_a_listing_that_fails_aborts_before_any_start(self, tmp_path: Path) -> None:
        podman = MagicMock()
        podman.is_connected = True
        podman.list_containers_or_raise.side_effect = PodmanUnavailableError("down")
        mgr = ContainerManager(podman)
        config_dir = tmp_path / "config" / "recorder"
        loop = _loop(mgr, config_dir)
        with (
            _no_database(),
            pytest.raises(reconciler_module.CycleAbortedError),
        ):
            await loop._reconcile_once()
        assert (config_dir / f"{RECORDER_CFG.instance_id}.json").is_file()
        podman.create_and_start.assert_not_called()

    async def test_a_listing_that_keeps_failing_logs_at_powers_of_two(self, tmp_path: Path) -> None:
        """Ten failures in a row log four times; the working listing once; then from 1."""
        podman = MagicMock()
        podman.is_connected = True
        down = PodmanUnavailableError("not connected")
        podman.list_containers_or_raise.side_effect = [down] * 10 + [[], down, down]
        mgr = ContainerManager(podman)
        loop = _loop(mgr, tmp_path / "config" / "recorder")
        health = HealthMonitor()
        loop.set_health(health)

        with _no_database(), patch.object(mgr, "start"), capture_logs() as logs:
            for _ in range(10):
                await loop._run_cycle_once()
            failed_cycles = loop._failed_cycles
            for _ in range(3):
                await loop._run_cycle_once()

        events = [
            (e["event"], e["failures"])
            for e in logs
            if e["event"] in ("reconciler.listing_failed", "reconciler.listing_recovered")
        ]
        assert events == [
            ("reconciler.listing_failed", 1),
            ("reconciler.listing_failed", 2),
            ("reconciler.listing_failed", 4),
            ("reconciler.listing_failed", 8),
            ("reconciler.listing_recovered", 10),
            ("reconciler.listing_failed", 1),
            ("reconciler.listing_failed", 2),
        ]
        assert failed_cycles == 10, "every failed cycle still counts for the health"
        # Below UNHEALTHY_AFTER_FAILED_CYCLES again: the component as before
        component = health.get_status()["components"]["reconciler"]
        assert (component["healthy"], component["details"]) == (True, "running")
