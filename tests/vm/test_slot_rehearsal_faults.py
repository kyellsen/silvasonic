"""Real-image A/B slot fault rehearsal on the Pi 5 firmware stand-in rig (ADR-0044 §5.7, AB3c).

Dedicated stage ``vm-slots-faults`` (``just test-vm-slots-faults``; 30-minute
target with up to four parallel guests at 2 GiB RAM each) exercising the real
read-only slot image and slot switcher under power cuts, hangs, database
recovery faults, late/missing ``data`` mounts, and ten-boot Recorder timing:

- Case 4 (R1): Power cut (``SIGKILL``, ``cache=none``) at every write of steps
  2 to 10 of ADR-0044 §5.4 (every point in ``ALL_WRITE_KILL_POINTS`` plus step
  7), via a trial-only guest kill hook that changes no product file, verifying
  post-cut slot, Recorder proof, retry convergence, and the step-2-skipped
  control allowing a half-written slot to be armed.
- Case 5 (R2): ADR-0056 §6.3 on the slots — trial never reaches target,
  acceptance fails after migration (backup restored, one set-aside DB), power
  cut in the migration (before and after SQL commit), missing backup (Recorder
  records, 5 DB clients stay down, exit 14 with reason in log), plus both
  controls (recover unit taken out; journal write taken out).
- Case 6 (R3, R7): Every row of ADR-0044 §5.5's second table (pinned against
  the ADR by a static unit test), including one single unscaled real 600 s
  deadline proof, plus all three controls (watchdog lines removed, deadline
  timer removed, both timers removed).
- Case 10 + F4 (R4, R6): ``data`` mounts late (longer than scaled second
  limit), never (scaled outer timer), and not at all (30 s device timeout),
  ``systemctl show`` verification of ``fstab``-generated units, monotonic
  journal ordering, Finding F4 slow-``data`` + silent-Recorder measurement, and
  all four controls (``RequiresMountsFor=`` removed, ``nofail`` removed ->
  emergency shell, ``x-systemd.before=`` removed -> SSH without keys, outer
  timer and then outer service given ``DefaultDependencies=yes``).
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
    F4Measurement,
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    VmError,
    compute_case11_boot_measurement,
    create_case_disk,
    evaluate_case3_pruned_set_asides,
    evaluate_case5_missing_backup_report,
    evaluate_case10_fstab_units,
    evaluate_case10_late_mount_order,
    evaluate_f4_slow_data_fallback,
    evaluate_recorder_dependency_chain,
    expected_case4_cut_outcome,
    inject_root_files,
    load_persistence_rows,
    mutate_boot_cmdline,
    mutate_boot_config_txt,
    mutate_gpt_partition_label,
    mutate_root_fstab_option,
    parse_journal_unit_first_monotonic_s,
    parse_recorder_segment_journal,
    render_no_data_observer_unit,
    render_slot_kill_hook_script,
    render_slow_data_check_unit,
    summarize_case11_boots,
    systemd_mount_unit_name,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"
_KILL_HOOK_GUEST_PATH = "/usr/local/lib/silvasonic-vm/vm_slot_kill_hook.py"
_RECORDER_UNIT = DEFAULT_USB_MIC.recorder_unit

#: Case 4 write kill points covered by steps 2-3 test (R1; verified statically against switcher.py).
CASE4_STEPS_2_3_POINTS: tuple[str, ...] = (
    "step2.before_state_writing",
    "step2.after_state_writing",
    "step3.after_boot_write",
    "step3.after_boot_verify",
    "step3.after_root_write",
    "step3.after_root_verify",
)

#: Case 4 write kill points covered by steps 4-5 test (R1; verified statically against switcher.py).
CASE4_STEPS_4_5_POINTS: tuple[str, ...] = (
    "step4.after_machine_id_write",
    "step4.after_root_unmount",
    "step5.before_state_written",
    "step5.after_state_written",
    "step5.after_install_log_append_before_state",
    "step5.after_install_log_append",
)

#: Case 4 write kill points covered by steps 6-10 test (R1; includes step 7 trial boot cut).
CASE4_STEPS_6_TO_10_POINTS: tuple[str, ...] = (
    "step6.before_state_armed",
    "step6.after_state_armed",
    "step7.trial_boot_before_guard",
    "step8.before_trial_started_state",
    "step8.after_trial_started_state",
    "step9.before_autoboot_commit",
    "step9.after_autoboot_commit",
    "step10.before_state_confirmed",
    "step10.after_state_confirmed",
    "step10.after_log_append_before_state",
    "step10.after_log_append",
    "step10.after_prune_set_aside",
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
        f"con = sqlite3.connect('file:{db_path}?mode=ro', uri=True)\n"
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


def _write_continuity_marker(vm: SlotRehearsalVm, tag: str = "case5") -> None:
    vm.exec(
        [
            "runuser",
            "-u",
            "silvasonic",
            "--",
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import json, sqlite3\n"
                f"con = sqlite3.connect({_STATION_DB!r})\n"
                'con.execute("INSERT OR REPLACE INTO settings (section, value) '
                "VALUES ('ab3c_continuity_marker', ?)\", "
                f"(json.dumps({{'tag': {tag!r}}}),))\n"
                "con.commit()\n"
                "con.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n"
                "con.close()\n"
            ),
        ],
        check=True,
    )


def _list_set_aside_dbs(vm: SlotRehearsalVm) -> list[str]:
    out = vm.exec(
        [
            "sh",
            "-c",
            "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-* 2>/dev/null "
            "| grep -vE '-(wal|shm)$' || true",
        ],
        check=True,
    ).stdout
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def _seed_older_set_asides(vm: SlotRehearsalVm) -> None:
    vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            f"for ts in {' '.join(_SEEDED_SET_ASIDES)}; do "
            "cp /var/lib/silvasonic/database/silvasonic.db "
            "/var/lib/silvasonic/database/silvasonic.db.rollback-$ts; "
            "chown 450:450 /var/lib/silvasonic/database/silvasonic.db.rollback-$ts; done",
        ],
        check=True,
    )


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


def _build_staged_checkpoint(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    dest_path: Path,
    *,
    bundle_path: Path,
    install_slot_b: bool,
    seed_set_asides: bool = False,
    continuity_tag: str | None = None,
    install_kill_hook_script: bool = False,
    install_trial_dropins: bool = False,
    case_name: str,
) -> Path:
    """Create a reusable raw checkpoint disk with bundle staged (and optionally slot B written)."""
    disk = create_case_disk(slot_rehearsal.base_disk, dest_path, writable_raw=True)
    if install_kill_hook_script:
        hook_bytes = render_slot_kill_hook_script().encode("utf-8")
        inject_root_files(
            disk,
            "root-a",
            files={_KILL_HOOK_GUEST_PATH: hook_bytes},
            modes={_KILL_HOOK_GUEST_PATH: 0o755},
        )
    vm = open_rehearsal_vm(disk, case_name=case_name, disk_cache="unsafe")
    vm.start(boot_timeout=180.0, wait_systemd=True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    if continuity_tag is not None:
        _write_continuity_marker(vm, tag=continuity_tag)
    if seed_set_asides:
        _seed_older_set_asides(vm)
    vm.exec(["mkdir", "-p", "/data/update/bundles"], check=True)
    vm.vm.copy_in(bundle_path, "/data/update/bundles/update.slot")
    if install_slot_b:
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
    vm.exec(["sync"], check=True)
    vm.shutdown(timeout=60.0)
    vm.close()

    if install_slot_b and (install_kill_hook_script or install_trial_dropins):
        files: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        if install_kill_hook_script:
            files[_KILL_HOOK_GUEST_PATH] = render_slot_kill_hook_script().encode("utf-8")
            modes[_KILL_HOOK_GUEST_PATH] = 0o755
        if install_trial_dropins:
            for unit, cmd in (
                ("silvasonic-slot-guard.service", "guard"),
                ("silvasonic-slot-confirm.service", "confirm"),
            ):
                files[f"/etc/systemd/system/{unit}.d/99-test-kill-hook.conf"] = (
                    "[Service]\n"
                    "StandardOutput=journal+console\n"
                    "ExecStart=\n"
                    f"ExecStart=/usr/bin/python3 -I -B {_KILL_HOOK_GUEST_PATH} "
                    f"--command {cmd} --arm-file {KILL_HOOK_ARM_FILE}\n"
                ).encode()
                modes[f"/etc/systemd/system/{unit}.d/99-test-kill-hook.conf"] = 0o644
        inject_root_files(disk, "root-b", files=files, modes=modes)
    return disk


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
        files={unit_path: render_slow_data_check_unit(delay_s).encode("utf-8")},
        modes={unit_path: 0o644},
        symlinks=[
            ("/etc/systemd/system/data.mount.requires/vm-slow-data-check.service", unit_path)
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


def _scale_deadline_and_confirm(disk: Path, partition: str, *, timeout_s: int) -> None:
    inject_root_files(
        disk,
        partition,
        files={
            "/etc/systemd/system/silvasonic-slot-deadline.timer.d/99-scale.conf": (
                f"[Timer]\nOnActiveSec=\nOnActiveSec={int(timeout_s)}s\n"
            ).encode(),
            "/etc/systemd/system/silvasonic-slot-confirm.service.d/99-scale.conf": (
                f"[Service]\nEnvironment=SILVASONIC_SLOT_CONFIRM_TIMEOUT_S={int(timeout_s)}\n"
            ).encode(),
        },
    )


# ── Case 4 (R1, R8) ──────────────────────────────────────────────────────────


@pytest.mark.timeout(1200)
def test_case_04a_power_cut_install_steps_2_3_and_control(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, part 1): power cut at every write of steps 2-3 + step-2-skipped control."""
    ckpt_a = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c4a-ckpt-a.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=False,
        install_kill_hook_script=True,
        case_name="case04a-ckpt-a",
    )

    for pt in CASE4_STEPS_2_3_POINTS:
        exp = expected_case4_cut_outcome(pt)
        tag = pt.replace(".", "-")
        disk = create_case_disk(ckpt_a, tmp_path / f"c4a-{tag}.raw", writable_raw=True)
        vm = open_rehearsal_vm(disk, case_name=f"case04a-{tag}", disk_cache="none")
        vm.start(boot_timeout=180.0, wait_systemd=True)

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

        # Half-written or unwritten slot MUST be refused by activate.
        r_act = vm.slot_cmd("activate", json_output=True)
        assert r_act.returncode == 3, (pt, r_act.stdout, r_act.stderr)
        assert "slot_not_written" in r_act.stderr, (pt, r_act.stderr)

        vm.wait_for_recorder_segment_after_boot(timeout=120.0)

        # Second try of interrupted install succeeds cleanly.
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.shutdown(timeout=60.0)
        vm.close()

    # Control: step 2 state write skipped while overwriting a previously written slot B ->
    # power cut leaves root-b half-written (hash mismatch) while activate STILL arms it!
    ckpt_b = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c4a-ckpt-b-ctrl.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        install_kill_hook_script=True,
        case_name="case04a-ckpt-b-ctrl",
    )
    vm_ctrl = open_rehearsal_vm(ckpt_b, case_name="case04a-ctrl-skip-step2", disk_cache="none")
    vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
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
    st_ctrl = vm_ctrl.slot_status()
    assert st_ctrl["slots"]["b"]["status"] == "written", st_ctrl
    # Verify root-b genuinely no longer matches its recorded root_sha256.
    verify_py = (
        "import hashlib, json; from pathlib import Path\n"
        "st = json.loads(Path('/data/update/state.json').read_text())\n"
        "sz = st['slots']['b']['root_size_bytes']\n"
        "exp = st['slots']['b']['root_sha256']\n"
        "h = hashlib.sha256()\n"
        "with open('/dev/disk/by-partlabel/root-b', 'rb') as fh:\n"
        "    rem = sz\n"
        "    while rem > 0:\n"
        "        chunk = fh.read(min(1048576, rem))\n"
        "        if not chunk:\n"
        "            break\n"
        "        h.update(chunk)\n"
        "        rem -= len(chunk)\n"
        "print(json.dumps({'match': h.hexdigest() == exp}))\n"
    )
    hash_doc = json.loads(vm_ctrl.exec(["python3", "-I", "-B", "-c", verify_py], check=True).stdout)
    assert hash_doc["match"] is False, "control expected root-b to be half-written"

    # Without step 2's 'writing' marker, activate DOES arm the half-written slot!
    r_ctrl_act = vm_ctrl.slot_cmd("activate", timeout=180.0)
    assert r_ctrl_act.returncode == 0, (r_ctrl_act.stdout, r_ctrl_act.stderr)
    assert vm_ctrl.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"
    plan_armed_half = vm_ctrl.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_armed_half.partition_index, plan_armed_half.tryboot) == (4, True), plan_armed_half
    vm_ctrl.power_cut()
    vm_ctrl.close()


