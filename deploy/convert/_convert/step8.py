"""Step 8: Firmware trials on slot B (ADR-0044 §5.6 row 8, §5.7, R5, R17).

Runs the four ordered trials (``plain``, ``held``, ``panic``, ``no-root``) plus
the ``control`` (a plain reboot does not enter the trial). Each trial injects its
fault into slot B's copy, arms through ``silvasonic_slot.switcher.SlotSwitcher``,
and after returning to today's system reads and records:
- which partition booted (must be partition 3, ``tryboot=False``);
- elapsed time from arming to return boot;
- the reason from ``data/update/update-log.jsonl`` and trial probe;
- whether recording is back (via the shared ``deploy/native/recorder_check.py``).

Any trial that ends differently than expected is recorded as ``failed`` and stops
the order. ``held`` prints the operator checklist and provides ``--phase check``
to run ``accept_station.py`` while signed in to slot B as ``station``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from _convert import gpt, memroot, slot_bridge
from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    atomic_write_bytes,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    require_copies_verified,
    require_no_later_step_proven,
    require_step_proven,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

#: Strict execution order of the four fault trials (R5, ADR-0044 §5.7).
ORDERED_TRIALS: tuple[str, ...] = ("plain", "held", "panic", "no-root")
ALL_TRIALS: tuple[str, ...] = ("control", *ORDERED_TRIALS)

DEFAULT_BOOT_B_MOUNT = Path("/run/silvasonic-convert/mnt-boot-b")
DEFAULT_ROOT_B_MOUNT = Path("/run/silvasonic-convert/mnt-root-b")
DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")
DEFAULT_ACCEPT_SCRIPT = Path("/opt/silvasonic/current/deploy/native/accept_station.py")

#: Default wait budget for the first finished recording segment after reboot (LF5).
DEFAULT_RECORDING_WAIT_TIMEOUT_S = 120.0
DEFAULT_RECORDING_POLL_INTERVAL_S = 3.0

#: Names of trial-only files injected into slot B (wiped between trials and by Step 9).
#: None of these paths exists in the image; trials never modify or remove image files (LF7).
_RECORDER_FAULT_DROPIN_REL = "etc/systemd/system/silvasonic-recorder@.service.d/99-step8-fault.conf"
_HOLD_DROPIN_REL = "etc/systemd/system/silvasonic-slot-confirm.service.d/99-convert-hold.conf"
_HOLD_MARKER_REL = "etc/silvasonic-convert-hold-confirm"
_PANIC_UNIT_REL = "etc/systemd/system/silvasonic-convert-trial-panic.service"
_PANIC_WANTS_REL = (
    "etc/systemd/system/multi-user.target.wants/silvasonic-convert-trial-panic.service"
)
_PROBE_UNIT_REL = "etc/systemd/system/silvasonic-convert-trial-probe.service"
_PROBE_WANTS_REL = (
    "etc/systemd/system/multi-user.target.wants/silvasonic-convert-trial-probe.service"
)
_PROBE_SCRIPT_REL = "usr/local/sbin/silvasonic-convert-trial-probe"

_OPEN_TIMEOUT_RE = re.compile(r"(?:^|\s)watchdog\.open_timeout=(\d+)(?:\s|$)")
_PANIC_SECONDS_RE = re.compile(r"(?:^|\s)panic=(\d+)(?:\s|$)")
_PANIC_TOKEN_RE = re.compile(r"(?:^|\s)panic=\S+")
_ROOT_TOKEN_RE = re.compile(r"(?:^|\s)root=\S+")


def _control_boot_elapsed_s(trials_map: dict[str, Any]) -> float:
    """Return measured plain-reboot duration from the ``control`` trial (clamped 20..180 s)."""
    ctrl = trials_map.get("control")
    if isinstance(ctrl, dict):
        raw = ctrl.get("elapsed_s")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            return float(min(180.0, max(20.0, float(raw))))
    return 60.0


def _verify_step8_preconditions(disk_path: Path, state: dict[str, Any]) -> None:
    require_copies_verified(state)
    require_step_proven(state, 7)
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))


def _check_trial_order(state: dict[str, Any], trial: str) -> None:
    """Enforce strict order ``plain -> held -> panic -> no-root`` and halt on any failure."""
    if trial not in ALL_TRIALS:
        raise PreconditionError(f"unknown step 8 trial {trial!r}; expected one of {ALL_TRIALS}")
    step8_state = state.get("step8") or {}
    trials = step8_state.get("trials", {}) if isinstance(step8_state, dict) else {}

    if trial == "control":
        return

    idx = ORDERED_TRIALS.index(trial)
    for prev in ORDERED_TRIALS[:idx]:
        prev_rec = trials.get(prev)
        if not isinstance(prev_rec, dict) or prev_rec.get("status") != "passed":
            prev_status = prev_rec.get("status") if isinstance(prev_rec, dict) else "not run"
            prev_reason = prev_rec.get("reason", "") if isinstance(prev_rec, dict) else ""
            detail = f" ({prev_reason})" if prev_reason else ""
            raise PreconditionError(
                f"cannot run trial {trial!r}: prerequisite trial {prev!r} has status "
                f"{prev_status!r}{detail} (required order: {' -> '.join(ORDERED_TRIALS)})"
            )


def _planned_trial_dirs(trial: str, slot_b_root: Path) -> list[str]:
    """Return directories below *slot_b_root* that *trial* will newly create (L5)."""
    rels: list[str] = []
    if trial in ("plain", "held", "panic"):
        rels.extend((_PROBE_SCRIPT_REL, _PROBE_UNIT_REL, _PROBE_WANTS_REL))
    if trial == "plain":
        rels.append(_RECORDER_FAULT_DROPIN_REL)
    elif trial == "held":
        rels.extend((_HOLD_MARKER_REL, _HOLD_DROPIN_REL))
    elif trial == "panic":
        rels.extend((_HOLD_MARKER_REL, _HOLD_DROPIN_REL, _PANIC_UNIT_REL, _PANIC_WANTS_REL))
    missing: list[str] = []
    for rel in rels:
        cur = (slot_b_root / rel).parent
        while not cur.exists() and cur != slot_b_root and slot_b_root in cur.parents:
            rel_d = cur.relative_to(slot_b_root).as_posix()
            if rel_d not in missing:
                missing.append(rel_d)
            cur = cur.parent
    return sorted(missing, key=lambda s: s.count("/"))


def _mkdir_tracked(slot_b_root: Path, dir_path: Path, created_dirs: list[str] | None) -> None:
    """Create *dir_path* and record any newly created directories relative to *slot_b_root*."""
    missing: list[Path] = []
    cur = dir_path
    while not cur.exists() and cur != slot_b_root and slot_b_root in cur.parents:
        missing.append(cur)
        cur = cur.parent
    dir_path.mkdir(parents=True, exist_ok=True)
    if created_dirs is not None:
        for d in reversed(missing):
            rel = d.relative_to(slot_b_root).as_posix()
            if rel not in created_dirs:
                created_dirs.append(rel)


def _clean_slot_b_trial_artifacts(
    slot_b_root: Path,
    *,
    created_dirs: Sequence[str] | None = None,
) -> None:
    """Remove Step 8 fault/probe artifacts from *slot_b_root* without touching image files (LF7)."""
    for rel in (
        _RECORDER_FAULT_DROPIN_REL,
        _HOLD_DROPIN_REL,
        _HOLD_MARKER_REL,
        _PANIC_UNIT_REL,
        _PANIC_WANTS_REL,
        _PROBE_UNIT_REL,
        _PROBE_WANTS_REL,
        _PROBE_SCRIPT_REL,
    ):
        p = slot_b_root / rel
        if p.is_symlink() or p.is_file():
            p.unlink()
    # Only remove directories that Step 8 itself created (never an image directory, LF7).
    if created_dirs:
        for rel in sorted(set(created_dirs), key=lambda s: s.count("/"), reverse=True):
            d = slot_b_root / rel
            if d.is_dir() and not d.is_symlink():
                with contextlib.suppress(OSError):
                    d.rmdir()


def _install_trial_probe(
    slot_b_root: Path,
    *,
    trial_id: str,
    created_dirs: list[str] | None = None,
    hook: KillHook | None = None,
) -> None:
    """Install a small trial-only oneshot in *slot_b_root* recording DT partition and cmdline."""
    emit_kill_point(hook, "step8.probe.before_install")
    script_path = slot_b_root / _PROBE_SCRIPT_REL
    _mkdir_tracked(slot_b_root, script_path.parent, created_dirs)
    script_body = (
        "#!/usr/bin/env python3\n"
        "import json, os, struct, time\n"
        "from pathlib import Path\n"
        "dt = Path('/proc/device-tree/chosen/bootloader')\n"
        "if not dt.is_dir():\n"
        "    dt = Path('/run/silvasonic-dt/chosen/bootloader')\n"
        "pf = dt / 'partition'\n"
        "tf = dt / 'tryboot'\n"
        "part = struct.unpack('>I', pf.read_bytes())[0] if pf.is_file() else 0\n"
        "tb = (struct.unpack('>I', tf.read_bytes())[0] == 1) if tf.is_file() else False\n"
        "cmdline = Path('/proc/cmdline').read_text(encoding='utf-8', errors='replace').strip()\n"
        "out = Path('/data/update/last-trial-probe.json')\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "tmp = out.with_suffix('.tmp')\n"
        f"payload = {{'trial_id': {trial_id!r}, 'partition': part, 'tryboot': tb, "
        "'cmdline': cmdline, 'booted_at': time.time()}\n"
        "tmp.write_text(json.dumps(payload, indent=2) + '\\n', encoding='utf-8')\n"
        "os.replace(tmp, out)\n"
    )
    emit_kill_point(hook, "step8.probe.before_script")
    atomic_write_bytes(script_path, script_body.encode("utf-8"), mode=0o755)
    emit_kill_point(hook, "step8.probe.after_script")

    unit_path = slot_b_root / _PROBE_UNIT_REL
    _mkdir_tracked(slot_b_root, unit_path.parent, created_dirs)
    unit_body = (
        "[Unit]\n"
        "Description=Silvasonic Conversion Step 8 Trial Probe\n"
        "After=local-fs.target silvasonic-slot-guard.service\n"
        "Before=silvasonic-slot-confirm.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart=/{_PROBE_SCRIPT_REL}\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    emit_kill_point(hook, "step8.probe.before_unit")
    atomic_write_bytes(unit_path, unit_body.encode("utf-8"), mode=0o644)
    emit_kill_point(hook, "step8.probe.after_unit")
    wants = slot_b_root / _PROBE_WANTS_REL
    _mkdir_tracked(slot_b_root, wants.parent, created_dirs)
    emit_kill_point(hook, "step8.probe.before_link")
    if wants.is_symlink() or wants.exists():
        wants.unlink()
    os.symlink(f"/{_PROBE_UNIT_REL}", wants)
    fsync_directory(wants.parent)
    emit_kill_point(hook, "step8.probe.after_link")


def _install_confirm_hold(
    slot_b_root: Path,
    *,
    reason: str,
    created_dirs: list[str] | None = None,
    hook: KillHook | None = None,
    hook_prefix: str = "step8.held",
) -> None:
    """Withhold ``silvasonic-slot-confirm.service`` via marker + drop-in so slot B cannot commit."""
    marker = slot_b_root / _HOLD_MARKER_REL
    dropin = slot_b_root / _HOLD_DROPIN_REL
    _mkdir_tracked(slot_b_root, marker.parent, created_dirs)
    _mkdir_tracked(slot_b_root, dropin.parent, created_dirs)
    emit_kill_point(hook, f"{hook_prefix}.before_hold_marker")
    atomic_write_bytes(marker, f"{reason}\n".encode(), mode=0o644)
    emit_kill_point(hook, f"{hook_prefix}.after_hold_marker")
    emit_kill_point(hook, f"{hook_prefix}.before_hold_dropin")
    atomic_write_bytes(
        dropin,
        (f"# {reason}\n[Unit]\nConditionPathExists=!/{_HOLD_MARKER_REL}\n").encode(),
        mode=0o644,
    )
    emit_kill_point(hook, f"{hook_prefix}.after_hold_dropin")


def _inject_fault_into_slot_b(
    *,
    trial: str,
    trial_id: str,
    slot_b_root: Path,
    boot_b_dir: Path | None,
    hook: KillHook | None,
    created_dirs: list[str] | None = None,
    orig_boot_b_cmdline: str | None = None,
    restore_boot_b_cmdline: bool = False,
) -> dict[str, Any]:
    """Write *trial*'s exact fault into slot B's root and/or boot partition copy."""
    _clean_slot_b_trial_artifacts(slot_b_root, created_dirs=created_dirs)
    if created_dirs is not None:
        created_dirs.clear()
    meta: dict[str, Any] = {}

    # L1: If an earlier no-root trial edited cmdline-b.txt, restore the pristine original
    # before arming any other trial so slot B never boots with the no-root command line.
    if restore_boot_b_cmdline and trial != "no-root":
        if boot_b_dir is None or orig_boot_b_cmdline is None:
            raise PreconditionError(
                "boot-b cmdline-b.txt was modified by a prior no-root trial and cannot be restored"
            )
        cmdline_path = boot_b_dir / "cmdline-b.txt"
        emit_kill_point(hook, "step8.restore_boot_b.before_cmdline")
        atomic_write_bytes(cmdline_path, orig_boot_b_cmdline.encode("utf-8"), mode=0o644)
        emit_kill_point(hook, "step8.restore_boot_b.after_cmdline")
        meta["boot_b_restored"] = True

    if trial == "plain":
        _install_trial_probe(slot_b_root, trial_id=trial_id, created_dirs=created_dirs, hook=hook)
        dropin_path = slot_b_root / _RECORDER_FAULT_DROPIN_REL
        _mkdir_tracked(slot_b_root, dropin_path.parent, created_dirs)
        emit_kill_point(hook, "step8.plain.before_mask_recorder")
        atomic_write_bytes(
            dropin_path,
            (
                b"# Step 8 plain trial: disable Recorder without modifying image unit.\n"
                b"[Unit]\n"
                b"ConditionPathExists=/nonexistent/step8-plain\n"
            ),
            mode=0o644,
        )
        emit_kill_point(hook, "step8.plain.after_mask_recorder")
        meta["fault"] = (
            f"silvasonic-recorder@.service disabled via drop-in /{_RECORDER_FAULT_DROPIN_REL}"
        )

    elif trial == "held":
        _install_trial_probe(slot_b_root, trial_id=trial_id, created_dirs=created_dirs, hook=hook)
        _install_confirm_hold(
            slot_b_root,
            reason="Step 8 held trial: withhold confirmation so deadline timer ends trial.",
            created_dirs=created_dirs,
            hook=hook,
            hook_prefix="step8.held",
        )
        meta["fault"] = f"confirmation withheld via /{_HOLD_MARKER_REL}"

    elif trial == "panic":
        _install_trial_probe(slot_b_root, trial_id=trial_id, created_dirs=created_dirs, hook=hook)
        # M2: Also install the confirmation hold marker during panic so if the panic unit
        # fails to fire, slot B can NEVER commit [all] boot_partition=4 during Step 8.
        _install_confirm_hold(
            slot_b_root,
            reason="Step 8 panic trial: prevent accidental confirmation if panic unit fails.",
            created_dirs=created_dirs,
            hook=hook,
            hook_prefix="step8.panic",
        )
        panic_unit = slot_b_root / _PANIC_UNIT_REL
        _mkdir_tracked(slot_b_root, panic_unit.parent, created_dirs)
        panic_body = (
            "[Unit]\n"
            "Description=Silvasonic Conversion Step 8 Panic Trial\n"
            "After=local-fs.target silvasonic-slot-guard.service "
            "silvasonic-convert-trial-probe.service\n"
            "Before=silvasonic-slot-confirm.service\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            "ExecCondition=/usr/bin/sh -c 'test \"$(od -An -tx1 -N4 "
            '/proc/device-tree/chosen/bootloader/tryboot 2>/dev/null | tr -d " \\n")" '
            '= "00000001" -o "$(od -An -tx1 -N4 '
            '/run/silvasonic-dt/chosen/bootloader/tryboot 2>/dev/null | tr -d " \\n")" '
            '= "00000001"\'\n'
            "ExecStart=/usr/bin/sh -c 'sync; echo 1 > /proc/sys/kernel/sysrq; "
            "echo c > /proc/sysrq-trigger'\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        emit_kill_point(hook, "step8.panic.before_unit")
        atomic_write_bytes(panic_unit, panic_body.encode("utf-8"), mode=0o644)
        wants = slot_b_root / _PANIC_WANTS_REL
        _mkdir_tracked(slot_b_root, wants.parent, created_dirs)
        os.symlink(f"/{_PANIC_UNIT_REL}", wants)
        fsync_directory(wants.parent)
        emit_kill_point(hook, "step8.panic.after_unit")
        meta["fault"] = "kernel panic triggered via sysrq-trigger (ended by panic=10)"

    elif trial == "no-root":
        if boot_b_dir is None:
            raise PreconditionError("no-root trial requires access to boot-b to edit cmdline-b.txt")
        cmdline_path = boot_b_dir / "cmdline-b.txt"
        if not cmdline_path.is_file():
            raise PreconditionError(f"cmdline-b.txt not found on boot-b at {cmdline_path}")
        pristine_raw = (
            orig_boot_b_cmdline
            if orig_boot_b_cmdline is not None
            else cmdline_path.read_text(encoding="utf-8")
        )
        orig = pristine_raw.strip()
        m_open = _OPEN_TIMEOUT_RE.search(orig)
        if m_open is None:
            raise PreconditionError(f"cmdline-b.txt lacks watchdog.open_timeout=<N>: {orig!r}")
        open_timeout_s = int(m_open.group(1))
        # Replace root= with a nonexistent PARTLABEL and REMOVE panic= completely (ADR-0044 §5.7)
        modified = _ROOT_TOKEN_RE.sub(" root=PARTLABEL=silvasonic-nonexistent-root", orig)
        modified = _PANIC_TOKEN_RE.sub("", modified)
        modified = " ".join(modified.split()) + "\n"
        emit_kill_point(hook, "step8.no_root.before_cmdline")
        atomic_write_bytes(cmdline_path, modified.encode("utf-8"), mode=0o644)
        emit_kill_point(hook, "step8.no_root.after_cmdline")
        meta["fault"] = "cmdline-b.txt points at nonexistent root without panic="
        meta["open_timeout_s"] = open_timeout_s
        meta["orig_boot_b_cmdline"] = pristine_raw

    return meta


def _list_active_recorders(*, root: Path, slot_lib_dir: Path | None = None) -> list[str]:
    """Return active ``silvasonic-recorder@<inst>.service`` instance names on this host (M1)."""
    confirm_mod = slot_bridge.load_slot_module("confirm", slot_lib_dir=slot_lib_dir)
    env = confirm_mod.build_default_confirmation_environment(data_dir=root)
    return [
        inst
        for inst in env.list_recorder_instances()
        if env.is_unit_active(f"silvasonic-recorder@{inst}.service")
    ]


def _check_recording_back_live(
    *,
    root: Path,
    boot_back_wall_s: float,
    slot_lib_dir: Path | None = None,
) -> tuple[bool, str]:
    """Verify at least one Recorder is active and recording after *boot_back_wall_s*."""
    confirm_mod = slot_bridge.load_slot_module("confirm", slot_lib_dir=slot_lib_dir)
    rc = confirm_mod.load_recorder_check()
    env = confirm_mod.build_default_confirmation_environment(data_dir=root)
    station_rel, _ = slot_bridge.read_release_info(root)
    instances = env.list_recorder_instances()
    if not instances:
        return False, "no silvasonic-recorder@ instance found"
    recording_ok = 0
    for inst in instances:
        unit = f"silvasonic-recorder@{inst}.service"
        if not env.is_unit_active(unit):
            return False, f"Recorder unit {unit} is not active"
        doc, _st, err = env.read_and_validate_status(env.recorder_status_path(inst), inst)
        if doc is None:
            return False, f"Recorder {inst} status unreadable: {err}"
        ok, reason, _obs = rc.evaluate_recorder_status(
            doc,
            expected_release=station_rel or "",
            switch_wall_s=boot_back_wall_s,
            before=None,
        )
        if ok:
            recording_ok += 1
        else:
            return False, f"Recorder {inst} not recording after reboot: {reason}"
    return (recording_ok > 0), (f"{recording_ok} recorder(s) recording" if recording_ok else "none")


def _build_conversion_switcher(
    *,
    root: Path,
    boot_part_path: Path | None,
    bootsel_mount_dir: Path | None,
    boot_b_part_path: Path,
    root_b_part_path: Path,
    slot_b_root_dir: Path | None,
    dt_root: Path | None,
    slot_lib_dir: Path | None,
    reboot_fn: Callable[[str], None] | None,
    trigger_reboot: bool,
    platform: str,
) -> Any:
    """Construct the real ``SlotSwitcher`` wired to today's station & conversion overrides."""
    boot_mod = slot_bridge.load_slot_module("boot", slot_lib_dir=slot_lib_dir)
    confirm_mod = slot_bridge.load_slot_module("confirm", slot_lib_dir=slot_lib_dir)
    switcher_mod = slot_bridge.load_slot_module("switcher", slot_lib_dir=slot_lib_dir)

    real_runner = slot_bridge.make_boot_command_runner()

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "reboot":
            arg = cmd[1] if len(cmd) > 1 else ""
            if reboot_fn is not None:
                reboot_fn(arg)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if not trigger_reboot:
                return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_runner(cmd)

    resolved_dt = slot_bridge.resolve_dt_root(dt_root)
    if bootsel_mount_dir is not None:
        backend = boot_mod.Pi5FirmwareBootBackend(
            device_tree_root=resolved_dt,
            bootsel_device=boot_part_path or bootsel_mount_dir,
            mountpoint=bootsel_mount_dir,
            runner=_runner,
            manage_mounts=False,
        )
    else:
        backend = boot_mod.Pi5FirmwareBootBackend(
            device_tree_root=resolved_dt,
            bootsel_device=boot_part_path or boot_mod.DEFAULT_BOOTSEL_DEVICE,
            mountpoint=DEFAULT_BOOTSEL_MOUNT,
            runner=_runner,
            manage_mounts=True,
        )

    run_dir = root / "update" / ".run-slot"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg = switcher_mod.SwitcherConfig(
        platform=platform,
        data_dir=root,
        run_dir=run_dir,
        partition_paths={"boot-b": boot_b_part_path, "root-b": root_b_part_path},
        slot_root_provider=(lambda _slot: slot_b_root_dir) if slot_b_root_dir is not None else None,
        is_partition_mounted=((lambda _lbl: False) if slot_b_root_dir is not None else None),
        running_slot_metadata=lambda: (slot_bridge.read_release_info(root)[0], None),
        running_slot_schema_head=lambda: slot_bridge.read_release_info(root)[1],
    )
    if slot_b_root_dir is not None:
        env_kwargs: dict[str, Any] = {}
        dc_fields = getattr(confirm_mod.ConfirmationEnvironment, "__dataclass_fields__", {})
        if "probe_usb_audio" in dc_fields:
            usb_audio_mod = slot_bridge.load_slot_module("usb_audio", slot_lib_dir=slot_lib_dir)
            env_kwargs["probe_usb_audio"] = lambda: usb_audio_mod.UsbAudioProbe(
                readable=True, audio_device_count=0, root_hub_count=1
            )
        if "count_alsa_capture_cards" in dc_fields:
            env_kwargs["count_alsa_capture_cards"] = lambda: (0, "ok")
        env = confirm_mod.ConfirmationEnvironment(
            is_data_mounted=lambda: True,
            is_identity_mounted=lambda: True,
            check_topology=lambda: (True, "ok"),
            unit_status=lambda _u: ("active", "success"),
            failed_release_units=lambda: [],
            read_db_schema_version=lambda: confirm_mod.read_station_db_schema_version(
                root / "silvasonic" / "database" / "silvasonic.db"
            ),
            has_cgroup_memory_controller=lambda: True,
            check_api_health=lambda: (True, "http_200"),
            check_gateway_health=lambda: (True, "http_200"),
            list_recorder_instances=lambda: [],
            is_unit_active=lambda _u: False,
            unit_main_pid=lambda _u: 0,
            read_proc_exe=lambda _p: None,
            exe_in_release=lambda _e, _r: True,
            read_and_validate_status=lambda _p, _i: (None, None, None),
            recorder_status_path=lambda _i: root / "none",
            recorder_config_path=lambda _i: root / "none",
            prune_set_aside=lambda: None,
            **env_kwargs,
        )
    else:
        default_env = confirm_mod.build_default_confirmation_environment(data_dir=root)
        # On today's station, root IS data (mounted at /), so is_data_mounted is True.
        default_env.is_data_mounted = lambda: True
        env = default_env

    return switcher_mod.SlotSwitcher(boot_backend=backend, config=cfg, confirm_env=env)


