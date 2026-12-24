"""Callable VM rehearsal rig functions for A/B conversion Steps 6 to 12 (R12, R14, R15).

Drives a live :class:`FirmwareStationVm` against the real A/B slot image bundle,
the real ``silvasonic-slot`` switcher, the virtual USB microphone unit
(``vm-usb-mic.service``, R15), and the real operator login transition
(``silvasonic`` on today's system -> ``station`` on the A/B image, R14).

Every step 6..12 exposes both its positive rehearsal function and its seeded
fault function via :func:`list_rehearsal_steps_6_to_12` (and
:func:`list_rehearsal_steps_6_to_11` for Steps 6..11).
"""

from __future__ import annotations

import dataclasses
import json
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
from silvasonic.test_utils.station_vm.disk_io import (
    copy_sparse_file,
    diff_disk_sectors,
    list_fat_dir,
    read_fat_file,
)
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR
from silvasonic.test_utils.station_vm.firmware_vm import FirmwareStationVm
from silvasonic.test_utils.station_vm.vm import VmCommandResult, build_ssh_cmd

#: Guest paths where the rehearsal stages conversion tools and bundles (LF3, LF11, LF12).
GUEST_CONVERT_DIR = "/root/convert"
GUEST_SLOT_DIR = "/root/slot"
GUEST_PERSISTENCE_TSV = f"{GUEST_CONVERT_DIR}/persistence.tsv"
GUEST_CONVERT_PY = f"{GUEST_CONVERT_DIR}/convert.py"
GUEST_HOST_STATE_DIR = "/silvasonic-convert"
GUEST_DATA_STATE_DIR = "/data/silvasonic-convert"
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
    """Shared state passed to each callable Step 6..12 VM rehearsal function."""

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
    kept_probe_rel: str | None = None
    kept_probe_sha256: str | None = None
    kept_external_dir: str | None = None
    kept_external_sha256: str | None = None
    platform: str = "x86_64"