@pytest.mark.timeout(1200)
def test_case_04b_power_cut_install_steps_4_5(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, part 2): power cut at every write of steps 4-5, recovery, and retry."""
    ckpt_a = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c4b-ckpt-a.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=False,
        install_kill_hook_script=True,
        case_name="case04b-ckpt-a",
    )

    for pt in CASE4_STEPS_4_5_POINTS:
        exp = expected_case4_cut_outcome(pt)
        tag = pt.replace(".", "-")
        disk = create_case_disk(ckpt_a, tmp_path / f"c4b-{tag}.raw", writable_raw=True)
        vm = open_rehearsal_vm(disk, case_name=f"case04b-{tag}", disk_cache="none")
        vm.start(boot_timeout=180.0, wait_systemd=True)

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
        assert st["confirmed_slot"] == "a", (pt, st)
        assert st["slots"]["b"]["status"] == exp.expected_slot_b_status, (pt, st)

        if exp.expected_slot_b_status == "writing":
            r_act = vm.slot_cmd("activate", json_output=True)
            assert r_act.returncode == 3 and "slot_not_written" in r_act.stderr, (pt, r_act.stderr)
        else:
            # Step 5 completed state='written'; guard finalized any pending 'installed' audit log.
            installed_entries = [
                e
                for e in _read_update_log(vm)
                if e.get("result") == "installed" and e.get("to_slot") == "b"
            ]
            assert len(installed_entries) == 1, (pt, installed_entries)

        vm.wait_for_recorder_segment_after_boot(timeout=120.0)

        # Second try of interrupted install succeeds cleanly.
        vm.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
        assert vm.slot_status()["slots"]["b"]["status"] == "written", pt
        vm.shutdown(timeout=60.0)
        vm.close()


@pytest.mark.timeout(1500)
def test_case_04c_power_cut_steps_6_to_10(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 4 (R1, part 3): power cut at steps 6, 7, 8, 9, and 10, recovery, and retry."""
    ckpt_b = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c4c-ckpt-b.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        seed_set_asides=True,
        install_kill_hook_script=True,
        install_trial_dropins=True,
        case_name="case04c-ckpt-b",
    )

    for pt in CASE4_STEPS_6_TO_10_POINTS:
        exp = expected_case4_cut_outcome(pt)
        tag = pt.replace(".", "-")
        disk = create_case_disk(ckpt_b, tmp_path / f"c4c-{tag}.raw", writable_raw=True)
        vm = open_rehearsal_vm(disk, case_name=f"case04c-{tag}", disk_cache="none")
        vm.start(boot_timeout=180.0, wait_systemd=True)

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
            exit_rec, _ = vm.power_cut_on_serial_pattern(
                r"Linux version|systemd\[1\]", timeout=90.0
            )
            assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)
        else:
            # Steps 8-10: arm trial-only guard/confirm kill hook via /data/update/.vm-kill-point.
            vm.vm.write_file(KILL_HOOK_ARM_FILE, f"{pt}\n", mode=0o600)
            vm.exec(["sync"], check=True)
            _activate_and_wait_reset(vm)
            plan_t = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
            assert (plan_t.partition_index, plan_t.tryboot) == (4, True), plan_t
            exit_rec, _ = vm.power_cut_on_serial_pattern(
                rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(pt)}", timeout=240.0
            )
            assert exit_rec.exit_kind == "power_cut", (pt, exit_rec)

        # Boot after power cut and verify exact ADR-0044 §5.4 post-cut slot & state.
        expected_part = 4 if exp.expected_boot_slot == "b" else 3
        plan_after = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_after.partition_index, plan_after.tryboot) == (expected_part, False), (
            pt,
            plan_after,
        )
        st_after = vm.slot_status()
        assert st_after["confirmed_slot"] == exp.expected_confirmed_slot, (pt, st_after)
        assert st_after["autoboot_default_slot"] == exp.expected_confirmed_slot, (pt, st_after)
        assert st_after["pending_trial"] is None, (pt, st_after)
        assert st_after["slots"]["b"]["status"] == exp.expected_slot_b_status, (pt, st_after)

        vm.wait_for_recorder_segment_after_boot(timeout=120.0)

        if exp.retry_action == "activate":
            if pt == "step6.after_state_armed":
                assert any(
                    e.get("result") == "trial_never_started" for e in _read_update_log(vm)
                ), pt
            # Disarm kill hook and prove second try of activate converges to confirmed slot B.
            vm.exec(["rm", "-f", KILL_HOOK_ARM_FILE], check=True)
            vm.exec(["sync"], check=True)
            _activate_and_wait_reset(vm)
            plan_retry = vm.start(boot_timeout=180.0, wait_systemd=True)
            assert (plan_retry.partition_index, plan_retry.tryboot) == (4, True), (pt, plan_retry)
            st_ok = vm.wait_for_trial_confirmation(timeout=180.0)
            assert st_ok["confirmed_slot"] == "b", (pt, st_ok)
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        else:
            # Post-commit cut (step 9 after commit / step 10): guard completed step 10 idempotently.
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
            # Re-running confirm on an already-committed plain boot is a clean no-op.
            r_conf = vm.slot_cmd("confirm", json_output=True, check=True)
            assert json.loads(r_conf.stdout).get("result") == "not_a_trial", (pt, r_conf.stdout)
            # Plain reboot stays confirmed on slot B and records.
            vm.exec(["systemctl", "reboot"], check=False)
            assert vm.wait_for_exit(timeout=90.0).exit_kind == "guest_reset"
            plan_stay = vm.start(boot_timeout=180.0, wait_systemd=True)
            assert (plan_stay.partition_index, plan_stay.tryboot) == (4, False), (pt, plan_stay)
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)

        vm.shutdown(timeout=60.0)
        vm.close()


