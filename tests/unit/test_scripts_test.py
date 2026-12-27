"""Unit tests for scripts/test.py — targeted tier dirs, BLAS pinning, opt-in cov, durations."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import check
import ci
import pytest
import test as test_runner

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_ROOT = _SCRIPTS.parent


@pytest.fixture(autouse=True)
def _restore_blas_env() -> Iterator[None]:
    """Restore BLAS/OpenMP env vars after every test, including when originally unset."""
    saved = {key: os.environ.get(key) for key in test_runner.BLAS_ENV_DEFAULTS}
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


@pytest.mark.unit
class TestTierDirectories:
    """Each tier command targets only its own tier directories, guaranteed 1:1 by tier_scan.py."""

    def test_tier_dirs_discovers_root_packages_and_services(self, tmp_path: Path) -> None:
        (tmp_path / "tests" / "unit").mkdir(parents=True)
        (tmp_path / "tests" / "integration").mkdir(parents=True)
        (tmp_path / "packages" / "core" / "tests" / "unit").mkdir(parents=True)
        (tmp_path / "packages" / "core" / "tests" / "integration").mkdir(parents=True)
        (tmp_path / "services" / "api" / "tests" / "unit").mkdir(parents=True)
        (tmp_path / "services" / "api" / "tests" / "smoke").mkdir(parents=True)
        (tmp_path / "tests" / "smoke").mkdir(parents=True)

        assert test_runner.tier_dirs("unit", root=tmp_path) == [
            "tests/unit",
            "packages/core/tests/unit",
            "services/api/tests/unit",
        ]
        assert test_runner.tier_dirs("integration", root=tmp_path) == [
            "tests/integration",
            "packages/core/tests/integration",
        ]
        assert test_runner.tier_dirs("smoke", root=tmp_path) == [
            "tests/smoke",
            "services/api/tests/smoke",
        ]
        assert test_runner.tier_dirs("e2e", root=tmp_path) == []

    @pytest.mark.parametrize(
        ("cmd_fn", "tier"),
        [
            (test_runner.cmd_unit, "unit"),
            (test_runner.cmd_integration, "integration"),
            (test_runner.cmd_smoke, "smoke"),
            (test_runner.cmd_system, "system"),
            (test_runner.cmd_e2e, "e2e"),
        ],
    )
    def test_tier_commands_pass_explicit_tier_directories(self, cmd_fn: object, tier: str) -> None:
        assert callable(cmd_fn)
        expected = test_runner.tier_dirs(tier)
        assert expected, f"repository must contain at least one {tier} test directory"
        cmd = cmd_fn()
        assert isinstance(cmd, list)
        for directory in expected:
            assert directory in cmd
        # Marker filter stays alongside explicit paths as a safety belt.
        marker_idx = cmd.index("-m")
        assert cmd[marker_idx + 1] == tier


@pytest.mark.unit
class TestBlasThreadPinning:
    """Subprocess environment pins BLAS/OpenMP thread pools to 1 under xdist."""

    def test_configure_blas_env_pins_unset_and_empty_values(self) -> None:
        env: dict[str, str] = {"OMP_NUM_THREADS": ""}
        test_runner.configure_blas_env(env)
        assert env["OPENBLAS_NUM_THREADS"] == "1"
        assert env["OMP_NUM_THREADS"] == "1"

    def test_configure_blas_env_respects_explicit_override(self) -> None:
        env: dict[str, str] = {"OPENBLAS_NUM_THREADS": "4", "OMP_NUM_THREADS": "2"}
        test_runner.configure_blas_env(env)
        assert env["OPENBLAS_NUM_THREADS"] == "4"
        assert env["OMP_NUM_THREADS"] == "2"

    def test_pytest_runner_sets_blas_env_before_run_capped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
        monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
        seen: dict[str, str | None] = {}

        def fake_run_capped(
            cmd: list[str], *, stage: str, cwd: Path
        ) -> subprocess.CompletedProcess[bytes]:
            seen["OPENBLAS_NUM_THREADS"] = os.environ.get("OPENBLAS_NUM_THREADS")
            seen["OMP_NUM_THREADS"] = os.environ.get("OMP_NUM_THREADS")
            return _done(0)

        with (
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "configure_test_tmpdir"),
            patch.object(test_runner, "run_capped", side_effect=fake_run_capped),
        ):
            rc = test_runner._pytest("Unit", ["uv", "run", "pytest", "-m", "unit"])

        assert rc == 0
        assert seen == {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}

    def test_check_and_ci_pytest_stages_pin_blas_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for mod in (check, ci):
            monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
            monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
            monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
            seen: dict[str, str | None] = {}

            def fake_run_capped(
                cmd: list[str], *, stage: str, cwd: Path, _seen: dict[str, str | None] = seen
            ) -> subprocess.CompletedProcess[bytes]:
                _seen["OPENBLAS_NUM_THREADS"] = os.environ.get("OPENBLAS_NUM_THREADS")
                _seen["OMP_NUM_THREADS"] = os.environ.get("OMP_NUM_THREADS")
                return _done(0)

            with (
                patch.object(mod, "configure_podman_env"),
                patch.object(mod, "configure_test_tmpdir"),
                patch.object(mod, "run_capped", side_effect=fake_run_capped),
            ):
                mod._run_pytest_stage(lambda: ["uv", "run", "pytest"], "Unit Tests")

            assert seen == {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}

    def test_blas_runner_tests_do_not_leak_env_into_worker(self, tmp_path: Path) -> None:
        """Running BLAS-pinning and CLI tests leaves originally unset vars unset."""
        env = {k: v for k, v in os.environ.items() if k not in test_runner.BLAS_ENV_DEFAULTS}
        basetemp_arg = f"--basetemp={tmp_path / 'inner'}"
        probe = (
            "import os, pytest, sys\n"
            "leaked = []\n"
            "class Check:\n"
            "    def pytest_sessionfinish(self):\n"
            "        for k in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS'):\n"
            "            if k in os.environ:\n"
            "                leaked.append(f'{k}={os.environ[k]}')\n"
            "rc = pytest.main([\n"
            f"    {str(Path(__file__).resolve())!r},\n"
            "    '-k', 'test_pytest_runner_sets_blas_env or test_cli_cov_flag',\n"
            "    '-p', 'no:cacheprovider', '-q',\n"
            f"    {basetemp_arg!r},\n"
            "], plugins=[Check()])\n"
            "print('LEAKED:' + ','.join(leaked))\n"
            "sys.exit(rc)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "LEAKED:\n" in result.stdout


@pytest.mark.unit
class TestOptInCoverage:
    """Coverage is off by default on unit/integration runs and enabled via --cov / cov-all."""

    @pytest.mark.parametrize(
        "cmd_fn", [test_runner.cmd_unit, test_runner.cmd_integration, test_runner.cmd_test]
    )
    def test_omits_cov_by_default(self, cmd_fn: object) -> None:
        assert callable(cmd_fn)
        cmd = cmd_fn()
        assert isinstance(cmd, list)
        assert "--cov" not in cmd
        assert "--cov-report=term-missing" not in cmd
        assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "no:cov"

    @pytest.mark.parametrize(
        "cmd_fn", [test_runner.cmd_unit, test_runner.cmd_integration, test_runner.cmd_test]
    )
    def test_includes_cov_when_requested(self, cmd_fn: object) -> None:
        assert callable(cmd_fn)
        cmd = cmd_fn(cov=True)
        assert isinstance(cmd, list)
        assert "--cov" in cmd
        assert "--cov-report=term-missing" in cmd
        assert "no:cov" not in cmd

    def test_cov_all_keeps_coverage_enabled(self) -> None:
        cmd = test_runner.cmd_cov_all()
        assert "--cov" in cmd
        assert "--cov-report=term-missing" in cmd
        assert "no:cov" not in cmd

    @pytest.mark.parametrize(
        ("argv", "expect_cov"),
        [
            (["scripts/test.py", "unit"], False),
            (["scripts/test.py", "unit", "--cov"], True),
            (["scripts/test.py", "integration"], False),
            (["scripts/test.py", "integration", "--cov"], True),
            (["scripts/test.py", "int", "--cov"], True),
            (["scripts/test.py", "test", "--cov"], True),
        ],
    )
    def test_cli_cov_flag_controls_coverage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        expect_cov: bool,
    ) -> None:
        captured: list[list[str]] = []

        def fake_pytest(_marker: str, cmd: list[str]) -> int:
            captured.append(cmd)
            return 0

        monkeypatch.delenv("TIERS_BASE", raising=False)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        monkeypatch.setattr(test_runner.sys, "argv", argv)
        with (
            patch.object(test_runner, "ensure_initialized"),
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "build_network_helper_for_tests", return_value=0),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
            patch.object(test_runner, "run_rust", return_value=0),
            pytest.raises(SystemExit) as ended,
        ):
            test_runner.main()

        assert ended.value.code == 0
        assert len(captured) == 1
        assert ("--cov" in captured[0]) is expect_cov

    @pytest.mark.parametrize(
        "suite",
        [
            "smoke",
            "system",
            "e2e",
            "system_hw_auto",
            "system_hw_manual",
            "system_hw_all",
            "cov-all",
        ],
    )
    def test_cli_rejects_cov_flag_for_unsupported_suites(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        suite: str,
    ) -> None:
        monkeypatch.setattr(test_runner.sys, "argv", ["scripts/test.py", suite, "--cov"])
        with (
            patch.object(test_runner, "ensure_initialized"),
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "_pytest") as run_pytest,
            pytest.raises(SystemExit) as ended,
        ):
            test_runner.main()

        assert ended.value.code == 2
        run_pytest.assert_not_called()
        err = capsys.readouterr().err
        assert "--cov" in err
        assert suite in err

    def test_justfile_exposes_cov_opt_in_and_cov_all(self) -> None:
        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "test-cov-all:" in justfile
        assert "scripts/test.py cov-all" in justfile
        assert "test-unit *args:" in justfile
        assert "scripts/test.py unit {{args}}" in justfile
        assert "test-int *args:" in justfile
        assert "scripts/test.py integration {{args}}" in justfile


@pytest.mark.unit
class TestXdistDistributionAndDurations:
    """Unit runs use --dist loadfile; system, smoke and e2e report slowest durations."""

    def test_unit_uses_dist_loadfile(self) -> None:
        cmd = test_runner.cmd_unit()
        dist_idx = cmd.index("--dist")
        assert cmd[dist_idx + 1] == "loadfile"

    def test_unit_preserves_collection_order_under_loadfile(self) -> None:
        """Keep collection order so larger files cannot run before structlog capture_logs tests."""
        assert "--no-loadscope-reorder" in test_runner.cmd_unit()

    def test_system_uses_dist_loadscope_for_serialized_preflight_tests(self) -> None:
        """System-bearing runs use ``--dist loadscope`` so fixed-name migration tests serialize."""
        for cmd in (test_runner.cmd_system(), test_runner.cmd_all(), test_runner.cmd_cov_all()):
            dist_idx = cmd.index("--dist")
            assert cmd[dist_idx + 1] == "loadscope"

    def test_migration_playbook_step_tests_share_one_xdist_scope_and_group(self) -> None:
        """Playbook-step migration tests stay module-level (one loadscope) and share xdist_group."""
        import ast

        from xdist.scheduler.loadscope import LoadScopeScheduling

        path = _ROOT / "tests" / "system" / "test_database_migration_image.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        # Resolve module-level aliases like `_PREFLIGHT_XDIST_GROUP = pytest.mark.xdist_group(...)`
        group_aliases: dict[str, str] = {}

        def _extract_xdist_group(expr: ast.expr) -> str | None:
            if isinstance(expr, ast.Name):
                return group_aliases.get(expr.id)
            if (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "xdist_group"
            ):
                if expr.args and isinstance(expr.args[0], ast.Constant):
                    return str(expr.args[0].value)
                for kw in expr.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        return str(kw.value.value)
            return None

        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                group = _extract_xdist_group(stmt.value)
                if group:
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            group_aliases[target.id] = group

        funcs = {
            stmt.name: stmt
            for stmt in tree.body
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        groups: set[str] = set()
        scopes: set[str] = set()
        scheduler = LoadScopeScheduling.__new__(LoadScopeScheduling)
        for fn_name in (
            "test_step_migrates_a_predecessor_database_and_keeps_a_backup",
            "test_step_on_the_database_a_release_left",
        ):
            assert fn_name in funcs, f"{fn_name} must stay a module-level function for loadscope"
            fn = funcs[fn_name]
            found = [g for dec in fn.decorator_list if (g := _extract_xdist_group(dec))]
            assert len(found) == 1, f"{fn_name} must carry exactly one xdist_group mark"
            groups.add(found[0])
            nodeid = f"tests/system/test_database_migration_image.py::{fn_name}[param]"
            scopes.add(scheduler._split_scope(nodeid))
        assert len(groups) == 1, f"expected one shared xdist_group, got {groups}"
        assert scopes == {"tests/system/test_database_migration_image.py"}

    @pytest.mark.parametrize(
        "cmd_fn", [test_runner.cmd_smoke, test_runner.cmd_system, test_runner.cmd_e2e]
    )
    def test_slow_tiers_restore_durations_10(self, cmd_fn: object) -> None:
        assert callable(cmd_fn)
        cmd = cmd_fn()
        assert isinstance(cmd, list)
        assert "--durations=10" in cmd


@pytest.mark.unit
class TestLocalWorkerDefaults:
    """Local INTEGRATION_WORKERS default stays at 6 (CI overrides via env)."""

    def test_integration_workers_default_is_six(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "SILVASONIC_INTEGRATION_WORKERS"}
        probe = (
            f"import sys; sys.path.insert(0, {str(_SCRIPTS)!r}); "
            "import test; print(test.INTEGRATION_WORKERS)"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == "6"


@pytest.mark.unit
class TestWebParallelGateWiring:
    """S4-4: web/ wires its parallel gate and runs behavioral tests in Vitest (no Node)."""

    def test_package_json_runs_parallel_gate_and_defines_svelte_check(self) -> None:
        pkg = json.loads((_ROOT / "web" / "package.json").read_text(encoding="utf-8"))
        scripts = pkg["scripts"]
        assert scripts["gate"] == "node scripts/gate.mjs"
        assert "svelte-check" in scripts
        assert "svelte-check" in scripts["svelte-check"]
        assert (_ROOT / "web" / "scripts" / "gate.mjs").is_file()
        assert (_ROOT / "web" / "scripts" / "gate.test.mjs").is_file()
        vite_cfg = (_ROOT / "web" / "vite.config.ts").read_text(encoding="utf-8")
        assert "scripts/**/*.test.mjs" in vite_cfg


@pytest.mark.unit
class TestHardwarePreflightRecorderBinary:
    """L5: hardware preflight names the exact binary ``find_recorder_binary()`` returns."""

    def test_preflight_names_same_binary_as_find_recorder_binary_when_both_builds_exist(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """With both debug and release builds present, preflight matches test execution."""
        from silvasonic.test_utils.recorder_binary import find_recorder_binary

        for rel in ("target/debug/silvasonic-recorder", "target/release/silvasonic-recorder"):
            binary = tmp_path / rel
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            binary.chmod(0o755)

        monkeypatch.delenv("SILVASONIC_RECORDER_BIN", raising=False)
        monkeypatch.setattr(test_runner, "PROJECT_ROOT", tmp_path)

        expected = find_recorder_binary(repo_root=tmp_path)
        assert expected == tmp_path / "target/debug/silvasonic-recorder"

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            stdout = "[]" if "ps" in cmd else "/run/user/1000/podman/podman.sock\n"
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

        with patch.object(test_runner.subprocess, "run", side_effect=fake_run):
            test_runner._preflight_hw()

        out = capsys.readouterr().out
        assert f"Recorder binary .... {expected}" in out, out

    def test_preflight_delegates_to_find_recorder_binary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Preflight uses ``find_recorder_binary`` rather than a duplicated search list."""
        sentinel = tmp_path / "custom-recorder"
        sentinel.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sentinel.chmod(0o755)

        monkeypatch.setattr(test_runner, "PROJECT_ROOT", tmp_path)

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            stdout = "[]" if "ps" in cmd else "/run/user/1000/podman/podman.sock\n"
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

        with (
            patch(
                "silvasonic.test_utils.recorder_binary.find_recorder_binary",
                return_value=sentinel,
            ) as mock_find,
            patch.object(test_runner.subprocess, "run", side_effect=fake_run),
        ):
            test_runner._preflight_hw()

        mock_find.assert_called_once_with(repo_root=tmp_path)
        assert f"Recorder binary .... {sentinel}" in capsys.readouterr().out

    def test_preflight_finder_works_under_stdlib_fallback_without_venv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under system BOOTSTRAP_PYTHON (no .venv), _find_recorder_binary still matches tests."""
        for rel in ("target/debug/silvasonic-recorder", "target/release/silvasonic-recorder"):
            binary = tmp_path / rel
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            binary.chmod(0o755)

        monkeypatch.delenv("SILVASONIC_RECORDER_BIN", raising=False)
        monkeypatch.setattr(test_runner, "PROJECT_ROOT", tmp_path)
        monkeypatch.setitem(sys.modules, "silvasonic.test_utils.recorder_binary", None)

        assert test_runner._find_recorder_binary() == tmp_path / "target/debug/silvasonic-recorder"


@pytest.mark.unit
class TestDiskTmpdirWiring:
    """R4: every script function that starts pytest calls ``configure_test_tmpdir``."""

    @pytest.mark.parametrize(
        ("script_name", "func_name"),
        [
            ("test.py", "_pytest"),
            ("check.py", "_run_pytest_stage"),
            ("ci.py", "_run_pytest_stage"),
            ("ci.py", "_stage_e2e_tests"),
        ],
    )
    def test_every_pytest_runner_calls_configure_test_tmpdir(
        self, script_name: str, func_name: str
    ) -> None:
        import ast

        tree = ast.parse((_SCRIPTS / script_name).read_text(encoding="utf-8"))
        funcs = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        calls = {
            ast.unparse(node.func)
            for node in ast.walk(funcs[func_name])
            if isinstance(node, ast.Call)
        }
        assert "configure_test_tmpdir" in calls, (
            f"{script_name}:{func_name} must call configure_test_tmpdir before starting pytest"
        )

    def test_pytest_runners_configure_tmpdir_before_run_capped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def _record(events: list[str], name: str) -> subprocess.CompletedProcess[bytes]:
            events.append(name)
            return _done(0)

        events: list[str] = []
        with (
            patch.object(test_runner, "configure_podman_env"),
            patch.object(
                test_runner, "configure_test_tmpdir", side_effect=lambda: events.append("tmpdir")
            ),
            patch.object(
                test_runner,
                "run_capped",
                side_effect=lambda *_a, **_kw: _record(events, "run_capped"),
            ),
        ):
            assert test_runner._pytest("Unit", ["uv", "run", "pytest"]) == 0
        assert events == ["tmpdir", "run_capped"]

        for mod in (check, ci):
            events.clear()
            monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
            with (
                patch.object(mod, "configure_podman_env"),
                patch.object(
                    mod, "configure_test_tmpdir", side_effect=lambda: events.append("tmpdir")
                ),
                patch.object(
                    mod,
                    "run_capped",
                    side_effect=lambda *_a, **_kw: _record(events, "run_capped"),
                ),
            ):
                mod._run_pytest_stage(lambda: ["uv", "run", "pytest"], "Unit Tests")
            assert events == ["tmpdir", "run_capped"]

        events.clear()
        monkeypatch.setattr(ci, "PROJECT_ROOT", tmp_path)
        with (
            patch.object(ci, "configure_podman_env"),
            patch.object(ci, "configure_blas_env"),
            patch.object(ci, "configure_test_tmpdir", side_effect=lambda: events.append("tmpdir")),
            patch.object(
                ci,
                "run_capped",
                side_effect=lambda *_a, **_kw: _record(events, "run_capped"),
            ),
        ):
            ci._stage_e2e_tests()
        assert events == ["tmpdir", "run_capped"]


@pytest.mark.unit
class TestTmpPathRetention:
    """R5/R6: pytest retains only failed tmp_path dirs from the last run."""

    def test_pyproject_retains_only_failed_tmp_paths_of_last_run(self, tmp_path: Path) -> None:
        import tomllib

        config = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        ini = config["tool"]["pytest"]["ini_options"]
        assert ini.get("tmp_path_retention_policy") == "failed"
        assert ini.get("tmp_path_retention_count") == 1

        run_tmp = tmp_path / "run_tmp"
        run_tmp.mkdir()
        sample = tmp_path / "test_retention_sample.py"
        sample.write_text(
            "import pytest\n\n"
            "@pytest.mark.unit\n"
            "def test_passing_case(tmp_path):\n"
            "    (tmp_path / 'ok.txt').write_text('ok', encoding='utf-8')\n\n"
            "@pytest.mark.unit\n"
            "def test_failing_case(tmp_path):\n"
            "    (tmp_path / 'fail.txt').write_text('fail', encoding='utf-8')\n"
            "    assert False\n",
            encoding="utf-8",
        )

        env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
        env["TMPDIR"] = str(run_tmp)
        cmd = [
            sys.executable,
            "-c",
            "import pytest, sys; sys.exit(pytest.main(sys.argv[1:]))",
            "-c",
            str(_ROOT / "pyproject.toml"),
            "-p",
            "no:cacheprovider",
            "-p",
            "no:cov",
            "-o",
            "addopts=",
            "-q",
            str(sample),
        ]

        first = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        assert first.returncode == 1, first.stdout + first.stderr

        of_dirs = list(run_tmp.glob("pytest-of-*"))
        assert len(of_dirs) == 1, f"expected one pytest-of-* dir in {run_tmp}, got {of_dirs}"
        of_dir = of_dirs[0]

        def _numbered_sessions() -> list[Path]:
            return sorted(
                p
                for p in of_dir.iterdir()
                if p.is_dir() and not p.is_symlink() and p.name.startswith("pytest-")
            )

        sessions_after_first = _numbered_sessions()
        assert len(sessions_after_first) == 1
        assert list(sessions_after_first[0].glob("test_failing_case*"))
        assert not list(sessions_after_first[0].glob("test_passing_case*"))

        second = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        assert second.returncode == 1, second.stdout + second.stderr

        sessions_after_second = _numbered_sessions()
        assert len(sessions_after_second) == 1, (
            f"expected retention count 1, found {sessions_after_second}"
        )
        assert sessions_after_second[0] != sessions_after_first[0]
        assert list(sessions_after_second[0].glob("test_failing_case*"))
        assert not list(sessions_after_second[0].glob("test_passing_case*"))

    def test_testing_doc_names_disk_tmpdir_and_retention(self) -> None:
        doc = (_ROOT / "docs" / "development" / "testing.md").read_text(encoding="utf-8")
        assert "/var/tmp/silvasonic-tests-<uid>/" in doc
        assert "tmp_path_retention_policy" in doc
        assert "tmp_path_retention_count" in doc


@pytest.mark.unit
class TestTierFilteredJustTest:
    """R3/F2: ``scripts/test.py test`` always runs unit tests and narrows integration/Rust."""

    def test_docs_only_change_runs_unit_and_skips_integration_and_rust(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import tiers

        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        ran: list[str] = []

        def fake_pytest(marker: str, _cmd: list[str]) -> int:
            ran.append(marker)
            return 0

        with (
            patch.object(tiers, "tags_at_commit", return_value=()),
            patch.object(tiers, "changed_paths", return_value=("README.md",)),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
            patch.object(test_runner, "run_rust") as mock_rust,
        ):
            code = test_runner.run_test()

        assert code == 0
        assert ran == ["Unit"]
        mock_rust.assert_not_called()
        out = capsys.readouterr().out
        assert out.count(tiers.SKIP_REASON_NO_PATH) == 2

    def test_web_only_change_runs_unit_and_skips_integration_and_rust(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import tiers

        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        ran: list[str] = []

        def fake_pytest(marker: str, _cmd: list[str]) -> int:
            ran.append(marker)
            return 0

        with (
            patch.object(tiers, "tags_at_commit", return_value=()),
            patch.object(tiers, "changed_paths", return_value=("web/src/routes/+page.svelte",)),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
            patch.object(test_runner, "run_rust") as mock_rust,
        ):
            code = test_runner.run_test()

        assert code == 0
        assert ran == ["Unit"]
        mock_rust.assert_not_called()

    @pytest.mark.parametrize(
        "changed_path",
        ["deploy/native/install.py", "crates/silvasonic-dsp/src/lib.rs"],
    )
    def test_non_narrowed_change_runs_full_dev_test_suite(
        self, monkeypatch: pytest.MonkeyPatch, changed_path: str
    ) -> None:
        import tiers

        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        with (
            patch.object(tiers, "changed_paths", return_value=(changed_path,)),
            patch.object(
                test_runner, "build_network_helper_for_tests", return_value=0
            ) as mock_build_nh,
            patch.object(test_runner, "_pytest", return_value=0) as mock_pytest,
            patch.object(test_runner, "run_rust", return_value=0) as mock_rust,
        ):
            code = test_runner.run_test()

        assert code == 0
        mock_build_nh.assert_called_once()
        mock_pytest.assert_called_once()
        mock_rust.assert_called_once()

    def test_unset_tiers_base_runs_full_dev_test_suite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TIERS_BASE", raising=False)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        with (
            patch.object(
                test_runner, "build_network_helper_for_tests", return_value=0
            ) as mock_build_nh,
            patch.object(test_runner, "_pytest", return_value=0) as mock_pytest,
            patch.object(test_runner, "run_rust", return_value=0) as mock_rust,
        ):
            code = test_runner.run_test()

        assert code == 0
        mock_build_nh.assert_called_once()
        mock_pytest.assert_called_once()
        mock_rust.assert_called_once()

    def test_run_integration_builds_network_helper_before_pytest(self) -> None:
        events: list[str] = []

        def fake_build() -> int:
            events.append("build")
            return 0

        def fake_pytest(_marker: str, _cmd: list[str]) -> int:
            events.append("pytest")
            return 0

        with (
            patch.object(test_runner, "build_network_helper_for_tests", side_effect=fake_build),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
        ):
            assert test_runner.run_integration() == 0

        assert events == ["build", "pytest"]

    def test_local_tag_at_head_runs_full_dev_test_suite_without_github_ref(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: ``just test`` with ``TIERS_BASE`` at a local annotated tag runs all dev suites."""
        repo = tmp_path / "repo"
        repo.mkdir()
        minimal_keys = (
            "HOME",
            "USER",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "TERM",
            "XDG_RUNTIME_DIR",
        )
        git_env = {k: os.environ[k] for k in minimal_keys if k in os.environ}
        git_env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        git_env["GIT_CONFIG_NOSYSTEM"] = "1"

        def run_git(*args: str) -> str:
            res = subprocess.run(
                ["git", *args],
                cwd=repo,
                env=git_env,
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        run_git("init", "-q")
        run_git("config", "user.email", "test@example.com")
        run_git("config", "user.name", "Test")
        run_git("config", "commit.gpgsign", "false")
        run_git("config", "core.hooksPath", "/dev/null")
        (repo / "pyproject.toml").write_text(
            (_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        run_git("add", "--", "pyproject.toml")
        run_git("commit", "-q", "-m", "chore: base")
        base = run_git("rev-parse", "HEAD")

        (repo / "README.md").write_text("# release note\n", encoding="utf-8")
        run_git("add", "--", "README.md")
        run_git("commit", "-q", "-m", "docs: release note")
        run_git("tag", "-a", "v0.9.5", "-m", "release v0.9.5")
        run_git("checkout", "-q", "v0.9.5")

        monkeypatch.setenv("TIERS_BASE", base)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        with (
            patch.object(test_runner, "PROJECT_ROOT", repo),
            patch.object(test_runner, "build_network_helper_for_tests", return_value=0),
            patch.object(test_runner, "_pytest", return_value=0) as mock_pytest,
            patch.object(test_runner, "run_rust", return_value=0) as mock_rust,
        ):
            code = test_runner.run_test()

        assert code == 0
        mock_pytest.assert_called_once()
        assert mock_pytest.call_args.args[0] == "Test"
        mock_rust.assert_called_once()
