"""Step 6: Today's system becomes slot A (ADR-0044 §5.6 row 6, R2, R17).

Three ordered parts:
1. ``format``: verify the running kernel knows every GPT partition at the exact
   start/size of the on-disk table (refusing if the kernel still holds the old
   table), format ``boot-a`` (partition 3) as FAT32 with a fresh volume UUID
   distinct from partition 1, copy every boot file from partition 1 (never
   writing to partition 1), and compare file by file by SHA-256.
2. ``test-boot``: while ``autoboot.txt`` is still absent on partition 1, boot
   partition 3 once by its number (``reboot 3``, ADR-0044 A-28).
3. ``autoboot`` + ``confirm``: prove from the device tree that partition 3
   booted (refusing if partition 1 booted instead), write ``autoboot.txt``
   (``[all] boot_partition=3``) on partition 1 using the switcher's own writer
   (leaving every other file on partition 1 untouched), then after a plain
   reboot prove partition 3 booted via ``autoboot.txt`` and mark Step 6 proven.

Way back (``step6-rollback``): delete ``autoboot.txt`` from partition 1.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from _convert import fat, gpt, memroot, slot_bridge
from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    invalidate_steps_after,
    require_copies_verified,
    require_no_later_step_active_or_proven,
    require_no_later_step_proven,
    require_step_proven,
    sha256_file,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

#: Default temporary mountpoints under /run (never touching /data or partition 1).
DEFAULT_BOOT_A_MOUNT = Path("/run/silvasonic-convert/mnt-boot-a")
DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")


def verify_kernel_partitions_match_table(
    disk_path: Path,
    table: gpt.DiskTable,
    *,
    sys_block_dir: Path = Path("/sys/block"),
) -> dict[int, tuple[int, int]]:
    """Compare the running kernel's partition list in sysfs with the on-disk GPT table (R2).

    Note on live kernel behaviour: Linux sysfs ``/sys/block/<disk>/<part>/{start,size}``
    always reports 512-byte sectors regardless of physical block size; the GPT table
    on a 512-byte-sector station uses the same 512-byte LBA units. If the station was
    not rebooted after Step 5 (or partition 3 was never scanned), sysfs lacks the
    entry and this check refuses before ``mkfs.vfat`` can touch anything.
    """
    disk_name = disk_path.resolve().name
    disk_sys = sys_block_dir / disk_name
    if not disk_sys.is_dir():
        raise PreconditionError(
            f"running kernel has no sysfs block entry at {disk_sys}; cannot verify partition list"
        )

    kernel_parts: dict[int, tuple[int, int]] = {}
    for entry in sorted(disk_sys.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        pnum_file = entry / "partition"
        start_file = entry / "start"
        size_file = entry / "size"
        if not (pnum_file.is_file() and start_file.is_file() and size_file.is_file()):
            continue
        try:
            pnum = int(pnum_file.read_text(encoding="utf-8").strip())
            start_512 = int(start_file.read_text(encoding="utf-8").strip())
            size_512 = int(size_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        kernel_parts[pnum] = (start_512, size_512)

    scale = table.sector_size // 512
    diffs: list[str] = []
    for part in table.partitions:
        expected = (part.start_lba * scale, part.size_sectors * scale)
        actual = kernel_parts.get(part.number)
        if actual is None:
            diffs.append(
                f"partition {part.number} ({part.label}) is missing from the running kernel "
                "(reboot after step 5 so the kernel reads the GPT)"
            )
        elif actual != expected:
            diffs.append(
                f"partition {part.number} ({part.label}) differs: kernel={actual}, gpt={expected}"
            )

    if diffs:
        raise PreconditionError(
            "running kernel partition list does not match on-disk GPT: " + "; ".join(diffs)
        )
    return kernel_parts


def _collect_tree_hashes(
    base: Path, *, exclude_names: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Return ``{rel_posix_path: sha256}`` for all regular files under *base*."""
    result: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            if cur == base and name in exclude_names:
                continue
            p = cur / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                rel = p.relative_to(base).as_posix()
                result[rel] = sha256_file(p)
    return result


