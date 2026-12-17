"""Unit tests: compose.yml environment values never arrive as literal ``${...}`` (F1).

On stations running ``podman-compose`` 1.3.0 (Debian Trixie), ``rec_subs()``
copies unset keys of a service's ``environment:`` mapping into ``subs_dict``
before expanding them. Any self-referential ``VAR: ${VAR:-default}`` where
``VAR`` is absent from ``.env`` and the host environment therefore expands to
the literal string ``"${VAR:-default}"``, crashing ``fleet-agent`` at settings
load.

The fix removes interpolation defaults from ``environment:`` altogether:
pass-through variables are listed with no value (``KEY:``), so Compose passes
them only when the operator set them and the service's own settings supply the
single source of defaults.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import compose as compose_mod
import pytest
import yaml
from silvasonic.fleet_agent.settings import load_settings

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_FILE = _ROOT / "compose.yml"

#: Pattern matching Compose variable defaults (``${VAR:-...}`` or ``${VAR-...}``).
_INTERP_DEFAULT = re.compile(r"\$\{[^}]+:-?[^}]*\}")
#: Pattern matching any ``${VAR...}`` reference.
_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)[^}]*\}")


def _raw_services() -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))
    return dict(data["services"])


def _environment_items(service: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Return ``(key, value)`` pairs from a service's ``environment:`` map or list."""
    env = service.get("environment")
    if not env:
        return []
    if isinstance(env, dict):
        return [(str(k), None if v is None else str(v)) for k, v in env.items()]
    items: list[tuple[str, str | None]] = []
    for entry in env:
        text = str(entry)
        if "=" in text:
            k, _, v = text.partition("=")
            items.append((k, v))
        else:
            items.append((text, None))
    return items


