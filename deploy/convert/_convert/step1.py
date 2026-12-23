"""Step 1: Dry run of the memory system — strictly read-only, dead-man timer untouched (R5)."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

from _convert import common, ext4, gpt, memroot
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


def compute_step1_proof_token(
    nonce: str, disk_fingerprint: dict[str, Any], elapsed_s: float = 0.0
) -> str:
    """Compute a 64-hex proof token encoding ``elapsed_s`` and binding the dry run to disk state."""
    elapsed_ms = max(0, min(0xFFFFFFFF, round(elapsed_s * 1000)))
    prefix = f"{elapsed_ms:08x}"
    fp_canonical = json.dumps(disk_fingerprint, sort_keys=True, separators=(",", ":"))
    raw = f"silvasonic-step1-proven:v1:{nonce}:{prefix}:{fp_canonical}".encode()
    mac = hashlib.sha256(raw).hexdigest()[:56]
    return prefix + mac


def verify_step1_proof_token(token: str, nonce: str, disk_fingerprint: dict[str, Any]) -> float:
    """Verify a Step 1 proof token and return the encoded ``elapsed_s`` (R3 L5)."""
    cleaned = token.strip().lower()
    if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
        raise PreconditionError("step 1 proof token does not match the prepared dry-run session")
    prefix = cleaned[:8]
    elapsed_ms = int(prefix, 16)
    expected = compute_step1_proof_token(nonce, disk_fingerprint, elapsed_ms / 1000.0)
    if not hmac.compare_digest(cleaned, expected):
        raise PreconditionError("step 1 proof token does not match the prepared dry-run session")
    return round(elapsed_ms / 1000.0, 3)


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
    """Host phase of Step 1: record nonce, build /run/nextroot, and enter via soft-reboot."""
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

    if apply:
        # Persist a fresh random nonce in on-disk state BEFORE staging state into /run/nextroot
        # so the read-only dry run inside RAM can prove itself after the kernel reboot (H3).
        nonce = secrets.token_hex(32)
        state["step1_pending"] = {
            "nonce": nonce,
            "prepared_at": utc_now_iso(),
        }
        store.save(state, hook=hook)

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
            nextroot=nextroot,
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
        "  - Free the partition from the old system's swap devices, as step 3 will",
        "  - Run strictly read-only check: e2fsck -f -n (disk never opened for writing)",
        "  - Print proof token for post-reboot confirmation and reboot to today's system",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, "deadman_timer_active": timer_active}

    # Step 3 needs the partition for itself. Whether it gets it is what this rehearsal shows.
    memroot.release_root_partition(root_part_path, memroot_root=memroot_root)

    t0 = time.monotonic()
    fsck_res = ext4.run_e2fsck(
        root_part_path,
        read_only=True,
        force=True,
        e2fsck_bin=e2fsck_bin,
    )
    elapsed_s = round(time.monotonic() - t0, 3)

    # With -n, e2fsck never writes; 0 means clean, 4 means errors were detected read-only.
    if fsck_res.returncode != 0:
        raise ConvertError(
            f"step 1 read-only e2fsck failed: rc={fsck_res.returncode} "
            f"({fsck_res.outcome.value}): {fsck_res.stderr.strip()}"
        )

    pending = state.get("step1_pending")
    nonce = str(pending["nonce"]) if isinstance(pending, dict) and pending.get("nonce") else ""
    proof_token = compute_step1_proof_token(nonce, state["disk_fingerprint"], elapsed_s)

    state["steps"]["1"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "elapsed_s": elapsed_s,
        "e2fsck": ext4.summarize_e2fsck_result(fsck_res),
        "deadman_timer_stopped": False,
        "proof_token": proof_token,
    }
    store.save(state, hook=hook)

    print(f"Step 1 dry-run passed in {elapsed_s}s (e2fsck -f -n: clean).")
    print(f"Step 1 proof token (record on host after reboot): {proof_token}")

    if trigger_reboot:
        common.notice_before_reboot()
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
        "proof_token": proof_token,
    }


def run_step1_confirm(
    *,
    state_dir: Path,
    proof_token: str,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Host post-reboot phase of Step 1: validate proof token from memroot and persist on disk."""
    store = StateStore(state_dir)
    state = store.load()
    require_step_proven(state, 0)
    require_copies_verified(state)

    pending = state.get("step1_pending")
    if not isinstance(pending, dict) or not isinstance(pending.get("nonce"), str):
        raise PreconditionError(
            "no pending step 1 session in state; run step1 --phase prepare --apply first"
        )
    verified_elapsed_s = verify_step1_proof_token(
        proof_token, pending["nonce"], state["disk_fingerprint"]
    )

    print(
        f"Will record Step 1 dry run as proven in persistent on-disk state "
        f"(elapsed_s={verified_elapsed_s})."
    )
    if not apply:
        return {"status": "dry_run", "elapsed_s": verified_elapsed_s}

    state["steps"]["1"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "elapsed_s": verified_elapsed_s,
        "deadman_timer_stopped": False,
        "confirmed_via_proof": True,
    }
    state.pop("step1_pending", None)
    store.save(state, hook=hook)
    return {"status": "proven", "elapsed_s": verified_elapsed_s, "confirmed_via_proof": True}
