"""Step 1: Dry run of the memory system — strictly read-only, dead-man timer untouched (R5)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

from _convert import ext4, gpt, memroot
from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    fingerprint_from_table,
    require_copies_verified,
    require_step_proven,
    utc_now_iso,
    verify_disk_fingerprint,
)


def run_step1_prepare(
    *,
    root: Path,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    convert_src_dir: Path,
    nextroot: Path = memroot.DEFAULT_NEXTROOT,
    systemctl_bin: str = "systemctl",
    swapoff_bin: str = "swapoff",
    apply: bool = False,
    trigger_soft_reboot: bool = True,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Host phase of Step 1: verify preconditions, build /run/nextroot, and soft-reboot."""
    store = StateStore(state_dir)
    state = store.load()
    require_step_proven(state, 0)
    require_copies_verified(state)

    table = gpt.parse_disk_table(disk_path)
    ext4_info = ext4.inspect_ext4(root_part_path)
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        root_fs_uuid=ext4_info.uuid,
        root_block_size=ext4_info.block_size,
        root_block_count=ext4_info.block_count,
    )
    verify_disk_fingerprint(state, live_fp)

    build_res = memroot.build_memroot(
        root=root,
        nextroot=nextroot,
        convert_src_dir=convert_src_dir,
        state_dir=state_dir,
        mode="dry_run",
        apply=apply,
        hook=hook,
    )
    if not apply:
        return {"status": "dry_run", "memroot": build_res}

    if trigger_soft_reboot:
        memroot.enter_soft_reboot(
            systemctl_bin=systemctl_bin,
            swapoff_bin=swapoff_bin,
            apply=True,
        )
    return {"status": "memroot_ready", "memroot": build_res}


def run_step1_verify(
    *,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    memroot_root: Path = Path("/"),
    systemctl_bin: str = "systemctl",
    e2fsck_bin: str = "e2fsck",
    dumpe2fs_bin: str = "dumpe2fs",
    apply: bool = False,
    trigger_reboot: bool = True,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Inside-memory-system phase of Step 1: strictly read-only check, timer NEVER stopped (R5)."""
    store = StateStore(state_dir)
    state = store.load()
    require_step_proven(state, 0)
    require_copies_verified(state)

    marker_path = memroot_root / memroot.MEMROOT_MARKER_REL
    if not marker_path.is_file():
        raise PreconditionError(
            f"step 1 verify must run inside the memory system ({marker_path} missing)"
        )

    # Check dead-man timer is running — and NEVER stop it in step 1!
    timer_active = memroot.is_deadman_timer_active(systemctl_bin=systemctl_bin)
    if not timer_active:
        raise PreconditionError(
            f"{memroot.DEADMAN_TIMER_UNIT} is not active inside the memory system"
        )

    # Confirm root partition is NOT mounted / busy (A-25)
    proc_mounts = memroot_root / "proc" / "mounts"
    if memroot.is_device_mounted(root_part_path, proc_mounts=proc_mounts):
        raise PreconditionError(
            f"root partition {root_part_path} is still mounted inside memory system (A-25 failed)"
        )

    table = gpt.parse_disk_table(disk_path)
    ext4_info = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin)
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        root_fs_uuid=ext4_info.uuid,
        root_block_size=ext4_info.block_size,
        root_block_count=ext4_info.block_count,
    )
    verify_disk_fingerprint(state, live_fp)

    plan = [
        f"Step 1 dry-run verification plan on {root_part_path}:",
        "  - Dead-man timer remains ACTIVE (never stopped in step 1)",
        "  - Run strictly read-only check: e2fsck -f -n (disk never opened for writing)",
        "  - Record dry-run duration and trigger plain reboot back to today's system",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, "deadman_timer_active": timer_active}

    t0 = time.monotonic()
    fsck_res = ext4.run_e2fsck(
        root_part_path,
        read_only=True,
        force=True,
        e2fsck_bin=e2fsck_bin,
    )
    elapsed_s = round(time.monotonic() - t0, 3)

    if fsck_res.returncode not in (0, 1):
        raise ConvertError(
            f"step 1 read-only e2fsck failed: rc={fsck_res.returncode} "
            f"({fsck_res.outcome.value}): {fsck_res.stderr.strip()}"
        )

    state["steps"]["1"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "elapsed_s": elapsed_s,
        "e2fsck": ext4.summarize_e2fsck_result(fsck_res),
        "deadman_timer_stopped": False,
    }
    store.save(state, hook=hook)

    if trigger_reboot:
        proc = subprocess.run(
            [systemctl_bin, "reboot"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            raise ConvertError(
                f"systemctl reboot failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )

    return {
        "status": "proven",
        "elapsed_s": elapsed_s,
        "e2fsck": ext4.summarize_e2fsck_result(fsck_res),
        "deadman_timer_stopped": False,
    }
