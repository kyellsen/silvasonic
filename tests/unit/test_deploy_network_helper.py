"""Unit tests for deploying silvasonic-network-helper on prototype stations.

Verifies that ``deploy/network-helper/silvasonic-network-helper.service`` keeps
the socket path and resource/OOM limits required by ADR-0020 and ADR-0048, and
that ``deploy/prototype/station.yml`` gates network-helper installation behind
the opt-in ``silvasonic_network_helper`` variable (default ``false``) and cleans
up any installed unit when disabled or downgraded to a ref without the unit.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml
from silvasonic.core.schemas import network

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIT_PATH = _REPO_ROOT / "deploy" / "network-helper" / "silvasonic-network-helper.service"
_PLAYBOOK_PATH = _REPO_ROOT / "deploy" / "prototype" / "station.yml"

_HOST_UNIT_PATH = "/etc/systemd/system/silvasonic-network-helper.service"
_HOST_DROPIN_DIR = "/etc/systemd/system/silvasonic-network-helper.service.d"


@dataclass(frozen=True)
class _EffectiveTask:
    """A leaf Ansible task with enclosing block ``when`` clauses and ``tags`` applied."""

    task: dict[str, Any]
    when_clauses: tuple[Any, ...]
    tags: frozenset[str]
    top_level_index: int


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


def _load_station_play() -> dict[str, Any]:
    plays = yaml.safe_load(_PLAYBOOK_PATH.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and len(plays) == 1
    play = plays[0]
    assert isinstance(play, dict)
    return play


def _normalize_when(raw: Any) -> tuple[Any, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(raw)
    return (raw,)


def _normalize_tags(raw: Any) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        return frozenset({raw})
    return frozenset(str(tag) for tag in raw)


def _flatten_tasks(
    entries: list[dict[str, Any]],
    *,
    inherited_when: tuple[Any, ...] = (),
    inherited_tags: frozenset[str] = frozenset(),
    top_level_index: int | None = None,
) -> list[_EffectiveTask]:
    flattened: list[_EffectiveTask] = []
    for idx, entry in enumerate(entries):
        effective_index = idx if top_level_index is None else top_level_index
        combined_when = inherited_when + _normalize_when(entry.get("when"))
        combined_tags = inherited_tags | _normalize_tags(entry.get("tags"))
        if "block" in entry:
            for section in ("block", "rescue", "always"):
                nested = entry.get(section)
                if isinstance(nested, list):
                    flattened.extend(
                        _flatten_tasks(
                            nested,
                            inherited_when=combined_when,
                            inherited_tags=combined_tags,
                            top_level_index=effective_index,
                        )
                    )
        else:
            flattened.append(
                _EffectiveTask(
                    task=entry,
                    when_clauses=combined_when,
                    tags=combined_tags,
                    top_level_index=effective_index,
                )
            )
    return flattened


def _station_effective_tasks(play: dict[str, Any] | None = None) -> list[_EffectiveTask]:
    loaded_play = _load_station_play() if play is None else play
    tasks = loaded_play["tasks"]
    assert isinstance(tasks, list)
    return _flatten_tasks(tasks)


def _network_helper_tasks(tasks: list[_EffectiveTask]) -> list[_EffectiveTask]:
    return [item for item in tasks if "network-helper" in item.tags]


def _mentions_network_helper(task: dict[str, Any]) -> bool:
    serialized = yaml.safe_dump(task)
    return "network-helper" in serialized or "network_helper" in serialized


def _ansible_bool(value: Any) -> bool:
    """Match Ansible's ``| bool`` filter (``ansible.plugins.filter.core.to_bool``)."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "on", "1", "y", "t"}:
            return True
        if normalized in {"false", "no", "off", "0", "n", "f", ""}:
            return False
        raise ValueError(f"Unrecognized boolean string: {value!r}")
    if isinstance(value, int):
        return value != 0
    return bool(value)


def _ansible_result_flag(flag: str) -> Any:
    def _test(value: Any) -> bool:
        return isinstance(value, Mapping) and bool(value.get(flag, False))

    return _test


def _jinja_env() -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = _ansible_bool
    env.tests["changed"] = _ansible_result_flag("changed")
    env.tests["skipped"] = _ansible_result_flag("skipped")
    env.tests["failed"] = _ansible_result_flag("failed")
    return env


