"""Real-image A/B slot fault rehearsal on the Pi 5 firmware stand-in rig (ADR-0044 §5.7, AB3c).

Dedicated stage ``vm-slots-faults`` (``just test-vm-slots-faults``; 30-minute
target with up to four parallel guests at 2 GiB RAM each) reusing shared
session-scoped checkpoint disks so install setup runs once per run:

- Case 4 (R1, M3, H1): Power cut (``SIGKILL``, ``cache=none``) at every write
  of steps 2 to 10 of ADR-0044 §5.4 (every point in ``ALL_WRITE_KILL_POINTS``,
  step 7, and all nine ``GUARD_WRITE_KILL_POINTS``) split across ten parallel
  tests (``04a``, ``04b1``, ``04b2``, ``04c``-``04i``), via a trial-only guest
  hook that changes no product file and ``exec``s ``/usr/local/sbin/silvasonic-slot``
  verbatim on retries, plus the step-2-skipped control verifying ``root-b``
  matches ``root_sha256`` before the cut, mismatches after it, and is still
  armed by ``activate``.
- Case 5 (R2, L3): ADR-0056 §6.3 on the slots — trial never reaches target,
  acceptance fails after migration (backup restored, one set-aside DB), power
  cut in the migration (before and after SQL commit), missing backup (Recorder
  records, 5 DB clients stay down, exit 14 with structured
  ``recover.backup_invalid`` event in journal), plus both controls (recover
  unit taken out; journal write taken out).
- Case 6 (R3, R7, M1, M2): Every row of ADR-0044 §5.5's second table (pinned
  against the ADR by a static unit test), including one single unscaled real
  600 s deadline proof, plus all three non-vacuous controls (image watchdog
  lines removed while keeping the VM hardware watchdog attached; scaled
  ``D=30 s < O=90 s`` baseline, deadline-masked, and both-masked timer triad).
- Case 10 + F4 (R4, R6, L1, L2, L4): ``data`` mounts late (longer than scaled
  second limit), never (scaled outer timer), and not at all (30 s device
  timeout, verifying Caddy and DB clients stay unstarted), ``systemctl show``
  verification of ``fstab``-generated units, monotonic journal ordering,
  Finding F4 slow-``data`` + silent-Recorder measurement strictly parsed from
  journald without fallbacks, and all four single-fault controls (only
  ``RequiresMountsFor=`` removed from Caddy drop-ins, ``nofail`` removed ->
  emergency shell, only ``x-systemd.before=`` removed from ``/data`` ->
  ``local-fs.target`` and guard start before ``data.mount``, outer timer and
  then outer service given ``DefaultDependencies=yes``).
- Case 11 (R5): Ten boots of a confirmed slot measuring kernel-start to
  Recorder first sample and last-to-first-sample reboot gap, printing all ten,
  median, and max, enforcing limits, walking ``systemctl list-dependencies
  --before/--after`` in the guest (no switcher unit), plus the guard-before-
  Recorder control.

Every case that ends in a running station asserts that the Recorder finished a
valid promoted FLAC file (never ``*.part.flac``) after the last boot (R8).
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    CASE4_STEP7_POINT,
    CASE11_DEFAULT_MAX_BOOT_S,
    CASE11_DEFAULT_MAX_GAP_S,
    DB_CLIENT_UNITS,
    DEFAULT_USB_MIC,
    KILL_HOOK_ARM_FILE,
    KILL_HOOK_MARKER_PREFIX,
    Case11BootMeasurement,
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    VmError,
    compute_case11_boot_measurement,
    create_case_disk,
    evaluate_case3_pruned_set_asides,
    evaluate_case4_install_recovery_state,
    evaluate_case5_in_every_case,
    evaluate_case5_missing_backup_report,
    evaluate_case6_kernel_hang_exit,
    evaluate_case6_timer_controls,
    evaluate_case6_watchdog_control,
    evaluate_case10_fstab_units,
    evaluate_case10_outer_control,
    evaluate_f4_slow_data_fallback,
    evaluate_recorder_dependency_chain,
    expected_case4_cut_outcome,
    extract_case10_late_mount_order_from_journal,
    inject_root_files,
    load_persistence_rows,
    mutate_boot_cmdline,
    mutate_boot_config_txt,
    mutate_gpt_partition_label,
    mutate_root_fstab_option,
    mutate_root_remove_unit_directive,
    parse_f4_measurement_from_journal,
    parse_journal_unit_last_monotonic_s,
    parse_recorder_segment_journal,
    render_emergency_observer_unit,
    render_no_data_observer_unit,
    render_slot_kill_hook_script,
    render_slow_data_check_unit,
    render_vm_serial_output_lines,
    scan_vm_ssh_host_keys,
    summarize_case11_boots,
    systemd_mount_unit_name,
    verify_pinned_ssh_login,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"
_KILL_HOOK_GUEST_PATH = "/usr/local/lib/silvasonic-vm/vm_slot_kill_hook.py"
_ROOT_ARM_FILE = "/etc/silvasonic-vm-kill-point"
_RECORDER_UNIT = DEFAULT_USB_MIC.recorder_unit

#: Case 4 write kill points covered by 04a (step 2; pinned statically against switcher.py).
CASE4_STEP2_POINTS: tuple[str, ...] = (
    "step2.before_state_writing",
    "step2.after_state_writing",
)

#: Case 4 write kill points covered by 04b1 (step 3 boot writes; pinned statically).
CASE4_STEP3_BOOT_POINTS: tuple[str, ...] = (
    "step3.after_boot_write",
    "step3.after_boot_verify",
)

#: Case 4 write kill points covered by 04b2 (step 3 root writes; pinned statically).
CASE4_STEP3_ROOT_POINTS: tuple[str, ...] = (
    "step3.after_root_write",
    "step3.after_root_verify",
)

#: Case 4 write kill points covered by 04c (step 4 + early step 5; pinned statically).
CASE4_STEP4_AND_EARLY_STEP5_POINTS: tuple[str, ...] = (
    "step4.after_machine_id_write",
    "step4.after_root_unmount",
    "step5.before_state_written",
)

#: Case 4 write kill points covered by 04d (late step 5; pinned statically).
CASE4_LATE_STEP5_POINTS: tuple[str, ...] = (
    "step5.after_state_written",
    "step5.after_install_log_append_before_state",
    "step5.after_install_log_append",
)

#: Case 4 write kill points covered by 04e (steps 6 and 7).
CASE4_STEPS_6_7_POINTS: tuple[str, ...] = (
    "step6.before_state_armed",
    "step6.after_state_armed",
    "step7.trial_boot_before_guard",
)

#: Case 4 write kill points covered by 04f (steps 8 and 9).
CASE4_STEPS_8_9_POINTS: tuple[str, ...] = (
    "step8.before_trial_started_state",
    "step8.after_trial_started_state",
    "step9.before_autoboot_commit",
    "step9.after_autoboot_commit",
)

#: Case 4 step 10 write kill points covered by 04g (post-commit cuts).
CASE4_STEP10_POINTS: tuple[str, ...] = (
    "step10.before_state_confirmed",
    "step10.after_state_confirmed",
    "step10.after_log_append_before_state",
    "step10.after_log_append",
    "step10.after_prune_set_aside",
)

#: Case 4 guard commit/finalization write kill points covered by 04h (M3).
CASE4_GUARD_COMMIT_POINTS: tuple[str, ...] = (
    "guard.commit.before_state_confirmed",
    "guard.commit.after_state_confirmed",
    "guard.finalize.after_log_append_before_state",
    "guard.finalize.after_log_append",
    "guard.finalize.after_prune_set_aside",
)

#: Case 4 guard recovery & install-log write kill points covered by 04i (M3).
CASE4_GUARD_RECOVERY_POINTS: tuple[str, ...] = (
    "guard.after_recovery_log_before_state",
    "guard.after_recovery_state",
    "guard.install_log.after_append_before_state",
    "guard.install_log.after_append",
)

#: Exact rows of ADR-0044 §5.5's second table mapped to their test function (R3 static check).
CASE6_FALLBACK_ROWS: tuple[tuple[str, str], ...] = (
    (
        "The kernel hangs",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "The root never appears",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "The kernel panics",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "The migration fails",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "A Recorder is silent",
        "test_case_06b_silent_recorder_and_timer_controls",
    ),
    (
        "The power is cut",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "User space hangs",
        "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
    ),
    (
        "The confirmation never comes",
        "test_case_06c_real_600s_deadline_timer",
    ),
    (
        "The check of `data` never ends",
        "test_case_10b_never_ending_check_no_mount_and_four_controls",
    ),
    (
        "`data` does not mount",
        "test_case_10b_never_ending_check_no_mount_and_four_controls",
    ),
)

_SEEDED_SET_ASIDES: tuple[str, ...] = (
    "20260101T000001Z",
    "20260101T000002Z",
    "20260101T000003Z",
)

_HOLD_CONFIRM_PATH = "/etc/systemd/system/silvasonic-slot-confirm.service.d/99-hold.conf"
_SILENT_REC_PATH = "/etc/systemd/system/silvasonic-recorder@.service.d/99-silent.conf"
_HOLD_CONFIRM_DROPIN: bytes = (
    b"[Service]\nTimeoutStartSec=infinity\nExecStart=\nExecStart=/bin/sleep 3600\n"
)
_FAIL_API_DROPIN: bytes = b"[Service]\nRestart=no\nExecStart=\nExecStart=/bin/false\n"
_SILENT_RECORDER_DROPIN: bytes = b"[Service]\nRestart=no\nExecStart=\nExecStart=/bin/sleep 300\n"


# ── Shared guest helpers ──────────────────────────────────────────────────────


def _read_db_info(vm: SlotRehearsalVm, db_path: str = _STATION_DB) -> dict[str, Any]:
    py = (
        "import json, sqlite3\n"
        f"con = sqlite3.connect('file:{db_path}?mode=ro', uri=True, timeout=30.0)\n"
        "try:\n"
        "    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        "    row = con.execute(\"SELECT value FROM settings WHERE section='station'\").fetchone()\n"
        "    sid = json.loads(row[0]).get('id') if row else None\n"
        "    m = con.execute(\n"
        "        \"SELECT value FROM settings WHERE section='ab3c_continuity_marker'\"\n"
        "    ).fetchone()\n"
        "    print(json.dumps({'integrity': integrity, 'user_version': ver, "
        "'station_id': sid, 'marker': m[0] if m else None}))\n"
        "finally:\n"
        "    con.close()\n"
    )
    res = vm.exec(
        ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B", "-c", py],
        check=True,
    )
    parsed: dict[str, Any] = json.loads(res.stdout.strip())
    return parsed


def _list_set_aside_dbs(vm: SlotRehearsalVm) -> list[str]:
    return vm.list_set_aside_dbs()


def _snapshot_recorder_data(vm: SlotRehearsalVm) -> tuple[set[str], tuple[Any, ...]]:
    """Return ``(promoted_flac_paths, parsed_journal_entries)`` on ``/data`` (Review 3 M1)."""
    py = (
        "import json; from pathlib import Path\n"
        "rec_root = Path('/var/lib/silvasonic/recorder')\n"
        "files = sorted(\n"
        "    str(p) for p in rec_root.glob('*/data/raw/**/*.flac')\n"
        "    if not p.name.endswith('.part.flac')\n"
        ") if rec_root.is_dir() else []\n"
        "jlines = []\n"
        "if rec_root.is_dir():\n"
        "    for jf in sorted(rec_root.glob('*/journal/segments-*.jsonl')):\n"
        "        jlines.extend(jf.read_text(encoding='utf-8').splitlines())\n"
        "print(json.dumps({'files': files, 'journal_jsonl': '\\n'.join(jlines)}))\n"
    )
    doc = json.loads(vm.exec(["python3", "-I", "-B", "-c", py], check=True).stdout)
    entries = parse_recorder_segment_journal(str(doc["journal_jsonl"]))
    return set(str(p) for p in doc["files"]), entries


def _check_station_login_and_gateway(
    vm: SlotRehearsalVm,
    *,
    host_keys: dict[str, str],
    work_dir: Path,
) -> bool:
    """Verify pinned ``station`` SSH login and readable ``/etc/silvasonic/gateway.env`` (M1)."""
    ssh_ok = verify_pinned_ssh_login(
        port=vm.vm.ssh_port,
        key_path=vm.vm.ssh_key,
        served_host_keys=host_keys,
        work_dir=work_dir,
        user="station",
    )
    gw = vm.exec(["test", "-s", "/etc/silvasonic/gateway.env"], check=False).returncode == 0
    return ssh_ok and gw


def _verify_slot_manifest_models(
    vm: SlotRehearsalVm, *, other_root_label: str | None = None
) -> bool:
    """Verify every model in a slot's ``manifest.json`` has matching SHA-256 on ``/data``."""
    py = (
        "import hashlib, json, subprocess, tempfile\n"
        "from pathlib import Path\n"
        f"other_label = {other_root_label!r}\n"
        "def _check(manifest_path):\n"
        "    doc = json.loads(Path(manifest_path).read_text(encoding='utf-8'))\n"
        "    models = doc.get('models') or []\n"
        "    models_root = Path('/var/lib/silvasonic/models')\n"
        "    for m in models:\n"
        "        target = models_root / m['path']\n"
        "        if not target.is_file():\n"
        "            return False\n"
        "        h = hashlib.sha256()\n"
        "        with target.open('rb') as fh:\n"
        "            while chunk := fh.read(1048576):\n"
        "                h.update(chunk)\n"
        "        if h.hexdigest() != m['sha256']:\n"
        "            return False\n"
        "    return True\n"
        "if other_label is None:\n"
        "    ok = _check('/opt/silvasonic/current/manifest.json')\n"
        "else:\n"
        "    with tempfile.TemporaryDirectory(prefix='vm-chk-slot-') as td:\n"
        "        subprocess.run(\n"
        "            ['mount', '-o', 'ro', f'/dev/disk/by-partlabel/{other_label}', td],\n"
        "            check=True,\n"
        "        )\n"
        "        try:\n"
        "            cur = Path(td) / 'opt/silvasonic/current'\n"
        "            rel_target = cur.readlink() if cur.is_symlink() else Path('current')\n"
        "            if rel_target.is_absolute():\n"
        "                mf = Path(td) / str(rel_target).lstrip('/') / 'manifest.json'\n"
        "            else:\n"
        "                mf = (cur.parent / rel_target / 'manifest.json').resolve()\n"
        "            ok = _check(mf)\n"
        "        finally:\n"
        "            subprocess.run(['umount', td], check=False)\n"
        "print(json.dumps({'ok': ok}))\n"
    )
    res = vm.exec(["python3", "-I", "-B", "-c", py], check=True)
    return bool(json.loads(res.stdout.strip()).get("ok"))


