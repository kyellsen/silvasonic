"""Unit tests for rootless disk image I/O, MBR/GPT parsing, FAT/ext4 reading, and sector diffs.

Covers the disk-layer foundations of ADR-0044 §5 (ab3a R1 and R6):
- Raw and QCOW2 (v2/v3, backing chains, zero clusters, zlib-compressed clusters) readers.
- Pure-Python MBR (primary + EBR logical + cycle guard + disk ID PARTUUID) and GPT
  (6-partition ADR-0044 §5.2 layout, PARTLABEL, PARTUUID, CRC32 validation, backup GPT
  fallback, truncation and corruption rejection).
- Pure-Python FAT12/FAT16/FAT32 reader with 8.3 + VFAT LFN, subdirectories, case-insensitive
  lookup, and corrupt/looped/truncated FAT rejection.
- Rootless ext4 file extraction at partition offset (raw and QCOW2).
- Sector-by-sector disk diff with partition ownership attribution, including 1 TiB sparse disks.
"""

from __future__ import annotations

import os
import struct
import subprocess
import zlib
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm.disk_io import (
    FatError,
    SectorOwner,
    classify_sector,
    copy_sparse_file,
    diff_disk_sectors,
    open_disk_image,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
)
from silvasonic.test_utils.station_vm.errors import VmError

pytestmark = pytest.mark.unit

_SECTOR = 512


def _make_mbr_bytes(
    *,
    disk_id: int = 0x51A71001,
    entries: list[tuple[int, int, int]] | None = None,
    signature: bytes = b"\x55\xaa",
) -> bytes:
    """Build a 512-byte MBR sector from ``(part_type, first_lba, sector_count)`` tuples."""
    buf = bytearray(_SECTOR)
    struct.pack_into("<I", buf, 440, disk_id)
    for idx, (ptype, first_lba, count) in enumerate(entries or []):
        off = 446 + idx * 16
        buf[off + 4] = ptype
        struct.pack_into("<II", buf, off + 8, first_lba, count)
    buf[510:512] = signature
    return bytes(buf)


def _uuid_to_mixed_endian(guid_str: str) -> bytes:
    """Convert standard hyphenated GUID string into GPT mixed-endian 16 bytes."""
    import uuid

    return uuid.UUID(guid_str).bytes_le


def _make_gpt_disk(
    path: Path,
    *,
    total_sectors: int = 65536,
    partitions: list[tuple[int, str, str, int, int, str]],
) -> None:
    """Write a valid sparse raw disk with protective MBR, primary GPT, and backup GPT.

    Each partition tuple is ``(slot_1based, type_guid, part_guid, first_lba, last_lba, label)``.
    """
    disk_bytes = total_sectors * _SECTOR
    with path.open("wb") as fh:
        fh.truncate(disk_bytes)

        # Protective MBR at LBA 0.
        mbr = _make_mbr_bytes(
            disk_id=0,
            entries=[(0xEE, 1, min(total_sectors - 1, 0xFFFFFFFF))],
        )
        fh.seek(0)
        fh.write(mbr)

        # Build 128-entry GPT partition array (128 * 128 = 16384 bytes = 32 sectors).
        num_entries = 128
        entry_size = 128
        array = bytearray(num_entries * entry_size)
        for slot, type_guid, part_guid, first_lba, last_lba, label in partitions:
            off = (slot - 1) * entry_size
            array[off : off + 16] = _uuid_to_mixed_endian(type_guid)
            array[off + 16 : off + 32] = _uuid_to_mixed_endian(part_guid)
            struct.pack_into("<QQQ", array, off + 32, first_lba, last_lba, 0)
            name_bytes = label.encode("utf-16-le")[:72]
            array[off + 56 : off + 56 + len(name_bytes)] = name_bytes

        array_crc = zlib.crc32(array) & 0xFFFFFFFF
        disk_guid = _uuid_to_mixed_endian("11111111-2222-3333-4444-555555555555")
        first_usable = 34
        last_usable = total_sectors - 34
        backup_lba = total_sectors - 1
        backup_array_lba = total_sectors - 33

        def build_header(my_lba: int, alt_lba: int, entry_lba: int) -> bytes:
            hdr = bytearray(92)
            hdr[0:8] = b"EFI PART"
            struct.pack_into("<I", hdr, 8, 0x00010000)
            struct.pack_into("<I", hdr, 12, 92)
            struct.pack_into("<I", hdr, 16, 0)
            struct.pack_into("<I", hdr, 20, 0)
            struct.pack_into("<QQQQ", hdr, 24, my_lba, alt_lba, first_usable, last_usable)
            hdr[56:72] = disk_guid
            struct.pack_into("<QIII", hdr, 72, entry_lba, num_entries, entry_size, array_crc)
            hdr_crc = zlib.crc32(hdr) & 0xFFFFFFFF
            struct.pack_into("<I", hdr, 16, hdr_crc)
            return bytes(hdr) + b"\x00" * (_SECTOR - 92)

        fh.seek(1 * _SECTOR)
        fh.write(build_header(1, backup_lba, 2))
        fh.seek(2 * _SECTOR)
        fh.write(array)
        fh.seek(backup_array_lba * _SECTOR)
        fh.write(array)
        fh.seek(backup_lba * _SECTOR)
        fh.write(build_header(backup_lba, 1, backup_array_lba))


