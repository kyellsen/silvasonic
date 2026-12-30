"""Unit tests for the Pi 5 firmware stand-in, tryboot channel, and device-tree injection.

Covers ab3a R1, R2, R3, and ADR-0044 §5.2, §5.4, §5.5:
- R1: ``autoboot.txt`` parsing (``[all]``, ``[tryboot]``, ``[none]``, 512-byte cap,
  missing/unreadable/garbage/truncated -> partition walk over fabricated MBR and GPT
  images), ``config.txt`` conditional filters (``[boot_partition=3]``, ``[boot_partition=4]``,
  ``[tryboot]``, ``kernel=``, ``initramfs``, ``cmdline=``, ``kernel_watchdog_timeout=``),
  exact kernel/initramfs/cmdline extraction, and rejection of missing/garbage/truncated
  boot files.
- R2: ``FirmwareStateMachine`` trial lifecycle (``reboot '0 tryboot'`` grants ``[tryboot]``
  once and clears before launch; plain reboot control and every abnormal exit — poweroff,
  panic, watchdog, watchdog open timeout, SIGKILL power cut — land on ``[all]``); live
  Unix-socket round-trip between host ``BootctlServer`` and guest ``FirmwareBootClient``.
- R3: 4-byte big-endian ``partition`` and ``tryboot`` files, configurable guest reader path,
  non-DT ``newc`` CPIO initramfs overlay (with ``sh -n`` check), and arm64 FDT patching.
"""

from __future__ import annotations

import struct
import subprocess
import sys
import uuid
import zlib
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm.assets.vm_boot_channel import (
    BOOTCTL_PORT_NAME,
    PI_BOOTLOADER_DT_DIR,
    VM_BOOTLOADER_DT_DIR,
    BootedState,
    FirmwareBootClient,
    decode_dt_u32,
    encode_dt_u32,
    parse_reboot_arg,
)
from silvasonic.test_utils.station_vm.firmware import (
    AUTOBOOT_MAX_BYTES,
    BootctlServer,
    BootloaderError,
    FirmwareStateMachine,
    build_dt_initramfs_overlay,
    make_short_socket_dir,
    parse_autoboot_txt,
    parse_config_txt,
    patch_fdt_bootloader_chosen,
    render_autoboot_txt,
    resolve_boot_plan,
)

pytestmark = pytest.mark.unit

_SECTOR = 512
_BASIC_DATA = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
_LINUX_FS = "0fc63daf-8483-4772-8e79-3d69d8477de4"


def _make_mbr_bytes(
    *,
    disk_id: int = 0x51A71001,
    entries: list[tuple[int, int, int]] | None = None,
) -> bytes:
    buf = bytearray(_SECTOR)
    struct.pack_into("<I", buf, 440, disk_id)
    for idx, (ptype, first_lba, count) in enumerate(entries or []):
        off = 446 + idx * 16
        buf[off + 4] = ptype
        struct.pack_into("<II", buf, off + 8, first_lba, count)
    buf[510:512] = b"\x55\xaa"
    return bytes(buf)


def _make_gpt_disk(
    path: Path,
    *,
    total_sectors: int,
    partitions: list[tuple[int, str, str, int, int, str]],
) -> None:
    with path.open("wb") as fh:
        fh.truncate(total_sectors * _SECTOR)
        fh.seek(0)
        fh.write(_make_mbr_bytes(disk_id=0, entries=[(0xEE, 1, total_sectors - 1)]))
        array = bytearray(128 * 128)
        for slot, type_guid, part_guid, first_lba, last_lba, label in partitions:
            off = (slot - 1) * 128
            array[off : off + 16] = uuid.UUID(type_guid).bytes_le
            array[off + 16 : off + 32] = uuid.UUID(part_guid).bytes_le
            struct.pack_into("<QQQ", array, off + 32, first_lba, last_lba, 0)
            enc = label.encode("utf-16-le")[:72]
            array[off + 56 : off + 56 + len(enc)] = enc
        array_crc = zlib.crc32(array) & 0xFFFFFFFF
        disk_guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee").bytes_le
        backup_lba = total_sectors - 1
        backup_arr = total_sectors - 33

        def hdr(my_lba: int, alt_lba: int, ent_lba: int) -> bytes:
            b = bytearray(92)
            b[0:8] = b"EFI PART"
            struct.pack_into("<II", b, 8, 0x00010000, 92)
            struct.pack_into("<QQQQ", b, 24, my_lba, alt_lba, 34, total_sectors - 34)
            b[56:72] = disk_guid
            struct.pack_into("<QIII", b, 72, ent_lba, 128, 128, array_crc)
            struct.pack_into("<I", b, 16, zlib.crc32(b) & 0xFFFFFFFF)
            return bytes(b) + b"\x00" * (_SECTOR - 92)

        fh.seek(1 * _SECTOR)
        fh.write(hdr(1, backup_lba, 2))
        fh.seek(2 * _SECTOR)
        fh.write(array)
        fh.seek(backup_arr * _SECTOR)
        fh.write(array)
        fh.seek(backup_lba * _SECTOR)
        fh.write(hdr(backup_lba, 1, backup_arr))


