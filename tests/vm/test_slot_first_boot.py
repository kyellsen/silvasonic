"""VM rehearsal cases for first-boot acceptance, slot-B trial, and missing mic (ADR-0057 §2.10).

Exercises ``silvasonic-slot-first-boot.service`` and ``/data/update/provisioned.json``
on the Pi 5 firmware stand-in VM rig (`tests/vm/`):

- **N1 (ND5 scope):** A two-slot disk (slot A confirmed, slot B written with the
  same verified image) carrying ``/data/update/provisioned.json`` boots plainly
  into slot A, passes local first-boot acceptance with the virtual USB
  microphone recording, arms slot B once through the update path, confirms and
  commits slot B, and removes ``provisioned.json`` leaving both slots confirmed.
  Control (mark omitted): no first-boot acceptance runs and slot B is never
  tried. *(Blank-disk layout across the four card/SSD sizes from ND3 and fleet
  server ``prepared`` / ``software.slot`` checks join in ND8.)*
- **N9 (ND5 + mic1 R6/R13 scope):** On a provisioned disk whose virtual USB
  microphone IS present under D2 (``bInterfaceClass == 01``) while the Recorder
  unit is masked, ``silvasonic-slot-first-boot.service`` fails cleanly and the
  guest does NOT reboot within both acceptance limits plus 60 s, the mark
  records failure, ``silvasonic-slot status`` reports it in one line, and
  unmasking the Recorder lets the next plain boot retry automatically (R6),
  arm and confirm slot B, and remove the mark. Seeded-fault control: giving
  ``silvasonic-slot-first-boot.service`` ``FailureAction=reboot`` causes the
  guest to reboot once on first-boot failure instead of staying up on slot A.
- **MIC1 (mic1 R13 scope):** A provisioned disk with ``microphones_expected: 1``
  and no microphone attached (``vhci_hcd`` root hub present, ``vm-usb-mic.service``
  masked) ends accepted on slot B with both slots confirmed, mark removed,
  ``hardware-check.json`` warning ``microphone_missing``, runtime ``status.json``
  showing ``audio_devices: []`` and ``microphones.missing == 1``, and
  ``silvasonic-slot status`` surfacing the missing microphone. Control: when the
  virtual USB microphone is present but its Recorder fails to record, acceptance
  still fails on ``check1_recorder`` without arming slot B or rebooting.

Requires KVM and prepared slot rehearsal images (``just build-vm-slots``).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    DEFAULT_SLOT_DISK_LAYOUT,
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    assemble_ab_slot_disk,
    build_data_partition_image,
    inject_root_files,
    read_ext4_file_optional,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_RECORDER_UNIT_PATH = "/etc/systemd/system/silvasonic-recorder@.service"

#: Hardware expectations matched to the VM rig's real means (no fan, no Pi PD supply, 2 GiB RAM,
#: Ethernet, and the rig's virtual ``ultramic_384_evo`` USB microphone; hw1 R10).
_VM_DEFAULT_HARDWARE_EXPECTED: dict[str, Any] = {
    "ram_gib_min": 1,
    "fan": False,
    "medium": "any",
    "network": ["ethernet"],
    "power": "poe",
    "microphone_profile": "ultramic_384_evo",
}


def mask_recorder_unit_on_disk(disk_path: Path, partition: str) -> bytes:
    """Save ``silvasonic-recorder@.service`` from ``partition`` and mask it to ``/dev/null``."""
    saved = read_ext4_file_optional(disk_path, partition, _RECORDER_UNIT_PATH)
    assert saved is not None, f"{_RECORDER_UNIT_PATH} missing in {partition}"
    inject_root_files(
        disk_path,
        partition,
        symlinks=[(_RECORDER_UNIT_PATH, "/dev/null")],
    )
    return saved


def unmask_recorder_unit_on_disk(disk_path: Path, partition: str, saved_unit_bytes: bytes) -> None:
    """Restore the saved ``silvasonic-recorder@.service`` unit file onto ``partition``."""
    inject_root_files(
        disk_path,
        partition,
        files={_RECORDER_UNIT_PATH: saved_unit_bytes},
        modes={_RECORDER_UNIT_PATH: 0o644},
    )


def _render_first_boot_vm_dropin(
    *,
    arch: str,
    platform: str,
    recording_timeout_s: int | None = None,
    confirm_timeout_s: int | None = None,
    failure_action: str | None = None,
) -> bytes:
    """Render ``90-vm.conf`` for ``silvasonic-slot-first-boot.service`` in the VM guest."""
    lines: list[str] = []
    if failure_action is not None:
        lines.extend(["[Unit]", f"FailureAction={failure_action}"])
    env_parts = [f"SILVASONIC_SLOT_PLATFORM={platform}"]
    if arch != "arm64":
        env_parts.insert(0, "SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt")
    if recording_timeout_s is not None:
        env_parts.append(f"SILVASONIC_SLOT_RECORDING_TIMEOUT_S={recording_timeout_s}")
    if confirm_timeout_s is not None:
        env_parts.append(f"SILVASONIC_SLOT_CONFIRM_TIMEOUT_S={confirm_timeout_s}")
    lines.extend(["[Service]", f"Environment={' '.join(env_parts)}"])
    if arch != "arm64":
        lines.append("ExecCondition=")
        lines.append(
            "ExecCondition=/usr/bin/sh -c "
            "'test \"$(od -An -tx1 -N4 /run/silvasonic-dt/chosen/bootloader/tryboot "
            '2>/dev/null | tr -d " \\n")" != "00000001"\''
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_hardware_inventory_vm_dropin(*, arch: str) -> bytes | None:
    """Render ``90-vm.conf`` for hardware inventory/verify services on non-arm64 VMs."""
    if arch == "arm64":
        return None
    return b"[Service]\nEnvironment=SILVASONIC_HARDWARE_DT_ROOT=/run/silvasonic-dt\n"


def _assert_guest_has_usb_audio_class(vm: SlotRehearsalVm) -> None:
    """Assert the guest sysfs exposes >= 1 USB root hub and >= 1 audio-class (01) interface."""
    res = vm.exec(
        [
            "python3",
            "-c",
            (
                "import pathlib, sys; "
                "root = pathlib.Path('/sys/bus/usb/devices'); "
                "hubs = [p.name for p in root.iterdir() if p.name.startswith('usb')]; "
                "audio = [p.parent.name for p in root.glob('*/bInterfaceClass') "
                "if p.read_text().strip().lower() == '01']; "
                "print(f'hubs={hubs} audio={audio}'); "
                "sys.exit(0 if hubs and audio else 1)"
            ),
        ],
        check=True,
    )
    assert "audio=[" in res.stdout and "audio=[]" not in res.stdout, res.stdout


def _build_provisioned_vm_disk(
    slot_rehearsal: PreparedSlotRehearsal,
    work_dir: Path,
    *,
    disk_name: str,
    with_mark: bool = True,
    microphones_expected: int = 1,
    hardware_expected: dict[str, Any] | None = None,
    recording_timeout_s: int | None = None,
    confirm_timeout_s: int | None = None,
    mask_recorder_on_slot_a: bool = False,
    mask_vm_usb_mic: bool = False,
    recorder_dropin_on_slot_a: bytes | None = None,
    first_boot_failure_action: str | None = None,
) -> Path:
    """Assemble a two-slot VM disk matching ADR-0057 §2.5 (slot A confirmed, slot B written)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    host_keys_dir = slot_rehearsal.rehearsal_dir / "host-keys"
    data_img = build_data_partition_image(
        work_dir / f"{disk_name}.data.img",
        size_mib=DEFAULT_SLOT_DISK_LAYOUT.data_mib,
        persistence_path=_PERSISTENCE_TSV,
        ssh_login_pub=slot_rehearsal.ssh_public_key,
        host_keys_dir=host_keys_dir,
        slot_a_meta=slot_rehearsal.image_a,
        slot_b_meta=slot_rehearsal.image_a,
        machine_id=slot_rehearsal.machine_id,
        hostname=slot_rehearsal.hostname,
    )
    disk = assemble_ab_slot_disk(
        work_dir / f"{disk_name}.raw",
        boot_a_img=slot_rehearsal.image_a.boot_img,
        root_a_img=slot_rehearsal.image_a.root_img,
        data_img=data_img,
        boot_b_img=slot_rehearsal.image_a.boot_img,
        root_b_img=slot_rehearsal.image_a.root_img,
        default_partition=3,
        trial_partition=4,
        layout=DEFAULT_SLOT_DISK_LAYOUT,
    )

    dropin_bytes = _render_first_boot_vm_dropin(
        arch=slot_rehearsal.arch,
        platform=slot_rehearsal.platform,
        recording_timeout_s=recording_timeout_s,
        confirm_timeout_s=confirm_timeout_s,
        failure_action=first_boot_failure_action,
    )
    dropin_path = "/etc/systemd/system/silvasonic-slot-first-boot.service.d/90-vm.conf"
    inv_dropin_bytes = _render_hardware_inventory_vm_dropin(arch=slot_rehearsal.arch)
    inv_dropin_path = "/etc/systemd/system/silvasonic-hardware-inventory.service.d/90-vm.conf"
    verify_dropin_path = "/etc/systemd/system/silvasonic-hardware-mic-verify.service.d/90-vm.conf"
    for root_part in ("root-a", "root-b"):
        extra_files: dict[str, bytes] = {dropin_path: dropin_bytes}
        extra_symlinks: list[tuple[str, str]] = []
        if inv_dropin_bytes is not None:
            extra_files[inv_dropin_path] = inv_dropin_bytes
            extra_files[verify_dropin_path] = inv_dropin_bytes
        if mask_vm_usb_mic:
            # Keep vhci_hcd loaded so /sys/bus/usb/devices exposes a readable USB root hub
            # (usb1) with zero audio-class devices, matching a Pi 5 without a microphone (D2).
            extra_files["/etc/modules-load.d/99-vm-usb-hub.conf"] = b"vhci_hcd\n"
            extra_symlinks.append(("/etc/systemd/system/vm-usb-mic.service", "/dev/null"))
        if recorder_dropin_on_slot_a is not None and root_part == "root-a":
            extra_files["/etc/systemd/system/silvasonic-recorder@.service.d/99-vm-fault.conf"] = (
                recorder_dropin_on_slot_a
            )
        inject_root_files(
            disk,
            root_part,
            files=extra_files,
            symlinks=extra_symlinks,
        )
    if mask_recorder_on_slot_a:
        mask_recorder_unit_on_disk(disk, "root-a")

    if with_mark:
        eff_hw_expected = (
            dict(hardware_expected)
            if hardware_expected is not None
            else dict(_VM_DEFAULT_HARDWARE_EXPECTED)
        )
        mark_payload = (
            json.dumps(
                {
                    "schema_version": 1,
                    "microphones_expected": microphones_expected,
                    "state": "pending",
                    "hardware_expected": eff_hw_expected,
                },
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        inject_root_files(
            disk,
            "data",
            files={"/update/provisioned.json": mark_payload},
            modes={"/update/provisioned.json": 0o600},
        )
    return disk


@pytest.mark.timeout(600)
def test_case_n1_first_boot_accepts_tries_slot_b_and_control_without_mark(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case N1 (ADR-0057 §2.10, ND5): first boot confirms both slots; no-mark control stays on A."""
    # Positive proof: with update/provisioned.json, slot A passes acceptance and arms slot B once.
    disk_ok = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "n1-positive",
        disk_name="n1-ok",
        with_mark=True,
        microphones_expected=1,
    )
    vm = open_rehearsal_vm(disk_ok, case_name="case-n1-positive")
    plan_a = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)

    # First boot passes on slot A and reboots into slot B via `reboot '0 tryboot'`.
    rec_a = vm.wait_for_exit(timeout=240.0)
    assert rec_a.exit_kind == "guest_reset", rec_a

    # Second boot MUST be a one-shot trial of slot B.
    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)

    status_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert status_b["confirmed_slot"] == "b"
    assert status_b["autoboot_default_slot"] == "b"
    assert status_b["slots"]["a"]["confirmed_once"] is True
    assert status_b["slots"]["b"]["confirmed_once"] is True
    assert "first_boot" not in status_b
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    # Mark is removed on data partition after commit.
    assert read_ext4_file_optional(disk_ok, "data", "/update/provisioned.json") is None

    # Control (ADR-0057 §2.10 N1): mark not written -> no acceptance runs and slot B is never tried.
    disk_ctrl = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "n1-control",
        disk_name="n1-no-mark",
        with_mark=False,
    )
    vm_ctrl = open_rehearsal_vm(disk_ctrl, case_name="case-n1-ctrl-no-mark")
    plan_ctrl = vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_ctrl.partition_index, plan_ctrl.tryboot) == (3, False)
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    res_unit = vm_ctrl.exec(
        ["systemctl", "show", "silvasonic-slot-first-boot.service", "--property=ConditionResult"],
        check=True,
    )
    assert "ConditionResult=no" in res_unit.stdout
    st_ctrl: dict[str, Any] = vm_ctrl.slot_status()
    assert st_ctrl["booted_slot"] == "a"
    assert st_ctrl["confirmed_slot"] == "a"
    assert st_ctrl["slots"]["b"]["confirmed_once"] is False
    vm_ctrl.shutdown(timeout=60.0)


@pytest.mark.timeout(600)
def test_case_n9_masked_recorder_fails_without_reboot_loop_and_seeded_fault(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case N9 (ADR-0057 §2.10, ND5): masked Recorder -> no reboot; FailureAction=reboot reboots."""
    # Bounded limits (20 s Check 1, 30 s Check 2) so both limits + 60 s dwell fit in the timeout.
    rec_limit_s = 20
    confirm_limit_s = 30
    dwell_after_limits_s = 60.0

    disk_n9 = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "n9-positive",
        disk_name="n9-masked-recorder",
        with_mark=True,
        microphones_expected=1,
        recording_timeout_s=rec_limit_s,
        confirm_timeout_s=confirm_limit_s,
        mask_recorder_on_slot_a=False,
    )
    saved_recorder_unit = mask_recorder_unit_on_disk(disk_n9, "root-a")
    vm = open_rehearsal_vm(disk_n9, case_name="case-n9-masked-recorder")
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)

    # Wait for first-boot unit to fail on masked Recorder.
    deadline = time.monotonic() + rec_limit_s + confirm_limit_s + 60.0
    unit_state = ""
    while time.monotonic() < deadline:
        proc = vm.exec(
            ["systemctl", "show", "silvasonic-slot-first-boot.service", "--property=ActiveState"],
            check=False,
        )
        unit_state = proc.stdout.strip()
        if unit_state == "ActiveState=failed":
            break
        time.sleep(2.0)
    assert unit_state == "ActiveState=failed", unit_state

    # Capture boot_id and prove the guest does NOT reboot across both limits + 60 s more.
    boot_id_before = vm.exec(["cat", "/proc/sys/kernel/random/boot_id"], check=True).stdout.strip()
    time.sleep(confirm_limit_s + dwell_after_limits_s)
    boot_id_after = vm.exec(["cat", "/proc/sys/kernel/random/boot_id"], check=True).stdout.strip()
    assert boot_id_after == boot_id_before, "guest rebooted after failed first-boot acceptance"

    # R13 / D2: confirm the VM rig actually presents a USB audio-class device so the masked
    # Recorder is judged as a defect (not a missing microphone).
    _assert_guest_has_usb_audio_class(vm)

    # Mark records failure, log names check1_recorder, and status says it in one line.
    mark_doc = json.loads(vm.exec(["cat", "/data/update/provisioned.json"], check=True).stdout)
    assert mark_doc["state"] == "failed"
    assert mark_doc["failed_check"] == "check1_recorder"

    plain_status = vm.slot_cmd("status", json_output=False, check=True).stdout
    fb_lines = [ln for ln in plain_status.splitlines() if ln.startswith("first_boot:")]
    assert len(fb_lines) == 1, plain_status
    assert "failed" in fb_lines[0] and "check1_recorder" in fb_lines[0]

    # Shut down, unmask the Recorder on root-a by restoring its saved unit file, boot plainly:
    # under mic1 R6, `check1_recorder` retries automatically on the next plain boot, passes
    # acceptance on slot A, and reboots into the slot-B trial without manual SSH activation.
    vm.shutdown(timeout=60.0)
    unmask_recorder_unit_on_disk(disk_n9, "root-a", saved_recorder_unit)
    plan_a2 = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_a2.partition_index, plan_a2.tryboot) == (3, False)
    assert vm.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
    status_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert status_b["confirmed_slot"] == "b"
    assert status_b["slots"]["a"]["confirmed_once"] is True
    assert status_b["slots"]["b"]["confirmed_once"] is True
    vm.shutdown(timeout=60.0)
    assert read_ext4_file_optional(disk_n9, "data", "/update/provisioned.json") is None

    # Seeded-fault control (R2 / N9): giving silvasonic-slot-first-boot.service FailureAction=reboot
    # causes systemd to reboot the guest on first-boot failure instead of staying up on slot A.
    disk_fault = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "n9-seeded-fault",
        disk_name="n9-failure-action-reboot",
        with_mark=True,
        microphones_expected=1,
        recording_timeout_s=rec_limit_s,
        confirm_timeout_s=confirm_limit_s,
        mask_recorder_on_slot_a=True,
        first_boot_failure_action="reboot",
    )
    vm_fault = open_rehearsal_vm(disk_fault, case_name="case-n9-ctrl-failure-action-reboot")
    plan_f1 = vm_fault.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_f1.partition_index, plan_f1.tryboot) == (3, False)
    rec_f1 = vm_fault.wait_for_exit(timeout=180.0)
    assert rec_f1.exit_kind == "guest_reset", rec_f1
    vm_fault.close()


