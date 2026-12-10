"""Unit tests: every service has its resource limits, in one place each (ADR-0020).

Tier 2 containers run with the limits of the Controller (``SYSTEM_WORKERS``,
``RecorderEnvConfig``); their ``managed`` blocks in ``compose.yml`` are
templates and must say the same.  Tier 1 containers run with the limits in
``compose.yml``; the station play's migrate step repeats the migrate
service's.  Together the limits of a default station fit the default board,
a Raspberry Pi 5 with 4 GB (Kyell, 2026-12-06), with room left for the
kernel, Podman and the page cache.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.controller import birdnet_model
from silvasonic.controller.container_spec import (
    _RECORDER_OOM_SCORE_ADJ,
    RecorderEnvConfig,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_FILE = _ROOT / "compose.yml"
_STATION_PLAY = _ROOT / "deploy" / "prototype" / "station.yml"
_ADR = _ROOT / "docs" / "adr" / "0020-resource-limits-qos.md"

#: The profiles a station turns on: the play starts every service without a
#: profile and every one whose profile is here (``station.yml``,
#: ``silvasonic_profiles``; ``fleet`` with a fleet server's address).  The
#: developer database viewer's profile is not among them.
#: ``TestTheStationsProfiles`` binds the set to the play.
_STATION_PROFILES = {"managed", "fleet"}
#: A one-shot.  On a fresh start it ends before the services it precedes; on
#: an update or a rollout it runs beside the old stack (``just update``, the
#: play's migrate step), so for that moment the sum of the limits is higher
#: by its limit (ADR-0020 §2.1).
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


def _on_a_station(service: dict[str, Any]) -> bool:
    profiles = set(service.get("profiles", []))
    return not profiles or bool(profiles & _STATION_PROFILES)


def _as_shipped_today_mib() -> int:
    """The sum the ADR names for the station as shipped."""
    found = re.search(r"(\d+) MiB as shipped today", _ADR.read_text(encoding="utf-8"))
    assert found, f"{_ADR.name} names no sum 'as shipped today'"
    return int(found[1])


@pytest.mark.unit
class TestEveryServiceHasLimits:
    """AGENTS.md §1 and ADR-0020: memory and CPU for every container."""

    @pytest.mark.parametrize("name", sorted(_services()))
    def test_service_sets_memory_and_cpu(self, name: str) -> None:
        service = _services()[name]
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

    def test_a_station_override_leaves_the_template_at_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A station's way back to 512m is its own; the template says the default."""
        monkeypatch.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", "512m")
        assert RecorderEnvConfig().RECORDER_MEMORY_LIMIT == "512m"

        self.test_recorder_template_equals_recorder_defaults()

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
            if _on_a_station(service) and not _managed(service) and name not in _ONE_SHOTS
        }
        recorders = _RECORDERS_ON_A_DEFAULT_STATION * _mib(
            _recorder_default("RECORDER_MEMORY_LIMIT")
        )
        workers = sum(_mib(worker.memory_limit) for worker in SYSTEM_WORKERS)

        shipped = sum(tier1.values()) + recorders + workers
        parts = (
            f"Tier 1 {tier1}, {_RECORDERS_ON_A_DEFAULT_STATION} Recorders {recorders}, "
            f"workers {workers}"
        )

        assert shipped <= _DEFAULT_STATION_BUDGET_MIB, (
            f"{shipped} MiB of limits on a default station: {parts}"
        )
        assert shipped == _as_shipped_today_mib(), (
            f"{shipped} MiB as shipped today, the ADR names {_as_shipped_today_mib()}: {parts}"
        )


def _station_tasks() -> list[dict[str, Any]]:
    (play,) = yaml.safe_load(_STATION_PLAY.read_text(encoding="utf-8"))
    return play["tasks"]


@pytest.mark.unit
class TestTheStationsProfiles:
    """The budget counts the services of the profiles the play turns on, no more, no fewer."""

    def test_the_budget_knows_every_profile_of_the_play(self) -> None:
        (expression,) = [
            task["vars"]["silvasonic_profiles"]
            for task in _station_tasks()
            if "silvasonic_profiles" in task.get("vars", {})
        ]
        # A Jinja list expression: ['managed'] + (['fleet'] if ... else []).
        named = set(re.findall(r"\[\s*'([^']+)'\s*\]", expression))

        assert named, f"no profile found in {expression!r}"
        assert named == _STATION_PROFILES


@pytest.mark.unit
class TestTheBirdnetRuleUsesTheseNumbers:
    """``auto`` chooses BirdNET's model from the same budget (``controller.birdnet_model``)."""

    def test_reserve_recorders_and_tier1(self) -> None:
        tier1 = sum(
            _mib(service["mem_limit"])
            for name, service in _services().items()
            if _on_a_station(service) and not _managed(service) and name not in _ONE_SHOTS
        )

        assert tier1 == birdnet_model.TIER1_LIMITS_MIB
        assert birdnet_model.HOST_RESERVE_MIB == 4030 - _DEFAULT_STATION_BUDGET_MIB
        assert birdnet_model.RECORDERS_ON_A_DEFAULT_STATION == _RECORDERS_ON_A_DEFAULT_STATION


@pytest.mark.unit
class TestTheStationPlaysMigrateStep:
    """The play runs the migrate step itself, beside the old stack, with compose.yml's limits."""

    def test_its_limits_are_the_migrate_services(self) -> None:
        tasks = [
            task
            for task in _station_tasks()
            if "podman" in str(task.get("ansible.builtin.command"))
        ]
        (step,) = [task for task in tasks if "silvasonic-database-migrate-preflight" in str(task)]
        argv = step["ansible.builtin.command"]["argv"]
        service = _services()["database-migrate"]

        assert _mib(argv[argv.index("--memory") + 1]) == _mib(service["mem_limit"])
        assert float(argv[argv.index("--cpus") + 1]) == float(service["cpus"])
