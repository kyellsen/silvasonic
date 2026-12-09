"""Unit tests for scripts/pr.py (``just pr``).

Verifies pre-flight guards (refusing ``main``, detached HEAD, dirty working tree,
zero commits ahead of ``origin/main``), creating vs reusing an open PR, and
selecting the merge strategy from repository settings for GitHub auto-merge.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any
from unittest.mock import patch

import pr as pr_script
import pytest


def _done(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.mark.unit
class TestChooseMergeStrategy:
    """Merge strategy selection follows repository settings."""

    def test_defaults_to_merge_when_all_strategies_are_allowed(self) -> None:
        settings = pr_script.RepoMergeSettings(
            auto_merge_allowed=True,
            merge_commit_allowed=True,
            squash_merge_allowed=True,
            rebase_merge_allowed=True,
        )
        assert pr_script.choose_merge_strategy(settings, None) == "merge"

    def test_falls_back_to_only_enabled_strategy(self) -> None:
        settings = pr_script.RepoMergeSettings(
            auto_merge_allowed=True,
            merge_commit_allowed=False,
            squash_merge_allowed=True,
            rebase_merge_allowed=False,
        )
        assert pr_script.choose_merge_strategy(settings, None) == "squash"

    def test_rejects_disallowed_explicit_strategy(self) -> None:
        settings = pr_script.RepoMergeSettings(
            auto_merge_allowed=True,
            merge_commit_allowed=True,
            squash_merge_allowed=False,
            rebase_merge_allowed=False,
        )
        with pytest.raises(ValueError, match="disabled on this repository"):
            pr_script.choose_merge_strategy(settings, "squash")

    def test_rejects_when_no_strategy_is_enabled(self) -> None:
        settings = pr_script.RepoMergeSettings(
            auto_merge_allowed=True,
            merge_commit_allowed=False,
            squash_merge_allowed=False,
            rebase_merge_allowed=False,
        )
        with pytest.raises(ValueError, match="no enabled merge strategy"):
            pr_script.choose_merge_strategy(settings, None)


@pytest.mark.unit
class TestPrPreflightGuards:
    """``just pr`` fails cleanly before touching GitHub when git state is invalid."""

    def test_refuses_main_branch(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", return_value=_done(0, stdout="main\n")),
            pytest.raises(SystemExit, match="1"),
        ):
            pr_script.main([])
        assert "Cannot open a pull request from 'main'" in capsys.readouterr().err

    def test_refuses_detached_head(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", return_value=_done(1, stdout="")),
            pytest.raises(SystemExit, match="1"),
        ):
            pr_script.main([])
        assert "Detached HEAD" in capsys.readouterr().err

    def test_refuses_dirty_working_tree(self, capsys: pytest.CaptureFixture[str]) -> None:
        responses = [
            _done(0, stdout="feat/x\n"),
            _done(0, stdout=" M justfile\n"),
        ]
        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", side_effect=responses),
            pytest.raises(SystemExit, match="1"),
        ):
            pr_script.main([])
        err = capsys.readouterr().err
        assert "Working tree is dirty" in err
        assert "justfile" in err

    def test_refuses_branch_with_no_commits_ahead(self, capsys: pytest.CaptureFixture[str]) -> None:
        responses = [
            _done(0, stdout="feat/x\n"),
            _done(0, stdout=""),
            _done(0, stdout=""),  # git fetch
            _done(0, stdout="0\n"),  # git rev-list --count
        ]
        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", side_effect=responses),
            pytest.raises(SystemExit, match="1"),
        ):
            pr_script.main([])
        assert "No commits ahead of 'origin/main'" in capsys.readouterr().err


@pytest.mark.unit
class TestPrFlow:
    """Creating or reusing a PR and enabling GitHub auto-merge."""

    def test_pushes_creates_pr_and_enables_auto_merge(self) -> None:
        repo_json = json.dumps(
            {
                "allow_auto_merge": True,
                "allow_merge_commit": True,
                "allow_squash_merge": True,
                "allow_rebase_merge": True,
            }
        )
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "symbolic-ref", "--quiet"]:
                return _done(0, stdout="feat/fast-deploy\n")
            if cmd[:2] == ["git", "status"]:
                return _done(0, stdout="")
            if cmd[:2] == ["git", "fetch"]:
                return _done(0)
            if cmd[:2] == ["git", "rev-list"]:
                return _done(0, stdout="3\n")
            if cmd[:2] == ["git", "push"]:
                return _done(0)
            if cmd[:3] == ["/usr/bin/gh", "pr", "list"]:
                return _done(0, stdout="[]")
            if cmd[:3] == ["/usr/bin/gh", "pr", "create"]:
                return _done(0, stdout="https://github.com/kyellsen/silvasonic/pull/42\n")
            if cmd[:3] == ["/usr/bin/gh", "api", "repos/{owner}/{repo}"]:
                return _done(0, stdout=repo_json)
            if cmd[:3] == ["/usr/bin/gh", "pr", "merge"]:
                return _done(0)
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", side_effect=fake_run),
        ):
            pr_script.main([])

        assert ["git", "push", "-u", "origin", "feat/fast-deploy"] in calls
        assert [
            "/usr/bin/gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            "feat/fast-deploy",
            "--fill",
        ] in calls
        assert [
            "/usr/bin/gh",
            "pr",
            "merge",
            "https://github.com/kyellsen/silvasonic/pull/42",
            "--auto",
            "--merge",
        ] in calls

    def test_reuses_existing_open_pr_without_calling_create(self) -> None:
        existing_pr = json.dumps(
            [
                {
                    "number": 19,
                    "url": "https://github.com/kyellsen/silvasonic/pull/19",
                    "isDraft": False,
                    "autoMergeRequest": None,
                }
            ]
        )
        repo_json = json.dumps(
            {
                "allow_auto_merge": True,
                "allow_merge_commit": False,
                "allow_squash_merge": True,
                "allow_rebase_merge": False,
            }
        )
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "symbolic-ref", "--quiet"]:
                return _done(0, stdout="feat/existing\n")
            if cmd[:2] == ["git", "status"]:
                return _done(0, stdout="")
            if cmd[:2] == ["git", "fetch"]:
                return _done(0)
            if cmd[:2] == ["git", "rev-list"]:
                return _done(0, stdout="1\n")
            if cmd[:2] == ["git", "push"]:
                return _done(0)
            if cmd[:3] == ["/usr/bin/gh", "pr", "list"]:
                return _done(0, stdout=existing_pr)
            if cmd[:3] == ["/usr/bin/gh", "api", "repos/{owner}/{repo}"]:
                return _done(0, stdout=repo_json)
            if cmd[:3] == ["/usr/bin/gh", "pr", "merge"]:
                return _done(0)
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", side_effect=fake_run),
        ):
            pr_script.main([])

        assert not any(c[:3] == ["/usr/bin/gh", "pr", "create"] for c in calls)
        assert [
            "/usr/bin/gh",
            "pr",
            "merge",
            "https://github.com/kyellsen/silvasonic/pull/19",
            "--auto",
            "--squash",
        ] in calls

    def test_fails_clearly_when_repo_auto_merge_is_disabled(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo_json = json.dumps(
            {
                "allow_auto_merge": False,
                "allow_merge_commit": True,
                "allow_squash_merge": True,
                "allow_rebase_merge": True,
            }
        )
        existing_pr = json.dumps(
            [
                {
                    "number": 7,
                    "url": "https://github.com/kyellsen/silvasonic/pull/7",
                    "isDraft": False,
                    "autoMergeRequest": None,
                }
            ]
        )

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["git", "symbolic-ref", "--quiet"]:
                return _done(0, stdout="feat/x\n")
            if cmd[:2] == ["git", "status"]:
                return _done(0, stdout="")
            if cmd[:2] == ["git", "fetch"]:
                return _done(0)
            if cmd[:2] == ["git", "rev-list"]:
                return _done(0, stdout="1\n")
            if cmd[:2] == ["git", "push"]:
                return _done(0)
            if cmd[:3] == ["/usr/bin/gh", "pr", "list"]:
                return _done(0, stdout=existing_pr)
            if cmd[:3] == ["/usr/bin/gh", "api", "repos/{owner}/{repo}"]:
                return _done(0, stdout=repo_json)
            raise AssertionError(f"unexpected command: {cmd}")

        with (
            patch.object(pr_script, "find_tool", return_value="/usr/bin/gh"),
            patch.object(pr_script, "_run", side_effect=fake_run),
            pytest.raises(SystemExit, match="1"),
        ):
            pr_script.main([])
        assert "allow_auto_merge" in capsys.readouterr().err