@pytest.mark.timeout(600)
def test_case_hw1_first_boot_hardware_bench_passes_and_seeded_fail_blocks_trial(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case HW1 (ADR-0057 §2.6, hw1 R10): bench passes on VM means; seeded fail blocks trial."""
    # 1. Positive path: bench runs with VM-matched hardware_expected, passes, arms slot B, commits.
    disk_ok = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "hw1-pass",
        disk_name="hw1-pass",
        with_mark=True,
        microphones_expected=1,
        hardware_expected=_VM_DEFAULT_HARDWARE_EXPECTED,
    )
    vm_ok = open_rehearsal_vm(disk_ok, case_name="case-hw1-pass")
    plan_a = vm_ok.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)

    # Slot A passes Check 1 + Check 2 + hardware bench and reboots into slot B trial.
    rec_a = vm_ok.wait_for_exit(timeout=300.0)
    assert rec_a.exit_kind == "guest_reset", rec_a

    plan_b = vm_ok.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)

    status_b = vm_ok.wait_for_trial_confirmation(timeout=180.0)
    assert status_b["confirmed_slot"] == "b"
    assert status_b["slots"]["b"]["confirmed_once"] is True

    # Inventory status file exists on the booted station with schema_version 1 and address (M4).
    vm_ok.exec(["systemctl", "start", "silvasonic-hardware-inventory.service"], check=True)
    inv_doc = json.loads(
        vm_ok.exec(["cat", "/run/silvasonic-hardware/status.json"], check=True).stdout
    )
    assert inv_doc["schema_version"] == 1
    assert inv_doc["bootloader"]["build_date"] is not None
    assert any(
        iface.get("has_address") is True for iface in inv_doc.get("network_interfaces", [])
    ), inv_doc["network_interfaces"]

    # Durable bench check persisted on /data/update/hardware-check.json without any fail.
    bench_doc = json.loads(
        vm_ok.exec(["cat", "/data/update/hardware-check.json"], check=True).stdout
    )
    assert bench_doc["schema_version"] == 1
    assert bench_doc["overall"] in ("ok", "warn")
    checks_by_name = {c["name"]: c for c in bench_doc["checks"]}
    assert checks_by_name["bootloader"]["status"] == "ok"
    assert checks_by_name["fan"]["status"] == "skipped"
    assert checks_by_name["microphone"]["status"] == "ok"
    assert checks_by_name["duplicate_medium"]["status"] == "ok"
    assert checks_by_name["recording"]["status"] == "ok"
    vm_ok.shutdown(timeout=60.0)
    assert read_ext4_file_optional(disk_ok, "data", "/update/provisioned.json") is None
    assert read_ext4_file_optional(disk_ok, "data", "/update/hardware-check.json") is not None

    # 2. Seeded fail: expect a PWM fan on the VM (which has none) -> blocks slot B, no reboot.
    seeded_fail_expected = dict(_VM_DEFAULT_HARDWARE_EXPECTED, fan=True)
    disk_fail = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "hw1-seeded-fail",
        disk_name="hw1-seeded-fail",
        with_mark=True,
        microphones_expected=1,
        hardware_expected=seeded_fail_expected,
    )
    vm_fail = open_rehearsal_vm(disk_fail, case_name="case-hw1-seeded-fail")
    plan_fa = vm_fail.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_fa.partition_index, plan_fa.tryboot) == (3, False)

    deadline = time.monotonic() + 300.0
    unit_state = ""
    while time.monotonic() < deadline:
        proc = vm_fail.exec(
            ["systemctl", "show", "silvasonic-slot-first-boot.service", "--property=ActiveState"],
            check=False,
        )
        unit_state = proc.stdout.strip()
        if unit_state == "ActiveState=failed":
            break
        time.sleep(2.0)
    assert unit_state == "ActiveState=failed", unit_state

    mark_fail = json.loads(
        vm_fail.exec(["cat", "/data/update/provisioned.json"], check=True).stdout
    )
    assert mark_fail["state"] == "failed"
    assert mark_fail["failed_check"] == "hardware_fan"

    bench_fail = json.loads(
        vm_fail.exec(["cat", "/data/update/hardware-check.json"], check=True).stdout
    )
    assert bench_fail["overall"] == "fail"
    fail_by_name = {c["name"]: c for c in bench_fail["checks"]}
    assert fail_by_name["fan"]["status"] == "fail"

    st_fail = vm_fail.slot_status()
    assert st_fail["booted_slot"] == "a"
    assert st_fail["autoboot_default_slot"] == "a"
    assert st_fail["slots"]["b"]["confirmed_once"] is False
    assert st_fail["hardware_check"]["overall"] == "fail"

    plain_fail = vm_fail.slot_cmd("status", json_output=False, check=True).stdout
    assert "fan:" in plain_fail and "fan header" in plain_fail
    vm_fail.shutdown(timeout=60.0)

    # Finding 6 / R6: a non-retryable failure (hardware_fan) stays stopped on the next plain boot,
    # and operator `silvasonic-slot activate` recovers it once the expectation is fixed.
    fixed_mark = dict(mark_fail)
    fixed_mark["hardware_expected"] = dict(_VM_DEFAULT_HARDWARE_EXPECTED)
    inject_root_files(
        disk_fail,
        "data",
        files={"/update/provisioned.json": (json.dumps(fixed_mark, indent=2) + "\n").encode()},
        modes={"/update/provisioned.json": 0o600},
    )
    plan_fa2 = vm_fail.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_fa2.partition_index, plan_fa2.tryboot) == (3, False)
    assert vm_fail.slot_status()["booted_slot"] == "a"
    assert vm_fail.slot_status()["slots"]["b"]["confirmed_once"] is False

    vm_fail.slot_cmd("activate", timeout=300.0, check=True)
    assert vm_fail.wait_for_exit(timeout=180.0).exit_kind == "guest_reset"

    plan_fb = vm_fail.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_fb.partition_index, plan_fb.tryboot) == (4, True)
    status_fb = vm_fail.wait_for_trial_confirmation(timeout=180.0)
    assert status_fb["confirmed_slot"] == "b"
    assert status_fb["slots"]["a"]["confirmed_once"] is True
    assert status_fb["slots"]["b"]["confirmed_once"] is True
    vm_fail.shutdown(timeout=60.0)
    assert read_ext4_file_optional(disk_fail, "data", "/update/provisioned.json") is None


@pytest.mark.timeout(600)
def test_case_mic1_missing_microphone_accepted_and_shown(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case MIC1a (ADR-0057 §2.6, mic1 R13): missing mic still confirms slot B and shows state."""
    disk_missing = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "mic1-missing",
        disk_name="mic1-missing",
        with_mark=True,
        microphones_expected=1,
        hardware_expected=_VM_DEFAULT_HARDWARE_EXPECTED,
        recording_timeout_s=20,
        confirm_timeout_s=60,
        mask_vm_usb_mic=True,
    )
    vm = open_rehearsal_vm(disk_missing, case_name="case-mic1-missing")
    plan_a = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)

    # Slot A accepts with 1 missing microphone, runs bench (microphone warn), and reboots to B.
    rec_a = vm.wait_for_exit(timeout=300.0)
    assert rec_a.exit_kind == "guest_reset", rec_a

    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)

    status_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert status_b["confirmed_slot"] == "b"
    assert status_b["autoboot_default_slot"] == "b"
    assert status_b["slots"]["a"]["confirmed_once"] is True
    assert status_b["slots"]["b"]["confirmed_once"] is True
    assert "first_boot" not in status_b

    # R10: status JSON and plain output both show the missing microphone clearly.
    assert status_b["microphone"] == {
        "state": "missing",
        "expected": 1,
        "present": 0,
        "missing": 1,
        "verified": False,
        "remedy": "connect it, recording starts by itself",
    }
    plain_status = vm.slot_cmd("status", json_output=False, check=True).stdout
    mic_lines = [ln for ln in plain_status.splitlines() if ln.startswith("microphone:")]
    assert len(mic_lines) == 1, plain_status
    assert "missing" in mic_lines[0] and "0 of 1" in mic_lines[0]

    # R8: runtime hardware inventory reports audio_devices == [] (not null) and microphones object.
    vm.exec(["systemctl", "start", "silvasonic-hardware-inventory.service"], check=True)
    inv_doc = json.loads(
        vm.exec(["cat", "/run/silvasonic-hardware/status.json"], check=True).stdout
    )
    assert inv_doc["schema_version"] == 1
    assert inv_doc["audio_devices"] == []
    assert inv_doc["microphones"] == {
        "expected": 1,
        "present": 0,
        "missing": 1,
        "verified": False,
    }

    # R4: durable bench result records microphone warn (microphone_missing) and recording skipped.
    bench_doc = json.loads(vm.exec(["cat", "/data/update/hardware-check.json"], check=True).stdout)
    assert bench_doc["overall"] == "warn"
    by_name = {c["name"]: c for c in bench_doc["checks"]}
    assert by_name["microphone"]["status"] == "warn"
    assert by_name["microphone"]["details"]["code"] == "microphone_missing"
    assert by_name["recording"]["status"] == "skipped"

    # R10: update-log.jsonl records the acceptance with the missing-microphone note.
    log_text = vm.exec(["cat", "/data/update/update-log.jsonl"], check=True).stdout
    log_entries = [json.loads(ln) for ln in log_text.splitlines() if ln.strip()]
    assert any(
        entry.get("result") == "confirmed"
        and "missing microphone" in str(entry.get("reason") or "").lower()
        for entry in log_entries
    ), log_entries

    vm.shutdown(timeout=60.0)
    assert read_ext4_file_optional(disk_missing, "data", "/update/provisioned.json") is None


