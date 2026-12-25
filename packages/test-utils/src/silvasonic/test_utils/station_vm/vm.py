"""Headless QEMU station VM lifecycle, QMP control, SSH exec, and image builders (R1-R4).

Runs Debian 13 (Trixie) under QEMU without a graphical console, using KVM when
available and falling back to TCG otherwise. Reaches the guest over a runtime-
chosen loopback SSH port with ``restrict=on`` during test runs so no network
traffic or download can ever happen outside ``just build-vm``. Nothing requires
root on the host.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from silvasonic.test_utils.station_box.box import (
    SystemdState,
    UnitRow,
    image_exists_for_arch,
    parse_json_stdout,
    parse_systemd_state,
    parse_unit_list,
    parse_unit_properties,
    reap_process,
)
from silvasonic.test_utils.station_box.bundle import (
    RUST_DEBIAN13_IMAGE,
    UV_IMAGE,
    acquire_lock_bounded,
    host_arch,
)
from silvasonic.test_utils.station_box.guest_ops import (
    STAGED_RELEASE_DIR,
    build_accept_station_argv,
    build_extract_operator_scripts_py,
    build_gateway_env_content,
    build_installer_argv,
)
from silvasonic.test_utils.station_vm.audio import (
    DEFAULT_SIGNAL_AMPLITUDE,
    DEFAULT_SIGNAL_FREQ_HZ,
    DEFAULT_USB_MIC,
    REQUIRED_USB_MIC_MODULES,
    USB_MIC_UNIT,
    UsbMicSpec,
    check_usb_mic_modules,
    render_usb_mic_service_unit,
)
from silvasonic.test_utils.station_vm.baseline import BootSample
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR, VmError
from silvasonic.test_utils.station_vm.image import (
    CloudImagePin,
    DownloadRecord,
    compute_slot_image_key,
    compute_vm_base_image_key,
    download_pinned_cloud_image,
    ensure_nocloud_seed,
    ensure_ssh_keypair,
    find_uefi_firmware,
    load_cloud_image_pins,
)
from silvasonic.test_utils.station_vm.slot import (
    SlotState,
    render_grub_cfg,
    serialize_grubenv,
)

_HOSTFWD_RE = re.compile(
    r"TCP\[HOST_FORWARD\]\s+\d+\s+127\.0\.0\.1\s+(?P<host_port>\d+)\s+\S+\s+(?P<guest_port>\d+)"
)
#: Provisioning downloads Debian packages; the default mirror can be slow (100 kB/s seen).
_PROVISION_TIMEOUT_S: float = 1800.0
_APT_MIRROR_ENV: str = "SILVASONIC_VM_APT_MIRROR"
_APT_MIRROR_RE = re.compile(r"https?://[a-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._~-]+)*/?")
_VALID_DISK_CACHES: frozenset[str] = frozenset(
    {"writeback", "none", "directsync", "writethrough", "unsafe"}
)


@dataclasses.dataclass(frozen=True)
class VmCommandResult:
    """Completed SSH command output from inside the station VM."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


def detect_kvm(*, target_arch: str, host_arch_name: str | None = None) -> bool:
    """Return True iff ``/dev/kvm`` is readable/writable and matches ``target_arch``."""
    actual_host = host_arch_name or host_arch()
    if target_arch != actual_host:
        return False
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)


def qemu_binary_for_arch(arch: str) -> str:
    """Return the QEMU system emulator binary name for ``arch``."""
    if arch == "amd64":
        return "qemu-system-x86_64"
    if arch == "arm64":
        return "qemu-system-aarch64"
    raise VmError(f"unsupported VM architecture: {arch!r}")


