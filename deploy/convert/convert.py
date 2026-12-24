#!/usr/bin/env python3
"""Silvasonic running-station A/B conversion tool (ADR-0044 §5.6, steps 0 to 12).

Standard library only; runs on Debian 13's system Python as root.
Every mutating command prints what it will do first and writes only with ``--apply``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Allow invoking ``python3 deploy/convert/convert.py`` directly from any working directory.
_SELF_DIR = Path(__file__).resolve().parent
if str(_SELF_DIR) not in sys.path:
    sys.path.insert(0, str(_SELF_DIR))

from _convert import (  # noqa: E402
    common,
    copies,
    ext4,
    gpt,
    login,
    memroot,
    slot_bridge,
    step0,
    step1,
    step2,
    step3,
    step4,
    step5,
    step6,
    step7,
    step8,
    step9,
    step10,
    step11,
    step12,
    thinning,
)


def _cmd_step0(args: argparse.Namespace) -> int:
    """Run or preview Step 0 (read-only inventory and hard-blocker checks)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None or args.boot_part is None or args.root_part is None:
        raise common.PreconditionError(
            "--disk, --boot-part, and --root-part are required for step0"
        )
    res = step0.run_step0(
        root=args.root,
        disk_path=Path(args.disk),
        root_part_path=Path(args.root_part),
        boot_part_path=Path(args.boot_part) if args.boot_part is not None else None,
        state_dir=args.state_dir,
        keep_paths=args.keep,
        apply=args.apply,
        min_memory_mib=args.min_memory_mib,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_copies(args: argparse.Namespace) -> int:
    """Take off-station copies with SQLite online backup and SHA-256 manifest."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for copies")
    res = copies.run_copies(
        root=args.root,
        disk_path=Path(args.disk),
        state_dir=args.state_dir,
        dest_dir=args.dest,
        keep_paths=args.keep,
        fetch_from_here=args.fetch_from_here,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_verify_copies(args: argparse.Namespace) -> int:
    """Verify fetched copies against manifest (off-host) or record receipt into state."""
    if args.record_receipt:
        common.ensure_root(args.allow_non_root)
        res = copies.record_copies_verification(
            state_dir=args.state_dir,
            receipt_sha256=args.record_receipt,
            apply=args.apply,
        )
    elif args.copies_dir is not None:
        res = copies.run_verify_copies(copies_dir=args.copies_dir)
    else:
        raise common.PreconditionError(
            "verify-copies requires either --copies-dir (off-host) or --record-receipt (station)"
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_status(args: argparse.Namespace) -> int:
    """Print conversion state, step progress, and live disk fingerprint comparison."""
    store = common.StateStore(args.state_dir)
    out: dict[str, Any] = {
        "state_dir": str(args.state_dir),
        "state_exists": store.exists(),
        "steps_registered": [
            {
                "number": s.number,
                "name": s.name,
                "title": s.title,
                "has_rollback": s.has_rollback,
            }
            for s in common.STEP_REGISTRY
        ],
    }
    if store.exists():
        state = store.load()
        raw_copies = state.get("copies", {})
        out["copies"] = (
            {k: v for k, v in raw_copies.items() if k != "expected_receipt_sha256"}
            if isinstance(raw_copies, dict)
            else {}
        )
        out["steps"] = state.get("steps", {})
        out["recorded_fingerprint"] = state.get("disk_fingerprint", {})
        if args.disk is not None and Path(args.disk).exists():
            table = gpt.parse_disk_table(Path(args.disk))
            live_fp = common.fingerprint_from_table(Path(args.disk), table)
            out["live_fingerprint"] = live_fp
            try:
                common.verify_disk_fingerprint(state, live_fp)
                out["fingerprint_match"] = True
            except common.FingerprintMismatchError as exc:
                out["fingerprint_match"] = False
                out["fingerprint_diff"] = str(exc)
    elif args.disk is not None and Path(args.disk).exists():
        table = gpt.parse_disk_table(Path(args.disk))
        out["live_fingerprint"] = common.fingerprint_from_table(Path(args.disk), table)

    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(f"State dir: {args.state_dir} (exists={out['state_exists']})")
        if "copies" in out:
            print(f"Copies verified: {out['copies'].get('verified', False)}")
        steps = out.get("steps", {})
        for spec in common.STEP_REGISTRY:
            st = steps.get(str(spec.number), {}).get("status", "pending")
            print(f"  Step {spec.number} ({spec.name}): {st} — {spec.title}")
        if "fingerprint_match" in out:
            if out["fingerprint_match"]:
                print("Disk fingerprint: MATCH")
            else:
                print(f"Disk fingerprint: MISMATCH ({out['fingerprint_diff']})")
    return common.EXIT_OK


def _cmd_step1(args: argparse.Namespace) -> int:
    """Run or preview Step 1 (memory-system dry run: prepare, verify, or confirm)."""
    common.ensure_root(args.allow_non_root)
    if args.phase == "confirm":
        if not args.proof:
            raise common.PreconditionError("--proof is required for step1 --phase confirm")
        res = step1.run_step1_confirm(
            state_dir=args.state_dir,
            proof_token=args.proof,
            apply=args.apply,
        )
    elif args.phase == "prepare":
        if args.disk is None or args.root_part is None:
            raise common.PreconditionError("--disk and --root-part are required for step1")
        res = step1.run_step1_prepare(
            root=args.root,
            disk_path=Path(args.disk),
            root_part_path=Path(args.root_part),
            state_dir=args.state_dir,
            convert_src_dir=_SELF_DIR,
            nextroot=args.nextroot,
            apply=args.apply,
            trigger_soft_reboot=not args.no_reboot,
        )
    else:
        if args.disk is None or args.root_part is None:
            raise common.PreconditionError("--disk and --root-part are required for step1")
        res = step1.run_step1_verify(
            disk_path=Path(args.disk),
            root_part_path=Path(args.root_part),
            state_dir=args.state_dir,
            memroot_root=args.root,
            apply=args.apply,
            trigger_reboot=not args.no_reboot,
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _step2_detaches(args: argparse.Namespace, *, rollback: bool) -> bool:
    """Start step 2 again outside the session it will end, if there is one."""
    if not args.apply or args.detached or args.root != Path("/"):
        return False
    if not step2.needs_detaching(args.state_dir, rollback=rollback):
        return False
    # Every refusal that is known beforehand is said here, not in a journal nobody looks at.
    run = step2.run_step2_rollback if rollback else step2.run_step2
    run(root=args.root, state_dir=args.state_dir, disk_path=Path(args.disk), apply=False)
    login.run_detached(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), *sys.argv[1:], "--detached"]
    )
    return True


def _cmd_step2(args: argparse.Namespace) -> int:
    """Run or preview Step 2 (migrate station user/group to 450)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step2")
    if _step2_detaches(args, rollback=False):
        return common.EXIT_OK
    res = step2.run_step2(
        root=args.root,
        state_dir=args.state_dir,
        disk_path=Path(args.disk),
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step2_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 2 rollback (migrate 450 back to original UID/GID)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step2-rollback")
    if _step2_detaches(args, rollback=True):
        return common.EXIT_OK
    res = step2.run_step2_rollback(
        root=args.root,
        state_dir=args.state_dir,
        disk_path=Path(args.disk),
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step3(args: argparse.Namespace) -> int:
    """Run or preview Step 3 (thin, prepare memroot, or execute shrink in memroot)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None or args.root_part is None:
        raise common.PreconditionError("--disk and --root-part are required for step3")
    if args.phase == "thin":
        store = common.StateStore(args.state_dir)
        state = store.load()
        common.require_copies_verified(state)
        common.require_step_proven(state, 2)
        layout = gpt.TargetLayout.from_dict(state["target_layout"])
        live_table = gpt.parse_disk_table(Path(args.disk), sector_size=layout.sector_size)
        live_ext4 = ext4.inspect_ext4(Path(args.root_part))
        live_fp = common.fingerprint_from_table(
            Path(args.disk),
            live_table,
            root_fs_uuid=live_ext4.uuid,
            root_block_size=live_ext4.block_size,
            root_block_count=live_ext4.block_count,
        )
        step3.verify_disk_for_shrink(state, live_fp, layout.new_fs_blocks)
        recordings_dir = common.under_root(args.root, "var/lib/silvasonic/recorder")
        effective_keeps, used_recorded_keeps = common.merge_and_enforce_recorded_keeps(
            state,
            args.keep,
            root_dir=args.root,
            recorder_dir=recordings_dir,
        )
        if used_recorded_keeps:
            total_k = len(effective_keeps.recording_entries) + len(effective_keeps.external_dirs)
            print(f"Using {total_k} recorded --keep entry/entries from step 0 state.")
        res = thinning.run_thinning(
            root_part_path=Path(args.root_part),
            recordings_dir=recordings_dir,
            db_path=common.under_root(args.root, "var/lib/silvasonic/database/silvasonic.db"),
            new_block_count=layout.new_fs_blocks,
            keep_paths=effective_keeps.all_resolved_paths,
            root=args.root,
            janitor_python=args.janitor_python,
            max_tail_bytes=args.max_tail_bytes,
            apply=args.apply,
        )
    elif args.phase == "prepare":
        res = step3.run_step3_prepare(
            root=args.root,
            disk_path=Path(args.disk),
            root_part_path=Path(args.root_part),
            state_dir=args.state_dir,
            convert_src_dir=_SELF_DIR,
            nextroot=args.nextroot,
            keep_paths=args.keep,
            janitor_python=args.janitor_python,
            max_tail_bytes=args.max_tail_bytes,
            skip_thinning=args.skip_thinning,
            apply=args.apply,
            trigger_soft_reboot=not args.no_reboot,
        )
    elif args.phase == "confirm":
        res = step3.run_step3_confirm(
            disk_path=Path(args.disk),
            root_part_path=Path(args.root_part),
            state_dir=args.state_dir,
            proof_token=args.proof,
            apply=args.apply,
        )
    else:
        res = step3.run_step3_execute(
            disk_path=Path(args.disk),
            root_part_path=Path(args.root_part),
            state_dir=args.state_dir,
            memroot_root=args.root,
            confirm_memroot=args.confirm_memroot,
            apply=args.apply,
            max_tail_bytes=args.max_tail_bytes,
            trigger_reboot=not args.no_reboot,
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step3_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 3 optional grow-back."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None or args.root_part is None:
        raise common.PreconditionError("--disk and --root-part are required for step3-rollback")
    res = step3.run_step3_rollback(
        disk_path=Path(args.disk),
        root_part_path=Path(args.root_part),
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step4(args: argparse.Namespace) -> int:
    """Run or preview Step 4 (in-place FAT32 cmdline.txt and atomic fstab updates)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None or args.boot_part is None:
        raise common.PreconditionError("--disk and --boot-part are required for step4")
    res = step4.run_step4(
        root=args.root,
        disk_path=Path(args.disk),
        boot_part_path=Path(args.boot_part),
        root_part_path=Path(args.root_part) if args.root_part is not None else None,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step4_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 4 rollback (restore saved cmdline.txt and fstab)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None or args.boot_part is None:
        raise common.PreconditionError("--disk and --boot-part are required for step4-rollback")
    res = step4.run_step4_rollback(
        root=args.root,
        disk_path=Path(args.disk),
        boot_part_path=Path(args.boot_part),
        root_part_path=Path(args.root_part) if args.root_part is not None else None,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step5(args: argparse.Namespace) -> int:
    """Run or preview Step 5 (write GPT in ADR-0044 §5.6 order)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step5")
    if args.apply and args.root_part is None:
        raise common.PreconditionError(
            "--root-part is required for step5 --apply so live ext4 size is verified"
        )
    proc_cmdline = common.under_root(args.root, "/proc/cmdline")
    res = step5.run_step5(
        disk_path=Path(args.disk),
        root_part_path=Path(args.root_part) if args.root_part is not None else None,
        proc_cmdline_path=proc_cmdline if proc_cmdline.is_file() else None,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step5_data_type(args: argparse.Namespace) -> int:
    """Run or preview the correction of the type of ``data`` after step 5."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step5-data-type")
    res = step5.run_step5_data_type(
        disk_path=Path(args.disk), state_dir=args.state_dir, apply=args.apply
    )
    print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step5_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 5 rollback (restore sector 0 first, clear GPT copies)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step5-rollback")
    res = step5.run_step5_rollback(
        disk_path=Path(args.disk),
        root_part_path=Path(args.root_part) if args.root_part is not None else None,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step6(args: argparse.Namespace) -> int:
    """Run or preview Step 6 (format boot-a, test-boot p3, write autoboot.txt, confirm)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step6")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    boot_a = (
        Path(args.boot_a_part)
        if args.boot_a_part is not None
        else slot_bridge.resolve_partition_device(disk, 3)
    )

    if args.phase == "format":
        res = step6.run_step6_format(
            disk_path=disk,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a,
            state_dir=args.state_dir,
            root=args.root,
            apply=args.apply,
        )
    elif args.phase == "test-boot":
        res = step6.run_step6_test_boot(
            disk_path=disk,
            state_dir=args.state_dir,
            boot_part_path=boot_p1,
            trigger_reboot=not args.no_reboot,
            apply=args.apply,
        )
    elif args.phase == "autoboot":
        res = step6.run_step6_autoboot(
            disk_path=disk,
            state_dir=args.state_dir,
            boot_part_path=boot_p1,
            apply=args.apply,
        )
    else:
        res = step6.run_step6_confirm(
            disk_path=disk,
            state_dir=args.state_dir,
            boot_part_path=boot_p1,
            apply=args.apply,
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step6_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 6 rollback (remove autoboot.txt from partition 1)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step6-rollback")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step6.run_step6_rollback(
        disk_path=disk,
        state_dir=args.state_dir,
        data_dir=args.data_dir or args.root,
        boot_part_path=boot_p1,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step7(args: argparse.Namespace) -> int:
    """Run or preview Step 7 (stage slot B, host/ from persistence.tsv, models, state, R4)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step7")
    disk = Path(args.disk)
    boot_b = (
        Path(args.boot_b_part)
        if args.boot_b_part is not None
        else slot_bridge.resolve_partition_device(disk, 4)
    )
    root_b = (
        Path(args.root_b_part)
        if args.root_b_part is not None
        else slot_bridge.resolve_partition_device(disk, 6)
    )
    res = step7.run_step7(
        root=args.root,
        disk_path=disk,
        boot_b_part_path=boot_b,
        root_b_part_path=root_b,
        bundle_path=args.bundle,
        keyring_path=args.keyring,
        state_dir=args.state_dir,
        platform=args.platform,
        persistence_path=args.persistence_tsv,
        models_source_dir=args.models_dir,
        allow_unweighted_io=args.allow_unweighted_io,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step7_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 7 rollback (remove links, host/, update/)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step7-rollback")
    res = step7.run_step7_rollback(
        root=args.root,
        disk_path=Path(args.disk),
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_verify_slot_b(args: argparse.Namespace) -> int:
    """Run R4 pre-activation verification on slot B."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None and args.slot_b_root is None:
        raise common.PreconditionError("--disk or --slot-b-root is required for verify-slot-b")
    store = common.StateStore(args.state_dir)
    if not store.exists():
        raise common.PreconditionError(
            "conversion state has no recorded step 7 model list (state.json missing); "
            "run `step7 --apply` before `verify-slot-b`"
        )
    step7_rec = store.load().get("step7")
    if not isinstance(step7_rec, dict) or not isinstance(step7_rec.get("models"), list):
        raise common.PreconditionError(
            "conversion state has no recorded step 7 model list (step 7 did not finish); "
            "refusing to report verify-slot-b OK without verifying models"
        )
    models = step7_rec["models"]
    if args.slot_b_root is not None:
        findings = step7.verify_slot_b_ready(
            root=args.root,
            slot_b_root=args.slot_b_root,
            models=models,
            data_dir=args.data_dir or args.root,
        )
    else:
        disk = Path(args.disk)
        root_b = (
            Path(args.root_b_part)
            if args.root_b_part is not None
            else slot_bridge.resolve_partition_device(disk, 6)
        )
        with slot_bridge.mount_partition(
            root_b, fstype="ext4", mountpoint=step7.DEFAULT_ROOT_B_MOUNT, writable=False
        ) as mnt:
            findings = step7.verify_slot_b_ready(
                root=args.root,
                slot_b_root=mnt,
                models=models,
                data_dir=args.data_dir or args.root,
            )
    payload = {"ok": len(findings) == 0, "findings": [f.to_dict() for f in findings]}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if not findings:
            print("Slot B pre-activation verification: OK")
        for f in findings:
            print(f"FINDING: {f.message}")
    if findings:
        raise common.PreconditionError(
            f"slot B verification failed with {len(findings)} finding(s)"
        )
    return common.EXIT_OK


def _cmd_step8(args: argparse.Namespace) -> int:
    """Run or preview Step 8 firmware trials (control, plain, held, panic, no-root)."""
    common.ensure_root(args.allow_non_root)
    if args.phase == "check":
        if args.trial != "held":
            raise common.PreconditionError("--phase check is only valid with --trial held")
        res = step8.run_step8_held_check(
            data_dir=args.data_dir,
            accept_script=args.accept_script,
            apply=args.apply,
        )
    else:
        if args.disk is None:
            raise common.PreconditionError("--disk is required for step8")
        disk = Path(args.disk)
        boot_p1 = (
            Path(args.boot_part)
            if args.boot_part is not None
            else slot_bridge.resolve_partition_device(disk, 1)
        )
        boot_b = (
            Path(args.boot_b_part)
            if args.boot_b_part is not None
            else slot_bridge.resolve_partition_device(disk, 4)
        )
        root_b = (
            Path(args.root_b_part)
            if args.root_b_part is not None
            else slot_bridge.resolve_partition_device(disk, 6)
        )
        if args.phase == "arm":
            res = step8.run_step8_arm(
                trial=args.trial,
                root=args.root,
                disk_path=disk,
                boot_part_path=boot_p1,
                boot_b_part_path=boot_b,
                root_b_part_path=root_b,
                state_dir=args.state_dir,
                trigger_reboot=not args.no_reboot,
                apply=args.apply,
            )
        else:
            res = step8.run_step8_record(
                trial=args.trial,
                root=args.root,
                disk_path=disk,
                boot_part_path=boot_p1,
                state_dir=args.state_dir,
                apply=args.apply,
            )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step9(args: argparse.Namespace) -> int:
    """Run or preview Step 9 (clean rewrite + activate, or confirm on slot B)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step9")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    if args.phase == "activate":
        if args.bundle is None or args.keyring is None:
            raise common.PreconditionError(
                "--bundle and --keyring are required for step9 --phase activate"
            )
        boot_b = (
            Path(args.boot_b_part)
            if args.boot_b_part is not None
            else slot_bridge.resolve_partition_device(disk, 4)
        )
        root_b = (
            Path(args.root_b_part)
            if args.root_b_part is not None
            else slot_bridge.resolve_partition_device(disk, 6)
        )
        res = step9.run_step9_activate(
            root=args.root,
            disk_path=disk,
            boot_part_path=boot_p1,
            boot_b_part_path=boot_b,
            root_b_part_path=root_b,
            bundle_path=args.bundle,
            keyring_path=args.keyring,
            state_dir=args.state_dir,
            platform=args.platform,
            allow_unweighted_io=args.allow_unweighted_io,
            trigger_reboot=not args.no_reboot,
            apply=args.apply,
        )
    else:
        res = step9.run_step9_confirm(
            disk_path=disk,
            data_dir=args.data_dir,
            boot_part_path=boot_p1,
            state_dir=args.state_dir,
            apply=args.apply,
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step9_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 9 one-command way back (autoboot.txt back to slot A)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step9-rollback")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step9.run_step9_rollback(
        disk_path=disk,
        data_dir=args.data_dir,
        boot_part_path=boot_p1,
        state_dir=args.state_dir,
        trigger_reboot=not args.no_reboot,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step10(args: argparse.Namespace) -> int:
    """Run or preview Step 10 pre/post conversion checks around switcher update into slot A."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step10")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    if args.phase == "pre":
        res = step10.run_step10_pre(
            disk_path=disk,
            data_dir=args.data_dir,
            boot_part_path=boot_p1,
            state_dir=args.state_dir,
            apply=args.apply,
        )
    else:
        res = step10.run_step10_post(
            disk_path=disk,
            data_dir=args.data_dir,
            boot_part_path=boot_p1,
            state_dir=args.state_dir,
            apply=args.apply,
        )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step10_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 10 way back to today's system (delete autoboot.txt)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step10-rollback")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step10.run_step10_rollback(
        disk_path=disk,
        data_dir=args.data_dir,
        boot_part_path=boot_p1,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step11(args: argparse.Namespace) -> int:
    """Run or preview Step 11 (retire today's system by atomic renames only)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step11")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step11.run_step11(
        disk_path=disk,
        data_dir=args.data_dir,
        boot_part_path=boot_p1,
        state_dir=args.state_dir,
        keep_paths=args.keep,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step11_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 11 rollback (restore legacy tree and re-exchange links)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step11-rollback")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step11.run_step11_rollback(
        disk_path=disk,
        data_dir=args.data_dir,
        boot_part_path=boot_p1,
        state_dir=args.state_dir,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step12(args: argparse.Namespace) -> int:
    """Run or preview Step 12 (owner-confirmed removal of legacy-root/ and legacy-boot/)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step12")
    disk = Path(args.disk)
    boot_p1 = (
        Path(args.boot_part)
        if args.boot_part is not None
        else slot_bridge.resolve_partition_device(disk, 1)
    )
    res = step12.run_step12(
        disk_path=disk,
        data_dir=args.data_dir,
        boot_part_path=boot_p1,
        state_dir=args.state_dir,
        confirm_delete=args.confirm_delete,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="silvasonic-convert",
        description="Convert a running Silvasonic station to A/B layout (ADR-0044 §5.6).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="Root filesystem prefix (default: /).",
    )
    parser.add_argument(
        "--disk",
        type=Path,
        default=None,
        help="Whole-disk block device or disk image path (e.g. /dev/nvme0n1).",
    )
    parser.add_argument(
        "--boot-part",
        type=Path,
        default=None,
        help="Partition 1 (FAT boot) block device or image path (e.g. /dev/nvme0n1p1).",
    )
    parser.add_argument(
        "--root-part",
        type=Path,
        default=None,
        help="Partition 2 (ext4 root/data) block device or image path (e.g. /dev/nvme0n1p2).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=common.DEFAULT_STATE_DIR,
        help=f"Directory for conversion state/reports (default: {common.DEFAULT_STATE_DIR}).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform writes. Without --apply, commands only print their plan.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON result.",
    )
    parser.add_argument(
        "--allow-non-root",
        action="store_true",
        help="Bypass the root UID check (for unprivileged tests and off-host verification).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show conversion state and disk fingerprint status.")
    p_status.set_defaults(func=_cmd_status)

    p_step0 = sub.add_parser("step0", help="Step 0: read-only inventory and hard-blocker check.")
    p_step0.add_argument(
        "--min-memory-mib",
        type=int,
        default=step0.DEFAULT_MIN_MEMORY_MIB,
        help=f"Minimum RAM in MiB for memory system (default: {step0.DEFAULT_MIN_MEMORY_MIB}).",
    )
    p_step0.add_argument(
        "--keep",
        type=Path,
        action="append",
        default=[],
        help="Repeatable recording path or external top-level directory to keep.",
    )
    p_step0.set_defaults(func=_cmd_step0)

    p_copies = sub.add_parser(
        "copies", help="Take off-station backup copies with SQLite backup and SHA-256 manifest."
    )
    p_copies.add_argument("--dest", type=Path, required=True, help="Destination directory.")
    p_copies.add_argument(
        "--keep",
        type=Path,
        action="append",
        default=[],
        help="Repeatable path (file or directory) to include as kept recordings.",
    )
    p_copies.add_argument(
        "--fetch-from-here",
        action="store_true",
        help="Allow staging copies on the converted disk when they will be fetched off-host.",
    )
    p_copies.set_defaults(func=_cmd_copies)

    p_verify = sub.add_parser(
        "verify-copies",
        help="Verify a fetched copy directory against manifest.json, or record its receipt.",
    )
    p_verify.add_argument(
        "--copies-dir", type=Path, default=None, help="Fetched copies directory to verify."
    )
    p_verify.add_argument(
        "--record-receipt",
        type=str,
        default=None,
        help="Verification receipt printed by off-host verify-copies to unlock step 1.",
    )
    p_verify.set_defaults(func=_cmd_verify_copies)

    p_step1 = sub.add_parser(
        "step1", help="Step 1: dry run of the memory system (read-only, timer untouched)."
    )
    p_step1.add_argument(
        "--phase",
        choices=("prepare", "verify", "confirm"),
        default="prepare",
        help="prepare (build+soft-reboot) | verify (ro check in memroot) | confirm (save on host).",
    )
    p_step1.add_argument(
        "--proof",
        type=str,
        default=None,
        help="Proof token printed by step1 --phase verify for post-reboot confirmation.",
    )
    p_step1.add_argument(
        "--nextroot",
        type=Path,
        default=memroot.DEFAULT_NEXTROOT,
        help=f"Target memory root directory (default: {memroot.DEFAULT_NEXTROOT}).",
    )
    p_step1.add_argument(
        "--no-reboot",
        action="store_true",
        help="Do not invoke systemctl soft-reboot / reboot automatically.",
    )
    p_step1.set_defaults(func=_cmd_step1)

    p_step2 = sub.add_parser("step2", help="Step 2: migrate station user and group to 450.")
    p_step2.set_defaults(func=_cmd_step2)
    p_step2.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)

    p_step2_rb = sub.add_parser(
        "step2-rollback", help="Step 2 way back: restore original UID and GID."
    )
    p_step2_rb.set_defaults(func=_cmd_step2_rollback)
    p_step2_rb.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)

    p_step3 = sub.add_parser(
        "step3", help="Step 3: thin tail via Janitor, enter memroot, and shrink ext4."
    )
    p_step3.add_argument(
        "--phase",
        choices=("thin", "prepare", "execute", "confirm"),
        default="prepare",
        help="thin | prepare (thin+memroot+soft-reboot) | execute (memroot) | confirm (host).",
    )
    p_step3.add_argument(
        "--keep",
        type=Path,
        action="append",
        default=[],
        help="Repeatable path (file or directory) never removed during thinning.",
    )
    p_step3.add_argument(
        "--nextroot",
        type=Path,
        default=memroot.DEFAULT_NEXTROOT,
        help=f"Target memory root directory (default: {memroot.DEFAULT_NEXTROOT}).",
    )
    p_step3.add_argument(
        "--janitor-python",
        type=str,
        default=thinning.DEFAULT_JANITOR_PYTHON,
        help="Python executable for invoking silvasonic.processor.janitor.",
    )
    p_step3.add_argument(
        "--max-tail-bytes",
        type=int,
        default=common.DEFAULT_MAX_TAIL_MOVE_BYTES,
        help="Maximum remaining tail bytes allowed to move (default: 2 GiB).",
    )
    p_step3.add_argument(
        "--skip-thinning",
        action="store_true",
        help="Skip thinning in prepare phase (still enforces the 2 GiB tail gate).",
    )
    p_step3.add_argument(
        "--confirm-memroot",
        action="store_true",
        help="Confirm execution from inside the memory system before stopping dead-man timer.",
    )
    p_step3.add_argument(
        "--proof",
        type=str,
        default=None,
        help="Proof token of a clean step3 --phase execute; default: the one left on the disk.",
    )
    p_step3.add_argument(
        "--no-reboot",
        action="store_true",
        help="Do not invoke systemctl soft-reboot / reboot automatically.",
    )
    p_step3.set_defaults(func=_cmd_step3)

    p_step3_rb = sub.add_parser(
        "step3-rollback", help="Step 3 optional way back: grow ext4 back to fill partition 2."
    )
    p_step3_rb.set_defaults(func=_cmd_step3_rollback)

    p_step4 = sub.add_parser(
        "step4", help="Step 4: rewrite cmdline.txt in place on FAT32 and fstab atomically."
    )
    p_step4.set_defaults(func=_cmd_step4)

    p_step4_rb = sub.add_parser(
        "step4-rollback", help="Step 4 way back: restore saved cmdline.txt and fstab."
    )
    p_step4_rb.set_defaults(func=_cmd_step4_rollback)

    p_step5 = sub.add_parser("step5", help="Step 5: write the 6-partition GPT in atomic order.")
    p_step5.set_defaults(func=_cmd_step5)

    p_step5_type = sub.add_parser(
        "step5-data-type",
        help="Correct the type of data on a disk that an earlier version of step 5 wrote.",
    )
    p_step5_type.set_defaults(func=_cmd_step5_data_type)

    p_step5_rb = sub.add_parser(
        "step5-rollback", help="Step 5 way back: restore saved MBR first, then clear GPT."
    )
    p_step5_rb.set_defaults(func=_cmd_step5_rollback)

    p_step6 = sub.add_parser(
        "step6",
        help="Step 6: today's system becomes slot A (format, test-boot, autoboot, confirm).",
    )
    p_step6.add_argument(
        "--phase",
        choices=("format", "test-boot", "autoboot", "confirm"),
        required=True,
        help="format | test-boot | autoboot | confirm",
    )
    p_step6.add_argument("--boot-a-part", type=Path, default=None, help="Partition 3 (boot-a).")
    p_step6.add_argument("--no-reboot", action="store_true", help="Do not invoke reboot.")
    p_step6.set_defaults(func=_cmd_step6)

    p_step6_rb = sub.add_parser(
        "step6-rollback", help="Step 6 way back: delete autoboot.txt from partition 1."
    )
    p_step6_rb.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Data root to check for Step 11 symlinks (default: --root).",
    )
    p_step6_rb.set_defaults(func=_cmd_step6_rollback)

    p_step7 = sub.add_parser(
        "step7", help="Step 7: stage slot B image, host/, links, models, state.json, and verify."
    )
    p_step7.add_argument("--bundle", type=Path, required=True, help="Signed slot bundle file.")
    p_step7.add_argument("--keyring", type=Path, required=True, help="PEM signing keyring file.")
    p_step7.add_argument(
        "--platform", default="rpi5-arm64", help="Target platform (default: rpi5-arm64)."
    )
    p_step7.add_argument("--boot-b-part", type=Path, default=None, help="Partition 4 (boot-b).")
    p_step7.add_argument("--root-b-part", type=Path, default=None, help="Partition 6 (root-b).")
    p_step7.add_argument(
        "--persistence-tsv", type=Path, default=None, help="Path to persistence.tsv."
    )
    p_step7.add_argument(
        "--models-dir", type=Path, default=None, help="Optional source directory for models."
    )
    p_step7.add_argument(
        "--allow-unweighted-io",
        action="store_true",
        help="Allow unweighted slot writes when IOWeight=50 systemd-run runner is unavailable.",
    )
    p_step7.set_defaults(func=_cmd_step7)

    p_step7_rb = sub.add_parser(
        "step7-rollback", help="Step 7 way back: remove symlinks, host/, and update/."
    )
    p_step7_rb.set_defaults(func=_cmd_step7_rollback)

    p_verify_b = sub.add_parser(
        "verify-slot-b", help="Run R4 pre-activation verification on slot B."
    )
    p_verify_b.add_argument("--root-b-part", type=Path, default=None, help="Partition 6 (root-b).")
    p_verify_b.add_argument(
        "--slot-b-root", type=Path, default=None, help="Mounted slot B root dir."
    )
    p_verify_b.add_argument(
        "--data-dir", type=Path, default=None, help="Data root (default: --root)."
    )
    p_verify_b.set_defaults(func=_cmd_verify_slot_b)

    p_step8 = sub.add_parser(
        "step8", help="Step 8: firmware trials on slot B (control, plain, held, panic, no-root)."
    )
    p_step8.add_argument(
        "--trial",
        choices=("control", "plain", "held", "panic", "no-root"),
        required=True,
        help="Trial name (order: plain -> held -> panic -> no-root, plus control).",
    )
    p_step8.add_argument(
        "--phase",
        choices=("arm", "check", "record"),
        required=True,
        help=(
            "arm (on today's system) | check (inside held trial) | record (back on today's system)."
        ),
    )
    p_step8.add_argument("--boot-b-part", type=Path, default=None, help="Partition 4 (boot-b).")
    p_step8.add_argument("--root-b-part", type=Path, default=None, help="Partition 6 (root-b).")
    p_step8.add_argument(
        "--data-dir", type=Path, default=Path("/data"), help="Data mount in held trial."
    )
    p_step8.add_argument(
        "--accept-script",
        type=Path,
        default=step8.DEFAULT_ACCEPT_SCRIPT,
        help="Path to accept_station.py for held --phase check.",
    )
    p_step8.add_argument("--no-reboot", action="store_true", help="Do not invoke reboot.")
    p_step8.set_defaults(func=_cmd_step8)

    p_step9 = sub.add_parser(
        "step9", help="Step 9: clean rewrite of slot B from bundle, activate, and confirm."
    )
    p_step9.add_argument(
        "--phase",
        choices=("activate", "confirm"),
        default="activate",
        help="activate (rewrite+arm on today's system) | confirm (after slot B commits).",
    )
    p_step9.add_argument("--bundle", type=Path, default=None, help="Signed slot bundle file.")
    p_step9.add_argument("--keyring", type=Path, default=None, help="PEM signing keyring file.")
    p_step9.add_argument(
        "--platform", default="rpi5-arm64", help="Target platform (default: rpi5-arm64)."
    )
    p_step9.add_argument("--boot-b-part", type=Path, default=None, help="Partition 4 (boot-b).")
    p_step9.add_argument("--root-b-part", type=Path, default=None, help="Partition 6 (root-b).")
    p_step9.add_argument("--data-dir", type=Path, default=Path("/data"), help="Data mount point.")
    p_step9.add_argument(
        "--allow-unweighted-io",
        action="store_true",
        help="Allow unweighted slot writes when IOWeight=50 systemd-run runner is unavailable.",
    )
    p_step9.add_argument("--no-reboot", action="store_true", help="Do not invoke reboot.")
    p_step9.set_defaults(func=_cmd_step9)

    p_step9_rb = sub.add_parser(
        "step9-rollback", help="Step 9 one-command way back: autoboot.txt back to slot A."
    )
    p_step9_rb.add_argument(
        "--data-dir", type=Path, default=Path("/data"), help="Data mount point."
    )
    p_step9_rb.add_argument("--no-reboot", action="store_true", help="Do not invoke reboot.")
    p_step9_rb.set_defaults(func=_cmd_step9_rollback)

    p_step10 = sub.add_parser(
        "step10", help="Step 10: pre/post conversion checks around switcher update into slot A."
    )
    p_step10.add_argument(
        "--phase",
        choices=("pre", "post"),
        required=True,
        help="pre (on slot B) | post (on slot A).",
    )
    p_step10.add_argument("--data-dir", type=Path, default=Path("/data"), help="Data mount point.")
    p_step10.set_defaults(func=_cmd_step10)

    p_step10_rb = sub.add_parser(
        "step10-rollback", help="Step 10 way back to today's system: delete autoboot.txt."
    )
    p_step10_rb.add_argument(
        "--data-dir", type=Path, default=Path("/data"), help="Data mount point."
    )
    p_step10_rb.set_defaults(func=_cmd_step10_rollback)

    p_step11 = sub.add_parser(
        "step11", help="Step 11: retire today's system by atomic renameat2(RENAME_EXCHANGE)."
    )
    p_step11.add_argument("--data-dir", type=Path, default=Path("/data"), help="Data mount point.")
    p_step11.add_argument(
        "--keep",
        type=Path,
        action="append",
        default=[],
        help="Repeatable recording file/directory to move into kept/.",
    )
    p_step11.set_defaults(func=_cmd_step11)

    p_step11_rb = sub.add_parser(
        "step11-rollback", help="Step 11 way back: move everything back and re-exchange links."
    )
    p_step11_rb.add_argument(
        "--data-dir", type=Path, default=Path("/data"), help="Data mount point."
    )
    p_step11_rb.set_defaults(func=_cmd_step11_rollback)

    p_step12 = sub.add_parser(
        "step12", help="Step 12: owner-confirmed removal of legacy-root/ and legacy-boot/."
    )
    p_step12.add_argument("--data-dir", type=Path, default=Path("/data"), help="Data mount point.")
    p_step12.add_argument(
        "--confirm-delete",
        type=str,
        default=None,
        help="Exact confirmation string naming both directories and their byte sizes.",
    )
    p_step12.set_defaults(func=_cmd_step12)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning a structured exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except common.ConvertError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        if type(exc).__name__ in (
            "SlotRefusalError",
            "AutobootError",
            "BootBackendError",
            "BundleVerificationError",
            "StateError",
        ):
            print(f"ERROR: {exc}", file=sys.stderr)
            return common.EXIT_PRECONDITION
        raise


if __name__ == "__main__":
    raise SystemExit(main())