def _read_update_log(vm: SlotRehearsalVm) -> list[dict[str, Any]]:
    res = vm.exec(["cat", "/data/update/update-log.jsonl"], check=False)
    if res.returncode != 0:
        return []
    entries: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def _unit_prop(vm: SlotRehearsalVm, unit: str, prop: str) -> str:
    return vm.exec(
        ["systemctl", "show", unit, f"--property={prop}", "--value"],
        check=False,
    ).stdout.strip()


def _db_client_states(vm: SlotRehearsalVm) -> dict[str, str]:
    return {unit: _unit_prop(vm, unit, "ActiveState") for unit in DB_CLIENT_UNITS}


def _inject_kill_hook_dropins(
    disk: Path,
    partition: str,
    *,
    units: tuple[tuple[str, str], ...] = (
        ("silvasonic-slot-guard.service", "guard"),
        ("silvasonic-slot-confirm.service", "confirm"),
    ),
    arm_file: str = KILL_HOOK_ARM_FILE,
) -> None:
    files: dict[str, bytes] = {_KILL_HOOK_GUEST_PATH: render_slot_kill_hook_script().encode()}
    modes: dict[str, int] = {_KILL_HOOK_GUEST_PATH: 0o755}
    for unit, cmd in units:
        path = f"/etc/systemd/system/{unit}.d/99-test-kill-hook.conf"
        files[path] = (
            "[Service]\n"
            f"{render_vm_serial_output_lines()}"
            "ExecStart=\n"
            f"ExecStart=/usr/bin/python3 -I -B {_KILL_HOOK_GUEST_PATH} "
            f"--command {cmd} --arm-file {arm_file}\n"
        ).encode()
        modes[path] = 0o644
    inject_root_files(disk, partition, files=files, modes=modes)


def _activate_and_wait_reset(vm: SlotRehearsalVm) -> None:
    vm.slot_cmd("activate", timeout=180.0, check=True)
    rec = vm.wait_for_exit(timeout=120.0)
    assert rec.exit_kind == "guest_reset", rec


def _collect_fstab_unit_props(
    vm: SlotRehearsalVm,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    rows = load_persistence_rows(_PERSISTENCE_TSV)
    mount_units = [
        "data.mount",
        *(systemd_mount_unit_name(r.target_path) for r in rows if r.kind == "bind"),
    ]
    py = (
        "import json, subprocess\n"
        "def _show(unit, props):\n"
        "    out = subprocess.run(\n"
        "        ['systemctl', 'show', unit, *(f'--property={p}' for p in props)],\n"
        "        capture_output=True, text=True, check=False,\n"
        "    ).stdout\n"
        "    return dict(ln.split('=', 1) for ln in out.splitlines() if '=' in ln)\n"
        "local_fs = _show('local-fs.target', ['Wants', 'Requires', 'After'])\n"
        "props = ['Before', 'Requires', 'RequiresMountsFor']\n"
        f"mounts = {{u: _show(u, props) for u in {mount_units!r}}}\n"
        "print(json.dumps({'local_fs': local_fs, 'mounts': mounts}))\n"
    )
    doc = json.loads(vm.exec(["python3", "-I", "-B", "-c", py], check=True).stdout.strip())
    return dict(doc["local_fs"]), dict(doc["mounts"])


def _inject_slow_data_check(disk: Path, partition: str, *, delay_s: int) -> None:
    unit_path = "/etc/systemd/system/vm-slow-data-check.service"
    inject_root_files(
        disk,
        partition,
        files={unit_path: render_slow_data_check_unit(delay_s).encode()},
        modes={unit_path: 0o644},
        symlinks=[
            ("/etc/systemd/system/sysinit.target.wants/vm-slow-data-check.service", unit_path)
        ],
    )


def _scale_outer_timer(disk: Path, partition: str, *, on_boot_s: int) -> None:
    inject_root_files(
        disk,
        partition,
        files={
            "/etc/systemd/system/silvasonic-slot-outer-deadline.timer.d/99-scale.conf": (
                f"[Timer]\nOnBootSec=\nOnBootSec={int(on_boot_s)}s\n"
            ).encode()
        },
    )


def _scale_deadline_and_confirm(
    disk: Path,
    partition: str,
    *,
    timeout_s: int,
    scale_confirm: bool = True,
) -> None:
    files: dict[str, bytes] = {
        "/etc/systemd/system/silvasonic-slot-deadline.timer.d/99-scale.conf": (
            f"[Timer]\nOnActiveSec=\nOnActiveSec={int(timeout_s)}s\n"
        ).encode()
    }
    if scale_confirm:
        files["/etc/systemd/system/silvasonic-slot-confirm.service.d/99-scale.conf"] = (
            f"[Service]\nEnvironment=SILVASONIC_SLOT_CONFIRM_TIMEOUT_S={int(timeout_s)}\n"
        ).encode()
    inject_root_files(disk, partition, files=files)


def _wait_guard_settled(vm: SlotRehearsalVm, *, timeout: float = 60.0) -> None:
    """Wait for ``silvasonic-slot-guard.service`` to finish before pre-cut commands."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _unit_prop(vm, "silvasonic-slot-guard.service", "ActiveState")
        if state in ("active", "inactive", "failed"):
            return
        time.sleep(0.5)
    raise AssertionError("silvasonic-slot-guard.service did not settle in time")


def _verify_post_commit_b_converged(vm: SlotRehearsalVm, *, pt: str) -> None:
    """Assert post-commit cut converged cleanly on confirmed slot B with idempotent log & prune."""
    st = vm.slot_status()
    assert st["confirmed_slot"] == "b", (pt, st)
    assert st["autoboot_default_slot"] == "b", (pt, st)
    assert st["pending_trial"] is None, (pt, st)
    assert st["slots"]["b"]["status"] == "confirmed", (pt, st)

    confirmed_entries = [
        e
        for e in _read_update_log(vm)
        if e.get("result") == "confirmed" and e.get("to_slot") == "b"
    ]
    assert len(confirmed_entries) == 1, (pt, confirmed_entries)
    prune_findings = evaluate_case3_pruned_set_asides(
        _list_set_aside_dbs(vm), seeded_timestamps=_SEEDED_SET_ASIDES
    )
    assert prune_findings == [], (pt, prune_findings)
    r_conf = vm.slot_cmd("confirm", json_output=True, check=True)
    assert json.loads(r_conf.stdout).get("result") == "not_a_trial", (pt, r_conf.stdout)


def _cut_install_point_and_recover(
    checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
    *,
    prefix: str,
    pt: str,
) -> SlotRehearsalVm:
    """Cut power during ``install`` at ``pt``, reboot slot A, and verify post-cut state."""
    exp = expected_case4_cut_outcome(pt)
    tag = pt.replace(".", "-")
    disk = create_case_disk(checkpoint, tmp_path / f"{prefix}-{tag}.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name=f"{prefix}-{tag}", disk_cache="none")
    vm.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm)

    exit_rec, matched = vm.vm.power_cut_on_line(
        [
            "python3",
            "-I",
            "-B",
            _KILL_HOOK_GUEST_PATH,
            "--command",
            "install",
            "--bundle",
            "/data/update/bundles/update.slot",
            "--point",
            pt,
        ],
        pattern=rf"^{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}$",
        env=vm.slot_env(),
        timeout=300.0,
    )
    assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)
    assert pt in matched

    plan = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan.partition_index, plan.tryboot) == (3, False), (pt, plan)
    st = vm.slot_status()
    assert st["confirmed_slot"] == exp.expected_confirmed_slot, (pt, st)
    assert st["autoboot_default_slot"] == "a", (pt, st)
    assert st["slots"]["b"]["status"] == exp.expected_slot_b_status, (pt, st)

    activate_rc: int | None = None
    activate_stderr = ""
    if exp.expected_slot_b_status in ("empty", "writing"):
        r_act = vm.slot_cmd("activate", json_output=True)
        activate_rc = r_act.returncode
        activate_stderr = r_act.stderr
    rec_findings = evaluate_case4_install_recovery_state(
        exp,
        activate_rc=activate_rc,
        activate_stderr=activate_stderr,
        update_log=_read_update_log(vm),
    )
    assert rec_findings == [], (pt, rec_findings)
    return vm


def _run_step6_to_9_cut(
    base_disk: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
    *,
    prefix: str,
    pt: str,
) -> tuple[SlotRehearsalVm, str]:
    """Cut power at a step 6-9 point, reboot, and return ``(vm, retry_action)``."""
    exp = expected_case4_cut_outcome(pt)
    tag = pt.replace(".", "-")
    disk = create_case_disk(base_disk, tmp_path / f"{prefix}-{tag}.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name=f"{prefix}-{tag}", disk_cache="none")
    vm.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm)

    if pt.startswith("step6."):
        exit_rec, _ = vm.vm.power_cut_on_line(
            [
                "python3",
                "-I",
                "-B",
                _KILL_HOOK_GUEST_PATH,
                "--command",
                "activate",
                "--point",
                pt,
            ],
            pattern=rf"^{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}$",
            env=vm.slot_env(),
            timeout=180.0,
        )
        assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)
    elif pt == CASE4_STEP7_POINT:
        _activate_and_wait_reset(vm)
        plan_t = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_t.partition_index, plan_t.tryboot) == (4, True), plan_t
        exit_rec, _ = vm.power_cut_on_serial_pattern(r"Linux version|systemd\[1\]", timeout=90.0)
        assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)
    else:
        vm.vm.write_file(KILL_HOOK_ARM_FILE, f"{pt}\n", mode=0o600)
        vm.exec(["sync"], check=True)
        _activate_and_wait_reset(vm)
        plan_t = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_t.partition_index, plan_t.tryboot) == (4, True), plan_t
        exit_rec, _ = vm.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=240.0
        )
        assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)

    expected_part = 4 if exp.expected_boot_slot == "b" else 3
    plan_after = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_after.partition_index, plan_after.tryboot) == (expected_part, False), (
        pt,
        plan_after,
    )
    return vm, exp.retry_action


# ── Case 4 (R1, M3, H1, R8) ──────────────────────────────────────────────────


@pytest.mark.timeout(720)
def test_case_04a_power_cut_step2_and_control(
    slot_a_staged_checkpoint: Path,
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, part 1/9): step 2 writes + step-2-skipped control (3 cuts)."""
    for pt in CASE4_STEP2_POINTS:
        vm = _cut_install_point_and_recover(
            slot_a_staged_checkpoint, open_rehearsal_vm, tmp_path, prefix="c4a", pt=pt
        )
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()

    # Control (L1, live run 2): verify pristine post-Step-4 slot B (boot-b matches boot_sha256,
    # root-b passes e2fsck -fn, capture its exact pre-cut SHA-256 — Step 4 writes /etc/machine-id
    # to root-b r/w so post-Step-4 root-b intentionally differs from manifest root_sha256), then
    # prove power cut leaves root-b half-written (hash changes) while activate STILL arms it!
    d_ctrl = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4a-ctrl-skip-step2.raw", writable_raw=True
    )
    verify_py = (
        "import hashlib, json, shutil, subprocess; from pathlib import Path\n"
        "st = json.loads(Path('/data/update/state.json').read_text())\n"
        "def _hash_dev(dev, size):\n"
        "    h = hashlib.sha256()\n"
        "    with open(dev, 'rb') as fh:\n"
        "        rem = size\n"
        "        while rem > 0:\n"
        "            chunk = fh.read(min(1048576, rem))\n"
        "            if not chunk:\n"
        "                break\n"
        "            h.update(chunk)\n"
        "            rem -= len(chunk)\n"
        "    return h.hexdigest()\n"
        "sb = st['slots']['b']\n"
        "root_dev = '/dev/disk/by-partlabel/root-b'\n"
        "boot_dev = '/dev/disk/by-partlabel/boot-b'\n"
        "root_sha = _hash_dev(root_dev, sb['root_size_bytes'])\n"
        "boot_sha = _hash_dev(boot_dev, sb['boot_size_bytes'])\n"
        "e2fsck = shutil.which('e2fsck') or '/sbin/e2fsck'\n"
        "fsck = subprocess.run([e2fsck, '-fn', root_dev], capture_output=True)\n"
        "print(json.dumps({\n"
        "    'sha256': root_sha,\n"
        "    'boot_match': boot_sha == sb['boot_sha256'],\n"
        "    'fsck_ok': fsck.returncode == 0,\n"
        "}))\n"
    )
    vm_ctrl = open_rehearsal_vm(d_ctrl, case_name="case04a-ctrl-skip-step2", disk_cache="none")
    vm_ctrl.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_ctrl)
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    hash_before = json.loads(
        vm_ctrl.exec(["python3", "-I", "-B", "-c", verify_py], check=True).stdout
    )
    assert hash_before["boot_match"] is True, hash_before
    assert hash_before["fsck_ok"] is True, hash_before
    exit_ctrl, _ = vm_ctrl.vm.power_cut_on_line(
        [
            "python3",
            "-I",
            "-B",
            _KILL_HOOK_GUEST_PATH,
            "--command",
            "step2-control",
            "--bundle",
            "/data/update/bundles/update.slot",
        ],
        pattern=rf"^{KILL_HOOK_MARKER_PREFIX} step2\.control_half_written$",
        env=vm_ctrl.slot_env(),
        timeout=300.0,
    )
    assert exit_ctrl.exit_kind == "power_cut", exit_ctrl

    vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    st_ctrl = vm_ctrl.slot_status()
    assert st_ctrl["slots"]["b"]["status"] == "written", st_ctrl
    hash_doc = json.loads(vm_ctrl.exec(["python3", "-I", "-B", "-c", verify_py], check=True).stdout)
    assert hash_doc["sha256"] != hash_before["sha256"], (
        "control expected root-b to be half-written after skipped step 2",
        hash_before,
        hash_doc,
    )

    r_ctrl_act = vm_ctrl.slot_cmd("activate", timeout=180.0)
    assert r_ctrl_act.returncode == 0, (r_ctrl_act.stdout, r_ctrl_act.stderr)
    assert vm_ctrl.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"
    plan_armed_half = vm_ctrl.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_armed_half.partition_index, plan_armed_half.tryboot) == (4, True), plan_armed_half
    vm_ctrl.power_cut()
    vm_ctrl.close()


