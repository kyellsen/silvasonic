"""A broken status file is reported in health and never removes Recorder config (ADR-0041, rc2).

With the native Rust Recorder (ADR-0042, ADR-0051), the Controller learns
Recorder health strictly from ``<runtime>/<instance>/status.json`` and NEVER
starts, stops, restarts, or removes a Recorder process, unit, or config file in
response to a missing, stale, malformed, or unreadable status file or runtime
directory.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.native_reconciler import (
    MicrophoneStateEvaluator,
    NativeReconciliationLoop,
    StatusFilesMonitor,
)
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.worker_markers import WORKER_MODULES
from silvasonic.core.database.models.system import Module
from silvasonic.core.health import HealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus

DEVICE_ID = "0869-0389-00000000034F"


class _StaticRecorders(MicrophoneStateEvaluator):
    def __init__(self, configs: list[RecorderConfig]) -> None:
        super().__init__()
        self._configs = configs

    async def evaluate(self, session: Any) -> list[RecorderConfig]:
        return list(self._configs)


def _empty_modules_session() -> AsyncMock:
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
    return session


def _stale_file(runtime: Path) -> None:
    """A valid typed status file that has not changed for an hour."""
    (runtime / DEVICE_ID).mkdir()
    path = runtime / DEVICE_ID / STATUS_FILE
    old = time.time() - 3600.0
    beat = HeartbeatPayload(
        service="recorder",
        instance_id=DEVICE_ID,
        timestamp=old,
        health={"status": "ok", "live": True, "components": {}},
        activity="recording",
        meta={},
        interval_s=10.0,
        recorder=RecorderStatus(
            state="recording",
            start_count=1,
            frames_dropped=0,
            segments_promoted=1,
            config_revision=1,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )
    path.write_text(beat.model_dump_json(), encoding="utf-8")
    os.utime(path, (old, old))


def _garbage_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    (runtime / DEVICE_ID / STATUS_FILE).write_text("{not json", encoding="utf-8")


def _unreadable_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    path = runtime / DEVICE_ID / STATUS_FILE
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o000)


def _directory_instead_of_file(runtime: Path) -> None:
    (runtime / DEVICE_ID / STATUS_FILE).mkdir(parents=True)


def _missing_file(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()


def _runtime_gone(runtime: Path) -> None:
    runtime.rmdir()


def _runtime_is_a_file(runtime: Path) -> None:
    runtime.rmdir()
    runtime.write_text("", encoding="utf-8")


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


@pytest.mark.unit
class TestBrokenStatusFileReportsHealthAndNeverDisruptsRecorder:
    """Any broken status file or runtime dir is reported unhealthy without disrupting recording."""

    @pytest.mark.parametrize("state", list(BROKEN_STATES), ids=list(BROKEN_STATES))
    async def test_recorder_config_kept_across_broken_status_states(
        self, state: str, tmp_path: Path
    ) -> None:
        """Three cycles over 100 s: health reports unhealthy, config stays untouched."""
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        BROKEN_STATES[state](runtime)
        config_dir = tmp_path / "config" / "recorder"

        cfg = RecorderConfig(
            contract_version=1,
            revision=1,
            instance_id=DEVICE_ID,
            profile_slug="ultramic_384_evo",
            workspace_name="ultramic-384-evo-034f",
            device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:2,0"),
            audio=RecorderAudioConfig(sample_rate_hz=384_000, channels=1, sample_format="S16LE"),
            output_format="flac",
        )

        mono_now = 1_000.0
        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([cfg]),
            recorder_config_store=RecorderConfigStore(
                config_dir, recorder_dir=tmp_path / "recorder"
            ),
            worker_markers_dir=tmp_path / "config" / "modules",
            recorder_health=RecorderHealthMonitor(
                runtime, freshness=Freshness(monotonic=lambda: mono_now)
            ),
            status_files_monitor=StatusFilesMonitor(
                runtime, freshness=Freshness(monotonic=lambda: mono_now)
            ),
            runtime_path=runtime,
            interval=1.0,
        )
        loop.set_health(health)

        db_session = _empty_modules_session()
        try:
            with (
                patch("silvasonic.controller.native_reconciler.get_session") as session,
                patch(
                    "silvasonic.controller.native_reconciler.asyncio.to_thread",
                    new_callable=AsyncMock,
                    side_effect=lambda fn, *a, **kw: fn(*a, **kw),
                ),
            ):
                session.return_value.__aenter__ = AsyncMock(return_value=db_session)
                session.return_value.__aexit__ = AsyncMock()
                for _ in range(3):
                    await loop._reconcile_once()
                    assert (config_dir / f"{DEVICE_ID}.json").is_file()
                    rec_comp = health.get_status()["components"]["recorders"]
                    assert rec_comp["healthy"] is False, state
                    assert rec_comp["required"] is False, state
                    mono_now += 50.0
        finally:
            if runtime.is_dir():
                runtime.chmod(0o700)
                for path in runtime.rglob("*"):
                    path.chmod(0o700)
