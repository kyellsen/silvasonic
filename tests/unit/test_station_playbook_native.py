"""Unit tests for the native Recorder rollout path in ``deploy/prototype/station.yml`` (R1-R7).

Pins:
- R1: control-machine preflight validation before any station change, Debian 13
  runtime packages, root-only staging, and ``deploy/native/install.py`` calls.
- R2: rollout order (native install while the old stack still records; legacy
  FFmpeg Recorder container removal and zero-survivor assertion before start).
- R3: single runtime directory (``/run/silvasonic``) and workspace path shared
  across ``station.yml``, ``station.env``, ``tmpfiles/silvasonic.conf``, and
  ``compose.py``.
- R4: post-start removal of all retired FFmpeg Recorder image tags without
  removing any host apt packages.
- R5: second-play convergence skips staging/install/udev triggers when already
  converged, while an upgrade goes through ``install.py``.
- R6: ``no_log: true`` / ``diff: false`` on every task reading or writing
  ``.env`` or ``station.env`` (including the fixed pre-existing ``.env`` tasks).
- R7: end-of-play summary reading native Recorder units and ``status.json``.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import build_release
import compose
import jinja2
import jinja2.nodes
import measure_station
import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_PLAYBOOK = _ROOT / "deploy" / "prototype" / "station.yml"
_INSTALL_SCRIPT = _ROOT / "deploy" / "native" / "install.py"
_TMPFILES = _ROOT / "deploy" / "native" / "tmpfiles" / "silvasonic.conf"
_NATIVE_README = _ROOT / "deploy" / "native" / "README.md"


def _load_native_install() -> Any:
    spec = importlib.util.spec_from_file_location("silvasonic_native_install", _INSTALL_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


native_install = _load_native_install()
_COMMIT_A = "a" * 40
_COMMIT_B = "b" * 40
_VERSION = "0.9.4"
_RELEASE_A = f"{_VERSION}+{_COMMIT_A[:8]}"
_RELEASE_B = f"{_VERSION}+{_COMMIT_B[:8]}"
_INVENTED_ID_1 = "0869-0389-00000000CAFE"
_INVENTED_ID_2 = "0869-0389-00000000BEEF"
_INVENTED_ID_3 = "0869-0389-00000000DEAD"


def _load_play() -> dict[str, Any]:
    plays = yaml.safe_load(_PLAYBOOK.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and len(plays) == 1
    play = plays[0]
    assert isinstance(play, dict)
    return play


def _iter_leaf_tasks(entries: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for entry in entries:
        if "block" in entry:
            for section in ("block", "rescue", "always"):
                nested = entry.get(section)
                if isinstance(nested, list):
                    yield from _iter_leaf_tasks(nested)
        else:
            yield entry


def _find_top_task(tasks: list[dict[str, Any]], name: str) -> tuple[int, dict[str, Any]]:
    for idx, task in enumerate(tasks):
        if task.get("name") == name:
            return idx, task
    raise AssertionError(f"Top-level task {name!r} not found in {_PLAYBOOK}")


def _find_leaf_task(tasks: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for task in _iter_leaf_tasks(tasks):
        if task.get("name") == name:
            return task
    raise AssertionError(f"Leaf task {name!r} not found in {_PLAYBOOK}")


def _jinja_env() -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)

    def _ansible_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "yes", "on", "1"}:
                return True
            if lowered in {"false", "no", "off", "0", ""}:
                return False
        return bool(value)

    env.filters["bool"] = _ansible_bool
    env.filters["from_json"] = json.loads
    env.filters["from_yaml"] = yaml.safe_load
    env.filters["regex_replace"] = lambda val, pat, repl: re.sub(pat, repl, str(val))
    env.tests["match"] = lambda val, pat: bool(re.match(pat, str(val)))

    # Match ansible-core >=2.19 strict undefined semantics: any Jinja test other
    # than `defined`/`undefined` raises UndefinedError on a missing attribute.
    for test_name, test_fn in list(env.tests.items()):
        if test_name in {"defined", "undefined"}:
            continue

        def _strict_test(value: Any, *args: Any, _fn: Any = test_fn, **kwargs: Any) -> bool:
            if isinstance(value, jinja2.Undefined):
                value._fail_with_undefined_error()
            return bool(_fn(value, *args, **kwargs))

        env.tests[test_name] = _strict_test

    return env


def _eval_expr(expr: str, **ctx: Any) -> Any:
    env = _jinja_env()
    template = expr if "{{" in expr else f"{{{{ {expr} }}}}"
    rendered = env.from_string(template).render(**ctx)
    return yaml.safe_load(rendered)


def _render_str(template: str, **ctx: Any) -> str:
    return _jinja_env().from_string(template).render(**ctx)


def _head_commit() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip().lower()


def _make_fake_release_tarball(
    tmp_path: Path,
    *,
    commit: str,
    arch: str = "arm64",
) -> build_release.PackageResult:
    """Package a valid native release tarball using ``scripts/build_release.py``."""
    version = build_release.read_workspace_version(_ROOT)
    binary = tmp_path / f"fake-recorder-{commit[:8]}-{arch}"
    binary.write_text(f"#!/bin/sh\necho 'silvasonic-recorder {version}+{commit[:8]}'\n", "utf-8")
    binary.chmod(0o755)
    out_dir = tmp_path / f"out-{commit[:8]}-{arch}"
    out_dir.mkdir(parents=True, exist_ok=True)
    return build_release.package_release(
        repo_root=_ROOT,
        binary_path=binary,
        arch=arch,
        output_dir=out_dir,
        commit=commit,
        built_at="2026-12-12T00:00:00Z",
    )


def _write_fake_tool(bin_dir: Path, name: str, script_body: str) -> Path:
    path = bin_dir / name
    path.write_text(script_body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _render_podman_format_in_script(script: str) -> str:
    """Render Ansible Jinja escapes like ``{{ '{{' }}`` in inline scripts."""
    return _render_str(script)


@pytest.mark.unit
class TestR1NativeReleasePreflightAndInstall:
    """R1: control-machine preflight, Debian 13 runtime deps, and installer invocation."""

    def test_only_ansible_builtin_modules_and_no_extra_reboot_or_network_tasks(self) -> None:
        play = _load_play()
        reserved = {
            "name",
            "when",
            "become",
            "register",
            "changed_when",
            "failed_when",
            "check_mode",
            "delegate_to",
            "environment",
            "loop",
            "loop_control",
            "notify",
            "tags",
            "vars",
            "no_log",
            "diff",
        }
        for task in _iter_leaf_tasks(play["tasks"]):
            action_keys = [k for k in task if k not in reserved]
            assert len(action_keys) == 1, f"Unexpected keys on {task.get('name')!r}: {action_keys}"
            assert action_keys[0].startswith("ansible.builtin."), (
                f"Non-builtin module {action_keys[0]!r} in task {task.get('name')!r}"
            )
            assert action_keys[0] != "ansible.builtin.reboot", (
                f"Task {task.get('name')!r} must not reboot directly"
            )

    def test_preflight_runs_before_any_host_change_and_gates_non_native_refs(self) -> None:
        play = _load_play()
        tasks = play["tasks"]

        resolve_idx, _ = _find_top_task(tasks, "Resolve the requested ref to a commit")
        detect_idx, _ = _find_top_task(
            tasks, "Check whether the ref carries the native Recorder installer"
        )
        record_idx, record_task = _find_top_task(
            tasks, "Record whether this ref installs the native Recorder"
        )
        preflight_idx, preflight_block = _find_top_task(
            tasks, "Verify the native release tarball on the control machine"
        )
        refuse_task = _find_leaf_task(
            [preflight_block], "Refuse a native ref without silvasonic_release_tarball"
        )
        verify_task = _find_leaf_task(
            [preflight_block],
            "Verify the native release tarball on the control machine before changing the station",
        )
        _find_leaf_task([preflight_block], "Record verified native release metadata")
        first_host_change_idx, _ = _find_top_task(
            tasks, "Install the packages the quick start asks for"
        )

        assert resolve_idx < detect_idx < record_idx < preflight_idx < first_host_change_idx
        assert verify_task.get("delegate_to") == "localhost"
        assert verify_task.get("changed_when") is False

        # Non-native ref (rc != 0) records False and skips every native-only block/task.
        fact_expr = str(record_task["ansible.builtin.set_fact"]["silvasonic_has_native_recorder"])
        assert _render_str(fact_expr, silvasonic_has_native_installer={"rc": 1}) == "False"
        assert _render_str(fact_expr, silvasonic_has_native_installer={"rc": 0}) == "True"

        for gated_name in (
            "Verify the native release tarball on the control machine",
            "Install the runtime packages the native Recorder and installer need",
            "Install or converge the native Recorder release while the old stack records",
            "Activate and prove native Recorder units for plugged USB microphones",
            "Show the native Recorders",
            "Refuse when udev does not start every plugged native Recorder",
        ):
            _, task = _find_top_task(tasks, gated_name)
            when = task.get("when", [])
            clauses = [when] if isinstance(when, str) else list(when)
            assert any("silvasonic_has_native_recorder" in str(c) for c in clauses), (
                f"Task {gated_name!r} must be gated on silvasonic_has_native_recorder"
            )
            assert (
                all(
                    bool(
                        _eval_expr(
                            str(c),
                            silvasonic_has_native_recorder=False,
                            ansible_check_mode=False,
                        )
                    )
                    for c in clauses
                )
                is False
            )

        # Assert condition refuses undefined, empty, or whitespace-only tarball variable.
        that = refuse_task["ansible.builtin.assert"]["that"]
        assert isinstance(that, list) and len(that) == 3

        def _tarball_assert_passes(ctx: dict[str, Any]) -> bool:
            for cond in that:
                try:
                    if not _eval_expr(cond, **ctx):
                        return False
                except jinja2.UndefinedError:
                    return False
            return True

        assert _tarball_assert_passes({}) is False
        assert _tarball_assert_passes({"silvasonic_release_tarball": ""}) is False
        assert _tarball_assert_passes({"silvasonic_release_tarball": "   "}) is False
        assert _tarball_assert_passes({"silvasonic_release_tarball": 123}) is False
        assert (
            _tarball_assert_passes({"silvasonic_release_tarball": "/some/release.tar.zst"}) is True
        )

    def test_localhost_tarball_verification_script_accepts_valid_and_rejects_bad_tarballs(
        self, tmp_path: Path
    ) -> None:
        tasks = _load_play()["tasks"]
        verify_task = _find_leaf_task(
            tasks,
            "Verify the native release tarball on the control machine before changing the station",
        )
        script = verify_task["ansible.builtin.command"]["argv"][2]

        head = _head_commit()
        other_commit = _COMMIT_B if head != _COMMIT_B else _COMMIT_A
        arm64_pkg = _make_fake_release_tarball(tmp_path, commit=head, arch="arm64")
        amd64_pkg = _make_fake_release_tarball(tmp_path, commit=head, arch="amd64")

        def _run(raw_path: str, commit: str, station_arch: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-c", script, raw_path, str(_ROOT), commit, station_arch],
                capture_output=True,
                text=True,
                check=False,
            )

        # 1. Valid arm64 tarball on aarch64 station passes and emits JSON metadata.
        ok = _run(str(arm64_pkg.tarball_path), head, "aarch64")
        assert ok.returncode == 0, ok.stderr
        meta = json.loads(ok.stdout)
        assert meta["release_id"] == arm64_pkg.release_id
        assert meta["commit"] == head
        assert meta["target_arch"] == "aarch64"
        assert meta["tarball_path"] == str(arm64_pkg.tarball_path.resolve())
        assert meta["tarball_name"] == arm64_pkg.tarball_path.name

        # 2. Missing file is refused.
        missing = _run(str(tmp_path / "does-not-exist.tar.zst"), head, "aarch64")
        assert missing.returncode != 0
        assert "not found" in missing.stderr

        # 3. Wrong architecture (amd64 tarball for aarch64 station) is refused.
        wrong_arch = _run(str(amd64_pkg.tarball_path), head, "aarch64")
        assert wrong_arch.returncode != 0
        assert "arch" in wrong_arch.stderr.lower()

        # 4. Wrong commit is refused.
        wrong_commit = _run(str(arm64_pkg.tarball_path), other_commit, "aarch64")
        assert wrong_commit.returncode != 0
        assert "commit" in wrong_commit.stderr.lower()

        # 5. Tampered / corrupted tarball is refused.
        corrupt = tmp_path / "corrupt.tar.zst"
        raw_bytes = bytearray(arm64_pkg.tarball_path.read_bytes())
        raw_bytes[len(raw_bytes) // 2] ^= 0xFF
        corrupt.write_bytes(bytes(raw_bytes))
        bad_bytes = _run(str(corrupt), head, "aarch64")
        assert bad_bytes.returncode != 0

        # 6. Unsupported station architecture is refused.
        bad_arch = _run(str(arm64_pkg.tarball_path), head, "riscv64")
        assert bad_arch.returncode != 0
        assert "unsupported station architecture" in bad_arch.stderr

    def test_runtime_packages_and_installer_tasks_use_root_staging_and_fail_on_error(
        self, tmp_path: Path
    ) -> None:
        play = _load_play()
        tasks = play["tasks"]

        apt_task = _find_leaf_task(
            tasks, "Install the runtime packages the native Recorder and installer need"
        )
        assert apt_task.get("become") is True
        assert set(apt_task["ansible.builtin.apt"]["name"]) == {
            "libasound2t64",
            "libflac14",
            "libsoxr0",
            "zstd",
        }
        assert apt_task["ansible.builtin.apt"]["state"] == "present"

        stage_dir_task = _find_leaf_task(
            tasks, "Create the root-only staging directory for the native release"
        )
        assert stage_dir_task.get("become") is True
        assert stage_dir_task["ansible.builtin.file"]["owner"] == "root"
        assert stage_dir_task["ansible.builtin.file"]["group"] == "root"
        assert stage_dir_task["ansible.builtin.file"]["mode"] == "0700"

        init_task = _find_leaf_task(
            tasks, "Initialise /etc/silvasonic/station.env with the installer"
        )
        install_task = _find_leaf_task(
            tasks, "Install the native Recorder release with the installer"
        )
        for task, subcmd, fail_name in (
            (init_task, "init-env", "Report native Recorder init-env failure"),
            (install_task, "install", "Report native Recorder install failure"),
        ):
            assert task.get("become") is True
            assert task.get("no_log") is True
            assert task.get("failed_when") is False
            assert "ignore_errors" not in task
            argv = task["ansible.builtin.command"]["argv"]
            assert argv[:2] == ["/usr/bin/python3", "-I"]
            assert argv[2].endswith("/install.py")
            assert argv[3] == subcmd
            fail_task = _find_leaf_task(tasks, fail_name)
            assert "ansible.builtin.fail" in fail_task

        # Guarded changed_when must NOT call from_json when rc != 0 (avoids masking stderr).
        for task, reg in (
            (init_task, "silvasonic_native_init_env"),
            (install_task, "silvasonic_native_install"),
        ):
            cw = str(task["changed_when"])
            assert _eval_expr(cw, **{reg: {"rc": 4, "stdout": "not json"}}) is False
            assert _eval_expr(cw, **{reg: {"rc": 0, "stdout": '{"changed": false}'}}) is False
            assert _eval_expr(cw, **{reg: {"rc": 0, "stdout": '{"changed": true}'}}) is True

        # Stage script extracts deploy/native/install.py faithfully (changed, then unchanged).
        stage_argv = _find_leaf_task(
            tasks, "Stage deploy/native/install.py from the verified release tarball"
        )["ansible.builtin.command"]["argv"]
        stage_script = stage_argv[stage_argv.index("-c") + 1]
        # Avoid os.chown(0, 0) when running unprivileged in unit tests.
        non_root_script = stage_script.replace(
            "os.chown(tmp, 0, 0)", "os.chown(tmp, os.getuid(), os.getgid())"
        )
        pkg = _make_fake_release_tarball(tmp_path, commit=_head_commit(), arch="arm64")
        staged_installer = tmp_path / "staged" / "install.py"
        staged_installer.parent.mkdir()
        first = subprocess.run(
            [sys.executable, "-c", non_root_script, str(pkg.tarball_path), str(staged_installer)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert first.stdout.strip() == "changed"
        assert (
            staged_installer.read_bytes()
            == (_ROOT / "deploy" / "native" / "install.py").read_bytes()
        )
        assert (staged_installer.stat().st_mode & 0o777) == 0o644

        second = subprocess.run(
            [sys.executable, "-c", non_root_script, str(pkg.tarball_path), str(staged_installer)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert second.stdout.strip() == "unchanged"


@pytest.mark.unit
class TestR2RolloutOrderAndLegacyContainerCleanup:
    """R2: install while recording, then stop, then clear legacy Recorder containers."""

    def test_rollout_order_protects_running_recording(self) -> None:
        tasks = _load_play()["tasks"]
        ordered_names = [
            "Verify the native release tarball on the control machine",
            "Install the packages the quick start asks for",
            "Install or converge the native Recorder release while the old stack records",
            "Check whether the station has a database",
            "Migrate the database with the new images while the old stack runs",
            "Stop here if the migration step did not succeed",
            "Find legacy FFmpeg Recorder containers before stopping the stack",
            "Stop the running stack before the code under it changes",
            "Ensure no legacy FFmpeg Recorder container survives before the new stack starts",
            "Check out the pushed ref",
            "Start the stack",
            "Enable the unit that starts the stack at boot",
            "Activate and prove native Recorder units for plugged USB microphones",
            "Remove retired FFmpeg Recorder images after the new stack is up",
            "Show the native Recorders",
            "Refuse when udev does not start every plugged native Recorder",
        ]
        indices = [_find_top_task(tasks, name)[0] for name in ordered_names]
        assert indices == sorted(indices), (
            f"Rollout tasks are out of order: {list(zip(ordered_names, indices, strict=True))}"
        )
        assert tasks[-1].get("name") == (
            "Refuse when udev does not start every plugged native Recorder"
        ), "R5.4: udev start-path refusal must be the final task of the play"

    def test_stop_stack_forces_full_stop_when_legacy_recorder_containers_exist(self) -> None:
        tasks = _load_play()["tasks"]
        _, stop_task = _find_top_task(
            tasks, "Stop the running stack before the code under it changes"
        )
        stale_expr = str(stop_task["vars"]["silvasonic_recorder_stale"])
        argv_expr = str(stop_task["ansible.builtin.command"]["argv"])
        when_expr = str(stop_task["when"])

        # Legacy Recorder container present -> full `just stop` even with --keep-tier2 support.
        ctx_legacy: dict[str, Any] = {
            "silvasonic_installed": {"stat": {"exists": True}},
            "silvasonic_head": {"stdout": _COMMIT_A},
            "silvasonic_commit": _COMMIT_A,
            "silvasonic_stale": {"stdout_lines": []},
            "silvasonic_legacy_recorders_before_stop": {
                "stdout_lines": [f"cid1\tsilvasonic-recorder-{_INVENTED_ID_1}"]
            },
            "silvasonic_fresh_database": False,
            "silvasonic_supports_keep_tier2": {"rc": 0},
        }
        assert _eval_expr(when_expr, **ctx_legacy) is True
        recorder_stale = _eval_expr(stale_expr, **ctx_legacy)
        assert recorder_stale is True
        assert _eval_expr(argv_expr, silvasonic_recorder_stale=recorder_stale, **ctx_legacy) == [
            "just",
            "stop",
        ]

        # No legacy Recorder and no stale Recorder -> preserves Tier 2 on normal update.
        ctx_clean: dict[str, Any] = {
            **ctx_legacy,
            "silvasonic_head": {"stdout": _COMMIT_B},
            "silvasonic_legacy_recorders_before_stop": {"stdout_lines": []},
        }
        recorder_stale_clean = _eval_expr(stale_expr, **ctx_clean)
        assert recorder_stale_clean is False
        assert _eval_expr(
            argv_expr, silvasonic_recorder_stale=recorder_stale_clean, **ctx_clean
        ) == ["python3", "scripts/stop.py", "--keep-tier2"]

    def test_legacy_recorder_finder_and_verifier_match_by_label_and_name_only(
        self, tmp_path: Path
    ) -> None:
        tasks = _load_play()["tasks"]
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        _write_fake_tool(
            fake_bin,
            "podman",
            "#!/bin/sh\n"
            f"printf '111111111111aaa\\tsilvasonic-recorder-{_INVENTED_ID_1}\\trecorder\\n'\n"
            "printf '222222222222bbb\\tsilvasonic-recorder\\t\\n'\n"
            "printf '333333333333ccc\\tcustom-legacy-cap\\trecorder\\n'\n"
            "printf '444444444444ddd\\tsilvasonic-controller\\tcontroller\\n'\n"
            "printf '555555555555eee\\tsilvasonic-api\\t\\n'\n"
            "printf '666666666666fff\\tsilvasonic-birdnet-1\\tbirdnet\\n'\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        before_script = _render_podman_format_in_script(
            _find_leaf_task(
                tasks, "Find legacy FFmpeg Recorder containers before stopping the stack"
            )["ansible.builtin.command"]["argv"][2]
        )
        before_out = subprocess.run(
            [sys.executable, "-c", before_script],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert before_out.stdout.splitlines() == [
            f"111111111111aaa\tsilvasonic-recorder-{_INVENTED_ID_1}",
            "222222222222bbb\tsilvasonic-recorder",
            "333333333333ccc\tcustom-legacy-cap",
        ]

        find_rm_script = _render_podman_format_in_script(
            _find_leaf_task(tasks, "Find any remaining legacy FFmpeg Recorder containers")[
                "ansible.builtin.command"
            ]["argv"][2]
        )
        rm_ids = subprocess.run(
            [sys.executable, "-c", find_rm_script],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert rm_ids.stdout.splitlines() == [
            "111111111111aaa",
            "222222222222bbb",
            "333333333333ccc",
        ]

        verify_script = _render_podman_format_in_script(
            _find_leaf_task(tasks, "Verify no legacy FFmpeg Recorder container remains")[
                "ansible.builtin.command"
            ]["argv"][2]
        )
        after_out = subprocess.run(
            [sys.executable, "-c", verify_script],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert after_out.stdout.splitlines() == [
            f"silvasonic-recorder-{_INVENTED_ID_1} (111111111111)",
            "silvasonic-recorder (222222222222)",
            "custom-legacy-cap (333333333333)",
        ]

        rm_task = _find_leaf_task(tasks, "Remove surviving legacy FFmpeg Recorder containers")
        assert _eval_expr(
            str(rm_task["ansible.builtin.command"]["argv"]),
            silvasonic_legacy_recorder_ids={"stdout_lines": ["111111111111aaa"]},
        ) == ["podman", "rm", "--force", "--ignore", "111111111111aaa"]

        assert_task = _find_leaf_task(
            tasks, "Refuse to start the new stack while a legacy Recorder container survives"
        )
        that = assert_task["ansible.builtin.assert"]["that"][0]
        assert _eval_expr(that, silvasonic_legacy_recorders_after_rm={"stdout_lines": []}) is True
        assert (
            _eval_expr(
                that,
                silvasonic_legacy_recorders_after_rm={
                    "stdout_lines": ["silvasonic-recorder (111)"]
                },
            )
            is False
        )

    def test_l6_native_cutover_fails_on_stop_error_old_controller_and_rechecks_right_before_start(
        self, tmp_path: Path
    ) -> None:
        """L6: cut-over fails on stop error or live old Controller and rechecks right at start."""
        tasks = _load_play()["tasks"]
        _, stop_task = _find_top_task(
            tasks, "Stop the running stack before the code under it changes"
        )
        # 1. Stop task must NOT unconditionally swallow failures on a native cut-over.
        failed_when = stop_task.get("failed_when")
        assert failed_when is not False, (
            "Stop task must not swallow failure (failed_when: false) during a native cut-over"
        )
        stop_reg = stop_task.get("register")
        assert isinstance(stop_reg, str) and stop_reg
        assert (
            _eval_expr(
                str(failed_when),
                silvasonic_has_native_recorder=True,
                silvasonic_legacy_recorders_before_stop={
                    "stdout_lines": [f"cid1\tsilvasonic-recorder-{_INVENTED_ID_1}"]
                },
                **{stop_reg: {"rc": 1}},
            )
            is True
        )
        assert (
            _eval_expr(
                str(failed_when),
                silvasonic_has_native_recorder=True,
                silvasonic_legacy_recorders_before_stop={"stdout_lines": []},
                **{stop_reg: {"rc": 1}},
            )
            is False
        )
        assert (
            _eval_expr(
                str(failed_when),
                silvasonic_has_native_recorder=False,
                silvasonic_legacy_recorders_before_stop={"stdout_lines": []},
                **{stop_reg: {"rc": 1}},
            )
            is False
        )

        # 2. An old Controller container still running after stop is detected and refused.
        old_ctrl_task = _find_leaf_task(
            tasks, "Check whether an old Controller container is still running after stack stop"
        )
        refuse_ctrl_task = _find_leaf_task(
            tasks, "Refuse to continue while an old Controller container is still running"
        )
        assert refuse_ctrl_task["ansible.builtin.assert"]["that"]

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        _write_fake_tool(
            fake_bin,
            "podman",
            "#!/bin/sh\n"
            'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
            "  echo 'sha256:newcontroller'\n"
            "  exit 0\n"
            "fi\n"
            "printf 'aaaa1111aaaa\\tsilvasonic-controller\\tsha256:oldcontroller\\tcontroller\\n'\n"
            "printf 'bbbb2222bbbb\\tsilvasonic-api\\tsha256:oldapi\\tapi\\n'\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        ctrl_script = _render_podman_format_in_script(
            old_ctrl_task["ansible.builtin.command"]["argv"][2]
        )
        ctrl_proc = subprocess.run(
            [sys.executable, "-c", ctrl_script, "silvasonic", _COMMIT_A],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert ctrl_proc.stdout.splitlines() == ["silvasonic-controller (aaaa1111aaaa)"]

        # Controller already on the target commit image is NOT flagged (second play).
        _write_fake_tool(
            fake_bin,
            "podman",
            "#!/bin/sh\n"
            'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
            "  echo 'sha256:newcontroller'\n"
            "  exit 0\n"
            "fi\n"
            "printf 'aaaa1111aaaa\\tsilvasonic-controller\\t"
            "sha256:newcontroller\\tcontroller\\n'\n",
        )
        ctrl_clean = subprocess.run(
            [sys.executable, "-c", ctrl_script, "silvasonic", _COMMIT_A],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert ctrl_clean.stdout.splitlines() == []

        # 3. A final legacy Recorder zero-survivor check runs directly before Start the stack.
        setup_idx, _ = _find_top_task(tasks, "Run the repository's setup")
        recheck_idx, recheck_block = _find_top_task(
            tasks,
            "Verify no legacy FFmpeg Recorder container survives immediately before starting "
            "the stack",
        )
        start_idx, _ = _find_top_task(tasks, "Start the stack")
        assert setup_idx < recheck_idx == start_idx - 1
        assert recheck_block.get("when") == "silvasonic_retires_ffmpeg_recorder | bool"
        recheck_assert = _find_leaf_task(
            [recheck_block],
            "Refuse to start the stack if a legacy Recorder container reappeared",
        )
        that_pre_start = recheck_assert["ansible.builtin.assert"]["that"][0]
        assert (
            _eval_expr(that_pre_start, silvasonic_legacy_recorders_pre_start={"stdout_lines": []})
            is True
        )
        assert (
            _eval_expr(
                that_pre_start,
                silvasonic_legacy_recorders_pre_start={"stdout_lines": ["silvasonic-recorder (1)"]},
            )
            is False
        )


@pytest.mark.unit
class TestR3SingleRuntimeDirectoryAndWorkspaceParity:
    """R3: play, station.env, tmpfiles.d, and compose.py agree on paths."""

    def test_play_station_env_and_tmpfiles_name_identical_paths(self, tmp_path: Path) -> None:
        play = _load_play()
        play_vars = play["vars"]

        station_home = "/home/station"
        workspace = _render_str(play_vars["silvasonic_workspace"], silvasonic_home=station_home)
        runtime_dir = play_vars["silvasonic_runtime_path"]
        env_runtime = _render_str(
            play_vars["silvasonic_env"]["SILVASONIC_RUNTIME_PATH"],
            silvasonic_runtime_path=runtime_dir,
        )
        env_workspace = _render_str(
            play_vars["silvasonic_env"]["SILVASONIC_WORKSPACE_PATH"],
            silvasonic_workspace=workspace,
        )

        assert runtime_dir == "/run/silvasonic"
        assert env_runtime == "/run/silvasonic"
        assert str(compose.DEFAULT_RUNTIME_PATH) == "/run/silvasonic"
        assert workspace == "/home/station/silvasonic-data"
        assert env_workspace.rstrip("/") == workspace

        # Invoke install.py init-env with the exact arguments the play constructs.
        init_task = _find_leaf_task(
            play["tasks"], "Initialise /etc/silvasonic/station.env with the installer"
        )
        raw_argv: list[str] = init_task["ansible.builtin.command"]["argv"]
        rendered_args = [
            _render_str(
                arg,
                silvasonic_release_stage_dir=play_vars["silvasonic_release_stage_dir"],
                silvasonic_workspace=workspace,
                silvasonic_runtime_path=runtime_dir,
            )
            for arg in raw_argv[3:]
        ]
        assert rendered_args == [
            "init-env",
            "--data-root",
            workspace,
            "--runtime-path",
            runtime_dir,
        ]

        fake_root = tmp_path / "root"
        data_root_on_disk = fake_root / workspace.lstrip("/")
        wav_dir = data_root_on_disk / "recorder" / "mic-stream" / "raw"
        wav_dir.mkdir(parents=True)
        existing_wav = wav_dir / "20261212_000000.wav"
        existing_wav.write_bytes(b"RIFF-test-wav")

        rc = native_install.main(["--root", str(fake_root), *rendered_args])
        assert rc == 0
        # Earlier WAV file inside the workspace is untouched.
        assert existing_wav.read_bytes() == b"RIFF-test-wav"

        station_env = native_install.read_station_env(fake_root)
        assert station_env.data_root == workspace
        assert station_env.runtime_path == runtime_dir == env_runtime

        # Rendered tmpfiles.conf declares the exact same runtime directory.
        owner = native_install.OwnerInfo(uid=1000, gid=1000, user="station", group="station")
        rendered_tmpfiles = native_install._render_tmpfiles(
            _TMPFILES.read_text(encoding="utf-8"), station_env, owner
        ).decode("utf-8")
        non_comment = [
            line.split()
            for line in rendered_tmpfiles.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert non_comment[0][:5] == ["d", runtime_dir, "0755", "station", "station"]
        assert non_comment[1][:5] == [
            "d",
            "/run/silvasonic-network-helper",
            "0750",
            "root",
            "station",
        ]

    def test_m1_runtime_dir_recreated_after_legacy_helper_opt_out_before_start(
        self, tmp_path: Path
    ) -> None:
        """M1/C5: systemd-tmpfiles --create runs unconditionally with idempotent changed_when."""
        tasks = _load_play()["tasks"]
        native_idx, _ = _find_top_task(
            tasks, "Install or converge the native Recorder release while the old stack records"
        )
        nh_remove_idx, _ = _find_top_task(
            tasks, "Remove the network helper when disabled or absent from the ref"
        )
        start_idx, _ = _find_top_task(tasks, "Start the stack")
        assert native_idx < nh_remove_idx < start_idx

        between = list(_iter_leaf_tasks(tasks[nh_remove_idx + 1 : start_idx]))
        tmpfiles_tasks = [
            t
            for t in between
            if t.get("name") == "Apply /etc/tmpfiles.d/silvasonic.conf with systemd-tmpfiles"
        ]
        assert len(tmpfiles_tasks) == 1
        apply_task = tmpfiles_tasks[0]
        assert apply_task.get("become") is True

        # C5: no `when` clause may depend on /run/silvasonic being absent.
        when = apply_task.get("when", [])
        when_clauses = [when] if isinstance(when, str) else list(when)
        assert when_clauses == ["silvasonic_tmpfiles_before_start.stat.exists"]
        assert "silvasonic_runtime_dir" not in str(when_clauses)
        assert "not " not in str(when_clauses)

        # C5: changed_when comes from actual effect, never hardcoded True.
        cw = apply_task.get("changed_when")
        assert cw is not True
        assert _eval_expr(str(cw), silvasonic_tmpfiles_apply={"rc": 0, "stdout": "changed"}) is True
        assert (
            _eval_expr(str(cw), silvasonic_tmpfiles_apply={"rc": 0, "stdout": "unchanged"}) is False
        )

        # Run inline script against fake systemd-tmpfiles: changed once, unchanged next.
        argv = apply_task["ansible.builtin.command"]["argv"]
        assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
        script = argv[3]
        target_rt = tmp_path / "run_silvasonic"
        target_nh = tmp_path / "run_helper"
        conf = tmp_path / "silvasonic.conf"
        conf.write_text(
            f"d {target_rt} 0755 station station -\nd {target_nh} 0750 root station -\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        _write_fake_tool(
            fake_bin,
            "systemd-tmpfiles",
            "#!/bin/sh\n"
            f'mkdir -p "{target_rt}" "{target_nh}"\n'
            f'chmod 0755 "{target_rt}"\n'
            f'chmod 0750 "{target_nh}"\n',
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        first = subprocess.run(
            [sys.executable, "-I", "-c", script, str(conf)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert first.stdout.strip() == "changed"
        second = subprocess.run(
            [sys.executable, "-I", "-c", script, str(conf)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert second.stdout.strip() == "unchanged"


@pytest.mark.unit
class TestR4RetiredRecorderImagesAndHostPackages:
    """R4: remove all retired Recorder image tags after start; never remove host apt packages."""

    def test_retired_recorder_image_finder_matches_local_and_ghcr_tags_only(
        self, tmp_path: Path
    ) -> None:
        tasks = _load_play()["tasks"]
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        _write_fake_tool(
            fake_bin,
            "podman",
            "#!/bin/sh\n"
            "printf 'localhost/silvasonic_recorder\\tlatest\\tsha256:1111\\n'\n"
            "printf 'localhost/silvasonic_recorder\\tdeadbeef\\tsha256:2222\\n'\n"
            "printf 'localhost/customproj_recorder\\tlatest\\tsha256:3333\\n'\n"
            "printf 'ghcr.io/exampleowner/silvasonic-recorder\\tv0.9.3-arm64\\tsha256:4444\\n'\n"
            "printf 'ghcr.io/exampleowner/silvasonic-recorder\\t<none>\\tsha256:5555\\n'\n"
            "printf 'localhost/silvasonic_controller\\tlatest\\tsha256:6666\\n'\n"
            "printf 'ghcr.io/exampleowner/silvasonic-api\\tmain-arm64\\tsha256:7777\\n'\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        find_task = _find_leaf_task(
            tasks, "Find retired FFmpeg Recorder images in the station's Podman store"
        )
        script = _render_podman_format_in_script(find_task["ansible.builtin.command"]["argv"][2])
        proc = subprocess.run(
            [sys.executable, "-c", script, "customproj", "ExampleOwner"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert proc.stdout.splitlines() == [
            "localhost/silvasonic_recorder:latest",
            "localhost/silvasonic_recorder:deadbeef",
            "localhost/customproj_recorder:latest",
            "ghcr.io/exampleowner/silvasonic-recorder:v0.9.3-arm64",
            "sha256:5555",
        ]

        rmi_task = _find_leaf_task(tasks, "Remove retired FFmpeg Recorder image tags from Podman")
        assert _eval_expr(
            str(rmi_task["ansible.builtin.command"]["argv"]),
            silvasonic_legacy_recorder_images={
                "stdout_lines": ["localhost/silvasonic_recorder:latest"]
            },
        ) == ["podman", "rmi", "--ignore", "localhost/silvasonic_recorder:latest"]

    def test_c8_ref_with_install_py_and_recorder_reference_keeps_containers_and_images(
        self,
    ) -> None:
        """C8: container/image removal keys on compose.yml + Controller, not install.py."""
        tasks = _load_play()["tasks"]

        retired_gated_names = (
            "Find legacy FFmpeg Recorder containers before stopping the stack",
            "Ensure no legacy FFmpeg Recorder container survives before the new stack starts",
            "Verify no legacy FFmpeg Recorder container survives immediately before starting "
            "the stack",
            "Remove retired FFmpeg Recorder images after the new stack is up",
        )
        for name in retired_gated_names:
            _, task = _find_top_task(tasks, name)
            when = str(task.get("when", ""))
            assert "silvasonic_retires_ffmpeg_recorder" in when, (
                f"Task {name!r} must key on silvasonic_retires_ffmpeg_recorder, got when={when!r}"
            )
            assert (
                _eval_expr(
                    when,
                    silvasonic_has_native_recorder=True,
                    silvasonic_retires_ffmpeg_recorder=False,
                )
                is False
            )
            assert (
                _eval_expr(
                    when,
                    silvasonic_has_native_recorder=True,
                    silvasonic_retires_ffmpeg_recorder=True,
                )
                is True
            )

        _, grep_task = _find_top_task(
            tasks,
            "Check whether the ref's Controller references an FFmpeg Recorder container image",
        )
        assert grep_task.get("delegate_to") == "localhost"
        _, fact_task = _find_top_task(
            tasks,
            "Record whether this ref retires the FFmpeg Recorder container and image",
        )
        fact_expr = str(fact_task["ansible.builtin.set_fact"]["silvasonic_retires_ffmpeg_recorder"])

        # 1. Transition ref: has install.py + compose.yml still defines `recorder` service.
        compose_with_recorder_service = yaml.safe_dump(
            {
                "services": {
                    "controller": {"build": {"dockerfile": "services/controller/Containerfile"}},
                    "recorder": {"build": {"dockerfile": "services/recorder/Containerfile"}},
                }
            }
        )
        assert (
            _eval_expr(
                fact_expr,
                silvasonic_compose={"stdout": compose_with_recorder_service},
                silvasonic_controller_uses_ffmpeg_recorder={"rc": 1},
            )
            is False
        )

        # 2. Transition ref: has install.py + another service references a recorder image.
        compose_with_recorder_image = yaml.safe_dump(
            {
                "services": {
                    "controller": {"build": {"dockerfile": "services/controller/Containerfile"}},
                    "capture": {"image": "localhost/silvasonic_recorder:latest"},
                }
            }
        )
        assert (
            _eval_expr(
                fact_expr,
                silvasonic_compose={"stdout": compose_with_recorder_image},
                silvasonic_controller_uses_ffmpeg_recorder={"rc": 1},
            )
            is False
        )

        # 3. Transition ref: compose.yml dropped recorder, Controller still references it (rc == 0).
        compose_without_recorder = yaml.safe_dump(
            {
                "services": {
                    "controller": {"build": {"dockerfile": "services/controller/Containerfile"}},
                    "api": {"build": {"dockerfile": "services/api/Containerfile"}},
                }
            }
        )
        assert (
            _eval_expr(
                fact_expr,
                silvasonic_compose={"stdout": compose_without_recorder},
                silvasonic_controller_uses_ffmpeg_recorder={"rc": 0},
            )
            is False
        )

        # 4. Real HEAD: compose.yml and Controller both dropped FFmpeg Recorder -> True.
        head = _head_commit()
        argv = [
            _render_str(str(arg), silvasonic_commit=head)
            for arg in grep_task["ansible.builtin.command"]["argv"]
        ]
        head_grep = subprocess.run(argv, cwd=_ROOT, capture_output=True, text=True, check=False)
        assert head_grep.returncode == 1
        head_compose = subprocess.run(
            ["git", "show", f"{head}:compose.yml"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        assert (
            _eval_expr(
                fact_expr,
                silvasonic_compose={"stdout": head_compose.stdout},
                silvasonic_controller_uses_ffmpeg_recorder={"rc": head_grep.returncode},
            )
            is True
        )

    def test_h1_c8_and_new_templates_succeed_under_real_ansible_templar(
        self, tmp_path: Path
    ) -> None:
        """H1: ansible-core Templar evaluates C8 and new play expressions cleanly."""
        import shutil

        tasks = _load_play()["tasks"]
        _, fact_task = _find_top_task(
            tasks,
            "Record whether this ref retires the FFmpeg Recorder container and image",
        )
        fact_expr = str(fact_task["ansible.builtin.set_fact"]["silvasonic_retires_ffmpeg_recorder"])

        # Verify under strict-undefined Jinja against real HEAD compose.yml (has image-only redis).
        head_compose = (_ROOT / "compose.yml").read_text(encoding="utf-8")
        assert (
            _eval_expr(
                fact_expr,
                silvasonic_compose={"stdout": head_compose},
                silvasonic_controller_uses_ffmpeg_recorder={"rc": 1},
            )
            is True
        )

        # When ansible-playbook is installed, also probe with ansible-core's real Templar.
        ansible_bin = shutil.which("ansible-playbook")
        if ansible_bin is None:
            return
        shebang = Path(ansible_bin).read_text(encoding="utf-8").splitlines()[0]
        if not shebang.startswith("#!"):
            return
        ansible_py = shebang[2:].strip().split()[0]

        ansible_tmp = tmp_path / "ansible-tmp"
        ansible_tmp.mkdir()
        probe = (
            "import json, sys, yaml\n"
            "from ansible.template import Templar\n"
            "try:\n"
            "    from ansible.template import trust_as_template\n"
            "except ImportError:\n"
            "    trust_as_template = lambda s: s\n"
            "payload = json.loads(sys.stdin.read())\n"
            "out = {}\n"
            "for label, item in payload.items():\n"
            "    t = Templar(variables=item['vars'])\n"
            "    val = t.template(trust_as_template(item['expr']))\n"
            "    out[label] = val\n"
            "print(json.dumps(out))\n"
        )
        c6_init_fail = _find_leaf_task(tasks, "Report native Recorder init-env failure")[
            "ansible.builtin.fail"
        ]["msg"]
        c7_start_fail = _find_leaf_task(
            tasks, "Fail if starting the stack failed (with gateway login masked)"
        )["ansible.builtin.fail"]["msg"]
        c9_ws_when = _find_leaf_task(
            tasks, "Ensure the station workspace exists for the native Recorder installer"
        )["when"]
        d3_proof_fail = _find_leaf_task(
            tasks, "Fail if any plugged USB capture microphone is not recording"
        )["ansible.builtin.fail"]["msg"]

        cases: dict[str, dict[str, Any]] = {
            "c8_head": {
                "expr": fact_expr,
                "vars": {
                    "silvasonic_compose": {"stdout": head_compose},
                    "silvasonic_controller_uses_ffmpeg_recorder": {"rc": 1},
                },
            },
            "c6_init_fail": {
                "expr": str(c6_init_fail),
                "vars": {
                    "silvasonic_native_init_env": {
                        "rc": 3,
                        "stdout": json.dumps({"ok": False, "error": "missing data root"}),
                    }
                },
            },
            "c7_start_fail": {
                "expr": str(c7_start_fail),
                "vars": {
                    "silvasonic_start": {
                        "rc": 1,
                        "stdout": "Gateway login: benchadmin / InventedPass_9f8a\nboom",
                        "stderr": "",
                    }
                },
            },
            "c9_ws_skipped_stat": {
                "expr": f"{{{{ {c9_ws_when} }}}}",
                "vars": {
                    "silvasonic_native_state": {"converged": True},
                    "silvasonic_workspace_for_native": {"skipped": True},
                },
            },
            "d3_proof_fail": {
                "expr": str(d3_proof_fail),
                "vars": {
                    "silvasonic_recorder_proof_result": {
                        "failures": [
                            f"card1: unit=active, status=standby, reason=no_config — "
                            f"This station is not recording on {_INVENTED_ID_1}."
                        ]
                    }
                },
            },
        }
        v093 = subprocess.run(
            ["git", "show", "v0.9.3:compose.yml"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if v093.returncode == 0:
            cases["c8_v093"] = {
                "expr": fact_expr,
                "vars": {
                    "silvasonic_compose": {"stdout": v093.stdout},
                    "silvasonic_controller_uses_ffmpeg_recorder": {"rc": 0},
                },
            }

        proc = subprocess.run(
            [ansible_py, "-c", probe],
            input=json.dumps(cases),
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "ANSIBLE_HOME": str(ansible_tmp),
                "ANSIBLE_LOCAL_TEMP": str(ansible_tmp),
            },
            check=False,
        )
        assert proc.returncode == 0, f"ansible-core Templar failed:\n{proc.stderr}\n{proc.stdout}"
        results = json.loads(proc.stdout)
        assert results["c8_head"] is True
        if "c8_v093" in results:
            assert results["c8_v093"] is False
        assert "missing data root" in results["c6_init_fail"]
        assert "InventedPass_9f8a" not in results["c7_start_fail"]
        assert "-e silvasonic_require_recording=false" in results["d3_proof_fail"]
        assert "standby (no_config)" in results["d3_proof_fail"]
        assert "Gateway login: <hidden>" in results["c7_start_fail"]
        assert results["c9_ws_skipped_stat"] is False

    def test_no_task_removes_host_apt_packages(self) -> None:
        play = _load_play()
        for task in _iter_leaf_tasks(play["tasks"]):
            if "ansible.builtin.apt" in task:
                apt_args = task["ansible.builtin.apt"]
                assert apt_args.get("state") != "absent"
                assert not apt_args.get("purge")
            for mod in ("ansible.builtin.command", "ansible.builtin.shell"):
                if mod in task:
                    text = str(task[mod])
                    assert "apt-get remove" not in text
                    assert "apt-get purge" not in text
                    assert "apt remove" not in text
                    assert "dpkg --remove" not in text


@pytest.mark.unit
class TestR5SecondPlayIdempotencyAndUpgrade:
    """R5: converged second play changes nothing; upgrade goes through install.py."""

    def test_converged_second_play_skips_all_native_install_mutations(self) -> None:
        tasks = _load_play()["tasks"]
        _, block_task = _find_top_task(
            tasks, "Install or converge the native Recorder release while the old stack records"
        )
        mutation_names = {
            "Ensure the station workspace exists for the native Recorder installer",
            "Create the root-only staging directory for the native release",
            "Copy the verified native release tarball to root-only staging",
            "Stage deploy/native/install.py from the verified release tarball",
            "Initialise /etc/silvasonic/station.env with the installer",
            "Install the native Recorder release with the installer",
            "Remove the staged native release tarball after installation",
        }
        seen: set[str] = set()
        for task in block_task["block"]:
            name = task["name"]
            if name in mutation_names:
                seen.add(name)
                when = str(task.get("when", ""))
                assert (
                    _eval_expr(
                        when,
                        silvasonic_native_state={"converged": True},
                        silvasonic_workspace_for_native={"stat": {"exists": False}},
                    )
                    is False
                )
                assert (
                    _eval_expr(
                        when,
                        silvasonic_native_state={"converged": False},
                        silvasonic_workspace_for_native={"stat": {"exists": False}},
                    )
                    is True
                )
        assert seen == mutation_names

        # C9: existing workspace is NOT touched or re-chmodded even when not converged.
        ws_task = _find_leaf_task(
            [block_task], "Ensure the station workspace exists for the native Recorder installer"
        )
        assert (
            _eval_expr(
                str(ws_task["when"]),
                silvasonic_native_state={"converged": False},
                silvasonic_workspace_for_native={"stat": {"exists": True}},
            )
            is False
        )

    def test_convergence_check_script_handles_fresh_mismatch_upgrade_and_converged(
        self, tmp_path: Path
    ) -> None:
        tasks = _load_play()["tasks"]
        check_task = _find_leaf_task(
            tasks, "Check whether the native Recorder release is already installed and converged"
        )
        check_argv = check_task["ansible.builtin.command"]["argv"]
        raw_script = check_argv[check_argv.index("-c") + 1]

        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        unit_name = f"silvasonic-recorder@{_INVENTED_ID_1}.service"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  daemon-reload) exit 0 ;;\n"
            f"  list-units) echo '{unit_name} loaded active running R1' ; exit 0 ;;\n"
            '  show) echo "4242" ; exit 0 ;;\n'
            '  is-active) echo "active" ; exit 0 ;;\n'
            "  *) exit 0 ;;\n"
            "esac\n",
        )
        _write_fake_tool(fake_bin, "udevadm", "#!/bin/sh\nexit 0\n")
        _write_fake_tool(fake_bin, "systemd-tmpfiles", "#!/bin/sh\nexit 0\n")
        run_env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        def _run_on_root(root: Path, release_id: str = _RELEASE_A) -> dict[str, Any]:
            # Support both pre-L1 hardcoded paths and post-L1 root arg.
            scoped = (
                raw_script.replace(
                    'pathlib.Path("/etc/silvasonic/station.env")',
                    f"pathlib.Path({str(root / 'etc/silvasonic/station.env')!r})",
                )
                .replace(
                    'pathlib.Path("/opt/silvasonic/current")',
                    f"pathlib.Path({str(root / 'opt/silvasonic/current')!r})",
                )
                .replace(
                    'pathlib.Path("/opt/silvasonic/releases")',
                    f"pathlib.Path({str(root / 'opt/silvasonic/releases')!r})",
                )
                .replace(
                    'pathlib.Path("/opt/silvasonic/managed-host-files.json")',
                    f"pathlib.Path({str(root / 'opt/silvasonic/managed-host-files.json')!r})",
                )
                .replace(
                    'pathlib.Path("/") / rel',
                    f"pathlib.Path({str(root)!r}) / rel",
                )
                .replace('"/usr/bin/python3"', repr(sys.executable))
            )
            if '"--root"' not in scoped:
                scoped = scoped.replace(
                    'str(installer), "status"',
                    f'str(installer), "--root", {str(root)!r}, "status"',
                )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    scoped,
                    release_id,
                    _COMMIT_A,
                    "aarch64",
                    "/home/station/silvasonic-data",
                    "/run/silvasonic",
                    str(root),
                ],
                capture_output=True,
                text=True,
                env=run_env,
                check=True,
            )
            return json.loads(proc.stdout)

        # 1. Fresh station (no station.env): not converged, no mismatch.
        root1 = tmp_path / "fresh"
        root1.mkdir()
        assert _run_on_root(root1) == {"converged": False, "env_mismatch": None}

        # 2. Existing station.env with disagreeing path: reports env_mismatch.
        root2 = tmp_path / "mismatch"
        env_file = root2 / "etc/silvasonic/station.env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text(
            "SILVASONIC_DATA_ROOT=/var/lib/other\nSILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
            encoding="utf-8",
        )
        res2 = _run_on_root(root2)
        assert res2["converged"] is False
        assert res2["env_mismatch"] is not None
        assert "disagrees" in res2["env_mismatch"]

        # 3. Build a real converged station root using real deploy/native/** + install.py.
        root3 = tmp_path / "converged"
        data_root_dir = root3 / "home/station/silvasonic-data"
        (data_root_dir / "recorder").mkdir(parents=True)
        (root3 / "etc/silvasonic").mkdir(parents=True)
        (root3 / "etc/silvasonic/station.env").write_text(
            "SILVASONIC_DATA_ROOT=/home/station/silvasonic-data\n"
            "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
            encoding="utf-8",
        )
        rel_dir = root3 / "opt/silvasonic/releases" / _RELEASE_A
        for subdir in ("systemd", "udev", "tmpfiles"):
            src_sub = _ROOT / "deploy/native" / subdir
            dst_sub = rel_dir / "deploy/native" / subdir
            dst_sub.mkdir(parents=True)
            for item in src_sub.iterdir():
                if item.is_file():
                    (dst_sub / item.name).write_bytes(item.read_bytes())
        (rel_dir / "deploy/native/install.py").write_bytes(
            (_ROOT / "deploy/native/install.py").read_bytes()
        )
        (rel_dir / "bin").mkdir(parents=True)
        (rel_dir / "bin/silvasonic-recorder").write_text("#!/bin/sh\n", encoding="utf-8")
        (rel_dir / "manifest.json").write_text(
            json.dumps({"commit": _COMMIT_A, "target_arch": "aarch64"}), encoding="utf-8"
        )
        (root3 / "opt/silvasonic/current").symlink_to(f"releases/{_RELEASE_A}")

        # Populate managed host files via real install.py::apply_host_files.
        station_env = native_install.read_station_env(root3)
        owner = native_install.resolve_data_root_owner(root3, station_env.data_root)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = run_env["PATH"]
        try:
            native_install.apply_host_files(root3, station_env, owner, dry_run=False)
        finally:
            os.environ["PATH"] = old_path

        # Fake running Recorder PID 4242 exe and fresh status.json under root3.
        (root3 / "proc/4242").mkdir(parents=True)
        exe_link = root3 / "proc/4242/exe"
        exe_link.symlink_to(f"/opt/silvasonic/releases/{_RELEASE_A}/bin/silvasonic-recorder")
        rt_inst = root3 / "run/silvasonic" / _INVENTED_ID_1
        rt_inst.mkdir(parents=True)
        status_file = rt_inst / "status.json"
        status_doc = {
            "contract_version": 1,
            "service": "recorder",
            "instance_id": _INVENTED_ID_1,
            "version": _RELEASE_A,
            "timestamp": 1798785000.0,
            "interval_s": 10.0,
            "recorder": {"state": "recording"},
        }
        status_file.write_text(json.dumps(status_doc), encoding="utf-8")

        # Converged -> True
        assert _run_on_root(root3, _RELEASE_A) == {"converged": True, "env_mismatch": None}

        # L1: byte drift in a shipped unit file -> False (must NOT claim converged)
        unit_file = root3 / "etc/systemd/system/silvasonic-recorder@.service"
        orig_unit = unit_file.read_bytes()
        unit_file.write_bytes(orig_unit + b"# bench drift\n")
        assert _run_on_root(root3, _RELEASE_A) == {"converged": False, "env_mismatch": None}
        unit_file.write_bytes(orig_unit)
        assert _run_on_root(root3, _RELEASE_A) == {"converged": True, "env_mismatch": None}

        # L1: byte drift in rendered /home drop-in -> False
        dropin_file = (
            root3 / "etc/systemd/system/silvasonic-recorder@.service.d/10-silvasonic-station.conf"
        )
        orig_dropin = dropin_file.read_bytes()
        dropin_file.write_bytes(orig_dropin + b"# stale override\n")
        assert _run_on_root(root3, _RELEASE_A) == {"converged": False, "env_mismatch": None}
        dropin_file.write_bytes(orig_dropin)

        # L1: permission mode drift on managed udev rule -> False
        udev_file = root3 / "etc/udev/rules.d/90-silvasonic-recorder.rules"
        udev_file.chmod(0o600)
        assert _run_on_root(root3, _RELEASE_A) == {"converged": False, "env_mismatch": None}
        udev_file.chmod(0o644)
        assert _run_on_root(root3, _RELEASE_A) == {"converged": True, "env_mismatch": None}

        # Upgrade to a different release -> False (runs install.py)
        assert _run_on_root(root3, _RELEASE_B) == {"converged": False, "env_mismatch": None}

        # Active Recorder still running an older release -> False
        exe_link.unlink()
        exe_link.symlink_to(f"/opt/silvasonic/releases/{_RELEASE_B}/bin/silvasonic-recorder")
        assert _run_on_root(root3, _RELEASE_A) == {"converged": False, "env_mismatch": None}
        exe_link.unlink()
        exe_link.symlink_to(f"/opt/silvasonic/releases/{_RELEASE_A}/bin/silvasonic-recorder")

        # reloads_pending=True (same boot) -> False; earlier boot -> True (ADR-0056 P2 R5)
        managed_state = root3 / "var/lib/silvasonic-install/managed-host-files.json"
        saved_managed = json.loads(managed_state.read_text(encoding="utf-8"))
        boot_id_path = root3 / "proc/sys/kernel/random/boot_id"
        boot_id_path.parent.mkdir(parents=True, exist_ok=True)
        boot_id_path.write_text("boot-current-aaa\n", encoding="utf-8")
        managed_state.write_text(
            json.dumps(
                {
                    **saved_managed,
                    "reloads_pending": True,
                    "pending_boot_ids": {"reloads_pending": "boot-current-aaa"},
                }
            ),
            encoding="utf-8",
        )
        assert _run_on_root(root3, _RELEASE_A) == {"converged": False, "env_mismatch": None}
        managed_state.write_text(
            json.dumps(
                {
                    **saved_managed,
                    "reloads_pending": True,
                    "pending_boot_ids": {"reloads_pending": "boot-earlier-000"},
                }
            ),
            encoding="utf-8",
        )
        assert _run_on_root(root3, _RELEASE_A) == {"converged": True, "env_mismatch": None}


@pytest.mark.unit
class TestR6NoSecretsInOutput:
    """R6: every task touching .env or station.env suppresses logs and diffs."""

    def test_every_task_touching_env_or_station_env_carries_no_log_and_no_diff(self) -> None:
        play = _load_play()
        tasks = play["tasks"]

        # Pre-existing .env copy and lineinfile tasks must now set both no_log and diff: false.
        for name in (
            "Create .env from the example of the checked-out ref",
            "Point the station at its own paths",
        ):
            task = _find_leaf_task(tasks, name)
            assert task.get("no_log") is True, f"{name!r} must set no_log: true"
            assert task.get("diff") is False, f"{name!r} must set diff: false"

        # New tasks touching station.env / convergence state must carry no_log: true.
        for name in (
            "Check whether the native Recorder release is already installed and converged",
            "Record native Recorder convergence state",
            "Initialise /etc/silvasonic/station.env with the installer",
        ):
            task = _find_leaf_task(tasks, name)
            assert task.get("no_log") is True, f"{name!r} must set no_log: true"

        # Global sweep: no non-assert task reading or writing .env / station.env may omit no_log.
        write_modules = (
            "ansible.builtin.copy",
            "ansible.builtin.lineinfile",
            "ansible.builtin.replace",
            "ansible.builtin.template",
            "ansible.builtin.blockinfile",
        )
        read_or_exec_modules = (
            *write_modules,
            "ansible.builtin.slurp",
            "ansible.builtin.command",
            "ansible.builtin.shell",
            "ansible.builtin.raw",
        )
        guarded_count = 0
        for task in _iter_leaf_tasks(tasks):
            if "ansible.builtin.assert" in task:
                continue
            for mod in read_or_exec_modules:
                if mod not in task:
                    continue
                payload = str(task[mod])
                if ".env" in payload or "station.env" in payload or "init-env" in payload:
                    guarded_count += 1
                    assert task.get("no_log") is True, (
                        f"Task {task.get('name')!r} touches .env/station.env without no_log: true"
                    )
                    if mod in write_modules:
                        assert task.get("diff") is False, (
                            f"Task {task.get('name')!r} writes .env/station.env without diff: false"
                        )
        assert guarded_count >= 5

    def test_c3_root_tasks_use_fixed_system_path_and_isolated_python(self) -> None:
        """C3: rc3 root commands pin system PATH; no root python3 -c lacks -I."""
        play = _load_play()
        tasks = play["tasks"]
        expected_path = "/usr/sbin:/usr/bin:/sbin:/bin"

        # 1. Sweep every rc3 block's become: true command/shell tasks for fixed PATH.
        rc3_block_names = (
            "Install or converge the native Recorder release while the old stack records",
            "Clean up leftover network-helper paths under /run/silvasonic",
            "Ensure the shared runtime directory exists before starting the stack",
            "Activate and prove native Recorder units for plugged USB microphones",
        )
        checked_root_cmds = 0
        for block_name in rc3_block_names:
            _, block_task = _find_top_task(tasks, block_name)
            for leaf in _iter_leaf_tasks([block_task]):
                if not leaf.get("become"):
                    continue
                if "ansible.builtin.command" not in leaf and "ansible.builtin.shell" not in leaf:
                    continue
                checked_root_cmds += 1
                env = leaf.get("environment")
                assert env == {"PATH": expected_path}, (
                    f"Root task {leaf.get('name')!r} must pin environment.PATH to "
                    f"{expected_path!r}, got {env!r}"
                )
        assert checked_root_cmds == 7

        # 2. Global play sweep: no become: true task invoking python3 -c may omit -I.
        root_inline_python = 0
        for leaf in _iter_leaf_tasks(tasks):
            if not leaf.get("become"):
                continue
            for mod in ("ansible.builtin.command", "ansible.builtin.shell"):
                if mod not in leaf:
                    continue
                spec = leaf[mod]
                if isinstance(spec, dict) and isinstance(spec.get("argv"), list):
                    argv = [str(a) for a in spec["argv"]]
                    if argv and ("python3" in Path(argv[0]).name) and "-c" in argv:
                        root_inline_python += 1
                        c_idx = argv.index("-c")
                        assert "-I" in argv[1:c_idx], (
                            f"Root inline python3 task {leaf.get('name')!r} must pass -I before -c"
                        )
                else:
                    cmd = str(spec.get("cmd", spec) if isinstance(spec, dict) else spec)
                    if "python3" in cmd and " -c " in cmd:
                        root_inline_python += 1
                        assert " -I " in cmd, (
                            f"Root inline python3 task {leaf.get('name')!r} must pass -I"
                        )
        assert root_inline_python >= 5

    def test_c6_no_log_installer_refusal_surfaces_error_and_exit_code_without_station_env(
        self, tmp_path: Path
    ) -> None:
        """C6: real install.py init-env refusal surfaces error + rc without station.env."""
        tasks = _load_play()["tasks"]
        init_task = _find_leaf_task(
            tasks, "Initialise /etc/silvasonic/station.env with the installer"
        )
        init_fail = _find_leaf_task(tasks, "Report native Recorder init-env failure")
        install_task = _find_leaf_task(
            tasks, "Install the native Recorder release with the installer"
        )
        install_fail = _find_leaf_task(tasks, "Report native Recorder install failure")
        check_task = _find_leaf_task(
            tasks, "Check whether the native Recorder release is already installed and converged"
        )
        check_fail = _find_leaf_task(tasks, "Report native Recorder convergence check failure")

        assert init_task.get("no_log") is True
        assert install_task.get("no_log") is True
        assert check_task.get("no_log") is True

        # Invoke real deploy/native/install.py init-env on a missing data root.
        fake_root = tmp_path / "root"
        fake_root.mkdir()
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                str(_ROOT / "deploy" / "native" / "install.py"),
                "--root",
                str(fake_root),
                "init-env",
                "--data-root",
                "/home/station/missing-data-root",
                "--runtime-path",
                "/run/silvasonic",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == native_install.EXIT_PRECONDITION
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False

        rendered = _render_str(
            str(init_fail["ansible.builtin.fail"]["msg"]),
            silvasonic_native_init_env={"rc": proc.returncode, "stdout": proc.stdout},
        )
        assert str(proc.returncode) in rendered
        assert payload["error"] in rendered
        assert "SILVASONIC_DATA_ROOT=" not in rendered
        assert "SILVASONIC_RUNTIME_PATH=" not in rendered

        # Same for install and convergence refusals: only error + exit code, no secrets.
        fake_install_out = json.dumps(
            {
                "ok": False,
                "error": "binary --version failed (ABI mismatch)",
                "station_env_raw": "SILVASONIC_DATA_ROOT=/secret/do-not-print",
            }
        )
        rendered_install = _render_str(
            str(install_fail["ansible.builtin.fail"]["msg"]),
            silvasonic_native_install={"rc": 4, "stdout": fake_install_out},
        )
        assert "4" in rendered_install
        assert "ABI mismatch" in rendered_install
        assert "do-not-print" not in rendered_install

        rendered_check = _render_str(
            str(check_fail["ansible.builtin.fail"]["msg"]),
            silvasonic_native_check={
                "rc": 1,
                "stdout": json.dumps({"ok": False, "error": "PermissionError: /etc/silvasonic"}),
            },
        )
        assert "1" in rendered_check
        assert "PermissionError" in rendered_check

    def test_c7_start_stack_masks_gateway_login_in_success_and_failure_output(self) -> None:
        """C7: Start the stack sets no_log and masks Gateway login lines in every printed result."""
        tasks = _load_play()["tasks"]
        start_task = _find_leaf_task(tasks, "Start the stack")
        fail_task = _find_leaf_task(
            tasks, "Fail if starting the stack failed (with gateway login masked)"
        )
        report_task = _find_leaf_task(
            tasks, "Report stack start output (with gateway login masked)"
        )

        assert start_task.get("no_log") is True
        assert start_task.get("register") == "silvasonic_start"
        assert start_task.get("failed_when") is False

        secret_user = "benchadmin"
        secret_pass = "InventedPass_9f8a7b6c"
        sample_stdout = (
            "Starting Silvasonic services...\n"
            f"Gateway login: {secret_user} / {secret_pass}\n"
            "All services healthy.\n"
        )
        sample_stderr = f"note: Gateway login: {secret_user} / {secret_pass}\ncontainer error: boom"

        # 1. Success report masks the Gateway login line completely.
        rendered_ok = _render_str(
            str(report_task["ansible.builtin.debug"]["msg"]),
            silvasonic_start={"rc": 0, "stdout": sample_stdout, "stderr": ""},
        )
        assert secret_pass not in rendered_ok
        assert secret_user not in rendered_ok
        assert "Gateway login: <hidden>" in rendered_ok
        assert "All services healthy." in rendered_ok

        # 2. Failure message stays diagnosable while masking Gateway login in stdout/stderr.
        rendered_fail = _render_str(
            str(fail_task["ansible.builtin.fail"]["msg"]),
            silvasonic_start={"rc": 1, "stdout": sample_stdout, "stderr": sample_stderr},
        )
        assert secret_pass not in rendered_fail
        assert secret_user not in rendered_fail
        assert "Gateway login: <hidden>" in rendered_fail
        assert "container error: boom" in rendered_fail
        assert "exit code 1" in rendered_fail


@pytest.mark.unit
class TestR7EndOfPlayNativeRecorderSummary:
    """R7: end-of-play summary reports native Recorder units and status.json state."""

    def test_summary_script_formats_recording_standby_missing_and_refuses_symlinks(
        self, tmp_path: Path
    ) -> None:
        tasks = _load_play()["tasks"]
        proof_task = _find_leaf_task(
            tasks,
            "Activate native Recorder units and prove plugged USB microphones are recording",
        )
        argv = proof_task["ansible.builtin.command"]["argv"]
        script = argv[argv.index("-c") + 1]

        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()

        # 1. Active recording unit
        rec_dir = runtime_dir / _INVENTED_ID_1
        rec_dir.mkdir()
        (rec_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": _INVENTED_ID_1,
                    "version": _RELEASE_A,
                    "timestamp": 1700000000.0,
                    "recorder": {
                        "state": "recording",
                        "config_revision": 3,
                        "segments_promoted": 42,
                    },
                }
            ),
            encoding="utf-8",
        )

        # 2. Active standby unit with reason
        standby_dir = runtime_dir / _INVENTED_ID_2
        standby_dir.mkdir()
        (standby_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": _INVENTED_ID_2,
                    "version": _RELEASE_A,
                    "timestamp": 1700000000.0,
                    "recorder": {
                        "state": "standby",
                        "reason": "no_config",
                    },
                }
            ),
            encoding="utf-8",
        )

        # 3. Active unit whose status.json is a symlink (must be refused via O_NOFOLLOW)
        sym_dir = runtime_dir / _INVENTED_ID_3
        sym_dir.mkdir()
        secret_file = tmp_path / "outside.json"
        secret_file.write_text('{"recorder": {"state": "recording"}}', encoding="utf-8")
        (sym_dir / "status.json").symlink_to(secret_file)

        # 4. Non-recorder service status under /run/silvasonic (must be ignored)
        api_dir = runtime_dir / "api"
        api_dir.mkdir()
        (api_dir / "status.json").write_text(
            json.dumps({"contract_version": 1, "service": "api", "timestamp": 1700000000.0}),
            encoding="utf-8",
        )

        sound_dir = TestC2RecordingProof._make_sysfs_sound_tree(
            tmp_path, [(1, True, True), (2, True, True), (3, True, True)]
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            "#!/bin/sh\n"
            'case "$3" in\n'
            f'  /class/sound/card1) echo "SILVASONIC_DEVICE_ID={_INVENTED_ID_1}" ;;\n'
            f'  /class/sound/card2) echo "SILVASONIC_DEVICE_ID={_INVENTED_ID_2}" ;;\n'
            f'  /class/sound/card3) echo "SILVASONIC_DEVICE_ID={_INVENTED_ID_3}" ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
        )
        _write_fake_tool(fake_bin, "udevadm", "#!/bin/sh\nexit 0\n")
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  is-active) echo active; exit 0 ;;\n"
            "  list-units)\n"
            f"    echo 'silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1'\n"
            f"    echo 'silvasonic-recorder@{_INVENTED_ID_2}.service loaded active running R2'\n"
            f"    echo 'silvasonic-recorder@{_INVENTED_ID_3}.service loaded active running R3'\n"
            "    exit 0 ;;\n"
            "  *) exit 0 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.04",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        lines = res["summary_lines"]
        assert len(lines) == 3
        assert (
            f"silvasonic-recorder@{_INVENTED_ID_2}.service  active  standby (no_config)"
            "  already active" == lines[0]
        )
        assert (
            f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  "
            f"recording (version={_RELEASE_A}, rev=3, segments=42)  already active" == lines[1]
        )
        assert lines[2].startswith(
            f"silvasonic-recorder@{_INVENTED_ID_3}.service  active  status unavailable ("
        )
        assert lines[2].endswith("  already active")
        assert "api" not in "\n".join(lines)
        # Ensure stat import is exercised for regular-file check coverage.
        assert stat.S_ISREG((rec_dir / "status.json").stat().st_mode)


@pytest.mark.unit
class TestC2RecordingProof:
    """C2: activate and prove native Recorders record before removing retired images."""

    @staticmethod
    def _make_sysfs_sound_tree(
        tmp_path: Path,
        cards: list[tuple[int, bool, bool]],
    ) -> Path:
        """Build a fake ``/sys/class/sound`` tree.

        Each tuple is ``(card_num, is_usb, has_capture)``.
        """
        sys_root = tmp_path / "sys"
        sound_dir = sys_root / "class" / "sound"
        sound_dir.mkdir(parents=True)
        usb_subsys = sys_root / "bus" / "usb"
        usb_subsys.mkdir(parents=True)
        platform_subsys = sys_root / "bus" / "platform"
        platform_subsys.mkdir(parents=True)

        for card_num, is_usb, has_capture in cards:
            if is_usb:
                usb_dev = sys_root / "devices" / "pci0" / "usb1" / f"1-{card_num}"
                card_real = usb_dev / f"1-{card_num}:1.0" / "sound" / f"card{card_num}"
                card_real.mkdir(parents=True)
                (usb_dev / "subsystem").symlink_to(usb_subsys)
                (usb_dev / "uevent").write_text("DEVTYPE=usb_device\n", encoding="utf-8")
            else:
                plat_dev = sys_root / "devices" / "platform" / f"hdmi{card_num}"
                card_real = plat_dev / "sound" / f"card{card_num}"
                card_real.mkdir(parents=True)
                (plat_dev / "subsystem").symlink_to(platform_subsys)
                (plat_dev / "uevent").write_text("DRIVER=vc4-hdmi\n", encoding="utf-8")

            (sound_dir / f"card{card_num}").symlink_to(card_real)
            if has_capture:
                pcm_real = card_real / f"pcmC{card_num}D0c"
                pcm_real.mkdir()
                (sound_dir / f"pcmC{card_num}D0c").symlink_to(pcm_real)
            else:
                pcm_play = card_real / f"pcmC{card_num}D0p"
                pcm_play.mkdir()
                (sound_dir / f"pcmC{card_num}D0p").symlink_to(pcm_play)

        return sound_dir

    @staticmethod
    def _proof_script_and_tasks() -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        play = _load_play()
        tasks = play["tasks"]
        proof_task = _find_leaf_task(
            tasks,
            "Activate native Recorder units and prove plugged USB microphones are recording",
        )
        fail_task = _find_leaf_task(
            tasks, "Fail if any plugged USB capture microphone is not recording"
        )
        warn_task = _find_leaf_task(
            tasks, "Warn when a plugged USB capture microphone is not recording (bench mode)"
        )
        argv = proof_task["ansible.builtin.command"]["argv"]
        c_idx = argv.index("-c")
        return argv[c_idx + 1], proof_task, fail_task, warn_task

    @staticmethod
    def _when_matches(task: dict[str, Any], ctx: dict[str, Any]) -> bool:
        when = task.get("when", [])
        clauses = [when] if isinstance(when, str) else list(when)
        return all(bool(_eval_expr(str(expr), **ctx)) for expr in clauses)

    def test_c2_proof_order_defaults_and_header_docs(self) -> None:
        play = _load_play()
        play_vars = play["vars"]
        tasks = play["tasks"]

        assert play_vars.get("silvasonic_recorder_proof_seconds") == 120
        assert play_vars.get("silvasonic_require_recording") is True

        header = "\n".join(_PLAYBOOK.read_text(encoding="utf-8").splitlines()[:80])
        assert "-e silvasonic_require_recording=false" in header
        assert "silvasonic_recorder_proof_seconds" in header
        assert "standby (no_config)" in header
        assert "switched off" in header

        start_idx, _ = _find_top_task(tasks, "Start the stack")
        boot_idx, _ = _find_top_task(tasks, "Enable the unit that starts the stack at boot")
        proof_idx, proof_block = _find_top_task(
            tasks,
            "Activate and prove native Recorder units for plugged USB microphones",
        )
        rmi_idx, rmi_block = _find_top_task(
            tasks, "Remove retired FFmpeg Recorder images after the new stack is up"
        )
        show_idx, show_task = _find_top_task(tasks, "Show the native Recorders")
        udev_assert_idx, udev_assert_task = _find_top_task(
            tasks, "Refuse when udev does not start every plugged native Recorder"
        )

        assert start_idx < boot_idx < proof_idx < rmi_idx < show_idx < udev_assert_idx
        assert udev_assert_idx == len(tasks) - 1
        assert proof_block.get("when") == "silvasonic_has_native_recorder | bool"
        assert rmi_block.get("when") == "silvasonic_retires_ffmpeg_recorder | bool"
        assert "ansible.builtin.assert" in udev_assert_task

        # R7 summary shows proven state directly — no separate 5-second snapshot reader.
        top_names = [t.get("name") for t in tasks]
        assert "Read the native Recorder units and status files" not in top_names
        assert "silvasonic_recorder_proof_result.summary_lines" in str(
            show_task["ansible.builtin.debug"]["msg"]
        )

    def test_c2_trigger_noop_falls_back_to_systemctl_start_and_succeeds(
        self, tmp_path: Path
    ) -> None:
        script, proof_task, fail_task, warn_task = self._proof_script_and_tasks()
        # card0: non-USB HDMI capture; card1: USB playback-only; card2: USB capture (trigger no-op).
        sound_dir = self._make_sysfs_sound_tree(
            tmp_path,
            [(0, False, True), (1, True, False), (2, True, True)],
        )
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()
        state_file = tmp_path / "unit_active"
        calls_log = tmp_path / "calls.log"

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            "#!/bin/sh\n"
            'if [ "$1" = "udev-identify" ] && [ "$3" = "/class/sound/card2" ]; then\n'
            f'  echo "SILVASONIC_DEVICE_ID={_INVENTED_ID_1}"\n'
            "  exit 0\n"
            "fi\n"
            'echo "unexpected card $3" >&2\n'
            "exit 2\n",
        )
        udev_wants_flag = tmp_path / "udev_has_want"
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "info" ]; then\n'
            f'  if [ -f "{udev_wants_flag}" ]; then\n'
            "    echo 'SOUND_INITIALIZED=1'\n"
            "    echo 'ID_BUS=usb'\n"
            f"    echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "    echo 'TAGS=:seat:systemd:'\n"
            "    echo 'CURRENT_TAGS=:seat:systemd:'\n"
            "  else\n"
            "    echo 'SOUND_INITIALIZED=1'\n"
            "    echo 'ID_BUS=usb'\n"
            "    echo 'TAGS=:seat:'\n"
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            # Deliberately a no-op on trigger: does NOT activate the unit.
            "exit 0\n",
        )
        rec_status = runtime_dir / _INVENTED_ID_1 / "status.json"
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 2,
                    "segments_promoted": 5,
                },
            },
            separators=(",", ":"),
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{state_file}" ]; then echo active; exit 0; fi\n'
            "    echo inactive; exit 3 ;;\n"
            "  start)\n"
            f'    if [ "$2" = "silvasonic-recorder@{_INVENTED_ID_1}.service" ]; then\n'
            f'      touch "{state_file}"\n'
            f'      mkdir -p "{rec_status.parent}"\n'
            f"      printf '%s' '{rec_payload}' > \"{rec_status}\"\n"
            "      exit 0\n"
            "    fi\n"
            "    exit 1 ;;\n"
            "  list-units)\n"
            f'    if [ -f "{state_file}" ]; then echo "{unit_line}"; fi\n'
            "    exit 0 ;;\n"
            "esac\n",
        )

        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "1.0",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is True
        assert res["failures"] == []
        assert len(res["cards"]) == 1
        assert res["cards"][0]["triggered"] is True
        assert res["cards"][0]["started_directly"] is True
        assert res["cards"][0]["start_path"] == "direct"
        assert res["cards"][0]["udev_wants"] is False
        assert any(
            f"silvasonic-recorder@{_INVENTED_ID_1}.service  active  recording "
            f"(version={_RELEASE_A}, rev=2, segments=5)  started directly" in line
            for line in res["summary_lines"]
        )
        logged = calls_log.read_text(encoding="utf-8")
        assert (
            "udevadm trigger --subsystem-match=sound --sysname-match=card2 --action=change --settle"
            in logged
        )
        assert f"udevadm info --query=property --path={sound_dir / 'card2'}" in logged
        assert f"systemctl start silvasonic-recorder@{_INVENTED_ID_1}.service" in logged

        # Second run while already active+recording: changed=False, no systemctl start,
        # still triggers change + queries udevadm info to prove the udev database.
        udev_wants_flag.write_text("1", encoding="utf-8")
        calls_log.write_text("", encoding="utf-8")
        proc2 = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "1.0",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res2 = json.loads(proc2.stdout)
        assert res2["ok"] is True
        assert res2["changed"] is False
        assert res2["cards"][0]["triggered"] is True
        assert res2["cards"][0]["start_path"] == "already_active"
        assert res2["cards"][0]["udev_wants"] is True
        assert any("already active" in line for line in res2["summary_lines"])
        logged2 = calls_log.read_text(encoding="utf-8")
        assert (
            "udevadm trigger --subsystem-match=sound --sysname-match=card2 --action=change --settle"
            in logged2
        )
        assert f"udevadm info --query=property --path={sound_dir / 'card2'}" in logged2
        assert "systemctl start" not in logged2

        ctx_ok = {
            "ansible_check_mode": False,
            "silvasonic_require_recording": True,
            "silvasonic_recorder_proof_result": res,
        }
        assert self._when_matches(fail_task, ctx_ok) is False
        assert self._when_matches(warn_task, ctx_ok) is False
        assert proof_task.get("become") is True

    def test_c2_standby_no_config_whole_window_fails_with_per_card_line_and_bench_switch_warns(
        self, tmp_path: Path
    ) -> None:
        script, _proof_task, fail_task, warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(1, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        inst_dir = runtime_dir / _INVENTED_ID_1
        inst_dir.mkdir(parents=True)
        (inst_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": _INVENTED_ID_1,
                    "version": _RELEASE_A,
                    "timestamp": 1700000000.0,
                    "recorder": {"state": "standby", "reason": "no_config"},
                }
            ),
            encoding="utf-8",
        )

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        _write_fake_tool(fake_bin, "udevadm", "#!/bin/sh\nexit 0\n")
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  is-active) echo active; exit 0 ;;\n"
            f"  list-units) echo '{unit_line}'; exit 0 ;;\n"
            "  *) exit 0 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.08",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is False
        assert len(res["failures"]) == 1
        line = res["failures"][0]
        assert "active" in line
        assert "standby" in line
        assert "no_config" in line
        assert f"This station is not recording on {_INVENTED_ID_1}." in line

        # Default (silvasonic_require_recording=True): fail task triggers, warn task skipped.
        ctx_strict = {
            "ansible_check_mode": False,
            "silvasonic_require_recording": True,
            "silvasonic_recorder_proof_result": res,
        }
        assert self._when_matches(fail_task, ctx_strict) is True
        assert self._when_matches(warn_task, ctx_strict) is False
        fail_msg = _render_str(str(fail_task["ansible.builtin.fail"]["msg"]), **ctx_strict)
        assert f"This station is not recording on {_INVENTED_ID_1}." in fail_msg
        assert "-e silvasonic_require_recording=false" in fail_msg
        assert "standby (no_config)" in fail_msg
        assert "switched off" in fail_msg

        # Bench switch off (silvasonic_require_recording=False): green with warning.
        ctx_bench = {
            "ansible_check_mode": False,
            "silvasonic_require_recording": False,
            "silvasonic_recorder_proof_result": res,
        }
        assert self._when_matches(fail_task, ctx_bench) is False
        assert self._when_matches(warn_task, ctx_bench) is True
        warn_msg = _eval_expr(str(warn_task["ansible.builtin.debug"]["msg"]), **ctx_bench)
        assert any("WARNING" in part for part in warn_msg)
        assert any(
            f"This station is not recording on {_INVENTED_ID_1}." in part for part in warn_msg
        )

    def test_c2_refused_usb_capture_card_fails_with_card_number_and_reason(
        self, tmp_path: Path
    ) -> None:
        script, _proof_task, fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(3, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            "#!/bin/sh\necho 'missing USB vendor/product IDs' >&2\nexit 2\n",
        )
        _write_fake_tool(fake_bin, "udevadm", "#!/bin/sh\nexit 0\n")
        _write_fake_tool(fake_bin, "systemctl", "#!/bin/sh\nexit 0\n")
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.05",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is False
        assert len(res["refused"]) == 1
        assert res["refused"][0]["card"] == "card3"
        assert "missing USB vendor/product IDs" in res["refused"][0]["reason"]
        assert len(res["failures"]) == 1
        assert "card3" in res["failures"][0]
        assert "missing USB vendor/product IDs" in res["failures"][0]

        ctx = {
            "ansible_check_mode": False,
            "silvasonic_require_recording": True,
            "silvasonic_recorder_proof_result": res,
        }
        assert self._when_matches(fail_task, ctx) is True

    def test_c2_no_usb_capture_card_is_green_with_plain_summary_line(self, tmp_path: Path) -> None:
        script, _proof_task, fail_task, warn_task = self._proof_script_and_tasks()
        # Only a non-USB HDMI card and a USB playback-only DAC: zero USB capture microphones.
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, False, True), (1, True, False)])
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(fake_bin, "silvasonic-recorder", "#!/bin/sh\nexit 2\n")
        _write_fake_tool(fake_bin, "udevadm", "#!/bin/sh\nexit 0\n")
        _write_fake_tool(fake_bin, "systemctl", "#!/bin/sh\nexit 0\n")
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.05",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["no_cards"] is True
        assert res["failures"] == []
        assert len(res["summary_lines"]) == 1
        summary_line = res["summary_lines"][0].lower()
        assert "microphone" in summary_line
        assert "nothing" in summary_line
        assert "record" in summary_line

        ctx = {
            "ansible_check_mode": False,
            "silvasonic_require_recording": True,
            "silvasonic_recorder_proof_result": res,
        }
        assert self._when_matches(fail_task, ctx) is False
        assert self._when_matches(warn_task, ctx) is False

    @staticmethod
    def _extract_parse_udev_wants() -> Any:
        """Extract the pure ``_parse_udev_wants`` function verbatim from ``station.yml``."""
        script, _proof_task, _fail_task, _warn_task = TestC2RecordingProof._proof_script_and_tasks()
        tree = ast.parse(script)
        fn_nodes: list[ast.stmt] = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_parse_udev_wants"
        ]
        assert len(fn_nodes) == 1, (
            "Expected pure top-level function _parse_udev_wants in station.yml proof script"
        )
        mod = ast.Module(body=fn_nodes, type_ignores=[])
        ns: dict[str, Any] = {}
        exec(compile(mod, "<station.yml:_parse_udev_wants>", "exec"), ns)
        return ns["_parse_udev_wants"]

    def test_r5_parse_udev_wants_pure_function_cases(self) -> None:
        parse_udev_wants = self._extract_parse_udev_wants()
        unit = f"silvasonic-recorder@{_INVENTED_ID_1}.service"
        other_unit = f"silvasonic-recorder@{_INVENTED_ID_2}.service"

        # 1. Want present (both TAGS and CURRENT_TAGS, TAGS only, CURRENT_TAGS only).
        assert parse_udev_wants(
            f"SOUND_INITIALIZED=1\nSYSTEMD_WANTS={unit}\nTAGS=:seat:systemd:\n"
            "CURRENT_TAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        ) == (True, None)
        assert parse_udev_wants(
            f"SYSTEMD_WANTS={unit}\nTAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        ) == (True, None)
        assert parse_udev_wants(
            f"SYSTEMD_WANTS={unit}\nCURRENT_TAGS=:systemd:\n",
            "",
            0,
            unit,
        ) == (True, None)

        # 2. Want absent.
        ok, err = parse_udev_wants(
            "SOUND_INITIALIZED=1\nID_BUS=usb\nTAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        )
        assert ok is False
        assert err is not None and "SYSTEMD_WANTS" in err

        # 3. Another instance's want present (plus substring mismatch).
        ok_other, err_other = parse_udev_wants(
            f"SYSTEMD_WANTS={other_unit}\nTAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        )
        assert ok_other is False
        assert err_other is not None and "SYSTEMD_WANTS" in err_other

        ok_sub, _ = parse_udev_wants(
            f"SYSTEMD_WANTS={unit}.extra\nTAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        )
        assert ok_sub is False

        # 4. Several wants in one value.
        assert parse_udev_wants(
            f"SYSTEMD_WANTS=alsa-state.service {unit} extra.target\nTAGS=:seat:systemd:\n",
            "",
            0,
            unit,
        ) == (True, None)

        # 5. Tag missing (including substring trap :systemd-other:).
        ok_tag, err_tag = parse_udev_wants(
            f"SYSTEMD_WANTS={unit}\nTAGS=:seat:\nCURRENT_TAGS=:seat:\n",
            "",
            0,
            unit,
        )
        assert ok_tag is False
        assert err_tag is not None and "systemd tag" in err_tag

        ok_tag_none, _ = parse_udev_wants(f"SYSTEMD_WANTS={unit}\n", "", 0, unit)
        assert ok_tag_none is False

        ok_tag_sub, _ = parse_udev_wants(
            f"SYSTEMD_WANTS={unit}\nTAGS=:seat:systemd-other:\n", "", 0, unit
        )
        assert ok_tag_sub is False

        # 6. Empty output.
        ok_empty, err_empty = parse_udev_wants("", "", 0, unit)
        assert ok_empty is False
        assert err_empty is not None and "empty" in err_empty.lower()

        ok_ws, _ = parse_udev_wants("   \n\t\n", "", 0, unit)
        assert ok_ws is False

        # 7. Non-zero exit keeps the first 300 characters of stderr (even if stdout had data).
        head_300 = "E" * 290 + "0123456789"
        assert len(head_300) == 300
        long_stderr = head_300 + "TAIL_MUST_BE_TRUNCATED"
        ok_rc, err_rc = parse_udev_wants(
            f"SYSTEMD_WANTS={unit}\nTAGS=:seat:systemd:\n",
            long_stderr,
            4,
            unit,
        )
        assert ok_rc is False
        assert err_rc is not None
        assert "exit 4" in err_rc
        assert head_300 in err_rc
        assert "TAIL_MUST_BE_TRUNCATED" not in err_rc

        ok_rc_empty_err, err_rc_empty = parse_udev_wants("", "", 2, unit)
        assert ok_rc_empty_err is False
        assert err_rc_empty is not None and "exit 2" in err_rc_empty

    def test_r5_udev_trigger_activates_unit_reports_udev_path_without_systemctl_start(
        self, tmp_path: Path
    ) -> None:
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()
        state_file = tmp_path / "unit_active"
        calls_log = tmp_path / "calls.log"
        rec_status = runtime_dir / _INVENTED_ID_1 / "status.json"
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 1,
                    "segments_promoted": 4,
                },
            },
            separators=(",", ":"),
        )

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "trigger" ]; then\n'
            f'  touch "{state_file}"\n'
            f'  mkdir -p "{rec_status.parent}"\n'
            f"  printf '%s' '{rec_payload}' > \"{rec_status}\"\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "info" ]; then\n'
            "  echo 'SOUND_INITIALIZED=1'\n"
            f"  echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "  echo 'TAGS=:seat:systemd:'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{state_file}" ]; then echo active; exit 0; fi\n'
            "    echo inactive; exit 3 ;;\n"
            "  list-units)\n"
            f'    if [ -f "{state_file}" ]; then echo "{unit_line}"; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )

        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "1.0",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is True
        assert len(res["cards"]) == 1
        card = res["cards"][0]
        assert card["start_path"] == "udev"
        assert card["triggered"] is True
        assert card["started_directly"] is False
        assert card["udev_wants"] is True
        assert card["udev_wants_error"] is None
        assert "started by udev" in card["summary_line"]
        assert any("started by udev" in line for line in res["summary_lines"])
        logged = calls_log.read_text(encoding="utf-8")
        assert "systemctl start" not in logged
        assert (
            "udevadm trigger --subsystem-match=sound --sysname-match=card0 --action=change --settle"
            in logged
        )
        assert f"udevadm info --query=property --path={sound_dir / 'card0'}" in logged

    def test_r5_already_active_with_dead_udev_rule_or_info_error_reports_udev_wants_false(
        self, tmp_path: Path
    ) -> None:
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(1, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        inst_dir = runtime_dir / _INVENTED_ID_1
        inst_dir.mkdir(parents=True)
        (inst_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": _INVENTED_ID_1,
                    "version": _RELEASE_A,
                    "timestamp": 1700000000.0,
                    "recorder": {
                        "state": "recording",
                        "config_revision": 1,
                        "segments_promoted": 10,
                    },
                }
            ),
            encoding="utf-8",
        )
        calls_log = tmp_path / "calls.log"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        err_prefix = "Z" * 300
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "info" ]; then\n'
            f'  printf "%s" "{err_prefix}EXTRA_BEYOND_300" >&2\n'
            "  exit 4\n"
            "fi\n"
            "exit 0\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active) echo active; exit 0 ;;\n"
            f"  list-units) echo '{unit_line}'; exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.5",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        # Recording proof stays ok so retired-image cleanup and summary run before R5.4 fails.
        assert res["ok"] is True
        assert res["changed"] is False
        card = res["cards"][0]
        assert card["triggered"] is True
        assert card["start_path"] == "already_active"
        assert card["udev_wants"] is False
        assert card["udev_wants_error"] is not None
        assert err_prefix in card["udev_wants_error"]
        assert "EXTRA_BEYOND_300" not in card["udev_wants_error"]
        assert "already active" in card["summary_line"]
        logged = calls_log.read_text(encoding="utf-8")
        assert (
            "udevadm trigger --subsystem-match=sound --sysname-match=card1 --action=change --settle"
            in logged
        )
        assert f"udevadm info --query=property --path={sound_dir / 'card1'}" in logged
        assert "systemctl start" not in logged

    def test_d1_direct_start_with_udev_wants_true_reports_boot_and_replug_summary(
        self, tmp_path: Path
    ) -> None:
        """D1: already-plugged card with want present and stopped unit starts directly cleanly."""
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()
        state_file = tmp_path / "unit_active"
        calls_log = tmp_path / "calls.log"
        rec_status = runtime_dir / _INVENTED_ID_1 / "status.json"
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 1,
                    "segments_promoted": 2,
                },
            },
            separators=(",", ":"),
        )

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "info" ]; then\n'
            "  echo 'SOUND_INITIALIZED=1'\n"
            f"  echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "  echo 'TAGS=:seat:systemd:'\n"
            "  exit 0\n"
            "fi\n"
            # Change trigger on an already-active device unit does not re-start a stopped unit.
            "exit 0\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{state_file}" ]; then echo active; exit 0; fi\n'
            "    echo inactive; exit 3 ;;\n"
            "  start)\n"
            f'    touch "{state_file}"\n'
            f'    mkdir -p "{rec_status.parent}"\n'
            f"    printf '%s' '{rec_payload}' > \"{rec_status}\"\n"
            "    exit 0 ;;\n"
            "  list-units)\n"
            f'    if [ -f "{state_file}" ]; then echo "{unit_line}"; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.12",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is True
        assert len(res["cards"]) == 1
        card = res["cards"][0]
        assert card["triggered"] is True
        assert card["started_directly"] is True
        assert card["start_path"] == "direct"
        assert card["udev_wants"] is True
        assert card["udev_wants_error"] is None
        expected_phrase = (
            "started directly by the play; the udev database holds the want, "
            "so a boot or a replug starts it"
        )
        assert expected_phrase in card["summary_line"]
        assert any(expected_phrase in line for line in res["summary_lines"])
        logged = calls_log.read_text(encoding="utf-8")
        assert f"systemctl start silvasonic-recorder@{_INVENTED_ID_1}.service" in logged

    def test_l2_grace_poll_waits_for_third_is_active_call_after_trigger(
        self, tmp_path: Path
    ) -> None:
        """L2: grace poll catches udev activation on the 3rd is-active call after trigger."""
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        runtime_dir.mkdir()
        triggered_marker = tmp_path / "triggered"
        after_trigger_count = tmp_path / "after_trigger_is_active.count"
        started_marker = tmp_path / "started_directly"
        calls_log = tmp_path / "calls.log"
        rec_status = runtime_dir / _INVENTED_ID_1 / "status.json"
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 1,
                    "segments_promoted": 1,
                },
            },
            separators=(",", ":"),
        )

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "trigger" ]; then\n'
            f'  touch "{triggered_marker}"\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "info" ]; then\n'
            "  echo 'SOUND_INITIALIZED=1'\n"
            f"  echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "  echo 'TAGS=:seat:systemd:'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{started_marker}" ]; then echo active; exit 0; fi\n'
            f'    if [ ! -f "{triggered_marker}" ]; then echo inactive; exit 3; fi\n'
            "    n=0\n"
            f'    if [ -f "{after_trigger_count}" ]; then n=$(cat "{after_trigger_count}"); fi\n'
            "    n=$((n + 1))\n"
            f'    echo "$n" > "{after_trigger_count}"\n'
            '    if [ "$n" -ge 3 ]; then\n'
            f'      mkdir -p "{rec_status.parent}"\n'
            f"      printf '%s' '{rec_payload}' > \"{rec_status}\"\n"
            "      echo active; exit 0\n"
            "    fi\n"
            "    echo inactive; exit 3 ;;\n"
            "  start)\n"
            f'    touch "{started_marker}"\n'
            f'    mkdir -p "{rec_status.parent}"\n'
            f"    printf '%s' '{rec_payload}' > \"{rec_status}\"\n"
            "    exit 0 ;;\n"
            "  list-units)\n"
            f'    echo "{unit_line}"; exit 0 ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "1.0",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is True
        assert len(res["cards"]) == 1
        card = res["cards"][0]
        assert card["triggered"] is True
        assert card["started_directly"] is False
        assert card["start_path"] == "udev"
        assert card["udev_wants"] is True
        assert int(after_trigger_count.read_text(encoding="utf-8").strip()) >= 3
        logged = calls_log.read_text(encoding="utf-8")
        assert "systemctl start" not in logged

    def test_l1_failed_change_trigger_sets_udev_wants_false_and_records_exit_code(
        self, tmp_path: Path
    ) -> None:
        """Review L1: non-zero udevadm trigger must not trust stale udevadm info output."""
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        inst_dir = runtime_dir / _INVENTED_ID_1
        inst_dir.mkdir(parents=True)
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 1,
                    "segments_promoted": 7,
                },
            },
            separators=(",", ":"),
        )
        (inst_dir / "status.json").write_text(rec_payload, encoding="utf-8")

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        err_prefix = "T" * 300
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            'if [ "$1" = "trigger" ]; then\n'
            f'  printf "%s" "{err_prefix}EXTRA_TRIGGER_TAIL" >&2\n'
            "  exit 1\n"
            "fi\n"
            # Stale database entry from an earlier working rule — must NOT pass as proof.
            'if [ "$1" = "info" ]; then\n'
            "  echo 'SOUND_INITIALIZED=1'\n"
            f"  echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "  echo 'TAGS=:seat:systemd:'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  is-active) echo active; exit 0 ;;\n"
            f"  list-units) echo '{unit_line}'; exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        # 1. Already-active unit: trigger fails -> triggered=False, udev_wants=False, stderr[:300].
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.5",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is False
        card = res["cards"][0]
        assert card["start_path"] == "already_active"
        assert card["triggered"] is False
        assert card["udev_wants"] is False
        assert card["udev_wants_error"] is not None
        assert "udevadm trigger exit 1" in card["udev_wants_error"]
        assert err_prefix in card["udev_wants_error"]
        assert "EXTRA_TRIGGER_TAIL" not in card["udev_wants_error"]

        # 2. Inactive unit: trigger fails with empty stderr -> direct start, udev_wants=False,
        # and summary must NOT claim the udev database holds the want.
        state_file = tmp_path / "inactive_started"
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            'if [ "$1" = "trigger" ]; then exit 2; fi\n'
            'if [ "$1" = "info" ]; then\n'
            f"  echo 'SYSTEMD_WANTS=silvasonic-recorder@{_INVENTED_ID_1}.service'\n"
            "  echo 'TAGS=:seat:systemd:'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
        )
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{state_file}" ]; then echo active; exit 0; fi\n'
            "    echo inactive; exit 3 ;;\n"
            "  start)\n"
            f'    touch "{state_file}"\n'
            "    exit 0 ;;\n"
            "  list-units)\n"
            f'    if [ -f "{state_file}" ]; then echo "{unit_line}"; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        proc2 = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.5",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res2 = json.loads(proc2.stdout)
        assert res2["ok"] is True
        assert res2["changed"] is True
        card2 = res2["cards"][0]
        assert card2["start_path"] == "direct"
        assert card2["triggered"] is False
        assert card2["started_directly"] is True
        assert card2["udev_wants"] is False
        assert card2["udev_wants_error"] == "udevadm trigger exit 2"
        assert "udev database holds the want" not in card2["summary_line"]
        assert "started directly (systemctl fallback)" in card2["summary_line"]

    def test_review2_l1_failed_trigger_with_external_start_not_reported_as_udev(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L1: a failed trigger must never be labeled start_path='udev'."""
        script, _proof_task, _fail_task, _warn_task = self._proof_script_and_tasks()
        sound_dir = self._make_sysfs_sound_tree(tmp_path, [(0, True, True)])
        runtime_dir = tmp_path / "run_silvasonic"
        inst_dir = runtime_dir / _INVENTED_ID_1
        inst_dir.mkdir(parents=True)
        rec_payload = json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": _INVENTED_ID_1,
                "version": _RELEASE_A,
                "timestamp": 1700000000.0,
                "recorder": {
                    "state": "recording",
                    "config_revision": 1,
                    "segments_promoted": 3,
                },
            },
            separators=(",", ":"),
        )
        (inst_dir / "status.json").write_text(rec_payload, encoding="utf-8")

        external_started = tmp_path / "external_started"
        calls_log = tmp_path / "calls.log"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_recorder = _write_fake_tool(
            fake_bin,
            "silvasonic-recorder",
            f"#!/bin/sh\necho 'SILVASONIC_DEVICE_ID={_INVENTED_ID_1}'\n",
        )
        # Trigger exits non-zero, and an external actor starts the unit concurrently.
        _write_fake_tool(
            fake_bin,
            "udevadm",
            "#!/bin/sh\n"
            f'echo "udevadm $*" >> "{calls_log}"\n'
            'if [ "$1" = "trigger" ]; then\n'
            f'  touch "{external_started}"\n'
            '  printf "trigger failed" >&2\n'
            "  exit 1\n"
            "fi\n"
            "exit 1\n",
        )
        unit_line = f"silvasonic-recorder@{_INVENTED_ID_1}.service loaded active running R1"
        _write_fake_tool(
            fake_bin,
            "systemctl",
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{calls_log}"\n'
            'case "$1" in\n'
            "  is-active)\n"
            f'    if [ -f "{external_started}" ]; then echo active; exit 0; fi\n'
            "    echo inactive; exit 3 ;;\n"
            "  start)\n"
            f'    touch "{external_started}"\n'
            "    exit 0 ;;\n"
            "  list-units)\n"
            f'    if [ -f "{external_started}" ]; then echo "{unit_line}"; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
        )
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(runtime_dir),
                "0.5",
                str(fake_recorder),
                str(sound_dir),
                "0.02",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        res = json.loads(proc.stdout)
        assert res["ok"] is True
        assert res["changed"] is True
        assert len(res["cards"]) == 1
        card = res["cards"][0]
        assert card["triggered"] is False
        assert card["udev_wants"] is False
        assert card["udev_wants_error"] == "udevadm trigger exit 1: trigger failed"
        assert card["start_path"] != "udev"
        assert card["start_path"] == "direct"
        assert card["started_directly"] is True
        assert "started by udev" not in card["summary_line"]
        assert "started directly (systemctl fallback)" in card["summary_line"]
        assert not any("started by udev" in line for line in res["summary_lines"])
        logged = calls_log.read_text(encoding="utf-8")
        assert "udevadm info" not in logged


