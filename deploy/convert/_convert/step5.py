"""Step 5: Write the 6-partition GPT in ADR-0044 §5.6 order, and roll it back safely."""

from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from pathlib import Path
from typing import Any

from _convert import ext4, gpt
from _convert.common import (
    ConvertError,
    FingerprintMismatchError,
    KillHook,
    PreconditionError,
    StateStore,
    fingerprint_from_table,
    get_disk_size_bytes,
    require_copies_verified,
    require_no_later_step_active_or_proven,
    require_step_proven,
    utc_now_iso,
    verify_disk_fingerprint,
)


def verify_only_table_sectors_changed(
    before: bytes, after: bytes, *, sector_size: int = 512
) -> None:
    """Assert that *before* and *after* differ ONLY in MBR/primary GPT/backup GPT sectors."""
    if len(before) != len(after):
        raise ConvertError(f"disk image size changed: {len(before)} -> {len(after)}")
    total_sectors = len(before) // sector_size
    ent_sectors = gpt.entry_array_sectors(sector_size)
    middle_start = (2 + ent_sectors) * sector_size
    middle_end = (total_sectors - 1 - ent_sectors) * sector_size
    if before[middle_start:middle_end] != after[middle_start:middle_end]:
        # Locate the first differing sector for diagnostics
        for sec in range(2 + ent_sectors, total_sectors - 1 - ent_sectors):
            off = sec * sector_size
            if before[off : off + sector_size] != after[off : off + sector_size]:
                raise ConvertError(
                    f"detected write outside partition table at LBA {sec} (byte offset {off})"
                )
        raise ConvertError("detected write outside partition table sectors")


def _load_verified_saved_sector0(state: dict[str, Any], sector_size: int) -> bytes:
    """Load the saved original sector 0 and verify its length and SHA-256."""
    raw_path = state.get("saved_sector0_path")
    expected_sha = state.get("saved_sector0_sha256")
    if not isinstance(raw_path, str) or not raw_path:
        raise PreconditionError("saved sector 0 path is missing from conversion state")
    sec0_path = Path(raw_path)
    if not sec0_path.is_file():
        raise PreconditionError(f"saved sector 0 file is missing: {sec0_path}")
    data = sec0_path.read_bytes()
    if len(data) != sector_size:
        raise PreconditionError(
            f"saved sector 0 has {len(data)} bytes, expected {sector_size} bytes"
        )
    actual_sha = hashlib.sha256(data).hexdigest()
    if isinstance(expected_sha, str) and expected_sha and actual_sha != expected_sha:
        raise PreconditionError(
            f"saved sector 0 SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
        )
    return data


def _plan_lines(
    layout: gpt.TargetLayout, identifiers: gpt.GptIdentifiers, disk_path: Path
) -> list[str]:
    """Build a human-readable plan of step 5 before any write happens."""
    lines = [
        f"Step 5 plan for {disk_path}:",
        f"  Disk GUID: {identifiers.disk_guid}",
        "  Write order: backup entries -> backup header -> primary entries -> primary header "
        "-> protective MBR (sector 0 decides)",
        "  Partitions:",
    ]
    for part, pguid in zip(layout.partitions, identifiers.partition_guids, strict=True):
        lines.append(
            f"    #{part.number} {part.label:<8} start={part.start_lba} "
            f"size={part.size_sectors} last={part.last_lba} guid={pguid}"
        )
    return lines


def _verify_uuid_boot(proc_cmdline_path: Path, root_fs_uuid: str) -> None:
    """Verify the running system actually booted on ``root=UUID=<root_fs_uuid>`` (M3)."""
    if not proc_cmdline_path.is_file():
        return
    cmdline = proc_cmdline_path.read_text(encoding="utf-8", errors="replace")
    expected_pat = re.compile(rf"(?:^|\s)root=UUID={re.escape(root_fs_uuid)}(?:\s|$)")
    if expected_pat.search(cmdline) is None:
        raise PreconditionError(
            f"station has not booted onto root=UUID={root_fs_uuid} yet "
            f"({proc_cmdline_path} does not name it); reboot after step 4 before step 5"
        )


