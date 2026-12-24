"""Step 12: Owner-confirmed removal of legacy-root/ and legacy-boot/ (ADR-0044 §5.6, R9, R17).

Safety gates:
1. Step 11 must be ``proven`` and disk fingerprint must match.
2. Running slot must be confirmed (not an unconfirmed trial, ``autoboot.txt`` matches
   booted slot, ``data/update/state.json`` confirms running image slot with no pending trial).
3. Step 11 must be at least ``MIN_STEP11_AGE_DAYS`` (7 days) old.
4. Removal requires an explicit ``--confirm-delete`` string that names BOTH directories
   and BOTH exact byte sizes.
5. ``<data>/kept/`` is NEVER touched.
6. Resumable after a kill between removal and final state write (R17).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from _convert import gpt, slot_bridge
from _convert.common import (
    DEBIAN_TOP_LEVEL_ENTRIES,
    KillHook,
    PreconditionError,
    StateStore,
    dir_file_count_and_bytes,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    require_copies_verified,
    require_step_proven,
    utc_now_iso,
    verify_disk_fingerprint,
)

#: Allowed top-level names inside ``legacy-root/`` (Debian system dirs + excluded identity, LF19c).
_ALLOWED_LEGACY_ROOT_ENTRIES: frozenset[str] = DEBIAN_TOP_LEVEL_ENTRIES | frozenset(
    {"etc-silvasonic-excluded"}
)

#: Minimum waiting period after Step 11 before Step 12 may remove legacy trees (runbook & R9).
MIN_STEP11_AGE_DAYS = 7
MIN_STEP11_AGE_SECONDS = MIN_STEP11_AGE_DAYS * 86400

DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")


def _parse_iso_utc(raw: str) -> dt.datetime:
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _dir_size_bytes(directory: Path) -> int:
    """Sum regular file byte sizes inside *directory* without following symlinks."""
    if not directory.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(directory, followlinks=False):
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            with contextlib.suppress(OSError):
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    total += int(st.st_size)
    return total


def format_confirmation_string(
    *,
    legacy_root: Path,
    legacy_root_bytes: int,
    legacy_boot: Path,
    legacy_boot_bytes: int,
) -> str:
    """Build the exact confirmation string required by ``step12 --confirm-delete``."""
    return (
        f"DELETE {legacy_root} ({legacy_root_bytes} bytes) "
        f"AND {legacy_boot} ({legacy_boot_bytes} bytes)"
    )


def _verify_running_slot_confirmed(
    *,
    data_dir: Path,
    bootsel_dir: Path,
    dt_root: Path | None,
    slot_lib_dir: Path | None,
) -> str:
    """Refuse unless the currently booted slot is a confirmed image slot."""
    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part not in (3, 4):
        raise PreconditionError(
            f"step 12 requires running from a confirmed image slot (3 or 4), "
            f"found booted partition {booted_part}"
        )
    booted_slot = "a" if booted_part == 3 else "b"

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    ab_state = autoboot_mod.inspect_autoboot_file(bootsel_dir / "autoboot.txt")
    expected_ab = f"valid_{booted_slot}"
    if ab_state != expected_ab:
        raise PreconditionError(
            f"running slot {booted_slot!r} is not confirmed in autoboot.txt "
            f"(got {ab_state!r}, expected {expected_ab!r})"
        )
    if is_trial and ab_state != expected_ab:
        raise PreconditionError(f"running slot {booted_slot!r} is an unconfirmed trial boot")

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if slot_st is None:
        raise PreconditionError("data/update/state.json is missing; running slot not confirmed")
    if (
        slot_st.confirmed_slot != booted_slot
        or slot_st.slots[booted_slot].status != "confirmed"
        or slot_st.slots[booted_slot].kind != "image"
        or slot_st.pending_trial is not None
    ):
        raise PreconditionError(
            f"running slot {booted_slot!r} is not a confirmed image slot in state.json "
            f"(confirmed_slot={slot_st.confirmed_slot!r}, "
            f"status={slot_st.slots[booted_slot].status!r}, "
            f"pending_trial={slot_st.pending_trial is not None})"
        )
    return booted_slot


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


def run_step12(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    confirm_delete: str | None = None,
    min_age_days: int = MIN_STEP11_AGE_DAYS,
    now_utc: dt.datetime | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Remove ``legacy-root/`` and ``legacy-boot/`` after age, confirmation, and slot checks."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 11)

    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))

    # Gate 1: Minimum waiting period since Step 11 (R9)
    step11_ts_raw = (state.get("steps", {}).get("11") or {}).get("completed_at") or (
        state.get("step11") or {}
    ).get("completed_at")
    if not isinstance(step11_ts_raw, str) or not step11_ts_raw:
        raise PreconditionError("step 11 completion timestamp is missing from state.json")
    step11_at = _parse_iso_utc(step11_ts_raw)
    now = (now_utc or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    age_s = (now - step11_at).total_seconds()
    min_age_s = min_age_days * 86400
    if age_s < min_age_s:
        rem_hours = round((min_age_s - age_s) / 3600.0, 1)
        raise PreconditionError(
            f"step 11 is younger than the required {min_age_days} days waiting period "
            f"(elapsed {age_s / 86400.0:.2f} days; wait {rem_hours} more hours)"
        )

    # Gate 2: Running slot confirmed + compute directory sizes
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        confirmed_slot = _verify_running_slot_confirmed(
            data_dir=data_dir,
            bootsel_dir=p1_dir,
            dt_root=dt_root,
            slot_lib_dir=slot_lib_dir,
        )
        legacy_root = data_dir / "legacy-root"
        legacy_boot = p1_dir / "legacy-boot"

        # LF19(c): Refuse while legacy-root/ holds any top-level entry outside Debian's list!
        if legacy_root.is_dir() and not legacy_root.is_symlink():
            stray_legacy = [
                entry
                for entry in sorted(legacy_root.iterdir(), key=lambda p: p.name)
                if entry.name not in _ALLOWED_LEGACY_ROOT_ENTRIES
            ]
            if stray_legacy:
                details = "; ".join(
                    f"{e.name} ({dir_file_count_and_bytes(e)[0]} file(s), "
                    f"{dir_file_count_and_bytes(e)[1]} bytes)"
                    for e in stray_legacy
                )
                raise PreconditionError(
                    "refusing step 12: legacy-root/ holds unexpected entry/entries outside "
                    f"the Debian system list: {details}. Move them out of legacy-root/ before "
                    "deleting."
                )

        # Support idempotent resume after a kill between removal and final state write (R17)
        pending = state.get("step12_pending")
        if (
            isinstance(pending, dict)
            and isinstance(pending.get("required_confirmation"), str)
            and not legacy_root.exists()
            and not legacy_boot.exists()
        ):
            lr_bytes = int(pending["legacy_root_bytes"])
            lb_bytes = int(pending["legacy_boot_bytes"])
            required_confirm = str(pending["required_confirmation"])
        else:
            lr_bytes = _dir_size_bytes(legacy_root)
            lb_bytes = _dir_size_bytes(legacy_boot)
            required_confirm = format_confirmation_string(
                legacy_root=legacy_root,
                legacy_root_bytes=lr_bytes,
                legacy_boot=legacy_boot,
                legacy_boot_bytes=lb_bytes,
            )

    # Safety invariant: kept/ is never a target or inside either legacy directory
    kept_dir = (data_dir / "kept").resolve(strict=False)
    for target in (legacy_root.resolve(strict=False), legacy_boot.resolve(strict=False)):
        if target == kept_dir or kept_dir.is_relative_to(target):
            raise PreconditionError(f"refusing to delete: target {target} overlaps kept/")

    plan = [
        "Step 12 plan (irreversible removal of retired legacy trees):",
        f"  - Confirmed running image slot: {confirmed_slot}",
        f"  - Step 11 age: {age_s / 86400.0:.2f} days (>= {min_age_days} days required)",
        f"  - Will remove: {legacy_root} ({lr_bytes} bytes)",
        f"  - Will remove: {legacy_boot} ({lb_bytes} bytes)",
        f"  - Will NEVER touch: {data_dir / 'kept'}",
        f"  - Required --confirm-delete value:\n      {required_confirm}",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "confirmed_slot": confirmed_slot,
            "legacy_root": str(legacy_root),
            "legacy_root_bytes": lr_bytes,
            "legacy_boot": str(legacy_boot),
            "legacy_boot_bytes": lb_bytes,
            "required_confirmation": required_confirm,
        }

    if confirm_delete != required_confirm:
        raise PreconditionError(
            "explicit confirmation does not match both directories and exact sizes; "
            f"pass --confirm-delete {required_confirm!r}"
        )

    # Persist pending record BEFORE deleting so a kill before final state save can resume (R17)
    state["step12_pending"] = {
        "legacy_root": str(legacy_root),
        "legacy_root_bytes": lr_bytes,
        "legacy_boot": str(legacy_boot),
        "legacy_boot_bytes": lb_bytes,
        "required_confirmation": required_confirm,
        "started_at": utc_now_iso(),
    }
    store.save(state, hook=hook)

    if legacy_root.is_dir() and not legacy_root.is_symlink():
        emit_kill_point(hook, "step12.before_remove_legacy_root")
        shutil.rmtree(legacy_root)
        fsync_directory(data_dir)
        emit_kill_point(hook, "step12.after_remove_legacy_root")

    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=True
    ) as p1_dir:
        lb_live = p1_dir / "legacy-boot"
        if lb_live.is_dir() and not lb_live.is_symlink():
            emit_kill_point(hook, "step12.before_remove_legacy_boot")
            shutil.rmtree(lb_live)
            fsync_directory(p1_dir)
            emit_kill_point(hook, "step12.after_remove_legacy_boot")

    state.pop("step12_pending", None)
    state["steps"]["12"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "removed_legacy_root_bytes": lr_bytes,
        "removed_legacy_boot_bytes": lb_bytes,
        "confirmed_slot": confirmed_slot,
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "confirmed_slot": confirmed_slot,
        "removed_legacy_root_bytes": lr_bytes,
        "removed_legacy_boot_bytes": lb_bytes,
    }
