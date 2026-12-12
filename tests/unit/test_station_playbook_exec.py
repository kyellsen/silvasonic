"""Real ``ansible-playbook`` execution tests for ``deploy/prototype/station.yml`` (R2).

Runs the actual ``ansible-playbook`` engine on generated harness plays against
``localhost`` with ``connection: local``, ``become: false``, and no network, keeping
``ANSIBLE_HOME``, ``ANSIBLE_LOCAL_TEMP``, ``ANSIBLE_REMOTE_TEMP``, ``ANSIBLE_CONFIG``,
and ``ANSIBLE_CALLBACK_PLUGINS`` inside each test's ``tmp_path``. ``TMPDIR`` is set to a
short session directory (``<basetemp>/t``) inside pytest's basetemp whenever its path fits
within Linux's 75-byte safe ``AF_UNIX`` ``sun_path`` ceiling on Python <3.14, and omitted
otherwise.

Every tested task and conditional is taken directly from the parsed
``deploy/prototype/station.yml`` by task name (never copied text), covering:
- the preflight that precedes any change on the station,
- the native Recorder install/converge block, and
- the downstream native Recorder rollout blocks (retirement detection, stack stop
  cut-over guard, legacy Recorder cleanup, runtime directory/tmpfiles, masked stack
  start reporting, USB recording proof, retired image cleanup, and end-of-play summary).

When ``ansible-playbook`` is absent from ``PATH`` or fails its once-per-session startup
preflight before executing any task, real-engine tests skip with a stated reason unless
``SILVASONIC_REQUIRE_NATIVE_TOOLS=1`` is set, in which case they fail.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit._station_playbook import (
    EffectiveTask,
    load_station_play,
    station_effective_tasks,
)

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_PATH = _ROOT / "compose.yml"

_COMMIT_A = "a" * 40
_COMMIT_B = "b" * 40
_RELEASE_A = f"0.9.4+{_COMMIT_A[:8]}"
_INVENTED_ID_1 = "0869-0389-00000000CAFE"
_INVENTED_ID_2 = "0869-0389-00000000BEEF"
_UDEV_REFUSAL_RULE = "/etc/udev/rules.d/90-silvasonic-recorder.rules"
_UDEV_ASSERT_TASK = "Refuse when udev does not start every plugged native Recorder"
_INVENTED_TARBALL = f"/invented/releases/silvasonic-{_RELEASE_A}-linux-arm64.tar.zst"
_INVENTED_ENV_MISMATCH = (
    "/etc/silvasonic/station.env disagrees with the play "
    "(data_root='/var/lib/other' vs '/home/station/silvasonic-data', "
    "runtime_path='/run/silvasonic' vs '/run/silvasonic')"
)

_PURE_EXEC_MODULES = frozenset(
    {
        "ansible.builtin.assert",
        "ansible.builtin.fail",
        "ansible.builtin.set_fact",
        "ansible.builtin.debug",
    }
)

# Blocks and standalone top-level tasks in scope for the preflight and native Recorder
# rollout harness. Every leaf task inside these entries must be exercised by the harness.
_FIRST_HOST_CHANGE_TASK = "Install the packages the quick start asks for"
_NATIVE_TOP_LEVEL_NAMES = frozenset(
    {
        "Install the runtime packages the native Recorder and installer need",
        "Check whether the ref's Controller references an FFmpeg Recorder container image",
        "Record whether this ref retires the FFmpeg Recorder container and image",
        "Install or converge the native Recorder release while the old stack records",
        "Find legacy FFmpeg Recorder containers before stopping the stack",
        "Stop the running stack before the code under it changes",
        "Ensure no legacy FFmpeg Recorder container survives before the new stack starts",
        "Clean up leftover network-helper paths under /run/silvasonic",
        "Ensure the shared runtime directory exists before starting the stack",
        "Verify no legacy FFmpeg Recorder container survives immediately before starting the stack",
        "Start the stack",
        "Report stack start result (with gateway login masked)",
        "Activate and prove native Recorder units for plugged USB microphones",
        "Remove retired FFmpeg Recorder images after the new stack is up",
        "Show the native Recorders",
        _UDEV_ASSERT_TASK,
    }
)

# Self-contained Ansible notification callback plugin (ansible-core builtin only, no external
# collections) that records structured per-task outcomes inside tmp_path without ever logging
# censored (no_log: true) values.
_CALLBACK_PLUGIN_SOURCE = '''"""Test-only Ansible callback recording task outcomes to JSON."""

from __future__ import annotations

import json
import os
from typing import Any

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
name: harness_recorder
type: notification
short_description: Record structured task events for silvasonic unit tests
requirements: []
"""


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "harness_recorder"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self) -> None:
        super().__init__()
        self._events: list[dict[str, Any]] = []
        self._play_name = ""

    def v2_playbook_on_play_start(self, play: Any) -> None:
        self._play_name = str(play.get_name())

    def _record(self, status: str, result: Any) -> None:
        raw = result._result if isinstance(result._result, dict) else {}
        censored = bool(raw.get("censored"))
        self._events.append(
            {
                "play": self._play_name,
                "task": str(result._task.get_name()),
                "status": status,
                "changed": bool(raw.get("changed", False)),
                "censored": censored,
                "msg": None if censored else raw.get("msg"),
                "failed_when_result": raw.get("failed_when_result"),
                "warnings": list(raw.get("warnings") or []),
                "deprecations": list(raw.get("deprecations") or []),
            }
        )

    def v2_runner_on_ok(self, result: Any) -> None:
        raw = result._result if isinstance(result._result, dict) else {}
        status = "changed" if raw.get("changed") else "ok"
        self._record(status, result)

    def v2_runner_on_failed(self, result: Any, ignore_errors: bool = False) -> None:
        self._record("failed", result)

    def v2_runner_on_skipped(self, result: Any) -> None:
        self._record("skipped", result)

    def v2_runner_on_unreachable(self, result: Any) -> None:
        self._record("unreachable", result)

    def v2_playbook_on_stats(self, stats: Any) -> None:
        out_path = os.environ.get("SILVASONIC_HARNESS_RESULTS")
        if out_path:
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(self._events, fh, default=str)
'''


@dataclass(frozen=True)
class HarnessRun:
    """Outcome of one ``ansible-playbook`` harness execution."""

    returncode: int
    stdout: str
    stderr: str
    events: list[dict[str, Any]]

    def event(self, task_name: str, *, play: str | None = None) -> dict[str, Any]:
        matches = [
            ev
            for ev in self.events
            if ev["task"] == task_name and (play is None or ev["play"] == play)
        ]
        assert len(matches) == 1, (
            f"Expected 1 event for task {task_name!r} (play={play!r}), found {len(matches)}:\n"
            f"{matches}\nSTDOUT:\n{self.stdout}\nSTDERR:\n{self.stderr}"
        )
        return matches[0]

    def events_by_task(self, *, play: str | None = None) -> dict[str, dict[str, Any]]:
        filtered = [ev for ev in self.events if play is None or ev["play"] == play]
        return {ev["task"]: ev for ev in filtered}


# Linux AF_UNIX sun_path limit is 108 bytes; CPython's multiprocessing Listener appends
# 32 bytes (pymp-XXXXXXXX/sock-XXXXXXXXXXXX), leaving 75 bytes as the safe TMPDIR ceiling
# on Python <3.14 (Python >=3.14 falls back to /tmp via _get_base_temp_dir).
_AF_UNIX_SAFE_TMPDIR_MAX = 75


@dataclass(frozen=True)
class AnsibleEnginePreflight:
    """Result of the once-per-session ``ansible-playbook`` startup preflight."""

    binary: str | None
    version: str
    ok: bool
    reason: str | None
    attempts: int
    tmpdir: Path | None = None


def _short_basetemp_tmpdir(basetemp: Path) -> Path | None:
    """Return ``basetemp / 't'`` if it fits inside Linux's AF_UNIX socket ceiling, else None."""
    candidate = basetemp / "t"
    if len(str(candidate)) > _AF_UNIX_SAFE_TMPDIR_MAX:
        return None
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def _last_error_line(stderr: str, stdout: str) -> str:
    """Return the last non-empty stderr line (falling back to stdout if stderr is empty)."""
    stderr_lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if stderr_lines:
        return stderr_lines[-1]
    stdout_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if stdout_lines:
        return stdout_lines[-1]
    return "no output"


def _build_ansible_env(
    work: Path,
    *,
    cb_dir: Path | None = None,
    results_path: Path | None = None,
    tmpdir: Path | None = None,
) -> dict[str, str]:
    """Build a minimal, deterministic environment for ``ansible-playbook``.

    Uses a short session ``TMPDIR`` inside pytest's basetemp whenever its path is
    within Linux's 75-byte ``AF_UNIX`` safe ceiling (keeping ``multiprocessing``
    RPC sockets out of ``/tmp`` while staying safe on Python 3.12), and drops
    ``TMPDIR`` otherwise. Also drops ``XDG_CACHE_HOME``, pytest/xdist internals,
    workspace ``PYTHONPATH``/``VIRTUAL_ENV``, and ambient ``ANSIBLE_*`` settings.
    Every Ansible-managed directory stays strictly inside ``work`` (a subdirectory
    of ``tmp_path``) with short names.
    """
    home = work / "h"
    local_tmp = work / "l"
    remote_tmp = work / "r"
    dirs = [home, local_tmp, remote_tmp]
    if cb_dir is not None:
        dirs.append(cb_dir)
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)

    cfg_path = work / "ansible.cfg"
    cfg_path.write_text("[defaults]\n", encoding="utf-8")

    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LC_ALL": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C.UTF-8",
        "ANSIBLE_CONFIG": str(cfg_path),
        "ANSIBLE_HOME": str(home),
        "ANSIBLE_LOCAL_TEMP": str(local_tmp),
        "ANSIBLE_REMOTE_TEMP": str(remote_tmp),
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "false",
        "ANSIBLE_LOCALHOST_WARNING": "false",
        "ANSIBLE_DEPRECATION_WARNINGS": "true",
        "ANSIBLE_RETRY_FILES_ENABLED": "false",
    }
    if tmpdir is not None and len(str(tmpdir)) <= _AF_UNIX_SAFE_TMPDIR_MAX:
        tmpdir.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(tmpdir)
    for key in ("USER", "LOGNAME"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    if cb_dir is not None:
        env["ANSIBLE_CALLBACK_PLUGINS"] = str(cb_dir)
        env["ANSIBLE_CALLBACKS_ENABLED"] = "harness_recorder"
    if results_path is not None:
        env["SILVASONIC_HARNESS_RESULTS"] = str(results_path)
    return env


def _probe_engine_version(binary: str, work_dir: Path, *, tmpdir: Path | None = None) -> str:
    """Return a one-line version string for ``binary`` using the clean harness environment."""
    env = _build_ansible_env(work_dir, tmpdir=tmpdir)
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unknown version ({exc})"

    stdout_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or not stdout_lines:
        detail = _last_error_line(proc.stderr, proc.stdout)
        return f"unknown version (exit {proc.returncode}: {detail})"

    banner = stdout_lines[0]
    py_ver = next(
        (
            line.split("=", 1)[1].strip().split()[0]
            for line in stdout_lines[1:]
            if line.lower().startswith("python version") and "=" in line
        ),
        None,
    )
    if py_ver:
        return f"{banner} (Python {py_ver})"
    return banner


def _run_engine_preflight(
    base_dir: Path,
    *,
    binary: str | None = None,
    max_attempts: int = 2,
    tmpdir: Path | None = None,
) -> AnsibleEnginePreflight:
    """Verify ``ansible-playbook`` can start and execute a trivial ``debug`` task.

    Runs the trivial play with the exact environment used by real harness runs and
    retries once on startup failure before any task event is recorded.
    """
    resolved_tmpdir = tmpdir if tmpdir is not None else _short_basetemp_tmpdir(base_dir.parent)
    resolved = binary if binary is not None else shutil.which("ansible-playbook")
    if resolved is None:
        return AnsibleEnginePreflight(
            binary=None,
            version="not installed",
            ok=False,
            reason="ansible-playbook is not on PATH; cannot execute station.yml harness plays",
            attempts=0,
            tmpdir=resolved_tmpdir,
        )

    version = _probe_engine_version(resolved, base_dir / "ver", tmpdir=resolved_tmpdir)
    trivial_play = _make_play(
        "engine_preflight",
        {},
        [{"name": "preflight_ok", "ansible.builtin.debug": {"msg": "ok"}}],
    )

    last_run: HarnessRun | None = None
    attempts = 0
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        run = _run_harness_playbook(
            resolved,
            base_dir,
            f"try-{attempt}",
            [trivial_play],
            tmpdir=resolved_tmpdir,
        )
        last_run = run
        if (
            run.returncode == 0
            and len(run.events) == 1
            and run.events[0].get("task") == "preflight_ok"
            and run.events[0].get("status") == "ok"
        ):
            return AnsibleEnginePreflight(
                binary=resolved,
                version=version,
                ok=True,
                reason=None,
                attempts=attempts,
                tmpdir=resolved_tmpdir,
            )
        if run.returncode != 0 and not run.events:
            # Engine failed before executing any task: retry once.
            continue
        break

    assert last_run is not None
    detail = _last_error_line(last_run.stderr, last_run.stdout)
    reason = (
        f"ansible-playbook preflight failed before any task ran "
        f"({version}, exit {last_run.returncode}, attempts={attempts}): {detail}"
    )
    return AnsibleEnginePreflight(
        binary=resolved,
        version=version,
        ok=False,
        reason=reason,
        attempts=attempts,
        tmpdir=resolved_tmpdir,
    )


def _require_ansible_engine(preflight: AnsibleEnginePreflight) -> str:
    """Return the preflighted ``ansible-playbook`` path, or skip/fail per policy."""
    if preflight.ok and preflight.binary is not None:
        return preflight.binary
    reason = preflight.reason or f"ansible-playbook preflight failed ({preflight.version})"
    if os.environ.get("SILVASONIC_REQUIRE_NATIVE_TOOLS") == "1":
        pytest.fail(f"SILVASONIC_REQUIRE_NATIVE_TOOLS=1 but {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="session")
def ansible_engine(tmp_path_factory: pytest.TempPathFactory) -> AnsibleEnginePreflight:
    """Run the ``ansible-playbook`` startup preflight once per session / xdist worker."""
    short_tmp = _short_basetemp_tmpdir(tmp_path_factory.getbasetemp())
    return _run_engine_preflight(tmp_path_factory.mktemp("ap-pre"), tmpdir=short_tmp)


def _index_effective_tasks() -> dict[str, EffectiveTask]:
    indexed: dict[str, EffectiveTask] = {}
    for eff in station_effective_tasks():
        name = eff.task.get("name")
        assert isinstance(name, str) and name, f"Unnamed task in station.yml: {eff.task!r}"
        assert name not in indexed, f"Duplicate task name in station.yml: {name!r}"
        indexed[name] = eff
    return indexed


def _in_scope_effective_tasks() -> list[EffectiveTask]:
    """Return every leaf task in preflight (before first host change) and native Recorder blocks."""
    play = load_station_play()
    top_tasks: list[dict[str, Any]] = play["tasks"]
    first_host_idx = next(
        idx for idx, task in enumerate(top_tasks) if task.get("name") == _FIRST_HOST_CHANGE_TASK
    )
    in_scope_top_indices = set(range(first_host_idx)) | {
        idx for idx, task in enumerate(top_tasks) if task.get("name") in _NATIVE_TOP_LEVEL_NAMES
    }
    return [
        eff for eff in station_effective_tasks(play) if eff.top_level_index in in_scope_top_indices
    ]


def _is_pure_exec_task(task: dict[str, Any]) -> bool:
    return any(mod in task for mod in _PURE_EXEC_MODULES)


def _build_real_task(
    indexed: dict[str, EffectiveTask],
    name: str,
    *,
    include_inherited_when: bool = True,
    task_name: str | None = None,
) -> dict[str, Any]:
    """Extract a pure task verbatim from parsed ``station.yml`` by name."""
    eff = indexed[name]
    assert _is_pure_exec_task(eff.task), f"Task {name!r} is not a pure engine task"
    assert not eff.task.get("become"), f"Pure task {name!r} unexpectedly sets become"
    assert "delegate_to" not in eff.task, f"Pure task {name!r} unexpectedly sets delegate_to"
    cloned = copy.deepcopy(eff.task)
    if task_name is not None:
        cloned["name"] = task_name
    if include_inherited_when:
        if eff.when_clauses:
            cloned["when"] = list(eff.when_clauses)
    elif "when" in eff.task:
        cloned["when"] = copy.deepcopy(eff.task["when"])
    else:
        cloned.pop("when", None)
    return cloned


def _build_conditional_probe_task(
    indexed: dict[str, EffectiveTask],
    name: str,
    *,
    include_inherited_when: bool = True,
    preserve_register: bool = False,
    task_name: str | None = None,
) -> dict[str, Any]:
    """Build a no-op task that evaluates a station task's exact conditionals in Ansible.

    Copies ``when`` (including enclosing block ``when``), ``changed_when``, ``failed_when``,
    ``until``, task-level ``vars``, and ``no_log`` verbatim from parsed ``station.yml`` so
    the real Ansible engine evaluates every conditional without running station commands.
    """
    eff = indexed[name]
    probe: dict[str, Any] = {
        "name": task_name or name,
        "ansible.builtin.debug": {"msg": "conditional-evaluated"},
    }
    if include_inherited_when:
        if eff.when_clauses:
            probe["when"] = list(eff.when_clauses)
    elif "when" in eff.task:
        probe["when"] = copy.deepcopy(eff.task["when"])
    if "vars" in eff.task:
        task_vars = copy.deepcopy(eff.task["vars"])
        probe["vars"] = task_vars
        if isinstance(task_vars, dict) and task_vars:
            # Ansible templates task-level vars lazily and type_debug accepts
            # UndefinedMarker/CapturedExceptionMarker; forcing string/length
            # evaluation first trips any broken template while emitting only
            # type_debug (never any secret value).
            probe["ansible.builtin.debug"] = {
                "msg": {
                    key: (
                        f"{{{{ ({key} | string | length >= 0)"
                        f" | ternary({key} | type_debug, '') }}}}"
                    )
                    for key in task_vars
                }
            }
    for key in ("changed_when", "failed_when"):
        if key in eff.task:
            probe[key] = copy.deepcopy(eff.task[key])
    if "until" in eff.task:
        probe["until"] = copy.deepcopy(eff.task["until"])
        probe["retries"] = 1
        probe["delay"] = 0
    if eff.task.get("no_log"):
        probe["no_log"] = True
    if preserve_register and "register" in eff.task:
        probe["register"] = eff.task["register"]
    return probe


def _build_step(
    indexed: dict[str, EffectiveTask],
    name: str,
    *,
    preserve_register: bool = False,
) -> dict[str, Any]:
    eff = indexed[name]
    if _is_pure_exec_task(eff.task):
        return _build_real_task(indexed, name)
    return _build_conditional_probe_task(indexed, name, preserve_register=preserve_register)


def _run_harness_playbook(
    ansible_playbook: str,
    tmp_path: Path,
    run_name: str,
    plays: list[dict[str, Any]],
    *,
    tmpdir: Path | None = None,
) -> HarnessRun:
    """Write and run a harness playbook strictly inside ``tmp_path``."""
    work = tmp_path / run_name
    cb_dir = work / "cb"
    results_path = work / "results.json"
    env = _build_ansible_env(work, cb_dir=cb_dir, results_path=results_path, tmpdir=tmpdir)

    (cb_dir / "harness_recorder.py").write_text(_CALLBACK_PLUGIN_SOURCE, encoding="utf-8")
    playbook_path = work / "harness.yml"
    playbook_path.write_text(yaml.safe_dump(plays, sort_keys=False), encoding="utf-8")

    proc = subprocess.run(
        [
            ansible_playbook,
            "--inventory",
            "localhost,",
            "--connection",
            "local",
            str(playbook_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    events: list[dict[str, Any]] = []
    if results_path.is_file():
        events = json.loads(results_path.read_text(encoding="utf-8"))
    return HarnessRun(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        events=events,
    )


def _assert_no_engine_warnings(run: HarnessRun) -> None:
    for ev in run.events:
        assert not ev["warnings"], f"Unexpected warning on {ev['task']!r}: {ev['warnings']}"
        assert not ev["deprecations"], (
            f"Unexpected deprecation on {ev['task']!r}: {ev['deprecations']}"
        )


def _base_canned_vars() -> dict[str, Any]:
    """Invented canned facts and play vars for a first native Recorder cut-over run."""
    play = load_station_play()
    play_vars = copy.deepcopy(play["vars"])
    compose_head = _COMPOSE_PATH.read_text(encoding="utf-8")
    return {
        **play_vars,
        "ansible_facts": {
            "architecture": "aarch64",
            "distribution": "Debian",
            "distribution_major_version": "13",
            "distribution_version": "13.1",
            "user_dir": "/home/station",
            "user_id": "station",
            "user_uid": 1000,
            "user_gid": 1000,
        },
        "silvasonic_wifi": True,
        "silvasonic_wifi_country": "DE",
        "silvasonic_image_source": "ghcr",
        "silvasonic_network_helper": False,
        "silvasonic_fresh_database": False,
        "silvasonic_require_recording": True,
        "silvasonic_resolved": {"stdout": _COMMIT_A},
        "silvasonic_has_native_installer": {"rc": 0},
        "silvasonic_release_tarball": _INVENTED_TARBALL,
        "silvasonic_release_verify": {
            "stdout": json.dumps(
                {
                    "release_id": _RELEASE_A,
                    "commit": _COMMIT_A,
                    "target_arch": "aarch64",
                    "tarball_path": _INVENTED_TARBALL,
                    "tarball_name": Path(_INVENTED_TARBALL).name,
                }
            )
        },
        "silvasonic_compose": {"stdout": compose_head},
        "silvasonic_controller_uses_ffmpeg_recorder": {"rc": 1},
        "silvasonic_native_check": {
            "rc": 0,
            "stdout": json.dumps({"converged": False, "env_mismatch": None}),
        },
        "silvasonic_workspace_for_native": {"stat": {"exists": True}},
        "silvasonic_stage_installer": {"rc": 0, "stdout": "changed\n"},
        "silvasonic_native_init_env": {
            "rc": 0,
            "changed": True,
            "skipped": False,
            "stdout": json.dumps({"ok": True, "changed": True}),
        },
        "silvasonic_native_install": {
            "rc": 0,
            "changed": True,
            "skipped": False,
            "stdout": json.dumps({"ok": True, "changed": True}),
        },
        "silvasonic_installed": {"stat": {"exists": True}},
        "silvasonic_head": {"stdout": _COMMIT_B},
        "silvasonic_stale": {"stdout_lines": ["silvasonic-controller"]},
        "silvasonic_supports_keep_tier2": {"rc": 0},
        "silvasonic_legacy_recorders_before_stop": {
            "stdout_lines": [f"cid1\tsilvasonic-recorder-{_INVENTED_ID_1}"]
        },
        "silvasonic_stack_stop": {"rc": 0},
        "silvasonic_old_controller_after_stop": {"stdout_lines": []},
        "silvasonic_legacy_recorder_ids": {"stdout_lines": ["cid1"]},
        "silvasonic_legacy_recorders_after_rm": {"stdout_lines": []},
        "silvasonic_legacy_network_helper_dir": {"stat": {"exists": False}},
        "silvasonic_legacy_network_helper_sock": {"stat": {"exists": False}},
        "silvasonic_legacy_network_helper_cleanup": {"rc": 0, "stdout": "unchanged\n"},
        "silvasonic_tmpfiles_before_start": {"stat": {"exists": True}},
        "silvasonic_tmpfiles_apply": {"rc": 0, "stdout": "changed\n"},
        "silvasonic_legacy_recorders_pre_start": {"stdout_lines": []},
        "silvasonic_start": {
            "rc": 0,
            "skipped": False,
            "stdout": "Gateway login: benchadmin / InventedToken_0001\nStack started.\n",
            "stderr": "",
        },
        "silvasonic_recorder_proof": {
            "rc": 0,
            "stdout": json.dumps(
                {
                    "changed": True,
                    "ok": True,
                    "no_cards": False,
                    "cards": [
                        {
                            "card": "card0",
                            "card_number": 0,
                            "device_id": _INVENTED_ID_1,
                            "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                            "triggered": True,
                            "started_directly": False,
                            "start_path": "udev",
                            "udev_wants": True,
                            "udev_wants_error": None,
                            "unit_state": "active",
                            "status_state": "recording",
                            "status_reason": None,
                            "recording": True,
                            "summary_line": (
                                f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  "
                                f"recording (version={_RELEASE_A}, rev=1, segments=3)  "
                                "started by udev"
                            ),
                        }
                    ],
                    "refused": [],
                    "failures": [],
                    "summary_lines": [
                        f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  "
                        f"recording (version={_RELEASE_A}, rev=1, segments=3)  started by udev"
                    ],
                }
            ),
        },
        "silvasonic_legacy_recorder_images": {"stdout_lines": ["localhost/silvasonic_recorder:v1"]},
    }


def _make_play(name: str, vars_dict: dict[str, Any], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "hosts": "localhost",
        "connection": "local",
        "become": False,
        "gather_facts": False,
        "vars": vars_dict,
        "tasks": tasks,
    }


def _write_fake_ansible(path: Path, body: str) -> str:
    """Create an executable fake ``ansible-playbook`` script using the current Python."""
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.mark.unit
class TestHarnessPolicyAndScope:
    """Pin preflight/skip/fail policy, clean harness env, and in-scope task coverage."""

    def test_missing_ansible_playbook_skips_by_default_and_fails_when_required(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)
        preflight = _run_engine_preflight(tmp_path / "missing")
        assert preflight.ok is False
        assert preflight.binary is None
        assert preflight.attempts == 0

        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        with pytest.raises(pytest.skip.Exception, match="ansible-playbook is not on PATH"):
            _require_ansible_engine(preflight)

        monkeypatch.setenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", "1")
        with pytest.raises(pytest.fail.Exception, match="SILVASONIC_REQUIRE_NATIVE_TOOLS=1"):
            _require_ansible_engine(preflight)

    def test_preflight_retries_and_skips_or_fails_when_fake_engine_exits_before_any_task(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        counter_file = tmp_path / "calls.txt"
        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-broken",
            "import pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('ansible-playbook [core 2.22.1-fake]')\n"
            "    print('  python version = 3.12.9 (/opt/pipx/venvs/ansible-core/bin/python)')\n"
            "    sys.exit(0)\n"
            f"p = pathlib.Path({str(counter_file)!r})\n"
            "p.write_text((p.read_text() if p.exists() else '') + 'call\\n')\n"
            "sys.stderr.write('[ERROR]: Unexpected Exception\\n')\n"
            "sys.stderr.write('TimeoutError: Local RPC server did not start.\\n')\n"
            "sys.exit(1)\n",
        )

        preflight = _run_engine_preflight(tmp_path / "pre", binary=fake_bin)
        assert preflight.ok is False
        assert preflight.attempts == 2
        assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 2
        assert "2.22.1-fake" in preflight.version
        assert "Python 3.12.9" in preflight.version
        assert preflight.reason is not None
        assert "2.22.1-fake" in preflight.reason
        assert "Python 3.12.9" in preflight.reason
        assert "TimeoutError: Local RPC server did not start." in preflight.reason

        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        with pytest.raises(
            pytest.skip.Exception,
            match=r"2\.22\.1-fake.*TimeoutError: Local RPC server did not start\.",
        ):
            _require_ansible_engine(preflight)

        monkeypatch.setenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", "1")
        with pytest.raises(
            pytest.fail.Exception,
            match=r"SILVASONIC_REQUIRE_NATIVE_TOOLS=1.*2\.22\.1-fake.*Local RPC server",
        ):
            _require_ansible_engine(preflight)

    def test_preflight_recovers_when_fake_engine_succeeds_on_second_attempt(
        self, tmp_path: Path
    ) -> None:
        counter_file = tmp_path / "calls.txt"
        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-flaky",
            "import json, os, pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('ansible-playbook [core 2.22.1-flaky]')\n"
            "    sys.exit(0)\n"
            f"p = pathlib.Path({str(counter_file)!r})\n"
            "n = len(p.read_text().splitlines()) if p.exists() else 0\n"
            "p.write_text((p.read_text() if p.exists() else '') + f'{n + 1}\\n')\n"
            "if n == 0:\n"
            "    sys.stderr.write('TimeoutError: Local RPC server did not start.\\n')\n"
            "    sys.exit(1)\n"
            "out = pathlib.Path(os.environ['SILVASONIC_HARNESS_RESULTS'])\n"
            "out.write_text(json.dumps([{'play': 'engine_preflight', 'task': 'preflight_ok', "
            "'status': 'ok', 'changed': False, 'censored': False, 'msg': 'ok', "
            "'failed_when_result': None, 'warnings': [], 'deprecations': []}]))\n"
            "sys.exit(0)\n",
        )

        preflight = _run_engine_preflight(tmp_path / "pre", binary=fake_bin)
        assert preflight.ok is True
        assert preflight.attempts == 2
        assert preflight.reason is None
        assert _require_ansible_engine(preflight) == fake_bin

    def test_preflight_passes_with_working_fake_engine_and_play_failure_never_skips(
        self, tmp_path: Path
    ) -> None:
        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-ok",
            "import json, os, pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('ansible-playbook [core 2.22.1-ok]')\n"
            "    print('  python version = 3.12.9 (/opt/pipx/venvs/ansible-core/bin/python)')\n"
            "    sys.exit(0)\n"
            "play_text = pathlib.Path(sys.argv[-1]).read_text(encoding='utf-8')\n"
            "out = pathlib.Path(os.environ['SILVASONIC_HARNESS_RESULTS'])\n"
            "if 'preflight_ok' in play_text:\n"
            "    out.write_text(json.dumps([{'play': 'engine_preflight', 'task': 'preflight_ok', "
            "'status': 'ok', 'changed': False, 'censored': False, 'msg': 'ok', "
            "'failed_when_result': None, 'warnings': [], 'deprecations': []}]))\n"
            "    sys.exit(0)\n"
            "out.write_text(json.dumps([{'play': 'real', 'task': 'broken_task', "
            "'status': 'failed', 'changed': False, 'censored': False, 'msg': 'boom', "
            "'failed_when_result': None, 'warnings': [], 'deprecations': []}]))\n"
            "sys.exit(2)\n",
        )

        preflight = _run_engine_preflight(tmp_path / "pre", binary=fake_bin)
        assert preflight.ok is True
        assert preflight.attempts == 1
        assert "2.22.1-ok" in preflight.version
        assert _require_ansible_engine(preflight) == fake_bin

        # A play-level failure in a real harness run is returned as rc != 0, never skipped.
        real_run = _run_harness_playbook(
            fake_bin,
            tmp_path,
            "real_fail",
            [
                _make_play(
                    "real", {}, [{"name": "broken_task", "ansible.builtin.fail": {"msg": "boom"}}]
                )
            ],
        )
        assert real_run.returncode == 2
        assert real_run.event("broken_task", play="real")["status"] == "failed"

    def test_harness_env_drops_tmpdir_xdg_and_xdist_leaks_and_stays_in_tmp_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_dump = tmp_path / "child_env.json"
        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-env",
            "import json, os, pathlib, sys\n"
            f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
            "out = pathlib.Path(os.environ['SILVASONIC_HARNESS_RESULTS'])\n"
            "out.write_text('[]')\n"
            "sys.exit(0)\n",
        )
        monkeypatch.setenv("TMPDIR", "/invented/" + "x" * 100)
        monkeypatch.setenv("XDG_CACHE_HOME", "/invented/xdg-cache")
        monkeypatch.setenv("PYTHONPATH", "/invented/workspace/packages")
        monkeypatch.setenv("VIRTUAL_ENV", "/invented/venv")
        monkeypatch.setenv("PYTHONHOME", "/invented/pyhome")
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
        monkeypatch.setenv("ANSIBLE_STDOUT_CALLBACK", "ambient_custom")

        run = _run_harness_playbook(
            fake_bin,
            tmp_path,
            "env_check",
            [_make_play("p", {}, [{"name": "t", "ansible.builtin.debug": {"msg": "ok"}}])],
        )
        assert run.returncode == 0
        child_env: dict[str, str] = json.loads(env_dump.read_text(encoding="utf-8"))
        for dropped in (
            "TMPDIR",
            "XDG_CACHE_HOME",
            "PYTHONPATH",
            "VIRTUAL_ENV",
            "PYTHONHOME",
            "PYTEST_XDIST_WORKER",
            "ANSIBLE_STDOUT_CALLBACK",
        ):
            assert dropped not in child_env, f"{dropped} must not leak into ansible-playbook env"

        for key in (
            "HOME",
            "ANSIBLE_HOME",
            "ANSIBLE_LOCAL_TEMP",
            "ANSIBLE_REMOTE_TEMP",
            "ANSIBLE_CONFIG",
            "ANSIBLE_CALLBACK_PLUGINS",
            "SILVASONIC_HARNESS_RESULTS",
        ):
            assert Path(child_env[key]).is_relative_to(tmp_path), (
                f"{key}={child_env[key]!r} must stay inside tmp_path={tmp_path!r}"
            )

    def test_preflight_sets_short_basetemp_tmpdir_instead_of_writing_to_system_tmp(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """F4: keep ansible multiprocessing AF_UNIX sockets inside basetemp when <= 75 bytes."""
        env_dump = tmp_path / "preflight_env.json"
        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-tmpdir",
            "import json, os, pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('ansible-playbook [core 2.22.1-tmp]')\n"
            "    sys.exit(0)\n"
            f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
            "out = pathlib.Path(os.environ['SILVASONIC_HARNESS_RESULTS'])\n"
            "out.write_text(json.dumps([{'play': 'engine_preflight', 'task': 'preflight_ok', "
            "'status': 'ok', 'changed': False, 'censored': False, 'msg': 'ok', "
            "'failed_when_result': None, 'warnings': [], 'deprecations': []}]))\n"
            "sys.exit(0)\n",
        )
        ambient_long = "/invented/" + "x" * 100
        monkeypatch.setenv("TMPDIR", ambient_long)

        basetemp = tmp_path_factory.getbasetemp()
        preflight = _run_engine_preflight(tmp_path_factory.mktemp("f4pre"), binary=fake_bin)
        assert preflight.ok is True

        child_env: dict[str, str] = json.loads(env_dump.read_text(encoding="utf-8"))
        short_candidate = basetemp / "t"
        if len(str(short_candidate)) <= 75:
            assert "TMPDIR" in child_env, (
                f"Expected TMPDIR under basetemp ({short_candidate}) to avoid /tmp writes"
            )
            assert Path(child_env["TMPDIR"]).is_relative_to(basetemp)
            assert len(child_env["TMPDIR"]) <= 75
            assert child_env["TMPDIR"] != ambient_long
            assert preflight.tmpdir == short_candidate
        else:
            assert "TMPDIR" not in child_env

        # Oversized tmpdir (> 75 bytes) must still be omitted for Python 3.12 AF_UNIX safety.
        long_dir = tmp_path / ("z" * 80)
        long_env = _build_ansible_env(tmp_path / "long_check", tmpdir=long_dir)
        assert "TMPDIR" not in long_env

    def test_session_header_reports_engine_version_or_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        request: pytest.FixtureRequest,
    ) -> None:
        from tests.unit import conftest as unit_conftest

        monkeypatch.setattr(shutil, "which", lambda _cmd: None)
        assert unit_conftest._probe_ansible_playbook_header(request.config) == (
            "ansible-playbook: not on PATH"
        )

        fake_bin = _write_fake_ansible(
            tmp_path / "fake-ansible-hdr",
            "import sys\n"
            "print('ansible-playbook [core 2.22.1-hdr]')\n"
            "print('  python version = 3.12.9 (/opt/pipx/venvs/ansible-core/bin/python)')\n"
            "sys.exit(0)\n",
        )
        monkeypatch.setattr(shutil, "which", lambda _cmd: fake_bin)
        assert unit_conftest._probe_ansible_playbook_header(request.config) == (
            "ansible-playbook: ansible-playbook [core 2.22.1-hdr] (Python 3.12.9)"
        )
        if not hasattr(request.config, "workerinput"):
            assert unit_conftest.pytest_report_header(request.config) == [
                "ansible-playbook: ansible-playbook [core 2.22.1-hdr] (Python 3.12.9)"
            ]

    def test_scope_covers_every_preflight_and_native_task_and_preserves_no_log(self) -> None:
        indexed = _index_effective_tasks()
        in_scope = _in_scope_effective_tasks()
        assert len(in_scope) >= 45

        for eff in in_scope:
            name = eff.task["name"]
            step = _build_step(indexed, name)
            if eff.task.get("no_log"):
                assert step.get("no_log") is True, f"Harness step for {name!r} dropped no_log: true"


@pytest.mark.unit
class TestStationPlaybookRealExecution:
    """Execute parsed ``station.yml`` tasks and conditionals with real ``ansible-playbook``."""

    def test_r1_station_env_mismatch_assert_passes_on_none_and_fails_with_exact_text(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R1: assert passes when env_mismatch is None and fails with mismatch text otherwise."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()
        r1_name = "Refuse when existing /etc/silvasonic/station.env disagrees with the play"

        good_first = _make_play(
            "r1_good_first_run",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_native_state": {"converged": False, "env_mismatch": None},
            },
            [_build_real_task(indexed, r1_name)],
        )
        good_second = _make_play(
            "r1_good_second_run",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_native_state": {"converged": True, "env_mismatch": None},
            },
            [_build_real_task(indexed, r1_name)],
        )
        bad_mismatch = _make_play(
            "r1_bad_mismatch",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_native_state": {
                    "converged": False,
                    "env_mismatch": _INVENTED_ENV_MISMATCH,
                },
            },
            [
                {
                    "name": "r1_refusal_block",
                    "block": [
                        _build_real_task(indexed, r1_name),
                        {
                            "name": "sentinel_r1_should_have_failed",
                            "ansible.builtin.fail": {"msg": "UNEXPECTED_PASS:r1"},
                        },
                    ],
                    "rescue": [
                        {
                            "name": "rescued_r1_mismatch",
                            "ansible.builtin.debug": {"msg": "rescued"},
                        }
                    ],
                }
            ],
        )

        bad_empty = _make_play(
            "r1_bad_empty_string",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_native_state": {"converged": False, "env_mismatch": ""},
            },
            [
                {
                    "name": "r1_empty_refusal_block",
                    "block": [
                        _build_real_task(indexed, r1_name),
                        {
                            "name": "sentinel_r1_empty_should_have_failed",
                            "ansible.builtin.fail": {"msg": "UNEXPECTED_PASS:r1_empty"},
                        },
                    ],
                    "rescue": [
                        {
                            "name": "rescued_r1_empty",
                            "ansible.builtin.debug": {"msg": "rescued"},
                        }
                    ],
                }
            ],
        )

        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "r1_env_mismatch",
            [good_first, good_second, bad_mismatch, bad_empty],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode == 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        _assert_no_engine_warnings(run)

        assert run.event(r1_name, play="r1_good_first_run")["status"] == "ok"
        assert run.event(r1_name, play="r1_good_second_run")["status"] == "ok"

        failed_ev = run.event(r1_name, play="r1_bad_mismatch")
        assert failed_ev["status"] == "failed"
        assert failed_ev["msg"] == _INVENTED_ENV_MISMATCH
        assert all(ev["task"] != "sentinel_r1_should_have_failed" for ev in run.events)

        empty_ev = run.event(r1_name, play="r1_bad_empty_string")
        assert empty_ev["status"] == "failed"
        assert "disagrees with the play" in str(empty_ev["msg"])
        assert all(ev["task"] != "sentinel_r1_empty_should_have_failed" for ev in run.events)

    def test_first_run_preflight_and_native_rollout_logic(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R2: execute all in-scope pure tasks and conditionals for a first cut-over run."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()
        in_scope = _in_scope_effective_tasks()

        steps = [_build_step(indexed, eff.task["name"]) for eff in in_scope]
        # Verify set_fact outputs produced by the engine itself (exact types and values).
        steps.append(
            {
                "name": "verify_first_run_set_facts",
                "ansible.builtin.assert": {
                    "that": [
                        "silvasonic_has_native_recorder is boolean",
                        "silvasonic_has_native_recorder is true",
                        "silvasonic_release_meta.release_id == '" + _RELEASE_A + "'",
                        "silvasonic_retires_ffmpeg_recorder is boolean",
                        "silvasonic_retires_ffmpeg_recorder is true",
                        "silvasonic_native_state.converged is false",
                        "silvasonic_native_state.env_mismatch is none",
                        "silvasonic_recorder_proof_result.ok is true",
                    ],
                    "fail_msg": "First-run set_fact verification failed",
                },
            }
        )

        # Second play in same invocation has no set_fact collision: test brand-new station
        # workspace creation branch (workspace_for_native.stat.exists == False).
        fresh_ws_play = _make_play(
            "first_run_missing_workspace",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_native_state": {"converged": False, "env_mismatch": None},
                "silvasonic_workspace_for_native": {"stat": {"exists": False}},
            },
            [
                _build_conditional_probe_task(
                    indexed,
                    "Ensure the station workspace exists for the native Recorder installer",
                )
            ],
        )

        # Put the fresh_ws_play FIRST (no set_fact), then the full first_run play!
        first_run_play = _make_play("first_run_cutover", _base_canned_vars(), steps)
        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "first_run",
            [fresh_ws_play, first_run_play],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode == 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        _assert_no_engine_warnings(run)

        # Brand-new station creates the missing workspace.
        assert (
            run.event(
                "Ensure the station workspace exists for the native Recorder installer",
                play="first_run_missing_workspace",
            )["status"]
            == "ok"
        )

        by_task = run.events_by_task(play="first_run_cutover")
        expected_names = {eff.task["name"] for eff in in_scope}
        assert expected_names.issubset(by_task.keys())

        # Every pure task and conditional ran with the exact expected outcome.
        assert by_task["Refuse anything but a 64-bit Debian 13"]["status"] == "ok"
        assert (
            by_task["Refuse when existing /etc/silvasonic/station.env disagrees with the play"][
                "status"
            ]
            == "ok"
        )
        assert by_task["Record native Recorder convergence state"]["censored"] is True
        assert by_task["Report native Recorder convergence check failure"]["status"] == "skipped"
        assert (
            by_task["Ensure the station workspace exists for the native Recorder installer"][
                "status"
            ]
            == "skipped"
        )
        assert (
            by_task["Stage deploy/native/install.py from the verified release tarball"]["status"]
            == "changed"
        )
        assert (
            by_task["Initialise /etc/silvasonic/station.env with the installer"]["status"]
            == "changed"
        )
        assert by_task["Initialise /etc/silvasonic/station.env with the installer"]["censored"]
        assert by_task["Report native Recorder init-env failure"]["status"] == "skipped"
        assert (
            by_task["Install the native Recorder release with the installer"]["status"] == "changed"
        )
        assert by_task["Install the native Recorder release with the installer"]["censored"]
        assert by_task["Report native Recorder install failure"]["status"] == "skipped"
        assert (
            by_task["Remove the staged native release tarball after installation"]["status"] == "ok"
        )
        stop_ev = by_task["Stop the running stack before the code under it changes"]
        assert stop_ev["status"] == "changed"
        assert stop_ev["msg"] == {"silvasonic_recorder_stale": "bool"}
        assert by_task["Remove surviving legacy FFmpeg Recorder containers"]["status"] == "changed"
        assert (
            by_task["Apply /etc/tmpfiles.d/silvasonic.conf with systemd-tmpfiles"]["status"]
            == "changed"
        )
        assert by_task["Start the stack"]["censored"] is True
        assert (
            by_task["Fail if starting the stack failed (with gateway login masked)"]["status"]
            == "skipped"
        )
        start_report = by_task["Report stack start output (with gateway login masked)"]
        assert start_report["status"] == "ok"
        assert "Gateway login: <hidden>" in str(start_report["msg"])
        assert "InventedToken_0001" not in str(start_report["msg"])
        assert "InventedToken_0001" not in run.stdout
        assert (
            by_task[
                "Activate native Recorder units and prove plugged USB microphones are recording"
            ]["status"]
            == "changed"
        )
        assert (
            by_task["Fail if any plugged USB capture microphone is not recording"]["status"]
            == "skipped"
        )
        assert (
            by_task["Warn when a plugged USB capture microphone is not recording (bench mode)"][
                "status"
            ]
            == "skipped"
        )
        assert (
            by_task["Remove retired FFmpeg Recorder image tags from Podman"]["status"] == "changed"
        )
        show_ev = by_task["Show the native Recorders"]
        assert show_ev["status"] == "ok"
        assert any(_INVENTED_ID_1 in line for line in show_ev["msg"])
        assert by_task[_UDEV_ASSERT_TASK]["status"] == "ok"

    def test_second_run_converged_station_skips_install_and_stop(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R2: execute all in-scope pure tasks and conditionals for a converged second run."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()
        in_scope = _in_scope_effective_tasks()

        second_vars = _base_canned_vars()
        second_vars.update(
            {
                "silvasonic_native_check": {
                    "rc": 0,
                    "stdout": json.dumps({"converged": True, "env_mismatch": None}),
                },
                "silvasonic_head": {"stdout": _COMMIT_A},
                "silvasonic_stale": {"stdout_lines": []},
                "silvasonic_legacy_recorders_before_stop": {"stdout_lines": []},
                "silvasonic_legacy_recorder_ids": {"stdout_lines": []},
                "silvasonic_tmpfiles_apply": {"rc": 0, "stdout": "unchanged\n"},
                "silvasonic_start": {"rc": 0, "skipped": False, "stdout": "", "stderr": ""},
                "silvasonic_recorder_proof": {
                    "rc": 0,
                    "stdout": json.dumps(
                        {
                            "changed": False,
                            "ok": True,
                            "no_cards": False,
                            "cards": [
                                {
                                    "card": "card0",
                                    "card_number": 0,
                                    "device_id": _INVENTED_ID_1,
                                    "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                                    "triggered": True,
                                    "started_directly": False,
                                    "start_path": "already_active",
                                    "udev_wants": True,
                                    "udev_wants_error": None,
                                    "unit_state": "active",
                                    "status_state": "recording",
                                    "status_reason": None,
                                    "recording": True,
                                    "summary_line": (
                                        f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  "
                                        f"recording (version={_RELEASE_A}, rev=1, segments=120)  "
                                        "already active"
                                    ),
                                }
                            ],
                            "refused": [],
                            "failures": [],
                            "summary_lines": [
                                f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  "
                                f"recording (version={_RELEASE_A}, rev=1, segments=120)  "
                                "already active"
                            ],
                        }
                    ),
                },
                "silvasonic_legacy_recorder_images": {"stdout_lines": []},
            }
        )
        # Drop pre-canned registrations for tasks that MUST be skipped on a converged second run,
        # and let Ansible itself skip and register them so downstream conditionals face real
        # skipped-task dicts (missing `.stat` and `.rc`).
        real_skip_register_tasks = {
            "Check whether the station workspace already exists",
            "Stage deploy/native/install.py from the verified release tarball",
            "Initialise /etc/silvasonic/station.env with the installer",
            "Install the native Recorder release with the installer",
            "Stop the running stack before the code under it changes",
        }
        for reg_var in (
            "silvasonic_workspace_for_native",
            "silvasonic_stage_installer",
            "silvasonic_native_init_env",
            "silvasonic_native_install",
            "silvasonic_stack_stop",
        ):
            second_vars.pop(reg_var, None)

        steps = [
            _build_step(
                indexed,
                eff.task["name"],
                preserve_register=eff.task["name"] in real_skip_register_tasks,
            )
            for eff in in_scope
        ]
        steps.append(
            {
                "name": "verify_second_run_set_facts",
                "ansible.builtin.assert": {
                    "that": [
                        "silvasonic_native_state.converged is true",
                        "silvasonic_native_state.env_mismatch is none",
                        "silvasonic_workspace_for_native is skipped",
                        "silvasonic_native_init_env is skipped",
                        "silvasonic_native_install is skipped",
                        "silvasonic_stack_stop is skipped",
                        "silvasonic_recorder_proof_result.changed is false",
                        "silvasonic_recorder_proof_result.ok is true",
                        "silvasonic_recorder_proof_result.cards[0].triggered is true",
                    ],
                    "fail_msg": "Second-run converged state verification failed",
                },
            }
        )

        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "second_run",
            [_make_play("second_run_converged", second_vars, steps)],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode == 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        _assert_no_engine_warnings(run)

        by_task = run.events_by_task(play="second_run_converged")
        assert (
            by_task["Refuse when existing /etc/silvasonic/station.env disagrees with the play"][
                "status"
            ]
            == "ok"
        )
        for skipped_name in (
            "Check whether the station workspace already exists",
            "Ensure the station workspace exists for the native Recorder installer",
            "Create the root-only staging directory for the native release",
            "Copy the verified native release tarball to root-only staging",
            "Stage deploy/native/install.py from the verified release tarball",
            "Initialise /etc/silvasonic/station.env with the installer",
            "Report native Recorder init-env failure",
            "Install the native Recorder release with the installer",
            "Report native Recorder install failure",
            "Remove the staged native release tarball after installation",
            "Stop the running stack before the code under it changes",
            "Remove surviving legacy FFmpeg Recorder containers",
            "Report stack start output (with gateway login masked)",
            "Fail if any plugged USB capture microphone is not recording",
            "Warn when a plugged USB capture microphone is not recording (bench mode)",
            "Remove retired FFmpeg Recorder image tags from Podman",
        ):
            assert by_task[skipped_name]["status"] == "skipped", (
                f"Expected {skipped_name!r} to skip on converged second run, "
                f"got {by_task[skipped_name]['status']!r}"
            )

        assert (
            by_task["Apply /etc/tmpfiles.d/silvasonic.conf with systemd-tmpfiles"]["status"] == "ok"
        )
        assert (
            by_task[
                "Activate native Recorder units and prove plugged USB microphones are recording"
            ]["status"]
            == "ok"
        )
        assert by_task["Show the native Recorders"]["status"] == "ok"
        assert by_task[_UDEV_ASSERT_TASK]["status"] == "ok"

    def test_non_native_ref_transition_ref_and_bench_warning_paths(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R2: cover non-native ref skipping, transition ref (retires=false), and bench debug."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()
        in_scope = _in_scope_effective_tasks()

        # 1) Bench mode warning play (no set_fact): require_recording=false, proof ok=false.
        bench_play = _make_play(
            "bench_warning",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_require_recording": False,
                "silvasonic_recorder_proof_result": {
                    "ok": False,
                    "failures": [
                        f"card1 (silvasonic-recorder@{_INVENTED_ID_1}.service): "
                        "unit=active, status=standby, reason=no_config — "
                        f"This station is not recording on {_INVENTED_ID_1}."
                    ],
                },
            },
            [
                _build_real_task(
                    indexed, "Fail if any plugged USB capture microphone is not recording"
                ),
                _build_real_task(
                    indexed,
                    "Warn when a plugged USB capture microphone is not recording (bench mode)",
                ),
            ],
        )

        # 1b) No plugged USB microphones (cards: []) passes the final udev start-path assertion.
        no_cards_play = _make_play(
            "udev_assert_no_cards",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_recorder_proof_result": {"ok": True, "no_cards": True, "cards": []},
            },
            [_build_real_task(indexed, _UDEV_ASSERT_TASK)],
        )

        # 1c) D1: already-plugged card whose unit was stopped -> direct start with udev_wants=true
        # must NOT refuse because systemd only acts on Wants= when the device unit first activates.
        direct_with_want_play = _make_play(
            "udev_assert_direct_with_want",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_recorder_proof_result": {
                    "ok": True,
                    "cards": [
                        {
                            "card": "card0",
                            "device_id": _INVENTED_ID_1,
                            "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                            "triggered": True,
                            "started_directly": True,
                            "start_path": "direct",
                            "udev_wants": True,
                            "udev_wants_error": None,
                        }
                    ],
                },
            },
            [_build_real_task(indexed, _UDEV_ASSERT_TASK)],
        )

        # 2) Wi-Fi off + local image source preflight good case (no set_fact).
        wifi_off_play = _make_play(
            "preflight_wifi_off_local",
            {
                "ansible_facts": {
                    "architecture": "aarch64",
                    "distribution": "Debian",
                    "distribution_major_version": "13",
                    "distribution_version": "13.1",
                },
                "silvasonic_wifi": False,
                "silvasonic_image_source": "local",
                "silvasonic_env": {"SILVASONIC_RUNTIME_PATH": "/run/silvasonic"},
            },
            [
                _build_real_task(indexed, "Refuse anything but a 64-bit Debian 13"),
                _build_real_task(indexed, "Refuse Wi-Fi without the country the station runs in"),
                _build_real_task(indexed, "Refuse an unknown image source"),
                _build_real_task(indexed, "Refuse fleet settings in silvasonic_env play variable"),
            ],
        )

        # 3) Transition ref (has install.py, compose still keeps recorder -> retires=false).
        transition_vars: dict[str, Any] = {
            "silvasonic_has_native_installer": {"rc": 0},
            "silvasonic_compose": {
                "stdout": yaml.safe_dump(
                    {
                        "services": {
                            "controller": {
                                "build": {"dockerfile": "services/controller/Containerfile"}
                            },
                            "recorder": {
                                "build": {"dockerfile": "services/recorder/Containerfile"}
                            },
                        }
                    }
                )
            },
            "silvasonic_controller_uses_ffmpeg_recorder": {"rc": 1},
            "silvasonic_installed": {"stat": {"exists": True}},
            "silvasonic_head": {"stdout": _COMMIT_B},
            "silvasonic_commit": _COMMIT_A,
            "silvasonic_stale": {"stdout_lines": []},
            "silvasonic_fresh_database": False,
            "silvasonic_supports_keep_tier2": {"rc": 0},
            "silvasonic_stack_stop": {"rc": 0},
        }
        transition_play = _make_play(
            "transition_ref",
            transition_vars,
            [
                _build_real_task(indexed, "Record whether this ref installs the native Recorder"),
                _build_real_task(
                    indexed,
                    "Record whether this ref retires the FFmpeg Recorder container and image",
                ),
                _build_conditional_probe_task(
                    indexed,
                    "Find legacy FFmpeg Recorder containers before stopping the stack",
                    preserve_register=True,
                ),
                _build_conditional_probe_task(
                    indexed, "Stop the running stack before the code under it changes"
                ),
                _build_real_task(
                    indexed,
                    "Refuse to continue while an old Controller container is still running",
                ),
                _build_real_task(
                    indexed,
                    "Refuse to start the new stack while a legacy Recorder container survives",
                ),
                _build_real_task(
                    indexed,
                    "Refuse to start the stack if a legacy Recorder container reappeared",
                ),
                _build_conditional_probe_task(
                    indexed, "Remove retired FFmpeg Recorder image tags from Podman"
                ),
                {
                    "name": "verify_transition_facts",
                    "ansible.builtin.assert": {
                        "that": [
                            "silvasonic_has_native_recorder is true",
                            "silvasonic_retires_ffmpeg_recorder is false",
                            "silvasonic_legacy_recorders_before_stop is skipped",
                        ],
                        "fail_msg": "Transition ref fact verification failed",
                    },
                },
            ],
        )

        run_a = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "bench_and_transition",
            [bench_play, no_cards_play, direct_with_want_play, wifi_off_play, transition_play],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run_a.returncode == 0, f"STDOUT:\n{run_a.stdout}\nSTDERR:\n{run_a.stderr}"
        _assert_no_engine_warnings(run_a)

        assert run_a.event(_UDEV_ASSERT_TASK, play="udev_assert_no_cards")["status"] == "ok"
        assert run_a.event(_UDEV_ASSERT_TASK, play="udev_assert_direct_with_want")["status"] == "ok"

        assert (
            run_a.event(
                "Fail if any plugged USB capture microphone is not recording",
                play="bench_warning",
            )["status"]
            == "skipped"
        )
        warn_ev = run_a.event(
            "Warn when a plugged USB capture microphone is not recording (bench mode)",
            play="bench_warning",
        )
        assert warn_ev["status"] == "ok"
        assert any("WARNING:" in str(line) for line in warn_ev["msg"])
        assert (
            run_a.event(
                "Refuse Wi-Fi without the country the station runs in",
                play="preflight_wifi_off_local",
            )["status"]
            == "skipped"
        )
        assert (
            run_a.event(
                "Stop the running stack before the code under it changes",
                play="transition_ref",
            )["status"]
            == "changed"
        )
        assert (
            run_a.event(
                "Remove retired FFmpeg Recorder image tags from Podman",
                play="transition_ref",
            )["status"]
            == "skipped"
        )

        # 4) Separate invocation for a non-native ref (v0.9.3 style: no install.py, no native vars
        # defined at all) so set_fact values from transition_ref cannot bleed into localhost.
        non_native_vars: dict[str, Any] = {
            **copy.deepcopy(load_station_play()["vars"]),
            "ansible_facts": {
                "architecture": "aarch64",
                "distribution": "Debian",
                "distribution_major_version": "13",
                "distribution_version": "13.1",
                "user_dir": "/home/station",
                "user_id": "station",
                "user_uid": 1000,
                "user_gid": 1000,
            },
            "silvasonic_wifi": True,
            "silvasonic_wifi_country": "DE",
            "silvasonic_resolved": {"stdout": _COMMIT_B},
            "silvasonic_has_native_installer": {"rc": 1},
            "silvasonic_compose": {
                "stdout": yaml.safe_dump(
                    {
                        "services": {
                            "controller": {
                                "build": {"dockerfile": "services/controller/Containerfile"}
                            },
                            "recorder": {
                                "build": {"dockerfile": "services/recorder/Containerfile"}
                            },
                        }
                    }
                )
            },
            "silvasonic_controller_uses_ffmpeg_recorder": {"rc": 0},
            "silvasonic_installed": {"stat": {"exists": False}},
            "silvasonic_legacy_recorders_before_stop": {"skipped": True, "changed": False},
            "silvasonic_legacy_network_helper_dir": {"stat": {"exists": False}},
            "silvasonic_legacy_network_helper_sock": {"stat": {"exists": False}},
            "silvasonic_tmpfiles_before_start": {"stat": {"exists": False}},
            "silvasonic_start": {"rc": 0, "skipped": False, "stdout": "", "stderr": ""},
        }
        non_native_steps = [_build_step(indexed, eff.task["name"]) for eff in in_scope]
        run_b = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "non_native_ref",
            [_make_play("non_native_ref", non_native_vars, non_native_steps)],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run_b.returncode == 0, f"STDOUT:\n{run_b.stdout}\nSTDERR:\n{run_b.stderr}"
        _assert_no_engine_warnings(run_b)

        nn = run_b.events_by_task(play="non_native_ref")
        for skipped_name in (
            "Refuse a native ref without silvasonic_release_tarball",
            "Record verified native release metadata",
            "Install the runtime packages the native Recorder and installer need",
            "Refuse when existing /etc/silvasonic/station.env disagrees with the play",
            "Activate native Recorder units and prove plugged USB microphones are recording",
            "Show the native Recorders",
            _UDEV_ASSERT_TASK,
        ):
            assert nn[skipped_name]["status"] == "skipped"

    def test_all_preflight_and_native_refusals_fail_with_intended_messages(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R2: every in-scope assert and fail task fails with its intended message on refusal."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()

        refusal_cases: list[tuple[str, str, dict[str, Any], list[str]]] = [
            (
                "wrong_arch",
                "Refuse anything but a 64-bit Debian 13",
                {
                    "ansible_facts": {
                        "architecture": "x86_64",
                        "distribution": "Debian",
                        "distribution_major_version": "13",
                        "distribution_version": "13.1",
                    }
                },
                ["Expected Raspberry Pi OS Lite 64-bit on Debian 13", "on x86_64"],
            ),
            (
                "wrong_debian_version",
                "Refuse anything but a 64-bit Debian 13",
                {
                    "ansible_facts": {
                        "architecture": "aarch64",
                        "distribution": "Debian",
                        "distribution_major_version": "12",
                        "distribution_version": "12.8",
                    }
                },
                ["Expected Raspberry Pi OS Lite 64-bit on Debian 13", "Debian 12.8"],
            ),
            (
                "wifi_country_missing",
                "Refuse Wi-Fi without the country the station runs in",
                {"silvasonic_wifi": True},
                ["silvasonic_wifi_country", "ISO 3166-1"],
            ),
            (
                "wifi_country_lowercase",
                "Refuse Wi-Fi without the country the station runs in",
                {"silvasonic_wifi": True, "silvasonic_wifi_country": "de"},
                ["silvasonic_wifi_country", "two capital letters"],
            ),
            (
                "unknown_image_source",
                "Refuse an unknown image source",
                {"silvasonic_image_source": "invalid"},
                ["must be 'local' or 'ghcr'", '"invalid"'],
            ),
            (
                "fleet_url_in_play_var",
                "Refuse fleet settings in silvasonic_env play variable",
                {"silvasonic_env": {"SILVASONIC_FLEET_URL": "https://fleet.example.invalid"}},
                ["SILVASONIC_FLEET_URL", "~/silvasonic/.env"],
            ),
            (
                "fleet_token_in_play_var",
                "Refuse fleet settings in silvasonic_env play variable",
                {"silvasonic_env": {"SILVASONIC_FLEET_TOKEN": "invented_token"}},
                ["SILVASONIC_FLEET_TOKEN", "~/silvasonic/.env"],
            ),
            (
                "tarball_undefined",
                "Refuse a native ref without silvasonic_release_tarball",
                {"silvasonic_has_native_recorder": True, "silvasonic_commit": _COMMIT_A},
                [f"Commit {_COMMIT_A[:12]}", "silvasonic_release_tarball", "fetch_release.py"],
            ),
            (
                "tarball_non_string",
                "Refuse a native ref without silvasonic_release_tarball",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_commit": _COMMIT_A,
                    "silvasonic_release_tarball": 123,
                },
                ["silvasonic_release_tarball", "fetch_release.py"],
            ),
            (
                "tarball_none",
                "Refuse a native ref without silvasonic_release_tarball",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_commit": _COMMIT_A,
                    "silvasonic_release_tarball": None,
                },
                ["silvasonic_release_tarball"],
            ),
            (
                "tarball_blank",
                "Refuse a native ref without silvasonic_release_tarball",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_commit": _COMMIT_A,
                    "silvasonic_release_tarball": "   ",
                },
                ["silvasonic_release_tarball"],
            ),
            (
                "convergence_check_json_err",
                "Report native Recorder convergence check failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_check": {
                        "rc": 1,
                        "stdout": json.dumps({"ok": False, "error": "PermissionError: /etc"}),
                    },
                },
                ["exit code 1", "PermissionError: /etc"],
            ),
            (
                "convergence_check_plain_err",
                "Report native Recorder convergence check failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_check": {"rc": 2, "stdout": ""},
                },
                ["exit code 2", "no structured error reported"],
            ),
            (
                "station_env_mismatch",
                "Refuse when existing /etc/silvasonic/station.env disagrees with the play",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {
                        "converged": False,
                        "env_mismatch": _INVENTED_ENV_MISMATCH,
                    },
                },
                [_INVENTED_ENV_MISMATCH],
            ),
            (
                "init_env_json_err",
                "Report native Recorder init-env failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_init_env": {
                        "rc": 3,
                        "skipped": False,
                        "stdout": json.dumps({"ok": False, "error": "data root missing"}),
                    },
                },
                ["install.py init-env failed (exit code 3)", "data root missing"],
            ),
            (
                "init_env_plain_err",
                "Report native Recorder init-env failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_init_env": {"rc": 3, "skipped": False, "stdout": "not json"},
                },
                ["install.py init-env failed (exit code 3)", "no structured error reported"],
            ),
            (
                "install_json_err",
                "Report native Recorder install failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_install": {
                        "rc": 4,
                        "skipped": False,
                        "stdout": json.dumps({"ok": False, "error": "checksum mismatch"}),
                    },
                },
                ["install.py install failed (exit code 4)", "checksum mismatch"],
            ),
            (
                "install_plain_err",
                "Report native Recorder install failure",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_install": {"rc": 5, "skipped": False, "stdout": ""},
                },
                ["install.py install failed (exit code 5)", "no structured error reported"],
            ),
            (
                "old_controller_running",
                "Refuse to continue while an old Controller container is still running",
                {
                    "silvasonic_retires_ffmpeg_recorder": True,
                    "silvasonic_old_controller_after_stop": {
                        "stdout_lines": ["silvasonic-controller (aaaa1111aaaa)"]
                    },
                },
                ["Old Controller container(s) remained running", "silvasonic-controller"],
            ),
            (
                "legacy_recorder_survived",
                "Refuse to start the new stack while a legacy Recorder container survives",
                {
                    "silvasonic_retires_ffmpeg_recorder": True,
                    "silvasonic_legacy_recorders_after_rm": {
                        "stdout_lines": [f"silvasonic-recorder-{_INVENTED_ID_1} (111111111111)"]
                    },
                },
                ["Legacy FFmpeg Recorder container(s) survived removal", _INVENTED_ID_1],
            ),
            (
                "legacy_recorder_reappeared",
                "Refuse to start the stack if a legacy Recorder container reappeared",
                {
                    "silvasonic_retires_ffmpeg_recorder": True,
                    "silvasonic_legacy_recorders_pre_start": {
                        "stdout_lines": [f"silvasonic-recorder-{_INVENTED_ID_1} (222222222222)"]
                    },
                },
                ["immediately before starting the new stack", _INVENTED_ID_1],
            ),
            (
                "stack_start_failed_masked",
                "Fail if starting the stack failed (with gateway login masked)",
                {
                    "silvasonic_start": {
                        "rc": 1,
                        "skipped": False,
                        "stdout": "Gateway login: benchadmin / InventedSecret_9999\nboom",
                        "stderr": "container failed",
                    }
                },
                [
                    "Starting the stack failed (exit code 1)",
                    "Gateway login: <hidden>",
                    "boom",
                ],
            ),
            (
                "recording_proof_failed",
                "Fail if any plugged USB capture microphone is not recording",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_require_recording": True,
                    "silvasonic_recorder_proof_result": {
                        "ok": False,
                        "failures": [
                            f"card1 (silvasonic-recorder@{_INVENTED_ID_1}.service): "
                            "unit=active, status=standby, reason=no_config — "
                            f"This station is not recording on {_INVENTED_ID_1}."
                        ],
                    },
                },
                [
                    f"This station is not recording on {_INVENTED_ID_1}.",
                    "standby (no_config)",
                    "-e silvasonic_require_recording=false",
                ],
            ),
            (
                "udev_wants_false_already_active",
                _UDEV_ASSERT_TASK,
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_recorder_proof_result": {
                        "ok": True,
                        "cards": [
                            {
                                "card": "card0",
                                "device_id": _INVENTED_ID_1,
                                "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                                "triggered": True,
                                "start_path": "already_active",
                                "udev_wants": False,
                                "udev_wants_error": (
                                    f"SYSTEMD_WANTS missing silvasonic-recorder@{_INVENTED_ID_1}"
                                    ".service; systemd tag missing"
                                ),
                            }
                        ],
                    },
                },
                [
                    f"udev does not start silvasonic-recorder@{_INVENTED_ID_1}.service; "
                    f"the station records now but would not after a boot. "
                    f"Rule: {_UDEV_REFUSAL_RULE}",
                    "systemd tag missing",
                ],
            ),
            (
                "udev_direct_and_wants_false",
                _UDEV_ASSERT_TASK,
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_recorder_proof_result": {
                        "ok": True,
                        "cards": [
                            {
                                "card": "card0",
                                "device_id": _INVENTED_ID_1,
                                "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                                "triggered": True,
                                "start_path": "direct",
                                "udev_wants": False,
                                "udev_wants_error": "udevadm info exit 4: Unknown device",
                            }
                        ],
                    },
                },
                [
                    f"udev does not start silvasonic-recorder@{_INVENTED_ID_1}.service; "
                    f"the station records now but would not after a boot. "
                    f"Rule: {_UDEV_REFUSAL_RULE}",
                    "udevadm info exit 4: Unknown device",
                ],
            ),
            (
                "udev_mixed_cards_only_fails_broken",
                _UDEV_ASSERT_TASK,
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_recorder_proof_result": {
                        "ok": True,
                        "cards": [
                            {
                                "card": "card0",
                                "device_id": _INVENTED_ID_1,
                                "unit": f"silvasonic-recorder@{_INVENTED_ID_1}.service",
                                "triggered": True,
                                "start_path": "direct",
                                "udev_wants": True,
                                "udev_wants_error": None,
                            },
                            {
                                "card": "card1",
                                "device_id": _INVENTED_ID_2,
                                "unit": f"silvasonic-recorder@{_INVENTED_ID_2}.service",
                                "triggered": True,
                                "start_path": "already_active",
                                "udev_wants": False,
                                "udev_wants_error": None,
                            },
                        ],
                    },
                },
                [
                    f"udev does not start silvasonic-recorder@{_INVENTED_ID_2}.service; "
                    f"the station records now but would not after a boot. "
                    f"Rule: {_UDEV_REFUSAL_RULE}"
                ],
            ),
        ]

        # Confirm every single assert/fail task in scope has at least one refusal case above.
        in_scope_assert_fail = {
            eff.task["name"]
            for eff in _in_scope_effective_tasks()
            if "ansible.builtin.assert" in eff.task or "ansible.builtin.fail" in eff.task
        }
        tested_refusal_tasks = {task_name for _, task_name, _, _ in refusal_cases}
        assert tested_refusal_tasks == in_scope_assert_fail

        blocks: list[dict[str, Any]] = []
        for case_id, orig_name, case_vars, _expected in refusal_cases:
            task = _build_real_task(indexed, orig_name, task_name=f"refusal:{case_id}")
            blocks.append(
                {
                    "name": f"block:{case_id}",
                    "vars": case_vars,
                    "block": [
                        task,
                        {
                            "name": f"sentinel:{case_id}",
                            "ansible.builtin.fail": {"msg": f"UNEXPECTED_PASS:{case_id}"},
                        },
                    ],
                    "rescue": [
                        {
                            "name": f"rescued:{case_id}",
                            "ansible.builtin.debug": {"msg": "rescued"},
                        }
                    ],
                }
            )

        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "refusals",
            [_make_play("all_refusals", {}, blocks)],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode == 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        _assert_no_engine_warnings(run)
        assert "InventedSecret_9999" not in run.stdout

        by_task = run.events_by_task(play="all_refusals")
        for case_id, _orig_name, _case_vars, expected_substrings in refusal_cases:
            assert f"sentinel:{case_id}" not in by_task, (
                f"Refusal case {case_id!r} unexpectedly passed or skipped"
            )
            ev = by_task[f"refusal:{case_id}"]
            assert ev["status"] == "failed", f"Case {case_id!r} did not fail: {ev}"
            msg = str(ev["msg"])
            for expected in expected_substrings:
                assert expected in msg, f"Case {case_id!r} missing {expected!r} in msg={msg!r}"
            assert "InventedSecret_9999" not in msg
            if case_id == "udev_direct_and_wants_false":
                assert msg.count(f"silvasonic-recorder@{_INVENTED_ID_1}.service") == 1
            if case_id == "udev_mixed_cards_only_fails_broken":
                assert _INVENTED_ID_1 not in msg

    def test_conditional_edge_cases_changed_when_and_failed_when(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """R2: exercise short-circuit, changed_when, and failed_when edge cases in Ansible."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()

        non_failing_cases: list[tuple[str, str, dict[str, Any], str]] = [
            (
                "stage_unchanged",
                "Stage deploy/native/install.py from the verified release tarball",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_stage_installer": {"rc": 0, "stdout": "unchanged\n"},
                },
                "ok",
            ),
            (
                "stage_rc1_short_circuit",
                "Stage deploy/native/install.py from the verified release tarball",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_stage_installer": {"rc": 1, "stdout": ""},
                },
                "ok",
            ),
            (
                "init_env_rc3_nonjson_short_circuit",
                "Initialise /etc/silvasonic/station.env with the installer",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_native_init_env": {"rc": 3, "stdout": "not json"},
                },
                "ok",
            ),
            (
                "init_env_rc0_missing_changed_key",
                "Initialise /etc/silvasonic/station.env with the installer",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_native_init_env": {"rc": 0, "stdout": '{"ok": true}'},
                },
                "ok",
            ),
            (
                "install_rc4_nonjson_short_circuit",
                "Install the native Recorder release with the installer",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_native_install": {"rc": 4, "stdout": "not json"},
                },
                "ok",
            ),
            (
                "install_rc0_changed_false",
                "Install the native Recorder release with the installer",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_native_state": {"converged": False},
                    "silvasonic_native_install": {
                        "rc": 0,
                        "stdout": '{"ok": true, "changed": false}',
                    },
                },
                "ok",
            ),
            (
                "proof_rc1_nonjson_short_circuit",
                "Activate native Recorder units and prove plugged USB microphones are recording",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_recorder_proof": {"rc": 1, "stdout": "boom"},
                },
                "ok",
            ),
            (
                "stop_rc1_without_legacy_does_not_fail",
                "Stop the running stack before the code under it changes",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_installed": {"stat": {"exists": True}},
                    "silvasonic_head": {"stdout": _COMMIT_B},
                    "silvasonic_commit": _COMMIT_A,
                    "silvasonic_stale": {"stdout_lines": []},
                    "silvasonic_fresh_database": False,
                    "silvasonic_legacy_recorders_before_stop": {"stdout_lines": []},
                    "silvasonic_stack_stop": {"rc": 1},
                },
                "changed",
            ),
            (
                "legacy_nh_root_dir_triggers_cleanup",
                "Remove root-owned leftover network-helper paths under /run/silvasonic",
                {
                    "silvasonic_network_helper": False,
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_legacy_network_helper_dir": {
                        "stat": {"exists": True, "isdir": True, "islnk": False, "uid": 0}
                    },
                    "silvasonic_legacy_network_helper_sock": {"stat": {"exists": False}},
                    "silvasonic_legacy_network_helper_cleanup": {"rc": 0, "stdout": "changed\n"},
                },
                "changed",
            ),
            (
                "legacy_nh_helper_enabled_with_native_and_root_sock_triggers_cleanup",
                "Remove root-owned leftover network-helper paths under /run/silvasonic",
                {
                    "silvasonic_network_helper": True,
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_legacy_network_helper_dir": {"stat": {"exists": False}},
                    "silvasonic_legacy_network_helper_sock": {
                        "stat": {"exists": True, "issock": True, "islnk": False, "uid": 0}
                    },
                    "silvasonic_legacy_network_helper_cleanup": {"rc": 0, "stdout": "changed\n"},
                },
                "changed",
            ),
            (
                "legacy_nh_helper_enabled_non_native_skips_cleanup",
                "Remove root-owned leftover network-helper paths under /run/silvasonic",
                {
                    "silvasonic_network_helper": True,
                    "silvasonic_has_native_recorder": False,
                    "silvasonic_legacy_network_helper_dir": {
                        "stat": {"exists": True, "isdir": True, "islnk": False, "uid": 0}
                    },
                    "silvasonic_legacy_network_helper_sock": {"stat": {"exists": False}},
                    "silvasonic_legacy_network_helper_cleanup": {"rc": 0, "stdout": "changed\n"},
                },
                "skipped",
            ),
            (
                "legacy_nh_non_root_socket_skips_cleanup",
                "Remove root-owned leftover network-helper paths under /run/silvasonic",
                {
                    "silvasonic_network_helper": False,
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_legacy_network_helper_dir": {"stat": {"exists": False}},
                    "silvasonic_legacy_network_helper_sock": {
                        "stat": {"exists": True, "issock": True, "islnk": False, "uid": 1000}
                    },
                    "silvasonic_legacy_network_helper_cleanup": {"rc": 0, "stdout": "unchanged\n"},
                },
                "skipped",
            ),
        ]

        failing_cond_cases: list[tuple[str, str, dict[str, Any]]] = [
            (
                "ctrl_grep_rc2_triggers_failed_when",
                "Check whether the ref's Controller references an FFmpeg Recorder container image",
                {"silvasonic_controller_uses_ffmpeg_recorder": {"rc": 2}},
            ),
            (
                "stop_rc1_with_legacy_triggers_failed_when",
                "Stop the running stack before the code under it changes",
                {
                    "silvasonic_has_native_recorder": True,
                    "silvasonic_installed": {"stat": {"exists": True}},
                    "silvasonic_head": {"stdout": _COMMIT_B},
                    "silvasonic_commit": _COMMIT_A,
                    "silvasonic_stale": {"stdout_lines": []},
                    "silvasonic_fresh_database": False,
                    "silvasonic_legacy_recorders_before_stop": {
                        "stdout_lines": [f"cid1\tsilvasonic-recorder-{_INVENTED_ID_1}"]
                    },
                    "silvasonic_stack_stop": {"rc": 1},
                },
            ),
        ]

        plays: list[dict[str, Any]] = [
            _make_play(
                case_id,
                case_vars,
                [_build_conditional_probe_task(indexed, orig_name, task_name=case_id)],
            )
            for case_id, orig_name, case_vars, _expected in non_failing_cases
        ]

        fail_blocks: list[dict[str, Any]] = []
        for case_id, orig_name, case_vars in failing_cond_cases:
            fail_blocks.append(
                {
                    "name": f"block:{case_id}",
                    "vars": case_vars,
                    "block": [
                        _build_conditional_probe_task(indexed, orig_name, task_name=case_id),
                        {
                            "name": f"sentinel:{case_id}",
                            "ansible.builtin.fail": {"msg": f"UNEXPECTED_PASS:{case_id}"},
                        },
                    ],
                    "rescue": [
                        {
                            "name": f"rescued:{case_id}",
                            "ansible.builtin.debug": {"msg": "rescued"},
                        }
                    ],
                }
            )
        plays.append(_make_play("failed_when_triggers", {}, fail_blocks))

        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "cond_edges",
            plays,
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode == 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        _assert_no_engine_warnings(run)

        for case_id, _orig_name, _case_vars, expected_status in non_failing_cases:
            assert run.event(case_id, play=case_id)["status"] == expected_status

        for case_id, _orig_name, _case_vars in failing_cond_cases:
            ev = run.event(case_id, play="failed_when_triggers")
            assert ev["status"] == "failed"
            assert ev["failed_when_result"] is True
            assert all(e["task"] != f"sentinel:{case_id}" for e in run.events)

    def test_conditional_probe_evaluates_copied_task_level_vars(
        self, tmp_path: Path, ansible_engine: AnsibleEnginePreflight
    ) -> None:
        """F6: conditional probes must force Ansible to render copied task-level vars."""
        ansible_playbook = _require_ansible_engine(ansible_engine)
        indexed = _index_effective_tasks()
        stop_name = "Stop the running stack before the code under it changes"
        broken_eff = copy.deepcopy(indexed[stop_name])
        broken_eff.task["vars"]["silvasonic_recorder_stale"] = (
            "{{ silvasonic_stale.no_such_attribute.deeper }}"
        )
        mutated_index = {**indexed, stop_name: broken_eff}

        play = _make_play(
            "broken_task_vars",
            {
                "silvasonic_has_native_recorder": True,
                "silvasonic_installed": {"stat": {"exists": True}},
                "silvasonic_head": {"stdout": _COMMIT_B},
                "silvasonic_commit": _COMMIT_A,
                "silvasonic_stale": {"stdout_lines": ["silvasonic-controller"]},
                "silvasonic_fresh_database": False,
                "silvasonic_legacy_recorders_before_stop": {"stdout_lines": []},
                "silvasonic_stack_stop": {"rc": 0},
            },
            [_build_conditional_probe_task(mutated_index, stop_name)],
        )
        run = _run_harness_playbook(
            ansible_playbook,
            tmp_path,
            "broken_task_vars",
            [play],
            tmpdir=ansible_engine.tmpdir,
        )
        assert run.returncode != 0, (
            "Conditional probe did not evaluate copied task-level vars (lazy vars skipped)"
        )
        assert run.event(stop_name, play="broken_task_vars")["status"] == "failed"

    def test_conditional_edge_cases_catch_network_helper_second_operand_and_socket_branch_typos(
        self,
        tmp_path: Path,
        ansible_engine: AnsibleEnginePreflight,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """F4: edge-case probes must evaluate both the block's 2nd operand and the socket branch."""
        _require_ansible_engine(ansible_engine)
        base_indexed = _index_effective_tasks()
        cleanup_name = "Remove root-owned leftover network-helper paths under /run/silvasonic"

        def _mutated_index(
            old_clause: str, new_clause: str, *, clause_idx: int
        ) -> dict[str, EffectiveTask]:
            eff = copy.deepcopy(base_indexed[cleanup_name])
            clauses = list(eff.when_clauses)
            assert old_clause in clauses[clause_idx], (
                f"Expected {old_clause!r} in clause {clause_idx}: {clauses[clause_idx]!r}"
            )
            clauses[clause_idx] = clauses[clause_idx].replace(old_clause, new_clause, 1)
            mutated_eff = replace(eff, when_clauses=tuple(clauses))
            return {**base_indexed, cleanup_name: mutated_eff}

        # H5a: typo in the block when's second operand (dropping default -> undefined variable).
        h5_undefined = _mutated_index(
            "silvasonic_has_native_recorder | default(true) | bool",
            "silvasonic_has_native_recorder_typo | bool",
            clause_idx=0,
        )
        monkeypatch.setattr(sys.modules[__name__], "_index_effective_tasks", lambda: h5_undefined)
        with pytest.raises(AssertionError):
            self.test_conditional_edge_cases_changed_when_and_failed_when(
                tmp_path / "h5_undefined", ansible_engine
            )

        # H5b: typo in the block when's second operand keeping default(true) -> wrong skip result.
        h5_defaulted = _mutated_index(
            "silvasonic_has_native_recorder | default(true) | bool",
            "silvasonic_has_native_recorder_typo | default(true) | bool",
            clause_idx=0,
        )
        monkeypatch.setattr(sys.modules[__name__], "_index_effective_tasks", lambda: h5_defaulted)
        with pytest.raises(AssertionError):
            self.test_conditional_edge_cases_changed_when_and_failed_when(
                tmp_path / "h5_defaulted", ansible_engine
            )

        # H6: typo in the cleanup task when's socket branch (.issock -> .issocket).
        h6_socket = _mutated_index(
            "silvasonic_legacy_network_helper_sock.stat.issock",
            "silvasonic_legacy_network_helper_sock.stat.issocket",
            clause_idx=1,
        )
        monkeypatch.setattr(sys.modules[__name__], "_index_effective_tasks", lambda: h6_socket)
        with pytest.raises(AssertionError):
            self.test_conditional_edge_cases_changed_when_and_failed_when(
                tmp_path / "h6_socket", ansible_engine
            )
