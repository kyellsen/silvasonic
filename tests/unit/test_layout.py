"""Unit tests for ``deploy/layout/silvasonic_layout`` (ADR-0057 §2.2, §2.4, §2.5, package ND1).

Covers:
- R1: Package structure, stdlib-only imports, Python 3.12 compatibility, no CLI,
  no imports from ``deploy/convert``, ``scripts``, or ``silvasonic.*``.
- R2: ``compute_layout(disk_bytes, sector_size)`` for 64/128/256 GB cards and
  1 TB SSD, refusal below 16 GiB ``data`` or any sector size other than 512,
  and property tests across many disk sizes.
- R2a: ``data`` partition carries ``GUID_BASIC_DATA`` so Pi 5 firmware numbers
  partitions 1..4 identically to GPT numbers 1..4; ``firmware_partition_number``
  catches ``GUID_LINUX_FS`` on ``data``.
- R3: GPT encoding, parsing (primary + backup fallback + corruption rejection),
  and sector-0-last writing with a kill hook at every write; stopping before
  the last write leaves no table recognizable by ``parse_gpt`` or ``sfdisk``.
- Filesystems: ``mkfs.vfat`` and ``mke2fs`` parameters, offset targets, real-tool
  sparse-file check, and N-5 inode budget computation.
- R4: ``persistence.tsv`` parser and rootless ``stage_data_tree`` manifest with
  explicit row disposition and error on unknown kinds.
- R6: ``deploy/layout/README.md`` exists, <= 60 lines, with AS-IS / TO-BE labels.
"""

from __future__ import annotations

import ast
import json
import os
import random
import shutil
import struct
import subprocess
import sys
import uuid
import zlib
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
LAYOUT_ROOT = REPO_ROOT / "deploy" / "layout"
LAYOUT_PKG_DIR = LAYOUT_ROOT / "silvasonic_layout"
LAYOUT_README = LAYOUT_ROOT / "README.md"
PERSISTENCE_TSV = REPO_ROOT / "deploy" / "image" / "persistence.tsv"

if str(LAYOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(LAYOUT_ROOT))

from silvasonic.test_utils.station_vm.disk_io import read_fat_file  # noqa: E402
from silvasonic_layout import filesystems, persistence, table  # noqa: E402

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024


class _HookStop(BaseException):
    """Sentinel raised from a write hook to simulate abrupt power cut."""


def _make_blank_disk(path: Path, size_bytes: int, *, sentinel: bool = False) -> None:
    """Create a sparse zeroed disk image, optionally seeding interior sentinel bytes."""
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
        if sentinel:
            # Place deterministic bytes inside partition interiors, well outside GPT areas.
            fh.seek(2048 * 512)
            fh.write(b"BOOTSEL-INTERIOR" * 64)
            fh.seek(1_050_624 * 512)
            fh.write(b"DATA-INTERIOR!!!" * 64)


def _make_dos_mbr_disk(path: Path, size_bytes: int) -> None:
    """Create a sparse disk carrying a standard non-protective DOS MBR (type 0x0C)."""
    _make_blank_disk(path, size_bytes)
    mbr = bytearray(512)
    mbr[446:462] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 100_000
    )
    mbr[510:512] = b"\x55\xaa"
    with path.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)


def _fat32_cluster_count(disk_path: Path, offset_bytes: int) -> tuple[int, int]:
    """Read a FAT32 BPB at *offset_bytes* and return ``(sectors_per_cluster, cluster_count)``."""
    with disk_path.open("rb") as fh:
        fh.seek(offset_bytes)
        bpb = fh.read(512)
    assert len(bpb) == 512 and bpb[510:512] == b"\x55\xaa"
    sectors_per_cluster = bpb[13]
    reserved_sectors = struct.unpack_from("<H", bpb, 14)[0]
    num_fats = bpb[16]
    total_sectors_16 = struct.unpack_from("<H", bpb, 19)[0]
    total_sectors_32 = struct.unpack_from("<I", bpb, 32)[0]
    total_sectors = total_sectors_16 or total_sectors_32
    sectors_per_fat_16 = struct.unpack_from("<H", bpb, 22)[0]
    sectors_per_fat_32 = struct.unpack_from("<I", bpb, 36)[0]
    sectors_per_fat = sectors_per_fat_16 or sectors_per_fat_32
    data_sectors = total_sectors - reserved_sectors - (num_fats * sectors_per_fat)
    return sectors_per_cluster, data_sectors // sectors_per_cluster


def _write_raw_gpt_with_partitions(
    disk: Path,
    disk_bytes: int,
    partitions: tuple[table.PartitionSpec, ...],
) -> None:
    """Write a syntactically valid, CRC-correct GPT for arbitrary *partitions* (for L4 tests)."""
    _make_blank_disk(disk, disk_bytes)
    total_sectors = disk_bytes // 512
    ent_sectors = table.entry_array_sectors(512)
    fake_layout = table.DiskLayout(
        disk_bytes=disk_bytes,
        sector_size=512,
        total_sectors=total_sectors,
        entry_array_sectors=ent_sectors,
        first_usable_lba=2 + ent_sectors,
        last_usable_lba=total_sectors - 2 - ent_sectors,
        partitions=partitions,
    )
    ids = table.generate_gpt_identifiers(len(partitions))
    table.write_gpt(disk, fake_layout, ids)


# ---------------------------------------------------------------------------
# R1: Package boundary, stdlib-only, Python 3.12 compatibility, no CLI
# ---------------------------------------------------------------------------