@pytest.mark.unit
class TestR12RunbookExecutableCommands:
    """Machine-checkable execution of runbook commands in ``deploy/native/README.md``."""

    def test_l1_runbook_status_json_oneliners_tolerate_non_recorder_status_files(
        self, tmp_path: Path
    ) -> None:
        """L1: every status.json python3 one-liner tolerates api/controller status files."""
        readme = _NATIVE_README.read_text(encoding="utf-8")
        snippets = re.findall(
            r"python3 -c '([^'\n]+/run/silvasonic/\*/status\.json[^'\n]*)'", readme
        )
        assert len(snippets) >= 3, f"Expected >= 3 status.json one-liners, found {len(snippets)}"

        rt = tmp_path / "run_silvasonic"
        (rt / "api").mkdir(parents=True)
        (rt / "api" / "status.json").write_text(
            json.dumps({"service": "api", "contract_version": 1, "meta": None}),
            encoding="utf-8",
        )
        (rt / "controller").mkdir(parents=True)
        (rt / "controller" / "status.json").write_text(
            json.dumps({"service": "controller", "contract_version": 1, "meta": {}}),
            encoding="utf-8",
        )
        (rt / _INVENTED_ID_1).mkdir(parents=True)
        (rt / _INVENTED_ID_1 / "status.json").write_text(
            (
                _ROOT
                / "contracts"
                / "service-status"
                / "examples"
                / "valid_recorder_rust_recording.json"
            ).read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        for code in snippets:
            rewritten = code.replace("/run/silvasonic", str(rt))
            proc = subprocess.run(
                [sys.executable, "-c", rewritten],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"Runbook snippet failed:\n{code}\nstderr:\n{proc.stderr}"
            assert _INVENTED_ID_1 in proc.stdout, (
                f"Runbook snippet produced no output for Recorder:\n{code}\nstdout:\n{proc.stdout}"
            )
            assert "api/status.json" not in proc.stdout
            assert "controller/status.json" not in proc.stdout

    def test_l2_runbook_24h_flac_find_pattern_matches_real_segment_filenames(
        self, tmp_path: Path
    ) -> None:
        """L2: the 24 h FLAC count find pattern matches real SEGMENT_RE segment names."""
        readme = _NATIVE_README.read_text(encoding="utf-8")
        matches = re.findall(r'find [^\n`]+/data/raw -name "([^"]+\.flac)"', readme)
        assert len(matches) == 1, f"Expected 1 FLAC find pattern in runbook, found {matches}"
        pattern = matches[0]

        seg_today = "2026-12-11T00-00-00Z_10s_run1_00000000.flac"
        seg_other = "2026-12-10T23-59-50Z_10s_run1_00000000.flac"
        assert measure_station.SEGMENT_RE.match(seg_today) is not None
        assert measure_station.SEGMENT_RE.match(seg_other) is not None

        raw_dir = tmp_path / "data" / "raw"
        raw_dir.mkdir(parents=True)
        (raw_dir / seg_today).write_bytes(b"fLaC")
        (raw_dir / seg_other).write_bytes(b"fLaC")

        proc = subprocess.run(
            ["bash", "-c", f'DAY=2026-12-11; find "{raw_dir}" -name "{pattern}"'],
            capture_output=True,
            text=True,
            check=True,
        )
        found = [Path(line).name for line in proc.stdout.splitlines() if line.strip()]
        assert found == [seg_today], (
            f"Runbook pattern {pattern!r} matched {found!r}, expected {[seg_today]!r}"
        )

    def test_m1_runbook_buffer_and_recovered_find_tolerates_active_part_files(
        self, tmp_path: Path
    ) -> None:
        """M1: the 24 h .buffer/recovered check stays silent on active .part.flac files."""
        readme = _NATIVE_README.read_text(encoding="utf-8")
        matches = re.findall(r"`(find ~/silvasonic-data/recorder [^`\n]*\.buffer[^`\n]*)`", readme)
        assert len(matches) == 1, f"Expected 1 .buffer/recovered find command, found {matches}"
        raw_cmd = matches[0]

        rec_root = tmp_path / "recorder"
        ws = rec_root / "ultramic-384-evo-cafe"
        buf_raw = ws / ".buffer" / "raw"
        buf_proc = ws / ".buffer" / "processed"
        recovered = ws / "data" / "recovered"
        buf_raw.mkdir(parents=True)
        buf_proc.mkdir(parents=True)
        recovered.mkdir(parents=True)

        # Healthy active recording: one fresh open .part.flac per enabled stream, recovered empty.
        active_raw = buf_raw / "run1_00000001.part.flac"
        active_proc = buf_proc / "run1_00000001.part.flac"
        active_raw.write_bytes(b"fLaC-active")
        active_proc.write_bytes(b"fLaC-active")

        cmd = raw_cmd.replace("~/silvasonic-data/recorder", f'"{rec_root}"')
        healthy = subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True,
            text=True,
            check=True,
        )
        healthy_lines = [line for line in healthy.stdout.splitlines() if line.strip()]
        assert healthy_lines == [], (
            f"Healthy active recording printed unexpected lines:\n{healthy.stdout}"
        )

        # Unhealthy station: one stale .part.flac (>2 min old) and one rescued file in recovered/.
        stale_part = buf_raw / "run1_00000000.part.flac"
        stale_part.write_bytes(b"fLaC-stale")
        old_ts = stale_part.stat().st_mtime - 600
        os.utime(stale_part, (old_ts, old_ts))
        rescued = recovered / "2026-12-11T00-00-00Z_10s_run1_00000000.flac"
        rescued.write_bytes(b"fLaC-rescued")

        unhealthy = subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True,
            text=True,
            check=True,
        )
        unhealthy_paths = {
            Path(line).resolve() for line in unhealthy.stdout.splitlines() if line.strip()
        }
        assert unhealthy_paths == {stale_part.resolve(), rescued.resolve()}

    def test_c10_runbook_wal_set_aside_preserves_uncheckpointed_write(self, tmp_path: Path) -> None:
        """C10/L1: moving silvasonic.db with -wal and -shm preserves un-checkpointed WAL rows."""
        import sqlite3

        readme = _NATIVE_README.read_text(encoding="utf-8")
        section_marker = "### 4. Manual Way Back to `v0.9.3`"
        assert section_marker in readme
        way_back = readme.split(section_marker, 1)[1]

        # Must NEVER delete -wal or -shm files when setting the schema-5 database aside.
        assert "rm -f ~/silvasonic-data/database/silvasonic.db-wal" not in way_back
        assert "rm -f ~/silvasonic-data/database/silvasonic.db-shm" not in way_back
        # Must cover SILVASONIC_RUNTIME_PATH cleanup and avoid unverified hardcoded GHCR tags.
        assert "SILVASONIC_RUNTIME_PATH" in way_back
        assert "v0.9.3-arm64" not in way_back

        # Extract the exact set-aside loop from Step 2.
        loop_match = re.search(
            r"(STAMP=\$\(date -u \+%Y%m%dT%H%M%SZ\)\n\s*for suffix in .*?\n\s*done)",
            way_back,
            re.DOTALL,
        )
        assert loop_match is not None, "Expected WAL/SHM set-aside loop in Manual Way Back"
        loop_script = loop_match.group(1)

        db_dir = tmp_path / "database"
        db_dir.mkdir()
        db_path = db_dir / "silvasonic.db"

        # Create a real WAL-mode DB with an un-checkpointed committed row and exit via os._exit(0)
        # so zero open file descriptors remain and the row exists strictly inside silvasonic.db-wal.
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, sqlite3, sys\n"
                "p = sys.argv[1]\n"
                "w = sqlite3.connect(p)\n"
                "r = sqlite3.connect(p)\n"
                "w.execute('PRAGMA journal_mode=WAL')\n"
                "w.execute('PRAGMA wal_autocheckpoint=0')\n"
                "w.execute('CREATE TABLE recordings (id INTEGER PRIMARY KEY, note TEXT)')\n"
                "w.execute(\"INSERT INTO recordings (id, note) VALUES (1, 'initial')\")\n"
                "w.commit()\n"
                "w.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n"
                "r.execute('BEGIN')\n"
                "assert r.execute('SELECT COUNT(*) FROM recordings').fetchone() == (1,)\n"
                "w.execute("
                "\"INSERT INTO recordings (id, note) VALUES (2, 'uncheckpointed-wal-row')\")\n"
                "w.commit()\n"
                "os._exit(0)\n",
                str(db_path),
            ],
            check=True,
        )
        wal_path = db_dir / "silvasonic.db-wal"
        assert wal_path.is_file() and wal_path.stat().st_size > 0
        # Confirm row 2 is NOT in the main db file alone (copying main file without -wal loses it).
        probe_db = tmp_path / "without_wal.db"
        probe_db.write_bytes(db_path.read_bytes())
        probe_conn = sqlite3.connect(probe_db)
        try:
            assert probe_conn.execute("SELECT id, note FROM recordings").fetchall() == [
                (1, "initial")
            ]
        finally:
            probe_conn.close()

        # Run the exact set-aside loop from deploy/native/README.md.
        script_cmd = loop_script.replace("~/silvasonic-data/database", f'"{db_dir}"')
        subprocess.run(["bash", "-eu", "-c", script_cmd], check=True)

        assert not db_path.exists()
        assert not (db_dir / "silvasonic.db-wal").exists()
        assert not (db_dir / "silvasonic.db-shm").exists()

        aside_dbs = sorted(db_dir.glob("silvasonic-schema5-*.db"))
        assert len(aside_dbs) == 1
        aside_db = aside_dbs[0]
        assert (aside_db.parent / f"{aside_db.name}-wal").is_file()

        check_conn = sqlite3.connect(aside_db)
        try:
            rows = check_conn.execute("SELECT id, note FROM recordings ORDER BY id").fetchall()
        finally:
            check_conn.close()
        assert rows == [(1, "initial"), (2, "uncheckpointed-wal-row")]

    def test_l2_runbook_station_status_curl_sends_auth_and_fails_on_401(
        self, tmp_path: Path
    ) -> None:
        """L2: /api/v1/station/status commands send Bearer auth and handle 401."""
        openapi = yaml.safe_load((_ROOT / "docs" / "api" / "openapi.yaml").read_text("utf-8"))
        required_role = openapi["paths"]["/station/status"]["get"].get("x-required-role")
        assert required_role == "viewer"

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        status_200 = json.dumps(
            {
                "components": [
                    {
                        "id": f"capture:{_INVENTED_ID_1}",
                        "kind": "capture",
                        "state": "ok",
                        "message": None,
                    }
                ]
            },
            separators=(",", ":"),
        )
        _write_fake_tool(
            fake_bin,
            "curl",
            "#!/bin/sh\n"
            "fail_on_err=0\n"
            "auth=''\n"
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            "    -f*|--fail) fail_on_err=1 ;;\n"
            '    -H) shift; auth="$1" ;;\n'
            "  esac\n"
            "  shift\n"
            "done\n"
            'if [ "$auth" = "Authorization: Bearer invented-viewer-token" ]; then\n'
            f"  printf '%s' '{status_200}'\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$fail_on_err" -eq 1 ]; then\n'
            '  echo "curl: (22) The requested URL returned error: 401" >&2\n'
            "  exit 22\n"
            "fi\n"
            'printf \'{"status":401,"title":"unauthenticated"}\'\n'
            "exit 0\n",
        )

        docs = (
            _NATIVE_README,
            _ROOT / "deploy" / "prototype" / "README.md",
        )
        matched = 0
        for doc_path in docs:
            text = doc_path.read_text(encoding="utf-8")
            # Extract `curl ... /api/v1/station/status ... python3 -c '...'` snippets.
            for m in re.finditer(
                r"(curl [^\n`]*?/api/v1/station/status[^\n`]*?python3 -c '[^'\n]+')",
                text,
            ):
                matched += 1
                cmd = m.group(1).replace(r"\|", "|")

                # 1. With a valid viewer token: succeeds and prints the capture component.
                ok_env = {
                    **os.environ,
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                    "SILVASONIC_API_TOKEN": "invented-viewer-token",
                }
                ok_proc = subprocess.run(
                    ["bash", "-o", "pipefail", "-c", cmd],
                    capture_output=True,
                    text=True,
                    env=ok_env,
                    check=False,
                )
                assert ok_proc.returncode == 0, (
                    f"{doc_path.name} snippet failed with valid token:\n{cmd}\n"
                    f"stderr={ok_proc.stderr}\nstdout={ok_proc.stdout}"
                )
                assert f"capture:{_INVENTED_ID_1} ok None" in ok_proc.stdout

                # 2. Without a valid token (401): fails cleanly without KeyError traceback.
                bad_env = {
                    **os.environ,
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                    "SILVASONIC_API_TOKEN": "",
                }
                bad_proc = subprocess.run(
                    ["bash", "-o", "pipefail", "-c", cmd],
                    capture_output=True,
                    text=True,
                    env=bad_env,
                    check=False,
                )
                assert bad_proc.returncode != 0
                assert "KeyError" not in bad_proc.stderr
        assert matched == 2


