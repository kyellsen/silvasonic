"""Unit tests for scripts/test.py — targeted tier dirs, BLAS pinning, opt-in cov, durations."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import check
import ci
import pytest
import test as test_runner

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_ROOT = _SCRIPTS.parent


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
                patch.object(mod, "run_capped", side_effect=fake_run_capped),
            ):
                mod._run_pytest_stage(lambda: ["uv", "run", "pytest"], "Unit Tests")

            assert seen == {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}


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

        monkeypatch.setattr(test_runner.sys, "argv", argv)
        with (
            patch.object(test_runner, "ensure_initialized"),
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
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


def _find_node() -> str | None:
    return shutil.which("node") or shutil.which("node", path="/home/linuxbrew/.linuxbrew/bin")


@pytest.mark.unit
class TestWebParallelGateAndI18nStamp:
    """S4-4: web/ runs its 5 checks concurrently with un-interleaved output and safe stamp."""

    def test_package_json_runs_parallel_gate_and_defines_svelte_check(self) -> None:
        pkg = json.loads((_ROOT / "web" / "package.json").read_text(encoding="utf-8"))
        scripts = pkg["scripts"]
        assert scripts["gate"] == "node scripts/gate.mjs"
        assert "svelte-check" in scripts
        assert "svelte-check" in scripts["svelte-check"]
        assert (_ROOT / "web" / "scripts" / "gate.mjs").is_file()

    def test_compile_i18n_stores_stamp_outside_paraglide_outdir(self) -> None:
        compile_i18n = (_ROOT / "web" / "scripts" / "compile-i18n.mjs").read_text(encoding="utf-8")
        assert 'join(OUTPUT, ".compiled-from")' not in compile_i18n
        assert ".svelte-kit" in compile_i18n

        vite_cfg = (_ROOT / "web" / "vite.config.ts").read_text(encoding="utf-8")
        assert "process.env.VITEST" in vite_cfg

    @pytest.mark.parametrize("failing_name", ["lint", "test:unit"])
    def test_parallel_gate_reports_failing_check_whole_and_exits_nonzero(
        self, failing_name: str
    ) -> None:
        node = _find_node()
        assert node is not None, "node must be installed on this host"
        gate_mjs = (_ROOT / "web" / "scripts" / "gate.mjs").resolve()
        assert gate_mjs.is_file()

        # Run a passing sibling emitting noise concurrently with the failing check;
        # output blocks must stay whole (un-interleaved) and exit code must be non-zero.
        driver = f"""
import {{ pathToFileURL }} from "node:url";
const {{ runChecks }} = await import(pathToFileURL({json.dumps(str(gate_mjs))}).href);
const failingName = {json.dumps(failing_name)};
const siblingScript = `
  for (let i = 0; i < 6; i++) {{
    console.log("SIBLING_LINE_" + i);
    await new Promise((r) => setTimeout(r, 10));
  }}
`;
const failScript = `
  console.log(failingName + ": HEADER_MARKER");
  await new Promise((r) => setTimeout(r, 15));
  console.error(failingName + ": DETAIL_LINE_1");
  await new Promise((r) => setTimeout(r, 15));
  console.error(failingName + ": DETAIL_LINE_2");
  process.exit(2);
`.replaceAll("failingName", JSON.stringify(failingName));

const res = await runChecks([
  {{
    name: "design:check",
    cmd: process.execPath,
    args: ["--input-type=module", "-e", siblingScript],
  }},
  {{
    name: failingName,
    cmd: process.execPath,
    args: ["--input-type=module", "-e", failScript],
  }},
]);
process.stdout.write(res.output);
process.exit(res.exitCode);
"""
        done = subprocess.run(
            [node, "--input-type=module", "-e", driver],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert done.returncode == 2
        lines = done.stdout.splitlines()
        # Every line of the failing check appears together in order, with no sibling line between.
        header_idx = next(
            i for i, line in enumerate(lines) if f"{failing_name}: HEADER_MARKER" in line
        )
        detail1_idx = next(
            i for i, line in enumerate(lines) if f"{failing_name}: DETAIL_LINE_1" in line
        )
        detail2_idx = next(
            i for i, line in enumerate(lines) if f"{failing_name}: DETAIL_LINE_2" in line
        )
        assert header_idx < detail1_idx < detail2_idx
        between = lines[header_idx : detail2_idx + 1]
        assert not any("SIBLING_LINE_" in line for line in between)
        assert "FAILED" in done.stdout
