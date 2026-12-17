"""Unit tests for scripts/compose.py — the podman-compose wrapper."""

from __future__ import annotations

import collections
import importlib
import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

import compose as compose_mod
import pytest
import yaml
from compose import (
    RUNTIME_SUBDIRS,
    RUNTIME_VAR,
    TIER1_OOM_SCORE_ADJ,
    compose,
    prepare_runtime_dir,
    runtime_path,
)
from silvasonic.core import paths as core_paths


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

    def test_default_matches_native_recorder_runtime_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unset, the directory is /run/silvasonic to match the native Recorder unit."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
        with patch("compose.load_env_value", return_value=None):
            assert runtime_path() == Path("/run/silvasonic")

    def test_default_runtime_path_falls_back_to_xdg_runtime_dir_when_unmakeable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unset on a dev machine without /run/silvasonic, fall back to $XDG_RUNTIME_DIR."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        real_make = compose_mod._make_runtime_dir

        def refuse_system_run(path: Path) -> None:
            if path == Path("/run/silvasonic"):
                raise PermissionError("Permission denied: '/run/silvasonic'")
            real_make(path)

        with (
            patch("compose.load_env_value", return_value=None),
            patch("compose._make_runtime_dir", side_effect=refuse_system_run) as mock_make,
        ):
            path = prepare_runtime_dir()

        assert mock_make.call_args_list[0].args == (Path("/run/silvasonic"),)
        assert path == xdg / "silvasonic"
        assert sorted(p.name for p in path.iterdir()) == sorted(RUNTIME_SUBDIRS)

    def test_default_fallback_to_xdg_runtime_dir_is_quiet(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L6: dev fallback from unset default /run/silvasonic to XDG tmpfs prints no errors."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        real_make = compose_mod._make_runtime_dir

        def refuse_system_run(path: Path) -> None:
            if path == Path("/run/silvasonic"):
                raise PermissionError("Permission denied: '/run/silvasonic'")
            real_make(path)

        with (
            patch("compose.load_env_value", return_value=None),
            patch("compose._make_runtime_dir", side_effect=refuse_system_run),
        ):
            path = prepare_runtime_dir()

        captured = capsys.readouterr()
        assert path == xdg / "silvasonic"
        assert captured.err == ""

    def test_existing_foreign_owned_default_runtime_dir_reports_to_stderr(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L2: an existing default runtime dir owned by another user is never quietly bypassed."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))

        fake_run = tmp_path / "run-silvasonic"
        fake_run.mkdir(mode=0o755)
        monkeypatch.setattr(compose_mod, "DEFAULT_RUNTIME_PATH", fake_run)

        real_lstat = Path.lstat
        foreign_uid = os.getuid() + 1

        def fake_lstat(self: Path) -> os.stat_result:
            st = real_lstat(self)
            if self == fake_run:
                return os.stat_result(
                    (
                        st.st_mode,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        foreign_uid,
                        st.st_gid,
                        st.st_size,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        monkeypatch.setattr(Path, "lstat", fake_lstat)
        with patch("compose.load_env_value", return_value=None):
            path = prepare_runtime_dir()

        captured = capsys.readouterr()
        assert path == xdg / "silvasonic"
        assert str(fake_run) in captured.err
        assert "not a directory of this user" in captured.err
        assert str(xdg / "silvasonic") in captured.err

    def test_existing_symlink_default_runtime_dir_reports_to_stderr(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L2: an existing symlink at the default runtime path reports to stderr on fallback."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))

        target = tmp_path / "real-target"
        target.mkdir()
        fake_run = tmp_path / "run-silvasonic"
        fake_run.symlink_to(target)
        monkeypatch.setattr(compose_mod, "DEFAULT_RUNTIME_PATH", fake_run)

        with patch("compose.load_env_value", return_value=None):
            path = prepare_runtime_dir()

        captured = capsys.readouterr()
        assert path == xdg / "silvasonic"
        assert str(fake_run) in captured.err
        assert str(xdg / "silvasonic") in captured.err

    def test_system_default_runtime_dir_preserves_0755_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L6: /run/silvasonic keeps tmpfiles 0755 and strips only group/world write bits."""
        monkeypatch.delenv(RUNTIME_VAR, raising=False)
        fake_run = tmp_path / "run-silvasonic"
        fake_run.mkdir(mode=0o755)
        fake_run.chmod(0o755)

        monkeypatch.setattr(compose_mod, "DEFAULT_RUNTIME_PATH", fake_run)
        with patch("compose.load_env_value", return_value=None):
            assert prepare_runtime_dir() == fake_run
        assert fake_run.stat().st_mode & 0o777 == 0o755

        # Group/world write bits on the default runtime dir are still clamped to 0755.
        fake_run.chmod(0o777)
        with patch("compose.load_env_value", return_value=None):
            assert prepare_runtime_dir() == fake_run
        assert fake_run.stat().st_mode & 0o777 == 0o755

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


@pytest.mark.unit
class TestStationPathsConsistency:
    """compose.yml and .env.example stay consistent with the native Recorder's paths (rc2 D3)."""

    def test_compose_pins_container_data_paths_against_env_data_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every env_file container pins /data/... so SILVASONIC_DATA_ROOT cannot move them."""
        root = Path(__file__).resolve().parents[2]
        services = yaml.safe_load((root / "compose.yml").read_text(encoding="utf-8"))["services"]

        controller = services["controller"]
        assert (
            "${SILVASONIC_WORKSPACE_PATH}/config/recorder:/data/config/recorder:z"
            in controller["volumes"]
        )
        ctrl_env = controller["environment"]
        assert ctrl_env["SILVASONIC_DB_PATH"] == "/data/database/silvasonic.db"
        assert ctrl_env["SILVASONIC_RECORDER_CONFIG_DIR"] == "/data/config/recorder"

        for svc_name in ("database-migrate", "controller", "processor", "api", "db-viewer"):
            svc_env = services[svc_name].get("environment") or {}
            assert svc_env.get("SILVASONIC_DB_PATH") == "/data/database/silvasonic.db", svc_name

        proc_env = services["processor"]["environment"]
        assert proc_env["SILVASONIC_RECORDINGS_DIR"] == "/data/recorder"
        assert proc_env["SILVASONIC_PROCESSOR_DIR"] == "/data/processor"

        api_env = services["api"]["environment"]
        assert api_env["SILVASONIC_API_RECORDINGS_PATH"] == "/data/recorder"
        assert api_env["SILVASONIC_API_STORAGE_PATH"] == "/data/recorder"

        # Simulate podman-compose: env_file sets SILVASONIC_DATA_ROOT, environment: overrides it.
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(ctrl_env["SILVASONIC_DB_PATH"]))
        monkeypatch.setenv(
            "SILVASONIC_RECORDER_CONFIG_DIR", str(ctrl_env["SILVASONIC_RECORDER_CONFIG_DIR"])
        )
        assert core_paths.database_path() == Path("/data/database/silvasonic.db")
        assert core_paths.recorder_config_dir() == Path("/data/config/recorder")

    def test_env_example_has_unique_variables_and_consistent_station_paths(self) -> None:
        """Each variable in .env.example appears once and matches the native Recorder's defaults."""
        root = Path(__file__).resolve().parents[2]
        text = (root / ".env.example").read_text(encoding="utf-8")
        assignments: list[tuple[str, str]] = []
        for line in text.splitlines():
            match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=(.*)$", line)
            if match:
                assignments.append((match.group(1), match.group(2).strip()))

        counts = collections.Counter(name for name, _ in assignments)
        duplicates = {name: count for name, count in counts.items() if count > 1}
        assert duplicates == {}, f"Duplicate variable definitions in .env.example: {duplicates}"

        values = dict(assignments)
        assert values.get("SILVASONIC_RUNTIME_PATH") == "/run/silvasonic"
        # Native units read /etc/silvasonic/station.env, never .env; offering
        # SILVASONIC_DATA_ROOT= in .env would mislead operators and leak into containers.
        assert "SILVASONIC_DATA_ROOT" not in values
        assert "/etc/silvasonic/station.env" in text
        assert "SILVASONIC_WORKSPACE_PATH" in text and "SILVASONIC_DATA_ROOT" in text

    def test_workspace_dirs_includes_recorder_config_dir(self) -> None:
        """workspace_dirs.txt creates config/recorder before Podman bind-mounts it."""
        root = Path(__file__).resolve().parents[2]
        entries = [
            line.strip()
            for line in (root / "scripts" / "workspace_dirs.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert "config/recorder" in entries

    def test_every_compose_workspace_bind_source_is_listed_in_workspace_dirs(self) -> None:
        """L1: every ${SILVASONIC_WORKSPACE_PATH}/<rel> bind source in compose.yml is listed."""
        root = Path(__file__).resolve().parents[2]
        compose_text = (root / "compose.yml").read_text(encoding="utf-8")
        mounted = set(re.findall(r"\$\{SILVASONIC_WORKSPACE_PATH\}/([^:\s]+):", compose_text))
        listed = {
            line.strip()
            for line in (root / "scripts" / "workspace_dirs.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        assert mounted <= listed, f"Missing from scripts/workspace_dirs.txt: {mounted - listed}"

    def test_compose_up_creates_every_workspace_bind_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: git pull && just restart works without re-running just setup."""
        root = Path(__file__).resolve().parents[2]
        compose_text = (root / "compose.yml").read_text(encoding="utf-8")
        mounted = sorted(
            set(re.findall(r"\$\{SILVASONIC_WORKSPACE_PATH\}/([^:\s]+):", compose_text))
        )

        workspace = tmp_path / "workspace"
        runtime = tmp_path / "runtime"
        monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(workspace))
        monkeypatch.setenv(RUNTIME_VAR, str(runtime))
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.run_command") as run,
        ):
            compose("up", "-d")

        run.assert_called_once()
        missing = [rel for rel in mounted if not (workspace / rel).is_dir()]
        assert missing == [], f"compose() did not create workspace bind sources: {missing}"

    def test_prepare_network_helper_dir_uses_default_when_accessible_and_falls_back_on_dev(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C4: uses /run/silvasonic-network-helper on stations, user-owned empty dir on dev."""
        import compose as compose_mod

        monkeypatch.delenv(compose_mod.NETWORK_HELPER_DIR_VAR, raising=False)
        fake_station_dir = tmp_path / "run_helper"
        fake_station_dir.mkdir(mode=0o750)
        with (
            patch("compose.DEFAULT_NETWORK_HELPER_DIR", fake_station_dir),
            patch("compose.load_env_value", return_value=None),
        ):
            chosen = compose_mod.prepare_network_helper_dir(tmp_path / "rt")
        assert chosen == fake_station_dir
        assert os.environ[compose_mod.NETWORK_HELPER_DIR_VAR] == str(fake_station_dir)

        monkeypatch.delenv(compose_mod.NETWORK_HELPER_DIR_VAR, raising=False)
        missing_station_dir = tmp_path / "does_not_exist"
        dev_rt = tmp_path / "xdg" / "silvasonic"
        dev_rt.mkdir(parents=True)
        with (
            patch("compose.DEFAULT_NETWORK_HELPER_DIR", missing_station_dir),
            patch("compose.load_env_value", return_value=None),
        ):
            fallback = compose_mod.prepare_network_helper_dir(dev_rt)
        assert fallback == tmp_path / "xdg" / "silvasonic-network-helper"
        assert fallback.is_dir()
        assert os.environ[compose_mod.NETWORK_HELPER_DIR_VAR] == str(fallback)

    def test_unmakeable_workspace_dir_does_not_stop_compose_down(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: an unwritable workspace path must never block compose down."""
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("", encoding="utf-8")
        monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(blocker / "workspace"))
        monkeypatch.setenv(RUNTIME_VAR, str(tmp_path / "runtime"))
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.run_command") as run,
        ):
            compose("down")

        run.assert_called_once()


@pytest.mark.unit
class TestRecreateSingleService:
    """F2: recreating one Tier 1 container uses plain podman and touches nothing else."""

    def test_build_recreate_plan_for_fleet_agent_applies_limits_oom_and_passthrough_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Plain podman plan sets limits, oom_score_adj=300, healthcheck, and omits unset keys."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        token = "sft_" + "b" * 43
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            f"SILVASONIC_PODMAN_SOCKET=/run/user/1000/podman/podman.sock\n"
            f"SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN={token}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        plan = compose_mod.build_recreate_plan("fleet-agent", project_root=work)

        assert plan.container_name == "silvasonic-fleet-agent"
        assert plan.image == "localhost/silvasonic_fleet-agent:latest"
        assert plan.networks == ("silvasonic-net",)
        cmd = plan.run_cmd
        assert cmd[:3] == ["podman", "run", "-d"]
        assert "--name" in cmd and cmd[cmd.index("--name") + 1] == "silvasonic-fleet-agent"
        assert f"--oom-score-adj={TIER1_OOM_SCORE_ADJ}" in cmd
        assert "--memory" in cmd and cmd[cmd.index("--memory") + 1] == "128m"
        assert "--cpus" in cmd and cmd[cmd.index("--cpus") + 1] == "0.1"
        assert "--restart" in cmd and cmd[cmd.index("--restart") + 1] == "unless-stopped"
        assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "silvasonic-net"
        assert "--network-alias" in cmd and cmd[cmd.index("--network-alias") + 1] == "fleet-agent"
        assert "--health-cmd" in cmd
        assert "--env-file" not in cmd

        # Secret token passed via subprocess env, NEVER on argv.
        assert token not in " ".join(cmd)
        assert "-e" in cmd
        env_flags = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-e"]
        assert "SILVASONIC_FLEET_URL" in env_flags
        assert "SILVASONIC_FLEET_TOKEN" in env_flags
        assert plan.run_env["SILVASONIC_FLEET_TOKEN"] == token
        assert plan.run_env["SILVASONIC_FLEET_URL"] == "https://fleet.silvasonic.de"
        # Unset optional keys are omitted completely so fleet-agent's own settings supply defaults.
        for absent in (
            "SILVASONIC_HEARTBEAT_INTERVAL_S",
            "SILVASONIC_FLEET_REPORT_INTERVAL_S",
            "SILVASONIC_FLEET_ALLOW_HTTP",
            "SILVASONIC_DEVELOPMENT_MODE",
        ):
            assert all(not f.startswith(absent) for f in env_flags), f"{absent} leaked: {env_flags}"
        # Fixed container vars stay set.
        assert "SILVASONIC_FLEET_AGENT_PORT=9300" in env_flags
        assert "SILVASONIC_FLEET_STATION_API_URL=http://api:8000" in env_flags
        assert "SILVASONIC_RUNTIME_PATH=/run/silvasonic" in env_flags

    def test_recreate_refuses_inactive_profile_managed_worker_and_one_shot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inactive profile, Tier 2 managed workers, one-shots and unknown services are refused."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            "SILVASONIC_DB_VIEWER_RUN=false\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        with pytest.raises(ValueError, match="profile"):
            compose_mod.build_recreate_plan("fleet-agent", project_root=work)
        with pytest.raises(ValueError, match="profile"):
            compose_mod.build_recreate_plan("db-viewer", project_root=work)
        with pytest.raises(ValueError, match="managed"):
            compose_mod.build_recreate_plan("birdnet", project_root=work)
        with pytest.raises(ValueError, match="one-shot"):
            compose_mod.build_recreate_plan("database-migrate", project_root=work)
        with pytest.raises(ValueError, match="Unknown service"):
            compose_mod.build_recreate_plan("nonexistent", project_root=work)

    def test_recreate_service_checks_image_before_removing_and_never_calls_podman_compose(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only podman image exists, network check, rm -f --ignore <one>, and run -d execute."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            f"SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'c' * 43}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> object:
            calls.append(list(cmd))

            class _Res:
                returncode = 0

            return _Res()

        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman"),
            patch("compose.subprocess.run", side_effect=fake_run),
        ):
            rc = compose_mod.recreate_service("fleet-agent", project_root=work)

        assert rc == 0
        assert all(c[0] == "podman" for c in calls)
        assert calls[0] == ["podman", "image", "exists", "localhost/silvasonic_fleet-agent:latest"]
        assert calls[1] == ["podman", "network", "exists", "silvasonic-net"]
        assert calls[2] == ["podman", "rm", "-f", "--ignore", "silvasonic-fleet-agent"]
        assert calls[3][:3] == ["podman", "run", "-d"]

    def test_recreate_service_aborts_before_rm_when_image_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing image leaves the existing container untouched."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            f"SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'d' * 43}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> object:
            calls.append(list(cmd))

            class _Res:
                returncode = 1

            return _Res()

        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman"),
            patch("compose.subprocess.run", side_effect=fake_run),
        ):
            rc = compose_mod.recreate_service("fleet-agent", project_root=work, check=False)

        assert rc == 1
        assert calls == [["podman", "image", "exists", "localhost/silvasonic_fleet-agent:latest"]]

    @pytest.mark.parametrize(
        ("service", "expected_dependents"),
        [
            ("api", ("fleet-agent",)),
            ("controller", ("api", "processor")),
            ("redis", ("api", "controller", "processor")),
        ],
    )
    def test_recreate_refuses_service_with_dependents_and_names_them(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        service: str,
        expected_dependents: tuple[str, ...],
    ) -> None:
        """F2 (finding 6): recreate refuses non-leaf services and names every dependent."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'e' * 43}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        with pytest.raises(ValueError) as exc_info:
            compose_mod.build_recreate_plan(service, project_root=work)

        message = str(exc_info.value)
        assert "depend" in message.lower()
        for dependent in expected_dependents:
            assert dependent in message, f"Expected dependent {dependent!r} in {message!r}"

    def test_build_recreate_plan_sets_podman_compose_config_hash_label(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F2 (finding 5): recreate sets io.podman.compose.config-hash so compose up keeps it."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'f' * 43}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        plan = compose_mod.build_recreate_plan("fleet-agent", project_root=work)
        labels = [
            plan.run_cmd[i + 1]
            for i, tok in enumerate(plan.run_cmd)
            if tok == "--label" and i + 1 < len(plan.run_cmd)
        ]
        hash_labels = [lbl for lbl in labels if lbl.startswith("io.podman.compose.config-hash=")]
        assert len(hash_labels) == 1, f"Missing config-hash label in {labels!r}"
        digest = hash_labels[0].split("=", 1)[1]
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"Unexpected config-hash: {digest!r}"

    def test_build_recreate_plan_omits_config_hash_when_podman_compose_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Older podman-compose (e.g. 1.3.0) or missing binary omits the label cleanly."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de\n"
            f"SILVASONIC_FLEET_TOKEN=sft_{'g' * 43}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        with patch.object(compose_mod, "_podman_compose_config_hash", return_value=None):
            plan = compose_mod.build_recreate_plan("fleet-agent", project_root=work)

        labels = [
            plan.run_cmd[i + 1]
            for i, tok in enumerate(plan.run_cmd)
            if tok == "--label" and i + 1 < len(plan.run_cmd)
        ]
        assert not any(lbl.startswith("io.podman.compose.config-hash=") for lbl in labels)

    def test_recreate_allows_api_when_fleet_profile_inactive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: api is a leaf when fleet-agent's profile is inactive (no SILVASONIC_FLEET_URL)."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\nSILVASONIC_RUNTIME_PATH={work / 'rt'}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        plan = compose_mod.build_recreate_plan("api", project_root=work)
        assert plan.container_name == "silvasonic-api"
        assert plan.service == "api"

        # Non-leaf services whose dependents are always active stay refused.
        with pytest.raises(ValueError, match="api"):
            compose_mod.build_recreate_plan("controller", project_root=work)
        with pytest.raises(ValueError, match="controller"):
            compose_mod.build_recreate_plan("redis", project_root=work)

    @pytest.mark.parametrize(
        ("extra_key", "extra_val"),
        [
            ("cap_add", ["NET_ADMIN"]),
            ("security_opt", ["no-new-privileges:true"]),
            ("read_only", True),
            ("tmpfs", ["/tmp"]),
            ("devices", ["/dev/snd:/dev/snd"]),
            ("user", "1000:1000"),
        ],
    )
    def test_recreate_refuses_unsupported_compose_keys(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        extra_key: str,
        extra_val: object,
    ) -> None:
        """L1: untranslated compose runtime keys raise ValueError instead of silent drop."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        doc = yaml.safe_load((root / "compose.yml").read_text(encoding="utf-8"))
        doc["services"]["gateway"][extra_key] = extra_val
        (work / "compose.yml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\nSILVASONIC_RUNTIME_PATH={work / 'rt'}\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        with pytest.raises(ValueError, match=extra_key):
            compose_mod.build_recreate_plan("gateway", project_root=work)

    def test_recreate_parses_env_file_with_dotenv_quote_stripping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: env_file entries use dotenv quote-stripping via -e KEY, not raw --env-file."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        (work / "compose.yml").write_text(
            (root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (work / ".env").write_text(
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}\n"
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}\n"
            'SILVASONIC_QUOTED="hello world"\n'
            "SILVASONIC_SINGLE='abc'\n",
            encoding="utf-8",
        )
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        plan = compose_mod.build_recreate_plan("gateway", project_root=work)
        assert "--env-file" not in plan.run_cmd
        env_flags = [
            plan.run_cmd[i + 1]
            for i, tok in enumerate(plan.run_cmd)
            if tok == "-e" and i + 1 < len(plan.run_cmd)
        ]
        assert "SILVASONIC_QUOTED" in env_flags
        assert "SILVASONIC_SINGLE" in env_flags
        assert plan.run_env["SILVASONIC_QUOTED"] == "hello world"
        assert plan.run_env["SILVASONIC_SINGLE"] == "abc"
        assert "hello world" not in " ".join(plan.run_cmd)

    @pytest.mark.parametrize(
        ("service", "enable_fleet"),
        [
            ("gateway", True),
            ("processor", True),
            ("fleet-agent", True),
            ("db-viewer", True),
            ("api", False),
        ],
    )
    def test_recreate_leaf_services_match_compose_parity(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        service: str,
        enable_fleet: bool,
    ) -> None:
        """L1: every leaf service plan matches compose.yml limits, oom, ports and config-hash."""
        root = Path(__file__).resolve().parents[2]
        work = tmp_path / "station"
        work.mkdir()
        raw_text = (root / "compose.yml").read_text(encoding="utf-8")
        (work / "compose.yml").write_text(raw_text, encoding="utf-8")
        svc_cfg = yaml.safe_load(raw_text)["services"][service]
        env_lines = [
            f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}",
            f"SILVASONIC_RUNTIME_PATH={work / 'rt'}",
            "SILVASONIC_DB_VIEWER_RUN=true",
        ]
        if enable_fleet:
            env_lines.extend(
                [
                    "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de",
                    f"SILVASONIC_FLEET_TOKEN=sft_{'h' * 43}",
                ]
            )
        (work / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        for key in list(os.environ):
            if key.startswith("SILVASONIC_"):
                monkeypatch.delenv(key, raising=False)

        plan = compose_mod.build_recreate_plan(service, project_root=work)
        cmd = plan.run_cmd
        assert plan.container_name == svc_cfg["container_name"]
        assert f"--oom-score-adj={TIER1_OOM_SCORE_ADJ}" in cmd
        assert cmd[cmd.index("--memory") + 1] == str(svc_cfg["mem_limit"])
        assert cmd[cmd.index("--cpus") + 1] == str(svc_cfg["cpus"])
        assert cmd[cmd.index("--restart") + 1] == str(svc_cfg["restart"])
        if svc_cfg.get("healthcheck"):
            assert "--health-cmd" in cmd
        if svc_cfg.get("ports"):
            assert "-p" in cmd
        labels = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--label" and i + 1 < len(cmd)]
        assert any(lbl.startswith("io.podman.compose.config-hash=") for lbl in labels)

    def test_system_recreate_oom_score_clamp_and_cpu_limit_helpers(self) -> None:
        """Pure helpers of ``tests/system/test_compose_recreate.py`` model Podman's clamp & CPU."""
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        mod = importlib.import_module("tests.system.test_compose_recreate")

        # Rootless Podman clamps lower oom_score_adj requests up to the caller's own score
        # (ADR-0020 §2.1): SSH/0 -> 300, desktop/200 -> 300, CI runner/500 -> 500.
        assert mod.expected_oom_score_adj(TIER1_OOM_SCORE_ADJ, 0) == 300
        assert mod.expected_oom_score_adj(TIER1_OOM_SCORE_ADJ, 200) == 300
        assert mod.expected_oom_score_adj(TIER1_OOM_SCORE_ADJ, 500) == 500
        assert mod.expected_oom_score_adj(500, 200) == 500
        assert mod.expected_oom_score_adj(-999, 200) == 200

        # CPU limit check works for both NanoCpus (Podman 5/6) and CpuQuota/CpuPeriod (Podman 4.9).
        assert mod.matches_cpu_limit({"NanoCpus": 100_000_000, "CpuQuota": 0, "CpuPeriod": 0}, 0.1)
        assert mod.matches_cpu_limit({"NanoCpus": 0, "CpuQuota": 10_000, "CpuPeriod": 100_000}, 0.1)
        assert not mod.matches_cpu_limit({"NanoCpus": 0, "CpuQuota": 0, "CpuPeriod": 0}, 0.1)
        assert not mod.matches_cpu_limit({"NanoCpus": 500_000_000}, 0.1)