@dataclasses.dataclass(frozen=True)
class RehearsalStepResult:
    """Outcome of one Step 6..12 rehearsal or fault check."""

    step: int
    name: str
    passed: bool
    detail: str
    metrics: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class RehearsalStepSpec:
    """One callable Step 6..12 VM rehearsal and its seeded fault."""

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
    wait_timeout_s: float = 0.0,
    poll_interval_s: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Verify Recorder is active and finished a non-empty ``.flac`` (never ``.part.flac``, LF2)."""
    cmd = [
        "sh",
        "-c",
        (
            "systemctl list-units --all --no-legend --plain 'silvasonic-recorder@*' | tr -s ' '; "
            f"find {shlex.quote(data_root)}/recorder -type f -name '*.flac' "
            "! -name '*.part.flac' -size +0c "
            f"-newermt '-{int(max_age_s)} seconds' -printf 'FLAC %U:%G %s %f\\n' | sort | tail -n 5"
        ),
    ]
    deadline = time.monotonic() + max(0.0, wait_timeout_s)
    last_stdout = ""
    while True:
        res = vm.exec(cmd, check=False, timeout=45.0)
        if res.returncode != 0:
            raise AssertionError(f"recorder verification command failed: {res.stderr.strip()!r}")
        last_stdout = str(res.stdout)
        flac_lines = [
            line.strip()
            for line in last_stdout.splitlines()
            if line.startswith("FLAC ") and not line.strip().endswith(".part.flac")
        ]
        if flac_lines:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"no finished .flac file (excluding *.part.flac) found within last {max_age_s}s "
                f"under {data_root}/recorder (output={last_stdout!r})"
            )
        sleep_fn(min(poll_interval_s, remaining))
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
    # Place persistence.tsv right inside GUEST_CONVERT_DIR so step7 finds it without flags (LF3).
    ctx.vm.copy_in(
        ctx.repo_root / "deploy" / "image" / "persistence.tsv",
        GUEST_PERSISTENCE_TSV,
    )
    ctx.vm.copy_in(ctx.slot_bundle, ctx.guest_bundle_path)
    ctx.vm.copy_in(ctx.slot_keyring, ctx.guest_keyring_path)
    # Mirror convert.py + slot libexec + persistence.tsv under /silvasonic-convert (LF11, LF12).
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


def _stderr_err(res: Any) -> str:
    """Return lowercased stderr ONLY so fault matchers never false-pass on stdout plans (M3)."""
    return str(res.stderr or "").lower()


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
        """Fail explicitly: live VM fault injection uses the dedicated ``fault_step*`` functions."""
        raise NotImplementedError(
            f"FirmwareVmHarness.inject_fault({name!r}) is not implemented; "
            "use the dedicated fault_step*() rehearsal functions instead"
        )

    def measure_elapsed_s(self, label: str) -> float:
        """Return measured seconds for *label*."""
        return self._timings.get(label, self._timings.get("last_exec", 0.0))


def _wait_reboot_and_start(vm: FirmwareStationVm, *, timeout_s: float = 240.0) -> Any:
    vm.wait_for_exit(timeout=timeout_s)
    return vm.start(boot_timeout=timeout_s, wait_systemd=True)


def _snapshot_fat_files(
    disk_path: Path, partition: int, *, exclude: frozenset[str] = frozenset()
) -> dict[str, bytes]:
    """Read every regular file inside FAT *partition* except lowercase paths in *exclude*."""
    out: dict[str, bytes] = {}

    def _walk(rel_dir: str) -> None:
        for entry in list_fat_dir(disk_path, partition, rel_dir or "/"):
            rel_path = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            key = rel_path.lower()
            if entry.is_dir:
                _walk(rel_path)
            elif key not in exclude:
                out[key] = read_fat_file(disk_path, partition, rel_path)

    _walk("")
    return out


def rehearse_step6(ctx: RehearsalContext) -> RehearsalStepResult:
    """R2, R12, R15: Format boot-a (asserting p1 untouched), test-boot p3, autoboot, confirm."""
    before_snap = ctx.work_dir / "before_step6.raw"
    after_fmt_snap = ctx.work_dir / "after_step6_format.raw"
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
    # R2 / M3: compare disk before and after format — ZERO sectors in p1 or p4..p6 may change!
    ctx.vm.shutdown()
    copy_sparse_file(ctx.disk_path, after_fmt_snap)
    fmt_diff = diff_disk_sectors(before_snap, after_fmt_snap)
    forbidden_fmt = [
        s
        for s in fmt_diff.sectors
        if s.before_owner.partition_index in (1, 4, 5, 6)
        or s.after_owner.partition_index in (1, 4, 5, 6)
    ]
    if forbidden_fmt:
        return RehearsalStepResult(
            6,
            "step6",
            False,
            f"step6 format unexpectedly modified {len(forbidden_fmt)} sector(s) in p1/p4..p6 "
            f"(first LBA={forbidden_fmt[0].lba})",
        )
    ctx.vm.start(boot_timeout=240.0, wait_systemd=True)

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
    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, wait_timeout_s=30.0
    )
    ctx.vm.shutdown()
    diff = diff_disk_sectors(before_snap, ctx.disk_path)
    forbidden_final = [
        s
        for s in diff.sectors
        if s.before_owner.partition_index in (4, 5, 6) or s.after_owner.partition_index in (4, 5, 6)
    ]
    if forbidden_final:
        return RehearsalStepResult(
            6,
            "step6",
            False,
            f"step6 modified {len(forbidden_final)} sector(s) in unused slots p4..p6",
        )
    before_p1 = _snapshot_fat_files(before_snap, 1, exclude=frozenset({"autoboot.txt"}))
    after_p1 = _snapshot_fat_files(ctx.disk_path, 1, exclude=frozenset({"autoboot.txt"}))
    if before_p1 != after_p1:
        changed = sorted(
            k for k in set(before_p1) | set(after_p1) if before_p1.get(k) != after_p1.get(k)
        )
        return RehearsalStepResult(
            6,
            "step6",
            False,
            f"step6 modified non-autoboot file(s) on partition 1: {', '.join(changed[:8])}",
        )
    ctx.vm.start(boot_timeout=240.0, wait_systemd=True)
    return RehearsalStepResult(
        6,
        "step6",
        True,
        "boot-a formatted (0 p1 sectors changed), p3 proven via DT, autoboot.txt confirmed",
        metrics={
            "flac": flac,
            "format_changed_sectors": fmt_diff.total_changed_sectors,
            "changed_sectors": diff.total_changed_sectors,
        },
    )


def fault_step6(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 6: calling autoboot while booted on p1 must hit the DT p3 gate (L4)."""
    state_file = f"{GUEST_HOST_STATE_DIR}/state.json"
    backup_file = f"{GUEST_HOST_STATE_DIR}/.state.json.fault6.bak"
    arm_state_py = (
        "import json, shutil\n"
        "from pathlib import Path\n"
        f"st = Path({state_file!r})\n"
        f"bak = Path({backup_file!r})\n"
        "shutil.copy2(st, bak)\n"
        "doc = json.loads(st.read_text(encoding='utf-8'))\n"
        "doc['step6'] = {'phase': 'test_boot_armed'}\n"
        "st.write_text(json.dumps(doc, indent=2, sort_keys=True) + '\\n', encoding='utf-8')\n"
    )
    restore_state_py = (
        "import os\n"
        "from pathlib import Path\n"
        f"st = Path({state_file!r})\n"
        f"bak = Path({backup_file!r})\n"
        "if bak.is_file():\n"
        "    os.replace(bak, st)\n"
    )
    arm_res = ctx.vm.exec(["python3", "-I", "-B", "-c", arm_state_py], check=False, timeout=30.0)
    if arm_res.returncode != 0:
        return RehearsalStepResult(
            6,
            "step6_fault_no_dt_p3",
            False,
            f"failed to arm temporary test_boot_armed state for DT gate check: "
            f"rc={arm_res.returncode} err={arm_res.stderr.strip()!r}",
        )
    try:
        res = ctx.vm.exec(
            _convert_cmd("--apply", "step6", "--phase", "autoboot", include_boot=True),
            check=False,
            timeout=60.0,
        )
    finally:
        ctx.vm.exec(["python3", "-I", "-B", "-c", restore_state_py], check=False, timeout=30.0)
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "device tree" in msg and "partition 3" in msg
    return RehearsalStepResult(
        6,
        "step6_fault_no_dt_p3",
        caught,
        f"step6 autoboot without p3 proof rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step7(ctx: RehearsalContext) -> RehearsalStepResult:
    """R3, R4, R13, R14, R15: Stage signed slot B bundle while recording and verify readiness."""
    # Intentionally omit --persistence-tsv to verify auto-discovery beside convert.py (LF3).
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
    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, wait_timeout_s=30.0
    )
    return RehearsalStepResult(
        7,
        "step7",
        True,
        "slot B staged while recording, state.json & station login populated, verify-slot-b passed",
        metrics={"flac": flac},
    )


