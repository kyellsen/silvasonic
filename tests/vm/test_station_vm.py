"""Station VM tests: Debian 13 under QEMU with virtual USB mic and A/B slot rig.

Covers ROADMAP Stage 2b (3), ADR-0056 §6.1 (tier "VM" and "slot"), and §6.3:
- R2: Virtual USB microphone (a user-space USB device on ``vhci_hcd``, mono,
  16-bit S16_LE, 384 kHz, matching ``config/profiles/ultramic_384_evo.yml``)
  started through the product's own ``90-silvasonic-recorder.rules``,
  ``silvasonic-recorder udev-identify``, and Controller enrollment, while a known
  4000 Hz sine tone it carries is decoded from real FLAC segments.
- R3(a): Install from Stage 2 bundle onto blank Debian 13 image, Recorder
  started by udev and configured by the Controller, FLAC segments written with
  verified signal.
- R3(b): Virtual USB microphone hot-unplugged and re-plugged while
  recording.
- R3(c): Power cuts (QEMU ``SIGKILL`` with ``cache=none``) mid-segment, during
  a schema migration, and between migration and switch.
- R3(d): Recorder time from kernel start to recording over ten boots, saved to
  JSON as the baseline ADR-0056 P3 compares with.
- The old GRUB attempt-counter slot rig case was retired in AB3b (ADR-0044 §5.7):
  ``tests/vm/test_slot_rehearsal.py::test_case_03_signed_local_update_and_schema_migration``
  and ``test_case_02_persistence_across_slot_switch`` prove A/B slot switching,
  shared data persistence, confirmation, and unconfirmed fallback on the real
  read-only image and switcher.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box.box import ASSETS_DIR as BOX_ASSETS_DIR
from silvasonic.test_utils.station_box.box import reap_process
from silvasonic.test_utils.station_vm import (
    DEFAULT_SIGNAL_AMPLITUDE,
    DEFAULT_SIGNAL_FREQ_HZ,
    DEFAULT_USB_MIC,
    VIRTUAL_USB_SOUND_DRIVER,
    VM_BASELINE_OUT_ENV,
    StationVm,
    UsbMicSpec,
    VmBundleSet,
    VmError,
    build_baseline,
    save_baseline,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"
_MIGRATION_JOURNAL = "/var/lib/silvasonic/database/migration-journal.json"
# Not below /run: Debian mounts it noexec, and a hook there is passed over without a word.
_VM_HOOK_DIR = "/usr/local/lib/silvasonic-vm/hooks"
_VM_HOOK_PATH = f"{_VM_HOOK_DIR}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


#: How long the background installer may take to reach its migration. Unpacking a release syncs
#: every file, about three minutes on a ``cache=none`` disk; an installer that ends is seen at once.
_INSTALL_TIMEOUT_S = 600.0


def _bootstrap_station_vm(
    vm: StationVm,
    bundles: VmBundleSet,
    *,
    with_usb_mic: bool = True,
) -> tuple[str, str, UsbMicSpec | None, str]:
    """Install Release A onto a blank VM and optionally attach the virtual USB mic.

    Nothing but ``gateway.env`` is prepared: user, directories and mounts come from the release.
    """
    vm.write_gateway_env()
    tar_a = vm.stage_tarball(bundles.box_bundles.release_a.tarball_path)
    cache = vm.stage_models_cache(bundles.box_bundles.models_cache)

    rc, doc, res = vm.run_installer(["install", "--offline-models", "--models-cache", cache, tar_a])
    if (
        rc != 0
        or doc.get("ok") is not True
        or doc.get("release_id") != bundles.box_bundles.release_a.release_id
    ):
        raise VmError(f"Release A install failed (exit {rc}): {res.stdout}\n{res.stderr}")

    if not with_usb_mic:
        return tar_a, cache, None, DEFAULT_USB_MIC.workspace_name

    mic = vm.configure_virtual_usb_mic(
        DEFAULT_USB_MIC,
        signal_freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
        amplitude=DEFAULT_SIGNAL_AMPLITUDE,
    )
    cfg = vm.wait_for_controller_recorder_config(mic, timeout=60.0)
    workspace_name = str(cfg.get("workspace_name") or mic.workspace_name)
    return tar_a, cache, mic, workspace_name


def _wait_for_segment_count(
    vm: StationVm,
    *,
    min_count: int,
    workspace_name: str = DEFAULT_USB_MIC.workspace_name,
    timeout: float = 120.0,
) -> list[str]:
    """Wait until at least ``min_count`` promoted ``.flac`` raw segments exist."""
    deadline = time.monotonic() + timeout
    segments: list[str] = []
    while time.monotonic() < deadline:
        segments = vm.list_recorded_segments(workspace_name=workspace_name, stream="raw")
        if len(segments) >= min_count:
            return segments
        time.sleep(0.5)
    raise VmError(
        f"expected >= {min_count} promoted segments in {workspace_name} within {timeout}s, "
        f"found {len(segments)}"
    )


def _read_db_health(
    vm: StationVm,
    database: str = _STATION_DB,
    *,
    probe_table: str = "_vm_slow_schema_probe",
) -> dict[str, Any]:
    """Check SQLite integrity, ``user_version``, probe table, and station row as ``silvasonic``."""
    py = (
        "import json, sqlite3\n"
        f"con = sqlite3.connect('file:{database}?mode=ro', uri=True)\n"
        "try:\n"
        "    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        '    q_slow = "SELECT 1 FROM sqlite_master '
        f"WHERE type='table' AND name='{probe_table}'\"\n"
        "    has_slow_probe = con.execute(q_slow).fetchone() is not None\n"
        "    row = con.execute(\"SELECT value FROM settings WHERE section='station'\").fetchone()\n"
        "    station_id = json.loads(row[0]).get('id') if row else None\n"
        "    print(json.dumps({'integrity': integrity, 'user_version': ver, "
        "'has_slow_probe': has_slow_probe, 'station_id': station_id}))\n"
        "finally:\n"
        "    con.close()\n"
    )
    res = vm.exec(
        ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B", "-c", py],
        check=True,
    )
    parsed: dict[str, Any] = json.loads(res.stdout.strip())
    return parsed


def _assert_segments_survived(
    vm: StationVm,
    promoted_before: list[str],
    *,
    workspace_name: str = DEFAULT_USB_MIC.workspace_name,
    wait_for_new: bool = True,
) -> None:
    """Assert every pre-cut promoted FLAC segment survived intact and validates with ``flac -t``."""
    promoted_after = set(vm.list_recorded_segments(workspace_name=workspace_name, stream="raw"))
    missing = set(promoted_before) - promoted_after
    assert missing == set(), f"closed segments lost on power cut: {sorted(missing)}"
    for flac_path in promoted_before:
        vm.exec(["flac", "-t", "-s", flac_path], check=True)
    if wait_for_new:
        _wait_for_segment_count(
            vm,
            min_count=len(promoted_before) + 1,
            workspace_name=workspace_name,
            timeout=120.0,
        )


def _assert_still_running(installer: subprocess.Popen[str]) -> None:
    """Fail at once, with its output, when the background installer has already ended."""
    if installer.poll() is not None:
        out, err = installer.communicate()
        raise VmError(f"installer ended early (exit {installer.returncode}):\n{out}\n{err}")


def _wait_for_migration_intent_in_flight(
    vm: StationVm,
    *,
    installer: subprocess.Popen[str],
    target_version: int,
    base_version: int,
    journal_path: str = _MIGRATION_JOURNAL,
    timeout: float = _INSTALL_TIMEOUT_S,
) -> None:
    """Wait until ``migration-journal.json`` shows an open ``intent`` while DB is still at base."""
    check_py = (
        "import json, sqlite3\n"
        "from pathlib import Path\n"
        f"jp = Path({journal_path!r})\n"
        "if not jp.is_file():\n"
        "    print('WAIT:no-journal')\n"
        "    raise SystemExit(0)\n"
        "doc = json.loads(jp.read_text(encoding='utf-8'))\n"
        "intents = [\n"
        "    e for e in doc.get('entries', [])\n"
        "    if e.get('kind') == 'migration' and e.get('state') == 'intent'\n"
        f"    and e.get('to_version') == {target_version}\n"
        "]\n"
        "if not intents:\n"
        "    print('WAIT:no-intent')\n"
        "    raise SystemExit(0)\n"
        f"con = sqlite3.connect('file:{_STATION_DB}?mode=ro', uri=True)\n"
        "try:\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        "finally:\n"
        "    con.close()\n"
        f"print('READY' if ver == {base_version} else f'COMMITTED:{{ver}}')\n"
    )
    deadline = time.monotonic() + timeout
    last_state = "WAIT:timeout"
    while time.monotonic() < deadline:
        res = vm.exec(["python3", "-I", "-B", "-c", check_py], check=False)
        out = res.stdout.strip()
        if out == "READY":
            return
        if out.startswith("COMMITTED:"):
            raise VmError(
                f"slow migration already committed before power cut ({out}); "
                "increase recursive_steps so the cut lands mid-migration"
            )
        if out:
            last_state = out
        _assert_still_running(installer)
        time.sleep(0.05)
    raise VmError(
        f"migration-journal.json never showed in-flight intent for schema {target_version} "
        f"within {timeout}s (last={last_state})"
    )


def _assert_accepted(vm: StationVm) -> None:
    """Assert ``accept_station.py --skip-recorder`` passes (Recorder & tone checked via R2)."""
    rc, doc, _ = vm.run_accept_station(skip_recorder=True, window_s=5)
    failed = [check for check in doc["checks"] if not check.get("ok")]
    assert rc == 0 and doc.get("ok") is True, json.dumps(failed, indent=1)


#: As a program is found: ``access(2)`` knows a noexec mount, a shell's ``command -v`` does not.
_WHICH_PY = "import shutil, sys; print(shutil.which(sys.argv[1], path=sys.argv[2]))"


def _install_vm_kill_hook(
    vm: StationVm,
    *,
    binary_name: str,
    real_binary: str,
    config: Mapping[str, str],
) -> str:
    """Place ``kill_hook.sh`` (reused from ``station_box``) into the VM and prove it can run."""
    vm.exec(["test", "-x", real_binary], check=True)
    hook_text = (BOX_ASSETS_DIR / "kill_hook.sh").read_text(encoding="utf-8")
    hook_path = f"{_VM_HOOK_DIR}/{binary_name}"
    vm.write_file(hook_path, hook_text, mode=0o755, owner="root:root")
    conf_lines = [f"BOX_HOOK_REAL={shlex.quote(real_binary)}"]
    for key, value in sorted(config.items()):
        conf_lines.append(f"{key}={shlex.quote(value)}")
    vm.write_file(f"{hook_path}.conf", "\n".join(conf_lines) + "\n", mode=0o644, owner="root:root")
    found = vm.exec(
        ["python3", "-I", "-c", _WHICH_PY, binary_name, _VM_HOOK_PATH], check=True
    ).stdout.strip()
    assert found == hook_path, f"{binary_name} resolves to {found!r}, not to the hook"
    return hook_path


def _stage_db_continuity_helper(vm: StationVm) -> str:
    """Copy ``box_db_continuity.py`` into the VM and seed deterministic station rows."""
    dst = "/usr/local/lib/silvasonic-vm/box_db_continuity.py"
    vm.copy_in(BOX_ASSETS_DIR / "box_db_continuity.py", dst, durable=True)
    vm.exec(["chmod", "0644", dst], check=True)
    res = vm.exec(
        [
            "runuser",
            "-u",
            "silvasonic",
            "--",
            "python3",
            "-I",
            "-B",
            dst,
            "seed",
            "--database",
            _STATION_DB,
        ],
        check=True,
    )
    snapshot = "/root/vm-continuity-expected.json"
    vm.write_file(snapshot, res.stdout, mode=0o600, owner="root:root")
    return snapshot


def _verify_db_continuity(vm: StationVm, expected_path: str) -> None:
    """Assert seeded recordings, detections, and settings rows survived intact."""
    vm.exec(
        [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-vm/box_db_continuity.py",
            "verify",
            "--database",
            _STATION_DB,
            "--expected",
            expected_path,
        ],
        check=True,
    )


def test_case_a_fresh_install_udev_recorder_and_known_signal(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R2 & R3(a): install onto blank VM, udev + Controller start Recorder, tone verified."""
    # Without gateway.env the installer refuses in one clear error and creates nothing (F11).
    tar_a = station_vm.stage_tarball(vm_bundles.box_bundles.release_a.tarball_path)
    ref_rc, ref_doc, _ = station_vm.run_installer(["install", "--offline-models", tar_a])
    assert ref_rc == 3, ref_doc
    assert "gateway.env" in str(ref_doc.get("error", "")), ref_doc
    assert station_vm.exec(["id", "silvasonic"], check=False).returncode != 0
    for absent in ("/var/lib/silvasonic", "/opt/silvasonic", "/etc/silvasonic/station.env"):
        station_vm.exec(["test", "!", "-e", absent], check=True)

    _, _, mic, workspace_name = _bootstrap_station_vm(station_vm, vm_bundles, with_usb_mic=True)
    assert mic is not None

    station_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=60.0)
    status = station_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    assert status.get("version") == vm_bundles.box_bundles.release_a.release_id
    for flag in ("-u", "-g"):
        assert station_vm.exec(["id", flag, "silvasonic"], check=True).stdout.strip() == "450"
    station_vm.exec(["test", "!", "-e", "/etc/silvasonic/station.env"], check=True)

    # Verify Controller reconciliation keeps the enrolled microphone's config and recording state.
    time.sleep(5.0)
    station_vm.exec(["test", "-f", mic.config_path], check=True)
    station_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=10.0
    )

    segments = _wait_for_segment_count(
        station_vm, min_count=2, workspace_name=workspace_name, timeout=120.0
    )
    assert len(segments) >= 2
    signal_report = station_vm.verify_recorded_signal(
        segments[-1],
        expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
        expected_sample_rate_hz=mic.sample_rate_hz,
    )
    assert signal_report["ok"] is True, signal_report

    _assert_accepted(station_vm)