@pytest.mark.timeout(720)
def test_case_04b1_power_cut_step3_boot_writes(
    slot_a_staged_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, L5, part 2/10): step 3 boot writes, recovery, and retry (2 cuts)."""
    for pt in CASE4_STEP3_BOOT_POINTS:
        vm = _cut_install_point_and_recover(
            slot_a_staged_checkpoint, open_rehearsal_vm, tmp_path, prefix="c4b1", pt=pt
        )
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()


@pytest.mark.timeout(720)
def test_case_04b2_power_cut_step3_root_writes(
    slot_a_staged_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, L5, part 3/10): step 3 root writes, recovery, and retry (2 cuts)."""
    for pt in CASE4_STEP3_ROOT_POINTS:
        vm = _cut_install_point_and_recover(
            slot_a_staged_checkpoint, open_rehearsal_vm, tmp_path, prefix="c4b2", pt=pt
        )
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()


@pytest.mark.timeout(840)
def test_case_04c_power_cut_step4_and_step5_before_state(
    slot_a_staged_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, part 3/9): step 4 + step5.before_state_written (3 cuts)."""
    for pt in CASE4_STEP4_AND_EARLY_STEP5_POINTS:
        vm = _cut_install_point_and_recover(
            slot_a_staged_checkpoint, open_rehearsal_vm, tmp_path, prefix="c4c", pt=pt
        )
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()


@pytest.mark.timeout(840)
def test_case_04d_power_cut_step5_after_state(
    slot_a_staged_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, part 4/9): late step 5 writes + idempotent log check (3 cuts)."""
    for pt in CASE4_LATE_STEP5_POINTS:
        vm = _cut_install_point_and_recover(
            slot_a_staged_checkpoint, open_rehearsal_vm, tmp_path, prefix="c4d", pt=pt
        )
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()


@pytest.mark.timeout(780)
def test_case_04e_power_cut_steps_6_and_7(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, part 5/9): steps 6 and 7 writes, recovery, and retry (3 cuts)."""
    base_04e = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4e-base.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(base_04e, "root-b")

    for pt in CASE4_STEPS_6_7_POINTS:
        vm, retry_action = _run_step6_to_9_cut(
            base_04e, open_rehearsal_vm, tmp_path, prefix="c4e", pt=pt
        )
        assert retry_action == "activate", pt
        st_after = vm.slot_status()
        assert st_after["confirmed_slot"] == "a", (pt, st_after)
        assert st_after["pending_trial"] is None, (pt, st_after)
        if pt == "step6.after_state_armed":
            assert any(e.get("result") == "trial_never_started" for e in _read_update_log(vm)), pt
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.exec(["rm", "-f", KILL_HOOK_ARM_FILE], check=True)
        vm.exec(["sync"], check=True)
        _activate_and_wait_reset(vm)
        plan_retry = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_retry.partition_index, plan_retry.tryboot) == (4, True), (pt, plan_retry)
        assert vm.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b", pt
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.close()


@pytest.mark.timeout(960)
def test_case_04f_power_cut_steps_8_and_9(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, part 6/9): steps 8 and 9 writes, recovery, and retry (4 cuts)."""
    base_04f = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4f-base.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(base_04f, "root-b")

    for pt in CASE4_STEPS_8_9_POINTS:
        vm, retry_action = _run_step6_to_9_cut(
            base_04f, open_rehearsal_vm, tmp_path, prefix="c4f", pt=pt
        )
        if retry_action == "activate":
            st_after = vm.slot_status()
            assert st_after["confirmed_slot"] == "a", (pt, st_after)
            assert st_after["pending_trial"] is None, (pt, st_after)
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)
            # Disarm arm file: kill hook now execs unmodified /usr/local/sbin/silvasonic-slot (L5).
            vm.exec(["rm", "-f", KILL_HOOK_ARM_FILE], check=True)
            vm.exec(["sync"], check=True)
            _activate_and_wait_reset(vm)
            plan_retry = vm.start(boot_timeout=180.0, wait_systemd=True)
            assert (plan_retry.partition_index, plan_retry.tryboot) == (4, True), (pt, plan_retry)
            assert vm.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b", pt
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        else:
            _verify_post_commit_b_converged(vm, pt=pt)
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.close()


@pytest.mark.timeout(840)
def test_case_04g_power_cut_step10_writes(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, H1, L9, part 7/9): step 10 post-commit writes and guard convergence (5 cuts)."""
    base_04g = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4g-base.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(base_04g, "root-b", arm_file=_ROOT_ARM_FILE)

    for pt in CASE4_STEP10_POINTS:
        tag = pt.replace(".", "-")
        disk = create_case_disk(base_04g, tmp_path / f"c4g-{tag}.raw", writable_raw=True)
        # L9: arm/disarm on read-only root-b so host never touches data's dirty ext4 journal.
        inject_root_files(disk, "root-b", files={_ROOT_ARM_FILE: f"{pt}\n".encode()})
        vm = open_rehearsal_vm(disk, case_name=f"case04g-{tag}", disk_cache="none")
        vm.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
        _wait_guard_settled(vm)
        _activate_and_wait_reset(vm)
        plan_t = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_t.partition_index, plan_t.tryboot) == (4, True), plan_t
        exit_rec, _ = vm.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=240.0
        )
        assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)

        inject_root_files(disk, "root-b", removals=[_ROOT_ARM_FILE])
        plan_after = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_after.partition_index, plan_after.tryboot) == (4, False), (pt, plan_after)
        _verify_post_commit_b_converged(vm, pt=pt)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.close()


@pytest.mark.timeout(840)
def test_case_04h_power_cut_guard_commit_writes(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, M3, H1, L9, part 8/10): guard.commit.* and guard.finalize.* writes (5 cuts)."""
    post_step9_ckpt = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4h-post-commit-pre-state.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(post_step9_ckpt, "root-b", arm_file=_ROOT_ARM_FILE)
    inject_root_files(
        post_step9_ckpt,
        "root-b",
        files={_ROOT_ARM_FILE: b"step10.before_state_confirmed\n"},
    )
    vm_prep = open_rehearsal_vm(
        post_step9_ckpt, case_name="case04h-prep-post-step9", disk_cache="none"
    )
    vm_prep.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_prep)
    _activate_and_wait_reset(vm_prep)
    plan_prep = vm_prep.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_prep.partition_index, plan_prep.tryboot) == (4, True), plan_prep
    ex_prep, _ = vm_prep.power_cut_on_serial_pattern(
        rf"{KILL_HOOK_MARKER_PREFIX} step10\.before_state_confirmed", timeout=240.0
    )
    assert ex_prep.exit_kind == "power_cut", ex_prep
    vm_prep.close()
    # L9: disarm on read-only root-b; leave data untouched so guest replays its own ext4 journal.
    inject_root_files(post_step9_ckpt, "root-b", removals=[_ROOT_ARM_FILE])

    for pt in CASE4_GUARD_COMMIT_POINTS:
        tag = pt.replace(".", "-")
        disk = create_case_disk(post_step9_ckpt, tmp_path / f"c4h-{tag}.raw", writable_raw=True)
        inject_root_files(disk, "root-b", files={_ROOT_ARM_FILE: f"{pt}\n".encode()})
        vm = open_rehearsal_vm(disk, case_name=f"case04h-{tag}", disk_cache="none")
        plan_cut = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_cut.partition_index, plan_cut.tryboot) == (4, False), (pt, plan_cut)
        exit_rec, _ = vm.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=180.0
        )
        assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)

        inject_root_files(disk, "root-b", removals=[_ROOT_ARM_FILE])
        plan_after = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_after.partition_index, plan_after.tryboot) == (4, False), (pt, plan_after)
        _verify_post_commit_b_converged(vm, pt=pt)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.close()