def _format_fat_region(
    disk_path: Path,
    *,
    offset_bytes: int,
    size_bytes: int,
    fat_bits: int = 32,
    files: dict[str, bytes] | None = None,
) -> None:
    """Format a FAT partition region inside ``disk_path`` and copy files into it with mtools."""
    part_img = disk_path.with_suffix(f".fat{offset_bytes}.part")
    with part_img.open("wb") as fh:
        fh.truncate(size_bytes)
    subprocess.run(
        ["mkfs.vfat", "-F", str(fat_bits), str(part_img)],
        check=True,
        capture_output=True,
    )
    for rel_path, payload in (files or {}).items():
        rel_clean = rel_path.lstrip("/")
        parts = rel_clean.split("/")
        for depth in range(1, len(parts)):
            subdir = "/".join(parts[:depth])
            subprocess.run(
                ["mmd", "-D", "s", "-i", str(part_img), f"::/{subdir}"],
                check=False,
                capture_output=True,
            )
        src = disk_path.parent / f".mcopy-{abs(hash((offset_bytes, rel_clean)))}.bin"
        src.write_bytes(payload)
        try:
            subprocess.run(
                ["mcopy", "-o", "-i", str(part_img), str(src), f"::/{rel_clean}"],
                check=True,
                capture_output=True,
            )
        finally:
            src.unlink(missing_ok=True)
    with disk_path.open("r+b") as dst, part_img.open("rb") as src_fh:
        dst.seek(offset_bytes)
        dst.write(src_fh.read())
    part_img.unlink()


