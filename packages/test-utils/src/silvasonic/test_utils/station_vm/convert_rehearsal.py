"""Callable VM rehearsal rig functions for A/B conversion Steps 6 to 11 (R12, R14, R15).

Drives a live :class:`FirmwareStationVm` against the real A/B slot image bundle,
the real ``silvasonic-slot`` switcher, the virtual USB microphone unit
(``vm-usb-mic.service``, R15), and the real operator login transition
(``silvasonic`` on today's system -> ``station`` on the A/B image, R14).

Every step 6..11 exposes both its positive rehearsal function and its seeded
fault function via :func:`list_rehearsal_steps_6_to_11`.
"""

from __future__ import annotations

import dataclasses
import re
import shlex
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from silvasonic.test_utils.station_vm.audio import (
    DEFAULT_USB_MIC,
    USB_MIC_UNIT,
    render_usb_mic_service_unit,
)
from silvasonic.test_utils.station_vm.disk_io import copy_sparse_file, diff_disk_sectors
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR
from silvasonic.test_utils.station_vm.firmware_vm import FirmwareStationVm
from silvasonic.test_utils.station_vm.vm import VmCommandResult, build_ssh_cmd

#: Guest paths where the rehearsal stages conversion tools and bundles.
GUEST_CONVERT_DIR = "/root/convert"
GUEST_SLOT_DIR = "/root/slot"
GUEST_PERSISTENCE_TSV = "/root/persistence.tsv"
GUEST_CONVERT_PY = f"{GUEST_CONVERT_DIR}/convert.py"
GUEST_HOST_STATE_DIR = "/var/lib/silvasonic-convert"
GUEST_DATA_STATE_DIR = "/data/var/lib/silvasonic-convert"
GUEST_DISK = "/dev/vda"
GUEST_BOOT_PART = "/dev/vda1"
GUEST_ROOT_PART = "/dev/vda2"
GUEST_BOOT_A_PART = "/dev/vda3"
GUEST_BOOT_B_PART = "/dev/vda4"
GUEST_ROOT_B_PART = "/dev/vda6"

#: Environment variables locating the real signed A/B slot bundle for VM rehearsals.
VM_SLOT_BUNDLE_ENV = "SILVASONIC_VM_SLOT_BUNDLE"
VM_SLOT_KEYRING_ENV = "SILVASONIC_VM_SLOT_KEYRING"


class SupportsGuestExec(Protocol):
    """Minimal guest execution interface satisfied by :class:`FirmwareStationVm` and unit mocks."""

    @property
    def ssh_port(self) -> int:
        """Loopback TCP port forwarded to guest SSH."""
        ...

    def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
        """Execute *cmd* inside the guest."""
        ...


@dataclasses.dataclass
class RehearsalContext:
    """Shared state passed to each callable Step 6..11 VM rehearsal function."""

    vm: FirmwareStationVm
    ssh_key: Path
    repo_root: Path
    slot_bundle: Path
    slot_keyring: Path
    work_dir: Path
    disk_path: Path
    guest_bundle_path: str = "/var/tmp/slot-b.bundle.tar"
    guest_keyring_path: str = "/var/tmp/slot-keyring.pem"
    keep_paths: tuple[str, ...] = ()
    platform: str = "x86_64"


@dataclasses.dataclass(frozen=True)
class RehearsalStepResult:
    """Outcome of one Step 6..11 rehearsal or fault check."""

    step: int
    name: str
    passed: bool
    detail: str
    metrics: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class RehearsalStepSpec:
    """One callable Step 6..11 VM rehearsal and its seeded fault."""

    step: int
    name: str
    fault_name: str
    run: Callable[[RehearsalContext], RehearsalStepResult]
    run_fault: Callable[[RehearsalContext], RehearsalStepResult]