def _format_fat(disk: Path, *, first_lba: int, sector_count: int, files: dict[str, bytes]) -> None:
    part = disk.with_suffix(f".p{first_lba}.fat")
    with part.open("wb") as fh:
        fh.truncate(sector_count * _SECTOR)
    subprocess.run(["mkfs.vfat", "-F", "12", str(part)], check=True, capture_output=True)
    for rel, data in files.items():
        src = disk.parent / f".src-{first_lba}-{abs(hash(rel))}.bin"
        src.write_bytes(data)
        try:
            subprocess.run(
                ["mcopy", "-o", "-i", str(part), str(src), f"::/{rel.lstrip('/')}"],
                check=True,
                capture_output=True,
            )
        finally:
            src.unlink(missing_ok=True)
    with disk.open("r+b") as dst, part.open("rb") as src_fh:
        dst.seek(first_lba * _SECTOR)
        dst.write(src_fh.read())
    part.unlink()


def _build_ab_gpt_disk(
    disk: Path,
    *,
    bootsel_files: dict[str, bytes] | None = None,
    boot_a_files: dict[str, bytes] | None = None,
    boot_b_files: dict[str, bytes] | None = None,
    data_type: str = _BASIC_DATA,
) -> Path:
    """Build a compact 6-partition GPT disk matching ADR-0044 §5.2."""
    p_sec = 4096  # 2 MiB per FAT partition (valid FAT12)
    _make_gpt_disk(
        disk,
        total_sectors=32768,
        partitions=[
            (
                1,
                _BASIC_DATA,
                "00000000-0000-0000-0000-000000000001",
                2048,
                2048 + p_sec - 1,
                "bootsel",
            ),
            (2, data_type, "00000000-0000-0000-0000-000000000002", 6144, 8191, "data"),
            (
                3,
                _BASIC_DATA,
                "00000000-0000-0000-0000-000000000003",
                8192,
                8192 + p_sec - 1,
                "boot-a",
            ),
            (
                4,
                _BASIC_DATA,
                "00000000-0000-0000-0000-000000000004",
                12288,
                12288 + p_sec - 1,
                "boot-b",
            ),
            (5, _LINUX_FS, "00000000-0000-0000-0000-000000000005", 16384, 20479, "root-a"),
            (6, _LINUX_FS, "00000000-0000-0000-0000-000000000006", 20480, 24575, "root-b"),
        ],
    )
    default_cfg = (
        b"[all]\n"
        b"kernel=vmlinuz\n"
        b"initramfs initrd.img followkernel\n"
        b"kernel_watchdog_timeout=15\n"
        b"[boot_partition=3]\n"
        b"cmdline=cmdline-a.txt\n"
        b"[boot_partition=4]\n"
        b"cmdline=cmdline-b.txt\n"
    )
    default_slot = {
        "config.txt": default_cfg,
        "vmlinuz": b"KERNEL_A_B_SHARED_BYTES",
        "initrd.img": b"INITRD_A_B_SHARED_BYTES",
        "cmdline-a.txt": (
            b"root=PARTLABEL=root-a ro panic=10 watchdog.open_timeout=120 silvasonic.slot=a\n"
        ),
        "cmdline-b.txt": (
            b"root=PARTLABEL=root-b ro panic=10 watchdog.open_timeout=120 silvasonic.slot=b\n"
        ),
    }
    _format_fat(
        disk,
        first_lba=2048,
        sector_count=p_sec,
        files=(
            {"autoboot.txt": render_autoboot_txt(3, 4)} if bootsel_files is None else bootsel_files
        ),
    )
    _format_fat(
        disk,
        first_lba=8192,
        sector_count=p_sec,
        files=default_slot if boot_a_files is None else boot_a_files,
    )
    _format_fat(
        disk,
        first_lba=12288,
        sector_count=p_sec,
        files=default_slot if boot_b_files is None else boot_b_files,
    )
    return disk


def _make_minimal_fdt() -> bytes:
    """Build a valid minimal FDT binary with a ``/chosen`` node for patching tests."""
    # FDT tokens: BEGIN_NODE=1, END_NODE=2, PROP=3, END=9.
    strings = b"bootargs\x00"
    struct_buf = bytearray()
    # Root node ""
    struct_buf += struct.pack(">I", 1) + b"\x00\x00\x00\x00"
    # /chosen node
    struct_buf += struct.pack(">I", 1) + b"chosen\x00\x00"
    val = b"console=ttyAMA0\x00"
    struct_buf += struct.pack(">III", 3, len(val), 0) + val
    # END_NODE chosen, END_NODE root, END
    struct_buf += struct.pack(">III", 2, 2, 9)

    mem_rsv = b"\x00" * 16
    off_mem_rsv = 40
    off_struct = off_mem_rsv + len(mem_rsv)
    off_strings = off_struct + len(struct_buf)
    totalsize = off_strings + len(strings)
    hdr = struct.pack(
        ">IIIIIIIIII",
        0xD00DFEED,
        totalsize,
        off_struct,
        off_strings,
        off_mem_rsv,
        17,
        16,
        0,
        len(strings),
        len(struct_buf),
    )
    return hdr + mem_rsv + bytes(struct_buf) + strings


