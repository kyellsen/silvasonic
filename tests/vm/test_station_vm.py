"""Station VM tests: Debian 13 under QEMU with virtual sound card and A/B slot rig.

Covers ROADMAP Stage 2b (3), ADR-0056 §6.1 (tier "VM" and "slot"), and §6.3:
- R2: Virtual sound card (``snd-aloop`` preferred so a known 1000 Hz sine tone
  is fed and decoded from real FLAC segments, ``snd-dummy`` fallback).
- R3(a): Install from Stage 2 bundle onto blank Debian 13 image, Recorder
  started by udev, FLAC segments written with verified signal.
- R3(b): Sound card hot-unplugged and re-plugged via sysfs while recording.
- R3(c): Power cuts (QEMU ``SIGKILL``) mid-segment, during a schema migration,
  and between migration and switch.
- R3(d): Recorder time from kernel start to recording over ten boots, saved to
  JSON as the baseline ADR-0056 P3 compares with.
- R4: ADR-0056 §6.3 A/B slot rig (root A boots, root B boots and confirms,
  unconfirmed root B falls back to A on shared data partition).
"""

from __future__ import annotations

import json
import os
import shlex
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box.box import ASSETS_DIR as BOX_ASSETS_DIR
from silvasonic.test_utils.station_box.box import reap_process
from silvasonic.test_utils.station_vm import (
    DEFAULT_SIGNAL_FREQ_HZ,
    DEFAULT_VM_INSTANCE_ID,
    VM_BASELINE_OUT_ENV,
    SoundDriver,
    StationVm,
    VmBundleSet,
    VmError,
    build_baseline,
    save_baseline,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"
_VM_HOOK_PATH = "/run/vm-hooks:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _bootstrap_station_vm(
    vm: StationVm,
    bundles: VmBundleSet,
    *,
    with_sound_card: bool = True,
    segment_duration_s: int = 5,
) -> tuple[str, str, SoundDriver | None]:
    """Install Release A onto a blank VM and optionally attach the virtual sound card."""
    vm.prepare_empty_station_root()
    tar_a = vm.stage_tarball(bundles.box_bundles.release_a.tarball_path)
    cache = vm.stage_models_cache(bundles.box_bundles.models_cache)
    vm.init_station_env()

    rc, doc, res = vm.run_installer(["install", "--offline-models", "--models-cache", cache, tar_a])
    if (
        rc != 0
        or doc.get("ok") is not True
        or doc.get("release_id") != bundles.box_bundles.release_a.release_id
    ):
        raise VmError(f"Release A install failed (exit {rc}): {res.stdout}\n{res.stderr}")

    driver: SoundDriver | None = None
    if with_sound_card:
        driver = vm.configure_virtual_sound_card(
            instance_id=DEFAULT_VM_INSTANCE_ID,
            segment_duration_s=segment_duration_s,
            signal_freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
        )
    return tar_a, cache, driver


def _wait_for_segment_count(
    vm: StationVm,
    *,
    min_count: int,
    instance_id: str = DEFAULT_VM_INSTANCE_ID,
    timeout: float = 90.0,
) -> list[str]:
    """Wait until at least ``min_count`` promoted ``.flac`` segments exist."""
    deadline = time.monotonic() + timeout
    segments: list[str] = []
    while time.monotonic() < deadline:
        segments = vm.list_recorded_segments(instance_id=instance_id)
        if len(segments) >= min_count:
            return segments
        time.sleep(0.5)
    raise VmError(
        f"expected >= {min_count} promoted segments within {timeout}s, found {len(segments)}"
    )