# ── Case 5 (R2, R8) ──────────────────────────────────────────────────────────


@pytest.mark.timeout(720)
def test_case_05a_adr0056_target_and_failed_migration(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 5 (R2, part 1): trial never reaches target; acceptance fails after migration."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c5a-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_schema,
        install_slot_b=True,
        continuity_tag="case5a",
        case_name="case05a-ckpt",
    )
    base_schema = slot_rehearsal.image_a.schema_head
    new_schema = slot_rehearsal.image_b_schema.schema_head
    assert new_schema > base_schema

    # 5a-1: Trial never reaches its target (migrate fails before running -> no migration ran).
    disk_notgt = create_case_disk(ckpt, tmp_path / "c5a-never-target.raw", writable_raw=True)
    inject_root_files(
        disk_notgt,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-database-migrate.service.d/99-fail.conf": (
                b"[Service]\nExecStartPre=/bin/false\n"
            )
        },
    )
    vm1 = open_rehearsal_vm(disk_notgt, case_name="case05a-never-target")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    sid_before = _read_db_info(vm1)["station_id"]
    _activate_and_wait_reset(vm1)

    plan_t1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_t1.partition_index, plan_t1.tryboot) == (4, True)
    assert vm1.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    plan_a1 = vm1.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a1.partition_index, plan_a1.tryboot) == (3, False)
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
    vm1.shutdown(timeout=60.0)
    vm1.close()

    # 5a-2: Trial migrates to N+1, acceptance fails (API dead) -> backup restored + 1 set-aside.
    disk_fail = create_case_disk(ckpt, tmp_path / "c5a-fail-after-mig.raw", writable_raw=True)
    inject_root_files(
        disk_fail,
        "root-b",
        files={"/etc/systemd/system/silvasonic-api.service.d/99-fail.conf": _FAIL_API_DROPIN},
    )
    vm2 = open_rehearsal_vm(disk_fail, case_name="case05a-fail-after-mig")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm2)

    plan_t2 = vm2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_t2.partition_index, plan_t2.tryboot) == (4, True)
    assert vm2.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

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
    vm2.shutdown(timeout=60.0)
    vm2.close()