def fault_step7(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 7: foreign signing keyring must refuse with signature error (LF4)."""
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
    msg = _stderr_err(res)
    caught = res.returncode == 3 and (
        "certificate_untrusted" in msg
        or "signature verification failed" in msg
        or "bundle verification failed" in msg
        or "untrusted" in msg
    )
    return RehearsalStepResult(
        7,
        "step7_fault_foreign_sig",
        caught,
        f"step7 with foreign keyring rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step8(ctx: RehearsalContext) -> RehearsalStepResult:
    """R5, R14, R15: Control + ordered trials (plain, held with station SSH, panic, no-root)."""
    host_tool = f"{GUEST_HOST_STATE_DIR}/convert.py"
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
                tool_path=host_tool,
            ),
            check=False,
            timeout=120.0,
        )
        if trial == "held":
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
            _wait_reboot_and_start(ctx.vm, timeout_s=720.0)
        elif trial == "control":
            plan_ctrl = _wait_reboot_and_start(ctx.vm, timeout_s=360.0)
            if (plan_ctrl.partition_index, plan_ctrl.tryboot) != (3, False):
                return RehearsalStepResult(
                    8, "step8", False, f"control expected (3, False), got {plan_ctrl}"
                )
        else:
            # LF6: plain, panic, and no-root boot slot B and leave by themselves (no SSH wait!)
            ctx.vm.wait_for_exit(timeout=360.0)
            plan_trial = ctx.vm.start(wait_ssh=False, wait_systemd=False)
            if (plan_trial.partition_index, plan_trial.tryboot) != (4, True):
                return RehearsalStepResult(
                    8, "step8", False, f"{trial} expected (4, True), got {plan_trial}"
                )
            plan_back = _wait_reboot_and_start(ctx.vm, timeout_s=720.0)
            if (plan_back.partition_index, plan_back.tryboot) != (3, False):
                return RehearsalStepResult(
                    8, "step8", False, f"{trial} return expected (3, False), got {plan_back}"
                )

        ctx.vm.exec(
            _convert_cmd(
                "--apply",
                "step8",
                "--trial",
                trial,
                "--phase",
                "record",
                tool_path=host_tool,
            ),
            check=True,
            timeout=180.0,
        )
    flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, wait_timeout_s=30.0
    )
    return RehearsalStepResult(
        8,
        "step8",
        True,
        "control and ordered trials (plain, held as station, panic, no-root) passed",
        metrics={"flac": flac},
    )


def fault_step8(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 8: arming held before plain is recorded must refuse (LF4)."""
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
            tool_path=f"{GUEST_HOST_STATE_DIR}/convert.py",
        ),
        check=False,
        timeout=60.0,
    )
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "plain" in msg and ("prerequisite" in msg or "order" in msg)
    return RehearsalStepResult(
        8,
        "step8_fault_out_of_order",
        caught,
        f"step8 out-of-order rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step9(ctx: RehearsalContext) -> RehearsalStepResult:
    """R6, R13, R14, R15: Clean rewrite of slot B, activate, confirm as station, test rollback."""
    host_tool = f"{GUEST_HOST_STATE_DIR}/convert.py"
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
            tool_path=host_tool,
        ),
        check=False,
        timeout=600.0,
    )
    plan_b = _wait_reboot_and_start(ctx.vm)
    if plan_b.partition_index != 4:
        return RehearsalStepResult(9, "step9", False, f"expected slot B (4), got {plan_b}")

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
        ctx.vm,
        expected_uid=450,
        expected_gid=450,
        data_root="/data/silvasonic",
        wait_timeout_s=30.0,
    )

    rb9 = exec_as_operator(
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
    if rb9.returncode not in (0, 255):
        return RehearsalStepResult(
            9, "step9", False, f"step9-rollback failed (rc={rb9.returncode}): {rb9.stderr}"
        )
    plan_back = _wait_reboot_and_start(ctx.vm)
    if plan_back.partition_index != 3:
        return RehearsalStepResult(
            9, "step9", False, f"step9-rollback expected slot A (3), got {plan_back}"
        )

    act2 = ctx.vm.exec(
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
            tool_path=host_tool,
        ),
        check=False,
        timeout=600.0,
    )
    if act2.returncode not in (0, 255):
        return RehearsalStepResult(
            9,
            "step9",
            False,
            f"second step9 activate failed (rc={act2.returncode}): {act2.stderr}",
        )
    plan_b2 = _wait_reboot_and_start(ctx.vm)
    if plan_b2.partition_index != 4:
        return RehearsalStepResult(
            9, "step9", False, f"second step9 activate expected slot B (4), got {plan_b2}"
        )
    conf2 = exec_as_operator(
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
    if conf2.returncode != 0:
        return RehearsalStepResult(
            9,
            "step9",
            False,
            f"second step9 confirm failed (rc={conf2.returncode}): {conf2.stderr}",
        )
    return RehearsalStepResult(
        9,
        "step9",
        True,
        "slot B rewritten cleanly, confirmed as station, rollback verified, re-confirmed",
        metrics={"flac": flac},
    )


def fault_step9(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 9: confirming slot B while booted on slot A (p3) must refuse (M3)."""
    res = ctx.vm.exec(
        _convert_cmd(
            "--apply",
            "step9",
            "--phase",
            "confirm",
            "--data-dir",
            "/data",
            tool_path=f"{GUEST_HOST_STATE_DIR}/convert.py",
        ),
        check=False,
        timeout=60.0,
    )
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "partition 4" in msg
    return RehearsalStepResult(
        9,
        "step9_fault_confirm_on_wrong_slot",
        caught,
        f"step9 confirm on slot A rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step10(ctx: RehearsalContext) -> RehearsalStepResult:
    """R7, R15: Pre-check on slot B, real switcher update into slot A, post-check (LF9, LF10)."""
    # LF10: stage bundle & keyring under /data/ (old /var/tmp does not exist inside slot B).
    stage_dir = f"{GUEST_DATA_STATE_DIR}/step10-in"
    bundle_in = f"{stage_dir}/update.slot.tar"
    keyring_in = f"{stage_dir}/keyring.pem"
    ctx.vm.exec(["mkdir", "-p", stage_dir], check=True)
    ctx.vm.copy_in(ctx.slot_bundle, bundle_in)
    ctx.vm.copy_in(ctx.slot_keyring, keyring_in)

    pre = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} "
            f"--boot-part {GUEST_BOOT_PART} --apply step10 --phase pre --data-dir /data"
        ),
        timeout=120.0,
    )
    if pre.returncode != 0:
        return RehearsalStepResult(10, "step10", False, f"step10 pre failed: {pre.stderr}")

    # LF9 & LF10: global options BEFORE subcommand, `install` (not `stage`), VM DT root set.
    slot_base = (
        "sudo env SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt silvasonic-slot "
        f"--json --keyring {keyring_in} --platform {ctx.platform}"
    )
    inst = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{slot_base} install {bundle_in}",
        timeout=600.0,
    )
    if inst.returncode != 0:
        return RehearsalStepResult(
            10,
            "step10",
            False,
            f"silvasonic-slot install failed (rc={inst.returncode}): {inst.stderr}",
        )

    act = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{slot_base} activate",
        timeout=180.0,
    )
    # LF10: only rc==0 or rc==255 (SSH connection closed by reboot) is acceptable!
    if act.returncode not in (0, 255):
        return RehearsalStepResult(
            10,
            "step10",
            False,
            f"silvasonic-slot activate failed (rc={act.returncode}): {act.stderr or act.stdout}",
        )

    plan_a = _wait_reboot_and_start(ctx.vm)
    if plan_a.partition_index != 3:
        return RehearsalStepResult(10, "step10", False, f"expected slot A (3), got {plan_a}")

    # LF10: wait until slot A is confirmed in /data/update/state.json before --phase post.
    deadline = time.monotonic() + 400.0
    confirmed_a = False
    while time.monotonic() < deadline:
        seen = ctx.vm.exec(["cat", "/data/update/state.json"], check=False, timeout=20.0)
        if seen.returncode == 0 and seen.stdout.strip():
            try:
                doc = json.loads(seen.stdout)
                if doc.get("confirmed_slot") == "a" and doc.get("pending_trial") is None:
                    confirmed_a = True
                    break
            except json.JSONDecodeError:
                pass
        time.sleep(5.0)
    if not confirmed_a:
        return RehearsalStepResult(10, "step10", False, "slot A did not confirm within 400s")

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

    # R7 / M4: prove the way back to today's system (delete autoboot.txt -> p1 boots & records!),
    # then restore autoboot.txt + pre-rollback state -> slot A (p3) and re-confirm step10 post
    # before Step 11 (since step10-rollback invalidates Steps 6/8/9 when leaving A/B, M1b).
    state_bak = f"{GUEST_DATA_STATE_DIR}/.state.json.pre-rb10.bak"
    ctx.vm.exec(
        ["cp", "-p", f"{GUEST_DATA_STATE_DIR}/state.json", state_bak],
        check=True,
        timeout=30.0,
    )
    rb10 = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step10-rollback --data-dir /data"
        ),
        timeout=120.0,
    )
    if rb10.returncode != 0:
        return RehearsalStepResult(
            10, "step10", False, f"step10-rollback failed (R7/M4): {rb10.stderr}"
        )
    ctx.vm.exec(["systemctl", "reboot"], check=False, timeout=30.0)
    plan_p1 = _wait_reboot_and_start(ctx.vm)
    if (plan_p1.partition_index, plan_p1.tryboot) != (1, False):
        return RehearsalStepResult(
            10, "step10", False, f"step10-rollback expected partition 1 (legacy), got {plan_p1}"
        )
    assert_operator_session_and_sudo(
        ctx.vm, user="silvasonic", expected_uid=450, ssh_key=ctx.ssh_key
    )
    legacy_flac = assert_recorder_finished_flac(
        ctx.vm, expected_uid=450, expected_gid=450, wait_timeout_s=30.0
    )

    # Restore autoboot.txt -> slot A (partition 3) and pre-rollback conversion state, then reboot
    # back into confirmed image slot A.
    host_state_bak = f"{GUEST_HOST_STATE_DIR}/.state.json.pre-rb10.bak"
    ctx.vm.exec(
        [
            "sh",
            "-c",
            "printf '[all]\\ntryboot_a_b=1\\nboot_partition=3\\n"
            "[tryboot]\\nboot_partition=4\\n' > /boot/firmware/autoboot.txt && "
            f"if test -f {host_state_bak}; then mv -f {host_state_bak} "
            f"{GUEST_HOST_STATE_DIR}/state.json; fi && sync",
        ],
        check=True,
        timeout=30.0,
    )
    ctx.vm.exec(["systemctl", "reboot"], check=False, timeout=30.0)
    plan_a_back = _wait_reboot_and_start(ctx.vm)
    if (plan_a_back.partition_index, plan_a_back.tryboot) != (3, False):
        return RehearsalStepResult(
            10,
            "step10",
            False,
            f"restoring autoboot.txt expected slot A (3, False), got {plan_a_back}",
        )
    assert_operator_session_and_sudo(ctx.vm, user="station", expected_uid=1000, ssh_key=ctx.ssh_key)
    post2 = exec_as_operator(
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
    if post2.returncode != 0:
        return RehearsalStepResult(
            10, "step10", False, f"step10 post after p1 fallback proof failed: {post2.stderr}"
        )
    flac = assert_recorder_finished_flac(
        ctx.vm,
        expected_uid=450,
        expected_gid=450,
        data_root="/data/silvasonic",
        wait_timeout_s=30.0,
    )
    return RehearsalStepResult(
        10,
        "step10",
        True,
        "real switcher updated slot A, p1 legacy fallback booted & recorded, returned to slot A",
        metrics={"flac": flac, "legacy_flac": legacy_flac},
    )


def fault_step10(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 10: step10 post while still on slot B (p4) must refuse (M3)."""
    res = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step10 --phase post --data-dir /data"
        ),
        timeout=60.0,
    )
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "partition 3" in msg
    return RehearsalStepResult(
        10,
        "step10_fault_post_before_slot_a",
        caught,
        f"step10 post on slot B rc={res.returncode} err={res.stderr.strip()!r}",
    )


