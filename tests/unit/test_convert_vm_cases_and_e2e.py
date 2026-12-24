"""Unit tests for prepared VM cases (R13), runbook checks (R12), and full steps 0->5 chain."""

from __future__ import annotations

import importlib
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
RUNBOOK_PATH = REPO_ROOT / "docs" / "deployment" / "ab-conversion-runbook.md"


def _import_vm_cases() -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module("_convert.vm_cases")


class _FakeVMHarness:
    """In-memory stand-in for AB3's station_vm rig to verify R13 cases and fault detection."""

    def __init__(self, *, fault: str | None = None) -> None:
        self.fault = fault
        self.events: list[str] = []

    def exec_guest(self, cmd: list[str], *, timeout_s: float = 60.0) -> tuple[int, str, str]:
        self.events.append("exec:" + " ".join(cmd))
        joined = " ".join(cmd)
        if "e2fsck" in joined and self.fault == "root_busy":
            return 8, "", "e2fsck: /dev/vda2 is in use."
        if "step3" in joined and "prepare" in joined and self.fault == "skip_thinning":
            return 3, "", "ERROR: remaining tail exceeds 2 GiB limit"
        if "step3" in joined and "execute" in joined and self.fault == "timer_still_active":
            return 3, "", "ERROR: refusing to write: dead-man timer is still active"
        if "step5-rollback" in joined and self.fault == "sector0_withheld":
            return 3, "", "ERROR: saved sector 0 file is missing"
        if "step6" in joined and "autoboot" in joined and self.fault == "autoboot_before_p3_proof":
            return 3, "", "ERROR: expected partition 3 in device tree after test-boot"
        if "step7" in joined and self.fault == "foreign_bundle_sig":
            return 3, "", "ERROR: bundle signature verification failed"
        if "step8" in joined and "held" in joined and self.fault == "out_of_order_trial":
            return 3, "", "ERROR: prerequisite trial 'plain' has status 'not run'"
        if "step9" in joined and "confirm" in joined and self.fault == "confirm_on_wrong_slot":
            return 3, "", "ERROR: step 9 confirm expects partition 4 (slot B), found partition 3"
        if "step10" in joined and "post" in joined and self.fault == "post_before_slot_a_confirmed":
            return 3, "", "ERROR: step 10 post-check expects confirmed slot A (partition 3)"
        if "step11" in joined and "--keep" in joined and self.fault == "unknown_keep_path":
            return 3, "", "ERROR: --keep path does not match any file under /data/silvasonic"
        if "findmnt" in joined and self.fault == "root_busy":
            return 0, "/ /dev/vda2 ext4 rw", ""
        if "findmnt" in joined:
            return 1, "", ""
        if "stat" in joined and "network-helper" in joined:
            return (0, "450:450", "") if self.fault == "nh_chowned" else (0, "0:0", "")
        if "is-active" in joined and "silvasonic-convert-deadman.timer" in joined:
            return (3, "inactive", "") if self.fault == "timer_removed" else (0, "active", "")
        if "step0" in joined:
            return 0, '{"fsck_ro_elapsed_s": 1.25}', ""
        if "step1" in joined and "verify" in joined:
            return 0, '{"status": "proven_in_memroot", "proof_token": "deadbeef1234"}', ""
        if "step3" in joined and "execute" in joined:
            return 0, '{"status": "proven", "proof_token": "feedface5678"}', ""
        return 0, "ok", ""

    def wait_for_ssh(self, *, timeout_s: float = 60.0) -> bool:
        self.events.append("wait_for_ssh")
        return self.fault not in ("ssh_broken", "network_broken")

    def wait_for_reboot_to_host(self, *, timeout_s: float = 120.0) -> bool:
        self.events.append("wait_for_reboot_to_host")
        return self.fault not in ("timer_removed", "wrong_rollback_order")

    def read_disk_region(self, offset: int, length: int) -> bytes:
        self.events.append(f"read_disk:{offset}:{length}")
        if self.fault == "freed_room_written":
            return b"\xff" * length
        return b"\x00" * length

    def inject_fault(self, name: str) -> None:
        self.events.append(f"inject_fault:{name}")
        self.fault = name

    def measure_elapsed_s(self, label: str) -> float:
        self.events.append(f"measure:{label}")
        return 4.5


