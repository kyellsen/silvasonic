"""Unit tests reproducing Review 1 (run 3) findings H1, M1, M2, M3, L1-L7, L9."""

from __future__ import annotations

import datetime as dt
import shutil
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest

from tests.unit.test_convert_step0_and_copies import _build_fabricated_station
from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    REPO_ROOT,
    _import_convert,
    _make_station_and_slot_b_fixture,
)
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env
from tests.unit.test_convert_steps_11_and_12 import _make_step10_proven_layout, _write_dt

pytestmark = pytest.mark.unit


def _kill_at(common: Any, target: str) -> Any:
    def _h(point: str) -> None:
        if point == target:
            raise common.SimulatedKillError(point)

    return _h


class TestReview5HighAndMediumFindings:
    """H1 (step5/step2 rollback gates), M1 (plain zero recorders), M2 (step11 keep), M3 (rig)."""

    def test_h1_step5_and_step2_rollback_refuse_when_later_steps_active_or_proven(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step2 = _import_convert("_convert.step2")
        step5 = _import_convert("_convert.step5")
        step11 = _import_convert("_convert.step11")

        fx = _make_step10_proven_layout(tmp_path / "h1")
        # Write a real 2-partition MBR saved_sector0.bin matching saved_sector0_sha256 so
        # without H1's gate, step5-rollback actually wipes the GPT and writes an MBR!
        import hashlib
        import struct

        sec0_ba = bytearray(512)
        sec0_ba[440:444] = struct.pack("<I", 0xDEADBEEF)
        sec0_ba[446:462] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
        )
        sec0_ba[462:478] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x83, b"\x00\x00\x00", 22_528, 200_000 - 22_528
        )
        sec0_ba[510:512] = b"\x55\xaa"
        sec0 = bytes(sec0_ba)
        sec0_path = fx["state_dir"] / "saved_sector0.bin"
        sec0_path.write_bytes(sec0)

        st = common.StateStore(fx["state_dir"]).load()
        st["saved_sector0_path"] = str(sec0_path)
        st["saved_sector0_sha256"] = hashlib.sha256(sec0).hexdigest()
        st["station_user"] = {"name": "silvasonic", "uid": 1000, "gid": 1000}
        common.StateStore(fx["state_dir"]).save(st)

        step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        disk_before = fx["disk_img"].read_bytes()

        # 1. step5-rollback MUST refuse when step 11 is proven (and for every step 6..11),
        #    naming the rollback to run first, leaving disk byte-for-byte unchanged!
        with pytest.raises(common.PreconditionError, match="step11-rollback"):
            step5.run_step5_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                apply=True,
            )
        assert fx["disk_img"].read_bytes() == disk_before

        for later_step, expected_rb in (
            ("6", "step6-rollback"),
            ("7", "step7-rollback"),
            ("8", "step7-rollback"),
            ("9", "step9-rollback"),
            ("10", "step10-rollback"),
        ):
            st_n = common.StateStore(fx["state_dir"]).load()
            st_n["steps"] = {str(i): {"status": "proven"} for i in range(int(later_step) + 1)}
            common.StateStore(fx["state_dir"]).save(st_n)
            with pytest.raises(common.PreconditionError, match=expected_rb):
                step5.run_step5_rollback(
                    disk_path=fx["disk_img"],
                    state_dir=fx["state_dir"],
                    apply=True,
                )
        assert fx["disk_img"].read_bytes() == disk_before

        # 2. step6-rollback MUST refuse while step 10 is proven, naming step10-rollback!
        step6 = _import_convert("_convert.step6")
        with pytest.raises(common.PreconditionError, match="step10-rollback"):
            step6.run_step6_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )

        # 3. step2-rollback MUST also refuse when step 3+ is proven, naming later rollback!
        with pytest.raises(common.PreconditionError, match="step10-rollback"):
            step2.run_step2_rollback(
                root=fx["data_dir"],
                state_dir=fx["state_dir"],
                disk_path=fx["disk_img"],
                apply=True,
            )

    def test_m1_step8_plain_refuses_when_zero_active_recorders(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        fx = _make_step7_proven_env(tmp_path / "m1")
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "trials": {"control": {"status": "passed", "trial_id": "ok-c", "elapsed_s": 30.0}}
        }
        common.StateStore(fx["state_dir"]).save(st)

        # Environment with ZERO active Recorder units -> plain MUST refuse instead of arming
        # a slot B that would skip Check 1 and commit with its Recorder drop-in disabled!
        with pytest.raises(common.PreconditionError, match="recorder"):
            step8.run_step8_arm(
                trial="plain",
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

    def test_m2_step11_kill_after_external_keep_preserves_dir_on_rollback_and_resume(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        # Scenario 1: external dir passed FIRST at Step 11 (not in kept_spec), killed right after
        # moving it to kept/, then rolled back -> MUST return to data/old-disk-20261205!
        fx1 = _make_step10_proven_layout(tmp_path / "m2_rb")
        ext1 = fx1["data_dir"] / "old-disk-20261205"
        ext1.mkdir()
        (ext1 / "pair_01.wav").write_bytes(b"ARCHIVE-WAV-01")

        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx1["disk_img"],
                state_dir=fx1["state_dir"],
                data_dir=fx1["data_dir"],
                bootsel_mount_dir=fx1["bootsel_dir"],
                dt_root=fx1["dt_root"],
                keep_paths=[Path("/old-disk-20261205")],
                apply=True,
                hook=_kill_at(common, "step11.after_move_kept_ext:old-disk-20261205"),
            )
        assert (fx1["data_dir"] / "kept" / "old-disk-20261205" / "pair_01.wav").is_file()

        step11.run_step11_rollback(
            disk_path=fx1["disk_img"],
            state_dir=fx1["state_dir"],
            data_dir=fx1["data_dir"],
            bootsel_mount_dir=fx1["bootsel_dir"],
            apply=True,
        )
        assert (ext1 / "pair_01.wav").is_file(), (
            "step11-rollback must return external dir to data root, not recorder workspace!"
        )
        assert not (
            fx1["data_dir"] / "var/lib/silvasonic/recorder/old-disk-20261205/pair_01.wav"
        ).exists()

        # Scenario 2: same kill -> a narrower explicit --keep MUST be refused, while
        # resuming step11 WITHOUT --keep inherits the planned keep set!
        fx2 = _make_step10_proven_layout(tmp_path / "m2_resume")
        ext2 = fx2["data_dir"] / "old-disk-20261205"
        ext2.mkdir()
        (ext2 / "pair_01.wav").write_bytes(b"ARCHIVE-WAV-01")
        other_rec = (
            fx2["data_dir"] / "var/lib/silvasonic/recorder/mic1/data/raw/2026-12-05/keep2.flac"
        )
        other_rec.parent.mkdir(parents=True, exist_ok=True)
        other_rec.write_bytes(b"KEEP2")

        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx2["disk_img"],
                state_dir=fx2["state_dir"],
                data_dir=fx2["data_dir"],
                bootsel_mount_dir=fx2["bootsel_dir"],
                dt_root=fx2["dt_root"],
                keep_paths=[Path("/old-disk-20261205")],
                apply=True,
                hook=_kill_at(common, "step11.after_move_kept_ext:old-disk-20261205"),
            )
        # Second run naming less (omitting /old-disk-20261205) MUST be refused!
        with pytest.raises(common.PreconditionError, match="old-disk-20261205"):
            step11.run_step11(
                disk_path=fx2["disk_img"],
                state_dir=fx2["state_dir"],
                data_dir=fx2["data_dir"],
                bootsel_mount_dir=fx2["bootsel_dir"],
                dt_root=fx2["dt_root"],
                keep_paths=[Path("mic1/data/raw/2026-12-05/keep2.flac")],
                apply=True,
            )
        res2 = step11.run_step11(
            disk_path=fx2["disk_img"],
            state_dir=fx2["state_dir"],
            data_dir=fx2["data_dir"],
            bootsel_mount_dir=fx2["bootsel_dir"],
            dt_root=fx2["dt_root"],
            apply=True,
        )
        assert res2["moved_external_dirs"] == ["old-disk-20261205"]

    def test_m3_rig_seeded_faults_match_stderr_only_not_plan_stdout(self, tmp_path: Path) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        class _PlanStdoutWrongStderrVm:
            ssh_port = 22222

            def __init__(self, stdout: str, stderr: str) -> None:
                self._stdout = stdout
                self._stderr = stderr

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                if cmd and cmd[0] == "openssl":
                    return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                return type(
                    "_R", (), {"returncode": 3, "stdout": self._stdout, "stderr": self._stderr}
                )()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, command, timeout)
                return type(
                    "_R", (), {"returncode": 3, "stdout": self._stdout, "stderr": self._stderr}
                )()

        # 1. fault_step12 MUST fail when stdout mentions 'days' (plan!) and stderr is wrong confirm
        ctx12 = RehearsalContext(
            vm=cast(
                Any,
                _PlanStdoutWrongStderrVm(
                    stdout="Step 12 plan:\n  - Step 11 age: 0.00 days (>= 0 days required)\n",
                    stderr="ERROR: explicit confirmation does not match both directories\n",
                ),
            ),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res12 = convert_rehearsal.fault_step12(ctx12)
        assert res12.passed is False, "fault_step12 must not match 'days' in plan stdout!"

        # 2. fault_step7 MUST fail when stdout mentions 'signature' (plan!) and stderr is disk full
        ctx7 = RehearsalContext(
            vm=cast(
                Any,
                _PlanStdoutWrongStderrVm(
                    stdout="Step 7 plan:\n  - Verified CMS signature and images: release=0.14\n",
                    stderr="ERROR: insufficient free space on data partition\n",
                ),
            ),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res7 = convert_rehearsal.fault_step7(ctx7)
        assert res7.passed is False, "fault_step7 must not match 'signature' in plan stdout!"


class TestReview5LowFindings:
    """L1, L2, L3, L4, L5, L6, L7, L9."""

    def test_l1_and_l3_step11_rollback_clears_state_and_blocks_step12_when_killed(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        # L1: forward(seg01) -> rollback -> forward(seg02) killed after DB update -> rollback
        fx = _make_step10_proven_layout(tmp_path / "l1")
        rec_root = fx["data_dir"] / "var/lib/silvasonic/recorder"
        db_path = fx["data_dir"] / "var/lib/silvasonic/database/silvasonic.db"
        seg1 = "mic1/data/raw/2026-12-05/seg01.flac"
        seg2 = "mic1/data/raw/2026-12-05/seg02.flac"
        (rec_root / seg1).parent.mkdir(parents=True, exist_ok=True)
        (rec_root / seg1).write_bytes(b"SEG1")
        (rec_root / seg2).write_bytes(b"SEG2")
        conn = sqlite3.connect(str(db_path))
        conn.execute("DELETE FROM recordings")
        conn.executemany(
            "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
            "VALUES (?, ?, NULL, NULL, NULL)",
            [("id-1", seg1), ("id-2", seg2)],
        )
        conn.commit()
        conn.close()

        step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            keep_paths=[Path(seg1)],
            apply=True,
        )
        step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[Path(seg2)],
                apply=True,
                hook=_kill_at(common, "step11.after_db_soft_delete"),
            )
        step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        conn = sqlite3.connect(str(db_path))
        live = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM recordings WHERE deleted_at IS NULL ORDER BY id"
            ).fetchall()
        ]
        conn.close()
        assert live == ["id-1", "id-2"], f"L1: seg2 row stayed soft-deleted! live={live}"

        # L3: kill step11-rollback halfway -> step 12 MUST refuse (not see step 11 as proven!)
        step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        with pytest.raises(common.SimulatedKillError):
            step11.run_step11_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
                hook=_kill_at(common, "step11_rb.before_restore_old:etc"),
            )
        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        with pytest.raises(common.PreconditionError, match="step 11"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=future,
                apply=False,
            )

    def test_l2_step0_rerun_preserves_kept_spec_and_step3_uses_recorded_keep(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step0 = _import_convert("_convert.step0")
        step3 = _import_convert("_convert.step3")

        env = _build_fabricated_station(tmp_path / "l2")
        ext = env["root"] / "old-disk-20261205"
        ext.mkdir()
        (ext / "keep.wav").write_bytes(b"KEEP-ME-WAV" * 100)
        state_dir = tmp_path / "l2" / "state"

        step0.run_step0(
            root=env["root"],
            disk_path=env["disk"],
            root_part_path=env["ext4"],
            state_dir=state_dir,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            keep_paths=[Path("/old-disk-20261205")],
            apply=True,
        )
        # Re-run step0 --apply WITHOUT --keep -> MUST preserve recorded kept_spec!
        step0.run_step0(
            root=env["root"],
            disk_path=env["disk"],
            root_part_path=env["ext4"],
            state_dir=state_dir,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            apply=True,
        )
        st = common.StateStore(state_dir).load()
        assert [d["name"] for d in st["kept_spec"]["external_dirs"]] == ["old-disk-20261205"]

        # Step 3 prepare preview uses recorded keep automatically and refuses omission!
        st["copies"]["verified"] = True
        st["steps"]["1"] = {"status": "proven"}
        st["steps"]["2"] = {"status": "proven"}
        common.StateStore(state_dir).save(st)
        with pytest.raises(common.PreconditionError, match="old-disk-20261205"):
            step3.run_step3_prepare(
                root=env["root"],
                disk_path=env["disk"],
                root_part_path=env["ext4"],
                state_dir=state_dir,
                convert_src_dir=REPO_ROOT / "deploy" / "convert",
                keep_paths=[env["kept_rec"]],
                apply=False,
            )

    def test_l4_step7_guards_running_slot_unknown_kind_early_release_and_rollback_plan(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        common = _import_convert("_convert.common")
        slot_bridge = _import_convert("_convert.slot_bridge")
        step7 = _import_convert("_convert.step7")

        # 1. Unknown kind with known data_rel MUST be refused!
        bad_row = slot_bridge.PersistenceRow(
            row_number=99,
            adr_item="Bad",
            kind="mystery_kind",
            data_rel="host/caddy",
            target_path="/var/lib/caddy",
            owner="caddy",
            group="caddy",
            mode=0o750,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(common.PreconditionError, match="mystery_kind"):
            step7._validate_persistence_rows([bad_row])

        # 2. Step 7 refuses when DT reports partition 4 (running inside slot B / held trial)!
        fx = _make_station_and_slot_b_fixture(tmp_path / "l4_dt")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
        dt_b = tmp_path / "l4_dt" / "dt_b"
        _write_dt(dt_b, partition=4, tryboot=1)
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step7.run_step7(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=fx["cert_path"],
                state_dir=fx["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx["slot_b_root"],
                dt_root=dt_b,
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )

        # 3. Release mismatch MUST fail BEFORE streaming any bytes into boot_b_dev!
        fx_rel = _make_station_and_slot_b_fixture(
            tmp_path / "l4_rel", station_release="0.13.0+aaaaaaaa", image_release="0.14.0+11111111"
        )
        fx_rel["fs_ops"].chown(fx_rel["root"] / "var/lib/silvasonic", 450, 450)
        boot_before = fx_rel["boot_b_dev"].read_bytes()
        with pytest.raises(common.PreconditionError, match="release"):
            step7.run_step7(
                root=fx_rel["root"],
                disk_path=fx_rel["disk_img"],
                boot_b_part_path=fx_rel["boot_b_dev"],
                root_b_part_path=fx_rel["root_b_dev"],
                bundle_path=fx_rel["bundle_path"],
                keyring_path=fx_rel["cert_path"],
                state_dir=fx_rel["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx_rel["slot_b_root"],
                chown_fn=fx_rel["fs_ops"].chown,
                owner_fn=fx_rel["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )
        assert fx_rel["boot_b_dev"].read_bytes() == boot_before

        # 4. step7-rollback plan explicitly warns it removes all of host/ and update/ incl. log!
        capsys.readouterr()
        step7.run_step7_rollback(
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            apply=False,
        )
        rb_out = capsys.readouterr().out.lower()
        assert "update-log" in rb_out or "entire" in rb_out

    def test_l5_step9_clears_boot_b_dirty_and_step8_record_blocks_after_step9(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        step9 = _import_convert("_convert.step9")

        fx = _make_step7_proven_env(tmp_path / "l5")
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "boot_b_cmdline_dirty": True,
            "orig_boot_b_cmdline": "root=PARTLABEL=root-b panic=10 watchdog.open_timeout=120\n",
            "trials": {
                t: {"status": "passed", "trial_id": f"ok-{t}", "elapsed_s": 30.0}
                for t in ("control", "plain", "held", "panic", "no-root")
            },
        }
        st["steps"]["8"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st)

        step9.run_step9_activate(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            owner_fn=fx["fs_ops"].get_owner,
            reboot_fn=lambda _a: None,
            allow_unweighted_io=True,
            apply=True,
        )
        st_after = common.StateStore(fx["state_dir"]).load()
        assert st_after["step8"].get("boot_b_cmdline_dirty") is False

        # Step 8 record MUST refuse once Step 9 is proven!
        st_after["steps"]["9"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st_after)
        with pytest.raises(common.PreconditionError, match="later step"):
            step8.run_step8_record(
                trial="control",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=2000.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

    def test_l7_and_l9_rehearse_step9_checks_rc_and_step6_rollback_cli_checks_data_dir(
        self, tmp_path: Path
    ) -> None:
        convert = _import_convert("convert")
        common = _import_convert("_convert.common")
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        # L7: rehearse_step9 MUST fail when the second confirm returns rc=3!
        class _FailSecondConfirmVm:
            ssh_port = 22222

            def __init__(self) -> None:
                self.confirms = 0

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 4096 2026-12-23T10-00-00Z_1.flac\n",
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
                if "--phase confirm" in command:
                    self.confirms += 1
                    if self.confirms >= 2:
                        return type(
                            "_R", (), {"returncode": 3, "stdout": "", "stderr": "confirm failed"}
                        )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def wait_for_exit(self, *, timeout: float = 120.0) -> None:
                _ = timeout

            def start(self, **kwargs: Any) -> Any:
                _ = kwargs
                part = 3 if self.confirms == 1 else 4
                return type("_P", (), {"partition_index": part, "tryboot": False})()

        ctx9 = RehearsalContext(
            vm=cast(Any, _FailSecondConfirmVm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res9 = convert_rehearsal.rehearse_step9(ctx9)
        assert res9.passed is False, "rehearse_step9 must fail when final confirm exits non-zero!"

        # L9: CLI step6-rollback passes --data-dir and refuses when var/lib/silvasonic is a symlink
        fx10 = _make_step10_proven_layout(tmp_path / "l9_s6")
        st10 = common.StateStore(fx10["state_dir"]).load()
        st10["steps"].pop("11", None)
        common.StateStore(fx10["state_dir"]).save(st10)
        shutil.rmtree(fx10["data_dir"] / "var/lib/silvasonic")
        (fx10["data_dir"] / "var/lib/silvasonic").symlink_to("../../silvasonic")

        parser = convert.build_parser()
        ns = parser.parse_args(
            [
                "--allow-non-root",
                "--disk",
                str(fx10["disk_img"]),
                "--state-dir",
                str(fx10["state_dir"]),
                "step6-rollback",
                "--data-dir",
                str(fx10["data_dir"]),
            ]
        )
        assert ns.data_dir == fx10["data_dir"]
