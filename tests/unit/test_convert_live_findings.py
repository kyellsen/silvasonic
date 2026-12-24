"""Unit tests for live rehearsal findings LF5, LF7, LF8, LF11, LF12."""

from __future__ import annotations

import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    _make_station_and_slot_b_fixture,
)
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env, _write_dt
from tests.unit.test_convert_steps_11_and_12 import _make_step10_proven_layout

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
RUNBOOK_PATH = REPO_ROOT / "docs" / "deployment" / "ab-conversion-runbook.md"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _snapshot_tree(root: Path) -> tuple[dict[str, str], set[str]]:
    """Return ``(file_rel -> sha256, set_of_dir_rels)`` for every file and dir under *root*."""
    files: dict[str, str] = {}
    dirs: set[str] = set()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            files[rel] = f"symlink:{path.readlink()}"
        elif path.is_dir():
            dirs.add(rel)
        elif path.is_file():
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files, dirs


class TestLiveFindingLF5RecordingWait:
    """LF5: Wait up to 120s for first finished segment; elapsed_s excludes wait; re-recordable."""

    def test_lf5_waits_until_segments_promoted_turns_1_and_excludes_wait_from_elapsed_s(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        step8 = _import_convert("_convert.step8")
        fx = _make_step7_proven_env(tmp_path / "lf5_ok")

        # Arm control trial at wall time 1000.0
        step8.run_step8_arm(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=1000.0,
            apply=True,
        )

        # Simulate Recorder status whose segments_promoted is 0 on reads 1 & 2, then 1 on read 3
        fake_now = [1025.0]
        reads = [0]

        def _check_rec() -> tuple[bool, str]:
            reads[0] += 1
            if reads[0] < 3:
                return False, "Recorder usb0 not recording after reboot: recorder_no_segment_after_switch (segments_promoted=0)"
            return True, "1 recorder(s) recording (segments_promoted=1)"

        def _sleep(sec: float) -> None:
            fake_now[0] += sec

        capsys.readouterr()
        res = step8.run_step8_record(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=1025.0,
            check_recording_fn=_check_rec,
            recording_wait_timeout_s=120.0,
            recording_poll_interval_s=5.0,
            sleep_fn=_sleep,
            monotonic_fn=lambda: fake_now[0],
            apply=True,
        )
        out = capsys.readouterr().out
        assert reads[0] == 3
        assert res["trial_status"] == "passed"
        assert res["recording_back"] is True
        # Progress printed while waiting
        assert "Waiting" in out or "waiting" in out
        # elapsed_s MUST be 25.0s (return time), NOT 35.0s (which would include the 10s wait)!
        assert res["elapsed_s"] == pytest.approx(25.0)

    def test_lf5_transient_recording_timeout_can_be_rerecorded_without_repeating_reboot(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        fx = _make_step7_proven_env(tmp_path / "lf5_retry")

        step8.run_step8_arm(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=2000.0,
            apply=True,
        )

        # First record attempt times out waiting for segment -> recorded as failed
        clock = [2020.0]

        def _sleep(sec: float) -> None:
            clock[0] += sec

        with pytest.raises(common.PreconditionError, match="segments_promoted=0"):
            step8.run_step8_record(
                trial="control",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=2020.0,
                check_recording_fn=lambda: (
                    False,
                    "recorder_no_segment_after_switch (segments_promoted=0)",
                ),
                recording_wait_timeout_s=10.0,
                recording_poll_interval_s=5.0,
                sleep_fn=_sleep,
                monotonic_fn=lambda: clock[0],
                apply=True,
            )

        # Re-recording later without repeating the reboot succeeds & keeps original elapsed_s=20.0
        res2 = step8.run_step8_record(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=2500.0,
            check_recording_fn=lambda: (True, "1 recorder(s) recording"),
            recording_wait_timeout_s=10.0,
            recording_poll_interval_s=2.0,
            sleep_fn=_sleep,
            monotonic_fn=lambda: clock[0],
            apply=True,
        )
        assert res2["trial_status"] == "passed"
        assert res2["elapsed_s"] == pytest.approx(20.0)


class TestLiveFindingLF7SlotBImageUntouched:
    """LF7: Trials never delete/overwrite any image file or pre-existing image directory."""

    def test_lf7_every_trial_leaves_real_image_files_and_dirs_byte_identical_after_cleanup(
        self, tmp_path: Path
    ) -> None:
        step8 = _import_convert("_convert.step8")
        slot_b = tmp_path / "slot_b_root"
        boot_b = tmp_path / "boot_b"
        boot_b.mkdir(parents=True)
        (boot_b / "cmdline-b.txt").write_text(
            "console=tty1 root=PARTLABEL=root-b ro rootwait panic=10 "
            "watchdog.open_timeout=120 silvasonic.slot=b\n",
            encoding="utf-8",
        )

        # Build a realistic image root: regular unit files + pre-existing empty drop-in dir
        systemd_dir = slot_b / "etc/systemd/system"
        systemd_dir.mkdir(parents=True)
        (systemd_dir / "multi-user.target.wants").mkdir(parents=True)
        (slot_b / "usr/local/sbin").mkdir(parents=True)
        rec_unit = systemd_dir / "silvasonic-recorder@.service"
        rec_unit.write_text(
            "[Unit]\nDescription=Silvasonic Recorder %i\n\n[Service]\nExecStart=/bin/true\n",
            encoding="utf-8",
        )
        # Pre-existing empty image drop-in directory that cleanup MUST NOT rmdir!
        confirm_dropin_dir = systemd_dir / "silvasonic-slot-confirm.service.d"
        confirm_dropin_dir.mkdir(parents=True)

        before_files, before_dirs = _snapshot_tree(slot_b)

        for trial in ("plain", "held", "panic", "no-root"):
            created_dirs: list[str] = []
            step8._inject_fault_into_slot_b(
                trial=trial,
                trial_id=f"trial-{trial}",
                slot_b_root=slot_b,
                boot_b_dir=boot_b,
                hook=None,
                created_dirs=created_dirs,
            )
            # Even WHILE plain is injected, the real Recorder unit file MUST remain untouched!
            assert rec_unit.is_file() and not rec_unit.is_symlink()
            assert (
                hashlib.sha256(rec_unit.read_bytes()).hexdigest()
                == before_files["etc/systemd/system/silvasonic-recorder@.service"]
            )
            if trial == "plain":
                dropin = (
                    systemd_dir
                    / "silvasonic-recorder@.service.d"
                    / "99-step8-fault.conf"
                )
                assert dropin.is_file()
                assert "ConditionPathExists=" in dropin.read_text(encoding="utf-8")

            step8._clean_slot_b_trial_artifacts(slot_b, created_dirs=created_dirs)
            after_files, after_dirs = _snapshot_tree(slot_b)
            assert after_files == before_files, f"image files changed after {trial} cleanup"
            assert after_dirs == before_dirs, f"image dirs changed after {trial} cleanup"


class TestLiveFindingLF8AcceptFailureSummary:
    """LF8: step8 held --phase check names failed checks and their issues from large JSON."""

    def test_lf8_held_check_reports_failed_check_names_and_issues_past_first_500_chars(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        dt_b = tmp_path / "dt_b"
        _write_dt(dt_b, partition=4, tryboot=1)
        data_dir = tmp_path / "data"
        (data_dir / "update").mkdir(parents=True)

        # Build JSON > 1500 chars where early checks pass and the last check fails
        payload = {
            "ok": False,
            "checks": [
                {
                    "name": f"passing_check_{i}",
                    "ok": True,
                    "issues": [],
                    "detail": "x" * 180,
                }
                for i in range(6)
            ]
            + [
                {
                    "name": "recorder",
                    "ok": False,
                    "issues": [
                        "silvasonic-recorder@usb0.service: unit not found",
                        "no active recorder segment",
                    ],
                },
                {
                    "name": "gateway",
                    "ok": False,
                    "issues": ["HTTP 503 on /health"],
                },
            ],
        }
        fake_accept = tmp_path / "accept_fail.py"
        fake_accept.write_text(
            f"#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({payload!r}, indent=2))\nsys.exit(1)\n",
            encoding="utf-8",
        )
        fake_accept.chmod(0o755)

        with pytest.raises(common.ConvertError) as exc_info:
            step8.run_step8_held_check(
                data_dir=data_dir,
                dt_root=dt_b,
                accept_script=fake_accept,
                apply=True,
            )
        msg = str(exc_info.value)
        assert "recorder" in msg
        assert "silvasonic-recorder@usb0.service: unit not found" in msg
        assert "gateway" in msg
        assert "HTTP 503 on /health" in msg


class TestLiveFindingsLF11AndLF12StateAndSelfContainedTool:
    """LF11 & LF12: State dir is /silvasonic-convert, survives step 11 & 12, tool staged by step 7."""

    def test_lf11_default_state_dir_and_survives_step11_and_step12_with_same_cli(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        convert = _import_convert("convert")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        assert common.DEFAULT_STATE_DIR == Path("/silvasonic-convert")

        # Zero occurrences of /var/lib/silvasonic-convert in deploy/convert/ or runbook
        for py in CONVERT_DIR.rglob("*.py"):
            assert "var/lib/silvasonic-convert" not in py.read_text(encoding="utf-8"), py
        assert "var/lib/silvasonic-convert" not in RUNBOOK_PATH.read_text(encoding="utf-8")

        # Place state_dir INSIDE data_dir at data_dir/silvasonic-convert (real station layout!)
        fx = _make_step10_proven_layout(tmp_path / "lf11")
        real_state_dir = fx["data_dir"] / "silvasonic-convert"
        real_state_dir.mkdir(parents=True, exist_ok=True)
        (real_state_dir / "state.json").write_bytes((fx["state_dir"] / "state.json").read_bytes())
        (real_state_dir / "convert.py").write_text("# staged tool\n", encoding="utf-8")

        # Run Step 11 -> silvasonic-convert MUST stay in place (never moved to legacy-root!)
        res11 = step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            keep_paths=[fx["keep_dir"]],
            apply=True,
        )
        assert res11["status"] == "proven"
        assert (real_state_dir / "state.json").is_file()
        assert (real_state_dir / "convert.py").is_file()
        assert not (fx["data_dir"] / "legacy-root/silvasonic-convert").exists()

        # status, step12 preview, and step11-rollback all work with the EXACT SAME state_dir!
        rc_st = convert.main(
            ["--allow-non-root", "--state-dir", str(real_state_dir), "--disk", str(fx["disk_img"]), "status"]
        )
        assert rc_st == 0

        import datetime as dt

        ready_time = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        prev12 = step12.run_step12(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=ready_time,
            apply=False,
        )
        assert prev12["status"] == "dry_run"

        rb11 = step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        assert rb11["status"] == "rolled_back"
        assert (real_state_dir / "state.json").is_file()

    def test_lf12_step7_stages_complete_self_contained_tool_beside_state(
        self, tmp_path: Path
    ) -> None:
        step7 = _import_convert("_convert.step7")
        fx = _make_station_and_slot_b_fixture(tmp_path / "lf12")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)

        res = step7.run_step7(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx["slot_b_root"],
            chown_fn=fx["fs_ops"].chown,
            owner_fn=fx["fs_ops"].get_owner,
            apply=True,
        )
        assert res["status"] == "proven"

        staged_convert = fx["state_dir"] / "convert.py"
        assert staged_convert.is_file()
        assert (fx["state_dir"] / "_convert" / "step8.py").is_file()
        assert (
            fx["state_dir"] / "slot/usr/local/libexec/silvasonic_slot/switcher.py"
        ).is_file()
        assert (fx["state_dir"] / "persistence.tsv").is_file()

        # Run staged convert.py from an EMPTY directory (no git checkout!)
        empty_cwd = tmp_path / "empty_cwd"
        empty_cwd.mkdir()
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(staged_convert),
                "--allow-non-root",
                "--state-dir",
                str(fx["state_dir"]),
                "--disk",
                str(fx["disk_img"]),
                "status",
            ],
            cwd=empty_cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "Step 7 (step7): proven" in proc.stdout