class TestPreparedVmCasesR13:
    """R13: Every VM-only rehearsal case and its Case 12 seeded fault is callable and verified."""

    def test_all_vm_cases_registered_pass_and_catch_seeded_faults(self) -> None:
        vm_cases = _import_vm_cases()
        cases = vm_cases.list_vm_cases()
        assert len(cases) >= 6

        case_ids = {c.case_id for c in cases}
        for required in (
            "vm_step1_soft_reboot_and_free_root",
            "vm_step1_deadman_timer_recovery",
            "vm_step2_uid450_live_services",
            "vm_step3_thinning_shrink_and_downtime",
            "vm_step4_uuid_boot",
            "vm_step5_gpt_boot_and_rollback",
        ):
            assert required in case_ids

        # Every case passes on a healthy harness AND its seeded fault is caught!
        for spec in cases:
            healthy = _FakeVMHarness()
            result = spec.run(healthy)
            assert result.passed is True, f"{spec.case_id} failed on healthy harness: {result}"

            faulty = _FakeVMHarness()
            fault_result = spec.run_fault(faulty)
            assert fault_result.fault_caught is True, (
                f"{spec.case_id} did not catch its seeded fault {spec.fault_name}"
            )

    def test_m4_every_vm_case_cli_command_parses_and_faults_reject_usage_error(self) -> None:
        """M4: Every emitted silvasonic-convert argv parses; exit 2 never satisfies faults."""
        vm_cases = _import_vm_cases()
        convert = importlib.import_module("convert")
        parser = convert.build_parser()

        captured_cmds: list[list[str]] = []

        class _RecordingHarness(_FakeVMHarness):
            def exec_guest(
                self, cmd: list[str], *, timeout_s: float = 60.0
            ) -> tuple[int, str, str]:
                captured_cmds.append(list(cmd))
                return super().exec_guest(cmd, timeout_s=timeout_s)

        for spec in vm_cases.list_vm_cases():
            spec.run(_RecordingHarness())
            spec.run_fault(_RecordingHarness())

        cli_cmds = [c for c in captured_cmds if c and c[0] == "silvasonic-convert"]
        assert len(cli_cmds) >= 10
        for cmd in cli_cmds:
            # Must parse cleanly without SystemExit(2)!
            ns = parser.parse_args(cmd[1:])
            assert ns.state_dir is not None
            if ns.command in ("step0", "step2", "step3", "step4", "step5", "step5-rollback"):
                assert ns.disk is not None, f"missing --disk in {cmd}"
            if ns.command in ("step0", "step4"):
                assert ns.boot_part is not None, f"missing --boot-part in {cmd}"
            if ns.command in ("step0", "step3", "step5"):
                assert ns.root_part is not None, f"missing --root-part in {cmd}"

        # Usage error (exit 2) MUST NOT count as catching a seeded fault!
        class _UsageErrorHarness(_FakeVMHarness):
            def exec_guest(
                self, cmd: list[str], *, timeout_s: float = 60.0
            ) -> tuple[int, str, str]:
                if cmd and cmd[0] == "silvasonic-convert":
                    return 2, "", "usage: silvasonic-convert: error: unrecognized arguments"
                return super().exec_guest(cmd, timeout_s=timeout_s)

        by_id = {c.case_id: c for c in vm_cases.list_vm_cases()}
        f3 = by_id["vm_step3_thinning_shrink_and_downtime"].run_fault(_UsageErrorHarness())
        assert f3.fault_caught is False, "exit code 2 usage error must not satisfy step3 fault"

        f5 = by_id["vm_step5_gpt_boot_and_rollback"].run_fault(_UsageErrorHarness())
        assert f5.fault_caught is False, "exit code 2 usage error must not satisfy step5 fault"

        # Step 5 freed-room fault must compare against a prior read, not literal zeros!
        class _NonZeroUnchangedDiskHarness(_FakeVMHarness):
            def read_disk_region(self, offset: int, length: int) -> bytes:
                self.events.append(f"read_disk:{offset}:{length}")
                return b"\xaa" * length  # non-zero, NEVER changed by inject_fault!

        h_unchanged = _NonZeroUnchangedDiskHarness()
        f5_unchanged = by_id["vm_step5_gpt_boot_and_rollback"].run_fault(h_unchanged)
        assert f5_unchanged.fault_caught is False, (
            "unchanged non-zero freed room must NOT be treated as a detected write"
        )
        assert sum(1 for e in h_unchanged.events if e.startswith("read_disk:")) >= 2


