"""Step 4: Leave the MBR identifier (in-place FAT32 cmdline.txt + atomic /etc/fstab) (R9)."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

from _convert import ext4, fat, gpt, memroot
from _convert.common import (
    KillHook,
    PreconditionError,
    StateStore,
    atomic_write_bytes,
    fingerprint_from_table,
    require_copies_verified,
    require_step_proven,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

_ROOT_TOKEN_RE = re.compile(r"(?:^|\s)(root=\S+)(?:\s|$)")


def _rewrite_cmdline(old_cmdline: str, *, mbr_hex: str, root_uuid: str) -> str:
    """Replace ``root=PARTUUID=<mbr_hex>-02`` with ``root=UUID=<root_uuid>`` in place.

    Verifies that ``root=`` stays at its exact starting index AND that a
    truncation back to ``len(old_cmdline)`` still preserves the complete
    ``root=UUID=<root_uuid>`` token followed by whitespace (R9, A-30).
    """
    target_old = f"root=PARTUUID={mbr_hex}-02"
    target_new = f"root=UUID={root_uuid}"
    pattern = re.compile(re.escape(target_old), re.IGNORECASE)
    matches = list(pattern.finditer(old_cmdline))
    if len(matches) != 1:
        raise PreconditionError(
            f"expected exactly one {target_old!r} in cmdline.txt, found {len(matches)}"
        )

    old_root_pos = old_cmdline.index("root=")
    new_cmdline = pattern.sub(target_new, old_cmdline, count=1)
    if new_cmdline.index("root=") != old_root_pos:
        raise PreconditionError("rewriting cmdline.txt shifted the position of root=")

    # Verify the intermediate state (new data sector + old directory size) still names root!
    old_bytes = old_cmdline.encode("utf-8")
    new_bytes = new_cmdline.encode("utf-8")
    if len(new_bytes) > len(old_bytes):
        truncated = new_bytes[: len(old_bytes)].decode("utf-8", errors="ignore")
        m = _ROOT_TOKEN_RE.search(truncated)
        if m is None or m.group(1) != target_new:
            raise PreconditionError(
                "unsafe cmdline.txt layout: truncating new line to old length would cut root= token"
            )
    return new_cmdline


def _rewrite_mbr_text_file(content: str, *, mbr_hex: str, boot_uuid: str, root_uuid: str) -> str:
    """Replace ``PARTUUID=<mbr_hex>-01`` and ``-02`` with ``UUID=...`` in a config file."""
    p1_re = re.compile(rf"PARTUUID={re.escape(mbr_hex)}-01\b", re.IGNORECASE)
    p2_re = re.compile(rf"PARTUUID={re.escape(mbr_hex)}-02\b", re.IGNORECASE)
    updated = p1_re.sub(f"UUID={boot_uuid}", content)
    updated = p2_re.sub(f"UUID={root_uuid}", updated)
    return updated


def require_initramfs_boot(root: Path) -> None:
    """Refuse unless this very boot went through an initramfs.

    The kernel by itself finds a root by ``PARTUUID=`` and never by ``UUID=``: a file system's
    identifier is looked up by the initramfs. Without one the station would not boot again.
    """
    evidence = ("/run/initramfs", "/proc/device-tree/chosen/linux,initrd-start")
    if not any(under_root(root, path).exists() for path in evidence):
        raise PreconditionError(
            "today's system booted without an initramfs (neither "
            f"{' nor '.join(evidence)} exists): it could not find root=UUID=... at the next boot"
        )


#: cloud-init looks for this file before it does anything.
CLOUD_INIT_DISABLED = "/etc/cloud/cloud-init.disabled"


def _disable_cloud_init(root: Path) -> bool:
    """Keep cloud-init from taking the converted system for a new one; true if this did it.

    Its seed lies on the boot partition. Where it does not find it there any more, it treats the
    boot as the first of a new machine: new SSH host keys, the network and the account as in the
    seed. The station has long been set up, so it is not needed.
    """
    marker = under_root(root, CLOUD_INIT_DISABLED)
    if not marker.parent.is_dir() or marker.exists():
        return False
    atomic_write_bytes(marker, b"Disabled by step 4 of the Silvasonic conversion.\n", mode=0o644)
    return True


def run_step4(
    *,
    root: Path,
    disk_path: Path,
    boot_part_path: Path,
    state_dir: Path,
    root_part_path: Path | None = None,
    dumpe2fs_bin: str = "dumpe2fs",
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Rewrite cmdline.txt in place on FAT32 (data first, dir entry second) and fstab atomically."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 3)

    proc_mounts = under_root(root, "/proc/mounts")
    if memroot.is_device_mounted(boot_part_path, proc_mounts=proc_mounts):
        raise PreconditionError(
            f"refusing to write raw FAT32 sectors: {boot_part_path} is currently mounted "
            "(unmount /boot/firmware first)"
        )

    require_initramfs_boot(root)

    fp = state["disk_fingerprint"]
    mbr_hex = fp.get("mbr_disk_id")
    boot_uuid = fp.get("boot_fs_uuid")
    root_uuid = fp.get("root_fs_uuid")
    if not isinstance(mbr_hex, str) or not mbr_hex:
        raise PreconditionError("state file has no recorded mbr_disk_id")
    if not isinstance(boot_uuid, str) or not boot_uuid:
        raise PreconditionError("state file has no recorded boot_fs_uuid")
    if not isinstance(root_uuid, str) or not root_uuid:
        raise PreconditionError("state file has no recorded root_fs_uuid")

    # Read LIVE filesystem UUIDs from disk/partitions instead of echoing recorded values (M3)
    table = gpt.parse_disk_table(disk_path, sector_size=int(fp.get("sector_size", 512)))
    live_boot_uuid = fat.read_fat32_volume_uuid(boot_part_path)
    live_root_uuid: str | None = None
    if root_part_path is not None:
        live_root_uuid = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin).uuid
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        boot_fs_uuid=live_boot_uuid,
        root_fs_uuid=live_root_uuid,
    )
    verify_disk_fingerprint(state, live_fp)

    # Read current cmdline.txt directly from the FAT32 boot partition; support clean resume
    # if a previous run was killed after writing cmdline.txt data sector or dir entry (M3).
    loc = fat.locate_fat32_file(boot_part_path, "cmdline.txt")
    current_cmdline = loc.content.decode("utf-8")
    existing_backups = state.get("step4_backups")
    saved_old_cmdline = (
        str(existing_backups["boot/firmware/cmdline.txt"])
        if isinstance(existing_backups, dict) and "boot/firmware/cmdline.txt" in existing_backups
        else None
    )

    cmdline_already_written = False
    if saved_old_cmdline is not None:
        expected_new = _rewrite_cmdline(saved_old_cmdline, mbr_hex=mbr_hex, root_uuid=root_uuid)
        expected_new_bytes = expected_new.encode("utf-8")
        saved_old_bytes = saved_old_cmdline.encode("utf-8")
        if current_cmdline == expected_new:
            old_cmdline = saved_old_cmdline
            new_cmdline = expected_new
            new_cmdline_bytes = expected_new_bytes
            cmdline_already_written = True
        elif (
            len(loc.content) == len(saved_old_bytes)
            and expected_new_bytes.startswith(loc.content)
            and loc.content != saved_old_bytes
        ):
            # Interrupted strictly between data sector write and directory entry update
            old_cmdline = saved_old_cmdline
            new_cmdline = expected_new
            new_cmdline_bytes = expected_new_bytes
        else:
            old_cmdline = current_cmdline
            new_cmdline = _rewrite_cmdline(old_cmdline, mbr_hex=mbr_hex, root_uuid=root_uuid)
            new_cmdline_bytes = new_cmdline.encode("utf-8")
    else:
        old_cmdline = current_cmdline
        new_cmdline = _rewrite_cmdline(old_cmdline, mbr_hex=mbr_hex, root_uuid=root_uuid)
        new_cmdline_bytes = new_cmdline.encode("utf-8")

    # Collect other rewritable files recorded by step 0 (always including etc/fstab)
    other_rels = sorted(
        {
            rel
            for rel in [*state.get("mbr_id_files", []), "etc/fstab"]
            if rel != "boot/firmware/cmdline.txt"
        }
    )
    planned_files: list[tuple[str, Path, bytes, bytes]] = []
    for rel in other_rels:
        p = under_root(root, rel)
        if not p.is_file() or p.is_symlink():
            continue
        old_text = p.read_text(encoding="utf-8")
        new_text = _rewrite_mbr_text_file(
            old_text, mbr_hex=mbr_hex, boot_uuid=boot_uuid, root_uuid=root_uuid
        )
        if new_text != old_text:
            planned_files.append((rel, p, old_text.encode("utf-8"), new_text.encode("utf-8")))

    plan = [
        f"Step 4 plan (leave MBR identifier {mbr_hex}):",
        f"  - cmdline.txt on {boot_part_path} (in place, data sector {loc.data_sector} first, "
        f"dir entry sector {loc.dir_entry_sector} second):",
        f"    length {len(loc.content)} -> {len(new_cmdline_bytes)} bytes, "
        f"root=PARTUUID={mbr_hex}-02 -> root=UUID={root_uuid}",
        f"  - Atomic write-sync-rename-sync files ({len(planned_files)}): "
        f"{', '.join(rel for rel, _, _, _ in planned_files)}",
        f"  - Switch cloud-init off, where it is installed ({CLOUD_INIT_DISABLED})",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "cmdline_old_len": len(loc.content),
            "cmdline_new_len": len(new_cmdline_bytes),
            "files": [rel for rel, _, _, _ in planned_files],
        }

    # Record originals in state BEFORE modifying any file so rollback always has exact bytes
    backups = dict(state.get("step4_backups") or {})
    if "boot/firmware/cmdline.txt" not in backups:
        backups["boot/firmware/cmdline.txt"] = old_cmdline
    for rel, _p, old_b, _new_b in planned_files:
        if rel not in backups:
            backups[rel] = old_b.decode("utf-8")
    state["step4_backups"] = backups
    # Recorded before it is done: a way back that finds nothing to remove does no harm.
    if not under_root(root, CLOUD_INIT_DISABLED).exists():
        state["step4_disabled_cloud_init"] = True
    store.save(state, hook=hook)
    _disable_cloud_init(root)

    # 1. Write cmdline.txt in place on the FAT32 volume (data sector first, dir entry second)
    if not cmdline_already_written:
        fat.write_fat32_file_in_place(
            boot_part_path,
            "cmdline.txt",
            new_cmdline_bytes,
            hook=hook,
            hook_prefix="step4.cmdline",
        )

    # 2. Rewrite /etc/fstab and other step-0 files by write-temp, fsync, rename, fsync-dir
    for rel, path, _old_b, new_b in planned_files:
        atomic_write_bytes(
            path,
            new_b,
            hook=hook,
            hook_prefix=f"step4.file:{rel}",
        )

    state["steps"]["4"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "cmdline_data_sector": loc.data_sector,
        "cmdline_dir_entry_sector": loc.dir_entry_sector,
        "files_rewritten": [rel for rel, _, _, _ in planned_files],
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "cmdline_data_sector": loc.data_sector,
        "cmdline_dir_entry_sector": loc.dir_entry_sector,
        "files_rewritten": [rel for rel, _, _, _ in planned_files],
    }


def run_step4_rollback(
    *,
    root: Path,
    disk_path: Path,
    boot_part_path: Path,
    state_dir: Path,
    root_part_path: Path | None = None,
    dumpe2fs_bin: str = "dumpe2fs",
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Restore saved cmdline.txt (in place, dir entry first when shrinking) and atomic fstab."""
    store = StateStore(state_dir)
    state = store.load()
    proc_mounts = under_root(root, "/proc/mounts")
    if memroot.is_device_mounted(boot_part_path, proc_mounts=proc_mounts):
        raise PreconditionError(
            f"refusing to write raw FAT32 sectors: {boot_part_path} is currently mounted "
            "(unmount /boot/firmware first)"
        )
    if state.get("steps", {}).get("5", {}).get("status") == "proven":
        raise PreconditionError(
            "cannot restore MBR PARTUUID boot entries while GPT is active; roll back step 5 first"
        )

    # Always inspect the LIVE disk partition table & fingerprint (never trust state alone, M3/M4)
    fp = state.get("disk_fingerprint")
    sector_size = int(fp.get("sector_size", 512)) if isinstance(fp, dict) else 512
    live_table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if live_table.table_type != "mbr":
        raise PreconditionError(
            f"cannot restore MBR PARTUUID boot entries while live disk holds "
            f"{live_table.table_type} (step 5 may have written GPT before saving state); "
            "roll back step 5 first"
        )
    raw_ids = state.get("gpt_identifiers")
    if isinstance(raw_ids, dict) and raw_ids.get("disk_guid"):
        expected_guid = uuid.UUID(str(raw_ids["disk_guid"]))
        if gpt.has_gpt_header_with_guid(disk_path, expected_guid, sector_size=sector_size):
            raise PreconditionError(
                "cannot restore MBR PARTUUID boot entries while a GPT header from step 5 "
                "still exists on disk; finish step5-rollback first"
            )
    live_boot_uuid = fat.read_fat32_volume_uuid(boot_part_path)
    live_root_uuid: str | None = None
    if root_part_path is not None:
        live_root_uuid = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin).uuid
    live_fp = fingerprint_from_table(
        disk_path,
        live_table,
        boot_fs_uuid=live_boot_uuid,
        root_fs_uuid=live_root_uuid,
    )
    verify_disk_fingerprint(state, live_fp)

    backups = state.get("step4_backups")
    if not isinstance(backups, dict) or "boot/firmware/cmdline.txt" not in backups:
        raise PreconditionError("no saved step 4 backups found in state file")

    saved_cmdline = str(backups["boot/firmware/cmdline.txt"])
    saved_cmdline_bytes = saved_cmdline.encode("utf-8")
    other_backups = sorted(
        (rel, str(text)) for rel, text in backups.items() if rel != "boot/firmware/cmdline.txt"
    )

    plan = [
        f"Step 4 rollback plan for {boot_part_path} and {root}:",
        f"  - Restore cmdline.txt in place ({len(saved_cmdline_bytes)} bytes, "
        "dir entry first when shrinking so intermediate state still names root)",
        f"  - Restore {len(other_backups)} file(s) atomically: "
        f"{', '.join(rel for rel, _ in other_backups)}",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    # Verify shrinking the current line back to saved length still preserves a complete root= token
    loc = fat.locate_fat32_file(boot_part_path, "cmdline.txt")
    if len(saved_cmdline_bytes) < loc.file_size:
        truncated = loc.content[: len(saved_cmdline_bytes)].decode("utf-8", errors="ignore")
        if _ROOT_TOKEN_RE.search(truncated) is None:
            raise PreconditionError(
                "unsafe cmdline.txt rollback: shrinking dir entry would cut current root= token"
            )

    fat.write_fat32_file_in_place(
        boot_part_path,
        "cmdline.txt",
        saved_cmdline_bytes,
        hook=hook,
        hook_prefix="step4_rollback.cmdline",
    )

    for rel, old_text in other_backups:
        atomic_write_bytes(
            under_root(root, rel),
            old_text.encode("utf-8"),
            hook=hook,
            hook_prefix=f"step4_rollback.file:{rel}",
        )
    if state.pop("step4_disabled_cloud_init", False):
        under_root(root, CLOUD_INIT_DISABLED).unlink(missing_ok=True)

    state["steps"]["4"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {
        "status": "rolled_back",
        "restored_files": ["boot/firmware/cmdline.txt", *(rel for rel, _ in other_backups)],
    }