class TestAutobootAndConfigParsers:
    """R1: autoboot.txt and config.txt conditional filter rules, caps, garbage, truncation."""

    def test_autoboot_equal_length_and_section_selection(self) -> None:
        a_default = render_autoboot_txt(3, 4)
        b_default = render_autoboot_txt(4, 3)
        assert len(a_default) == len(b_default)
        assert len(a_default) <= AUTOBOOT_MAX_BYTES

        normal = parse_autoboot_txt(a_default, tryboot=False)
        assert normal.boot_partition == 3
        assert normal.tryboot_a_b is True

        trial = parse_autoboot_txt(a_default, tryboot=True)
        assert trial.boot_partition == 4
        assert trial.tryboot_a_b is True

        # [none] disables lines until next matching filter; unknown filter ignored.
        raw = b"[all]\nboot_partition=3\n[none]\nboot_partition=9\n[unknown]\nboot_partition=8\n"
        assert parse_autoboot_txt(raw, tryboot=False).boot_partition == 3

    def test_autoboot_truncates_at_512_bytes_and_rejects_garbage_and_truncation(self) -> None:
        # Lines after byte 512 are ignored per Pi 5 firmware cap.
        padded = b"[all]\nboot_partition=3\n" + (b"# " + b"x" * 60 + b"\n") * 10
        assert len(padded) > AUTOBOOT_MAX_BYTES
        padded_with_tail = padded + b"[all]\nboot_partition=4\n"
        assert parse_autoboot_txt(padded_with_tail, tryboot=False).boot_partition == 3

        # Binary garbage / NUL bytes rejected.
        with pytest.raises(BootloaderError, match=r"garbage|binary|UTF-8|invalid"):
            parse_autoboot_txt(b"\xff\xfe\x00\x01garbage", tryboot=False)

        # Truncated value rejected.
        with pytest.raises(BootloaderError, match=r"boot_partition|invalid|truncated"):
            parse_autoboot_txt(b"[all]\nboot_partition=\n", tryboot=False)

        # Non-integer boot_partition rejected.
        with pytest.raises(BootloaderError, match=r"boot_partition|invalid"):
            parse_autoboot_txt(b"[all]\nboot_partition=three\n", tryboot=False)

    def test_autoboot_skips_stray_line_without_equals(self) -> None:
        """Review 3 L1: lines without '=' are skipped (unverified firmware assumption)."""
        cfg = parse_autoboot_txt(
            b"[all]\nboot_partition=4\nstray_line_without_equals\n",
            tryboot=False,
        )
        assert cfg.boot_partition == 4

        # A file with only stray lines still defines no boot_partition and fails.
        with pytest.raises(BootloaderError, match="no valid boot_partition"):
            parse_autoboot_txt(b"[all]\nonly_stray_line\n", tryboot=False)

    def test_config_txt_filters_boot_partition_and_parses_initramfs_and_watchdog(self) -> None:
        raw = (
            b"[all]\n"
            b"kernel=kernel_2712.img\n"
            b"initramfs initramfs_2712 followkernel\n"
            b"kernel_watchdog_timeout=15\n"
            b"[boot_partition=3]\n"
            b"cmdline=cmdline-a.txt\n"
            b"[boot_partition=4]\n"
            b"cmdline=cmdline-b.txt\n"
            b"[pi4]\n"
            b"kernel=wrong.img\n"
        )
        cfg3 = parse_config_txt(raw, boot_partition=3, tryboot=False)
        assert cfg3.kernel == "kernel_2712.img"
        assert cfg3.initramfs == "initramfs_2712"
        assert cfg3.cmdline == "cmdline-a.txt"
        assert cfg3.kernel_watchdog_timeout_s == 15

        cfg4 = parse_config_txt(raw, boot_partition=4, tryboot=True)
        assert cfg4.cmdline == "cmdline-b.txt"