def _evaluate_when(clauses: tuple[Any, ...], context: Mapping[str, Any]) -> bool:
    """Execute Ansible ``when:`` clauses in order with short-circuit semantics."""
    env = _jinja_env()
    for clause in clauses:
        if isinstance(clause, bool):
            if not clause:
                return False
            continue
        expr = env.compile_expression(str(clause))
        if not bool(expr(**context)):
            return False
    return True


def _is_read_only_stat(task: dict[str, Any]) -> bool:
    return "ansible.builtin.stat" in task


def _is_install_action(task: dict[str, Any]) -> bool:
    if "ansible.builtin.copy" in task:
        dest = str(task["ansible.builtin.copy"].get("dest", ""))
        return dest.startswith(_HOST_UNIT_PATH)
    if "ansible.builtin.file" in task:
        params = task["ansible.builtin.file"]
        return params.get("state") == "directory" and params.get("path") == _HOST_DROPIN_DIR
    if "ansible.builtin.systemd_service" in task:
        params = task["ansible.builtin.systemd_service"]
        return params.get("state") in {"started", "restarted"} or params.get("enabled") is True
    return False


def _is_uninstall_action(task: dict[str, Any]) -> bool:
    if "ansible.builtin.systemd_service" in task:
        params = task["ansible.builtin.systemd_service"]
        if params.get("state") == "stopped" or params.get("enabled") is False:
            return True
        if params.get("daemon_reload") is True and "state" not in params:
            return True
    if "ansible.builtin.file" in task:
        params = task["ansible.builtin.file"]
        path = str(params.get("path", ""))
        return params.get("state") == "absent" and path.startswith(_HOST_UNIT_PATH)
    return False


def _simulate_network_helper_tasks(
    play: dict[str, Any],
    *,
    extra_vars: Mapping[str, Any] | None = None,
    repo_unit_exists: bool = True,
    host_unit_exists: bool = False,
    host_dropin_dir_exists: bool = False,
    unit_changed: bool = False,
    dropin_changed: bool = False,
    checkout_changed: bool = False,
    include_checkout: bool = True,
    service_started_changed: bool = False,
) -> list[_EffectiveTask]:
    """Execute the play's real ``when:`` decisions across all network-helper tasks."""
    play_vars = play.get("vars", {})
    assert isinstance(play_vars, Mapping)
    context: dict[str, Any] = dict(play_vars)
    if include_checkout:
        context["silvasonic_checkout"] = {"changed": checkout_changed}
    if extra_vars:
        context.update(extra_vars)

    ran: list[_EffectiveTask] = []
    for effective in _network_helper_tasks(_station_effective_tasks(play)):
        task = effective.task
        register = task.get("register")
        if not _evaluate_when(effective.when_clauses, context):
            if isinstance(register, str):
                context[register] = {"skipped": True, "changed": False}
            continue

        ran.append(effective)
        if not isinstance(register, str):
            continue

        if "ansible.builtin.stat" in task:
            path = str(task["ansible.builtin.stat"].get("path", ""))
            if "deploy/network-helper/silvasonic-network-helper.service" in path:
                exists = repo_unit_exists
            elif path == _HOST_UNIT_PATH:
                exists = host_unit_exists
            elif path == _HOST_DROPIN_DIR:
                exists = host_dropin_dir_exists
            else:
                exists = False
            context[register] = {"changed": False, "stat": {"exists": exists}}
        elif "ansible.builtin.copy" in task:
            dest = str(task["ansible.builtin.copy"].get("dest", ""))
            changed = dropin_changed if ".service.d/" in dest else unit_changed
            context[register] = {"changed": changed}
        elif "ansible.builtin.file" in task:
            params = task["ansible.builtin.file"]
            path = str(params.get("path", ""))
            if params.get("state") == "absent":
                if path == _HOST_UNIT_PATH:
                    changed = host_unit_exists
                elif path == _HOST_DROPIN_DIR:
                    changed = host_dropin_dir_exists
                else:
                    changed = False
            else:
                changed = False
            context[register] = {"changed": changed}
        elif "ansible.builtin.systemd_service" in task:
            state = task["ansible.builtin.systemd_service"].get("state")
            context[register] = {
                "changed": service_started_changed if state == "started" else False
            }
        else:
            context[register] = {"changed": False}

    return ran