def _pick_real_recording_to_keep(ctx: RehearsalContext) -> tuple[str, str]:
    """Select one live finished ``.flac`` under ``/data/silvasonic/recorder`` -> ``(rel, sha)``."""
    if ctx.keep_paths:
        rel = ctx.keep_paths[0]
        res = ctx.vm.exec(
            ["sha256sum", f"/data/silvasonic/recorder/{rel}"],
            check=True,
            timeout=30.0,
        )
        return rel, res.stdout.strip().split()[0]

    # Prefer a finished .flac that also has a live (deleted_at IS NULL) row in recordings (LF14),
    # opening SQLite read-only so WAL/SHM ownership stays untouched.
    pick_py = (
        "import hashlib, sqlite3\n"
        "from pathlib import Path\n"
        "rec_root = Path('/data/silvasonic/recorder')\n"
        "db_uri = 'file:/data/silvasonic/database/silvasonic.db?mode=ro'\n"
        "chosen = None\n"
        "try:\n"
        "    conn = sqlite3.connect(db_uri, uri=True)\n"
        "    rows = conn.execute(\n"
        '        "SELECT raw_path FROM recordings WHERE deleted_at IS NULL "\n'
        "        \"AND raw_path LIKE '%.flac' AND raw_path NOT LIKE '%.part.flac' \"\n"
        '        "ORDER BY started_at ASC LIMIT 50"\n'
        "    ).fetchall()\n"
        "    conn.close()\n"
        "    for (raw_path,) in rows:\n"
        "        cand = rec_root / raw_path\n"
        "        if cand.is_file() and cand.stat().st_size > 0:\n"
        "            chosen = (raw_path, cand)\n"
        "            break\n"
        "except Exception:\n"
        "    chosen = None\n"
        "if chosen is None:\n"
        "    for cand in sorted(rec_root.rglob('*.flac')):\n"
        "        if cand.name.endswith('.part.flac') or not cand.is_file():\n"
        "            continue\n"
        "        if cand.stat().st_size > 0:\n"
        "            chosen = (cand.relative_to(rec_root).as_posix(), cand)\n"
        "            break\n"
        "if chosen is None:\n"
        "    raise SystemExit('no finished .flac found under /data/silvasonic/recorder')\n"
        "rel, p = chosen\n"
        "print(f'{rel} {hashlib.sha256(p.read_bytes()).hexdigest()}')\n"
    )
    pick = ctx.vm.exec(["python3", "-I", "-B", "-c", pick_py], check=True, timeout=30.0)
    rel, sha = pick.stdout.strip().split()
    return rel, sha


