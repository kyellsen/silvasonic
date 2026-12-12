"""A reconcile cycle that hangs is seen (reconciler.py).

A Podman call that hangs neither ends nor fails the cycle; the watchdog
reports it slow after ``CYCLE_SLOW_S`` and turns the ``reconciler``
component red after ``CYCLE_STUCK_S``, and back once the cycle ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller import reconciler as reconciler_module
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.reconciler import (
    CYCLE_SLOW_S,
    CYCLE_STUCK_S,
    CYCLE_WATCH_INTERVAL_S,
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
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


def _running(spec: Tier2ServiceSpec) -> dict[str, object]:
    labels = {**spec.labels, "io.silvasonic.config_hash": spec.config_hash}
    return {"name": spec.name, "status": "running", "labels": labels}


class _Evaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    def __init__(self, specs: list[Any]) -> None:
        self.specs = specs
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Any]:
        return list(self.specs)


@contextmanager
def _no_database() -> Generator[None]:
    with patch("silvasonic.controller.reconciler.get_session") as session:
        session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        session.return_value.__aexit__ = AsyncMock()
        yield


def _loop(mgr: Any, config_dir: Path | None = None) -> ReconciliationLoop:
    return ReconciliationLoop(
        mgr,
        hardware_evaluator=_Evaluator([]),
        sys_evaluator=_Evaluator([WORKER]),
        recorder_config_dir=config_dir,
        interval=1.0,
    )


@pytest.mark.unit
class TestCheckCycle:
    def test_the_limits(self) -> None:
        assert CYCLE_SLOW_S == 10.0
        assert CYCLE_STUCK_S == 180.0
        assert CYCLE_WATCH_INTERVAL_S == 5.0

    def test_between_cycles_nothing_is_reported(self) -> None:
        loop = _loop(MagicMock())
        health = HealthMonitor()
        loop.set_health(health)
        with capture_logs() as logs:
            loop.check_cycle()
        assert logs == []

    def test_slow_once_then_stuck_once_and_red(self) -> None:
        loop = _loop(MagicMock())
        health = HealthMonitor()
        loop.set_health(health)
        loop._cycle_started = time.monotonic() - (CYCLE_SLOW_S + 1)

        with capture_logs() as logs:
            loop.check_cycle()
            loop.check_cycle()
            assert [e["event"] for e in logs] == ["reconciler.cycle_slow"]
            assert health.get_status()["components"]["reconciler"]["healthy"] is True

            loop._cycle_started = time.monotonic() - (CYCLE_STUCK_S + 1)
            loop.check_cycle()
            loop.check_cycle()

        assert [e["event"] for e in logs] == ["reconciler.cycle_slow", "reconciler.cycle_stuck"]
        component = health.get_status()["components"]["reconciler"]
        assert component["healthy"] is False
        assert component["required"] is False
        assert component["details"] == "cycle running for 181 s"

    def test_a_fast_cycle_logs_nothing(self) -> None:
        loop = _loop(MagicMock())
        loop._cycle_started = time.monotonic()
        with capture_logs() as logs:
            loop._end_cycle()
        assert logs == []
        assert loop._cycle_started is None

    def test_a_slow_cycle_that_ended_unseen_is_logged_with_its_duration(self) -> None:
        loop = _loop(MagicMock())
        loop._cycle_started = time.monotonic() - (CYCLE_SLOW_S + 2)
        with capture_logs() as logs:
            loop._end_cycle()
        assert [e["event"] for e in logs] == ["reconciler.cycle_slow"]
        assert logs[0]["duration_s"] >= CYCLE_SLOW_S


@pytest.mark.unit
@pytest.mark.asyncio
class TestWatchdog:
    async def test_a_cycle_hung_in_a_thread_turns_red_and_recovers(self, tmp_path: Path) -> None:
        """The watchdog runs on the event loop while a Podman call hangs in its thread."""
        podman = MagicMock()
        podman.is_connected = True
        release = threading.Event()

        def hanging_listing(**filters: object) -> list[dict[str, object]]:
            release.wait(10)
            return [_running(WORKER)]

        podman.list_containers_or_raise.side_effect = hanging_listing
        mgr = ContainerManager(podman)
        loop = _loop(mgr, tmp_path / "config" / "recorder")
        health = HealthMonitor()
        loop.set_health(health)

        def reconciler() -> dict[str, Any]:
            return health.get_status()["components"]["reconciler"]

        async def until(condition: Any) -> None:
            for _ in range(400):
                if condition():
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("condition not reached")

        with (
            _no_database(),
            patch.object(mgr, "sync_state"),
            patch.object(reconciler_module, "CYCLE_SLOW_S", 0.05),
            patch.object(reconciler_module, "CYCLE_STUCK_S", 0.1),
            patch.object(reconciler_module, "CYCLE_WATCH_INTERVAL_S", 0.01),
            capture_logs() as logs,
        ):
            task = asyncio.create_task(loop.run())
            try:
                await until(lambda: reconciler()["healthy"] is False)
                assert reconciler()["details"].startswith("cycle running for")
                release.set()
                await until(lambda: reconciler()["healthy"] is True)
                assert reconciler()["details"] == "running"
            finally:
                release.set()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        events = [e["event"] for e in logs]
        assert events.count("reconciler.cycle_slow") == 1
        assert events.count("reconciler.cycle_stuck") == 1
        assert events.count("reconciler.cycle_recovered") == 1
