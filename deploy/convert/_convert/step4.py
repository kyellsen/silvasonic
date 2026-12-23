"""Step 4: Leave the MBR identifier (in-place FAT32 cmdline.txt + atomic /etc/fstab) (R9)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from _convert import fat, gpt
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


def run_step4(
    *,
    root: Path,
    disk_path: Path,
    boot_part_path: Path,
    state_dir: Path,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Rewrite cmdline.txt in place on FAT32 (data first, dir entry second) and fstab atomically."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 3)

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

    table = gpt.parse_disk_table(disk_path, sector_size=int(fp.get("sector_size", 512)))
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        boot_fs_uuid=boot_uuid,
        root_fs_uuid=root_uuid,
    )
    verify_disk_fingerprint(state, live_fp)

    # Read current cmdline.txt directly from the FAT32 boot partition
    loc = fat.locate_fat32_file(boot_part_path, "cmdline.txt")
    old_cmdline = loc.content.decode("utf-8")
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
    store.save(state, hook=hook)

    # 1. Write cmdline.txt in place on the FAT32 volume (data sector first, dir entry second)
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
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Restore saved cmdline.txt (in place, dir entry first when shrinking) and atomic fstab."""
    store = StateStore(state_dir)
    state = store.load()
    if state.get("steps", {}).get("5", {}).get("status") == "proven":
        raise PreconditionError(
            "cannot restore MBR PARTUUID boot entries while GPT is active; roll back step 5 first"
        )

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

    state["steps"]["4"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {
        "status": "rolled_back",
        "restored_files": ["boot/firmware/cmdline.txt", *(rel for rel, _ in other_backups)],
    }
