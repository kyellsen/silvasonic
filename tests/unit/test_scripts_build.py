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
from unittest.mock import patch

import build
import compose as compose_module
import pytest
import yaml
from build import CI_UNUSED_SERVICES, FLEET_SERVER, FLEET_SERVER_IMAGE, services_to_build

_ROOT = Path(__file__).resolve().parents[2]

#: Containerfiles in services/ that no compose service of the station builds.
_NOT_IN_STATION_COMPOSE: dict[str, str] = {}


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
        """With the fleet on, every ``build:`` service is built."""
        missing = _built_services() - set(services_to_build(fleet=True))
        assert not missing, f"compose services with build: that just build skips: {missing}"

    def test_default_station_builds_all_but_the_fleet_agent(self) -> None:
        """Without a fleet URL only the Fleet-Agent is left out."""
        default = set(services_to_build(fleet=False))
        assert _built_services() - default == {"fleet-agent"}

    def test_gateway_is_built(self) -> None:
        """The image with the Station app is part of every build."""
        assert "gateway" in services_to_build(fleet=False)

    def test_nothing_is_built_twice(self) -> None:
        services = services_to_build(fleet=True)
        assert len(services) == len(set(services))

    def test_build_list_names_only_compose_services(self) -> None:
        """A name compose does not know would fail the build."""
        unknown = set(services_to_build(fleet=True)) - _built_services()
        assert not unknown, f"build list names services compose cannot build: {unknown}"


@pytest.mark.unit
class TestCiBuildsTheFleet:
    """``just ci`` omits unused images (``gateway``) and adds Fleet-Agent + fleet server."""

    def test_a_ci_run_adds_the_agent_and_the_server_and_skips_unused_images(self) -> None:
        station = services_to_build(fleet=True)
        ci = services_to_build(fleet=True, ci=True)

        expected = [s for s in station if s not in CI_UNUSED_SERVICES] + [FLEET_SERVER]
        assert ci == expected
        assert "gateway" not in ci
        assert "fleet-agent" in services_to_build(fleet=False, ci=True)

    def test_the_server_is_the_one_image_not_from_compose(self) -> None:
        """No station builds it: compose.yml has no service for it (lives in central/fleet)."""
        ci = set(services_to_build(fleet=True, ci=True))

        assert ci - _built_services() == {FLEET_SERVER}
        assert _built_services() - ci == CI_UNUSED_SERVICES
        assert build.FLEET_SERVER_CONTAINERFILE == "central/fleet/Containerfile"
        assert (_ROOT / build.FLEET_SERVER_CONTAINERFILE).is_file()

    def test_the_server_gets_the_name_the_tests_start_and_the_runs_label(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(build.BUILD_ID_VAR, "run-7")
        with patch.object(build.subprocess, "run") as run:
            run.return_value.returncode = 0
            build._build_fleet_server()

        command = run.call_args.args[0]
        assert command[:2] == ["podman", "build"]
        assert command[command.index("--tag") + 1] == FLEET_SERVER_IMAGE
        assert FLEET_SERVER_IMAGE == "localhost/silvasonic_fleet:latest"
        assert command[command.index("--label") + 1] == f"{build.BUILD_LABEL}=run-7"
        assert (_ROOT / command[command.index("--file") + 1]).is_file()

    def test_a_failed_server_build_fails_the_build(self) -> None:
        with patch.object(build.subprocess, "run") as run, pytest.raises(SystemExit):
            run.return_value.returncode = 1
            build._build_fleet_server()


def _compose_commands(monkeypatch: pytest.MonkeyPatch, service: str) -> list[list[str]]:
    """The podman-compose commands that building ``service`` runs, run by nobody."""
    monkeypatch.setattr(compose_module.shutil, "which", lambda _: "/usr/bin/podman-compose")
    # No .env of the checkout counts: only the environment the test sets.
    monkeypatch.setattr(compose_module, "load_env_value", lambda _: None)
    with patch.object(compose_module, "run_command") as run:
        run.return_value.returncode = 0
        build.build_compose_service(service)
    return [call.args[0] for call in run.call_args_list]


def _profiles(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command) if arg == "--profile"]


@pytest.mark.unit
class TestTheFleetAgentIsBuiltWithItsProfile:
    """podman-compose knows no service of a profile it was not given (gate run 9)."""

    def test_without_a_fleet_url_the_build_names_the_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As in ``just ci`` on GitHub and in a clone, where no station reports."""
        monkeypatch.delenv("SILVASONIC_FLEET_URL", raising=False)

        [command] = _compose_commands(monkeypatch, "fleet-agent")

        assert _profiles(command).count("fleet") == 1
        assert command[-2:] == ["build", "fleet-agent"]

    def test_with_a_fleet_url_the_profile_is_named_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")

        [command] = _compose_commands(monkeypatch, "fleet-agent")

        assert _profiles(command).count("fleet") == 1

    def test_the_other_services_keep_their_profiles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SILVASONIC_FLEET_URL", raising=False)

        [api] = _compose_commands(monkeypatch, "api")
        [birdnet] = _compose_commands(monkeypatch, "birdnet")

        assert "fleet" not in _profiles(api)
        assert "managed" in _profiles(birdnet)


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
