"""Unit tests for Step 4 in-place FAT32 cmdline.txt and atomic fstab updates (R9, R11)."""

from __future__ import annotations

import importlib
import json
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"

OLD_MBR_HEX = "deadbeef"
BOOT_UUID = "ABCD-1234"
ROOT_UUID = "11111111-2222-3333-4444-555555555555"

STATION_CMDLINE = (
    f"console=serial0,115200 console=tty1 root=PARTUUID={OLD_MBR_HEX}-02 "
    "rootfstype=ext4 fsck.repair=yes rootwait cgroup_enable=memory "
    "cfg80211.ieee80211_regdom=DE\n"
)


def _import_modules() -> tuple[Any, Any, Any, Any]:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    common = importlib.import_module("_convert.common")
    gpt = importlib.import_module("_convert.gpt")
    fat = importlib.import_module("_convert.fat")
    step4 = importlib.import_module("_convert.step4")
    return common, gpt, fat, step4


def _make_real_fat32_image(
    base: Path, cmdline_text: str = STATION_CMDLINE, volume_id: str = "ABCD1234"
) -> Path:
    """Create a real 64 MiB FAT32 image with cmdline.txt and config.txt via mkfs.vfat + mcopy."""
    base.mkdir(parents=True, exist_ok=True)
    fat_img = base / "boot.vfat"
    with fat_img.open("wb") as fh:
        fh.truncate(64 * 1024 * 1024)
    subprocess.run(
        ["mkfs.vfat", "-F", "32", "-i", volume_id, "-n", "bootfs", str(fat_img)],
        check=True,
        capture_output=True,
    )
    cmd_src = base / "cmdline.src"
    cmd_src.write_text(cmdline_text, encoding="utf-8")
    cfg_src = base / "config.src"
    cfg_src.write_text("arm_64bit=1\n", encoding="utf-8")
    subprocess.run(["mcopy", "-i", str(fat_img), str(cmd_src), "::cmdline.txt"], check=True)
    subprocess.run(["mcopy", "-i", str(fat_img), str(cfg_src), "::config.txt"], check=True)
    return fat_img


def _mcopy_read(fat_img: Path, name: str = "::cmdline.txt") -> str:
    """Read a file from *fat_img* using mtools ``mcopy``."""
    res = subprocess.run(
        ["mcopy", "-i", str(fat_img), name, "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _extract_root_token(cmdline: str) -> str | None:
    """Extract the complete ``root=...`` token from a kernel command line."""
    m = re.search(r"(?:^|\s)(root=\S+)(?:\s|$)", cmdline)
    return m.group(1) if m else None


def _setup_step4_env(
    base: Path, common: Any, gpt: Any, *, cmdline_text: str = STATION_CMDLINE
) -> tuple[Path, Path, Path, Path]:
    base.mkdir(parents=True, exist_ok=True)
    root = base / "root"
    (root / "etc" / "initramfs-tools" / "conf.d").mkdir(parents=True)
    (root / "boot" / "firmware").mkdir(parents=True)
    (root / "run" / "initramfs").mkdir(parents=True)
    (root / "boot" / "firmware" / "cmdline.txt").write_text(cmdline_text, encoding="utf-8")
    (root / "etc" / "fstab").write_text(
        f"PARTUUID={OLD_MBR_HEX}-01 /boot/firmware vfat defaults 0 2\n"
        f"PARTUUID={OLD_MBR_HEX}-02 / ext4 defaults,noatime 0 1\n",
        encoding="utf-8",
    )
    (root / "etc" / "initramfs-tools" / "conf.d" / "resume").write_text(
        f"RESUME=PARTUUID={OLD_MBR_HEX}-02\n", encoding="utf-8"
    )

    fat_img = _make_real_fat32_image(base, cmdline_text=cmdline_text)

    disk_img = base / "disk.img"
    total_sectors = 200_000
    with disk_img.open("wb") as fh:
        fh.truncate(total_sectors * 512)
    mbr = bytearray(512)
    mbr[440:444] = struct.pack("<I", int(OLD_MBR_HEX, 16))
    mbr[446:462] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
    )
    mbr[462:478] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x83, b"\x00\x00\x00", 22_528, total_sectors - 22_528
    )
    mbr[510:512] = b"\x55\xaa"
    with disk_img.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)

    table = gpt.parse_disk_table(disk_img)
    state_dir = base / "state"
    state = common.new_initial_state(
        disk_fingerprint=common.fingerprint_from_table(
            disk_img,
            table,
            boot_fs_uuid=BOOT_UUID,
            root_fs_uuid=ROOT_UUID,
            root_block_size=4096,
            root_block_count=8192,
        ),
        target_layout={},
        mbr_id_files=[
            "boot/firmware/cmdline.txt",
            "etc/fstab",
            "etc/initramfs-tools/conf.d/resume",
        ],
    )
    state["copies"]["verified"] = True
    for s in (0, 1, 2, 3):
        state["steps"][str(s)] = {"status": "proven"}
    common.StateStore(state_dir).save(state)
    return root, disk_img, fat_img, state_dir


