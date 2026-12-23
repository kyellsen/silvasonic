"""A reconcile cycle that hangs is seen (native_reconciler.py).

A hardware scan or filesystem call that hangs in its worker thread neither ends
nor fails the cycle; the watchdog reports it slow after ``CYCLE_SLOW_S`` and
turns the optional ``reconciler`` component red after ``CYCLE_STUCK_S``, and
back once the cycle ends.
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
from silvasonic.controller import native_reconciler as reconciler_module
from silvasonic.controller.device_scanner import ScanResult
from silvasonic.controller.native_reconciler import (
    CYCLE_SLOW_S,
    CYCLE_STUCK_S,
    CYCLE_WATCH_INTERVAL_S,
    MicrophoneStateEvaluator,
    NativeReconciliationLoop,
)
from silvasonic.controller.worker_markers import WORKER_MODULES
from silvasonic.core.database.models.system import Module
from silvasonic.core.health import HealthMonitor
from structlog.testing import capture_logs


class _EmptyEvaluator(MicrophoneStateEvaluator):
    async def evaluate(self, session: Any) -> list[Any]:
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()
        return []


@contextmanager
def _fake_database() -> Generator[None]:
    session = AsyncMock()

    async def fake_execute(stmt: Any) -> MagicMock:
        res = MagicMock()
        if "modules" in str(stmt):
            res.scalars.return_value.all.return_value = [
                Module(id=w, enabled=False) for w in WORKER_MODULES
            ]
        else:
            res.scalars.return_value.all.return_value = []
        return res

    session.execute = AsyncMock(side_effect=fake_execute)
    with patch("silvasonic.controller.native_reconciler.get_session") as get_session:
        get_session.return_value.__aenter__ = AsyncMock(return_value=session)
        get_session.return_value.__aexit__ = AsyncMock()
        yield


def _loop(tmp_path: Path, *, device_scanner: Any | None = None) -> NativeReconciliationLoop:
    return NativeReconciliationLoop(
        device_scanner=device_scanner,
        hardware_evaluator=_EmptyEvaluator(),
        recorder_config_dir=tmp_path / "config" / "recorder",
        recorder_dir=tmp_path / "recorder",
        worker_markers_dir=tmp_path / "config" / "modules",
        runtime_path=tmp_path / "runtime",
        interval=1.0,
    )


@pytest.mark.unit
class TestCheckCycle:
    def test_the_limits(self) -> None:
        assert CYCLE_SLOW_S == 10.0
        assert CYCLE_STUCK_S == 180.0
        assert CYCLE_WATCH_INTERVAL_S == 5.0

    def test_between_cycles_nothing_is_reported(self, tmp_path: Path) -> None:
        loop = _loop(tmp_path)
        health = HealthMonitor()
        loop.set_health(health)
        with capture_logs() as logs:
            loop.check_cycle()
        assert logs == []

    def test_slow_once_then_stuck_once_and_red(self, tmp_path: Path) -> None:
        loop = _loop(tmp_path)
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

    def test_a_fast_cycle_logs_nothing(self, tmp_path: Path) -> None:
        loop = _loop(tmp_path)
        loop._cycle_started = time.monotonic()
        with capture_logs() as logs:
            loop._end_cycle()
        assert logs == []
        assert loop._cycle_started is None

    def test_a_slow_cycle_that_ended_unseen_is_logged_with_its_duration(
        self, tmp_path: Path
    ) -> None:
        loop = _loop(tmp_path)
        loop._cycle_started = time.monotonic() - (CYCLE_SLOW_S + 2)
        with capture_logs() as logs:
            loop._end_cycle()
        assert [e["event"] for e in logs] == ["reconciler.cycle_slow"]
        assert logs[0]["duration_s"] >= CYCLE_SLOW_S


@pytest.mark.unit
@pytest.mark.asyncio
class TestWatchdog:
    async def test_a_cycle_hung_in_a_thread_turns_red_and_recovers(self, tmp_path: Path) -> None:
        """The watchdog runs on the event loop while a hardware scan hangs in its thread."""
        (tmp_path / "runtime").mkdir()
        release = threading.Event()
        scanner = MagicMock()

        def hanging_scan() -> ScanResult:
            release.wait(10)
            return ScanResult(devices=[])

        scanner.scan.side_effect = hanging_scan
        loop = _loop(tmp_path, device_scanner=scanner)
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
            _fake_database(),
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
