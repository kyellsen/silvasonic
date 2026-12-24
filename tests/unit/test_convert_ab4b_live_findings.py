"""Unit tests for live rehearsal findings LF5, LF7, LF8, LF11, LF12."""

from __future__ import annotations

import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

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
                return (
                    False,
                    "Recorder usb0 not recording after reboot: "
                    "recorder_no_segment_after_switch (segments_promoted=0)",
                )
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

    def test_lf5_live_recorder_check_reads_segments_promoted_0_0_1_via_evaluate_recorder_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LF5: Drive real _check_recording_back_live -> evaluate_recorder_status on 0, 0, 1."""
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        confirm_mod = slot_bridge.load_slot_module("confirm")

        fx = _make_step7_proven_env(tmp_path / "lf5_live_rc")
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

        station_rel, _ = slot_bridge.read_release_info(fx["root"])
        reads = [0]

        def _read_status(_path: Path, _inst: str) -> tuple[dict[str, Any], None, None]:
            reads[0] += 1
            segs = 1 if reads[0] >= 3 else 0
            doc: dict[str, Any] = {
                "version": station_rel or "",
                "timestamp": 1035.0,
                "recorder": {
                    "state": "recording",
                    "segments_promoted": segs,
                    "last_segment_at": "1970-01-01T00:17:15Z",
                },
            }
            return doc, None, None

        fake_env = type(
            "_Env",
            (),
            {
                "list_recorder_instances": staticmethod(lambda: ["usb0"]),
                "is_unit_active": staticmethod(lambda _u: True),
                "recorder_status_path": staticmethod(lambda _i: fx["root"] / "status.json"),
                "read_and_validate_status": staticmethod(_read_status),
            },
        )()
        monkeypatch.setattr(
            confirm_mod, "build_default_confirmation_environment", lambda **_kw: fake_env
        )

        clock = [1025.0]
        res = step8.run_step8_record(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=1025.0,
            recording_wait_timeout_s=120.0,
            recording_poll_interval_s=5.0,
            sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic_fn=lambda: clock[0],
            apply=True,
        )
        assert reads[0] == 3
        assert res["trial_status"] == "passed"
        assert res["elapsed_s"] == pytest.approx(25.0)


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
                dropin = systemd_dir / "silvasonic-recorder@.service.d" / "99-step8-fault.conf"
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
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"print(json.dumps({payload!r}, indent=2))\n"
            "sys.exit(1)\n",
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
    """LF11 & LF12: State dir is /silvasonic-convert, survives steps 11 & 12, staged by step 7."""

    def test_lf11_default_state_dir_and_survives_step11_and_step12_with_same_cli(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        convert = _import_convert("convert")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        assert Path("/silvasonic-convert") == common.DEFAULT_STATE_DIR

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
            [
                "--allow-non-root",
                "--state-dir",
                str(real_state_dir),
                "--disk",
                str(fx["disk_img"]),
                "status",
            ]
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

        # Re-apply Step 11 and execute Step 12 --apply -> silvasonic-convert STILL untouched!
        res11_again = step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            keep_paths=[fx["keep_dir"]],
            apply=True,
        )
        assert res11_again["status"] == "proven"
        prev12_2 = step12.run_step12(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=ready_time,
            apply=False,
        )
        res12 = step12.run_step12(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=real_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            confirm_delete=prev12_2["required_confirmation"],
            now_utc=ready_time,
            apply=True,
        )
        assert res12["status"] == "proven"
        assert (real_state_dir / "state.json").is_file()
        assert (real_state_dir / "convert.py").is_file()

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
            allow_unweighted_io=True,
            apply=True,
        )
        assert res["status"] == "proven"

        staged_convert = fx["state_dir"] / "convert.py"
        assert staged_convert.is_file()
        assert (fx["state_dir"] / "_convert" / "step8.py").is_file()
        assert (fx["state_dir"] / "slot/usr/local/libexec/silvasonic_slot/switcher.py").is_file()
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


class TestLiveFindingsLF9LF12LF3RunbookParsers:
    """LF9, LF12, LF3: Runbook parses every silvasonic-slot & convert.py CLI and uses abs paths."""

    def test_lf9_lf12_lf3_runbook_parses_every_slot_and_convert_cli_and_uses_abs_path_from_step8(
        self,
    ) -> None:
        import re
        import shlex

        convert = _import_convert("convert")
        slot_bridge = _import_convert("_convert.slot_bridge")
        slot_cli = slot_bridge.load_slot_module("cli")

        convert_parser = convert.build_parser()
        slot_parser = slot_cli._build_parser()
        text = RUNBOOK_PATH.read_text(encoding="utf-8")

        # LF3: Step 0 copy command brings persistence.tsv alongside deploy/convert/
        step0_section = text[text.index("## Step 0") : text.index("## Step 1")]
        assert "persistence.tsv" in step0_section

        parsed_slot = 0
        parsed_convert = 0
        for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
            joined = re.sub(r"\\\n\s*", " ", block)
            for raw_line in joined.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                tokens = shlex.split(line)
                if "silvasonic-slot" in tokens:
                    idx = tokens.index("silvasonic-slot")
                    slot_parser.parse_args(tokens[idx + 1 :])
                    parsed_slot += 1
                if any(t.endswith("convert.py") for t in tokens):
                    idx = next(i for i, t in enumerate(tokens) if t.endswith("convert.py"))
                    convert_parser.parse_args(tokens[idx + 1 :])
                    parsed_convert += 1

        assert parsed_slot >= 2, (
            f"expected >=2 silvasonic-slot commands in runbook, got {parsed_slot}"
        )
        assert parsed_convert >= 35

        # LF12: From Step 8 onwards, NO relative deploy/convert/convert.py; use absolute staged path
        step8_to_repairs = text[text.index("## Step 8") : text.index("## Repairs at a Workstation")]
        for block in re.findall(r"```bash\n(.*?)```", step8_to_repairs, flags=re.DOTALL):
            joined = re.sub(r"\\\n\s*", " ", block)
            for raw_line in joined.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "convert.py" not in line:
                    continue
                tokens = shlex.split(line)
                tool_tok = next(t for t in tokens if t.endswith("convert.py"))
                assert tool_tok in (
                    "/silvasonic-convert/convert.py",
                    "/data/silvasonic-convert/convert.py",
                ), f"Step 8..12 runbook command must use staged absolute path, got {tool_tok!r}"


class TestLiveFindingsRigLF1LF2LF3LF4LF6LF10LF13LF14:
    """LF1, LF2, LF3, LF4, LF6, LF10, LF13, LF14: Rehearsal rig correctness and fault reasons."""

    def test_lf2_assert_recorder_finished_flac_excludes_part_flac(self) -> None:
        from silvasonic.test_utils.station_vm import assert_recorder_finished_flac

        class _PartOnlyVm:
            ssh_port = 22222

            def __init__(self, stdout: str) -> None:
                self.stdout = stdout
                self.cmds: list[list[str]] = []

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                self.cmds.append(list(cmd))
                return type("_R", (), {"returncode": 0, "stdout": self.stdout, "stderr": ""})()

        # Only a .part.flac exists -> MUST fail!
        vm_part = _PartOnlyVm(
            "silvasonic-recorder@usb0.service loaded active running\n"
            "FLAC 450:450 8192 2026-12-23T10-00-00Z_00000002.part.flac\n"
        )
        with pytest.raises(AssertionError):
            assert_recorder_finished_flac(vm_part, expected_uid=450, expected_gid=450)
        assert any("*.part.flac" in " ".join(c) for c in vm_part.cmds)

        # Finished .flac alongside .part.flac -> picks the finished .flac!
        vm_both = _PartOnlyVm(
            "silvasonic-recorder@usb0.service loaded active running\n"
            "FLAC 450:450 16384 2026-12-23T10-00-00Z_00000001.flac\n"
            "FLAC 450:450 8192 2026-12-23T10-00-10Z_00000002.part.flac\n"
        )
        info = assert_recorder_finished_flac(vm_both, expected_uid=450, expected_gid=450)
        assert info["filename"] == "2026-12-23T10-00-00Z_00000001.flac"

    def test_lf1_lf3_lf13_stage_before_faults_and_step12_in_rehearsal_and_persistence_path(
        self,
    ) -> None:
        from silvasonic.test_utils.station_vm import (
            convert_rehearsal,
            list_rehearsal_steps_6_to_12,
        )

        # LF11: rig uses /silvasonic-convert and /data/silvasonic-convert (never var/lib)
        assert convert_rehearsal.GUEST_HOST_STATE_DIR == "/silvasonic-convert"
        assert convert_rehearsal.GUEST_DATA_STATE_DIR == "/data/silvasonic-convert"

        # LF3: persistence.tsv is staged beside convert.py where step7 finds it without flags
        expected_tsv = f"{convert_rehearsal.GUEST_CONVERT_DIR}/persistence.tsv"
        assert expected_tsv == convert_rehearsal.GUEST_PERSISTENCE_TSV

        # LF13: list_rehearsal_steps_6_to_12 covers Steps 6..12
        specs = list_rehearsal_steps_6_to_12()
        assert [s.step for s in specs] == [6, 7, 8, 9, 10, 11, 12]

        # LF1: VM test stages convert & bundle BEFORE the first fault
        vm_test_src = (REPO_ROOT / "tests/vm/test_convert_steps_6_to_11.py").read_text(
            encoding="utf-8"
        )
        stage_pos = vm_test_src.index("stage_convert_and_bundle_in_guest(")
        loop_pos = vm_test_src.index("list_rehearsal_steps_6_to_12()")
        assert stage_pos < loop_pos

    def test_lf4_every_seeded_fault_rejects_unrelated_exit3_error(self, tmp_path: Path) -> None:
        """LF4: An unrelated exit 3 (e.g. missing persistence.tsv) MUST NOT pass any fault check."""
        from silvasonic.test_utils.station_vm import (
            RehearsalContext,
            list_rehearsal_steps_6_to_12,
        )

        class _UnrelatedExit3Vm:
            ssh_port = 22222

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                if cmd and cmd[0] == "openssl":
                    return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                return type(
                    "_R",
                    (),
                    {
                        "returncode": 3,
                        "stdout": "",
                        "stderr": "ERROR: cannot locate deploy/image/persistence.tsv",
                    },
                )()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, command, timeout)
                return type(
                    "_R",
                    (),
                    {
                        "returncode": 3,
                        "stdout": "",
                        "stderr": "ERROR: cannot locate deploy/image/persistence.tsv",
                    },
                )()

        ctx = RehearsalContext(
            vm=cast(Any, _UnrelatedExit3Vm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        for spec in list_rehearsal_steps_6_to_12():
            res = spec.run_fault(ctx)
            assert res.passed is False, (
                f"Step {spec.step} fault {spec.fault_name} falsely passed on unrelated exit 3!"
            )

    def test_lf6_lf10_lf13_lf14_step8_nonblocking_trials_step10_activate_error_and_step11_keep(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        # LF6: step8 starts plain, panic, no-root with wait_ssh=False, wait_systemd=False
        class _Step8Vm:
            ssh_port = 22222

            def __init__(self) -> None:
                self.start_calls: list[dict[str, Any]] = []
                self.wait_exits = 0
                self._next_plan = (3, False)

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                if "step8" in joined and "--phase arm" in joined:
                    for t in ("plain", "held", "panic", "no-root"):
                        if f"--trial {t}" in joined:
                            self._next_plan = (4, True)
                            break
                    else:
                        self._next_plan = (3, False)
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 12345 2026-12-23T10-00-00Z_00000001.flac\n",
                            "stderr": "",
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = timeout
                if "whoami" in command:
                    return type(
                        "_R",
                        (),
                        {"returncode": 0, "stdout": f"{user}\n1000\nSUDO_OK\n", "stderr": ""},
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def wait_for_exit(self, *, timeout: float = 120.0) -> Any:
                _ = timeout
                self.wait_exits += 1
                return None

            def start(self, **kwargs: Any) -> Any:
                self.start_calls.append(dict(kwargs))
                part, tb = self._next_plan
                if (part, tb) == (4, True):
                    self._next_plan = (3, False)
                return type("_P", (), {"partition_index": part, "tryboot": tb})()

        vm8 = _Step8Vm()
        ctx8 = RehearsalContext(
            vm=cast(Any, vm8),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res8 = convert_rehearsal.rehearse_step8(ctx8)
        assert res8.passed is True, res8.detail
        nonblocking = [
            c
            for c in vm8.start_calls
            if c.get("wait_ssh") is False and c.get("wait_systemd") is False
        ]
        # Exactly 3 non-blocking trial boots: plain, panic, no-root (LF6)!
        assert len(nonblocking) == 3

        # LF10: step10 MUST fail if `silvasonic-slot activate` returns non-zero != 255
        class _Step10FailActivateVm:
            ssh_port = 22222

            def __init__(self) -> None:
                self.copied: list[str] = []
                self.cmds: list[str] = []

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (cmd, check, timeout)
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def copy_in(self, src: Path, dst: str, recursive: bool = False) -> None:
                _ = (src, recursive)
                self.copied.append(dst)

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, timeout)
                self.cmds.append(command)
                if "silvasonic-slot" in command and " activate" in command:
                    return type(
                        "_R", (), {"returncode": 3, "stdout": "", "stderr": "boot_hash_missing"}
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

        vm10 = _Step10FailActivateVm()
        ctx10 = RehearsalContext(
            vm=cast(Any, vm10),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res10 = convert_rehearsal.rehearse_step10(ctx10)
        assert res10.passed is False, "activate failure (rc=3) must NOT be ignored (LF10)!"
        assert any(dst.startswith("/data/") for dst in vm10.copied)
        assert any("silvasonic-slot" in c and " install " in c for c in vm10.cmds)
        assert any("SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt" in c for c in vm10.cmds)

    def test_lf4_lf13_lf14_positive_fault_reasons_and_step11_step12_rehearsal_with_keep_and_reboot(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import (
            RehearsalContext,
            convert_rehearsal,
            list_rehearsal_steps_6_to_12,
        )

        # 1. Verify EVERY fault_step6..12 passes when the VM returns its exact expected error (LF4)
        expected_errs = {
            6: "ERROR: expected partition 3 in device tree",
            7: "ERROR: certificate_untrusted: signature verification failed",
            8: "ERROR: prerequisite trial 'plain' has status 'not run'",
            9: "ERROR: step 9 confirm expects partition 4 (slot B), found partition 3",
            10: "ERROR: step 10 post-check expects confirmed image slot A (partition 3)",
            11: "ERROR: --keep path does-not-exist/mistyped.flac does not match any file",
            12: "ERROR: step 11 is younger than 7 days",
        }

        class _ExpectedFaultVm:
            ssh_port = 22222

            def __init__(self, expected_err: str) -> None:
                self._err = expected_err

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                if cmd and cmd[0] == "openssl":
                    return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                if cmd and cmd[0] == "python3" and "-c" in cmd:
                    return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                return type("_R", (), {"returncode": 3, "stdout": "", "stderr": self._err})()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, command, timeout)
                return type("_R", (), {"returncode": 3, "stdout": "", "stderr": self._err})()

        for spec in list_rehearsal_steps_6_to_12():
            ctx_f = RehearsalContext(
                vm=cast(Any, _ExpectedFaultVm(expected_errs[spec.step])),
                ssh_key=tmp_path / "k",
                repo_root=REPO_ROOT,
                slot_bundle=tmp_path / "b.tar",
                slot_keyring=tmp_path / "k.pem",
                work_dir=tmp_path,
                disk_path=tmp_path / "d.raw",
            )
            fres = spec.run_fault(ctx_f)
            assert fres.passed is True, f"Step {spec.step} expected fault did not match: {fres}"

        # 2. Exercise rehearse_step11 (with --keep + DB check + rollback + reboot) & rehearse_step12
        class _Step11And12Vm:
            ssh_port = 22222

            def __init__(self) -> None:
                self.reboots = 0
                self.row_deleted = False
                self.user_cmds: list[str] = []

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                if "systemctl reboot" in joined:
                    self.reboots += 1
                    return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                if "SELECT raw_path FROM recordings" in joined:
                    assert "mode=ro" in joined
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "mic1/data/raw/2026-12-05/seg01.flac " + ("a" * 64) + "\n",
                            "stderr": "",
                        },
                    )()
                if "old-disk-20261205" in joined and "sha256sum" in joined:
                    return type(
                        "_R", (), {"returncode": 0, "stdout": ("b" * 64) + "  f\n", "stderr": ""}
                    )()
                if cmd and cmd[0] == "sha256sum":
                    return type(
                        "_R", (), {"returncode": 0, "stdout": ("a" * 64) + "  f\n", "stderr": ""}
                    )()
                if "SELECT deleted_at, deletion_reason" in joined:
                    assert "mode=ro" in joined
                    val = [1734000000000000, "retention"] if self.row_deleted else [None, None]
                    return type(
                        "_R", (), {"returncode": 0, "stdout": json.dumps(val) + "\n", "stderr": ""}
                    )()
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 9999 2026-12-23T10-00-00Z_00000003.flac\n",
                            "stderr": "",
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, timeout)
                self.user_cmds.append(command)
                if "step11-rollback" in command:
                    self.row_deleted = False
                    return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()
                if " step11 " in command:
                    self.row_deleted = True
                    return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()
                if "DELETE wrong" in command:
                    return type(
                        "_R",
                        (),
                        {"returncode": 3, "stdout": "", "stderr": "ERROR: confirmation mismatch"},
                    )()
                if "--json step12" in command:
                    confirm_str = (
                        "DELETE /data/legacy-root (10 bytes) AND /boot/legacy-boot (5 bytes)"
                    )
                    out = json.dumps({"required_confirmation": confirm_str})
                    return type("_R", (), {"returncode": 0, "stdout": out + "\n", "stderr": ""})()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def wait_for_exit(self, *, timeout: float = 120.0) -> None:
                _ = timeout

            def start(self, **kwargs: Any) -> Any:
                _ = kwargs
                return type("_P", (), {"partition_index": 3, "tryboot": False})()

        vm11_12 = _Step11And12Vm()
        ctx = RehearsalContext(
            vm=cast(Any, vm11_12),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res11 = convert_rehearsal.rehearse_step11(ctx)
        assert res11.passed is True, res11.detail
        assert vm11_12.reboots == 1  # LF13: rebooted after step 11!
        assert any("--keep mic1/data/raw/2026-12-05/seg01.flac" in c for c in vm11_12.user_cmds)

        res12 = convert_rehearsal.rehearse_step12(ctx)
        assert res12.passed is True, res12.detail
        assert vm11_12.reboots == 2  # LF13: rebooted after step 12 too!
        assert any("DELETE wrong" in c for c in vm11_12.user_cmds)
        assert any("DELETE /data/legacy-root" in c for c in vm11_12.user_cmds)