@pytest.mark.timeout(1080)
def test_case_05b_adr0056_mid_migration_cut_missing_backup_and_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 5 (R2, part 2): mid-migration power cuts, missing backup, and both controls."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c5b-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_schema,
        install_slot_b=True,
        continuity_tag="case5b",
        install_kill_hook_script=True,
        case_name="case05b-ckpt",
    )
    base_schema = slot_rehearsal.image_a.schema_head
    new_schema = slot_rehearsal.image_b_schema.schema_head

    # 5b-1: Power cut during migration (before commit at intent, and after commit before applied).
    for stage in ("journal.intent.after_write", "migrate.after_commit"):
        tag = stage.replace(".", "-")
        disk_cut = create_case_disk(ckpt, tmp_path / f"c5b-cut-{tag}.raw", writable_raw=True)
        venv_py = "/opt/silvasonic/current/venv/bin/python"
        inject_root_files(
            disk_cut,
            "root-b",
            files={
                "/etc/systemd/system/silvasonic-database-migrate.service.d/99-cut.conf": (
                    "[Service]\n"
                    "StandardOutput=journal+console\n"
                    "ExecStart=\n"
                    f"ExecStart={venv_py} -I -B {_KILL_HOOK_GUEST_PATH} "
                    f"--command migrate --database {_STATION_DB} --point {stage}\n"
                ).encode()
            },
        )
        vm_cut = open_rehearsal_vm(disk_cut, case_name=f"case05b-cut-{tag}", disk_cache="none")
        vm_cut.start(boot_timeout=180.0, wait_systemd=True)
        _activate_and_wait_reset(vm_cut)

        plan_t = vm_cut.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_t.partition_index, plan_t.tryboot) == (4, True)
        exit_cut, _ = vm_cut.power_cut_on_serial_pattern(
            rf"{KILL_HOOK_MARKER_PREFIX} {re.escape(stage)}", timeout=180.0
        )
        assert exit_cut.exit_kind == "power_cut", (stage, exit_cut)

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
        vm_cut.shutdown(timeout=60.0)
        vm_cut.close()

    # 5b-2: Missing backup -> recover exits 14 with reason, DB clients down, Recorder records.
    disk_nobak = create_case_disk(ckpt, tmp_path / "c5b-missing-backup.raw", writable_raw=True)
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
    vm_nb = open_rehearsal_vm(disk_nobak, case_name="case05b-missing-backup")
    vm_nb.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm_nb)
    vm_nb.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert vm_nb.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    plan_nb = vm_nb.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_nb.partition_index, plan_nb.tryboot) == (3, False)
    vm_nb.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    vm_nb.wait_for_recorder_segment_after_boot(timeout=120.0)
    nb_report = {
        "booted_slot": vm_nb.slot_status()["booted_slot"],
        "db_user_version": _read_db_info(vm_nb)["user_version"],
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
    vm_nb.shutdown(timeout=60.0)
    vm_nb.close()

    # Control 5-ctrl-1: recover unit taken out -> DB stays at N+1, migrate exits 4, DB clients down!
    disk_norec = create_case_disk(ckpt, tmp_path / "c5b-ctrl-no-recover.raw", writable_raw=True)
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
    vm_nr = open_rehearsal_vm(disk_norec, case_name="case05b-ctrl-no-recover")
    vm_nr.start(boot_timeout=180.0, wait_systemd=True)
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
    vm_nr.shutdown(timeout=60.0)
    vm_nr.close()

    # Control 5-ctrl-2: journal write taken out (backup still on disk) -> recover refuses (exit 10)!
    disk_nojrn = create_case_disk(ckpt, tmp_path / "c5b-ctrl-no-journal.raw", writable_raw=True)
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
    vm_nj = open_rehearsal_vm(disk_nojrn, case_name="case05b-ctrl-no-journal")
    vm_nj.start(boot_timeout=180.0, wait_systemd=True)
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
    vm_nj.shutdown(timeout=60.0)
    vm_nj.close()


# ── Case 6 (R3, R7, R8) ──────────────────────────────────────────────────────


@pytest.mark.timeout(1200)
def test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, part 1): rows 1, 2, 3, 4, 6, 7 of ADR-0044 §5.5 + watchdog-removed control."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c6a-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        case_name="case06a-ckpt",
    )

    # Row 1: The kernel hangs -> kernel_watchdog_timeout (15 s) resets -> slot A.
    d_khang = create_case_disk(ckpt, tmp_path / "c6a-kernel-hang.raw", writable_raw=True)
    hang_sh = "/usr/local/lib/silvasonic-vm/vm-hang.sh"
    inject_root_files(
        d_khang,
        "root-b",
        files={hang_sh: b"#!/bin/sh\nwhile :; do sleep 60; done\n"},
        modes={hang_sh: 0o755},
    )
    vm1 = open_rehearsal_vm(d_khang, case_name="case06a-kernel-hang")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm1)
    # Inject after activate so boot-b hash check during step 6 passes on the real image.
    mutate_boot_cmdline(
        d_khang,
        "boot-b",
        "cmdline-b.txt",
        remove_tokens=("watchdog.open_timeout=120", "panic=10"),
        append_tokens=(f"init={hang_sh}",),
    )
    p1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p1.partition_index, p1.tryboot) == (4, True)
    ex1 = vm1.wait_for_exit(timeout=60.0)
    assert ex1.exit_kind == "watchdog_open_timeout", ex1
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.shutdown(timeout=60.0)
    vm1.close()

    # Row 2: The root never appears (no panic=) -> watchdog.open_timeout (120+15 s) -> slot A.
    d_noroot = create_case_disk(ckpt, tmp_path / "c6a-no-root.raw", writable_raw=True)
    vm2 = open_rehearsal_vm(d_noroot, case_name="case06a-no-root")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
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
    vm2.shutdown(timeout=60.0)
    vm2.close()

    # Row 3: The kernel panics -> panic=10 reboots via guest_reset -> slot A.
    d_panic = create_case_disk(ckpt, tmp_path / "c6a-panic.raw", writable_raw=True)
    inject_root_files(
        d_panic,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
    )
    vm3 = open_rehearsal_vm(d_panic, case_name="case06a-panic")
    vm3.start(boot_timeout=180.0, wait_systemd=True)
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
    vm3.shutdown(timeout=60.0)
    vm3.close()

    # Row 4: The migration fails -> check 2 ends trial immediately -> slot A.
    d_mig = create_case_disk(ckpt, tmp_path / "c6a-mig-fail.raw", writable_raw=True)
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
    vm4.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm4)
    p4 = vm4.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p4.partition_index, p4.tryboot) == (4, True)
    assert vm4.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"
    assert vm4.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm4.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm4.shutdown(timeout=60.0)
    vm4.close()

    # Row 6: The power is cut -> firmware clears tryboot flag -> slot A.
    d_pwr = create_case_disk(ckpt, tmp_path / "c6a-power-cut.raw", writable_raw=True)
    inject_root_files(
        d_pwr,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
    )
    vm6 = open_rehearsal_vm(d_pwr, case_name="case06a-power-cut", disk_cache="none")
    vm6.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm6)
    p6 = vm6.start(boot_timeout=180.0, wait_systemd=False)
    assert (p6.partition_index, p6.tryboot) == (4, True)
    assert vm6.power_cut().exit_kind == "power_cut"
    assert vm6.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm6.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm6.shutdown(timeout=60.0)
    vm6.close()

    # Row 7: User space hangs -> systemd RuntimeWatchdogSec=60s resets via i6300esb -> slot A.
    d_uhang = create_case_disk(ckpt, tmp_path / "c6a-userspace-hang.raw", writable_raw=True)
    inject_root_files(
        d_uhang,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
    )
    vm7 = open_rehearsal_vm(d_uhang, case_name="case06a-userspace-hang")
    vm7.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm7)
    p7 = vm7.start(boot_timeout=180.0, wait_systemd=False)
    assert (p7.partition_index, p7.tryboot) == (4, True)
    wd_usec = vm7.exec(
        ["systemctl", "show", "--property=RuntimeWatchdogUSec", "--value"], check=True
    ).stdout.strip()
    assert wd_usec in ("1min", "60s"), wd_usec
    assert "active" in vm7.exec(["cat", "/sys/class/watchdog/watchdog0/state"], check=True).stdout
    vm7.exec(["sh", "-c", "(sleep 0.2; kill -ABRT 1) &"], check=False)
    ex7 = vm7.wait_for_exit(timeout=120.0)
    assert ex7.exit_kind == "watchdog", ex7
    assert vm7.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm7.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm7.shutdown(timeout=60.0)
    vm7.close()

    # Control: watchdog's lines taken out -> hung user space stays up past 75 s until host kills it!
    d_wctrl = create_case_disk(ckpt, tmp_path / "c6a-ctrl-no-watchdog.raw", writable_raw=True)
    inject_root_files(
        d_wctrl,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
        removals=["/etc/systemd/system.conf.d/50-silvasonic-watchdog.conf"],
    )
    vm_wc = open_rehearsal_vm(d_wctrl, case_name="case06a-ctrl-no-wd", watchdog_enabled=False)
    vm_wc.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm_wc)
    mutate_boot_config_txt(d_wctrl, "boot-b", remove_keys=("kernel_watchdog_timeout",))
    mutate_boot_cmdline(
        d_wctrl, "boot-b", "cmdline-b.txt", remove_tokens=("watchdog.open_timeout=120",)
    )
    p_wc = vm_wc.start(boot_timeout=180.0, wait_systemd=False)
    assert (p_wc.partition_index, p_wc.tryboot) == (4, True)
    vm_wc.exec(["sh", "-c", "(sleep 0.2; kill -ABRT 1) &"], check=False)
    with pytest.raises(VmError, match="did not exit"):
        vm_wc.wait_for_exit(timeout=75.0)
    assert vm_wc.vm.is_running is True
    vm_wc.power_cut()
    assert vm_wc.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm_wc.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_wc.shutdown(timeout=60.0)
    vm_wc.close()