def _simulate_podman_compose_1_3_0_env(
    service: dict[str, Any], host_env: dict[str, str]
) -> dict[str, str | None]:
    """Simulate ``podman-compose`` 1.3.0 ``rec_subs()`` on a service's ``environment:``.

    In 1.3.0, ``rec_subs`` ran ``subs_dict.update(svc_envs)`` before expanding
    ``svc_envs``, so an unset self-referential ``KEY: ${KEY:-default}`` found
    its own unexpanded template in ``subs_dict`` and returned it literally.
    """
    env_dict = dict(_environment_items(service))
    subs_dict: dict[str, Any] = dict(host_env)
    svc_envs = {k: v for k, v in env_dict.items() if k not in subs_dict}
    # 1.3.0 bug: inserted unexpanded svc_envs before substituting them.
    subs_dict.update(svc_envs)

    def _expand_one(raw: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            expr = match.group(0)[2:-1]
            if ":-" in expr:
                name, default = expr.split(":-", 1)
                val = subs_dict.get(name)
                return str(val) if val not in (None, "") else default
            if "-" in expr:
                name, default = expr.split("-", 1)
                return (
                    str(subs_dict[name])
                    if name in subs_dict and subs_dict[name] is not None
                    else default
                )
            val = subs_dict.get(expr)
            return "" if val is None else str(val)

        return re.sub(r"\$\{[^}]+\}", _repl, raw)

    return {k: (None if v is None else _expand_one(v)) for k, v in env_dict.items()}


def _resolve_via_compose_script(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dotenv_text: str,
) -> dict[str, dict[str, Any]]:
    """Resolve ``compose.yml`` via ``scripts/compose.py`` and ``podman-compose config``."""
    work = tmp_path / "station"
    work.mkdir()
    (work / "compose.yml").write_text(_COMPOSE_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    (work / ".env").write_text(dotenv_text, encoding="utf-8")
    (work / "workspace").mkdir()
    rt = work / "rt"
    net_helper = work / "net-helper"
    net_helper.mkdir()

    # Clear station variables that could leak from the developer's shell.
    for key in list(os.environ):
        if key.startswith("SILVASONIC_"):
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(work / "workspace"))
    monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(rt))
    monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_DIR", str(net_helper))

    captured_cmd: list[str] = []

    def capture(
        cmd: list[str], cwd: Path | str | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        captured_cmd[:] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    def read_work_env(key: str) -> str | None:
        for line in (work / ".env").read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, _, v = stripped.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
        return None

    with (
        patch.object(compose_mod, "PROJECT_ROOT", work),
        patch.object(compose_mod, "load_env_value", side_effect=read_work_env),
        patch.object(compose_mod, "run_command", side_effect=capture),
    ):
        compose_mod.compose("config")

    assert captured_cmd, "scripts/compose.py did not invoke podman-compose"
    # podman-compose config does not accept --podman-run-args on all versions;
    # keep the exact compose files and profiles selected by scripts/compose.py.
    config_cmd = [arg for arg in captured_cmd if not arg.startswith("--podman-run-args=")]
    result = subprocess.run(
        config_cmd,
        cwd=work,
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = yaml.safe_load(result.stdout)
    return dict(parsed["services"])


@pytest.mark.unit
class TestComposeEnvironmentInterpolation:
    """No service environment relies on Compose default interpolation or receives literal ``${``."""

    def test_no_service_environment_uses_default_interpolation_or_self_reference(self) -> None:
        """No service uses ``${VAR:-default}`` or self-referential ``${VAR}`` in environment."""
        offenders: list[str] = []
        for service_name, service in sorted(_raw_services().items()):
            for key, value in _environment_items(service):
                if value is None:
                    continue
                if _INTERP_DEFAULT.search(value):
                    offenders.append(f"{service_name}.{key}={value!r} (default interpolation)")
                elif key in _VAR_REF.findall(value):
                    offenders.append(f"{service_name}.{key}={value!r} (self-reference)")
        assert offenders == [], (
            "Service environment entries must not use ${VAR:-default} or self-reference "
            "(podman-compose 1.3.0 passes them literally when unset): " + ", ".join(offenders)
        )

    def test_podman_compose_1_3_0_simulation_has_no_literal_dollar_brace(self) -> None:
        """Under podman-compose 1.3.0 semantics without optional .env keys, no '${' survives."""
        station_env = {
            "SILVASONIC_WORKSPACE_PATH": "/srv/silvasonic/workspace",
            "SILVASONIC_PODMAN_SOCKET": "/run/user/1000/podman/podman.sock",
            "SILVASONIC_RUNTIME_PATH": "/run/silvasonic",
            "SILVASONIC_NETWORK_HELPER_DIR": "/run/silvasonic-network-helper",
            "SILVASONIC_FLEET_URL": "https://fleet.silvasonic.de",
            "SILVASONIC_FLEET_TOKEN": "sft_" + "a" * 43,
            # Intentionally absent: SILVASONIC_HEARTBEAT_INTERVAL_S,
            # SILVASONIC_FLEET_REPORT_INTERVAL_S, SILVASONIC_FLEET_ALLOW_HTTP,
            # SILVASONIC_DEVELOPMENT_MODE.
        }
        literals: list[str] = []
        for service_name, service in sorted(_raw_services().items()):
            resolved = _simulate_podman_compose_1_3_0_env(service, station_env)
            for key, value in resolved.items():
                if value is not None and "${" in value:
                    literals.append(f"{service_name}.{key}={value!r}")
        assert literals == [], f"Literal interpolation survived: {literals}"

    def test_compose_config_via_scripts_compose_has_no_literal_dollar_brace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Resolving compose.yml via scripts/compose.py leaves no '${' in any environment."""
        if not shutil.which("podman-compose"):
            pytest.skip("podman-compose not installed")

        dotenv = (
            "SILVASONIC_PODMAN_SOCKET=/run/user/1000/podman/podman.sock\n"
            "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'a' * 43}\n"
        )
        services = _resolve_via_compose_script(tmp_path, monkeypatch, dotenv)
        assert "fleet-agent" in services, "scripts/compose.py must enable profile 'fleet'"

        literals: list[str] = []
        for service_name, service in sorted(services.items()):
            for key, value in _environment_items(service):
                if value is not None and "${" in value:
                    literals.append(f"{service_name}.{key}={value!r}")
        assert literals == [], f"Resolved compose config contains literal '${{': {literals}"

    def test_fleet_agent_optional_vars_are_passthrough_and_settings_supply_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """fleet-agent passes optional keys only when set; its own settings supply the defaults."""
        fleet_agent = _raw_services()["fleet-agent"]
        env_map = dict(_environment_items(fleet_agent))

        passthrough_keys = (
            "SILVASONIC_FLEET_URL",
            "SILVASONIC_FLEET_TOKEN",
            "SILVASONIC_FLEET_REPORT_INTERVAL_S",
            "SILVASONIC_FLEET_ALLOW_HTTP",
            "SILVASONIC_HEARTBEAT_INTERVAL_S",
            "SILVASONIC_DEVELOPMENT_MODE",
        )
        for key in passthrough_keys:
            assert key in env_map, f"fleet-agent missing pass-through key {key}"
            assert env_map[key] is None, (
                f"fleet-agent.{key} must be pass-through (no default in compose.yml), "
                f"got {env_map[key]!r}"
            )

        # Simulate container start when operator set only URL and TOKEN in .env.
        for key in list(os.environ):
            if key.startswith(("SILVASONIC_", "CREDENTIALS_DIRECTORY")):
                monkeypatch.delenv(key, raising=False)
        operator_env = {
            "SILVASONIC_FLEET_URL": "https://fleet.silvasonic.de",
            "SILVASONIC_FLEET_TOKEN": "sft_" + "a" * 43,
        }
        for key, value in env_map.items():
            if value is not None:
                monkeypatch.setenv(key, value)
            elif key in operator_env:
                monkeypatch.setenv(key, operator_env[key])

        service_settings, agent_settings, error = load_settings()
        assert error is None
        assert agent_settings is not None
        assert service_settings.HEARTBEAT_INTERVAL_S == 10.0
        assert agent_settings.REPORT_INTERVAL_S == 60.0
        assert agent_settings.ALLOW_HTTP is False
        assert agent_settings.URL == "https://fleet.silvasonic.de"