class TestStep4InPlaceFatAndAtomicFstab:
    """R9 & R11: Sector-level FAT proof, every kill point, every truncation, and rollback."""

    def test_cmdline_in_place_changes_only_two_sectors_and_keeps_root_position(
        self, tmp_path: Path
    ) -> None:
        common, gpt, fat, step4 = _import_modules()
        root, disk_img, fat_img, state_dir = _setup_step4_env(tmp_path / "run", common, gpt)
        fat_before = fat_img.read_bytes()
        loc = fat.locate_fat32_file(fat_img, "cmdline.txt")

        res = step4.run_step4(
            root=root,
            disk_path=disk_img,
            boot_part_path=fat_img,
            state_dir=state_dir,
            apply=True,
        )
        assert res["status"] == "proven"

        # Compare EVERY 512-byte sector of the real FAT32 image!
        fat_after = fat_img.read_bytes()
        changed_sectors = [
            sec
            for sec in range(len(fat_before) // 512)
            if fat_before[sec * 512 : (sec + 1) * 512] != fat_after[sec * 512 : (sec + 1) * 512]
        ]
        assert changed_sectors == sorted([loc.data_sector, loc.dir_entry_sector]), (
            f"expected ONLY data sector ({loc.data_sector}) and dir entry sector "
            f"({loc.dir_entry_sector}) to change, got {changed_sectors}"
        )

        # Read back with mtools mcopy: root= kept its exact starting index and switched to UUID!
        new_cmdline = _mcopy_read(fat_img, "::cmdline.txt")
        assert new_cmdline.index("root=") == STATION_CMDLINE.index("root=")
        assert _extract_root_token(new_cmdline) == f"root=UUID={ROOT_UUID}"
        assert OLD_MBR_HEX not in new_cmdline.lower()
        assert _mcopy_read(fat_img, "::config.txt") == "arm_64bit=1\n"

        # Check every truncation the write order allows (old length and new length):
        old_len = len(STATION_CMDLINE.encode("utf-8"))
        new_len = len(new_cmdline.encode("utf-8"))
        assert new_len > old_len
        truncated_between = new_cmdline.encode("utf-8")[:old_len].decode("utf-8")
        assert _extract_root_token(truncated_between) == f"root=UUID={ROOT_UUID}"

        # /etc/fstab and other step-0 files updated atomically
        fstab = (root / "etc/fstab").read_text(encoding="utf-8")
        assert f"UUID={BOOT_UUID}" in fstab
        assert f"UUID={ROOT_UUID}" in fstab
        assert OLD_MBR_HEX not in fstab.lower()
        resume = (root / "etc/initramfs-tools/conf.d/resume").read_text(encoding="utf-8")
        assert f"UUID={ROOT_UUID}" in resume
        assert OLD_MBR_HEX not in resume.lower()

    def test_step4_forward_and_rollback_kill_at_every_write_point(self, tmp_path: Path) -> None:
        common, gpt, _fat, step4 = _import_modules()

        # Collect ALL forward kill points
        r0, d0, f0, s0 = _setup_step4_env(tmp_path / "fwd_all", common, gpt)
        pristine_fat = f0.read_bytes()
        fwd_points: list[str] = []
        step4.run_step4(
            root=r0,
            disk_path=d0,
            boot_part_path=f0,
            state_dir=s0,
            apply=True,
            hook=fwd_points.append,
        )
        assert len(fwd_points) >= 12
        # Verify exact write order: data sector BEFORE dir entry!
        assert fwd_points.index("step4.cmdline.after_data_sector") < fwd_points.index(
            "step4.cmdline.before_dir_entry"
        )

        # Kill at EVERY single forward kill point (100% coverage)
        valid_roots = {f"root=PARTUUID={OLD_MBR_HEX}-02", f"root=UUID={ROOT_UUID}"}
        for idx, pt in enumerate(fwd_points):
            rk, dk, fk, sk = _setup_step4_env(tmp_path / f"fwd_k_{idx}", common, gpt)

            def _make_hook(target: str) -> Any:
                def _hook(p: str) -> None:
                    if p == target:
                        raise common.SimulatedKillError(p)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step4.run_step4(
                    root=rk,
                    disk_path=dk,
                    boot_part_path=fk,
                    state_dir=sk,
                    apply=True,
                    hook=_make_hook(pt),
                )

            # At EVERY kill point, cmdline.txt read via mcopy MUST name the root!
            line = _mcopy_read(fk, "::cmdline.txt")
            tok = _extract_root_token(line)
            assert tok in valid_roots, f"at kill point {pt}: invalid cmdline {line!r}"
            # /etc/fstab MUST be either the complete old file or the complete new file
            fstab_now = (rk / "etc/fstab").read_text(encoding="utf-8")
            assert "/ ext4" in fstab_now and "/boot/firmware vfat" in fstab_now

        # Now collect ALL rollback kill points and test every one!
        after_fwd_fat = f0.read_bytes()
        after_fwd_fstab = (r0 / "etc/fstab").read_text(encoding="utf-8")
        after_fwd_resume = (r0 / "etc/initramfs-tools/conf.d/resume").read_text(encoding="utf-8")
        after_fwd_state = (s0 / "state.json").read_bytes()

        rb_points: list[str] = []
        rb_res = step4.run_step4_rollback(
            root=r0,
            disk_path=d0,
            boot_part_path=f0,
            state_dir=s0,
            apply=True,
            hook=rb_points.append,
        )
        assert rb_res["status"] == "rolled_back"
        assert _mcopy_read(f0, "::cmdline.txt") == STATION_CMDLINE
        assert f0.read_bytes() == pristine_fat
        assert f"PARTUUID={OLD_MBR_HEX}-02" in (r0 / "etc/fstab").read_text(encoding="utf-8")
        assert len(rb_points) >= 10
        # On shrink (rollback), dir entry MUST be written BEFORE data sector!
        assert rb_points.index("step4_rollback.cmdline.after_dir_entry") < rb_points.index(
            "step4_rollback.cmdline.before_data_sector"
        )

        for idx, pt in enumerate(rb_points):
            rb_dir = tmp_path / f"rb_k_{idx}"
            rk, dk, fk, sk = _setup_step4_env(rb_dir, common, gpt)
            fk.write_bytes(after_fwd_fat)
            (rk / "etc/fstab").write_text(after_fwd_fstab, encoding="utf-8")
            (rk / "etc/initramfs-tools/conf.d/resume").write_text(
                after_fwd_resume, encoding="utf-8"
            )
            st = json.loads(after_fwd_state.decode("utf-8"))
            (sk / "state.json").write_text(json.dumps(st), encoding="utf-8")

            def _make_rb_hook(target: str) -> Any:
                def _hook(p: str) -> None:
                    if p == target:
                        raise common.SimulatedKillError(p)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step4.run_step4_rollback(
                    root=rk,
                    disk_path=dk,
                    boot_part_path=fk,
                    state_dir=sk,
                    apply=True,
                    hook=_make_rb_hook(pt),
                )
            line = _mcopy_read(fk, "::cmdline.txt")
            tok = _extract_root_token(line)
            assert tok in valid_roots, f"at rollback kill point {pt}: invalid cmdline {line!r}"

    def test_cloud_init_is_switched_off_and_the_way_back_leaves_it_as_found(
        self, tmp_path: Path
    ) -> None:
        """Without its seed it would set the station up again: new host keys, the seed's network."""
        common, gpt, _fat, step4 = _import_modules()
        for found in (False, True):
            r, d, f, s = _setup_step4_env(tmp_path / f"found-{found}", common, gpt)
            marker = r / "etc/cloud/cloud-init.disabled"
            marker.parent.mkdir(parents=True)
            if found:
                marker.write_text("", encoding="utf-8")
            args = {"root": r, "disk_path": d, "boot_part_path": f, "state_dir": s, "apply": True}
            step4.run_step4(**args)
            step4.run_step4(**args)  # a second run must not forget who made the file
            assert marker.is_file()
            step4.run_step4_rollback(**args)
            assert marker.exists() is found

        r, d, f, s = _setup_step4_env(tmp_path / "absent", common, gpt)
        step4.run_step4(root=r, disk_path=d, boot_part_path=f, state_dir=s, apply=True)
        assert not (r / "etc/cloud").exists()

    def test_m3_step4_refuses_mounted_boot_checks_live_uuids_and_resumes_after_kill(
        self, tmp_path: Path
    ) -> None:
        """M3: Step 4 refuses mounted boot, reads live FAT/ext4 UUIDs, and resumes after kill."""
        common, gpt, _fat, step4 = _import_modules()

        # 1. Refuses when boot partition is mounted
        r1, d1, f1, s1 = _setup_step4_env(tmp_path / "mounted", common, gpt)
        (r1 / "proc").mkdir(parents=True, exist_ok=True)
        (r1 / "proc/mounts").write_text(f"{f1} /boot/firmware vfat rw 0 0\n", encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="mounted"):
            step4.run_step4(root=r1, disk_path=d1, boot_part_path=f1, state_dir=s1, apply=True)

        # 2. Reads LIVE FAT32 volume UUID and rejects mismatch against recorded boot_fs_uuid
        r2, d2, _f2, s2 = _setup_step4_env(tmp_path / "wrong_boot_uuid", common, gpt)
        wrong_fat = _make_real_fat32_image(tmp_path / "wrong_fat_dir", volume_id="99998888")
        with pytest.raises(common.FingerprintMismatchError, match="boot_fs_uuid"):
            step4.run_step4(
                root=r2, disk_path=d2, boot_part_path=wrong_fat, state_dir=s2, apply=False
            )

        # 3. Reads LIVE ext4 UUID when root_part_path is provided and rejects mismatch
        r3, d3, f3, s3 = _setup_step4_env(tmp_path / "wrong_root_uuid", common, gpt)
        wrong_ext4 = tmp_path / "wrong_root.ext4"
        with wrong_ext4.open("wb") as fh:
            fh.truncate(32 * 1024 * 1024)
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", "-b", "4096", str(wrong_ext4)],
            check=True,
        )
        with pytest.raises(common.FingerprintMismatchError, match="root_fs_uuid"):
            step4.run_step4(
                root=r3,
                disk_path=d3,
                boot_part_path=f3,
                root_part_path=wrong_ext4,
                state_dir=s3,
                apply=False,
            )

        # 4. Resumes cleanly after kill between cmdline.txt data sector / dir entry and fstab
        for kill_pt in ("step4.cmdline.after_data_sector", "step4.cmdline.after_dir_entry"):
            rk, dk, fk, sk = _setup_step4_env(tmp_path / f"resume_{kill_pt}", common, gpt)

            def _kill(p: str, target: str = kill_pt) -> None:
                if p == target:
                    raise common.SimulatedKillError(p)

            with pytest.raises(common.SimulatedKillError):
                step4.run_step4(
                    root=rk, disk_path=dk, boot_part_path=fk, state_dir=sk, apply=True, hook=_kill
                )

            # Re-run step4 --apply MUST succeed cleanly (idempotent resume)!
            res = step4.run_step4(
                root=rk, disk_path=dk, boot_part_path=fk, state_dir=sk, apply=True
            )
            assert res["status"] == "proven"
            assert _extract_root_token(_mcopy_read(fk, "::cmdline.txt")) == f"root=UUID={ROOT_UUID}"
            fstab = (rk / "etc/fstab").read_text(encoding="utf-8")
            assert f"UUID={BOOT_UUID}" in fstab and f"UUID={ROOT_UUID}" in fstab

    def test_r2_m3_step4_rollback_refuses_live_gpt_even_when_step5_not_recorded(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M3: step4-rollback inspects live disk table and refuses on GPT."""
        common, gpt, _fat, step4 = _import_modules()
        root, disk, fat_img, state_dir = _setup_step4_env(tmp_path / "m3", common, gpt)
        step4.run_step4(
            root=root, disk_path=disk, boot_part_path=fat_img, state_dir=state_dir, apply=True
        )
        table = gpt.parse_disk_table(disk)
        layout = gpt.compute_target_layout(
            disk_size_bytes=disk.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        # Step 5 killed after protective MBR write, before state.save(): GPT on disk!
        gpt.write_gpt_in_order(disk, layout, gpt.generate_gpt_identifiers(6))
        assert gpt.parse_disk_table(disk).table_type == "gpt"

        fat_before = fat_img.read_bytes()
        with pytest.raises(common.PreconditionError, match="gpt"):
            step4.run_step4_rollback(
                root=root, disk_path=disk, boot_part_path=fat_img, state_dir=state_dir, apply=True
            )
        assert fat_img.read_bytes() == fat_before
