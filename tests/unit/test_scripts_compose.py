"""Unit tests for scripts/compose.py — the podman-compose wrapper."""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from compose import (
    RUNTIME_SUBDIRS,
    RUNTIME_VAR,
    TIER1_OOM_SCORE_ADJ,
    compose,
    prepare_runtime_dir,
    runtime_path,
)


@pytest.mark.unit
class TestTier1OomPriority:
    """Every container compose starts gets the Tier 1 OOM score (ADR-0020)."""

    def test_oom_score_passed_to_podman(self) -> None:
        """podman-compose ignores the compose key, so the score goes in as a run argument."""
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.run_command") as run,
        ):
            compose("up", "-d")

        cmd = run.call_args.args[0]
        assert cmd[0] == "podman-compose"
        assert f"--podman-run-args=--oom-score-adj={TIER1_OOM_SCORE_ADJ}" in cmd
        # Global options precede the subcommand
        assert cmd.index("up") > cmd.index("-f")
        assert cmd[-2:] == ["up", "-d"]

    def test_tier1_sits_between_recorder_and_workers(self) -> None:
        """Above the Recorder's rootless floor (0 or 200), below the workers' 500."""
        assert 200 < TIER1_OOM_SCORE_ADJ < 500


@pytest.mark.unit
class TestRuntimeDirectory:
    """compose() creates the runtime directory of ADR-0041 §5 before podman-compose."""

    def test_configured_path_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """SILVASONIC_RUNTIME_PATH names the directory."""
        monkeypatch.setenv(RUNTIME_VAR, str(tmp_path / "rt"))
        assert runtime_path() == tmp_path / "rt"

    def test_default_is_in_the_user_runtime_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset, the directory is silvasonic in $XDG_RUNTIME_DIR."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
        with patch("compose.load_env_value", return_value=None):
            assert runtime_path() == Path("/run/user/4242/silvasonic")

    def test_env_file_value_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A path set in .env counts when the environment has none."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        with patch("compose.load_env_value", return_value="/srv/rt"):
            assert runtime_path() == Path("/srv/rt")

    def test_up_creates_every_tier1_subdirectory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Podman refuses a missing mount source; a tmpfs is empty after boot."""
        monkeypatch.setenv(RUNTIME_VAR, str(tmp_path / "rt"))
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.run_command"),
        ):
            compose("up", "-d")
        assert sorted(p.name for p in (tmp_path / "rt").iterdir()) == sorted(RUNTIME_SUBDIRS)
        assert os.environ[RUNTIME_VAR] == str(tmp_path / "rt")

    def test_unmakeable_directory_does_not_stop_the_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``down`` must still run when the directory cannot be made."""
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(RUNTIME_VAR, str(blocker / "rt"))
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.run_command") as run,
        ):
            compose("down")
        run.assert_called_once()

    def test_an_unmakeable_directory_falls_back_to_the_temporary_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: the stack starts anyway; the status files go elsewhere."""
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(RUNTIME_VAR, str(blocker / "rt"))
        with patch("compose.tempfile.gettempdir", return_value=str(tmp_path / "tmp")):
            path = prepare_runtime_dir()
        assert path == tmp_path / "tmp" / f"silvasonic-runtime-{os.getuid()}"
        assert sorted(p.name for p in path.iterdir()) == sorted(RUNTIME_SUBDIRS)
        assert os.environ[RUNTIME_VAR] == str(path)

    def test_a_foreign_or_linked_temporary_directory_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A name in /tmp someone else made is not used; the checkout's .tmp is."""
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(RUNTIME_VAR, str(blocker / "rt"))
        temporary = tmp_path / "tmp"
        temporary.mkdir()
        (temporary / f"silvasonic-runtime-{os.getuid()}").symlink_to(tmp_path)
        with (
            patch("compose.tempfile.gettempdir", return_value=str(temporary)),
            patch("compose.PROJECT_ROOT", tmp_path / "checkout"),
        ):
            path = prepare_runtime_dir()
        assert path == tmp_path / "checkout" / ".tmp" / "runtime"
        assert (path / "api").is_dir()

    def test_an_existing_directory_is_closed_to_others(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L-c: a directory made earlier with a permissive mode is made private."""
        runtime = tmp_path / "rt"
        runtime.mkdir(mode=0o777)
        runtime.chmod(0o777)
        monkeypatch.setenv(RUNTIME_VAR, str(runtime))
        assert prepare_runtime_dir() == runtime
        assert runtime.stat().st_mode & 0o777 == 0o700

    def test_a_linked_subdirectory_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L-c: Podman's bind would follow a link in place of a Tier 1 subdirectory."""
        runtime = tmp_path / "rt"
        runtime.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (runtime / "api").symlink_to(elsewhere)
        monkeypatch.setenv(RUNTIME_VAR, str(runtime))
        with patch("compose.tempfile.gettempdir", return_value=str(tmp_path / "tmp")):
            path = prepare_runtime_dir()
        assert path == tmp_path / "tmp" / f"silvasonic-runtime-{os.getuid()}"
        assert not (path / "api").is_symlink()

    def test_with_no_directory_at_all_the_configured_path_is_exported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing can be made: ``down`` and ``logs`` still get a path to run with."""
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(RUNTIME_VAR, str(blocker / "rt"))
        with (
            patch("compose.tempfile.gettempdir", return_value=str(blocker)),
            patch("compose.PROJECT_ROOT", blocker),
        ):
            assert prepare_runtime_dir() == blocker / "rt"

    def test_every_compose_subdirectory_is_made(self) -> None:
        """Each runtime subdirectory compose.yml mounts is one compose() creates."""
        text = (Path(__file__).resolve().parents[2] / "compose.yml").read_text(encoding="utf-8")
        mounted = set(re.findall(r"\$\{SILVASONIC_RUNTIME_PATH\}/([A-Za-z0-9._-]+):", text))
        assert mounted == set(RUNTIME_SUBDIRS)
