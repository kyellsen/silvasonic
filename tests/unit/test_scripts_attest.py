"""Unit tests for scripts/attest.py and the ``just attest`` recipe.

Uses real temporary Git repositories with a fake pipeline runner and a fake
``gh`` runner (no network, no ``just``, no real ``gh`` calls).
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import attest
import pytest

_ROOT = Path(__file__).resolve().parents[2]


_MINIMAL_ENV_KEYS: tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TERM",
    "XDG_RUNTIME_DIR",
)


def _clean_git_env() -> dict[str, str]:
    """Build a clean git subprocess environment from scratch (no runner/hook leaks)."""
    env = {k: os.environ[k] for k in _MINIMAL_ENV_KEYS if k in os.environ}
    env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(repo: Path, *args: str) -> str:
    """Run a git command in ``repo`` with clean hook/signing config."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(
    tmp_path: Path,
    *,
    origin_url: str = "https://github.com/example-org/silvasonic.git",
) -> tuple[Path, str]:
    """Create a clean temporary Git repository with one commit and an ``origin`` remote."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", "/dev/null")
    (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "--", ".gitignore", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "chore: initial commit")
    _git(repo, "remote", "add", "origin", origin_url)
    return repo, _git(repo, "rev-parse", "HEAD")


def _done(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _strip_inherited_git_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip inherited ``GIT_*``, ``TIERS_*``, ``GITHUB_*``, and push-verified vars."""
    for key in list(os.environ):
        if key.startswith(("GIT_", "TIERS_", "GITHUB_")) or key == "SILVASONIC_PUSH_VERIFIED_SHA":
            monkeypatch.delenv(key, raising=False)


