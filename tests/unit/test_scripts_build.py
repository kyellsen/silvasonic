"""Unit tests for scripts/build.py: ``just build`` builds every image the stack runs.

The gateway image (Caddy with the Station app inside) was missing from the
build list, so neither ``just build`` nor ``just ci`` ever built it; only the
Pi's playbook did, which takes every compose service with a ``build:``
section. These tests compare the build list with compose.yml and with the
Containerfiles in services/, so a new service cannot be left out again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from build import services_to_build

_ROOT = Path(__file__).resolve().parents[2]

#: Containerfiles in services/ that no compose service of the station builds.
_NOT_IN_STATION_COMPOSE = {
    "fleet": "the fleet server runs on its own host, not in the station's stack (ADR-0047)",
}


def _compose_services() -> dict[str, dict[str, Any]]:
    compose = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))
    return compose["services"]


def _built_services() -> set[str]:
    """Compose services with a ``build:`` section."""
    return {name for name, service in _compose_services().items() if "build" in service}


@pytest.mark.unit
class TestBuildList:
    """``just build`` builds what compose.yml can start."""

    def test_every_compose_build_is_built_when_everything_runs(self) -> None:
        """With the DB-Viewer and the fleet on, every ``build:`` service is built."""
        missing = _built_services() - set(services_to_build(db_viewer=True, fleet=True))
        assert not missing, f"compose services with build: that just build skips: {missing}"

    def test_default_station_builds_all_but_the_fleet_agent(self) -> None:
        """Without a fleet URL only the Fleet-Agent is left out."""
        default = set(services_to_build(db_viewer=True, fleet=False))
        assert _built_services() - default == {"fleet-agent"}

    def test_gateway_is_built(self) -> None:
        """The image with the Station app is part of every build."""
        assert "gateway" in services_to_build(db_viewer=False, fleet=False)

    def test_nothing_is_built_twice(self) -> None:
        services = services_to_build(db_viewer=True, fleet=True)
        assert len(services) == len(set(services))

    def test_build_list_names_only_compose_services(self) -> None:
        """A name compose does not know would fail the build."""
        unknown = set(services_to_build(db_viewer=True, fleet=True)) - _built_services()
        assert not unknown, f"build list names services compose cannot build: {unknown}"


@pytest.mark.unit
class TestContainerfiles:
    """Every Containerfile belongs to a compose service, or says why not."""

    def test_every_containerfile_is_built_by_compose_or_excepted(self) -> None:
        used = {
            Path(str(service["build"]["dockerfile"])).parent.name
            for service in _compose_services().values()
            if isinstance(service.get("build"), dict) and "dockerfile" in service["build"]
        }
        present = {path.parent.name for path in _ROOT.glob("services/*/Containerfile")}
        orphaned = present - used - set(_NOT_IN_STATION_COMPOSE)
        assert not orphaned, f"Containerfiles no compose service builds: {orphaned}"

    def test_exceptions_still_exist(self) -> None:
        """An exception for a removed service would hide nothing but stay forever."""
        for name in _NOT_IN_STATION_COMPOSE:
            assert (_ROOT / "services" / name / "Containerfile").is_file()