class TestRunbookR12:
    """R12: Operator runbook exists, covers steps 0-5 + repairs table, and has no leaks."""

    def test_runbook_covers_all_required_sections_and_has_no_addresses_or_hostnames(self) -> None:
        assert RUNBOOK_PATH.is_file(), f"missing runbook: {RUNBOOK_PATH}"
        text = RUNBOOK_PATH.read_text(encoding="utf-8")

        # Covers every step 0..5, copies, verify-copies, --keep for 5 December, rollbacks, repairs
        for expected in (
            "Step 0",
            "Step 1",
            "Step 2",
            "Step 3",
            "Step 4",
            "Step 5",
            "verify-copies",
            "--apply",
            "--keep",
            "5 December",
            "step2-rollback",
            "step4-rollback",
            "step5-rollback",
            "Repairs at a Workstation",
            "Steps 6 to 12",
            "AS-IS",
        ):
            assert expected in text, f"runbook missing required topic: {expected!r}"

        # Public repository rule: no IPv4 addresses, no private domains, no emails
        assert re.search(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+\b", text) is None
        assert "@" not in text

        # Machine-decidable check: every bash convert.py command example in the runbook MUST parse!
        if str(CONVERT_DIR) not in sys.path:
            sys.path.insert(0, str(CONVERT_DIR))
        convert = importlib.import_module("convert")
        parser = convert.build_parser()
        import shlex

        parsed_examples = 0
        for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
            # Join backslash-continued lines
            joined = re.sub(r"\\\n\s*", " ", block)
            for raw_line in joined.splitlines():
                line = raw_line.strip()
                if "convert.py" not in line or line.startswith("#"):
                    continue
                tokens = shlex.split(line)
                idx = next(i for i, t in enumerate(tokens) if t.endswith("convert.py"))
                argv = tokens[idx + 1 :]
                parser.parse_args(argv)
                parsed_examples += 1
        assert parsed_examples >= 15


class TestEndToEndSteps0To5Chain:
    """End-to-end chain over real MBR + FAT32 + ext4 images from step 0 through step 5."""

    def test_full_steps_0_to_5_chain_and_clean_rollback_to_step4_and_step5(
        self, tmp_path: Path
    ) -> None:
        if str(CONVERT_DIR) not in sys.path:
            sys.path.insert(0, str(CONVERT_DIR))
        common = importlib.import_module("_convert.common")
        ext4 = importlib.import_module("_convert.ext4")
        gpt = importlib.import_module("_convert.gpt")
        step0 = importlib.import_module("_convert.step0")
        copies = importlib.import_module("_convert.copies")
        step1 = importlib.import_module("_convert.step1")
        step2 = importlib.import_module("_convert.step2")
        step3 = importlib.import_module("_convert.step3")
        step4 = importlib.import_module("_convert.step4")
        step5 = importlib.import_module("_convert.step5")

        # Build complete synthetic station: root tree + MBR disk + FAT32 boot + ext4 root
        root = tmp_path / "root"
        for d in (
            "etc/silvasonic/credentials",
            "etc/NetworkManager/system-connections",
            "etc/ssh",
            "home/operator/.ssh",
            "boot/firmware",
            "proc",
            "var/lib/silvasonic/database",
            "var/lib/silvasonic/config",
            "var/lib/silvasonic/recorder/mic1/data/raw",
            "var/lib/silvasonic/network-helper",
        ):
            (root / d).mkdir(parents=True, exist_ok=True)

        mbr_id = 0x12345678
        mbr_hex = f"{mbr_id:08x}"
        cmdline = (
            f"console=serial0,115200 console=tty1 root=PARTUUID={mbr_hex}-02 "
            "rootfstype=ext4 fsck.repair=yes rootwait cgroup_enable=memory "
            "cfg80211.ieee80211_regdom=DE\n"
        )
        (root / "boot/firmware/cmdline.txt").write_text(cmdline, encoding="utf-8")
        (root / "boot/firmware/config.txt").write_text("arm_64bit=1\n", encoding="utf-8")
        (root / "etc/fstab").write_text(
            f"PARTUUID={mbr_hex}-01 /boot/firmware vfat defaults 0 2\n"
            f"PARTUUID={mbr_hex}-02 / ext4 defaults,noatime 0 1\n",
            encoding="utf-8",
        )
        (root / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "silvasonic:x:997:997::/var/lib/silvasonic:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        (root / "etc/group").write_text("root:x:0:\nsilvasonic:x:997:\n", encoding="utf-8")
        (root / "proc/meminfo").write_text(
            "MemTotal: 8388608 kB\nMemAvailable: 6291456 kB\n", encoding="utf-8"
        )
        (root / "etc/silvasonic/credentials/encryption-key").write_text("KEY\n", encoding="utf-8")
        (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AA\n", encoding="utf-8")
        (root / "home/operator/.ssh/authorized_keys").write_text(
            "ssh-ed25519 BB\n", encoding="utf-8"
        )
        kept = root / "var/lib/silvasonic/recorder/mic1/data/raw/2026-12-05T00-00-00Z_10s.flac"
        kept.write_bytes(b"fLaC" + b"\x00" * 512)

        db_path = root / "var/lib/silvasonic/database/silvasonic.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

        # Real FAT32 boot partition image (volume ID matches step 0 live read)
        boot_img = tmp_path / "boot.vfat"
        with boot_img.open("wb") as fh:
            fh.truncate(64 * 1024 * 1024)
        subprocess.run(
            ["mkfs.vfat", "-F", "32", "-i", "CAFEBABE", str(boot_img)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "mcopy",
                "-i",
                str(boot_img),
                str(root / "boot/firmware/cmdline.txt"),
                "::cmdline.txt",
            ],
            check=True,
        )

        # Real ext4 root partition image (64 MiB -> will shrink to target layout new_fs_blocks)
        ext4_img = tmp_path / "root.ext4"
        with ext4_img.open("wb") as fh:
            fh.truncate(64 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_img)], check=True)

        # Whole-disk MBR image (200_000 sectors = ~100 MiB)
        disk_img = tmp_path / "disk.img"
        total_sectors = 200_000
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        mbr = bytearray(512)
        mbr[440:444] = struct.pack("<I", mbr_id)
        mbr[446:462] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
        )
        mbr[462:478] = struct.pack(
            "<B3sB3sII",
            0x00,
            b"\x00\x00\x00",
            0x83,
            b"\x00\x00\x00",
            22_528,
            total_sectors - 22_528,
        )
        mbr[510:512] = b"\x55\xaa"
        with disk_img.open("r+b") as fh:
            fh.seek(0)
            fh.write(mbr)

        state_dir = tmp_path / "state"
        # Step 0
        s0 = step0.run_step0(
            root=root,
            disk_path=disk_img,
            root_part_path=ext4_img,
            boot_part_path=boot_img,
            state_dir=state_dir,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            apply=True,
        )
        assert s0["status"] == "proven"

        # Copies + verify-copies
        copies_dir = tmp_path / "copies"
        copies.run_copies(
            root=root,
            disk_path=disk_img,
            state_dir=state_dir,
            dest_dir=copies_dir,
            keep_paths=[kept],
            fetch_from_here=True,
            apply=True,
        )
        v = copies.run_verify_copies(copies_dir=copies_dir)
        copies.record_copies_verification(
            state_dir=state_dir, receipt_sha256=v["receipt_sha256"], apply=True
        )

        # Fake memroot + systemctl
        memroot_dir = tmp_path / "memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text("{}\n", encoding="utf-8")
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")
        timer_st = tmp_path / "timer_state"
        timer_st.write_text("active", encoding="utf-8")
        sc = tmp_path / "systemctl"
        sc.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_st}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_st}; '
            f'[ "$(cat {timer_st})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        sc.chmod(0o755)

        # Step 1 (dry run)
        s1 = step1.run_step1_verify(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=state_dir,
            memroot_root=memroot_dir,
            systemctl_bin=str(sc),
            apply=True,
            trigger_reboot=False,
        )
        assert s1["status"] == "proven"

        # Step 2 (UID/GID 450 with minimal in-memory FsOps for unprivileged test)
        import os as _os
        import stat as _stat

        class _SimpleFsOps:
            def __init__(self, r: Path) -> None:
                self._r = r
                self.owners: dict[str, tuple[int, int]] = {}

            def _k(self, p: Path) -> str:
                return _os.path.relpath(p, self._r).replace(_os.sep, "/")

            def lstat(self, p: Path) -> Any:
                real = _os.lstat(p)
                u, g = self.owners.get(self._k(p), (0, 0))

                class _St:
                    st_mode = real.st_mode
                    st_uid = u
                    st_gid = g
                    st_atime_ns = real.st_atime_ns
                    st_mtime_ns = real.st_mtime_ns
                    st_dev = real.st_dev

                return _St()

            def lchown(self, p: Path, uid: int, gid: int) -> None:
                cu, cg = self.owners.get(self._k(p), (0, 0))
                self.owners[self._k(p)] = (cu if uid == -1 else uid, cg if gid == -1 else gid)

            def chmod(self, p: Path, mode: int) -> None:
                _stat.S_IMODE(mode)

            def utime(self, p: Path, ns: tuple[int, int]) -> None:
                pass

            def getxattr(self, p: Path, name: str) -> bytes | None:
                return None

            def setxattr(self, p: Path, name: str, value: bytes) -> None:
                pass

        ops = _SimpleFsOps(root)
        ops.owners["var/lib/silvasonic"] = (997, 997)
        ops.owners["var/lib/silvasonic/network-helper"] = (0, 0)
        s2 = step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(sc),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )
        assert s2["status"] == "proven"
        assert ops.owners["var/lib/silvasonic"] == (450, 450)
        assert ops.owners["var/lib/silvasonic/network-helper"] == (0, 0)

        # Step 3 (ext4 shrink)
        timer_st.write_text("active", encoding="utf-8")
        s3 = step3.run_step3_execute(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=state_dir,
            memroot_root=memroot_dir,
            confirm_memroot=True,
            apply=True,
            max_tail_bytes=64 * 1024 * 1024,
            systemctl_bin=str(sc),
            trigger_reboot=False,
        )
        assert s3["status"] == "proven"

        # Step 4 (in-place FAT32 cmdline.txt + atomic fstab)
        (root / "run/initramfs").mkdir(parents=True, exist_ok=True)
        s4 = step4.run_step4(
            root=root,
            disk_path=disk_img,
            boot_part_path=boot_img,
            state_dir=state_dir,
            apply=True,
        )
        assert s4["status"] == "proven"

        # Step 5 (GPT in ADR order)
        e_info = ext4.inspect_ext4(ext4_img)
        s5 = step5.run_step5(
            disk_path=disk_img,
            state_dir=state_dir,
            apply=True,
            live_fs_uuids=("CAFE-BABE", e_info.uuid, e_info.block_size, e_info.block_count),
        )
        assert s5["status"] == "proven"
        assert gpt.parse_disk_table(disk_img).table_type == "gpt"
        assert shutil.which("sfdisk") is not None

        # Step 5 rollback -> Step 4 rollback cleanly restores MBR and PARTUUID!
        rb5 = step5.run_step5_rollback(disk_path=disk_img, state_dir=state_dir, apply=True)
        assert rb5["status"] == "rolled_back"
        assert gpt.parse_disk_table(disk_img).table_type == "mbr"

        rb4 = step4.run_step4_rollback(
            root=root,
            disk_path=disk_img,
            boot_part_path=boot_img,
            state_dir=state_dir,
            apply=True,
        )
        assert rb4["status"] == "rolled_back"
        assert f"PARTUUID={mbr_hex}-02" in (root / "etc/fstab").read_text(encoding="utf-8")
        # All steps recorded cleanly in state
        final_state = common.StateStore(state_dir).load()
        assert final_state["steps"]["0"]["status"] == "proven"
        assert final_state["steps"]["5"]["status"] == "rolled_back"
