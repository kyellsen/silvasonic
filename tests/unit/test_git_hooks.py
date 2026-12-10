"""Unit tests for the versioned Git hooks (``scripts/git-hooks/``) and helper scripts.

Verifies:
- ``scripts/git-hooks/{commit-msg,pre-commit,pre-push}`` exist and are executable,
  and legacy ``.pre-commit-config.yaml`` is removed.
- ``commit-msg`` enforces Conventional Commits 1.0.0 rules.
- ``pre-commit`` runs ``just fix`` on staged Python files, ``just check --static``,
  and ``scripts/web_check.py`` only when ``web/`` files are staged.
- ``pre-push`` skips ``just check`` on tag-only pushes (``refs/tags/...``) via Git
  stdin, and runs ``just check`` on branch pushes or empty stdin.
- ``just check`` (without ``--static``) keeps running unit tests as documented.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import check as check_script
import pytest
import web_check

_ROOT = Path(__file__).resolve().parents[2]
_HOOKS_DIR = _ROOT / "scripts" / "git-hooks"


def _done(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _clean_git_env(stub_bin: Path | None = None) -> dict[str, str]:
    """Return a copy of ``os.environ`` without inherited ``GIT_*`` hook variables."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if stub_bin is not None:
        env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
    return env


def _init_stub_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a minimal Git repo with a stub ``just`` binary on a private PATH.

    Returns ``(repo_dir, stub_bin_dir, log_file)``. Every invocation of ``just``
    records its arguments to ``log_file`` and exits 0.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = _clean_git_env()
    subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, env=git_env, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, env=git_env, check=True)

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_file = tmp_path / "just.log"
    stub_just = stub_bin / "just"
    stub_just.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log_file}"\n',
        encoding="utf-8",
    )
    stub_just.chmod(0o755)
    return repo, stub_bin, log_file


@pytest.mark.unit
class TestVersionedGitHooksLayout:
    """Versioned hooks in ``scripts/git-hooks/`` replace ``.pre-commit-config.yaml``."""

    def test_hooks_exist_and_are_executable(self) -> None:
        assert not (_ROOT / ".pre-commit-config.yaml").exists()
        for name in ("commit-msg", "pre-commit", "pre-push"):
            hook = _HOOKS_DIR / name
            assert hook.is_file(), f"missing hook: {hook}"
            mode = hook.stat().st_mode
            assert mode & stat.S_IXUSR, f"hook is not executable: {hook}"


