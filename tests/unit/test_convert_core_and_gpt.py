"""Unit tests for conversion CLI core, state gating, block math, and Step 5 GPT."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
CONVERT_SCRIPT = CONVERT_DIR / "convert.py"


def _make_station_mbr_image(
    path: Path,
    *,
    total_sectors: int = 200_000,
    sector_size: int = 512,
    disk_id: int = 0xDEADBEEF,
    p1_start: int = 2048,
    p1_size: int = 20_480,
    p2_start: int = 22_528,
    fill_freed_sentinel: bool = True,
) -> bytes:
    """Create a synthetic disk image with a 2-partition station MBR and return sector 0."""
    p2_size = total_sectors - p2_start
    with path.open("wb") as fh:
        fh.truncate(total_sectors * sector_size)
        if fill_freed_sentinel:
            # Write deterministic non-zero bytes in the freed room & partition interiors
            # so any stray write outside table sectors is caught immediately.
            fh.seek(p1_start * sector_size)
            fh.write(b"BOOT" * 1024)
            fh.seek(p2_start * sector_size)
            fh.write(b"DATA" * 1024)
            mid_freed = (total_sectors - 10_000) * sector_size
            fh.seek(mid_freed)
            fh.write(b"FREE" * 1024)

    mbr = bytearray(sector_size)
    mbr[440:444] = struct.pack("<I", disk_id)
    mbr[446:462] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", p1_start, p1_size
    )
    mbr[462:478] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x83, b"\x00\x00\x00", p2_start, p2_size
    )
    mbr[510:512] = b"\x55\xaa"
    with path.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)
    return bytes(mbr)


def _sfdisk_json(disk_path: Path) -> dict[str, Any]:
    """Read partition table with ``sfdisk -J``; raise AssertionError on failure."""
    res = subprocess.run(
        ["sfdisk", "-J", str(disk_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"sfdisk failed ({res.returncode}): {res.stderr}"
    return json.loads(res.stdout)["partitiontable"]


def _import_convert_modules() -> tuple[Any, Any, Any, Any]:
    """Import convert CLI and core modules."""
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    convert = importlib.import_module("convert")
    common = importlib.import_module("_convert.common")
    gpt = importlib.import_module("_convert.gpt")
    step5 = importlib.import_module("_convert.step5")
    return convert, common, gpt, step5


class TestStdlibOnlyAndPython313Compat:
    """R1: Every module under deploy/convert/ uses Python stdlib only and Debian 13 syntax."""

    def test_convert_modules_use_stdlib_only(self) -> None:
        assert CONVERT_SCRIPT.is_file(), "deploy/convert/convert.py must exist"
        py_files = sorted(CONVERT_DIR.rglob("*.py"))
        assert len(py_files) >= 3
        stdlib = sys.stdlib_module_names | {"_convert", "convert"}
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            # Must parse cleanly as Python 3.13 (Debian 13's system Python, no PEP 758 syntax).
            tree = ast.parse(source, filename=str(path), feature_version=(3, 13))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        assert top in stdlib, f"{path}: non-stdlib import {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    assert top in stdlib, f"{path}: non-stdlib import {node.module}"


class TestBlockAndPartitionArithmetic:
    """R8 / §5.2: Shrink size in blocks matches §5.2 for real station counts and odd sizes."""

    def test_station_nvme_931_5_gib_exact_sector_count(self) -> None:
        _, _, gpt, _ = _import_convert_modules()
        # Real 1 TB / 931.5 GiB NVMe SSD: 1,953,525,168 sectors of 512 bytes
        # p1: 512 MiB starting at 8192 (4 MiB); p2 starts at 1,056,768 (516 MiB)
        total_sectors = 1_953_525_168
        sector_size = 512
        p1_start = 8192
        p1_size = 1_048_576  # 512 MiB
        p2_start = 1_056_768
        layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * sector_size,
            sector_size=sector_size,
            p1_start=p1_start,
            p1_size=p1_size,
            p2_start=p2_start,
            fs_block_size=4096,
        )
        assert len(layout.partitions) == 6
        labels = [p.label for p in layout.partitions]
        assert labels == ["bootsel", "data", "boot-a", "boot-b", "root-a", "root-b"]
        numbers = [p.number for p in layout.partitions]
        assert numbers == [1, 2, 3, 4, 5, 6]
        assert layout.partitions[0].type_guid == gpt.GUID_BASIC_DATA
        assert layout.partitions[1].type_guid == gpt.GUID_BASIC_DATA
        assert layout.partitions[2].type_guid == gpt.GUID_BASIC_DATA
        assert layout.partitions[3].type_guid == gpt.GUID_BASIC_DATA
        assert layout.partitions[4].type_guid == gpt.GUID_LINUX_FS
        assert layout.partitions[5].type_guid == gpt.GUID_LINUX_FS
        # Partitions 1 & 2 keep their exact start positions; partition 1 keeps its size
        assert layout.partitions[0].start_lba == p1_start
        assert layout.partitions[0].size_sectors == p1_size
        assert layout.partitions[1].start_lba == p2_start
        # Exact §5.2 slot sizes
        assert layout.partitions[2].size_sectors * sector_size == 512 * 1024 * 1024
        assert layout.partitions[3].size_sectors * sector_size == 512 * 1024 * 1024
        assert layout.partitions[4].size_sectors * sector_size == 12 * 1024 * 1024 * 1024
        assert layout.partitions[5].size_sectors * sector_size == 12 * 1024 * 1024 * 1024
        # Shrunk ext4 size in blocks is strictly below the end of partition 2
        p2_bytes = layout.partitions[1].size_sectors * sector_size
        # Exact §5.2 arithmetic: p6 ends at align_down(1953525135, 2048) = 1953523712;
        # 4 slots = 25 GiB = 52428800 sectors -> p3_start = 1901094912;
        # p2_size = 1901094912 - 1056768 = 1900038144 sectors = 972819529728 bytes;
        # minus 1 MiB safety margin -> exactly 237504512 blocks of 4096 bytes.
        assert layout.partitions[2].start_lba == 1_901_094_912
        assert layout.partitions[1].size_sectors == 1_900_038_144
        assert layout.new_fs_blocks == 237_504_512
        assert layout.new_fs_blocks * 4096 < p2_bytes
        assert (
            layout.partitions[1].start_lba * sector_size + layout.new_fs_blocks * 4096
            < layout.partitions[2].start_lba * sector_size
        )
        # Non-overlapping, ordered, within usable LBA range
        assert layout.partitions[0].start_lba >= layout.first_usable_lba
        assert layout.partitions[5].last_lba <= layout.last_usable_lba
        for prev, curr in zip(layout.partitions[:-1], layout.partitions[1:], strict=True):
            assert prev.last_lba < curr.start_lba

    @pytest.mark.parametrize(
        ("total_sectors", "sector_size", "p1_start", "p2_start", "fs_block_size"),
        [
            # Odd total sectors (prime-ish), standard 512 B sectors
            (1_953_525_169, 512, 8192, 1_056_768, 4096),
            (1_953_525_167, 512, 2048, 1_050_624, 4096),
            # 256 GB reference SD card
            (500_118_192, 512, 8192, 1_056_768, 4096),
            # Odd p2_start (not 4 KiB aligned)
            (120_000_003, 512, 2048, 1_050_625, 4096),
            # 1 KiB and 2 KiB ext4 block sizes
            (120_000_007, 512, 2048, 1_050_624, 1024),
            (120_000_007, 512, 2048, 1_050_624, 2048),
            # 4 KiB native disk sectors
            (25_000_001, 4096, 1024, 132_096, 4096),
        ],
    )
    def test_odd_disk_and_block_sizes(
        self,
        total_sectors: int,
        sector_size: int,
        p1_start: int,
        p2_start: int,
        fs_block_size: int,
    ) -> None:
        _, _, gpt, _ = _import_convert_modules()
        p1_size = (512 * 1024 * 1024) // sector_size
        layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * sector_size,
            sector_size=sector_size,
            p1_start=p1_start,
            p1_size=p1_size,
            p2_start=p2_start,
            fs_block_size=fs_block_size,
        )
        p2 = layout.partitions[1]
        p3 = layout.partitions[2]
        assert layout.new_fs_blocks > 0
        assert layout.new_fs_blocks * fs_block_size < p2.size_sectors * sector_size
        assert p2.last_lba + 1 == p3.start_lba
        assert layout.partitions[5].last_lba <= layout.last_usable_lba


class TestStep5GptAtomicOrderAndCase12Controls:
    """R10 & R11: Step 5 GPT write order, kill points, sfdisk agreement, and Case 12 controls."""

    def _seed_state_through_step4(
        self,
        state_dir: Path,
        disk_path: Path,
        saved_sector0: bytes,
        common: Any,
        gpt: Any,
    ) -> Any:
        store = common.StateStore(state_dir)
        table = gpt.parse_disk_table(disk_path)
        layout = gpt.compute_target_layout(
            disk_size_bytes=disk_path.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        sec0_file = state_dir / "saved_sector0.bin"
        sec0_file.parent.mkdir(parents=True, exist_ok=True)
        sec0_file.write_bytes(saved_sector0)
        state = common.new_initial_state(
            disk_fingerprint={
                "disk_size_bytes": disk_path.stat().st_size,
                "sector_size": 512,
                "table_type": "mbr",
                "mbr_disk_id": f"{table.mbr_disk_id:08x}",
                "partitions": [
                    {
                        "number": p.number,
                        "start_lba": p.start_lba,
                        "size_sectors": p.size_sectors,
                    }
                    for p in table.partitions
                ],
                "root_fs_uuid": "11111111-2222-3333-4444-555555555555",
                "boot_fs_uuid": "ABCD-1234",
                "root_block_size": 4096,
                "root_block_count": layout.new_fs_blocks,
            },
            target_layout=layout.to_dict(),
            saved_sector0_path=str(sec0_file),
            saved_sector0_sha256=hashlib.sha256(saved_sector0).hexdigest(),
        )
        state["copies"]["verified"] = True
        for s in range(5):
            state["steps"][str(s)] = {"status": "proven"}
        store.save(state)
        return store

    def test_step5_kill_after_every_write_and_nothing_outside_table_changes(
        self, tmp_path: Path
    ) -> None:
        _, common, gpt, step5 = _import_convert_modules()
        pristine_img = tmp_path / "pristine.img"
        saved_sec0 = _make_station_mbr_image(pristine_img)
        pristine_bytes = pristine_img.read_bytes()

        # First collect ALL kill points on a clean run
        run_img = tmp_path / "run_all.img"
        run_img.write_bytes(pristine_bytes)
        state_dir = tmp_path / "state_all"
        self._seed_state_through_step4(state_dir, run_img, saved_sec0, common, gpt)

        visited: list[str] = []
        res = step5.run_step5(
            disk_path=run_img,
            state_dir=state_dir,
            apply=True,
            hook=visited.append,
            live_fs_uuids=(
                "ABCD-1234",
                "11111111-2222-3333-4444-555555555555",
                4096,
                None,
            ),
        )
        assert res["status"] == "proven"
        assert len(visited) >= 10
        # Verify final GPT with BOTH our parser AND sfdisk
        parsed = gpt.parse_disk_table(run_img)
        sf = _sfdisk_json(run_img)
        assert parsed.table_type == "gpt"
        assert sf["label"] == "gpt"
        assert len(parsed.partitions) == 6
        assert len(sf["partitions"]) == 6
        assert [p.label for p in parsed.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        assert [p["name"] for p in sf["partitions"]] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        # Verify NOTHING outside table sectors (LBA 0..33 and LBA total-33..total-1) changed
        final_bytes = run_img.read_bytes()
        total_sectors = len(pristine_bytes) // 512
        middle_start = 34 * 512
        middle_end = (total_sectors - 33) * 512
        assert final_bytes[middle_start:middle_end] == pristine_bytes[middle_start:middle_end]

        # Random identifiers recorded once and reused on re-run / recovery
        saved_state = common.StateStore(state_dir).load()
        recorded_guids = saved_state["gpt_identifiers"]
        assert uuid.UUID(recorded_guids["disk_guid"]).version == 4
        assert parsed.gpt_disk_guid == uuid.UUID(recorded_guids["disk_guid"])

        # Now kill at EVERY single visited kill point (100% coverage, not a sample)
        for idx, kill_point in enumerate(visited):
            k_img = tmp_path / f"kill_{idx}.img"
            k_img.write_bytes(pristine_bytes)
            k_state = tmp_path / f"state_kill_{idx}"
            self._seed_state_through_step4(k_state, k_img, saved_sec0, common, gpt)

            def _make_hook(target: str) -> Any:
                def _hook(pt: str) -> None:
                    if pt == target:
                        raise common.SimulatedKillError(pt)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step5.run_step5(
                    disk_path=k_img,
                    state_dir=k_state,
                    apply=True,
                    hook=_make_hook(kill_point),
                    live_fs_uuids=(
                        "ABCD-1234",
                        "11111111-2222-3333-4444-555555555555",
                        4096,
                        None,
                    ),
                )

            # At EVERY kill point, BOTH our parser AND sfdisk see either the old MBR
            # or the new GPT, with partitions 1 and 2 at the exact same starts!
            t_own = gpt.parse_disk_table(k_img)
            t_sf = _sfdisk_json(k_img)
            assert t_own.table_type in ("mbr", "gpt")
            assert (t_sf["label"] == "dos" and t_own.table_type == "mbr") or (
                t_sf["label"] == "gpt" and t_own.table_type == "gpt"
            )
            assert t_own.partitions[0].start_lba == 2048
            assert t_own.partitions[0].size_sectors == 20_480
            assert t_own.partitions[1].start_lba == 22_528
            assert t_sf["partitions"][0]["start"] == 2048
            assert t_sf["partitions"][0]["size"] == 20_480
            assert t_sf["partitions"][1]["start"] == 22_528
            # Freed room untouched at every kill point too
            k_bytes = k_img.read_bytes()
            assert k_bytes[middle_start:middle_end] == pristine_bytes[middle_start:middle_end]

    def test_step5_data_type_corrects_a_disk_of_the_earlier_step5(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the type of partition 2 changes, a stop at each write leaves a readable GPT."""
        _, common, gpt, step5 = _import_convert_modules()
        img = tmp_path / "disk.img"
        sec0 = _make_station_mbr_image(img)
        state_dir = tmp_path / "state"
        store = self._seed_state_through_step4(state_dir, img, sec0, common, gpt)
        state = store.load()
        state["target_layout"]["partitions"][1]["type_guid"] = str(gpt.GUID_LINUX_FS)
        store.save(state)
        fs = ("ABCD-1234", "11111111-2222-3333-4444-555555555555", 4096, None)
        step5.run_step5(disk_path=img, state_dir=state_dir, apply=True, live_fs_uuids=fs)
        before = img.read_bytes()
        old = gpt.parse_disk_table(img)
        assert [gpt.firmware_partition_number(old, n) for n in range(1, 7)] == [
            1,
            None,
            2,
            3,
            None,
            None,
        ]

        assert step5.run_step5_data_type(disk_path=img, state_dir=state_dir)["changed"]
        assert img.read_bytes() == before

        real = gpt._pwrite_sync
        for allowed in (0, 1, 2):
            img.write_bytes(before)
            left = [allowed]

            def stop(fd: int, offset: int, data: bytes, left: list[int] = left) -> None:
                if not left[0]:
                    raise KeyboardInterrupt
                left[0] -= 1
                real(fd, offset, data)

            monkeypatch.setattr(gpt, "_pwrite_sync", stop)
            if allowed < 2:
                with pytest.raises(KeyboardInterrupt):
                    step5.run_step5_data_type(disk_path=img, state_dir=state_dir, apply=True)
                assert len(gpt.parse_disk_table(img).partitions) == 6
                monkeypatch.setattr(gpt, "_pwrite_sync", real)
            res = step5.run_step5_data_type(disk_path=img, state_dir=state_dir, apply=True)
            assert res["firmware_numbers"]["boot-a"] == 3
            assert res["firmware_numbers"]["boot-b"] == 4
            new = gpt.parse_disk_table(img)
            for o, n in zip(old.partitions, new.partitions, strict=True):
                assert (o.number, o.start_lba, o.size_sectors, o.label, o.unique_guid) == (
                    n.number,
                    n.start_lba,
                    n.size_sectors,
                    n.label,
                    n.unique_guid,
                )
            step5.verify_only_table_sectors_changed(before, img.read_bytes())
            again = step5.run_step5_data_type(disk_path=img, state_dir=state_dir, apply=True)
            assert not again["changed"]
            state = store.load()
            state["target_layout"]["partitions"][1]["type_guid"] = str(gpt.GUID_LINUX_FS)
            store.save(state)

    def test_step5_rollback_kill_after_every_write_and_case12_controls(
        self, tmp_path: Path
    ) -> None:
        _, common, gpt, step5 = _import_convert_modules()
        pristine_img = tmp_path / "pristine.img"
        saved_sec0 = _make_station_mbr_image(pristine_img)
        pristine_bytes = pristine_img.read_bytes()

        # First complete step 5 forward
        gpt_img = tmp_path / "gpt.img"
        gpt_img.write_bytes(pristine_bytes)
        state_dir = tmp_path / "state"
        self._seed_state_through_step4(state_dir, gpt_img, saved_sec0, common, gpt)
        step5.run_step5(
            disk_path=gpt_img,
            state_dir=state_dir,
            apply=True,
            live_fs_uuids=(
                "ABCD-1234",
                "11111111-2222-3333-4444-555555555555",
                4096,
                None,
            ),
        )
        gpt_bytes = gpt_img.read_bytes()
        gpt_state_bytes = (state_dir / "state.json").read_bytes()

        # Collect all rollback kill points
        rb_img = tmp_path / "rb_all.img"
        rb_img.write_bytes(gpt_bytes)
        rb_points: list[str] = []
        rb_res = step5.run_step5_rollback(
            disk_path=rb_img,
            state_dir=state_dir,
            apply=True,
            hook=rb_points.append,
        )
        assert rb_res["status"] == "rolled_back"
        assert len(rb_points) >= 10
        # After full rollback: exact byte-for-byte match to pristine MBR disk!
        assert rb_img.read_bytes() == pristine_bytes

        # Kill at EVERY rollback point: always valid GPT or valid MBR!
        for idx, kill_point in enumerate(rb_points):
            k_img = tmp_path / f"rb_kill_{idx}.img"
            k_img.write_bytes(gpt_bytes)
            k_state = tmp_path / f"rb_state_{idx}"
            k_state.mkdir(parents=True, exist_ok=True)
            (k_state / "state.json").write_bytes(gpt_state_bytes)
            (k_state / "saved_sector0.bin").write_bytes(saved_sec0)
            # Point saved_sector0_path to k_state
            st = json.loads(gpt_state_bytes.decode("utf-8"))
            st["saved_sector0_path"] = str(k_state / "saved_sector0.bin")
            (k_state / "state.json").write_text(json.dumps(st), encoding="utf-8")

            def _make_hook(target: str) -> Any:
                def _hook(pt: str) -> None:
                    if pt == target:
                        raise common.SimulatedKillError(pt)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step5.run_step5_rollback(
                    disk_path=k_img,
                    state_dir=k_state,
                    apply=True,
                    hook=_make_hook(kill_point),
                )
            t_own = gpt.parse_disk_table(k_img)
            t_sf = _sfdisk_json(k_img)
            assert (t_sf["label"] == "dos" and t_own.table_type == "mbr") or (
                t_sf["label"] == "gpt" and t_own.table_type == "gpt"
            )
            # And the way back is open: run again, it ends where the uninterrupted one does.
            if json.loads((k_state / "state.json").read_text())["steps"]["5"]["status"] == "proven":
                step5.run_step5_rollback(disk_path=k_img, state_dir=k_state, apply=True)
            left = json.loads((k_state / "state.json").read_text())
            assert left["steps"]["5"]["status"] == "rolled_back", kill_point
            assert left["disk_fingerprint"]["table_type"] == "mbr"
            assert k_img.read_bytes() == pristine_bytes, kill_point

        # Case 12 control A: saved sector 0 withheld -> rollback refuses before touching disk
        no_sec0_img = tmp_path / "no_sec0.img"
        no_sec0_img.write_bytes(gpt_bytes)
        no_sec0_state = tmp_path / "no_sec0_state"
        no_sec0_state.mkdir()
        st = json.loads(gpt_state_bytes.decode("utf-8"))
        st["saved_sector0_path"] = str(no_sec0_state / "missing.bin")
        (no_sec0_state / "state.json").write_text(json.dumps(st), encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="sector 0"):
            step5.run_step5_rollback(disk_path=no_sec0_img, state_dir=no_sec0_state, apply=True)
        assert no_sec0_img.read_bytes() == gpt_bytes

        # Verify real rollback writes sector 0 BEFORE clearing primary and backup GPT
        assert rb_points.index("step5_rollback.after_restore_mbr") < rb_points.index(
            "step5_rollback.before_clear_primary_header"
        )
        assert rb_points.index("step5_rollback.after_clear_primary_entries") < rb_points.index(
            "step5_rollback.before_clear_backup_entries"
        )
        # The backup header is the last trace: without it the tool knows that all is cleared.
        assert rb_points.index("step5_rollback.after_clear_backup_entries") < rb_points.index(
            "step5_rollback.before_clear_backup_header"
        )

        # Case 12 control B: executing the rollback steps in the WRONG order (clearing GPT
        # before restoring sector 0, killed before sector 0) leaves NEITHER MBR nor GPT!
        wrong_img = tmp_path / "wrong_order.img"
        wrong_img.write_bytes(gpt_bytes)
        total_sectors = len(gpt_bytes) // 512
        with wrong_img.open("r+b") as fh:
            # Reversed rollback: clear primary GPT and backup GPT first, then crash before LBA 0
            fh.seek(1 * 512)
            fh.write(b"\x00" * (33 * 512))
            fh.seek((total_sectors - 33) * 512)
            fh.write(b"\x00" * (33 * 512))
        with pytest.raises(gpt.TableParseError):
            gpt.parse_disk_table(wrong_img)
        sf_wrong = subprocess.run(
            ["sfdisk", "-J", str(wrong_img)], capture_output=True, text=True, check=False
        )
        # sfdisk either fails or sees only the empty 0xEE protective partition (no valid p1/p2)
        if sf_wrong.returncode == 0:
            pt = json.loads(sf_wrong.stdout)["partitiontable"]
            assert pt["label"] == "dos"
            assert [p["type"] for p in pt["partitions"]] == ["ee"]
        else:
            assert sf_wrong.returncode != 0

        # Case 12 control C: real verifier passes on clean write, fails on stray freed-room write
        tampered = bytearray(gpt_bytes)
        tampered[(total_sectors - 10_000) * 512] ^= 0xFF
        step5.verify_only_table_sectors_changed(pristine_bytes, gpt_bytes)
        with pytest.raises(common.ConvertError, match="outside partition table"):
            step5.verify_only_table_sectors_changed(pristine_bytes, bytes(tampered))