def _copy_boot_tree_and_verify(
    src_dir: Path,
    dst_dir: Path,
    *,
    hook: KillHook | None = None,
) -> dict[str, str]:
    """Copy every regular file (except ``autoboot.txt``) from *src_dir* to *dst_dir* and compare."""
    src_hashes = _collect_tree_hashes(src_dir, exclude_names=frozenset({"autoboot.txt"}))
    if not src_hashes:
        raise PreconditionError(f"no boot files found in source {src_dir}")

    emit_kill_point(hook, "step6.format.before_copy")
    # Clear any prior leftover files in boot-a before copying
    for child in sorted(dst_dir.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()

    for rel in sorted(src_hashes):
        src = src_dir / rel
        dst = dst_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        with dst.open("rb") as fh:
            os.fsync(fh.fileno())
        fsync_directory(dst.parent)

    os.sync()
    emit_kill_point(hook, "step6.format.after_copy")

    dst_hashes = _collect_tree_hashes(dst_dir)
    if set(dst_hashes.keys()) != set(src_hashes.keys()):
        missing = sorted(set(src_hashes) - set(dst_hashes))
        extra = sorted(set(dst_hashes) - set(src_hashes))
        raise ConvertError(
            f"boot-a file list mismatch after copy (missing={missing}, extra={extra})"
        )
    for rel, expected_sha in src_hashes.items():
        actual_sha = dst_hashes[rel]
        if actual_sha != expected_sha:
            raise ConvertError(
                f"boot-a SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )
    return src_hashes


def _verify_gpt_and_fingerprint(
    disk_path: Path, state: dict[str, Any]
) -> tuple[gpt.DiskTable, dict[str, Any]]:
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if table.table_type != "gpt" or len(table.partitions) < 6:
        raise PreconditionError(
            f"step 6 requires the 6-partition GPT from step 5, found {table.table_type} "
            f"with {len(table.partitions)} partitions"
        )
    live_fp = fingerprint_from_table(disk_path, table)
    verify_disk_fingerprint(state, live_fp)
    return table, live_fp


@contextlib.contextmanager
def _open_bootsel_dir(
    *,
    bootsel_part_path: Path | None,
    bootsel_mount_dir: Path | None,
    writable: bool,
) -> Any:
    """Yield a directory path representing partition 1 (``bootsel``)."""
    if bootsel_mount_dir is not None:
        yield bootsel_mount_dir
        return
    # On today's station, /boot/firmware is partition 1; if already mounted there, use it.
    default_boot_fw = Path("/boot/firmware")
    if bootsel_part_path is not None and memroot.is_device_mounted(bootsel_part_path):
        # Find where it is mounted in /proc/mounts
        proc_mounts = Path("/proc/mounts")
        if proc_mounts.is_file():
            resolved = os.path.realpath(bootsel_part_path)
            for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and (
                    parts[0] == str(bootsel_part_path) or os.path.realpath(parts[0]) == resolved
                ):
                    yield Path(parts[1])
                    return
    if bootsel_part_path is None:
        if default_boot_fw.is_dir():
            yield default_boot_fw
            return
        raise PreconditionError(
            "cannot locate partition 1 (bootsel): pass --boot-part or mount /boot/firmware"
        )
    with slot_bridge.mount_partition(
        bootsel_part_path,
        fstype="vfat",
        mountpoint=DEFAULT_BOOTSEL_MOUNT,
        writable=writable,
    ) as mnt:
        yield mnt


def run_step6_format(
    *,
    disk_path: Path,
    boot_part_path: Path,
    boot_a_part_path: Path,
    state_dir: Path,
    root: Path = Path("/"),
    boot_source_dir: Path | None = None,
    boot_a_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    sys_block_dir: Path = Path("/sys/block"),
    mkfs_vfat_bin: str = "mkfs.vfat",
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 6 part 1: check kernel partitions, format ``boot-a``, copy & verify boot files."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 5)
    require_no_later_step_proven(state, 6)
    table, _ = _verify_gpt_and_fingerprint(disk_path, state)

    # H2: never format boot-a when autoboot.txt already commits it or when booted from p3/p4.
    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=boot_source_dir,
        writable=False,
    ) as check_p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(check_p1_dir / "autoboot.txt")
        if ab_state != "missing":
            raise PreconditionError(
                f"refusing to format boot-a while autoboot.txt exists on partition 1 "
                f"(state={ab_state!r}); roll back step 6 first if re-formatting"
            )

    dt_available = dt_root is not None or (
        (Path("/proc/device-tree/chosen/bootloader/partition").is_file())
        or (Path("/run/silvasonic-dt/chosen/bootloader/partition").is_file())
    )
    if dt_available:
        booted_part, _is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
        if booted_part in (3, 4):
            raise PreconditionError(
                f"refusing to format boot-a while running from partition {booted_part}; "
                "partition 3 (boot-a) is already booted"
            )

    verify_kernel_partitions_match_table(disk_path, table, sys_block_dir=sys_block_dir)

    # L3: tie --boot-a-part strictly to partition 3 of --disk so a typo cannot format p1 or disk.
    disk_res = disk_path.resolve()
    boot_p1_res = boot_part_path.resolve()
    boot_a_res = boot_a_part_path.resolve()
    if boot_a_res in (boot_p1_res, disk_res):
        raise PreconditionError(
            f"refusing to format {boot_a_part_path}: --boot-a-part must be partition 3 (boot-a), "
            f"not {boot_part_path} or {disk_path}"
        )
    disk_sys_dir = sys_block_dir / disk_res.name
    part_sys_dir = disk_sys_dir / boot_a_res.name
    is_blk = boot_a_res.exists() and stat.S_ISBLK(boot_a_res.stat().st_mode)
    if part_sys_dir.is_dir():
        p3 = table.partitions[2]
        scale = table.sector_size // 512
        exp_start_512 = p3.start_lba * scale
        exp_size_512 = p3.size_sectors * scale
        part_num_raw = (part_sys_dir / "partition").read_text(encoding="utf-8").strip()
        start_raw = (part_sys_dir / "start").read_text(encoding="utf-8").strip()
        size_raw = (part_sys_dir / "size").read_text(encoding="utf-8").strip()
        if (
            int(part_num_raw) != 3
            or int(start_raw) != exp_start_512
            or int(size_raw) != exp_size_512
        ):
            raise PreconditionError(
                f"refusing to format {boot_a_part_path}: sysfs reports partition {part_num_raw} "
                f"(start={start_raw}, size={size_raw}), expected partition 3 "
                f"(boot-a, start={exp_start_512}, size={exp_size_512})"
            )
    elif is_blk and disk_sys_dir.is_dir():
        raise PreconditionError(
            f"refusing to format {boot_a_part_path}: block device {boot_a_res.name!r} is not "
            f"partition 3 of {disk_path} (not found under {disk_sys_dir})"
        )

    proc_mounts = under_root(root, "/proc/mounts")
    if memroot.is_device_mounted(boot_a_part_path, proc_mounts=proc_mounts):
        raise PreconditionError(
            f"refusing to format {boot_a_part_path}: partition 3 (boot-a) is currently mounted "
            "(unmount it first, e.g. `umount /run/silvasonic-convert/mnt-boot-a`)"
        )

    plan = [
        f"Step 6 (part 1 — format boot-a) plan for {boot_a_part_path}:",
        f"  - Verified kernel knows all {len(table.partitions)} GPT partitions at exact LBAs",
        f"  - Format {boot_a_part_path} as FAT32 (label BOOT-A) with a fresh volume UUID",
        f"  - Copy today's boot files from {boot_source_dir or boot_part_path} into boot-a "
        "(partition 1 is read-only / untouched)",
        "  - Sync and compare every file on boot-a against partition 1 by SHA-256",
        "  - Do NOT write autoboot.txt yet",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    # Read partition 1's FAT volume UUID so we prove mkfs.vfat created a DISTINCT UUID on boot-a
    # (otherwise /etc/fstab's UUID=<p1-uuid> /boot/firmware could collide!).
    p1_vol_uuid: str | None = None
    with contextlib.suppress(fat.FatParseError, OSError):
        p1_vol_uuid = fat.read_fat32_volume_uuid(boot_part_path)

    emit_kill_point(hook, "step6.format.before_mkfs")
    proc = subprocess.run(
        [mkfs_vfat_bin, "-F", "32", "-n", "BOOT-A", str(boot_a_part_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ConvertError(
            f"mkfs.vfat failed on {boot_a_part_path} (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    emit_kill_point(hook, "step6.format.after_mkfs")

    boot_a_vol_uuid = fat.read_fat32_volume_uuid(boot_a_part_path)
    if p1_vol_uuid is not None and boot_a_vol_uuid.upper() == p1_vol_uuid.upper():
        raise ConvertError(
            f"boot-a FAT volume UUID {boot_a_vol_uuid} collided with partition 1 {p1_vol_uuid}; "
            "re-run mkfs.vfat to avoid /boot/firmware UUID collision"
        )

    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=boot_source_dir,
        writable=False,
    ) as src_dir:
        if boot_a_mount_dir is not None:
            file_hashes = _copy_boot_tree_and_verify(src_dir, boot_a_mount_dir, hook=hook)
        else:
            with slot_bridge.mount_partition(
                boot_a_part_path,
                fstype="vfat",
                mountpoint=DEFAULT_BOOT_A_MOUNT,
                writable=True,
            ) as dst_dir:
                file_hashes = _copy_boot_tree_and_verify(src_dir, dst_dir, hook=hook)
            # Re-mount read-only to verify readback after unmount/remount
            with slot_bridge.mount_partition(
                boot_a_part_path,
                fstype="vfat",
                mountpoint=DEFAULT_BOOT_A_MOUNT,
                writable=False,
            ) as ro_dir:
                ro_hashes = _collect_tree_hashes(ro_dir)
                if ro_hashes != file_hashes:
                    raise ConvertError("boot-a readback verification failed after unmount/remount")

    step6_state = dict(state.get("step6") or {})
    step6_state.update(
        {
            "phase": "formatted",
            "formatted_at": utc_now_iso(),
            "boot_a_vol_uuid": boot_a_vol_uuid,
            "boot_files": file_hashes,
        }
    )
    state["step6"] = step6_state
    state["steps"]["6"] = {
        "status": "in_progress",
        "phase": "formatted",
        "updated_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {
        "status": "formatted",
        "boot_a_vol_uuid": boot_a_vol_uuid,
        "files_verified": len(file_hashes),
        "boot_files": file_hashes,
    }


def run_step6_test_boot(
    *,
    disk_path: Path,
    state_dir: Path,
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    slot_lib_dir: Path | None = None,
    reboot_fn: Callable[[str], None] | None = None,
    trigger_reboot: bool = True,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 6 part 2: arm one-shot ``reboot 3`` without ``autoboot.txt`` (ADR-0044 A-28)."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 5)
    table, _ = _verify_gpt_and_fingerprint(disk_path, state)
    if [gpt.firmware_partition_number(table, n) for n in (3, 4)] != [3, 4]:
        raise PreconditionError(
            "the firmware would not know boot-a and boot-b as partitions 3 and 4 (it counts only "
            "the type basic data); run step5-data-type first"
        )

    step6_state = state.get("step6")
    if not isinstance(step6_state, dict) or step6_state.get("phase") not in (
        "formatted",
        "test_boot_armed",
    ):
        raise PreconditionError(
            "step 6 part 1 (format) has not completed yet; run `step6 --phase format --apply` first"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        writable=False,
    ) as p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(p1_dir / "autoboot.txt")
        if ab_state != "missing":
            raise PreconditionError(
                f"autoboot.txt already exists on partition 1 (state={ab_state}); "
                "part 2 must test booting partition 3 by number without autoboot.txt"
            )

    plan = [
        "Step 6 (part 2 — one-shot boot of partition 3 without autoboot.txt):",
        "  - Verified autoboot.txt is absent on partition 1",
        "  - Record test-boot attempt in state.json",
        "  - Reboot once into partition 3 (`reboot 3`, ADR-0044 A-28)",
        "  - After reboot, run `step6 --phase autoboot --apply` to prove DT partition == 3",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    step6_state = dict(step6_state)
    step6_state["phase"] = "test_boot_armed"
    step6_state["test_boot_armed_at"] = utc_now_iso()
    state["step6"] = step6_state
    state["steps"]["6"] = {
        "status": "in_progress",
        "phase": "test_boot_armed",
        "updated_at": utc_now_iso(),
    }
    store.save(state, hook=hook)

    if trigger_reboot:
        if reboot_fn is not None:
            reboot_fn("3")
        else:
            slot_bridge.request_reboot_with_arg("3")

    return {"status": "test_boot_armed", "reboot_arg": "3"}


def _read_kernel_boot_id(root: Path = Path("/")) -> str | None:
    """Return the running kernel's ``boot_id`` UUID (changes on every reboot, M1)."""
    p = under_root(root, "/proc/sys/kernel/random/boot_id")
    if p.is_file():
        val = p.read_text(encoding="utf-8", errors="replace").strip()
        if val:
            return val
    return None


def run_step6_autoboot(
    *,
    disk_path: Path,
    state_dir: Path,
    root: Path = Path("/"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    boot_id: str | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 6 part 3a: prove DT partition == 3, then write ``autoboot.txt`` via switcher."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 5)
    _verify_gpt_and_fingerprint(disk_path, state)

    step6_state = state.get("step6")
    if not isinstance(step6_state, dict) or step6_state.get("phase") not in (
        "test_boot_armed",
        "autoboot_written",
    ):
        raise PreconditionError(
            "step 6 part 2 (test-boot) must run before writing autoboot.txt; "
            "run `step6 --phase test-boot --apply` first"
        )

    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 3 or is_trial:
        raise PreconditionError(
            f"refusing to write autoboot.txt: device tree reports booted partition={booted_part}, "
            f"tryboot={is_trial}; expected partition 3 with tryboot=False (A-28). "
            "If `reboot 3` was ignored, today's system booted from partition 1 unchanged."
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)

    plan = [
        "Step 6 (part 3a — write autoboot.txt on partition 1):",
        f"  - Proven from device tree: booted partition={booted_part}, tryboot={is_trial}",
        "  - Write autoboot.txt ([all] boot_partition=3, [tryboot] boot_partition=4) "
        "via silvasonic_slot.autoboot",
        "  - Leave every other file on partition 1 untouched",
        "  - Reboot plainly afterwards and run `step6 --phase confirm --apply`",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, "booted_partition": booted_part}

    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        writable=True,
    ) as p1_dir:
        ab_path = p1_dir / "autoboot.txt"
        before_other = _collect_tree_hashes(p1_dir, exclude_names=frozenset({"autoboot.txt"}))
        cur_state = autoboot_mod.inspect_autoboot_file(ab_path)

        if cur_state != "valid_a":
            emit_kill_point(hook, "step6.autoboot.before_write")
            if cur_state == "valid_b":
                autoboot_mod.write_autoboot_in_place(ab_path, "a")
            else:
                # Creating autoboot.txt for the first time via the switcher's durable writer
                autoboot_mod.repair_autoboot_file(ab_path, "a")
            emit_kill_point(hook, "step6.autoboot.after_write")

        if autoboot_mod.inspect_autoboot_file(ab_path) != "valid_a":
            raise ConvertError("post-write verification of autoboot.txt failed (expected valid_a)")

        after_other = _collect_tree_hashes(p1_dir, exclude_names=frozenset({"autoboot.txt"}))
        if after_other != before_other:
            raise ConvertError("unexpected modification to other files on partition 1")

    written_boot_id = boot_id if boot_id is not None else _read_kernel_boot_id(root)
    step6_state = dict(step6_state)
    step6_state["phase"] = "autoboot_written"
    step6_state["partition3_test_boot_proven"] = True
    step6_state["autoboot_written_at"] = utc_now_iso()
    if written_boot_id is not None:
        step6_state["autoboot_written_boot_id"] = written_boot_id
    state["step6"] = step6_state
    state["steps"]["6"] = {
        "status": "in_progress",
        "phase": "autoboot_written",
        "updated_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {
        "status": "autoboot_written",
        "booted_partition": booted_part,
        "autoboot_state": "valid_a",
    }


def run_step6_confirm(
    *,
    disk_path: Path,
    state_dir: Path,
    root: Path = Path("/"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    boot_id: str | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 6 part 3b: after a plain reboot, prove firmware followed ``autoboot.txt`` to p3."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 5)
    _verify_gpt_and_fingerprint(disk_path, state)

    step6_state = state.get("step6")
    if not isinstance(step6_state, dict) or step6_state.get("phase") not in (
        "autoboot_written",
        "proven",
    ):
        raise PreconditionError(
            "autoboot.txt has not been written yet; run `step6 --phase autoboot --apply` first"
        )

    # M1: verify a plain reboot actually occurred since autoboot.txt was written.
    written_boot_id = step6_state.get("autoboot_written_boot_id")
    cur_boot_id = boot_id if boot_id is not None else _read_kernel_boot_id(root)
    if isinstance(written_boot_id, str) and written_boot_id:
        if cur_boot_id is None:
            raise PreconditionError(
                "cannot read /proc/sys/kernel/random/boot_id to prove a plain reboot occurred "
                "after writing autoboot.txt"
            )
        if cur_boot_id == written_boot_id:
            raise PreconditionError(
                "step 6 confirm requires a plain reboot after writing autoboot.txt "
                f"(kernel boot_id {cur_boot_id!r} has not changed since --phase autoboot)"
            )

    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 3 or is_trial:
        raise PreconditionError(
            f"expected plain boot from partition 3 via autoboot.txt, "
            f"got partition={booted_part}, tryboot={is_trial}"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        writable=False,
    ) as p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(p1_dir / "autoboot.txt")
        if ab_state != "valid_a":
            raise PreconditionError(
                f"autoboot.txt on partition 1 is {ab_state!r}, expected 'valid_a'"
            )

    plan = [
        "Step 6 (part 3b — confirm plain reboot via autoboot.txt):",
        "  - Verified autoboot.txt == valid_a ([all] boot_partition=3)",
        "  - Verified device tree reports partition=3, tryboot=False",
        "  - Mark Step 6 proven in state.json",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    step6_state = dict(step6_state)
    step6_state["phase"] = "proven"
    step6_state["confirmed_at"] = utc_now_iso()
    state["step6"] = step6_state
    state["steps"]["6"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "booted_partition": 3,
    }
    store.save(state, hook=hook)
    return {"status": "proven", "booted_partition": 3, "autoboot_state": "valid_a"}


def run_step6_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path | None = None,
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Way back from Step 6: delete ``autoboot.txt`` from partition 1 (idempotent, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_no_later_step_active_or_proven(state, 6, action="roll back step 6")
    _verify_gpt_and_fingerprint(disk_path, state)

    # M2: also verify on disk that today's data/identity paths were not exchanged by step 11
    # and that partition 1 still holds today's boot files (never leave an unbootable p1!).
    check_root = (
        data_dir if data_dir is not None else (Path("/") if bootsel_mount_dir is None else None)
    )
    if check_root is not None:
        for legacy_rel in ("var/lib/silvasonic", "etc/silvasonic"):
            lp = check_root / legacy_rel
            if lp.is_symlink():
                raise PreconditionError(
                    f"refusing step6-rollback: {lp} is a symlink (step 11 exchange already ran); "
                    "run step11-rollback first"
                )
    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        writable=False,
    ) as check_p1_dir:
        for required_boot in ("cmdline.txt", "config.txt"):
            if not (check_p1_dir / required_boot).is_file():
                raise PreconditionError(
                    f"refusing step6-rollback: partition 1 is missing {required_boot} "
                    "(step 11 may have moved boot files to legacy-boot/); run step11-rollback first"
                )

    plan = [
        "Step 6 rollback plan:",
        "  - Remove autoboot.txt from partition 1 (if present) and fsync parent directory",
        "  - Leave every other boot file on partition 1 untouched (partition 1 boots again)",
        "  - Record step 6 as rolled_back in state.json",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    removed = False
    with _open_bootsel_dir(
        bootsel_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        writable=True,
    ) as p1_dir:
        ab_path = p1_dir / "autoboot.txt"
        if ab_path.exists() or ab_path.is_symlink():
            emit_kill_point(hook, "step6_rollback.before_unlink")
            ab_path.unlink()
            fsync_directory(p1_dir)
            emit_kill_point(hook, "step6_rollback.after_unlink")
            removed = True

    step6_state = dict(state.get("step6") or {})
    step6_state["phase"] = "rolled_back"
    state["step6"] = step6_state
    state["steps"]["6"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    invalidate_steps_after(state, 6)
    store.save(state, hook=hook)
    return {"status": "rolled_back", "autoboot_removed": removed}
