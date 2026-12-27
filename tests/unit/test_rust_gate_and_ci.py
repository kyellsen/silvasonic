"""Unit tests for the Rust workspace gate (scripts/rust_gate.py, check/ci/test, CI workflow).

Verifies A1-F6 / R6:
- ``scripts/rust_gate.py`` runs ``cargo fmt --check``, ``cargo clippy --workspace
  --all-targets -- -D warnings``, and ``cargo test --workspace`` with Homebrew
  ``PKG_CONFIG_PATH`` appended after existing entries (never ahead of ``/usr/bin``).
- Missing ``cargo`` or ``flac`` fails the stage unless explicitly skipped via
  ``SILVASONIC_RUST_GATE=skip``.
- ``scripts/check.py --static`` runs ``Rust Static`` (not ``Rust Tests``);
  ``scripts/check.py`` and ``scripts/ci.py`` run both ``Rust Static`` and ``Rust Tests``.
- ``justfile`` and ``scripts/test.py`` expose dedicated Rust recipes and include
  Rust tests in ``test`` / ``test-all``.
- ``.github/workflows/ci.yml`` runs the Rust gate natively on both ``x86_64``
  (``ubuntu-24.04``) and ``arm64`` (``ubuntu-24.04-arm``), installs the same
  native audio build packages, ``flac`` CLI, and Rust toolchain on the ``ci``
  job's ``full`` tier (only where ``Build Recorder`` and system tests run),
  and keeps docs-only and fast tiers lightweight and green.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import check
import ci
import pytest
import rust_gate
import test as test_script
import yaml
from pipeline import StageNote

_ROOT = Path(__file__).resolve().parents[2]
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_JUSTFILE = _ROOT / "justfile"


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


def _which(*missing: str) -> Any:
    return lambda tool: None if tool in missing else f"/usr/bin/{tool}"


@pytest.fixture(autouse=True)
def _rust_gate_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host/CI environment variables from leaking into unit tests."""
    monkeypatch.delenv(rust_gate.RUST_GATE_VAR, raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.mark.unit
class TestRustGateEnvironment:
    """Environment construction keeps system paths first and appends extra dirs."""

    def test_appends_existing_extra_dirs_without_prepending(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cargo_bin = tmp_path / "cargo-bin"
        pkg_dir = tmp_path / "pkgconfig"
        cargo_bin.mkdir()
        pkg_dir.mkdir()
        monkeypatch.setattr(rust_gate, "EXTRA_TOOL_DIRS", (str(cargo_bin),))
        monkeypatch.setattr(rust_gate, "EXTRA_PKG_CONFIG_DIRS", (str(pkg_dir),))

        env = rust_gate.rust_env({"PATH": "/usr/bin:/bin", "PKG_CONFIG_PATH": "/custom/pc"})
        assert env["PATH"].split(os.pathsep) == ["/usr/bin", "/bin", str(cargo_bin)]
        assert env["PKG_CONFIG_PATH"].split(os.pathsep) == ["/custom/pc", str(pkg_dir)]

    def test_skips_nonexistent_extra_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rust_gate, "EXTRA_TOOL_DIRS", (str(tmp_path / "missing-bin"),))
        monkeypatch.setattr(rust_gate, "EXTRA_PKG_CONFIG_DIRS", (str(tmp_path / "missing-pc"),))

        env = rust_gate.rust_env({"PATH": "/usr/bin"})
        assert env["PATH"] == "/usr/bin"
        assert "PKG_CONFIG_PATH" not in env


@pytest.mark.unit
class TestRustGateStages:
    """``check_rust_static`` and ``run_rust_tests`` invoke cargo and fail loud when absent."""

    def test_static_runs_fmt_check_then_clippy_deny_warnings(self) -> None:
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which()),
            patch.object(rust_gate, "run_capped", return_value=_done(0)) as run,
        ):
            assert rust_gate.check_rust_static() is None

        cmds = [call.args[0] for call in run.call_args_list]
        assert cmds == [
            ["/usr/bin/cargo", "fmt", "--check"],
            ["/usr/bin/cargo", "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"],
        ]
        assert all(call.kwargs["cwd"] == rust_gate.PROJECT_ROOT for call in run.call_args_list)

    def test_static_fails_when_cargo_missing(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which("cargo")),
            patch.object(rust_gate, "run_capped") as run,
            pytest.raises(SystemExit) as exited,
        ):
            rust_gate.check_rust_static()
        assert exited.value.code == 1
        assert "cargo not found" in capsys.readouterr().out
        run.assert_not_called()

    def test_static_propagates_clippy_failure(self) -> None:
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which()),
            patch.object(rust_gate, "run_capped", side_effect=[_done(0), _done(101)]),
            pytest.raises(SystemExit) as exited,
        ):
            rust_gate.check_rust_static()
        assert exited.value.code == 101

    def test_tests_runs_cargo_test_workspace(self) -> None:
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which()),
            patch.object(rust_gate, "run_capped", return_value=_done(0)) as run,
        ):
            assert rust_gate.run_rust_tests() is None

        run.assert_called_once()
        assert run.call_args.args[0] == ["/usr/bin/cargo", "test", "--workspace"]
        assert run.call_args.kwargs["cwd"] == rust_gate.PROJECT_ROOT

    @pytest.mark.parametrize("missing", ["cargo", "flac"])
    def test_tests_fails_when_cargo_or_flac_missing(
        self, missing: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which(missing)),
            patch.object(rust_gate, "run_capped") as run,
            pytest.raises(SystemExit) as exited,
        ):
            rust_gate.run_rust_tests()
        assert exited.value.code == 1
        assert missing in capsys.readouterr().out
        run.assert_not_called()

    def test_skip_is_warning_locally_and_elsewhere_on_github(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(rust_gate.RUST_GATE_VAR, "skip")
        with patch.object(rust_gate, "run_capped") as run:
            local_note = rust_gate.check_rust_static()
        assert local_note == StageNote(f"skipped by {rust_gate.RUST_GATE_VAR}=skip")
        run.assert_not_called()

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with patch.object(rust_gate, "run_capped") as run:
            ci_note = rust_gate.run_rust_tests()
        assert ci_note == StageNote("runs in the rust job", elsewhere=True)
        run.assert_not_called()


@pytest.mark.unit
class TestGateAndRecipeWiring:
    """check.py, ci.py, test.py, and justfile wire Rust static checks and tests."""

    def test_check_static_includes_rust_static_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stages: list[str] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            stages.extend(name for name, _ in all_stages)
            return True

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py", "--static"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=fake_pipeline),
        ):
            check.main()

        assert "Rust Static" in stages
        assert "Rust Static" in check.ALWAYS_RUN_STAGES
        assert "Rust Tests" not in stages

    def test_check_default_includes_rust_static_without_tests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stages: list[str] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            stages.extend(name for name, _ in all_stages)
            return True

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=fake_pipeline),
        ):
            check.main()

        assert "Rust Static" in stages
        assert "Rust Tests" not in stages

    def test_ci_includes_rust_static_and_tests(self) -> None:
        source = (ci.PROJECT_ROOT / "scripts" / "ci.py").read_text(encoding="utf-8")
        assert "Rust Static" in ci.ALWAYS_RUN_STAGES
        assert '("Rust Static", check_rust_static)' in source
        assert '("Rust Tests", run_rust_tests)' in source

    def test_ci_builds_recorder_binary_before_system_tests_even_on_github_actions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GitHub's ``ci`` job delegates ``Rust Tests`` but still needs the binary."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv(rust_gate.RUST_GATE_VAR, raising=False)

        captured: list[tuple[str, Any]] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            captured.extend(all_stages)
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main()

        names = [name for name, _ in captured]
        assert "System Tests" in names
        before_system = captured[: names.index("System Tests")]

        invoked_cmds: list[list[str]] = []

        def fake_run_capped(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            invoked_cmds.append(list(cmd))
            return _done(0)

        with (
            patch.object(rust_gate, "find_tool", side_effect=_which()),
            patch.object(rust_gate, "run_capped", side_effect=fake_run_capped),
        ):
            for name, fn in before_system:
                if "Rust" in name or "Recorder" in name:
                    fn()

        assert any(
            len(cmd) >= 4
            and Path(cmd[0]).name == "cargo"
            and cmd[1] == "build"
            and "--bin" in cmd
            and "silvasonic-recorder" in cmd
            for cmd in invoked_cmds
        ), (
            "No stage before System Tests built silvasonic-recorder under GITHUB_ACTIONS=true: "
            f"{invoked_cmds}"
        )

    def test_build_recorder_fails_when_cargo_missing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Building the Recorder binary must fail loud if cargo is absent."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which("cargo")),
            patch.object(rust_gate, "run_capped") as run,
            pytest.raises(SystemExit) as exited,
        ):
            rust_gate.build_recorder_binary()
        assert exited.value.code == 1
        assert "cargo not found" in capsys.readouterr().out
        run.assert_not_called()

    def test_ci_builds_network_helper_binary_before_integration_tests_even_on_github_actions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GitHub's ``ci`` job builds silvasonic-network-helper before Integration Tests."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv(rust_gate.RUST_GATE_VAR, raising=False)

        captured: list[tuple[str, Any]] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            captured.extend(all_stages)
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main()

        names = [name for name, _ in captured]
        assert "Integration Tests" in names
        before_integration = captured[: names.index("Integration Tests")]

        invoked_cmds: list[list[str]] = []

        def fake_run_capped(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            invoked_cmds.append(list(cmd))
            return _done(0)

        with (
            patch.object(rust_gate, "find_tool", side_effect=_which()),
            patch.object(rust_gate, "run_capped", side_effect=fake_run_capped),
        ):
            for name, fn in before_integration:
                if "Rust" in name or "Network Helper" in name:
                    fn()

        assert any(
            len(cmd) >= 4
            and Path(cmd[0]).name == "cargo"
            and cmd[1] == "build"
            and "--bin" in cmd
            and "silvasonic-network-helper" in cmd
            for cmd in invoked_cmds
        ), (
            "No stage before Integration Tests built silvasonic-network-helper under "
            f"GITHUB_ACTIONS=true: {invoked_cmds}"
        )

    def test_build_network_helper_fails_when_cargo_missing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Building the network-helper binary must fail loud if cargo is absent."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with (
            patch.object(rust_gate, "find_tool", side_effect=_which("cargo")),
            patch.object(rust_gate, "run_capped") as run,
            pytest.raises(SystemExit) as exited,
        ):
            rust_gate.build_network_helper_binary()
        assert exited.value.code == 1
        assert "cargo not found" in capsys.readouterr().out
        run.assert_not_called()

    def test_test_runner_and_justfile_expose_rust_recipes(self) -> None:
        assert "rust" in test_script.SUITES
        justfile_text = _JUSTFILE.read_text(encoding="utf-8")
        assert "check-rust:" in justfile_text
        assert "test-rust:" in justfile_text


