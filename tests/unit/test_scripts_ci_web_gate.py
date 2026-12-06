"""Unit tests for scripts/ci.py and scripts/pipeline.py: the Web Gate and missing tools.

``just ci`` runs the Station app's gate (``pnpm run gate`` in web/) as a stage
of its own. A stage whose tool is missing on this machine must say so (WARN,
with the tool's name) instead of passing without having checked anything,
as the Containerfile Lint did without hadolint.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import ci
import pytest
from pipeline import StageNote, run_pipeline

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


def _which(*missing: str):  # noqa: ANN202 - a stand-in for shutil.which
    return lambda tool: None if tool in missing else f"/usr/bin/{tool}"


@pytest.fixture(autouse=True)
def _web_gate_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ci.WEB_GATE_VAR, raising=False)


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
    def test_a_missing_tool_is_a_named_warning(self, tool: str) -> None:
        with (
            patch("ci.shutil.which", side_effect=_which(tool)),
            patch("ci.run_capped") as run,
        ):
            note = ci._stage_web_gate()
        assert isinstance(note, StageNote)
        assert not note.elsewhere
        assert tool in note.text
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
        with patch("ci.run_capped") as run:
            note = ci._stage_web_gate()
        assert note == StageNote("runs in the web job", elsewhere=True)
        run.assert_not_called()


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
