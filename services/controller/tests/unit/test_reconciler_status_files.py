"""A status file never stops a running Recorder (ADR-0041 §5, stage 1a).

Stage 1a writes every heartbeat to ``<runtime>/<instance>/status.json`` as
well as to Redis; the watchdog still judges a Recorder by its Redis
heartbeat.  Whatever happens to the file or its directory — missing, never
changing, unreadable, garbage, the whole directory gone — a Recorder whose
Redis heartbeat is fresh keeps recording, also long past the 45 s grace in
which a missing heartbeat would stop it.

Stage 1b moves the watchdog onto the files; it rewrites this test for the
rule it decides then, and may not drop it.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.reconciler import (
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.runtime_status import STATUS_FILE

DEVICE_ID = "0869-0389-00000000034F"
NAME = "silvasonic-recorder-ultramic-034f"
GRACE_S = 45.0


class _NoSpecs(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    def __init__(self) -> None:
        pass

    async def evaluate(self, session: Any) -> list[Any]:
        return []


def _stale_file(runtime: Path) -> None:
    """A status file that has not changed for an hour."""
    (runtime / DEVICE_ID).mkdir()
    path = runtime / DEVICE_ID / STATUS_FILE
    path.write_text(json.dumps({"timestamp": time.time() - 3600, "health": {"status": "ok"}}))
    old = time.time() - 3600
    os.utime(path, (old, old))


def _garbage_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    (runtime / DEVICE_ID / STATUS_FILE).write_text("{not json")


def _unreadable_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    path = runtime / DEVICE_ID / STATUS_FILE
    path.write_text("{}")
    path.chmod(0o000)


def _directory_instead_of_file(runtime: Path) -> None:
    (runtime / DEVICE_ID / STATUS_FILE).mkdir(parents=True)


def _missing_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()


def _runtime_gone(runtime: Path) -> None:
    runtime.rmdir()


def _runtime_is_a_file(runtime: Path) -> None:
    runtime.rmdir()
    runtime.write_text("")


def _runtime_unreadable(runtime: Path) -> None:
    runtime.chmod(0o000)


BROKEN_STATES: dict[str, Callable[[Path], None]] = {
    "missing file": _missing_file,
    "stale file": _stale_file,
    "garbage file": _garbage_file,
    "unreadable file": _unreadable_file,
    "directory instead of file": _directory_instead_of_file,
    "runtime directory gone": _runtime_gone,
    "runtime path is a file": _runtime_is_a_file,
    "runtime directory unreadable": _runtime_unreadable,
}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.unit
class TestStatusFileNeverStopsARecorder:
    """Fresh Redis heartbeat, broken status file: the Recorder is never stopped."""

    @pytest.mark.parametrize("state", list(BROKEN_STATES), ids=list(BROKEN_STATES))
    async def test_recorder_keeps_running(
        self, state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three cycles over 100 s, twice the grace: no stop, the Recorder stays in the list."""
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        BROKEN_STATES[state](runtime)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime))
        monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", str(runtime))

        container = {
            "name": NAME,
            "status": "running",
            "labels": {
                "io.silvasonic.service": "recorder",
                "io.silvasonic.device_id": DEVICE_ID,
            },
        }
        mgr = MagicMock()
        mgr.list_managed.return_value = [container]
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_NoSpecs(),
            sys_evaluator=_NoSpecs(),
            interval=1.0,
            redis_url="redis://fake:6379/0",
            stale_timeout_s=GRACE_S,
        )

        clock = _Clock()
        beat = {"n": 0}

        async def fresh_heartbeat(key: str) -> bytes | None:
            # A new timestamp on every read: the Recorder publishes every interval.
            if key != f"silvasonic:status:{DEVICE_ID}":
                return None
            beat["n"] += 1
            return json.dumps(
                {"timestamp": 1_000.0 + beat["n"], "health": {"status": "ok"}}
            ).encode()

        redis = AsyncMock()
        redis.get = fresh_heartbeat
        try:
            with (
                patch(
                    "silvasonic.controller.reconciler.time",
                    SimpleNamespace(monotonic=clock, time=time.time),
                ),
                patch("silvasonic.controller.reconciler.get_session") as session,
                patch(
                    "silvasonic.core.redis.get_redis_connection",
                    new_callable=AsyncMock,
                    return_value=redis,
                ),
                patch(
                    "silvasonic.controller.reconciler.asyncio.to_thread",
                    new_callable=AsyncMock,
                    side_effect=lambda fn, *a, **kw: fn(*a, **kw),
                ),
            ):
                session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
                session.return_value.__aexit__ = AsyncMock()
                for _ in range(3):
                    await loop._reconcile_once()
                    _desired, actual = mgr.sync_state.call_args.args
                    assert [c["name"] for c in actual] == [NAME]
                    clock.now += 50.0
        finally:
            if runtime.is_dir():
                runtime.chmod(0o700)
                for path in runtime.rglob("*"):
                    path.chmod(0o700)

        mgr.stop_and_remove.assert_not_called()
        assert beat["n"] == 3  # the watchdog did judge the Recorder, by Redis
        assert loop._unhealthy_since == {}