@pytest.mark.unit
class TestCiWorkflowRustMatrix:
    """``.github/workflows/ci.yml`` tests Rust natively on x86_64 and arm64."""

    def test_rust_job_runs_fmt_clippy_and_test_on_x86_64_and_arm64(self) -> None:
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        rust_job = workflow["jobs"]["rust"]

        assert rust_job["needs"] == "plan"
        assert rust_job["if"] == "needs.plan.outputs.run_rust == 'true'"
        assert rust_job["permissions"] == {"contents": "read"}
        matrix_entries = rust_job["strategy"]["matrix"]["include"]
        runners = {(entry["arch"], entry["runner"]) for entry in matrix_entries}
        assert ("x86_64", "ubuntu-24.04") in runners
        assert ("arm64", "ubuntu-24.04-arm") in runners

        steps = rust_job["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)
        assert "libasound2-dev" in commands
        assert "libflac-dev" in commands
        assert "libsoxr-dev" in commands
        assert "flac" in commands
        assert "cargo fmt --check" in commands
        assert "cargo clippy --workspace --locked --all-targets -- -D warnings" in commands
        assert "cargo test --workspace --locked" in commands
        assert (
            "cargo build --bin silvasonic-recorder --bin silvasonic-network-helper --locked"
            in commands
        )

        checkout = next(step for step in steps if "uses" in step and "checkout" in step["uses"])
        assert checkout["with"]["persist-credentials"] is False

    @staticmethod
    def _apt_install_packages(steps: list[dict[str, Any]]) -> set[str]:
        """Extract package names from every ``apt-get install`` invocation in *steps*."""
        packages: set[str] = set()
        for step in steps:
            raw = str(step.get("run", ""))
            # Join backslash-continued lines before scanning for apt-get install commands.
            joined = re.sub(r"\\\n[ \t]*", " ", raw)
            for line in joined.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                match = re.search(r"\bapt-get\s+install\b(.*)", stripped)
                if not match:
                    continue
                tail = match.group(1)
                for stop in ("&&", "||", ";", "|"):
                    tail = tail.split(stop, 1)[0]
                for token in shlex.split(tail):
                    if not token.startswith("-"):
                        packages.add(token)
        return packages

    def test_ci_job_full_tier_installs_rust_job_packages_flac_and_toolchain(self) -> None:
        """Job ``ci`` has audio libs when ``need_recorder == 'true'`` and Rust in every run."""
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        rust_steps: list[dict[str, Any]] = workflow["jobs"]["rust"]["steps"]
        ci_steps: list[dict[str, Any]] = workflow["jobs"]["ci"]["steps"]
        fast_steps: list[dict[str, Any]] = workflow["jobs"]["fast"]["steps"]

        rust_packages = self._apt_install_packages(rust_steps)
        assert {"libasound2-dev", "libflac-dev", "libsoxr-dev", "flac", "pkg-config"} <= (
            rust_packages
        )

        recorder_steps = [
            step
            for step in ci_steps
            if "needs.plan.outputs.need_recorder == 'true'"
            in " ".join(str(step.get("if", "")).split())
        ]
        assert recorder_steps, "expected recorder-gated install step in ci job"

        ci_recorder_packages = self._apt_install_packages(recorder_steps)
        missing = (rust_packages | {"flac"}) - ci_recorder_packages
        assert not missing, f"ci recorder step missing packages from rust job: {sorted(missing)}"
        assert "ffmpeg" not in ci_recorder_packages

        # Fast job never installs native build packages or Rust. The flac program is none: the
        # unit tests of the station VM's tone check encode and decode with it.
        fast_packages = self._apt_install_packages(fast_steps)
        assert "flac" in fast_packages
        assert not (fast_packages & (rust_packages - {"flac"})), (
            f"fast job unexpectedly installs native build packages: {fast_packages}"
        )
        fast_runs = "\n".join(str(step.get("run", "")) for step in fast_steps)
        assert "rustup" not in fast_runs

        recorder_runs = "\n".join(str(step.get("run", "")) for step in recorder_steps)
        assert "ffmpeg" not in recorder_runs
        # Integration alone builds the network helper: the toolchain must not hang on the Recorder.
        toolchain = [step for step in ci_steps if "https://sh.rustup.rs" in str(step.get("run"))]
        assert len(toolchain) == 1
        assert "command -v cargo" in toolchain[0]["run"]
        assert "if" not in toolchain[0]
        # Stale io-cgroup delegation for the deleted write_stall utility must be gone.
        ci_all_runs = "\n".join(str(step.get("run", "")) for step in ci_steps)
        assert "write_stall" not in ci_all_runs
        assert "Delegate=" not in ci_all_runs
        assert "cgroup.controllers" not in ci_all_runs

    def test_ci_job_defers_rust_gate_on_github_actions_without_editing_ci_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On GitHub Actions, ``rust_gate`` defers to the ``rust`` job without editing ``ci``."""
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        assert "rust" in workflow["jobs"]
        assert "release" in workflow["jobs"]

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv(rust_gate.RUST_GATE_VAR, raising=False)
        with patch.object(rust_gate, "run_capped") as run:
            static_note = rust_gate.check_rust_static()
            test_note = rust_gate.run_rust_tests()
        assert static_note == StageNote("runs in the rust job", elsewhere=True)
        assert test_note == StageNote("runs in the rust job", elsewhere=True)
        run.assert_not_called()

    def test_keep_file_protects_cargo_target_directory(self) -> None:
        """``just clear`` runs inside ``just ci`` after Rust Tests; ``target/`` must stay kept."""
        import clear

        assert "target" in clear.load_keep_entries()

    def test_docs_distinguish_run_termination_from_watchdog_exit(self) -> None:
        """Docs must distinguish 1 s run termination from watchdog give-up process exit."""
        for rel in (
            "docs/adr/0051-rust-recorder-and-flac-first-storage.md",
            "services/recorder/README.md",
        ):
            text = (_ROOT / rel).read_text(encoding="utf-8")
            assert "exits non-zero within 1 s" not in text, rel

    def test_recorder_readme_matches_unit_and_rust_config(self) -> None:
        """Recorder README must match systemd DeviceAllow directives and Rust config.rs env vars."""
        readme = (_ROOT / "services/recorder/README.md").read_text(encoding="utf-8")
        config_rs = (_ROOT / "crates/silvasonic-recorder/src/config.rs").read_text(encoding="utf-8")
        unit = (_ROOT / "deploy/native/systemd/silvasonic-recorder@.service").read_text(
            encoding="utf-8"
        )

        assert "DeviceAllow=char-alsa rw" in unit
        assert "DeviceAllow=/dev/urandom r" in unit
        priv_row = next(line for line in readme.splitlines() if "**Privileges**" in line)
        assert "ALSA only" not in priv_row
        assert "char-alsa" in priv_row
        assert "/dev/urandom" in priv_row

        # Every SILVASONIC_* variable listed in the README env table must be read by config.rs.
        table_vars = [
            line.split("|")[1].strip().strip("`")
            for line in readme.splitlines()
            if line.startswith("| `SILVASONIC_")
        ]
        assert table_vars, "expected SILVASONIC_* env vars in services/recorder/README.md table"
        missing_in_rust = [var for var in table_vars if f'"{var}"' not in config_rs]
        assert not missing_in_rust, (
            f"README env table lists variables not read by Rust config.rs: {missing_in_rust}"
        )

    def test_ci_and_check_docstrings_have_no_stale_stage_counts(self) -> None:
        """scripts/ci.py, check.py, and test.py docstrings match Rust stages."""
        import check
        import ci
        import test as test_script

        ci_doc = ci.__doc__ or ""
        check_doc = check.main.__doc__ or ""
        test_doc = test_script.__doc__ or ""
        assert "17 stages" not in ci_doc
        assert "stages 1-7" not in check_doc
        always_run_para = ci_doc.split("always all")[0].rsplit("\n\n", 1)[-1]
        assert "Rust Static" in always_run_para
        assert "unit+rust+int+system+smoke+e2e" in test_doc