@pytest.mark.timeout(960)
def test_case_04i_power_cut_guard_recovery_and_install_log_writes(
    slot_a_staged_checkpoint: Path,
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, M3, H1, L2, L9, part 9/10): guard.after_recovery_* and guard.install_log.*."""
    # Build post-step6.after_state_armed checkpoint (pending_trial='armed', autoboot=[all] 3).
    armed_ckpt = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c4i-armed-ckpt.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(
        armed_ckpt,
        "root-a",
        units=(("silvasonic-slot-guard.service", "guard"),),
        arm_file=_ROOT_ARM_FILE,
    )
    vm_arm = open_rehearsal_vm(armed_ckpt, case_name="case04i-make-armed", disk_cache="none")
    vm_arm.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_arm)
    ex_arm, _ = vm_arm.vm.power_cut_on_line(
        [
            "python3",
            "-I",
            "-B",
            _KILL_HOOK_GUEST_PATH,
            "--command",
            "activate",
            "--point",
            "step6.after_state_armed",
        ],
        pattern=rf"^{KILL_HOOK_MARKER_PREFIX} step6\.after_state_armed$",
        env=vm_arm.slot_env(),
        timeout=180.0,
    )
    assert ex_arm.exit_kind == "power_cut"
    vm_arm.close()

    for pt in CASE4_GUARD_RECOVERY_POINTS[:2]:
        assert pt.startswith("guard.after_recovery_"), pt
        tag = pt.replace(".", "-")
        disk = create_case_disk(armed_ckpt, tmp_path / f"c4i-{tag}.raw", writable_raw=True)
        # L9: arm/disarm on read-only root-a so guest replays data's own dirty ext4 journal.
        inject_root_files(disk, "root-a", files={_ROOT_ARM_FILE: f"{pt}\n".encode()})
        vm = open_rehearsal_vm(disk, case_name=f"case04i-{tag}", disk_cache="none")
        plan_cut = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_cut.partition_index, plan_cut.tryboot) == (3, False), (pt, plan_cut)
        ex_g, _ = vm.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=180.0
        )
        assert ex_g.exit_kind == "power_cut", (pt, ex_g)

        inject_root_files(disk, "root-a", removals=[_ROOT_ARM_FILE])
        plan_rec = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_rec.partition_index, plan_rec.tryboot) == (3, False), (pt, plan_rec)
        st = vm.slot_status()
        assert st["confirmed_slot"] == "a" and st["pending_trial"] is None, (pt, st)
        rec_entries = [e for e in _read_update_log(vm) if e.get("result") == "trial_never_started"]
        assert len(rec_entries) == 1, (pt, rec_entries)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        _activate_and_wait_reset(vm)
        assert vm.start(boot_timeout=180.0, wait_systemd=True).partition_index == 4
        assert vm.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b", pt
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.close()

    # Build post-step5.after_state_written checkpoint (pending_install_log set on data).
    inst_ckpt = create_case_disk(
        slot_a_staged_checkpoint, tmp_path / "c4i-inst-ckpt.raw", writable_raw=True
    )
    _inject_kill_hook_dropins(
        inst_ckpt,
        "root-a",
        units=(("silvasonic-slot-guard.service", "guard"),),
        arm_file=_ROOT_ARM_FILE,
    )
    vm_inst = open_rehearsal_vm(inst_ckpt, case_name="case04i-make-instlog", disk_cache="none")
    vm_inst.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_inst)
    ex_i, _ = vm_inst.vm.power_cut_on_line(
        [
            "python3",
            "-I",
            "-B",
            _KILL_HOOK_GUEST_PATH,
            "--command",
            "install",
            "--bundle",
            "/data/update/bundles/update.slot",
            "--point",
            "step5.after_state_written",
        ],
        pattern=rf"^{KILL_HOOK_MARKER_PREFIX} step5\.after_state_written$",
        env=vm_inst.slot_env(),
        timeout=300.0,
    )
    assert ex_i.exit_kind == "power_cut"
    vm_inst.close()

    for pt in CASE4_GUARD_RECOVERY_POINTS[2:]:
        assert pt.startswith("guard.install_log."), pt
        tag = pt.replace(".", "-")
        disk = create_case_disk(inst_ckpt, tmp_path / f"c4i-{tag}.raw", writable_raw=True)
        inject_root_files(disk, "root-a", files={_ROOT_ARM_FILE: f"{pt}\n".encode()})
        vm = open_rehearsal_vm(disk, case_name=f"case04i-{tag}", disk_cache="none")
        plan_cut = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_cut.partition_index, plan_cut.tryboot) == (3, False), (pt, plan_cut)
        ex_g, _ = vm.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=180.0
        )
        assert ex_g.exit_kind == "power_cut", (pt, ex_g)

        inject_root_files(disk, "root-a", removals=[_ROOT_ARM_FILE])
        plan_rec = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_rec.partition_index, plan_rec.tryboot) == (3, False), (pt, plan_rec)
        st = vm.slot_status()
        assert st["confirmed_slot"] == "a" and st["slots"]["b"]["status"] == "written", (pt, st)
        inst_entries = [
            e
            for e in _read_update_log(vm)
            if e.get("result") == "installed" and e.get("to_slot") == "b"
        ]
        assert len(inst_entries) == 1, (pt, inst_entries)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.close()


# ── Case 5 (R2, L3, R8) ──────────────────────────────────────────────────────


@pytest.mark.timeout(780)
def test_case_05a_adr0056_target_and_failed_migration(
    slot_rehearsal: PreparedSlotRehearsal,
    slot_b_schema_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 5 (R2, M1, part 1/3): trial never reaches target; acceptance fails after migration."""
    base_schema = slot_rehearsal.image_a.schema_head
    new_schema = slot_rehearsal.image_b_schema.schema_head
    assert new_schema > base_schema

    # 5a-1 (L8, M1): Trial never reaches its target (migrate hangs before silvasonic.target ->
    # no migration runs, Recorder keeps recording, scaled deadline timer ends trial at 45 s).
    disk_notgt = create_case_disk(
        slot_b_schema_checkpoint, tmp_path / "c5a-never-target.raw", writable_raw=True
    )
    inject_root_files(
        disk_notgt,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-database-migrate.service.d/99-hang.conf": (
                b"[Unit]\nBefore=silvasonic.target\n\n"
                b"[Service]\nTimeoutStartSec=infinity\nExecStart=\nExecStart=/bin/sleep 3600\n"
            )
        },
    )
    _scale_deadline_and_confirm(disk_notgt, "root-b", timeout_s=45, scale_confirm=False)
    vm1 = open_rehearsal_vm(disk_notgt, case_name="case05a-never-target")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    sid_before = _read_db_info(vm1)["station_id"]
    hk1 = scan_vm_ssh_host_keys(vm1.vm.ssh_port)
    login_pre1 = _check_station_login_and_gateway(vm1, host_keys=hk1, work_dir=tmp_path)
    models_a1 = _verify_slot_manifest_models(vm1)
    models_b1 = _verify_slot_manifest_models(vm1, other_root_label="root-b")
    pre_files1, pre_entries1 = _snapshot_recorder_data(vm1)
    _activate_and_wait_reset(vm1)

    plan_t1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_t1.partition_index, plan_t1.tryboot) == (4, True)
    ex_t1 = vm1.wait_for_exit(timeout=240.0)
    assert ex_t1.exit_kind == "guest_reset", ex_t1

    plan_a1 = vm1.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a1.partition_index, plan_a1.tryboot) == (3, False)
    assert any(e.get("result") == "deadline_timeout" for e in _read_update_log(vm1)), (
        _read_update_log(vm1)
    )
    db1 = _read_db_info(vm1)
    assert db1["integrity"] == "ok"
    assert db1["user_version"] == base_schema
    assert db1["station_id"] == sid_before
    assert db1["marker"] is not None
    assert _list_set_aside_dbs(vm1) == []
    assert _unit_prop(vm1, "silvasonic-database-recover.service", "ActiveState") == "active"
    assert all(v == "active" for v in _db_client_states(vm1).values()), _db_client_states(vm1)
    assert _unit_prop(vm1, "silvasonic.target", "ActiveState") == "active"
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    post_files1, post_entries1 = _snapshot_recorder_data(vm1)
    login_post1 = _check_station_login_and_gateway(vm1, host_keys=hk1, work_dir=tmp_path)
    m1_findings1 = evaluate_case5_in_every_case(
        pre_files=pre_files1,
        post_files=post_files1,
        pre_entries=pre_entries1,
        post_entries=post_entries1,
        max_reboot_gap_s=60.0,
        require_trial_run=True,
        station_id_before=sid_before,
        station_id_after=db1["station_id"],
        login_ok_before=login_pre1,
        login_ok_after=login_post1,
        slot_a_models_ok=models_a1,
        slot_b_models_ok=models_b1,
    )
    assert m1_findings1 == [], m1_findings1
    vm1.close()

    # 5a-2: Trial migrates to N+1, acceptance fails (API dead) -> backup restored + 1 set-aside.
    disk_fail = create_case_disk(
        slot_b_schema_checkpoint, tmp_path / "c5a-fail-after-mig.raw", writable_raw=True
    )
    inject_root_files(
        disk_fail,
        "root-b",
        files={"/etc/systemd/system/silvasonic-api.service.d/99-fail.conf": _FAIL_API_DROPIN},
    )
    vm2 = open_rehearsal_vm(disk_fail, case_name="case05a-fail-after-mig")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    hk2 = scan_vm_ssh_host_keys(vm2.vm.ssh_port)
    login_pre2 = _check_station_login_and_gateway(vm2, host_keys=hk2, work_dir=tmp_path)
    models_a2 = _verify_slot_manifest_models(vm2)
    pre_files2, pre_entries2 = _snapshot_recorder_data(vm2)
    _activate_and_wait_reset(vm2)

    # Boot trial slot B with SSH so we observe slot B's login, station_id, and own models live (M1).
    plan_t2 = vm2.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    assert (plan_t2.partition_index, plan_t2.tryboot) == (4, True)
    mig_deadline = time.monotonic() + 60.0
    while time.monotonic() < mig_deadline:
        if _unit_prop(vm2, "silvasonic-database-migrate.service", "ActiveState") in (
            "active",
            "failed",
        ):
            break
        time.sleep(0.5)
    trial_login_ok = _check_station_login_and_gateway(vm2, host_keys=hk2, work_dir=tmp_path)
    models_b2 = _verify_slot_manifest_models(vm2)
    trial_sid = _read_db_info(vm2)["station_id"]
    ex_t2 = vm2.wait_for_exit(timeout=240.0)
    assert ex_t2.exit_kind == "guest_reset", ex_t2

    plan_a2 = vm2.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a2.partition_index, plan_a2.tryboot) == (3, False)
    db2 = _read_db_info(vm2)
    assert db2["integrity"] == "ok"
    assert db2["user_version"] == base_schema
    assert db2["station_id"] == sid_before
    assert db2["marker"] is not None
    set_asides = _list_set_aside_dbs(vm2)
    assert len(set_asides) == 1, set_asides
    assert _read_db_info(vm2, set_asides[0])["user_version"] == new_schema
    journal_doc = json.loads(
        vm2.exec(["cat", "/var/lib/silvasonic/database/migration-journal.json"], check=True).stdout
    )
    assert any(e.get("kind") == "restore" for e in journal_doc.get("entries", [])), journal_doc
    assert all(v == "active" for v in _db_client_states(vm2).values()), _db_client_states(vm2)
    assert _unit_prop(vm2, "silvasonic.target", "ActiveState") == "active"
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    post_files2, post_entries2 = _snapshot_recorder_data(vm2)
    login_post2 = _check_station_login_and_gateway(vm2, host_keys=hk2, work_dir=tmp_path)
    m1_findings2 = evaluate_case5_in_every_case(
        pre_files=pre_files2,
        post_files=post_files2,
        pre_entries=pre_entries2,
        post_entries=post_entries2,
        max_reboot_gap_s=60.0,
        require_trial_run=True,
        station_id_before=sid_before,
        station_id_after=db2["station_id"],
        trial_station_id=trial_sid,
        login_ok_before=login_pre2,
        login_ok_after=login_post2,
        trial_login_ok=trial_login_ok,
        slot_a_models_ok=models_a2,
        slot_b_models_ok=models_b2,
    )
    assert m1_findings2 == [], m1_findings2
    vm2.close()