class TestR1PackageBoundary:
    def test_required_modules_exist(self) -> None:
        expected = ("__init__.py", "table.py", "filesystems.py", "persistence.py")
        for filename in expected:
            assert (LAYOUT_PKG_DIR / filename).is_file(), f"missing {filename}"
        assert not (LAYOUT_PKG_DIR / "__main__.py").exists(), "package must have no CLI"

    def test_stdlib_only_py312_syntax_no_cli_no_forbidden_imports(self) -> None:
        py_files = sorted(LAYOUT_ROOT.rglob("*.py"))
        assert len(py_files) == 4
        allowed = sys.stdlib_module_names | {"silvasonic_layout"}
        forbidden_prefixes = ("_convert", "convert", "scripts", "build_image", "silvasonic")
        cli_modules = {"argparse", "optparse", "click", "typer"}

        for path in py_files:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path), feature_version=(3, 12))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        assert top not in cli_modules, f"{path}: CLI import {alias.name}"
                        assert top not in forbidden_prefixes, (
                            f"{path}: forbidden import {alias.name}"
                        )
                        assert top in allowed, f"{path}: non-stdlib import {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    assert top not in cli_modules, f"{path}: CLI import {node.module}"
                    assert top not in forbidden_prefixes, f"{path}: forbidden import {node.module}"
                    assert top in allowed, f"{path}: non-stdlib import {node.module}"
                elif isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
                    # Refuse `if __name__ == "__main__":` CLI entry points.
                    left = node.test.left
                    if isinstance(left, ast.Name) and left.id == "__name__":
                        pytest.fail(f"{path}: CLI __main__ guard is forbidden by R1")

    def test_importable_in_isolated_python_with_only_deploy_layout_on_path(self) -> None:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(LAYOUT_ROOT),
        }
        res = subprocess.run(
            [
                sys.executable,
                "-S",
                "-c",
                (
                    "import sys; "
                    f"sys.path.insert(0, {str(LAYOUT_ROOT)!r}); "
                    "import silvasonic_layout; "
                    "from silvasonic_layout import table, filesystems, persistence; "
                    "assert hasattr(table, 'compute_layout'); "
                    "assert hasattr(filesystems, 'bootsel_mkfs_args'); "
                    "assert hasattr(persistence, 'stage_data_tree')"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"isolated import failed: {res.stderr}"


# ---------------------------------------------------------------------------
# R2: Fresh layout arithmetic and property tests
# ---------------------------------------------------------------------------


class TestR2ComputeLayout:
    @pytest.mark.parametrize(
        ("label", "disk_bytes", "expected_data_gib_rounded"),
        [
            ("64 GB card", 64 * 10**9, 34.1),
            ("128 GB card", 128 * 10**9, 93.7),
            ("256 GB card", 256 * 10**9, 212.9),
            ("1 TB SSD", 1000 * 10**9, 905.8),
        ],
    )
    def test_nominal_media_sizes_match_adr_0057_table(
        self, label: str, disk_bytes: int, expected_data_gib_rounded: float
    ) -> None:
        layout = table.compute_layout(disk_bytes, 512)
        assert layout.sector_size == 512
        assert layout.disk_bytes == disk_bytes
        assert layout.total_sectors == disk_bytes // 512
        assert len(layout.partitions) == 6

        assert [p.number for p in layout.partitions] == [1, 2, 3, 4, 5, 6]
        assert [p.label for p in layout.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        # bootsel starts at 1 MiB (LBA 2048) and is 512 MiB
        bootsel = layout.partition_by_label("bootsel")
        assert bootsel.start_lba == 2048
        assert bootsel.size_sectors * 512 == 512 * MIB

        # Slot sizes match ADR-0044 §5.2
        assert layout.partition_by_label("boot-a").size_sectors * 512 == 512 * MIB
        assert layout.partition_by_label("boot-b").size_sectors * 512 == 512 * MIB
        assert layout.partition_by_label("root-a").size_sectors * 512 == 12 * GIB
        assert layout.partition_by_label("root-b").size_sectors * 512 == 12 * GIB

        # Data size matches ADR-0057 §2.4 table to 0.1 GiB
        data_part = layout.partition_by_label("data")
        data_gib = (data_part.size_sectors * 512) / GIB
        assert round(data_gib, 1) == expected_data_gib_rounded, f"{label}: got {data_gib:.3f} GiB"

    def test_32_gb_card_and_below_minimum_data_are_refused(self) -> None:
        with pytest.raises(ValueError, match="data"):
            table.compute_layout(32 * 10**9, 512)

        # Exact boundary: 1 MiB + 512 MiB (bootsel) + 16 GiB (min data) + 25 GiB (slots)
        # + 33 backup GPT sectors (32 entry sectors + 1 backup header sector).
        exact_min_bytes = (1 + 512 + 16 * 1024 + 25 * 1024) * MIB + 33 * 512
        ok = table.compute_layout(exact_min_bytes, 512)
        assert ok.partition_by_label("data").size_sectors * 512 == 16 * GIB

        # One sector below exact minimum forces end_excl down by 1 MiB -> data < 16 GiB
        with pytest.raises(ValueError, match="data"):
            table.compute_layout(exact_min_bytes - 512, 512)

        # Zero and negative disk sizes
        for bad_size in (0, -1, 512, 100 * MIB):
            with pytest.raises(ValueError):
                table.compute_layout(bad_size, 512)

    @pytest.mark.parametrize("bad_sector_size", [0, -512, 256, 511, 513, 1024, 2048, 4096, True])
    def test_refuses_any_sector_size_other_than_512(self, bad_sector_size: int) -> None:
        with pytest.raises(ValueError, match="512"):
            table.compute_layout(64 * 10**9, bad_sector_size)

    def test_property_many_disk_sizes_never_overlap_or_leave_usable_range(self) -> None:
        rng = random.Random(20261224)
        exact_min_bytes = (1 + 512 + 16 * 1024 + 25 * 1024) * MIB + 33 * 512

        # Deterministic mix: exact boundary, small increments, odd byte counts,
        # 3%-undersized real cards (N-10), up to 16 TiB.
        sizes: list[int] = [
            exact_min_bytes,
            exact_min_bytes + 1,
            exact_min_bytes + 511,
            exact_min_bytes + 512,
            exact_min_bytes + MIB - 512,
            exact_min_bytes + MIB,
            int(64 * 10**9 * 0.97),
            int(128 * 10**9 * 0.97),
            int(256 * 10**9 * 0.97),
            int(1000 * 10**9 * 0.97),
            64 * GIB,
            128 * GIB,
            256 * GIB,
            1024 * GIB,
            4 * 1024 * GIB,
            16 * 1024 * GIB,
        ]
        # 200 pseudo-random sizes across 42 GiB .. 8 TiB with arbitrary byte remainders
        for _ in range(200):
            sizes.append(rng.randint(exact_min_bytes, 8 * 1024 * GIB))

        for disk_bytes in sizes:
            layout = table.compute_layout(disk_bytes, 512)
            assert layout.first_usable_lba == 34
            assert layout.last_usable_lba == layout.total_sectors - 34
            assert layout.partitions[0].start_lba == 2048

            for part in layout.partitions:
                assert part.size_sectors > 0
                assert part.start_lba >= layout.first_usable_lba
                assert part.last_lba <= layout.last_usable_lba
                assert part.start_lba % 2048 == 0, f"unaligned start for {part.label}"

            # Strictly ordered, non-overlapping, contiguous across all 6 partitions
            for left, right in zip(layout.partitions, layout.partitions[1:], strict=False):
                assert left.last_lba < right.start_lba
                assert left.last_lba + 1 == right.start_lba

            # data meets minimum
            assert layout.partition_by_label("data").size_sectors * 512 >= table.MIN_DATA_SIZE_BYTES


# ---------------------------------------------------------------------------
# R2a: data uses GUID_BASIC_DATA & Pi 5 firmware partition numbering
# ---------------------------------------------------------------------------


class TestR2aFirmwarePartitionNumbering:
    def test_data_has_basic_data_guid_and_firmware_numbers_1_to_4_match_table(self) -> None:
        layout = table.compute_layout(64 * 10**9, 512)

        assert layout.partition_by_label("bootsel").type_guid == table.GUID_BASIC_DATA
        assert layout.partition_by_label("data").type_guid == table.GUID_BASIC_DATA
        assert layout.partition_by_label("boot-a").type_guid == table.GUID_BASIC_DATA
        assert layout.partition_by_label("boot-b").type_guid == table.GUID_BASIC_DATA
        assert layout.partition_by_label("root-a").type_guid == table.GUID_LINUX_FS
        assert layout.partition_by_label("root-b").type_guid == table.GUID_LINUX_FS

        for num in (1, 2, 3, 4):
            assert table.firmware_partition_number(layout.partitions, num) == num
        assert table.firmware_partition_number(layout.partitions, "bootsel") == 1
        assert table.firmware_partition_number(layout.partitions, "data") == 2
        assert table.firmware_partition_number(layout.partitions, "boot-a") == 3
        assert table.firmware_partition_number(layout.partitions, "boot-b") == 4
        assert table.firmware_partition_number(layout.partitions, 5) is None
        assert table.firmware_partition_number(layout.partitions, 6) is None
        assert table.firmware_partition_number(layout.partitions, "root-a") is None
        assert table.firmware_partition_number(layout.partitions, "root-b") is None

    def test_linux_fs_type_on_data_breaks_firmware_numbering_for_boot_slots(self) -> None:
        layout = table.compute_layout(64 * 10**9, 512)
        broken = tuple(
            replace(p, type_guid=table.GUID_LINUX_FS) if p.label == "data" else p
            for p in layout.partitions
        )

        # Firmware skips Linux-typed `data`, shifting boot-a to 2 and boot-b to 3.
        assert table.firmware_partition_number(broken, "bootsel") == 1
        assert table.firmware_partition_number(broken, "data") is None
        assert table.firmware_partition_number(broken, "boot-a") == 2
        assert table.firmware_partition_number(broken, "boot-b") == 3
        assert table.firmware_partition_number(broken, 3) != 3
        assert table.firmware_partition_number(broken, 4) != 4

    def test_firmware_partition_number_refuses_unknown_target(self) -> None:
        layout = table.compute_layout(64 * 10**9, 512)
        with pytest.raises(KeyError):
            table.firmware_partition_number(layout.partitions, "nonexistent")
        with pytest.raises(KeyError):
            table.firmware_partition_number(layout.partitions, 99)


# ---------------------------------------------------------------------------
# R3: GPT encoding, parsing, and sector-0-last writing with kill hooks
# ---------------------------------------------------------------------------


class TestR3GptEncodeParseWrite:
    def test_write_gpt_roundtrip_parse_and_sfdisk_json(self, tmp_path: Path) -> None:
        disk = tmp_path / "disk64.img"
        disk_bytes = 64 * 10**9
        _make_blank_disk(disk, disk_bytes, sentinel=True)

        layout = table.compute_layout(disk_bytes, 512)
        identifiers = table.GptIdentifiers(
            disk_guid=uuid.UUID("11111111-2222-4333-8444-555555555555"),
            partition_guids=tuple(
                uuid.UUID(f"aaaaaaaa-bbbb-4ccc-8ddd-{i:012d}") for i in range(1, 7)
            ),
        )

        seen_points: list[str] = []
        table.write_gpt(disk, layout, identifiers, hook=seen_points.append)

        # Sector 0 (protective MBR) must be written strictly last.
        assert seen_points == [
            "before_backup_entries",
            "after_backup_entries",
            "before_backup_header",
            "after_backup_header",
            "before_primary_entries",
            "after_primary_entries",
            "before_primary_header",
            "after_primary_header",
            "before_protective_mbr",
            "after_protective_mbr",
        ]

        # Sentinel bytes inside partitions were never touched.
        with disk.open("rb") as fh:
            fh.seek(2048 * 512)
            assert fh.read(16) == b"BOOTSEL-INTERIOR"
            fh.seek(1_050_624 * 512)
            assert fh.read(16) == b"DATA-INTERIOR!!!"

        parsed = table.parse_gpt(disk, sector_size=512)
        assert parsed.source == "primary"
        assert parsed.disk_guid == identifiers.disk_guid
        assert parsed.total_sectors == layout.total_sectors
        assert parsed.first_usable_lba == layout.first_usable_lba
        assert parsed.last_usable_lba == layout.last_usable_lba
        assert len(parsed.partitions) == 6
        for got, want, want_guid in zip(
            parsed.partitions, layout.partitions, identifiers.partition_guids, strict=True
        ):
            assert got.number == want.number
            assert got.label == want.label
            assert got.start_lba == want.start_lba
            assert got.size_sectors == want.size_sectors
            assert got.last_lba == want.last_lba
            assert got.type_guid == want.type_guid
            assert got.unique_guid == want_guid

        # Firmware numbering also holds on parsed partitions.
        for num in (1, 2, 3, 4):
            assert table.firmware_partition_number(parsed.partitions, num) == num

        sfdisk = shutil.which("sfdisk")
        if sfdisk is None:
            pytest.skip("sfdisk binary not installed in environment")

        res = subprocess.run([sfdisk, "--json", str(disk)], capture_output=True, text=True)
        assert res.returncode == 0, f"sfdisk --json failed: {res.stderr}"
        pt = json.loads(res.stdout)["partitiontable"]
        assert pt["label"] == "gpt"
        assert uuid.UUID(pt["id"]) == identifiers.disk_guid
        assert len(pt["partitions"]) == 6
        for sf_part, want, want_guid in zip(
            pt["partitions"], layout.partitions, identifiers.partition_guids, strict=True
        ):
            assert sf_part["start"] == want.start_lba
            assert sf_part["size"] == want.size_sectors
            assert sf_part["name"] == want.label
            assert uuid.UUID(sf_part["type"]) == want.type_guid
            assert uuid.UUID(sf_part["uuid"]) == want_guid

    @pytest.mark.parametrize("prior_state", ["blank", "old_gpt", "old_dos"])
    @pytest.mark.parametrize(
        "stop_point",
        [
            "before_backup_entries",
            "after_backup_entries",
            "before_backup_header",
            "after_backup_header",
            "before_primary_entries",
            "after_primary_entries",
            "before_primary_header",
            "after_primary_header",
            "before_protective_mbr",
        ],
    )
    def test_stop_before_last_write_leaves_no_table(
        self, tmp_path: Path, prior_state: str, stop_point: str
    ) -> None:
        disk = tmp_path / f"stopped-{prior_state}-{stop_point}.img"
        disk_bytes = 64 * 10**9
        layout = table.compute_layout(disk_bytes, 512)
        identifiers = table.generate_gpt_identifiers()

        if prior_state == "blank":
            _make_blank_disk(disk, disk_bytes)
        elif prior_state == "old_gpt":
            _make_blank_disk(disk, disk_bytes)
            table.write_gpt(disk, layout, table.generate_gpt_identifiers())
            table.clear_table(disk, sector_size=512)
        elif prior_state == "old_dos":
            _make_dos_mbr_disk(disk, disk_bytes)
            table.clear_table(disk, sector_size=512)
        else:
            pytest.fail(f"unexpected prior_state: {prior_state}")

        def killer(point: str) -> None:
            if point == stop_point:
                raise _HookStop(point)

        with pytest.raises(_HookStop):
            table.write_gpt(disk, layout, identifiers, hook=killer)

        # Own parser MUST find no table.
        with pytest.raises(table.TableParseError):
            table.parse_gpt(disk, sector_size=512)

        # sfdisk --json MUST find no table (skipped with explicit reason if sfdisk missing).
        sfdisk = shutil.which("sfdisk")
        if sfdisk is None:
            pytest.skip("sfdisk binary not installed in environment")
        res = subprocess.run([sfdisk, "--json", str(disk)], capture_output=True, text=True)
        assert res.returncode != 0, (
            f"sfdisk unexpectedly recognized a table on {prior_state} when stopped at "
            f"{stop_point}: {res.stdout}"
        )

    @pytest.mark.parametrize("prior_state", ["old_gpt", "old_dos"])
    def test_write_gpt_refuses_non_blank_sector0_without_clear_table(
        self, tmp_path: Path, prior_state: str
    ) -> None:
        """M1: write_gpt refuses any disk whose sector 0 is not blank until clear_table runs."""
        disk = tmp_path / f"reused-{prior_state}.img"
        disk_bytes = 64 * 10**9
        layout = table.compute_layout(disk_bytes, 512)
        if prior_state == "old_gpt":
            _make_blank_disk(disk, disk_bytes)
            table.write_gpt(disk, layout, table.generate_gpt_identifiers())
        else:
            _make_dos_mbr_disk(disk, disk_bytes)

        with pytest.raises(table.InvalidLayoutError, match="sector 0"):
            table.write_gpt(disk, layout, table.generate_gpt_identifiers())

    def test_clear_table_clears_sector0_first_behind_hooks(self, tmp_path: Path) -> None:
        """M1: clear_table zeros sector 0 first so any subsequent stop leaves no table."""
        disk = tmp_path / "clear-hooks.img"
        disk_bytes = 64 * 10**9
        layout = table.compute_layout(disk_bytes, 512)
        _make_blank_disk(disk, disk_bytes)
        table.write_gpt(disk, layout, table.generate_gpt_identifiers())

        seen: list[str] = []
        table.clear_table(disk, sector_size=512, hook=seen.append)
        assert seen[0] == "before_clear_sector0"
        assert seen[1] == "after_clear_sector0"
        assert "after_clear_backup_header" in seen

        with pytest.raises(table.TableParseError):
            table.parse_gpt(disk, sector_size=512)

        # Stopping right after clearing sector 0 already leaves no table.
        table.write_gpt(disk, layout, table.generate_gpt_identifiers())

        def stop_after_s0(point: str) -> None:
            if point == "after_clear_sector0":
                raise _HookStop(point)

        with pytest.raises(_HookStop):
            table.clear_table(disk, sector_size=512, hook=stop_after_s0)

        with pytest.raises(table.TableParseError):
            table.parse_gpt(disk, sector_size=512)
        sfdisk = shutil.which("sfdisk")
        if sfdisk is not None:
            res = subprocess.run([sfdisk, "--json", str(disk)], capture_output=True, text=True)
            assert res.returncode != 0

    def test_parse_gpt_rejects_overlapping_and_out_of_usable_range_entries(
        self, tmp_path: Path
    ) -> None:
        """L4: parse_gpt validates usable-range bounds and non-overlap even when CRCs pass."""
        disk_bytes = 64 * 10**9
        total_sectors = disk_bytes // 512
        last_usable = total_sectors - 34

        # Overlapping partitions with valid CRC32.
        overlap_disk = tmp_path / "overlap.img"
        _write_raw_gpt_with_partitions(
            overlap_disk,
            disk_bytes,
            (
                table.PartitionSpec(1, "p1", table.GUID_BASIC_DATA, 2048, 4096),
                table.PartitionSpec(2, "p2", table.GUID_BASIC_DATA, 4096, 4096),
            ),
        )
        with pytest.raises(table.TableParseError, match="overlap"):
            table.parse_gpt(overlap_disk, sector_size=512)

        # Partition extending past last_usable_lba with valid CRC32.
        past_end_disk = tmp_path / "past-end.img"
        _write_raw_gpt_with_partitions(
            past_end_disk,
            disk_bytes,
            (table.PartitionSpec(1, "p1", table.GUID_BASIC_DATA, last_usable - 10, 20),),
        )
        with pytest.raises(table.TableParseError, match="usable range"):
            table.parse_gpt(past_end_disk, sector_size=512)

        # Partition starting before first_usable_lba with valid CRC32.
        before_start_disk = tmp_path / "before-start.img"
        _write_raw_gpt_with_partitions(
            before_start_disk,
            disk_bytes,
            (table.PartitionSpec(1, "p1", table.GUID_BASIC_DATA, 10, 100),),
        )
        with pytest.raises(table.TableParseError, match="usable range"):
            table.parse_gpt(before_start_disk, sector_size=512)

    @pytest.mark.parametrize("entries_lba", [0, 2**62])
    def test_parse_gpt_falls_back_when_the_primary_names_entries_off_the_disk(
        self, tmp_path: Path, entries_lba: int
    ) -> None:
        disk = tmp_path / "far-entries.img"
        disk_bytes = 64 * 10**9
        _make_blank_disk(disk, disk_bytes)
        layout = table.compute_layout(disk_bytes, 512)
        table.write_gpt(disk, layout, table.generate_gpt_identifiers())

        # A header whose CRC is right and whose entry address is not on the disk.
        with disk.open("r+b") as fh:
            fh.seek(512)
            header = bytearray(fh.read(92))
            struct.pack_into("<Q", header, 72, entries_lba)
            struct.pack_into("<I", header, 16, 0)
            struct.pack_into("<I", header, 16, zlib.crc32(bytes(header)))
            fh.seek(512)
            fh.write(header)

        assert table.parse_gpt(disk, sector_size=512).source == "backup"

    def test_parse_gpt_falls_back_to_backup_when_primary_is_corrupted(self, tmp_path: Path) -> None:
        disk = tmp_path / "backup-fallback.img"
        disk_bytes = 64 * 10**9
        _make_blank_disk(disk, disk_bytes)
        layout = table.compute_layout(disk_bytes, 512)
        identifiers = table.generate_gpt_identifiers()
        table.write_gpt(disk, layout, identifiers)

        # Corrupt primary GPT header at LBA 1 -> must fall back to backup header.
        with disk.open("r+b") as fh:
            fh.seek(512)
            fh.write(b"\xff" * 16)

        parsed = table.parse_gpt(disk, sector_size=512)
        assert parsed.source == "backup"
        assert parsed.disk_guid == identifiers.disk_guid
        assert [p.label for p in parsed.partitions] == list(table.PARTITION_LABELS)

        # Corrupt backup GPT header too -> must fail.
        with disk.open("r+b") as fh:
            fh.seek((layout.total_sectors - 1) * 512)
            fh.write(b"\xff" * 16)

        with pytest.raises(table.TableParseError):
            table.parse_gpt(disk, sector_size=512)

    def test_parse_gpt_rejects_non_protective_mbr_and_bad_crc(self, tmp_path: Path) -> None:
        disk = tmp_path / "dos-mbr.img"
        disk_bytes = 64 * 10**9
        _make_blank_disk(disk, disk_bytes)

        # Write a standard DOS MBR (type 0x0C, not 0xEE).
        mbr = bytearray(512)
        mbr[446:462] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 100_000
        )
        mbr[510:512] = b"\x55\xaa"
        with disk.open("r+b") as fh:
            fh.seek(0)
            fh.write(mbr)

        with pytest.raises(table.TableParseError, match="protective"):
            table.parse_gpt(disk, sector_size=512)

        # Clear the DOS MBR before writing a valid GPT, then corrupt one byte in both entry arrays.
        table.clear_table(disk, sector_size=512)
        layout = table.compute_layout(disk_bytes, 512)
        identifiers = table.generate_gpt_identifiers()
        table.write_gpt(disk, layout, identifiers)
        with disk.open("r+b") as fh:
            for lba in (2, layout.total_sectors - 1 - layout.entry_array_sectors):
                fh.seek(lba * 512 + 60)
                orig = fh.read(1)
                fh.seek(lba * 512 + 60)
                fh.write(bytes([orig[0] ^ 0xFF]))

        with pytest.raises(table.TableParseError, match="CRC32"):
            table.parse_gpt(disk, sector_size=512)

    def test_encode_gpt_header_and_entries_crcs_are_valid(self) -> None:
        layout = table.compute_layout(64 * 10**9, 512)
        identifiers = table.generate_gpt_identifiers()
        encoded = table.encode_gpt(layout, identifiers)

        assert len(encoded.protective_mbr) == 512
        assert encoded.protective_mbr[510:512] == b"\x55\xaa"
        assert len(encoded.primary_header) == 512
        assert len(encoded.backup_header) == 512
        assert len(encoded.primary_entries) == 32 * 512
        assert encoded.primary_entries == encoded.backup_entries

        # Verify CRC32 in primary header matches
        hdr = bytearray(encoded.primary_header[:92])
        stored_crc = struct.unpack_from("<I", hdr, 16)[0]
        struct.pack_into("<I", hdr, 16, 0)
        assert (zlib.crc32(hdr) & 0xFFFFFFFF) == stored_crc


# ---------------------------------------------------------------------------
# Filesystems: mkfs.vfat / mke2fs arguments, offsets, and N-5 inode math
# ---------------------------------------------------------------------------


class TestFilesystems:
    def test_bootsel_and_boot_vfat_args(self) -> None:
        assert filesystems.BOOTSEL_LABEL == "BOOTSEL"
        assert filesystems.BOOT_LABEL == "BOOT"
        assert filesystems.boot_mkfs_args("/var/tmp/boot.img") == (
            "mkfs.vfat",
            "-F",
            "32",
            "-n",
            "BOOT",
            "/var/tmp/boot.img",
        )
        # Must include explicit cluster size (-s 8 for 512 MiB) so mkfs.vfat does not
        # pick 64 sectors/cluster from the whole disk size (H1).
        assert filesystems.bootsel_mkfs_args(
            "/dev/sdz",
            offset_bytes=1 * MIB,
            size_bytes=512 * MIB,
        ) == (
            "mkfs.vfat",
            "-F",
            "32",
            "-n",
            "BOOTSEL",
            "-s",
            "8",
            "--offset",
            "2048",
            "--mbr=n",
            "/dev/sdz",
            str(512 * 1024),
        )
        assert filesystems.mcopy_target("/dev/sdz", offset_bytes=1 * MIB) == f"/dev/sdz@@{1 * MIB}"

        # Offset without size must be refused (would format past partition end).
        with pytest.raises(ValueError, match="size_bytes"):
            filesystems.bootsel_mkfs_args("/dev/sdz", offset_bytes=1 * MIB)

    def test_data_and_root_mke2fs_args(self) -> None:
        assert filesystems.DATA_LABEL == "data"
        assert filesystems.ROOT_LABEL == "root"
        assert filesystems.DATA_RESERVED_BLOCKS_PERCENT == 0
        assert filesystems.DATA_BYTES_PER_INODE == 64 * 1024

        assert filesystems.mke2fs_root_args("/var/tmp/root.img", source_dir="/var/tmp/root") == (
            "mke2fs",
            "-t",
            "ext4",
            "-d",
            "/var/tmp/root",
            "-L",
            "root",
            "-m",
            "0",
            "-F",
            "/var/tmp/root.img",
        )
        data_args = filesystems.mke2fs_data_args(
            "/dev/sdz",
            source_dir="/stage",
            offset_bytes=513 * MIB,
            size_bytes=32 * GIB,
        )
        assert data_args == (
            "mke2fs",
            "-t",
            "ext4",
            "-L",
            "data",
            "-m",
            "0",
            "-i",
            "65536",
            "-b",
            "4096",
            "-E",
            f"offset={513 * MIB},root_owner=0:0",
            "-d",
            "/stage",
            "-F",
            "/dev/sdz",
            str((32 * GIB) // 4096),
        )
        assert (
            filesystems.ext4_offset_target("/dev/sdz", offset_bytes=513 * MIB)
            == f"/dev/sdz?offset={513 * MIB}"
        )

        # Offset without size must be refused.
        with pytest.raises(ValueError, match="size_bytes"):
            filesystems.mke2fs_data_args("/dev/sdz", offset_bytes=513 * MIB)

    def test_real_mkfs_and_e2fsck_at_offset_on_sparse_file(self, tmp_path: Path) -> None:
        for tool in ("mkfs.vfat", "mke2fs", "e2fsck"):
            if shutil.which(tool) is None:
                pytest.skip(f"{tool} binary not installed in environment")

        disk = tmp_path / "offset-fs.img"
        stage = tmp_path / "stage"
        stage.mkdir()
        (stage / "marker").write_text("ok\n", encoding="utf-8")
        _make_blank_disk(disk, 100 * MIB)

        vfat_cmd = filesystems.bootsel_mkfs_args(disk, offset_bytes=1 * MIB, size_bytes=36 * MIB)
        res_vfat = subprocess.run(vfat_cmd, capture_output=True, text=True, check=False)
        assert res_vfat.returncode == 0, res_vfat.stderr

        ext4_cmd = filesystems.mke2fs_data_args(
            disk,
            source_dir=stage,
            offset_bytes=37 * MIB,
            size_bytes=60 * MIB,
        )
        res_ext4 = subprocess.run(ext4_cmd, capture_output=True, text=True, check=False)
        assert res_ext4.returncode == 0, res_ext4.stderr

        fsck_target = filesystems.ext4_offset_target(disk, offset_bytes=37 * MIB)
        res_fsck = subprocess.run(
            ["e2fsck", "-fn", fsck_target], capture_output=True, text=True, check=False
        )
        assert res_fsck.returncode == 0, f"{res_fsck.stdout}\n{res_fsck.stderr}"
        # 60 MiB / 64 KiB = 960 inodes
        assert "/960 files" in res_fsck.stdout

    @pytest.mark.parametrize("disk_bytes", [64 * 10**9, 1000 * 10**9])
    def test_bootsel_at_offset_on_real_medium_sizes_is_valid_fat32_and_readable(
        self, tmp_path: Path, disk_bytes: int
    ) -> None:
        """H1: bootsel on 64 GB / 1 TB sparse disk has >= 65525 clusters and reads autoboot.txt."""
        for tool in ("mkfs.vfat", "mcopy"):
            if shutil.which(tool) is None:
                pytest.skip(f"{tool} binary not installed in environment")

        disk = tmp_path / f"medium-{disk_bytes}.img"
        _make_blank_disk(disk, disk_bytes)
        layout = table.compute_layout(disk_bytes, 512)
        bootsel = layout.partition_by_label("bootsel")

        cmd = filesystems.bootsel_mkfs_args(
            disk,
            offset_bytes=bootsel.offset_bytes(512),
            size_bytes=bootsel.size_bytes(512),
        )
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr

        spc, clusters = _fat32_cluster_count(disk, bootsel.offset_bytes(512))
        assert spc == 8
        assert clusters >= 65_525, f"invalid FAT32 cluster count: {clusters} (spc={spc})"

        # Write autoboot.txt via mcopy, write GPT, and read back with station_vm's spec FAT reader.
        ab_content = b"[all]\ntryboot_a_b=1\nboot_partition=3\n[tryboot]\nboot_partition=4\n"
        ab_src = tmp_path / "autoboot.txt"
        ab_src.write_bytes(ab_content)
        target = filesystems.mcopy_target(disk, offset_bytes=bootsel.offset_bytes(512))
        res_copy = subprocess.run(
            ["mcopy", "-i", target, str(ab_src), "::autoboot.txt"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_copy.returncode == 0, res_copy.stderr

        table.write_gpt(disk, layout, table.generate_gpt_identifiers())
        assert read_fat_file(disk, "bootsel", "autoboot.txt") == ab_content

    def test_n5_inode_budget_holds_for_10s_segments_across_all_media_sizes(self) -> None:
        # ADR-0057 §7 N-5: 10 s segments = 8,640 segments/day per stream.
        # Worst-case days at 90% Panic from ADR-0057 §2.4 (one 48 kHz mono holds
        # the most days, hence the most segments before Panic rotation).
        segments_per_day_1_stream = 86_400 // 10
        assert segments_per_day_1_stream == 8_640

        cases = [
            (64 * 10**9, 3.4),
            (128 * 10**9, 10.3),
            (256 * 10**9, 24.1),
            (1000 * 10**9, 104.4),
        ]
        for disk_bytes, panic_days in cases:
            layout = table.compute_layout(disk_bytes, 512)
            data_bytes = layout.partition_by_label("data").size_sectors * 512
            total_inodes = filesystems.estimate_data_inodes(data_bytes)
            needed_segment_inodes = int(panic_days * segments_per_day_1_stream)
            # At least 10x headroom for sidecars, clips, DB, journal, models, etc.
            assert total_inodes > needed_segment_inodes * 10


# ---------------------------------------------------------------------------
# R4: persistence.tsv parser and rootless stage_data_tree
# ---------------------------------------------------------------------------


class TestR4PersistenceAndStageDataTree:
    def test_stage_data_tree_from_repo_persistence_tsv_handles_every_row_without_root(
        self, tmp_path: Path
    ) -> None:
        rows = persistence.load_persistence_table(PERSISTENCE_TSV)
        assert len(rows) == 31

        stage_dir = tmp_path / "data-stage"
        manifest = persistence.stage_data_tree(
            rows,
            persistence.DEFAULT_ACCOUNTS,
            target_dir=stage_dir,
        )

        # Every row of persistence.tsv has an explicit disposition.
        assert len(manifest.decisions) == len(rows)
        for row, decision in zip(rows, manifest.decisions, strict=True):
            assert decision.adr_item == row.adr_item
            assert decision.kind == row.kind
            assert decision.data_rel == row.data_rel
        assert {(d.kind, d.action) for d in manifest.decisions} == {
            ("absent", "ignored_non_data"),
            ("bind", "mkdir"),
            ("config_path", "mkdir"),
            ("converted_unused", "skipped_unused"),
            ("data_only", "mkdir"),
            ("image", "ignored_non_data"),
            ("oneshot", "file_parent"),
            ("seeded", "file_parent"),
            ("volatile", "ignored_non_data"),
        }

        by_path = manifest.by_path()
        # Data root and key directories carry exact numeric owner, group, and mode.
        assert by_path[""] == persistence.DirectorySpec("", "root", "root", 0, 0, 0o755)
        assert by_path["silvasonic"] == persistence.DirectorySpec(
            "silvasonic", "silvasonic", "silvasonic", 450, 450, 0o755
        )
        assert by_path["update"] == persistence.DirectorySpec("update", "root", "root", 0, 0, 0o700)
        assert by_path["update-spool"] == persistence.DirectorySpec(
            "update-spool", "silvasonic-update-fetch", "silvasonic-update-fetch", 454, 454, 0o750
        )
        assert by_path["host/NetworkManager"] == persistence.DirectorySpec(
            "host/NetworkManager", "root", "root", 0, 0, 0o755
        )
        assert by_path["host/NetworkManager/system-connections"] == persistence.DirectorySpec(
            "host/NetworkManager/system-connections", "root", "root", 0, 0, 0o700
        )
        assert by_path["host/home/station"] == persistence.DirectorySpec(
            "host/home/station", "station", "station", 1000, 1000, 0o750
        )
        assert by_path["host/journal"] == persistence.DirectorySpec(
            "host/journal", "root", "systemd-journal", 0, 453, 0o2755
        )
        assert by_path["host/timesync"] == persistence.DirectorySpec(
            "host/timesync", "systemd-timesync", "systemd-timesync", 452, 452, 0o755
        )
        assert by_path["host/caddy"] == persistence.DirectorySpec(
            "host/caddy", "caddy", "caddy", 451, 451, 0o750
        )
        assert by_path["identity"] == persistence.DirectorySpec(
            "identity", "root", "root", 0, 0, 0o755
        )

        # File-based and unused rows MUST NOT be created as directories.
        for not_a_dir in ("host/machine-id", "host/hostname", "host/wifi-country", "host/timezone"):
            assert not_a_dir not in by_path
            assert not (stage_dir / not_a_dir).exists()

        # Materialized directory tree on disk matches manifest exactly.
        disk_dirs = {
            p.relative_to(stage_dir).as_posix() for p in stage_dir.rglob("*") if p.is_dir()
        } | {""}
        assert disk_dirs == set(by_path.keys())

    def test_stage_data_tree_pure_data_without_target_dir_and_custom_passwd_group(self) -> None:
        rows = persistence.load_persistence_table(PERSISTENCE_TSV)
        passwd = (
            "root:x:0:0:root:/root:/bin/bash\n"
            "silvasonic:x:901:901::/var/lib/silvasonic:/usr/sbin/nologin\n"
            "caddy:x:902:902::/var/lib/caddy:/usr/sbin/nologin\n"
            "systemd-timesync:x:903:903::/var/lib/systemd/timesync:/usr/sbin/nologin\n"
            "silvasonic-update-fetch:x:905:905::/data/update-spool:/usr/sbin/nologin\n"
            "station:x:1005:1005::/home/station:/bin/bash\n"
        )
        group = (
            "root:x:0:\n"
            "silvasonic:x:901:\n"
            "caddy:x:902:\n"
            "systemd-timesync:x:903:\n"
            "systemd-journal:x:904:\n"
            "silvasonic-update-fetch:x:905:\n"
            "station:x:1005:\n"
        )
        accounts = persistence.AccountMap.from_passwd_group(passwd, group)
        manifest = persistence.stage_data_tree(rows, accounts)
        by_path = manifest.by_path()
        assert by_path["silvasonic"].uid == 901
        assert by_path["silvasonic"].gid == 901
        assert by_path["host/journal"].uid == 0
        assert by_path["host/journal"].gid == 904
        assert by_path["host/home/station"].uid == 1005
        assert by_path["host/home/station"].gid == 1005

    def test_unknown_kind_is_an_error_in_parser_and_stager(self, tmp_path: Path) -> None:
        bad_tsv = tmp_path / "bad.tsv"
        bad_tsv.write_text(
            "adr_item\tkind\tdata_rel\ttarget_path\towner\tgroup\tmode\tmount_dep_units\tnotes\n"
            "Mystery state\tmagic_overlay\thost/mystery\t\troot\troot\t0755\t\tunknown kind\n",
            encoding="utf-8",
        )
        with pytest.raises(persistence.PersistenceError, match="magic_overlay"):
            persistence.load_persistence_table(bad_tsv)

        # Also refused when a caller constructs a PersistenceRow directly.
        bad_row = persistence.PersistenceRow(
            adr_item="Mystery state",
            kind="magic_overlay",
            data_rel="host/mystery",
            target_path="",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(persistence.PersistenceError, match="magic_overlay"):
            persistence.stage_data_tree((bad_row,), persistence.DEFAULT_ACCOUNTS)

    def test_refuses_missing_account_path_traversal_and_invalid_rows_by_name(self) -> None:
        # Unknown owner/group
        row_unknown_owner = persistence.PersistenceRow(
            adr_item="Custom dir",
            kind="data_only",
            data_rel="custom",
            target_path="",
            owner="ghost",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(persistence.PersistenceError, match="ghost"):
            persistence.stage_data_tree((row_unknown_owner,), persistence.DEFAULT_ACCOUNTS)

        # Path traversal
        row_traversal = persistence.PersistenceRow(
            adr_item="Escape dir",
            kind="data_only",
            data_rel="../escape",
            target_path="",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(persistence.PersistenceError, match="Escape dir"):
            persistence.stage_data_tree((row_traversal,), persistence.DEFAULT_ACCOUNTS)

        # Non-data kind carrying a data_rel
        row_bad_image = persistence.PersistenceRow(
            adr_item="Bad image row",
            kind="image",
            data_rel="host/should-not-exist",
            target_path="",
            owner="",
            group="",
            mode=None,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(persistence.PersistenceError, match="Bad image row"):
            persistence.stage_data_tree((row_bad_image,), persistence.DEFAULT_ACCOUNTS)

    @pytest.mark.parametrize("bad_rel", [".", "./", "./host", "host/./ssh", "host//ssh"])
    def test_refuses_dot_and_non_canonical_data_rel(self, tmp_path: Path, bad_rel: str) -> None:
        """L1: data_rel='.' or non-canonical dot/empty segments must be rejected."""
        row = persistence.PersistenceRow(
            adr_item="Dot path",
            kind="data_only",
            data_rel=bad_rel,
            target_path="",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        with pytest.raises(persistence.PersistenceError, match="Dot path"):
            persistence.stage_data_tree((row,), persistence.DEFAULT_ACCOUNTS)

        tsv = tmp_path / "dot.tsv"
        tsv.write_text(
            "adr_item\tkind\tdata_rel\ttarget_path\towner\tgroup\tmode\tmount_dep_units\tnotes\n"
            f"Dot path\tdata_only\t{bad_rel}\t\troot\troot\t0755\t\tbad\n",
            encoding="utf-8",
        )
        with pytest.raises(persistence.PersistenceError, match="Dot path"):
            persistence.load_persistence_table(tsv)

    def test_refuses_file_and_directory_collisions_and_modeless_file_rows(self) -> None:
        """L2: a path cannot be both a file and a directory, and file rows need a mode."""
        file_row = persistence.PersistenceRow(
            adr_item="File item",
            kind="oneshot",
            data_rel="host/conflict",
            target_path="",
            owner="root",
            group="root",
            mode=0o644,
            mount_dep_units=(),
            notes="",
        )
        same_dir_row = persistence.PersistenceRow(
            adr_item="Dir item",
            kind="data_only",
            data_rel="host/conflict",
            target_path="",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        sub_dir_row = persistence.PersistenceRow(
            adr_item="Subdir item",
            kind="data_only",
            data_rel="host/conflict/sub",
            target_path="",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=(),
            notes="",
        )
        # File then directory (same path), and reverse order.
        with pytest.raises(persistence.PersistenceError, match="Dir item"):
            persistence.stage_data_tree((file_row, same_dir_row), persistence.DEFAULT_ACCOUNTS)
        with pytest.raises(persistence.PersistenceError, match="File item"):
            persistence.stage_data_tree((same_dir_row, file_row), persistence.DEFAULT_ACCOUNTS)

        # File then subdirectory underneath it, and reverse order.
        with pytest.raises(persistence.PersistenceError, match="Subdir item"):
            persistence.stage_data_tree((file_row, sub_dir_row), persistence.DEFAULT_ACCOUNTS)
        with pytest.raises(persistence.PersistenceError, match="File item"):
            persistence.stage_data_tree((sub_dir_row, file_row), persistence.DEFAULT_ACCOUNTS)

        # oneshot / seeded without an octal mode must be refused by name.
        for kind, target in (("oneshot", ""), ("seeded", "/etc/machine-id")):
            modeless = persistence.PersistenceRow(
                adr_item=f"Modeless {kind}",
                kind=kind,
                data_rel="host/modeless",
                target_path=target,
                owner="root",
                group="root",
                mode=None,
                mount_dep_units=(),
                notes="",
            )
            with pytest.raises(persistence.PersistenceError, match=f"Modeless {kind}"):
                persistence.stage_data_tree((modeless,), persistence.DEFAULT_ACCOUNTS)

    def test_parser_error_reports_actual_file_line_number_after_comments(
        self, tmp_path: Path
    ) -> None:
        """L3: parser error messages must report the true 1-based line number in the file."""
        tsv = tmp_path / "commented.tsv"
        tsv.write_text(
            "# comment line 1\n"
            "# comment line 2\n"
            "# comment line 3\n"
            "\n"
            "adr_item\tkind\tdata_rel\ttarget_path\towner\tgroup\tmode\tmount_dep_units\tnotes\n"
            "Good row\tdata_only\tupdate\t\troot\troot\t0700\t\tok\n"
            "Bad row\tunknown_kind\thost/x\t\troot\troot\t0755\t\tbad\n",
            encoding="utf-8",
        )
        with pytest.raises(persistence.PersistenceError, match=r":7 \("):
            persistence.load_persistence_table(tsv)


# ---------------------------------------------------------------------------
# R6: deploy/layout/README.md
# ---------------------------------------------------------------------------


class TestR6Readme:
    def test_readme_exists_within_60_lines_and_has_required_sections(self) -> None:
        assert LAYOUT_README.is_file(), "deploy/layout/README.md must exist"
        lines = LAYOUT_README.read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 60, f"README.md has {len(lines)} lines (limit 60)"
        text = "\n".join(lines)
        assert "AS-IS" in text
        assert "TO-BE" in text
        assert "table.py" in text
        assert "filesystems.py" in text
        assert "persistence.py" in text