def _matches_planned_gpt(
    table: gpt.DiskTable, layout: gpt.TargetLayout, identifiers: gpt.GptIdentifiers
) -> bool:
    """Return True iff *table* is already the exact GPT planned by *layout* and *identifiers*."""
    if table.table_type != "gpt" or table.gpt_disk_guid != identifiers.disk_guid:
        return False
    if len(table.partitions) != len(layout.partitions):
        return False
    for live_p, spec_p, exp_guid in zip(
        table.partitions, layout.partitions, identifiers.partition_guids, strict=True
    ):
        if (
            live_p.number != spec_p.number
            or live_p.start_lba != spec_p.start_lba
            or live_p.size_sectors != spec_p.size_sectors
            or live_p.label != spec_p.label
            or live_p.type_guid != spec_p.type_guid
            or live_p.unique_guid != exp_guid
        ):
            return False
    return True


def _has_lingering_own_gpt_header(
    disk_path: Path, expected_guid: uuid.UUID, *, sector_size: int
) -> bool:
    """Return True iff LBA 1 or last LBA still holds a valid GPT header with *expected_guid*."""
    return gpt.has_gpt_header_with_guid(disk_path, expected_guid, sector_size=sector_size)


def run_step5(
    *,
    disk_path: Path,
    state_dir: Path,
    root_part_path: Path | None = None,
    proc_cmdline_path: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
    live_fs_uuids: tuple[str | None, str | None, int | None, int | None] | None = None,
) -> dict[str, Any]:
    """Execute or preview Step 5 (MBR -> 6-partition GPT in ADR-0044 §5.6 order)."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 4)

    layout = gpt.TargetLayout.from_dict(state["target_layout"])
    rec_fp = state["disk_fingerprint"]
    rec_root_uuid = rec_fp.get("root_fs_uuid")

    # Verify the station rebooted onto root=UUID=<uuid> while still on MBR (M3)
    if proc_cmdline_path is not None and isinstance(rec_root_uuid, str) and rec_root_uuid:
        _verify_uuid_boot(proc_cmdline_path, rec_root_uuid)

    table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)

    boot_uuid = root_uuid = None
    root_bs = root_blocks = None
    if live_fs_uuids is not None:
        boot_uuid, root_uuid, root_bs, root_blocks = live_fs_uuids
    if root_part_path is not None:
        live_ext4 = ext4.inspect_ext4(root_part_path)
        root_uuid = live_ext4.uuid
        root_bs = live_ext4.block_size
        root_blocks = live_ext4.block_count

    p2_bytes = layout.partitions[1].size_sectors * layout.sector_size
    # Check BOTH live ext4 block count (when probed) and recorded block count (H2)
    if (
        isinstance(root_blocks, int)
        and isinstance(root_bs, int)
        and root_blocks * root_bs >= p2_bytes
    ):
        raise PreconditionError(
            f"live ext4 filesystem ({root_blocks * root_bs} bytes) does not fit "
            f"below target partition 2 end ({p2_bytes} bytes); shrink ext4 first"
        )
    rec_blocks = rec_fp.get("root_block_count")
    rec_bs = rec_fp.get("root_block_size")
    if isinstance(rec_blocks, int) and isinstance(rec_bs, int) and rec_blocks * rec_bs > p2_bytes:
        raise PreconditionError(
            f"ext4 filesystem ({rec_blocks * rec_bs} bytes) exceeds target partition 2 "
            f"({p2_bytes} bytes); run step 3 shrink first"
        )

    # Support idempotent resume after a kill between protective MBR write and state.save() (M3)
    resuming_completed_gpt = False
    if isinstance(state.get("gpt_identifiers"), dict):
        identifiers = gpt.GptIdentifiers.from_dict(state["gpt_identifiers"])
        if table.table_type == "gpt" and _matches_planned_gpt(table, layout, identifiers):
            resuming_completed_gpt = True
    else:
        identifiers = gpt.generate_gpt_identifiers(len(layout.partitions))

    if not resuming_completed_gpt:
        live_fp = fingerprint_from_table(
            disk_path,
            table,
            boot_fs_uuid=boot_uuid,
            root_fs_uuid=root_uuid,
            root_block_size=root_bs,
            root_block_count=root_blocks,
        )
        verify_disk_fingerprint(state, live_fp)

        if table.table_type != "mbr":
            raise PreconditionError(
                f"step 5 expects an MBR table before conversion, found {table.table_type}"
            )

        saved_sec0 = _load_verified_saved_sector0(state, layout.sector_size)
        with disk_path.open("rb") as fh:
            live_sec0 = fh.read(layout.sector_size)
        if live_sec0 != saved_sec0:
            raise PreconditionError("live sector 0 does not match saved sector 0 backup")

    plan = _plan_lines(layout, identifiers, disk_path)
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "gpt_identifiers": identifiers.to_dict(),
        }

    if not resuming_completed_gpt:
        # Persist the generated random identifiers BEFORE touching the disk
        if state.get("gpt_identifiers") is None:
            state["gpt_identifiers"] = identifiers.to_dict()
            store.save(state, hook=hook)

        gpt.write_gpt_in_order(disk_path, layout, identifiers, hook=hook)

    after_table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    if not _matches_planned_gpt(after_table, layout, identifiers):
        raise PreconditionError("post-write GPT verification failed")

    state["disk_fingerprint"]["table_type"] = "gpt"
    state["disk_fingerprint"]["mbr_disk_id"] = None
    state["disk_fingerprint"]["gpt_disk_guid"] = str(identifiers.disk_guid)
    state["disk_fingerprint"]["partitions"] = [
        {
            "number": p.number,
            "start_lba": p.start_lba,
            "size_sectors": p.size_sectors,
        }
        for p in after_table.partitions
    ]
    state["steps"]["5"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "disk_guid": str(identifiers.disk_guid),
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "disk_guid": str(identifiers.disk_guid),
        "partitions": len(after_table.partitions),
    }


def run_step5_data_type(*, disk_path: Path, state_dir: Path, apply: bool = False) -> dict[str, Any]:
    """Give ``data`` the type "basic data" on a disk that step 5 left with the Linux type.

    Needed once, for a station converted up to step 5 before the counting of the firmware
    was known (:func:`gpt.firmware_partition_number`). Changes one type and nothing else;
    a second run after a stop at any point completes it.
    """
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 5)
    require_no_later_step_active_or_proven(state, 6, action="change the type of data")
    old = gpt.TargetLayout.from_dict(state["target_layout"])
    parts = list(old.partitions)
    parts[1] = dataclasses.replace(parts[1], type_guid=gpt.GUID_BASIC_DATA)
    new = dataclasses.replace(old, partitions=tuple(parts))
    identifiers = gpt.GptIdentifiers.from_dict(state["gpt_identifiers"])

    table = gpt.parse_disk_table(disk_path, sector_size=old.sector_size)
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))
    done = _matches_planned_gpt(table, new, identifiers)
    if not done and not _matches_planned_gpt(table, old, identifiers):
        raise PreconditionError(
            "the live GPT is neither the one step 5 wrote nor the corrected one"
        )

    print(f"Step 5 correction for {disk_path}: type of partition 2 (data)")
    print(
        f"  {table.partitions[1].type_guid} -> {gpt.GUID_BASIC_DATA}" + (" (done)" if done else "")
    )
    print("  Every number, start, size, label and unique GUID stays; no file system is touched")
    if not apply:
        return {"status": "dry_run", "changed": not done}
    if not done:
        gpt.rewrite_gpt_types(disk_path, new, identifiers)
    after = gpt.parse_disk_table(disk_path, sector_size=new.sector_size)
    if not _matches_planned_gpt(after, new, identifiers):
        raise PreconditionError("post-write GPT verification failed")
    state["target_layout"] = new.to_dict()
    store.save(state)
    return {
        "status": "corrected",
        "changed": not done,
        "firmware_numbers": {
            p.label: gpt.firmware_partition_number(after, p.number) for p in after.partitions
        },
    }


def run_step5_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    root_part_path: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Restore saved sector 0 first and clear both GPT copies, strictly gated on this disk (H2)."""
    store = StateStore(state_dir)
    state = store.load()
    require_no_later_step_active_or_proven(state, 5, action="roll back step 5")
    layout = gpt.TargetLayout.from_dict(state["target_layout"])
    saved_sec0 = _load_verified_saved_sector0(state, layout.sector_size)

    # 1. Verify disk size matches the recorded disk (refuse foreign disks!)
    rec_fp = state.get("disk_fingerprint", {})
    live_size = get_disk_size_bytes(disk_path)
    if rec_fp.get("disk_size_bytes") != live_size:
        raise FingerprintMismatchError(
            f"disk_size_bytes mismatch: recorded={rec_fp.get('disk_size_bytes')!r}, "
            f"live={live_size!r}"
        )

    # 2. Require recorded GPT identifiers (refuse if step 5 never wrote a GPT!)
    raw_ids = state.get("gpt_identifiers")
    if not isinstance(raw_ids, dict) or not raw_ids.get("disk_guid"):
        raise PreconditionError(
            "step 5 has no recorded GPT identifiers; refusing to clear GPT sectors on this disk"
        )
    expected_guid = uuid.UUID(str(raw_ids["disk_guid"]))

    # 3. Inspect live partition table and verify it holds THIS conversion's GPT
    #    (or is an interrupted rollback whose sector 0 is already restored while our own
    #    GPT header still lingers at LBA 1 / last LBA).
    only_state_missing = False
    live_table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    if live_table.table_type == "gpt":
        if live_table.gpt_disk_guid != expected_guid:
            raise FingerprintMismatchError(
                f"gpt_disk_guid mismatch: recorded={expected_guid}, live={live_table.gpt_disk_guid}"
            )
    else:
        with disk_path.open("rb") as fh:
            live_sec0 = fh.read(layout.sector_size)
        own_header_left = _has_lingering_own_gpt_header(
            disk_path, expected_guid, sector_size=layout.sector_size
        )
        # A rollback that was cut off after its last write: the disk is done, the state is not.
        only_state_missing = (
            live_sec0 == saved_sec0
            and not own_header_left
            and state.get("steps", {}).get("5", {}).get("status") == "proven"
        )
        if live_sec0 != saved_sec0 or not (own_header_left or only_state_missing):
            raise PreconditionError(
                "disk does not hold this conversion's GPT (found MBR without matching GPT header); "
                "refusing to overwrite sectors"
            )

    # 4. If root_part_path is provided, verify live ext4 does not overlap the backup GPT area
    if root_part_path is not None:
        live_ext4 = ext4.inspect_ext4(root_part_path)
        p2_start_bytes = layout.partitions[1].start_lba * layout.sector_size
        backup_start_bytes = (
            layout.total_sectors - 1 - layout.entry_array_sectors
        ) * layout.sector_size
        if p2_start_bytes + live_ext4.block_count * live_ext4.block_size > backup_start_bytes:
            raise PreconditionError(
                "live ext4 filesystem extends into backup GPT area; refusing to zero tail sectors"
            )

    plan = [
        f"Step 5 rollback plan for {disk_path}:",
        f"  Verified target GPT Disk GUID: {expected_guid}",
        "  1. Write saved original sector 0 (MBR) back to LBA 0 and fsync (deciding sector)",
        "  2. Zero primary GPT header (LBA 1) and entries (LBA 2..33) and fsync",
        "  3. Zero backup GPT entries and header at end of disk and fsync",
    ]
    if only_state_missing:
        plan = [
            f"Step 5 rollback plan for {disk_path}:",
            "  The disk already holds the saved MBR and no GPT; only the state file is updated",
        ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    if not only_state_missing:
        gpt.rollback_gpt_in_order(disk_path, saved_sec0, sector_size=layout.sector_size, hook=hook)

    after_table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    if after_table.table_type != "mbr":
        raise PreconditionError("post-rollback verification did not find restored MBR")

    state["disk_fingerprint"]["table_type"] = "mbr"
    state["disk_fingerprint"]["mbr_disk_id"] = (
        f"{after_table.mbr_disk_id:08x}" if after_table.mbr_disk_id is not None else None
    )
    state["disk_fingerprint"]["gpt_disk_guid"] = None
    state["disk_fingerprint"]["partitions"] = [
        {
            "number": p.number,
            "start_lba": p.start_lba,
            "size_sectors": p.size_sectors,
        }
        for p in after_table.partitions
    ]
    state["steps"]["5"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {
        "status": "rolled_back",
        "mbr_disk_id": state["disk_fingerprint"]["mbr_disk_id"],
    }
