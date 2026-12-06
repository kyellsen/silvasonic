"""Unit tests: every service has its resource limits, in one place each (ADR-0020).

Tier 2 containers run with the limits of the Controller (``SYSTEM_WORKERS``,
``RecorderEnvConfig``); their ``managed`` blocks in ``compose.yml`` are
templates and must say the same.  Tier 1 containers run with the limits in
``compose.yml``.  Together the limits of a default station fit the default
board, a Raspberry Pi 5 with 4 GB (Kyell, 2026-12-06), with room left for the
kernel, Podman and the page cache.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from silvasonic.controller.container_spec import (
    _RECORDER_OOM_SCORE_ADJ,
    RecorderEnvConfig,
    build_recorder_spec,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yml"

#: Development tools, not part of a station's budget; they need limits all the
#: same while they run in the default profile (R11 retires them).
_DEV_TOOLS = {"web-mock", "db-viewer"}
#: A one-shot that ends before every service it precedes starts.
_ONE_SHOTS = {"database-migrate"}
#: Microphones of a default station: one at 48 kHz, one ultrasonic.
_RECORDERS_ON_A_DEFAULT_STATION = 2
#: What the limits of a default station may add up to on a 4 GB board.  The
#: board shows about 4030 MiB (the 8 GB one shows 8062 MiB); about 1.4 GiB is
#: left for the kernel, systemd, the Podman service, conmon and the page cache.
_DEFAULT_STATION_BUDGET_MIB = 2560


def _recorder_default(field: str) -> Any:
    """The Recorder's default, whatever the environment or ``.env`` overrides.

    A station's override (``SILVASONIC_RECORDER_MEMORY_LIMIT=512m``, the way
    back from 256m) is its own decision and outside the default's budget.
    """
    return RecorderEnvConfig.model_fields[field].default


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
        assert _managed(template)
        assert _mib(template["mem_limit"]) == _mib(_recorder_default("RECORDER_MEMORY_LIMIT"))
        assert float(template["cpus"]) == _recorder_default("RECORDER_CPU_LIMIT")
        assert template["oom_score_adj"] == _RECORDER_OOM_SCORE_ADJ

    def test_every_managed_block_has_a_controller_source(self) -> None:
        managed = {name for name, service in _services().items() if _managed(service)}
        assert managed == {"recorder"} | {worker.name for worker in SYSTEM_WORKERS}


@pytest.mark.unit
class TestDefaultStationFitsFourGigabytes:
    """Limits are ceilings, not reservations; their sum still has to fit the board."""

    def test_sum_of_limits_fits_the_budget(self) -> None:
        services = _services()
        tier1 = {
            name: _mib(service["mem_limit"])
            for name, service in services.items()
            if not _managed(service) and name not in _DEV_TOOLS | _ONE_SHOTS
        }
        recorders = _RECORDERS_ON_A_DEFAULT_STATION * _mib(
            _recorder_default("RECORDER_MEMORY_LIMIT")
        )
        workers = sum(_mib(worker.memory_limit) for worker in SYSTEM_WORKERS)

        total = sum(tier1.values()) + recorders + workers

        assert total <= _DEFAULT_STATION_BUDGET_MIB, (
            f"{total} MiB of limits on a default station: Tier 1 {tier1}, "
            f"{_RECORDERS_ON_A_DEFAULT_STATION} Recorders {recorders}, workers {workers}"
        )


@pytest.mark.unit
class TestAStationOverride:
    """``SILVASONIC_RECORDER_MEMORY_LIMIT`` takes a station back to 512m in one line."""

    def test_the_override_reaches_the_recorder_spec(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", "512m")
        microphone = MagicMock()
        microphone.hardware_id = "0869-0389-00000000034F"
        microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
        profile = MagicMock()
        profile.slug = "ultramic_384_evo"
        profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}

        spec = build_recorder_spec(microphone, profile)

        assert spec.memory_limit == "512m"

    def test_the_budget_judges_the_default_not_the_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", "512m")

        assert _recorder_default("RECORDER_MEMORY_LIMIT") == "256m"
