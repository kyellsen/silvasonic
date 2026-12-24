"""Step 3: Tail thinning, memory-system entry, dead-man stop, and ext4 shrink (R4, R7, R8, R11)."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import secrets
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from _convert import common, ext4, gpt, memroot, thinning
from _convert.common import (
    DEFAULT_MAX_TAIL_MOVE_BYTES,
    ConvertError,
    KillHook,
    PreconditionError,
    SimulatedKillError,
    StateStore,
    emit_kill_point,
    fingerprint_from_table,
    require_copies_verified,
    require_step_proven,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

#: Fallback reboot guard timer armed in PID 1 before stopping the 20-min dead-man timer.
FALLBACK_REBOOT_GUARD_UNIT = "silvasonic-convert-shrink-guard"
DEFAULT_FALLBACK_REBOOT_MINUTES = 120
MIN_FALLBACK_REBOOT_MINUTES = 30
MAX_FALLBACK_REBOOT_MINUTES = 360


def compute_fallback_reboot_minutes(
    state: dict[str, Any],
    *,
    min_minutes: int = MIN_FALLBACK_REBOOT_MINUTES,
    max_minutes: int = MAX_FALLBACK_REBOOT_MINUTES,
) -> int:
    """Derive PID 1 fallback reboot guard timeout from Step 0's timed ``fsck_ro_elapsed_s`` (L2).

    Provides generous headroom (``12 * fsck_ro_elapsed_s + 30 min``, clamped to
    ``[min_minutes, max_minutes]``) so PID 1 never forces a reboot during a healthy
    ``resize2fs`` while still recovering if ``convert.py`` is killed.
    """
    step0_info = state.get("steps", {}).get("0")
    raw_elapsed = step0_info.get("fsck_ro_elapsed_s") if isinstance(step0_info, dict) else None
    if not isinstance(raw_elapsed, (int, float)) or raw_elapsed <= 0:
        return DEFAULT_FALLBACK_REBOOT_MINUTES
    derived_s = float(raw_elapsed) * 12.0 + 30.0 * 60.0
    derived_min = math.ceil(derived_s / 60.0)
    return max(min_minutes, min(max_minutes, derived_min))


def verify_disk_for_shrink(
    state: dict[str, Any], live_fp: dict[str, Any], new_fs_blocks: int
) -> None:
    """Compare the disk with step 0, and let a shrink that was cut off be run again.

    A power cut after the last write of ``resize2fs``, or a repair at the next boot that
    completes it, leaves the file system at its new size and no proof. Only a prepared step 3
    can have done that; running it again checks the file system and gives the proof.
    """
    if (
        isinstance(state.get("step3_pending"), dict)
        and live_fp.get("root_block_count") == new_fs_blocks
    ):
        print("Note: the file system already has its new size; an earlier shrink was cut off.")
        live_fp = {**live_fp, "root_block_count": None}
    verify_disk_fingerprint(state, live_fp)


#: The token beside today's ``state.json``, written by the memory system after a clean shrink.
STEP3_PROOF_FILE = "step3.proof"


def compute_step3_proof_token(
    nonce: str,
    disk_fingerprint: dict[str, Any],
    target_blocks: int,
    elapsed_s: float = 0.0,
) -> str:
    """Compute a 64-hex proof token binding a clean post-shrink check and ``elapsed_s`` (M2/L5)."""
    elapsed_ms = max(0, min(0xFFFFFFFF, round(elapsed_s * 1000)))
    prefix = f"{elapsed_ms:08x}"
    fp_canonical = json.dumps(disk_fingerprint, sort_keys=True, separators=(",", ":"))
    raw = (f"silvasonic-step3-proven:v1:{nonce}:{target_blocks}:{prefix}:{fp_canonical}").encode()
    mac = hashlib.sha256(raw).hexdigest()[:56]
    return prefix + mac


def verify_step3_proof_token(
    token: str,
    nonce: str,
    disk_fingerprint: dict[str, Any],
    target_blocks: int,
) -> float:
    """Verify a Step 3 proof token and return the encoded ``elapsed_s`` (R3 M2/L5)."""
    cleaned = token.strip().lower()
    if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
        raise PreconditionError(
            "step 3 proof token does not match the prepared shrink session "
            "(do not confirm if post-shrink e2fsck failed)"
        )
    prefix = cleaned[:8]
    elapsed_ms = int(prefix, 16)
    expected = compute_step3_proof_token(
        nonce, disk_fingerprint, target_blocks, elapsed_ms / 1000.0
    )
    if not hmac.compare_digest(cleaned, expected):
        raise PreconditionError(
            "step 3 proof token does not match the prepared shrink session "
            "(do not confirm if post-shrink e2fsck failed)"
        )
    return round(elapsed_ms / 1000.0, 3)


def _keep_proof_on_disk(
    root_part_path: Path, memroot_root: Path, proof_token: str, *, mount_bin: str, umount_bin: str
) -> bool:
    """Write the token into today's state directory, so that a lost connection does not lose it.

    The file system was just checked and the reboot mounts it anyway. Nothing depends on this:
    whatever fails here, the operator still has the printed token.
    """
    mountpoint = memroot_root / "run" / "silvasonic-convert-root"
    mounted = False
    try:
        mountpoint.mkdir(parents=True, exist_ok=True)
        mount = [mount_bin, "-t", "ext4", str(root_part_path), str(mountpoint)]
        subprocess.run(mount, capture_output=True, check=True, timeout=60)
        mounted = True
        state_dir = mountpoint / common.DEFAULT_STATE_DIR.relative_to("/")
        if not state_dir.is_dir():
            return False
        common.atomic_write_bytes(
            state_dir / STEP3_PROOF_FILE, f"{proof_token}\n".encode(), mode=0o600
        )
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        with contextlib.suppress(OSError):
            print(f"Could not keep the proof token on the disk: {exc}", file=sys.stderr)
        return False
    finally:
        if mounted:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [umount_bin, str(mountpoint)], capture_output=True, check=False, timeout=60
                )


def _arm_fallback_reboot_guard(
    *,
    systemd_run_bin: str,
    systemctl_bin: str,
    memroot_root: Path,
    timeout_minutes: int = DEFAULT_FALLBACK_REBOOT_MINUTES,
) -> bool:
    """Arm an independent PID 1 reboot timer so even SIGKILL/OOM of convert.py still reboots.

    Runs on any real systemd host (``/run/systemd/system`` present) or whenever an
    explicit *systemd_run_bin* is supplied by caller/tests.
    """
    is_live_systemd = (memroot_root / "run/systemd/system").is_dir()
    if systemd_run_bin == "systemd-run" and not is_live_systemd:
        return False
    cmd = [
        systemd_run_bin,
        f"--unit={FALLBACK_REBOOT_GUARD_UNIT}",
        f"--on-active={timeout_minutes}min",
        "--timer-property=AccuracySec=1s",
        "--description=Silvasonic fallback reboot guard during Step 3 shrink",
        systemctl_bin,
        "reboot",
        "--force",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise PreconditionError(
            f"failed to arm fallback reboot guard timer via {systemd_run_bin}: "
            f"rc={proc.returncode} stderr={proc.stderr.strip()!r}"
        )
    return True


def _force_or_plain_reboot(systemctl_bin: str) -> None:
    """Reboot the station, falling back to ``systemctl reboot --force`` if needed."""
    proc = subprocess.run([systemctl_bin, "reboot"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        subprocess.run(
            [systemctl_bin, "reboot", "--force"],
            capture_output=True,
            text=True,
            check=False,
        )


def run_step3_prepare(
    *,
    root: Path,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    convert_src_dir: Path,
    nextroot: Path = memroot.DEFAULT_NEXTROOT,
    keep_paths: Sequence[Path] = (),
    data_root_rel: str = "var/lib/silvasonic",
    janitor_python: str = thinning.DEFAULT_JANITOR_PYTHON,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_MOVE_BYTES,
    systemctl_bin: str = "systemctl",
    swapoff_bin: str = "swapoff",
    skip_thinning: bool = False,
    apply: bool = False,
    trigger_soft_reboot: bool = True,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Host phase of Step 3: thin via Janitor, enforce 2 GiB gate, build memroot, soft-reboot."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 2)

    layout = gpt.TargetLayout.from_dict(state["target_layout"])
    table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    ext4_info = ext4.inspect_ext4(root_part_path)
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        root_fs_uuid=ext4_info.uuid,
        root_block_size=ext4_info.block_size,
        root_block_count=ext4_info.block_count,
    )
    verify_disk_for_shrink(state, live_fp, layout.new_fs_blocks)

    thin_res: dict[str, Any] | None = None
    recordings_dir = under_root(root, f"{data_root_rel}/recorder")
    effective_keeps, used_recorded_keeps = common.merge_and_enforce_recorded_keeps(
        state,
        keep_paths,
        root_dir=root,
        recorder_dir=recordings_dir,
    )
    if used_recorded_keeps:
        print(
            f"Using {len(effective_keeps.recording_entries) + len(effective_keeps.external_dirs)} "
            "recorded --keep entry/entries from step 0 state."
        )
    if effective_keeps.external_dirs:
        for ext_d in effective_keeps.external_dirs:
            print(
                f"Kept external directory (never thinned, counted as used): "
                f"{ext_d['abs_path']} ({ext_d['file_count']} file(s), {ext_d['total_bytes']} bytes)"
            )
    if not skip_thinning:
        db_path = under_root(root, f"{data_root_rel}/database/silvasonic.db")
        thin_res = thinning.run_thinning(
            root_part_path=root_part_path,
            recordings_dir=recordings_dir,
            db_path=db_path,
            new_block_count=layout.new_fs_blocks,
            keep_paths=effective_keeps.all_resolved_paths,
            root=root,
            janitor_python=janitor_python,
            max_tail_bytes=max_tail_bytes,
            apply=apply,
            hook=hook,
        )

    # On dry-run preview (apply=False), thinning has not run yet — report current tail size
    # without aborting so the operator can read the full plan (R2 L2). On --apply, strictly
    # enforce the 2 GiB tail gate from block bitmaps before entering the memory system (R7).
    if apply:
        tail_check = thinning.assert_tail_within_limit(
            root_part_path,
            new_block_count=layout.new_fs_blocks,
            max_tail_bytes=max_tail_bytes,
        )
    else:
        tail_info = ext4.inspect_ext4(root_part_path, new_block_count=layout.new_fs_blocks)
        used_tail_bytes = tail_info.used_blocks_behind_target * tail_info.block_size
        exceeds = used_tail_bytes > max_tail_bytes
        tail_check = {
            "used_tail_blocks": tail_info.used_blocks_behind_target,
            "used_tail_bytes": used_tail_bytes,
            "max_tail_bytes": max_tail_bytes,
            "exceeds_limit": exceeds,
        }
        if exceeds:
            print(
                f"Note (dry-run preview): current pre-thinning tail is {used_tail_bytes} bytes "
                f"(above {max_tail_bytes} bytes limit); thinning will run on --apply and the "
                "2 GiB gate is enforced after thinning before entering /run/nextroot."
            )

    if apply:
        (state_dir / STEP3_PROOF_FILE).unlink(missing_ok=True)  # of an earlier session
        state["step3_pending"] = {
            "nonce": secrets.token_hex(32),
            "target_blocks": layout.new_fs_blocks,
            "prepared_at": utc_now_iso(),
        }
        store.save(state, hook=hook)

    build_res = memroot.build_memroot(
        root=root,
        nextroot=nextroot,
        convert_src_dir=convert_src_dir,
        state_dir=state_dir,
        mode="shrink",
        apply=apply,
        hook=hook,
    )
    if not apply:
        return {
            "status": "dry_run",
            "thinning": thin_res,
            "tail_check": tail_check,
            "memroot": build_res,
        }

    if trigger_soft_reboot:
        memroot.enter_soft_reboot(
            nextroot=nextroot,
            systemctl_bin=systemctl_bin,
            swapoff_bin=swapoff_bin,
            apply=True,
        )
    return {
        "status": "memroot_ready",
        "thinning": thin_res,
        "tail_check": tail_check,
        "memroot": build_res,
    }


def run_step3_execute(
    *,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    memroot_root: Path = Path("/"),
    confirm_memroot: bool = False,
    apply: bool = False,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_MOVE_BYTES,
    systemctl_bin: str = "systemctl",
    systemd_run_bin: str = "systemd-run",
    fallback_reboot_minutes: int | None = None,
    e2fsck_bin: str = "e2fsck",
    resize2fs_bin: str = "resize2fs",
    dumpe2fs_bin: str = "dumpe2fs",
    mount_bin: str = "mount",
    umount_bin: str = "umount",
    trigger_reboot: bool = True,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Inside-memory-system phase of Step 3: stop dead-man timer last before first write, shrink.

    Execution order (R4, R8):
    1. Verify memroot marker, operator confirmation (``--confirm-memroot``), unmounted partition,
       disk fingerprint, and remaining tail <= ``max_tail_bytes`` (2 GiB).
    2. Detach from SIGHUP; wrap in ``finally`` so the station ALWAYS reboots after the
       dead-man timer is stopped (unless terminated by a simulated kill hook).
    3. Stop ``silvasonic-convert-deadman.timer`` and verify it is inactive (refuse to write
       if still active!).
    4. Run ``e2fsck -f -p``; anything other than clean (0) or corrected (1) aborts WITHOUT shrink.
    5. Run ``resize2fs <part> <new_fs_blocks>``; on failure run read-only ``e2fsck -f -n`` and
       report every finding openly without hiding it.
    6. Run ``e2fsck -f -p`` after shrink, verify final block count, record proven state, reboot.
    """
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 2)

    marker_path = memroot_root / memroot.MEMROOT_MARKER_REL
    if not marker_path.is_file():
        raise PreconditionError(
            f"step 3 execute must run inside the memory system ({marker_path} missing)"
        )

    proc_mounts = memroot_root / "proc" / "mounts"
    if memroot.is_device_mounted(root_part_path, proc_mounts=proc_mounts):
        raise PreconditionError(
            f"refusing to shrink: {root_part_path} is mounted (root must be free, A-25)"
        )

    layout = gpt.TargetLayout.from_dict(state["target_layout"])
    table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    before_info = ext4.inspect_ext4(
        root_part_path, new_block_count=layout.new_fs_blocks, dumpe2fs_bin=dumpe2fs_bin
    )
    live_fp = fingerprint_from_table(
        disk_path,
        table,
        root_fs_uuid=before_info.uuid,
        root_block_size=before_info.block_size,
        root_block_count=before_info.block_count,
    )
    verify_disk_for_shrink(state, live_fp, layout.new_fs_blocks)

    # Verify target block count is strictly below partition 2 end as step 5 will write it (R8)
    p2_bytes = layout.partitions[1].size_sectors * layout.sector_size
    if layout.new_fs_blocks * before_info.block_size >= p2_bytes:
        raise PreconditionError(
            f"new_fs_blocks ({layout.new_fs_blocks} * {before_info.block_size} B) is not "
            f"strictly below partition 2 size ({p2_bytes} B)"
        )

    # Enforce 2 GiB tail gate from block bitmaps (R7)
    tail_info = thinning.assert_tail_within_limit(
        root_part_path,
        new_block_count=layout.new_fs_blocks,
        max_tail_bytes=max_tail_bytes,
        dumpe2fs_bin=dumpe2fs_bin,
    )

    guard_minutes = (
        fallback_reboot_minutes
        if fallback_reboot_minutes is not None
        else compute_fallback_reboot_minutes(state)
    )
    plan = [
        f"Step 3 ext4 shrink plan on {root_part_path}:",
        f"  - Current blocks: {before_info.block_count} (block_size={before_info.block_size} B)",
        f"  - Target blocks:  {layout.new_fs_blocks} "
        f"({layout.new_fs_blocks * before_info.block_size} B < p2 {p2_bytes} B)",
        f"  - Tail to move:   {tail_info['used_tail_bytes']} bytes "
        f"(limit {tail_info['max_tail_bytes']} bytes)",
        f"  - PID 1 fallback reboot guard: {guard_minutes} min (derived from step 0 fsck timing)",
        f"  - Last act before first write: stop {memroot.DEADMAN_TIMER_UNIT} & verify inactive",
        "  - Run: e2fsck -f -p -> resize2fs -> e2fsck -f -p -> print proof token -> reboot",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, "tail_check": tail_info}

    if not confirm_memroot:
        raise PreconditionError(
            "operator confirmation inside memory system required (pass --confirm-memroot)"
        )

    # While the dead-man timer still runs: a refusal here leaves it in charge.
    memroot.release_root_partition(root_part_path, memroot_root=memroot_root)

    prev_sighup = signal.getsignal(signal.SIGHUP)
    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    timer_stopped = False
    simulated_kill = False
    t_start = time.monotonic()

    try:
        # Arm an independent PID 1 fallback reboot timer BEFORE stopping the 20-min dead-man
        # timer so even SIGKILL or OOM of this process still reboots the station (M2, R4, L2).
        if trigger_reboot:
            _arm_fallback_reboot_guard(
                systemd_run_bin=systemd_run_bin,
                systemctl_bin=systemctl_bin,
                memroot_root=memroot_root,
                timeout_minutes=guard_minutes,
            )

        # LAST ACT BEFORE FIRST WRITE: stop the dead-man timer and verify it is inactive (R4)
        emit_kill_point(hook, "step3.before_stop_deadman_timer")
        memroot.stop_deadman_timer(systemctl_bin=systemctl_bin)
        timer_stopped = True
        emit_kill_point(hook, "step3.after_stop_deadman_timer")

        # 1. Pre-shrink e2fsck -f -p (detached in its own session so Ctrl-C/HUP cannot hit it)
        emit_kill_point(hook, "step3.before_pre_e2fsck")
        pre_fsck = ext4.run_e2fsck(
            root_part_path,
            read_only=False,
            force=True,
            preen=True,
            e2fsck_bin=e2fsck_bin,
            detached=True,
        )
        emit_kill_point(hook, "step3.after_pre_e2fsck")
        if not pre_fsck.ok_before_shrink:
            raise ConvertError(
                f"pre-shrink e2fsck aborted without shrinking: rc={pre_fsck.returncode} "
                f"outcome={pre_fsck.outcome.value} flags={list(pre_fsck.flags)} "
                f"stderr={pre_fsck.stderr.strip()!r}"
            )

        # 2. Shrink via resize2fs to computed block count (detached in its own session)
        emit_kill_point(hook, "step3.before_resize2fs")
        r2fs = ext4.run_resize2fs(
            root_part_path,
            new_blocks=layout.new_fs_blocks,
            resize2fs_bin=resize2fs_bin,
            detached=True,
        )
        emit_kill_point(hook, "step3.after_resize2fs")
        if r2fs.returncode != 0:
            # Inspect and report openly what the filesystem check finds; never hide it (R11, M2)
            diag = ext4.run_e2fsck(
                root_part_path,
                read_only=True,
                force=True,
                e2fsck_bin=e2fsck_bin,
                detached=True,
            )
            diag_out = diag.stdout.strip()
            diag_err = diag.stderr.strip()
            if diag_out:
                print(f"Post-failure e2fsck -f -n stdout:\n{diag_out}", file=sys.stderr)
            if diag_err:
                print(f"Post-failure e2fsck -f -n stderr:\n{diag_err}", file=sys.stderr)
            raise ConvertError(
                f"resize2fs failed: rc={r2fs.returncode} outcome={r2fs.outcome.value} "
                f"signal={r2fs.signal_name}; post-failure e2fsck -n found "
                f"rc={diag.returncode} outcome={diag.outcome.value} flags={list(diag.flags)} "
                f"stdout={diag_out!r} stderr={r2fs.stderr.strip()!r}"
            )

        # 3. Post-shrink e2fsck -f -p (detached in its own session)
        emit_kill_point(hook, "step3.before_post_e2fsck")
        post_fsck = ext4.run_e2fsck(
            root_part_path,
            read_only=False,
            force=True,
            preen=True,
            e2fsck_bin=e2fsck_bin,
            detached=True,
        )
        emit_kill_point(hook, "step3.after_post_e2fsck")
        if not post_fsck.ok_before_shrink:
            post_out = post_fsck.stdout.strip()
            post_err = post_fsck.stderr.strip()
            if post_out:
                print(f"Post-shrink e2fsck stdout:\n{post_out}", file=sys.stderr)
            if post_err:
                print(f"Post-shrink e2fsck stderr:\n{post_err}", file=sys.stderr)
            raise ConvertError(
                f"post-shrink e2fsck reported problems: rc={post_fsck.returncode} "
                f"outcome={post_fsck.outcome.value} flags={list(post_fsck.flags)} "
                f"stdout={post_out!r} stderr={post_err!r}"
            )

        after_info = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin)
        if after_info.block_count != layout.new_fs_blocks:
            raise ConvertError(
                f"post-shrink block count mismatch: expected {layout.new_fs_blocks}, "
                f"found {after_info.block_count}"
            )

        elapsed_s = round(time.monotonic() - t_start, 3)
        fp_before_shrink = dict(state["disk_fingerprint"])
        pending = state.get("step3_pending")
        nonce = str(pending["nonce"]) if isinstance(pending, dict) and pending.get("nonce") else ""
        proof_token = compute_step3_proof_token(
            nonce, fp_before_shrink, layout.new_fs_blocks, elapsed_s
        )
        state["disk_fingerprint"]["root_block_count"] = after_info.block_count
        state["steps"]["3"] = {
            "status": "proven",
            "completed_at": utc_now_iso(),
            "elapsed_s": elapsed_s,
            "blocks_before": before_info.block_count,
            "blocks_after": after_info.block_count,
            "pre_e2fsck": ext4.summarize_e2fsck_result(pre_fsck),
            "post_e2fsck": ext4.summarize_e2fsck_result(post_fsck),
            "proof_token": proof_token,
        }
        store.save(state, hook=hook)
        _keep_proof_on_disk(
            root_part_path, memroot_root, proof_token, mount_bin=mount_bin, umount_bin=umount_bin
        )
        print(
            f"Step 3 shrink passed in {elapsed_s}s (post-shrink e2fsck: {post_fsck.outcome.value})."
        )
        print(f"Step 3 proof token (record on host after reboot): {proof_token}")
        return {
            "status": "proven",
            "elapsed_s": elapsed_s,
            "blocks_before": before_info.block_count,
            "blocks_after": after_info.block_count,
            "pre_e2fsck": ext4.summarize_e2fsck_result(pre_fsck),
            "post_e2fsck": ext4.summarize_e2fsck_result(post_fsck),
            "proof_token": proof_token,
        }
    except SimulatedKillError:
        simulated_kill = True
        raise
    finally:
        signal.signal(signal.SIGHUP, prev_sighup)
        signal.signal(signal.SIGINT, prev_sigint)
        # Once the dead-man timer is stopped, ALWAYS reboot whatever happens (R4)
        if timer_stopped and trigger_reboot and not simulated_kill:
            with contextlib.suppress(OSError):  # the operator's session may be gone
                common.notice_before_reboot()
            _force_or_plain_reboot(systemctl_bin)