class TestCliGatingAndFingerprintDrift:
    """R1: Print-first without --apply, step gating, and fingerprint mismatch naming."""

    def test_status_and_step5_dry_run_and_gating(self, tmp_path: Path) -> None:
        convert, common, gpt, _ = _import_convert_modules()
        img = tmp_path / "disk.img"
        saved_sec0 = _make_station_mbr_image(img)
        pristine = img.read_bytes()
        state_dir = tmp_path / "state"

        # Without step 0 proven, status works and step5 refuses
        rc = convert.main(
            [
                "--allow-non-root",
                "--state-dir",
                str(state_dir),
                "--disk",
                str(img),
                "status",
            ]
        )
        assert rc == 0

        rc_refused = convert.main(
            [
                "--allow-non-root",
                "--state-dir",
                str(state_dir),
                "--disk",
                str(img),
                "step5",
            ]
        )
        assert rc_refused == common.EXIT_PRECONDITION
        assert img.read_bytes() == pristine

        # Seed through step 4, then run step5 WITHOUT --apply -> prints plan, writes nothing
        store = common.StateStore(state_dir)
        table = gpt.parse_disk_table(img)
        layout = gpt.compute_target_layout(
            disk_size_bytes=img.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        sec0_file = state_dir / "saved_sector0.bin"
        sec0_file.parent.mkdir(parents=True, exist_ok=True)
        sec0_file.write_bytes(saved_sec0)
        state = common.new_initial_state(
            disk_fingerprint={
                "disk_size_bytes": img.stat().st_size,
                "sector_size": 512,
                "table_type": "mbr",
                "mbr_disk_id": f"{table.mbr_disk_id:08x}",
                "partitions": [
                    {
                        "number": p.number,
                        "start_lba": p.start_lba,
                        "size_sectors": p.size_sectors,
                    }
                    for p in table.partitions
                ],
                "root_fs_uuid": "11111111-2222-3333-4444-555555555555",
                "boot_fs_uuid": "ABCD-1234",
                "root_block_size": 4096,
                "root_block_count": layout.new_fs_blocks,
            },
            target_layout=layout.to_dict(),
            saved_sector0_path=str(sec0_file),
            saved_sector0_sha256=hashlib.sha256(saved_sec0).hexdigest(),
        )
        state["copies"]["verified"] = True
        for s in range(5):
            state["steps"][str(s)] = {"status": "proven"}
        store.save(state)

        fake_root = tmp_path / "root"
        (fake_root / "proc").mkdir(parents=True)
        (fake_root / "proc/cmdline").write_text(
            "console=tty1 root=UUID=11111111-2222-3333-4444-555555555555 rootwait\n",
            encoding="utf-8",
        )
        rc_plan = convert.main(
            [
                "--allow-non-root",
                "--root",
                str(fake_root),
                "--state-dir",
                str(state_dir),
                "--disk",
                str(img),
                "step5",
            ]
        )
        assert rc_plan == 0
        assert img.read_bytes() == pristine  # Nothing written without --apply!

        # Fingerprint drift: change MBR disk ID on disk -> verify_disk_fingerprint names it!
        drifted_img = tmp_path / "drifted.img"
        _make_station_mbr_image(drifted_img, disk_id=0xCAFEBABE)
        live_fp = common.fingerprint_from_table(
            drifted_img,
            gpt.parse_disk_table(drifted_img),
            boot_fs_uuid="ABCD-1234",
            root_fs_uuid="99999999-2222-3333-4444-555555555555",
            root_block_size=4096,
            root_block_count=layout.new_fs_blocks,
        )
        with pytest.raises(common.FingerprintMismatchError) as exc_info:
            common.verify_disk_fingerprint(state, live_fp)
        msg = str(exc_info.value)
        assert "mbr_disk_id" in msg
        assert "deadbeef" in msg
        assert "cafebabe" in msg
        assert "root_fs_uuid" in msg

    def test_h2_step5_rollback_refuses_untouched_mbr_and_wrong_disk(self, tmp_path: Path) -> None:
        """H2: step5-rollback must refuse on an MBR disk or foreign disk without zeroing sectors."""
        _, common, gpt, step5 = _import_convert_modules()
        img = tmp_path / "untouched.img"
        saved_sec0 = _make_station_mbr_image(img)
        before_bytes = img.read_bytes()

        state_dir = tmp_path / "state"
        table = gpt.parse_disk_table(img)
        layout = gpt.compute_target_layout(
            disk_size_bytes=img.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        sec0_file = state_dir / "saved_sector0.bin"
        sec0_file.parent.mkdir(parents=True, exist_ok=True)
        sec0_file.write_bytes(saved_sec0)
        state = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(
                img, table, root_block_size=4096, root_block_count=layout.new_fs_blocks
            ),
            target_layout=layout.to_dict(),
            saved_sector0_path=str(sec0_file),
            saved_sector0_sha256=hashlib.sha256(saved_sec0).hexdigest(),
        )
        state["copies"]["verified"] = True
        for s in range(5):
            state["steps"][str(s)] = {"status": "proven"}
        common.StateStore(state_dir).save(state)

        # Untouched MBR disk (step 5 never ran): MUST refuse and leave 0 bytes changed!
        with pytest.raises(common.PreconditionError, match="GPT"):
            step5.run_step5_rollback(disk_path=img, state_dir=state_dir, apply=True)
        assert img.read_bytes() == before_bytes

        # Now run step 5 on img, then try step5-rollback against a DIFFERENT GPT disk!
        step5.run_step5(disk_path=img, state_dir=state_dir, apply=True)
        foreign_img = tmp_path / "foreign.img"
        _make_station_mbr_image(foreign_img, disk_id=0xCAFEBABE)
        foreign_ids = gpt.generate_gpt_identifiers(6)
        gpt.write_gpt_in_order(foreign_img, layout, foreign_ids)
        foreign_before = foreign_img.read_bytes()

        with pytest.raises(common.FingerprintMismatchError, match="gpt_disk_guid"):
            step5.run_step5_rollback(disk_path=foreign_img, state_dir=state_dir, apply=True)
        assert foreign_img.read_bytes() == foreign_before

    def test_h2_m3_step5_live_ext4_check_uuid_boot_check_resume_and_table_diff(
        self, tmp_path: Path
    ) -> None:
        """H2/M3/M5: step5 checks live ext4 size, /proc/cmdline UUID boot, resumes after kill."""
        _, common, gpt, step5 = _import_convert_modules()
        img = tmp_path / "disk.img"
        saved_sec0 = _make_station_mbr_image(img)
        before_bytes = img.read_bytes()

        # Real 64 MiB ext4 image (16384 blocks of 4096 B), larger than tiny target p2 (~39 MiB)!
        ext4_big = tmp_path / "big.ext4"
        with ext4_big.open("wb") as fh:
            fh.truncate(64 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_big)], check=True)
        ext4_mod = importlib.import_module("_convert.ext4")
        big_info = ext4_mod.inspect_ext4(ext4_big)

        table = gpt.parse_disk_table(img)
        layout = gpt.compute_target_layout(
            disk_size_bytes=img.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        assert big_info.block_count * 4096 > layout.partitions[1].size_sectors * 512

        state_dir = tmp_path / "state"
        sec0_file = state_dir / "saved_sector0.bin"
        sec0_file.parent.mkdir(parents=True, exist_ok=True)
        sec0_file.write_bytes(saved_sec0)
        state = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(
                img,
                table,
                boot_fs_uuid="ABCD-1234",
                root_fs_uuid=big_info.uuid,
                root_block_size=4096,
                root_block_count=layout.new_fs_blocks,
            ),
            target_layout=layout.to_dict(),
            saved_sector0_path=str(sec0_file),
            saved_sector0_sha256=hashlib.sha256(saved_sec0).hexdigest(),
        )
        state["copies"]["verified"] = True
        for s in range(5):
            state["steps"][str(s)] = {"status": "proven"}
        common.StateStore(state_dir).save(state)

        # H2: live ext4 grown past partition 2 end -> step 5 MUST refuse!
        with pytest.raises((common.PreconditionError, common.FingerprintMismatchError)):
            step5.run_step5(
                disk_path=img,
                root_part_path=ext4_big,
                state_dir=state_dir,
                apply=True,
            )
        assert img.read_bytes() == before_bytes

        # M3: /proc/cmdline still boots by PARTUUID (not rebooted onto UUID) -> MUST refuse!
        proc_cmdline_old = tmp_path / "cmdline_partuuid"
        proc_cmdline_old.write_text(
            "console=tty1 root=PARTUUID=deadbeef-02 rootwait\n", encoding="utf-8"
        )
        with pytest.raises(common.PreconditionError, match="UUID"):
            step5.run_step5(
                disk_path=img,
                state_dir=state_dir,
                proc_cmdline_path=proc_cmdline_old,
                apply=True,
            )
        assert img.read_bytes() == before_bytes

        # M3: /proc/cmdline boots by UUID -> succeeds; if killed right after protective MBR
        # (before state save), re-running step5 --apply resumes cleanly!
        proc_cmdline_ok = tmp_path / "cmdline_uuid"
        proc_cmdline_ok.write_text(
            f"console=tty1 root=UUID={big_info.uuid} rootwait\n", encoding="utf-8"
        )

        def _kill_after_mbr(pt: str) -> None:
            if pt == "step5.after_protective_mbr":
                raise common.SimulatedKillError(pt)

        with pytest.raises(common.SimulatedKillError):
            step5.run_step5(
                disk_path=img,
                state_dir=state_dir,
                proc_cmdline_path=proc_cmdline_ok,
                apply=True,
                hook=_kill_after_mbr,
            )
        # Re-running step5 --apply after protective MBR was written resumes cleanly!
        resumed = step5.run_step5(
            disk_path=img,
            state_dir=state_dir,
            proc_cmdline_path=proc_cmdline_ok,
            apply=True,
        )
        assert resumed["status"] == "proven"

        # M5 Case 12 control C: real verifier passes on clean write, fails on freed-room write
        after_bytes = img.read_bytes()
        step5.verify_only_table_sectors_changed(before_bytes, after_bytes, sector_size=512)
        tampered = bytearray(after_bytes)
        tampered[(200_000 - 10_000) * 512] ^= 0xFF
        with pytest.raises(common.ConvertError, match="outside partition table"):
            step5.verify_only_table_sectors_changed(before_bytes, bytes(tampered), sector_size=512)

    def test_r2_m4_disk_fingerprint_mismatch_refused_in_all_five_commands(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M4: step2, step2-rollback, step3 thin, step3-rollback, step4-rollback."""
        convert, common, gpt, _ = _import_convert_modules()
        ext4 = importlib.import_module("_convert.ext4")

        # Original station disk & foreign disk (different MBR ID + size)
        orig_disk = tmp_path / "orig.img"
        _make_station_mbr_image(orig_disk, total_sectors=200_000, disk_id=0x11223344)
        foreign_disk = tmp_path / "foreign.img"
        _make_station_mbr_image(foreign_disk, total_sectors=220_000, disk_id=0x55667788)

        ext4_img = tmp_path / "root.ext4"
        with ext4_img.open("wb") as fh:
            fh.truncate(32 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_img)], check=True)
        e_info = ext4.inspect_ext4(ext4_img)

        boot_img = tmp_path / "boot.vfat"
        with boot_img.open("wb") as fh:
            fh.truncate(33 * 1024 * 1024)
        subprocess.run(
            ["mkfs.vfat", "-F", "32", "-i", "ABCD1234", str(boot_img)],
            check=True,
            capture_output=True,
        )

        root = tmp_path / "root"
        (root / "etc").mkdir(parents=True)
        (root / "var/lib/silvasonic/recorder").mkdir(parents=True)
        (root / "var/lib/silvasonic/database").mkdir(parents=True)
        (root / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "silvasonic:x:996:996::/var/lib/silvasonic:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        (root / "etc/group").write_text("root:x:0:\nsilvasonic:x:996:\n", encoding="utf-8")
        (root / "etc/fstab").write_text("UUID=ABCD-1234 /boot/firmware vfat defaults 0 2\n")

        table = gpt.parse_disk_table(orig_disk)
        layout = gpt.compute_target_layout(
            disk_size_bytes=orig_disk.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=e_info.block_size,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        state_dir = tmp_path / "state"
        state = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(
                orig_disk,
                table,
                boot_fs_uuid="ABCD-1234",
                root_fs_uuid=e_info.uuid,
                root_block_size=e_info.block_size,
                root_block_count=e_info.block_count,
            ),
            target_layout=layout.to_dict(),
            station_user={"name": "silvasonic", "uid": 996, "gid": 996},
        )
        state["copies"]["verified"] = True
        for n in ("0", "1", "2", "3", "4"):
            state["steps"][n] = {"status": "proven"}
        state["step4_backups"] = {
            "boot/firmware/cmdline.txt": "root=PARTUUID=11223344-02 rootwait\n",
            "etc/fstab": "PARTUUID=11223344-01 /boot/firmware vfat defaults 0 2\n",
        }
        common.StateStore(state_dir).save(state)

        base_flags = [
            "--allow-non-root",
            "--root",
            str(root),
            "--disk",
            str(foreign_disk),
            "--boot-part",
            str(boot_img),
            "--root-part",
            str(ext4_img),
            "--state-dir",
            str(state_dir),
        ]
        # Every single one of the five commands MUST refuse with EXIT_FINGERPRINT_MISMATCH (5)!
        # Set proven steps up to each command's valid stage so H1's later-step rollback gate
        # passes and the live disk fingerprint check is what refuses the foreign disk.
        for max_proven, sub_argv in (
            (2, ["step2"]),
            (2, ["step2-rollback"]),
            (3, ["step3", "--phase", "thin"]),
            (3, ["step3-rollback"]),
            (4, ["step4-rollback"]),
        ):
            state["steps"] = {str(i): {"status": "proven"} for i in range(max_proven + 1)}
            common.StateStore(state_dir).save(state)
            rc = convert.main([*base_flags, *sub_argv])
            assert rc == common.EXIT_FINGERPRINT_MISMATCH, (
                f"{sub_argv} returned rc={rc}, expected EXIT_FINGERPRINT_MISMATCH (5)"
            )