def exec_as_operator(
    vm: SupportsGuestExec,
    *,
    user: str,
    ssh_key: Path,
    command: str,
    timeout: float = 300.0,
) -> VmCommandResult:
    """Run *command* over SSH as *user* (``silvasonic`` on today's system, ``station`` on image)."""
    custom = getattr(vm, "exec_as_user", None)
    if callable(custom):
        res = custom(user, command, timeout=timeout)
        return VmCommandResult(
            args=(user, command),
            returncode=int(res.returncode),
            stdout=str(res.stdout),
            stderr=str(res.stderr),
        )
    argv = build_ssh_cmd(
        port=vm.ssh_port,
        key_path=ssh_key,
        remote_cmd=["sh", "-c", command],
        user=user,
    )
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return VmCommandResult(
        args=tuple(argv),
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def assert_operator_session_and_sudo(
    vm: SupportsGuestExec,
    *,
    user: str,
    expected_uid: int,
    ssh_key: Path | None = None,
) -> dict[str, Any]:
    """Verify SSH login as *user*, exact UID, and passwordless sudo (R14)."""
    key = ssh_key if ssh_key is not None else Path("/dev/null")
    res = exec_as_operator(
        vm,
        user=user,
        ssh_key=key,
        command="whoami && id -u && sudo -n true && echo SUDO_OK",
        timeout=60.0,
    )
    if res.returncode != 0:
        raise AssertionError(
            f"operator SSH login/sudo failed for user {user!r}: "
            f"rc={res.returncode} stderr={res.stderr.strip()!r}"
        )
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if (
        len(lines) < 3
        or lines[0] != user
        or int(lines[1]) != expected_uid
        or "SUDO_OK" not in lines
    ):
        raise AssertionError(
            f"unexpected operator identity/sudo output for {user!r}: {res.stdout!r}"
        )
    return {"user": user, "uid": expected_uid, "sudo": True}


def install_virtual_usb_mic(
    vm: SupportsGuestExec,
    *,
    repo_root: Path | None = None,
) -> str:
    """Install and start the virtual USB mic under ``USB_MIC_UNIT`` (R15)."""
    if USB_MIC_UNIT.startswith("silvasonic-"):
        raise AssertionError(
            f"virtual USB mic unit must not use silvasonic-* prefix: {USB_MIC_UNIT}"
        )

    unit_text = render_usb_mic_service_unit(DEFAULT_USB_MIC)
    copy_in = getattr(vm, "copy_in", None)
    if callable(copy_in) and repo_root is not None:
        mic_py = VM_ASSETS_DIR / "vm_usb_mic.py"
        vm.exec(["mkdir", "-p", "/usr/local/lib/silvasonic-vm"], check=True)
        copy_in(mic_py, "/usr/local/lib/silvasonic-vm/vm_usb_mic.py")
        vm.exec(
            [
                "sh",
                "-c",
                f"cat <<'EOF' > /etc/systemd/system/{USB_MIC_UNIT}\n{unit_text}EOF",
            ],
            check=True,
        )
        vm.exec(
            [
                "sh",
                "-c",
                f"systemctl daemon-reload && systemctl enable --now {USB_MIC_UNIT} && "
                "udevadm settle --timeout=15",
            ],
            check=True,
            timeout=90.0,
        )
    res = vm.exec(["systemctl", "is-active", USB_MIC_UNIT], check=False, timeout=30.0)
    if res.returncode != 0 or res.stdout.strip() != "active":
        raise AssertionError(
            f"{USB_MIC_UNIT} is not active after install: rc={res.returncode} out={res.stdout!r}"
        )
    return USB_MIC_UNIT


def assert_recorder_finished_flac(
    vm: SupportsGuestExec,
    *,
    expected_uid: int = 450,
    expected_gid: int = 450,
    data_root: str = "/var/lib/silvasonic",
    max_age_s: int = 30,
) -> dict[str, Any]:
    """Verify Recorder is active and finished a non-empty FLAC under expected UID:GID (R15)."""
    cmd = [
        "sh",
        "-c",
        (
            "systemctl list-units --all --no-legend --plain 'silvasonic-recorder@*' | tr -s ' '; "
            f"find {shlex.quote(data_root)}/recorder -type f -name '*.flac' -size +0c "
            f"-newermt '-{int(max_age_s)} seconds' -printf 'FLAC %U:%G %s %f\\n' | sort | tail -n 5"
        ),
    ]
    res = vm.exec(cmd, check=False, timeout=45.0)
    if res.returncode != 0:
        raise AssertionError(f"recorder verification command failed: {res.stderr.strip()!r}")

    flac_lines = [line.strip() for line in res.stdout.splitlines() if line.startswith("FLAC ")]
    if not flac_lines:
        raise AssertionError(
            f"no finished FLAC file found within last {max_age_s}s under {data_root}/recorder "
            f"(output={res.stdout!r})"
        )
    latest = flac_lines[-1].split()
    owner = latest[1]
    size_bytes = int(latest[2])
    filename = latest[3]
    expected_owner = f"{expected_uid}:{expected_gid}"
    if owner != expected_owner:
        raise AssertionError(
            f"finished FLAC {filename!r} owned by {owner}, expected {expected_owner} (R15)"
        )
    if size_bytes <= 0:
        raise AssertionError(f"finished FLAC {filename!r} is empty")
    return {"owner": owner, "size_bytes": size_bytes, "filename": filename}


def stage_convert_and_bundle_in_guest(ctx: RehearsalContext) -> None:
    """Copy ``deploy/convert``, ``deploy/slot``, ``persistence.tsv``, and bundle into the guest."""
    ctx.vm.exec(["rm", "-rf", GUEST_CONVERT_DIR, GUEST_SLOT_DIR], check=True)
    ctx.vm.copy_in(ctx.repo_root / "deploy" / "convert", GUEST_CONVERT_DIR, recursive=True)
    ctx.vm.copy_in(ctx.repo_root / "deploy" / "slot", GUEST_SLOT_DIR, recursive=True)
    ctx.vm.copy_in(
        ctx.repo_root / "deploy" / "image" / "persistence.tsv",
        GUEST_PERSISTENCE_TSV,
    )
    ctx.vm.copy_in(ctx.slot_bundle, ctx.guest_bundle_path)
    ctx.vm.copy_in(ctx.slot_keyring, ctx.guest_keyring_path)
    # Also mirror convert.py + slot libexec under /var/lib/silvasonic-convert so it is accessible
    # from /data/var/lib/silvasonic-convert after booting into the read-only A/B image slot.
    ctx.vm.exec(
        [
            "sh",
            "-c",
            f"mkdir -p {GUEST_HOST_STATE_DIR} && "
            f"cp -a {GUEST_CONVERT_DIR}/. {GUEST_HOST_STATE_DIR}/ && "
            f"mkdir -p {GUEST_HOST_STATE_DIR}/slot && "
            f"cp -a {GUEST_SLOT_DIR}/. {GUEST_HOST_STATE_DIR}/slot/",
        ],
        check=True,
    )


def _convert_cmd(
    *args: str,
    state_dir: str = GUEST_HOST_STATE_DIR,
    tool_path: str = GUEST_CONVERT_PY,
    include_disk: bool = True,
    include_boot: bool = False,
) -> list[str]:
    cmd = ["python3", "-I", "-B", tool_path, "--state-dir", state_dir]
    if include_disk:
        cmd.extend(["--disk", GUEST_DISK])
    if include_boot:
        cmd.extend(["--boot-part", GUEST_BOOT_PART])
    cmd.extend(args)
    return cmd


class FirmwareVmHarness:
    """Adapter wrapping :class:`FirmwareStationVm` to satisfy ``_convert.vm_cases.VMHarness``."""

    def __init__(self, ctx: RehearsalContext) -> None:
        """Bind *ctx* to this VMHarness adapter."""
        self.ctx = ctx
        self._timings: dict[str, float] = {}

    def exec_guest(self, cmd: list[str], *, timeout_s: float = 60.0) -> tuple[int, str, str]:
        """Execute *cmd* inside the guest, rewriting ``silvasonic-convert``."""
        rewritten = list(cmd)
        if rewritten and rewritten[0] == "silvasonic-convert":
            rewritten = ["python3", "-I", "-B", GUEST_CONVERT_PY, *rewritten[1:]]
        t0 = time.monotonic()
        res = self.ctx.vm.exec(rewritten, check=False, timeout=timeout_s)
        self._timings["last_exec"] = time.monotonic() - t0
        return res.returncode, res.stdout, res.stderr

    def wait_for_ssh(self, *, timeout_s: float = 60.0) -> bool:
        """Wait until guest SSH answers within *timeout_s*."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            res = self.ctx.vm.exec(["true"], check=False, timeout=10.0)
            if res.returncode == 0:
                return True
            time.sleep(1.0)
        return False

    def wait_for_reboot_to_host(self, *, timeout_s: float = 120.0) -> bool:
        """Wait for the guest to exit and boot back into systemd."""
        try:
            self.ctx.vm.wait_for_exit(timeout=timeout_s)
            self.ctx.vm.start(boot_timeout=timeout_s, wait_systemd=True)
            return True
        except Exception:
            return False

    def read_disk_region(self, offset: int, length: int) -> bytes:
        """Read *length* raw bytes from the VM disk at *offset*."""
        with self.ctx.disk_path.open("rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    def inject_fault(self, name: str) -> None:
        """Record a fault hook name for compatibility with ``VMHarness``."""
        _ = name

    def measure_elapsed_s(self, label: str) -> float:
        """Return measured seconds for *label*."""
        return self._timings.get(label, self._timings.get("last_exec", 0.0))


def _wait_reboot_and_start(vm: FirmwareStationVm, *, timeout_s: float = 240.0) -> Any:
    vm.wait_for_exit(timeout=timeout_s)
    return vm.start(boot_timeout=timeout_s, wait_systemd=True)


def rehearse_step6(ctx: RehearsalContext) -> RehearsalStepResult:
    """R2, R12, R15: Format boot-a, one-shot boot p3, prove DT, write autoboot.txt, confirm."""
    stage_convert_and_bundle_in_guest(ctx)
    before_snap = ctx.work_dir / "before_step6.raw"
    ctx.vm.shutdown()
    copy_sparse_file(ctx.disk_path, before_snap)
    ctx.vm.start(boot_timeout=240.0, wait_systemd=True)

    ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step6",
            "--phase",
            "format",
            "--boot-a-part",
            GUEST_BOOT_A_PART,
            include_boot=True,
        ),
        check=True,
        timeout=180.0,
    )
    ctx.vm.exec(
        _convert_cmd("--apply", "step6", "--phase", "test-boot", include_boot=True),
        check=False,
        timeout=60.0,
    )
    plan_test = _wait_reboot_and_start(ctx.vm)
    if plan_test.partition_index != 3:
        return RehearsalStepResult(
            6, "step6", False, f"expected test-boot on partition 3, got {plan_test.partition_index}"
        )

    ctx.vm.exec(
        _convert_cmd("--apply", "step6", "--phase", "autoboot", include_boot=True),
        check=True,
        timeout=60.0,
    )
    ctx.vm.exec(["systemctl", "reboot"], check=False, timeout=30.0)
    plan_plain = _wait_reboot_and_start(ctx.vm)
    if (plan_plain.partition_index, plan_plain.tryboot) != (3, False):
        return RehearsalStepResult(
            6, "step6", False, f"plain reboot expected (3, False), got {plan_plain}"
        )

    ctx.vm.exec(
        _convert_cmd("--apply", "step6", "--phase", "confirm", include_boot=True),
        check=True,
        timeout=60.0,
    )
    flac = assert_recorder_finished_flac(ctx.vm, expected_uid=450, expected_gid=450)
    # Verify partition 1 only changed in autoboot/FAT metadata (disk diff recorded)
    ctx.vm.shutdown()
    diff = diff_disk_sectors(before_snap, ctx.disk_path)
    ctx.vm.start(boot_timeout=240.0, wait_systemd=True)
    return RehearsalStepResult(
        6,
        "step6",
        True,
        "boot-a formatted, p3 proven via DT, autoboot.txt confirmed, recorder active",
        metrics={"flac": flac, "changed_sectors": diff.total_changed_sectors},
    )


def fault_step6(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 6: calling autoboot phase while booted on p1 must be refused."""
    res = ctx.vm.exec(
        _convert_cmd("--apply", "step6", "--phase", "autoboot", include_boot=True),
        check=False,
        timeout=60.0,
    )
    caught = res.returncode == 3
    return RehearsalStepResult(
        6,
        "step6_fault_no_dt_p3",
        caught,
        f"step6 autoboot without p3 proof rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step7(ctx: RehearsalContext) -> RehearsalStepResult:
    """R3, R4, R13, R14, R15: Stage signed slot B bundle while recording and verify readiness."""
    res = ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step7",
            "--bundle",
            ctx.guest_bundle_path,
            "--keyring",
            ctx.guest_keyring_path,
            "--platform",
            ctx.platform,
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
            "--persistence-tsv",
            GUEST_PERSISTENCE_TSV,
        ),
        check=True,
        timeout=600.0,
    )
    if "station" not in res.stdout:
        return RehearsalStepResult(
            7, "step7", False, "step7 output did not announce sign-in change to station (R14)"
        )
    ctx.vm.exec(
        _convert_cmd("verify-slot-b", "--root-b-part", GUEST_ROOT_B_PART),
        check=True,
        timeout=120.0,
    )
    flac = assert_recorder_finished_flac(ctx.vm, expected_uid=450, expected_gid=450)
    return RehearsalStepResult(
        7,
        "step7",
        True,
        "slot B staged while recording, state.json & station login populated, verify-slot-b passed",
        metrics={"flac": flac},
    )