def run_step3_confirm(
    *,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    proof_token: str | None = None,
    dumpe2fs_bin: str = "dumpe2fs",
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Host post-reboot phase of Step 3: verify proof token & shrunk block count, persist state."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 2)

    pending = state.get("step3_pending")
    if not isinstance(pending, dict) or not isinstance(pending.get("nonce"), str):
        raise PreconditionError(
            "no pending step 3 session in state; run step3 --phase prepare --apply first"
        )
    kept_proof = state_dir / STEP3_PROOF_FILE
    if not proof_token and kept_proof.is_file():
        proof_token = kept_proof.read_text(encoding="utf-8").strip()
    if not proof_token:
        raise PreconditionError(
            "step 3 proof token is required (--proof <token> from a clean step3 --phase execute); "
            "do not confirm if post-shrink e2fsck failed"
        )

    layout = gpt.TargetLayout.from_dict(state["target_layout"])
    verified_elapsed_s = verify_step3_proof_token(
        proof_token, pending["nonce"], state["disk_fingerprint"], layout.new_fs_blocks
    )

    table = gpt.parse_disk_table(disk_path, sector_size=layout.sector_size)
    live_ext4 = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin)

    # Verify disk table & FS identity (UUID, block size) still match step 0, while block count
    # now matches the shrunk target and filesystem state reports no errors!
    rec_fp = state["disk_fingerprint"]
    live_fp_check = fingerprint_from_table(
        disk_path,
        table,
        root_fs_uuid=live_ext4.uuid,
        root_block_size=live_ext4.block_size,
        root_block_count=None,  # checked explicitly against target below
    )
    verify_disk_fingerprint(state, live_fp_check)

    if live_ext4.block_count != layout.new_fs_blocks:
        raise PreconditionError(
            f"ext4 block count on {root_part_path} is {live_ext4.block_count}, "
            f"expected shrunk target {layout.new_fs_blocks}"
        )
    if "with errors" in live_ext4.state.lower():
        raise PreconditionError(
            f"ext4 filesystem state on {root_part_path} reports errors ({live_ext4.state!r}); "
            "refusing to confirm step 3"
        )

    plan = [
        f"Step 3 post-reboot confirmation plan for {root_part_path}:",
        f"  - Verified clean proof token (elapsed_s={verified_elapsed_s})",
        f"  - Verified live ext4 UUID={live_ext4.uuid}, state={live_ext4.state!r}, "
        f"block_count={live_ext4.block_count} (matches target {layout.new_fs_blocks})",
        "  - Update persistent on-disk state fingerprint and mark Step 3 proven",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "blocks_after": live_ext4.block_count,
            "elapsed_s": verified_elapsed_s,
        }

    blocks_before = rec_fp.get("root_block_count")
    state["disk_fingerprint"]["root_block_count"] = live_ext4.block_count
    state["steps"]["3"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "elapsed_s": verified_elapsed_s,
        "blocks_before": blocks_before,
        "blocks_after": live_ext4.block_count,
        "confirmed_on_host": True,
        "confirmed_via_proof": True,
    }
    state.pop("step3_pending", None)
    store.save(state, hook=hook)
    kept_proof.unlink(missing_ok=True)
    return {
        "status": "proven",
        "elapsed_s": verified_elapsed_s,
        "blocks_before": blocks_before,
        "blocks_after": live_ext4.block_count,
        "confirmed_on_host": True,
        "confirmed_via_proof": True,
    }