@pytest.mark.timeout(900)
def test_case_06b_silent_recorder_and_timer_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, part 2): row 5 (silent Recorder, 120 s) + deadline & both-timers controls."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c6b-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        case_name="case06b-ckpt",
    )

    # Row 5: A Recorder is silent -> Check 1 ends trial at 120 s -> slot A.
    d_sil = create_case_disk(ckpt, tmp_path / "c6b-silent-rec.raw", writable_raw=True)
    inject_root_files(
        d_sil,
        "root-b",
        files={_SILENT_REC_PATH: _SILENT_RECORDER_DROPIN},
    )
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

    # Control: deadline timer taken out -> activate refuses; when injected post-arm, trial stays
    # up past scaled deadline until the outer timer (scaled to 55 s) ends it!
    d_nodl = create_case_disk(ckpt, tmp_path / "c6b-ctrl-no-deadline.raw", writable_raw=True)
    inject_root_files(
        d_nodl,
        "root-b",
        symlinks=[("/etc/systemd/system/silvasonic-slot-deadline.timer", "/dev/null")],
    )
    vm_ref = open_rehearsal_vm(d_nodl, case_name="case06b-ctrl-refuse-nodl")
    vm_ref.start(boot_timeout=180.0, wait_systemd=True)
    r_ref = vm_ref.slot_cmd("activate", json_output=True)
    assert r_ref.returncode == 3 and "target_units_invalid" in r_ref.stderr, r_ref.stderr
    vm_ref.shutdown(timeout=60.0)
    vm_ref.close()

    d_nodl2 = create_case_disk(ckpt, tmp_path / "c6b-ctrl-no-deadline-live.raw", writable_raw=True)
    vm2 = open_rehearsal_vm(d_nodl2, case_name="case06b-ctrl-no-deadline-live")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm2)
    inject_root_files(
        d_nodl2,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
        symlinks=[("/etc/systemd/system/silvasonic-slot-deadline.timer", "/dev/null")],
    )
    _scale_outer_timer(d_nodl2, "root-b", on_boot_s=55)
    p2 = vm2.start(boot_timeout=180.0, wait_systemd=False)
    assert (p2.partition_index, p2.tryboot) == (4, True)
    assert _unit_prop(vm2, "silvasonic-slot-deadline.timer", "LoadState") == "masked"
    ex2 = vm2.wait_for_exit(timeout=120.0)
    assert ex2.exit_kind == "guest_reset", ex2
    assert 45.0 <= ex2.elapsed_s <= 105.0, ex2
    assert vm2.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm2.shutdown(timeout=60.0)
    vm2.close()

    # Control: both timers taken out -> trial stays up unconfirmed until host kills it!
    d_notim = create_case_disk(ckpt, tmp_path / "c6b-ctrl-no-timers.raw", writable_raw=True)
    vm3 = open_rehearsal_vm(d_notim, case_name="case06b-ctrl-no-timers")
    vm3.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm3)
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
    with pytest.raises(VmError, match="did not exit"):
        vm3.wait_for_exit(timeout=65.0)
    assert vm3.vm.is_running is True
    st3 = vm3.slot_status()
    assert st3["is_trial"] is True and st3["autoboot_default_slot"] == "a", st3
    vm3.power_cut()
    assert vm3.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm3.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm3.shutdown(timeout=60.0)
    vm3.close()