def run_step8_arm(
    *,
    trial: str,
    root: Path,
    disk_path: Path,
    boot_b_part_path: Path,
    root_b_part_path: Path,
    state_dir: Path,
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    boot_b_mount_dir: Path | None = None,
    slot_b_root_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    active_recorders_fn: Callable[[], Sequence[str]] | None = None,
    reboot_fn: Callable[[str], None] | None = None,
    trigger_reboot: bool = True,
    now_wall_s: float | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 8 arm phase: inject *trial*'s fault into slot B and arm via switcher (R5)."""
    store = StateStore(state_dir)
    state = store.load()
    _verify_step8_preconditions(disk_path, state)
    require_no_later_step_proven(state, 8)
    _check_trial_order(state, trial)

    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 3 or is_trial:
        raise PreconditionError(
            f"step 8 trials must be armed from today's system (partition 3, tryboot=False); "
            f"found partition={booted_part}, tryboot={is_trial}"
        )

    # M1: plain trial relies on slot B's Check 1 (active Recorder check) failing when the
    # Recorder drop-in disables all Recorders. If zero Recorders are active on today's station,
    # slot B would skip Check 1 and commit [all] boot_partition=4 with the fault drop-in active!
    if trial == "plain":
        active_recs = (
            list(active_recorders_fn())
            if active_recorders_fn is not None
            else _list_active_recorders(root=root, slot_lib_dir=slot_lib_dir)
        )
        if not active_recs:
            raise PreconditionError(
                "refusing to arm 'plain' trial with zero active recorder units: "
                "slot B would skip Check 1 and commit with the recorder fault drop-in installed"
            )

    plan = [f"Step 8 trial {trial!r} (arm) plan:"]
    if trial == "control":
        plan.extend(
            [
                "  - Verify autoboot.txt == valid_a ([all] boot_partition=3)",
                "  - Perform a PLAIN reboot (no tryboot) to prove firmware stays on partition 3",
            ]
        )
    else:
        plan.extend(
            [
                f"  - Clean prior step 8 trial files in slot B and inject fault for {trial!r}",
                "  - Arm one-shot tryboot of slot B via silvasonic_slot.switcher.SlotSwitcher",
            ]
        )
        if trial == "held":
            plan.extend(
                [
                    "  - WHILE SIGNED IN TO SLOT B (held trial checklist):",
                    "      1. Sign in over SSH as 'station' (NOT 'silvasonic') and verify pinned "
                    "host keys are accepted without warning",
                    "      2. Verify Wi-Fi profile, country (`iw reg get`), "
                    "and read-only root (`findmnt /`)",
                    "      3. Run: sudo python3 /data/silvasonic-convert/convert.py "
                    "--state-dir /data/silvasonic-convert --apply step8 "
                    "--trial held --phase check --data-dir /data",
                    "         (runs accept_station.py with its resource check and saves result)",
                    "      4. Wait for the 600 s deadline timer to reboot back to today's system",
                ]
            )
        elif trial == "no-root":
            plan.append(
                "  - WARNING: run in operator window — if the hardware watchdog fails to reset "
                "after watchdog.open_timeout, cycle power to return to today's system."
            )

    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "trial": trial, "plan": plan}

    armed_wall = now_wall_s if now_wall_s is not None else time.time()
    trial_id = secrets.token_hex(8)
    step8_state = dict(state.get("step8") or {})
    trials_map = dict(step8_state.get("trials") or {})
    fault_meta: dict[str, Any] = {}

    if trial == "control":
        autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
        state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
        if bootsel_mount_dir is not None:
            ab_st = autoboot_mod.inspect_autoboot_file(bootsel_mount_dir / "autoboot.txt")
        elif boot_part_path is not None:
            ab_st = autoboot_mod.inspect_autoboot_fat_image(boot_part_path)
        else:
            ab_st = autoboot_mod.inspect_autoboot_file(Path("/boot/firmware/autoboot.txt"))
        if ab_st != "valid_a":
            raise PreconditionError(f"expected autoboot.txt == valid_a, got {ab_st!r}")

        # L4: remove any stale trial probe and record audit log length before plain reboot.
        (root / "update" / "last-trial-probe.json").unlink(missing_ok=True)
        armed_audit_count = len(state_mod.read_audit_log(root / "update" / "update-log.jsonl"))

        trials_map[trial] = {
            "status": "armed",
            "trial_id": trial_id,
            "armed_at": utc_now_iso(),
            "armed_wall_s": armed_wall,
            "armed_audit_count": armed_audit_count,
        }
        step8_state["trials"] = trials_map
        state["step8"] = step8_state
        state["steps"]["8"] = {"status": "in_progress", "updated_at": utc_now_iso()}
        store.save(state, hook=hook)

        if trigger_reboot:
            if reboot_fn is not None:
                reboot_fn("")
            else:
                slot_bridge.request_reboot_with_arg("")
        return {"status": "armed", "trial": trial, "trial_id": trial_id}

    boot_b_dirty = bool(step8_state.get("boot_b_cmdline_dirty"))
    orig_boot_b_cmdline = step8_state.get("orig_boot_b_cmdline")
    if not isinstance(orig_boot_b_cmdline, str):
        orig_boot_b_cmdline = None
    needs_boot_b = trial == "no-root" or boot_b_dirty

    # Fault trials: check slot B partitions unmounted when using real devices
    if slot_b_root_dir is None:
        proc_mounts = under_root(root, "/proc/mounts")
        if memroot.is_device_mounted(root_b_part_path, proc_mounts=proc_mounts):
            raise PreconditionError(f"root-b ({root_b_part_path}) is currently mounted")
    if boot_b_mount_dir is None and needs_boot_b:
        proc_mounts = under_root(root, "/proc/mounts")
        if memroot.is_device_mounted(boot_b_part_path, proc_mounts=proc_mounts):
            raise PreconditionError(f"boot-b ({boot_b_part_path}) is currently mounted")

    @contextlib.contextmanager
    def _open_root_b() -> Any:
        if slot_b_root_dir is not None:
            yield slot_b_root_dir
            return
        with slot_bridge.mount_partition(
            root_b_part_path, fstype="ext4", mountpoint=DEFAULT_ROOT_B_MOUNT, writable=True
        ) as mnt:
            yield mnt

    @contextlib.contextmanager
    def _open_boot_b() -> Any:
        if not needs_boot_b:
            yield None
            return
        if boot_b_mount_dir is not None:
            yield boot_b_mount_dir
            return
        with slot_bridge.mount_partition(
            boot_b_part_path, fstype="vfat", mountpoint=DEFAULT_BOOT_B_MOUNT, writable=True
        ) as mnt:
            yield mnt

    prev_created_dirs = list(step8_state.get("created_dirs") or [])
    with _open_root_b() as rb_dir, _open_boot_b() as bb_dir:
        # L5: persist directories that this trial will create BEFORE mutating slot_b_root so
        # a kill mid-injection never loses created_dirs from state.json.
        planned_new_dirs = _planned_trial_dirs(trial, rb_dir)
        merged_dirs = sorted(set(prev_created_dirs) | set(planned_new_dirs))
        if merged_dirs != sorted(set(prev_created_dirs)):
            step8_state["created_dirs"] = merged_dirs
            state["step8"] = step8_state
            store.save(state, hook=hook)

        # L1: Save the pristine cmdline-b.txt durably BEFORE editing boot-b so a kill at
        # step8.no_root.after_cmdline never loses the original command line on resume!
        if trial == "no-root" and orig_boot_b_cmdline is None:
            if bb_dir is None:
                raise PreconditionError(
                    "no-root trial requires access to boot-b to read cmdline-b.txt"
                )
            cmdline_src = bb_dir / "cmdline-b.txt"
            if not cmdline_src.is_file():
                raise PreconditionError(f"cmdline-b.txt not found on boot-b at {cmdline_src}")
            orig_boot_b_cmdline = cmdline_src.read_text(encoding="utf-8")
            step8_state["orig_boot_b_cmdline"] = orig_boot_b_cmdline
            step8_state["boot_b_cmdline_dirty"] = True
            state["step8"] = step8_state
            store.save(state, hook=hook)

        fault_meta = _inject_fault_into_slot_b(
            trial=trial,
            trial_id=trial_id,
            slot_b_root=rb_dir,
            boot_b_dir=bb_dir,
            hook=hook,
            created_dirs=prev_created_dirs,
            orig_boot_b_cmdline=orig_boot_b_cmdline,
            restore_boot_b_cmdline=boot_b_dirty,
        )
    step8_state["created_dirs"] = prev_created_dirs
    if trial == "no-root":
        step8_state["orig_boot_b_cmdline"] = fault_meta.pop(
            "orig_boot_b_cmdline", orig_boot_b_cmdline
        )
        step8_state["boot_b_cmdline_dirty"] = True
    elif fault_meta.pop("boot_b_restored", False):
        step8_state["boot_b_cmdline_dirty"] = False

    # Refresh slot B's recorded boot_sha256 whenever boot-b was modified or restored
    # so the switcher's own activate() verifies the exact current boot-b bytes before arming.
    bundle_mod = slot_bridge.load_slot_module("bundle", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
    slot_state = state_mod.read_state(root / "update" / "state.json")
    if slot_state is None:
        raise PreconditionError("data/update/state.json is missing; run step 7 first")
    slot_state.slots["b"].status = "written"
    slot_state.pending_trial = None
    if needs_boot_b and slot_state.slots["b"].boot_size_bytes is not None:
        slot_state.slots["b"].boot_sha256 = bundle_mod.hash_partition_prefix(
            boot_b_part_path, slot_state.slots["b"].boot_size_bytes
        )
    slot_state.last_updated_at = state_mod.utc_now_iso()
    state_mod.write_state_durable(
        root / "update" / "state.json",
        slot_state,
        kill_hook=hook,
        before_point="step8.before_slot_state",
        after_point="step8.after_slot_state",
    )

    # Remove any stale probe / acceptance verdict from an earlier trial before arming (M2, L4).
    (root / "update" / "last-trial-probe.json").unlink(missing_ok=True)
    if trial == "held":
        (root / "update" / "held-trial-acceptance.json").unlink(missing_ok=True)

    # Record current audit log length so record() only accepts entries written AFTER arming (M2).
    armed_audit_count = len(state_mod.read_audit_log(root / "update" / "update-log.jsonl"))

    # Record armed trial metadata in conversion state BEFORE rebooting (save prior snapshot
    # so a switcher refusal restores state cleanly instead of leaving a stale 'armed' trial, L7).
    prev_step8_snapshot = json.loads(json.dumps(state.get("step8") or {}))
    prev_step8_step_snapshot = json.loads(json.dumps(state.get("steps", {}).get("8")))
    trials_map[trial] = {
        "status": "armed",
        "trial_id": trial_id,
        "armed_at": utc_now_iso(),
        "armed_wall_s": armed_wall,
        "armed_audit_count": armed_audit_count,
        **fault_meta,
    }
    step8_state["trials"] = trials_map
    state["step8"] = step8_state
    state["steps"]["8"] = {"status": "in_progress", "updated_at": utc_now_iso()}
    store.save(state, hook=hook)

    platform = str(state.get("step7", {}).get("platform") or "rpi5-arm64")
    switcher = _build_conversion_switcher(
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
    try:
        switcher.activate()
    except Exception as exc:
        if type(exc).__name__ in ("SlotRefusalError", "AutobootError", "BootBackendError"):
            state["step8"] = prev_step8_snapshot
            if prev_step8_step_snapshot is None:
                state["steps"].pop("8", None)
            else:
                state["steps"]["8"] = prev_step8_step_snapshot
            store.save(state)
            raise PreconditionError(f"switcher refused activation: {exc}") from exc
        raise

    return {
        "status": "armed",
        "trial": trial,
        "trial_id": trial_id,
        **fault_meta,
    }


def _format_accept_failure(parsed: dict[str, Any], stdout: str, stderr: str) -> str:
    """Summarize failed checks and issues from ``accept_station.py`` JSON output (LF8)."""
    parts: list[str] = []
    if isinstance(parsed.get("error"), str) and parsed["error"].strip():
        parts.append(f"error={parsed['error'].strip()}")
    checks = parsed.get("checks")
    if isinstance(checks, list):
        for chk in checks:
            if not isinstance(chk, dict) or chk.get("ok") is True:
                continue
            name = str(chk.get("name", "unknown"))
            raw_issues = chk.get("issues")
            if isinstance(raw_issues, list) and raw_issues:
                joined = "; ".join(str(x) for x in raw_issues)
                parts.append(f"{name}: {joined}")
            else:
                parts.append(f"{name}: ok={chk.get('ok')!r}")
    if parts:
        return " | ".join(parts)
    fallback = (stderr or stdout).strip()
    return fallback[-500:] if len(fallback) > 500 else fallback


def _wait_for_recording_back(
    check_fn: Callable[[], tuple[bool, str]],
    *,
    timeout_s: float = DEFAULT_RECORDING_WAIT_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_RECORDING_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, str]:
    """Poll *check_fn* up to *timeout_s* until a finished recording segment appears (LF5)."""
    started = monotonic_fn()
    deadline = started + max(0.0, timeout_s)
    attempt = 0
    while True:
        attempt += 1
        ok, detail = check_fn()
        if ok:
            return True, detail
        now = monotonic_fn()
        remaining = deadline - now
        if remaining <= 0:
            return False, detail
        waited = round(now - started, 1)
        print(
            f"Waiting for first finished recording segment "
            f"({waited}s / {round(timeout_s, 1)}s, attempt {attempt}): {detail}",
            flush=True,
        )
        sleep_fn(min(poll_interval_s, remaining))


def run_step8_held_check(
    *,
    data_dir: Path = Path("/data"),
    dt_root: Path | None = None,
    accept_script: Path = DEFAULT_ACCEPT_SCRIPT,
    python_bin: str = sys.executable,
    apply: bool = False,
) -> dict[str, Any]:
    """Run ``accept_station.py`` inside the ``held`` trial slot and save its verdict on ``data``."""
    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    if booted_part != 4 or not is_trial:
        raise PreconditionError(
            f"step8 --trial held --phase check must run inside the trial slot B "
            f"(partition=4, tryboot=True), found partition={booted_part}, tryboot={is_trial}"
        )
    if not accept_script.is_file():
        raise PreconditionError(f"accept_station.py not found at {accept_script}")

    plan = [
        "Step 8 held trial in-slot check plan:",
        f"  - Verified device tree: partition={booted_part}, tryboot={is_trial}",
        f"  - Run {accept_script} (read-only acceptance including resource check)",
        f"  - Save verdict to {data_dir / 'update' / 'held-trial-acceptance.json'} (with --apply)",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    proc = subprocess.run(
        [python_bin, "-I", "-B", str(accept_script)],
        capture_output=True,
        text=True,
        check=False,
    )
    parsed: dict[str, Any] = {}
    with contextlib.suppress(json.JSONDecodeError):
        obj = json.loads(proc.stdout.strip())
        if isinstance(obj, dict):
            parsed = obj
    ok = proc.returncode == 0 and parsed.get("ok", True) is True
    record = {
        "checked_at": utc_now_iso(),
        "partition": booted_part,
        "tryboot": is_trial,
        "returncode": proc.returncode,
        "ok": ok,
        "output": parsed if parsed else proc.stdout[-2000:],
        "stderr": proc.stderr[-1000:],
    }
    out_path = data_dir / "update" / "held-trial-acceptance.json"
    atomic_write_bytes(
        out_path,
        (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode=0o600,
    )
    if not ok:
        summary = _format_accept_failure(parsed, proc.stdout, proc.stderr)
        raise ConvertError(
            f"accept_station.py failed inside held trial (rc={proc.returncode}): {summary}"
        )
    return record


def _estimate_boot_back_wall_s(root: Path) -> float:
    uptime_path = under_root(root, "/proc/uptime")
    if uptime_path.is_file():
        parts = uptime_path.read_text(encoding="utf-8", errors="replace").split()
        if parts:
            with contextlib.suppress(ValueError):
                return time.time() - float(parts[0])
    return time.time()


def run_step8_record(
    *,
    trial: str,
    root: Path,
    disk_path: Path,
    state_dir: Path,
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    boot_back_wall_s: float | None = None,
    check_recording_fn: Callable[[], tuple[bool, str]] | None = None,
    recording_wait_timeout_s: float = DEFAULT_RECORDING_WAIT_TIMEOUT_S,
    recording_poll_interval_s: float = DEFAULT_RECORDING_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Step 8 record phase: read and verify what happened after returning to today's system."""
    store = StateStore(state_dir)
    state = store.load()
    _verify_step8_preconditions(disk_path, state)
    require_no_later_step_proven(state, 8)
    if trial not in ALL_TRIALS:
        raise PreconditionError(f"unknown step 8 trial {trial!r}")

    step8_state = dict(state.get("step8") or {})
    trials_map = dict(step8_state.get("trials") or {})
    armed_rec = trials_map.get(trial)
    if not isinstance(armed_rec, dict) or not armed_rec.get("trial_id"):
        raise PreconditionError(
            f"trial {trial!r} was not armed yet; run `step8 --trial {trial} --phase arm --apply`"
        )

    booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
    # Preserve original system return time across re-records after transient recording waits (LF5)
    if armed_rec.get("transient_recording_wait") is True and isinstance(
        armed_rec.get("first_back_wall_s"), (int, float)
    ):
        back_wall = float(armed_rec["first_back_wall_s"])
    else:
        back_wall = (
            boot_back_wall_s if boot_back_wall_s is not None else _estimate_boot_back_wall_s(root)
        )
    armed_wall = float(armed_rec.get("armed_wall_s", back_wall))
    # Elapsed time strictly measures return of the system, NOT the recording wait (LF5).
    elapsed_s = round(max(0.0, back_wall - armed_wall), 2)

    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
    if bootsel_mount_dir is not None:
        ab_st = autoboot_mod.inspect_autoboot_file(bootsel_mount_dir / "autoboot.txt")
    elif boot_part_path is not None:
        ab_st = autoboot_mod.inspect_autoboot_fat_image(boot_part_path)
    else:
        ab_st = autoboot_mod.inspect_autoboot_file(Path("/boot/firmware/autoboot.txt"))

    def _poll_rec() -> tuple[bool, str]:
        if check_recording_fn is not None:
            return check_recording_fn()
        return _check_recording_back_live(
            root=root, boot_back_wall_s=back_wall, slot_lib_dir=slot_lib_dir
        )

    rec_ok, rec_detail = _wait_for_recording_back(
        _poll_rec,
        timeout_s=recording_wait_timeout_s,
        poll_interval_s=recording_poll_interval_s,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )

    probe_path = root / "update" / "last-trial-probe.json"
    probe_doc: dict[str, Any] = {}
    if probe_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            parsed = json.loads(probe_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                probe_doc = parsed

    audit_entries = state_mod.read_audit_log(root / "update" / "update-log.jsonl")
    armed_audit_count = armed_rec.get("armed_audit_count")
    if isinstance(armed_audit_count, int) and armed_audit_count >= 0:
        new_audit_entries = audit_entries[armed_audit_count:]
    else:
        new_audit_entries = audit_entries

    def _parse_iso_ts(raw: Any) -> dt.datetime | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        txt = raw.strip()
        if txt.endswith(("Z", "z")):
            txt = txt[:-1] + "+00:00"
        try:
            parsed_dt = dt.datetime.fromisoformat(txt)
        except ValueError:
            return None
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.UTC)
        return parsed_dt.astimezone(dt.UTC)

    armed_at_dt = _parse_iso_ts(armed_rec.get("armed_at"))
    slot_st = state_mod.read_state(root / "update" / "state.json")
    trial_id = str(armed_rec["trial_id"])

    failures: list[str] = []
    reason_summary = ""

    if booted_part != 3 or is_trial:
        failures.append(
            f"expected return to partition 3 (tryboot=False), got partition={booted_part} "
            f"tryboot={is_trial}"
        )
    if ab_st != "valid_a":
        failures.append(f"autoboot.txt changed unexpectedly to {ab_st!r} (expected 'valid_a')")
    if not rec_ok:
        failures.append(f"recording is not back on today's system: {rec_detail}")

    if trial == "control":
        if back_wall <= armed_wall:
            failures.append(
                f"no reboot occurred after arming control trial "
                f"(boot_time={back_wall} <= armed_wall_s={armed_wall})"
            )
        if probe_path.is_file() or any(e.get("to_slot") == "b" for e in new_audit_entries):
            failures.append("plain reboot entered the trial slot unexpectedly")
        reason_summary = "plain reboot stayed on partition 3 without entering trial"

    elif trial == "plain":
        if (
            probe_doc.get("trial_id") != trial_id
            or probe_doc.get("partition") != 4
            or not probe_doc.get("tryboot")
        ):
            failures.append("slot B did not record a trial probe for partition 4 (tryboot=True)")
        cmdline = str(probe_doc.get("cmdline", ""))
        if "root=PARTLABEL=root-b" not in cmdline or "silvasonic.slot=b" not in cmdline:
            failures.append(f"slot B cmdline unexpected: {cmdline!r}")
        matching_fail = [
            e
            for e in new_audit_entries
            if e.get("result") == "confirm_failed"
            and "recorder" in str(e.get("reason", "")).lower()
        ]
        if not matching_fail:
            failures.append(
                "update-log.jsonl lacks fresh confirm_failed (recorder) entry since arming"
            )
        else:
            reason_summary = str(matching_fail[-1].get("reason", "confirm_failed"))

    elif trial == "held":
        if (
            probe_doc.get("trial_id") != trial_id
            or probe_doc.get("partition") != 4
            or not probe_doc.get("tryboot")
        ):
            failures.append("slot B did not record a trial probe for partition 4 (tryboot=True)")
        acc_path = root / "update" / "held-trial-acceptance.json"
        if not acc_path.is_file():
            failures.append(
                "held trial acceptance check was not recorded (run --phase check in slot B)"
            )
        else:
            acc = json.loads(acc_path.read_text(encoding="utf-8"))
            acc_dt = _parse_iso_ts(acc.get("checked_at"))
            if acc.get("ok") is not True:
                failures.append(f"accept_station.py did not pass in held trial: {acc}")
            elif armed_at_dt is not None and (acc_dt is None or acc_dt < armed_at_dt):
                failures.append(
                    f"held trial acceptance record is stale (checked_at={acc.get('checked_at')!r} "
                    f"< armed_at={armed_rec.get('armed_at')!r})"
                )
        dl_entries = [e for e in new_audit_entries if e.get("result") == "deadline_timeout"]
        if not dl_entries:
            failures.append("update-log.jsonl lacks fresh deadline_timeout entry since arming")
        else:
            reason_summary = str(dl_entries[-1].get("reason", "deadline_timeout"))

    elif trial == "panic":
        if (
            probe_doc.get("trial_id") != trial_id
            or probe_doc.get("partition") != 4
            or not probe_doc.get("tryboot")
        ):
            failures.append("slot B did not record a trial probe for partition 4 (tryboot=True)")
        cmdline = str(probe_doc.get("cmdline", ""))
        m_panic = _PANIC_SECONDS_RE.search(cmdline)
        panic_s = int(m_panic.group(1)) if m_panic is not None else 0
        if panic_s <= 0:
            failures.append(f"slot B cmdline missing positive panic=<N> token: {cmdline!r}")
        non_panic_audit = [
            e
            for e in new_audit_entries
            if e.get("to_slot") == "b"
            and e.get("result") in ("confirmed", "confirm_failed", "deadline_timeout")
        ]
        if non_panic_audit:
            results_seen = ", ".join(str(e.get("result")) for e in non_panic_audit)
            failures.append(
                f"panic trial did not end by kernel panic: slot B recorded audit result(s) "
                f"[{results_seen}]"
            )
        control_boot_s = _control_boot_elapsed_s(trials_map)
        max_panic_s = float(panic_s if panic_s > 0 else 10) + 2.5 * control_boot_s + 90.0
        if elapsed_s > max_panic_s:
            failures.append(
                f"panic trial took {elapsed_s}s (> upper bound {max_panic_s:.1f}s for "
                f"panic={panic_s}s and control_boot={control_boot_s:.1f}s): "
                "kernel panic reboot not proven"
            )
        reason_summary = f"panic trial ended via panic={panic_s} reboot back to partition 3"

    elif trial == "no-root":
        open_timeout_s = int(armed_rec.get("open_timeout_s", 120))
        if probe_path.is_file() or any(e.get("to_slot") == "b" for e in new_audit_entries):
            failures.append("no-root trial unexpectedly reached user space")
        if (
            slot_st is not None
            and slot_st.pending_trial is not None
            and slot_st.pending_trial.status == "started"
        ):
            failures.append("no-root trial unexpectedly ran slot B's guard")
        control_boot_s = _control_boot_elapsed_s(trials_map)
        min_expected_s = open_timeout_s * 0.75
        max_expected_s = float(open_timeout_s) + 60.0 + 2.0 * control_boot_s
        if elapsed_s < min_expected_s:
            failures.append(
                f"no-root trial returned in {elapsed_s}s (< {min_expected_s}s for "
                f"watchdog.open_timeout={open_timeout_s}s): watchdog reset not proven"
            )
        elif elapsed_s > max_expected_s:
            failures.append(
                f"no-root trial returned in {elapsed_s}s (> upper bound {max_expected_s:.1f}s for "
                f"watchdog.open_timeout={open_timeout_s}s and control_boot={control_boot_s:.1f}s): "
                "watchdog reset not proven (exceeds expected watchdog window)"
            )
        reason_summary = (
            f"watchdog reset after {elapsed_s}s (watchdog.open_timeout={open_timeout_s}s)"
        )

    trial_status = "passed" if not failures else "failed"
    final_reason = reason_summary if not failures else "; ".join(failures)

    plan = [
        f"Step 8 trial {trial!r} (record) result:",
        f"  - Booted partition: {booted_part} (tryboot={is_trial})",
        f"  - Elapsed time to return: {elapsed_s} s",
        f"  - Recording back: {rec_ok} ({rec_detail})",
        f"  - Verdict: {trial_status} ({final_reason})",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "trial": trial,
            "trial_status": trial_status,
            "booted_partition": booted_part,
            "elapsed_s": elapsed_s,
            "reason": final_reason,
            "recording_back": rec_ok,
        }

    only_recording_failed = (
        not rec_ok and len(failures) == 1 and failures[0].startswith("recording is not back")
    )
    trials_map[trial] = {
        **armed_rec,
        "status": trial_status,
        "first_back_wall_s": back_wall,
        "transient_recording_wait": only_recording_failed,
        "booted_partition": booted_part,
        "is_trial": is_trial,
        "elapsed_s": elapsed_s,
        "reason": final_reason,
        "recording_back": rec_ok,
        "recording_detail": rec_detail,
        "recorded_at": utc_now_iso(),
    }
    step8_state["trials"] = trials_map
    state["step8"] = step8_state

    all_passed = all(
        isinstance(trials_map.get(t), dict) and trials_map[t].get("status") == "passed"
        for t in ALL_TRIALS
    )
    if all_passed:
        state["steps"]["8"] = {
            "status": "proven",
            "completed_at": utc_now_iso(),
            "trials_passed": list(ALL_TRIALS),
        }
    else:
        state["steps"]["8"] = {
            "status": "failed" if trial_status == "failed" else "in_progress",
            "updated_at": utc_now_iso(),
            "last_trial": trial,
            "last_status": trial_status,
        }
    # M2: once back on today's legacy slot A (p3, tryboot=False), clear leftover pending_trial
    # in data/update/state.json (legacy slot A runs no guard to clear it on return).
    if (
        booted_part == 3
        and not is_trial
        and slot_st is not None
        and slot_st.confirmed_slot == "a"
        and slot_st.slots["a"].kind == "legacy"
        and slot_st.pending_trial is not None
    ):
        slot_st.pending_trial = None
        if slot_st.slots["b"].status == "trying":
            slot_st.slots["b"].status = "written"
        slot_st.last_updated_at = state_mod.utc_now_iso()
        state_mod.write_state_durable(
            root / "update" / "state.json",
            slot_st,
            kill_hook=hook,
            before_point="step8.record.before_clear_trial",
            after_point="step8.record.after_clear_trial",
        )

    store.save(state, hook=hook)

    if trial_status == "failed":
        raise PreconditionError(
            f"step 8 trial {trial!r} ended differently than expected (stopping trial order): "
            f"{final_reason}"
        )

    return {
        "status": "proven" if all_passed else "recorded",
        "trial": trial,
        "trial_status": trial_status,
        "booted_partition": booted_part,
        "elapsed_s": elapsed_s,
        "reason": final_reason,
        "recording_back": rec_ok,
        "all_trials_passed": all_passed,
    }
