"""Step 9: Clean rewrite of slot B from signed bundle, activate, confirm, and 1-command rollback.

Implements ADR-0044 §5.6 row 9 and brief requirements R6, R13, and R17:
- ``activate``: re-verifies the signed bundle, streams BOTH ``boot.img.zst`` and
  ``root.img.zst`` fresh into slot B at workers' I/O weight (``IOWeight=50``) and
  reads both back against the signed manifest so NO Step 8 fault can remain;
  writes ``machine-id`` into slot B before its first boot (R13); removes Step 8
  trial probe artifacts; writes full ``SlotRecord`` metadata to
  ``data/update/state.json`` (R13); runs R4 pre-activation verification; and
  calls ``silvasonic_slot.switcher.SlotSwitcher.activate()``.
- ``confirm``: after slot B passes its own acceptance and commits ``autoboot.txt``,
  verifies partition 4 booted, ``autoboot.txt == valid_b``, and ``state.json``
  confirms slot B, then marks Step 9 ``proven``.
- ``step9-rollback``: one command rewriting ``autoboot.txt`` back to slot A
  (``[all] boot_partition=3``) in place via ``silvasonic_slot.autoboot``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from _convert import gpt, memroot, slot_bridge, step6, step7, step8
from _convert.common import (
    KillHook,
    PreconditionError,
    StateStore,
    emit_kill_point,
    fingerprint_from_table,
    get_disk_size_bytes,
    invalidate_steps_after,
    require_copies_verified,
    require_no_later_step_proven,
    require_step12_not_started,
    require_step_proven,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

DEFAULT_ROOT_B_MOUNT = Path("/run/silvasonic-convert/mnt-root-b")
DEFAULT_BOOT_A_MOUNT = Path("/run/silvasonic-convert/mnt-boot-a")
DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")


def _verify_gpt(disk_path: Path, state: dict[str, Any]) -> None:
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if table.table_type != "gpt" or len(table.partitions) < 6:
        raise PreconditionError("step 9 requires the 6-partition GPT")
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))


def run_step9_activate(
    *,
    root: Path,
    disk_path: Path,
    boot_b_part_path: Path,
    root_b_part_path: Path,
    bundle_path: Path,
    keyring_path: Path,
    state_dir: Path,
    platform: str = "rpi5-arm64",
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    slot_b_root_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    slot_bin: Path | None = None,
    systemd_io_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    allow_unweighted_io: bool = False,
    owner_fn: step7.OwnerFn = step7._default_owner,
    reboot_fn: Callable[[str], None] | None = None,
    trigger_reboot: bool = True,
    now_utc: dt.datetime | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 9 part 1: clean rewrite of slot B from bundle, R4 verify, and switcher activate."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 8)
    require_no_later_step_proven(state, 9)
    _verify_gpt(disk_path, state)

    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 3 or is_trial:
        raise PreconditionError(
            f"step 9 activation must run from today's system (partition 3, tryboot=False); "
            f"found partition={booted_part}, tryboot={is_trial}"
        )

    bundle_mod = slot_bridge.load_slot_module("bundle", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
    switcher_mod = slot_bridge.load_slot_module("switcher", slot_lib_dir=slot_lib_dir)

    try:
        manifest = bundle_mod.verify_and_read_bundle(
            bundle_path,
            keyring_path=keyring_path,
            now_utc=now_utc or dt.datetime.now(dt.UTC),
            clock_synced=True,
            work_dir=state_dir,
        )
        bundle_mod.verify_bundle_images(bundle_path, manifest)
    except bundle_mod.BundleVerificationError as exc:
        raise PreconditionError(f"bundle verification failed ({exc.code}): {exc}") from exc

    if manifest.platform != platform:
        raise PreconditionError(
            f"bundle platform {manifest.platform!r} != expected platform {platform!r}"
        )

    proc_mounts = under_root(root, "/proc/mounts")
    for label, part_path, needed in (
        ("boot-b", boot_b_part_path, manifest.boot_size_bytes),
        ("root-b", root_b_part_path, manifest.root_size_bytes),
    ):
        if not part_path.exists():
            raise PreconditionError(f"slot B partition {label} not found at {part_path}")
        if memroot.is_device_mounted(part_path, proc_mounts=proc_mounts):
            raise PreconditionError(f"slot B partition {label} ({part_path}) is currently mounted")
        if get_disk_size_bytes(part_path) < needed:
            raise PreconditionError(f"partition {label} smaller than image ({needed} B)")

    host_mid_path = root / "host" / "machine-id"
    if not host_mid_path.is_file():
        raise PreconditionError(f"persisted host/machine-id missing at {host_mid_path}")
    machine_id_val = host_mid_path.read_text(encoding="utf-8").strip().lower()

    resolved_slot_bin = slot_bridge.find_slot_bin(slot_bin)
    io_runner = (
        systemd_io_runner
        if systemd_io_runner is not None
        else slot_bridge.make_slot_write_runner(slot_bin=resolved_slot_bin)
    )
    io_weighted = io_runner is not None and resolved_slot_bin is not None
    io_desc = (
        f"at IOWeight={switcher_mod.WORKER_IO_WEIGHT} (via systemd-run)"
        if io_weighted
        else (
            f"UNWEIGHTED (direct write; IOWeight={switcher_mod.WORKER_IO_WEIGHT} "
            "unavailable without root + systemd-run + silvasonic-slot; "
            "requires --allow-unweighted-io on --apply)"
        )
    )

    plan = [
        f"Step 9 plan (the trial that counts) for bundle {bundle_path.name}:",
        f"  - Re-write BOTH boot-b ({manifest.boot_size_bytes} B) and root-b "
        f"({manifest.root_size_bytes} B) fresh from verified bundle {io_desc} "
        "and read back SHA-256 (wipes every Step 8 fault)",
        "  - Write /etc/machine-id into freshly written slot B root (R13)",
        "  - Remove Step 8 trial probe/acceptance files from data/update/",
        "  - Write complete SlotRecord metadata into data/update/state.json (R13)",
        "  - Run R4 pre-activation verification on slot B",
        "  - Arm one-shot tryboot via silvasonic_slot.switcher.SlotSwitcher.activate()",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "release": manifest.release,
            "io_weighted": io_weighted,
        }

    if not io_weighted and not allow_unweighted_io:
        raise PreconditionError(
            f"refusing unweighted slot B image write while station is recording: "
            f"IOWeight={switcher_mod.WORKER_IO_WEIGHT} systemd-run runner is unavailable "
            "(ensure root + systemd-run + silvasonic-slot, or pass --allow-unweighted-io "
            "in non-systemd test environments)"
        )

    step7._stream_slot_b_images(
        bundle_path=bundle_path,
        manifest=manifest,
        boot_b_part_path=boot_b_part_path,
        root_b_part_path=root_b_part_path,
        bundle_mod=bundle_mod,
        switcher_mod=switcher_mod,
        systemd_io_runner=io_runner,
        slot_bin=resolved_slot_bin,
        hook=hook,
        hook_prefix="step9",
    )

    @contextlib.contextmanager
    def _open_root_b() -> Any:
        if slot_b_root_dir is not None:
            yield slot_b_root_dir
            return
        with slot_bridge.mount_partition(
            root_b_part_path, fstype="ext4", mountpoint=DEFAULT_ROOT_B_MOUNT, writable=True
        ) as mnt:
            yield mnt

    with _open_root_b() as mounted_root_b:
        # Ensure no Step 8 trial artifacts exist in slot B (fresh image already has none;
        # also covers synthetic slot_b_root_dir fixtures in tests, L8).
        step8._clean_slot_b_trial_artifacts(
            mounted_root_b, created_dirs=list((state.get("step8") or {}).get("created_dirs") or [])
        )
        step7._write_machine_id_to_slot_root(mounted_root_b, machine_id_val, hook=hook)
        findings = step7.verify_slot_b_ready(
            root=root,
            slot_b_root=mounted_root_b,
            models=manifest.models,
            data_dir=root,
            slot_lib_dir=slot_lib_dir,
            owner_fn=owner_fn,
        )

    if findings:
        for f in findings:
            print(f"PRE-ACTIVATION FINDING: {f.message}")
        raise PreconditionError(
            f"slot B pre-activation verification failed: {'; '.join(f.message for f in findings)}"
        )

    # Remove Step 8 trial probe files
    for fname in ("last-trial-probe.json", "held-trial-acceptance.json"):
        (root / "update" / fname).unlink(missing_ok=True)

    # Write complete SlotRecord metadata for slot B (R13)
    station_rel, station_sh = slot_bridge.read_release_info(root)
    now_iso = state_mod.utc_now_iso(now_utc)
    slot_state = state_mod.SlotState(
        confirmed_slot="a",
        slots={
            "a": state_mod.SlotRecord(
                slot="a",
                status="confirmed",
                kind="legacy",
                confirmed_once=True,
                release=station_rel,
                platform=platform,
                schema_head=station_sh,
            ),
            "b": state_mod.SlotRecord(
                slot="b",
                status="written",
                kind="image",
                confirmed_once=False,
                release=manifest.release,
                platform=manifest.platform,
                schema_head=manifest.schema_head,
                built_at=manifest.built_at,
                boot_size_bytes=manifest.boot_size_bytes,
                boot_sha256=manifest.boot_sha256,
                root_size_bytes=manifest.root_size_bytes,
                root_sha256=manifest.root_sha256,
                bundle_name=manifest.bundle_name,
                bundle_sha256=manifest.bundle_sha256,
            ),
        },
        pending_trial=None,
        last_updated_at=now_iso,
    )
    state_mod.write_state_durable(
        root / "update" / "state.json",
        slot_state,
        kill_hook=hook,
        before_point="step9.before_slot_state",
        after_point="step9.after_slot_state",
    )

    state["step9"] = {
        "phase": "activated",
        "activated_at": utc_now_iso(),
        "release": manifest.release,
        "bundle_name": manifest.bundle_name,
        "bundle_sha256": manifest.bundle_sha256,
        "boot_sha256": manifest.boot_sha256,
        "root_sha256": manifest.root_sha256,
    }
    state["steps"]["9"] = {
        "status": "in_progress",
        "phase": "activated",
        "updated_at": utc_now_iso(),
    }
    store.save(state, hook=hook)

    switcher = step8._build_conversion_switcher(
        root=root,
        boot_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        boot_b_part_path=boot_b_part_path,
        root_b_part_path=root_b_part_path,
        slot_b_root_dir=slot_b_root_dir,
        dt_root=dt_root,
        slot_lib_dir=slot_lib_dir,
        reboot_fn=reboot_fn,
        trigger_reboot=trigger_reboot,
        platform=platform,
    )
    act_res = switcher.activate()
    return {
        "status": "activated",
        "release": manifest.release,
        "target_slot": act_res["target_slot"],
        "io_weighted": io_weighted,
    }


def run_step9_confirm(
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
    """Step 9 part 2: verify slot B passed acceptance and committed ``autoboot.txt``."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 8)
    require_no_later_step_proven(state, 9)
    _verify_gpt(disk_path, state)

    booted_part, _is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 4:
        raise PreconditionError(
            f"step 9 confirmation expects partition 4 (slot B), found partition {booted_part}"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    if bootsel_mount_dir is not None:
        ab_state = autoboot_mod.inspect_autoboot_file(bootsel_mount_dir / "autoboot.txt")
    elif boot_part_path is not None:
        ab_state = autoboot_mod.inspect_autoboot_fat_image(boot_part_path)
    else:
        ab_state = autoboot_mod.inspect_autoboot_fat_image(Path("/dev/disk/by-partlabel/bootsel"))
    if ab_state != "valid_b":
        raise PreconditionError(
            f"slot B is not committed in autoboot.txt (state={ab_state!r}, expected 'valid_b')"
        )

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.confirmed_slot != "b"
        or slot_st.slots["b"].status != "confirmed"
        or slot_st.pending_trial is not None
    ):
        raise PreconditionError(
            "data/update/state.json does not show slot B confirmed with no pending trial"
        )

    plan = [
        "Step 9 confirmation plan:",
        "  - Verified booted partition == 4 (slot B)",
        "  - Verified autoboot.txt == valid_b ([all] boot_partition=4)",
        "  - Verified data/update/state.json confirms slot B",
        "  - Record Step 9 as proven in conversion state.json",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    step9_state = dict(state.get("step9") or {})
    step9_state["phase"] = "proven"
    step9_state["confirmed_at"] = utc_now_iso()
    state["step9"] = step9_state
    state["steps"]["9"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "confirmed_slot": "b",
        "release": slot_st.slots["b"].release,
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "confirmed_slot": "b",
        "release": slot_st.slots["b"].release,
    }


def run_step9_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    boot_a_part_path: Path | None = None,
    boot_a_mount_dir: Path | None = None,
    slot_lib_dir: Path | None = None,
    reboot_fn: Callable[[str], None] | None = None,
    trigger_reboot: bool = True,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """One-command way back from Step 9: ``autoboot.txt`` back to slot A (in place, R6, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_step12_not_started(state, action="roll back step 9")
    _verify_gpt(disk_path, state)

    step11_st = state.get("steps", {}).get("11", {}).get("status")
    if step11_st in ("in_progress", "proven"):
        raise PreconditionError(
            f"cannot roll back to today's system while step 11 is {step11_st}; "
            "run step11-rollback first"
        )
    for legacy_rel in ("var/lib/silvasonic", "etc/silvasonic"):
        if (data_dir / legacy_rel).is_symlink():
            raise PreconditionError(
                f"refusing step9-rollback: {data_dir / legacy_rel} is a symlink "
                "(step 11 exchange already ran); run step11-rollback first"
            )
    if state.get("steps", {}).get("10", {}).get("status") == "proven":
        raise PreconditionError(
            "step 10 already updated slot A; slot A is no longer today's system — "
            "use `step10-rollback` to delete autoboot.txt and boot partition 1 instead"
        )

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    # H3: refuse unless switcher state still records slot A as kind=legacy, status=confirmed.
    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.slots["a"].kind != "legacy"
        or slot_st.slots["a"].status != "confirmed"
    ):
        a_kind = slot_st.slots["a"].kind if slot_st is not None else "missing"
        a_status = slot_st.slots["a"].status if slot_st is not None else "missing"
        raise PreconditionError(
            f"refusing step9-rollback: slot A is not today's confirmed legacy slot "
            f"(kind={a_kind!r}, status={a_status!r}; step 10 may be writing or have overwritten "
            "slot A). Use `step10-rollback` to boot partition 1 (today's system) instead."
        )

    # H3: verify boot-a files still match the SHA-256 hashes Step 6 recorded.
    expected_boot_files = (state.get("step6") or {}).get("boot_files")
    if isinstance(expected_boot_files, dict) and expected_boot_files:
        if boot_a_mount_dir is not None:
            actual_hashes = step6._collect_tree_hashes(boot_a_mount_dir)
            if actual_hashes != expected_boot_files:
                raise PreconditionError(
                    "refusing step9-rollback: boot-a files no longer match step 6 legacy boot "
                    "hashes (slot A was modified); use `step10-rollback` to boot partition 1"
                )
        else:
            dev_a = boot_a_part_path or Path("/dev/disk/by-partlabel/boot-a")
            if boot_a_part_path is not None or (bootsel_mount_dir is None and dev_a.exists()):
                with slot_bridge.mount_partition(
                    dev_a, fstype="vfat", mountpoint=DEFAULT_BOOT_A_MOUNT, writable=False
                ) as mnt_a:
                    actual_hashes = step6._collect_tree_hashes(mnt_a)
                if actual_hashes != expected_boot_files:
                    raise PreconditionError(
                        "refusing step9-rollback: boot-a files no longer match step 6 legacy boot "
                        "hashes (slot A was modified); use `step10-rollback` to boot partition 1"
                    )

    plan = [
        "Step 9 way back plan (return to today's system in slot A):",
        "  - Overwrite autoboot.txt in place to [all] boot_partition=3 (slot A) "
        "via silvasonic_slot.autoboot",
        "  - Update data/update/state.json confirmed_slot='a' and clear any pending trial",
        "  - Reboot plainly into today's system (unless --no-reboot)",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    emit_kill_point(hook, "step9_rollback.before_autoboot")
    if bootsel_mount_dir is not None:
        ab_path = bootsel_mount_dir / "autoboot.txt"
        cur = autoboot_mod.inspect_autoboot_file(ab_path)
        if cur != "valid_a":
            if cur == "valid_b":
                autoboot_mod.write_autoboot_in_place(ab_path, "a")
            else:
                autoboot_mod.repair_autoboot_file(ab_path, "a")
    else:
        target_dev = boot_part_path or Path("/dev/disk/by-partlabel/bootsel")
        cur = autoboot_mod.inspect_autoboot_fat_image(target_dev)
        if cur != "valid_a":
            if cur == "valid_b":
                autoboot_mod.write_autoboot_fat_image_in_place(target_dev, "a")
            else:
                with slot_bridge.mount_partition(
                    target_dev, fstype="vfat", mountpoint=DEFAULT_BOOTSEL_MOUNT, writable=True
                ) as mnt:
                    autoboot_mod.repair_autoboot_file(mnt / "autoboot.txt", "a")
    emit_kill_point(hook, "step9_rollback.after_autoboot")

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if slot_st is not None:
        slot_st.confirmed_slot = "a"
        slot_st.pending_trial = None
        slot_st.last_updated_at = state_mod.utc_now_iso()
        state_mod.write_state_durable(
            data_dir / "update" / "state.json",
            slot_st,
            kill_hook=hook,
            before_point="step9_rollback.before_slot_state",
            after_point="step9_rollback.after_slot_state",
        )

    state["steps"]["9"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    invalidate_steps_after(state, 9)
    store.save(state, hook=hook)

    if trigger_reboot:
        if reboot_fn is not None:
            reboot_fn("")
        else:
            slot_bridge.request_reboot_with_arg("")

    return {"status": "rolled_back", "autoboot_slot": "a"}
