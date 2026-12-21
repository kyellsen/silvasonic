"""Unit tests for scripts/common.py — group membership and Git hook checks.

Verifies the 3-state logic (exists, is_in_db, is_active) that setup.py
uses to determine whether the host user has the required groups (audio,
dialout) configured correctly, and where the scripts look for the Git
hooks in a main checkout and in a linked worktree.  All OS-level calls
are mocked.
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import common
import pytest
from common import (
    check_group_membership,
    configure_podman_env,
    ensure_initialized,
    git_hooks_dir,
    group_exists,
    is_linked_worktree,
)

# ── group_exists ──────────────────────────────────────────────────────────────


@pytest.mark.unit
class TestGroupExists:
    """Verify group_exists() correctly queries /etc/group via grp module."""

    def test_existing_group_returns_true(self) -> None:
        """A group that exists in /etc/group returns True."""
        mock_entry = MagicMock()
        mock_entry.gr_gid = 29
        with patch("common.grp.getgrnam", return_value=mock_entry):
            assert group_exists("audio") is True

    def test_missing_group_returns_false(self) -> None:
        """A group not in /etc/group (e.g. 'gpio' on Fedora) returns False."""
        with patch("common.grp.getgrnam", side_effect=KeyError("gpio")):
            assert group_exists("gpio") is False


# ── check_group_membership ────────────────────────────────────────────────────


@pytest.mark.unit
class TestCheckGroupMembership:
    """Verify the 3-state group membership check for cross-distro robustness."""

    def test_nonexistent_group_returns_triple_false(self) -> None:
        """If the group doesn't exist on this distro, all three states are False."""
        with patch("common.group_exists", return_value=False):
            exists, in_db, active = check_group_membership("gpio", "testuser")

        assert exists is False
        assert in_db is False
        assert active is False

    def test_user_active_in_group(self) -> None:
        """User is in the group AND it's active in the current shell session."""
        audio_gid = 29
        mock_grp_audio = MagicMock(gr_gid=audio_gid, gr_name="audio", gr_mem=["testuser"])
        mock_grp_primary = MagicMock(gr_gid=1000, gr_name="testuser")

        with (
            patch("common.group_exists", return_value=True),
            patch("common.os.getgroups", return_value=[1000, audio_gid]),
            patch(
                "common.grp.getgrgid",
                side_effect=lambda gid: {
                    1000: mock_grp_primary,
                    audio_gid: mock_grp_audio,
                }[gid],
            ),
            patch("common.grp.getgrall", return_value=[mock_grp_audio]),
            patch("common.pwd.getpwnam", return_value=MagicMock(pw_gid=1000)),
        ):
            exists, in_db, active = check_group_membership("audio", "testuser")

        assert exists is True
        assert in_db is True
        assert active is True

    def test_user_in_db_but_not_active(self) -> None:
        """User added to group in /etc/group but hasn't re-logged (needs reboot)."""
        audio_gid = 29
        mock_grp_audio = MagicMock(gr_gid=audio_gid, gr_name="audio", gr_mem=["testuser"])
        mock_grp_primary = MagicMock(gr_gid=1000, gr_name="testuser")

        with (
            patch("common.group_exists", return_value=True),
            # Current shell session does NOT have audio group
            patch("common.os.getgroups", return_value=[1000]),
            patch("common.grp.getgrgid", return_value=mock_grp_primary),
            patch("common.grp.getgrall", return_value=[mock_grp_audio]),
            patch("common.pwd.getpwnam", return_value=MagicMock(pw_gid=1000)),
        ):
            exists, in_db, active = check_group_membership("audio", "testuser")

        assert exists is True
        assert in_db is True
        assert active is False

    def test_user_not_in_group_at_all(self) -> None:
        """Group exists but user is not a member anywhere."""
        audio_gid = 29
        # audio group exists but "testuser" is not in gr_mem
        mock_grp_audio = MagicMock(gr_gid=audio_gid, gr_name="audio", gr_mem=["otheruser"])
        mock_grp_primary = MagicMock(gr_gid=1000, gr_name="testuser")

        with (
            patch("common.group_exists", return_value=True),
            patch("common.os.getgroups", return_value=[1000]),
            patch("common.grp.getgrgid", return_value=mock_grp_primary),
            patch("common.grp.getgrall", return_value=[mock_grp_audio]),
            patch("common.pwd.getpwnam", return_value=MagicMock(pw_gid=1000)),
        ):
            exists, in_db, active = check_group_membership("audio", "testuser")

        assert exists is True
        assert in_db is False
        assert active is False

    def test_user_defaults_to_env_user(self) -> None:
        """When user=None, falls back to $USER environment variable."""
        with (
            patch("common.group_exists", return_value=False),
            patch.dict("os.environ", {"USER": "pi"}),
        ):
            exists, _, _ = check_group_membership("gpio")

        # group_exists returns False, so we short-circuit — the important
        # thing is that it didn't crash when user was None
        assert exists is False


