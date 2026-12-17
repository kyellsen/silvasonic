"""The reference Quadlet unit runs the same server as the compose template.

``deploy/fleet/silvasonic-fleet.container`` repeats what ``compose.yml``
sets for the fleet server: image, host network, database path, data
directory, healthcheck and limits, and hardens the container runtime
(``DropCapability=ALL``, ``NoNewPrivileges=true``, ``ReadOnly=true`` with
``Tmpfs=/tmp``, ``TimeoutStartSec=300``, and an optional second environment
file for notification channels). The two may not drift apart, so these tests
read both files and compare them. Whether Podman accepts the unit is checked
by hand with ``quadlet -dryrun`` (docs/deployment/fleet_server.md §1).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
import yaml

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "fleet"
_QUADLET_BIN = Path("/usr/libexec/podman/quadlet")


def _unit() -> dict[str, dict[str, list[str]]]:
    """Parse ``silvasonic-fleet.container`` as a systemd unit, preserving repeated keys."""
    sections: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    current: str | None = None
    for raw_line in (
        (_DEPLOY / "silvasonic-fleet.container").read_text(encoding="utf-8").splitlines()
    ):
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            sections[current][key.strip()].append(value.strip())
    return sections


def _one(unit: dict[str, dict[str, list[str]]], section: str, key: str) -> str:
    values = unit[section].get(key, [])
    assert len(values) == 1, f"expected one [{section}] {key}=, got {values!r}"
    return values[0]


def _compose_fleet() -> dict[str, Any]:
    compose = yaml.safe_load((_DEPLOY / "compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["fleet"]


def _podman_args(unit: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    tokens = [tok for raw in unit["Container"].get("PodmanArgs", []) for tok in raw.split()]
    pairs = (arg.removeprefix("--").split("=", 1) for arg in tokens)
    return dict(pairs)


@pytest.mark.unit
class TestFleetQuadlet:
    def test_it_runs_the_image_of_the_compose_template(self) -> None:
        assert _one(_unit(), "Container", "Image") == _compose_fleet()["image"]

    def test_it_uses_the_host_network(self) -> None:
        """The admin listener's loopback is the machine's own only on the host network."""
        assert _one(_unit(), "Container", "Network") == "host"
        assert _compose_fleet()["network_mode"] == "host"

    def test_it_puts_the_database_where_compose_does(self) -> None:
        unit = _unit()
        compose = _compose_fleet()
        path = compose["environment"]["SILVASONIC_FLEET_SERVER_DB_PATH"]

        assert f"SILVASONIC_FLEET_SERVER_DB_PATH={path}" in unit["Container"].get("Environment", [])
        target = _one(unit, "Container", "Volume").split(":")[1]
        assert [volume.split(":")[1] for volume in compose["volumes"]] == [target]
        assert path.startswith(f"{target}/")

    def test_its_limits_are_those_of_compose(self) -> None:
        args = _podman_args(_unit())
        compose = _compose_fleet()

        assert args["memory"] == compose["mem_limit"]
        assert float(args["cpus"]) == float(compose["cpus"])

    def test_its_healthcheck_asks_the_public_health_route_on_the_default_port(self) -> None:
        unit = _unit()
        compose = _compose_fleet()["healthcheck"]

        assert re.fullmatch(
            r"curl -fsS http://127\.0\.0\.1:8000/api/v1/health",
            _one(unit, "Container", "HealthCmd"),
        )
        assert "/api/v1/health" in compose["test"][1]
        for key in ("interval", "timeout", "retries"):
            assert _one(unit, "Container", f"Health{key.capitalize()}") == str(compose[key])
        assert _one(unit, "Container", "HealthStartPeriod") == compose["start_period"]

    def test_systemd_waits_longer_than_podman_stops(self) -> None:
        """Otherwise systemd kills the container while Podman still stops it.

        Stop timeout goes through ``PodmanArgs=--stop-timeout=...`` rather than
        ``[Container] StopTimeout=`` so the unit loads on Podman 4.9 Quadlet
        (Ubuntu 24.04 / Debian) as well as Podman 5/6.
        """
        unit = _unit()
        assert "StopTimeout" not in unit["Container"], (
            "Quadlet [Container] StopTimeout= is unsupported on Podman 4.9; "
            "use PodmanArgs=--stop-timeout=<seconds> instead"
        )
        stop = int(_podman_args(unit)["stop-timeout"])

        assert int(_one(unit, "Service", "TimeoutStopSec")) > stop
        assert _one(unit, "Service", "Restart") == "always"

    def test_container_is_hardened_and_allows_image_pull_startup_timeout(self) -> None:
        """F5: dropped caps, no new privileges, read-only rootfs with /tmp, start timeout."""
        unit = _unit()
        container = unit["Container"]

        assert "ALL" in container.get("DropCapability", [])
        assert _one(unit, "Container", "NoNewPrivileges") == "true"
        assert _one(unit, "Container", "ReadOnly") == "true"
        assert any(
            entry == "/tmp" or entry.startswith("/tmp:") for entry in container.get("Tmpfs", [])
        )
        assert int(_one(unit, "Service", "TimeoutStartSec")) == 300

    def test_second_optional_environment_file_for_notification_channels(self) -> None:
        """F5 (H1): optional notify.env uses [Service] EnvironmentFile=- + PodmanArgs=--env=.

        Quadlet's [Container] EnvironmentFile= has no '-' optional prefix and
        treats '-/...' as a relative path; Quadlet on Podman 4.9 also ignores
        a bare (value-less) [Container] Environment=KEY. Loading notify.env via
        systemd's [Service] EnvironmentFile=- and forwarding it via
        PodmanArgs=--env=SILVASONIC_FLEET_SERVER_NOTIFY_URLS works identically
        on Podman 4.9 and on current Podman releases without leaking host env.
        """
        unit = _unit()
        container_env_files = unit["Container"].get("EnvironmentFile", [])
        assert len(container_env_files) == 1
        assert container_env_files[0].startswith("/")

        service_env_files = unit["Service"].get("EnvironmentFile", [])
        assert len(service_env_files) == 1
        assert service_env_files[0].startswith("-/")
        assert "notify" in service_env_files[0].lower()

        container_envs = unit["Container"].get("Environment", [])
        assert all("=" in entry for entry in container_envs), (
            f"Bare Environment=KEY is ignored by Podman 4.9 Quadlet; use PodmanArgs=--env=KEY: "
            f"{container_envs!r}"
        )
        assert _podman_args(unit).get("env") == "SILVASONIC_FLEET_SERVER_NOTIFY_URLS"

    def test_quadlet_dryrun_accepts_unit_and_emits_valid_hardened_execstart(
        self, tmp_path: Path
    ) -> None:
        """F5 (H1): real quadlet -dryrun produces absolute --env-file paths and hardening flags."""
        quadlet = str(_QUADLET_BIN) if _QUADLET_BIN.is_file() else shutil.which("quadlet")
        if not quadlet:
            pytest.skip("quadlet generator binary not installed")

        unit_dir = tmp_path / "quadlet"
        unit_dir.mkdir()
        src = _DEPLOY / "silvasonic-fleet.container"
        (unit_dir / src.name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

        result = subprocess.run(
            [quadlet, "-dryrun", "-user"],
            env={"QUADLET_UNIT_DIRS": str(unit_dir), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"quadlet -dryrun failed:\n{result.stderr}"
        output = result.stdout

        assert "EnvironmentFile=-/etc/silvasonic-fleet/notify.env" in output
        exec_lines = [line for line in output.splitlines() if line.startswith("ExecStart=")]
        assert len(exec_lines) == 1, f"Expected one ExecStart line, got:\n{output}"
        exec_start = exec_lines[0]

        env_files = re.findall(r"--env-file(?:=|\s+)(\S+)", exec_start)
        assert env_files == ["/etc/silvasonic-fleet/fleet.env"], (
            f"Unexpected --env-file args in ExecStart: {env_files!r}"
        )
        assert "/-/" not in exec_start
        assert re.search(
            r"(?:--env|-e)(?:=|\s+)SILVASONIC_FLEET_SERVER_NOTIFY_URLS(?:\s|$)", exec_start
        )
        assert re.search(r"--cap-drop(?:=|\s+)(?:all|ALL)\b", exec_start)
        assert re.search(r"--security-opt(?:=|\s+)no-new-privileges", exec_start)
        assert "--read-only" in exec_start
        assert re.search(r"--tmpfs(?:=|\s+)/tmp(?::|\s|$)", exec_start)
        assert re.search(r"--stop-timeout(?:=|\s+)30\b", exec_start)
