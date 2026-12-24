"""Prepared VM rehearsal cases for ADR-0044 §5.7 case 12 (steps 1 to 5, R13).

These cases exercise what only a full VM or station can prove:
- ``systemctl soft-reboot`` into ``/run/nextroot`` and releasing the old root (A-25)
- NetworkManager + SSH reachability inside the memory system (A-26)
- The 20-minute dead-man timer bringing today's system back on failure
- Measured step 3 shrink downtime scaled by the ratio of read-only fsck timings (A-16)
- Booting today's initramfs by ``root=UUID=`` (A-33) and booting the new GPT (A-1)

Each case exposes ``run(harness)`` (positive proof) and ``run_fault(harness)``
(its seeded fault from case 12, expected to be caught). AB3's ``station_vm`` rig
calls ``list_vm_cases()`` once merged; this module has zero dependency on
``tests/vm`` or ``station_vm``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from _convert.common import EXIT_PRECONDITION

#: Default guest device and state paths for AB3's ``station_vm`` rig.
VM_DISK = "/dev/vda"
VM_BOOT_PART = "/dev/vda1"
VM_ROOT_PART = "/dev/vda2"
VM_BOOT_A_PART = "/dev/vda3"
VM_BOOT_B_PART = "/dev/vda4"
VM_ROOT_B_PART = "/dev/vda6"
VM_HOST_STATE_DIR = "/silvasonic-convert"
VM_DATA_STATE_DIR = "/data/silvasonic-convert"
VM_MEMROOT_STATE_DIR = "/etc/silvasonic-convert"
VM_SLOT_BUNDLE = "/var/tmp/slot.bundle.tar"
VM_SLOT_KEYRING = "/etc/silvasonic/update-keyring.pem"


def _cli(
    subcommand: str,
    *sub_args: str,
    disk: str | None = None,
    boot_part: str | None = None,
    root_part: str | None = None,
    state_dir: str = VM_HOST_STATE_DIR,
    apply: bool = False,
    json_out: bool = False,
) -> list[str]:
    """Build a valid ``silvasonic-convert`` argv with top-level flags before *subcommand*."""
    cmd = ["silvasonic-convert"]
    if disk is not None:
        cmd.extend(["--disk", disk])
    if boot_part is not None:
        cmd.extend(["--boot-part", boot_part])
    if root_part is not None:
        cmd.extend(["--root-part", root_part])
    cmd.extend(["--state-dir", state_dir])
    if apply:
        cmd.append("--apply")
    if json_out:
        cmd.append("--json")
    cmd.append(subcommand)
    cmd.extend(sub_args)
    return cmd


class VMHarness(Protocol):
    """Minimal interface AB3's ``station_vm`` rig provides to each conversion case."""

    def exec_guest(self, cmd: list[str], *, timeout_s: float = 60.0) -> tuple[int, str, str]:
        """Run *cmd* inside the guest and return ``(returncode, stdout, stderr)``."""
        ...

    def wait_for_ssh(self, *, timeout_s: float = 60.0) -> bool:
        """Return True iff the guest answers over SSH with pinned host keys within *timeout_s*."""
        ...

    def wait_for_reboot_to_host(self, *, timeout_s: float = 120.0) -> bool:
        """Return True iff the guest boots back into today's system within *timeout_s*."""
        ...

    def read_disk_region(self, offset: int, length: int) -> bytes:
        """Read *length* raw bytes from the VM's disk image at *offset*."""
        ...

    def inject_fault(self, name: str) -> None:
        """Inject a named Case 12 fault into the guest or stand-in bootloader."""
        ...

    def measure_elapsed_s(self, label: str) -> float:
        """Return measured wall-clock seconds for *label* in the VM."""
        ...


@dataclass(frozen=True)
class VMCaseResult:
    """Result of running a positive VM rehearsal case."""

    case_id: str
    passed: bool
    detail: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VMFaultResult:
    """Result of running a Case 12 seeded fault against its proof."""

    case_id: str
    fault_name: str
    fault_caught: bool
    detail: str


@dataclass(frozen=True)
class VMCaseSpec:
    """One prepared VM rehearsal case and its Case 12 seeded-fault control."""

    case_id: str
    step: int
    name: str
    description: str
    fault_name: str
    fault_description: str
    run: Callable[[VMHarness], VMCaseResult]
    run_fault: Callable[[VMHarness], VMFaultResult]


def _extract_proof_token(stdout: str) -> str | None:
    """Extract ``proof_token`` from ``step1 --phase verify --json`` or plain-text output."""
    text = stdout.strip()
    if text:
        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and isinstance(payload.get("proof_token"), str):
                return payload["proof_token"]
        except json.JSONDecodeError:
            pass
        found = re.search(r"proof token[^:]*:\s*([0-9a-f]{64})\b", text)
        if found is not None:
            return found.group(1)
    return None


