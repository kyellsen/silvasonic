"""Step 5: Write the 6-partition GPT in ADR-0044 §5.6 order, and roll it back."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from _convert.common import (
    KillHook,
    PreconditionError,
    StateStore,
    fingerprint_from_table,
    require_copies_verified,
    require_step_proven,
    utc_now_iso,
    verify_disk_fingerprint,
)
from _convert.gpt import (
    GptIdentifiers,
    TargetLayout,
    generate_gpt_identifiers,
    parse_disk_table,
    rollback_gpt_in_order,
    write_gpt_in_order,
)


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


def _plan_lines(layout: TargetLayout, identifiers: GptIdentifiers, disk_path: Path) -> list[str]:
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


def run_step5(
    *,
    disk_path: Path,
    state_dir: Path,
    apply: bool = False,
    hook: KillHook | None = None,
    live_fs_uuids: tuple[str | None, str | None, int | None, int | None] | None = None,
) -> dict[str, Any]:
    """Execute or preview Step 5 (MBR -> 6-partition GPT in ADR-0044 §5.6 order)."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 4)

    layout = TargetLayout.from_dict(state["target_layout"])
    table = parse_disk_table(disk_path, sector_size=layout.sector_size)

    boot_uuid = root_uuid = None
    root_bs = root_blocks = None
    if live_fs_uuids is not None:
        boot_uuid, root_uuid, root_bs, root_blocks = live_fs_uuids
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

    # Ensure saved sector 0 exists and matches current live sector 0 before writing
    saved_sec0 = _load_verified_saved_sector0(state, layout.sector_size)
    with disk_path.open("rb") as fh:
        live_sec0 = fh.read(layout.sector_size)
    if live_sec0 != saved_sec0:
        raise PreconditionError("live sector 0 does not match saved sector 0 backup")

    # Confirm the recorded ext4 size fits strictly inside target partition 2
    rec_fp = state["disk_fingerprint"]
    rec_blocks = rec_fp.get("root_block_count")
    rec_bs = rec_fp.get("root_block_size")
    p2_bytes = layout.partitions[1].size_sectors * layout.sector_size
    if isinstance(rec_blocks, int) and isinstance(rec_bs, int) and rec_blocks * rec_bs > p2_bytes:
        raise PreconditionError(
            f"ext4 filesystem ({rec_blocks * rec_bs} bytes) exceeds target partition 2 "
            f"({p2_bytes} bytes); run step 3 shrink first"
        )

    # Generate random GPT identifiers ONCE and reuse on any retry
    if isinstance(state.get("gpt_identifiers"), dict):
        identifiers = GptIdentifiers.from_dict(state["gpt_identifiers"])
    else:
        identifiers = generate_gpt_identifiers(len(layout.partitions))

    plan = _plan_lines(layout, identifiers, disk_path)
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "gpt_identifiers": identifiers.to_dict(),
        }

    # Persist the generated random identifiers BEFORE touching the disk
    if state.get("gpt_identifiers") is None:
        state["gpt_identifiers"] = identifiers.to_dict()
        store.save(state, hook=hook)

    write_gpt_in_order(disk_path, layout, identifiers, hook=hook)

    # Verify newly written GPT by re-parsing
    after_table = parse_disk_table(disk_path, sector_size=layout.sector_size)
    if after_table.table_type != "gpt" or after_table.gpt_disk_guid != identifiers.disk_guid:
        raise PreconditionError("post-write GPT verification failed")

    # Update state fingerprint to reflect the proven GPT table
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


def run_step5_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Restore saved sector 0 first and clear both GPT copies (ADR-0044 §5.6)."""
    store = StateStore(state_dir)
    state = store.load()
    layout = TargetLayout.from_dict(state["target_layout"])
    saved_sec0 = _load_verified_saved_sector0(state, layout.sector_size)

    plan = [
        f"Step 5 rollback plan for {disk_path}:",
        "  1. Write saved original sector 0 (MBR) back to LBA 0 and fsync (deciding sector)",
        "  2. Zero primary GPT header (LBA 1) and entries (LBA 2..33) and fsync",
        "  3. Zero backup GPT header and entries at end of disk and fsync",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    rollback_gpt_in_order(disk_path, saved_sec0, sector_size=layout.sector_size, hook=hook)

    after_table = parse_disk_table(disk_path, sector_size=layout.sector_size)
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