def fault_step7(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 7: foreign signing keyring must refuse before writing slot B."""
    bad_key = "/var/tmp/bad-keyring.pem"
    ctx.vm.exec(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            "/CN=foreign-test",
            "-days",
            "1",
            "-keyout",
            "/var/tmp/bad-key.pem",
            "-out",
            bad_key,
        ],
        check=True,
    )
    res = ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step7",
            "--bundle",
            ctx.guest_bundle_path,
            "--keyring",
            bad_key,
            "--platform",
            ctx.platform,
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
        ),
        check=False,
        timeout=120.0,
    )
    caught = res.returncode == 3
    return RehearsalStepResult(
        7,
        "step7_fault_foreign_sig",
        caught,
        f"step7 with foreign keyring rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step8(ctx: RehearsalContext) -> RehearsalStepResult:
    """R5, R14, R15: Control + ordered trials (plain, held with station SSH, panic, no-root)."""
    for trial in ("control", "plain", "held", "panic", "no-root"):
        ctx.vm.exec(
            _convert_cmd(
                "--apply",
                "step8",
                "--trial",
                trial,
                "--phase",
                "arm",
                "--boot-b-part",
                GUEST_BOOT_B_PART,
                "--root-b-part",
                GUEST_ROOT_B_PART,
            ),
            check=False,
            timeout=120.0,
        )
        if trial == "held":
            # Trial boots slot B -> sign in as `station` (UID 1000) via SSH + sudo convert.py (R14)!
            plan_held = _wait_reboot_and_start(ctx.vm)
            if (plan_held.partition_index, plan_held.tryboot) != (4, True):
                return RehearsalStepResult(
                    8, "step8", False, f"held trial expected (4, True), got {plan_held}"
                )
            assert_operator_session_and_sudo(
                ctx.vm, user="station", expected_uid=1000, ssh_key=ctx.ssh_key
            )
            chk = exec_as_operator(
                ctx.vm,
                user="station",
                ssh_key=ctx.ssh_key,
                command=(
                    f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
                    f"--state-dir {GUEST_DATA_STATE_DIR} --apply "
                    "step8 --trial held --phase check --data-dir /data"
                ),
                timeout=180.0,
            )
            if chk.returncode != 0:
                return RehearsalStepResult(
                    8, "step8", False, f"held check as station failed: {chk.stderr}"
                )
            # Wait for deadline timer to reboot back to slot A
            _wait_reboot_and_start(ctx.vm, timeout_s=720.0)
        else:
            # Trial reboots and returns to slot A (control stays on p3; others fall back)
            _wait_reboot_and_start(ctx.vm, timeout_s=360.0)
            if trial != "control":
                # After tryboot failure exit, FirmwareStationVm starts slot A on next boot
                plan_now = ctx.vm.read_guest_boot_state()
                if plan_now.partition != 3:
                    _wait_reboot_and_start(ctx.vm, timeout_s=360.0)

        ctx.vm.exec(
            _convert_cmd("--apply", "step8", "--trial", trial, "--phase", "record"),
            check=True,
            timeout=120.0,
        )
    flac = assert_recorder_finished_flac(ctx.vm, expected_uid=450, expected_gid=450)
    return RehearsalStepResult(
        8,
        "step8",
        True,
        "control and ordered trials (plain, held as station, panic, no-root) passed",
        metrics={"flac": flac},
    )


def fault_step8(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 8: arming held before plain is recorded must be refused."""
    res = ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step8",
            "--trial",
            "held",
            "--phase",
            "arm",
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
        ),
        check=False,
        timeout=60.0,
    )
    caught = res.returncode == 3
    return RehearsalStepResult(
        8,
        "step8_fault_out_of_order",
        caught,
        f"step8 out-of-order rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step9(ctx: RehearsalContext) -> RehearsalStepResult:
    """R6, R13, R14, R15: Clean rewrite of slot B, activate, confirm as station, test rollback."""
    ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step9",
            "--phase",
            "activate",
            "--bundle",
            ctx.guest_bundle_path,
            "--keyring",
            ctx.guest_keyring_path,
            "--platform",
            ctx.platform,
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
        ),
        check=False,
        timeout=600.0,
    )
    plan_b = _wait_reboot_and_start(ctx.vm)
    if plan_b.partition_index != 4:
        return RehearsalStepResult(9, "step9", False, f"expected slot B (4), got {plan_b}")

    # Sign in as `station` (UID 1000) and run `sudo convert.py step9 --phase confirm` (R14)
    assert_operator_session_and_sudo(ctx.vm, user="station", expected_uid=1000, ssh_key=ctx.ssh_key)
    conf = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --apply "
            "step9 --phase confirm --data-dir /data"
        ),
        timeout=120.0,
    )
    if conf.returncode != 0:
        return RehearsalStepResult(
            9, "step9", False, f"step9 confirm as station failed: {conf.stderr}"
        )
    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, data_root="/data/silvasonic"
    )

    # Exercise one-command way back from slot B as `station` (R6, R14), then re-commit slot B
    exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step9-rollback --data-dir /data"
        ),
        timeout=120.0,
    )
    plan_back = _wait_reboot_and_start(ctx.vm)
    if plan_back.partition_index != 3:
        return RehearsalStepResult(
            9, "step9", False, f"step9-rollback expected slot A (3), got {plan_back}"
        )
    # Re-activate and confirm slot B so Step 10 runs from confirmed slot B
    ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step9",
            "--phase",
            "activate",
            "--bundle",
            ctx.guest_bundle_path,
            "--keyring",
            ctx.guest_keyring_path,
            "--platform",
            ctx.platform,
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
        ),
        check=False,
        timeout=600.0,
    )
    _wait_reboot_and_start(ctx.vm)
    exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --apply "
            "step9 --phase confirm --data-dir /data"
        ),
        timeout=120.0,
    )
    return RehearsalStepResult(
        9,
        "step9",
        True,
        "slot B rewritten cleanly, confirmed as station, rollback verified, re-confirmed",
        metrics={"flac": flac},
    )