class TestResolveBootPlanOnFabricatedImages:
    """R1: full disk-image boot resolution on fabricated MBR and GPT images."""

    def test_ab_gpt_boots_slot_a_normally_and_slot_b_on_tryboot_with_no_cmdline_txt(
        self, tmp_path: Path
    ) -> None:
        disk = _build_ab_gpt_disk(tmp_path / "ab.raw")

        plan_a = resolve_boot_plan(disk, tryboot=False)
        assert plan_a.partition_index == 3
        assert plan_a.partition_label == "boot-a"
        assert plan_a.tryboot is False
        assert plan_a.selection_source == "autoboot"
        assert plan_a.cmdline_name == "cmdline-a.txt"
        assert "root=PARTLABEL=root-a" in plan_a.cmdline
        assert plan_a.kernel_bytes == b"KERNEL_A_B_SHARED_BYTES"
        assert plan_a.initramfs_bytes == b"INITRD_A_B_SHARED_BYTES"
        assert plan_a.kernel_watchdog_timeout_s == 15
        assert plan_a.watchdog_open_timeout_s == 120
        assert plan_a.panic_timeout_s == 10

        plan_b = resolve_boot_plan(disk, tryboot=True)
        assert plan_b.partition_index == 4
        assert plan_b.partition_label == "boot-b"
        assert plan_b.tryboot is True
        assert plan_b.cmdline_name == "cmdline-b.txt"
        assert "root=PARTLABEL=root-b" in plan_b.cmdline

    @pytest.mark.parametrize(
        "bootsel_files",
        [
            {},  # missing autoboot.txt
            {"autoboot.txt": b""},  # empty
            {"autoboot.txt": b"\x00\xff\xfe\xbdgarbage"},  # binary garbage
            {"autoboot.txt": b"[all]\nboot_partition="},  # truncated
            {"autoboot.txt": b"[all]\nboot_partition=0\n"},  # explicit auto-walk
        ],
        ids=["missing", "empty", "garbage", "truncated", "partition_zero"],
    )
    def test_missing_garbage_or_truncated_autoboot_walks_to_first_bootable_partition(
        self, tmp_path: Path, bootsel_files: dict[str, bytes]
    ) -> None:
        # bootsel has no kernel -> walk skips p1 & p2(ext4) and lands on p3 (boot-a).
        disk = _build_ab_gpt_disk(tmp_path / "walk_a.raw", bootsel_files=bootsel_files)
        plan = resolve_boot_plan(disk, tryboot=False)
        assert plan.partition_index == 3
        assert plan.selection_source == "partition_walk"
        assert "root=PARTLABEL=root-a" in plan.cmdline

        # If boot-a has no kernel either -> walk continues to p4 (boot-b).
        disk_b = _build_ab_gpt_disk(
            tmp_path / "walk_b.raw",
            bootsel_files=bootsel_files,
            boot_a_files={"README.txt": b"no kernel here"},
        )
        plan_b = resolve_boot_plan(disk_b, tryboot=False)
        assert plan_b.partition_index == 4
        assert plan_b.selection_source == "partition_walk"
        assert "root=PARTLABEL=root-b" in plan_b.cmdline

    def test_unreadable_corrupt_autoboot_fat_chain_falls_back_to_partition_walk(
        self, tmp_path: Path
    ) -> None:
        # Multi-cluster autoboot.txt whose FAT cluster chain is corrupted into a self-loop.
        disk = _build_ab_gpt_disk(
            tmp_path / "corrupt_autoboot.raw",
            bootsel_files={"autoboot.txt": b"[all]\nboot_partition=4\n" + b"# " * 2048},
        )
        with disk.open("r+b") as fh:
            part_off = 2048 * _SECTOR
            fh.seek(part_off)
            bpb = fh.read(512)
            bps = struct.unpack_from("<H", bpb, 11)[0]
            rsvd = struct.unpack_from("<H", bpb, 14)[0]
            # Corrupt FAT12 entries for clusters 2..9 to self-loops (cluster N -> N).
            fh.seek(part_off + rsvd * bps + 3)
            fh.write(b"\x02\x30\x00\x04\x50\x00\x06\x70\x00")
        plan = resolve_boot_plan(disk, tryboot=False)
        assert plan.partition_index == 3
        assert plan.selection_source == "partition_walk"

    def test_mbr_today_station_without_autoboot_boots_partition_one(self, tmp_path: Path) -> None:
        disk = tmp_path / "legacy_mbr.raw"
        p1_sec = 4096
        with disk.open("wb") as fh:
            fh.truncate((2048 + p1_sec + 4096) * _SECTOR)
            fh.seek(0)
            fh.write(
                _make_mbr_bytes(
                    disk_id=0x51A71001,
                    entries=[(0x0C, 2048, p1_sec), (0x83, 2048 + p1_sec, 4096)],
                )
            )
        _format_fat(
            disk,
            first_lba=2048,
            sector_count=p1_sec,
            files={
                "vmlinuz": b"LEGACY_KERNEL",
                "initrd.img": b"LEGACY_INITRD",
                "cmdline.txt": b"root=PARTUUID=51a71001-02 rootfstype=ext4 rw\n",
            },
        )
        plan = resolve_boot_plan(disk, tryboot=False)
        assert plan.partition_index == 1
        assert plan.selection_source == "partition_walk"
        assert plan.kernel_bytes == b"LEGACY_KERNEL"
        assert plan.initramfs_bytes == b"LEGACY_INITRD"
        assert "root=PARTUUID=51a71001-02" in plan.cmdline

    def test_missing_or_unbootable_named_partition_is_halt_or_walk_outcome(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L2: invalid named partition is an outcome ('halt' default or 'walk')."""
        # 1. autoboot names nonexistent partition 9.
        bad_part = _build_ab_gpt_disk(
            tmp_path / "bad_part.raw",
            bootsel_files={"autoboot.txt": b"[all]\nboot_partition=9\n"},
        )
        halt_p9 = resolve_boot_plan(bad_part, tryboot=False)
        assert halt_p9.outcome == "halt"
        assert halt_p9.partition_index == 9
        assert halt_p9.halt_reason is not None and "partition 9" in halt_p9.halt_reason

        walk_p9 = resolve_boot_plan(bad_part, tryboot=False, on_invalid_partition="walk")
        assert walk_p9.outcome == "boot"
        assert walk_p9.partition_index == 3
        assert walk_p9.selection_source == "partition_walk"

        # 2. Named initramfs missing on boot-a (boot-b intact).
        missing_initrd = _build_ab_gpt_disk(
            tmp_path / "missing_initrd.raw",
            boot_a_files={
                "config.txt": b"[all]\nkernel=vmlinuz\ninitramfs missing.img followkernel\n",
                "vmlinuz": b"K",
                "cmdline.txt": b"root=PARTLABEL=root-a\n",
            },
        )
        halt_initrd = resolve_boot_plan(missing_initrd, tryboot=False)
        assert halt_initrd.outcome == "halt"
        assert halt_initrd.halt_reason is not None and "missing.img" in halt_initrd.halt_reason

        walk_initrd = resolve_boot_plan(missing_initrd, tryboot=False, on_invalid_partition="walk")
        assert walk_initrd.outcome == "boot"
        assert walk_initrd.partition_index == 4
        assert walk_initrd.selection_source == "partition_walk"

        # 3. Binary garbage cmdline file on boot-a (boot-b intact).
        bad_cmdline = _build_ab_gpt_disk(
            tmp_path / "bad_cmdline.raw",
            boot_a_files={
                "vmlinuz": b"K",
                "cmdline.txt": b"\xff\xfe\x00binary",
            },
        )
        halt_cmd = resolve_boot_plan(bad_cmdline, tryboot=False)
        assert halt_cmd.outcome == "halt"
        assert halt_cmd.halt_reason is not None and any(
            tok in halt_cmd.halt_reason for tok in ("cmdline", "UTF-8", "binary")
        )

        walk_cmd = resolve_boot_plan(bad_cmdline, tryboot=False, on_invalid_partition="walk")
        assert walk_cmd.outcome == "boot"
        assert walk_cmd.partition_index == 4
        assert walk_cmd.selection_source == "partition_walk"

        # 4. Explicit partition override naming missing partition 9.
        halt_exp = resolve_boot_plan(bad_part, tryboot=False, explicit_partition=9)
        assert halt_exp.outcome == "halt"
        assert halt_exp.selection_source == "explicit_partition"
        walk_exp = resolve_boot_plan(
            bad_part, tryboot=False, explicit_partition=9, on_invalid_partition="walk"
        )
        assert walk_exp.outcome == "boot"
        assert walk_exp.partition_index == 3

        # 5. When no partition on the disk is bootable, even 'walk' ends in 'halt'.
        all_broken = _build_ab_gpt_disk(
            tmp_path / "all_broken.raw",
            boot_a_files={"README.txt": b"no kernel"},
            boot_b_files={"README.txt": b"no kernel"},
        )
        walk_none = resolve_boot_plan(all_broken, tryboot=False, on_invalid_partition="walk")
        assert walk_none.outcome == "halt"
        assert walk_none.selection_source == "partition_walk"

    def test_r11_trial_boot_without_valid_autoboot_reads_tryboot_txt(self, tmp_path: Path) -> None:
        """R11(1): a trial boot without a valid autoboot.txt reads tryboot.txt, not config.txt."""
        slot_files = {
            "config.txt": b"[all]\nkernel=vmlinuz\ncmdline=cmdline-a.txt\n",
            "tryboot.txt": b"[all]\nkernel=vmlinuz-try\ncmdline=cmdline-try.txt\n",
            "vmlinuz": b"NORMAL_KERNEL",
            "vmlinuz-try": b"TRYBOOT_KERNEL",
            "cmdline-a.txt": b"root=PARTLABEL=root-a ro\n",
            "cmdline-try.txt": b"root=PARTLABEL=root-a ro tryboot_marker=1\n",
        }
        for label, bootsel_files in (
            ("missing", {}),
            ("garbage", {"autoboot.txt": b"\x00\xffcorrupt"}),
        ):
            disk = _build_ab_gpt_disk(
                tmp_path / f"r11_tryboot_{label}.raw",
                bootsel_files=bootsel_files,
                boot_a_files=slot_files,
            )
            plain = resolve_boot_plan(disk, tryboot=False)
            assert plain.selection_source == "partition_walk"
            assert plain.kernel_name == "vmlinuz"
            assert plain.kernel_bytes == b"NORMAL_KERNEL"
            assert plain.cmdline_name == "cmdline-a.txt"

            trial = resolve_boot_plan(disk, tryboot=True)
            assert trial.selection_source == "partition_walk"
            assert trial.kernel_name == "vmlinuz-try"
            assert trial.kernel_bytes == b"TRYBOOT_KERNEL"
            assert trial.cmdline_name == "cmdline-try.txt"
            assert "tryboot_marker=1" in trial.cmdline

        # Also when config.txt names a missing kernel but tryboot.txt names an existing kernel.
        disk_only_try = _build_ab_gpt_disk(
            tmp_path / "r11_tryboot_kernel_only_in_tryboot.raw",
            bootsel_files={},
            boot_a_files={
                "config.txt": b"[all]\nkernel=missing.img\ncmdline=cmdline-a.txt\n",
                "tryboot.txt": b"[all]\nkernel=vmlinuz-try\ncmdline=cmdline-try.txt\n",
                "vmlinuz-try": b"TRYBOOT_ONLY_KERNEL",
                "cmdline-try.txt": b"root=PARTLABEL=root-a ro tryboot_only=1\n",
            },
        )
        plan_try = resolve_boot_plan(disk_only_try, tryboot=True)
        assert plan_try.partition_index == 3
        assert plan_try.kernel_name == "vmlinuz-try"

    def test_r11_autoboot_txt_is_read_from_partition_1_only(self, tmp_path: Path) -> None:
        """R11(2): autoboot.txt is read from partition 1 only, never from another FAT partition."""
        disk = _build_ab_gpt_disk(
            tmp_path / "r11_p1_only.raw",
            bootsel_files={},
            boot_a_files={
                # Rogue autoboot.txt placed on partition 3 pointing at partition 4.
                "autoboot.txt": render_autoboot_txt(4, 3),
                "config.txt": (
                    b"[all]\nkernel=vmlinuz\ninitramfs initrd.img followkernel\n"
                    b"[boot_partition=3]\ncmdline=cmdline-a.txt\n"
                ),
                "vmlinuz": b"KERNEL_A",
                "initrd.img": b"INITRD_A",
                "cmdline-a.txt": b"root=PARTLABEL=root-a ro\n",
            },
        )
        # Wipe partition 1's FAT boot sector so partition 3 becomes the first readable FAT.
        with disk.open("r+b") as fh:
            fh.seek(2048 * _SECTOR)
            fh.write(b"\x00" * _SECTOR)

        plan = resolve_boot_plan(disk, tryboot=False)
        assert plan.selection_source == "partition_walk"
        assert plan.partition_index == 3
        assert "root=PARTLABEL=root-a" in plan.cmdline

    def test_r11_partition_walk_can_prefer_slot_b_while_a_is_confirmed(
        self, tmp_path: Path
    ) -> None:
        """R11(3): partition walk can be told which bootable slot to start (e.g. p4 / boot-b)."""
        disk_missing = _build_ab_gpt_disk(tmp_path / "r11_walk_b.raw", bootsel_files={})
        plan_b = resolve_boot_plan(disk_missing, tryboot=False, walk_preferred_partition=4)
        assert plan_b.outcome == "boot"
        assert plan_b.selection_source == "partition_walk"
        assert plan_b.partition_index == 4
        assert "root=PARTLABEL=root-b" in plan_b.cmdline

        # Via FirmwareStateMachine as used by FirmwareStationVm.
        sm = FirmwareStateMachine(walk_preferred_partition=4)
        sm_plan = sm.plan_next_boot(disk_missing)
        assert sm_plan.partition_index == 4
        assert sm_plan.selection_source == "partition_walk"

        # Valid autoboot.txt on partition 1 still wins over walk_preferred_partition.
        disk_valid = _build_ab_gpt_disk(tmp_path / "r11_valid_a.raw")
        valid_plan = sm.plan_next_boot(disk_valid)
        assert valid_plan.partition_index == 3
        assert valid_plan.selection_source == "autoboot"

        # If the preferred partition is unbootable, the walk falls back to ascending order (p3).
        disk_b_broken = _build_ab_gpt_disk(
            tmp_path / "r11_walk_b_broken.raw",
            bootsel_files={},
            boot_b_files={"README.txt": b"no kernel"},
        )
        fallback = resolve_boot_plan(disk_b_broken, tryboot=False, walk_preferred_partition=4)
        assert fallback.outcome == "boot"
        assert fallback.partition_index == 3
        assert fallback.selection_source == "partition_walk"

    def test_l5_invalid_explicit_partition_walk_honors_p1_tryboot_a_b(self, tmp_path: Path) -> None:
        """L5: walk after invalid explicit partition reads config.txt if p1 has tryboot_a_b=1."""
        slot_files = {
            "config.txt": b"[all]\nkernel=vmlinuz\ncmdline=cmdline-a.txt\n",
            "tryboot.txt": b"[all]\nkernel=vmlinuz-try\ncmdline=cmdline-try.txt\n",
            "vmlinuz": b"NORMAL_KERNEL",
            "vmlinuz-try": b"TRYBOOT_KERNEL",
            "cmdline-a.txt": b"root=PARTLABEL=root-a ro\n",
            "cmdline-try.txt": b"root=PARTLABEL=root-a ro tryboot_marker=1\n",
        }
        disk = _build_ab_gpt_disk(
            tmp_path / "l5_explicit_walk.raw",
            bootsel_files={"autoboot.txt": render_autoboot_txt(3, 4)},
            boot_a_files=slot_files,
        )
        plan = resolve_boot_plan(
            disk,
            tryboot=True,
            explicit_partition=99,
            on_invalid_partition="walk",
        )
        assert plan.outcome == "boot"
        assert plan.selection_source == "partition_walk"
        assert plan.partition_index == 3
        assert plan.kernel_name == "vmlinuz"
        assert plan.cmdline_name == "cmdline-a.txt"


@pytest.mark.unit
class TestTheFirmwareCountsBasicDataOnly:
    """A Pi 5 took ``reboot 3`` for ``boot-b`` while ``data`` had the Linux type."""

    @pytest.mark.parametrize(
        ("data_type", "asked", "label"),
        [
            (_BASIC_DATA, 3, "boot-a"),
            (_BASIC_DATA, 4, "boot-b"),
            (_LINUX_FS, 2, "boot-a"),
            (_LINUX_FS, 3, "boot-b"),
        ],
    )
    def test_number_is_the_place_among_the_basic_data_partitions(
        self, tmp_path: Path, data_type: str, asked: int, label: str
    ) -> None:
        disk = _build_ab_gpt_disk(tmp_path / "ab.raw", data_type=data_type)
        plan = resolve_boot_plan(disk, explicit_partition=asked)
        assert (plan.partition_index, plan.partition_label) == (asked, label)


class TestTrybootStateMachineAndGuestChannel:
    """R2: tryboot one-shot semantics, plain reboot control, and virtio-serial channel."""

    def test_tryboot_once_and_every_other_exit_gets_all(self, tmp_path: Path) -> None:
        disk = _build_ab_gpt_disk(tmp_path / "ab.raw")
        sm = FirmwareStateMachine()

        # Initial boot -> [all] (slot A, p3).
        p0 = sm.plan_next_boot(disk)
        assert (p0.partition_index, p0.tryboot) == (3, False)

        # Control: plain reboot without tryboot arg stays on [all] (p3).
        sm.record_guest_exit("guest_reset", pending_reboot_arg=None)
        p_plain = sm.plan_next_boot(disk)
        assert (p_plain.partition_index, p_plain.tryboot) == (3, False)

        # Guest asks for `reboot '0 tryboot'` and cleanly resets -> [tryboot] ONCE (p4).
        sm.record_guest_exit("guest_reset", pending_reboot_arg="0 tryboot")
        p_trial = sm.plan_next_boot(disk)
        assert (p_trial.partition_index, p_trial.tryboot) == (4, True)

        # Flag was already cleared before launch -> next plain reset returns to [all] (p3).
        sm.record_guest_exit("guest_reset", pending_reboot_arg=None)
        p_back = sm.plan_next_boot(disk)
        assert (p_back.partition_index, p_back.tryboot) == (3, False)

        # Every abnormal/non-reset exit discards even a pending tryboot arg -> [all] (p3).
        for exit_kind in (
            "guest_shutdown",
            "panic",
            "watchdog",
            "watchdog_open_timeout",
            "power_cut",
            "host_stop",
            "unexpected_exit",
        ):
            sm.record_guest_exit(exit_kind, pending_reboot_arg="0 tryboot")
            plan = sm.plan_next_boot(disk)
            assert (plan.partition_index, plan.tryboot) == (3, False), exit_kind

        # Explicit partition reboot (`reboot 4`, ADR-0044 A-28) boots p4 once as non-tryboot.
        sm.record_guest_exit("guest_reset", pending_reboot_arg="4")
        p_exp = sm.plan_next_boot(disk)
        assert (p_exp.partition_index, p_exp.tryboot, p_exp.selection_source) == (
            4,
            False,
            "explicit_partition",
        )
        sm.record_guest_exit("guest_reset", pending_reboot_arg=None)
        assert sm.plan_next_boot(disk).partition_index == 3

    def test_parse_reboot_arg_and_bootctl_unix_socket_roundtrip(self, tmp_path: Path) -> None:
        assert parse_reboot_arg("0 tryboot") == (None, True)
        assert parse_reboot_arg("3") == (3, False)
        assert parse_reboot_arg("4 tryboot") == (4, True)
        assert parse_reboot_arg("") == (None, False)
        with pytest.raises(ValueError, match="unsupported"):
            parse_reboot_arg("0 bogus")

        # Live Unix-socket round-trip between host BootctlServer and guest FirmwareBootClient.
        assert BOOTCTL_PORT_NAME == "org.silvasonic.bootctl"
        with make_short_socket_dir(prefix="bc-") as td:
            sock_path = Path(td) / "bootctl.sock"
            assert len(str(sock_path)) <= 107
            server = BootctlServer(sock_path)
            server.start()
            try:
                invoked: list[list[str]] = []

                def fake_runner(argv: list[str]) -> None:
                    invoked.append(list(argv))

                client = FirmwareBootClient(
                    bootctl_device=sock_path,
                    reboot_runner=fake_runner,
                )
                # Control: plain reboot sends nothing over bootctl.
                client.request_reboot("")
                assert server.pending_reboot_arg is None
                assert invoked == [["reboot"]]

                # Trial reboot sends "0 tryboot", waits for ACK, then triggers reboot.
                client.reboot_tryboot()
                assert server.pending_reboot_arg == "0 tryboot"
                assert invoked[-1] == ["reboot"]

                # Watchdog armed notification sets host event.
                assert server.watchdog_armed.is_set() is False
                client.notify_watchdog_armed()
                assert server.watchdog_armed.wait(timeout=2.0) is True

                # Review 3 M1: fire-and-forget no_reply watchdog_armed sends zero reply bytes so
                # the host->guest virtio-serial ring stays empty for later reboot ACKs.
                server.reset_boot_state()
                import socket as _socket

                raw_sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                try:
                    raw_sock.connect(str(sock_path))
                    raw_sock.sendall(b'{"cmd":"watchdog_armed","no_reply":true}\n')
                    assert server.watchdog_armed.wait(timeout=2.0) is True
                    raw_sock.settimeout(0.15)
                    with pytest.raises(TimeoutError):
                        raw_sock.recv(64)
                finally:
                    raw_sock.close()

                # Review 2 L1: a plain reboot must clear any stale pending tryboot argument.
                client.reboot_tryboot()
                assert server.pending_reboot_arg == "0 tryboot"
                client.request_reboot("")
                assert server.pending_reboot_arg is None

                # Review 2 L1: if the reboot command fails/is inhibited, pending tryboot is cleared.
                def failing_runner(argv: list[str]) -> None:
                    _ = argv
                    raise RuntimeError("reboot inhibited")

                failing_client = FirmwareBootClient(
                    bootctl_device=sock_path,
                    reboot_runner=failing_runner,
                )
                with pytest.raises(RuntimeError, match="inhibited"):
                    failing_client.reboot_tryboot()
                assert server.pending_reboot_arg is None
            finally:
                server.close()

        # Hardware fallback (no virtio-serial port): invokes `reboot '0 tryboot'` directly.
        hw_invoked: list[list[str]] = []
        hw_client = FirmwareBootClient(
            bootctl_device=tmp_path / "nonexistent-virtio-port",
            reboot_runner=lambda argv: hw_invoked.append(list(argv)),
        )
        hw_client.reboot_tryboot()
        assert hw_invoked == [["reboot", "0 tryboot"]]


class TestDeviceTreeEncodingOverlayAndFdtPatcher:
    """R3: big-endian 4-byte DT files, non-DT initramfs CPIO overlay, and arm64 FDT patching."""

    def test_big_endian_u32_and_guest_reader_parameter_path(self, tmp_path: Path) -> None:
        assert encode_dt_u32(3) == b"\x00\x00\x00\x03"
        assert encode_dt_u32(1) == b"\x00\x00\x00\x01"
        assert decode_dt_u32(b"\x00\x00\x00\x04") == 4
        with pytest.raises(ValueError, match="4 bytes"):
            decode_dt_u32(b"\x00\x03")

        dt_dir = tmp_path / "chosen" / "bootloader"
        dt_dir.mkdir(parents=True)
        (dt_dir / "partition").write_bytes(encode_dt_u32(4))
        (dt_dir / "tryboot").write_bytes(encode_dt_u32(1))

        client = FirmwareBootClient(bootloader_dir=dt_dir)
        state = client.read_booted_state()
        assert state == BootedState(partition=4, tryboot=True)
        assert str(PI_BOOTLOADER_DT_DIR) == "/proc/device-tree/chosen/bootloader"
        assert str(VM_BOOTLOADER_DT_DIR) == "/run/silvasonic-dt/chosen/bootloader"

    def test_non_dt_initramfs_overlay_builds_valid_newc_cpio_and_posix_scripts(self) -> None:
        cpio = build_dt_initramfs_overlay(partition=4, tryboot=True)
        assert len(cpio) % 4 == 0

        def _unpack_cpio(blob: bytes) -> dict[str, bytes]:
            out: dict[str, bytes] = {}
            pos = 0
            while pos < len(blob):
                assert blob[pos : pos + 6] == b"070701"
                filesize = int(blob[pos + 54 : pos + 62], 16)
                namesize = int(blob[pos + 94 : pos + 102], 16)
                name_start = pos + 110
                name = blob[name_start : name_start + namesize - 1].decode("ascii")
                data_start = (name_start + namesize + 3) & ~3
                data = blob[data_start : data_start + filesize]
                pos = (data_start + filesize + 3) & ~3
                if name == "TRAILER!!!":
                    break
                out[name] = data
            return out

        members = _unpack_cpio(cpio)
        assert members[".silvasonic-dt/partition"] == b"\x00\x00\x00\x04"
        assert members[".silvasonic-dt/tryboot"] == b"\x00\x00\x00\x01"
        assert ".silvasonic-dt/build-timestamp" in members
        assert len(members[".silvasonic-dt/build-timestamp"]) == 4
        ts_val = struct.unpack(">I", members[".silvasonic-dt/build-timestamp"])[0]
        assert ts_val >= 1_741_564_800  # 2025-03-10T00:00:00Z
        # Review 3 M1: overlay installs no-SSH watchdog watcher unit under /run/systemd/system.
        assert ".silvasonic-dt/watchdog-watch.sh" in members
        assert ".silvasonic-dt/watchdog-watch.service" in members
        unit_txt = members[".silvasonic-dt/watchdog-watch.service"].decode("ascii")
        assert "DefaultDependencies=no" in unit_txt
        assert "WantedBy=sysinit.target" in unit_txt
        assert "ExecStart=/bin/sh /run/silvasonic-dt/watchdog-watch.sh" in unit_txt
        hook_txt = members[".silvasonic-dt/hook"].decode("ascii")
        assert "/run/systemd/system/silvasonic-vm-watchdog-watch.service" in hook_txt
        assert (
            "/run/systemd/system/sysinit.target.wants/silvasonic-vm-watchdog-watch.service"
            in hook_txt
        )

        for script_name in (
            ".silvasonic-dt/hook",
            ".silvasonic-dt/init",
            ".silvasonic-dt/watchdog-watch.sh",
        ):
            res = subprocess.run(
                ["sh", "-n"],
                input=members[script_name],
                capture_output=True,
                check=False,
            )
            assert res.returncode == 0, f"sh -n failed on {script_name}: {res.stderr!r}"

        # With watch_watchdog=False, watcher unit/script are omitted while DT files stay.
        no_wd = _unpack_cpio(
            build_dt_initramfs_overlay(partition=3, tryboot=False, watch_watchdog=False)
        )
        assert no_wd[".silvasonic-dt/partition"] == b"\x00\x00\x00\x03"
        assert ".silvasonic-dt/watchdog-watch.sh" not in no_wd
        assert ".silvasonic-dt/watchdog-watch.service" not in no_wd

    def test_fdt_patcher_adds_chosen_bootloader_partition_and_tryboot(self) -> None:
        base_dtb = _make_minimal_fdt()
        patched = patch_fdt_bootloader_chosen(base_dtb, partition=4, tryboot=True)
        magic, totalsize, off_struct, off_strings, _off_rsv, ver, _comp, _cpu, sz_str, sz_struct = (
            struct.unpack_from(">IIIIIIIIII", patched, 0)
        )
        assert magic == 0xD00DFEED
        assert totalsize == len(patched)
        assert ver == 17

        # Walk the patched FDT structure block and extract /chosen/bootloader properties.
        strings = patched[off_strings : off_strings + sz_str]
        struct_blk = patched[off_struct : off_struct + sz_struct]
        props: dict[str, bytes] = {}
        stack: list[str] = []
        pos = 0
        while pos < len(struct_blk):
            tok = struct.unpack_from(">I", struct_blk, pos)[0]
            pos += 4
            if tok == 1:  # FDT_BEGIN_NODE
                end = struct_blk.index(b"\x00", pos)
                name = struct_blk[pos:end].decode("ascii")
                stack.append(name)
                pos = (end + 1 + 3) & ~3
            elif tok == 2:  # FDT_END_NODE
                stack.pop()
            elif tok == 3:  # FDT_PROP
                plen, nameoff = struct.unpack_from(">II", struct_blk, pos)
                pos += 8
                val = struct_blk[pos : pos + plen]
                pos = (pos + plen + 3) & ~3
                send = strings.index(b"\x00", nameoff)
                pname = strings[nameoff:send].decode("ascii")
                path_key = "/".join([*stack, pname])
                props[path_key] = val
            elif tok == 9:  # FDT_END
                break

        assert props["/chosen/bootloader/partition"] == b"\x00\x00\x00\x04"
        assert props["/chosen/bootloader/tryboot"] == b"\x00\x00\x00\x01"
        assert props["/chosen/bootargs"] == b"console=ttyAMA0\x00"

    def test_guest_boot_channel_cli_reads_dt_dir(self, tmp_path: Path) -> None:
        dt_dir = tmp_path / "dt"
        dt_dir.mkdir()
        (dt_dir / "partition").write_bytes(encode_dt_u32(3))
        (dt_dir / "tryboot").write_bytes(encode_dt_u32(0))
        script = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "silvasonic"
            / "test_utils"
            / "station_vm"
            / "assets"
            / "vm_boot_channel.py"
        )
        res = subprocess.run(
            [sys.executable, "-I", "-B", str(script), "status", "--dt-dir", str(dt_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
        import json

        doc: dict[str, Any] = json.loads(res.stdout)
        assert doc == {"partition": 3, "tryboot": False}
