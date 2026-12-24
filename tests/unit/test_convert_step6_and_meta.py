"""Unit tests for AB4b metadata rules (R15, R16), slot bridge, and Step 6 (R1, R2, R17)."""

from __future__ import annotations

import hashlib
import importlib
import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm.audio import USB_MIC_UNIT

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
ADR_0044 = REPO_ROOT / "docs" / "adr" / "0044-rollout-and-updates.md"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _make_gpt_disk_and_state(
    tmp_path: Path,
    *,
    p1_files: dict[str, bytes] | None = None,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Create a real 6-partition GPT disk image, FAT32 p1, blank p3, and state through step 5."""
    common = _import_convert("_convert.common")
    gpt = _import_convert("_convert.gpt")

    tmp_path.mkdir(parents=True, exist_ok=True)
    disk_img = tmp_path / "disk.img"
    total_sectors = 200_000
    sector_size = 512
    p1_start = 2048
    p1_size = 20_480
    p2_start = 22_528
    with disk_img.open("wb") as fh:
        fh.truncate(total_sectors * sector_size)

    layout = gpt.compute_target_layout(
        disk_size_bytes=total_sectors * sector_size,
        sector_size=sector_size,
        p1_start=p1_start,
        p1_size=p1_size,
        p2_start=p2_start,
        fs_block_size=4096,
        boot_slot_bytes=4 * 1024 * 1024,
        root_slot_bytes=16 * 1024 * 1024,
        safety_margin_bytes=256 * 1024,
    )
    ids = gpt.generate_gpt_identifiers(6)
    gpt.write_gpt_in_order(disk_img, layout, ids)

    # Real FAT32 partition 1 (bootsel / today's boot)
    boot_p1 = tmp_path / "p1.vfat"
    with boot_p1.open("wb") as fh:
        fh.truncate(34 * 1024 * 1024)
    subprocess.run(
        ["mkfs.vfat", "-F", "32", "-i", "11223344", str(boot_p1)],
        check=True,
        capture_output=True,
    )
    boot_src_dir = tmp_path / "mnt_p1"
    boot_src_dir.mkdir(parents=True)
    files = p1_files or {
        "config.txt": b"[all]\narm_64bit=1\n",
        "cmdline.txt": b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555 rootwait\n",
        "kernel_2712.img": b"FAKEKERNEL" * 200,
        "overlays/sample.dtbo": b"DTBO" * 64,
    }
    for rel, content in files.items():
        p = boot_src_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    # Blank partition 3 image (boot-a, 34 MiB so mkfs.vfat -F 32 succeeds cleanly)
    boot_a_img = tmp_path / "p3_boot_a.img"
    with boot_a_img.open("wb") as fh:
        fh.truncate(34 * 1024 * 1024)

    # Synthetic sysfs showing kernel knows all 6 GPT partitions at exact LBA/size
    sys_block = tmp_path / "sys_block"
    disk_sys = sys_block / disk_img.name
    disk_sys.mkdir(parents=True)
    for part in layout.partitions:
        pdir = disk_sys / f"{disk_img.name}p{part.number}"
        pdir.mkdir(parents=True)
        (pdir / "partition").write_text(f"{part.number}\n", encoding="utf-8")
        (pdir / "start").write_text(f"{part.start_lba}\n", encoding="utf-8")
        (pdir / "size").write_text(f"{part.size_sectors}\n", encoding="utf-8")

    table = gpt.parse_disk_table(disk_img)
    state_dir = tmp_path / "state"
    state = common.new_initial_state(
        disk_fingerprint=common.fingerprint_from_table(
            disk_img,
            table,
            boot_fs_uuid="1122-3344",
            root_fs_uuid="11111111-2222-3333-4444-555555555555",
            root_block_size=4096,
            root_block_count=layout.new_fs_blocks,
        ),
        target_layout=layout.to_dict(),
        saved_sector0_path=str(state_dir / "saved_sector0.bin"),
        saved_sector0_sha256="0" * 64,
    )
    state["gpt_identifiers"] = ids.to_dict()
    state["copies"]["verified"] = True
    for s in range(6):
        state["steps"][str(s)] = {"status": "proven"}
    common.StateStore(state_dir).save(state)
    return disk_img, boot_p1, boot_a_img, boot_src_dir, sys_block, state_dir


def _write_dt(dt_root: Path, *, partition: int, tryboot: int = 0) -> None:
    base = dt_root / "chosen" / "bootloader"
    base.mkdir(parents=True, exist_ok=True)
    (base / "partition").write_bytes(struct.pack(">I", partition))
    (base / "tryboot").write_bytes(struct.pack(">I", tryboot))


class TestR15AndR16:
    """R15 (virtual USB mic unit naming) and R16 (ADR-0044 25.0 GiB correction)."""

    def test_r15_usb_mic_unit_not_named_silvasonic_prefix(self) -> None:
        assert not USB_MIC_UNIT.startswith("silvasonic-"), (
            f"virtual USB mic unit {USB_MIC_UNIT!r} must not match silvasonic-* "
            "(conversion steps stop silvasonic-*.service)"
        )
        assert USB_MIC_UNIT.endswith(".service")

    def test_r16_adr_0044_corrected_to_25_0_gib_and_derived_values(self) -> None:
        text = ADR_0044.read_text(encoding="utf-8")
        # §5.2 and §5.6 must state 25.0 GiB, not 25.5 GiB
        assert "25.5 GiB" not in text
        assert "25.0 GiB" in text
        # Recomputed 70% of 25.0 GiB = 17.5 GiB (not 18 GiB)
        assert "17.5 GiB" in text


class TestStep6RegistrationAndKernelCheck:
    """R1 & R2: Steps 6..12 registered, kernel partition table check, three-part step 6."""

    def test_r1_all_steps_0_to_12_registered(self) -> None:
        common = _import_convert("_convert.common")
        numbers = [s.number for s in common.STEP_REGISTRY]
        assert numbers == list(range(13))

    def test_r2_refuses_when_kernel_partition_list_missing_or_differs(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        disk_img, boot_p1, boot_a_img, boot_src_dir, sys_block, state_dir = (
            _make_gpt_disk_and_state(tmp_path)
        )
        pristine_boot_a = boot_a_img.read_bytes()

        # Remove partition 3 from kernel sysfs (simulates running step 6 before step 5 reboot)
        p3_sys = sys_block / disk_img.name / f"{disk_img.name}p3"
        (p3_sys / "start").unlink()
        (p3_sys / "size").unlink()
        (p3_sys / "partition").unlink()
        p3_sys.rmdir()

        boot_a_mnt = tmp_path / "mnt_boot_a"
        boot_a_mnt.mkdir()
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step6.run_step6_format(
                disk_path=disk_img,
                boot_part_path=boot_p1,
                boot_a_part_path=boot_a_img,
                state_dir=state_dir,
                boot_source_dir=boot_src_dir,
                boot_a_mount_dir=boot_a_mnt,
                sys_block_dir=sys_block,
                apply=True,
            )
        assert boot_a_img.read_bytes() == pristine_boot_a

        # Wrong start LBA in kernel sysfs -> also refused
        p3_sys.mkdir()
        (p3_sys / "partition").write_text("3\n", encoding="utf-8")
        (p3_sys / "start").write_text("999999\n", encoding="utf-8")
        (p3_sys / "size").write_text("8192\n", encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step6.run_step6_format(
                disk_path=disk_img,
                boot_part_path=boot_p1,
                boot_a_part_path=boot_a_img,
                state_dir=state_dir,
                boot_source_dir=boot_src_dir,
                boot_a_mount_dir=boot_a_mnt,
                sys_block_dir=sys_block,
                apply=True,
            )
        assert boot_a_img.read_bytes() == pristine_boot_a

    def test_r2_three_parts_dt_gate_switcher_writer_p1_unchanged_and_rollback(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        slot_bridge = _import_convert("_convert.slot_bridge")
        slot_autoboot = slot_bridge.load_slot_module("autoboot")

        disk_img, boot_p1, boot_a_img, boot_src_dir, sys_block, state_dir = (
            _make_gpt_disk_and_state(tmp_path)
        )
        p1_before_snapshot = {
            p.relative_to(boot_src_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in boot_src_dir.rglob("*")
            if p.is_file()
        }
        boot_a_mnt = tmp_path / "mnt_boot_a"
        boot_a_mnt.mkdir()

        # Preview writes nothing
        preview = step6.run_step6_format(
            disk_path=disk_img,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a_img,
            state_dir=state_dir,
            boot_source_dir=boot_src_dir,
            boot_a_mount_dir=boot_a_mnt,
            sys_block_dir=sys_block,
            apply=False,
        )
        assert preview["status"] == "dry_run"
        assert list(boot_a_mnt.iterdir()) == []

        # Part 1: format boot-a, copy today's boot files, compare file by file
        res_fmt = step6.run_step6_format(
            disk_path=disk_img,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a_img,
            state_dir=state_dir,
            boot_source_dir=boot_src_dir,
            boot_a_mount_dir=boot_a_mnt,
            sys_block_dir=sys_block,
            apply=True,
        )
        assert res_fmt["status"] == "formatted"
        assert res_fmt["files_verified"] == len(p1_before_snapshot)
        assert not (boot_src_dir / "autoboot.txt").exists()
        for rel, expected_sha in p1_before_snapshot.items():
            copied = boot_a_mnt / rel
            assert copied.is_file()
            assert hashlib.sha256(copied.read_bytes()).hexdigest() == expected_sha

        # Part 2: test-boot arms one-shot `reboot 3` without autoboot.txt
        reboot_calls: list[str] = []
        res_tb = step6.run_step6_test_boot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            reboot_fn=reboot_calls.append,
            apply=True,
        )
        assert res_tb["status"] == "test_boot_armed"
        assert reboot_calls == ["3"]
        assert not (boot_src_dir / "autoboot.txt").exists()

        # Part 3 gate: if DT reports partition 1 (reboot 3 ignored), autoboot MUST refuse!
        dt_root = tmp_path / "dt"
        _write_dt(dt_root, partition=1, tryboot=0)
        with pytest.raises(common.PreconditionError, match="partition 3"):
            step6.run_step6_autoboot(
                disk_path=disk_img,
                state_dir=state_dir,
                bootsel_mount_dir=boot_src_dir,
                dt_root=dt_root,
                apply=True,
            )
        assert not (boot_src_dir / "autoboot.txt").exists()

        # Now DT reports partition 3, tryboot=0 -> writes autoboot.txt via switcher's writer
        _write_dt(dt_root, partition=3, tryboot=0)
        res_ab = step6.run_step6_autoboot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            dt_root=dt_root,
            apply=True,
        )
        assert res_ab["status"] == "autoboot_written"
        assert slot_autoboot.inspect_autoboot_file(boot_src_dir / "autoboot.txt") == "valid_a"
        assert (boot_src_dir / "autoboot.txt").read_bytes() == slot_autoboot.AUTOBOOT_CONTENT_A

        # Every pre-existing file on partition 1 is completely unchanged
        p1_after_snapshot = {
            p.relative_to(boot_src_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in boot_src_dir.rglob("*")
            if p.is_file() and p.name != "autoboot.txt"
        }
        assert p1_after_snapshot == p1_before_snapshot

        # Plain reboot confirm: DT partition 3 + valid_a + new kernel boot_id -> step 6 proven
        res_cfm = step6.run_step6_confirm(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            dt_root=dt_root,
            boot_id="boot-after-plain-reboot",
            apply=True,
        )
        assert res_cfm["status"] == "proven"
        st = common.StateStore(state_dir).load()
        assert st["steps"]["6"]["status"] == "proven"

        # Step 6 rollback: deletes autoboot.txt, keeps all other files intact
        rb = step6.run_step6_rollback(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            apply=True,
        )
        assert rb["status"] == "rolled_back"
        assert not (boot_src_dir / "autoboot.txt").exists()
        p1_after_rb = {
            p.relative_to(boot_src_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in boot_src_dir.rglob("*")
            if p.is_file()
        }
        assert p1_after_rb == p1_before_snapshot

    def test_r17_step6_and_rollback_kill_sweep_resumes_cleanly(self, tmp_path: Path) -> None:
        """R17: Cutting off step 6 or step6-rollback at EVERY write point converges on re-run."""
        common = _import_convert("_convert.common")
        step6 = _import_convert("_convert.step6")
        slot_bridge = _import_convert("_convert.slot_bridge")
        slot_autoboot = slot_bridge.load_slot_module("autoboot")

        # Discover kill points for autoboot and rollback
        disk_img, boot_p1, boot_a_img, boot_src_dir, sys_block, state_dir = (
            _make_gpt_disk_and_state(tmp_path / "discover")
        )
        boot_a_mnt = tmp_path / "discover" / "mnt_boot_a"
        boot_a_mnt.mkdir()
        dt_root = tmp_path / "discover" / "dt"
        _write_dt(dt_root, partition=3, tryboot=0)

        step6.run_step6_format(
            disk_path=disk_img,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a_img,
            state_dir=state_dir,
            boot_source_dir=boot_src_dir,
            boot_a_mount_dir=boot_a_mnt,
            sys_block_dir=sys_block,
            apply=True,
        )
        step6.run_step6_test_boot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            reboot_fn=lambda _arg: None,
            apply=True,
        )
        ab_points: list[str] = []
        step6.run_step6_autoboot(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            dt_root=dt_root,
            apply=True,
            hook=ab_points.append,
        )
        assert len(ab_points) >= 4
        step6.run_step6_confirm(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            dt_root=dt_root,
            boot_id="boot-after-plain-reboot",
            apply=True,
        )
        rb_points: list[str] = []
        step6.run_step6_rollback(
            disk_path=disk_img,
            state_dir=state_dir,
            bootsel_mount_dir=boot_src_dir,
            apply=True,
            hook=rb_points.append,
        )
        assert len(rb_points) >= 3

        # Kill at every point of step6 autoboot -> re-run succeeds to same state
        for idx, pt in enumerate(ab_points):
            sub = tmp_path / f"ab_kill_{idx}"
            d, bp1, ba, bsrc, sb, sdir = _make_gpt_disk_and_state(sub)
            bmnt = sub / "mnt_boot_a"
            bmnt.mkdir()
            dt = sub / "dt"
            _write_dt(dt, partition=3, tryboot=0)
            step6.run_step6_format(
                disk_path=d,
                boot_part_path=bp1,
                boot_a_part_path=ba,
                state_dir=sdir,
                boot_source_dir=bsrc,
                boot_a_mount_dir=bmnt,
                sys_block_dir=sb,
                apply=True,
            )
            step6.run_step6_test_boot(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                reboot_fn=lambda _arg: None,
                apply=True,
            )

            def _kill(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step6.run_step6_autoboot(
                    disk_path=d,
                    state_dir=sdir,
                    bootsel_mount_dir=bsrc,
                    dt_root=dt,
                    apply=True,
                    hook=_kill(pt),
                )
            # Re-run cleanly completes!
            res = step6.run_step6_autoboot(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                dt_root=dt,
                apply=True,
            )
            assert res["status"] == "autoboot_written", pt
            assert slot_autoboot.inspect_autoboot_file(bsrc / "autoboot.txt") == "valid_a", pt

        # Kill at every point of step6 rollback -> re-run completes cleanly!
        for idx, pt in enumerate(rb_points):
            sub = tmp_path / f"rb_kill_{idx}"
            d, bp1, ba, bsrc, sb, sdir = _make_gpt_disk_and_state(sub)
            bmnt = sub / "mnt_boot_a"
            bmnt.mkdir()
            dt = sub / "dt"
            _write_dt(dt, partition=3, tryboot=0)
            step6.run_step6_format(
                disk_path=d,
                boot_part_path=bp1,
                boot_a_part_path=ba,
                state_dir=sdir,
                boot_source_dir=bsrc,
                boot_a_mount_dir=bmnt,
                sys_block_dir=sb,
                apply=True,
            )
            step6.run_step6_test_boot(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                reboot_fn=lambda _arg: None,
                apply=True,
            )
            step6.run_step6_autoboot(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                dt_root=dt,
                apply=True,
            )
            step6.run_step6_confirm(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                dt_root=dt,
                boot_id="boot-after-plain-reboot",
                apply=True,
            )

            def _kill_rb(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step6.run_step6_rollback(
                    disk_path=d,
                    state_dir=sdir,
                    bootsel_mount_dir=bsrc,
                    apply=True,
                    hook=_kill_rb(pt),
                )
            res = step6.run_step6_rollback(
                disk_path=d,
                state_dir=sdir,
                bootsel_mount_dir=bsrc,
                apply=True,
            )
            assert res["status"] == "rolled_back", pt
            assert not (bsrc / "autoboot.txt").exists(), pt
            st = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
            assert st["steps"]["6"]["status"] == "rolled_back", pt