def _expr_guarantees_string(expr: jinja2.nodes.Expr) -> bool:
    """Return True when a pure Jinja2 expression is guaranteed to yield a string.

    Accepts ``| default(<non-empty text>, true)`` (handling ``None``/falsy values under
    ansible-core >=2.19 argument validation) and ``| join(<str>)`` (which unconditionally
    returns a ``str`` in Jinja2).
    """
    if not isinstance(expr, jinja2.nodes.Filter):
        return False
    if expr.name == "default":
        default_node: jinja2.nodes.Expr | None = expr.args[0] if len(expr.args) >= 1 else None
        boolean_node: jinja2.nodes.Expr | None = expr.args[1] if len(expr.args) >= 2 else None
        for kw in expr.kwargs:
            if kw.key == "default_value":
                default_node = kw.value
            elif kw.key == "boolean":
                boolean_node = kw.value
        return (
            isinstance(default_node, jinja2.nodes.Const)
            and isinstance(default_node.value, str)
            and len(default_node.value.strip()) > 0
            and isinstance(boolean_node, jinja2.nodes.Const)
            and boolean_node.value is True
        )
    if expr.name == "join":
        if len(expr.args) == 0 and not expr.kwargs:
            return True
        if len(expr.args) == 1 and not expr.kwargs:
            sep = expr.args[0]
            return isinstance(sep, jinja2.nodes.Const) and isinstance(sep.value, str)
    return False


