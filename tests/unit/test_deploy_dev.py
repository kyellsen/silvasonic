"""Unit tests for Stage 1 fast deploy (scripts/deploy_dev.py) and digest skip logic.

Covers:
- stdlib compose.yml & inventory.yml parsers (checked against PyYAML),
- service safety guards (refusing DB migrations and Recorder disruption),
- isolated arm64 build command and single-container ``scripts/compose.py recreate``
  remote restart script,
- Recorder continuity check (0 s gap),
- ``deploy/prototype/station.yml`` content-digest skip structure, and
- ``deploy/prototype/transfer_image.sh`` skipping save/load on unchanged digest.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import deploy_dev
import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_STATION_PLAY = _ROOT / "deploy" / "prototype" / "station.yml"
_TRANSFER_SH = _ROOT / "deploy" / "prototype" / "transfer_image.sh"


def _done(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.mark.unit
class TestComposeAndInventoryParsers:
    """Stdlib parsers stay exact against compose.yml and inventory.example.yml."""

    def test_compose_parser_matches_pyyaml_for_every_service(self) -> None:
        parsed = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        raw = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))["services"]

        assert set(parsed) == set(raw)
        for name, svc in raw.items():
            spec = parsed[name]
            build = svc.get("build") or {}
            assert spec.dockerfile == build.get("dockerfile"), name
            assert spec.context == build.get("context"), name
            assert spec.container_name == svc.get("container_name"), name
            assert list(spec.profiles) == list(svc.get("profiles") or []), name

    def test_inventory_parser_reads_example_inventory(self) -> None:
        example = _ROOT / "deploy" / "prototype" / "inventory.example.yml"
        assert deploy_dev.parse_inventory_ssh_target(example) == "silvasonic@silvasonic-pi4.local"

    def test_inventory_parser_handles_host_without_user(self, tmp_path: Path) -> None:
        inv = tmp_path / "inventory.yml"
        inv.write_text("all:\n  hosts:\n    station:\n      ansible_host: pi-desk\n")
        assert deploy_dev.parse_inventory_ssh_target(inv) == "pi-desk"

    def test_resolve_ssh_target_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inv = tmp_path / "inventory.yml"
        inv.write_text(
            "all:\n  hosts:\n    station:\n      ansible_host: inv.local\n      ansible_user: pi\n"
        )
        monkeypatch.delenv("SILVASONIC_DEV_PI_HOST", raising=False)
        assert deploy_dev.resolve_ssh_target(None, inv) == "pi@inv.local"

        monkeypatch.setenv("SILVASONIC_DEV_PI_HOST", "env@pi.local")
        assert deploy_dev.resolve_ssh_target(None, inv) == "env@pi.local"
        assert deploy_dev.resolve_ssh_target("cli@pi.local", inv) == "cli@pi.local"

    def test_resolve_ssh_target_errors_when_unconfigured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SILVASONIC_DEV_PI_HOST", raising=False)
        with pytest.raises(ValueError, match="No target Pi configured"):
            deploy_dev.resolve_ssh_target(None, tmp_path / "missing.yml")


@pytest.mark.unit
class TestFastDeploySafetyGuards:
    """Data Capture Integrity: refuse Recorder disruption and DB migrations by default."""

    @pytest.mark.parametrize("service", ["gateway", "api", "fleet-agent", "db-viewer"])
    def test_allows_safe_services_without_override(self, service: str) -> None:
        services = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        spec, warning = deploy_dev.validate_service_for_fast_deploy(
            service, services, allow_disruptive=False
        )
        assert spec.name == service
        assert warning is None

    @pytest.mark.parametrize(
        "service", ["database-migrate", "recorder", "birdnet", "bats", "redis"]
    )
    def test_always_refuses_forbidden_services_even_with_override(self, service: str) -> None:
        services = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        for allow in (False, True):
            with pytest.raises(ValueError, match="Refusing fast deploy"):
                deploy_dev.validate_service_for_fast_deploy(
                    service, services, allow_disruptive=allow
                )

    @pytest.mark.parametrize("service", ["controller", "processor"])
    def test_disruptive_services_require_explicit_flag_with_warning(self, service: str) -> None:
        services = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        with pytest.raises(ValueError, match="--allow-disruptive"):
            deploy_dev.validate_service_for_fast_deploy(service, services, allow_disruptive=False)

        spec, warning = deploy_dev.validate_service_for_fast_deploy(
            service, services, allow_disruptive=True
        )
        assert spec.name == service
        assert warning is not None and service in warning

    def test_rejects_unknown_service(self) -> None:
        services = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        with pytest.raises(ValueError, match="Unknown service"):
            deploy_dev.validate_service_for_fast_deploy(
                "does-not-exist", services, allow_disruptive=False
            )


@pytest.mark.unit
class TestFastDeployCommands:
    """Local arm64 build and isolated single-container remote restart."""

    def test_build_command_targets_arm64_in_isolated_storage_without_target_flag(self) -> None:
        services = deploy_dev.parse_compose_services(_ROOT / "compose.yml")
        cmd = deploy_dev.build_image_command(
            services["gateway"],
            build_dir=Path("/var/tmp/silvasonic-pi4"),
            image_tag="localhost/silvasonic_gateway:dev",
        )
        assert cmd[:5] == [
            "podman",
            "--root",
            "/var/tmp/silvasonic-pi4/storage",
            "--runroot",
            "/var/tmp/silvasonic-pi4/run",
        ]
        assert "--platform" in cmd and cmd[cmd.index("--platform") + 1] == "linux/arm64"
        assert "-f" in cmd and cmd[cmd.index("-f") + 1] == "services/gateway/Containerfile"
        assert "--target" not in cmd

    def test_remote_restart_script_recreates_only_target_service(self) -> None:
        script = deploy_dev.build_remote_restart_script(
            service="gateway",
            image_tag="localhost/silvasonic_gateway:dev",
            latest_tag="localhost/silvasonic_gateway:latest",
            station_dir="~/silvasonic",
        )
        tag_cmd = "podman tag localhost/silvasonic_gateway:dev localhost/silvasonic_gateway:latest"
        assert tag_cmd in script
        assert "build_recreate_plan" in script
        assert "recreate_service" in script
        assert script.index("build_recreate_plan") < script.index(tag_cmd)
        assert script.index(tag_cmd) < script.rindex("recreate_service")
        assert script.splitlines()[-1].endswith(" gateway")
        assert "--no-deps" not in script
        assert "--force-recreate" not in script
        assert "just stop" not in script
        assert "compose down" not in script

    def test_remote_restart_script_fails_loudly_when_station_compose_lacks_recreate(
        self, tmp_path: Path
    ) -> None:
        """M1: on an older station checkout without recreate_service, fail loudly before tagging."""
        station = tmp_path / "station"
        (station / "scripts").mkdir(parents=True)
        # Mirrors base scripts/compose.py: defines compose(), no recreate_service, no __main__.
        (station / "scripts" / "compose.py").write_text(
            "def compose(*args, **kwargs):\n    return 0\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        tag_marker = tmp_path / "podman_tagged"
        fake_podman = fake_bin / "podman"
        fake_podman.write_text(
            f"#!/bin/sh\necho called > {tag_marker}\nexit 0\n",
            encoding="utf-8",
        )
        fake_podman.chmod(0o755)

        script = deploy_dev.build_remote_restart_script(
            service="gateway",
            image_tag="localhost/silvasonic_gateway:dev",
            latest_tag="localhost/silvasonic_gateway:latest",
            station_dir=str(station),
        )
        # Prepend fake_bin after the script's PATH export so our fake podman intercepts any call.
        wrapped = script.replace(
            'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"',
            f'export PATH="{fake_bin}:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"',
        )
        result = subprocess.run(
            ["bash", "-c", wrapped], capture_output=True, text=True, check=False
        )

        assert result.returncode != 0, (
            "Remote script must not exit 0 when station's compose.py lacks recreate_service"
        )
        assert "recreate_service" in result.stderr or "recreate" in result.stderr
        assert not tag_marker.exists(), "podman tag must not run before recreate preflight succeeds"

    def test_every_safe_service_yields_a_recreate_plan_in_its_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: every SAFE_SERVICES entry builds a valid recreate plan in its target profile."""
        import compose as compose_mod

        for service in sorted(deploy_dev.SAFE_SERVICES):
            work = tmp_path / f"station-{service}"
            work.mkdir()
            (work / "compose.yml").write_text(
                (_ROOT / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
            )
            env_lines = [
                f"SILVASONIC_WORKSPACE_PATH={work / 'ws'}",
                f"SILVASONIC_RUNTIME_PATH={work / 'rt'}",
                "SILVASONIC_DB_VIEWER_RUN=true",
            ]
            # api is a leaf when fleet-agent is not enrolled; fleet-agent needs fleet profile.
            if service == "fleet-agent":
                env_lines.extend(
                    [
                        "SILVASONIC_FLEET_URL=https://fleet.silvasonic.de",
                        f"SILVASONIC_FLEET_TOKEN=sft_{'k' * 43}",
                    ]
                )
            (work / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
            for key in list(os.environ):
                if key.startswith("SILVASONIC_"):
                    monkeypatch.delenv(key, raising=False)

            plan = compose_mod.build_recreate_plan(service, project_root=work)
            assert plan.service == service

    def test_recorder_continuity_check_detects_untouched_and_restarted(self) -> None:
        r1 = deploy_dev.RecorderSnapshot(
            "silvasonic-recorder-a", "aaaa11112222", "2026-12-09 10:00"
        )
        r2 = deploy_dev.RecorderSnapshot(
            "silvasonic-recorder-b", "bbbb11112222", "2026-12-09 10:00"
        )
        assert deploy_dev.check_recorders_untouched([r1, r2], [r1, r2]) == []

        r2_restarted = deploy_dev.RecorderSnapshot(
            "silvasonic-recorder-b", "cccc99998888", "2026-12-09 11:00"
        )
        problems = deploy_dev.check_recorders_untouched([r1, r2], [r1, r2_restarted])
        assert len(problems) == 1
        assert "silvasonic-recorder-b restarted" in problems[0]

        missing = deploy_dev.check_recorders_untouched([r1, r2], [r1])
        assert missing == ["silvasonic-recorder-b is no longer running"]

    def test_parse_recorder_snapshots_reads_systemd_show_output(self) -> None:
        raw = (
            "Id=silvasonic-recorder@0869-0389-BBBB.service\n"
            "ActiveState=active\n"
            "MainPID=5102\n"
            "ActiveEnterTimestamp=Thu 2026-12-10 08:05:00 UTC\n"
            "\n"
            "Id=silvasonic-recorder@0869-0389-DEAD.service\n"
            "ActiveState=inactive\n"
            "MainPID=0\n"
            "ActiveEnterTimestamp=\n"
            "\n"
            "Id=silvasonic-recorder@0869-0389-AAAA.service\n"
            "ActiveState=active\n"
            "MainPID=4101\n"
            "ActiveEnterTimestamp=Thu 2026-12-10 08:00:00 UTC\n"
        )
        snaps = deploy_dev.parse_recorder_snapshots(raw)
        assert len(snaps) == 2
        assert snaps[0].name == "silvasonic-recorder@0869-0389-AAAA.service"
        assert getattr(snaps[0], "main_pid", None) == "4101"
        assert snaps[0].started_at == "Thu 2026-12-10 08:00:00 UTC"
        assert snaps[1].name == "silvasonic-recorder@0869-0389-BBBB.service"
        assert getattr(snaps[1], "main_pid", None) == "5102"

    def test_snapshot_recorders_queries_native_systemd_units(self) -> None:
        captured: list[str] = []
        raw = (
            "Id=silvasonic-recorder@0869-0389-AAAA.service\n"
            "ActiveState=active\n"
            "MainPID=4101\n"
            "ActiveEnterTimestamp=Thu 2026-12-10 08:00:00 UTC\n"
        )

        def fake_ssh(_target: str, cmd: str) -> subprocess.CompletedProcess[str]:
            captured.append(cmd)
            return _done(0, stdout=raw)

        with patch.object(deploy_dev, "_ssh_capture", side_effect=fake_ssh):
            snaps = deploy_dev._snapshot_recorders("silvasonic@pi-desk")

        assert len(captured) == 1
        assert "systemctl" in captured[0]
        assert "silvasonic-recorder@*.service" in captured[0]
        assert "podman" not in captured[0]
        assert [s.name for s in snaps] == ["silvasonic-recorder@0869-0389-AAAA.service"]


@pytest.mark.unit
class TestFastDeployMainFlow:
    """End-to-end flow of ``scripts/deploy_dev.py`` with mocked subprocess calls."""

    def test_blocks_when_db_migrations_changed_relative_to_station(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(deploy_dev.shutil, "which", return_value="/usr/bin/tool"),
            patch.object(deploy_dev, "_remote_station_commit", return_value="abc1234deadbeef"),
            patch.object(
                deploy_dev,
                "detect_migration_changes",
                return_value=["packages/core/src/silvasonic/core/database/migrations/0003.sql"],
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            deploy_dev.main(["api", "--host", "silvasonic@pi-desk"])

        err = capsys.readouterr().err
        assert "Database migration/schema files changed" in err
        assert "0003.sql" in err

    def test_builds_transfers_recreates_and_verifies_recorders(self) -> None:
        rec = [deploy_dev.RecorderSnapshot("silvasonic-recorder-mic1", "111122223333", "t0")]
        ran: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            ran.append(cmd)
            return _done(0)

        with (
            patch.object(deploy_dev.shutil, "which", return_value="/usr/bin/tool"),
            patch.object(deploy_dev, "_remote_station_commit", return_value="abc1234deadbeef"),
            patch.object(deploy_dev, "detect_migration_changes", return_value=[]),
            patch.object(deploy_dev, "_snapshot_recorders", side_effect=[rec, rec]),
            patch.object(deploy_dev.subprocess, "run", side_effect=fake_run),
        ):
            deploy_dev.main(["gateway", "--host", "silvasonic@pi-desk"])

        assert len(ran) == 3
        assert ran[0][0] == "podman" and "linux/arm64" in ran[0]
        assert ran[1] == [str(_TRANSFER_SH), "localhost/silvasonic_gateway:dev"]
        assert ran[2][:3] == ["ssh", "-o", "BatchMode=yes"]
        assert "recreate_service" in ran[2][-1]
        assert "--no-deps" not in ran[2][-1]
        assert "--force-recreate" not in ran[2][-1]

    def test_warns_when_no_active_native_recorders_found(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(deploy_dev.shutil, "which", return_value="/usr/bin/tool"),
            patch.object(deploy_dev, "_remote_station_commit", return_value="abc1234deadbeef"),
            patch.object(deploy_dev, "detect_migration_changes", return_value=[]),
            patch.object(deploy_dev, "_snapshot_recorders", side_effect=[[], []]),
            patch.object(deploy_dev.subprocess, "run", return_value=_done(0)),
        ):
            deploy_dev.main(["gateway", "--host", "silvasonic@pi-desk"])

        out = capsys.readouterr().out
        assert "0 running, 0 restarted" not in out
        assert "No active native Recorder units" in out


@pytest.mark.unit
class TestStationPlaybookDigestSkipAndTransferScript:
    """station.yml and transfer_image.sh skip transferring unchanged image digests."""

    def test_station_playbook_reads_digests_and_tags_unchanged_before_transfer(self) -> None:
        (play,) = yaml.safe_load(_STATION_PLAY.read_text(encoding="utf-8"))
        names = [task.get("name", "") for task in play["tasks"]]

        read_station = names.index("Read image digests already stored on the station")
        build_block = names.index("Build missing images and inspect their content digests")
        partition = names.index("Partition missing images into unchanged and changed digests")
        tag_unchanged = names.index("Tag unchanged images already present on the station")
        transfer_changed = names.index("Transfer changed images to the station one at a time")

        assert read_station < build_block < partition < tag_unchanged < transfer_changed

    def test_station_playbook_keeps_tier2_when_no_recorder_is_stale(self) -> None:
        text = _STATION_PLAY.read_text(encoding="utf-8")
        assert "--keep-tier2" in text
        assert "silvasonic_recorder_stale" in text

    def test_transfer_script_skips_save_and_load_when_digest_already_on_station(
        self, tmp_path: Path
    ) -> None:
        """With a fake podman whose target already holds the digest, save/load never run."""
        log = tmp_path / "podman.log"
        fake_podman = tmp_path / "fake-podman"
        fake_podman.write_text(
            f"""#!/usr/bin/env bash
set -eu
echo "$*" >> "{log}"
case "$1 $2" in
  "image inspect")
    echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    ;;
  "image exists")
    exit 0
    ;;
  "tag "*)
    exit 0
    ;;
  "save "*|"load "*)
    echo "FORBIDDEN: $*" >&2
    exit 99
    ;;
esac
""",
            encoding="utf-8",
        )
        fake_podman.chmod(fake_podman.stat().st_mode | stat.S_IXUSR)

        env = {
            **os.environ,
            "SILVASONIC_SAVE_PODMAN": str(fake_podman),
            "SILVASONIC_LOAD_PODMAN": str(fake_podman),
            "SILVASONIC_WORK_DIR": str(tmp_path / "work"),
            "SILVASONIC_REMOTE": "",
        }
        res = subprocess.run(
            [str(_TRANSFER_SH), "localhost/silvasonic_processor:abc123"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert "unchanged digest (0123456789ab), skipped transfer" in res.stdout
        calls = log.read_text(encoding="utf-8").splitlines()
        assert any(c.startswith("image inspect ") for c in calls)
        assert any(c.startswith("image exists ") for c in calls)
        assert any(
            c == "tag 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef "
            "localhost/silvasonic_processor:abc123"
            for c in calls
        )
        assert not any(c.startswith(("save ", "load ")) for c in calls)
