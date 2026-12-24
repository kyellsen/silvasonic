"""Temporary pinning tests holding existing duplicates equal to ``silvasonic_layout``.

Per ADR-0057 §2.2 (step 1 of the order) and brief R5, ``deploy/convert/**``,
``scripts/build_image.py``, and ``packages/test-utils/**`` stay untouched while
the first station is converted with them.

**ND9 removes this file** once every duplicate has been folded to import from
``deploy/layout/silvasonic_layout/``.
"""

from __future__ import annotations

import importlib
import os
import stat
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
LAYOUT_ROOT = REPO_ROOT / "deploy" / "layout"
CONVERT_ROOT = REPO_ROOT / "deploy" / "convert"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
PERSISTENCE_TSV = REPO_ROOT / "deploy" / "image" / "persistence.tsv"

for _path in (LAYOUT_ROOT, CONVERT_ROOT, SCRIPTS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import build_image  # noqa: E402
from silvasonic.test_utils.station_vm import slot_rehearsal, trivial_slots  # noqa: E402
from silvasonic_layout import filesystems, persistence, table  # noqa: E402

MIB = 1024 * 1024


def _import_convert_gpt() -> Any:
    return importlib.import_module("_convert.gpt")


class TestPinningDuplicatesUntilND9:
    """Pin each legacy duplicate against ``silvasonic_layout``; ND9 removes this test."""

    def test_convert_gpt_matches_layout_for_first_station_geometry(self, tmp_path: Path) -> None:
        """Pin ``deploy/convert/_convert/gpt.py`` geometry; ND9 removes this test."""
        gpt = _import_convert_gpt()

        # Constants match exactly.
        assert gpt.GUID_BASIC_DATA == table.GUID_BASIC_DATA
        assert gpt.GUID_LINUX_FS == table.GUID_LINUX_FS
        assert gpt.BOOT_SLOT_SIZE_BYTES == table.BOOT_SLOT_SIZE_BYTES
        assert gpt.ROOT_SLOT_SIZE_BYTES == table.ROOT_SLOT_SIZE_BYTES
        assert gpt.ALIGNMENT_BYTES == table.ALIGNMENT_BYTES
        assert gpt.GPT_SIGNATURE == table.GPT_SIGNATURE
        assert gpt.GPT_REVISION == table.GPT_REVISION
        assert gpt.GPT_HEADER_SIZE == table.GPT_HEADER_SIZE
        assert gpt.GPT_ENTRY_COUNT == table.GPT_ENTRY_COUNT
        assert gpt.GPT_ENTRY_SIZE == table.GPT_ENTRY_SIZE

        # First station's 931.5 GiB NVMe geometry (p1 at 4 MiB, 512 MiB; p2 at 516 MiB).
        total_sectors = 1_953_525_168
        sector_size = 512
        p1_start = 8192
        p1_size = 1_048_576
        p2_start = 1_056_768

        old_layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * sector_size,
            sector_size=sector_size,
            p1_start=p1_start,
            p1_size=p1_size,
            p2_start=p2_start,
            fs_block_size=4096,
        )
        new_layout = table.compute_layout(
            total_sectors * sector_size,
            sector_size,
            bootsel_start_lba=p1_start,
            bootsel_size_bytes=p1_size * sector_size,
            data_start_lba=p2_start,
        )

        assert new_layout.total_sectors == old_layout.total_sectors
        assert new_layout.first_usable_lba == old_layout.first_usable_lba
        assert new_layout.last_usable_lba == old_layout.last_usable_lba
        assert len(new_layout.partitions) == len(old_layout.partitions) == 6

        for old_p, new_p in zip(old_layout.partitions, new_layout.partitions, strict=True):
            assert old_p.number == new_p.number
            assert old_p.label == new_p.label
            assert old_p.start_lba == new_p.start_lba
            assert old_p.size_sectors == new_p.size_sectors
            assert old_p.last_lba == new_p.last_lba
            if old_p.label == "data":
                # Documented R2a delta until ND9 folds gpt.py:
                # gpt.py still tags `data` with GUID_LINUX_FS; silvasonic_layout uses
                # GUID_BASIC_DATA so Pi 5 firmware numbers partitions 1..4 identically.
                assert old_p.type_guid == table.GUID_LINUX_FS
                assert new_p.type_guid == table.GUID_BASIC_DATA
            else:
                assert old_p.type_guid == new_p.type_guid

        # Wire-format interoperability: GPT written by silvasonic_layout parses under gpt.py.
        disk = tmp_path / "interop.img"
        disk_bytes = 64 * 10**9
        with disk.open("wb") as fh:
            fh.truncate(disk_bytes)
        fresh = table.compute_layout(disk_bytes, 512)
        ids = table.generate_gpt_identifiers()
        table.write_gpt(disk, fresh, ids)

        parsed_old = gpt.parse_disk_table(disk, sector_size=512)
        assert parsed_old.table_type == "gpt"
        assert parsed_old.gpt_disk_guid == ids.disk_guid
        assert [p.label for p in parsed_old.partitions] == [p.label for p in fresh.partitions]
        assert [p.start_lba for p in parsed_old.partitions] == [
            p.start_lba for p in fresh.partitions
        ]
        assert [p.size_sectors for p in parsed_old.partitions] == [
            p.size_sectors for p in fresh.partitions
        ]

    def test_build_image_sizes_and_accounts_match_layout(self) -> None:
        """Pin ``scripts/build_image.py`` slot sizes and fixed accounts; ND9 removes this test."""
        assert build_image.BOOT_PARTITION_BYTES == table.BOOT_SLOT_SIZE_BYTES
        assert build_image.ROOT_PARTITION_BYTES == table.ROOT_SLOT_SIZE_BYTES
        assert build_image.BOOT_PARTITION_SLOTS == table.BOOT_PARTITION_SLOTS
        assert dict(persistence.DEFAULT_ACCOUNTS.uids) == build_image.FIXED_UIDS
        assert dict(persistence.DEFAULT_ACCOUNTS.gids) == build_image.FIXED_GIDS

        # Image mkfs labels and flags match filesystems.py.
        assert filesystems.BOOT_LABEL == "BOOT"
        assert filesystems.ROOT_LABEL == "root"

    def test_slot_rehearsal_and_trivial_slots_match_layout(self) -> None:
        """Pin VM rig ``SlotDiskLayout`` and ``trivial_slots``; ND9 removes this test."""
        rig_layout = slot_rehearsal.SlotDiskLayout()
        rig_parts = rig_layout.partitions()
        fresh = table.compute_layout(64 * 10**9, 512)

        assert len(rig_parts) == len(fresh.partitions) == 6
        assert [num for num, _lbl, _sz, _guid in rig_parts] == [p.number for p in fresh.partitions]
        assert [lbl for _num, lbl, _sz, _guid in rig_parts] == [p.label for p in fresh.partitions]

        # Fixed slot sizes match ADR-0044 §5.2.
        assert rig_layout.bootsel_mib * MIB == table.BOOTSEL_SIZE_BYTES
        assert rig_layout.boot_mib * MIB == table.BOOT_SLOT_SIZE_BYTES
        assert rig_layout.root_mib * MIB == table.ROOT_SLOT_SIZE_BYTES
        assert rig_layout.partition_offsets_mib()["bootsel"][0] * MIB == table.BOOTSEL_START_BYTES

        # Type GUIDs match, except the documented R2a delta on `data` until ND9 folds the rig.
        for (_num, lbl, _sz, guid_str), new_p in zip(rig_parts, fresh.partitions, strict=True):
            if lbl == "data":
                assert uuid.UUID(guid_str) == table.GUID_LINUX_FS
                assert new_p.type_guid == table.GUID_BASIC_DATA
            else:
                assert uuid.UUID(guid_str) == new_p.type_guid

        # Fixed accounts and active persistence rows match.
        assert dict(persistence.DEFAULT_ACCOUNTS.uids) == slot_rehearsal.FIXED_UIDS
        assert dict(persistence.DEFAULT_ACCOUNTS.gids) == slot_rehearsal.FIXED_GIDS
        rows = persistence.load_persistence_table(PERSISTENCE_TSV)
        active_keys = {
            (r.kind, r.data_rel, r.target_path) for r in rows if r.kind not in {"image", "absent"}
        }
        assert active_keys == slot_rehearsal.KNOWN_PERSISTENCE_ROWS

        # trivial_slots.py shares partition numbers, labels, and 512 MiB boot sizes
        # (its root-a/root-b are intentionally 2560 MiB on the 8 GiB synthetic rehearsal disk).
        trivial = trivial_slots.build_ab_gpt_layout()
        assert [p.index for p in trivial] == [p.number for p in fresh.partitions]
        assert [p.label for p in trivial] == [p.label for p in fresh.partitions]
        assert trivial[0].size_mib == table.BOOTSEL_SIZE_BYTES // MIB
        assert trivial[2].size_mib == table.BOOT_SLOT_SIZE_BYTES // MIB
        assert trivial[3].size_mib == table.BOOT_SLOT_SIZE_BYTES // MIB
        assert trivial[4].size_mib == 2560  # known pre-existing delta vs 12 GiB
        assert trivial[5].size_mib == 2560

    def test_build_image_seed_data_partition_matches_stage_data_tree(self, tmp_path: Path) -> None:
        """Pin ``build_image.seed_data_partition`` tree against ``stage_data_tree``; ND9 removes."""
        legacy_dir = tmp_path / "legacy-data"
        new_dir = tmp_path / "layout-data"

        legacy_entries = build_image.load_persistence_table(PERSISTENCE_TSV)
        build_image.seed_data_partition(legacy_dir, legacy_entries, apply_chown=False)

        rows = persistence.load_persistence_table(PERSISTENCE_TSV)
        manifest = persistence.stage_data_tree(
            rows,
            persistence.DEFAULT_ACCOUNTS,
            target_dir=new_dir,
        )

        # Exact set of directories matches between legacy seed_data_partition and stage_data_tree.
        legacy_dirs = {
            p.relative_to(legacy_dir).as_posix() for p in legacy_dir.rglob("*") if p.is_dir()
        } | {""}
        new_dirs = {p.relative_to(new_dir).as_posix() for p in new_dir.rglob("*") if p.is_dir()} | {
            ""
        }
        by_path = manifest.by_path()
        assert legacy_dirs == new_dirs == set(by_path.keys())

        # Every explicit directory's mode matches between legacy seed_data_partition and manifest.
        # Known pre-existing delta between build_image.py and slot_rehearsal.py:
        # seed_data_partition creates intermediate `host/NetworkManager` via mkdir(parents=True)
        # without chmod, leaving it at (0o777 & ~umask), whereas slot_rehearsal.py and
        # silvasonic_layout pin intermediate directories to 0o755.
        cur_umask = os.umask(0)
        os.umask(cur_umask)
        for rel_path, spec in by_path.items():
            legacy_path = legacy_dir if not rel_path else legacy_dir / rel_path
            actual_mode = stat.S_IMODE(legacy_path.stat().st_mode)
            if rel_path == "host/NetworkManager":
                assert actual_mode == (0o777 & ~cur_umask)
                assert spec.mode == 0o755
            else:
                assert actual_mode == spec.mode, (
                    f"mode mismatch on {rel_path or '.'}: "
                    f"seed_data_partition={oct(actual_mode)} vs manifest={oct(spec.mode)}"
                )