def _query_recording_row_state(
    ctx: RehearsalContext, rel_path: str
) -> tuple[str, int | None, str | None]:
    """Query ``(state, deleted_at, deletion_reason)`` for *rel_path* matching raw or processed.

    Returns ``("missing", None, None)`` when no row matches, ``("live", None, None)``
    when ``deleted_at IS NULL``, and ``("deleted", deleted_at, deletion_reason)``
    when soft-deleted (LF15).
    """
    py = (
        "import json, sqlite3, sys\n"
        "conn = sqlite3.connect('file:/data/silvasonic/database/silvasonic.db?mode=ro', uri=True)\n"
        "row = conn.execute("
        "'SELECT deleted_at, deletion_reason FROM recordings "
        "WHERE raw_path = ? OR processed_path = ?', "
        "(sys.argv[1], sys.argv[1])).fetchone()\n"
        "conn.close()\n"
        "print(json.dumps(list(row) if row else None))\n"
    )
    res = ctx.vm.exec(["python3", "-I", "-B", "-c", py, rel_path], check=True, timeout=30.0)
    val = json.loads(res.stdout.strip() or "null")
    if val is None:
        return "missing", None, None
    del_at = int(val[0]) if val[0] is not None else None
    del_reason = str(val[1]) if val[1] is not None else None
    if del_at is None:
        return "live", None, del_reason
    return "deleted", del_at, del_reason