def build_qemu_cmd(
    *,
    arch: str,
    disk_path: Path,
    qmp_socket: Path,
    serial_log: Path,
    ssh_host_port: int = 0,
    use_kvm: bool = True,
    restrict_network: bool = True,
    disk_cache: str = "writeback",
    ram_mb: int = 2048,
    cpus: int = 2,
    firmware_code: Path | None = None,
    seed_iso: Path | None = None,
    extra_disk: Path | None = None,
    qemu_bin: str | None = None,
) -> list[str]:
    """Build the headless QEMU command line for one station VM instance (R1)."""
    if disk_cache not in _VALID_DISK_CACHES:
        raise VmError(
            f"unsupported disk_cache={disk_cache!r}; expected one of {sorted(_VALID_DISK_CACHES)}"
        )
    emulator = qemu_bin or qemu_binary_for_arch(arch)
    machine = "q35" if arch == "amd64" else "virt"
    cmd: list[str] = [
        emulator,
        "-machine",
        machine,
        "-m",
        str(ram_mb),
        "-smp",
        str(cpus),
        "-display",
        "none",
        "-monitor",
        "none",
        "-serial",
        f"file:{serial_log}",
        "-qmp",
        f"unix:{qmp_socket},server=on,wait=off",
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-accel", "tcg", "-cpu", "max"])

    if firmware_code is not None:
        # On arm64 virt, pflash requires a 64 MiB padded image; smaller unpadded
        # QEMU_EFI.fd files must be loaded via -bios instead.
        arm64_unpadded = (
            arch == "arm64"
            and firmware_code.is_file()
            and firmware_code.stat().st_size < 64 * 1024 * 1024
        )
        if arm64_unpadded:
            cmd.extend(["-bios", str(firmware_code)])
        else:
            cmd.extend(
                [
                    "-drive",
                    f"if=pflash,format=raw,readonly=on,file={firmware_code}",
                ]
            )

    cmd.extend(
        [
            "-drive",
            f"file={disk_path},if=virtio,format=qcow2,cache={disk_cache}",
        ]
    )
    if extra_disk is not None:
        extra_fmt = "qcow2"
        if extra_disk.is_file():
            from silvasonic.test_utils.station_vm.disk_io import detect_disk_format

            extra_fmt = detect_disk_format(extra_disk)
        cmd.extend(
            [
                "-drive",
                f"file={extra_disk},if=virtio,format={extra_fmt},cache={disk_cache}",
            ]
        )
    if seed_iso is not None:
        cmd.extend(
            [
                "-drive",
                f"file={seed_iso},if=virtio,format=raw,readonly=on,media=cdrom",
            ]
        )

    restrict_flag = "on" if restrict_network else "off"
    cmd.extend(
        [
            "-nic",
            (
                f"user,id=net0,model=virtio-net-pci,restrict={restrict_flag},"
                f"hostfwd=tcp:127.0.0.1:{ssh_host_port}-:22"
            ),
        ]
    )
    return cmd


def parse_usernet_hostfwd_port(usernet_output: str, *, guest_port: int = 22) -> int:
    """Parse QEMU ``info usernet`` text and return the host port forwarded to ``guest_port``."""
    for match in _HOSTFWD_RE.finditer(usernet_output):
        if int(match.group("guest_port")) == guest_port:
            return int(match.group("host_port"))
    raise VmError(
        f"could not find hostfwd port for guest :{guest_port} in QEMU usernet output:\n"
        f"{usernet_output}"
    )


def build_ssh_cmd(
    *,
    port: int,
    key_path: Path,
    remote_cmd: Sequence[str],
    user: str = "root",
    connect_timeout: int = 5,
    ssh_bin: str = "ssh",
) -> list[str]:
    """Build a non-interactive loopback SSH command into the running VM."""
    quoted = " ".join(shlex.quote(arg) for arg in remote_cmd)
    return [
        ssh_bin,
        "-i",
        str(key_path),
        "-p",
        str(port),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "LogLevel=ERROR",
        f"{user}@127.0.0.1",
        quoted,
    ]


def build_scp_to_cmd(
    *,
    port: int,
    key_path: Path,
    local_path: Path,
    remote_path: str,
    user: str = "root",
    recursive: bool = False,
    scp_bin: str = "scp",
) -> list[str]:
    """Build a non-interactive loopback SCP copy command into the running VM."""
    cmd = [
        scp_bin,
        "-O",
        "-i",
        str(key_path),
        "-P",
        str(port),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "LogLevel=ERROR",
    ]
    if recursive:
        cmd.append("-r")
    cmd.extend([str(local_path), f"{user}@127.0.0.1:{remote_path}"])
    return cmd


def _qmp_query_usernet_port(qmp_socket: Path, *, timeout: float = 15.0) -> int:
    """Connect to QEMU QMP Unix socket and query the OS-assigned loopback SSH port."""
    deadline = time.monotonic() + timeout
    last_err: str = "QMP socket never appeared"
    while time.monotonic() < deadline:
        if qmp_socket.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(5.0)
                    sock.connect(str(qmp_socket))
                    fh = sock.makefile("rwb", buffering=0)
                    _ = fh.readline()  # QMP greeting
                    fh.write(b'{"execute":"qmp_capabilities"}\n')
                    _ = fh.readline()
                    fh.write(
                        b'{"execute":"human-monitor-command",'
                        b'"arguments":{"command-line":"info usernet"}}\n'
                    )
                    raw_line = fh.readline().decode("utf-8", errors="replace")
                    doc = json.loads(raw_line)
                    ret = doc.get("return", "")
                    if isinstance(ret, str):
                        return parse_usernet_hostfwd_port(ret, guest_port=22)
            except (OSError, json.JSONDecodeError, VmError) as exc:
                last_err = str(exc)
        time.sleep(0.1)
    raise VmError(f"failed to resolve runtime SSH port from {qmp_socket}: {last_err}")


def _create_qcow2_overlay(backing_image: Path, overlay_path: Path) -> Path:
    """Create an ephemeral QCOW2 overlay backed by ``backing_image``."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        raise VmError("qemu-img is not on PATH")
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    if overlay_path.exists():
        overlay_path.unlink()
    proc = subprocess.run(
        [
            qemu_img,
            "create",
            "-q",
            "-f",
            "qcow2",
            "-b",
            str(backing_image.resolve()),
            "-F",
            "qcow2",
            str(overlay_path),
        ],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0:
        raise VmError(f"qemu-img create overlay failed: {proc.stderr.strip()}")
    return overlay_path


def sync_and_verify_guest_file(
    exec_fn: Callable[..., VmCommandResult],
    local_path: Path,
    remote_path: str,
) -> str:
    """Fsync ``remote_path`` and its parent directory in the guest and verify its SHA-256 (LX1)."""
    h = hashlib.sha256()
    with local_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    expected_sha = h.hexdigest()

    verify_py = (
        "import hashlib, os; from pathlib import Path\n"
        f"p = Path({remote_path!r})\n"
        "fd = os.open(p, os.O_RDONLY)\n"
        "try:\n"
        "    os.fsync(fd)\n"
        "finally:\n"
        "    os.close(fd)\n"
        "dfd = os.open(p.parent, os.O_RDONLY | os.O_DIRECTORY)\n"
        "try:\n"
        "    os.fsync(dfd)\n"
        "finally:\n"
        "    os.close(dfd)\n"
        "h = hashlib.sha256()\n"
        "with p.open('rb') as fh:\n"
        "    while chunk := fh.read(1048576):\n"
        "        h.update(chunk)\n"
        "print(h.hexdigest())\n"
    )
    res = exec_fn(["python3", "-I", "-B", "-c", verify_py], check=True)
    guest_sha = res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else ""
    if guest_sha != expected_sha:
        raise VmError(
            f"staged guest file {remote_path} SHA-256 mismatch after fsync: "
            f"expected {expected_sha}, got {guest_sha!r}"
        )
    return guest_sha


class StationVm:
    """One isolated headless Debian 13 QEMU virtual machine backed by an ephemeral overlay."""

    def __init__(
        self,
        backing_image: Path,
        *,
        work_dir: Path,
        ssh_key: Path,
        arch: str | None = None,
        case_name: str = "vm",
        restrict_network: bool = True,
        disk_cache: str = "writeback",
        ram_mb: int = 2048,
        cpus: int = 2,
        seed_iso: Path | None = None,
        extra_disk: Path | None = None,
        use_overlay: bool = True,
    ) -> None:
        """Create a VM handle (not yet booted)."""
        if disk_cache not in _VALID_DISK_CACHES:
            raise VmError(
                f"unsupported disk_cache={disk_cache!r}; "
                f"expected one of {sorted(_VALID_DISK_CACHES)}"
            )
        self.arch = arch or host_arch()
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.ssh_key = ssh_key
        self.case_name = case_name
        self.restrict_network = restrict_network
        self.disk_cache = disk_cache
        self.ram_mb = ram_mb
        self.cpus = cpus
        self.seed_iso = seed_iso
        self.extra_disk = extra_disk
        self.use_kvm = detect_kvm(target_arch=self.arch)
        self.accel = "kvm" if self.use_kvm else "tcg"
        self.firmware_code = find_uefi_firmware(self.arch)

        if use_overlay:
            self.disk_path = _create_qcow2_overlay(backing_image, self.work_dir / "disk.qcow2")
        else:
            self.disk_path = backing_image

        # Not below work_dir: Linux binds a Unix socket path of at most 107 bytes.
        self._socket_dir: tempfile.TemporaryDirectory[str] | None = None
        self.serial_log = self.work_dir / "serial.log"
        self.qemu_stderr_log = self.work_dir / "qemu-stderr.log"
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_fh: Any = None
        self.ssh_port: int = 0
        self.last_diagnostics: str | None = None

    def __enter__(self) -> StationVm:
        """Boot the VM and wait for SSH and systemd."""
        self.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Stop QEMU unconditionally on context exit."""
        self.close()

    def _spawn_qemu(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            raise VmError(f"VM {self.case_name} is already running (pid={self._proc.pid})")
        self._remove_socket_dir()
        self._socket_dir = tempfile.TemporaryDirectory(prefix="svm-")
        qmp_socket = Path(self._socket_dir.name) / "qmp.sock"
        cmd = build_qemu_cmd(
            arch=self.arch,
            disk_path=self.disk_path,
            qmp_socket=qmp_socket,
            serial_log=self.serial_log,
            ssh_host_port=0,
            use_kvm=self.use_kvm,
            restrict_network=self.restrict_network,
            disk_cache=self.disk_cache,
            ram_mb=self.ram_mb,
            cpus=self.cpus,
            firmware_code=self.firmware_code,
            seed_iso=self.seed_iso,
            extra_disk=self.extra_disk,
        )
        emulator_path = shutil.which(cmd[0])
        if emulator_path is None:
            raise VmError(f"QEMU emulator not found on PATH: {cmd[0]}")
        cmd[0] = emulator_path
        self._close_stderr_fh()
        self._stderr_fh = self.qemu_stderr_log.open("wb")
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_fh,
        )
        self.ssh_port = _qmp_query_usernet_port(qmp_socket, timeout=20.0)

    def _remove_socket_dir(self) -> None:
        if self._socket_dir is not None:
            self._socket_dir.cleanup()
            self._socket_dir = None

    def _close_stderr_fh(self) -> None:
        if self._stderr_fh is not None:
            with contextlib.suppress(OSError):
                self._stderr_fh.close()
            self._stderr_fh = None

    def _read_qemu_stderr_tail(self, max_chars: int = 1500) -> str:
        if not self.qemu_stderr_log.is_file():
            return ""
        return self.qemu_stderr_log.read_text(encoding="utf-8", errors="replace")[-max_chars:]

    def start(self, *, boot_timeout: float = 180.0, wait_systemd: bool = True) -> SystemdState:
        """Boot QEMU and wait until SSH answers (and optionally systemd settles)."""
        self.last_diagnostics = None
        self._spawn_qemu()
        try:
            self.wait_for_ssh(timeout=boot_timeout)
            if wait_systemd:
                return self.wait_for_systemd(timeout=min(120.0, boot_timeout))
            return SystemdState(state="ssh-ready", returncode=0, boot_settled=True)
        except BaseException as exc:
            self.last_diagnostics = self.collect_diagnostics(lines=200)
            self.close()
            if isinstance(exc, VmError) and self.last_diagnostics not in str(exc):
                raise VmError(f"{exc}\n{self.last_diagnostics}") from exc
            raise

    def start_again(
        self, *, boot_timeout: float = 180.0, wait_systemd: bool = True
    ) -> SystemdState:
        """Cold-boot the VM again on the same disk overlay after a power cut or shutdown."""
        return self.start(boot_timeout=boot_timeout, wait_systemd=wait_systemd)

    def power_cut(self) -> None:
        """Simulate a sudden power cut by sending ``SIGKILL`` directly to QEMU (R3c)."""
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=10.0)
        self._proc = None
        self._close_stderr_fh()
        self.ssh_port = 0

    def power_cut_on_file(
        self,
        cmd: Sequence[str],
        *,
        trigger_file: str,
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
    ) -> None:
        """Run ``cmd`` and ``SIGKILL`` QEMU once a 20 ms SSH poll observes ``trigger_file`` (R6).

        The guest program should block after creating ``trigger_file`` if it
        must not execute past that point before ``SIGKILL`` arrives.
        """
        from silvasonic.test_utils.station_vm.firmware_vm import power_cut_on_file as _cut_on_file

        _cut_on_file(self, cmd, trigger_file=trigger_file, env=env, timeout=timeout)

    def power_cut_on_line(
        self,
        cmd: Sequence[str],
        *,
        pattern: str | re.Pattern[str],
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
    ) -> str:
        """Run ``cmd`` and ``SIGKILL`` QEMU once SSH stdout delivers a matching line (R6).

        The guest program should flush stdout and block after printing the
        marker line if it must not advance past that point before ``SIGKILL``.
        """
        from silvasonic.test_utils.station_vm.firmware_vm import power_cut_on_line as _cut_on_line

        return _cut_on_line(self, cmd, pattern=pattern, env=env, timeout=timeout)

    def shutdown(self, *, timeout: float = 60.0) -> None:
        """Power off the guest cleanly so filesystems unmount before QEMU exits."""
        if self._proc is None:
            return
        if self._proc.poll() is None:
            with contextlib.suppress(VmError):
                self.exec(["systemctl", "poweroff"], timeout=10.0, check=False)
            try:
                self._proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=10.0)
        self._proc = None
        self._close_stderr_fh()
        self.ssh_port = 0

    def reboot(self, *, boot_timeout: float = 180.0) -> str:
        """Gracefully reboot the VM and wait until a new ``boot_id`` answers over SSH."""
        old_boot_id = self.read_boot_id()
        self.shutdown(timeout=60.0)
        self.start_again(boot_timeout=boot_timeout)
        new_boot_id = self.read_boot_id()
        if new_boot_id == old_boot_id:
            raise VmError(f"VM boot_id did not change across reboot ({new_boot_id})")
        return new_boot_id

    def close(self) -> None:
        """Force-stop QEMU unconditionally so no background emulator leaks."""
        if self._proc is None:
            self._remove_socket_dir()
            self._close_stderr_fh()
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self._proc.wait(timeout=5.0)
        self._proc = None
        self._remove_socket_dir()
        self._close_stderr_fh()
        self.ssh_port = 0

    def wait_for_ssh(self, *, timeout: float = 180.0) -> None:
        """Poll SSH over the runtime loopback port until the guest accepts commands."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                stderr_tail = self._read_qemu_stderr_tail(1000)
                raise VmError(
                    f"QEMU exited prematurely (code={self._proc.returncode}) while waiting for SSH:"
                    f"\n{stderr_tail}"
                )
            res = self.exec(["true"], timeout=8.0, check=False)
            if res.returncode == 0:
                return
            time.sleep(0.5)
        raise VmError(f"VM {self.case_name} did not accept SSH within {timeout}s")

    def wait_for_systemd(self, *, timeout: float = 120.0) -> SystemdState:
        """Wait until ``systemctl is-system-running --wait`` settles."""
        res = self.exec(
            ["systemctl", "is-system-running", "--wait"],
            timeout=timeout + 15.0,
            check=False,
        )
        state = parse_systemd_state(res.stdout, res.returncode)
        if not state.boot_settled:
            raise VmError(
                f"VM {self.case_name} systemd did not settle: "
                f"state={state.state!r} stderr={res.stderr.strip()!r}"
            )
        return state

    def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
        check: bool = False,
        input_text: str | None = None,
    ) -> VmCommandResult:
        """Run ``cmd`` inside the VM over loopback SSH."""
        if self.ssh_port <= 0:
            raise VmError(f"VM {self.case_name} has no active SSH port")
        full_remote: list[str] = []
        if env:
            full_remote.append("env")
            for k, v in sorted(env.items()):
                full_remote.append(f"{k}={v}")
        full_remote.extend(cmd)
        argv = build_ssh_cmd(
            port=self.ssh_port,
            key_path=self.ssh_key,
            remote_cmd=full_remote,
        )
        try:
            proc = subprocess.run(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            diag = self.collect_diagnostics(lines=120)
            self.last_diagnostics = diag
            raise VmError(f"SSH command timed out after {timeout}s: {cmd}\n{diag}") from exc

        result = VmCommandResult(
            args=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
        if check and result.returncode != 0:
            diag = self.collect_diagnostics(lines=120)
            self.last_diagnostics = diag
            raise VmError(
                f"VM command failed (exit {result.returncode}): {cmd}\n"
                f"STDOUT:\n{result.stdout[-2000:]}\nSTDERR:\n{result.stderr[-2000:]}\n{diag}"
            )
        return result

    def spawn_exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        """Start a background SSH command inside the VM."""
        full_remote: list[str] = []
        if env:
            full_remote.append("env")
            for k, v in sorted(env.items()):
                full_remote.append(f"{k}={v}")
        full_remote.extend(cmd)
        argv = build_ssh_cmd(
            port=self.ssh_port,
            key_path=self.ssh_key,
            remote_cmd=full_remote,
        )
        return subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def copy_in(
        self,
        local_path: Path,
        remote_path: str,
        *,
        recursive: bool = False,
        durable: bool = False,
    ) -> None:
        """Copy ``local_path`` into the running VM over loopback SCP."""
        argv = build_scp_to_cmd(
            port=self.ssh_port,
            key_path=self.ssh_key,
            local_path=local_path,
            remote_path=remote_path,
            recursive=recursive,
        )
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=180.0, check=False)
        if proc.returncode != 0:
            raise VmError(
                f"scp {local_path} -> {remote_path} failed (exit {proc.returncode}): "
                f"{proc.stderr.strip()}"
            )
        if durable:
            if recursive:
                self.exec(["sync"], check=True)
            else:
                sync_and_verify_guest_file(self.exec, local_path, remote_path)

    def write_file(
        self,
        remote_path: str,
        content: str,
        *,
        mode: int = 0o644,
        owner: str = "root:root",
    ) -> None:
        """Atomically write UTF-8 text to ``remote_path`` inside the VM."""
        q_path = shlex.quote(remote_path)
        q_parent = shlex.quote(str(Path(remote_path).parent))
        q_owner = shlex.quote(owner)
        script = (
            f"mkdir -p {q_parent} && "
            f"cat > {q_path}.tmp && "
            f"chown {q_owner} {q_path}.tmp && "
            f"chmod {mode:04o} {q_path}.tmp && "
            f"mv -f {q_path}.tmp {q_path}"
        )
        self.exec(["sh", "-eu", "-c", script], input_text=content, check=True)

    def read_boot_id(self) -> str:
        """Return the guest kernel's current ``/proc/sys/kernel/random/boot_id``."""
        return self.exec(["cat", "/proc/sys/kernel/random/boot_id"], check=True).stdout.strip()

    def collect_diagnostics(self, *, lines: int = 200) -> str:
        """Collect serial console tail, failed units, and journal tail for failure diagnosis."""
        sections: list[str] = [f"=== VM diagnostics: {self.case_name} (accel={self.accel}) ==="]
        if self.serial_log.is_file():
            serial_tail = "\n".join(
                self.serial_log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            )
            sections.append(f"--- serial console (last 80 lines) ---\n{serial_tail}")
        qemu_err = self._read_qemu_stderr_tail(1500).strip()
        if qemu_err:
            sections.append(f"--- qemu stderr ---\n{qemu_err}")

        if self.ssh_port > 0 and self._proc is not None and self._proc.poll() is None:
            for label, cmd in (
                ("failed units", ["systemctl", "--failed", "--no-pager"]),
                (
                    "silvasonic + caddy units",
                    [
                        "systemctl",
                        "list-units",
                        "--all",
                        "--no-pager",
                        "silvasonic*",
                        "caddy.service",
                    ],
                ),
                (
                    f"journal (last {lines} lines)",
                    ["journalctl", "--no-pager", "-n", str(lines)],
                ),
            ):
                try:
                    res = self.exec(cmd, timeout=10.0, check=False)
                    sections.append(f"--- {label} ---\n{(res.stdout + res.stderr).strip()}")
                except Exception as exc:
                    sections.append(f"--- {label} ---\n<collection failed: {exc}>")
        return "\n".join(sections)

    def unit_properties(self, unit: str, props: Sequence[str]) -> dict[str, str]:
        """Query ``systemctl show`` properties for ``unit``."""
        cmd = ["systemctl", "show"]
        for prop in props:
            cmd.extend(["-p", prop])
        cmd.append(unit)
        res = self.exec(cmd, check=True)
        return parse_unit_properties(res.stdout)

    def list_units(self, pattern: str) -> list[UnitRow]:
        """List systemd units matching ``pattern`` inside the VM."""
        res = self.exec(
            ["systemctl", "list-units", "--all", "--no-legend", "--plain", pattern],
            check=False,
        )
        return parse_unit_list(res.stdout)

    def wait_for_unit(self, unit: str, *, state: str = "active", timeout: float = 90.0) -> None:
        """Wait until ``unit`` reaches ``ActiveState==state``."""
        deadline = time.monotonic() + timeout
        last_state = ""
        while time.monotonic() < deadline:
            props = self.unit_properties(unit, ["ActiveState", "SubState"])
            last_state = f"{props.get('ActiveState')}/{props.get('SubState')}"
            if props.get("ActiveState") == state:
                return
            time.sleep(0.5)
        raise VmError(f"unit {unit} did not reach state={state!r} within {timeout}s ({last_state})")

    # ── Virtual USB microphone helpers (R2, R3a, R3b) ────────────────────────

    def detect_usb_mic_modules(self) -> tuple[str, ...]:
        """Verify the VM kernel ships ``vhci_hcd`` and ``snd_usb_audio``."""
        script = 'for m in "$@"; do if modinfo "$m" >/dev/null 2>&1; then echo "$m"; fi; done'
        res = self.exec(["sh", "-eu", "-c", script, "_", *REQUIRED_USB_MIC_MODULES], check=True)
        return check_usb_mic_modules(res.stdout.splitlines())

    def configure_virtual_usb_mic(
        self,
        spec: UsbMicSpec = DEFAULT_USB_MIC,
        *,
        signal_freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
        amplitude: float = DEFAULT_SIGNAL_AMPLITUDE,
    ) -> UsbMicSpec:
        """Attach the virtual USB microphone, which carries a known sine tone.

        Writes NO hand-written Recorder config and NO test-only udev rule: the
        product's own ``90-silvasonic-recorder.rules``, ``silvasonic-recorder
        udev-identify``, and Controller enroll the USB microphone and write its
        Recorder config automatically.
        """
        self.detect_usb_mic_modules()
        self.write_file(
            f"/etc/systemd/system/{USB_MIC_UNIT}",
            render_usb_mic_service_unit(spec, signal_freq_hz=signal_freq_hz, amplitude=amplitude),
            mode=0o644,
        )
        self.exec(["systemctl", "daemon-reload"], check=True)
        self.exec(["systemctl", "enable", "--now", USB_MIC_UNIT], check=True)
        self.exec(["udevadm", "settle", "--timeout=15"], check=True)
        return spec

    def unplug_virtual_usb_mic(self) -> None:
        """Hot-unplug the virtual USB microphone: the device ends with its process (R3b)."""
        self.exec(["systemctl", "stop", USB_MIC_UNIT], check=True)

    def plug_virtual_usb_mic(self) -> None:
        """Plug the virtual USB microphone back in (R3b)."""
        self.exec(["systemctl", "start", USB_MIC_UNIT], check=True)

    def wait_for_controller_recorder_config(
        self,
        spec: UsbMicSpec = DEFAULT_USB_MIC,
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Wait until the Controller writes ``/var/lib/silvasonic/config/recorder/<id>.json``."""
        deadline = time.monotonic() + timeout
        last_err = "file not yet present"
        while time.monotonic() < deadline:
            res = self.exec(["cat", spec.config_path], check=False)
            if res.returncode == 0 and res.stdout.strip():
                try:
                    doc = parse_json_stdout(res.stdout, context=spec.config_path)
                    if doc.get("instance_id") == spec.instance_id:
                        return doc
                    last_err = f"unexpected instance_id={doc.get('instance_id')!r}"
                except VmError as exc:
                    last_err = str(exc)
            time.sleep(0.25)
        raise VmError(
            f"Controller did not write Recorder config {spec.config_path} within {timeout}s "
            f"({last_err})"
        )

    def wait_for_recorder_state(
        self,
        *,
        instance_id: str = DEFAULT_USB_MIC.instance_id,
        expected_state: str = "recording",
        expected_reason: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Poll ``/run/silvasonic/<instance>/status.json`` until it reports ``expected_state``."""
        status_path = f"/run/silvasonic/{instance_id}/status.json"
        deadline = time.monotonic() + timeout
        last_doc: dict[str, Any] = {}
        while time.monotonic() < deadline:
            res = self.exec(["cat", status_path], check=False)
            if res.returncode == 0 and res.stdout.strip():
                try:
                    last_doc = parse_json_stdout(res.stdout, context=status_path)
                    rec = last_doc.get("recorder", {})
                    if (
                        isinstance(rec, dict)
                        and rec.get("state") == expected_state
                        and (expected_reason is None or rec.get("reason") == expected_reason)
                    ):
                        return last_doc
                except VmError:
                    pass
            time.sleep(0.2)
        raise VmError(
            f"Recorder {instance_id} did not reach state={expected_state!r} "
            f"(reason={expected_reason!r}) within {timeout}s; last={last_doc!r}"
        )

    def list_recorded_segments(
        self,
        *,
        workspace_name: str = DEFAULT_USB_MIC.workspace_name,
        stream: str = "raw",
    ) -> list[str]:
        """Return sorted promoted ``.flac`` segment paths for ``workspace_name``."""
        res = self.exec(
            [
                "sh",
                "-eu",
                "-c",
                f"find /var/lib/silvasonic/recorder/{shlex.quote(workspace_name)}"
                f"/data/{shlex.quote(stream)} -type f -name '*.flac' 2>/dev/null | sort",
            ],
            check=False,
        )
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def verify_recorded_signal(
        self,
        flac_path: str,
        *,
        expected_freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
        expected_sample_rate_hz: int | None = DEFAULT_USB_MIC.sample_rate_hz,
    ) -> dict[str, Any]:
        """Decode ``flac_path`` inside the VM and verify it holds the known sine signal."""
        cmd = [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-vm/vm_audio_verify.py",
            "--flac",
            flac_path,
            "--expected-freq-hz",
            str(expected_freq_hz),
        ]
        if expected_sample_rate_hz is not None:
            cmd.extend(["--expected-sample-rate", str(expected_sample_rate_hz)])
        res = self.exec(cmd, check=False)
        doc = parse_json_stdout(res.stdout, context=f"vm_audio_verify {flac_path}")
        if res.returncode != 0 or doc.get("ok") is not True:
            raise VmError(f"recorded FLAC signal check failed for {flac_path}: {doc}")
        return doc

    def measure_boot(
        self, *, boot_index: int, instance_id: str = DEFAULT_USB_MIC.instance_id
    ) -> BootSample:
        """Collect kernel-to-recording monotonic timing for the current boot (R3d)."""
        res = self.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-vm/vm_boot_measure.py",
                "--instance",
                instance_id,
            ],
            check=True,
        )
        doc = parse_json_stdout(res.stdout, context="vm_boot_measure.py")
        return BootSample(
            boot_index=boot_index,
            boot_id=str(doc["boot_id"]),
            kernel_to_userspace_s=float(doc["kernel_to_userspace_s"]),
            kernel_to_recorder_exec_s=float(doc["kernel_to_recorder_exec_s"]),
            kernel_to_recording_s=float(doc["kernel_to_recording_s"]),
            critical_chain=str(doc["critical_chain"]),
        )

    # ── Station install helpers (mirroring StationBox) ───────────────────────

    def write_gateway_env(self, *, gateway_password: str = "vm-test-password") -> None:
        """Write the one file an empty Debian 13 needs before the install (until ADR-0056 P4)."""
        hash_res = self.exec(
            ["/usr/bin/caddy", "hash-password", "--plaintext", gateway_password],
            check=True,
        )
        pw_hash = hash_res.stdout.strip().splitlines()[-1].strip()
        self.write_file(
            "/etc/silvasonic/gateway.env",
            build_gateway_env_content(pw_hash),
            mode=0o600,
            owner="root:root",
        )

    def stage_tarball(self, tarball_path: Path, *, refresh_scripts: bool = True) -> str:
        """Copy ``tarball_path`` into ``/root/silvasonic-release``, fsync, verify SHA-256 (LX1)."""
        self.exec(["install", "-d", "-m", "0700", STAGED_RELEASE_DIR], check=True)
        dest = f"{STAGED_RELEASE_DIR}/{tarball_path.name}"
        self.copy_in(tarball_path, dest)
        self.exec(["chmod", "0644", dest], check=True)
        sync_and_verify_guest_file(self.exec, tarball_path, dest)

        if refresh_scripts:
            self.exec(
                ["python3", "-I", "-B", "-c", build_extract_operator_scripts_py(dest)],
                check=True,
            )
            self.exec(["sync"], check=True)
        return dest

    def stage_models_cache(self, host_cache_dir: Path) -> str:
        """Copy the offline stand-in models cache into ``/root/silvasonic-models-cache``."""
        dest = "/root/silvasonic-models-cache"
        self.exec(["rm", "-rf", dest], check=True)
        self.copy_in(host_cache_dir, dest, recursive=True, durable=True)
        self.exec(["chmod", "0700", dest], check=True)
        return dest

    def run_installer(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 240.0,
        input_text: str | None = None,
    ) -> tuple[int, dict[str, Any], VmCommandResult]:
        """Run staged ``install.py`` inside the VM and parse its JSON stdout."""
        res = self.exec(
            build_installer_argv(args),
            env=env,
            timeout=timeout,
            check=False,
            input_text=input_text,
        )
        doc = parse_json_stdout(res.stdout, context=f"install.py {' '.join(args)}")
        return res.returncode, doc, res

    def run_accept_station(
        self,
        *,
        skip_recorder: bool = True,
        window_s: int = 5,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any], VmCommandResult]:
        """Run ``accept_station.py`` from ``/opt/silvasonic/current``."""
        res = self.exec(
            build_accept_station_argv(skip_recorder=skip_recorder, window_s=window_s),
            timeout=timeout,
            check=False,
        )
        doc = parse_json_stdout(res.stdout, context="accept_station.py")
        return res.returncode, doc, res

    # ── A/B slot rig helpers (R4) ────────────────────────────────────────────

    def read_active_slot(self) -> str:
        """Read ``/etc/silvasonic-slot`` (``A`` or ``B``) from the booted slot root."""
        return self.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip()

    def slot_status(self) -> dict[str, Any]:
        """Read current GRUB ``grubenv`` slot state via ``vm_slotctl.py``."""
        res = self.exec(
            ["python3", "-I", "-B", "/usr/local/lib/silvasonic-vm/vm_slotctl.py", "status"],
            check=True,
        )
        return parse_json_stdout(res.stdout, context="vm_slotctl.py status")

    def slot_try(self, slot: str, *, attempts: int = 2) -> dict[str, Any]:
        """Schedule a try-boot of ``slot`` with ``attempts`` boot tries."""
        res = self.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-vm/vm_slotctl.py",
                "try",
                slot,
                "--attempts",
                str(attempts),
            ],
            check=True,
        )
        return parse_json_stdout(res.stdout, context=f"vm_slotctl.py try {slot}")

    def slot_confirm(self) -> dict[str, Any]:
        """Confirm the currently booted slot in ``grubenv``."""
        res = self.exec(
            ["python3", "-I", "-B", "/usr/local/lib/silvasonic-vm/vm_slotctl.py", "confirm"],
            check=True,
        )
        return parse_json_stdout(res.stdout, context="vm_slotctl.py confirm")


