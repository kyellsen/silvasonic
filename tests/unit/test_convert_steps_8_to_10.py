"""Unit tests for Steps 8, 9, and 10 (R5, R6, R7, R13, R17)."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm.firmware import resolve_boot_plan

from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    _make_station_and_slot_b_fixture,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _write_dt(dt_root: Path, *, partition: int, tryboot: int = 0) -> None:
    base = dt_root / "chosen" / "bootloader"
    base.mkdir(parents=True, exist_ok=True)
    (base / "partition").write_bytes(struct.pack(">I", partition))
    (base / "tryboot").write_bytes(struct.pack(">I", tryboot))


def _make_step7_proven_env(
    tmp_path: Path, *, shared_readonly: tuple[Path, Path, Path, Path] | None = None
) -> dict[str, Any]:
    """Build a complete Step-7-proven environment with bootsel dir, boot-b dir, and DT."""
    step7 = _import_convert("_convert.step7")
    slot_bridge = _import_convert("_convert.slot_bridge")
    autoboot_mod = slot_bridge.load_slot_module("autoboot")

    fx = _make_station_and_slot_b_fixture(tmp_path, shared_readonly=shared_readonly)
    fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)

    # Seed bootsel dir (partition 1) with today's boot files + autoboot.txt (slot A)
    bootsel_dir = tmp_path / "bootsel"
    bootsel_dir.mkdir(parents=True)
    p1_files = {
        "config.txt": (
            b"[all]\narm_64bit=1\nkernel=vmlinuz\n"
            b"initramfs initrd.img followkernel\ncmdline=cmdline.txt\n"
        ),
        "cmdline.txt": b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555 rootwait\n",
        "vmlinuz": b"LEGACY-KERNEL" * 64,
        "initrd.img": b"LEGACY-INITRD" * 64,
    }
    p1_hashes: dict[str, str] = {}
    for name, body in p1_files.items():
        (bootsel_dir / name).write_bytes(body)
        p1_hashes[name] = hashlib.sha256(body).hexdigest()
    autoboot_mod.repair_autoboot_file(bootsel_dir / "autoboot.txt", "a")

    # Seed boot-b dir (mounted partition 4) with slot B's config.txt and cmdline-b.txt
    boot_b_dir = tmp_path / "boot_b_mnt"
    boot_b_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "deploy/image/boot/config.txt", boot_b_dir / "config.txt")
    (boot_b_dir / "cmdline-b.txt").write_text(
        "console=serial0,115200 console=tty1 root=PARTLABEL=root-b rootfstype=ext4 "
        "ro rootwait fsck.repair=yes panic=10 watchdog.open_timeout=120 "
        "cgroup_enable=memory silvasonic.slot=b\n",
        encoding="utf-8",
    )

    # Record step 6 boot_files manifest in conversion state (for step 10 checks)
    common = _import_convert("_convert.common")
    st = common.StateStore(fx["state_dir"]).load()
    st["step6"] = {"phase": "proven", "boot_files": p1_hashes}
    common.StateStore(fx["state_dir"]).save(st)

    # Run Step 7 so state.json, host/, links, machine-id are all in place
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

    dt_root = tmp_path / "dt"
    _write_dt(dt_root, partition=3, tryboot=0)

    fx["bootsel_dir"] = bootsel_dir
    fx["boot_b_dir"] = boot_b_dir
    fx["dt_root"] = dt_root
    fx["p1_hashes"] = p1_hashes
    return fx


class TestStep8FirmwareTrialsR5:
    """R5: Ordered trials (plain, held, panic, no-root) + control, fault injection, failure stop."""

    def test_r5_strict_order_fault_injection_held_accept_and_failure_stops_order(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        slot_state_mod = slot_bridge.load_slot_module("state")
        fx = _make_step7_proven_env(tmp_path)

        # Out-of-order trial (held before plain) MUST be refused!
        with pytest.raises(common.PreconditionError, match="plain"):
            step8.run_step8_arm(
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
                trigger_reboot=False,
                apply=True,
            )

        # Control: plain reboot does not enter trial
        ctrl_reboots: list[str] = []
        r_ca = step8.run_step8_arm(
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
            reboot_fn=ctrl_reboots.append,
            now_wall_s=1000.0,
            apply=True,
        )
        assert r_ca["status"] == "armed"
        assert ctrl_reboots == [""]
        r_cr = step8.run_step8_record(
            trial="control",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=1020.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert r_cr["trial_status"] == "passed"
        assert r_cr["booted_partition"] == 3
        assert r_cr["recording_back"] is True

        # 1. plain: masks Recorder unit in root-b, installs probe, arms tryboot
        arm_reboots: list[str] = []
        r_pa = step8.run_step8_arm(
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
            reboot_fn=arm_reboots.append,
            now_wall_s=2000.0,
            apply=True,
        )
        assert r_pa["status"] == "armed"
        assert arm_reboots == ["0 tryboot"]
        rec_mask = (
            fx["slot_b_root"]
            / "etc/systemd/system/silvasonic-recorder@.service.d/99-step8-fault.conf"
        )
        assert rec_mask.is_file() and "ConditionPathExists=" in rec_mask.read_text(encoding="utf-8")

        # Simulate slot B booting, writing probe + confirm_failed log, returning to p3
        trial_id_plain = r_pa["trial_id"]
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": trial_id_plain,
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": (
                        "root=PARTLABEL=root-b ro panic=10 "
                        "watchdog.open_timeout=120 silvasonic.slot=b"
                    ),
                }
            ),
            encoding="utf-8",
        )
        slot_state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp="2026-12-23T12:00:00Z",
            from_slot="a",
            to_slot="b",
            from_release="0.14.0+11111111",
            to_release="0.14.0+11111111",
            bundle_name="slot-b.bundle.tar",
            bundle_sha256="a" * 64,
            result="confirm_failed",
            reason="recorder mic1 check 1 failed: unit inactive",
            trial_id=trial_id_plain,
        )
        r_pr = step8.run_step8_record(
            trial="plain",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=2140.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert r_pr["trial_status"] == "passed"
        assert r_pr["elapsed_s"] == pytest.approx(140.0)

        # 2. held: removes plain mask, adds hold drop-in + marker, prints checklist
        capsys.readouterr()
        r_ha = step8.run_step8_arm(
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
        held_out = capsys.readouterr().out
        assert "accept_station.py" in held_out
        assert "station" in held_out
        assert not rec_mask.exists()
        assert (fx["slot_b_root"] / "etc/silvasonic-convert-hold-confirm").is_file()
        assert (
            fx["slot_b_root"]
            / "etc/systemd/system/silvasonic-slot-confirm.service.d/99-convert-hold.conf"
        ).is_file()

        # Inside held trial (DT partition 4, tryboot=1): held --phase check calls accept_station.py
        dt_b = tmp_path / "dt_b"
        _write_dt(dt_b, partition=4, tryboot=1)
        fake_accept = tmp_path / "fake_accept.py"
        fake_accept.write_text(
            "#!/usr/bin/env python3\n"
            'import json\nprint(json.dumps({"ok": True, "checks": ["resources"]}))\n',
            encoding="utf-8",
        )
        fake_accept.chmod(0o755)
        r_hc = step8.run_step8_held_check(
            data_dir=fx["root"],
            dt_root=dt_b,
            accept_script=fake_accept,
            apply=True,
        )
        assert r_hc["ok"] is True
        assert (fx["root"] / "update/held-trial-acceptance.json").is_file()

        # Simulate deadline timer rebooting back to p3
        trial_id_held = r_ha["trial_id"]
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": trial_id_held,
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": (
                        "root=PARTLABEL=root-b ro panic=10 "
                        "watchdog.open_timeout=120 silvasonic.slot=b"
                    ),
                }
            ),
            encoding="utf-8",
        )
        slot_state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp="2026-12-23T12:10:00Z",
            from_slot="a",
            to_slot="b",
            from_release="0.14.0+11111111",
            to_release="0.14.0+11111111",
            bundle_name=None,
            bundle_sha256=None,
            result="deadline_timeout",
            reason="trial slot b did not confirm before normal deadline",
        )
        r_hr = step8.run_step8_record(
            trial="held",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=3610.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert r_hr["trial_status"] == "passed"

        # 3. panic: keeps hold drop-in/marker (Review 3 M2) and installs panic unit on tryboot
        r_pna = step8.run_step8_arm(
            trial="panic",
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
        assert (fx["slot_b_root"] / "etc/silvasonic-convert-hold-confirm").is_file()
        assert (
            fx["slot_b_root"] / "etc/systemd/system/silvasonic-convert-trial-panic.service"
        ).is_file()
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": r_pna["trial_id"],
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": (
                        "root=PARTLABEL=root-b ro panic=10 "
                        "watchdog.open_timeout=120 silvasonic.slot=b"
                    ),
                }
            ),
            encoding="utf-8",
        )
        r_pnr = step8.run_step8_record(
            trial="panic",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=4030.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert r_pnr["trial_status"] == "passed"

        # 4. no-root: rewrites cmdline-b.txt to nonexistent root WITHOUT panic=
        r_nra = step8.run_step8_arm(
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
            now_wall_s=5000.0,
            apply=True,
        )
        cmdline_b = (fx["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8")
        assert "PARTLABEL=silvasonic-nonexistent-root" in cmdline_b
        assert "panic=" not in cmdline_b
        assert "watchdog.open_timeout=120" in cmdline_b
        assert r_nra["open_timeout_s"] == 120

        # If no-root returned too fast (e.g. 15s << 120s), record MUST FAIL and stop!
        with pytest.raises(common.PreconditionError, match="watchdog"):
            step8.run_step8_record(
                trial="no-root",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=5015.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )
        st_failed = common.StateStore(fx["state_dir"]).load()
        assert st_failed["step8"]["trials"]["no-root"]["status"] == "failed"
        assert st_failed["steps"].get("8", {}).get("status") != "proven"

        # Re-record with realistic watchdog timeout (135s >= 120*0.75) -> Step 8 proven!
        r_nrr = step8.run_step8_record(
            trial="no-root",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=5135.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert r_nrr["trial_status"] == "passed"
        st_done = common.StateStore(fx["state_dir"]).load()
        assert st_done["steps"]["8"]["status"] == "proven"


class TestStep9CleanRewriteActivateAndRollbackR6:
    """R6, R13, R17: Step 9 wipes Step 8 faults, activates via switcher, confirms, rolls back."""

    def test_r6_step9_wipes_seeded_step8_faults_activates_confirms_and_rolls_back(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step9 = _import_convert("_convert.step9")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")
        state_mod = slot_bridge.load_slot_module("state")
        fx = _make_step7_proven_env(tmp_path)

        # Mark step 8 proven, AND seed ALL Step 8 faults on boot-b / root-b!
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st)

        # Corrupt boot-b and root-b partition images with Step 8 fault markers
        fx["boot_b_dev"].write_bytes(b"NO-ROOT-FAULT" * 2048 + b"\x00" * (256 * 1024 - 26624))
        fx["root_b_dev"].write_bytes(
            b"PANIC-HOLD-MASK-FAULT" * 2048 + b"\x00" * (512 * 1024 - 43008)
        )
        (fx["root"] / "update/last-trial-probe.json").write_text("{}\n", encoding="utf-8")
        (fx["root"] / "update/held-trial-acceptance.json").write_text("{}\n", encoding="utf-8")

        reboots: list[str] = []
        r_act = step9.run_step9_activate(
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
            reboot_fn=reboots.append,
            allow_unweighted_io=True,
            apply=True,
        )
        assert r_act["status"] == "activated"
        assert reboots == ["0 tryboot"]
        # Every seeded fault on boot-b and root-b is GONE (exact bundle bytes restored)!
        assert fx["boot_b_dev"].read_bytes()[: len(b"BOOTIMG" * 2048)] == b"BOOTIMG" * 2048
        assert fx["root_b_dev"].read_bytes()[: len(b"ROOTIMG" * 4096)] == b"ROOTIMG" * 4096
        assert not (fx["root"] / "update/last-trial-probe.json").exists()
        assert not (fx["root"] / "update/held-trial-acceptance.json").exists()

        # Simulate slot B acceptance + commit in slot B
        autoboot_mod.write_autoboot_in_place(fx["bootsel_dir"] / "autoboot.txt", "b")
        slot_st = state_mod.read_state(fx["root"] / "update/state.json")
        assert slot_st is not None
        slot_st.confirmed_slot = "b"
        slot_st.slots["b"].status = "confirmed"
        slot_st.slots["b"].confirmed_once = True
        slot_st.pending_trial = None
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)

        dt_b = tmp_path / "dt_b"
        _write_dt(dt_b, partition=4, tryboot=0)
        r_cfm = step9.run_step9_confirm(
            disk_path=fx["disk_img"],
            data_dir=fx["root"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=dt_b,
            apply=True,
        )
        assert r_cfm["status"] == "proven"

        # One-command way back: autoboot.txt back to slot A, with kill sweep (R17)!
        rb_pts: list[str] = []
        r_rb = step9.run_step9_rollback(
            disk_path=fx["disk_img"],
            data_dir=fx["root"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            trigger_reboot=False,
            apply=True,
            hook=rb_pts.append,
        )
        assert r_rb["status"] == "rolled_back"
        assert autoboot_mod.inspect_autoboot_file(fx["bootsel_dir"] / "autoboot.txt") == "valid_a"
        assert len(rb_pts) >= 4
        # Re-run after already rolled back (simulating kill before final state write, R17)
        st_before = common.StateStore(fx["state_dir"]).load()
        st_before["steps"]["9"]["status"] = "proven"
        common.StateStore(fx["state_dir"]).save(st_before)
        r_rb2 = step9.run_step9_rollback(
            disk_path=fx["disk_img"],
            data_dir=fx["root"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            trigger_reboot=False,
            apply=True,
        )
        assert r_rb2["status"] == "rolled_back"
        assert autoboot_mod.inspect_autoboot_file(fx["bootsel_dir"] / "autoboot.txt") == "valid_a"


class TestStep10PrePostAndLegacyFallbackR7:
    """R7, R17: Step 10 pre/post checks + proving deleting autoboot.txt still boots p1 in rig."""

    def test_r7_step10_pre_post_and_deleting_autoboot_boots_p1_through_firmware_standin(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        gpt = _import_convert("_convert.gpt")
        step10 = _import_convert("_convert.step10")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path)
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["8"] = {"status": "proven"}
        st["steps"]["9"] = {"status": "proven"}
        common.StateStore(fx["state_dir"]).save(st)

        # Ensure /data/etc/fstab has UUID= (today's system intact on data)
        (fx["root"] / "etc/fstab").write_text(
            "UUID=11111111-2222-3333-4444-555555555555 / ext4 defaults,noatime 0 1\n",
            encoding="utf-8",
        )
        (fx["root"] / "sbin").mkdir(parents=True, exist_ok=True)
        (fx["root"] / "sbin/init").write_text("#!/bin/sh\n", encoding="utf-8")

        # Confirmed on slot B
        autoboot_mod.write_autoboot_in_place(fx["bootsel_dir"] / "autoboot.txt", "b")
        slot_st = state_mod.read_state(fx["root"] / "update/state.json")
        assert slot_st is not None
        slot_st.confirmed_slot = "b"
        slot_st.slots["b"].status = "confirmed"
        slot_st.slots["b"].confirmed_once = True
        slot_st.pending_trial = None
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)
        dt_b = tmp_path / "dt_b"
        _write_dt(dt_b, partition=4, tryboot=0)

        # Pre-check passes when p1 intact & slot B confirmed
        pre = step10.run_step10_pre(
            disk_path=fx["disk_img"],
            data_dir=fx["root"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_a_part_path=tmp_path / "boot-a.img",
            root_a_part_path=tmp_path / "root-a.img",
            dt_root=dt_b,
            apply=True,
        )
        assert pre["status"] == "pre_checked"
        assert pre["p1_legacy_bootable"] is True

        # Simulate switcher updating slot A and confirming slot A (overwriting boot-a!)
        autoboot_mod.write_autoboot_in_place(fx["bootsel_dir"] / "autoboot.txt", "a")
        slot_st.confirmed_slot = "a"
        slot_st.slots["a"].kind = "image"
        slot_st.slots["a"].status = "confirmed"
        slot_st.slots["a"].confirmed_once = True
        slot_st.slots["a"].release = "0.14.1+22222222"
        state_mod.write_state_durable(fx["root"] / "update/state.json", slot_st)
        dt_a = tmp_path / "dt_a"
        _write_dt(dt_a, partition=3, tryboot=0)

        post = step10.run_step10_post(
            disk_path=fx["disk_img"],
            data_dir=fx["root"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=dt_a,
            apply=True,
        )
        assert post["status"] == "proven"
        assert post["p1_legacy_bootable"] is True

        # Build a REAL 6-partition GPT disk image with FAT32 p1 (legacy + autoboot.txt -> p3)
        # and FAT32 p3 (slot A image), then delete autoboot.txt via step10-rollback and prove
        # with the stand-in firmware (`resolve_boot_plan`) that p1 boots today's system!
        rig_disk = tmp_path / "rig_step10.raw"
        total_sectors = 300_000
        with rig_disk.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        rig_layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * 512,
            sector_size=512,
            p1_start=2048,
            p1_size=70_000,
            p2_start=72_048,
            fs_block_size=4096,
            boot_slot_bytes=35 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        gpt.write_gpt_in_order(rig_disk, rig_layout, gpt.generate_gpt_identifiers(6))

        # Populate p1 (legacy boot files + autoboot.txt pointing at p3) and p3 (slot A image)
        p1_fat = tmp_path / "rig_p1.vfat"
        p3_fat = tmp_path / "rig_p3.vfat"
        p1_fat.write_bytes(b"\x00" * (rig_layout.partitions[0].size_sectors * 512))
        p3_fat.write_bytes(b"\x00" * (rig_layout.partitions[2].size_sectors * 512))
        subprocess.run(["mkfs.vfat", "-F", "32", str(p1_fat)], check=True, capture_output=True)
        subprocess.run(["mkfs.vfat", "-F", "32", str(p3_fat)], check=True, capture_output=True)
        for fname in ("config.txt", "cmdline.txt", "vmlinuz", "initrd.img", "autoboot.txt"):
            subprocess.run(
                ["mcopy", "-i", str(p1_fat), str(fx["bootsel_dir"] / fname), f"::{fname}"],
                check=True,
                capture_output=True,
            )
        slot_a_dir = tmp_path / "slot_a_boot"
        slot_a_dir.mkdir()
        (slot_a_dir / "config.txt").write_text(
            "[all]\nkernel=vmlinuz\ninitramfs initrd.img followkernel\n"
            "[boot_partition=3]\ncmdline=cmdline-a.txt\n",
            encoding="utf-8",
        )
        (slot_a_dir / "cmdline-a.txt").write_text(
            "root=PARTLABEL=root-a ro panic=10 silvasonic.slot=a\n", encoding="utf-8"
        )
        (slot_a_dir / "vmlinuz").write_bytes(b"SLOTA-KERNEL" * 64)
        (slot_a_dir / "initrd.img").write_bytes(b"SLOTA-INITRD" * 64)
        for fname in ("config.txt", "cmdline-a.txt", "vmlinuz", "initrd.img"):
            subprocess.run(
                ["mcopy", "-i", str(p3_fat), str(slot_a_dir / fname), f"::{fname}"],
                check=True,
                capture_output=True,
            )
        with rig_disk.open("r+b") as fh:
            fh.seek(rig_layout.partitions[0].start_lba * 512)
            fh.write(p1_fat.read_bytes())
            fh.seek(rig_layout.partitions[2].start_lba * 512)
            fh.write(p3_fat.read_bytes())

        # Before rollback: stand-in firmware follows autoboot.txt to partition 3 (slot A image)
        plan_before = resolve_boot_plan(rig_disk)
        assert plan_before.outcome == "boot"
        assert plan_before.partition_index == 3
        assert "root=PARTLABEL=root-a" in plan_before.cmdline

        # Run step10-rollback (removes autoboot.txt from bootsel_dir) and mirror on rig_disk p1
        rb10 = step10.run_step10_rollback(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        assert rb10["status"] == "rolled_back"
        assert not (fx["bootsel_dir"] / "autoboot.txt").exists()

        # Remove autoboot.txt from rig_p1.vfat and write back into rig_disk
        subprocess.run(
            ["mdel", "-i", str(p1_fat), "::autoboot.txt"], check=True, capture_output=True
        )
        with rig_disk.open("r+b") as fh:
            fh.seek(rig_layout.partitions[0].start_lba * 512)
            fh.write(p1_fat.read_bytes())

        # After deleting autoboot.txt: firmware walks to partition 1 (today's system)!
        plan_after = resolve_boot_plan(rig_disk)
        assert plan_after.outcome == "boot"
        assert plan_after.partition_index == 1
        assert plan_after.selection_source == "partition_walk"
        assert "root=UUID=11111111-2222-3333-4444-555555555555" in plan_after.cmdline
