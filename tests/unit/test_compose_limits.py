"""Unit tests: every service has its resource limits, in one place each (ADR-0020).

Tier 2 containers run with the limits of the Controller (``SYSTEM_WORKERS``,
``RecorderEnvConfig``); their ``managed`` blocks in ``compose.yml`` are
templates and must say the same.  Tier 1 containers run with the limits in
``compose.yml``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.controller.container_spec import _RECORDER_OOM_SCORE_ADJ, RecorderEnvConfig
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yml"


def _services() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))["services"]


def _mib(limit: str) -> int:
    number, unit = int(limit[:-1]), limit[-1].lower()
    return {"m": number, "g": number * 1024}[unit]


def _managed(service: dict[str, Any]) -> bool:
    return "managed" in service.get("profiles", [])


@pytest.mark.unit
class TestEveryServiceHasLimits:
    """AGENTS.md §1 and ADR-0020: memory and CPU for every container."""

    @pytest.mark.parametrize("name", sorted(_services()))
    def test_service_sets_memory_and_cpu(self, name: str) -> None:
        service = _services()[name]
        if name == "db-viewer":
            pytest.skip("a development tool in its own profile, retired with R11")
        assert service.get("mem_limit"), f"{name} has no mem_limit"
        assert service.get("cpus"), f"{name} has no cpus"


@pytest.mark.unit
class TestTemplatesSayWhatTheControllerRuns:
    """The managed blocks are documentation; the Controller's values are the ones in force."""

    @pytest.mark.parametrize("worker", SYSTEM_WORKERS, ids=lambda w: w.name)
    def test_worker_template_equals_registry(self, worker: Any) -> None:
        template = _services()[worker.name]
        assert _managed(template)
        assert _mib(template["mem_limit"]) == _mib(worker.memory_limit)
        assert float(template["cpus"]) == worker.cpu_limit
        assert template["oom_score_adj"] == worker.oom_score_adj

    def test_recorder_template_equals_recorder_defaults(self) -> None:
        template = _services()["recorder"]
        defaults = RecorderEnvConfig()
        assert _managed(template)
        assert _mib(template["mem_limit"]) == _mib(defaults.RECORDER_MEMORY_LIMIT)
        assert float(template["cpus"]) == defaults.RECORDER_CPU_LIMIT
        assert template["oom_score_adj"] == _RECORDER_OOM_SCORE_ADJ

    def test_every_managed_block_has_a_controller_source(self) -> None:
        managed = {name for name, service in _services().items() if _managed(service)}
        assert managed == {"recorder"} | {worker.name for worker in SYSTEM_WORKERS}
