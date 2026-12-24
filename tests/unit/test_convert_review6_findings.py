"""Red-first unit tests reproducing Review 2 (run 3) findings M1-M4, L1-L3, L5, L7, L12-L13."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_convert_step6_and_meta import _make_gpt_disk_and_state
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


def _load_vm_test_module() -> Any:
    vm_test_path = REPO_ROOT / "tests" / "vm" / "test_convert_steps_6_to_11.py"
    spec = importlib.util.spec_from_file_location("vm_convert_steps_6_to_11_r6", vm_test_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestReview6MediumFindings:
    """M1 (rollback dead-ends), M2 (fleet.env 0640), M3 (VM timeout + docs), M4 (step10/9)."""

    def test_m1_rollback_gate_has_no_dead_end_at_step8_in_progress_or_after_step10_rollback(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step5 = _import_convert("_convert.step5")
        step6 = _import_convert("_convert.step6")
        step7 = _import_convert("_convert.step7")
        step10 = _import_convert("_convert.step10")

        # (a) Step 8 in_progress (control & plain passed, none armed) -> step7-rollback works!
        fx_a = _make_step7_proven_env(tmp_path / "m1a")
        st_a = common.StateStore(fx_a["state_dir"]).load()
        st_a["steps"]["8"] = {"status": "in_progress", "last_trial": "plain"}
        st_a["step8"] = {
            "trials": {
                "control": {"status": "passed", "trial_id": "c1", "elapsed_s": 25.0},
                "plain": {"status": "passed", "trial_id": "p1", "elapsed_s": 40.0},
            }
        }
        common.StateStore(fx_a["state_dir"]).save(st_a)

        # Earlier rollbacks point to step7-rollback, and step7-rollback MUST succeed (not dead-end!)
        with pytest.raises(common.PreconditionError, match="step7-rollback"):
            step6.run_step6_rollback(
                disk_path=fx_a["disk_img"],
                state_dir=fx_a["state_dir"],
                bootsel_mount_dir=fx_a["bootsel_dir"],
                apply=True,
            )
        rb7_a = step7.run_step7_rollback(
            root=fx_a["root"],
            disk_path=fx_a["disk_img"],
            state_dir=fx_a["state_dir"],
            dt_root=fx_a["dt_root"],
            apply=True,
        )
        assert rb7_a["status"] == "rolled_back"
        assert common.StateStore(fx_a["state_dir"]).load()["steps"]["8"]["status"] == "invalidated"
        rb6_a = step6.run_step6_rollback(
            disk_path=fx_a["disk_img"],
            state_dir=fx_a["state_dir"],
            bootsel_mount_dir=fx_a["bootsel_dir"],
            apply=True,
        )
        assert rb6_a["status"] == "rolled_back"

        # (b) After step10-rollback deletes autoboot.txt (with slot A as image), unwinding back
        #     through step7-rollback -> step5-rollback MUST have NO dead-end!
        fx_b = _make_step10_proven_layout(tmp_path / "m1b")
        step10.run_step10_rollback(
            disk_path=fx_b["disk_img"],
            data_dir=fx_b["data_dir"],
            state_dir=fx_b["state_dir"],
            bootsel_mount_dir=fx_b["bootsel_dir"],
            apply=True,
        )
        # step5-rollback must point to step7-rollback (NOT step9-rollback which refuses!)
        with pytest.raises(common.PreconditionError, match="step7-rollback"):
            step5.run_step5_rollback(
                disk_path=fx_b["disk_img"],
                state_dir=fx_b["state_dir"],
                apply=True,
            )
        # Booted back on partition 1 -> step7-rollback MUST succeed cleanly!
        dt_p1 = tmp_path / "m1b_dt_p1"
        _write_dt(dt_p1, partition=1, tryboot=0)
        rb7_b = step7.run_step7_rollback(
            root=fx_b["data_dir"],
            disk_path=fx_b["disk_img"],
            state_dir=fx_b["state_dir"],
            dt_root=dt_p1,
            apply=True,
        )
        assert rb7_b["status"] == "rolled_back"
        assert not (fx_b["data_dir"] / "silvasonic").exists()
        assert not (fx_b["data_dir"] / "host").exists()
        assert not (fx_b["data_dir"] / "update").exists()

    def test_m2_r4_allows_fleet_env_0640_written_by_migrate_station_and_guards_secrets(
        self, tmp_path: Path
    ) -> None:
        step7 = _import_convert("_convert.step7")

        fx = _make_station_and_slot_b_fixture(tmp_path / "m2")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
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

        # Add silvasonic-fleet-agent.service + fleet.env at mode 0640 (exact migrate_station mode!)
        fleet_unit = fx["slot_b_root"] / "etc/systemd/system/silvasonic-fleet-agent.service"
        fleet_unit.write_text(
            "[Unit]\n"
            "ConditionPathExists=/etc/silvasonic/fleet.env\n"
            "[Service]\n"
            "EnvironmentFile=/etc/silvasonic/fleet.env\n"
            "LoadCredential=fleet-token:/etc/silvasonic/credentials/fleet-token\n",
            encoding="utf-8",
        )
        fleet_env = fx["root"] / "etc/silvasonic/fleet.env"
        fleet_env.write_text("SILVASONIC_FLEET_URL=https://fleet.example\n", encoding="utf-8")
        fleet_env.chmod(0o640)
        fleet_tok = fx["root"] / "etc/silvasonic/credentials/fleet-token"
        fleet_tok.write_text("sft_test_token_123456\n", encoding="utf-8")
        fleet_tok.chmod(0o600)

        common = _import_convert("_convert.common")
        models = common.StateStore(fx["state_dir"]).load()["step7"]["models"]
        findings = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=models,
            data_dir=fx["root"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert findings == [], f"fleet.env at 0640 must pass R4! got: {findings}"

        # World-readable fleet.env (0644) MUST still be flagged
        fleet_env.chmod(0o644)
        f_world = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=models,
            data_dir=fx["root"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "credential_mode" for f in f_world)
        fleet_env.chmod(0o640)

        # Secret file (fleet-token) at 0640 MUST STILL be flagged as credential_mode!
        fleet_tok.chmod(0o640)
        f_secret = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=models,
            data_dir=fx["root"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "credential_mode" for f in f_secret)

    def test_m3_vm_rehearsal_has_sufficient_timeout_marker_and_testing_doc_names_env_vars(
        self,
    ) -> None:
        vm_mod = _load_vm_test_module()
        raw_marks = getattr(vm_mod, "pytestmark", [])
        marks = raw_marks if isinstance(raw_marks, (list, tuple)) else [raw_marks]
        timeout_marks = [m for m in marks if getattr(m, "name", None) == "timeout"]
        assert timeout_marks, "tests/vm/test_convert_steps_6_to_11.py must declare a timeout mark!"
        timeout_val = int(timeout_marks[0].args[0])
        assert timeout_val >= 3600, (
            f"VM rehearsal timeout ({timeout_val}s) must exceed multi-step rehearsal duration"
        )

        testing_md = (REPO_ROOT / "docs/development/testing.md").read_text(encoding="utf-8")
        for env_var in (
            "SILVASONIC_VM_SLOT_BUNDLE",
            "SILVASONIC_VM_SLOT_KEYRING",
            "SILVASONIC_VM_POST_STEP5_DISK",
        ):
            assert env_var in testing_md, f"docs/development/testing.md must name {env_var}"

    def test_m4_step10_pre_post_rollback_and_step9_confirm_refuse_every_broken_check(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step9 = _import_convert("_convert.step9")
        step10 = _import_convert("_convert.step10")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")
        state_mod = slot_bridge.load_slot_module("state")

        # 1. step9 --phase confirm refusals (wrong partition, wrong autoboot, unconfirmed state)
        fx9 = _make_step7_proven_env(tmp_path / "m4_s9")
        st9 = common.StateStore(fx9["state_dir"]).load()
        st9["steps"]["8"] = {"status": "proven"}
        common.StateStore(fx9["state_dir"]).save(st9)
        dt_p3 = tmp_path / "m4_dt3"
        dt_p4 = tmp_path / "m4_dt4"
        _write_dt(dt_p3, partition=3, tryboot=0)
        _write_dt(dt_p4, partition=4, tryboot=0)

        with pytest.raises(common.PreconditionError, match="partition 4"):
            step9.run_step9_confirm(
                disk_path=fx9["disk_img"],
                data_dir=fx9["root"],
                state_dir=fx9["state_dir"],
                bootsel_mount_dir=fx9["bootsel_dir"],
                dt_root=dt_p3,
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="valid_b"):
            step9.run_step9_confirm(
                disk_path=fx9["disk_img"],
                data_dir=fx9["root"],
                state_dir=fx9["state_dir"],
                bootsel_mount_dir=fx9["bootsel_dir"],
                dt_root=dt_p4,
                apply=True,
            )
        autoboot_mod.write_autoboot_in_place(fx9["bootsel_dir"] / "autoboot.txt", "b")
        with pytest.raises(common.PreconditionError, match="slot B confirmed"):
            step9.run_step9_confirm(
                disk_path=fx9["disk_img"],
                data_dir=fx9["root"],
                state_dir=fx9["state_dir"],
                bootsel_mount_dir=fx9["bootsel_dir"],
                dt_root=dt_p4,
                apply=True,
            )

        # 2. step10 --phase pre: build valid slot B confirmed layout, then break each check!
        def _make_pre_ready(name: str) -> dict[str, Any]:
            fx = _make_step10_proven_layout(tmp_path / name)
            # Adjust to Step 9 proven (slot B confirmed, autoboot=valid_b, DT=p4)
            st = common.StateStore(fx["state_dir"]).load()
            st["steps"].pop("10", None)
            st["step6"] = {
                "boot_files": {
                    "config.txt": common.sha256_file(fx["bootsel_dir"] / "config.txt"),
                }
            }
            common.StateStore(fx["state_dir"]).save(st)
            autoboot_mod.repair_autoboot_file(fx["bootsel_dir"] / "autoboot.txt", "b")
            sst = state_mod.read_state(fx["data_dir"] / "update/state.json")
            sst.confirmed_slot = "b"
            sst.slots["b"].status = "confirmed"
            sst.slots["a"].kind = "legacy"
            sst.pending_trial = None
            state_mod.write_state_durable(fx["data_dir"] / "update/state.json", sst)
            _write_dt(fx["dt_root"], partition=4, tryboot=0)
            return fx

        # 2a. Mounted boot-a (via injected proc_mounts!) MUST be refused!
        fx_mnt = _make_pre_ready("m4_pre_mnt")
        fake_mounts = tmp_path / "m4_proc_mounts"
        boot_a_dev = tmp_path / "fake_boot_a"
        boot_a_dev.write_bytes(b"")
        fake_mounts.write_text(
            f"{boot_a_dev.resolve()} /mnt/boot-a vfat rw 0 0\n", encoding="utf-8"
        )
        with pytest.raises(common.PreconditionError, match="mounted"):
            step10.run_step10_pre(
                disk_path=fx_mnt["disk_img"],
                data_dir=fx_mnt["data_dir"],
                state_dir=fx_mnt["state_dir"],
                bootsel_mount_dir=fx_mnt["bootsel_dir"],
                boot_a_part_path=boot_a_dev,
                root_a_part_path=tmp_path / "fake_root_a",
                proc_mounts=fake_mounts,
                dt_root=fx_mnt["dt_root"],
                apply=True,
            )

        # 2b. Tampered p1 boot file (step6 hash mismatch), missing kernel, wrong root=UUID,
        #     missing fstab, missing links, wrong autoboot, wrong DT partition
        fx_p1 = _make_pre_ready("m4_pre_p1")
        (fx_p1["bootsel_dir"] / "config.txt").write_text("tampered=1\n", encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="changed since step 6"):
            step10.run_step10_pre(
                disk_path=fx_p1["disk_img"],
                data_dir=fx_p1["data_dir"],
                state_dir=fx_p1["state_dir"],
                bootsel_mount_dir=fx_p1["bootsel_dir"],
                dt_root=fx_p1["dt_root"],
                apply=True,
            )

        fx_kern = _make_pre_ready("m4_pre_kern")
        for k in ("kernel_2712.img", "kernel8.img", "vmlinuz", "Image", "bzImage"):
            (fx_kern["bootsel_dir"] / k).unlink(missing_ok=True)
        with pytest.raises(common.PreconditionError, match="kernel"):
            step10.run_step10_pre(
                disk_path=fx_kern["disk_img"],
                data_dir=fx_kern["data_dir"],
                state_dir=fx_kern["state_dir"],
                bootsel_mount_dir=fx_kern["bootsel_dir"],
                dt_root=fx_kern["dt_root"],
                apply=True,
            )

        fx_cmd = _make_pre_ready("m4_pre_cmd")
        (fx_cmd["bootsel_dir"] / "cmdline.txt").write_text(
            "root=PARTUUID=deadbeef-02 rootwait\n", encoding="utf-8"
        )
        with pytest.raises(common.PreconditionError, match="root=UUID"):
            step10.run_step10_pre(
                disk_path=fx_cmd["disk_img"],
                data_dir=fx_cmd["data_dir"],
                state_dir=fx_cmd["state_dir"],
                bootsel_mount_dir=fx_cmd["bootsel_dir"],
                dt_root=fx_cmd["dt_root"],
                apply=True,
            )

        fx_fs = _make_pre_ready("m4_pre_fs")
        (fx_fs["data_dir"] / "etc/fstab").unlink()
        with pytest.raises(common.PreconditionError, match="fstab"):
            step10.run_step10_pre(
                disk_path=fx_fs["disk_img"],
                data_dir=fx_fs["data_dir"],
                state_dir=fx_fs["state_dir"],
                bootsel_mount_dir=fx_fs["bootsel_dir"],
                dt_root=fx_fs["dt_root"],
                apply=True,
            )

        fx_lnk = _make_pre_ready("m4_pre_lnk")
        (fx_lnk["data_dir"] / "silvasonic").unlink()
        with pytest.raises(common.PreconditionError, match="symlinks"):
            step10.run_step10_pre(
                disk_path=fx_lnk["disk_img"],
                data_dir=fx_lnk["data_dir"],
                state_dir=fx_lnk["state_dir"],
                bootsel_mount_dir=fx_lnk["bootsel_dir"],
                dt_root=fx_lnk["dt_root"],
                apply=True,
            )

        # 3. step10 --phase post refusals (wrong partition, unconfirmed slot A, wrong autoboot, p1)
        fx_post = _make_step10_proven_layout(tmp_path / "m4_post")
        st_post = common.StateStore(fx_post["state_dir"]).load()
        st_post["step6"] = {
            "boot_files": {
                "config.txt": common.sha256_file(fx_post["bootsel_dir"] / "config.txt"),
            }
        }
        common.StateStore(fx_post["state_dir"]).save(st_post)
        _write_dt(fx_post["dt_root"], partition=4, tryboot=0)
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step10.run_step10_post(
                disk_path=fx_post["disk_img"],
                data_dir=fx_post["data_dir"],
                state_dir=fx_post["state_dir"],
                bootsel_mount_dir=fx_post["bootsel_dir"],
                dt_root=fx_post["dt_root"],
                apply=True,
            )
        _write_dt(fx_post["dt_root"], partition=3, tryboot=0)
        autoboot_mod.repair_autoboot_file(fx_post["bootsel_dir"] / "autoboot.txt", "b")
        with pytest.raises(common.PreconditionError, match="valid_a"):
            step10.run_step10_post(
                disk_path=fx_post["disk_img"],
                data_dir=fx_post["data_dir"],
                state_dir=fx_post["state_dir"],
                bootsel_mount_dir=fx_post["bootsel_dir"],
                dt_root=fx_post["dt_root"],
                apply=True,
            )
        autoboot_mod.repair_autoboot_file(fx_post["bootsel_dir"] / "autoboot.txt", "a")
        (fx_post["bootsel_dir"] / "config.txt").write_text("tampered\n", encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="changed since step 6"):
            step10.run_step10_post(
                disk_path=fx_post["disk_img"],
                data_dir=fx_post["data_dir"],
                state_dir=fx_post["state_dir"],
                bootsel_mount_dir=fx_post["bootsel_dir"],
                dt_root=fx_post["dt_root"],
                apply=True,
            )


class TestReview6LowFindings:
    """L1, L2, L3, L5, L7, L12, L13."""

    def test_l1_l2_l13_step11_restore_missing_and_ids_step12_pending_and_nested_state(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        # L1: Processor marks a moved kept file 'missing' while another id is in soft_deleted_ids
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

        # Kill after moving both files to kept/ BEFORE step11 updates DB; simulate Processor
        # booking seg2 as deletion_reason='missing' while state only recorded id-1.
        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[Path(seg1), Path(seg2)],
                apply=True,
                hook=_kill_at(common, "step11.before_db_soft_delete"),
            )
        live_db_path = fx["data_dir"] / "silvasonic/database/silvasonic.db"
        conn = sqlite3.connect(str(live_db_path))
        conn.execute(
            "UPDATE recordings SET deleted_at = 1000, deletion_reason = 'retention' WHERE id='id-1'"
        )
        conn.execute(
            "UPDATE recordings SET deleted_at = 2000, deletion_reason = 'missing' WHERE id='id-2'"
        )
        conn.commit()
        conn.close()
        st = common.StateStore(fx["state_dir"]).load()
        st.setdefault("step11", {})["soft_deleted_recording_ids"] = ["id-1"]
        common.StateStore(fx["state_dir"]).save(st)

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
        assert live == ["id-1", "id-2"], f"L1: seg2 stayed deleted after rollback! live={live}"

        # L2: step11 MUST refuse while step12_pending / step 12 in_progress exists!
        st2 = common.StateStore(fx["state_dir"]).load()
        st2["step12_pending"] = {"started_at": "2026-12-24T00:00:00Z"}
        st2["steps"]["12"] = {"status": "in_progress"}
        common.StateStore(fx["state_dir"]).save(st2)
        with pytest.raises(common.PreconditionError, match="step 12"):
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                apply=True,
            )

        # L13: state_dir inside /var/ (legacy Debian tree) MUST be refused, not exempt all of var!
        fx13 = _make_step10_proven_layout(tmp_path / "l13")
        nested_state = fx13["data_dir"] / "var/lib/silvasonic-convert"
        nested_state.mkdir(parents=True)
        (nested_state / "state.json").write_bytes((fx13["state_dir"] / "state.json").read_bytes())
        with pytest.raises(common.PreconditionError, match="state"):
            step11.run_step11(
                disk_path=fx13["disk_img"],
                state_dir=nested_state,
                data_dir=fx13["data_dir"],
                bootsel_mount_dir=fx13["bootsel_dir"],
                dt_root=fx13["dt_root"],
                apply=True,
            )

    def test_l3_step6_format_refuses_boot_a_part_matching_p1_or_wrong_sysfs_partition(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")

        disk, bp1, _ba, p1d, sb, sd = _make_gpt_disk_and_state(tmp_path / "l3")
        rt = tmp_path / "l3_root"
        (rt / "proc").mkdir(parents=True)
        (rt / "proc/mounts").write_text("", encoding="utf-8")
        p1_before = bp1.read_bytes()

        # Passing partition 1 as --boot-a-part MUST be refused BEFORE mkfs.vfat!
        with pytest.raises(common.PreconditionError, match=r"partition 3|boot-a"):
            step6.run_step6_format(
                disk_path=disk,
                boot_part_path=bp1,
                boot_a_part_path=bp1,
                state_dir=sd,
                root=rt,
                boot_source_dir=p1d,
                sys_block_dir=sb,
                apply=True,
            )
        assert bp1.read_bytes() == p1_before

        # Passing a partition device whose sysfs entry is partition 1 (not 3) MUST be refused!
        fake_p1_dev = tmp_path / f"{disk.name}p1"
        fake_p1_dev.write_bytes(b"\x00" * 4096)
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step6.run_step6_format(
                disk_path=disk,
                boot_part_path=bp1,
                boot_a_part_path=fake_p1_dev,
                state_dir=sd,
                root=rt,
                boot_source_dir=p1d,
                sys_block_dir=sb,
                apply=True,
            )

    def test_l5_l7_step8_persists_created_dirs_before_inject_and_converts_slot_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        common = _import_convert("_convert.common")
        convert = _import_convert("convert")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        switcher_mod = slot_bridge.load_slot_module("switcher")

        # L5: Kill mid-inject (held) -> created_dirs MUST already be persisted in state.json!
        fx5 = _make_step7_proven_env(tmp_path / "l5")
        st5 = common.StateStore(fx5["state_dir"]).load()
        st5["step8"] = {
            "trials": {
                "control": {"status": "passed", "trial_id": "c", "elapsed_s": 20.0},
                "plain": {"status": "passed", "trial_id": "p", "elapsed_s": 30.0},
            }
        }
        common.StateStore(fx5["state_dir"]).save(st5)

        with pytest.raises(common.SimulatedKillError):
            step8.run_step8_arm(
                trial="held",
                root=fx5["root"],
                disk_path=fx5["disk_img"],
                boot_b_part_path=fx5["boot_b_dev"],
                root_b_part_path=fx5["root_b_dev"],
                state_dir=fx5["state_dir"],
                bootsel_mount_dir=fx5["bootsel_dir"],
                boot_b_mount_dir=fx5["boot_b_dir"],
                slot_b_root_dir=fx5["slot_b_root"],
                dt_root=fx5["dt_root"],
                reboot_fn=lambda _a: None,
                apply=True,
                hook=_kill_at(common, "step8.held.after_hold_marker"),
            )
        st5_after = common.StateStore(fx5["state_dir"]).load()
        assert st5_after["step8"].get("created_dirs"), (
            "L5: created_dirs must be persisted before/during trial fault injection!"
        )

        # L7: SlotRefusalError during activate() must NOT leave trial 'armed' and must raise
        #     PreconditionError (so convert.main exits EXIT_PRECONDITION without traceback)!
        fx7 = _make_step7_proven_env(tmp_path / "l7")

        class _RefusingSwitcher:
            def activate(self) -> dict[str, Any]:
                raise switcher_mod.SlotRefusalError("simulated_refusal", "slot B digest mismatch")

        monkeypatch.setattr(step8, "_build_conversion_switcher", lambda **_kw: _RefusingSwitcher())
        with pytest.raises(common.PreconditionError, match="slot B digest mismatch"):
            step8.run_step8_arm(
                trial="plain",
                root=fx7["root"],
                disk_path=fx7["disk_img"],
                boot_b_part_path=fx7["boot_b_dev"],
                root_b_part_path=fx7["root_b_dev"],
                state_dir=fx7["state_dir"],
                bootsel_mount_dir=fx7["bootsel_dir"],
                boot_b_mount_dir=fx7["boot_b_dir"],
                slot_b_root_dir=fx7["slot_b_root"],
                dt_root=fx7["dt_root"],
                active_recorders_fn=lambda: ["mic1"],
                reboot_fn=lambda _a: None,
                apply=True,
            )
        st7_after = common.StateStore(fx7["state_dir"]).load()
        assert (st7_after.get("step8") or {}).get("trials", {}).get("plain") is None

        # And convert.main() catches SlotRefusalError cleanly (exit 3, not uncaught traceback!)
        def _raise_slot_refusal(*_a: Any, **_kw: Any) -> int:
            raise switcher_mod.SlotRefusalError("bad_slot", "refused by switcher")

        monkeypatch.setattr(convert, "_cmd_status", _raise_slot_refusal)
        rc = convert.main(["--allow-non-root", "status"])
        assert rc == common.EXIT_PRECONDITION

    def test_l12_step7_refuses_when_slot_state_shows_slot_b_confirmed_without_dt(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_station_and_slot_b_fixture(tmp_path / "l12")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
        # Seed data/update/state.json with slot B confirmed (as if running inside slot B
        # with no DT readable on host) -> step 7 MUST refuse BEFORE streaming images!
        (fx["root"] / "update").mkdir(parents=True, exist_ok=True)
        sst = state_mod.SlotState(
            confirmed_slot="b",
            slots={
                "a": state_mod.SlotRecord(slot="a", status="confirmed", kind="legacy"),
                "b": state_mod.SlotRecord(slot="b", status="confirmed", kind="image"),
            },
            pending_trial=None,
            last_updated_at="2026-12-24T00:00:00Z",
        )
        state_mod.write_state_durable(fx["root"] / "update/state.json", sst)
        boot_before = fx["boot_b_dev"].read_bytes()

        with pytest.raises(common.PreconditionError, match=r"slot B|confirmed_slot"):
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
        assert fx["boot_b_dev"].read_bytes() == boot_before

    def test_l9_additional_r4_finding_codes_are_detected(self, tmp_path: Path) -> None:
        """L9: Seed previously untested R4 finding codes and verify each reports missing+action."""
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")

        def _ready_fx(tag: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            fx = _make_station_and_slot_b_fixture(tmp_path / tag)
            fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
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
            models = common.StateStore(fx["state_dir"]).load()["step7"]["models"]
            return fx, models

        # 1. station_uid_mismatch
        fx_uid, m_uid = _ready_fx("r4_uid")
        (fx_uid["root"] / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "silvasonic:x:999:999:Silvasonic:/home/silvasonic:/bin/bash\n",
            encoding="utf-8",
        )
        codes_uid = {
            f.code
            for f in step7.verify_slot_b_ready(
                root=fx_uid["root"],
                slot_b_root=fx_uid["slot_b_root"],
                models=m_uid,
                data_dir=fx_uid["root"],
                owner_fn=fx_uid["fs_ops"].get_owner,
            )
        }
        assert "station_uid_mismatch" in codes_uid

        # 2. ssh_host_key_missing + ssh_login_key_missing
        fx_ssh, m_ssh = _ready_fx("r4_ssh")
        for keyf in (fx_ssh["root"] / "host/ssh").glob("ssh_host_*"):
            keyf.unlink()
        (fx_ssh["root"] / "host/ssh/authorized_keys/station").unlink()
        codes_ssh = {
            f.code
            for f in step7.verify_slot_b_ready(
                root=fx_ssh["root"],
                slot_b_root=fx_ssh["slot_b_root"],
                models=m_ssh,
                data_dir=fx_ssh["root"],
                owner_fn=fx_ssh["fs_ops"].get_owner,
            )
        }
        assert "ssh_host_key_missing" in codes_ssh
        assert "ssh_login_key_missing" in codes_ssh

        # 3. machine_id_mismatch + station_home_owner
        fx_mid, m_mid = _ready_fx("r4_mid")
        mid_file = fx_mid["slot_b_root"] / "etc/machine-id"
        mid_file.chmod(0o644)
        mid_file.write_text("0" * 32 + "\n", encoding="utf-8")
        fx_mid["fs_ops"].chown(fx_mid["root"] / "host/home/station", 0, 0)
        codes_mid = {
            f.code
            for f in step7.verify_slot_b_ready(
                root=fx_mid["root"],
                slot_b_root=fx_mid["slot_b_root"],
                models=m_mid,
                data_dir=fx_mid["root"],
                owner_fn=fx_mid["fs_ops"].get_owner,
            )
        }
        assert "machine_id_mismatch" in codes_mid
        assert "station_home_owner" in codes_mid