@pytest.mark.timeout(600)
def test_case_mic1_present_non_recording_microphone_still_fails(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case MIC1b (ADR-0057 §2.6, mic1 R13): present USB mic whose Recorder fails still fails."""
    rec_limit_s = 20
    confirm_limit_s = 30
    disk_defect = _build_provisioned_vm_disk(
        slot_rehearsal,
        tmp_path / "mic1-present-defect",
        disk_name="mic1-present-defect",
        with_mark=True,
        microphones_expected=1,
        hardware_expected=_VM_DEFAULT_HARDWARE_EXPECTED,
        recording_timeout_s=rec_limit_s,
        confirm_timeout_s=confirm_limit_s,
        mask_vm_usb_mic=False,
        recorder_dropin_on_slot_a=b"[Service]\nExecStart=\nExecStart=/bin/false\n",
    )
    vm = open_rehearsal_vm(disk_defect, case_name="case-mic1-present-defect")
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)

    deadline = time.monotonic() + rec_limit_s + confirm_limit_s + 60.0
    unit_state = ""
    while time.monotonic() < deadline:
        proc = vm.exec(
            ["systemctl", "show", "silvasonic-slot-first-boot.service", "--property=ActiveState"],
            check=False,
        )
        unit_state = proc.stdout.strip()
        if unit_state == "ActiveState=failed":
            break
        time.sleep(2.0)
    assert unit_state == "ActiveState=failed", unit_state

    # Prove the stand-in USB audio device IS present under D2.
    _assert_guest_has_usb_audio_class(vm)

    mark_doc = json.loads(vm.exec(["cat", "/data/update/provisioned.json"], check=True).stdout)
    assert mark_doc["state"] == "failed"
    assert mark_doc["failed_check"] == "check1_recorder"

    st = vm.slot_status()
    assert st["booted_slot"] == "a"
    assert st["autoboot_default_slot"] == "a"
    assert st["slots"]["b"]["confirmed_once"] is False
    vm.shutdown(timeout=60.0)