def rehearse_step11(ctx: RehearsalContext) -> RehearsalStepResult:
    """R8, R15, LF13, LF14, LF15, LF19: Atomic swap with --keep (recording + external dir)."""
    keep_rel, keep_sha = _pick_real_recording_to_keep(ctx)
    ctx.kept_probe_rel = keep_rel
    ctx.kept_probe_sha256 = keep_sha

    # LF19: seed an external top-level directory outside recorder dir and track its digest
    ext_name = "old-disk-20261205"
    ext_probe_file = "archive.wav"
    seed_ext_res = ctx.vm.exec(
        [
            "sh",
            "-c",
            f"mkdir -p /data/{ext_name} && "
            f"test -f /data/{ext_name}/{ext_probe_file} || "
            f"printf 'SILVASONIC-EXTERNAL-ARCHIVE\\n' > /data/{ext_name}/{ext_probe_file}; "
            f"sha256sum /data/{ext_name}/{ext_probe_file}",
        ],
        check=True,
        timeout=30.0,
    )
    ext_sha = seed_ext_res.stdout.strip().split()[0]
    ctx.kept_external_dir = ext_name
    ctx.kept_external_sha256 = ext_sha

    all_keeps = tuple(dict.fromkeys([*ctx.keep_paths, keep_rel, f"/{ext_name}"]))
    keep_flags = " ".join(f"--keep {shlex.quote(p)}" for p in all_keeps)
    base = (
        f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
        f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} "
        f"--boot-part {GUEST_BOOT_PART} --apply"
    )

    # 1. Forward step11 with --keep -> file & external dir in /data/kept/, DB row soft-deleted
    r_fwd = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{base} step11 --data-dir /data {keep_flags}",
        timeout=180.0,
    )
    if r_fwd.returncode != 0:
        return RehearsalStepResult(11, "step11", False, f"step11 failed: {r_fwd.stderr}")
    kept_sum = ctx.vm.exec(["sha256sum", f"/data/kept/{keep_rel}"], check=True).stdout.split()[0]
    if kept_sum != keep_sha:
        return RehearsalStepResult(
            11, "step11", False, "kept recording SHA-256 mismatch after step11"
        )
    ext_kept_sum = ctx.vm.exec(
        ["sha256sum", f"/data/kept/{ext_name}/{ext_probe_file}"], check=True
    ).stdout.split()[0]
    if ext_kept_sum != ext_sha:
        return RehearsalStepResult(
            11, "step11", False, "kept external directory SHA-256 mismatch after step11"
        )
    row_state, del_at, del_reason = _query_recording_row_state(ctx, keep_rel)
    if row_state != "deleted" or del_at is None or del_reason != "retention":
        return RehearsalStepResult(
            11,
            "step11",
            False,
            f"expected soft-deleted DB row for kept file, got {(row_state, del_at, del_reason)}",
        )

    # 2. Rollback -> file back in recorder, external dir back at /data/, DB row live again (LF14)
    r_rb = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{base} step11-rollback --data-dir /data",
        timeout=180.0,
    )
    if r_rb.returncode != 0:
        return RehearsalStepResult(11, "step11", False, f"step11-rollback failed: {r_rb.stderr}")
    rb_state, rb_del_at, rb_del_reason = _query_recording_row_state(ctx, keep_rel)
    if rb_state != "live" or rb_del_at is not None or rb_del_reason is not None:
        return RehearsalStepResult(
            11,
            "step11",
            False,
            f"expected live DB row after rollback, got {(rb_state, rb_del_at, rb_del_reason)}",
        )
    ext_rb_sum = ctx.vm.exec(
        ["sha256sum", f"/data/{ext_name}/{ext_probe_file}"], check=True
    ).stdout.split()[0]
    if ext_rb_sum != ext_sha:
        return RehearsalStepResult(
            11, "step11", False, "kept external directory missing or changed after step11-rollback"
        )

    # 3. Re-apply step11 with --keep, then REBOOT and verify real dirs + clean units (LF13)
    r_fwd2 = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{base} step11 --data-dir /data {keep_flags}",
        timeout=180.0,
    )
    if r_fwd2.returncode != 0:
        return RehearsalStepResult(11, "step11", False, f"step11 re-apply failed: {r_fwd2.stderr}")

    ctx.vm.exec(["systemctl", "reboot"], check=False, timeout=30.0)
    _wait_reboot_and_start(ctx.vm, timeout_s=240.0)

    # LF13: verify /data/silvasonic & /data/identity are real dirs (no symlinks) and no failed units
    chk_dirs = ctx.vm.exec(
        [
            "sh",
            "-c",
            "test -d /data/silvasonic && test ! -L /data/silvasonic && "
            "test -d /data/identity && test ! -L /data/identity && "
            "test -d /var/lib/silvasonic/database && test -d /etc/silvasonic/credentials && "
            'test -z "$(systemctl --failed --no-legend)"',
        ],
        check=False,
        timeout=30.0,
    )
    if chk_dirs.returncode != 0:
        return RehearsalStepResult(
            11,
            "step11",
            False,
            f"post-step11 reboot check failed: {chk_dirs.stderr or chk_dirs.stdout}",
        )

    kept_sum_after = ctx.vm.exec(
        ["sha256sum", f"/data/kept/{keep_rel}"], check=True
    ).stdout.split()[0]
    if kept_sum_after != keep_sha:
        return RehearsalStepResult(
            11, "step11", False, "kept recording changed after step11 reboot"
        )

    flac = assert_recorder_finished_flac(
        ctx.vm,
        expected_uid=450,
        expected_gid=450,
        data_root="/data/silvasonic",
        wait_timeout_s=30.0,
    )
    return RehearsalStepResult(
        11,
        "step11",
        True,
        "step 11 atomic swap, --keep + DB policy, rollback, re-apply, and reboot succeeded",
        metrics={"flac": flac, "kept_rel": keep_rel},
    )