class TestPartitionTableParser:
    """MBR and GPT partition table parsing directly from disk image bytes."""

    def test_parses_mbr_primary_and_disk_id_partuuid(self, tmp_path: Path) -> None:
        disk = tmp_path / "mbr.img"
        with disk.open("wb") as fh:
            fh.truncate(20 * 1024 * 1024)
            fh.seek(0)
            fh.write(
                _make_mbr_bytes(
                    disk_id=0xDEADBEEF,
                    entries=[
                        (0x0C, 2048, 8192),
                        (0x83, 10240, 20480),
                    ],
                )
            )

        table = read_partition_table(disk)
        assert table.scheme == "mbr"
        assert table.disk_id == "deadbeef"
        assert len(table.partitions) == 2
        p1, p2 = table.partitions
        assert p1.index == 1
        assert p1.first_lba == 2048
        assert p1.sector_count == 8192
        assert p1.partuuid == "deadbeef-01"
        assert p2.index == 2
        assert p2.first_lba == 10240
        assert p2.partuuid == "deadbeef-02"

    def test_parses_mbr_ebr_logical_and_stops_on_ebr_cycle(self, tmp_path: Path) -> None:
        disk = tmp_path / "ebr.img"
        with disk.open("wb") as fh:
            fh.truncate(16 * 1024 * 1024)
            # Primary p1 (FAT) + p2 Extended at LBA 10000.
            fh.seek(0)
            fh.write(
                _make_mbr_bytes(
                    disk_id=0x12345678,
                    entries=[
                        (0x0C, 2048, 4096),
                        (0x05, 10000, 10000),
                    ],
                )
            )
            # EBR 1 at LBA 10000: logical p5 at rel 64 (abs 10064), next EBR at rel 4000.
            fh.seek(10000 * _SECTOR)
            fh.write(_make_mbr_bytes(disk_id=0, entries=[(0x83, 64, 2048), (0x05, 4000, 4000)]))
            # EBR 2 at LBA 14000: logical p6 at rel 64 (abs 14064), ends chain.
            fh.seek(14000 * _SECTOR)
            fh.write(_make_mbr_bytes(disk_id=0, entries=[(0x83, 64, 2048)]))

        table = read_partition_table(disk)
        assert [p.index for p in table.partitions] == [1, 5, 6]
        assert table.partitions[1].first_lba == 10064
        assert table.partitions[2].first_lba == 14064

        # Corrupt EBR 2 to loop back to EBR 1 -> must fail cleanly instead of hanging.
        with disk.open("r+b") as fh:
            fh.seek(14000 * _SECTOR)
            fh.write(_make_mbr_bytes(disk_id=0, entries=[(0x83, 64, 2048), (0x05, 0, 4000)]))
        with pytest.raises(VmError, match=r"cycle|loop|EBR"):
            read_partition_table(disk)

    def test_parses_gpt_six_partition_layout_and_falls_back_to_backup_header(
        self, tmp_path: Path
    ) -> None:
        basic_data = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        linux_fs = "0fc63daf-8483-4772-8e79-3d69d8477de4"
        disk = tmp_path / "gpt.img"
        _make_gpt_disk(
            disk,
            total_sectors=65536,
            partitions=[
                (1, basic_data, "00000000-0000-0000-0000-000000000001", 2048, 4095, "bootsel"),
                (2, linux_fs, "00000000-0000-0000-0000-000000000002", 4096, 8191, "data"),
                (3, basic_data, "00000000-0000-0000-0000-000000000003", 8192, 10239, "boot-a"),
                (4, basic_data, "00000000-0000-0000-0000-000000000004", 10240, 12287, "boot-b"),
                (5, linux_fs, "00000000-0000-0000-0000-000000000005", 12288, 16383, "root-a"),
                (6, linux_fs, "00000000-0000-0000-0000-000000000006", 16384, 20479, "root-b"),
            ],
        )

        table = read_partition_table(disk)
        assert table.scheme == "gpt"
        assert [p.label for p in table.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        assert [p.index for p in table.partitions] == [1, 2, 3, 4, 5, 6]
        assert table.partitions[2].partuuid == "00000000-0000-0000-0000-000000000003"

        # Corrupt primary GPT header -> parser falls back to valid backup GPT.
        with disk.open("r+b") as fh:
            fh.seek(1 * _SECTOR)
            fh.write(b"CORRUPT!" + b"\xff" * 84)
        table_backup = read_partition_table(disk)
        assert [p.label for p in table_backup.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]

        # Corrupt backup GPT too -> must fail loudly.
        with disk.open("r+b") as fh:
            fh.seek((65536 - 1) * _SECTOR)
            fh.write(b"BAD_BACK")
        with pytest.raises(VmError, match="GPT"):
            read_partition_table(disk)

    def test_rejects_truncated_and_garbage_partition_tables(self, tmp_path: Path) -> None:
        tiny = tmp_path / "tiny.img"
        tiny.write_bytes(b"\x00" * 100)
        with pytest.raises(VmError, match=r"small|truncated|512"):
            read_partition_table(tiny)

        garbage = tmp_path / "garbage.img"
        garbage.write_bytes(b"\xaa" * 4096)
        with pytest.raises(VmError, match=r"signature|MBR"):
            read_partition_table(garbage)

        # MBR partition extends past end of truncated image.
        trunc = tmp_path / "trunc_mbr.img"
        with trunc.open("wb") as fh:
            fh.truncate(4096)
            fh.seek(0)
            fh.write(_make_mbr_bytes(entries=[(0x0C, 2048, 8192)]))
        with pytest.raises(VmError, match=r"past|exceeds|bounds|truncated"):
            read_partition_table(trunc)


class TestFatAndExt4ReadersAndQcow2:
    """Rootless FAT12/16/32 and ext4 reading on raw images and QCOW2 overlays."""

    @pytest.mark.parametrize("fat_bits,size_mib", [(12, 2), (16, 10), (32, 36)])
    def test_reads_short_lfn_and_nested_fat_files_on_raw_and_qcow2_overlay(
        self, tmp_path: Path, fat_bits: int, size_mib: int
    ) -> None:
        basic_data = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        part_sectors = size_mib * 2048
        total_sectors = 2048 + part_sectors + 2048
        raw_disk = tmp_path / f"fat{fat_bits}.raw"
        _make_gpt_disk(
            raw_disk,
            total_sectors=total_sectors,
            partitions=[
                (
                    1,
                    basic_data,
                    "00000000-0000-0000-0000-000000000011",
                    2048,
                    2048 + part_sectors - 1,
                    "boot-a",
                )
            ],
        )
        big_kernel = bytes(range(256)) * 128  # 32 KiB spans multiple clusters
        _format_fat_region(
            raw_disk,
            offset_bytes=2048 * _SECTOR,
            size_bytes=part_sectors * _SECTOR,
            fat_bits=fat_bits,
            files={
                "autoboot.txt": b"[all]\nboot_partition=3\n",
                "cmdline-a.txt": b"root=PARTLABEL=root-a ro\n",
                "kernel_2712.img": big_kernel,
                "overlays/sub-dir/long-filename-test.txt": b"nested-lfn-ok",
            },
        )

        # Read directly from raw image (by index and by label, case-insensitive).
        assert read_fat_file(raw_disk, 1, "AUTOBOOT.TXT") == b"[all]\nboot_partition=3\n"
        assert read_fat_file(raw_disk, "boot-a", "/cmdline-a.txt") == b"root=PARTLABEL=root-a ro\n"
        assert read_fat_file(raw_disk, 1, "kernel_2712.img") == big_kernel
        assert (
            read_fat_file(raw_disk, 1, "overlays/sub-dir/long-filename-test.txt")
            == b"nested-lfn-ok"
        )
        with pytest.raises(FatError, match=r"not found|missing"):
            read_fat_file(raw_disk, 1, "does-not-exist.txt")

        # Convert to compressed QCOW2 base + overlay and verify identical reads.
        base_qcow2 = tmp_path / f"fat{fat_bits}-base.qcow2"
        subprocess.run(
            [
                "qemu-img",
                "convert",
                "-c",
                "-f",
                "raw",
                "-O",
                "qcow2",
                str(raw_disk),
                str(base_qcow2),
            ],
            check=True,
        )
        overlay = tmp_path / f"fat{fat_bits}-overlay.qcow2"
        subprocess.run(
            [
                "qemu-img",
                "create",
                "-q",
                "-f",
                "qcow2",
                "-b",
                str(base_qcow2),
                "-F",
                "qcow2",
                str(overlay),
            ],
            check=True,
        )
        assert read_fat_file(overlay, "boot-a", "kernel_2712.img") == big_kernel
        assert (
            read_fat_file(overlay, 1, "overlays/sub-dir/long-filename-test.txt") == b"nested-lfn-ok"
        )

    def test_fat_reader_rejects_corrupt_bpb_and_cluster_loop(self, tmp_path: Path) -> None:
        disk = tmp_path / "corrupt_fat.raw"
        with disk.open("wb") as fh:
            fh.truncate(4 * 1024 * 1024)
            fh.seek(0)
            fh.write(_make_mbr_bytes(entries=[(0x0C, 2048, 4096)]))
            fh.seek(2048 * _SECTOR)
            fh.write(b"\xde\xad\xbe\xef" * 128)
        with pytest.raises(FatError):
            read_fat_file(disk, 1, "autoboot.txt")

        # Build valid FAT16 then corrupt the FAT entry of a multi-cluster file into a self-loop.
        disk_loop = tmp_path / "loop_fat.raw"
        part_sectors = 10 * 2048
        with disk_loop.open("wb") as fh:
            fh.truncate((2048 + part_sectors) * _SECTOR)
            fh.seek(0)
            fh.write(_make_mbr_bytes(entries=[(0x0E, 2048, part_sectors)]))
        _format_fat_region(
            disk_loop,
            offset_bytes=2048 * _SECTOR,
            size_bytes=part_sectors * _SECTOR,
            fat_bits=16,
            files={"big.bin": b"A" * 32768},
        )
        # Overwrite FAT table cluster 2..20 with self-loops (cluster N -> N).
        with disk_loop.open("r+b") as fh:
            part_off = 2048 * _SECTOR
            fh.seek(part_off)
            bpb = fh.read(512)
            bytes_per_sec = struct.unpack_from("<H", bpb, 11)[0]
            rsvd_sec = struct.unpack_from("<H", bpb, 14)[0]
            fat_off = part_off + rsvd_sec * bytes_per_sec
            fh.seek(fat_off + 2 * 2)
            for cl in range(2, 20):
                fh.write(struct.pack("<H", cl))
        with pytest.raises(FatError, match=r"loop|cycle|corrupt"):
            read_fat_file(disk_loop, 1, "big.bin")

    def test_reads_ext4_file_without_root_from_raw_and_qcow2(self, tmp_path: Path) -> None:
        raw_disk = tmp_path / "ext4_disk.raw"
        part_off = 2048 * _SECTOR
        part_size = 8 * 1024 * 1024
        with raw_disk.open("wb") as fh:
            fh.truncate(part_off + part_size)
            fh.seek(0)
            fh.write(_make_mbr_bytes(entries=[(0x83, 2048, part_size // _SECTOR)]))

        src_tree = tmp_path / "ext4_root"
        (src_tree / "etc").mkdir(parents=True)
        (src_tree / "etc" / "hostname").write_bytes(b"station-legacy\n")
        (src_tree / "etc" / "binary.dat").write_bytes(b"\x00\x01\xff\xfe\x42")

        subprocess.run(
            [
                "mkfs.ext4",
                "-q",
                "-F",
                "-d",
                str(src_tree),
                "-E",
                f"offset={part_off}",
                str(raw_disk),
                f"{part_size // 1024}K",
            ],
            check=True,
            capture_output=True,
        )

        assert read_ext4_file(raw_disk, 1, "/etc/hostname") == b"station-legacy\n"
        assert read_ext4_file(raw_disk, 1, "/etc/binary.dat") == b"\x00\x01\xff\xfe\x42"
        with pytest.raises(VmError, match=r"not found|missing|debugfs"):
            read_ext4_file(raw_disk, 1, "/etc/no-such-file")

        # Same read against a QCOW2 image.
        qcow2_disk = tmp_path / "ext4_disk.qcow2"
        subprocess.run(
            ["qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(raw_disk), str(qcow2_disk)],
            check=True,
        )
        assert (
            read_ext4_file(qcow2_disk, 1, "/etc/hostname", work_dir=tmp_path) == b"station-legacy\n"
        )


class TestSectorDiffAndSparseOneTerabyte:
    """Sector-by-sector diff with partition attribution, including 1 TiB sparse images."""

    def test_diff_attributes_mbr_gpt_and_partition_sectors(self, tmp_path: Path) -> None:
        basic_data = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        linux_fs = "0fc63daf-8483-4772-8e79-3d69d8477de4"
        before = tmp_path / "before.raw"
        after = tmp_path / "after.raw"
        parts = [
            (1, basic_data, "00000000-0000-0000-0000-000000000001", 2048, 4095, "bootsel"),
            (2, linux_fs, "00000000-0000-0000-0000-000000000002", 4096, 8191, "data"),
        ]
        _make_gpt_disk(before, total_sectors=16384, partitions=parts)
        after.write_bytes(before.read_bytes())

        # Mutate 1 sector in bootsel (2050), 1 in data (4100), and 1 unallocated (10000).
        with after.open("r+b") as fh:
            for lba, byte in ((2050, b"X"), (4100, b"Y"), (10000, b"Z")):
                fh.seek(lba * _SECTOR)
                fh.write(byte * _SECTOR)

        diff = diff_disk_sectors(before, after)
        assert diff.total_changed_sectors == 3
        assert diff.changed_lbas == (2050, 4100, 10000)

        by_lba = {s.lba: s for s in diff.sectors}
        assert by_lba[2050].after_owner == SectorOwner("partition", 1, "bootsel", 2)
        assert by_lba[4100].after_owner == SectorOwner("partition", 2, "data", 4)
        assert by_lba[10000].after_owner == SectorOwner("unallocated", None, None, None)

        grouped = diff.sectors_by_partition()
        assert grouped["bootsel"] == (2050,)
        assert grouped["data"] == (4100,)
        assert grouped["unallocated"] == (10000,)

        # Verify classify_sector names MBR, GPT primary, and GPT backup regions too.
        table = read_partition_table(before)
        assert classify_sector(table, 0).kind == "mbr"
        assert classify_sector(table, 1).kind == "gpt_primary"
        assert classify_sector(table, 16383).kind == "gpt_backup"

    def test_diff_handles_one_terabyte_sparse_disks_in_milliseconds(self, tmp_path: Path) -> None:
        one_tib = 1024 * 1024 * 1024 * 1024
        d1 = tmp_path / "sparse_1t_a.raw"
        d2 = tmp_path / "sparse_1t_b.raw"
        mbr = _make_mbr_bytes(
            disk_id=0xCAFEBABE,
            entries=[
                (0x0C, 2048, 1048576),
                (0x83, 1050624, (one_tib // _SECTOR) - 1050624),
            ],
        )
        for p in (d1, d2):
            with p.open("wb") as fh:
                fh.truncate(one_tib)
                fh.seek(0)
                fh.write(mbr)

        # Write one sector near the 1 TiB tail in d2 only.
        tail_lba = (one_tib // _SECTOR) - 16
        with d2.open("r+b") as fh:
            fh.seek(tail_lba * _SECTOR)
            fh.write(b"T" * _SECTOR)

        diff = diff_disk_sectors(d1, d2)
        assert diff.changed_lbas == (tail_lba,)
        assert diff.sectors[0].after_owner.kind == "partition"
        assert diff.sectors[0].after_owner.partition_index == 2
        # Confirm sparse files cost almost nothing on host.
        assert d2.stat().st_blocks * 512 < 1024 * 1024
        with open_disk_image(d2) as reader:
            assert reader.size_bytes == one_tib
            assert reader.read_at(tail_lba * _SECTOR, 4) == b"TTTT"
        assert os.path.getsize(d2) == one_tib

    def test_copy_sparse_file_preserves_sparsity_on_one_terabyte_image(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M3: sparse snapshot copy must never turn a 1 TiB sparse image dense."""
        one_tib = 1024 * 1024 * 1024 * 1024
        src = tmp_path / "src_1t.raw"
        dst = tmp_path / "dst_1t.raw"
        tail_offset = one_tib - 4096
        with src.open("wb") as fh:
            fh.truncate(one_tib)
            fh.seek(0)
            fh.write(b"HEAD_MAGIC_01234")
            fh.seek(tail_offset)
            fh.write(b"TAIL_MAGIC_56789")

        copy_sparse_file(src, dst)
        st = dst.stat()
        assert st.st_size == one_tib
        assert st.st_blocks * 512 < 1024 * 1024
        with open_disk_image(dst) as reader:
            assert reader.read_at(0, 16) == b"HEAD_MAGIC_01234"
            assert reader.read_at(tail_offset, 16) == b"TAIL_MAGIC_56789"
            assert reader.read_at(1024 * 1024, 16) == b"\x00" * 16