@pytest.mark.unit
class TestCommitMsgHook:
    """``scripts/git-hooks/commit-msg`` enforces Conventional Commits 1.0.0."""

    @pytest.mark.parametrize(
        "message",
        [
            "feat: add zizmor workflow audit\n",
            "fix(api): handle empty query string\n",
            "refactor(config)!: drop legacy env var\n\nBody explaining the change.\n",
            "Merge branch 'main' into feat/x\n",
            'Revert "feat: add foo"\n',
            "fixup! feat: add foo\n",
            "# comment line\nchore(hooks): wire core.hooksPath\n",
        ],
    )
    def test_accepts_valid_messages(self, tmp_path: Path, message: str) -> None:
        msg_file = tmp_path / "COMMIT_EDITMSG"
        msg_file.write_text(message, encoding="utf-8")

        result = subprocess.run(
            [str(_HOOKS_DIR / "commit-msg"), str(msg_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize(
        ("message", "expected_error"),
        [
            ("update readme\n", "does not start with"),
            ("refactor!(config): wrong bang placement\n", "belongs AFTER the scope"),
            ("feat: " + "a" * 100 + "\n", "the limit is 100"),
            ("fix: trailing period.\n", "ends with a full stop"),
            ("feat: Capitalized subject\n", "starts with a capital letter"),
            ("feat: missing blank line\nsecond line\nthird line\n", "no blank line"),
        ],
    )
    def test_rejects_invalid_messages(
        self, tmp_path: Path, message: str, expected_error: str
    ) -> None:
        msg_file = tmp_path / "COMMIT_EDITMSG"
        msg_file.write_text(message, encoding="utf-8")

        result = subprocess.run(
            [str(_HOOKS_DIR / "commit-msg"), str(msg_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert expected_error in result.stdout


@pytest.mark.unit
class TestPrePushHook:
    """``scripts/git-hooks/pre-push`` skips tag-only pushes and runs ``just check`` otherwise."""

    @pytest.mark.parametrize(
        "stdin",
        [
            "refs/tags/v0.9.3 abc123 refs/tags/v0.9.3 0000000\n",
            (
                "refs/tags/v0.9.3-rc.1 abc123 refs/tags/v0.9.3-rc.1 0000000\n"
                "refs/tags/v0.9.3 def456 refs/tags/v0.9.3 0000000\n"
            ),
            "(delete) 0000000 refs/tags/v0.9.3 abc123\n",
        ],
    )
    def test_skips_check_on_tag_only_push(self, tmp_path: Path, stdin: str) -> None:
        repo, stub_bin, log_file = _init_stub_repo(tmp_path)
        env = _clean_git_env(stub_bin)

        result = subprocess.run(
            [str(_HOOKS_DIR / "pre-push"), "origin", "https://example.invalid/repo.git"],
            cwd=repo,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Skipping check for tag-only push" in result.stdout
        assert not log_file.exists()

    @pytest.mark.parametrize(
        "stdin",
        [
            "refs/heads/feat/x abc123 refs/heads/feat/x def456\n",
            (
                "refs/tags/v0.9.3 abc123 refs/tags/v0.9.3 0000000\n"
                "refs/heads/main abc123 refs/heads/main def456\n"
            ),
            "",
        ],
    )
    def test_runs_just_check_on_branch_or_empty_push(self, tmp_path: Path, stdin: str) -> None:
        repo, stub_bin, log_file = _init_stub_repo(tmp_path)
        env = _clean_git_env(stub_bin)

        result = subprocess.run(
            [str(_HOOKS_DIR / "pre-push"), "origin", "https://example.invalid/repo.git"],
            cwd=repo,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert log_file.read_text(encoding="utf-8").splitlines() == ["check"]

    def test_clears_inherited_git_dir_before_just_check(self, tmp_path: Path) -> None:
        """``pre-push`` must unset ``GIT_DIR`` so child git commands never touch the outer repo."""
        repo, stub_bin, _log_file = _init_stub_repo(tmp_path)
        marker = tmp_path / "git_dir_seen"
        stub_just = stub_bin / "just"
        stub_just.write_text(
            f'#!/usr/bin/env bash\nprintf "%s" "${{GIT_DIR:-UNSET}}" > "{marker}"\n',
            encoding="utf-8",
        )
        stub_just.chmod(0o755)
        env = _clean_git_env(stub_bin)
        env["GIT_DIR"] = str(repo / ".git")

        result = subprocess.run(
            [str(_HOOKS_DIR / "pre-push"), "origin", "https://example.invalid/repo.git"],
            cwd=repo,
            env=env,
            input="refs/heads/feat/x abc123 refs/heads/feat/x def456\n",
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text(encoding="utf-8") == "UNSET"


@pytest.mark.unit
class TestPreCommitHook:
    """``scripts/git-hooks/pre-commit`` runs fix, static check, and scoped web check."""

    def test_runs_fix_on_staged_python_and_static_check(self, tmp_path: Path) -> None:
        repo, stub_bin, log_file = _init_stub_repo(tmp_path)
        (repo / "sample.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "sample.py"], cwd=repo, env=_clean_git_env(), check=True)
        env = _clean_git_env(stub_bin)

        result = subprocess.run(
            [str(_HOOKS_DIR / "pre-commit")],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert log_file.read_text(encoding="utf-8").splitlines() == [
            "fix sample.py",
            "check --static",
        ]

    def test_runs_web_check_only_when_web_files_are_staged(self, tmp_path: Path) -> None:
        repo, stub_bin, log_file = _init_stub_repo(tmp_path)
        (repo / "scripts").mkdir()
        web_marker = tmp_path / "web_checked"
        (repo / "scripts" / "web_check.py").write_text(
            f'from pathlib import Path\nPath("{web_marker}").write_text("ok")\n',
            encoding="utf-8",
        )
        (repo / "web").mkdir()
        (repo / "web" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
        subprocess.run(["git", "add", "web/app.ts"], cwd=repo, env=_clean_git_env(), check=True)
        env = _clean_git_env(stub_bin)

        result = subprocess.run(
            [str(_HOOKS_DIR / "pre-commit")],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert log_file.read_text(encoding="utf-8").splitlines() == ["check --static"]
        assert web_marker.read_text(encoding="utf-8") == "ok"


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
        assert "Workflow Audit" in captured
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