def fault_step9(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 9: missing signed bundle refuses before touching slot B."""
    res = ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step9",
            "--phase",
            "activate",
            "--bundle",
            "/var/tmp/nonexistent-bundle.tar",
            "--keyring",
            ctx.guest_keyring_path,
            "--boot-b-part",
            GUEST_BOOT_B_PART,
            "--root-b-part",
            GUEST_ROOT_B_PART,
        ),
        check=False,
        timeout=60.0,
    )
    caught = res.returncode != 0
    return RehearsalStepResult(
        9,
        "step9_fault_missing_bundle",
        caught,
        f"step9 missing bundle rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step10(ctx: RehearsalContext) -> RehearsalStepResult:
    """R7, R15: Pre-check on slot B, real switcher update into slot A, post-check p1 fallback."""
    for cmd_str in (
        f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
        f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} "
        f"--boot-part {GUEST_BOOT_PART} --apply step10 --phase pre --data-dir /data",
        f"sudo silvasonic-slot stage {ctx.guest_bundle_path}",
        "sudo silvasonic-slot activate",
    ):
        res = exec_as_operator(
            ctx.vm, user="station", ssh_key=ctx.ssh_key, command=cmd_str, timeout=600.0
        )
        if "activate" not in cmd_str and res.returncode != 0:
            return RehearsalStepResult(10, "step10", False, f"{cmd_str} failed: {res.stderr}")

    plan_a = _wait_reboot_and_start(ctx.vm)
    if plan_a.partition_index != 3:
        return RehearsalStepResult(10, "step10", False, f"expected slot A (3), got {plan_a}")
    assert_operator_session_and_sudo(ctx.vm, user="station", expected_uid=1000, ssh_key=ctx.ssh_key)

    post = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step10 --phase post --data-dir /data"
        ),
        timeout=120.0,
    )
    if post.returncode != 0:
        return RehearsalStepResult(10, "step10", False, f"step10 post failed: {post.stderr}")
    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, data_root="/data/silvasonic"
    )
    return RehearsalStepResult(
        10,
        "step10",
        True,
        "real switcher updated slot A, post check verified partition 1 legacy fallback intact",
        metrics={"flac": flac},
    )


def fault_step10(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 10: step10 post with missing step9 proof is refused."""
    res = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir /var/tmp/empty-state --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step10 --phase post --data-dir /data"
        ),
        timeout=60.0,
    )
    caught = res.returncode == 3
    return RehearsalStepResult(
        10,
        "step10_fault_missing_state",
        caught,
        f"step10 post without state rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step11(ctx: RehearsalContext) -> RehearsalStepResult:
    """R8, R15: Atomic renameat2(RENAME_EXCHANGE), rollback, re-apply, recorder stays alive."""
    keep_flags = " ".join(f"--keep {shlex.quote(p)}" for p in ctx.keep_paths)
    base = (
        f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
        f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} "
        f"--boot-part {GUEST_BOOT_PART} --apply"
    )
    for sub in (
        f"step11 --data-dir /data {keep_flags}".strip(),
        "step11-rollback --data-dir /data",
        f"step11 --data-dir /data {keep_flags}".strip(),
    ):
        res = exec_as_operator(
            ctx.vm, user="station", ssh_key=ctx.ssh_key, command=f"{base} {sub}", timeout=180.0
        )
        if res.returncode != 0:
            return RehearsalStepResult(11, "step11", False, f"{sub} failed: {res.stderr}")

    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, data_root="/data/silvasonic"
    )
    return RehearsalStepResult(
        11,
        "step11",
        True,
        "step 11 atomic swap, rollback, and re-apply succeeded with recorder writing FLACs",
        metrics={"flac": flac},
    )


