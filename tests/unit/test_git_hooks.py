"""Unit tests for the slimmed Git hooks (.pre-commit-config.yaml and helper scripts).

Verifies:
- pre-commit runs fast static checks (``just check --static``) instead of the
  full unit-test suite, plus a web static check scoped to ``^web/``.
- pre-push skips ``just check`` on tag-only pushes (``refs/tags/...``) and runs it
  on branch pushes.
- ``just check`` (without ``--static``) keeps running unit tests as documented.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import check as check_script
import pre_push
import pytest
import web_check
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_PRE_COMMIT_CONFIG = _ROOT / ".pre-commit-config.yaml"


def _done(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.mark.unit
class TestPreCommitConfig:
    """Hook definitions in .pre-commit-config.yaml."""

    def test_pre_commit_runs_static_checks_and_scoped_web_check(self) -> None:
        config = yaml.safe_load(_PRE_COMMIT_CONFIG.read_text(encoding="utf-8"))
        hooks = {hook["id"]: hook for hook in config["repos"][0]["hooks"]}

        assert hooks["check-local"]["entry"] == "just check --static"
        assert hooks["check-local"]["stages"] == ["pre-commit"]

        assert hooks["web-check-local"]["entry"] == "python3 scripts/web_check.py"
        assert hooks["web-check-local"]["files"] == "^web/"
        assert hooks["web-check-local"]["stages"] == ["pre-commit"]
        assert (_ROOT / "scripts" / "web_check.py").is_file()

        assert hooks["verify-local"]["entry"] == "python3 scripts/pre_push.py"
        assert hooks["verify-local"]["stages"] == ["pre-push"]
        assert (_ROOT / "scripts" / "pre_push.py").is_file()


@pytest.mark.unit
class TestCheckStaticMode:
    """``scripts/check.py --static`` skips unit tests while default mode keeps them."""

    def test_static_mode_omits_unit_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            captured.extend(name for name, _ in all_stages)
            return True

        monkeypatch.setattr(check_script.sys, "argv", ["scripts/check.py", "--static"])
        with (
            patch.object(check_script, "ensure_initialized"),
            patch.object(check_script, "run_pipeline", side_effect=fake_pipeline),
        ):
            check_script.main()

        assert "Ruff Lint" in captured
        assert "ty" in captured
        assert "Unit Tests" not in captured
        assert "Integration Tests" not in captured

    def test_default_mode_still_includes_unit_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str] = []

        def fake_pipeline(all_stages: list[tuple[str, Any]], **_kwargs: Any) -> bool:
            captured.extend(name for name, _ in all_stages)
            return True

        monkeypatch.setattr(check_script.sys, "argv", ["scripts/check.py"])
        with (
            patch.object(check_script, "ensure_initialized"),
            patch.object(check_script, "run_pipeline", side_effect=fake_pipeline),
        ):
            check_script.main()

        assert "Unit Tests" in captured
        assert "Integration Tests" not in captured

    def test_static_and_verify_together_are_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(check_script.sys, "argv", ["scripts/check.py", "--static", "--verify"])
        with (
            patch.object(check_script, "ensure_initialized"),
            pytest.raises(SystemExit, match="2"),
        ):
            check_script.main()


@pytest.mark.unit
class TestPrePushTagSkip:
    """``scripts/pre_push.py`` skips ``just check`` only for tag pushes."""

    @pytest.mark.parametrize(
        "env",
        [
            {"PRE_COMMIT_REMOTE_BRANCH": "refs/tags/v0.9.3-rc.1"},
            {"PRE_COMMIT_LOCAL_BRANCH": "refs/tags/v0.9.3"},
            {
                "PRE_COMMIT_LOCAL_BRANCH": "refs/tags/v1.0.0",
                "PRE_COMMIT_REMOTE_BRANCH": "refs/tags/v1.0.0",
            },
        ],
    )
    def test_skips_check_on_tag_push(
        self,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH", raising=False)
        monkeypatch.delenv("PRE_COMMIT_LOCAL_BRANCH", raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        with patch.object(pre_push.subprocess, "run") as run:
            pre_push.main()

        run.assert_not_called()
        assert "Skipping check for tag push" in capsys.readouterr().out

    def test_runs_just_check_on_branch_push(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRE_COMMIT_LOCAL_BRANCH", "refs/heads/feat/x")
        monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/feat/x")

        with (
            patch.object(pre_push.subprocess, "run", return_value=_done(0)) as run,
            pytest.raises(SystemExit, match="0"),
        ):
            pre_push.main()

        run.assert_called_once_with(["just", "check"], cwd=pre_push.PROJECT_ROOT, check=False)


@pytest.mark.unit
class TestWebPreCommitCheck:
    """``scripts/web_check.py`` runs Biome lint and Svelte typecheck."""

    def test_runs_lint_and_check_when_node_modules_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        web_dir = tmp_path / "web"
        (web_dir / "node_modules").mkdir(parents=True)
        monkeypatch.setattr(web_check, "WEB_DIR", web_dir)

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return _done(0)

        with (
            patch.object(web_check, "find_tool", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(web_check.subprocess, "run", side_effect=fake_run),
        ):
            web_check.main()

        assert calls == [["/usr/bin/pnpm", "run", "lint"], ["/usr/bin/pnpm", "run", "check"]]

    def test_fails_clearly_when_pnpm_or_node_is_missing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(web_check, "find_tool", return_value=None),
            pytest.raises(SystemExit, match="1"),
        ):
            web_check.main()

        assert "pnpm and node not found" in capsys.readouterr().err
