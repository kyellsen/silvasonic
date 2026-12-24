"""Step 10: Conversion pre/post checks around the switcher's own update into slot A (R7, R17).

The update itself is run by the operator with ``silvasonic-slot install <bundle>``
and ``silvasonic-slot activate``. This module checks before and after:
- ``pre``: confirmed slot B is running, partition 1 still holds today's intact
  boot files (including ``cmdline.txt`` with ``root=UUID=<root_fs_uuid>``) and
  today's root tree on ``data`` is intact, and slot A (``boot-a``/``root-a``) is
  unmounted and safe to overwrite.
- ``post``: confirmed image slot A is running, both slots are ``confirmed_once``,
  and partition 1 STILL holds today's intact boot files so deleting
  ``autoboot.txt`` still boots today's system.
- ``step10-rollback``: verifies partition 1 holds today's boot files and deletes
  ``autoboot.txt`` so partition 1 boots today's system again.
"""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any

from _convert import gpt, memroot, slot_bridge, step6
from _convert.common import (
    KillHook,
    PreconditionError,
    StateStore,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    invalidate_steps_after,
    require_copies_verified,
    require_no_later_step_active_or_proven,
    require_step_proven,
    sha256_file,
    utc_now_iso,
    verify_disk_fingerprint,
)

DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")

_KERNEL_CANDIDATES: tuple[str, ...] = (
    "kernel_2712.img",
    "kernel8.img",
    "vmlinuz",
    "Image",
    "bzImage",
)


def _verify_gpt(disk_path: Path, state: dict[str, Any]) -> None:
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if table.table_type != "gpt" or len(table.partitions) < 6:
        raise PreconditionError("step 10 requires the 6-partition GPT")
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))


@contextlib.contextmanager
def _open_bootsel(
    *,
    boot_part_path: Path | None,
    bootsel_mount_dir: Path | None,
    writable: bool,
) -> Any:
    if bootsel_mount_dir is not None:
        yield bootsel_mount_dir
        return
    dev = boot_part_path or Path("/dev/disk/by-partlabel/bootsel")
    with slot_bridge.mount_partition(
        dev, fstype="vfat", mountpoint=DEFAULT_BOOTSEL_MOUNT, writable=writable
    ) as mnt:
        yield mnt