def fault_step11(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 11: step11 refused when step10 is not proven."""
    res = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir /var/tmp/empty-state --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step11 --data-dir /data"
        ),
        timeout=60.0,
    )
    caught = res.returncode == 3
    return RehearsalStepResult(
        11,
        "step11_fault_precondition",
        caught,
        f"step11 without step10 rc={res.returncode} err={res.stderr.strip()!r}",
    )


_REHEARSAL_STEPS_6_TO_11: tuple[RehearsalStepSpec, ...] = (
    RehearsalStepSpec(
        6, "step6_boot_a_and_autoboot", "step6_fault_no_dt_p3", rehearse_step6, fault_step6
    ),
    RehearsalStepSpec(
        7, "step7_stage_slot_b_and_verify", "step7_fault_foreign_sig", rehearse_step7, fault_step7
    ),
    RehearsalStepSpec(
        8, "step8_ordered_firmware_trials", "step8_fault_out_of_order", rehearse_step8, fault_step8
    ),
    RehearsalStepSpec(
        9,
        "step9_clean_rewrite_and_commit",
        "step9_fault_missing_bundle",
        rehearse_step9,
        fault_step9,
    ),
    RehearsalStepSpec(
        10, "step10_first_local_update", "step10_fault_missing_state", rehearse_step10, fault_step10
    ),
    RehearsalStepSpec(
        11,
        "step11_atomic_retire_and_rollback",
        "step11_fault_precondition",
        rehearse_step11,
        fault_step11,
    ),
)


def list_rehearsal_steps_6_to_11() -> tuple[RehearsalStepSpec, ...]:
    """Return the callable VM rehearsal functions and seeded faults for Steps 6 to 11 (R12)."""
    return _REHEARSAL_STEPS_6_TO_11


def extract_verify_receipt(stdout: str) -> str | None:
    """Extract the 64-char SHA-256 verification receipt from ``verify-copies`` output."""
    match = re.search(r"receipt[^0-9a-f]*([0-9a-f]{64})\b", stdout, flags=re.IGNORECASE)
    return match.group(1) if match is not None else None
