"""The reference Quadlet unit runs the same server as the compose template.

``deploy/fleet/silvasonic-fleet.container`` repeats what ``compose.yml``
sets for the fleet server: image, host network, database path, data
directory, healthcheck and limits. The two may not drift apart, so these
tests read both files and compare them. Whether Podman accepts the unit is
checked by hand with ``quadlet -dryrun`` (docs/deployment/fleet_server.md §1).
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "fleet"


class _UnitFile(configparser.ConfigParser):
    """Keys keep their case, as systemd reads them."""

    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _unit() -> configparser.ConfigParser:
    parser = _UnitFile(interpolation=None, strict=True)
    parser.read_string((_DEPLOY / "silvasonic-fleet.container").read_text(encoding="utf-8"))
    return parser


def _compose_fleet() -> dict[str, Any]:
    compose = yaml.safe_load((_DEPLOY / "compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["fleet"]


def _podman_args(unit: configparser.ConfigParser) -> dict[str, str]:
    pairs = (
        arg.removeprefix("--").split("=", 1) for arg in unit["Container"]["PodmanArgs"].split()
    )
    return dict(pairs)


@pytest.mark.unit
class TestFleetQuadlet:
    def test_it_runs_the_image_of_the_compose_template(self) -> None:
        assert _unit()["Container"]["Image"] == _compose_fleet()["image"]

    def test_it_uses_the_host_network(self) -> None:
        """The admin listener's loopback is the machine's own only on the host network."""
        assert _unit()["Container"]["Network"] == "host"
        assert _compose_fleet()["network_mode"] == "host"

    def test_it_puts_the_database_where_compose_does(self) -> None:
        unit = _unit()["Container"]
        compose = _compose_fleet()
        path = compose["environment"]["SILVASONIC_FLEET_SERVER_DB_PATH"]

        assert unit["Environment"] == f"SILVASONIC_FLEET_SERVER_DB_PATH={path}"
        target = unit["Volume"].split(":")[1]
        assert [volume.split(":")[1] for volume in compose["volumes"]] == [target]
        assert path.startswith(f"{target}/")

    def test_its_limits_are_those_of_compose(self) -> None:
        args = _podman_args(_unit())
        compose = _compose_fleet()

        assert args["memory"] == compose["mem_limit"]
        assert float(args["cpus"]) == float(compose["cpus"])

    def test_its_healthcheck_asks_the_public_health_route_on_the_default_port(self) -> None:
        unit = _unit()["Container"]
        compose = _compose_fleet()["healthcheck"]

        assert re.fullmatch(r"curl -fsS http://127\.0\.0\.1:8000/api/v1/health", unit["HealthCmd"])
        assert "/api/v1/health" in compose["test"][1]
        for key in ("interval", "timeout", "retries"):
            assert str(unit[f"Health{key.capitalize()}"]) == str(compose[key])
        assert unit["HealthStartPeriod"] == compose["start_period"]

    def test_systemd_waits_longer_than_podman_stops(self) -> None:
        """Otherwise systemd kills the container while Podman still stops it."""
        unit = _unit()
        stop = int(unit["Container"]["StopTimeout"])

        assert int(unit["Service"]["TimeoutStopSec"]) > stop
        assert unit["Service"]["Restart"] == "always"
