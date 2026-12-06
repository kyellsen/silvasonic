"""Unit tests for scripts/ci.py and scripts/pipeline.py: the Web Gate and missing tools.

``just ci`` runs the Station app's gate (``pnpm run gate`` in web/) as a stage
of its own. Without pnpm or node it fails; skipping it takes SILVASONIC_WEB_GATE=skip,
which the summary names. A stage whose tool may be missing (hadolint,
ansible-lint, Podman or the Caddy image for the Containerfile Lint) says so as
WARN instead of passing without having checked anything.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import ci
import pytest
from memory_cap import Stopped
from pipeline import StageNote, run_pipeline

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


def _which(*missing: str):  # noqa: ANN202 - a stand-in for shutil.which
    return lambda tool, path=None: None if tool in missing else f"/usr/bin/{tool}"


@pytest.fixture(autouse=True)
def _web_gate_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Locally, not skipped; GitHub's own GITHUB_ACTIONS must not leak in."""
    monkeypatch.delenv(ci.WEB_GATE_VAR, raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.mark.unit
class TestWebGateStage:
    """The stage runs the app's gate, or says why it did not."""

    def test_runs_install_offline_then_the_gate(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci._tracked_state", return_value=""),
            patch("ci.run_capped", return_value=_done(0)) as run,
        ):
            assert ci._stage_web_gate() is None
        commands = [c.args[0] for c in run.call_args_list]
        assert commands == [
            ["pnpm", "install", "--frozen-lockfile", "--prefer-offline"],
            ["pnpm", "run", "gate"],
        ]
        assert all(c.kwargs["cwd"] == ci.WEB_DIR for c in run.call_args_list)

    @pytest.mark.parametrize("tool", ["pnpm", "node"])
    def test_a_missing_tool_fails(self, tool: str, capsys: pytest.CaptureFixture[str]) -> None:
        """A gate that cannot run is red, not a warning one learns to read past."""
        with (
            patch("ci.shutil.which", side_effect=_which(tool)),
            patch("ci.run_capped") as run,
            pytest.raises(SystemExit) as exit_info,
        ):
            ci._stage_web_gate()
        assert exit_info.value.code == 1
        out = capsys.readouterr().out
        assert tool in out
        assert ci.WEB_GATE_VAR in out
        run.assert_not_called()

    def test_a_failing_install_is_a_failure_not_a_warning(self) -> None:
        """Pnpm and node are there, but the install fails: red."""
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci._tracked_state", return_value=""),
            patch("ci.run_capped", return_value=_done(1)) as run,
            pytest.raises(SystemExit) as exit_info,
        ):
            ci._stage_web_gate()
        assert exit_info.value.code == 1
        assert run.call_count == 1

    def test_a_failing_gate_is_a_failure(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci._tracked_state", return_value=""),
            patch("ci.run_capped", side_effect=[_done(0), _done(2)]),
            pytest.raises(SystemExit) as exit_info,
        ):
            ci._stage_web_gate()
        assert exit_info.value.code == 2

    def test_a_gate_that_changes_tracked_files_fails(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci._tracked_state", side_effect=["", " M web/pnpm-lock.yaml\n"]),
            patch("ci.run_capped", return_value=_done(0)),
            pytest.raises(SystemExit),
        ):
            ci._stage_web_gate()

    def test_skip_hands_the_gate_to_the_web_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """On GitHub the job `web` runs the same gate."""
        monkeypatch.setenv(ci.WEB_GATE_VAR, "skip")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        with patch("ci.run_capped") as run:
            note = ci._stage_web_gate()
        assert note == StageNote("runs in the web job", elsewhere=True)
        run.assert_not_called()

    def test_a_local_skip_is_a_named_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Skipped on purpose outside GitHub: WARN, and the summary says by what."""
        monkeypatch.setenv(ci.WEB_GATE_VAR, "skip")
        with patch("ci.run_capped") as run:
            note = ci._stage_web_gate()
        assert isinstance(note, StageNote)
        assert not note.elsewhere
        assert f"{ci.WEB_GATE_VAR}=skip" in note.text
        run.assert_not_called()

    def test_only_the_manifests_are_compared(self) -> None:
        """A neighbour session editing web/src meanwhile must not turn it red."""
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci._tracked_state", return_value="") as state,
            patch("ci.run_capped", return_value=_done(0)),
        ):
            ci._stage_web_gate()
        compared = {path.name for call in state.call_args_list for path in call.args[0]}
        assert compared == set(ci.WEB_MANIFESTS)
        assert all(path.parent == ci.WEB_DIR for path in state.call_args.args[0])


@pytest.mark.unit
class TestContainerfileLintWithoutHadolint:
    def test_missing_hadolint_is_a_named_warning(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which("hadolint")),
            patch("ci.subprocess.run", return_value=_done(0)),
        ):
            note = ci._stage_containerfile_lint()
        assert note == StageNote("hadolint not found")

    def test_with_every_tool_the_stage_passes(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", return_value=_done(0)),
        ):
            assert ci._stage_containerfile_lint() is None


def _tool(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    return tool


@pytest.mark.unit
class TestAnsibleLintInTheLintStage:
    """Linted like the Containerfiles: red on a finding, WARN without the tool."""

    def test_the_playbook_is_linted_offline_from_the_project_root(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", return_value=_done(0)) as run,
        ):
            assert ci._stage_containerfile_lint() is None
        lint = [c for c in run.call_args_list if "ansible-lint" in c.args[0][0]]
        assert [c.args[0] for c in lint] == [
            ["/usr/bin/ansible-lint", "--offline", "deploy/prototype/station.yml"]
        ]
        assert lint[0].kwargs == {"cwd": ci.PROJECT_ROOT}

    def test_every_linted_playbook_exists(self) -> None:
        """A renamed playbook would otherwise only show as a red stage."""
        assert ci.ANSIBLE_PLAYBOOKS
        for playbook in ci.ANSIBLE_PLAYBOOKS:
            assert (ci.PROJECT_ROOT / playbook).is_file(), playbook

    def test_a_finding_fails_the_stage(self) -> None:
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            return _done(2 if "ansible-lint" in cmd[0] else 0)

        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", side_effect=run),
            pytest.raises(SystemExit) as exit_info,
        ):
            ci._stage_containerfile_lint()
        assert exit_info.value.code == 1

    def test_missing_ansible_lint_is_a_named_warning(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which("ansible-lint")),
            patch("ci.subprocess.run", return_value=_done(0)) as run,
        ):
            note = ci._stage_containerfile_lint()
        assert note == StageNote("ansible-lint not found")
        assert not [c for c in run.call_args_list if "ansible-lint" in c.args[0][0]]

    def test_every_missing_tool_is_named(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which("hadolint", "ansible-lint")),
            patch("ci.subprocess.run", return_value=_done(0)),
        ):
            note = ci._stage_containerfile_lint()
        assert note == StageNote("hadolint and ansible-lint not found")

    def test_a_finding_wins_over_a_missing_tool(self) -> None:
        """Red, not WARN: hadolint is missing and ansible-lint has a finding."""
        with (
            patch("ci.shutil.which", side_effect=_which("hadolint")),
            patch("ci.subprocess.run", return_value=_done(2)),
            pytest.raises(SystemExit),
        ):
            ci._stage_containerfile_lint()


@pytest.mark.unit
class TestFindTool:
    """Homebrew's bin is not on every PATH: the tool is found there, PATH stays as it is."""

    def test_path_is_searched_first(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        on_path = _tool(tmp_path / "on-path", "ansible-lint")
        _tool(tmp_path / "brew", "ansible-lint")
        monkeypatch.setenv("PATH", str(on_path.parent))
        monkeypatch.setattr(ci, "EXTRA_TOOL_DIRS", (str(tmp_path / "brew"),))
        assert ci._find_tool("ansible-lint") == str(on_path)

    def test_a_tool_off_path_is_found_in_the_extra_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_brew = _tool(tmp_path / "brew", "ansible-lint")
        (tmp_path / "empty").mkdir()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        monkeypatch.setattr(ci, "EXTRA_TOOL_DIRS", (str(in_brew.parent),))
        assert ci._find_tool("ansible-lint") == str(in_brew)
        assert os.environ["PATH"] == str(tmp_path / "empty"), "PATH was changed"

    def test_a_file_that_cannot_be_run_is_no_tool(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tool(tmp_path / "brew", "ansible-lint").chmod(0o644)
        (tmp_path / "empty").mkdir()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        monkeypatch.setattr(ci, "EXTRA_TOOL_DIRS", (str(tmp_path / "brew"),))
        assert ci._find_tool("ansible-lint") is None

    def test_the_stage_runs_the_tool_by_the_path_it_was_found_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Off PATH the bare name would not start: the stage calls the full path."""
        in_brew = _tool(tmp_path / "brew", "ansible-lint")
        (tmp_path / "empty").mkdir()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        monkeypatch.setattr(ci, "EXTRA_TOOL_DIRS", (str(in_brew.parent),))
        with patch("ci.subprocess.run", return_value=_done(0)) as run:
            note = ci._stage_containerfile_lint()
        assert note == StageNote("hadolint and podman-compose and podman not found")
        assert [c.args[0] for c in run.call_args_list] == [
            [str(in_brew), "--offline", "deploy/prototype/station.yml"]
        ]
        assert "env" not in run.call_args.kwargs


_STAGE_WITH_A_CHILD = """
import subprocess, sys
sys.path.insert(0, {scripts!r})
from pipeline import run_pipeline


def stage():
    print("  own line before the child")
    subprocess.run([sys.executable, "-c", "print('  the child output')"], check=True)
    print("  own line after the child")


run_pipeline([("Stage", stage)])
"""


@pytest.mark.unit
class TestOutputOrder:
    """A log written through a pipe reads in the order things happened."""

    def test_a_stages_own_lines_stay_around_its_childs_output(self) -> None:
        """A child writes straight to the pipe; the stage's lines must not wait in a buffer.

        Block-buffered, they reached the log after the child's output: the
        lint findings of stage 3 stood in front of the stage's header.
        """
        done = subprocess.run(
            [sys.executable, "-c", _STAGE_WITH_A_CHILD.format(scripts=str(_SCRIPTS))],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        marks = [
            "Stage",
            "own line before the child",
            "the child output",
            "own line after the child",
            "FULL PIPELINE SUMMARY",
        ]
        positions = [done.stdout.index(mark) for mark in marks]
        assert positions == sorted(positions), done.stdout


@pytest.mark.unit
class TestSummary:
    """A missing tool never reads as PASS."""

    def test_a_note_is_a_warning_with_the_tools_name(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        passed = run_pipeline([("Lint", lambda: StageNote("hadolint not found"))])
        out = capsys.readouterr().out
        summary = out[out.index("FULL PIPELINE SUMMARY") :]
        line = next(row for row in summary.splitlines() if "Lint" in row)
        assert "WARN" in line
        assert "hadolint not found" in line
        assert "PASS" not in line
        assert "1 non-critical warning" in summary
        assert passed is True

    def test_a_check_run_elsewhere_is_no_warning(self, capsys: pytest.CaptureFixture[str]) -> None:
        passed = run_pipeline(
            [("Web Gate", lambda: StageNote("runs in the web job", elsewhere=True))]
        )
        summary = capsys.readouterr().out.split("FULL PIPELINE SUMMARY")[1]
        line = next(row for row in summary.splitlines() if "Web Gate" in row)
        assert "WARN" not in line
        assert "runs in the web job" in line
        assert "warning" not in summary
        assert passed is True


@pytest.mark.unit
class TestStoppedBySigterm:
    def test_a_sigterm_ends_the_run_with_143(self) -> None:
        """Not an ordinary failure that goes on to exit 1."""
        ran: list[str] = []

        def _stopped() -> None:
            raise Stopped(143)

        with pytest.raises(SystemExit) as exit_info:
            run_pipeline(
                [("Unit Tests", _stopped), ("Never", lambda: ran.append("never"))],
                non_critical_stages={"Unit Tests"},
            )
        assert exit_info.value.code == 143
        assert ran == []

    def test_a_command_that_exits_143_is_a_failed_stage(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """E.g. uv after systemd stopped its scope: the summary still comes."""

        def _exited() -> None:
            raise SystemExit(143)

        assert run_pipeline([("Unit Tests", _exited)]) is False
        assert "FULL PIPELINE SUMMARY" in capsys.readouterr().out


@pytest.mark.unit
class TestWhereTheWebGateRuns:
    """Only `just ci` runs it; `just c` and `just v` stay quick and need no node."""

    def test_ci_runs_it_after_ty_and_before_the_unit_tests(self) -> None:
        source = (_SCRIPTS / "ci.py").read_text(encoding="utf-8")
        order = [source.index(f'("{label}",') for label in ("ty", "Web Gate", "Unit Tests")]
        assert order == sorted(order)

    def test_check_has_no_web_gate(self) -> None:
        assert "Web Gate" not in (_SCRIPTS / "check.py").read_text(encoding="utf-8")

    def test_the_ci_job_skips_it_and_the_web_job_runs_it(self) -> None:
        workflow = (_SCRIPTS.parent / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        ci_job = workflow[workflow.index("  ci:") : workflow.index("  web:")]
        web_job = workflow[workflow.index("  web:") :]
        assert f"{ci.WEB_GATE_VAR}: skip" in ci_job
        assert ci.WEB_GATE_VAR not in web_job
        assert "pnpm run gate" in web_job
        # Its fresh checkout checks every tracked file, not only the manifests.
        assert "git diff --exit-code -- ." in web_job


def _commands(run: MagicMock) -> list[list[str]]:
    """The commands a patched ``subprocess.run`` was called with."""
    return [list(c.args[0]) for c in run.call_args_list]


@pytest.mark.unit
class TestComposeAndCaddyInTheLintStage:
    """The fleet's Compose file and both Caddyfiles, with the local Caddy image only."""

    def test_every_compose_file_is_validated_with_its_profiles(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", return_value=_done(0)) as run,
        ):
            assert ci._stage_containerfile_lint() is None
        compose = [c for c in _commands(run) if c[0] == "podman-compose"]
        assert compose == [
            ["podman-compose", "-f", "compose.yml", "config", "--quiet"],
            [
                "podman-compose",
                "-f",
                "deploy/fleet/compose.yml",
                "--profile",
                "proxy",
                "config",
                "--quiet",
            ],
        ]

    def test_every_validated_file_exists_with_its_placeholders(self) -> None:
        """A moved file or a reworded placeholder would only show as a red stage."""
        for compose_file, _ in ci.COMPOSE_FILES:
            assert (ci.PROJECT_ROOT / compose_file).is_file(), compose_file
        for caddyfile, stand_ins in ci.CADDYFILES.items():
            text = (ci.PROJECT_ROOT / caddyfile).read_text(encoding="utf-8")
            assert all(placeholder in text for placeholder in stand_ins), caddyfile

    def test_the_caddyfiles_run_in_the_local_image_without_pull_or_network(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", return_value=_done(0)) as run,
        ):
            assert ci._stage_containerfile_lint() is None
        validate = [c for c in _commands(run) if c[:2] == ["podman", "run"]]
        assert len(validate) == len(ci.CADDYFILES)
        for command in validate:
            assert "--pull=never" in command
            assert "--network=none" in command
            assert ci.CADDY_IMAGE in command
            assert command[-6:] == [
                "caddy",
                "validate",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ]

    def test_a_missing_image_is_a_named_warning_and_nothing_is_pulled(self) -> None:
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            return _done(1 if cmd[:3] == ["podman", "image", "exists"] else 0)

        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", side_effect=run) as called,
        ):
            note = ci._stage_containerfile_lint()
        assert note == StageNote("caddy:2-alpine not found")
        assert not [
            c for c in _commands(called) if c[:2] in (["podman", "run"], ["podman", "pull"])
        ]

    def test_missing_podman_is_a_named_warning(self) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which("podman")),
            patch("ci.subprocess.run", return_value=_done(0)),
        ):
            assert ci._stage_containerfile_lint() == StageNote("podman not found")

    def test_an_invalid_caddyfile_fails_the_stage(self) -> None:
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["podman", "run"]:
                return subprocess.CompletedProcess(cmd, 1, "", '{"level":"error","msg":"x"}')
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch("ci.shutil.which", side_effect=_which()),
            patch("ci.subprocess.run", side_effect=run),
            pytest.raises(SystemExit) as exit_info,
        ):
            ci._stage_containerfile_lint()
        assert exit_info.value.code == 1
