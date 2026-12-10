"""Unit tests for deploying silvasonic-network-helper on prototype stations.

Verifies that ``deploy/network-helper/silvasonic-network-helper.service`` keeps
the socket path and resource/OOM limits required by ADR-0020 and ADR-0048, and
that ``deploy/prototype/station.yml`` installs, configures, enables, and starts
the unit safely without disturbing running Recorders.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.core.schemas import network

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIT_PATH = _REPO_ROOT / "deploy" / "network-helper" / "silvasonic-network-helper.service"
_PLAYBOOK_PATH = _REPO_ROOT / "deploy" / "prototype" / "station.yml"


def _parse_systemd_unit(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse a systemd unit file, preserving repeated keys such as ``Environment``."""
    sections: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    current_section: str | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1]
            continue
        if current_section is not None and "=" in line:
            key, value = line.split("=", 1)
            sections[current_section][key.strip()].append(value.strip())
    return sections


def _unit_env(unit: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    """Extract ``Environment=KEY=VALUE`` entries from a parsed ``[Service]`` section."""
    env: dict[str, str] = {}
    for entry in unit["Service"].get("Environment", []):
        key, value = entry.split("=", 1)
        env[key] = value
    return env


def _station_tasks() -> list[dict[str, Any]]:
    plays = yaml.safe_load(_PLAYBOOK_PATH.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and len(plays) == 1
    tasks = plays[0]["tasks"]
    assert isinstance(tasks, list)
    return tasks


def _when_clauses(task: dict[str, Any]) -> list[str]:
    when = task.get("when", [])
    if isinstance(when, str):
        return [when]
    return [str(clause) for clause in when]


def _network_helper_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [task for task in tasks if "network-helper" in task.get("tags", [])]


@pytest.mark.unit
class TestNetworkHelperSystemdUnit:
    def test_socket_path_matches_core_schema(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)
        env = _unit_env(unit)

        assert env["SILVASONIC_NETWORK_HELPER_SOCKET"] == str(network.DEFAULT_SOCKET)
        assert env["SILVASONIC_NETWORK_HELPER_SOCKET"] == "/run/silvasonic/network-helper.sock"
        assert unit["Service"]["RuntimeDirectory"] == ["silvasonic"]
        assert env["SILVASONIC_NETWORK_HELPER_SOCKET_MODE"] == "0660"

    def test_resource_and_oom_limits_protect_recorders(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)
        service = unit["Service"]

        assert service["MemoryMax"] == ["128M"]
        assert service["MemoryHigh"] == ["96M"]
        assert service["CPUQuota"] == ["25%"]
        assert int(service["OOMScoreAdjust"][-1]) == 900

    def test_unit_installs_for_multi_user_and_orders_after_network_manager(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)

        assert "NetworkManager.service" in unit["Unit"]["After"][0].split()
        assert "NetworkManager.service" in unit["Unit"]["Wants"][0].split()
        assert unit["Service"]["User"] == ["root"]
        assert any("silvasonic.network_helper" in cmd for cmd in unit["Service"]["ExecStart"])
        assert unit["Install"]["WantedBy"] == ["multi-user.target"]


@pytest.mark.unit
class TestStationPlaybookNetworkHelper:
    def test_guards_installation_on_unit_file_presence(self) -> None:
        tasks = _network_helper_tasks(_station_tasks())
        assert tasks, "Expected tasks tagged with 'network-helper' in deploy/prototype/station.yml"

        stat_tasks = [t for t in tasks if "ansible.builtin.stat" in t]
        assert len(stat_tasks) == 1
        stat_task = stat_tasks[0]
        assert (
            stat_task["ansible.builtin.stat"]["path"]
            == "{{ silvasonic_dir }}/deploy/network-helper/silvasonic-network-helper.service"
        )
        guard_var = stat_task["register"]
        assert guard_var

        for task in tasks:
            if task is stat_task:
                continue
            clauses = _when_clauses(task)
            assert any(f"{guard_var}.stat.exists" in clause for clause in clauses), (
                f"Task {task['name']!r} must guard on {guard_var}.stat.exists"
            )

    def test_installs_unit_and_prototype_dropin(self) -> None:
        tasks = _network_helper_tasks(_station_tasks())
        copy_tasks = [t for t in tasks if "ansible.builtin.copy" in t]

        unit_copy = next(
            (
                t
                for t in copy_tasks
                if t["ansible.builtin.copy"].get("dest")
                == "/etc/systemd/system/silvasonic-network-helper.service"
            ),
            None,
        )
        assert unit_copy is not None
        assert unit_copy.get("become") is True
        assert unit_copy["ansible.builtin.copy"].get("remote_src") is True
        assert (
            unit_copy["ansible.builtin.copy"].get("src")
            == "{{ silvasonic_dir }}/deploy/network-helper/silvasonic-network-helper.service"
        )

        dropin_copy = next(
            (
                t
                for t in copy_tasks
                if t["ansible.builtin.copy"]
                .get("dest", "")
                .startswith("/etc/systemd/system/silvasonic-network-helper.service.d/")
            ),
            None,
        )
        assert dropin_copy is not None
        assert dropin_copy.get("become") is True
        content = dropin_copy["ansible.builtin.copy"]["content"]
        assert "ExecStart=\n" in content
        assert "{{ silvasonic_dir }}/.venv/bin/python3 -m silvasonic.network_helper" in content
        assert "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP=" in content
        assert "SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS=" in content
        assert "ProtectHome=read-only" in content

    def test_enables_and_starts_service_with_daemon_reload(self) -> None:
        tasks = _network_helper_tasks(_station_tasks())
        systemd_tasks = [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("name")
            == "silvasonic-network-helper.service"
        ]

        start_task = next(
            (
                t
                for t in systemd_tasks
                if t["ansible.builtin.systemd_service"].get("state") == "started"
            ),
            None,
        )
        assert start_task is not None
        assert start_task.get("become") is True
        params = start_task["ansible.builtin.systemd_service"]
        assert params.get("enabled") is True
        assert params.get("daemon_reload") is True

    def test_restarts_only_when_unit_dropin_or_code_changed(self) -> None:
        tasks = _network_helper_tasks(_station_tasks())
        restart_task = next(
            (
                t
                for t in tasks
                if "ansible.builtin.systemd_service" in t
                and t["ansible.builtin.systemd_service"].get("name")
                == "silvasonic-network-helper.service"
                and t["ansible.builtin.systemd_service"].get("state") == "restarted"
            ),
            None,
        )
        assert restart_task is not None
        assert restart_task.get("become") is True
        assert restart_task["ansible.builtin.systemd_service"].get("daemon_reload") is True

        joined_when = " ".join(_when_clauses(restart_task))
        assert "is changed" in joined_when
        assert "is not changed" in joined_when

    def test_network_helper_tasks_carry_expected_tags(self) -> None:
        tasks = _network_helper_tasks(_station_tasks())
        assert len(tasks) >= 5
        for task in tasks:
            tags = set(task.get("tags", []))
            assert {"network-helper", "wifi"}.issubset(tags), (
                f"Task {task['name']!r} missing expected tags: {tags}"
            )

    def test_network_helper_installed_after_setup_and_before_stack_start(self) -> None:
        tasks = _station_tasks()
        names = [task["name"] for task in tasks]

        setup_idx = names.index("Run the repository's setup")
        start_idx = names.index("Start the stack")
        nh_indices = [
            idx for idx, task in enumerate(tasks) if "network-helper" in task.get("tags", [])
        ]

        assert nh_indices
        assert min(nh_indices) > setup_idx
        assert max(nh_indices) < start_idx
