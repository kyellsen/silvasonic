"""Unit tests for the registry of Tier 2 background workers."""

from __future__ import annotations

import re

import pytest
from silvasonic.controller.worker_registry import SYSTEM_WORKERS, BackgroundWorker
from silvasonic.core.schemas.analysis import ANALYZER_MODULES


def _worker(name: str) -> BackgroundWorker:
    (worker,) = [worker for worker in SYSTEM_WORKERS if worker.name == name]
    return worker


@pytest.mark.unit
class TestRegistry:
    """Every Tier 2 worker has limits and an OOM score (ADR-0020)."""

    def test_names_are_unique(self) -> None:
        names = [worker.name for worker in SYSTEM_WORKERS]
        assert len(names) == len(set(names))

    def test_birdnet_stays_first(self) -> None:
        """The singleton lifecycle system test takes the first entry."""
        assert SYSTEM_WORKERS[0].name == "birdnet"

    @pytest.mark.parametrize("worker", SYSTEM_WORKERS, ids=lambda worker: worker.name)
    def test_limits_and_qos(self, worker: BackgroundWorker) -> None:
        assert re.fullmatch(r"[1-9][0-9]*[mg]", worker.memory_limit)
        assert 0.0 < worker.cpu_limit <= 2.0
        # Analysis workers are expendable; the Recorder is protected at -999
        assert worker.oom_score_adj == 500
        assert worker.image == f"localhost/silvasonic_{worker.name}:latest"

    def test_every_analyzer_has_a_worker(self) -> None:
        """An analyzer that writes ``analysis_state`` is started by the Controller."""
        assert set(ANALYZER_MODULES) <= {worker.name for worker in SYSTEM_WORKERS}


@pytest.mark.unit
class TestBatsWorker:
    """The bat worker's entry."""

    def test_reads_recordings_and_owns_a_workspace(self) -> None:
        worker = _worker("bats")
        assert worker.needs_recorder_read_access is True
        assert worker.needs_own_workspace is True

    def test_is_switched_off_on_a_new_station(self) -> None:
        """Off until its limits are measured; BirdNET stays on."""
        assert _worker("bats").enabled_by_default is False
        assert _worker("birdnet").enabled_by_default is True
