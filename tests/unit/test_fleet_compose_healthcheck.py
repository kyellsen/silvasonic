"""The fleet server template's healthcheck asks the public listener's address.

The public listener binds to ``SILVASONIC_FLEET_SERVER_HOST``, and one bound
to a LAN or tailnet address does not answer on loopback (review finding 9).
These tests run the healthcheck's shell command from
``deploy/fleet/compose.yml`` as the container does: compose turns ``$$``
into ``$``, ``sh -c`` runs the rest, and a stand-in ``curl`` records the URL
it was asked for.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "deploy" / "fleet" / "compose.yml"


def _command() -> str:
    compose = yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))
    kind, command = compose["services"]["fleet"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    # Compose's escape: "$$" is a literal "$" for the container's shell.
    return str(command).replace("$$", "$")


def _asked(tmp_path: Path, environment: dict[str, str]) -> str:
    """The URL the healthcheck hands to curl, with ``environment`` in the container."""
    record = tmp_path / "url"
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\nfor a; do last="$a"; done\nprintf %s "$last" > {record}\n')
    curl.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", **environment}
    subprocess.run(["sh", "-c", _command()], env=env, check=True, timeout=10)
    return record.read_text()


@pytest.mark.unit
class TestFleetHealthcheck:
    def test_it_asks_the_address_and_port_the_listener_binds_to(self, tmp_path: Path) -> None:
        env = {
            "SILVASONIC_FLEET_SERVER_HOST": "192.168.1.20",
            "SILVASONIC_FLEET_SERVER_PORT": "18000",
        }

        assert _asked(tmp_path, env) == "http://192.168.1.20:18000/api/v1/health"

    def test_without_settings_it_asks_loopback_on_the_default_port(self, tmp_path: Path) -> None:
        """Unset, the server binds every address, loopback included."""
        assert _asked(tmp_path, {}) == "http://127.0.0.1:8000/api/v1/health"

    def test_an_ipv6_address_goes_in_brackets(self, tmp_path: Path) -> None:
        env = {"SILVASONIC_FLEET_SERVER_HOST": "fd7a:115c:a1e0::1"}

        assert _asked(tmp_path, env) == "http://[fd7a:115c:a1e0::1]:8000/api/v1/health"