def test_case_b_sound_card_hot_unplug_and_replug_while_recording(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(b): unplug virtual USB mic -> standby -> re-plug -> recording again."""
    _, _, mic, workspace_name = _bootstrap_station_vm(station_vm, vm_bundles, with_usb_mic=True)
    assert mic is not None

    station_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=60.0)
    station_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    before_segments = _wait_for_segment_count(
        station_vm, min_count=1, workspace_name=workspace_name, timeout=90.0
    )
    pid_before = int(station_vm.unit_properties(mic.recorder_unit, ["MainPID"])["MainPID"])
    assert pid_before > 0

    # Hot-unplug while actively recording: Recorder must drop to standby (device_missing).
    station_vm.unplug_virtual_usb_mic()
    station_vm.wait_for_recorder_state(
        instance_id=mic.instance_id,
        expected_state="standby",
        expected_reason="device_missing",
        timeout=30.0,
    )

    # Re-plug the virtual USB mic: udev & Controller restore recording and new segments appear.
    station_vm.plug_virtual_usb_mic()
    station_vm.wait_for_controller_recorder_config(mic, timeout=60.0)
    station_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    after_segments = _wait_for_segment_count(
        station_vm,
        min_count=len(before_segments) + 2,
        workspace_name=workspace_name,
        timeout=120.0,
    )
    assert len(after_segments) >= len(before_segments) + 2
    signal_report = station_vm.verify_recorded_signal(
        after_segments[-1],
        expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
        expected_sample_rate_hz=mic.sample_rate_hz,
    )
    assert signal_report["ok"] is True, signal_report


def test_case_c1_power_cut_mid_segment(power_cut_vm: StationVm, vm_bundles: VmBundleSet) -> None:
    """R3(c.1): QEMU SIGKILL (cache=none) mid-segment -> boot recovers, closed segments intact."""
    _, _, mic, workspace_name = _bootstrap_station_vm(power_cut_vm, vm_bundles, with_usb_mic=True)
    assert mic is not None

    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    _wait_for_segment_count(power_cut_vm, min_count=2, workspace_name=workspace_name, timeout=120.0)

    # Confirm an open segment exists inside .buffer/ before cutting power.
    buf_deadline = time.monotonic() + 30.0
    buffer_active = False
    while time.monotonic() < buf_deadline:
        buf_res = power_cut_vm.exec(
            [
                "sh",
                "-eu",
                "-c",
                f"find /var/lib/silvasonic/recorder/{shlex.quote(workspace_name)}/.buffer "
                "-type f -size +0c 2>/dev/null",
            ],
            check=False,
        )
        if buf_res.stdout.strip():
            buffer_active = True
            break
        time.sleep(0.25)
    assert buffer_active, "no open segment observed in .buffer/ before power cut"

    # M3: Snapshot promoted segments immediately before power_cut() so late promotions are checked.
    promoted_before = power_cut_vm.list_recorded_segments(
        workspace_name=workspace_name, stream="raw"
    )
    assert len(promoted_before) >= 2

    # Sudden power cut: kill QEMU with SIGKILL.
    power_cut_vm.power_cut()

    # Cold boot on the same disk overlay.
    power_cut_vm.start_again(boot_timeout=240.0)
    power_cut_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)
    power_cut_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=90.0)
    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )

    _assert_segments_survived(
        power_cut_vm, promoted_before, workspace_name=workspace_name, wait_for_new=True
    )

    db = _read_db_health(power_cut_vm)
    assert db["integrity"] == "ok", db
    assert db["user_version"] == vm_bundles.box_bundles.release_a.min_schema_version
    _assert_accepted(power_cut_vm)


def test_case_c2_power_cut_during_migration(
    power_cut_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(c.2): QEMU SIGKILL (cache=none) during in-flight migration -> boot recovers clean DB."""
    _, cache, mic, workspace_name = _bootstrap_station_vm(
        power_cut_vm, vm_bundles, with_usb_mic=True
    )
    assert mic is not None
    power_cut_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=60.0)
    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    _wait_for_segment_count(power_cut_vm, min_count=1, workspace_name=workspace_name, timeout=90.0)

    tar_slow = power_cut_vm.stage_tarball(
        vm_bundles.release_b_slow_schema.tarball_path, refresh_scripts=False
    )
    expected_snapshot = _stage_db_continuity_helper(power_cut_vm)
    base_version = vm_bundles.box_bundles.release_a.min_schema_version
    target_version = vm_bundles.release_b_slow_schema.min_schema_version

    proc = power_cut_vm.spawn_exec(
        [
            "python3",
            "-I",
            "/root/silvasonic-release/install.py",
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            tar_slow,
        ]
    )
    try:
        # M2: Prove migration-journal.json carries an open 'intent' while DB is still at base.
        _wait_for_migration_intent_in_flight(
            power_cut_vm,
            installer=proc,
            target_version=target_version,
            base_version=base_version,
            journal_path=_MIGRATION_JOURNAL,
        )
        promoted_before = power_cut_vm.list_recorded_segments(
            workspace_name=workspace_name, stream="raw"
        )
        assert len(promoted_before) >= 1
        power_cut_vm.power_cut()
    finally:
        reap_process(proc)

    # Cold boot after mid-migration power cut: every unit + Recorder up, segments & DB intact.
    power_cut_vm.start_again(boot_timeout=240.0)
    power_cut_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)
    power_cut_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=90.0)
    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    _assert_segments_survived(
        power_cut_vm, promoted_before, workspace_name=workspace_name, wait_for_new=True
    )

    db = _read_db_health(power_cut_vm, probe_table="_vm_slow_schema_probe")
    assert db["integrity"] == "ok", db
    assert db["has_slow_probe"] is False, "cut landed after migration committed"
    st_rc, st_doc, _ = power_cut_vm.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == vm_bundles.box_bundles.release_a.release_id
    assert db["user_version"] == base_version
    _verify_db_continuity(power_cut_vm, expected_snapshot)
    _assert_accepted(power_cut_vm)

    # Re-running the interrupted upgrade converges cleanly to schema N+1.
    up_rc, up_doc, up_res = power_cut_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_slow]
    )
    assert up_rc == 0, (
        f"re-run after mid-migration power cut failed: {up_res.stdout}\n{up_res.stderr}"
    )
    assert up_doc.get("release_id") == vm_bundles.release_b_slow_schema.release_id
    db_after = _read_db_health(power_cut_vm)
    assert db_after["user_version"] == target_version
    assert db_after["has_slow_probe"] is True
    _verify_db_continuity(power_cut_vm, expected_snapshot)
    _assert_accepted(power_cut_vm)