def _assert_full_uninstall_ran(ran: list[_EffectiveTask]) -> None:
    tasks = [item.task for item in ran]
    assert not [t for t in tasks if _is_install_action(t)]

    stop_disable = [
        t
        for t in tasks
        if "ansible.builtin.systemd_service" in t
        and t["ansible.builtin.systemd_service"].get("name") == "silvasonic-network-helper.service"
        and t["ansible.builtin.systemd_service"].get("enabled") is False
        and t["ansible.builtin.systemd_service"].get("state") == "stopped"
    ]
    assert len(stop_disable) == 1
    assert stop_disable[0].get("become") is True

    removed_paths = {
        t["ansible.builtin.file"]["path"]
        for t in tasks
        if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent"
    }
    assert removed_paths == {_HOST_UNIT_PATH, _HOST_DROPIN_DIR}
    for t in tasks:
        if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent":
            assert t.get("become") is True

    daemon_reloads = [
        t
        for t in tasks
        if "ansible.builtin.systemd_service" in t
        and t["ansible.builtin.systemd_service"].get("daemon_reload") is True
        and "state" not in t["ansible.builtin.systemd_service"]
    ]
    assert len(daemon_reloads) == 1
    assert daemon_reloads[0].get("become") is True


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
    def test_default_vars_disable_install_and_leave_clean_station_untouched(self) -> None:
        play = _load_station_play()
        play_vars = play["vars"]
        assert "silvasonic_network_helper" in play_vars
        assert play_vars["silvasonic_network_helper"] is False

        all_tasks = _station_effective_tasks(play)
        tagged_tasks = _network_helper_tasks(all_tasks)
        assert tagged_tasks, "Expected network-helper tasks in deploy/prototype/station.yml"
        assert [t for t in all_tasks if _mentions_network_helper(t.task)] == tagged_tasks

        ran = _simulate_network_helper_tasks(
            play,
            repo_unit_exists=True,
            host_unit_exists=False,
            host_dropin_dir_exists=False,
            unit_changed=True,
            dropin_changed=True,
            checkout_changed=True,
        )
        assert ran, "Expected read-only host stat check(s) on the uninstall path"
        assert not [item for item in ran if _is_install_action(item.task)]
        assert not [item for item in ran if _is_uninstall_action(item.task)]
        assert all(_is_read_only_stat(item.task) for item in ran)
        assert all(not item.task.get("become") for item in ran)

    @pytest.mark.parametrize("extra_vars", [None, {"silvasonic_network_helper": "false"}])
    def test_default_false_uninstalls_existing_helper_cleanly(
        self,
        extra_vars: dict[str, Any] | None,
    ) -> None:
        play = _load_station_play()

        ran = _simulate_network_helper_tasks(
            play,
            extra_vars=extra_vars,
            repo_unit_exists=True,
            host_unit_exists=True,
            host_dropin_dir_exists=True,
            unit_changed=True,
            dropin_changed=True,
            checkout_changed=True,
        )
        _assert_full_uninstall_ran(ran)

    def test_default_false_removes_orphaned_dropin_dir_without_stopping_missing_unit(
        self,
    ) -> None:
        play = _load_station_play()

        ran = _simulate_network_helper_tasks(
            play,
            repo_unit_exists=True,
            host_unit_exists=False,
            host_dropin_dir_exists=True,
        )
        tasks = [item.task for item in ran]
        assert not [t for t in tasks if _is_install_action(t)]
        assert not [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("state") == "stopped"
        ]
        assert [
            t["ansible.builtin.file"]["path"]
            for t in tasks
            if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent"
        ] == [_HOST_DROPIN_DIR]
        assert any(
            "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("daemon_reload") is True
            and "state" not in t["ansible.builtin.systemd_service"]
            for t in tasks
        )

    @pytest.mark.parametrize("opt_in_value", [True, "true"])
    @pytest.mark.parametrize(
        "change_kwargs",
        [
            {"unit_changed": True},
            {"dropin_changed": True},
            {"checkout_changed": True},
        ],
    )
    def test_opt_in_installs_configures_enables_restarts_and_skips_uninstall(
        self,
        opt_in_value: bool | str,
        change_kwargs: dict[str, bool],
    ) -> None:
        play = _load_station_play()

        ran = _simulate_network_helper_tasks(
            play,
            extra_vars={"silvasonic_network_helper": opt_in_value},
            repo_unit_exists=True,
            host_unit_exists=True,
            host_dropin_dir_exists=True,
            service_started_changed=False,
            **change_kwargs,
        )
        tasks = [item.task for item in ran]

        assert not [t for t in tasks if _is_uninstall_action(t)]
        assert not [
            t
            for t in tasks
            if "ansible.builtin.stat" in t
            and t["ansible.builtin.stat"].get("path") in {_HOST_UNIT_PATH, _HOST_DROPIN_DIR}
        ]
        assert any(
            "ansible.builtin.copy" in t and t["ansible.builtin.copy"].get("dest") == _HOST_UNIT_PATH
            for t in tasks
        )
        assert any(
            "ansible.builtin.file" in t
            and t["ansible.builtin.file"].get("path") == _HOST_DROPIN_DIR
            and t["ansible.builtin.file"].get("state") == "directory"
            for t in tasks
        )
        assert any(
            "ansible.builtin.copy" in t
            and str(t["ansible.builtin.copy"].get("dest", "")).startswith(f"{_HOST_DROPIN_DIR}/")
            for t in tasks
        )
        assert any(
            "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("state") == "started"
            and t["ansible.builtin.systemd_service"].get("enabled") is True
            for t in tasks
        )
        assert any(
            "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("state") == "restarted"
            for t in tasks
        )

    def test_opt_in_skips_restart_when_freshly_started_or_unchanged(self) -> None:
        play = _load_station_play()

        for kwargs in (
            {
                "unit_changed": True,
                "dropin_changed": True,
                "service_started_changed": True,
            },
            {
                "unit_changed": False,
                "dropin_changed": False,
                "checkout_changed": False,
                "service_started_changed": False,
            },
            {
                "include_checkout": False,
                "service_started_changed": False,
            },
        ):
            ran = _simulate_network_helper_tasks(
                play,
                extra_vars={"silvasonic_network_helper": True},
                repo_unit_exists=True,
                host_unit_exists=True,
                host_dropin_dir_exists=True,
                **kwargs,
            )
            tasks = [item.task for item in ran]
            assert not [t for t in tasks if _is_uninstall_action(t)]
            assert any(
                "ansible.builtin.systemd_service" in t
                and t["ansible.builtin.systemd_service"].get("state") == "started"
                for t in tasks
            )
            assert not any(
                "ansible.builtin.systemd_service" in t
                and t["ansible.builtin.systemd_service"].get("state") == "restarted"
                for t in tasks
            )

    def test_opt_in_downgrade_without_repo_unit_uninstalls_existing_helper(self) -> None:
        play = _load_station_play()

        ran_installed = _simulate_network_helper_tasks(
            play,
            extra_vars={"silvasonic_network_helper": True},
            repo_unit_exists=False,
            host_unit_exists=True,
            host_dropin_dir_exists=True,
            unit_changed=True,
            dropin_changed=True,
            checkout_changed=True,
        )
        _assert_full_uninstall_ran(ran_installed)

        ran_clean = _simulate_network_helper_tasks(
            play,
            extra_vars={"silvasonic_network_helper": True},
            repo_unit_exists=False,
            host_unit_exists=False,
            host_dropin_dir_exists=False,
        )
        assert not [item for item in ran_clean if _is_install_action(item.task)]
        assert not [item for item in ran_clean if _is_uninstall_action(item.task)]
        assert all(_is_read_only_stat(item.task) for item in ran_clean)

    def test_installs_unit_and_prototype_dropin(self) -> None:
        tasks = [item.task for item in _network_helper_tasks(_station_effective_tasks())]
        copy_tasks = [t for t in tasks if "ansible.builtin.copy" in t]

        unit_copy = next(
            (t for t in copy_tasks if t["ansible.builtin.copy"].get("dest") == _HOST_UNIT_PATH),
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
                if str(t["ansible.builtin.copy"].get("dest", "")).startswith(f"{_HOST_DROPIN_DIR}/")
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
        tasks = [item.task for item in _network_helper_tasks(_station_effective_tasks())]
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

    def test_network_helper_tasks_carry_expected_tags(self) -> None:
        tasks = _network_helper_tasks(_station_effective_tasks())
        assert len(tasks) >= 5
        for item in tasks:
            assert {"network-helper", "wifi"}.issubset(item.tags), (
                f"Task {item.task['name']!r} missing expected tags: {item.tags}"
            )

    def test_network_helper_installed_after_setup_and_before_stack_start(self) -> None:
        tasks = _station_effective_tasks()
        setup_idx = next(
            item.top_level_index
            for item in tasks
            if item.task.get("name") == "Run the repository's setup"
        )
        start_idx = next(
            item.top_level_index for item in tasks if item.task.get("name") == "Start the stack"
        )
        nh_indices = [item.top_level_index for item in _network_helper_tasks(tasks)]

        assert nh_indices
        assert min(nh_indices) > setup_idx
        assert max(nh_indices) < start_idx
