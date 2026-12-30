"""Unit tests for mass1 D3 blank/factory-formatted eligibility, size bounds, and R1 readers."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
for _p in (PROVISION_DIR, LAYOUT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


_DISK_64GB = 64 * 1000**3
_PART_OFFSET = 1 * 1024 * 1024  # 1 MiB (sector 2048)
_PART_SIZE_FAT32 = 64 * 1024 * 1024  # 64 MiB (fast to format on sparse file)


def _make_sparse(path: Path, size_bytes: int = _DISK_64GB) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _write_mbr(path: Path, entries: list[tuple[int, int, int]]) -> None:
    """Write up to 4 MBR partition entries ``(ptype, start_lba, size_sectors)`` at sector 0."""
    mbr = bytearray(512)
    for idx, (ptype, start_lba, size_sectors) in enumerate(entries):
        struct.pack_into(
            "<BBBBBBBBII",
            mbr,
            446 + idx * 16,
            0x00,
            0xFE,
            0xFF,
            0xFF,
            ptype,
            0xFE,
            0xFF,
            0xFF,
            start_lba,
            size_sectors,
        )
    mbr[510:512] = b"\x55\xaa"
    with path.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)


def _disk_info(
    path: Path,
    *,
    name: str = "sdb",
    size_bytes: int | None = None,
    tran: str = "usb",
    removable: bool = True,
    serial: str = "READER-001",
    by_path: str | None = "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0",
    children: tuple[Any, ...] = (),
    fstype: str = "",
    mountpoints: tuple[str, ...] = (),
    is_swap: bool = False,
) -> Any:
    from _provision import disks

    st = path.stat()
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=os.path.realpath(str(path)),
        size_bytes=size_bytes if size_bytes is not None else st.st_size,
        tran=tran,
        removable=removable,
        disk_type="disk",
        model="Test Card Reader",
        serial=serial,
        mountpoints=mountpoints,
        fstype=fstype,
        is_swap=is_swap,
        children=children,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
        by_path=by_path,
    )


def _make_fat_mbr_disk(
    path: Path,
    *,
    fat_bits: int = 32,
    size_bytes: int = _DISK_64GB,
    add_file: tuple[str, bytes] | None = None,
    add_dir: str | None = None,
) -> Path:
    from silvasonic_layout import filesystems

    _make_sparse(path, size_bytes)
    part_size = _PART_SIZE_FAT32
    spc = 1 if fat_bits == 32 else None
    cmd = filesystems.mkfs_vfat_args(
        path,
        label="FACTORY",
        fat_bits=fat_bits,
        sectors_per_cluster=spc,
        offset_bytes=_PART_OFFSET,
        size_bytes=part_size,
    )
    subprocess.run(cmd, check=True, capture_output=True)
    mtarget = filesystems.mcopy_target(path, offset_bytes=_PART_OFFSET)
    if add_file is not None:
        fname, content = add_file
        src = path.parent / f"src_{fname}"
        src.write_bytes(content)
        subprocess.run(["mcopy", "-i", mtarget, str(src), f"::/{fname}"], check=True)
    if add_dir is not None:
        subprocess.run(["mmd", "-i", mtarget, f"::/{add_dir}"], check=True)
    ptype = 0x0C if fat_bits == 32 else 0x06
    _write_mbr(path, [(ptype, _PART_OFFSET // 512, part_size // 512)])
    return path


def _make_exfat_mbr_disk(path: Path, *, inject_file_entry: bool = False) -> Path:
    """Create a 64 GB sparse disk with 1 MBR partition formatted with real ``mkfs.exfat``."""
    mkfs_exfat = shutil.which("mkfs.exfat")
    if mkfs_exfat is None:
        pytest.skip("mkfs.exfat not available on this host")

    _make_sparse(path, _DISK_64GB)
    part_img = path.parent / f"{path.stem}.exfat.part"
    part_size = 64 * 1024 * 1024
    with part_img.open("wb") as fh:
        fh.truncate(part_size)
    subprocess.run([mkfs_exfat, "-L", "FACTORY", str(part_img)], check=True, capture_output=True)

    if inject_file_entry:
        # Locate root directory cluster from VBR and inject a 0x85 file entry right after
        # the system metadata entries (0x81 bitmap, 0x82 up-case, 0x83 label).
        raw = bytearray(part_img.read_bytes())
        bps = 1 << raw[108]
        cluster_size = bps << raw[109]
        heap_off = struct.unpack_from("<I", raw, 88)[0] * bps
        root_cl = struct.unpack_from("<I", raw, 96)[0]
        root_off = heap_off + (root_cl - 2) * cluster_size
        placed = False
        for pos in range(root_off, root_off + cluster_size, 32):
            if raw[pos] == 0x00:
                raw[pos] = 0x85  # Active exFAT File directory entry
                placed = True
                break
        assert placed
        part_img.write_bytes(bytes(raw))

    # Copy formatted partition image into disk at 1 MiB offset (only non-zero chunks).
    with part_img.open("rb") as src, path.open("r+b") as dst:
        off = 0
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            if any(chunk):
                dst.seek(_PART_OFFSET + off)
                dst.write(chunk)
            off += len(chunk)
    part_img.unlink()
    _write_mbr(path, [(0x07, _PART_OFFSET // 512, part_size // 512)])
    return path


class TestBlankAndFactoryFormattedD3:
    """D3: blank or single empty FAT/exFAT partition accepted; everything else refused."""

    def test_accepts_all_zero_blank_and_all_ff_blank_disks(self, tmp_path: Path) -> None:
        from _provision import disks

        zero_disk = _make_sparse(tmp_path / "blank_zero.raw")
        d0 = _disk_info(zero_disk)
        p0 = disks.probe_existing_station_data(zero_disk)
        b0 = disks.probe_blank_or_factory_formatted(zero_disk, d0, p0)
        assert b0.status == "blank"
        assert b0.is_eligible is True
        assert disks.check_series_medium_eligibility(d0, b0, source="readers") is None

        ff_disk = _make_sparse(tmp_path / "blank_ff.raw")
        with ff_disk.open("r+b") as fh:
            fh.seek(0)
            fh.write(b"\xff" * 4096)
            fh.seek(1 * 1024 * 1024)
            fh.write(b"\xff" * 512)
            fh.seek(_DISK_64GB - 512)
            fh.write(b"\xff" * 512)
        dff = _disk_info(ff_disk)
        pff = disks.probe_existing_station_data(ff_disk)
        bff = disks.probe_blank_or_factory_formatted(ff_disk, dff, pff)
        assert bff.status == "blank"
        assert bff.is_eligible is True

    def test_accepts_empty_fat32_and_fat16_and_exfat_partitions(self, tmp_path: Path) -> None:
        from _provision import disks

        for name, disk_path, expected_status in (
            ("fat32", _make_fat_mbr_disk(tmp_path / "empty_fat32.raw", fat_bits=32), "empty_fat"),
            ("fat16", _make_fat_mbr_disk(tmp_path / "empty_fat16.raw", fat_bits=16), "empty_fat"),
            ("exfat", _make_exfat_mbr_disk(tmp_path / "empty_exfat.raw"), "empty_exfat"),
        ):
            d = _disk_info(disk_path, name=f"sd_{name}")
            sp = disks.probe_existing_station_data(disk_path)
            bp = disks.probe_blank_or_factory_formatted(disk_path, d, sp)
            assert bp.status == expected_status, f"{name}: {bp}"
            assert bp.is_eligible is True
            assert disks.check_series_medium_eligibility(d, bp, source="readers") is None

    def test_refuses_fat_with_file_or_subdir_and_exfat_with_file(self, tmp_path: Path) -> None:
        from _provision import disks

        fat_file = _make_fat_mbr_disk(
            tmp_path / "fat_file.raw", add_file=("NOTES.TXT", b"keep me\n")
        )
        d1 = _disk_info(fat_file)
        b1 = disks.probe_blank_or_factory_formatted(
            fat_file, d1, disks.probe_existing_station_data(fat_file)
        )
        assert b1.status == "not_blank"
        assert "files" in b1.reason.lower()
        assert disks.check_series_medium_eligibility(d1, b1, source="readers") is not None

        fat_dir = _make_fat_mbr_disk(tmp_path / "fat_dir.raw", add_dir="DCIM")
        d2 = _disk_info(fat_dir)
        b2 = disks.probe_blank_or_factory_formatted(
            fat_dir, d2, disks.probe_existing_station_data(fat_dir)
        )
        assert b2.status == "not_blank"
        assert "dcim" in b2.reason.lower()

        exfat_file = _make_exfat_mbr_disk(tmp_path / "exfat_file.raw", inject_file_entry=True)
        d3 = _disk_info(exfat_file)
        b3 = disks.probe_blank_or_factory_formatted(
            exfat_file, d3, disks.probe_existing_station_data(exfat_file)
        )
        assert b3.status == "not_blank"
        assert "exfat" in b3.reason.lower()

    def test_refuses_unreadable_fat_unreadable_exfat_and_multiple_partitions(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks

        # Corrupt FAT partition -> unreadable counts as not blank.
        corrupt_fat = _make_sparse(tmp_path / "corrupt_fat.raw")
        with corrupt_fat.open("r+b") as fh:
            fh.seek(_PART_OFFSET)
            fh.write(b"\xeb\x58\x90" + b"\x00" * 507 + b"\x55\xaa")
        _write_mbr(corrupt_fat, [(0x0C, _PART_OFFSET // 512, _PART_SIZE_FAT32 // 512)])
        df = _disk_info(corrupt_fat)
        bf = disks.probe_blank_or_factory_formatted(
            corrupt_fat, df, disks.probe_existing_station_data(corrupt_fat)
        )
        assert bf.status == "not_blank"
        assert not bf.is_eligible

        # Corrupt exFAT VBR (magic set, zero geometry).
        corrupt_exfat = _make_sparse(tmp_path / "corrupt_exfat.raw")
        with corrupt_exfat.open("r+b") as fh:
            fh.seek(_PART_OFFSET)
            fh.write(b"\xeb\x76\x90EXFAT   " + b"\x00" * 499 + b"\x55\xaa")
        _write_mbr(corrupt_exfat, [(0x07, _PART_OFFSET // 512, _PART_SIZE_FAT32 // 512)])
        de = _disk_info(corrupt_exfat)
        be = disks.probe_blank_or_factory_formatted(
            corrupt_exfat, de, disks.probe_existing_station_data(corrupt_exfat)
        )
        assert be.status == "not_blank"

        # Two MBR partitions -> refused.
        two_parts = _make_fat_mbr_disk(tmp_path / "two_parts.raw")
        _write_mbr(
            two_parts,
            [
                (0x0C, _PART_OFFSET // 512, _PART_SIZE_FAT32 // 512),
                (0x83, (_PART_OFFSET + _PART_SIZE_FAT32) // 512, _PART_SIZE_FAT32 // 512),
            ],
        )
        d2p = _disk_info(two_parts)
        b2p = disks.probe_blank_or_factory_formatted(
            two_parts, d2p, disks.probe_existing_station_data(two_parts)
        )
        assert b2p.status == "not_blank"
        assert "2 partitions" in b2p.reason

    def test_refuses_silvasonic_medium_and_interrupted_silvasonic_medium(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks
        from silvasonic_layout import filesystems, table

        # Complete Silvasonic 6-partition GPT disk.
        silv = _make_sparse(tmp_path / "silvasonic.raw")
        layout = table.compute_layout(_DISK_64GB)
        table.write_gpt(silv, layout, table.generate_gpt_identifiers())
        ds = _disk_info(silv)
        sp = disks.probe_existing_station_data(silv)
        bs = disks.probe_blank_or_factory_formatted(silv, ds, sp)
        assert bs.status == "not_blank"
        assert "silvasonic" in bs.reason.lower()

        # Interrupted Silvasonic write from step 2..5: sector 0 zeroed, BOOTSEL FAT32 at 1 MiB.
        interrupted = _make_sparse(tmp_path / "interrupted.raw")
        cmd = filesystems.bootsel_mkfs_args(
            interrupted,
            offset_bytes=table.BOOTSEL_START_BYTES,
            size_bytes=table.BOOTSEL_SIZE_BYTES,
        )
        subprocess.run(cmd, check=True, capture_output=True)
        di = _disk_info(interrupted)
        bi = disks.probe_blank_or_factory_formatted(
            interrupted, di, disks.probe_existing_station_data(interrupted)
        )
        assert bi.status == "not_blank"
        assert "interrupted" in bi.reason.lower() or "1 mib" in bi.reason.lower()

        # Single ext4 partition -> refused.
        ext4_disk = _make_sparse(tmp_path / "ext4_part.raw")
        _write_mbr(ext4_disk, [(0x83, _PART_OFFSET // 512, _PART_SIZE_FAT32 // 512)])
        dx = _disk_info(ext4_disk)
        bx = disks.probe_blank_or_factory_formatted(
            ext4_disk, dx, disks.probe_existing_station_data(ext4_disk)
        )
        assert bx.status == "not_blank"

    def test_size_bounds_and_transport_and_no_wipe_flag_on_write_many(self, tmp_path: Path) -> None:
        import provision
        from _provision import disks

        blank_ok = disks.BlankMediumProbe(status="blank", reason="blank")

        # 32 GB card -> too small.
        d32 = _disk_info(_make_sparse(tmp_path / "d32.raw", 1024), size_bytes=32 * 1000**3)
        reason_32 = disks.check_series_medium_eligibility(d32, blank_ok, source="readers")
        assert reason_32 is not None and "small" in reason_32.lower()

        # 64 GB nominal (59.6 GiB real) -> accepted.
        d64 = _disk_info(_make_sparse(tmp_path / "d64.raw", 1024), size_bytes=60 * 1000**3)
        assert disks.check_series_medium_eligibility(d64, blank_ok, source="readers") is None

        # 2 TB NVMe / SD -> accepted.
        d2t = _disk_info(_make_sparse(tmp_path / "d2t.raw", 1024), size_bytes=2 * 1000**4)
        assert disks.check_series_medium_eligibility(d2t, blank_ok, source="readers") is None

        # 4 TB drive -> too large.
        d4t = _disk_info(_make_sparse(tmp_path / "d4t.raw", 1024), size_bytes=4 * 1000**4)
        reason_4t = disks.check_series_medium_eligibility(d4t, blank_ok, source="readers")
        assert reason_4t is not None and "large" in reason_4t.lower()

        # External fixed USB hard drive (removable=False) -> refused for readers.
        d_hdd = _disk_info(
            _make_sparse(tmp_path / "hdd.raw", 1024),
            size_bytes=1 * 1000**4,
            tran="usb",
            removable=False,
        )
        reason_hdd = disks.check_series_medium_eligibility(d_hdd, blank_ok, source="readers")
        assert reason_hdd is not None and "removable" in reason_hdd.lower()

        # Internal NVMe -> refused for both readers and usb.
        d_nvme = _disk_info(
            _make_sparse(tmp_path / "nvme.raw", 1024),
            size_bytes=512 * 1000**3,
            tran="nvme",
            removable=False,
        )
        assert disks.check_series_medium_eligibility(d_nvme, blank_ok, source="readers") is not None
        assert disks.check_series_medium_eligibility(d_nvme, blank_ok, source="usb") is not None

        # D3: --wipe does not exist on write-many.
        parser = provision.build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["write-many", "batch.toml", "--wipe"])
        assert exc_info.value.code == 2


class TestReaderByPathMultiSlotR1:
    """R1: stable /dev/disk/by-path identification including LUNs on multi-slot readers."""

    def test_read_disk_by_path_map_distinguishes_luns_and_skips_partitions(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks

        dev_dir = tmp_path / "dev"
        dev_dir.mkdir()
        sdb = dev_dir / "sdb"
        sdc = dev_dir / "sdc"
        sdb1 = dev_dir / "sdb1"
        for f in (sdb, sdc, sdb1):
            f.write_bytes(b"")

        by_path = tmp_path / "by-path"
        by_path.mkdir()
        os.symlink(sdb, by_path / "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0")
        os.symlink(sdb1, by_path / "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0-part1")
        os.symlink(sdc, by_path / "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:1")

        mapping = disks.read_disk_by_path_map(by_path_dir=by_path)
        assert mapping[os.path.realpath(str(sdb))] == "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0"
        assert mapping[os.path.realpath(str(sdc))] == "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:1"
        assert os.path.realpath(str(sdb1)) not in mapping

    def test_unique_station_id_reserved_across_in_flight_names_r2(self, tmp_path: Path) -> None:
        from _provision import ledger

        lp = tmp_path / "batch.ledger.jsonl"
        cands = [("Alpha", "silvasonic-alpha"), ("Beta", "silvasonic-beta")]
        r1 = ledger.reserve_station_for_write(lp, batch_id="b1", candidates=cands)
        assert r1 is not None and r1.name == "Alpha"
        # Same PID, passing in_flight_names=("Alpha",) -> claims Beta instead!
        r2 = ledger.reserve_station_for_write(
            lp, batch_id="b1", candidates=cands, in_flight_names=(r1.name,)
        )
        assert r2 is not None and r2.name == "Beta"
        assert r1.station_id != r2.station_id
        uuid.UUID(r1.station_id)
        uuid.UUID(r2.station_id)