# ── One-time content-keyed VM image builders (R1, R4) ────────────────────────


def _resize_qcow2(image_path: Path, size: str) -> None:
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        raise VmError("qemu-img is required")
    proc = subprocess.run(
        [qemu_img, "resize", "-q", str(image_path), size],
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0:
        raise VmError(f"qemu-img resize failed: {proc.stderr.strip()}")


def _create_empty_qcow2(image_path: Path, size: str) -> None:
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        raise VmError("qemu-img is required")
    image_path.parent.mkdir(parents=True, exist_ok=True)
    if image_path.exists():
        image_path.unlink()
    proc = subprocess.run(
        [qemu_img, "create", "-q", "-f", "qcow2", str(image_path), size],
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0:
        raise VmError(f"qemu-img create failed: {proc.stderr.strip()}")


def provision_base_command(env: Mapping[str, str]) -> list[str]:
    """Return the guest command that provisions the base image.

    ``SILVASONIC_VM_APT_MIRROR`` names another mirror of the Debian archive for
    this one download. APT checks the same signatures whichever mirror serves it.
    """
    command = ["bash", "/usr/local/lib/silvasonic-vm/vm_provision_base.sh"]
    mirror = env.get(_APT_MIRROR_ENV, "").strip()
    if not mirror:
        return command
    if _APT_MIRROR_RE.fullmatch(mirror) is None:
        raise VmError(f"{_APT_MIRROR_ENV} is not a plain http(s) URL: {mirror!r}")
    return ["env", f"{_APT_MIRROR_ENV}={mirror}", *command]


def ensure_vm_base_image(
    repo_root: Path,
    *,
    arch: str | None = None,
    assets_dir: Path = VM_ASSETS_DIR,
) -> tuple[Path, Path, DownloadRecord, CloudImagePin, list[str]]:
    """Build (or reuse) the prepared Debian 13 base VM QCOW2 once per content (R1).

    Downloads happen strictly here and every downloaded URL/apt package list is
    returned so the build command names them in its output.
    """
    target_arch = arch or host_arch()
    pins = load_cloud_image_pins(assets_dir=assets_dir)
    pin = pins.get(target_arch)
    if pin is None:
        raise VmError(f"no Debian 13 cloud image pin configured for arch={target_arch!r}")

    cache_dir = repo_root / ".tmp" / "vm-cache" / "cloud"
    images_root = repo_root / ".tmp" / "vm-images"
    images_root.mkdir(parents=True, exist_ok=True)
    priv_key, pub_key = ensure_ssh_keypair(images_root / "ssh")

    cloud_qcow2, dl_record = download_pinned_cloud_image(pin, cache_dir=cache_dir)
    pub_text = pub_key.read_text(encoding="utf-8")
    base_key = compute_vm_base_image_key(pin, ssh_public_key=pub_text, assets_dir=assets_dir)
    final_base = images_root / f"station-base-{base_key}-{target_arch}.qcow2"
    lock_path = images_root / f".base-{target_arch}.lock"
    cloud_line = (
        f"{'DOWNLOAD' if dl_record.downloaded else 'CACHED'}: {dl_record.url} "
        f"(sha512={dl_record.sha512[:16]}...)"
    )
    print(cloud_line, file=sys.stderr, flush=True)
    downloads_noted: list[str] = [cloud_line]

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        acquire_lock_bounded(lock_fh, timeout_s=1800.0, label=f"vm-base-{target_arch}")
        if final_base.is_file():
            return final_base, priv_key, dl_record, pin, downloads_noted

        staging = images_root / f".staging-base-{base_key}-{os.getpid()}.qcow2"
        work_dir = images_root / f".work-base-{base_key}-{os.getpid()}"
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(cloud_qcow2, staging)
            _resize_qcow2(staging, "8G")
            seed_iso = ensure_nocloud_seed(
                work_dir / "seed.iso",
                public_key=pub_key.read_text(encoding="utf-8"),
                instance_id=f"silvasonic-base-{base_key}",
            )
            vm = StationVm(
                staging,
                work_dir=work_dir,
                ssh_key=priv_key,
                arch=target_arch,
                case_name=f"build-base-{base_key}",
                restrict_network=False,  # Build phase only: installs Debian runtime packages.
                seed_iso=seed_iso,
                use_overlay=False,
            )
            try:
                vm.start(boot_timeout=300.0, wait_systemd=True)
                vm.exec(["install", "-d", "-m", "0755", "/usr/local/lib/silvasonic-vm"], check=True)
                for asset_name in (
                    "vm_provision_base.sh",
                    "vm_usb_mic.py",
                    "vm_audio_verify.py",
                    "vm_boot_measure.py",
                    "vm_slotctl.py",
                ):
                    dst = f"/usr/local/lib/silvasonic-vm/{asset_name}"
                    vm.copy_in(assets_dir / asset_name, dst)
                    vm.exec(["chmod", "0755", dst], check=True)

                prov_res = vm.exec(
                    provision_base_command(os.environ),
                    timeout=_PROVISION_TIMEOUT_S,
                    check=True,
                )
                for line in prov_res.stdout.splitlines():
                    if line.startswith(("VM_APT_DOWNLOADS:", "VM_APT_INSTALLED:", "VM_KERNEL:")):
                        print(line, file=sys.stderr, flush=True)
                        downloads_noted.append(line)
                vm.shutdown(timeout=90.0)
            finally:
                vm.close()
            os.replace(staging, final_base)
        finally:
            if staging.exists():
                staging.unlink()
            shutil.rmtree(work_dir, ignore_errors=True)

    return final_base, priv_key, dl_record, pin, downloads_noted


def ensure_vm_slot_image(
    repo_root: Path,
    *,
    base_image: Path,
    base_key: str,
    ssh_key: Path,
    arch: str | None = None,
    assets_dir: Path = VM_ASSETS_DIR,
) -> Path:
    """Build (or reuse) the ADR-0056 §6.3 A/B slot GPT disk image once per content (R4)."""
    target_arch = arch or host_arch()
    images_root = repo_root / ".tmp" / "vm-images"
    images_root.mkdir(parents=True, exist_ok=True)
    slot_key = compute_slot_image_key(base_key=base_key, arch=target_arch, assets_dir=assets_dir)
    final_slot = images_root / f"station-slot-{slot_key}-{target_arch}.qcow2"
    lock_path = images_root / f".slot-{target_arch}.lock"

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        acquire_lock_bounded(lock_fh, timeout_s=1800.0, label=f"vm-slot-{target_arch}")
        if final_slot.is_file():
            return final_slot

        staging = images_root / f".staging-slot-{slot_key}-{os.getpid()}.qcow2"
        work_dir = images_root / f".work-slot-{slot_key}-{os.getpid()}"
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            _create_empty_qcow2(staging, "9G")
            grub_cfg_path = work_dir / "slot-grub.cfg"
            grubenv_path = work_dir / "slot-grubenv"
            grub_cfg_path.write_text(render_grub_cfg(arch=target_arch), encoding="utf-8")
            grubenv_path.write_bytes(serialize_grubenv(SlotState().to_grubenv_dict()))

            vm = StationVm(
                base_image,
                work_dir=work_dir,
                ssh_key=ssh_key,
                arch=target_arch,
                case_name=f"build-slot-{slot_key}",
                restrict_network=True,
                extra_disk=staging,
                use_overlay=True,
            )
            try:
                vm.start(boot_timeout=240.0, wait_systemd=True)
                vm.copy_in(
                    assets_dir / "build_slot_disk.sh",
                    "/usr/local/lib/silvasonic-vm/build_slot_disk.sh",
                )
                vm.exec(
                    ["chmod", "0755", "/usr/local/lib/silvasonic-vm/build_slot_disk.sh"],
                    check=True,
                )
                vm.copy_in(grub_cfg_path, "/usr/local/lib/silvasonic-vm/slot-grub.cfg")
                vm.copy_in(grubenv_path, "/usr/local/lib/silvasonic-vm/slot-grubenv")
                vm.exec(
                    [
                        "bash",
                        "/usr/local/lib/silvasonic-vm/build_slot_disk.sh",
                        "/dev/vdb",
                        "/usr/local/lib/silvasonic-vm/slot-grub.cfg",
                        "/usr/local/lib/silvasonic-vm/slot-grubenv",
                    ],
                    timeout=600.0,
                    check=True,
                )
                vm.shutdown(timeout=90.0)
            finally:
                vm.close()
            os.replace(staging, final_slot)
        finally:
            if staging.exists():
                staging.unlink()
            shutil.rmtree(work_dir, ignore_errors=True)

    return final_slot


def ensure_builder_images_pulled(
    *,
    arch: str,
    podman_bin: str = "podman",
    timeout: float = 600.0,
) -> list[str]:
    """Pull missing Stage 2 Podman builder images inside ``just build-vm`` and name each (L2)."""
    records: list[str] = []
    for image_ref in (RUST_DEBIAN13_IMAGE, UV_IMAGE):
        if image_exists_for_arch(image_ref, arch=arch, podman_bin=podman_bin):
            line = f"CACHED: {image_ref} (platform=linux/{arch})"
            print(line, file=sys.stderr, flush=True)
            records.append(line)
            continue
        line = f"DOWNLOAD: {image_ref} (platform=linux/{arch})"
        print(line, file=sys.stderr, flush=True)
        records.append(line)
        try:
            proc = subprocess.run(
                [podman_bin, "pull", "--platform", f"linux/{arch}", image_ref],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise VmError(f"podman pull timed out after {timeout}s for {image_ref}") from exc
        if proc.returncode != 0:
            raise VmError(
                f"podman pull failed for {image_ref} (linux/{arch}, exit {proc.returncode}): "
                f"{proc.stderr.strip()}"
            )
    return records


__all__ = [
    "StationVm",
    "VmCommandResult",
    "build_qemu_cmd",
    "build_scp_to_cmd",
    "build_ssh_cmd",
    "detect_kvm",
    "ensure_builder_images_pulled",
    "ensure_vm_base_image",
    "ensure_vm_slot_image",
    "parse_usernet_hostfwd_port",
    "qemu_binary_for_arch",
    "reap_process",
]