def test_case_c3_power_cut_between_migration_and_switch(
    power_cut_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(c.3): QEMU SIGKILL (cache=none) after migration & before switch -> recover restores DB."""
    _, cache, mic, workspace_name = _bootstrap_station_vm(
        power_cut_vm, vm_bundles, with_usb_mic=True
    )
    assert mic is not None
    power_cut_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=60.0)
    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    _wait_for_segment_count(power_cut_vm, min_count=1, workspace_name=workspace_name, timeout=90.0)

    tar_schema = power_cut_vm.stage_tarball(
        vm_bundles.box_bundles.release_b_schema.tarball_path, refresh_scripts=False
    )
    expected_snapshot = _stage_db_continuity_helper(power_cut_vm)

    old_backups = " ".join(
        f"/var/lib/silvasonic/database/silvasonic.db.pre-migration-20260101T00000{idx}Z"
        for idx in (1, 2, 3)
    )
    # The installer's first runuser call after the migration's journal exists is the check of the
    # new schema version, before the switch. An earlier journal would stop it too soon.
    power_cut_vm.exec(["test", "!", "-e", _MIGRATION_JOURNAL], check=True)
    _install_vm_kill_hook(
        power_cut_vm,
        binary_name="runuser",
        real_binary="/usr/sbin/runuser",
        config={
            "BOX_HOOK_TRIGGER_FILE": _MIGRATION_JOURNAL,
            "BOX_HOOK_REFILL": old_backups,
            "BOX_HOOK_READY_FILE": "/run/vm-kill-ready",
        },
    )

    proc = power_cut_vm.spawn_exec(
        [
            "python3",
            "-I",
            "/root/silvasonic-release/install.py",
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            tar_schema,
        ],
        env={"PATH": _VM_HOOK_PATH},
    )
    try:
        deadline = time.monotonic() + _INSTALL_TIMEOUT_S
        ready = False
        while time.monotonic() < deadline:
            chk = power_cut_vm.exec(["test", "-f", "/run/vm-kill-ready"], check=False)
            if chk.returncode == 0:
                ready = True
                break
            _assert_still_running(proc)
            time.sleep(0.2)
        assert ready, "kill hook never reached post-migration pre-switch boundary"
        promoted_before = power_cut_vm.list_recorded_segments(
            workspace_name=workspace_name, stream="raw"
        )
        assert len(promoted_before) >= 1
        power_cut_vm.power_cut()
    finally:
        reap_process(proc)

    # Cold boot: current is still Release A, Recorder & units up, recover unit restored schema-N.
    power_cut_vm.start_again(boot_timeout=240.0)
    power_cut_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)
    power_cut_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=90.0)
    power_cut_vm.wait_for_recorder_state(
        instance_id=mic.instance_id, expected_state="recording", timeout=60.0
    )
    _assert_segments_survived(
        power_cut_vm, promoted_before, workspace_name=workspace_name, wait_for_new=True
    )

    st_rc, st_doc, _ = power_cut_vm.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == vm_bundles.box_bundles.release_a.release_id

    # M2: Prove migration had committed before the cut via the set-aside DB at schema N+1.
    set_aside = power_cut_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-*"
            " | grep -vE -- '-(wal|shm)$'",
        ],
        check=True,
    ).stdout.split()
    assert len(set_aside) == 1, set_aside
    new_version = vm_bundles.box_bundles.release_b_schema.min_schema_version
    assert _read_db_health(power_cut_vm, set_aside[0])["user_version"] == new_version

    db = _read_db_health(power_cut_vm)
    assert db["integrity"] == "ok", db
    assert db["user_version"] == vm_bundles.box_bundles.release_a.min_schema_version
    _verify_db_continuity(power_cut_vm, expected_snapshot)
    _assert_accepted(power_cut_vm)

    # Re-running the upgrade converges cleanly to N+1.
    up_rc, up_doc, up_res = power_cut_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up_rc == 0, f"re-run failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == vm_bundles.box_bundles.release_b_schema.release_id
    assert _read_db_health(power_cut_vm)["user_version"] == new_version
    _verify_db_continuity(power_cut_vm, expected_snapshot)
    _assert_accepted(power_cut_vm)


def test_case_d_recorder_boot_to_recording_ten_boot_baseline(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(d): measure kernel-start to Recorder recording over 10 boots and save baseline JSON."""
    _, _, mic, _ = _bootstrap_station_vm(station_vm, vm_bundles, with_usb_mic=True)
    assert mic is not None

    samples = []
    for boot_idx in range(1, 11):
        station_vm.reboot(boot_timeout=240.0)
        station_vm.wait_for_unit(mic.recorder_unit, state="active", timeout=90.0)
        station_vm.wait_for_recorder_state(
            instance_id=mic.instance_id, expected_state="recording", timeout=60.0
        )
        sample = station_vm.measure_boot(boot_index=boot_idx, instance_id=mic.instance_id)
        assert sample.kernel_to_recording_s > 0.0
        samples.append(sample)

    assert len({s.boot_id for s in samples}) == 10, "expected 10 distinct kernel boots"
    baseline = build_baseline(
        git_commit=vm_bundles.box_bundles.release_a.commit,
        release_id=vm_bundles.box_bundles.release_a.release_id,
        arch=station_vm.arch,
        accel=station_vm.accel,
        sound_driver=VIRTUAL_USB_SOUND_DRIVER,
        samples=samples,
    )
    out_raw = os.environ.get(VM_BASELINE_OUT_ENV, "").strip()
    out_path = (
        Path(out_raw).expanduser()
        if out_raw
        else _REPO_ROOT / ".tmp" / "vm-baselines" / "recorder-boot-baseline.json"
    )
    save_baseline(baseline, out_path)
    assert out_path.is_file()


#: ADR-0056 §6.1 P4: Wi-Fi AP stays down for ten minutes (> 3-minute watchdog window).
WIFI_OUTAGE_DURATION_S: int = 600

#: Review-1 H1: duration the AP serves a wrong passphrase; one failed handshake is enough to
#: make NetworkManager drop the profile (measured 2026-12-25).
WIFI_WRONG_PSK_DURATION_S: int = 90

#: Stated upper bound for NetworkManager Wi-Fi reconnection after the AP returns (ADR-0056 P4).
WIFI_RECOVERY_BOUND_S: int = 120

#: Bound for the Wi-Fi watchdog after failed handshakes: three minutes of grace, a two-minute
#: timer with 30 s of slack, 45 s for the activation. Measured 2026-12-25: 277 s.
WIFI_WATCHDOG_RECOVERY_BOUND_S: int = 480


def _vm_gateway_info_from_netns(
    vm: StationVm,
    *,
    netns: str,
    target_ip: str,
    user: str,
    password: str,
) -> tuple[int, str]:
    """Query the station's Gateway ``GET /api/v1/info`` from inside ``netns``."""
    py = (
        "import base64, json, sys, urllib.error, urllib.request\n"
        "cfg = json.loads(sys.stdin.read())\n"
        "req = urllib.request.Request(f\"http://{cfg['ip']}:80/api/v1/info\", method='GET')\n"
        "raw = f\"{cfg['user']}:{cfg['password']}\".encode('utf-8')\n"
        "req.add_header('Authorization', 'Basic ' + base64.b64encode(raw).decode('ascii'))\n"
        "try:\n"
        "    with urllib.request.urlopen(req, timeout=10) as resp:\n"
        "        print(json.dumps({'status': resp.status, 'body': resp.read().decode('utf-8')}))\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'status': 0, 'body': str(exc)}))\n"
    )
    res = vm.exec(
        ["ip", "netns", "exec", netns, "python3", "-I", "-B", "-c", py],
        input_text=json.dumps({"ip": target_ip, "user": user, "password": password}),
        check=True,
    )
    doc = json.loads(res.stdout.strip())
    return int(doc["status"]), str(doc["body"])


def _provision_p4_vm_network_station(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> tuple[str, str]:
    """Install a fresh P4 station on ``station_vm`` with watchdog absent and NM enabled."""
    tar_a = station_vm.stage_tarball(vm_bundles.box_bundles.release_a.tarball_path)
    cache = station_vm.stage_models_cache(vm_bundles.box_bundles.models_cache)

    gw_user = "vm-op"
    gw_pw = "VmNetworkProofPass-42!"

    rc_id, doc_id, _ = station_vm.run_installer(["init-identity"])
    assert rc_id == 0 and doc_id.get("ok") is True, doc_id
    rc_gw, doc_gw, _ = station_vm.run_installer(
        ["set-gateway-login", "--user", gw_user, "--password-stdin"],
        input_text=f"{gw_pw}\n",
    )
    assert rc_gw == 0 and doc_gw.get("ok") is True, doc_gw
    rc_in, doc_in, res_in = station_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc_in == 0 and doc_in.get("ok") is True, f"{res_in.stdout}\n{res_in.stderr}"

    # Confirm the Wi-Fi watchdog is absent on this station.
    wd_active = station_vm.exec(
        ["systemctl", "is-active", "silvasonic-wifi-watchdog.timer"], check=False
    )
    assert wd_active.stdout.strip() != "active", wd_active.stdout
    station_vm.exec(["test", "!", "-e", "/usr/local/sbin/silvasonic-wifi-watchdog.py"], check=True)

    station_vm.exec(["systemctl", "enable", "--now", "NetworkManager.service"], check=True)
    station_vm.wait_for_unit("NetworkManager.service", state="active", timeout=30.0)
    return gw_user, gw_pw


_P4_HWSIM_AP_SETUP_SH = """#!/bin/sh
set -eu
modprobe mac80211_hwsim radios=2
ip netns del apns 2>/dev/null || true
ip netns add apns
PHY_AP=$(iw dev | awk '/^phy#1/{print $1; exit}' | tr -d '#')
iw phy "$PHY_AP" set netns name apns
AP_IF=$(ip netns exec apns iw dev | awk '/Interface/{print $2; exit}')
STA_IF=$(iw dev | awk '/Interface/{print $2; exit}')
printf '%s\\n' "$AP_IF" > /run/vm-ap-if
printf '%s\\n' "$STA_IF" > /run/vm-sta-if
ip netns exec apns ip addr add 192.0.2.1/24 dev "$AP_IF"
ip netns exec apns ip link set "$AP_IF" up
cat > /run/vm-hostapd.conf <<EOF
interface=${AP_IF}
driver=nl80211
ssid=SilvasonicVmTestAP
hw_mode=g
channel=6
wpa=2
wpa_passphrase=SilvasonicVmWifiPass123
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
EOF
ip netns exec apns hostapd -B -P /run/vm-hostapd.pid /run/vm-hostapd.conf
ip netns exec apns dnsmasq --interface="$AP_IF" --bind-interfaces \
  --dhcp-range=192.0.2.50,192.0.2.100,12h --pid-file=/run/vm-dnsmasq.pid
"""


#: Stops the simulated AP and waits for its process: a second hostapd started while the first
#: still holds the radio fails with "Match already configured".
_STOP_HOSTAPD_SH = (
    "P=$(cat /run/vm-hostapd.pid); kill $P\n"
    "for _ in $(seq 100); do [ -d /proc/$P ] || break; sleep 0.1; done\n"
    "[ ! -d /proc/$P ]\n"
    "rm -f /run/vm-hostapd.pid\n"
)


def _read_vm_sta_ip(station_vm: StationVm) -> str:
    res = station_vm.exec(
        [
            "sh",
            "-c",
            "STA_IF=$(cat /run/vm-sta-if); "
            "ip -4 -o addr show dev \"$STA_IF\" | awk '{print $4}' | cut -d/ -f1 | head -n1",
        ],
        check=False,
    )
    return res.stdout.strip()


def _wait_for_vm_wifi_gateway(
    station_vm: StationVm,
    *,
    gw_user: str,
    gw_pw: str,
    timeout_s: float,
    phase_label: str,
) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        cur_ip = _read_vm_sta_ip(station_vm)
        if cur_ip.startswith("192.0.2."):
            st_rec, _ = _vm_gateway_info_from_netns(
                station_vm, netns="apns", target_ip=cur_ip, user=gw_user, password=gw_pw
            )
            if st_rec == 200:
                return cur_ip
        time.sleep(2.0)
    raise AssertionError(
        f"Wi-Fi did not connect and answer through Gateway within {timeout_s:.0f}s in {phase_label}"
    )


@pytest.mark.timeout(600)
def test_case_p4_network_lan_alone_and_wifi_boot_without_watchdog(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """ADR-0056 P4 (R6, Review-2 L1): LAN alone and full boot on Wi-Fi alone without watchdog.

    Phase 1 checks Gateway reachability on a virtual Ethernet link (``veth`` +
    ``lanns``), then removes the LAN profile and interface. Phase 2 saves a
    default-retry NetworkManager Wi-Fi profile, installs a persistent test boot
    unit for the simulated 802.11 AP (``mac80211_hwsim`` + ``hostapd`` +
    ``dnsmasq`` in ``apns``), reboots the VM, and verifies NetworkManager
    autoconnects on Wi-Fi at boot and answers through the Gateway.
    """
    gw_user, gw_pw = _provision_p4_vm_network_station(station_vm, vm_bundles)

    # Confirm silvasonic-wifi-watchdog stays absent.
    station_vm.exec(["test", "!", "-e", "/usr/local/sbin/silvasonic-wifi-watchdog.py"], check=True)

    # 1. LAN alone: virtual Ethernet link between station root netns and peer netns `lanns`.
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "ip netns add lanns\n"
            "ip link add veth-lan type veth peer name veth-lan-peer\n"
            "ip link set veth-lan-peer netns lanns\n"
            "ip netns exec lanns ip addr add 198.51.100.1/24 dev veth-lan-peer\n"
            "ip netns exec lanns ip link set veth-lan-peer up\n"
            "nmcli device set veth-lan managed yes\n"
            "nmcli connection add type ethernet ifname veth-lan con-name vm-lan "
            "ipv4.method manual ipv4.addresses 198.51.100.2/24 autoconnect yes\n"
            "nmcli connection up vm-lan\n",
        ],
        check=True,
    )
    lan_status, lan_body = _vm_gateway_info_from_netns(
        station_vm, netns="lanns", target_ip="198.51.100.2", user=gw_user, password=gw_pw
    )
    assert lan_status == 200, f"LAN-alone Gateway probe failed: {lan_status} {lan_body}"

    # Tear down LAN completely so Wi-Fi is the sole station data link across reboot.
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "nmcli connection delete vm-lan || true\n"
            "ip link del veth-lan || true\n"
            "ip netns del lanns || true\n",
        ],
        check=True,
    )

    # 2. Save default-retry Wi-Fi profile and persist the simulated AP across reboot.
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "cat > /usr/local/sbin/p4-hwsim-ap-setup.sh && "
            "chmod 0755 /usr/local/sbin/p4-hwsim-ap-setup.sh",
        ],
        input_text=_P4_HWSIM_AP_SETUP_SH,
        check=True,
    )
    ap_unit = (
        "[Unit]\n"
        "Description=P4 VM simulated Wi-Fi AP (mac80211_hwsim + hostapd)\n"
        "DefaultDependencies=no\n"
        "Before=NetworkManager.service\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        "ExecStart=/usr/local/sbin/p4-hwsim-ap-setup.sh\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    station_vm.exec(
        ["sh", "-eu", "-c", "cat > /etc/systemd/system/p4-hwsim-ap.service"],
        input_text=ap_unit,
        check=True,
    )
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "systemctl daemon-reload\n"
            "systemctl enable --now p4-hwsim-ap.service\n"
            "STA_IF=$(cat /run/vm-sta-if)\n"
            'nmcli device set "$STA_IF" managed yes\n'
            "nmcli connection add type wifi con-name vm-wifi "
            "ssid SilvasonicVmTestAP wifi-sec.key-mgmt wpa-psk "
            "wifi-sec.psk SilvasonicVmWifiPass123 connection.autoconnect yes\n",
        ],
        check=True,
    )

    # Reboot the station cleanly and verify Wi-Fi autoconnects at boot without manual `nmcli up`.
    station_vm.reboot(boot_timeout=180.0)
    station_vm.wait_for_unit("NetworkManager.service", state="active", timeout=60.0)
    station_vm.wait_for_unit("caddy.service", state="active", timeout=60.0)
    station_vm.exec(
        ["sh", "-c", "! nmcli -t -f NAME connection show | grep -qx vm-lan"], check=True
    )

    _wait_for_vm_wifi_gateway(
        station_vm,
        gw_user=gw_user,
        gw_pw=gw_pw,
        timeout_s=float(WIFI_RECOVERY_BOUND_S),
        phase_label="phase 2 (boot autoconnect on Wi-Fi alone)",
    )