def _message_is_string_safe(value: Any) -> bool:
    """Static rule (R4): assert/fail messages cannot template to ``None`` or a non-string."""
    if isinstance(value, list):
        return bool(value) and all(_message_is_string_safe(item) for item in value)
    if not isinstance(value, str) or not value.strip():
        return False

    tree = jinja2.Environment().parse(value)
    exprs: list[jinja2.nodes.Expr] = []
    for node in tree.body:
        if isinstance(node, jinja2.nodes.Output):
            for child in node.nodes:
                if isinstance(child, jinja2.nodes.TemplateData):
                    if child.data.strip():
                        return True
                else:
                    exprs.append(child)
        elif not isinstance(node, jinja2.nodes.Assign):
            return False

    return len(exprs) == 1 and _expr_guarantees_string(exprs[0])


@pytest.mark.unit
class TestAssertAndFailMessageSafety:
    """R4: every assert/fail message in station.yml is statically guaranteed to be a string."""

    def test_every_assert_and_fail_message_in_station_playbook_is_string_safe(self) -> None:
        play = _load_play()
        checked = 0
        violations: list[str] = []

        for task in _iter_leaf_tasks(play["tasks"]):
            task_name = str(task.get("name", "<unnamed>"))
            for mod, keys in (
                ("ansible.builtin.assert", ("fail_msg", "success_msg", "msg")),
                ("ansible.builtin.fail", ("msg",)),
            ):
                if mod not in task:
                    continue
                args = task[mod]
                assert isinstance(args, dict), f"Unexpected {mod} args in {task_name!r}: {args!r}"
                for key in keys:
                    if key not in args:
                        continue
                    checked += 1
                    raw = args[key]
                    if not _message_is_string_safe(raw):
                        violations.append(f"{task_name!r} ({mod}.{key}): {raw!r}")

        assert checked >= 15, f"Expected at least 15 assert/fail messages, checked {checked}"
        assert not violations, (
            "Assert/fail message(s) can evaluate to a non-string (e.g. None under "
            "ansible-core 2.22):\n  - " + "\n  - ".join(violations)
        )

    @pytest.mark.parametrize(
        ("template", "expected"),
        [
            ("Plain literal refusal message.", True),
            ("Expected Debian 13, found {{ ansible_facts['distribution'] }}.", True),
            ("{%- set err = x.error -%}Failure: {{ err | default('none') }}", True),
            ("{{ x | default('fallback message', true) }}", True),
            ("{{ x | default(default_value='fallback message', boolean=true) }}", True),
            ("{{ (failures + ['hint']) | join('\\n') }}", True),
            ("{{ silvasonic_native_state.env_mismatch }}", False),
            ("  {{ silvasonic_native_state.env_mismatch }}  ", False),
            ("{{ x | default('fallback without boolean=true') }}", False),
            ("{{ x | default('fallback', false) }}", False),
            ("{{ x | default('', true) }}", False),
            ("{{ x | default(none, true) }}", False),
            ("{%- set a = x -%}{{ a }}", False),
            ("", False),
            (None, False),
        ],
    )
    def test_static_message_rule_accepts_safe_forms_and_rejects_unsafe_forms(
        self, template: Any, expected: bool
    ) -> None:
        assert _message_is_string_safe(template) is expected