@pytest.mark.timeout(840)
def test_case_05b_adr0056_mid_migration_cut_and_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    slot_b_schema_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 5 (R2, M1, LX3, part 2/3): mid-migration power cuts and post-commit controls."""
    base_schema = slot_rehearsal.image_a.schema_head
    new_schema = slot_rehearsal.image_b_schema.schema_head

    # 5b-1: Power cut during migration (before commit at intent, and after commit before applied).
    for stage in ("journal.intent.after_write", "migrate.after_commit"):
        tag = stage.replace(".", "-")
        disk_cut = create_case_disk(
            slot_b_schema_checkpoint, tmp_path / f"c5b-cut-{tag}.raw", writable_raw=True
        )
        venv_py = "/opt/silvasonic/current/venv/bin/python"
        inject_root_files(
            disk_cut,
            "root-b",
            files={
                _KILL_HOOK_GUEST_PATH: render_slot_kill_hook_script().encode(),
                "/etc/systemd/system/silvasonic-database-migrate.service.d/99-cut.conf": (
                    "[Service]\n"
                    f"{render_vm_serial_output_lines(device_allow=True)}"
                    "ExecStart=\n"
                    f"ExecStart={venv_py} -I -B {_KILL_HOOK_GUEST_PATH} "
                    f"--command migrate --database {_STATION_DB} --point {stage}\n"
                ).encode(),
            },
            modes={_KILL_HOOK_GUEST_PATH: 0o755},
        )
        vm_cut = open_rehearsal_vm(disk_cut, case_name=f"case05b-cut-{tag}", disk_cache="none")
        vm_cut.start(boot_timeout=180.0, wait_systemd=True)
        vm_cut.wait_for_recorder_segment_after_boot(timeout=120.0)
        sid_pre = _read_db_info(vm_cut)["station_id"]
        hk_cut = scan_vm_ssh_host_keys(vm_cut.vm.ssh_port)
        login_pre = _check_station_login_and_gateway(vm_cut, host_keys=hk_cut, work_dir=tmp_path)
        models_a = _verify_slot_manifest_models(vm_cut)
        models_b = _verify_slot_manifest_models(vm_cut, other_root_label="root-b")
        pre_files, pre_entries = _snapshot_recorder_data(vm_cut)
        _activate_and_wait_reset(vm_cut)

        plan_t = vm_cut.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_t.partition_index, plan_t.tryboot) == (4, True)
        exit_cut, _ = vm_cut.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(stage)}", timeout=180.0
        )
        assert exit_cut.exit_kind == "power_cut", (stage, exit_cut)

        # L3: snapshot post-commit cut disk BEFORE recovery to run both ADR-0056 §6.3 controls!
        if stage == "migrate.after_commit":
            d_cut_nr = create_case_disk(
                disk_cut, tmp_path / "c5b-after-commit-ctrl-norec.raw", writable_raw=True
            )
            d_cut_nj = create_case_disk(
                disk_cut, tmp_path / "c5b-after-commit-ctrl-nojrn.raw", writable_raw=True
            )
            inject_root_files(
                d_cut_nr,
                "root-a",
                files={
                    "/etc/systemd/system/silvasonic-database-recover.service.d/99-noop.conf": (
                        b"[Service]\nExecStart=\nExecStart=/bin/true\n"
                    )
                },
            )
            vm_cnr = open_rehearsal_vm(d_cut_nr, case_name="case05b-after-commit-ctrl-norec")
            assert vm_cnr.start(boot_timeout=180.0, wait_systemd=False).partition_index == 3
            vm_cnr.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
            assert _read_db_info(vm_cnr)["user_version"] == new_schema
            assert (
                int(
                    _unit_prop(vm_cnr, "silvasonic-database-migrate.service", "ExecMainStatus")
                    or "0"
                )
                == 4
            )
            assert all(v != "active" for v in _db_client_states(vm_cnr).values()), (
                _db_client_states(vm_cnr)
            )
            vm_cnr.wait_for_recorder_segment_after_boot(timeout=120.0)
            vm_cnr.close()

            inject_root_files(
                d_cut_nj,
                "data",
                removals=["/silvasonic/database/migration-journal.json"],
            )
            vm_cnj = open_rehearsal_vm(d_cut_nj, case_name="case05b-after-commit-ctrl-nojrn")
            assert vm_cnj.start(boot_timeout=180.0, wait_systemd=False).partition_index == 3
            vm_cnj.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
            assert _read_db_info(vm_cnj)["user_version"] == new_schema
            assert (
                int(
                    _unit_prop(vm_cnj, "silvasonic-database-recover.service", "ExecMainStatus")
                    or "0"
                )
                == 10
            )
            assert all(v != "active" for v in _db_client_states(vm_cnj).values()), (
                _db_client_states(vm_cnj)
            )
            vm_cnj.wait_for_recorder_segment_after_boot(timeout=120.0)
            vm_cnj.close()

        plan_rec = vm_cut.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_rec.partition_index, plan_rec.tryboot) == (3, False)
        db_rec = _read_db_info(vm_cut)
        assert db_rec["integrity"] == "ok", (stage, db_rec)
        assert db_rec["user_version"] == base_schema, (stage, db_rec)
        assert db_rec["marker"] is not None, (stage, db_rec)
        if stage == "migrate.after_commit":
            sa = _list_set_aside_dbs(vm_cut)
            assert len(sa) == 1 and _read_db_info(vm_cut, sa[0])["user_version"] == new_schema
        assert all(v == "active" for v in _db_client_states(vm_cut).values()), (
            stage,
            _db_client_states(vm_cut),
        )
        vm_cut.wait_for_recorder_segment_after_boot(timeout=120.0)
        post_files, post_entries = _snapshot_recorder_data(vm_cut)
        login_post = _check_station_login_and_gateway(vm_cut, host_keys=hk_cut, work_dir=tmp_path)
        m1_findings = evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files=post_files,
            pre_entries=pre_entries,
            post_entries=post_entries,
            # Mid-migration SIGKILL lands ~3-5 s into boot (before a 10 s FLAC segment can
            # rotate), so a trial run_id is not required here, while total gap stays <= 60 s.
            max_reboot_gap_s=60.0,
            require_trial_run=False,
            station_id_before=sid_pre,
            station_id_after=db_rec["station_id"],
            login_ok_before=login_pre,
            login_ok_after=login_post,
            slot_a_models_ok=models_a,
            slot_b_models_ok=models_b,
        )
        assert m1_findings == [], (stage, m1_findings)
        vm_cut.close()


@pytest.mark.timeout(900)
def test_case_05c_adr0056_missing_backup_and_acceptance_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    slot_b_schema_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 5 (R2, M1, part 3/3): missing backup + recover/journal acceptance-failure controls."""
    base_schema = slot_rehearsal.image_a.schema_head
    new_schema = slot_rehearsal.image_b_schema.schema_head

    # 5c-1: Missing backup -> recover exits 14 with reason, DB clients down, Recorder records.
    disk_nobak = create_case_disk(
        slot_b_schema_checkpoint, tmp_path / "c5c-missing-backup.raw", writable_raw=True
    )
    rm_bak_cmd = "rm -f /var/lib/silvasonic/database/silvasonic.db.pre-migration-*"
    inject_root_files(
        disk_nobak,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-database-migrate.service.d/99-rm-backup.conf": (
                f"[Service]\nExecStartPost=/bin/sh -c '{rm_bak_cmd}'\n"
            ).encode(),
            "/etc/systemd/system/silvasonic-api.service.d/99-fail.conf": _FAIL_API_DROPIN,
        },
    )
    vm_nb = open_rehearsal_vm(disk_nobak, case_name="case05c-missing-backup")
    vm_nb.start(boot_timeout=180.0, wait_systemd=True)
    vm_nb.wait_for_recorder_segment_after_boot(timeout=120.0)
    sid_nb = _read_db_info(vm_nb)["station_id"]
    hk_nb = scan_vm_ssh_host_keys(vm_nb.vm.ssh_port)
    login_pre_nb = _check_station_login_and_gateway(vm_nb, host_keys=hk_nb, work_dir=tmp_path)
    models_a_nb = _verify_slot_manifest_models(vm_nb)
    models_b_nb = _verify_slot_manifest_models(vm_nb, other_root_label="root-b")
    pre_files_nb, pre_entries_nb = _snapshot_recorder_data(vm_nb)
    _activate_and_wait_reset(vm_nb)
    vm_nb.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    ex_nb = vm_nb.wait_for_exit(timeout=240.0)
    assert ex_nb.exit_kind == "guest_reset", ex_nb

    # L4: journal-removed control on missing-backup disk proves exit 14/reason != exit 10!
    d_nb_nojrn = create_case_disk(
        disk_nobak, tmp_path / "c5c-missing-backup-ctrl-nojrn.raw", writable_raw=True
    )
    inject_root_files(
        d_nb_nojrn,
        "data",
        removals=["/silvasonic/database/migration-journal.json"],
    )
    vm_nb_ctrl = open_rehearsal_vm(d_nb_nojrn, case_name="case05c-missing-backup-ctrl-nojrn")
    plan_nb_ctrl = vm_nb_ctrl.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_nb_ctrl.partition_index, plan_nb_ctrl.tryboot) == (3, False)
    vm_nb_ctrl.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    vm_nb_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    db_nb_ctrl = _read_db_info(vm_nb_ctrl)
    nb_ctrl_status = int(
        _unit_prop(vm_nb_ctrl, "silvasonic-database-recover.service", "ExecMainStatus") or "0"
    )
    assert nb_ctrl_status == 10, nb_ctrl_status
    nb_ctrl_report = {
        "booted_slot": vm_nb_ctrl.slot_status()["booted_slot"],
        "db_user_version": db_nb_ctrl["user_version"],
        "slot_a_schema_head": base_schema,
        "recover_active_state": _unit_prop(
            vm_nb_ctrl, "silvasonic-database-recover.service", "ActiveState"
        ),
        "recover_exec_status": nb_ctrl_status,
        "recover_journal": vm_nb_ctrl.exec(
            [
                "journalctl",
                "-b",
                "-u",
                "silvasonic-database-recover.service",
                "--no-pager",
                "-o",
                "cat",
            ],
            check=False,
        ).stdout,
        "db_client_states": _db_client_states(vm_nb_ctrl),
        "recorder_active": _unit_prop(vm_nb_ctrl, _RECORDER_UNIT, "ActiveState") == "active",
    }
    assert evaluate_case5_missing_backup_report(nb_ctrl_report), nb_ctrl_report
    assert all(v != "active" for v in nb_ctrl_report["db_client_states"].values()), nb_ctrl_report
    vm_nb_ctrl.close()

    plan_nb = vm_nb.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_nb.partition_index, plan_nb.tryboot) == (3, False)
    vm_nb.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    vm_nb.wait_for_recorder_segment_after_boot(timeout=120.0)
    db_nb = _read_db_info(vm_nb)
    nb_report = {
        "booted_slot": vm_nb.slot_status()["booted_slot"],
        "db_user_version": db_nb["user_version"],
        "slot_a_schema_head": base_schema,
        "recover_active_state": _unit_prop(
            vm_nb, "silvasonic-database-recover.service", "ActiveState"
        ),
        "recover_exec_status": int(
            _unit_prop(vm_nb, "silvasonic-database-recover.service", "ExecMainStatus") or "0"
        ),
        "recover_journal": vm_nb.exec(
            [
                "journalctl",
                "-b",
                "-u",
                "silvasonic-database-recover.service",
                "--no-pager",
                "-o",
                "cat",
            ],
            check=False,
        ).stdout,
        "db_client_states": _db_client_states(vm_nb),
        "recorder_active": _unit_prop(vm_nb, _RECORDER_UNIT, "ActiveState") == "active",
    }
    assert evaluate_case5_missing_backup_report(nb_report) == [], nb_report
    post_files_nb, post_entries_nb = _snapshot_recorder_data(vm_nb)
    login_post_nb = _check_station_login_and_gateway(vm_nb, host_keys=hk_nb, work_dir=tmp_path)
    m1_nb = evaluate_case5_in_every_case(
        pre_files=pre_files_nb,
        post_files=post_files_nb,
        pre_entries=pre_entries_nb,
        post_entries=post_entries_nb,
        max_reboot_gap_s=60.0,
        require_trial_run=True,
        station_id_before=sid_nb,
        station_id_after=db_nb["station_id"],
        login_ok_before=login_pre_nb,
        login_ok_after=login_post_nb,
        slot_a_models_ok=models_a_nb,
        slot_b_models_ok=models_b_nb,
    )
    assert m1_nb == [], m1_nb
    vm_nb.close()

    # Control 5-ctrl-1: recover unit taken out -> DB stays at N+1, migrate exits 4, DB clients down!
    disk_norec = create_case_disk(
        slot_b_schema_checkpoint, tmp_path / "c5c-ctrl-no-recover.raw", writable_raw=True
    )
    inject_root_files(
        disk_norec,
        "root-a",
        files={
            "/etc/systemd/system/silvasonic-database-recover.service.d/99-noop.conf": (
                b"[Service]\nExecStart=\nExecStart=/bin/true\n"
            )
        },
    )
    inject_root_files(
        disk_norec,
        "root-b",
        files={"/etc/systemd/system/silvasonic-api.service.d/99-fail.conf": _FAIL_API_DROPIN},
    )
    vm_nr = open_rehearsal_vm(disk_norec, case_name="case05c-ctrl-no-recover")
    vm_nr.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_nr)
    _activate_and_wait_reset(vm_nr)
    vm_nr.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert vm_nr.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    vm_nr.start(boot_timeout=180.0, wait_systemd=False)
    vm_nr.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    assert _read_db_info(vm_nr)["user_version"] == new_schema
    assert (
        int(_unit_prop(vm_nr, "silvasonic-database-migrate.service", "ExecMainStatus") or "0") == 4
    )
    assert all(v != "active" for v in _db_client_states(vm_nr).values()), _db_client_states(vm_nr)
    vm_nr.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_nr.close()

    # Control 5-ctrl-2: journal write taken out (backup still on disk) -> recover refuses (exit 10)!
    disk_nojrn = create_case_disk(
        slot_b_schema_checkpoint, tmp_path / "c5c-ctrl-no-journal.raw", writable_raw=True
    )
    inject_root_files(
        disk_nojrn,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-database-migrate.service.d/99-rm-journal.conf": (
                b"[Service]\n"
                b"ExecStartPost=/bin/rm -f /var/lib/silvasonic/database/migration-journal.json\n"
            ),
            "/etc/systemd/system/silvasonic-api.service.d/99-fail.conf": _FAIL_API_DROPIN,
        },
    )
    vm_nj = open_rehearsal_vm(disk_nojrn, case_name="case05c-ctrl-no-journal")
    vm_nj.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm_nj)
    _activate_and_wait_reset(vm_nj)
    vm_nj.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert vm_nj.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    vm_nj.start(boot_timeout=180.0, wait_systemd=False)
    vm_nj.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    assert _read_db_info(vm_nj)["user_version"] == new_schema
    assert (
        int(_unit_prop(vm_nj, "silvasonic-database-recover.service", "ExecMainStatus") or "0") == 10
    )
    assert all(v != "active" for v in _db_client_states(vm_nj).values()), _db_client_states(vm_nj)
    vm_nj.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_nj.close()


# ── Case 6 (R3, R7, M1, M2, R8) ──────────────────────────────────────────────