@pytest.mark.timeout(1800)
def test_case_p4_network_wifi_outage_alone_and_wrong_psk_with_watchdog(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """ADR-0056 P4 (R6, H1, L1): 10-min AP outage without, failed handshakes with the watchdog.

    Uses a default-retry NetworkManager Wi-Fi profile (no fitted retry override).
    An absent AP needs no watchdog: NetworkManager reconnects by itself. After a failed
    4-way handshake it drops the profile for good ("no-secrets"), and no
    retry setting of the profile changes that (ADR-0056 §2.6, measured 2026-12-25);
    the watchdog brings the station back.
    """
    gw_user, gw_pw = _provision_p4_vm_network_station(station_vm, vm_bundles)

    # Confirm silvasonic-wifi-watchdog stays absent.
    station_vm.exec(["test", "!", "-e", "/usr/local/sbin/silvasonic-wifi-watchdog.py"], check=True)

    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "cat > /usr/local/sbin/p4-hwsim-ap-setup.sh && "
            "chmod 0755 /usr/local/sbin/p4-hwsim-ap-setup.sh",
        ],
        input_text=_P4_HWSIM_AP_SETUP_SH,
        check=True,
    )
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "/usr/local/sbin/p4-hwsim-ap-setup.sh\n"
            "STA_IF=$(cat /run/vm-sta-if)\n"
            'nmcli device set "$STA_IF" managed yes\n'
            'nmcli connection add type wifi ifname "$STA_IF" con-name vm-wifi '
            "ssid SilvasonicVmTestAP wifi-sec.key-mgmt wpa-psk "
            "wifi-sec.psk SilvasonicVmWifiPass123 connection.autoconnect yes\n"
            "nmcli connection up vm-wifi\n",
        ],
        check=True,
    )
    _wait_for_vm_wifi_gateway(
        station_vm,
        gw_user=gw_user,
        gw_pw=gw_pw,
        timeout_s=60.0,
        phase_label="initial Wi-Fi bring-up",
    )

    def _read_sta_nm_state() -> str:
        res = station_vm.exec(
            [
                "sh",
                "-c",
                "STA_IF=$(cat /run/vm-sta-if); "
                'nmcli -t -f DEVICE,STATE device | awk -F: -v dev="$STA_IF" '
                "'$1 == dev {print $2; exit}'",
            ],
            check=False,
        )
        return res.stdout.strip()

    # 3a. Wi-Fi outage for WIFI_OUTAGE_DURATION_S (10 min > 3 min watchdog threshold) + recovery.
    station_vm.exec(
        ["sh", "-eu", "-c", _STOP_HOSTAPD_SH],
        check=True,
    )
    time.sleep(WIFI_OUTAGE_DURATION_S)

    down_state = _read_sta_nm_state()
    assert down_state and down_state != "connected", (
        f"expected non-empty disconnected Wi-Fi state during outage, got {down_state!r}"
    )

    station_vm.exec(
        [
            "ip",
            "netns",
            "exec",
            "apns",
            "hostapd",
            "-B",
            "-P",
            "/run/vm-hostapd.pid",
            "/run/vm-hostapd.conf",
        ],
        check=True,
    )
    _wait_for_vm_wifi_gateway(
        station_vm,
        gw_user=gw_user,
        gw_pw=gw_pw,
        timeout_s=float(WIFI_RECOVERY_BOUND_S),
        phase_label=f"phase 3a ({WIFI_OUTAGE_DURATION_S}s AP absence)",
    )

    # 3b. Failed-handshake phase (Review-1 H1): the AP serves a wrong passphrase, then returns
    # with the real one. The watchdog runs as the image build installs it.
    wd_dir = _REPO_ROOT / "deploy" / "wifi-watchdog"
    for name, target in (
        ("silvasonic-wifi-watchdog.py", "/usr/local/sbin"),
        ("silvasonic-wifi-watchdog.service", "/etc/systemd/system"),
        ("silvasonic-wifi-watchdog.timer", "/etc/systemd/system"),
    ):
        station_vm.exec(
            ["sh", "-eu", "-c", f"cat > {target}/{name}"],
            input_text=(wd_dir / name).read_text(encoding="utf-8"),
            check=True,
        )
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "systemctl daemon-reload && systemctl enable --now silvasonic-wifi-watchdog.timer",
        ],
        check=True,
    )
    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            _STOP_HOSTAPD_SH + "sed 's/wpa_passphrase=SilvasonicVmWifiPass123/"
            "wpa_passphrase=WrongPassphraseForRetryBudget999/' "
            "/run/vm-hostapd.conf > /run/vm-hostapd-wrong.conf\n"
            "ip netns exec apns hostapd -B -P /run/vm-hostapd.pid /run/vm-hostapd-wrong.conf\n",
        ],
        check=True,
    )
    time.sleep(WIFI_WRONG_PSK_DURATION_S)

    wrong_psk_state = _read_sta_nm_state()
    assert wrong_psk_state and wrong_psk_state != "connected", (
        f"expected disconnected Wi-Fi state during wrong-passphrase phase, got {wrong_psk_state!r}"
    )

    station_vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            _STOP_HOSTAPD_SH
            + "ip netns exec apns hostapd -B -P /run/vm-hostapd.pid /run/vm-hostapd.conf\n",
        ],
        check=True,
    )
    _wait_for_vm_wifi_gateway(
        station_vm,
        gw_user=gw_user,
        gw_pw=gw_pw,
        timeout_s=float(WIFI_WATCHDOG_RECOVERY_BOUND_S),
        phase_label=f"phase 3b ({WIFI_WRONG_PSK_DURATION_S}s wrong-passphrase handshake failures)",
    )
