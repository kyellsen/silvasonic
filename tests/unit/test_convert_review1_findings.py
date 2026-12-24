"""Red-first unit tests for Review 1 findings (H1-H3, M1-M2, M5, L3-L5, L7-L8)."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_convert_step6_and_meta import _make_gpt_disk_and_state
from tests.unit.test_convert_step7 import PERSISTENCE_TSV, _make_station_and_slot_b_fixture
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env, _write_dt
from tests.unit.test_convert_steps_11_and_12 import _make_step10_proven_layout

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _kill_at(common: Any, target: str) -> Any:
    def _hook(pt: str) -> None:
        if pt == target:
            raise common.SimulatedKillError(pt)

    return _hook


def _snapshot_dir(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = f"symlink:{os.readlink(p)}"
        elif p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class TestHighFindingsH1H2H3AndL7BootSafetyGates:
    """H1, H2, H3, L7: Forward/backward gates and boot-safety guards."""

    def test_h1_step11_refuses_missing_garbage_mismatched_autoboot_and_rollback_invalidates_later(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        step11 = _import_convert("_convert.step11")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")

        # 1. Under H1, step6-rollback refuses while later steps are proven (naming step10-rollback);
        #    rolling back Step 10 first invalidates later steps and Step 11 MUST refuse!
        fx_rb = _make_step10_proven_layout(tmp_path / "h1_rb")
        with pytest.raises(common.PreconditionError, match="step10-rollback"):
            step6.run_step6_rollback(
                disk_path=fx_rb["disk_img"],
                state_dir=fx_rb["state_dir"],
                bootsel_mount_dir=fx_rb["bootsel_dir"],
                apply=True,
            )
        step10 = _import_convert("_convert.step10")
        step10.run_step10_rollback(
            disk_path=fx_rb["disk_img"],
            data_dir=fx_rb["data_dir"],
            state_dir=fx_rb["state_dir"],
            bootsel_mount_dir=fx_rb["bootsel_dir"],
            apply=True,
        )
        st_after_rb = common.StateStore(fx_rb["state_dir"]).load()
        assert st_after_rb["steps"]["10"]["status"] == "rolled_back"
        p1_before = _snapshot_dir(fx_rb["bootsel_dir"])
        with pytest.raises(common.PreconditionError):
            step11.run_step11(
                disk_path=fx_rb["disk_img"],
                data_dir=fx_rb["data_dir"],
                state_dir=fx_rb["state_dir"],
                bootsel_mount_dir=fx_rb["bootsel_dir"],
                apply=True,
            )
        assert _snapshot_dir(fx_rb["bootsel_dir"]) == p1_before

        # 2. Missing autoboot.txt -> Step 11 refuses and leaves partition 1 untouched!
        fx_miss = _make_step10_proven_layout(tmp_path / "h1_miss")
        (fx_miss["bootsel_dir"] / "autoboot.txt").unlink()
        p1_miss = _snapshot_dir(fx_miss["bootsel_dir"])
        with pytest.raises(common.PreconditionError, match="autoboot"):
            step11.run_step11(
                disk_path=fx_miss["disk_img"],
                data_dir=fx_miss["data_dir"],
                state_dir=fx_miss["state_dir"],
                bootsel_mount_dir=fx_miss["bootsel_dir"],
                dt_root=fx_miss["dt_root"],
                apply=True,
            )
        assert _snapshot_dir(fx_miss["bootsel_dir"]) == p1_miss

        # 3. Garbage autoboot.txt -> Step 11 refuses and leaves partition 1 untouched!
        fx_garb = _make_step10_proven_layout(tmp_path / "h1_garb")
        (fx_garb["bootsel_dir"] / "autoboot.txt").write_bytes(b"corrupt garbage\n")
        p1_garb = _snapshot_dir(fx_garb["bootsel_dir"])
        with pytest.raises(common.PreconditionError, match="autoboot"):
            step11.run_step11(
                disk_path=fx_garb["disk_img"],
                data_dir=fx_garb["data_dir"],
                state_dir=fx_garb["state_dir"],
                bootsel_mount_dir=fx_garb["bootsel_dir"],
                dt_root=fx_garb["dt_root"],
                apply=True,
            )
        assert _snapshot_dir(fx_garb["bootsel_dir"]) == p1_garb

        # 4. autoboot.txt names slot B while confirmed running slot is A -> Step 11 refuses!
        fx_mis = _make_step10_proven_layout(tmp_path / "h1_mis")
        autoboot_mod.repair_autoboot_file(fx_mis["bootsel_dir"] / "autoboot.txt", "b")
        p1_mis = _snapshot_dir(fx_mis["bootsel_dir"])
        with pytest.raises(common.PreconditionError, match="autoboot"):
            step11.run_step11(
                disk_path=fx_mis["disk_img"],
                data_dir=fx_mis["data_dir"],
                state_dir=fx_mis["state_dir"],
                bootsel_mount_dir=fx_mis["bootsel_dir"],
                dt_root=fx_mis["dt_root"],
                apply=True,
            )
        assert _snapshot_dir(fx_mis["bootsel_dir"]) == p1_mis

    def test_h2_step6_format_refuses_when_autoboot_exists_or_booted_p3_or_later_step_proven(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        fat = _import_convert("_convert.fat")
        step6 = _import_convert("_convert.step6")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")

        disk_img, boot_p1, boot_a_img, p1_dir, sys_block, state_dir = _make_gpt_disk_and_state(
            tmp_path / "h2"
        )
        root = tmp_path / "h2_root"
        (root / "proc").mkdir(parents=True)
        (root / "proc/mounts").write_text("", encoding="utf-8")
        boot_a_dir = tmp_path / "h2_boot_a"
        boot_a_dir.mkdir()
        # Run initial format so boot-a has a known FAT volume UUID
        r1 = step6.run_step6_format(
            disk_path=disk_img,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a_img,
            state_dir=state_dir,
            root=root,
            boot_source_dir=p1_dir,
            boot_a_mount_dir=boot_a_dir,
            sys_block_dir=sys_block,
            apply=True,
        )
        vol_before = r1["boot_a_vol_uuid"]

        # Case A: autoboot.txt exists on partition 1 -> format MUST refuse and leave boot-a intact
        autoboot_mod.repair_autoboot_file(p1_dir / "autoboot.txt", "a")
        with pytest.raises(common.PreconditionError, match="autoboot"):
            step6.run_step6_format(
                disk_path=disk_img,
                boot_part_path=boot_p1,
                boot_a_part_path=boot_a_img,
                state_dir=state_dir,
                root=root,
                boot_source_dir=p1_dir,
                boot_a_mount_dir=boot_a_dir,
                sys_block_dir=sys_block,
                apply=True,
            )
        assert fat.read_fat32_volume_uuid(boot_a_img) == vol_before

        # Case B: autoboot removed, but DT says currently booted on partition 3 -> format refuses!
        (p1_dir / "autoboot.txt").unlink()
        dt_p3 = tmp_path / "dt_p3"
        _write_dt(dt_p3, partition=3, tryboot=0)
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step6.run_step6_format(
                disk_path=disk_img,
                boot_part_path=boot_p1,
                boot_a_part_path=boot_a_img,
                state_dir=state_dir,
                root=root,
                boot_source_dir=p1_dir,
                boot_a_mount_dir=boot_a_dir,
                dt_root=dt_p3,
                sys_block_dir=sys_block,
                apply=True,
            )
        assert fat.read_fat32_volume_uuid(boot_a_img) == vol_before

        # Case C: Step 7 proven -> format refuses!
        st = common.StateStore(state_dir).load()
        st["steps"]["6"] = {"status": "proven"}
        st["steps"]["7"] = {"status": "proven"}
        common.StateStore(state_dir).save(st)
        with pytest.raises(common.PreconditionError, match="step 7"):
            step6.run_step6_format(
                disk_path=disk_img,
                boot_part_path=boot_p1,
                boot_a_part_path=boot_a_img,
                state_dir=state_dir,
                root=root,
                boot_source_dir=p1_dir,
                boot_a_mount_dir=boot_a_dir,
                sys_block_dir=sys_block,
                apply=True,
            )
        assert fat.read_fat32_volume_uuid(boot_a_img) == vol_before

    def test_h3_step9_rollback_refuses_when_slot_a_not_legacy_confirmed_or_boot_a_changed(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step9 = _import_convert("_convert.step9")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path / "h3")
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        st["steps"]["9"] = {"status": "proven"}
        boot_a_dir = tmp_path / "boot_a_dir"
        boot_a_dir.mkdir()
        (boot_a_dir / "config.txt").write_text("[all]\narm_64bit=1\n", encoding="utf-8")
        st["step6"] = {
            "phase": "proven",
            "boot_files": {
                "config.txt": hashlib.sha256(b"[all]\narm_64bit=1\n").hexdigest(),
            },
        }
        common.StateStore(fx["state_dir"]).save(st)
        autoboot_mod.repair_autoboot_file(fx["bootsel_dir"] / "autoboot.txt", "b")

        # 1. Step 10 started writing slot A (status="writing", kind="image") -> MUST refuse!
        slot_st = state_mod.read_state(fx["root"] / "update/state.json")
        slot_st.confirmed_slot = "b"
        slot_st.slots["a"].kind = "image"
        slot_st.slots["a"].status = "writing"
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)

        with pytest.raises(common.PreconditionError, match="step10-rollback"):
            step9.run_step9_rollback(
                disk_path=fx["disk_img"],
                data_dir=fx["root"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                boot_a_mount_dir=boot_a_dir,
                trigger_reboot=False,
                apply=True,
            )
        assert autoboot_mod.inspect_autoboot_file(fx["bootsel_dir"] / "autoboot.txt") == "valid_b"

        # 2. Even if state still says legacy+confirmed, boot-a files altered -> MUST refuse!
        slot_st.slots["a"].kind = "legacy"
        slot_st.slots["a"].status = "confirmed"
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)
        (boot_a_dir / "config.txt").write_text("[all]\n# overwritten by image\n", encoding="utf-8")

        with pytest.raises(common.PreconditionError, match="step10-rollback"):
            step9.run_step9_rollback(
                disk_path=fx["disk_img"],
                data_dir=fx["root"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                boot_a_mount_dir=boot_a_dir,
                trigger_reboot=False,
                apply=True,
            )
        assert autoboot_mod.inspect_autoboot_file(fx["bootsel_dir"] / "autoboot.txt") == "valid_b"

    def test_l7_step7_and_step8_refuse_after_later_steps_proven(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        step8 = _import_convert("_convert.step8")

        fx = _make_step7_proven_env(tmp_path / "l7")
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        st["steps"]["9"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st)

        with pytest.raises(common.PreconditionError, match="later step"):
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
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )

        with pytest.raises(common.PreconditionError, match="step 9"):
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
                apply=True,
            )


class TestMediumFindingsM1M2M5AndL4Step11AndStep8:
    """M1, M2, M5, L4: Step 11 kill-resume equality, strict --keep, L4, and Step 8 freshness."""

    def test_m1_step11_kill_between_kept_moves_and_db_converges_to_identical_state(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        # Reference uninterrupted run with TWO explicit --keep files
        fx_ref = _make_step10_proven_layout(tmp_path / "m1_ref")
        keep_files = [Path(r) for r in fx_ref["kept_rels"]]
        step11.run_step11(
            disk_path=fx_ref["disk_img"],
            data_dir=fx_ref["data_dir"],
            state_dir=fx_ref["state_dir"],
            bootsel_mount_dir=fx_ref["bootsel_dir"],
            dt_root=fx_ref["dt_root"],
            keep_paths=keep_files,
            apply=True,
        )
        ref_state = common.StateStore(fx_ref["state_dir"]).load()["step11"]
        ref_kept = _snapshot_dir(fx_ref["data_dir"] / "kept")

        def _db_rows(data_dir: Path) -> list[tuple[str, str, bool, str | None]]:
            conn = sqlite3.connect(str(data_dir / "silvasonic/database/silvasonic.db"))
            try:
                rows = conn.execute(
                    "SELECT id, raw_path, deleted_at IS NOT NULL, deletion_reason "
                    "FROM recordings ORDER BY id"
                ).fetchall()
                return [(str(r[0]), str(r[1]), bool(r[2]), r[3]) for r in rows]
            finally:
                conn.close()

        ref_rows = _db_rows(fx_ref["data_dir"])
        # ORDER BY id -> rec-dec23-1 (live=False), rec-dec5-1 (deleted=True), rec-dec5-2 (True)
        assert [r[2] for r in ref_rows] == [False, True, True]

        # Kill after moving the FIRST kept file and at before_db_soft_delete, then re-run
        first_rel = fx_ref["kept_rels"][0]
        for kill_pt in (f"step11.after_move_kept:{first_rel}", "step11.before_db_soft_delete"):
            fx_k = _make_step10_proven_layout(tmp_path / f"m1_{kill_pt.replace('/', '_')}")
            with pytest.raises(common.SimulatedKillError):
                step11.run_step11(
                    disk_path=fx_k["disk_img"],
                    data_dir=fx_k["data_dir"],
                    state_dir=fx_k["state_dir"],
                    bootsel_mount_dir=fx_k["bootsel_dir"],
                    dt_root=fx_k["dt_root"],
                    keep_paths=keep_files,
                    apply=True,
                    hook=_kill_at(common, kill_pt),
                )
            step11.run_step11(
                disk_path=fx_k["disk_img"],
                data_dir=fx_k["data_dir"],
                state_dir=fx_k["state_dir"],
                bootsel_mount_dir=fx_k["bootsel_dir"],
                dt_root=fx_k["dt_root"],
                keep_paths=keep_files,
                apply=True,
            )
            got_state = common.StateStore(fx_k["state_dir"]).load()["step11"]
            assert _db_rows(fx_k["data_dir"]) == ref_rows, f"DB mismatch after {kill_pt}"
            assert _snapshot_dir(fx_k["data_dir"] / "kept") == ref_kept
            for key in (
                "moved_kept_recordings",
                "soft_deleted_recording_ids",
                "moved_old_top_entries",
                "moved_boot_entries",
                "moved_excluded_identity",
            ):
                assert sorted(got_state[key]) == sorted(ref_state[key]), (
                    f"state['step11'][{key!r}] mismatch after {kill_pt}"
                )

    def test_m5_step11_refuses_nonexistent_keep_path_unless_already_in_kept(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        fx = _make_step10_proven_layout(tmp_path / "m5")
        with pytest.raises(common.PreconditionError, match="does not match"):
            step11.run_step11(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[Path("mic1/data/raw/2026-12-05/mistyped-missing.flac")],
                apply=True,
            )
        # Nothing moved when refused
        assert (fx["data_dir"] / "silvasonic").is_symlink()

    def test_m2_step8_control_requires_reboot_after_arm_and_trials_reject_stale_evidence(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path / "m2")

        # 1. Control without a reboot (boot_back_wall_s <= armed_wall_s) MUST FAIL!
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
        with pytest.raises(common.PreconditionError, match="reboot"):
            step8.run_step8_record(
                trial="control",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=990.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

        # Now pass control properly with boot_back_wall_s > armed_wall_s
        step8.run_step8_record(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=1025.0,
            check_recording_fn=lambda: (True, "ok"),
            apply=True,
        )

        # 2. Plain trial with ONLY a stale confirm_failed audit entry from BEFORE armed_at -> FAIL!
        old_ts = "2020-01-01T00:00:00Z"
        state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp=old_ts,
            from_slot="a",
            to_slot="b",
            from_release="0.14.0",
            to_release="0.14.0",
            bundle_name="b",
            bundle_sha256="0" * 64,
            result="confirm_failed",
            reason="recorder not active",
        )
        r_plain_arm = step8.run_step8_arm(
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
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=2000.0,
            apply=True,
        )
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": r_plain_arm["trial_id"],
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": "root=PARTLABEL=root-b silvasonic.slot=b panic=10",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(common.PreconditionError, match="confirm_failed"):
            step8.run_step8_record(
                trial="plain",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=2130.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

        # Pass plain with fresh entry after armed_at
        fresh_ts = (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp=fresh_ts,
            from_slot="a",
            to_slot="b",
            from_release="0.14.0",
            to_release="0.14.0",
            bundle_name="b",
            bundle_sha256="0" * 64,
            result="confirm_failed",
            reason="recorder not active",
        )
        step8.run_step8_record(
            trial="plain",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=2130.0,
            check_recording_fn=lambda: (True, "ok"),
            apply=True,
        )

        # 3. Held trial: arm removes stale acceptance file AND record rejects stale log/acceptance!
        stale_acc = fx["root"] / "update/held-trial-acceptance.json"
        stale_acc.write_text(json.dumps({"ok": True, "checked_at": old_ts}), encoding="utf-8")
        state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp=old_ts,
            from_slot="a",
            to_slot="b",
            from_release="0.14.0",
            to_release="0.14.0",
            bundle_name="b",
            bundle_sha256="0" * 64,
            result="deadline_timeout",
            reason="600s deadline",
        )
        r_held_arm = step8.run_step8_arm(
            trial="held",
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
            now_wall_s=3000.0,
            apply=True,
        )
        # arm MUST have removed stale acceptance file
        assert not stale_acc.exists()
        # Even if a stale acceptance file from before armed_at is placed back, record MUST FAIL!
        stale_acc.write_text(json.dumps({"ok": True, "checked_at": old_ts}), encoding="utf-8")
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": r_held_arm["trial_id"],
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": "root=PARTLABEL=root-b silvasonic.slot=b panic=10",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(common.PreconditionError, match="held"):
            step8.run_step8_record(
                trial="held",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=3610.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

    def test_l4_step11_preview_names_excluded_files_stage2_migration_and_custom_state_dir(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        step11 = _import_convert("_convert.step11")

        fx = _make_step10_proven_layout(tmp_path / "l4")
        # Add real stage2-migration/ directory under etc/silvasonic/
        s2_dir = fx["data_dir"] / "etc/silvasonic/stage2-migration"
        s2_dir.mkdir(parents=True)
        (s2_dir / "state.json").write_text('{"done":true}\n', encoding="utf-8")

        # Put custom --state-dir inside data_dir with a non-default name
        custom_state_dir = fx["data_dir"] / "my-custom-convert-state"
        custom_state_dir.mkdir(parents=True)
        (custom_state_dir / "state.json").write_bytes((fx["state_dir"] / "state.json").read_bytes())

        capsys.readouterr()
        step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=custom_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=False,
        )
        out = capsys.readouterr().out
        # Preview MUST name the excluded identity entries, not just a count!
        assert "stage2-migration" in out
        assert "cutover-state.json" in out

        res = step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=custom_state_dir,
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        assert res["status"] == "proven"
        # Custom --state-dir MUST NOT move to legacy-root!
        assert (custom_state_dir / "state.json").is_file()
        assert not (fx["data_dir"] / "legacy-root/my-custom-convert-state").exists()
        # stage2-migration MUST move into legacy-root/etc-silvasonic-excluded/
        assert (fx["data_dir"] / "legacy-root/etc-silvasonic-excluded/stage2-migration").is_dir()
        assert not (fx["data_dir"] / "identity/stage2-migration").exists()


class TestLowFindingsL3L5L8:
    """L3, L5, L8: Extra kill hooks/sweeps, busy umount error, and all 4 real Step 8 faults."""

    def test_l5_mount_partition_raises_precondition_error_when_umount_stays_busy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        common = _import_convert("_convert.common")
        slot_bridge = _import_convert("_convert.slot_bridge")

        def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "mount":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 32, "", "umount: target is busy.")

        monkeypatch.setattr(slot_bridge.subprocess, "run", _fake_run)
        monkeypatch.setattr(slot_bridge.os, "sync", lambda: None)

        with (
            pytest.raises(common.PreconditionError, match="busy"),
            slot_bridge.mount_partition(
                tmp_path / "dev",
                fstype="vfat",
                mountpoint=tmp_path / "mnt",
                writable=False,
            ),
        ):
            pass

    def test_l3_step7_extra_kill_hooks_and_step6_format_testboot_step8_arm_kill_sweeps(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        step7 = _import_convert("_convert.step7")
        step8 = _import_convert("_convert.step8")

        # 1. Step 7 emits kill hooks for host tree copy, ssh keys, timezone, and staged tool
        fx7 = _make_station_and_slot_b_fixture(tmp_path / "l3_step7")
        fx7["fs_ops"].chown(fx7["root"] / "var/lib/silvasonic", 450, 450)
        pts7: list[str] = []
        step7.run_step7(
            root=fx7["root"],
            disk_path=fx7["disk_img"],
            boot_b_part_path=fx7["boot_b_dev"],
            root_b_part_path=fx7["root_b_dev"],
            bundle_path=fx7["bundle_path"],
            keyring_path=fx7["cert_path"],
            state_dir=fx7["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx7["slot_b_root"],
            chown_fn=fx7["fs_ops"].chown,
            owner_fn=fx7["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
            hook=pts7.append,
        )
        assert any("ssh" in p for p in pts7), f"missing ssh kill hook in {pts7}"
        assert any("timezone" in p for p in pts7), f"missing timezone kill hook in {pts7}"
        assert any("stage_tool" in p for p in pts7), f"missing stage_tool kill hook in {pts7}"

        # 2. Step 6 format & test-boot kill sweeps converge
        def _new_s6(tag: str) -> tuple[Path, Path, Path, Path, Path, Path, Path, Path]:
            d, bp1, ba, p1d, sb, sd = _make_gpt_disk_and_state(tmp_path / tag)
            rt = tmp_path / f"{tag}_root"
            (rt / "proc").mkdir(parents=True)
            (rt / "proc/mounts").write_text("", encoding="utf-8")
            bad = tmp_path / f"{tag}_ba"
            bad.mkdir()
            return d, bp1, ba, p1d, sb, sd, rt, bad

        d, bp1, ba, p1d, sb, sd, rt, bad = _new_s6("l3_s6_rec")
        fmt_pts: list[str] = []
        step6.run_step6_format(
            disk_path=d,
            boot_part_path=bp1,
            boot_a_part_path=ba,
            state_dir=sd,
            root=rt,
            boot_source_dir=p1d,
            boot_a_mount_dir=bad,
            sys_block_dir=sb,
            apply=True,
            hook=fmt_pts.append,
        )
        assert len(fmt_pts) >= 4
        for idx, pt in enumerate(fmt_pts):
            d, bp1, ba, p1d, sb, sd, rt, bad = _new_s6(f"l3_s6_fmt_{idx}")
            with pytest.raises(common.SimulatedKillError):
                step6.run_step6_format(
                    disk_path=d,
                    boot_part_path=bp1,
                    boot_a_part_path=ba,
                    state_dir=sd,
                    root=rt,
                    boot_source_dir=p1d,
                    boot_a_mount_dir=bad,
                    sys_block_dir=sb,
                    apply=True,
                    hook=_kill_at(common, pt),
                )
            res = step6.run_step6_format(
                disk_path=d,
                boot_part_path=bp1,
                boot_a_part_path=ba,
                state_dir=sd,
                root=rt,
                boot_source_dir=p1d,
                boot_a_mount_dir=bad,
                sys_block_dir=sb,
                apply=True,
            )
            assert res["status"] == "formatted"

        # Step 6 test-boot kill sweep converges
        tb_pts: list[str] = []
        step6.run_step6_test_boot(
            disk_path=d,
            state_dir=sd,
            bootsel_mount_dir=p1d,
            reboot_fn=lambda _a: None,
            apply=True,
            hook=tb_pts.append,
        )
        assert len(tb_pts) >= 2
        for idx, pt in enumerate(tb_pts):
            d2, bp1_2, ba2, p1d2, sb2, sd2, rt2, bad2 = _new_s6(f"l3_s6_tb_{idx}")
            step6.run_step6_format(
                disk_path=d2,
                boot_part_path=bp1_2,
                boot_a_part_path=ba2,
                state_dir=sd2,
                root=rt2,
                boot_source_dir=p1d2,
                boot_a_mount_dir=bad2,
                sys_block_dir=sb2,
                apply=True,
            )
            with pytest.raises(common.SimulatedKillError):
                step6.run_step6_test_boot(
                    disk_path=d2,
                    state_dir=sd2,
                    bootsel_mount_dir=p1d2,
                    reboot_fn=lambda _a: None,
                    apply=True,
                    hook=_kill_at(common, pt),
                )
            r_tb = step6.run_step6_test_boot(
                disk_path=d2,
                state_dir=sd2,
                bootsel_mount_dir=p1d2,
                reboot_fn=lambda _a: None,
                apply=True,
            )
            assert r_tb["status"] == "test_boot_armed"

        # 3. Step 8 arm kill sweep converges
        fx8_rec = _make_step7_proven_env(tmp_path / "l3_s8_rec")
        arm_pts: list[str] = []
        step8.run_step8_arm(
            trial="plain",
            root=fx8_rec["root"],
            disk_path=fx8_rec["disk_img"],
            boot_b_part_path=fx8_rec["boot_b_dev"],
            root_b_part_path=fx8_rec["root_b_dev"],
            state_dir=fx8_rec["state_dir"],
            bootsel_mount_dir=fx8_rec["bootsel_dir"],
            boot_b_mount_dir=fx8_rec["boot_b_dir"],
            slot_b_root_dir=fx8_rec["slot_b_root"],
            dt_root=fx8_rec["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            apply=True,
            hook=arm_pts.append,
        )
        assert len(arm_pts) >= 2
        for idx, pt in enumerate(arm_pts):
            fx8 = _make_step7_proven_env(tmp_path / f"l3_s8_arm_{idx}")
            with pytest.raises(common.SimulatedKillError):
                step8.run_step8_arm(
                    trial="plain",
                    root=fx8["root"],
                    disk_path=fx8["disk_img"],
                    boot_b_part_path=fx8["boot_b_dev"],
                    root_b_part_path=fx8["root_b_dev"],
                    state_dir=fx8["state_dir"],
                    bootsel_mount_dir=fx8["bootsel_dir"],
                    boot_b_mount_dir=fx8["boot_b_dir"],
                    slot_b_root_dir=fx8["slot_b_root"],
                    dt_root=fx8["dt_root"],
                    active_recorders_fn=lambda: ["mic1"],
                    reboot_fn=lambda _a: None,
                    apply=True,
                    hook=_kill_at(common, pt),
                )
            res8 = step8.run_step8_arm(
                trial="plain",
                root=fx8["root"],
                disk_path=fx8["disk_img"],
                boot_b_part_path=fx8["boot_b_dev"],
                root_b_part_path=fx8["root_b_dev"],
                state_dir=fx8["state_dir"],
                bootsel_mount_dir=fx8["bootsel_dir"],
                boot_b_mount_dir=fx8["boot_b_dir"],
                slot_b_root_dir=fx8["slot_b_root"],
                dt_root=fx8["dt_root"],
                active_recorders_fn=lambda: ["mic1"],
                reboot_fn=lambda _a: None,
                apply=True,
            )
            assert res8["status"] == "armed"

    def test_l8_step9_wipes_all_four_real_step8_faults(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        step9 = _import_convert("_convert.step9")

        fx = _make_step7_proven_env(tmp_path / "l8")
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st)

        # Seed ALL FOUR real Step 8 faults (plain, held, panic, no-root) into slot B
        for trial in ("plain", "held", "panic"):
            step8._inject_fault_into_slot_b(
                trial=trial,
                trial_id=f"l8-{trial}",
                slot_b_root=fx["slot_b_root"],
                boot_b_dir=fx["boot_b_dir"],
                hook=None,
            )
        # Keep ALL fault files present simultaneously (plain + held + panic + probe + no-root)
        (fx["slot_b_root"] / step8._RECORDER_FAULT_DROPIN_REL).parent.mkdir(
            parents=True, exist_ok=True
        )
        (fx["slot_b_root"] / step8._RECORDER_FAULT_DROPIN_REL).write_text(
            "[Unit]\nConditionPathExists=/nonexistent/step8-plain\n", encoding="utf-8"
        )
        (fx["slot_b_root"] / step8._HOLD_MARKER_REL).write_text("hold\n", encoding="utf-8")
        (fx["slot_b_root"] / step8._HOLD_DROPIN_REL).parent.mkdir(parents=True, exist_ok=True)
        (fx["slot_b_root"] / step8._HOLD_DROPIN_REL).write_text("hold\n", encoding="utf-8")
        step8._inject_fault_into_slot_b(
            trial="no-root",
            trial_id="l8-noroot",
            slot_b_root=fx["slot_b_root"],
            boot_b_dir=fx["boot_b_dir"],
            hook=None,
        )
        assert "panic=" not in (fx["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8")

        # Capture clean image bytes written by Step 7, then corrupt both raw images!
        orig_boot_bytes = fx["boot_b_dev"].read_bytes()
        orig_root_bytes = fx["root_b_dev"].read_bytes()
        fx["boot_b_dev"].write_bytes(b"\xfe" * len(orig_boot_bytes))
        fx["root_b_dev"].write_bytes(b"\xfd" * len(orig_root_bytes))

        res = step9.run_step9_activate(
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
        assert res["status"] == "activated"
        # Every Step 8 fault artifact MUST be gone from slot_b_root AND raw images match bundle!
        for rel in (
            step8._RECORDER_FAULT_DROPIN_REL,
            step8._HOLD_DROPIN_REL,
            step8._HOLD_MARKER_REL,
            step8._PANIC_UNIT_REL,
            step8._PANIC_WANTS_REL,
            step8._PROBE_UNIT_REL,
            step8._PROBE_WANTS_REL,
            step8._PROBE_SCRIPT_REL,
        ):
            assert not (fx["slot_b_root"] / rel).exists(), f"Step 8 fault remained: {rel}"
        boot_sz = int(st["step7"]["boot_size_bytes"])
        root_sz = int(st["step7"]["root_size_bytes"])
        assert fx["boot_b_dev"].read_bytes()[:boot_sz] == orig_boot_bytes[:boot_sz]
        assert fx["root_b_dev"].read_bytes()[:root_sz] == orig_root_bytes[:root_sz]