@pytest.mark.timeout(1080)
def test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, L3, part 1): rows 1, 2 (both branches), 3, 4, 6, 7 + watchdog-lines control."""
    # Row 1: The kernel hangs -> kernel_watchdog_timeout (15 s) resets -> slot A.
    d_khang = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-kernel-hang.raw", writable_raw=True
    )
    hang_sh = "/usr/local/lib/silvasonic-vm/vm-hang.sh"
    inject_root_files(
        d_khang,
        "root-b",
        files={hang_sh: b"#!/bin/sh\nwhile :; do sleep 60; done\n"},
        modes={hang_sh: 0o755},
    )
    vm1 = open_rehearsal_vm(d_khang, case_name="case06a-kernel-hang")
    vm1.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm1)
    _activate_and_wait_reset(vm1)
    mutate_boot_cmdline(
        d_khang,
        "boot-b",
        "cmdline-b.txt",
        remove_tokens=("watchdog.open_timeout=120", "panic=10"),
        append_tokens=(f"init={hang_sh}",),
    )
    p1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    ex1 = vm1.wait_for_exit(timeout=60.0)
    assert evaluate_case6_kernel_hang_exit(p1, ex1) == [], (p1, ex1)
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.close()

    # Row 2a: The root never appears (no panic=) -> watchdog.open_timeout (120+15 s) -> slot A.
    d_noroot = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-no-root.raw", writable_raw=True
    )
    vm2 = open_rehearsal_vm(d_noroot, case_name="case06a-no-root")
    vm2.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm2)
    _activate_and_wait_reset(vm2)
    mutate_boot_cmdline(
        d_noroot,
        "boot-b",
        "cmdline-b.txt",
        remove_tokens=("root=PARTLABEL=root-b", "panic=10"),
        append_tokens=("root=PARTLABEL=nonexistent-root",),
    )
    p2 = vm2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p2.partition_index, p2.tryboot) == (4, True)
    ex2 = vm2.wait_for_exit(timeout=210.0)
    assert ex2.exit_kind == "watchdog_open_timeout", ex2
    assert 115.0 <= ex2.elapsed_s <= 170.0, ex2
    assert vm2.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm2.close()

    # Row 2b (Review 3 L3): root never appears WITH panic=10 kept -> initramfs gives up & reboots
    # before watchdog.open_timeout (120 s) -> slot A.
    d_noroot_p = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-no-root-panic.raw", writable_raw=True
    )
    vm2b = open_rehearsal_vm(d_noroot_p, case_name="case06a-no-root-panic")
    vm2b.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm2b)
    _activate_and_wait_reset(vm2b)
    mutate_boot_cmdline(
        d_noroot_p,
        "boot-b",
        "cmdline-b.txt",
        remove_tokens=("root=PARTLABEL=root-b",),
        append_tokens=("root=PARTLABEL=nonexistent-root",),
    )
    p2b = vm2b.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p2b.partition_index, p2b.tryboot) == (4, True) and p2b.panic_timeout_s == 10, p2b
    ex2b = vm2b.wait_for_exit(timeout=120.0)
    assert ex2b.exit_kind in ("guest_reset", "panic"), ex2b
    assert ex2b.elapsed_s < 110.0, f"expected initramfs+panic=10 before open_timeout: {ex2b}"
    assert vm2b.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm2b.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm2b.close()

    # Row 3: The kernel panics -> panic=10 reboots via guest_reset -> slot A.
    d_panic = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-panic.raw", writable_raw=True
    )
    inject_root_files(d_panic, "root-b", files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN})
    vm3 = open_rehearsal_vm(d_panic, case_name="case06a-panic")
    vm3.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm3)
    _activate_and_wait_reset(vm3)
    p3 = vm3.start(boot_timeout=180.0, wait_systemd=False)
    assert (p3.partition_index, p3.tryboot) == (4, True)
    t_panic = time.monotonic()
    vm3.exec(
        [
            "sh",
            "-c",
            "echo 1 > /proc/sys/kernel/sysrq && (sleep 0.2; echo c > /proc/sysrq-trigger) &",
        ],
        check=False,
    )
    ex3 = vm3.wait_for_exit(timeout=45.0)
    panic_elapsed = time.monotonic() - t_panic
    assert ex3.exit_kind in ("panic", "guest_reset") and ex3.guest_reset is True, ex3
    assert panic_elapsed <= 30.0, panic_elapsed
    assert vm3.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm3.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm3.close()

    # Row 4 (Review 3 L3): The migration fails -> Recorder recorded during trial, check 2 ends
    # trial -> slot A.
    d_mig = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-mig-fail.raw", writable_raw=True
    )
    inject_root_files(
        d_mig,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-database-migrate.service.d/99-fail.conf": (
                b"[Service]\nExecStart=\nExecStart=/bin/false\n"
            )
        },
    )
    vm4 = open_rehearsal_vm(d_mig, case_name="case06a-mig-fail")
    vm4.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm4)
    _, pre_entries_4 = _snapshot_recorder_data(vm4)
    pre_runs_4 = {e.run_id for e in pre_entries_4}
    _activate_and_wait_reset(vm4)
    p4 = vm4.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p4.partition_index, p4.tryboot) == (4, True)
    assert vm4.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"
    assert vm4.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    rec_post_4 = vm4.wait_for_recorder_segment_after_boot(timeout=120.0)
    post_run_4 = rec_post_4.get("current_run_id")
    _, post_entries_4 = _snapshot_recorder_data(vm4)
    trial_runs_4 = {
        e.run_id for e in post_entries_4 if e.run_id not in pre_runs_4 and e.run_id != post_run_4
    }
    assert trial_runs_4, (
        f"Row 4 requires Recorder to have recorded during failed-migration trial: "
        f"pre={pre_runs_4}, post_run={post_run_4}, all={[e.run_id for e in post_entries_4]}"
    )
    vm4.close()

    # Row 6: The power is cut -> firmware clears tryboot flag -> slot A.
    d_pwr = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-power-cut.raw", writable_raw=True
    )
    inject_root_files(d_pwr, "root-b", files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN})
    vm6 = open_rehearsal_vm(d_pwr, case_name="case06a-power-cut", disk_cache="none")
    vm6.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm6)
    _activate_and_wait_reset(vm6)
    p6 = vm6.start(boot_timeout=180.0, wait_systemd=False)
    assert (p6.partition_index, p6.tryboot) == (4, True)
    assert vm6.power_cut().exit_kind == "power_cut"
    assert vm6.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm6.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm6.close()

    # Row 7 (Review 3 L3): User space hangs -> RuntimeWatchdogSec=60s resets near 1 min -> slot A.
    d_uhang = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-userspace-hang.raw", writable_raw=True
    )
    inject_root_files(d_uhang, "root-b", files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN})
    vm7 = open_rehearsal_vm(d_uhang, case_name="case06a-userspace-hang")
    vm7.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm7)
    _activate_and_wait_reset(vm7)
    p7 = vm7.start(boot_timeout=180.0, wait_systemd=False)
    assert (p7.partition_index, p7.tryboot) == (4, True)
    wd_usec = vm7.exec(
        ["systemctl", "show", "--property=RuntimeWatchdogUSec", "--value"], check=True
    ).stdout.strip()
    assert wd_usec in ("1min", "60s"), wd_usec
    assert "active" in vm7.exec(["cat", "/sys/class/watchdog/watchdog0/state"], check=True).stdout
    t_hang = time.monotonic()
    vm7.exec(["sh", "-c", "(sleep 0.2; kill -ABRT 1) &"], check=False)
    ex7 = vm7.wait_for_exit(timeout=120.0)
    wd_elapsed = time.monotonic() - t_hang
    assert ex7.exit_kind == "watchdog", ex7
    assert 40.0 <= wd_elapsed <= 95.0, (
        f"expected RuntimeWatchdogSec=60s reset near 60 s, got {wd_elapsed:.1f}s"
    )
    assert vm7.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm7.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm7.close()

    # Control (M2, L2): keep rig hardware watchdog attached (watchdog_enabled=True) and remove
    # ONLY the image's watchdog lines -> /dev/watchdog stays inactive and hung guest stays up
    # strictly past row 7's 95 s upper bound + 15 s margin (115 s wait)!
    row7_max_s = 95.0
    control_wait_s = 115.0
    d_wctrl = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6a-ctrl-no-watchdog.raw", writable_raw=True
    )
    inject_root_files(
        d_wctrl,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
        removals=["/etc/systemd/system.conf.d/50-silvasonic-watchdog.conf"],
    )
    vm_wc = open_rehearsal_vm(d_wctrl, case_name="case06a-ctrl-no-wd", watchdog_enabled=True)
    vm_wc.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm_wc)
    mutate_boot_config_txt(d_wctrl, "boot-b", remove_keys=("kernel_watchdog_timeout",))
    mutate_boot_cmdline(
        d_wctrl, "boot-b", "cmdline-b.txt", remove_tokens=("watchdog.open_timeout=120",)
    )
    p_wc = vm_wc.start(boot_timeout=180.0, wait_systemd=False)
    assert (p_wc.partition_index, p_wc.tryboot) == (4, True)
    assert p_wc.kernel_watchdog_timeout_s is None and p_wc.watchdog_open_timeout_s is None, p_wc
    assert (
        "inactive" in vm_wc.exec(["cat", "/sys/class/watchdog/watchdog0/state"], check=True).stdout
    )
    t_wc_start = time.monotonic()
    vm_wc.exec(["sh", "-c", "(sleep 0.2; kill -ABRT 1) &"], check=False)
    with pytest.raises(VmError, match="did not exit"):
        vm_wc.wait_for_exit(timeout=control_wait_s)
    wc_survived_s = time.monotonic() - t_wc_start
    assert vm_wc.vm.is_running is True
    assert (
        evaluate_case6_watchdog_control(row7_max_s=row7_max_s, control_survived_s=wc_survived_s)
        == []
    )
    vm_wc.power_cut()
    assert vm_wc.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm_wc.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_wc.shutdown(timeout=60.0)
    vm_wc.close()


@pytest.mark.timeout(960)
def test_case_06b_silent_recorder_and_timer_controls(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, M1, part 2): row 5 (silent Recorder, 120 s) + D<O timer controls."""
    # Row 5: A Recorder is silent -> Check 1 ends trial at 120 s -> slot A.
    d_sil = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6b-silent-rec.raw", writable_raw=True
    )
    inject_root_files(d_sil, "root-b", files={_SILENT_REC_PATH: _SILENT_RECORDER_DROPIN})
    vm1 = open_rehearsal_vm(d_sil, case_name="case06b-silent-rec")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm1)
    p1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p1.partition_index, p1.tryboot) == (4, True)
    ex1 = vm1.wait_for_exit(timeout=240.0)
    assert ex1.exit_kind == "guest_reset", ex1
    assert 110.0 <= ex1.elapsed_s <= 210.0, ex1
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    assert any(e.get("result") == "confirm_failed" for e in _read_update_log(vm1))
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.shutdown(timeout=60.0)
    vm1.close()

    # M1 non-vacuous timer control triad: D = 30 s (deadline timer) < O = 90 s (outer timer).
    scaled_d = 30
    scaled_o = 90

    # First prove activate refuses a slot with deadline timer masked.
    d_ref = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6b-ctrl-refuse-nodl.raw", writable_raw=True
    )
    inject_root_files(
        d_ref,
        "root-b",
        symlinks=[("/etc/systemd/system/silvasonic-slot-deadline.timer", "/dev/null")],
    )
    vm_ref = open_rehearsal_vm(d_ref, case_name="case06b-ctrl-refuse-nodl")
    vm_ref.start(boot_timeout=180.0, wait_systemd=True)
    r_ref = vm_ref.slot_cmd("activate", json_output=True)
    assert r_ref.returncode == 3 and "target_units_invalid" in r_ref.stderr, r_ref.stderr
    vm_ref.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_ref.shutdown(timeout=60.0)
    vm_ref.close()

    # Triad 1 (baseline): both unmasked (D=30 s, O=90 s) -> resets near D (deadline_timeout).
    d_base = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6b-timer-base.raw", writable_raw=True
    )
    vm_b = open_rehearsal_vm(d_base, case_name="case06b-timer-base")
    vm_b.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm_b)
    inject_root_files(d_base, "root-b", files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN})
    _scale_deadline_and_confirm(d_base, "root-b", timeout_s=scaled_d)
    _scale_outer_timer(d_base, "root-b", on_boot_s=scaled_o)
    assert vm_b.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False).partition_index == 4
    ex_base = vm_b.wait_for_exit(timeout=120.0)
    assert ex_base.exit_kind == "guest_reset", ex_base
    assert vm_b.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    assert any(e.get("result") == "deadline_timeout" for e in _read_update_log(vm_b))
    vm_b.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_b.shutdown(timeout=60.0)
    vm_b.close()

    # Triad 2 (deadline timer taken out): deadline masked, outer=90 s -> survives past D, ends at O!
    d_nodl = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6b-ctrl-no-deadline.raw", writable_raw=True
    )
    vm2 = open_rehearsal_vm(d_nodl, case_name="case06b-ctrl-no-deadline")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm2)
    inject_root_files(
        d_nodl,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
        symlinks=[("/etc/systemd/system/silvasonic-slot-deadline.timer", "/dev/null")],
    )
    _scale_outer_timer(d_nodl, "root-b", on_boot_s=scaled_o)
    p2 = vm2.start(boot_timeout=180.0, wait_systemd=False)
    assert (p2.partition_index, p2.tryboot) == (4, True)
    assert _unit_prop(vm2, "silvasonic-slot-deadline.timer", "LoadState") == "masked"
    ex_nodl = vm2.wait_for_exit(timeout=150.0)
    assert ex_nodl.exit_kind == "guest_reset", ex_nodl
    assert vm2.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    assert not any(e.get("result") == "deadline_timeout" for e in _read_update_log(vm2))
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm2.shutdown(timeout=60.0)
    vm2.close()

    # Triad 3 (both timers taken out): both masked (D=30, O=90) -> stays up past O+25 s!
    both_wait_s = scaled_o + 25.0
    d_notim = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6b-ctrl-no-timers.raw", writable_raw=True
    )
    vm3 = open_rehearsal_vm(d_notim, case_name="case06b-ctrl-no-timers")
    vm3.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm3)
    _scale_deadline_and_confirm(d_notim, "root-b", timeout_s=scaled_d)
    _scale_outer_timer(d_notim, "root-b", on_boot_s=scaled_o)
    inject_root_files(
        d_notim,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
        symlinks=[
            ("/etc/systemd/system/silvasonic-slot-deadline.timer", "/dev/null"),
            ("/etc/systemd/system/silvasonic-slot-outer-deadline.timer", "/dev/null"),
        ],
    )
    p3 = vm3.start(boot_timeout=180.0, wait_systemd=False)
    assert (p3.partition_index, p3.tryboot) == (4, True)
    t_both_start = time.monotonic()
    with pytest.raises(VmError, match="did not exit"):
        vm3.wait_for_exit(timeout=both_wait_s)
    both_survived_s = time.monotonic() - t_both_start
    assert vm3.vm.is_running is True
    st3 = vm3.slot_status()
    assert st3["is_trial"] is True and st3["autoboot_default_slot"] == "a", st3
    vm3.power_cut()
    assert vm3.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm3.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm3.shutdown(timeout=60.0)
    vm3.close()

    timer_findings = evaluate_case6_timer_controls(
        baseline_elapsed_s=ex_base.elapsed_s,
        no_deadline_elapsed_s=ex_nodl.elapsed_s,
        both_masked_survived_s=both_survived_s,
        scaled_deadline_s=float(scaled_d),
        scaled_outer_s=float(scaled_o),
    )
    assert timer_findings == [], timer_findings


