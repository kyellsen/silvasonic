"""Unit tests for the container ports in compose.yml (finding N-01).

Each service reads its ``SILVASONIC_*_PORT`` variable as its own listen port
(pydantic-settings), and ``env_file: .env`` hands the container the value that
``.env`` meant as the host port. ``compose.yml`` therefore pins the container
port under ``environment:``; these tests keep that pin, the port mapping and
the healthcheck in step, so a changed host port cannot leave a service
unhealthy for good.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yml"

# Service -> the variable that is its host port in .env and its listen port.
_PORT_VARIABLES = {
    "controller": "SILVASONIC_CONTROLLER_PORT",
    "processor": "SILVASONIC_PROCESSOR_PORT",
    "api": "SILVASONIC_API_PORT",
}


def _service(name: str) -> dict[str, Any]:
    compose = yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))
    return compose["services"][name]


def _environment(service: dict[str, Any]) -> dict[str, str]:
    """Return ``environment:`` as a dict; compose allows the map and the list form."""
    env = service.get("environment") or {}
    if isinstance(env, list):
        return {key: value for key, _, value in (str(item).partition("=") for item in env)}
    return {str(key): str(value) for key, value in env.items()}


def _mapped_container_port(service: dict[str, Any], variable: str) -> str:
    """Return the container port of the ``ports:`` entry whose host port is ``variable``."""
    entries = [str(entry) for entry in service.get("ports", []) if f"${{{variable}:-" in str(entry)]
    assert len(entries) == 1, f"expected one ports entry with ${variable} as host port: {entries}"
    return entries[0].rsplit(":", 1)[1]


def _healthcheck_port(service: dict[str, Any]) -> str:
    """Return the port the healthcheck's URL targets inside the container."""
    test = service["healthcheck"]["test"]
    command = " ".join(str(part) for part in test) if isinstance(test, list) else str(test)
    match = re.search(r"https?://localhost:(\d+)", command)
    assert match is not None, f"healthcheck has no localhost URL with a port: {command}"
    return match.group(1)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "variable"), sorted(_PORT_VARIABLES.items()))
class TestContainerPortIsPinned:
    """The listen port the container sees is the one compose maps and probes."""

    def test_environment_pins_the_variable(self, name: str, variable: str) -> None:
        """``environment:`` overrides the host-port value that ``env_file:`` passes in."""
        assert variable in _environment(_service(name)), (
            f"{name}: {variable} must be pinned under environment:, "
            "or .env's host port becomes the listen port"
        )

    def test_pinned_port_matches_the_mapped_container_port(self, name: str, variable: str) -> None:
        """The service listens where the ``ports:`` mapping forwards to."""
        service = _service(name)
        assert _environment(service)[variable] == _mapped_container_port(service, variable)

    def test_pinned_port_matches_the_healthcheck(self, name: str, variable: str) -> None:
        """The healthcheck probes the port the service listens on."""
        service = _service(name)
        assert _environment(service)[variable] == _healthcheck_port(service)


@pytest.mark.unit
def test_controller_healthcheck_enables_native_http_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When compose probes Controller's HTTP /healthy endpoint, its env enables it.

    NativeControllerService opens zero TCP ports unless
    ``SILVASONIC_HEALTH_HTTP_ENABLED`` is truthy (ADR-0042 §2.4).  If
    ``compose.yml`` probes ``http://localhost:<port>/healthy`` without enabling
    it, ``controller`` never becomes healthy and services waiting on
    ``condition: service_healthy`` never start.
    """
    from silvasonic.controller.native_service import (
        HEALTH_HTTP_ENABLED_ENV,
        _is_native_health_http_enabled,
    )

    service = _service("controller")
    test = service["healthcheck"]["test"]
    command = " ".join(str(part) for part in test) if isinstance(test, list) else str(test)
    assert "/healthy" in command

    env = _environment(service)
    monkeypatch.delenv(HEALTH_HTTP_ENABLED_ENV, raising=False)
    if HEALTH_HTTP_ENABLED_ENV in env:
        monkeypatch.setenv(HEALTH_HTTP_ENABLED_ENV, env[HEALTH_HTTP_ENABLED_ENV])

    assert _is_native_health_http_enabled() is True, (
        "compose.yml probes controller's HTTP /healthy endpoint, so "
        f"services.controller.environment must set {HEALTH_HTTP_ENABLED_ENV} to a truthy value"
    )
