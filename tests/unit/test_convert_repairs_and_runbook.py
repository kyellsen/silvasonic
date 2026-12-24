"""Unit tests for R10 workstation repairs on real broken images and R11 runbook (Steps 6-12)."""

from __future__ import annotations

import importlib
import json
import re
import shlex
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm.disk_io import read_fat_file
from silvasonic.test_utils.station_vm.firmware import (
    render_autoboot_txt,
    resolve_boot_plan,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
RUNBOOK_PATH = REPO_ROOT / "docs" / "deployment" / "ab-conversion-runbook.md"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _make_fat_image(path: Path, size_bytes: int, files: dict[str, bytes]) -> None:
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    subprocess.run(
        ["mkfs.vfat", "-F", "32", "-n", "BOOT", str(path)],
        check=True,
        capture_output=True,
    )
    for name, body in files.items():
        tmp_f = path.parent / f"_fat_{path.name}_{name.replace('/', '_')}"
        tmp_f.write_bytes(body)
        subprocess.run(["mcopy", "-o", "-i", str(path), str(tmp_f), f"::{name}"], check=True)
        tmp_f.unlink()


def _build_gpt_disk_with_fat_partitions(
    tmp_path: Path,
    *,
    p1_files: dict[str, bytes],
    p3_files: dict[str, bytes] | None = None,
    p4_files: dict[str, bytes] | None = None,
) -> tuple[Path, Any]:
    """Create a real 6-partition GPT disk image with real FAT32 partitions p1, p3, p4."""
    gpt = _import_convert("_convert.gpt")

    disk_img = tmp_path / "station.img"
    total_sectors = 460_000
    with disk_img.open("wb") as fh:
        fh.truncate(total_sectors * 512)
    layout = gpt.compute_target_layout(
        disk_size_bytes=total_sectors * 512,
        sector_size=512,
        p1_start=2048,
        p1_size=73_728,  # 36 MiB (genuine FAT32)
        p2_start=75_776,
        fs_block_size=4096,
        boot_slot_bytes=36 * 1024 * 1024,
        root_slot_bytes=16 * 1024 * 1024,
        safety_margin_bytes=256 * 1024,
    )
    ids = gpt.generate_gpt_identifiers(6)
    gpt.write_gpt_in_order(disk_img, layout, ids)

    part_by_num = {p.number: p for p in layout.partitions}

    def _install_fat(part_num: int, files: dict[str, bytes]) -> None:
        part = part_by_num[part_num]
        fat_img = tmp_path / f"p{part_num}.vfat"
        _make_fat_image(fat_img, part.size_sectors * 512, files)
        with disk_img.open("r+b") as out_fh, fat_img.open("rb") as in_fh:
            out_fh.seek(part.start_lba * 512)
            out_fh.write(in_fh.read())

    _install_fat(1, p1_files)
    if p3_files is not None:
        _install_fat(3, p3_files)
    if p4_files is not None:
        _install_fat(4, p4_files)
    return disk_img, layout


class TestWorkstationRepairsR10:
    """R10: Every workstation repair in ADR-0044 §5.6 executed on a disk image broken that way."""

    def test_repair_row1_step3_damaged_ext4_repaired_by_e2fsck(self, tmp_path: Path) -> None:
        """Row 1 (Step 3): damaged ext4 filesystem fails check, then e2fsck -f -y repairs it."""
        ext4_img = tmp_path / "p2.ext4"
        with ext4_img.open("wb") as fh:
            fh.truncate(32 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_img)], check=True)

        # Break the filesystem cleanly like an interrupted resize/write:
        # create a file then clear its inode (leaving a dangling directory entry & bitmap mismatch)
        sample = tmp_path / "sample.bin"
        sample.write_bytes(b"SILVASONIC-RECORDING" * 256)
        subprocess.run(
            ["debugfs", "-w", "-R", f"write {sample} /recording.flac", str(ext4_img)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["debugfs", "-w", "-R", "clri /recording.flac", str(ext4_img)],
            check=True,
            capture_output=True,
        )

        # Before repair: read-only check MUST fail (broken image proved!)
        broken_chk = subprocess.run(
            ["e2fsck", "-f", "-n", str(ext4_img)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert broken_chk.returncode != 0

        # Extract and run the EXACT Row 1 commands from the runbook (L8)!
        rb_text = RUNBOOK_PATH.read_text(encoding="utf-8")
        m_row1 = re.search(r"#### Row 1.*?```bash\n(.*?)```", rb_text, re.DOTALL)
        assert m_row1 is not None, "Row 1 bash block missing from runbook"
        row1_cmds = [
            shlex.split(line.removeprefix("sudo ").replace("<usb-part2>", str(ext4_img)))
            for line in m_row1.group(1).splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert len(row1_cmds) == 2
        repaired = subprocess.run(row1_cmds[0], capture_output=True, text=True, check=False)
        assert repaired.returncode in (0, 1), repaired.stderr

        # After repair: second extracted command (e2fsck -f -n) is strictly clean!
        clean_chk = subprocess.run(row1_cmds[1], capture_output=True, text=True, check=False)
        assert clean_chk.returncode == 0, clean_chk.stderr

    def test_repair_row2_step4_bad_cmdline_restored_from_verified_copies(
        self, tmp_path: Path
    ) -> None:
        """Row 2 (Step 4): broken cmdline.txt on FAT32 partition 1 restored from verified copies."""
        saved_cmdline = b"console=tty1 root=PARTUUID=12345678-02 rootfstype=ext4 rootwait\n"
        broken_cmdline = b"console=tty1 root=UUID=00000000-0000-0000-0000-000000000000 rootwait\n"

        copies_cmdline = tmp_path / "copies" / "boot" / "cmdline.txt"
        copies_cmdline.parent.mkdir(parents=True)
        copies_cmdline.write_bytes(saved_cmdline)

        disk_img, layout = _build_gpt_disk_with_fat_partitions(
            tmp_path,
            p1_files={
                "config.txt": (
                    b"[all]\narm_64bit=1\nkernel=vmlinuz\n"
                    b"initramfs initrd.img followkernel\ncmdline=cmdline.txt\n"
                ),
                "cmdline.txt": broken_cmdline,
                "vmlinuz": b"KERNEL" * 32,
                "initrd.img": b"INITRD" * 32,
            },
        )
        p1 = layout.partitions[0]
        p1_offset = p1.start_lba * 512

        # Before repair: firmware stand-in reads the broken UUID cmdline
        plan_broken = resolve_boot_plan(disk_img)
        assert "00000000-0000-0000-0000-000000000000" in plan_broken.cmdline

        # Workstation repair: overwrite cmdline.txt on partition 1 from verified copies
        subprocess.run(
            [
                "mcopy",
                "-o",
                "-i",
                f"{disk_img}@@{p1_offset}",
                str(copies_cmdline),
                "::cmdline.txt",
            ],
            check=True,
        )

        # After repair: firmware stand-in boots with original PARTUUID cmdline
        plan_fixed = resolve_boot_plan(disk_img)
        assert plan_fixed.partition_index == 1
        assert "root=PARTUUID=12345678-02" in plan_fixed.cmdline
        assert read_fat_file(disk_img, 1, "cmdline.txt") == saved_cmdline

    def test_repair_row3_step5_gpt_reverted_to_mbr_by_exact_three_dd_commands(
        self, tmp_path: Path
    ) -> None:
        """Row 3 (Step 5): exact 3 workstation dd commands restore MBR and clear both GPT copies."""
        gpt = _import_convert("_convert.gpt")

        disk_img = tmp_path / "nvme.img"
        total_sectors = 200_000
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)

        # Original 2-partition MBR disk (today's station before Step 5)
        mbr = bytearray(512)
        mbr[440:444] = struct.pack("<I", 0xCAFEBABE)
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

        # Verified off-station copy: first 1 MiB saved in Step 0
        saved_1mib = tmp_path / "disk_first_1mib.bin"
        with disk_img.open("rb") as fh:
            saved_1mib.write_bytes(fh.read(1024 * 1024))

        # Write Step 5 6-partition GPT
        layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * 512,
            sector_size=512,
            p1_start=2048,
            p1_size=20_480,
            p2_start=22_528,
            fs_block_size=4096,
            boot_slot_bytes=8 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        gpt.write_gpt_in_order(disk_img, layout, gpt.generate_gpt_identifiers(6))

        # Before repair: sfdisk confirms GPT with 6 partitions
        before = json.loads(
            subprocess.run(
                ["sfdisk", "-J", str(disk_img)], check=True, capture_output=True, text=True
            ).stdout
        )
        assert before["partitiontable"]["label"] == "gpt"
        assert len(before["partitiontable"]["partitions"]) == 6

        # Extract and run the EXACT Row 3 dd commands from the runbook (L8)!
        rb_text = RUNBOOK_PATH.read_text(encoding="utf-8")
        m_row3 = re.search(r"#### Row 3.*?```bash\n(.*?)```", rb_text, re.DOTALL)
        assert m_row3 is not None, "Row 3 bash block missing from runbook"
        copies_dir = saved_1mib.parents[1]
        backup_start = total_sectors - 33
        dd_cmds: list[list[str]] = []
        for raw_line in m_row3.group(1).splitlines():
            line = raw_line.strip()
            if not line.startswith("sudo dd "):
                continue
            resolved = (
                line.removeprefix("sudo ")
                .replace("<copies-dir>/disk/disk_first_1mib.bin", str(saved_1mib))
                .replace("<copies-dir>", str(copies_dir))
                .replace("<usb-disk>", str(disk_img))
                .replace("${BACKUP_START}", str(backup_start))
            )
            dd_cmds.append(shlex.split(resolved))
        assert len(dd_cmds) == 3, f"expected 3 dd commands in Row 3, got {dd_cmds}"
        for cmd in dd_cmds:
            subprocess.run(cmd, check=True, capture_output=True)

        # After repair: sfdisk confirms MBR with original 2 partitions and no GPT signatures
        after = json.loads(
            subprocess.run(
                ["sfdisk", "-J", str(disk_img)], check=True, capture_output=True, text=True
            ).stdout
        )
        assert after["partitiontable"]["label"] == "dos"
        assert len(after["partitiontable"]["partitions"]) == 2
        with disk_img.open("rb") as fh:
            fh.seek(512)
            assert fh.read(8) != b"EFI PART"
            fh.seek((total_sectors - 1) * 512)
            assert fh.read(8) != b"EFI PART"

    def test_repair_row4_step6_delete_bad_autoboot_returns_to_partition1(
        self, tmp_path: Path
    ) -> None:
        """Row 4 (Step 6): deleting broken autoboot.txt on p1 makes firmware boot p1."""
        disk_img, layout = _build_gpt_disk_with_fat_partitions(
            tmp_path,
            p1_files={
                "autoboot.txt": render_autoboot_txt(4, 3),  # points to empty unbootable p4!
                "config.txt": (
                    b"[all]\narm_64bit=1\nkernel=vmlinuz\n"
                    b"initramfs initrd.img followkernel\ncmdline=cmdline.txt\n"
                ),
                "cmdline.txt": (
                    b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555 rootwait\n"
                ),
                "vmlinuz": b"LEGACY-KERNEL" * 32,
                "initrd.img": b"LEGACY-INITRD" * 32,
            },
        )
        p1_offset = layout.partitions[0].start_lba * 512

        # Before repair: autoboot.txt sends firmware to unformatted partition 4 -> halt!
        broken_plan = resolve_boot_plan(disk_img)
        assert broken_plan.outcome == "halt"
        assert broken_plan.partition_index != 1

        # Workstation repair: remove autoboot.txt from partition 1
        subprocess.run(
            ["mdel", "-i", f"{disk_img}@@{p1_offset}", "::autoboot.txt"],
            check=True,
        )

        # After repair: firmware falls back to partition 1 (today's system)
        plan = resolve_boot_plan(disk_img)
        assert plan.partition_index == 1
        assert plan.tryboot is False
        assert "root=UUID=11111111-2222-3333-4444-555555555555" in plan.cmdline

    def test_repair_row5_after_step9_point_autoboot_at_other_slot_and_guard_adopts(
        self, tmp_path: Path
    ) -> None:
        """Row 5 (After Step 9): pointing autoboot.txt at slot A boots p3 and guard adopts A."""
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")
        guard_mod = slot_bridge.load_slot_module("guard")

        disk_img, layout = _build_gpt_disk_with_fat_partitions(
            tmp_path,
            p1_files={
                "autoboot.txt": autoboot_mod.autoboot_content_for_slot("b"),
            },
            p3_files={
                "config.txt": (
                    b"[all]\narm_64bit=1\nkernel=vmlinuz-a\n"
                    b"initramfs initrd-a followkernel\ncmdline=cmdline-a.txt\n"
                ),
                "cmdline-a.txt": (
                    b"console=tty1 root=PARTLABEL=root-a ro rootwait silvasonic.slot=a\n"
                ),
                "vmlinuz-a": b"KERNEL-A" * 32,
                "initrd-a": b"INITRD-A" * 32,
            },
            p4_files={
                "config.txt": (
                    b"[all]\narm_64bit=1\nkernel=vmlinuz-b\n"
                    b"initramfs initrd-b followkernel\ncmdline=cmdline-b.txt\n"
                ),
                "cmdline-b.txt": (
                    b"console=tty1 root=PARTLABEL=root-b ro rootwait silvasonic.slot=b\n"
                ),
                "vmlinuz-b": b"KERNEL-B" * 32,
                "initrd-b": b"INITRD-B" * 32,
            },
        )
        p1_offset = layout.partitions[0].start_lba * 512

        # Before repair: boots confirmed slot B (partition 4)
        plan_b = resolve_boot_plan(disk_img)
        assert (plan_b.partition_index, plan_b.tryboot) == (4, False)

        # Workstation repair: write autoboot.txt pointing [all] at partition 3 (slot A)
        new_autoboot = tmp_path / "autoboot.txt"
        new_autoboot.write_bytes(autoboot_mod.autoboot_content_for_slot("a"))
        subprocess.run(
            ["mcopy", "-o", "-i", f"{disk_img}@@{p1_offset}", str(new_autoboot), "::autoboot.txt"],
            check=True,
        )

        # After repair: firmware boots slot A (partition 3, tryboot=False)
        plan_a = resolve_boot_plan(disk_img)
        assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
        assert "silvasonic.slot=a" in plan_a.cmdline

        # And the switcher's guard adopts slot A when state still recorded confirmed_slot="b"
        decision = guard_mod.decide_guard(
            guard_mod.GuardInput(
                booted_slot="a",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="b",
                pending_trial_status="none",
                pending_trial_target=None,
            )
        )
        assert decision.update_state is True
        assert decision.new_confirmed_slot == "a"
        assert decision.reboot is False


class TestRunbookSteps6To12R10R11:
    """R10, R11: Runbook covers Steps 6 to 12, workstation repair commands, and CLI syntax."""

    def test_runbook_covers_steps_6_to_12_and_exact_workstation_repairs(self) -> None:
        text = RUNBOOK_PATH.read_text(encoding="utf-8")

        # Must cover Steps 6 through 12 as AS-IS (no longer TO-BE stub)
        assert "Steps 6 to 12 (TO-BE" not in text
        for heading in (
            "## Step 6",
            "## Step 7",
            "## Step 8",
            "## Step 9",
            "## Step 10",
            "## Step 11",
            "## Step 12",
        ):
            assert heading in text, f"missing runbook heading: {heading}"

        # Each step 6..12 section must state the four standard operator fields
        step6_idx = text.index("## Step 6")
        repairs_idx = text.index("## Repairs at a Workstation")
        steps_6_12_body = text[step6_idx:repairs_idx]
        for field_label in (
            "What stops recording:",
            "Expected duration:",
            "The way back:",
            "What must be seen before moving on:",
        ):
            count = steps_6_12_body.count(field_label)
            assert count >= 7, (
                f"expected >= 7 occurrences of {field_label!r} in Steps 6-12, got {count}"
            )

        # Key operational topics required by R8, R9, R10, R11, R14
        for required in (
            "step6-rollback",
            "verify-slot-b",
            "step7-rollback",
            "accept_station.py",
            "step9-rollback",
            "step10-rollback",
            "step11-rollback",
            "--confirm-delete",
            "7 days",
            "station",
            "kept/",
            "deletion_reason",
            "e2fsck -f -y",
            "conv=notrunc,fsync",
            "rm -f",
            "boot_partition=3",
        ):
            assert required in text, f"runbook missing required text: {required!r}"

        # Public repository rule: no private IPv4 addresses, no emails / '@'
        assert re.search(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+\b", text) is None
        assert "@" not in text

        # Every convert.py bash example across Steps 0..12 must parse cleanly
        convert = _import_convert("convert")
        parser = convert.build_parser()
        parsed_examples = 0
        for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
            joined = re.sub(r"\\\n\s*", " ", block)
            for raw_line in joined.splitlines():
                line = raw_line.strip()
                if "convert.py" not in line or line.startswith("#"):
                    continue
                tokens = shlex.split(line)
                idx = next(i for i, t in enumerate(tokens) if t.endswith("convert.py"))
                parser.parse_args(tokens[idx + 1 :])
                parsed_examples += 1
        assert parsed_examples >= 35