@pytest.mark.timeout(1200)
def test_case_06c_real_600s_deadline_timer(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, R7, H1): the single unscaled real 600 s deadline timer proof."""
    disk = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c6c-real-600s.raw", writable_raw=True
    )
    # Hold confirm indefinitely while leaving silvasonic-slot-deadline.timer UNTOUCHED at 600 s!
    inject_root_files(disk, "root-b", files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN})
    vm = open_rehearsal_vm(disk, case_name="case06c-real-600s")
    vm.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm)
    _activate_and_wait_reset(vm)

    plan_t = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_t.partition_index, plan_t.tryboot) == (4, True)
    ex = vm.wait_for_exit(timeout=720.0)
    assert ex.exit_kind == "guest_reset", ex
    assert 580.0 <= ex.elapsed_s <= 690.0, f"expected real 600 s deadline, got {ex.elapsed_s:.1f}s"

    plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    assert any(e.get("result") == "deadline_timeout" for e in _read_update_log(vm))
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.close()


# ── Case 10 + R6 F4 (R4, R6, L1, L2, L4, R8) ────────────────────────────────


@pytest.mark.timeout(720)
def test_case_10a_late_mount_fstab_order_and_f4_measurement(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 10 (R4, part 1) + R6 F4: fstab unit graph, late data > 2nd limit, F4 measurement."""
    # 10a-1 & 10a-2: fstab-generated units via systemctl show + late data check (65 s > 45 s limit).
    d_late = create_case_disk(slot_b_same_checkpoint, tmp_path / "c10a-late.raw", writable_raw=True)
    _inject_slow_data_check(d_late, "root-b", delay_s=65)
    _scale_deadline_and_confirm(d_late, "root-b", timeout_s=45)

    vm = open_rehearsal_vm(d_late, case_name="case10a-late")
    vm.start(boot_timeout=180.0, wait_systemd=True)
    local_fs_props, mount_props = _collect_fstab_unit_props(vm)
    assert (
        evaluate_case10_fstab_units(local_fs_props, mount_props, persistence_path=_PERSISTENCE_TSV)
        == []
    )
    _activate_and_wait_reset(vm)

    # Trial B waits 65 s (> 45 s scaled 2nd limit) for data, MUST NOT fail, MUST confirm on B!
    plan_t = vm.start(boot_timeout=240.0, wait_systemd=True)
    assert (plan_t.partition_index, plan_t.tryboot) == (4, True)
    st_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert st_b["confirmed_slot"] == "b", st_b
    # Review 3 L7: also verify fstab-generated units on the confirmed slot B image itself.
    local_fs_props_b, mount_props_b = _collect_fstab_unit_props(vm)
    assert (
        evaluate_case10_fstab_units(
            local_fs_props_b, mount_props_b, persistence_path=_PERSISTENCE_TSV
        )
        == []
    )

    ordered_units = (
        "ssh.service",
        "NetworkManager.service",
        "systemd-journal-flush.service",
        "caddy.service",
        "silvasonic-slot-guard.service",
        "silvasonic-slot-confirm.service",
        "silvasonic-database-recover.service",
        "silvasonic-database-migrate.service",
        "silvasonic-controller.service",
        "silvasonic-api.service",
        _RECORDER_UNIT,
    )
    journal_json = vm.exec(["journalctl", "-b", "0", "-o", "json", "--no-pager"], check=True).stdout
    data_ready_s = parse_journal_unit_last_monotonic_s(journal_json, "data.mount")
    assert data_ready_s is not None and data_ready_s >= 60.0, (
        f"expected slow data.mount ready monotonic time >= 60 s in journald, got {data_ready_s!r}"
    )
    late_findings = extract_case10_late_mount_order_from_journal(
        journal_json,
        data_mount_ready_s=data_ready_s,
        required_units=ordered_units,
    )
    assert late_findings == [], (data_ready_s, late_findings)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    vm.close()

    # 10a-3 (R6, L4, Finding F4): slow data (60 s) + silent Recorder under REAL 120 s / 600 s.
    slow_delay_s = 60
    d_f4 = create_case_disk(slot_b_same_checkpoint, tmp_path / "c10a-f4.raw", writable_raw=True)
    _inject_slow_data_check(d_f4, "root-b", delay_s=slow_delay_s)
    inject_root_files(d_f4, "root-b", files={_SILENT_REC_PATH: _SILENT_RECORDER_DROPIN})
    vm_f4 = open_rehearsal_vm(d_f4, case_name="case10a-f4")
    vm_f4.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm_f4)

    plan_f4 = vm_f4.start(boot_timeout=240.0, wait_ssh=False, wait_systemd=False)
    assert (plan_f4.partition_index, plan_f4.tryboot) == (4, True)
    ex_f4 = vm_f4.wait_for_exit(timeout=360.0)
    assert ex_f4.exit_kind == "guest_reset", ex_f4

    assert vm_f4.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    prev_journal = vm_f4.exec(
        ["journalctl", "-b", "-1", "-o", "json", "--no-pager"], check=True
    ).stdout
    f4 = parse_f4_measurement_from_journal(
        prev_journal,
        slow_data_delay_s=float(slow_delay_s),
        host_elapsed_s=ex_f4.elapsed_s,
    )
    print(
        "F4_MEASUREMENT:",
        json.dumps(
            {
                "slow_data_delay_s": f4.slow_data_delay_s,
                "data_mount_ready_s": round(f4.data_mount_ready_s, 3),
                "local_fs_ready_s": round(f4.local_fs_ready_s, 3),
                "confirm_start_s": round(f4.confirm_start_s, 3),
                "confirm_start_lag_s": round(f4.confirm_start_lag_s, 3),
                "fallback_monotonic_s": round(f4.fallback_monotonic_s, 3),
                "host_elapsed_s": round(f4.host_elapsed_s, 3),
            }
        ),
    )
    assert evaluate_f4_slow_data_fallback(f4, deadline_s=600.0) == [], f4
    vm_f4.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_f4.shutdown(timeout=60.0)
    vm_f4.close()