@pytest.mark.unit
class TestParseGithubOwnerRepo:
    """Parsing owner and repository name from the ``origin`` remote URL."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/example-org/silvasonic.git", ("example-org", "silvasonic")),
            ("https://github.com/example-org/silvasonic", ("example-org", "silvasonic")),
            ("https://github.com/example-org/silvasonic/", ("example-org", "silvasonic")),
            ("git@github.com:example-org/silvasonic.git", ("example-org", "silvasonic")),
            ("git@github.com:example-org/silvasonic", ("example-org", "silvasonic")),
            ("ssh://git@github.com/example-org/silvasonic.git", ("example-org", "silvasonic")),
            ("git://github.com/example-org/silvasonic.git", ("example-org", "silvasonic")),
            ("https://github.com/org/name-with.git-dot.git", ("org", "name-with.git-dot")),
        ],
    )
    def test_parses_supported_github_remote_formats(
        self,
        url: str,
        expected: tuple[str, str],
    ) -> None:
        assert attest.parse_github_owner_repo(url) == expected

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "/var/tmp/local-clone",
            "https://gitlab.example/owner/repo.git",
            "https://github.com/only-owner",
            "https://github.com/owner/repo/extra",
            "git@gitlab.example:owner/repo.git",
        ],
    )
    def test_rejects_non_github_or_malformed_urls(self, bad_url: str) -> None:
        with pytest.raises(ValueError, match="GitHub"):
            attest.parse_github_owner_repo(bad_url)


@pytest.mark.unit
class TestAttestGuardsAndFlow:
    """Core attestation contract: clean tree, red pipeline, moved HEAD, green post, dry-run."""

    def test_refuses_dirty_tracked_file(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        (repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
        pipeline_called = False
        gh_calls: list[list[str]] = []

        def fake_pipeline() -> int:
            nonlocal pipeline_called
            pipeline_called = True
            return 0

        def fake_gh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            gh_calls.append(cmd)
            return _done(0)

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=fake_pipeline,
            gh_runner=fake_gh,
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert not pipeline_called
        assert gh_calls == []
        assert "dirty" in capsys.readouterr().err.lower()

    def test_refuses_staged_uncommitted_change(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        (repo / "staged.txt").write_text("new\n", encoding="utf-8")
        _git(repo, "add", "--", "staged.txt")
        gh_calls: list[list[str]] = []

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 0,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert gh_calls == []

    def test_refuses_untracked_unignored_file(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        (repo / "scratch.py").write_text("x = 1\n", encoding="utf-8")
        gh_calls: list[list[str]] = []

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 0,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert gh_calls == []

    def test_allows_gitignored_untracked_file(self, tmp_path: Path) -> None:
        repo, sha = _init_repo(tmp_path)
        (repo / "cache.ignored").write_text("ok\n", encoding="utf-8")
        gh_calls: list[list[str]] = []
        ticks = iter([10.0, 15.0])

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 0,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert len(gh_calls) == 1
        assert f"repos/example-org/silvasonic/statuses/{sha}" in gh_calls[0]

    def test_red_pipeline_posts_nothing_and_preserves_exit_code(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 7,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 7
        assert gh_calls == []
        assert "7" in capsys.readouterr().err

    def test_head_moved_during_run_posts_nothing(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        def pipeline_that_commits() -> int:
            _git(repo, "commit", "-q", "--allow-empty", "-m", "chore: moved head mid-run")
            return 0

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=pipeline_that_commits,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert gh_calls == []
        assert "HEAD" in capsys.readouterr().err

    @pytest.mark.parametrize("dirty_kind", ["modified_tracked", "untracked_file"])
    def test_worktree_dirtied_during_run_posts_nothing(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        dirty_kind: str,
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        def pipeline_that_dirties_tree() -> int:
            if dirty_kind == "modified_tracked":
                (repo / "tracked.txt").write_text("edited mid-run\n", encoding="utf-8")
            else:
                (repo / "stray.txt").write_text("new mid-run\n", encoding="utf-8")
            return 0

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=pipeline_that_dirties_tree,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert gh_calls == []
        assert "dirty" in capsys.readouterr().err.lower()

    def test_green_pipeline_posts_exactly_one_clean_status(self, tmp_path: Path) -> None:
        repo, sha = _init_repo(tmp_path, origin_url="git@github.com:example-org/silvasonic.git")
        gh_calls: list[list[str]] = []
        ticks = iter([100.0, 352.0])  # 252 s = 04:12

        def fake_gh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            gh_calls.append(cmd)
            return _done(0, stdout='{"state": "success"}\n')

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 0,
            gh_runner=fake_gh,
            gh_bin="/usr/bin/gh",
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert len(gh_calls) == 1

        cmd = gh_calls[0]
        assert cmd[:4] == ["/usr/bin/gh", "api", "--method", "POST"]
        assert cmd[4] == f"repos/example-org/silvasonic/statuses/{sha}"

        fields = {
            cmd[i + 1].split("=", 1)[0]: cmd[i + 1].split("=", 1)[1]
            for i in range(len(cmd) - 1)
            if cmd[i] == "-f"
        }
        assert fields["context"] == "local-ci"
        assert fields["state"] == "success"

        description = fields["description"]
        assert description == "full pipeline green locally in 04:12"
        assert re.fullmatch(r"full pipeline green locally in \d{2,}:\d{2}", description)
        assert str(repo) not in description
        assert "/" not in description

    def test_dry_run_runs_pipeline_prints_call_and_posts_nothing(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo, sha = _init_repo(tmp_path)
        pipeline_runs = 0
        gh_calls: list[list[str]] = []
        ticks = iter([0.0, 65.0])  # 01:05

        def fake_pipeline() -> int:
            nonlocal pipeline_runs
            pipeline_runs += 1
            return 0

        code = attest.run_attest(
            dry_run=True,
            cwd=repo,
            pipeline_runner=fake_pipeline,
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert pipeline_runs == 1
        assert gh_calls == []

        out = capsys.readouterr().out
        assert f"repos/example-org/silvasonic/statuses/{sha}" in out
        assert "context=local-ci" in out
        assert "state=success" in out
        assert "full pipeline green locally in 01:05" in out

    def test_gh_failure_returns_non_zero(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo, _ = _init_repo(tmp_path)

        code = attest.run_attest(
            cwd=repo,
            pipeline_runner=lambda: 0,
            gh_runner=lambda _cmd: _done(1, stderr="HTTP 403 Resource not accessible"),
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert "403" in capsys.readouterr().err

    def test_run_full_pipeline_invokes_scripts_ci_py(self, tmp_path: Path) -> None:
        ci_script = tmp_path / "scripts" / "ci.py"
        ci_script.parent.mkdir(parents=True)
        ci_script.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
        assert attest.run_full_pipeline(cwd=tmp_path) == 3

    def test_default_pipeline_runner_invokes_run_full_pipeline(self, tmp_path: Path) -> None:
        repo, sha = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        with patch.object(attest, "run_full_pipeline", return_value=0) as run_pipeline:
            code = attest.run_attest(
                cwd=repo,
                gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
                gh_bin="/usr/bin/gh",
            )

        assert code == 0
        run_pipeline.assert_called_once_with(repo)
        assert len(gh_calls) == 1
        assert f"repos/example-org/silvasonic/statuses/{sha}" in gh_calls[0]

    def test_default_pipeline_runner_failure_stops_before_posting(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        with patch.object(attest, "run_full_pipeline", return_value=5) as run_pipeline:
            code = attest.run_attest(
                cwd=repo,
                gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
                gh_bin="/usr/bin/gh",
            )

        assert code == 5
        run_pipeline.assert_called_once_with(repo)
        assert gh_calls == []

    def test_run_attest_strips_inherited_tiers_base_from_pipeline_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``just attest`` runs full CI and must not inherit ``TIERS_BASE``."""
        repo, _ = _init_repo(tmp_path)
        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        captured_env: dict[str, str] = {}
        real_popen = subprocess.Popen

        class _FakeProc:
            def poll(self) -> int:
                return 0

            def wait(self) -> int:
                return 0

        def fake_popen(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
            if any(str(part).endswith("ci.py") for part in cmd):
                assert kwargs.get("cwd") == repo
                env_arg = kwargs.get("env")
                assert isinstance(env_arg, dict)
                captured_env.update(env_arg)
                return _FakeProc()
            return real_popen(cmd, *args, **kwargs)

        with patch.object(attest.subprocess, "Popen", side_effect=fake_popen):
            code = attest.run_attest(
                cwd=repo,
                gh_runner=lambda _cmd: _done(0),
                gh_bin="/usr/bin/gh",
            )

        assert code == 0
        assert "TIERS_BASE" not in captured_env

    def test_main_propagates_non_zero_exit_code(self) -> None:
        with (
            patch.object(attest, "run_attest", return_value=4) as run_attest_mock,
            pytest.raises(SystemExit) as ended,
        ):
            attest.main(["--dry-run"])
        assert ended.value.code == 4
        run_attest_mock.assert_called_once_with(dry_run=True, remote="origin")


def _pid_alive(pid: int) -> bool:
    """Return True if process ``pid`` still exists (works across PID namespaces)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.unit
class TestAttestSignalHandling:
    """Interrupting ``just attest`` (SIGTERM or Ctrl-C) lets ``ci.py`` end its stage."""

    @pytest.mark.parametrize("signal_mode", ["sigterm", "sigint_group"])
    def test_interrupted_attest_does_not_leave_pipeline_stage_running(
        self,
        tmp_path: Path,
        signal_mode: str,
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        ready_file = tmp_path / "stage.pid"
        stdout_file = tmp_path / "attest.stdout"
        scripts_dir = _ROOT / "scripts"

        stage_script = tmp_path / "stage.py"
        stage_script.write_text(
            textwrap.dedent(
                f"""\
                import os, signal, time
                from pathlib import Path

                signal.signal(signal.SIGINT, signal.SIG_IGN)
                Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
                time.sleep(300)
                """
            ),
            encoding="utf-8",
        )

        stand_in_ci = repo / "scripts" / "ci.py"
        stand_in_ci.parent.mkdir(parents=True, exist_ok=True)
        stand_in_ci.write_text(
            textwrap.dedent(
                f"""\
                import sys
                from pathlib import Path

                sys.path.insert(0, {str(scripts_dir)!r})
                import memory_cap

                memory_cap.cap_available = lambda: False
                memory_cap.GRACE_S = 1.0
                memory_cap.run_capped(
                    [sys.executable, {str(stage_script)!r}],
                    stage="signal-test",
                    cwd=Path.cwd(),
                )
                """
            ),
            encoding="utf-8",
        )
        _git(repo, "add", "--", "scripts/ci.py")
        _git(repo, "commit", "-q", "-m", "test: add stand-in ci.py")

        driver = textwrap.dedent(
            f"""\
            import sys
            from pathlib import Path

            sys.path.insert(0, {str(scripts_dir)!r})
            import attest

            sys.exit(attest.run_attest(dry_run=True, cwd=Path({str(repo)!r})))
            """
        )
        env = {**_clean_git_env(), "CI": "true"}
        with stdout_file.open("w", encoding="utf-8") as out_handle:
            proc = subprocess.Popen(
                [sys.executable, "-c", driver],
                cwd=repo,
                env=env,
                stdout=out_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        stage_pid: int | None = None
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if ready_file.is_file():
                    raw = ready_file.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        stage_pid = int(raw)
                        break
                assert proc.poll() is None, "attest exited before stage started"
                time.sleep(0.05)

            assert stage_pid is not None, "stand-in stage never started"
            assert _pid_alive(stage_pid)

            if signal_mode == "sigterm":
                os.kill(proc.pid, signal.SIGTERM)
            else:
                os.killpg(proc.pid, signal.SIGINT)

            returncode = proc.wait(timeout=15.0)
            assert returncode != 0
            assert "Dry run — would run:" not in stdout_file.read_text(encoding="utf-8")

            gone_deadline = time.monotonic() + 2.0
            while _pid_alive(stage_pid) and time.monotonic() < gone_deadline:
                time.sleep(0.05)
            assert not _pid_alive(stage_pid), (
                f"stage process {stage_pid} outlived interrupted attest ({signal_mode})"
            )
        finally:
            if stage_pid is not None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.kill(stage_pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)


@pytest.mark.unit
class TestJustfileAttestRecipe:
    """``justfile`` exposes ``attest``, ``push``, ``ci-push``, and ``ci-rest``."""

    def test_attest_recipe_forwards_args_with_comment(self) -> None:
        text = (_ROOT / "justfile").read_text(encoding="utf-8")
        pattern = re.compile(
            r"^# [^\n]+\n"
            r"\[positional-arguments\]\n"
            r"attest \*args:\n"
            r'    @\{\{ BOOTSTRAP_PYTHON \}\} scripts/attest\.py "\$@"$',
            re.MULTILINE,
        )
        assert pattern.search(text) is not None

    def test_push_and_ci_split_recipes_exist_in_justfile(self) -> None:
        text = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "ci-push *args:" in text
        assert "scripts/ci.py --mode push" in text
        assert "ci-rest *args:" in text
        assert "scripts/ci.py --mode rest" in text
        # L2: `just push` takes SILVASONIC_HEAVY from the environment only (no /var/tmp default).
        push_pattern = re.compile(
            r"^# [^\n]+\n"
            r"\[positional-arguments\]\n"
            r"push \*args:\n"
            r'    @\{\{ BOOTSTRAP_PYTHON \}\} scripts/attest\.py --push "\$@"$',
            re.MULTILINE,
        )
        assert push_pattern.search(text) is not None
        assert "/var/tmp/silvasonic-heavy" not in text


@pytest.mark.unit
class TestHeavyWrapperAndPushFlow:
    """R4: ``just push`` runs selected CI via ``SILVASONIC_HEAVY``, pushes, and attests."""

    def test_resolve_heavy_wrapper_uses_executable_and_ignores_missing_or_empty(
        self, tmp_path: Path
    ) -> None:
        wrapper = tmp_path / "silvasonic-heavy"
        wrapper.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        assert attest.resolve_heavy_wrapper({"SILVASONIC_HEAVY": str(wrapper)}) == [str(wrapper)]
        assert attest.resolve_heavy_wrapper({"SILVASONIC_HEAVY": ""}) == []
        assert attest.resolve_heavy_wrapper({"SILVASONIC_HEAVY": str(tmp_path / "missing")}) == []
        assert attest.resolve_heavy_wrapper({}) == []
        assert (
            attest.resolve_heavy_wrapper(
                {"SILVASONIC_HEAVY": str(wrapper), "SILVASONIC_HEAVY_ACTIVE": "1"}
            )
            == []
        )

    def test_resolve_heavy_wrapper_refuses_foreign_owner_or_world_writable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: ignore a wrapper in /var/tmp owned by another user or writable by others."""
        wrapper = tmp_path / "silvasonic-heavy"
        wrapper.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
        wrapper.chmod(0o777)
        assert attest.resolve_heavy_wrapper({"SILVASONIC_HEAVY": str(wrapper)}) == []

        wrapper.chmod(0o755)
        real_stat = wrapper.stat()
        foreign_stat = os.stat_result(
            (
                real_stat.st_mode,
                real_stat.st_ino,
                real_stat.st_dev,
                real_stat.st_nlink,
                os.getuid() + 1,
                real_stat.st_gid,
                real_stat.st_size,
                real_stat.st_atime,
                real_stat.st_mtime,
                real_stat.st_ctime,
            )
        )
        orig_stat = Path.stat

        def fake_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if self == wrapper:
                return foreign_stat
            return orig_stat(self, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", fake_stat)
        assert attest.resolve_heavy_wrapper({"SILVASONIC_HEAVY": str(wrapper)}) == []

    def test_run_full_pipeline_ignores_inherited_heavy_wrapper_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inherited SILVASONIC_HEAVY (e.g. in workpack_gate.sh) must not re-enter and deadlock."""
        trap_wrapper = tmp_path / "trap-heavy"
        trap_wrapper.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        trap_wrapper.chmod(0o755)
        ci_script = tmp_path / "scripts" / "ci.py"
        ci_script.parent.mkdir(parents=True)
        ci_script.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")

        monkeypatch.setenv("SILVASONIC_HEAVY", str(trap_wrapper))
        assert attest.run_full_pipeline(cwd=tmp_path) == 3

    def test_run_full_pipeline_wraps_with_silvasonic_heavy_and_exports_tiers_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        marker = tmp_path / "heavy_ran.txt"
        child_env_file = tmp_path / "child_env.txt"
        wrapper = tmp_path / "silvasonic-heavy"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "WRAP:%s\\n" "${{TIERS_BASE:-}}" > "{marker}"\n'
            'exec "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        ci_script = tmp_path / "scripts" / "ci.py"
        ci_script.parent.mkdir(parents=True)
        ci_script.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(child_env_file)!r}).write_text(\n"
            "    f\"HEAVY={os.environ.get('SILVASONIC_HEAVY', '')}|"
            "ACTIVE={os.environ.get('SILVASONIC_HEAVY_ACTIVE', '')}\",\n"
            '    encoding="utf-8",\n'
            ")\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )

        monkeypatch.setenv("SILVASONIC_HEAVY", str(wrapper))
        monkeypatch.delenv("SILVASONIC_HEAVY_ACTIVE", raising=False)
        code = attest.run_full_pipeline(cwd=tmp_path, tiers_base="a" * 40, use_heavy_wrapper=True)
        assert code == 0
        assert marker.read_text(encoding="utf-8").strip() == f"WRAP:{'a' * 40}"
        assert child_env_file.read_text(encoding="utf-8").strip() == "HEAVY=|ACTIVE=1"

    def test_push_default_pipeline_runner_enables_heavy_wrapper(self, tmp_path: Path) -> None:
        repo, sha = _init_repo(tmp_path)
        with patch.object(attest, "run_full_pipeline", return_value=0) as mock_run:
            code = attest.run_push(
                [],
                cwd=repo,
                tiers_base="b" * 40,
                push_runner=lambda _cmd, _env: _done(0),
                gh_runner=lambda _cmd: _done(0),
                gh_bin="/usr/bin/gh",
            )
        assert code == 0
        mock_run.assert_called_once_with(repo, tiers_base="b" * 40, use_heavy_wrapper=True)
        assert sha  # keep sha used

    def test_push_refuses_dirty_tree_before_pipeline_push_or_status(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        (repo / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        events: list[str] = []

        code = attest.run_push(
            ["-u", "origin", "feat/x"],
            cwd=repo,
            pipeline_runner=lambda _base: (events.append("ci"), 0)[1],
            push_runner=lambda _cmd, _env: (events.append("push"), _done(0))[1],
            gh_runner=lambda _cmd: (events.append("gh"), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert events == []

    def test_push_runs_ci_then_pushes_with_args_and_verified_sha_then_attests(
        self, tmp_path: Path
    ) -> None:
        repo, base_sha = _init_repo(tmp_path)
        _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
        _git(repo, "checkout", "-q", "-b", "feat/x")
        (repo / "tracked.txt").write_text("next\n", encoding="utf-8")
        _git(repo, "add", "--", "tracked.txt")
        _git(repo, "commit", "-q", "-m", "chore: next")
        head_sha = _git(repo, "rev-parse", "HEAD")

        events: list[str] = []
        seen_base: list[str] = []
        push_calls: list[tuple[list[str], dict[str, str]]] = []
        gh_calls: list[list[str]] = []
        ticks = iter([10.0, 75.0])

        def fake_ci(tiers_base: str) -> int:
            events.append("ci")
            seen_base.append(tiers_base)
            return 0

        def fake_push(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            events.append("push")
            push_calls.append((cmd, env))
            return _done(0)

        def fake_gh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            events.append("gh")
            gh_calls.append(cmd)
            return _done(0)

        code = attest.run_push(
            ["-u", "origin", "feat/x"],
            cwd=repo,
            pipeline_runner=fake_ci,
            push_runner=fake_push,
            gh_runner=fake_gh,
            gh_bin="/usr/bin/gh",
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert events == ["ci", "push", "gh"]
        assert seen_base == [base_sha]
        assert push_calls[0][0] == ["git", "push", "-u", "origin", "feat/x"]
        assert push_calls[0][1].get("SILVASONIC_PUSH_VERIFIED_SHA") == head_sha
        assert f"repos/example-org/silvasonic/statuses/{head_sha}" in gh_calls[0]

    def test_push_aborts_before_attest_when_git_push_fails(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        gh_calls: list[list[str]] = []

        code = attest.run_push(
            [],
            cwd=repo,
            pipeline_runner=lambda _base: 0,
            push_runner=lambda _cmd, _env: _done(128, stderr="rejected"),
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 128
        assert gh_calls == []

    def test_push_aborts_before_push_when_head_moves_during_ci(self, tmp_path: Path) -> None:
        repo, _ = _init_repo(tmp_path)
        push_called = False
        gh_called = False

        def moving_ci(_base: str) -> int:
            _git(repo, "commit", "-q", "--allow-empty", "-m", "chore: moved")
            return 0

        def fake_push(_cmd: list[str], _env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            nonlocal push_called
            push_called = True
            return _done(0)

        def fake_gh(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
            nonlocal gh_called
            gh_called = True
            return _done(0)

        code = attest.run_push(
            [],
            cwd=repo,
            pipeline_runner=moving_ci,
            push_runner=fake_push,
            gh_runner=fake_gh,
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert not push_called
        assert not gh_called

    def test_push_dry_run_prints_push_and_gh_without_executing_either(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo, sha = _init_repo(tmp_path)
        _git(repo, "checkout", "-q", "-b", "feat/x")
        ticks = iter([0.0, 30.0])
        push_called = False
        gh_called = False

        code = attest.run_push(
            ["-u", "origin", "feat/x"],
            dry_run=True,
            cwd=repo,
            pipeline_runner=lambda _base: 0,
            push_runner=lambda _c, _e: (_ for _ in ()).throw(AssertionError("must not push")),
            gh_runner=lambda _c: (_ for _ in ()).throw(AssertionError("must not attest")),
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert not push_called
        assert not gh_called
        out = capsys.readouterr().out
        assert "git push -u origin feat/x" in out
        assert f"repos/example-org/silvasonic/statuses/{sha}" in out

    def test_push_refuses_non_head_refspec_before_ci_push_or_attest(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo, _base = _init_repo(tmp_path)
        _git(repo, "branch", "other")
        (repo / "tracked.txt").write_text("newer\n", encoding="utf-8")
        _git(repo, "add", "--", "tracked.txt")
        _git(repo, "commit", "-q", "-m", "chore: head ahead of other")

        events: list[str] = []
        code = attest.run_push(
            ["origin", "other:main"],
            cwd=repo,
            pipeline_runner=lambda _base: (events.append("ci"), 0)[1],
            push_runner=lambda _cmd, _env: (events.append("push"), _done(0))[1],
            gh_runner=lambda _cmd: (events.append("gh"), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert events == []
        err = capsys.readouterr().err
        assert "other:main" in err
        assert "HEAD" in err

    @pytest.mark.parametrize(
        "push_args",
        [
            ["origin", ":old-branch"],
            ["--delete", "origin", "old-branch"],
            ["-d", "origin", "old-branch"],
            ["--all"],
            ["--mirror"],
            ["--tags"],
            ["-n"],
            ["-n", "origin", "HEAD"],
            ["--dry-run"],
            ["-un", "origin", "HEAD"],
        ],
    )
    def test_push_refuses_delete_or_multi_ref_flags_before_ci_push_or_attest(
        self, tmp_path: Path, push_args: list[str]
    ) -> None:
        repo, _ = _init_repo(tmp_path)
        events: list[str] = []
        code = attest.run_push(
            push_args,
            cwd=repo,
            pipeline_runner=lambda _base: (events.append("ci"), 0)[1],
            push_runner=lambda _cmd, _env: (events.append("push"), _done(0))[1],
            gh_runner=lambda _cmd: (events.append("gh"), _done(0))[1],
            gh_bin="/usr/bin/gh",
        )
        assert code == 1
        assert events == []

    def test_split_push_argv_treats_short_n_as_dry_run_and_keeps_post_dash_dry_run_forwarded(
        self,
    ) -> None:
        """L4: ``just push -n`` triggers dry-run; ``-- --dry-run`` stays forwarded to be refused."""
        dry_n, fwd_n = attest._split_push_argv(["-n", "origin"])
        assert dry_n is True
        assert fwd_n == ["origin"]

        dry_after, fwd_after = attest._split_push_argv(["--", "--dry-run", "origin"])
        assert dry_after is False
        assert fwd_after == ["--dry-run", "origin"]

    @pytest.mark.parametrize(
        "push_args",
        [
            ["origin", "HEAD:main"],
            ["origin", "+HEAD:refs/heads/feat/x"],
        ],
    )
    def test_push_allows_explicit_head_refspecs(self, tmp_path: Path, push_args: list[str]) -> None:
        repo, _ = _init_repo(tmp_path)
        code = attest.run_push(
            push_args,
            cwd=repo,
            pipeline_runner=lambda _base: 0,
            push_runner=lambda _cmd, _env: _done(0),
            gh_runner=lambda _cmd: _done(0),
            gh_bin="/usr/bin/gh",
        )
        assert code == 0

    def test_push_ignores_inherited_tiers_base_env_and_labels_narrowed_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inherited ``TIERS_BASE`` must never narrow ``just push`` past ``<remote>/main``."""
        repo, base_sha = _init_repo(tmp_path)
        _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)

        api_file = repo / "services" / "api" / "src" / "silvasonic" / "api" / "x.py"
        api_file.parent.mkdir(parents=True, exist_ok=True)
        api_file.write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "--", str(api_file.relative_to(repo)))
        _git(repo, "commit", "-q", "-m", "feat: api change")
        api_sha = _git(repo, "rev-parse", "HEAD")

        (repo / "README.md").write_text("docs follow-up\n", encoding="utf-8")
        _git(repo, "add", "--", "README.md")
        _git(repo, "commit", "-q", "-m", "docs: note")

        # Stale TIERS_BASE pointing at api_sha would hide the API commit if honoured.
        monkeypatch.setenv("TIERS_BASE", api_sha)
        seen_base: list[str] = []
        gh_calls: list[list[str]] = []
        ticks = iter([0.0, 42.0])

        code = attest.run_push(
            [],
            cwd=repo,
            pipeline_runner=lambda base: (seen_base.append(base), 0)[1],
            push_runner=lambda _cmd, _env: _done(0),
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
            clock=lambda: next(ticks),
        )
        assert code == 0
        assert seen_base == [base_sha]
        desc_args = [arg for arg in gh_calls[0] if arg.startswith("description=")]
        assert len(desc_args) == 1
        desc = desc_args[0].removeprefix("description=")
        assert "selected tiers" in desc
        assert base_sha[:12] in desc
        assert "full pipeline" not in desc

    def test_push_description_says_full_pipeline_when_base_is_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a merge-base, ``just push`` runs full CI and labels it as full pipeline."""
        repo, _ = _init_repo(tmp_path)
        monkeypatch.delenv("TIERS_BASE", raising=False)
        gh_calls: list[list[str]] = []
        ticks = iter([0.0, 15.0])

        code = attest.run_push(
            [],
            cwd=repo,
            pipeline_runner=lambda _base: 0,
            push_runner=lambda _cmd, _env: _done(0),
            gh_runner=lambda cmd: (gh_calls.append(cmd), _done(0))[1],
            gh_bin="/usr/bin/gh",
            clock=lambda: next(ticks),
        )
        assert code == 0
        desc_args = [arg for arg in gh_calls[0] if arg.startswith("description=")]
        assert desc_args == ["description=full pipeline green locally in 00:15"]