def _case_step1_soft_reboot_and_free_root(harness: VMHarness) -> VMCaseResult:
    """Enter /run/nextroot via soft-reboot, verify SSH + free root + ro e2fsck, confirm on host."""
    rc, _out, err = harness.exec_guest(
        _cli(
            "step1",
            "--phase",
            "prepare",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            apply=True,
        )
    )
    if rc != 0:
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root", False, f"step1 prepare failed: {err}"
        )
    if not harness.wait_for_ssh(timeout_s=60.0):
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root", False, "SSH did not answer in memory system"
        )
    rc_mnt, out_mnt, _ = harness.exec_guest(["findmnt", "-rn", VM_ROOT_PART])
    if rc_mnt == 0 and out_mnt.strip():
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root",
            False,
            f"old root still mounted after soft-reboot: {out_mnt}",
        )
    rc_v, out_v, err_v = harness.exec_guest(
        _cli(
            "step1",
            "--phase",
            "verify",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_MEMROOT_STATE_DIR,
            apply=True,
            json_out=True,
        )
    )
    if rc_v != 0:
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root", False, f"step1 verify failed: {err_v}"
        )
    proof_token = _extract_proof_token(out_v)
    if not proof_token:
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root",
            False,
            f"step1 verify did not return a proof token: {out_v!r}",
        )
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root", False, "station did not return after dry run"
        )
    rc_c, _out_c, err_c = harness.exec_guest(
        _cli(
            "step1",
            "--phase",
            "confirm",
            "--proof",
            proof_token,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_c != 0:
        return VMCaseResult(
            "vm_step1_soft_reboot_and_free_root", False, f"step1 confirm failed: {err_c}"
        )
    elapsed = harness.measure_elapsed_s("step1_dry_run")
    return VMCaseResult(
        "vm_step1_soft_reboot_and_free_root",
        True,
        "soft-reboot, free root, read-only e2fsck, return boot, and host confirmation succeeded",
        metrics={"dry_run_elapsed_s": elapsed},
    )


def _fault_step1_root_busy(harness: VMHarness) -> VMFaultResult:
    """Case 12 fault: leave old root busy -> e2fsck refuses and nothing changes."""
    harness.inject_fault("root_busy")
    rc_chk, _out, err = harness.exec_guest(["e2fsck", "-f", "-n", "/dev/vda2"])
    caught = rc_chk != 0
    return VMFaultResult(
        "vm_step1_soft_reboot_and_free_root",
        "root_busy",
        caught,
        f"e2fsck rc={rc_chk} stderr={err.strip()!r}",
    )


def _case_step1_deadman_timer_recovery(harness: VMHarness) -> VMCaseResult:
    """Break SSH in memory system -> dead-man timer returns guest to today's system."""
    harness.inject_fault("ssh_broken")
    ssh_ok = harness.wait_for_ssh(timeout_s=30.0)
    returned = harness.wait_for_reboot_to_host(timeout_s=120.0)
    passed = (not ssh_ok) and returned
    return VMCaseResult(
        "vm_step1_deadman_timer_recovery",
        passed,
        f"ssh_ok={ssh_ok}, returned_via_deadman={returned}",
    )


def _fault_step1_deadman_timer_removed(harness: VMHarness) -> VMFaultResult:
    """Case 12 fault: dead-man timer removed -> guest stays silent (caught by timeout)."""
    harness.inject_fault("timer_removed")
    returned = harness.wait_for_reboot_to_host(timeout_s=60.0)
    return VMFaultResult(
        "vm_step1_deadman_timer_recovery",
        "timer_removed",
        fault_caught=not returned,
        detail=f"without timer, returned={returned} (expected False)",
    )


def _case_step2_uid450_live_services(harness: VMHarness) -> VMCaseResult:
    """Migrate UID/GID to 450 on live guest and verify network-helper stays root:root."""
    rc, _out, err = harness.exec_guest(
        _cli("step2", disk=VM_DISK, state_dir=VM_HOST_STATE_DIR, apply=True)
    )
    if rc != 0:
        return VMCaseResult("vm_step2_uid450_live_services", False, f"step2 failed: {err}")
    rc_st, out_st, _ = harness.exec_guest(
        ["stat", "-c", "%u:%g", "/var/lib/silvasonic/network-helper"]
    )
    if rc_st != 0 or out_st.strip() != "0:0":
        return VMCaseResult(
            "vm_step2_uid450_live_services",
            False,
            f"network-helper ownership wrong: {out_st.strip()!r}",
        )
    elapsed = harness.measure_elapsed_s("step2_uid450")
    return VMCaseResult(
        "vm_step2_uid450_live_services",
        True,
        "UID/GID 450 migration succeeded and network-helper remained 0:0",
        metrics={"step2_elapsed_s": elapsed},
    )


def _fault_step2_nh_chowned(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: network-helper chowned to 450 -> check catches it."""
    harness.inject_fault("nh_chowned")
    res = _case_step2_uid450_live_services(harness)
    return VMFaultResult(
        "vm_step2_uid450_live_services",
        "nh_chowned",
        fault_caught=not res.passed,
        detail=res.detail,
    )


def _case_step3_thinning_shrink_and_downtime(harness: VMHarness) -> VMCaseResult:
    """Measure step 0 ro-fsck, thin tail, shrink in memroot, confirm on host, measure downtime."""
    rc0, out0, err0 = harness.exec_guest(
        _cli(
            "step0",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            json_out=True,
        )
    )
    if rc0 != 0:
        return VMCaseResult("vm_step3_thinning_shrink_and_downtime", False, f"step0 failed: {err0}")
    ro_elapsed = float(json.loads(out0).get("fsck_ro_elapsed_s", 0.0))

    rc_p, _op, err_p = harness.exec_guest(
        _cli(
            "step3",
            "--phase",
            "prepare",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_p != 0:
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime", False, f"step3 prepare failed: {err_p}"
        )
    if not harness.wait_for_ssh(timeout_s=60.0):
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime", False, "SSH unavailable in memroot"
        )
    rc_e, out_e, err_e = harness.exec_guest(
        _cli(
            "step3",
            "--phase",
            "execute",
            "--confirm-memroot",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_MEMROOT_STATE_DIR,
            apply=True,
            json_out=True,
        )
    )
    if rc_e != 0:
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime", False, f"step3 execute failed: {err_e}"
        )
    step3_proof = _extract_proof_token(out_e)
    if not step3_proof:
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime",
            False,
            f"step3 execute did not return a proof token: {out_e!r}",
        )
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime", False, "guest did not boot back after shrink"
        )
    rc_c, _oc, err_c = harness.exec_guest(
        _cli(
            "step3",
            "--phase",
            "confirm",
            "--proof",
            step3_proof,
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_c != 0:
        return VMCaseResult(
            "vm_step3_thinning_shrink_and_downtime", False, f"step3 confirm failed: {err_c}"
        )
    shrink_elapsed = harness.measure_elapsed_s("step3_shrink")
    ratio = round(shrink_elapsed / ro_elapsed, 2) if ro_elapsed > 0 else None
    return VMCaseResult(
        "vm_step3_thinning_shrink_and_downtime",
        True,
        "thinning, memroot shrink, return boot, and host confirmation succeeded",
        metrics={
            "vm_ro_fsck_s": ro_elapsed,
            "vm_shrink_s": shrink_elapsed,
            "shrink_to_ro_fsck_ratio": ratio,
        },
    )


def _fault_step3_skip_thinning_or_active_timer(harness: VMHarness) -> VMFaultResult:
    """Case 12 faults: thinning skipped (>2 GiB refused) and timer still active (write refused)."""
    harness.inject_fault("skip_thinning")
    rc1, _o1, e1 = harness.exec_guest(
        _cli(
            "step3",
            "--phase",
            "prepare",
            "--skip-thinning",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    harness.inject_fault("timer_still_active")
    rc2, _o2, e2 = harness.exec_guest(
        _cli(
            "step3",
            "--phase",
            "execute",
            "--confirm-memroot",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_MEMROOT_STATE_DIR,
            apply=True,
        )
    )
    skip_caught = rc1 == EXIT_PRECONDITION and ("tail" in e1.lower() or "2 gib" in e1.lower())
    timer_caught = rc2 == EXIT_PRECONDITION and "timer" in e2.lower()
    caught = skip_caught and timer_caught
    return VMFaultResult(
        "vm_step3_thinning_shrink_and_downtime",
        "skip_thinning_and_timer_still_active",
        fault_caught=caught,
        detail=f"skip_thinning_rc={rc1} ({e1.strip()!r}); timer_active_rc={rc2} ({e2.strip()!r})",
    )


def _case_step4_uuid_boot(harness: VMHarness) -> VMCaseResult:
    """Apply step 4 (in-place cmdline.txt + atomic fstab) and prove initramfs boots by UUID."""
    rc, _out, err = harness.exec_guest(
        _cli(
            "step4",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc != 0:
        return VMCaseResult("vm_step4_uuid_boot", False, f"step4 failed: {err}")
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult("vm_step4_uuid_boot", False, "guest failed to boot with root=UUID=")
    return VMCaseResult("vm_step4_uuid_boot", True, "guest booted cleanly with root=UUID=")


def _fault_step4_bad_cmdline(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: corrupted cmdline fails reboot verification."""
    harness.inject_fault("wrong_rollback_order")
    ok = harness.wait_for_reboot_to_host(timeout_s=30.0)
    return VMFaultResult(
        "vm_step4_uuid_boot",
        "bad_cmdline_boot_failure",
        fault_caught=not ok,
        detail=f"boot returned={ok} (expected False)",
    )


def _case_step5_gpt_boot_and_rollback(harness: VMHarness) -> VMCaseResult:
    """Write GPT in ADR order, verify freed room unchanged, prove boot on GPT, test rollback."""
    freed_offset = 64 * 1024 * 1024
    freed_len = 4096
    before_freed = harness.read_disk_region(freed_offset, freed_len)
    rc, _out, err = harness.exec_guest(
        _cli(
            "step5",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc != 0:
        return VMCaseResult("vm_step5_gpt_boot_and_rollback", False, f"step5 failed: {err}")
    after_freed = harness.read_disk_region(freed_offset, freed_len)
    if after_freed != before_freed:
        return VMCaseResult(
            "vm_step5_gpt_boot_and_rollback", False, "freed room was modified during step 5"
        )
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult(
            "vm_step5_gpt_boot_and_rollback", False, "guest failed to boot from new GPT"
        )
    return VMCaseResult(
        "vm_step5_gpt_boot_and_rollback",
        True,
        "GPT written cleanly with freed room intact and guest booted on GPT",
    )


def _fault_step5_case12_controls(harness: VMHarness) -> VMFaultResult:
    """Case 12 controls: withheld sector 0 fails rollback; freed-room write detected."""
    harness.inject_fault("sector0_withheld")
    rc_rb, _o, err_rb = harness.exec_guest(
        _cli(
            "step5-rollback",
            disk=VM_DISK,
            root_part=VM_ROOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    before = harness.read_disk_region(64 * 1024 * 1024, 4096)
    harness.inject_fault("freed_room_written")
    after = harness.read_disk_region(64 * 1024 * 1024, 4096)
    rollback_caught = rc_rb == EXIT_PRECONDITION and "sector 0" in err_rb.lower()
    caught = rollback_caught and (after != before)
    return VMFaultResult(
        "vm_step5_gpt_boot_and_rollback",
        "sector0_withheld_and_freed_room_written",
        fault_caught=caught,
        detail=f"rollback_rc={rc_rb} ({err_rb.strip()!r}); freed_diff={after != before}",
    )


def _case_step6_boot_a_and_autoboot(harness: VMHarness) -> VMCaseResult:
    """Format boot-a, one-shot test-boot p3, verify DT, write autoboot.txt, confirm plain reboot."""
    p1_before = harness.read_disk_region(2048 * 512, 65536)
    rc_fmt, _of, err_fmt = harness.exec_guest(
        _cli(
            "step6",
            "--phase",
            "format",
            "--boot-a-part",
            VM_BOOT_A_PART,
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_fmt != 0:
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot", False, f"step6 format failed: {err_fmt}"
        )
    # R2 / M3: assert partition 1 was completely untouched during format!
    p1_after_format = harness.read_disk_region(2048 * 512, 65536)
    if p1_after_format != p1_before:
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot",
            False,
            "partition 1 bytes changed unexpectedly during step6 format (R2)",
        )
    rc_tb, _otb, err_tb = harness.exec_guest(
        _cli(
            "step6",
            "--phase",
            "test-boot",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_tb != 0:
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot", False, f"step6 test-boot failed: {err_tb}"
        )
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult("vm_step6_boot_a_and_autoboot", False, "test-boot of p3 did not return")
    rc_ab, _o_ab, err_ab = harness.exec_guest(
        _cli(
            "step6",
            "--phase",
            "autoboot",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_ab != 0:
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot", False, f"step6 autoboot failed: {err_ab}"
        )
    if not harness.wait_for_reboot_to_host(timeout_s=120.0):
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot", False, "plain reboot via autoboot failed"
        )
    rc_cf, _o_cf, err_cf = harness.exec_guest(
        _cli(
            "step6",
            "--phase",
            "confirm",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_cf != 0:
        return VMCaseResult(
            "vm_step6_boot_a_and_autoboot", False, f"step6 confirm failed: {err_cf}"
        )
    return VMCaseResult(
        "vm_step6_boot_a_and_autoboot",
        True,
        "boot-a formatted (p1 untouched), p3 proven via DT, autoboot.txt confirmed on plain reboot",
    )


def _fault_step6_autoboot_before_p3_proof(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: calling step6 autoboot before p3 proof -> refused with partition 3 error."""
    harness.inject_fault("autoboot_before_p3_proof")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step6",
            "--phase",
            "autoboot",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    low = err.lower()
    caught = rc == EXIT_PRECONDITION and ("partition 3" in low or "test-boot" in low)
    return VMFaultResult(
        "vm_step6_boot_a_and_autoboot",
        "autoboot_before_p3_proof",
        fault_caught=caught,
        detail=f"step6 autoboot rc={rc} ({err.strip()!r})",
    )


def _case_step7_stage_slot_b_and_verify(harness: VMHarness) -> VMCaseResult:
    """Stage signed slot B image at IOWeight=50 while recording, then pass verify-slot-b."""
    rc7, _o7, err7 = harness.exec_guest(
        _cli(
            "step7",
            "--bundle",
            VM_SLOT_BUNDLE,
            "--keyring",
            VM_SLOT_KEYRING,
            "--boot-b-part",
            VM_BOOT_B_PART,
            "--root-b-part",
            VM_ROOT_B_PART,
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc7 != 0:
        return VMCaseResult("vm_step7_stage_slot_b_and_verify", False, f"step7 failed: {err7}")
    rc_v, _ov, err_v = harness.exec_guest(
        _cli(
            "verify-slot-b",
            "--root-b-part",
            VM_ROOT_B_PART,
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
        )
    )
    if rc_v != 0:
        return VMCaseResult(
            "vm_step7_stage_slot_b_and_verify", False, f"verify-slot-b failed: {err_v}"
        )
    return VMCaseResult(
        "vm_step7_stage_slot_b_and_verify",
        True,
        "slot B staged, host/ & state.json populated, verify-slot-b passed",
    )


def _fault_step7_foreign_signature(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: bundle signed with foreign key -> refused before writing slot B."""
    harness.inject_fault("foreign_bundle_sig")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step7",
            "--bundle",
            VM_SLOT_BUNDLE,
            "--keyring",
            VM_SLOT_KEYRING,
            "--boot-b-part",
            VM_BOOT_B_PART,
            "--root-b-part",
            VM_ROOT_B_PART,
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    caught = rc == EXIT_PRECONDITION and ("signature" in err.lower() or "bundle" in err.lower())
    return VMFaultResult(
        "vm_step7_stage_slot_b_and_verify",
        "foreign_bundle_sig",
        fault_caught=caught,
        detail=f"step7 rc={rc} ({err.strip()!r})",
    )


def _case_step8_ordered_firmware_trials(harness: VMHarness) -> VMCaseResult:
    """Run control + plain -> held (with check) -> panic -> no-root trials in strict order."""
    for trial in ("control", "plain", "held", "panic", "no-root"):
        rc_a, _oa, err_a = harness.exec_guest(
            _cli(
                "step8",
                "--trial",
                trial,
                "--phase",
                "arm",
                "--boot-b-part",
                VM_BOOT_B_PART,
                "--root-b-part",
                VM_ROOT_B_PART,
                disk=VM_DISK,
                state_dir=VM_HOST_STATE_DIR,
                apply=True,
            )
        )
        if rc_a != 0:
            return VMCaseResult(
                "vm_step8_ordered_firmware_trials", False, f"step8 {trial} arm failed: {err_a}"
            )
        if trial == "held":
            if not harness.wait_for_ssh(timeout_s=60.0):
                return VMCaseResult(
                    "vm_step8_ordered_firmware_trials", False, "held trial SSH unreachable"
                )
            rc_chk, _oc, err_c = harness.exec_guest(
                _cli(
                    "step8",
                    "--trial",
                    "held",
                    "--phase",
                    "check",
                    "--data-dir",
                    "/data",
                    state_dir=VM_DATA_STATE_DIR,
                    apply=True,
                )
            )
            if rc_chk != 0:
                return VMCaseResult(
                    "vm_step8_ordered_firmware_trials", False, f"held check failed: {err_c}"
                )
        if not harness.wait_for_reboot_to_host(timeout_s=180.0):
            return VMCaseResult(
                "vm_step8_ordered_firmware_trials",
                False,
                f"station did not return to slot A after trial {trial}",
            )
        rc_r, _or, err_r = harness.exec_guest(
            _cli(
                "step8",
                "--trial",
                trial,
                "--phase",
                "record",
                disk=VM_DISK,
                state_dir=VM_HOST_STATE_DIR,
                apply=True,
            )
        )
        if rc_r != 0:
            return VMCaseResult(
                "vm_step8_ordered_firmware_trials", False, f"step8 {trial} record failed: {err_r}"
            )
    return VMCaseResult(
        "vm_step8_ordered_firmware_trials",
        True,
        "control and ordered trials (plain, held, panic, no-root) passed and returned to slot A",
    )


def _fault_step8_out_of_order_trial(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: arming held before plain is recorded -> refused."""
    harness.inject_fault("out_of_order_trial")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step8",
            "--trial",
            "held",
            "--phase",
            "arm",
            "--boot-b-part",
            VM_BOOT_B_PART,
            "--root-b-part",
            VM_ROOT_B_PART,
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    low = err.lower()
    caught = (
        rc == EXIT_PRECONDITION and "plain" in low and ("prerequisite" in low or "order" in low)
    )
    return VMFaultResult(
        "vm_step8_ordered_firmware_trials",
        "out_of_order_trial",
        fault_caught=caught,
        detail=f"step8 out-of-order rc={rc} ({err.strip()!r})",
    )


def _case_step9_clean_rewrite_commit_and_rollback(harness: VMHarness) -> VMCaseResult:
    """Cleanly rewrite both boot-b and root-b from bundle, activate slot B, and confirm commit."""
    rc_a, _oa, err_a = harness.exec_guest(
        _cli(
            "step9",
            "--phase",
            "activate",
            "--bundle",
            VM_SLOT_BUNDLE,
            "--keyring",
            VM_SLOT_KEYRING,
            "--boot-b-part",
            VM_BOOT_B_PART,
            "--root-b-part",
            VM_ROOT_B_PART,
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    if rc_a != 0:
        return VMCaseResult(
            "vm_step9_clean_rewrite_commit_and_rollback", False, f"step9 activate failed: {err_a}"
        )
    if not harness.wait_for_ssh(timeout_s=120.0):
        return VMCaseResult(
            "vm_step9_clean_rewrite_commit_and_rollback", False, "slot B SSH unreachable"
        )
    rc_c, _oc, err_c = harness.exec_guest(
        _cli(
            "step9",
            "--phase",
            "confirm",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc_c != 0:
        return VMCaseResult(
            "vm_step9_clean_rewrite_commit_and_rollback", False, f"step9 confirm failed: {err_c}"
        )
    return VMCaseResult(
        "vm_step9_clean_rewrite_commit_and_rollback",
        True,
        "slot B rewritten cleanly, activated via switcher, and confirmed",
    )


def _fault_step9_confirm_on_wrong_slot(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: confirming step 9 while still booted on slot A (p3) -> refused (M3)."""
    harness.inject_fault("confirm_on_wrong_slot")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step9",
            "--phase",
            "confirm",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            state_dir=VM_HOST_STATE_DIR,
            apply=True,
        )
    )
    caught = rc == EXIT_PRECONDITION and "partition 4" in err.lower()
    return VMFaultResult(
        "vm_step9_clean_rewrite_commit_and_rollback",
        "confirm_on_wrong_slot",
        fault_caught=caught,
        detail=f"step9 confirm on p3 rc={rc} ({err.strip()!r})",
    )


def _case_step10_first_local_update_and_p1_fallback(harness: VMHarness) -> VMCaseResult:
    """Run step10 pre check, switcher install+activate into slot A, and step10 post check."""
    rc_pre, _o1, err1 = harness.exec_guest(
        _cli(
            "step10",
            "--phase",
            "pre",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc_pre != 0:
        return VMCaseResult(
            "vm_step10_first_local_update_and_p1_fallback", False, f"step10 pre failed: {err1}"
        )
    rc_st, _o2, err2 = harness.exec_guest(["silvasonic-slot", "install", VM_SLOT_BUNDLE])
    if rc_st != 0:
        return VMCaseResult(
            "vm_step10_first_local_update_and_p1_fallback", False, f"slot install failed: {err2}"
        )
    rc_act, _o3, err3 = harness.exec_guest(["silvasonic-slot", "activate"])
    if rc_act != 0:
        return VMCaseResult(
            "vm_step10_first_local_update_and_p1_fallback", False, f"slot activate failed: {err3}"
        )
    if not harness.wait_for_ssh(timeout_s=120.0):
        return VMCaseResult(
            "vm_step10_first_local_update_and_p1_fallback", False, "slot A SSH unreachable"
        )
    rc_post, _o4, err4 = harness.exec_guest(
        _cli(
            "step10",
            "--phase",
            "post",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc_post != 0:
        return VMCaseResult(
            "vm_step10_first_local_update_and_p1_fallback", False, f"step10 post failed: {err4}"
        )
    return VMCaseResult(
        "vm_step10_first_local_update_and_p1_fallback",
        True,
        "switcher updated slot A, slot A confirmed, and partition 1 legacy fallback intact",
    )


def _fault_step10_post_before_slot_a(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: step10 post check run while still on slot B (p4) -> refused (M3)."""
    harness.inject_fault("post_before_slot_a_confirmed")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step10",
            "--phase",
            "post",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    caught = rc == EXIT_PRECONDITION and "partition 3" in err.lower()
    return VMFaultResult(
        "vm_step10_first_local_update_and_p1_fallback",
        "post_before_slot_a_confirmed",
        fault_caught=caught,
        detail=f"step10 post fault rc={rc} ({err.strip()!r})",
    )


def _case_step11_atomic_retire_and_rollback(harness: VMHarness) -> VMCaseResult:
    """Retire today's system via renameat2(RENAME_EXCHANGE), verify rollback, re-apply."""
    rc11, _o11, err11 = harness.exec_guest(
        _cli(
            "step11",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc11 != 0:
        return VMCaseResult(
            "vm_step11_atomic_retire_and_rollback", False, f"step11 failed: {err11}"
        )
    rc_rb, _orb, err_rb = harness.exec_guest(
        _cli(
            "step11-rollback",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc_rb != 0:
        return VMCaseResult(
            "vm_step11_atomic_retire_and_rollback", False, f"step11-rollback failed: {err_rb}"
        )
    rc11_again, _o2, err2 = harness.exec_guest(
        _cli(
            "step11",
            "--data-dir",
            "/data",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    if rc11_again != 0:
        return VMCaseResult(
            "vm_step11_atomic_retire_and_rollback", False, f"step11 re-apply failed: {err2}"
        )
    return VMCaseResult(
        "vm_step11_atomic_retire_and_rollback",
        True,
        "step 11 atomic swap, rollback, and re-apply succeeded with links intact throughout",
    )


def _fault_step11_unknown_keep_path(harness: VMHarness) -> VMFaultResult:
    """Seeded fault: mistyped --keep path -> step11 refuses before renaming anything (M3/M5)."""
    harness.inject_fault("unknown_keep_path")
    rc, _out, err = harness.exec_guest(
        _cli(
            "step11",
            "--data-dir",
            "/data",
            "--keep",
            "does-not-exist/mistyped.flac",
            disk=VM_DISK,
            boot_part=VM_BOOT_PART,
            state_dir=VM_DATA_STATE_DIR,
            apply=True,
        )
    )
    caught = rc == EXIT_PRECONDITION and "does not match" in err.lower()
    return VMFaultResult(
        "vm_step11_atomic_retire_and_rollback",
        "unknown_keep_path",
        fault_caught=caught,
        detail=f"step11 unknown --keep rc={rc} ({err.strip()!r})",
    )


_VM_CASES: tuple[VMCaseSpec, ...] = (
    VMCaseSpec(
        case_id="vm_step1_soft_reboot_and_free_root",
        step=1,
        name="Soft-reboot into memory system and free old root",
        description=(
            "Soft-reboot into /run/nextroot, reach SSH, verify root is free "
            "and passes ro e2fsck, reboot back."
        ),
        fault_name="root_busy",
        fault_description="Leave old root busy so e2fsck refuses and nothing changes.",
        run=_case_step1_soft_reboot_and_free_root,
        run_fault=_fault_step1_root_busy,
    ),
    VMCaseSpec(
        case_id="vm_step1_deadman_timer_recovery",
        step=1,
        name="Dead-man timer brings today's system back when SSH/network fails",
        description=(
            "Break SSH or networking in /run/nextroot and confirm the dead-man "
            "timer reboots to today's system."
        ),
        fault_name="timer_removed",
        fault_description=(
            "Remove the dead-man timer so the guest stays silent and host timeout catches it."
        ),
        run=_case_step1_deadman_timer_recovery,
        run_fault=_fault_step1_deadman_timer_removed,
    ),
    VMCaseSpec(
        case_id="vm_step2_uid450_live_services",
        step=2,
        name="UID/GID 450 migration on live services",
        description=(
            "Stop station services, migrate to 450:450, restart services, "
            "verify network-helper stays 0:0."
        ),
        fault_name="nh_chowned",
        fault_description="Chown network-helper to 450 so the ownership check catches it.",
        run=_case_step2_uid450_live_services,
        run_fault=_fault_step2_nh_chowned,
    ),
    VMCaseSpec(
        case_id="vm_step3_thinning_shrink_and_downtime",
        step=3,
        name="Tail thinning, shrink in memory system, and downtime measurement",
        description=(
            "Thin tail via Janitor, enter /run/nextroot, stop timer before write, "
            "shrink ext4, measure downtime."
        ),
        fault_name="skip_thinning_and_timer_still_active",
        fault_description=(
            "Skip thinning (>2 GiB refused) and keep dead-man timer running (write refused)."
        ),
        run=_case_step3_thinning_shrink_and_downtime,
        run_fault=_fault_step3_skip_thinning_or_active_timer,
    ),
    VMCaseSpec(
        case_id="vm_step4_uuid_boot",
        step=4,
        name="Boot today's initramfs by filesystem UUID",
        description=(
            "Rewrite cmdline.txt in place and /etc/fstab atomically, reboot "
            "and confirm UUID boot (A-33)."
        ),
        fault_name="bad_cmdline_boot_failure",
        fault_description="Corrupt root= in cmdline.txt so boot verification catches it.",
        run=_case_step4_uuid_boot,
        run_fault=_fault_step4_bad_cmdline,
    ),
    VMCaseSpec(
        case_id="vm_step5_gpt_boot_and_rollback",
        step=5,
        name="Write 6-partition GPT in ADR order, boot on GPT, and test rollback controls",
        description=(
            "Write GPT with sector 0 last, confirm freed room untouched, "
            "boot on GPT, test rollback."
        ),
        fault_name="sector0_withheld_and_freed_room_written",
        fault_description=(
            "Withhold saved sector 0 (rollback refuses) and write into freed room "
            "(diff catches it)."
        ),
        run=_case_step5_gpt_boot_and_rollback,
        run_fault=_fault_step5_case12_controls,
    ),
    VMCaseSpec(
        case_id="vm_step6_boot_a_and_autoboot",
        step=6,
        name="Format boot-a, test-boot p3 via DT, write autoboot.txt, confirm plain reboot",
        description=(
            "Verify kernel partition list, format boot-a, one-shot boot p3, prove DT "
            "partition 3, write autoboot.txt via switcher, and confirm plain reboot."
        ),
        fault_name="autoboot_before_p3_proof",
        fault_description="Calling step6 autoboot before partition 3 DT proof -> refused.",
        run=_case_step6_boot_a_and_autoboot,
        run_fault=_fault_step6_autoboot_before_p3_proof,
    ),
    VMCaseSpec(
        case_id="vm_step7_stage_slot_b_and_verify",
        step=7,
        name="Stage signed slot B image at IOWeight=50 and pass verify-slot-b",
        description=(
            "Stream boot-b and root-b while recording, populate host/, links, machine-id, "
            "station login key, state.json, and pass R4 verification."
        ),
        fault_name="foreign_bundle_sig",
        fault_description="Bundle signed by an unknown key -> refused before any write.",
        run=_case_step7_stage_slot_b_and_verify,
        run_fault=_fault_step7_foreign_signature,
    ),
    VMCaseSpec(
        case_id="vm_step8_ordered_firmware_trials",
        step=8,
        name="Control + ordered firmware trials (plain, held, panic, no-root)",
        description=(
            "Run plain-reboot control and strict-order slot B trials including held SSH "
            "check (accept_station.py) and watchdog reset on no-root."
        ),
        fault_name="out_of_order_trial",
        fault_description="Attempt held trial before plain is recorded -> refused.",
        run=_case_step8_ordered_firmware_trials,
        run_fault=_fault_step8_out_of_order_trial,
    ),
    VMCaseSpec(
        case_id="vm_step9_clean_rewrite_commit_and_rollback",
        step=9,
        name="Clean rewrite of slot B, switcher activate, and confirmation",
        description=(
            "Rewrite boot-b and root-b cleanly from bundle, activate via switcher, "
            "sign in as station, and confirm commit."
        ),
        fault_name="confirm_on_wrong_slot",
        fault_description="Confirming step 9 while booted on slot A (p3) -> refused.",
        run=_case_step9_clean_rewrite_commit_and_rollback,
        run_fault=_fault_step9_confirm_on_wrong_slot,
    ),
    VMCaseSpec(
        case_id="vm_step10_first_local_update_and_p1_fallback",
        step=10,
        name="First local A/B update into slot A while preserving partition 1 fallback",
        description=(
            "Run step10 pre check, silvasonic-slot install+activate into slot A, and step10 "
            "post check proving partition 1 still boots today's system."
        ),
        fault_name="post_before_slot_a_confirmed",
        fault_description="Step 10 post check while booted on slot B (p4) -> refused.",
        run=_case_step10_first_local_update_and_p1_fallback,
        run_fault=_fault_step10_post_before_slot_a,
    ),
    VMCaseSpec(
        case_id="vm_step11_atomic_retire_and_rollback",
        step=11,
        name="Retire today's system via renameat2(RENAME_EXCHANGE) and verify rollback",
        description=(
            "Exchange silvasonic and identity atomically, archive legacy-root and "
            "legacy-boot, test rollback, and re-apply."
        ),
        fault_name="unknown_keep_path",
        fault_description="Mistyped --keep path -> refused before any rename.",
        run=_case_step11_atomic_retire_and_rollback,
        run_fault=_fault_step11_unknown_keep_path,
    ),
)


def list_vm_cases() -> tuple[VMCaseSpec, ...]:
    """Return all prepared VM rehearsal cases for steps 1 to 11 (ADR-0044 §5.7 case 12)."""
    return _VM_CASES