def run_step3_rollback(
    *,
    root_part_path: Path,
    state_dir: Path,
    disk_path: Path | None = None,
    apply: bool = False,
    resize2fs_bin: str = "resize2fs",
    dumpe2fs_bin: str = "dumpe2fs",
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Optional way back for Step 3: grow ext4 back to fill partition 2 (ADR-0044 §5.6)."""
    store = StateStore(state_dir)
    state = store.load()
    if state.get("steps", {}).get("5", {}).get("status") == "proven":
        raise PreconditionError(
            "cannot grow ext4 back over partition 3..6 while GPT is active; roll back step 5 first"
        )

    # Always inspect the LIVE disk partition table & fingerprint (never trust state alone, M3/M4)
    fp = state.get("disk_fingerprint")
    sector_size = int(fp.get("sector_size", 512)) if isinstance(fp, dict) else 512
    rec_disk_str = fp.get("disk_path") if isinstance(fp, dict) else None
    effective_disk = (
        disk_path
        if disk_path is not None
        else (Path(rec_disk_str) if isinstance(rec_disk_str, str) and rec_disk_str else None)
    )
    if effective_disk is None or not effective_disk.exists():
        raise PreconditionError(
            "--disk is required for step3-rollback to verify the live partition table"
        )
    live_table = gpt.parse_disk_table(effective_disk, sector_size=sector_size)
    if live_table.table_type != "mbr":
        raise PreconditionError(
            f"cannot grow ext4 back while live disk holds {live_table.table_type} "
            "(step 5 may have written GPT before saving state); roll back step 5 first"
        )
    raw_ids = state.get("gpt_identifiers")
    if isinstance(raw_ids, dict) and raw_ids.get("disk_guid"):
        expected_guid = uuid.UUID(str(raw_ids["disk_guid"]))
        if gpt.has_gpt_header_with_guid(effective_disk, expected_guid, sector_size=sector_size):
            raise PreconditionError(
                "cannot grow ext4 back while a GPT header from step 5 still exists on disk; "
                "finish step5-rollback first"
            )
    live_ext4 = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin)
    live_fp = fingerprint_from_table(
        effective_disk,
        live_table,
        root_fs_uuid=live_ext4.uuid,
        root_block_size=live_ext4.block_size,
        root_block_count=None,  # grow-back changes block count
    )
    verify_disk_fingerprint(state, live_fp)

    plan = [
        f"Step 3 rollback (grow-back) plan for {root_part_path}:",
        "  - Run online/offline resize2fs without size argument to grow back to partition size",
    ]
    for line in plan:
        print(line)
    if not apply:
        return {"status": "dry_run", "plan": plan}

    emit_kill_point(hook, "step3_rollback.before_resize2fs")
    res = ext4.run_resize2fs(root_part_path, new_blocks=None, resize2fs_bin=resize2fs_bin)
    emit_kill_point(hook, "step3_rollback.after_resize2fs")
    if res.returncode != 0:
        raise ConvertError(
            f"resize2fs grow-back failed: rc={res.returncode} outcome={res.outcome.value} "
            f"stderr={res.stderr.strip()!r}"
        )

    info = ext4.inspect_ext4(root_part_path, dumpe2fs_bin=dumpe2fs_bin)
    state["disk_fingerprint"]["root_block_count"] = info.block_count
    state["steps"]["3"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
        "blocks_after": info.block_count,
    }
    store.save(state, hook=hook)
    return {"status": "rolled_back", "blocks_after": info.block_count}
