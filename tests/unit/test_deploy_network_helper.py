"""Unit tests for deploying silvasonic-network-helper on prototype stations.

Verifies that ``deploy/network-helper/silvasonic-network-helper.service`` keeps
the socket path and resource/OOM limits required by ADR-0020 and ADR-0048, and
that ``deploy/prototype/station.yml`` gates network-helper installation behind
the opt-in ``silvasonic_network_helper`` variable (default ``false``) and cleans
up any installed unit when disabled or downgraded to a ref without the unit.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from silvasonic.api.settings import ApiSettings
from silvasonic.core.schemas import network
from silvasonic.network_helper.server import (
    SocketParentError,
    UnixSocketServer,
    _validate_socket_parent,
)

from tests.unit._station_playbook import (
    REPO_ROOT as _REPO_ROOT,
)
from tests.unit._station_playbook import (
    EffectiveTask as _EffectiveTask,
)
from tests.unit._station_playbook import (
    evaluate_when as _evaluate_when,
)
from tests.unit._station_playbook import (
    load_station_play as _load_station_play,
)
from tests.unit._station_playbook import (
    station_effective_tasks as _station_effective_tasks,
)

_UNIT_PATH = _REPO_ROOT / "deploy" / "network-helper" / "silvasonic-network-helper.service"
_STAGE2_UNIT_PATH = (
    _REPO_ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-network-helper.service"
)
_TMPFILES_PATH = _REPO_ROOT / "deploy" / "native" / "tmpfiles" / "silvasonic.conf"
_INSTALLER_PATH = _REPO_ROOT / "deploy" / "native" / "install.py"
_COMPOSE_PATH = _REPO_ROOT / "compose.yml"

_HOST_UNIT_PATH = "/etc/systemd/system/silvasonic-network-helper.service"
_HOST_DROPIN_DIR = "/etc/systemd/system/silvasonic-network-helper.service.d"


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


def _network_helper_tasks(tasks: list[_EffectiveTask]) -> list[_EffectiveTask]:
    return [item for item in tasks if "network-helper" in item.tags]


def _mentions_network_helper(task: dict[str, Any]) -> bool:
    serialized = yaml.safe_dump(task)
    return "network-helper" in serialized or "network_helper" in serialized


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
    legacy_runtime_dir: bool = False,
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
            if dest.endswith("/99-preserve-runtime-dir.conf"):
                changed = legacy_runtime_dir
            else:
                changed = dropin_changed if ".service.d/" in dest else unit_changed
            context[register] = {"changed": changed}
        elif "ansible.builtin.file" in task:
            params = task["ansible.builtin.file"]
            path = str(params.get("path", ""))
            if params.get("state") == "absent":
                if path == _HOST_UNIT_PATH:
                    changed = host_unit_exists
                elif path == _HOST_DROPIN_DIR:
                    changed = host_dropin_dir_exists or legacy_runtime_dir
                elif path.endswith("/99-preserve-runtime-dir.conf"):
                    changed = legacy_runtime_dir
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
        elif "ansible.builtin.command" in task:
            argv_text = " ".join(str(a) for a in task["ansible.builtin.command"].get("argv", []))
            if "RuntimeDirectory=silvasonic" in argv_text:
                context[register] = {"changed": False, "rc": 0 if legacy_runtime_dir else 1}
            else:
                context[register] = {"changed": False, "rc": 0}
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
    def test_unit_does_not_claim_runtime_directory_and_uses_helper_subdir(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)
        service = unit["Service"]
        env = _unit_env(unit)

        assert "RuntimeDirectory" not in service
        assert "RuntimeDirectoryMode" not in service
        assert "RuntimeDirectoryPreserve" not in service
        assert env["SILVASONIC_NETWORK_HELPER_SOCKET"] == str(network.DEFAULT_SOCKET)
        assert (
            env["SILVASONIC_NETWORK_HELPER_SOCKET"]
            == "/run/silvasonic-network-helper/network-helper.sock"
        )
        assert env["SILVASONIC_NETWORK_HELPER_SOCKET_MODE"] == "0660"

    def test_l4_api_container_socket_path_matches_network_helper_unit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4/D1: compose.yml wires the API container to the exact socket path and core default."""
        unit_env = _unit_env(_parse_systemd_unit(_UNIT_PATH))
        unit_socket = unit_env["SILVASONIC_NETWORK_HELPER_SOCKET"]

        compose_doc = yaml.safe_load(_COMPOSE_PATH.read_text(encoding="utf-8"))
        api_service = compose_doc["services"]["api"]
        api_env = api_service.get("environment", {})
        assert isinstance(api_env, dict)
        assert str(api_env["SILVASONIC_NETWORK_HELPER_SOCKET"]) == str(network.DEFAULT_SOCKET)

        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_SOCKET", raising=False)
        assert str(ApiSettings().NETWORK_HELPER_SOCKET) == str(network.DEFAULT_SOCKET)
        if "SILVASONIC_NETWORK_HELPER_SOCKET" in api_env:
            monkeypatch.setenv(
                "SILVASONIC_NETWORK_HELPER_SOCKET",
                str(api_env["SILVASONIC_NETWORK_HELPER_SOCKET"]),
            )
        effective_api_socket = str(ApiSettings().NETWORK_HELPER_SOCKET)
        assert effective_api_socket == unit_socket, (
            f"API container dials {effective_api_socket!r}, "
            f"but network-helper unit binds {unit_socket!r}"
        )
        assert any(
            str(v).startswith("${SILVASONIC_RUNTIME_PATH}:/run/silvasonic:")
            for v in api_service.get("volumes", [])
        )
        assert any(
            str(v).startswith(
                "${SILVASONIC_NETWORK_HELPER_DIR:-/run/silvasonic-network-helper}"
                ":/run/silvasonic-network-helper:"
            )
            for v in api_service.get("volumes", [])
        )

    def test_tmpfiles_owns_runtime_root_and_root_owned_helper_subdir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lines = [
            line.strip()
            for line in _TMPFILES_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert "d /run/silvasonic 0755 silvasonic silvasonic -" in lines
        assert "d /run/silvasonic-network-helper 0750 root silvasonic -" in lines
        assert not any("/run/silvasonic/network-helper" in line for line in lines)

        spec = importlib.util.spec_from_file_location("silvasonic_install_r8", _INSTALLER_PATH)
        assert spec is not None and spec.loader is not None
        install_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = install_mod
        spec.loader.exec_module(install_mod)

        station_env = install_mod.StationEnv(
            data_root="/home/station/silvasonic-data",
            runtime_path="/run/silvasonic",
        )
        owner = install_mod.OwnerInfo(uid=1000, gid=1000, user="station", group="station")
        rendered = install_mod._render_tmpfiles(
            _TMPFILES_PATH.read_text(encoding="utf-8"), station_env, owner
        ).decode("utf-8")
        rendered_lines = [
            line.strip()
            for line in rendered.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert "d /run/silvasonic 0755 station station -" in rendered_lines
        assert "d /run/silvasonic-network-helper 0750 root station -" in rendered_lines

        # Simulate root-daemon socket parent hardening against the tmpfiles layout:
        # /run/silvasonic belongs to station (uid 1000, 0755), while
        # /run/silvasonic-network-helper is a top-level root-owned dir (uid 0, 0750).
        fake_stats = {
            Path("/run/silvasonic"): os.stat_result(
                (stat.S_IFDIR | 0o755, 0, 0, 2, 1000, 1000, 0, 0, 0, 0)
            ),
            Path("/run/silvasonic-network-helper"): os.stat_result(
                (stat.S_IFDIR | 0o750, 0, 0, 2, 0, 1000, 0, 0, 0, 0)
            ),
        }

        def _fake_lstat(path: Path | str) -> os.stat_result:
            key = Path(path)
            if key in fake_stats:
                return fake_stats[key]
            raise FileNotFoundError(key)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "lstat", _fake_lstat)

        # Top-level helper dir succeeds as root; station-owned /run/silvasonic is refused.
        _validate_socket_parent(Path("/run/silvasonic-network-helper/network-helper.sock"))
        with pytest.raises(SocketParentError, match="non-root-owned"):
            _validate_socket_parent(Path("/run/silvasonic/network-helper.sock"))

    def test_stopping_helper_leaves_recorder_status_files_untouched(self, tmp_path: Path) -> None:
        """L5: stopping the unit must not trigger RuntimeDirectory deletion of status files."""

        def _simulate_unit_stop(
            unit_sections: dict[str, dict[str, list[str]]],
            run_root: Path,
            sock_path: Path,
        ) -> None:
            server = UnixSocketServer(sock_path, AsyncMock())
            asyncio.run(server.stop())
            service = unit_sections.get("Service", {})
            preserve_vals = service.get("RuntimeDirectoryPreserve", [])
            preserve = preserve_vals[-1].strip().lower() if preserve_vals else "no"
            if preserve not in {"yes", "true", "1"}:
                for entry in service.get("RuntimeDirectory", []):
                    for rel in entry.split():
                        shutil.rmtree(run_root / rel, ignore_errors=True)

        status_payload = '{"service":"recorder","recorder":{"state":"recording"}}\n'

        # Negative control: the pre-rc3 unit with RuntimeDirectory=silvasonic deletes status.json.
        legacy_unit_file = tmp_path / "legacy.service"
        legacy_unit_file.write_text(
            "[Service]\nRuntimeDirectory=silvasonic\nRuntimeDirectoryMode=0755\n",
            encoding="utf-8",
        )
        legacy_run = tmp_path / "legacy_run"
        legacy_rt = legacy_run / "silvasonic"
        legacy_rec = legacy_rt / "0869-0389-00000000CAFE"
        legacy_rec.mkdir(parents=True)
        legacy_status = legacy_rec / "status.json"
        legacy_status.write_text(status_payload, encoding="utf-8")
        legacy_sock = legacy_rt / "network-helper.sock"
        legacy_sock.write_text("", encoding="utf-8")
        _simulate_unit_stop(_parse_systemd_unit(legacy_unit_file), legacy_run, legacy_sock)
        assert not legacy_status.exists()
        assert not legacy_rt.exists()

        # Shipped unit: stops cleanly without deleting /run/silvasonic or Recorder status files.
        run_root = tmp_path / "run"
        runtime_root = run_root / "silvasonic"
        helper_dir = run_root / "silvasonic-network-helper"
        recorder_dir = runtime_root / "0869-0389-00000000CAFE"
        helper_dir.mkdir(parents=True)
        recorder_dir.mkdir(parents=True)

        status_file = recorder_dir / "status.json"
        status_file.write_text(status_payload, encoding="utf-8")

        sock_path = helper_dir / "network-helper.sock"
        sock_path.write_text("", encoding="utf-8")

        _simulate_unit_stop(_parse_systemd_unit(_UNIT_PATH), run_root, sock_path)

        assert not sock_path.exists()
        assert helper_dir.is_dir()
        assert runtime_root.is_dir()
        assert status_file.is_file()
        assert status_file.read_text(encoding="utf-8") == status_payload

    def test_unit_passes_systemd_analyze_verify(self, tmp_path: Path) -> None:
        systemd_analyze = shutil.which("systemd-analyze")
        if systemd_analyze is None:
            pytest.skip("systemd-analyze not installed")
        unit_copy = tmp_path / _UNIT_PATH.name
        shutil.copy2(_UNIT_PATH, unit_copy)
        # Provide stub units so offline verification checks our directives without host units.
        for stub in (
            "NetworkManager.service",
            "dbus.service",
            "systemd-tmpfiles-setup.service",
            "multi-user.target",
        ):
            (tmp_path / stub).write_text(
                f"[Unit]\nDescription=Stub {stub}\nDefaultDependencies=no\n",
                encoding="utf-8",
            )
        proc = subprocess.run(
            [systemd_analyze, "verify", "--recursive-errors=no", str(unit_copy)],
            capture_output=True,
            text=True,
            check=False,
        )
        detail = (proc.stderr or proc.stdout).strip()
        if proc.returncode != 0 and "Read-only file system" in detail:
            pytest.skip(f"systemd-analyze cannot initialize in read-only sandbox: {detail}")
        assert proc.returncode == 0, detail

    def test_resource_and_oom_limits_protect_recorders(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)
        service = unit["Service"]

        assert service["MemoryMax"] == ["128M"]
        assert service["MemoryHigh"] == ["96M"]
        assert service["CPUQuota"] == ["25%"]
        assert int(service["OOMScoreAdjust"][-1]) == 900

    def test_unit_installs_for_multi_user_and_orders_after_network_manager(self) -> None:
        unit = _parse_systemd_unit(_UNIT_PATH)

        after_tokens = unit["Unit"]["After"][0].split()
        assert "NetworkManager.service" in after_tokens
        assert "systemd-tmpfiles-setup.service" in after_tokens
        assert "NetworkManager.service" in unit["Unit"]["Wants"][0].split()
        assert unit["Service"]["User"] == ["root"]
        assert any("silvasonic.network_helper" in cmd for cmd in unit["Service"]["ExecStart"])
        assert unit["Install"]["WantedBy"] == ["multi-user.target"]

    def test_stage2_unit_runs_rust_binary_with_tight_memory_limits_and_no_python_env(
        self,
    ) -> None:
        """D1/D3/D5/R5/R8: Stage 2 unit runs the Rust binary with 24M/32M limits, opt-in."""
        unit = _parse_systemd_unit(_STAGE2_UNIT_PATH)
        service = unit["Service"]
        env = _unit_env(unit)

        assert service["ExecStart"] == ["/opt/silvasonic/current/bin/silvasonic-network-helper"]
        assert service["MemoryHigh"] == ["24M"]
        assert service["MemoryMax"] == ["32M"]
        assert service["CPUWeight"] == ["20"]
        assert service["CPUQuota"] == ["25%"]
        assert service["IOWeight"] == ["50"]
        assert int(service["OOMScoreAdjust"][-1]) == 900
        assert int(service["Nice"][-1]) == 10
        assert not [k for k in env if k.startswith("PYTHON")], (
            f"Stage 2 Rust unit must not set PYTHON* variables: {sorted(env)}"
        )
        assert unit["Unit"].get("ConditionPathExists") == ["/etc/silvasonic/network-helper.enabled"]
        assert not unit.get("Install")
        assert env["SILVASONIC_NETWORK_HELPER_SOCKET"] == str(network.DEFAULT_SOCKET)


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
                if str(t["ansible.builtin.copy"].get("dest", ""))
                == f"{_HOST_DROPIN_DIR}/10-prototype.conf"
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

    def test_c4_leftover_cleanup_removes_only_root_owned_legacy_paths(self, tmp_path: Path) -> None:
        """C4: leftover cleanup removes only root-owned legacy paths, never symlinks/user files."""
        import socket as socket_mod

        tasks = [item.task for item in _network_helper_tasks(_station_effective_tasks())]
        cleanup_task = next(
            t
            for t in tasks
            if t.get("name")
            == "Remove root-owned leftover network-helper paths under /run/silvasonic"
        )
        assert cleanup_task.get("become") is True
        argv = cleanup_task["ansible.builtin.command"]["argv"]
        assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
        script = argv[3]

        # 1. Symlinks and non-root-owned entries are untouched (when uid != 0 on disk).
        root_user = tmp_path / "user_owned"
        rt_user = root_user / "run" / "silvasonic"
        (rt_user / "network-helper").mkdir(parents=True)
        outside = tmp_path / "outside_dir"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (rt_user / "network-helper.sock").symlink_to(outside / "keep.txt")

        res_user = subprocess.run(
            [sys.executable, "-I", "-c", script, str(root_user)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_user.stdout.strip() == "unchanged"
        assert (rt_user / "network-helper").is_dir()
        assert (rt_user / "network-helper.sock").is_symlink()
        assert (outside / "keep.txt").is_file()

        # 2. Root-owned legacy directory (with inner socket) and socket are removed;
        # sibling Recorder status directory stays intact.
        root_legacy = tmp_path / "root_owned"
        rt_legacy = root_legacy / "run" / "silvasonic"
        legacy_dir = rt_legacy / "network-helper"
        legacy_dir.mkdir(parents=True)
        rec_dir = rt_legacy / "0869-0389-00000000CAFE"
        rec_dir.mkdir(parents=True)
        (rec_dir / "status.json").write_text("{}", encoding="utf-8")

        s1 = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        s2 = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        saved_cwd = os.getcwd()
        try:
            os.chdir(rt_legacy)
            s1.bind("network-helper.sock")
            os.chdir(legacy_dir)
            s2.bind("network-helper.sock")
            os.chdir(saved_cwd)
            # Simulate root ownership (uid == 0) in unprivileged unit test.
            sim_script = (
                script.replace("st.st_uid == 0", f"st.st_uid == {os.getuid()}")
                .replace("dst.st_uid == 0", f"dst.st_uid == {os.getuid()}")
                .replace("inner_st.st_uid == 0", f"inner_st.st_uid == {os.getuid()}")
            )
            res_root = subprocess.run(
                [sys.executable, "-I", "-c", sim_script, str(root_legacy)],
                capture_output=True,
                text=True,
                check=True,
            )
            assert res_root.stdout.strip() == "changed"
            assert not legacy_dir.exists()
            assert not (rt_legacy / "network-helper.sock").exists()
            assert (rec_dir / "status.json").is_file()
        finally:
            os.chdir(saved_cwd)
            s1.close()
            s2.close()

    def test_c5_preserve_dropin_and_reload_precede_stop_and_restart_for_legacy_unit(
        self,
    ) -> None:
        """C5: legacy RuntimeDirectory=silvasonic gets RuntimeDirectoryPreserve=yes before stop."""
        play = _load_station_play()

        # 1. Remove path (helper disabled, pre-rc3 unit installed without prior .service.d):
        ran_remove = _simulate_network_helper_tasks(
            play,
            extra_vars={"silvasonic_network_helper": False},
            repo_unit_exists=True,
            host_unit_exists=True,
            host_dropin_dir_exists=False,
            legacy_runtime_dir=True,
        )
        names_remove = [item.task["name"] for item in ran_remove]
        preserve_idx = names_remove.index(
            "Preserve /run/silvasonic before stopping a legacy network helper unit"
        )
        reload_idx = names_remove.index(
            "Reload systemd to apply RuntimeDirectoryPreserve before stopping the network helper"
        )
        stop_idx = names_remove.index("Stop and disable the network helper service")
        rm_unit_idx = names_remove.index("Remove the network helper systemd unit")
        rm_dropin_idx = names_remove.index("Remove the network helper systemd drop-in directory")
        assert preserve_idx < reload_idx < stop_idx < rm_unit_idx < rm_dropin_idx
        assert (
            "RuntimeDirectoryPreserve=yes"
            in ran_remove[preserve_idx].task["ansible.builtin.copy"]["content"]
        )
        assert (
            ran_remove[reload_idx].task["ansible.builtin.systemd_service"].get("daemon_reload")
            is True
        )

        # 2. Upgrade path (helper enabled, upgrading a pre-rc3 unit):
        ran_upgrade = _simulate_network_helper_tasks(
            play,
            extra_vars={"silvasonic_network_helper": True},
            repo_unit_exists=True,
            host_unit_exists=True,
            host_dropin_dir_exists=True,
            legacy_runtime_dir=True,
            unit_changed=True,
        )
        names_upgrade = [item.task["name"] for item in ran_upgrade]
        up_preserve_idx = names_upgrade.index(
            "Preserve /run/silvasonic before restarting a legacy network helper unit"
        )
        up_reload_idx = names_upgrade.index(
            "Reload systemd to apply RuntimeDirectoryPreserve before upgrading the network helper"
        )
        up_restart_idx = names_upgrade.index(
            "Restart the network helper when its unit or code changed"
        )
        up_cleanup_idx = names_upgrade.index(
            "Remove temporary RuntimeDirectoryPreserve drop-in after network helper upgrade"
        )
        assert up_preserve_idx < up_reload_idx < up_restart_idx < up_cleanup_idx
        assert (
            "RuntimeDirectoryPreserve=yes"
            in ran_upgrade[up_preserve_idx].task["ansible.builtin.copy"]["content"]
        )


def _load_network_helper_vm_module() -> Any:
    path = _REPO_ROOT / "tests" / "vm" / "test_network_helper_vm.py"
    spec = importlib.util.spec_from_file_location("_test_network_helper_vm_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeExecResult:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout


class _FakeInnerVm:
    def __init__(self) -> None:
        self.copied: list[tuple[Path, str]] = []

    def copy_in(self, src: Path, dst: str) -> None:
        self.copied.append((Path(src), dst))


class _FakeSlotRehearsalVm:
    """Minimal guest double recording shell commands, drop-in content, and file copies."""

    def __init__(self, *, running_exe: str, readlinks: Mapping[str, str]) -> None:
        self.vm = _FakeInnerVm()
        self.running_exe = running_exe
        self.readlinks = dict(readlinks)
        self.commands: list[str] = []
        self.files: dict[str, str] = {}

    def exec(
        self,
        cmd: list[str],
        *,
        check: bool = True,
        input_text: str | None = None,
    ) -> _FakeExecResult:
        del check
        script = cmd[2] if len(cmd) >= 3 and cmd[:2] == ["sh", "-c"] else " ".join(cmd)
        self.commands.append(script)
        if script.startswith("cat > ") and input_text is not None:
            target = script.removeprefix("cat > ").strip()
            self.files[target] = input_text
            return _FakeExecResult("")
        if "systemctl show" in script and "MainPID" in script:
            return _FakeExecResult("4242\n")
        if script.startswith("readlink -f "):
            target = script.removeprefix("readlink -f ").strip()
            if target == "/proc/4242/exe":
                return _FakeExecResult(f"{self.running_exe}\n")
            return _FakeExecResult(f"{self.readlinks.get(target, target)}\n")
        return _FakeExecResult("")


@pytest.mark.unit
class TestNetworkHelperVmSelection:
    """Review 1 M1: VM suite runs image Rust by default, explicit Python, or custom binary."""

    _RUST_TARGET = "/opt/silvasonic/releases/0.9.6+11111111/bin/silvasonic-network-helper"
    _PYTHON_TARGET = "/opt/silvasonic/releases/0.9.6+11111111/python/bin/python3.14"
    _CUSTOM_TARGET = "/run/network-helper-vm/helper"
    _READLINKS: tuple[tuple[str, str], ...] = (
        ("/opt/silvasonic/current/bin/silvasonic-network-helper", _RUST_TARGET),
        ("/opt/silvasonic/current/venv/bin/python", _PYTHON_TARGET),
        ("/run/network-helper-vm/helper", _CUSTOM_TARGET),
    )
    _DROPIN_PATH = "/run/systemd/system/silvasonic-network-helper.service.d/90-vm.conf"

    def test_vm_prepare_selects_image_rust_checkout_python_or_custom_binary_and_verifies_exe(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm_mod = _load_network_helper_vm_module()
        readlinks = dict(self._READLINKS)

        # 1. Default (unset): runs the image's shipped Rust binary, copies no Python sources.
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_BIN", raising=False)
        fake_rust = _FakeSlotRehearsalVm(
            running_exe=self._RUST_TARGET,
            readlinks=readlinks,
        )
        rust_tmp = tmp_path / "rust"
        rust_tmp.mkdir()
        vm_mod._Station(fake_rust).prepare(rust_tmp)
        assert fake_rust.vm.copied == []
        rust_dropin = fake_rust.files[self._DROPIN_PATH]
        assert "PYTHONPATH=" not in rust_dropin
        assert "ExecStart=" not in rust_dropin
        assert any("/proc/4242/exe" in cmd for cmd in fake_rust.commands)

        # 2. Explicit Python choice: copies checkout sources, overrides ExecStart + memory limits.
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_BIN", "python")
        fake_py = _FakeSlotRehearsalVm(
            running_exe=self._PYTHON_TARGET,
            readlinks=readlinks,
        )
        py_tmp = tmp_path / "python"
        py_tmp.mkdir()
        vm_mod._Station(fake_py).prepare(py_tmp)
        assert [dst for _, dst in fake_py.vm.copied] == ["/run/network-helper-vm/src.tar.gz"]
        py_dropin = fake_py.files[self._DROPIN_PATH]
        assert "Environment=PYTHONPATH=/run/network-helper-vm/src" in py_dropin
        assert "Environment=PYTHONUNBUFFERED=1" in py_dropin
        assert "Environment=PYTHONDONTWRITEBYTECODE=1" in py_dropin
        assert "MemoryHigh=96M" in py_dropin
        assert "MemoryMax=128M" in py_dropin
        assert (
            "ExecStart=\nExecStart=/opt/silvasonic/current/venv/bin/python "
            "-m silvasonic.network_helper" in py_dropin
        )
        assert any("/proc/4242/exe" in cmd for cmd in fake_py.commands)

        # 3. Explicit binary path: copies binary, overrides ExecStart, copies no Python sources.
        custom_bin = tmp_path / "custom-helper"
        custom_bin.write_bytes(b"\x7fELF")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_BIN", str(custom_bin))
        fake_bin = _FakeSlotRehearsalVm(
            running_exe=self._CUSTOM_TARGET,
            readlinks=readlinks,
        )
        vm_mod._Station(fake_bin).prepare(tmp_path / "custom")
        assert fake_bin.vm.copied == [(custom_bin, "/run/network-helper-vm/helper")]
        bin_dropin = fake_bin.files[self._DROPIN_PATH]
        assert "PYTHONPATH=" not in bin_dropin
        assert "MemoryMax=128M" not in bin_dropin
        assert "ExecStart=\nExecStart=/run/network-helper-vm/helper" in bin_dropin
        assert any("/proc/4242/exe" in cmd for cmd in fake_bin.commands)

        # 4. Seeded fault: guest runs the Rust binary when Python was selected -> fails loudly.
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_BIN", "python")
        fake_wrong = _FakeSlotRehearsalVm(
            running_exe=self._RUST_TARGET,
            readlinks=readlinks,
        )
        wrong_tmp = tmp_path / "wrong"
        wrong_tmp.mkdir()
        with pytest.raises(AssertionError, match="silvasonic-network-helper"):
            vm_mod._Station(fake_wrong).prepare(wrong_tmp)