def _verify_p1_boots_today_system(
    *,
    p1_dir: Path,
    data_dir: Path | None,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Prove partition 1 still holds today's intact boot files and data still holds today's root."""
    root_uuid = str(state.get("disk_fingerprint", {}).get("root_fs_uuid") or "")
    cmdline_path = p1_dir / "cmdline.txt"
    config_path = p1_dir / "config.txt"
    if not cmdline_path.is_file():
        raise PreconditionError(f"partition 1 is missing today's cmdline.txt at {cmdline_path}")
    if not config_path.is_file():
        raise PreconditionError(f"partition 1 is missing today's config.txt at {config_path}")

    cmdline = cmdline_path.read_text(encoding="utf-8", errors="replace").strip()
    if root_uuid:
        pat = re.compile(rf"(?:^|\s)root=UUID={re.escape(root_uuid)}(?:\s|$)")
        if pat.search(cmdline) is None:
            raise PreconditionError(
                f"partition 1 cmdline.txt does not name today's root=UUID={root_uuid}: {cmdline!r}"
            )

    found_kernels = [k for k in _KERNEL_CANDIDATES if (p1_dir / k).is_file()]
    if not found_kernels:
        raise PreconditionError(
            f"partition 1 has no bootable legacy kernel ({', '.join(_KERNEL_CANDIDATES)})"
        )

    # Compare every boot file recorded by Step 6 against live partition 1 by SHA-256
    step6_files = (state.get("step6") or {}).get("boot_files")
    checked_count = 0
    if isinstance(step6_files, dict) and step6_files:
        for rel, expected_sha in sorted(step6_files.items()):
            cand = p1_dir / rel
            if not cand.is_file():
                raise PreconditionError(
                    f"partition 1 is missing today's boot file {rel!r} recorded in step 6"
                )
            actual_sha = sha256_file(cand)
            if actual_sha != expected_sha:
                raise PreconditionError(
                    f"partition 1 boot file {rel!r} changed since step 6 "
                    f"(expected {expected_sha}, got {actual_sha})"
                )
            checked_count += 1

    # Verify today's root tree is still intact on data (step 11 has not retired it)
    if data_dir is not None:
        if not (data_dir / "silvasonic").is_symlink() or not (data_dir / "identity").is_symlink():
            raise PreconditionError(
                "data partition no longer holds step 7 symlinks (today's system may already be "
                "retired by step 11)"
            )
        fstab = data_dir / "etc" / "fstab"
        if not fstab.is_file():
            raise PreconditionError(f"today's /etc/fstab missing on data at {fstab}")
        if root_uuid and f"UUID={root_uuid}" not in fstab.read_text(
            encoding="utf-8", errors="replace"
        ):
            raise PreconditionError(f"today's /etc/fstab on data no longer names UUID={root_uuid}")

    return {
        "p1_legacy_bootable": True,
        "kernels": found_kernels,
        "step6_files_verified": checked_count,
    }


def run_step10_pre(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    boot_a_part_path: Path | None = None,
    root_a_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    proc_mounts: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 10 pre-check before running ``silvasonic-slot install`` + ``activate`` into slot A."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 9)
    _verify_gpt(disk_path, state)

    booted_part, _is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 4:
        raise PreconditionError(
            f"step 10 pre-check must run on confirmed slot B (partition 4), "
            f"found partition {booted_part}"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.confirmed_slot != "b"
        or slot_st.slots["b"].status != "confirmed"
        or slot_st.pending_trial is not None
    ):
        raise PreconditionError(
            "data/update/state.json does not confirm slot B as the running default"
        )

    # Check slot A partitions are unmounted and safe to overwrite
    mounts_file = proc_mounts if proc_mounts is not None else Path("/proc/mounts")
    for label, part in (
        ("boot-a", boot_a_part_path or slot_bridge.resolve_partition_device(disk_path, 3)),
        ("root-a", root_a_part_path or slot_bridge.resolve_partition_device(disk_path, 5)),
    ):
        if memroot.is_device_mounted(part, proc_mounts=mounts_file):
            raise PreconditionError(
                f"refusing step 10 pre-check: {label} ({part}) is currently mounted"
            )

    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(p1_dir / "autoboot.txt")
        if ab_state != "valid_b":
            raise PreconditionError(f"expected autoboot.txt == valid_b, got {ab_state!r}")
        p1_info = _verify_p1_boots_today_system(p1_dir=p1_dir, data_dir=data_dir, state=state)

    plan = [
        "Step 10 pre-check plan:",
        "  - Confirmed slot B is running and committed (autoboot.txt == valid_b)",
        "  - Verified partition 1 still holds today's intact boot files "
        "(way back: delete autoboot.txt)",
        "  - Verified slot A (boot-a, root-a) is unmounted and safe to overwrite",
        "  - Next: run `sudo silvasonic-slot install <bundle>` and `sudo silvasonic-slot activate`",
        "  - After slot A boots and commits, run `step10 --phase post --apply`",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, **p1_info}

    state["step10"] = {
        "phase": "pre_checked",
        "pre_checked_at": utc_now_iso(),
        **p1_info,
    }
    state["steps"]["10"] = {
        "status": "in_progress",
        "phase": "pre_checked",
        "updated_at": utc_now_iso(),
    }
    store.save(state, hook=hook)
    return {"status": "pre_checked", **p1_info}


def run_step10_post(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 10 post-check after the switcher updated and confirmed slot A."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 9)
    _verify_gpt(disk_path, state)

    booted_part, _is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 3:
        raise PreconditionError(
            f"step 10 post-check expects confirmed image slot A (partition 3), "
            f"found partition {booted_part}"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.confirmed_slot != "a"
        or slot_st.slots["a"].kind != "image"
        or slot_st.slots["a"].status != "confirmed"
        or not slot_st.slots["a"].confirmed_once
        or not slot_st.slots["b"].confirmed_once
        or slot_st.pending_trial is not None
    ):
        raise PreconditionError(
            "data/update/state.json does not confirm image slot A with both slots confirmed_once"
        )

    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(p1_dir / "autoboot.txt")
        if ab_state != "valid_a":
            raise PreconditionError(f"expected autoboot.txt == valid_a, got {ab_state!r}")
        p1_info = _verify_p1_boots_today_system(p1_dir=p1_dir, data_dir=data_dir, state=state)

    plan = [
        "Step 10 post-check plan:",
        f"  - Verified confirmed image slot A ({slot_st.slots['a'].release}) on partition 3",
        "  - Verified both slot A and slot B are confirmed_once "
        "(silvasonic-slot rollback available)",
        "  - Re-verified partition 1 still holds today's intact boot files "
        "(way back to today's system: delete autoboot.txt)",
        "  - Mark Step 10 as proven in conversion state.json",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan, **p1_info}

    step10_state = dict(state.get("step10") or {})
    step10_state.update(
        {
            "phase": "proven",
            "post_checked_at": utc_now_iso(),
            "slot_a_release": slot_st.slots["a"].release,
            **p1_info,
        }
    )
    state["step10"] = step10_state
    state["steps"]["10"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "slot_a_release": slot_st.slots["a"].release,
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "slot_a_release": slot_st.slots["a"].release,
        **p1_info,
    }


def run_step10_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path | None = None,
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Way back from Step 10 to today's system: delete ``autoboot.txt`` so p1 boots (R7, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_no_later_step_active_or_proven(state, 10, action="roll back step 10")
    _verify_gpt(disk_path, state)
    if data_dir is not None:
        for legacy_rel in ("var/lib/silvasonic", "etc/silvasonic"):
            if (data_dir / legacy_rel).is_symlink():
                raise PreconditionError(
                    f"refusing step10-rollback: {data_dir / legacy_rel} is a symlink "
                    "(step 11 exchange already ran); run step11-rollback first"
                )

    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        _verify_p1_boots_today_system(p1_dir=p1_dir, data_dir=data_dir, state=state)

    plan = [
        "Step 10 way back to today's system plan:",
        "  - Verified partition 1 still holds today's intact boot files "
        "(cmdline.txt, config.txt, kernel)",
        "  - Remove autoboot.txt from partition 1 (leaving all legacy boot files intact)",
        "  - On next plain reboot, firmware partition-walks to p1 and boots today's system",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    removed = False
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=True
    ) as p1_dir:
        ab_path = p1_dir / "autoboot.txt"
        before_other = step6._collect_tree_hashes(p1_dir, exclude_names=frozenset({"autoboot.txt"}))
        if ab_path.exists() or ab_path.is_symlink():
            emit_kill_point(hook, "step10_rollback.before_unlink")
            ab_path.unlink()
            fsync_directory(p1_dir)
            emit_kill_point(hook, "step10_rollback.after_unlink")
            removed = True
        after_other = step6._collect_tree_hashes(p1_dir, exclude_names=frozenset({"autoboot.txt"}))
        if after_other != before_other:
            raise PreconditionError("unexpected change to legacy boot files on partition 1")

    now_rb = utc_now_iso()
    state["steps"]["10"] = {
        "status": "rolled_back",
        "rolled_back_at": now_rb,
    }
    # M1b: deleting autoboot.txt returns the station to partition 1 (today's system) and
    # leaves slot B and image slot A inactive. Invalidate Steps 6, 8, and 9 so unwinding
    # via step7-rollback -> step5-rollback has no dead end (Step 7 stays proven until
    # step7-rollback removes symlinks, host/, and update/).
    for superseded in ("6", "8", "9"):
        entry = state.get("steps", {}).get(superseded)
        if isinstance(entry, dict) and entry.get("status") in ("proven", "in_progress"):
            state["steps"][superseded] = {
                "status": "invalidated",
                "invalidated_by_rollback_of": 10,
                "invalidated_at": now_rb,
            }
    if isinstance(state.get("step6"), dict):
        state["step6"]["phase"] = "rolled_back"
    invalidate_steps_after(state, 10)
    store.save(state, hook=hook)
    return {"status": "rolled_back", "autoboot_removed": removed}
