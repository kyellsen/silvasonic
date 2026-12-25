"""Red-first unit tests for Review 2 findings (H1, M1, M2, L1, L2, L4, L5, L7)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from tests.unit.test_convert_repairs_and_runbook import _build_gpt_disk_with_fat_partitions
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


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = f"symlink:{os.readlink(p)}"
        elif p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class TestReview2HighAndMediumFindings:
    """H1 (stage2-migration errno 39), M1 (step6 confirm boot_id), M2 (step6-rb during step11)."""

    def test_h1_step11_succeeds_with_stage2_migration_list_from_step7_and_rolls_back(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        step11 = _import_convert("_convert.step11")

        fx = _make_step10_proven_layout(tmp_path / "h1_s2")
        s2_dir = fx["data_dir"] / "etc/silvasonic/stage2-migration"
        s2_dir.mkdir(parents=True)
        (s2_dir / "state.json").write_text('{"phase":"done"}\n', encoding="utf-8")
        (s2_dir / "legacy.env").write_text("OLD=1\n", encoding="utf-8")

        # Populate unreferenced_identity_files using Step 7's REAL scanner!
        unreferenced = step7._list_unreferenced_identity_files(fx["data_dir"], None)
        assert "stage2-migration/state.json" in unreferenced
        assert "stage2-migration/legacy.env" in unreferenced

        st = common.StateStore(fx["state_dir"]).load()
        st["step7"] = {"unreferenced_identity_files": unreferenced}
        common.StateStore(fx["state_dir"]).save(st)

        res = step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        assert res["status"] == "proven"
        assert not (fx["data_dir"] / "identity/stage2-migration").exists()
        excl = fx["data_dir"] / "legacy-root/etc-silvasonic-excluded"
        assert (excl / "stage2-migration/state.json").is_file()
        assert (excl / "stage2-migration/legacy.env").is_file()

        rb = step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        assert rb["status"] == "rolled_back"
        assert (fx["data_dir"] / "etc/silvasonic/stage2-migration/state.json").is_file()
        assert (fx["data_dir"] / "etc/silvasonic/stage2-migration/legacy.env").is_file()

    def test_m1_step6_confirm_refuses_same_boot_id_and_passes_after_reboot(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")

        disk_img, boot_p1, boot_a_img, p1_dir, sys_block, state_dir = _make_gpt_disk_and_state(
            tmp_path / "m1"
        )
        root = tmp_path / "m1_root"
        (root / "proc").mkdir(parents=True)
        (root / "proc/mounts").write_text("", encoding="utf-8")
        boot_a_dir = tmp_path / "m1_ba"
        boot_a_dir.mkdir()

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
        step6.run_step6_test_boot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=p1_dir,
            reboot_fn=lambda _a: None,
            apply=True,
        )
        dt_p3 = tmp_path / "dt_p3"
        _write_dt(dt_p3, partition=3, tryboot=0)
        step6.run_step6_autoboot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=p1_dir,
            dt_root=dt_p3,
            apply=True,
        )

        # Calling confirm immediately in the SAME boot (same kernel boot_id) MUST refuse!
        with pytest.raises(common.PreconditionError, match="reboot"):
            step6.run_step6_confirm(
                disk_path=disk_img,
                state_dir=state_dir,
                bootsel_mount_dir=p1_dir,
                dt_root=dt_p3,
                apply=True,
            )

        # Simulate a plain reboot (recorded autoboot_written_boot_id differs from live boot_id)
        st = common.StateStore(state_dir).load()
        assert st["step6"].get("autoboot_written_boot_id")
        st["step6"]["autoboot_written_boot_id"] = "00000000-0000-0000-0000-000000000000"
        common.StateStore(state_dir).save(st)

        res_cfm = step6.run_step6_confirm(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=p1_dir,
            dt_root=dt_p3,
            apply=True,
        )
        assert res_cfm["status"] == "proven"

    def test_m2_step6_rollback_refuses_while_step11_is_half_done(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        step11 = _import_convert("_convert.step11")

        fx = _make_step10_proven_layout(tmp_path / "m2")

        # Kill Step 11 right after its first rename_exchange (links exchanged, state half done)
        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                apply=True,
                hook=_kill_at(common, "step11.after_exchange_silvasonic"),
            )

        # Step 11 MUST have marked itself in_progress BEFORE its first rename
        st_mid = common.StateStore(fx["state_dir"]).load()
        assert st_mid["steps"].get("11", {}).get("status") == "in_progress"

        # step6-rollback MUST refuse and leave autoboot.txt intact!
        with pytest.raises(common.PreconditionError, match="step11-rollback"):
            step6.run_step6_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
        assert (fx["bootsel_dir"] / "autoboot.txt").is_file()


class TestReview2LowFindings:
    """L1 (no .tmp leftovers), L2 (per-file step7 hooks), L4 (step8 dead checks), L5, L7."""

    def test_l1_step7_kill_sweep_leaves_zero_tmp_files_and_identical_tree(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")

        # Reference uninterrupted Step 7 run
        fx_ref = _make_station_and_slot_b_fixture(tmp_path / "l1_ref")
        fx_ref["fs_ops"].chown(fx_ref["root"] / "var/lib/silvasonic", 450, 450)
        step7.run_step7(
            root=fx_ref["root"],
            disk_path=fx_ref["disk_img"],
            boot_b_part_path=fx_ref["boot_b_dev"],
            root_b_part_path=fx_ref["root_b_dev"],
            bundle_path=fx_ref["bundle_path"],
            keyring_path=fx_ref["cert_path"],
            state_dir=fx_ref["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx_ref["slot_b_root"],
            chown_fn=fx_ref["fs_ops"].chown,
            owner_fn=fx_ref["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        ref_host = _snapshot_tree(fx_ref["root"] / "host")
        ref_slot = _snapshot_tree(fx_ref["slot_b_root"])

        for kill_pt in (
            "step7.host_machine_id.before_replace",
            "step7.station_keys.before_replace",
            "step7.slot_machine_id.before_replace",
        ):
            fx_k = _make_station_and_slot_b_fixture(tmp_path / f"l1_{kill_pt}")
            fx_k["fs_ops"].chown(fx_k["root"] / "var/lib/silvasonic", 450, 450)
            with pytest.raises(common.SimulatedKillError):
                step7.run_step7(
                    root=fx_k["root"],
                    disk_path=fx_k["disk_img"],
                    boot_b_part_path=fx_k["boot_b_dev"],
                    root_b_part_path=fx_k["root_b_dev"],
                    bundle_path=fx_k["bundle_path"],
                    keyring_path=fx_k["cert_path"],
                    state_dir=fx_k["state_dir"],
                    persistence_path=PERSISTENCE_TSV,
                    slot_b_root_dir=fx_k["slot_b_root"],
                    chown_fn=fx_k["fs_ops"].chown,
                    owner_fn=fx_k["fs_ops"].get_owner,
                    allow_unweighted_io=True,
                    apply=True,
                    hook=_kill_at(common, kill_pt),
                )
            res = step7.run_step7(
                root=fx_k["root"],
                disk_path=fx_k["disk_img"],
                boot_b_part_path=fx_k["boot_b_dev"],
                root_b_part_path=fx_k["root_b_dev"],
                bundle_path=fx_k["bundle_path"],
                keyring_path=fx_k["cert_path"],
                state_dir=fx_k["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx_k["slot_b_root"],
                chown_fn=fx_k["fs_ops"].chown,
                owner_fn=fx_k["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )
            assert res["status"] == "proven"
            got_host = _snapshot_tree(fx_k["root"] / "host")
            got_slot = _snapshot_tree(fx_k["slot_b_root"])
            assert not any(".tmp." in k for k in got_host), f"leftover tmp in host: {got_host}"
            assert not any(".tmp." in k for k in got_slot), f"leftover tmp in slot: {got_slot}"
            assert got_host == ref_host, f"host tree differs after kill at {kill_pt}"
            assert got_slot == ref_slot, f"slot B tree differs after kill at {kill_pt}"

    def test_l2_step7_emits_per_file_kill_hooks_for_host_trees_and_ssh_keys(
        self, tmp_path: Path
    ) -> None:
        step7 = _import_convert("_convert.step7")
        fx = _make_station_and_slot_b_fixture(tmp_path / "l2")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
        pts: list[str] = []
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
            hook=pts.append,
        )
        # Must emit per-file kill hooks for each SSH host key (not one coarse group hook!)
        ssh_key_pts = [p for p in pts if p.startswith("step7.ssh:ssh_host_")]
        assert len(ssh_key_pts) >= 6, f"expected per-file SSH host key hooks, got {ssh_key_pts}"
        # Must emit per-file kill hooks inside _copy_dir_tree_with_owner (e.g. nm_conn file!)
        nm_file_pts = [p for p in pts if p.startswith("step7.nm_conn:") and "before_replace" in p]
        assert len(nm_file_pts) >= 1, f"expected per-file nm_conn hooks, got {pts}"

    def test_l4_step8_control_and_noroot_actually_fail_when_slot_b_booted(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path / "l4")

        # 1. Control: if slot B unexpectedly booted (new audit log entry to_slot='b'), MUST FAIL!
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
        state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp="2026-12-24T10:00:00Z",
            from_slot="a",
            to_slot="b",
            from_release="0.14.0",
            to_release="0.14.0",
            bundle_name="b",
            bundle_sha256="0" * 64,
            result="confirm_failed",
            reason="unexpectedly entered slot b on plain reboot",
        )
        with pytest.raises(common.PreconditionError, match="trial slot"):
            step8.run_step8_record(
                trial="control",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=1030.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

        # 2. no-root: if slot B unexpectedly reached user space (probe written), MUST FAIL!
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "trials": {
                t: {"status": "passed", "trial_id": f"ok-{t}"}
                for t in ("control", "plain", "held", "panic")
            }
        }
        common.StateStore(fx["state_dir"]).save(st)
        step8.run_step8_arm(
            trial="no-root",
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
            now_wall_s=4000.0,
            apply=True,
        )
        # Simulate slot B unexpectedly reaching user space and writing probe JSON
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps({"trial_id": "any-slot-b-boot", "partition": 4, "tryboot": True}),
            encoding="utf-8",
        )
        with pytest.raises(common.PreconditionError, match="user space"):
            step8.run_step8_record(
                trial="no-root",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=4130.0,
                check_recording_fn=lambda: (True, "ok"),
                apply=True,
            )

    def test_l5_step6_final_diff_rejects_modified_p1_file_and_inject_fault_not_silent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.test_utils.station_vm import (
            FirmwareVmHarness,
            RehearsalContext,
            convert_rehearsal,
        )
        from silvasonic.test_utils.station_vm.disk_io import DiskSectorDiff

        # 1. FirmwareVmHarness.inject_fault must NOT silently swallow unknown faults!
        ctx_dummy = RehearsalContext(
            vm=cast(Any, object()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        h = FirmwareVmHarness(ctx_dummy)
        with pytest.raises(NotImplementedError):
            h.inject_fault("nonexistent_silent_fault")

        # 2. rehearse_step6 final check MUST fail if a pre-existing p1 file changed after autoboot!
        before_dir = tmp_path / "before"
        before_dir.mkdir()
        after_dir = tmp_path / "after"
        after_dir.mkdir()
        disk_before, _ = _build_gpt_disk_with_fat_partitions(
            before_dir,
            p1_files={
                "config.txt": b"[all]\narm_64bit=1\n",
                "cmdline.txt": b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555\n",
            },
        )
        slot_bridge = _import_convert("_convert.slot_bridge")
        ab_mod = slot_bridge.load_slot_module("autoboot")
        disk_after, _ = _build_gpt_disk_with_fat_partitions(
            after_dir,
            p1_files={
                "autoboot.txt": ab_mod.autoboot_content_for_slot("a"),
                "config.txt": b"[all]\n# CORRUPTED DURING STEP 6!\n",
                "cmdline.txt": b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555\n",
            },
        )
        live_disk = tmp_path / "live.raw"
        live_disk.write_bytes(disk_before.read_bytes())

        class _CorruptP1OnAutobootVm:
            ssh_port = 22222

            def shutdown(self) -> None:
                pass

            def wait_for_exit(self, *, timeout: float = 120.0) -> None:
                _ = timeout

            def start(self, **kwargs: Any) -> Any:
                _ = kwargs
                return type("_P", (), {"partition_index": 3, "tryboot": False})()

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                if "autoboot" in joined:
                    live_disk.write_bytes(disk_after.read_bytes())
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 4096 2026-12-23T10-00-00Z_00000001.flac\n",
                            "stderr": "",
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

        empty_diff = DiskSectorDiff(sector_size=512, disk_size_bytes=4096, sectors=())
        monkeypatch.setattr(convert_rehearsal, "diff_disk_sectors", lambda _a, _b: empty_diff)

        ctx6 = RehearsalContext(
            vm=cast(Any, _CorruptP1OnAutobootVm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=live_disk,
        )
        res6 = convert_rehearsal.rehearse_step6(ctx6)
        assert res6.passed is False, "rehearse_step6 must fail when p1 config.txt was altered!"

    def test_l7_step7_rollback_refuses_when_slot_b_confirmed_or_step9_in_progress(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path / "l7")
        # Between slot B commit and step9 --phase confirm: steps["9"] is "in_progress"
        # and data/update/state.json already has confirmed_slot == "b"!
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        st["steps"]["9"] = {"status": "in_progress"}
        common.StateStore(fx["state_dir"]).save(st)

        slot_st = state_mod.read_state(fx["root"] / "update/state.json")
        slot_st.confirmed_slot = "b"
        slot_st.slots["b"].status = "confirmed"
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)

        with pytest.raises(common.PreconditionError, match=r"slot B|step 9"):
            step7.run_step7_rollback(
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                apply=True,
            )
        # Links, host/, and update/ MUST stay completely intact!
        assert (fx["root"] / "silvasonic").is_symlink()
        assert (fx["root"] / "identity").is_symlink()
        assert (fx["root"] / "host").is_dir()
        assert (fx["root"] / "update/state.json").is_file()