def fault_step11(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 11: mistyped --keep path must refuse before any rename (M3/M5)."""
    res = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step11 --data-dir /data --keep does-not-exist/mistyped.flac"
        ),
        timeout=60.0,
    )
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "does not match" in msg
    return RehearsalStepResult(
        11,
        "step11_fault_unknown_keep_path",
        caught,
        f"step11 mistyped --keep rc={res.returncode} err={res.stderr.strip()!r}",
    )


def fault_step12(ctx: RehearsalContext) -> RehearsalStepResult:
    """Seeded fault for Step 12: running step12 within 7 days of step11 must refuse (LF4, LF13)."""
    res = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
            f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART} "
            "--apply step12 --data-dir /data"
        ),
        timeout=60.0,
    )
    msg = _stderr_err(res)
    caught = res.returncode == 3 and "younger than" in msg and "days" in msg
    return RehearsalStepResult(
        12,
        "step12_fault_too_young",
        caught,
        f"step12 within 7 days rc={res.returncode} err={res.stderr.strip()!r}",
    )


def rehearse_step12(ctx: RehearsalContext) -> RehearsalStepResult:
    """R9, LF13, LF14: Backdate step11 age, verify wrong confirm, delete, reboot, check kept."""
    base = (
        f"sudo python3 -I -B {GUEST_DATA_STATE_DIR}/convert.py "
        f"--state-dir {GUEST_DATA_STATE_DIR} --disk {GUEST_DISK} --boot-part {GUEST_BOOT_PART}"
    )

    # Backdate step 11 completed_at by 8 days so the 7-day soak gate is satisfied (LF13)
    backdate_py = (
        "import datetime as dt, json\n"
        "from pathlib import Path\n"
        f"p = Path('{GUEST_DATA_STATE_DIR}/state.json')\n"
        "doc = json.loads(p.read_text(encoding='utf-8'))\n"
        "old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=8)).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
        "doc['steps']['11']['completed_at'] = old\n"
        "p.write_text(json.dumps(doc, indent=2, sort_keys=True) + '\\n', encoding='utf-8')\n"
    )
    ctx.vm.exec(["python3", "-I", "-B", "-c", backdate_py], check=True, timeout=30.0)

    # 1. Wrong confirmation string MUST be refused
    wrong = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{base} --apply step12 --data-dir /data --confirm-delete 'DELETE wrong'",
        timeout=60.0,
    )
    if wrong.returncode != 3 or "confirm" not in _stderr_err(wrong):
        return RehearsalStepResult(
            12,
            "step12",
            False,
            f"step12 with wrong confirmation string not refused: "
            f"rc={wrong.returncode} {wrong.stderr}",
        )

    # 2. Preview to get exact confirmation string
    prev = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=f"{base} --json step12 --data-dir /data",
        timeout=60.0,
    )
    if prev.returncode != 0:
        return RehearsalStepResult(12, "step12", False, f"step12 preview failed: {prev.stderr}")
    m_json = prev.stdout[prev.stdout.rfind("{") :]
    confirm_str = str(json.loads(m_json)["required_confirmation"])

    # 3. Apply deletion with exact confirmation string
    done = exec_as_operator(
        ctx.vm,
        user="station",
        ssh_key=ctx.ssh_key,
        command=(
            f"{base} --apply step12 --data-dir /data --confirm-delete {shlex.quote(confirm_str)}"
        ),
        timeout=180.0,
    )
    if done.returncode != 0:
        return RehearsalStepResult(12, "step12", False, f"step12 apply failed: {done.stderr}")

    # 4. Reboot and verify clean boot, legacy-root gone, kept/ unchanged, Recorder active (LF13)
    ctx.vm.exec(["systemctl", "reboot"], check=False, timeout=30.0)
    _wait_reboot_and_start(ctx.vm, timeout_s=240.0)

    chk = ctx.vm.exec(
        [
            "sh",
            "-c",
            f"test ! -e /data/legacy-root && test -f {GUEST_DATA_STATE_DIR}/state.json && "
            'test -z "$(systemctl --failed --no-legend)"',
        ],
        check=False,
        timeout=30.0,
    )
    if chk.returncode != 0:
        return RehearsalStepResult(
            12, "step12", False, f"post-step12 reboot check failed: {chk.stderr or chk.stdout}"
        )

    if ctx.kept_probe_rel and ctx.kept_probe_sha256:
        after_sha = ctx.vm.exec(
            ["sha256sum", f"/data/kept/{ctx.kept_probe_rel}"], check=True
        ).stdout.split()[0]
        if after_sha != ctx.kept_probe_sha256:
            return RehearsalStepResult(
                12, "step12", False, "kept recording bytes changed or disappeared after step 12!"
            )
    if ctx.kept_external_dir and ctx.kept_external_sha256:
        ext_after_sha = ctx.vm.exec(
            ["sha256sum", f"/data/kept/{ctx.kept_external_dir}/archive.wav"], check=True
        ).stdout.split()[0]
        if ext_after_sha != ctx.kept_external_sha256:
            return RehearsalStepResult(
                12,
                "step12",
                False,
                "kept external directory bytes changed or disappeared after step 12!",
            )

    flac = assert_recorder_finished_flac(
        ctx.vm,
        expected_uid=450,
        expected_gid=450,
        data_root="/data/silvasonic",
        wait_timeout_s=30.0,
    )
    return RehearsalStepResult(
        12,
        "step12",
        True,
        "step 12 guards, deletion, reboot, kept/ integrity, and recorder verification succeeded",
        metrics={"flac": flac, "kept_rel": ctx.kept_probe_rel},
    )


_REHEARSAL_STEPS_6_TO_12: tuple[RehearsalStepSpec, ...] = (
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
        "step9_fault_confirm_on_slot_a",
        rehearse_step9,
        fault_step9,
    ),
    RehearsalStepSpec(
        10,
        "step10_first_local_update",
        "step10_fault_post_before_slot_a",
        rehearse_step10,
        fault_step10,
    ),
    RehearsalStepSpec(
        11,
        "step11_atomic_retire_and_rollback",
        "step11_fault_unknown_keep_path",
        rehearse_step11,
        fault_step11,
    ),
    RehearsalStepSpec(
        12,
        "step12_remove_legacy_after_soak",
        "step12_fault_too_young",
        rehearse_step12,
        fault_step12,
    ),
)


def list_rehearsal_steps_6_to_11() -> tuple[RehearsalStepSpec, ...]:
    """Return the callable VM rehearsal functions and seeded faults for Steps 6 to 11 (R12)."""
    return _REHEARSAL_STEPS_6_TO_12[:6]


def list_rehearsal_steps_6_to_12() -> tuple[RehearsalStepSpec, ...]:
    """Return the callable VM rehearsal functions and seeded faults for Steps 6 to 12 (LF13)."""
    return _REHEARSAL_STEPS_6_TO_12


def extract_verify_receipt(stdout: str) -> str | None:
    """Extract the 64-char SHA-256 verification receipt from ``verify-copies`` output."""
    match = re.search(r"receipt[^0-9a-f]*([0-9a-f]{64})\b", stdout, flags=re.IGNORECASE)
    return match.group(1) if match is not None else None