def _read_db_health(vm: StationVm, database: str = _STATION_DB) -> dict[str, Any]:
    """Check SQLite integrity, ``user_version``, and seeded station row as ``silvasonic``."""
    py = (
        "import json, sqlite3\n"
        f"con = sqlite3.connect('file:{database}?mode=ro', uri=True)\n"
        "try:\n"
        "    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        "    row = con.execute(\"SELECT value FROM settings WHERE section='station'\").fetchone()\n"
        "    station_id = json.loads(row[0]).get('id') if row else None\n"
        "    print(json.dumps({'integrity': integrity, 'user_version': ver, "
        "'station_id': station_id}))\n"
        "finally:\n"
        "    con.close()\n"
    )
    res = vm.exec(
        ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B", "-c", py],
        check=True,
    )
    parsed: dict[str, Any] = json.loads(res.stdout.strip())
    return parsed


def _assert_accepted(vm: StationVm) -> None:
    """Assert ``accept_station.py --skip-recorder`` passes (Recorder verified separately via R2)."""
    rc, doc, _ = vm.run_accept_station(skip_recorder=True, window_s=5)
    failed = [check for check in doc["checks"] if not check.get("ok")]
    assert rc == 0 and doc.get("ok") is True, json.dumps(failed, indent=1)


def _install_vm_kill_hook(
    vm: StationVm,
    *,
    binary_name: str,
    real_binary: str,
    config: Mapping[str, str],
) -> str:
    """Place ``kill_hook.sh`` (reused from ``station_box``) into ephemeral ``/run/vm-hooks/``."""
    vm.exec(["test", "-x", real_binary], check=True)
    hook_text = (BOX_ASSETS_DIR / "kill_hook.sh").read_text(encoding="utf-8")
    hook_path = f"/run/vm-hooks/{binary_name}"
    vm.write_file(hook_path, hook_text, mode=0o755, owner="root:root")
    conf_lines = [f"BOX_HOOK_REAL={shlex.quote(real_binary)}"]
    for key, value in sorted(config.items()):
        conf_lines.append(f"{key}={shlex.quote(value)}")
    vm.write_file(f"{hook_path}.conf", "\n".join(conf_lines) + "\n", mode=0o644, owner="root:root")
    return hook_path


def _stage_db_continuity_helper(vm: StationVm) -> str:
    """Copy ``box_db_continuity.py`` into the VM and seed deterministic station rows."""
    dst = "/usr/local/lib/silvasonic-vm/box_db_continuity.py"
    vm.copy_in(BOX_ASSETS_DIR / "box_db_continuity.py", dst)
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
    """R2 & R3(a): install onto blank VM, udev starts real Recorder, segments carry known signal."""
    _, _, driver = _bootstrap_station_vm(station_vm, vm_bundles, with_sound_card=True)
    assert driver is not None

    rec_unit = f"silvasonic-recorder@{DEFAULT_VM_INSTANCE_ID}.service"
    station_vm.wait_for_unit(rec_unit, state="active", timeout=60.0)
    status = station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)
    assert status.get("version") == vm_bundles.box_bundles.release_a.release_id

    segments = _wait_for_segment_count(station_vm, min_count=2, timeout=90.0)
    assert len(segments) >= 2

    if driver is SoundDriver.ALOOP:
        # Prove real ALSA capture recorded the known 1000 Hz sine wave (not silence).
        signal_report = station_vm.verify_recorded_signal(
            segments[-1], expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert signal_report["ok"] is True, signal_report
    else:
        # snd-dummy produces valid FLAC segments without loopback audio injection.
        station_vm.exec(["flac", "-t", "-s", segments[-1]], check=True)

    _assert_accepted(station_vm)


def test_case_b_sound_card_hot_unplug_and_replug_while_recording(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(b): unbind virtual sound card while recording -> standby -> re-bind -> recording again."""
    _, _, driver = _bootstrap_station_vm(station_vm, vm_bundles, with_sound_card=True)
    assert driver is not None

    rec_unit = f"silvasonic-recorder@{DEFAULT_VM_INSTANCE_ID}.service"
    station_vm.wait_for_unit(rec_unit, state="active", timeout=60.0)
    station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)
    before_segments = _wait_for_segment_count(station_vm, min_count=1, timeout=60.0)
    pid_before = int(station_vm.unit_properties(rec_unit, ["MainPID"])["MainPID"])
    assert pid_before > 0

    # Hot-unplug while actively recording: Recorder must drop to standby (device_missing).
    station_vm.unbind_sound_card(driver)
    station_vm.wait_for_recorder_state(
        expected_state="standby", expected_reason="device_missing", timeout=30.0
    )

    # Re-plug the sound card: udev fires and Recorder resumes recording new segments.
    station_vm.bind_sound_card(driver)
    station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)
    after_segments = _wait_for_segment_count(
        station_vm, min_count=len(before_segments) + 2, timeout=90.0
    )
    assert len(after_segments) >= len(before_segments) + 2

    if driver is SoundDriver.ALOOP:
        signal_report = station_vm.verify_recorded_signal(
            after_segments[-1], expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert signal_report["ok"] is True, signal_report


def test_case_c1_power_cut_mid_segment(station_vm: StationVm, vm_bundles: VmBundleSet) -> None:
    """R3(c.1): QEMU SIGKILL mid-segment -> boot recovers, closed segments intact, DB accepted."""
    _, _, driver = _bootstrap_station_vm(
        station_vm, vm_bundles, with_sound_card=True, segment_duration_s=10
    )
    assert driver is not None

    rec_unit = f"silvasonic-recorder@{DEFAULT_VM_INSTANCE_ID}.service"
    station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)
    promoted_before = _wait_for_segment_count(station_vm, min_count=2, timeout=90.0)

    # Confirm an open segment exists inside .buffer/ before cutting power.
    buf_deadline = time.monotonic() + 30.0
    buffer_active = False
    while time.monotonic() < buf_deadline:
        buf_res = station_vm.exec(
            [
                "sh",
                "-eu",
                "-c",
                f"find /var/lib/silvasonic/recorder/{DEFAULT_VM_INSTANCE_ID}/.buffer "
                "-type f -size +0c 2>/dev/null",
            ],
            check=False,
        )
        if buf_res.stdout.strip():
            buffer_active = True
            break
        time.sleep(0.25)
    assert buffer_active, "no open segment observed in .buffer/ before power cut"

    # Sudden power cut: kill QEMU with SIGKILL.
    station_vm.power_cut()

    # Cold boot on the same disk overlay.
    station_vm.start_again(boot_timeout=240.0)
    station_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)
    station_vm.wait_for_unit(rec_unit, state="active", timeout=90.0)
    station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)

    # Every promoted segment from before the power cut must still exist and validate.
    promoted_after = set(station_vm.list_recorded_segments())
    missing = set(promoted_before) - promoted_after
    assert missing == set(), f"closed segments lost on power cut: {sorted(missing)}"
    for flac_path in promoted_before:
        station_vm.exec(["flac", "-t", "-s", flac_path], check=True)

    # New segments continue to be written after reboot.
    _wait_for_segment_count(station_vm, min_count=len(promoted_before) + 1, timeout=90.0)

    db = _read_db_health(station_vm)
    assert db["integrity"] == "ok", db
    assert db["user_version"] == vm_bundles.box_bundles.release_a.min_schema_version
    _assert_accepted(station_vm)


def test_case_c2_power_cut_during_migration(station_vm: StationVm, vm_bundles: VmBundleSet) -> None:
    """R3(c.2): QEMU SIGKILL during an in-flight schema migration -> boot recovers clean DB."""
    _, cache, _ = _bootstrap_station_vm(station_vm, vm_bundles, with_sound_card=False)
    tar_slow = station_vm.stage_tarball(
        vm_bundles.release_b_slow_schema.tarball_path, refresh_scripts=False
    )
    expected_snapshot = _stage_db_continuity_helper(station_vm)

    proc = station_vm.spawn_exec(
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
        # Wait until the pre-migration backup appears (the slow SQLite transaction is now running).
        deadline = time.monotonic() + 120.0
        migration_started = False
        while time.monotonic() < deadline:
            res = station_vm.exec(
                [
                    "sh",
                    "-eu",
                    "-c",
                    "ls -1 /var/lib/silvasonic/database/silvasonic.db.pre-migration-* 2>/dev/null "
                    "| grep -v '\\.partial$' || true",
                ],
                check=False,
            )
            if res.stdout.strip():
                migration_started = True
                break
            time.sleep(0.1)
        assert migration_started, "pre-migration backup never appeared before timeout"
        station_vm.power_cut()
    finally:
        reap_process(proc)

    # Cold boot after mid-migration power cut: every unit up, DB integrity ok and accepted.
    station_vm.start_again(boot_timeout=240.0)
    station_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)

    db = _read_db_health(station_vm)
    assert db["integrity"] == "ok", db
    st_rc, st_doc, _ = station_vm.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == vm_bundles.box_bundles.release_a.release_id
    assert db["user_version"] == vm_bundles.box_bundles.release_a.min_schema_version
    _verify_db_continuity(station_vm, expected_snapshot)
    _assert_accepted(station_vm)

    # Re-running the interrupted upgrade converges cleanly to schema N+1.
    up_rc, up_doc, up_res = station_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_slow]
    )
    assert up_rc == 0, (
        f"re-run after mid-migration power cut failed: {up_res.stdout}\n{up_res.stderr}"
    )
    assert up_doc.get("release_id") == vm_bundles.release_b_slow_schema.release_id
    assert _read_db_health(station_vm)["user_version"] == (
        vm_bundles.release_b_slow_schema.min_schema_version
    )
    _verify_db_continuity(station_vm, expected_snapshot)
    _assert_accepted(station_vm)


def test_case_c3_power_cut_between_migration_and_switch(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(c.3): QEMU SIGKILL after migration commits and before switch -> recover restores DB."""
    _, cache, _ = _bootstrap_station_vm(station_vm, vm_bundles, with_sound_card=False)
    tar_schema = station_vm.stage_tarball(
        vm_bundles.box_bundles.release_b_schema.tarball_path, refresh_scripts=False
    )
    expected_snapshot = _stage_db_continuity_helper(station_vm)

    old_backups = " ".join(
        f"/var/lib/silvasonic/database/silvasonic.db.pre-migration-20260101T00000{idx}Z"
        for idx in (1, 2, 3)
    )
    _install_vm_kill_hook(
        station_vm,
        binary_name="runuser",
        real_binary="/usr/sbin/runuser",
        config={
            "BOX_HOOK_TRIGGER_FILE": "/opt/silvasonic/last-migration.json",
            "BOX_HOOK_REFILL": old_backups,
            "BOX_HOOK_READY_FILE": "/run/vm-kill-ready",
        },
    )

    proc = station_vm.spawn_exec(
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
        deadline = time.monotonic() + 120.0
        ready = False
        while time.monotonic() < deadline:
            chk = station_vm.exec(["test", "-f", "/run/vm-kill-ready"], check=False)
            if chk.returncode == 0:
                ready = True
                break
            time.sleep(0.2)
        assert ready, "kill hook never reached post-migration pre-switch boundary"
        station_vm.power_cut()
    finally:
        reap_process(proc)

    # Cold boot: current is still Release A and recover unit restores schema-N DB automatically.
    station_vm.start_again(boot_timeout=240.0)
    station_vm.wait_for_unit("silvasonic.target", state="active", timeout=90.0)

    st_rc, st_doc, _ = station_vm.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == vm_bundles.box_bundles.release_a.release_id

    db = _read_db_health(station_vm)
    assert db["integrity"] == "ok", db
    assert db["user_version"] == vm_bundles.box_bundles.release_a.min_schema_version
    _verify_db_continuity(station_vm, expected_snapshot)
    _assert_accepted(station_vm)

    # Re-running the upgrade converges cleanly to N+1.
    up_rc, up_doc, up_res = station_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up_rc == 0, f"re-run failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == vm_bundles.box_bundles.release_b_schema.release_id
    assert _read_db_health(station_vm)["user_version"] == (
        vm_bundles.box_bundles.release_b_schema.min_schema_version
    )
    _verify_db_continuity(station_vm, expected_snapshot)
    _assert_accepted(station_vm)


def test_case_d_recorder_boot_to_recording_ten_boot_baseline(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """R3(d): measure kernel-start to Recorder recording over 10 boots and save baseline JSON."""
    _, _, driver = _bootstrap_station_vm(station_vm, vm_bundles, with_sound_card=True)
    assert driver is not None

    rec_unit = f"silvasonic-recorder@{DEFAULT_VM_INSTANCE_ID}.service"
    samples = []
    for boot_idx in range(1, 11):
        station_vm.reboot(boot_timeout=240.0)
        station_vm.wait_for_unit(rec_unit, state="active", timeout=90.0)
        station_vm.wait_for_recorder_state(expected_state="recording", timeout=60.0)
        sample = station_vm.measure_boot(boot_index=boot_idx, instance_id=DEFAULT_VM_INSTANCE_ID)
        assert sample.kernel_to_recording_s > 0.0
        samples.append(sample)

    assert len({s.boot_id for s in samples}) == 10, "expected 10 distinct kernel boots"
    baseline = build_baseline(
        git_commit=vm_bundles.box_bundles.release_a.commit,
        release_id=vm_bundles.box_bundles.release_a.release_id,
        arch=station_vm.arch,
        accel=station_vm.accel,
        sound_driver=driver,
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


def test_slot_rig_root_a_root_b_and_unconfirmed_fallback(slot_vm: StationVm) -> None:
    """R4 (ADR-0056 §6.3): prove root A boots, root B boots/confirms, unconfirmed B falls back."""
    # 1. Initial boot lands on Root A with shared data partition mounted.
    assert slot_vm.read_active_slot() == "A"
    cmdline_a = slot_vm.exec(["cat", "/proc/cmdline"], check=True).stdout
    assert "silvasonic.slot=A" in cmdline_a
    assert "SILVA_ROOT_A" in cmdline_a
    slot_vm.exec(["mountpoint", "-q", "/mnt/silvasonic-data"], check=True)
    slot_vm.exec(["mountpoint", "-q", "/var/lib/silvasonic"], check=True)
    slot_vm.exec(["mountpoint", "-q", "/etc/silvasonic"], check=True)

    # Write a marker on the shared data partition from slot A.
    slot_vm.write_file("/var/lib/silvasonic/slot-rig-marker.txt", "shared-from-A\n")

    # 2. Try slot B -> boots B, sees the shared data marker, confirm makes B default.
    slot_vm.slot_try("B", attempts=2)
    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "B"
    cmdline_b = slot_vm.exec(["cat", "/proc/cmdline"], check=True).stdout
    assert "silvasonic.slot=B" in cmdline_b
    assert (
        slot_vm.exec(["cat", "/var/lib/silvasonic/slot-rig-marker.txt"], check=True).stdout.strip()
        == "shared-from-A"
    )
    confirmed_b = slot_vm.slot_confirm()
    assert confirmed_b["slot_default"] == "B"
    assert confirmed_b["slot_try"] == ""

    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "B"

    # 3. Return default to A, then try B with 2 attempts and NEVER confirm -> falls back to A.
    slot_vm.slot_try("A", attempts=1)
    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "A"
    slot_vm.slot_confirm()

    slot_vm.slot_try("B", attempts=2)
    # Boot 1 of B (unconfirmed, attempts_left 2 -> 1).
    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "B"
    assert slot_vm.slot_status()["slot_attempts_left"] == 1

    # Boot 2 of B (unconfirmed, attempts_left 1 -> 0).
    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "B"
    assert slot_vm.slot_status()["slot_attempts_left"] == 0

    # Boot 3: attempts exhausted -> GRUB automatically falls back to A.
    slot_vm.reboot(boot_timeout=240.0)
    assert slot_vm.read_active_slot() == "A"
    final_status = slot_vm.slot_status()
    assert final_status["slot_default"] == "A"
    assert final_status["slot_try"] == ""
    assert final_status["slot_attempts_left"] == 0
    assert (
        slot_vm.exec(["cat", "/var/lib/silvasonic/slot-rig-marker.txt"], check=True).stdout.strip()
        == "shared-from-A"
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Product defect ADR-0056 F11 (deploy/native/install.py is outside this package): "
        "install.py cannot yet provision a truly blank Debian 13 image without pre-created "
        "user silvasonic, /var/lib/silvasonic, and /etc/silvasonic/gateway.env."
    ),
)
def test_defect_adr0056_f11_install_into_blank_vm_root(
    station_vm: StationVm, vm_bundles: VmBundleSet
) -> None:
    """Strict xfail capturing ADR-0056 F11 on a truly blank Debian 13 VM."""
    tar_a = station_vm.stage_tarball(vm_bundles.box_bundles.release_a.tarball_path)
    cache = station_vm.stage_models_cache(vm_bundles.box_bundles.models_cache)
    rc, doc, _ = station_vm.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0 and doc.get("ok") is True, doc