@pytest.mark.timeout(900)
def test_case_10b_never_ending_check_no_mount_and_four_controls(
    slot_b_same_checkpoint: Path,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 10 (R4, L1, L2) & Case 6 rows 9-10: never-ending check, no data, and 4 controls."""
    # 10b-1 (Case 6 row 9, Review 3 L4): check of data never ends -> scaled outer timer (30 s,
    # same scale as Control 4) ends trial -> slot A.
    outer_scale_s = 30
    d_never = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c10b-never.raw", writable_raw=True
    )
    _inject_slow_data_check(d_never, "root-b", delay_s=3600)
    _scale_outer_timer(d_never, "root-b", on_boot_s=outer_scale_s)
    vm1 = open_rehearsal_vm(d_never, case_name="case10b-never")
    vm1.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
    _wait_guard_settled(vm1)
    _activate_and_wait_reset(vm1)
    p1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p1.partition_index, p1.tryboot) == (4, True)
    ex1 = vm1.wait_for_exit(timeout=120.0)
    assert ex1.exit_kind == "guest_reset", ex1
    assert 20.0 <= ex1.elapsed_s <= 80.0, ex1
    baseline_outer_elapsed_s = ex1.elapsed_s
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.close()

    # 10b-2 (Case 6 row 10): data does not mount -> boot goes on, Caddy & API stay unstarted (L1),
    # nothing recorded or written elsewhere; trial ends in old slot after 30 s device timeout.
    d_nodata = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c10b-no-data.raw", writable_raw=True
    )
    obs_unit = "/etc/systemd/system/vm-no-data-observer.service"
    inject_root_files(
        d_nodata,
        "root-a",
        files={obs_unit: render_no_data_observer_unit().encode()},
        symlinks=[
            ("/etc/systemd/system/multi-user.target.wants/vm-no-data-observer.service", obs_unit)
        ],
    )
    mutate_gpt_partition_label(d_nodata, 2, "data-missing")
    vm2 = open_rehearsal_vm(d_nodata, case_name="case10b-no-data-plain")
    vm2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    obs_line = vm2.wait_for_serial_pattern(r"CASE10_NO_DATA_REPORT ", timeout=120.0)
    obs_doc = json.loads(obs_line.split("CASE10_NO_DATA_REPORT ", 1)[1])
    assert obs_doc["data_mounted"] is False, obs_doc
    assert obs_doc["emergency_state"] != "active", obs_doc
    assert obs_doc["multi_user_state"] == "active", obs_doc
    assert obs_doc["recorder_active"] is False, obs_doc
    assert int(obs_doc["caddy"].get("ExecMainStartTimestampMonotonic", "0") or "0") == 0, obs_doc
    assert int(obs_doc["api"].get("ExecMainStartTimestampMonotonic", "0") or "0") == 0, obs_doc
    for mp in ("/data", "/var/lib/silvasonic", "/etc/silvasonic"):
        assert obs_doc["dir_contents"][mp] == [], obs_doc
    vm2.power_cut()

    # Trial without data: restore label, activate B, rename label away, boot B -> fallback!
    mutate_gpt_partition_label(d_nodata, 2, "data")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm2)
    mutate_gpt_partition_label(d_nodata, 2, "data-missing")
    p2_t = vm2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p2_t.partition_index, p2_t.tryboot) == (4, True)
    ex2 = vm2.wait_for_exit(timeout=120.0)
    assert ex2.exit_kind == "guest_reset", ex2
    assert 25.0 <= ex2.elapsed_s <= 95.0, ex2
    mutate_gpt_partition_label(d_nodata, 2, "data")
    assert vm2.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm2.shutdown(timeout=60.0)
    vm2.close()

    # Control 10-ctrl-1 (L1): strip ONLY RequiresMountsFor= from caddy drop-ins (keeping ExecStart,
    # EnvironmentFile, and hardening verbatim) -> caddy attempts to start without /data while API
    # stays unstarted!
    d_c1 = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c10b-ctrl-reqmounts.raw", writable_raw=True
    )
    mutate_root_remove_unit_directive(
        d_c1,
        "root-a",
        (
            "/etc/systemd/system/caddy.service.d/10-silvasonic-mounts.conf",
            "/etc/systemd/system/caddy.service.d/silvasonic.conf",
        ),
        key="RequiresMountsFor",
    )
    inject_root_files(
        d_c1,
        "root-a",
        files={obs_unit: render_no_data_observer_unit().encode()},
        symlinks=[
            ("/etc/systemd/system/multi-user.target.wants/vm-no-data-observer.service", obs_unit)
        ],
    )
    mutate_gpt_partition_label(d_c1, 2, "data-missing")
    vm_c1 = open_rehearsal_vm(d_c1, case_name="case10b-ctrl-reqmounts")
    vm_c1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    c1_line = vm_c1.wait_for_serial_pattern(r"CASE10_NO_DATA_REPORT ", timeout=120.0)
    c1_doc = json.loads(c1_line.split("CASE10_NO_DATA_REPORT ", 1)[1])
    assert int(c1_doc["caddy"].get("ExecMainStartTimestampMonotonic", "0") or "0") > 0, c1_doc
    assert int(c1_doc["api"].get("ExecMainStartTimestampMonotonic", "0") or "0") == 0, c1_doc
    vm_c1.power_cut()
    vm_c1.close()

    # Control 10-ctrl-2 (LX3): nofail taken out of /var/lib/caddy bind -> boot ends in emergency
    # target (observed on /dev/ttyS0 via vm-emergency-observer.service).
    d_c2 = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c10b-ctrl-nofail.raw", writable_raw=True
    )
    emerg_unit = "/etc/systemd/system/vm-emergency-observer.service"
    inject_root_files(
        d_c2,
        "root-a",
        files={emerg_unit: render_emergency_observer_unit().encode()},
        symlinks=[
            ("/etc/systemd/system/emergency.target.wants/vm-emergency-observer.service", emerg_unit)
        ],
    )
    mutate_root_fstab_option(d_c2, "root-a", "/var/lib/caddy", remove_options=("nofail",))
    mutate_gpt_partition_label(d_c2, 2, "data-missing")
    vm_c2 = open_rehearsal_vm(d_c2, case_name="case10b-ctrl-nofail")
    vm_c2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    vm_c2.wait_for_serial_pattern(
        r"CASE10_EMERGENCY_TARGET_REACHED|emergency mode|emergency\.target|emergency\.service|"
        r"Cannot open access to console",
        timeout=120.0,
    )
    vm_c2.power_cut()
    vm_c2.close()

    # Control 10-ctrl-3 (L2, live run 2): remove x-systemd.before=local-fs.target from /data AND
    # all /data-backed bind mounts in /etc/fstab (leaving nofail, x-systemd.requires-mounts-for,
    # and all unit drop-ins untouched — removing it only from /data leaves bind mounts holding
    # local-fs.target after data.mount transitively). Under slow data (25 s), local-fs.target
    # finishes BEFORE data.mount and silvasonic-slot-guard.service runs before /data is mounted!
    d_c3 = create_case_disk(
        slot_b_same_checkpoint, tmp_path / "c10b-ctrl-before.raw", writable_raw=True
    )
    before_targets = [
        "/data",
        *(r.target_path for r in load_persistence_rows(_PERSISTENCE_TSV) if r.kind == "bind"),
    ]
    for mnt_target in before_targets:
        mutate_root_fstab_option(
            d_c3, "root-a", mnt_target, remove_options=("x-systemd.before=local-fs.target",)
        )
    _inject_slow_data_check(d_c3, "root-a", delay_s=25)
    vm_c3 = open_rehearsal_vm(d_c3, case_name="case10b-ctrl-before")
    vm_c3.start(boot_timeout=180.0, wait_systemd=True)
    lfs_c3, mnt_c3 = _collect_fstab_unit_props(vm_c3)
    f_c3 = evaluate_case10_fstab_units(lfs_c3, mnt_c3, persistence_path=_PERSISTENCE_TSV)
    assert any("data.mount" in m and "local-fs.target" in m for m in f_c3), f_c3
    data_ready_us = int(_unit_prop(vm_c3, "data.mount", "ActiveEnterTimestampMonotonic") or "0")
    lfs_ready_us = int(_unit_prop(vm_c3, "local-fs.target", "ActiveEnterTimestampMonotonic") or "0")
    guard_start_us = int(
        _unit_prop(vm_c3, "silvasonic-slot-guard.service", "ExecMainStartTimestampMonotonic") or "0"
    )
    assert data_ready_us > 0 and lfs_ready_us > 0 and guard_start_us > 0, (
        data_ready_us,
        lfs_ready_us,
        guard_start_us,
    )
    assert lfs_ready_us < data_ready_us, (lfs_ready_us, data_ready_us)
    assert guard_start_us < data_ready_us, (guard_start_us, data_ready_us)
    vm_c3.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_c3.shutdown(timeout=60.0)
    vm_c3.close()

    # Control 10-ctrl-4: outer timer given DefaultDependencies=yes, then ONLY its service -> hangs!
    for unit_name, tag in (
        ("silvasonic-slot-outer-deadline.timer", "outer-timer-dd"),
        ("silvasonic-slot-outer-deadline.service", "outer-svc-dd"),
    ):
        d_c4_ref = create_case_disk(
            slot_b_same_checkpoint, tmp_path / f"c10b-{tag}-ref.raw", writable_raw=True
        )
        inject_root_files(
            d_c4_ref,
            "root-b",
            files={
                f"/etc/systemd/system/{unit_name}.d/99-dd.conf": (
                    b"[Unit]\nDefaultDependencies=yes\n"
                )
            },
        )
        vm_r4 = open_rehearsal_vm(d_c4_ref, case_name=f"case10b-ref-{tag}")
        vm_r4.start(boot_timeout=180.0, wait_systemd=True)
        r4 = vm_r4.slot_cmd("activate", json_output=True)
        assert r4.returncode == 3 and "target_units_invalid" in r4.stderr, (tag, r4.stderr)
        vm_r4.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm_r4.shutdown(timeout=60.0)
        vm_r4.close()

        d_c4 = create_case_disk(
            slot_b_same_checkpoint, tmp_path / f"c10b-{tag}-live.raw", writable_raw=True
        )
        vm_c4 = open_rehearsal_vm(d_c4, case_name=f"case10b-{tag}-live")
        vm_c4.start(boot_timeout=180.0, wait_ssh=True, wait_systemd=False)
        _wait_guard_settled(vm_c4)
        _activate_and_wait_reset(vm_c4)
        _inject_slow_data_check(d_c4, "root-b", delay_s=3600)
        _scale_outer_timer(d_c4, "root-b", on_boot_s=outer_scale_s)
        inject_root_files(
            d_c4,
            "root-b",
            files={
                f"/etc/systemd/system/{unit_name}.d/99-dd.conf": (
                    b"[Unit]\nDefaultDependencies=yes\n"
                )
            },
        )
        p_c4 = vm_c4.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (p_c4.partition_index, p_c4.tryboot) == (4, True)
        control_wait_s = baseline_outer_elapsed_s + 25.0
        with pytest.raises(VmError, match="did not exit"):
            vm_c4.wait_for_exit(timeout=control_wait_s)
        assert vm_c4.vm.is_running is True
        assert (
            evaluate_case10_outer_control(
                baseline_elapsed_s=baseline_outer_elapsed_s,
                control_survived_s=control_wait_s,
            )
            == []
        )
        vm_c4.power_cut()
        assert vm_c4.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
        vm_c4.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm_c4.close()


# ── Case 11 (R5, R8) ─────────────────────────────────────────────────────────


def _read_recorder_journal_and_boot_clock(vm: SlotRehearsalVm) -> dict[str, Any]:
    py = (
        "import json, subprocess\n"
        "from pathlib import Path\n"
        "boot_id = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()\n"
        "j_one = subprocess.run(\n"
        "    ['journalctl', '-b', '0', '-n', '1', '-o', 'json', '--no-pager'],\n"
        "    capture_output=True, text=True, check=True,\n"
        ").stdout.strip()\n"
        "doc_one = json.loads(j_one.splitlines()[-1])\n"
        "rt_us = int(doc_one['__REALTIME_TIMESTAMP'])\n"
        "mono_us = int(doc_one['__MONOTONIC_TIMESTAMP'])\n"
        "boot_rt_s = (rt_us - mono_us) / 1_000_000.0\n"
        f"rec_unit = {_RECORDER_UNIT!r}\n"
        "rec_cmd = ['journalctl', '-b', '0', '-u', rec_unit, '-o', 'json', '--no-pager']\n"
        "j_rec = subprocess.run(rec_cmd, capture_output=True, text=True, check=True).stdout\n"
        "pipe_mono_s = 0.0\n"
        "for ln in j_rec.splitlines():\n"
        "    if not ln.strip():\n"
        "        continue\n"
        "    e = json.loads(ln)\n"
        "    if 'pipeline.starting' in str(e.get('MESSAGE', '')):\n"
        "        pipe_mono_s = int(e['__MONOTONIC_TIMESTAMP']) / 1_000_000.0\n"
        "        break\n"
        "rec_root = Path('/var/lib/silvasonic/recorder')\n"
        "lines = []\n"
        "for jf in sorted(rec_root.glob('*/journal/segments-*.jsonl')):\n"
        "    lines.extend(jf.read_text(encoding='utf-8').splitlines())\n"
        "print(json.dumps({'boot_id': boot_id, 'boot_realtime_s': boot_rt_s, "
        "'pipeline_starting_monotonic_s': pipe_mono_s, 'journal_jsonl': '\\n'.join(lines)}))\n"
    )
    parsed: dict[str, Any] = json.loads(
        vm.exec(["python3", "-I", "-B", "-c", py], check=True).stdout
    )
    return parsed


@pytest.mark.timeout(960)
def test_case_11_ten_boots_recorder_gap_chain_and_control(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 11 (R5, R8): 10 boots of confirmed slot, Recorder gap & start chain + guard control."""
    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c11.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name="case11-ten-boots")
    assert vm.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Walk Recorder's start chain (--after and --before) in the guest: no switcher unit.
    dep_after = vm.exec(
        [
            "systemctl",
            "list-dependencies",
            "--after",
            "--all",
            "--plain",
            "--no-pager",
            _RECORDER_UNIT,
        ],
        check=True,
    ).stdout
    dep_before = vm.exec(
        [
            "systemctl",
            "list-dependencies",
            "--before",
            "--all",
            "--plain",
            "--no-pager",
            _RECORDER_UNIT,
        ],
        check=True,
    ).stdout
    assert evaluate_recorder_dependency_chain(dep_after, dep_before) == [], (dep_after, dep_before)

    prev_snap = _read_recorder_journal_and_boot_clock(vm)
    prev_entries = parse_recorder_segment_journal(str(prev_snap["journal_jsonl"]))
    assert prev_entries, "expected at least one promoted segment journal entry before boot loop"
    prev_run_id = prev_entries[-1].run_id

    samples: list[Case11BootMeasurement] = []
    for boot_idx in range(1, 11):
        vm.exec(["systemctl", "reboot"], check=False)
        assert vm.wait_for_exit(timeout=90.0).exit_kind == "guest_reset"
        plan = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan.partition_index, plan.tryboot) == (3, False)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)

        snap = _read_recorder_journal_and_boot_clock(vm)
        all_entries = parse_recorder_segment_journal(str(snap["journal_jsonl"]))
        prev_run_entries = [e for e in all_entries if e.run_id == prev_run_id]
        after_entries = [
            e
            for e in all_entries
            if e.run_id != prev_run_id
            and e.started_at_unix_s >= prev_run_entries[-1].started_at_unix_s
        ]
        assert prev_run_entries and after_entries, (boot_idx, len(all_entries))

        new_run_id = after_entries[0].run_id
        sample = compute_case11_boot_measurement(
            boot_index=boot_idx,
            boot_id=str(snap["boot_id"]),
            boot_realtime_s=float(snap["boot_realtime_s"]),
            last_entry_before=prev_run_entries[-1],
            first_entry_after=after_entries[0],
            pipeline_starting_monotonic_s=float(snap["pipeline_starting_monotonic_s"]),
        )
        samples.append(sample)
        prev_run_id = new_run_id

    assert len({s.boot_id for s in samples}) == 10, "expected 10 distinct kernel boots"
    max_boot_s = float(
        os.environ.get("SILVASONIC_VM_CASE11_MAX_BOOT_S", str(CASE11_DEFAULT_MAX_BOOT_S))
    )
    max_gap_s = float(
        os.environ.get("SILVASONIC_VM_CASE11_MAX_GAP_S", str(CASE11_DEFAULT_MAX_GAP_S))
    )
    summary, findings = summarize_case11_boots(
        samples,
        max_kernel_to_first_sample_s=max_boot_s,
        max_reboot_gap_s=max_gap_s,
    )

    for s in samples:
        print(
            f"CASE11_BOOT {s.boot_index:02d}: boot_id={s.boot_id} "
            f"kernel_to_first_sample_s={s.kernel_to_first_sample_s:.3f} "
            f"reboot_gap_s={s.reboot_gap_s:.3f} "
            f"pipeline_starting_s={s.pipeline_starting_monotonic_s:.3f}"
        )
    print(
        f"CASE11_SUMMARY: median_boot={summary.median_kernel_to_first_sample_s:.3f}s "
        f"max_boot={summary.max_kernel_to_first_sample_s:.3f}s (limit={max_boot_s:.1f}s) | "
        f"median_gap={summary.median_reboot_gap_s:.3f}s "
        f"max_gap={summary.max_reboot_gap_s:.3f}s (limit={max_gap_s:.1f}s)"
    )
    out_raw = os.environ.get("SILVASONIC_VM_CASE11_OUT", "").strip()
    out_path = (
        Path(out_raw).expanduser()
        if out_raw
        else _REPO_ROOT / ".tmp" / "vm-baselines" / "slot-case11-ten-boots.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "boots_count": summary.boots_count,
                "median_kernel_to_first_sample_s": summary.median_kernel_to_first_sample_s,
                "max_kernel_to_first_sample_s": summary.max_kernel_to_first_sample_s,
                "median_reboot_gap_s": summary.median_reboot_gap_s,
                "max_reboot_gap_s": summary.max_reboot_gap_s,
                "limits": {"max_boot_s": max_boot_s, "max_gap_s": max_gap_s},
                "samples": [
                    {
                        "boot_index": s.boot_index,
                        "boot_id": s.boot_id,
                        "kernel_to_first_sample_s": s.kernel_to_first_sample_s,
                        "reboot_gap_s": s.reboot_gap_s,
                        "pipeline_starting_monotonic_s": s.pipeline_starting_monotonic_s,
                    }
                    for s in samples
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    assert findings == [], findings

    # Control: order silvasonic-slot-guard.service before the Recorder -> chain check names it!
    vm.shutdown(timeout=60.0)
    inject_root_files(
        disk,
        "root-a",
        files={
            "/etc/systemd/system/silvasonic-slot-guard.service.d/99-ctrl-before-rec.conf": (
                f"[Unit]\nBefore={_RECORDER_UNIT}\n"
            ).encode()
        },
    )
    assert vm.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    ctrl_after = vm.exec(
        [
            "systemctl",
            "list-dependencies",
            "--after",
            "--all",
            "--plain",
            "--no-pager",
            _RECORDER_UNIT,
        ],
        check=True,
    ).stdout
    ctrl_before = vm.exec(
        [
            "systemctl",
            "list-dependencies",
            "--before",
            "--all",
            "--plain",
            "--no-pager",
            _RECORDER_UNIT,
        ],
        check=True,
    ).stdout
    ctrl_findings = evaluate_recorder_dependency_chain(ctrl_after, ctrl_before)
    assert any("silvasonic-slot-guard.service" in f for f in ctrl_findings), ctrl_findings
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    vm.close()