@pytest.mark.timeout(1080)
def test_case_06c_real_600s_deadline_timer(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 6 (R3, R7): the single unscaled real 600 s deadline timer proof."""
    disk = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c6c-real-600s.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        case_name="case06c-ckpt",
    )
    # Hold confirm indefinitely while leaving silvasonic-slot-deadline.timer UNTOUCHED at 600 s!
    inject_root_files(
        disk,
        "root-b",
        files={_HOLD_CONFIRM_PATH: _HOLD_CONFIRM_DROPIN},
    )
    vm = open_rehearsal_vm(disk, case_name="case06c-real-600s")
    vm.start(boot_timeout=180.0, wait_systemd=True)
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
    vm.shutdown(timeout=60.0)
    vm.close()


# ── Case 10 + R6 F4 (R4, R6, R8) ─────────────────────────────────────────────


@pytest.mark.timeout(1080)
def test_case_10a_late_mount_fstab_order_and_f4_measurement(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 10 (R4, part 1) + R6 F4: fstab unit graph, late data > 2nd limit, F4 measurement."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c10a-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        case_name="case10a-ckpt",
    )

    # 10a-1 & 10a-2: fstab-generated units via systemctl show + late data check (65 s > 45 s limit).
    d_late = create_case_disk(ckpt, tmp_path / "c10a-late.raw", writable_raw=True)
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

    data_ready_us = int(_unit_prop(vm, "data.mount", "ActiveEnterTimestampMonotonic") or "0")
    data_ready_s = data_ready_us / 1_000_000.0
    assert data_ready_s >= 60.0, f"expected slow data.mount >= 60 s, got {data_ready_s:.2f}s"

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
    unit_times: dict[str, float | None] = {}
    for unit in ordered_units:
        t_j = parse_journal_unit_first_monotonic_s(journal_json, unit)
        if t_j is None:
            raw_us = int(_unit_prop(vm, unit, "ExecMainStartTimestampMonotonic") or "0")
            t_j = raw_us / 1_000_000.0 if raw_us > 0 else None
        unit_times[unit] = t_j
    assert (
        evaluate_case10_late_mount_order(
            data_mount_ready_s=data_ready_s,
            unit_start_times_s=unit_times,
            required_units=ordered_units,
        )
        == []
    ), (data_ready_s, unit_times)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    vm.close()

    # 10a-3 (R6, Finding F4): slow data (60 s) + silent Recorder under REAL 120 s / 600 s limits.
    slow_delay_s = 60
    d_f4 = create_case_disk(ckpt, tmp_path / "c10a-f4.raw", writable_raw=True)
    _inject_slow_data_check(d_f4, "root-b", delay_s=slow_delay_s)
    inject_root_files(
        d_f4,
        "root-b",
        files={_SILENT_REC_PATH: _SILENT_RECORDER_DROPIN},
    )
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

    def _mono_for(unit: str, *, last: bool = False) -> float:
        vals: list[float] = []
        for raw in prev_journal.splitlines():
            if not raw.strip():
                continue
            doc = json.loads(raw)
            if (doc.get("_SYSTEMD_UNIT") or doc.get("UNIT")) == unit:
                m = doc.get("__MONOTONIC_TIMESTAMP")
                if m is not None and str(m).isdigit():
                    vals.append(int(str(m)) / 1_000_000.0)
        return (vals[-1] if last else vals[0]) if vals else 0.0

    t_data = _mono_for("data.mount", last=True) or float(slow_delay_s)
    t_lfs = _mono_for("local-fs.target", last=False) or t_data
    t_conf_start = _mono_for("silvasonic-slot-confirm.service", last=False) or t_lfs
    t_fb = _mono_for("silvasonic-slot-confirm.service", last=True) or ex_f4.elapsed_s

    f4 = F4Measurement(
        slow_data_delay_s=float(slow_delay_s),
        data_mount_ready_s=t_data,
        local_fs_ready_s=t_lfs,
        confirm_start_s=t_conf_start,
        fallback_monotonic_s=t_fb,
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


@pytest.mark.timeout(1200)
def test_case_10b_never_ending_check_no_mount_and_four_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 10 (R4, part 2) & Case 6 rows 9-10: never-ending check, no data, and 4 controls."""
    ckpt = _build_staged_checkpoint(
        slot_rehearsal,
        open_rehearsal_vm,
        tmp_path / "c10b-ckpt.raw",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        case_name="case10b-ckpt",
    )

    # 10b-1 (Case 6 row 9): check of data never ends -> scaled outer timer (45 s) ends trial -> A.
    d_never = create_case_disk(ckpt, tmp_path / "c10b-never.raw", writable_raw=True)
    _inject_slow_data_check(d_never, "root-b", delay_s=3600)
    _scale_outer_timer(d_never, "root-b", on_boot_s=45)
    vm1 = open_rehearsal_vm(d_never, case_name="case10b-never")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    _activate_and_wait_reset(vm1)
    p1 = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (p1.partition_index, p1.tryboot) == (4, True)
    ex1 = vm1.wait_for_exit(timeout=120.0)
    assert ex1.exit_kind == "guest_reset", ex1
    assert 35.0 <= ex1.elapsed_s <= 95.0, ex1
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.shutdown(timeout=60.0)
    vm1.close()

    # 10b-2 (Case 6 row 10): data does not mount (plain boot goes on + nothing recorded/written;
    # trial ends in old slot after 30 s device timeout).
    d_nodata = create_case_disk(ckpt, tmp_path / "c10b-no-data.raw", writable_raw=True)
    obs_unit = "/etc/systemd/system/vm-no-data-observer.service"
    inject_root_files(
        d_nodata,
        "root-a",
        files={obs_unit: render_no_data_observer_unit().encode("utf-8")},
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

    # Control 10-ctrl-1: RequiresMountsFor= taken out of caddy.service -> starts even without /data!
    d_c1 = create_case_disk(ckpt, tmp_path / "c10b-ctrl-reqmounts.raw", writable_raw=True)
    inject_root_files(
        d_c1,
        "root-a",
        files={obs_unit: render_no_data_observer_unit().encode("utf-8")},
        symlinks=[
            ("/etc/systemd/system/multi-user.target.wants/vm-no-data-observer.service", obs_unit)
        ],
        removals=[
            "/etc/systemd/system/caddy.service.d/10-silvasonic-mounts.conf",
            "/etc/systemd/system/caddy.service.d/silvasonic.conf",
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

    # Control 10-ctrl-2: nofail taken out of /var/lib/caddy bind -> boot ends in emergency shell!
    d_c2 = create_case_disk(ckpt, tmp_path / "c10b-ctrl-nofail.raw", writable_raw=True)
    mutate_root_fstab_option(d_c2, "root-a", "/var/lib/caddy", remove_options=("nofail",))
    mutate_gpt_partition_label(d_c2, 2, "data-missing")
    vm_c2 = open_rehearsal_vm(d_c2, case_name="case10b-ctrl-nofail")
    vm_c2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    vm_c2.wait_for_serial_pattern(
        r"emergency mode|emergency\.target|emergency\.service|Cannot open access to console",
        timeout=120.0,
    )
    vm_c2.power_cut()
    vm_c2.close()

    # Control 10-ctrl-3: x-systemd.before= taken out -> fstab ordering fails & ssh starts early!
    d_c3 = create_case_disk(ckpt, tmp_path / "c10b-ctrl-before.raw", writable_raw=True)
    mutate_root_fstab_option(
        d_c3, "root-a", "/data", remove_options=("x-systemd.before=local-fs.target",)
    )
    ctrl3_py = (
        "import json, subprocess; "
        "sh = lambda u, p: subprocess.run(['systemctl', 'show', u, f'--property={p}', '--value'], "
        "capture_output=True, text=True).stdout.strip(); "
        "j = subprocess.run(['journalctl', '-b', '-u', 'ssh.service', '--no-pager', '-o', 'cat'], "
        "capture_output=True, text=True).stdout; "
        "print('CASE10_CTRL3_SSH_REPORT ' + json.dumps({"
        "'data_before': sh('data.mount', 'Before'), "
        "'data_ready_us': int(sh('data.mount', 'ActiveEnterTimestampMonotonic') or '0'), "
        "'ssh_start_us': int(sh('ssh.service', 'ExecMainStartTimestampMonotonic') or '0'), "
        "'ssh_state': sh('ssh.service', 'ActiveState'), "
        "'ssh_journal': j[-2000:]}))"
    )
    ctrl3_unit = "/etc/systemd/system/vm-ctrl3-observer.service"
    inject_root_files(
        d_c3,
        "root-a",
        files={
            ctrl3_unit: (
                "[Unit]\n"
                "Description=Test-only observer for Case 10 control 3\n"
                "After=data.mount multi-user.target\n\n"
                "[Service]\n"
                "Type=oneshot\n"
                "StandardOutput=journal+console\n"
                f'ExecStart=/usr/bin/python3 -I -B -c "{ctrl3_py}"\n\n'
                "[Install]\n"
                "WantedBy=multi-user.target\n"
            ).encode()
        },
        symlinks=[
            ("/etc/systemd/system/multi-user.target.wants/vm-ctrl3-observer.service", ctrl3_unit)
        ],
        removals=["/etc/systemd/system/ssh.service.d/10-silvasonic-mounts.conf"],
    )
    _inject_slow_data_check(d_c3, "root-a", delay_s=25)
    vm_c3 = open_rehearsal_vm(d_c3, case_name="case10b-ctrl-before")
    vm_c3.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    c3_line = vm_c3.wait_for_serial_pattern(r"CASE10_CTRL3_SSH_REPORT ", timeout=120.0)
    c3_doc = json.loads(c3_line.split("CASE10_CTRL3_SSH_REPORT ", 1)[1])
    assert "local-fs.target" not in c3_doc["data_before"].split(), c3_doc
    assert (
        c3_doc["ssh_start_us"] < c3_doc["data_ready_us"]
        or "Could not load host key" in c3_doc["ssh_journal"]
        or c3_doc["ssh_state"] == "failed"
    ), c3_doc
    vm_c3.power_cut()
    vm_c3.close()

    # Control 10-ctrl-4: outer timer given DefaultDependencies=yes, then ONLY its service -> hangs!
    for unit_name, tag in (
        ("silvasonic-slot-outer-deadline.timer", "outer-timer-dd"),
        ("silvasonic-slot-outer-deadline.service", "outer-svc-dd"),
    ):
        d_c4_ref = create_case_disk(ckpt, tmp_path / f"c10b-{tag}-ref.raw", writable_raw=True)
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
        vm_r4.shutdown(timeout=60.0)
        vm_r4.close()

        d_c4 = create_case_disk(ckpt, tmp_path / f"c10b-{tag}-live.raw", writable_raw=True)
        vm_c4 = open_rehearsal_vm(d_c4, case_name=f"case10b-{tag}-live")
        vm_c4.start(boot_timeout=180.0, wait_systemd=True)
        _activate_and_wait_reset(vm_c4)
        _inject_slow_data_check(d_c4, "root-b", delay_s=3600)
        _scale_outer_timer(d_c4, "root-b", on_boot_s=30)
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
        with pytest.raises(VmError, match="did not exit"):
            vm_c4.wait_for_exit(timeout=55.0)
        assert vm_c4.vm.is_running is True
        vm_c4.power_cut()
        assert vm_c4.start(boot_timeout=180.0, wait_systemd=True).partition_index == 3
        vm_c4.wait_for_recorder_segment_after_boot(timeout=120.0)
        vm_c4.shutdown(timeout=60.0)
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


@pytest.mark.timeout(900)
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

    # Print all ten measurements, median, and maximum (R5).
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