# ── Git hooks: main checkout and linked worktree ──────────────────────────────


def _git_answers(
    answers: dict[tuple[str, ...], list[str] | None],
) -> Callable[..., list[str] | None]:
    """Stand in for ``git rev-parse`` with the lines Git prints per argument list."""

    def _rev_parse(*args: str) -> list[str] | None:
        return answers[args]

    return _rev_parse


def _main_checkout(root: Path, *, hooks: bool) -> dict[tuple[str, ...], list[str] | None]:
    """Lay out a main checkout and return what Git prints inside it."""
    (root / ".venv").mkdir(parents=True)
    (root / ".git" / "hooks").mkdir(parents=True)
    if hooks:
        (root / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    return {
        ("--git-path", "hooks"): [".git/hooks"],
        ("--git-dir", "--git-common-dir"): [".git", ".git"],
    }


def _linked_worktree(
    main: Path, worktree: Path, *, hooks: bool
) -> dict[tuple[str, ...], list[str] | None]:
    """Lay out a linked worktree of ``main`` and return what Git prints inside it."""
    _main_checkout(main, hooks=hooks)
    git_dir = main / ".git" / "worktrees" / worktree.name
    git_dir.mkdir(parents=True)
    (worktree / ".venv").mkdir(parents=True)
    # In a linked worktree ``.git`` is a file that names the Git directory.
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
    return {
        ("--git-path", "hooks"): [str(main / ".git" / "hooks")],
        ("--git-dir", "--git-common-dir"): [str(git_dir), str(main / ".git")],
    }


@pytest.mark.unit
class TestGitHooksLocation:
    """Verify the hook directory and the worktree test follow Git's own answers."""

    def test_main_checkout(self, tmp_path: Path) -> None:
        """A main checkout keeps its hooks in ``.git/hooks`` and is no worktree."""
        answers = _main_checkout(tmp_path, hooks=True)
        with (
            patch("common._PROJECT_ROOT", tmp_path),
            patch("common._git_config_get", return_value=None),
            patch("common._git_rev_parse", side_effect=_git_answers(answers)),
        ):
            assert git_hooks_dir() == tmp_path / ".git" / "hooks"
            assert is_linked_worktree() is False

    def test_configured_hooks_path_takes_precedence(self, tmp_path: Path) -> None:
        """``core.hooksPath`` resolves relative to the project root."""
        with (
            patch("common._PROJECT_ROOT", tmp_path),
            patch("common._git_config_get", return_value="scripts/git-hooks"),
        ):
            assert git_hooks_dir() == tmp_path / "scripts" / "git-hooks"

    def test_linked_worktree(self, tmp_path: Path) -> None:
        """A linked worktree uses the main checkout's hooks and is recognised."""
        main, worktree = tmp_path / "main", tmp_path / "wt"
        answers = _linked_worktree(main, worktree, hooks=True)
        with (
            patch("common._PROJECT_ROOT", worktree),
            patch("common._git_config_get", return_value=None),
            patch("common._git_rev_parse", side_effect=_git_answers(answers)),
        ):
            assert git_hooks_dir() == main / ".git" / "hooks"
            assert is_linked_worktree() is True

    def test_outside_a_repository(self, tmp_path: Path) -> None:
        """Without a repository there is no hook directory and no worktree."""
        with (
            patch("common._PROJECT_ROOT", tmp_path),
            patch("common._git_rev_parse", return_value=None),
        ):
            assert git_hooks_dir() is None
            assert is_linked_worktree() is False

    def test_rev_parse_asks_git_in_the_project_root(self, tmp_path: Path) -> None:
        """The answers come from ``git rev-parse`` run in the project root."""
        from common import _git_rev_parse

        done = subprocess.CompletedProcess(args=[], returncode=0, stdout=".git/hooks\n", stderr="")
        with (
            patch("common._PROJECT_ROOT", tmp_path),
            patch("common.subprocess.run", return_value=done) as run,
        ):
            assert _git_rev_parse("--git-path", "hooks") == [".git/hooks"]

        assert run.call_args.args[0] == ["git", "rev-parse", "--git-path", "hooks"]
        assert run.call_args.kwargs["cwd"] == tmp_path

    @pytest.mark.parametrize(
        "outcome",
        [
            OSError("git not found"),
            subprocess.CompletedProcess(args=[], returncode=128, stdout="", stderr="fatal"),
        ],
        ids=["git-missing", "not-a-repository"],
    )
    def test_rev_parse_failure_is_none(self, outcome: object) -> None:
        """A missing Git or a directory outside any repository yields ``None``."""
        from common import _git_rev_parse

        run = (
            MagicMock(side_effect=outcome)
            if isinstance(outcome, Exception)
            else MagicMock(return_value=outcome)
        )
        with patch("common.subprocess.run", run):
            assert _git_rev_parse("--git-dir") is None


@pytest.mark.unit
class TestEnsureInitializedHooks:
    """Verify when a missing hook makes a ``just`` recipe run the setup."""

    @staticmethod
    def _run(root: Path, answers: dict[tuple[str, ...], list[str] | None]) -> MagicMock:
        """Call ensure_initialized() in ``root`` and return the mocked setup call."""
        done = subprocess.CompletedProcess(args=[], returncode=0)
        with (
            patch("common._PROJECT_ROOT", root),
            patch("common._git_config_get", return_value=None),
            patch("common._git_rev_parse", side_effect=_git_answers(answers)),
            patch("common.subprocess.run", return_value=done) as setup,
        ):
            ensure_initialized()
        return setup

    def test_main_checkout_with_hooks_skips_setup(self, tmp_path: Path) -> None:
        """Hooks in place: nothing runs."""
        setup = self._run(tmp_path, _main_checkout(tmp_path, hooks=True))
        setup.assert_not_called()

    def test_main_checkout_without_hooks_runs_setup(self, tmp_path: Path) -> None:
        """A main checkout without hooks installs them through the setup."""
        setup = self._run(tmp_path, _main_checkout(tmp_path, hooks=False))
        setup.assert_called_once()
        assert setup.call_args.args[0][1].endswith("setup.py")

    def test_worktree_sees_the_main_checkouts_hooks(self, tmp_path: Path) -> None:
        """A worktree finds the shared hooks although its ``.git`` is a file."""
        main, worktree = tmp_path / "main", tmp_path / "wt"
        setup = self._run(worktree, _linked_worktree(main, worktree, hooks=True))
        setup.assert_not_called()

    def test_worktree_without_hooks_does_not_run_setup(self, tmp_path: Path) -> None:
        """Missing shared hooks are the main checkout's to install, not a worktree's."""
        main, worktree = tmp_path / "main", tmp_path / "wt"
        setup = self._run(worktree, _linked_worktree(main, worktree, hooks=False))
        setup.assert_not_called()


# ── configure_podman_env ──────────────────────────────────────────────────────


@pytest.mark.unit
class TestConfigurePodmanEnv:
    """Verify automatic rootless Podman socket detection for worktrees without .env."""

    def test_preserves_existing_docker_host(self, tmp_path: Path) -> None:
        """Explicit DOCKER_HOST (e.g. Docker Desktop or CI) is left untouched."""
        env = {"DOCKER_HOST": "unix:///var/run/docker.sock"}
        with patch("common.load_env_value") as load_env:
            configure_podman_env(env, runtime_dir=tmp_path)

        assert env == {"DOCKER_HOST": "unix:///var/run/docker.sock"}
        load_env.assert_not_called()

    def test_reads_docker_host_and_ryuk_from_dotenv(self, tmp_path: Path) -> None:
        """When .env defines DOCKER_HOST, it takes precedence over socket probing."""
        env: dict[str, str] = {}
        values = {
            "DOCKER_HOST": "unix:///custom/podman.sock",
            "TESTCONTAINERS_RYUK_DISABLED": "true",
        }
        with patch("common.load_env_value", side_effect=values.get):
            configure_podman_env(env, runtime_dir=tmp_path)

        assert env == values

    def test_detects_rootless_podman_socket_from_runtime_dir(self, tmp_path: Path) -> None:
        """Without DOCKER_HOST or .env, falls back to <runtime_dir>/podman/podman.sock."""
        sock = tmp_path / "podman" / "podman.sock"
        sock.parent.mkdir(parents=True)
        sock.touch()

        env: dict[str, str] = {}
        with patch("common.load_env_value", return_value=None):
            configure_podman_env(env, runtime_dir=tmp_path)

        assert env == {
            "DOCKER_HOST": f"unix://{sock}",
            "TESTCONTAINERS_RYUK_DISABLED": "true",
        }

    def test_preserves_explicit_ryuk_setting_when_autodetecting_podman(
        self, tmp_path: Path
    ) -> None:
        """An explicit TESTCONTAINERS_RYUK_DISABLED value is not overwritten."""
        sock = tmp_path / "podman" / "podman.sock"
        sock.parent.mkdir(parents=True)
        sock.touch()

        env = {"TESTCONTAINERS_RYUK_DISABLED": "false"}
        with patch("common.load_env_value", return_value=None):
            configure_podman_env(env, runtime_dir=tmp_path)

        assert env == {
            "DOCKER_HOST": f"unix://{sock}",
            "TESTCONTAINERS_RYUK_DISABLED": "false",
        }

    def test_noop_when_no_socket_and_no_dotenv(self, tmp_path: Path) -> None:
        """When neither .env nor a rootless Podman socket exists, env stays empty."""
        env: dict[str, str] = {}
        with patch("common.load_env_value", return_value=None):
            configure_podman_env(env, runtime_dir=tmp_path)

        assert env == {}


# ── configure_test_tmpdir ─────────────────────────────────────────────────────


def _write_mounts(tmp_path: Path, lines: list[str]) -> Path:
    """Write a synthetic ``/proc/mounts`` file inside *tmp_path*."""
    mounts = tmp_path / "proc_mounts"
    mounts.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return mounts


@pytest.mark.unit
class TestConfigureTestTmpdir:
    """R4: redirect pytest TMPDIR to a private on-disk directory when /tmp is tmpfs."""

    def test_default_base_dir_is_var_tmp(self) -> None:
        assert str(common.TEST_TMPDIR_BASE) == "/var/tmp"

    def test_explicit_tmpdir_wins_and_creates_nothing(self, tmp_path: Path) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        mounts = _write_mounts(tmp_path, ["tmpfs /tmp tmpfs rw 0 0"])
        env = {"TMPDIR": str(tmp_path / "explicit")}

        result = common.configure_test_tmpdir(env, base_dir=base, mounts_file=mounts)

        assert result is None
        assert env == {"TMPDIR": str(tmp_path / "explicit")}
        assert list(base.iterdir()) == []

    @pytest.mark.parametrize(
        "mount_lines",
        [
            ["/dev/sda1 / ext4 rw 0 0"],
            ["/dev/sda1 / ext4 rw 0 0", "/dev/sda2 /tmp ext4 rw 0 0"],
            ["tmpfs /tmp tmpfs rw 0 0", "/dev/sda2 /tmp ext4 rw 0 0"],
        ],
        ids=["root_ext4_only", "tmp_ext4", "tmp_overmounted_by_ext4"],
    )
    def test_noop_when_tmp_is_not_tmpfs(self, tmp_path: Path, mount_lines: list[str]) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        mounts = _write_mounts(tmp_path, mount_lines)
        env: dict[str, str] = {}

        result = common.configure_test_tmpdir(env, base_dir=base, mounts_file=mounts)

        assert result is None
        assert env == {}
        assert list(base.iterdir()) == []

    @pytest.mark.parametrize(
        "mount_lines",
        [
            ["/dev/sda1 / btrfs rw 0 0", "tmpfs /tmp tmpfs rw,nosuid,nodev 0 0"],
            ["/dev/sda1 / ext4 rw 0 0", "/dev/sda2 /tmp ext4 rw 0 0", "tmpfs /tmp tmpfs rw 0 0"],
        ],
        ids=["standard_tmpfs", "tmp_overmounted_by_tmpfs"],
    )
    def test_creates_mode_0700_dir_and_sets_tmpdir_when_tmp_is_tmpfs(
        self, tmp_path: Path, mount_lines: list[str]
    ) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        mounts = _write_mounts(tmp_path, mount_lines)
        env: dict[str, str] = {}
        uid = os.getuid()

        result = common.configure_test_tmpdir(env, uid=uid, base_dir=base, mounts_file=mounts)

        expected = base / f"silvasonic-tests-{uid}"
        assert result == expected
        assert env["TMPDIR"] == str(expected)
        assert expected.is_dir()
        assert stat.S_IMODE(expected.stat().st_mode) == 0o700

    def test_tightens_existing_owned_dir_mode_to_0700(self, tmp_path: Path) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        uid = os.getuid()
        existing = base / f"silvasonic-tests-{uid}"
        existing.mkdir(mode=0o755)
        existing.chmod(0o755)
        mounts = _write_mounts(tmp_path, ["tmpfs /tmp tmpfs rw 0 0"])
        env: dict[str, str] = {}

        result = common.configure_test_tmpdir(env, uid=uid, base_dir=base, mounts_file=mounts)

        assert result == existing
        assert env["TMPDIR"] == str(existing)
        assert stat.S_IMODE(existing.stat().st_mode) == 0o700

    def test_refuses_directory_owned_by_someone_else(self, tmp_path: Path) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        other_uid = os.getuid() + 1
        foreign = base / f"silvasonic-tests-{other_uid}"
        foreign.mkdir(mode=0o755)
        foreign.chmod(0o755)
        mounts = _write_mounts(tmp_path, ["tmpfs /tmp tmpfs rw 0 0"])
        env: dict[str, str] = {}

        with pytest.raises(PermissionError, match="owned by uid"):
            common.configure_test_tmpdir(env, uid=other_uid, base_dir=base, mounts_file=mounts)

        assert "TMPDIR" not in env
        assert stat.S_IMODE(foreign.stat().st_mode) == 0o755

    @pytest.mark.parametrize("kind", ["symlink", "regular_file"])
    def test_refuses_symlink_or_non_directory(self, tmp_path: Path, kind: str) -> None:
        base = tmp_path / "var_tmp"
        base.mkdir()
        uid = os.getuid()
        target = base / f"silvasonic-tests-{uid}"
        if kind == "symlink":
            real_dir = tmp_path / "real"
            real_dir.mkdir(mode=0o700)
            target.symlink_to(real_dir)
        else:
            target.write_text("not a directory\n", encoding="utf-8")

        mounts = _write_mounts(tmp_path, ["tmpfs /tmp tmpfs rw 0 0"])
        env: dict[str, str] = {}

        with pytest.raises(PermissionError):
            common.configure_test_tmpdir(env, uid=uid, base_dir=base, mounts_file=mounts)

        assert "TMPDIR" not in env
