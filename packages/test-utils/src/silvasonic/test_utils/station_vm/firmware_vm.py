"""Firmware-booted QEMU station VM runner with watchdog, QMP monitor, and R6 power cuts.

Runs a guest disk image (raw or QCOW2) through :class:`FirmwareStateMachine` on
every boot:
- Reads the partition table, ``autoboot.txt``, ``config.txt``, kernel,
  initramfs, and command-line file directly from the disk image before each
  QEMU launch (R1).
- Connects ``virtio-serial`` port ``org.silvasonic.bootctl`` to the host
  :class:`BootctlServer` so one-shot ``reboot '0 tryboot'`` requests leave the
  guest out of band without touching the disk (R2).
- Injects big-endian ``partition`` and ``tryboot`` firmware numbers via real
  FDT patching on ``arm64`` and via a prepended ``newc`` CPIO initramfs overlay
  populating ``/run/silvasonic-dt/chosen/bootloader/`` on ``amd64`` (R3).
- Attaches QEMU's ``i6300esb`` PCI hardware watchdog (``-action watchdog=poweroff``)
  plus a host-side ``watchdog.open_timeout`` timer before user space opens
  ``/dev/watchdog``; both are omitted when ``watchdog_enabled=False`` (R4).
- Supports ``SIGKILL`` power cuts at a named file write or output line of a
  guest program (R6), and keeps all Unix sockets in a short directory <= 107
  bytes (R9).
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import select
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from silvasonic.test_utils.station_box.box import (
    SystemdState,
    parse_json_stdout,
    parse_systemd_state,
    reap_process,
)
from silvasonic.test_utils.station_box.bundle import host_arch
from silvasonic.test_utils.station_vm.assets.vm_boot_channel import (
    BOOTCTL_PORT_NAME,
    BootedState,
)
from silvasonic.test_utils.station_vm.disk_io import detect_disk_format
from silvasonic.test_utils.station_vm.errors import VmError
from silvasonic.test_utils.station_vm.firmware import (
    BootctlServer,
    BootloaderError,
    BootPlan,
    FirmwareStateMachine,
    GuestExitKind,
    OnInvalidBootPartition,
    build_dt_initramfs_overlay,
    make_short_socket_dir,
    patch_fdt_bootloader_chosen,
)
from silvasonic.test_utils.station_vm.vm import (
    VmCommandResult,
    build_scp_to_cmd,
    build_ssh_cmd,
    detect_kvm,
    parse_usernet_hostfwd_port,
    qemu_binary_for_arch,
    sync_and_verify_guest_file,
)

_VALID_DISK_CACHES: frozenset[str] = frozenset(
    {"writeback", "none", "directsync", "writethrough", "unsafe"}
)


class SupportsPowerCutSpawn(Protocol):
    """Minimal VM interface needed by :func:`power_cut_on_file` and :func:`power_cut_on_line`."""

    def spawn_exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        """Start a background command inside the guest."""

    def power_cut(self) -> Any:
        """Immediately kill QEMU with ``SIGKILL``."""


@dataclasses.dataclass(frozen=True)
class GuestExitRecord:
    """Observed outcome of one QEMU guest run."""

    exit_kind: GuestExitKind
    returncode: int
    qmp_events: tuple[dict[str, Any], ...]
    boot_plan: BootPlan
    elapsed_s: float
    guest_panicked: bool = False
    guest_reset: bool = False


def resolve_open_timeout_s(
    plan: BootPlan, *, explicit_override: float | None = None
) -> float | None:
    """Compute the host-side pre-open watchdog budget from ``plan`` and any test override (L2).

    Matches ADR-0044 §5.5:
    - An explicit positive test override wins.
    - When ``watchdog.open_timeout`` is on the kernel command line, adds
      ``kernel_watchdog_timeout`` from ``config.txt`` (if present), because the
      hardware watchdog expires that many seconds after the kernel stops
      servicing it.
    - When only ``kernel_watchdog_timeout`` is set in ``config.txt``, uses it
      as the host stand-in for the firmware-armed kernel watchdog.
    """
    if explicit_override is not None:
        return explicit_override if explicit_override > 0 else None
    if plan.watchdog_open_timeout_s is not None:
        return float(plan.watchdog_open_timeout_s + (plan.kernel_watchdog_timeout_s or 0))
    if plan.kernel_watchdog_timeout_s is not None:
        return float(plan.kernel_watchdog_timeout_s)
    return None


def build_firmware_qemu_cmd(
    *,
    arch: str,
    disk_path: Path,
    disk_format: Literal["raw", "qcow2"],
    kernel_path: Path,
    initrd_path: Path | None,
    cmdline: str,
    qmp_socket: Path,
    bootctl_socket: Path,
    serial_log: Path,
    ssh_host_port: int = 0,
    use_kvm: bool = True,
    restrict_network: bool = True,
    disk_cache: str = "writeback",
    ram_mb: int = 2048,
    cpus: int = 2,
    watchdog_enabled: bool = True,
    dtb_path: Path | None = None,
    qemu_bin: str | None = None,
) -> list[str]:
    """Build the headless direct-kernel QEMU command line for one firmware-booted VM run."""
    if disk_cache not in _VALID_DISK_CACHES:
        raise VmError(
            f"unsupported disk_cache={disk_cache!r}; expected one of {sorted(_VALID_DISK_CACHES)}"
        )
    emulator = qemu_bin or qemu_binary_for_arch(arch)
    # `pc`, not `q35`: q35's chipset brings a second hardware watchdog (iTCO), and the board has
    # one. With two, the guest could open the wrong one, and a control without any still had one.
    machine = "pc" if arch == "amd64" else "virt"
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
        "-action",
        "reboot=shutdown",
        "-action",
        "shutdown=poweroff",
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-accel", "tcg", "-cpu", "max"])

    cmd.extend(["-kernel", str(kernel_path)])
    if initrd_path is not None:
        cmd.extend(["-initrd", str(initrd_path)])
    if dtb_path is not None:
        cmd.extend(["-dtb", str(dtb_path)])
    cmd.extend(["-append", cmdline])

    # Out-of-band guest -> host tryboot & watchdog-armed channel (R2).
    cmd.extend(
        [
            "-device",
            "virtio-serial-pci",
            "-chardev",
            f"socket,id=bootctl,path={bootctl_socket},server=off",
            "-device",
            f"virtserialport,chardev=bootctl,name={BOOTCTL_PORT_NAME}",
        ]
    )

    # Guest kernel panic notification via QMP GUEST_PANICKED without stopping QEMU so
    # `panic=<N>` on the kernel command line is genuinely exercised (M1).
    cmd.extend(["-device", "pvpanic-pci", "-action", "panic=none"])

    # Hardware PCI watchdog fed by guest kernel `i6300esb` (R4).
    if watchdog_enabled:
        cmd.extend(["-device", "i6300esb", "-action", "watchdog=poweroff"])

    cmd.extend(
        [
            "-drive",
            f"file={disk_path},if=virtio,format={disk_format},cache={disk_cache}",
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


def classify_qmp_exit(
    events: Sequence[Mapping[str, Any]],
    *,
    returncode: int,
    killed_by_host: bool,
    open_timeout_fired: bool,
) -> GuestExitKind:
    """Classify one completed QEMU process exit from its QMP event stream and signals."""
    if open_timeout_fired:
        return "watchdog_open_timeout"
    if killed_by_host:
        return "power_cut"

    event_names = [str(ev.get("event", "")) for ev in events]
    if "WATCHDOG" in event_names:
        return "watchdog"
    if "GUEST_PANICKED" in event_names:
        return "panic"

    for ev in reversed(events):
        if ev.get("event") == "SHUTDOWN":
            data = ev.get("data")
            if isinstance(data, Mapping):
                is_guest = bool(data.get("guest"))
                reason = str(data.get("reason", ""))
                if is_guest and reason == "guest-reset":
                    return "guest_reset"
                if is_guest and reason in ("guest-shutdown", "guest-poweroff"):
                    return "guest_shutdown"
    if returncode == -9:
        return "power_cut"
    return "unexpected_exit"


class _QmpEventMonitor:
    """Persistent QMP client that resolves SSH hostfwd port and records async QMP events."""

    def __init__(self, qmp_socket: Path) -> None:
        self._socket_path = qmp_socket
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._buf = bytearray()

    def _readline(self, timeout_s: float) -> str:
        assert self._sock is not None
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out reading QMP line")
            rlist, _, _ = select.select([self._sock], [], [], remaining)
            if not rlist:
                continue
            chunk = self._sock.recv(4096)
            if not chunk:
                return ""
            self._buf.extend(chunk)
        idx = self._buf.index(b"\n")
        line = bytes(self._buf[:idx]).decode("utf-8", errors="replace")
        del self._buf[: idx + 1]
        return line

    def _read_reply(self, timeout_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            raw = self._readline(remaining)
            if not raw:
                raise VmError("QMP closed connection before returning reply")
            doc: dict[str, Any] = json.loads(raw)
            if "event" in doc:
                with self._lock:
                    self._events.append(doc)
                continue
            return doc

    def connect_and_query_ssh_port(self, *, timeout: float = 20.0) -> int:
        """Connect to QEMU QMP, negotiate capabilities, query SSH port, and start event reader."""
        deadline = time.monotonic() + timeout
        last_err = "QMP socket never appeared"
        while time.monotonic() < deadline:
            if self._socket_path.exists():
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.settimeout(5.0)
                    sock.connect(str(self._socket_path))
                    self._sock = sock
                    _ = self._readline(5.0)  # QMP greeting
                    sock.sendall(b'{"execute":"qmp_capabilities"}\n')
                    _ = self._read_reply(5.0)
                    sock.sendall(
                        b'{"execute":"human-monitor-command",'
                        b'"arguments":{"command-line":"info usernet"}}\n'
                    )
                    reply = self._read_reply(5.0)
                    ret = reply.get("return", "")
                    if isinstance(ret, str):
                        port = parse_usernet_hostfwd_port(ret, guest_port=22)
                        self._thread = threading.Thread(target=self._event_loop, daemon=True)
                        self._thread.start()
                        return port
                except (OSError, TimeoutError, json.JSONDecodeError, VmError) as exc:
                    last_err = str(exc)
                    with contextlib.suppress(OSError):
                        sock.close()
                    self._sock = None
                    self._buf.clear()
            time.sleep(0.05)
        raise VmError(f"failed to attach QMP monitor at {self._socket_path}: {last_err}")

    def _event_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                rlist, _, _ = select.select([self._sock], [], [], 0.1)
            except OSError:
                break
            if not rlist:
                continue
            try:
                chunk = self._sock.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            self._buf.extend(chunk)
            while b"\n" in self._buf:
                idx = self._buf.index(b"\n")
                raw = bytes(self._buf[:idx]).decode("utf-8", errors="replace").strip()
                del self._buf[: idx + 1]
                if not raw:
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    doc = json.loads(raw)
                    if isinstance(doc, dict) and "event" in doc:
                        with self._lock:
                            self._events.append(doc)

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        """Snapshot of all QMP events recorded so far for this boot."""
        with self._lock:
            return tuple(self._events)

    def join_and_close(self, *, timeout: float = 2.0) -> tuple[dict[str, Any], ...]:
        """Drain remaining QMP events after QEMU exits and close the socket."""
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                self._stop.set()
                self._thread.join(timeout=1.0)
            self._thread = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        return self.events


def _dump_arm64_virt_dtb(
    *,
    qemu_bin: str,
    use_kvm: bool,
    ram_mb: int,
    cpus: int,
    out_dtb: Path,
) -> bytes:
    """Dump QEMU's baseline ``arm64`` ``virt`` device tree so R3 properties can be patched in."""
    cmd = [
        qemu_bin,
        "-machine",
        f"virt,dumpdtb={out_dtb}",
        "-m",
        str(ram_mb),
        "-smp",
        str(cpus),
        "-display",
        "none",
        "-monitor",
        "none",
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-accel", "tcg", "-cpu", "max"])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30.0, check=False)
    if proc.returncode != 0 or not out_dtb.is_file():
        raise VmError(f"failed to dump arm64 virt DTB: {proc.stderr.strip()}")
    return out_dtb.read_bytes()


class FirmwareStationVm:
    """QEMU station VM booted through the host-side Pi 5 firmware stand-in (R1-R4, R6, R9)."""

    def __init__(
        self,
        disk_path: Path,
        *,
        work_dir: Path,
        ssh_key: Path,
        arch: str | None = None,
        case_name: str = "firmware-vm",
        restrict_network: bool = True,
        disk_cache: str = "writeback",
        ram_mb: int = 2048,
        cpus: int = 2,
        watchdog_enabled: bool = True,
        watchdog_open_timeout_s: float | None = None,
        on_invalid_partition: OnInvalidBootPartition = "halt",
        walk_preferred_partition: int | None = None,
        state_machine: FirmwareStateMachine | None = None,
    ) -> None:
        """Create a firmware-booted VM handle (not yet started)."""
        if disk_cache not in _VALID_DISK_CACHES:
            raise VmError(
                f"unsupported disk_cache={disk_cache!r}; "
                f"expected one of {sorted(_VALID_DISK_CACHES)}"
            )
        self.disk_path = disk_path
        self.arch = arch or host_arch()
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.ssh_key = ssh_key
        self.case_name = case_name
        self.restrict_network = restrict_network
        self.disk_cache = disk_cache
        self.ram_mb = ram_mb
        self.cpus = cpus
        self.watchdog_enabled = watchdog_enabled
        self.watchdog_open_timeout_s = watchdog_open_timeout_s
        self.use_kvm = detect_kvm(target_arch=self.arch)
        self.accel = "kvm" if self.use_kvm else "tcg"
        self.state_machine = (
            state_machine
            if state_machine is not None
            else FirmwareStateMachine(
                on_invalid_partition=on_invalid_partition,
                walk_preferred_partition=walk_preferred_partition,
            )
        )
        self.on_invalid_partition: OnInvalidBootPartition = self.state_machine.on_invalid_partition

        self.serial_log = self.work_dir / "serial.log"
        self.qemu_stderr_log = self.work_dir / "qemu-stderr.log"
        self._socket_dir: tempfile.TemporaryDirectory[str] | None = None
        self._bootctl_server: BootctlServer | None = None
        self._qmp_monitor: _QmpEventMonitor | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_fh: Any = None
        self._boot_started_at: float = 0.0
        self._boot_counter: int = 0
        self._current_plan: BootPlan | None = None
        self._killed_by_host: bool = False
        self._open_timeout_fired: bool = False
        self._open_timeout_cancel = threading.Event()
        self._open_timeout_thread: threading.Thread | None = None
        self.ssh_port: int = 0
        self.last_exit: GuestExitRecord | None = None

    @property
    def is_running(self) -> bool:
        """Return True iff the QEMU process is currently alive."""
        return self._proc is not None and self._proc.poll() is None

    @property
    def current_boot_plan(self) -> BootPlan | None:
        """Return the ``BootPlan`` resolved for the active or most recent boot."""
        return self._current_plan

    @property
    def bootctl_socket(self) -> Path | None:
        """Return the active host ``bootctl.sock`` path while running."""
        return self._bootctl_server.socket_path if self._bootctl_server is not None else None

    @property
    def watchdog_armed(self) -> bool:
        """Return True iff the guest has reported opening ``/dev/watchdog`` over bootctl."""
        return self._bootctl_server is not None and self._bootctl_server.watchdog_armed.is_set()

    def __enter__(self) -> FirmwareStationVm:
        """Boot the VM on context entry."""
        self.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Stop QEMU and release sockets on context exit."""
        self.close()

    def _attach_qmp_monitor(self, qmp_socket: Path) -> int:
        monitor = _QmpEventMonitor(qmp_socket)
        self._qmp_monitor = monitor
        return monitor.connect_and_query_ssh_port(timeout=20.0)

    def _prepare_boot_artifacts(
        self, plan: BootPlan, *, qemu_bin: str
    ) -> tuple[Path, Path | None, str, Path | None]:
        self._boot_counter += 1
        boot_dir = self.work_dir / f"boot-{self._boot_counter:03d}"
        boot_dir.mkdir(parents=True, exist_ok=True)

        kernel_path = boot_dir / "kernel"
        kernel_path.write_bytes(plan.kernel_bytes)

        cmdline = plan.cmdline
        initrd_path: Path | None = None
        dtb_path: Path | None = None

        if self.arch == "arm64":
            if plan.initramfs_bytes is not None:
                initrd_path = boot_dir / "initrd"
                if self.watchdog_enabled:
                    overlay = build_dt_initramfs_overlay(
                        partition=plan.partition_index,
                        tryboot=plan.tryboot,
                        include_dt_files=False,
                        watch_watchdog=True,
                    )
                    initrd_path.write_bytes(overlay + plan.initramfs_bytes)
                    if "rdinit=" not in cmdline:
                        cmdline = f"{cmdline} rdinit=/.silvasonic-dt/init"
                else:
                    initrd_path.write_bytes(plan.initramfs_bytes)
            base_dtb = _dump_arm64_virt_dtb(
                qemu_bin=qemu_bin,
                use_kvm=self.use_kvm,
                ram_mb=self.ram_mb,
                cpus=self.cpus,
                out_dtb=boot_dir / "virt-base.dtb",
            )
            patched = patch_fdt_bootloader_chosen(
                base_dtb, partition=plan.partition_index, tryboot=plan.tryboot
            )
            dtb_path = boot_dir / "virt-patched.dtb"
            dtb_path.write_bytes(patched)
        else:
            # amd64 has no device tree: prepend 4-byte-aligned newc CPIO overlay with R3 files
            # (and, when watchdog is enabled, the M1 no-SSH watchdog-armed virtio-serial reporter).
            if plan.initramfs_bytes is None:
                raise BootloaderError(
                    f"amd64 DT stand-in requires an initramfs to expose {plan.partition_index}/"
                    f"tryboot={plan.tryboot}, but partition {plan.partition_index} has none"
                )
            overlay = build_dt_initramfs_overlay(
                partition=plan.partition_index,
                tryboot=plan.tryboot,
                include_dt_files=True,
                watch_watchdog=self.watchdog_enabled,
            )
            initrd_path = boot_dir / "initrd"
            initrd_path.write_bytes(overlay + plan.initramfs_bytes)
            if "rdinit=" not in cmdline:
                cmdline = f"{cmdline} rdinit=/.silvasonic-dt/init"

        return kernel_path, initrd_path, cmdline, dtb_path

    def _start_open_timeout_watchdog(self, plan: BootPlan) -> None:
        if not self.watchdog_enabled:
            return
        limit = resolve_open_timeout_s(plan, explicit_override=self.watchdog_open_timeout_s)
        if limit is None or limit <= 0:
            return

        self._open_timeout_cancel.clear()
        self._open_timeout_fired = False
        bootctl = self._bootctl_server

        def _watch() -> None:
            deadline = time.monotonic() + limit
            while not self._open_timeout_cancel.is_set():
                if bootctl is not None and bootctl.watchdog_armed.is_set():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc = self._proc
                    if proc is not None and proc.poll() is None:
                        self._open_timeout_fired = True
                        with contextlib.suppress(OSError):
                            proc.kill()
                    return
                self._open_timeout_cancel.wait(timeout=min(0.05, remaining))

        self._open_timeout_thread = threading.Thread(target=_watch, daemon=True)
        self._open_timeout_thread.start()

    def _stop_open_timeout_watchdog(self) -> None:
        self._open_timeout_cancel.set()
        if self._open_timeout_thread is not None:
            self._open_timeout_thread.join(timeout=2.0)
            self._open_timeout_thread = None

    def mark_watchdog_armed(self) -> None:
        """Manually signal that the guest has opened ``/dev/watchdog`` (disarms open timeout)."""
        if self._bootctl_server is not None:
            self._bootctl_server.watchdog_armed.set()

    def _cleanup_runtime_resources(self) -> None:
        self._stop_open_timeout_watchdog()
        if self._qmp_monitor is not None:
            self._qmp_monitor.join_and_close(timeout=1.0)
            self._qmp_monitor = None
        if self._bootctl_server is not None:
            self._bootctl_server.close()
            self._bootctl_server = None
        if self._socket_dir is not None:
            self._socket_dir.cleanup()
            self._socket_dir = None
        if self._stderr_fh is not None:
            with contextlib.suppress(OSError):
                self._stderr_fh.close()
            self._stderr_fh = None
        self.ssh_port = 0

    def start(
        self,
        *,
        boot_timeout: float = 180.0,
        wait_ssh: bool = True,
        wait_systemd: bool = True,
    ) -> BootPlan:
        """Resolve the boot plan from disk, launch QEMU, and optionally wait for SSH/systemd."""
        if self.is_running:
            raise VmError(f"VM {self.case_name} is already running")

        self._cleanup_runtime_resources()
        plan = self.state_machine.plan_next_boot(self.disk_path)
        self._current_plan = plan
        self._killed_by_host = False
        self._open_timeout_fired = False

        if plan.outcome == "halt":
            return plan

        emulator = shutil.which(qemu_binary_for_arch(self.arch))
        if emulator is None:
            raise VmError(f"QEMU emulator not found on PATH: {qemu_binary_for_arch(self.arch)}")

        kernel_path, initrd_path, cmdline, dtb_path = self._prepare_boot_artifacts(
            plan, qemu_bin=emulator
        )
        disk_format = detect_disk_format(self.disk_path)

        self._socket_dir = make_short_socket_dir(prefix="svm-")
        qmp_socket = Path(self._socket_dir.name) / "qmp.sock"
        bootctl_socket = Path(self._socket_dir.name) / "bootctl.sock"

        self._bootctl_server = BootctlServer(bootctl_socket)
        self._bootctl_server.start()

        cmd = build_firmware_qemu_cmd(
            arch=self.arch,
            disk_path=self.disk_path,
            disk_format=disk_format,
            kernel_path=kernel_path,
            initrd_path=initrd_path,
            cmdline=cmdline,
            qmp_socket=qmp_socket,
            bootctl_socket=bootctl_socket,
            serial_log=self.serial_log,
            ssh_host_port=0,
            use_kvm=self.use_kvm,
            restrict_network=self.restrict_network,
            disk_cache=self.disk_cache,
            ram_mb=self.ram_mb,
            cpus=self.cpus,
            watchdog_enabled=self.watchdog_enabled,
            dtb_path=dtb_path,
            qemu_bin=emulator,
        )

        self._stderr_fh = self.qemu_stderr_log.open("wb")
        self._boot_started_at = time.monotonic()
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_fh,
        )
        try:
            self.ssh_port = self._attach_qmp_monitor(qmp_socket)
            self._start_open_timeout_watchdog(plan)
            if wait_ssh:
                self.wait_for_ssh(timeout=boot_timeout)
                if wait_systemd:
                    self.wait_for_systemd(timeout=min(120.0, boot_timeout))
        except BaseException as exc:
            diag = self.collect_diagnostics(lines=120)
            self.close()
            if isinstance(exc, VmError) and diag not in str(exc):
                raise VmError(f"{exc}\n{diag}") from exc
            raise
        return plan

    def _finalize_exit(self, returncode: int) -> GuestExitRecord:
        assert self._current_plan is not None
        elapsed = time.monotonic() - self._boot_started_at
        self._stop_open_timeout_watchdog()
        events = (
            self._qmp_monitor.join_and_close(timeout=2.0) if self._qmp_monitor is not None else ()
        )
        self._qmp_monitor = None
        pending_arg = (
            self._bootctl_server.pending_reboot_arg if self._bootctl_server is not None else None
        )
        exit_kind = classify_qmp_exit(
            events,
            returncode=returncode,
            killed_by_host=self._killed_by_host,
            open_timeout_fired=self._open_timeout_fired,
        )
        guest_panicked = any(ev.get("event") == "GUEST_PANICKED" for ev in events)
        guest_reset = any(
            ev.get("event") == "SHUTDOWN"
            and isinstance(ev.get("data"), Mapping)
            and bool(ev["data"].get("guest"))
            and str(ev["data"].get("reason", "")) == "guest-reset"
            for ev in events
        )
        self.state_machine.record_guest_exit(exit_kind, pending_reboot_arg=pending_arg)
        record = GuestExitRecord(
            exit_kind=exit_kind,
            returncode=returncode,
            qmp_events=events,
            boot_plan=self._current_plan,
            elapsed_s=elapsed,
            guest_panicked=guest_panicked,
            guest_reset=guest_reset,
        )
        self.last_exit = record
        self._proc = None
        self._cleanup_runtime_resources()
        return record

    def wait_for_panic(self, *, timeout: float = 10.0) -> Literal["qmp", "serial"]:
        """Wait until QMP reports ``GUEST_PANICKED`` or the serial log records a kernel panic."""
        deadline = time.monotonic() + timeout
        while True:
            monitor = self._qmp_monitor
            if monitor is not None and any(
                ev.get("event") == "GUEST_PANICKED" for ev in monitor.events
            ):
                return "qmp"
            if self.serial_log.is_file():
                with contextlib.suppress(OSError):
                    if "Kernel panic" in self.serial_log.read_text(
                        encoding="utf-8", errors="replace"
                    ):
                        return "serial"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VmError(
                    f"VM {self.case_name} did not record a kernel panic within {timeout}s"
                )
            time.sleep(min(0.05, remaining))

    def wait_for_exit(self, *, timeout: float = 120.0) -> GuestExitRecord:
        """Wait for the running QEMU process to exit and update ``FirmwareStateMachine``."""
        if self._proc is None:
            if self.last_exit is not None:
                return self.last_exit
            raise VmError(f"VM {self.case_name} is not running")
        try:
            rc = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise VmError(f"VM {self.case_name} did not exit within {timeout}s") from exc
        return self._finalize_exit(rc)

    def power_cut(self) -> GuestExitRecord:
        """Simulate a sudden power cut via ``SIGKILL`` on QEMU (R2, R6)."""
        if self._proc is None:
            if self.last_exit is not None:
                return self.last_exit
            raise VmError(f"VM {self.case_name} is not running")
        self._killed_by_host = True
        if self._proc.poll() is None:
            self._proc.kill()
        rc = self._proc.wait(timeout=10.0)
        return self._finalize_exit(rc)

    def shutdown(self, *, timeout: float = 60.0) -> GuestExitRecord | None:
        """Power off the guest cleanly and finalize its exit."""
        if self._proc is None:
            return self.last_exit
        if self._proc.poll() is None:
            with contextlib.suppress(VmError):
                self.exec(["systemctl", "poweroff"], timeout=10.0, check=False)
            try:
                rc = self._proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._killed_by_host = True
                self._proc.kill()
                rc = self._proc.wait(timeout=10.0)
            return self._finalize_exit(rc)
        return self._finalize_exit(self._proc.returncode)

    def close(self) -> None:
        """Unconditionally stop QEMU and clean up sockets/file handles."""
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self._proc.wait(timeout=5.0)
            self._proc = None
        self._cleanup_runtime_resources()

    def reboot(
        self,
        *,
        boot_timeout: float = 180.0,
        wait_ssh: bool = True,
        wait_systemd: bool = True,
    ) -> BootPlan:
        """Trigger a plain guest reboot, wait for exit, and start the next boot via R1."""
        with contextlib.suppress(VmError):
            self.exec(["systemctl", "reboot"], timeout=15.0, check=False)
        self.wait_for_exit(timeout=90.0)
        return self.start(boot_timeout=boot_timeout, wait_ssh=wait_ssh, wait_systemd=wait_systemd)

    def tryboot(
        self,
        *,
        arg: str = "0 tryboot",
        boot_timeout: float = 180.0,
        wait_ssh: bool = True,
        wait_systemd: bool = True,
    ) -> BootPlan:
        """Ask the guest to request ``reboot '0 tryboot'`` via R2, wait for exit, and boot."""
        with contextlib.suppress(VmError):
            self.exec(
                [
                    "python3",
                    "-I",
                    "-B",
                    "/usr/local/lib/silvasonic-vm/vm_boot_channel.py",
                    "reboot",
                    arg,
                ],
                timeout=20.0,
                check=False,
            )
        exit_rec = self.wait_for_exit(timeout=90.0)
        if exit_rec.exit_kind != "guest_reset":
            raise VmError(
                f"expected clean guest_reset for tryboot({arg!r}), got {exit_rec.exit_kind}"
            )
        return self.start(boot_timeout=boot_timeout, wait_ssh=wait_ssh, wait_systemd=wait_systemd)

    def read_guest_boot_state(self, *, dt_dir: str | None = None) -> BootedState:
        """Run ``vm_boot_channel.py status`` inside the guest and return its ``BootedState``."""
        cmd = [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-vm/vm_boot_channel.py",
            "status",
        ]
        if dt_dir is not None:
            cmd.extend(["--dt-dir", dt_dir])
        res = self.exec(cmd, check=True)
        doc = parse_json_stdout(res.stdout, context="vm_boot_channel.py status")
        return BootedState(partition=int(doc["partition"]), tryboot=bool(doc["tryboot"]))

    def wait_for_ssh(self, *, timeout: float = 180.0) -> None:
        """Poll SSH over the runtime loopback port until the guest accepts commands."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise VmError(
                    f"QEMU exited prematurely (code={self._proc.returncode}) while waiting for SSH"
                )
            res = self.exec(["true"], timeout=8.0, check=False)
            if res.returncode == 0:
                return
            time.sleep(0.3)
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
        argv = build_ssh_cmd(port=self.ssh_port, key_path=self.ssh_key, remote_cmd=full_remote)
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
            raise VmError(f"SSH command timed out after {timeout}s: {cmd}") from exc
        result = VmCommandResult(
            args=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
        if check and result.returncode != 0:
            raise VmError(
                f"VM command failed (exit {result.returncode}): {cmd}\n"
                f"STDOUT:\n{result.stdout[-2000:]}\nSTDERR:\n{result.stderr[-2000:]}"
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
        argv = build_ssh_cmd(port=self.ssh_port, key_path=self.ssh_key, remote_cmd=full_remote)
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
        """Copy ``local_path`` into the running VM over loopback SCP (LX1 durable option)."""
        argv = build_scp_to_cmd(
            port=self.ssh_port,
            key_path=self.ssh_key,
            local_path=local_path,
            remote_path=remote_path,
            recursive=recursive,
        )
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=180.0, check=False)
        if proc.returncode != 0:
            raise VmError(f"scp {local_path} -> {remote_path} failed: {proc.stderr.strip()}")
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

    def power_cut_on_file(
        self,
        cmd: Sequence[str],
        *,
        trigger_file: str,
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
    ) -> GuestExitRecord:
        """Run ``cmd`` and ``SIGKILL`` QEMU once a 20 ms SSH poll observes ``trigger_file`` (R6).

        Because observation happens over a second SSH session, the guest program
        keeps running after writing ``trigger_file`` unless it blocks/waits there.
        """
        power_cut_on_file(self, cmd, trigger_file=trigger_file, env=env, timeout=timeout)
        assert self.last_exit is not None
        return self.last_exit

    def power_cut_on_line(
        self,
        cmd: Sequence[str],
        *,
        pattern: str | re.Pattern[str],
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
    ) -> tuple[GuestExitRecord, str]:
        """Run ``cmd`` and ``SIGKILL`` QEMU once SSH stdout delivers a matching line (R6).

        For a deterministic cut point, the guest program should flush and block
        after printing the marker line.
        """
        matched = power_cut_on_line(self, cmd, pattern=pattern, env=env, timeout=timeout)
        assert self.last_exit is not None
        return self.last_exit, matched

    def collect_diagnostics(self, *, lines: int = 120) -> str:
        """Collect serial console tail and QEMU stderr for failure diagnosis."""
        sections = [f"=== FirmwareStationVm diagnostics: {self.case_name} (accel={self.accel}) ==="]
        if self._current_plan is not None:
            sections.append(
                f"boot_plan: partition={self._current_plan.partition_index} "
                f"tryboot={self._current_plan.tryboot} "
                f"source={self._current_plan.selection_source} "
                f"cmdline={self._current_plan.cmdline!r}"
            )
        if self.serial_log.is_file():
            tail = "\n".join(
                self.serial_log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
            )
            sections.append(f"--- serial console (last {lines} lines) ---\n{tail}")
        if self.qemu_stderr_log.is_file():
            err_tail = self.qemu_stderr_log.read_text(encoding="utf-8", errors="replace")[-1500:]
            if err_tail.strip():
                sections.append(f"--- qemu stderr ---\n{err_tail.strip()}")
        return "\n".join(sections)


# ── R6: Named-moment power-cut triggers (file write & output line) ────────────


def power_cut_on_file(
    vm: SupportsPowerCutSpawn,
    cmd: Sequence[str],
    *,
    trigger_file: str,
    env: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> None:
    """Spawn ``cmd`` inside ``vm`` and call ``vm.power_cut()`` once ``trigger_file`` is observed.

    A second SSH session polls for ``trigger_file`` every 20 ms; the guest
    program therefore continues executing between creating ``trigger_file`` and
    receiving ``SIGKILL`` unless the program itself blocks after creating the
    marker (as ``kill_hook.sh`` does). Fails loudly if ``cmd`` exits before
    ``trigger_file`` is created or if ``timeout`` elapses.
    """
    watcher_cmd = [
        "sh",
        "-eu",
        "-c",
        'while [ ! -e "$1" ]; do sleep 0.02; done; printf "TRIGGERED\\n"',
        "_",
        trigger_file,
    ]
    watcher = vm.spawn_exec(watcher_cmd)
    program = vm.spawn_exec(cmd, env=env)
    try:
        assert watcher.stdout is not None
        w_fd = watcher.stdout.fileno()
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VmError(
                    f"trigger file {trigger_file!r} never appeared within {timeout}s for {cmd}"
                )
            rlist, _, _ = select.select([w_fd], [], [], min(0.05, remaining))
            if rlist:
                chunk = os.read(w_fd, 64)
                if chunk:
                    buf.extend(chunk)
                    if b"TRIGGERED" in buf:
                        vm.power_cut()
                        return
            if program.poll() is not None:
                # Give the watcher one brief tick in case the file was created right before exit.
                rlist2, _, _ = select.select([w_fd], [], [], 0.1)
                if rlist2:
                    buf.extend(os.read(w_fd, 64))
                if b"TRIGGERED" in buf:
                    vm.power_cut()
                    return
                out, err = program.communicate(timeout=5.0)
                raise VmError(
                    f"guest program exited before creating {trigger_file!r} "
                    f"(exit {program.returncode}):\nSTDOUT:\n{out}\nSTDERR:\n{err}"
                )
    finally:
        reap_process(watcher)
        reap_process(program)


def power_cut_on_line(
    vm: SupportsPowerCutSpawn,
    cmd: Sequence[str],
    *,
    pattern: str | re.Pattern[str],
    env: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> str:
    """Spawn ``cmd`` inside ``vm`` and call ``vm.power_cut()`` on the first matching output line.

    Reads ``cmd``'s SSH stdout stream incrementally. Because delivery over SSH
    is asynchronous, a program that must be cut before a subsequent write should
    flush stdout and block after printing the marker line. Returns the matched
    line (stripped of trailing newline). Fails loudly if ``cmd`` exits without
    printing a matching line or if ``timeout`` elapses.
    """
    regex = re.compile(pattern) if isinstance(pattern, str) else pattern
    program = vm.spawn_exec(cmd, env=env)
    seen_lines: list[str] = []
    try:
        assert program.stdout is not None
        out_fd = program.stdout.fileno()
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VmError(
                    f"no line matched {regex.pattern!r} within {timeout}s for {cmd}; "
                    f"captured={seen_lines[-20:]!r}"
                )
            rlist, _, _ = select.select([out_fd], [], [], min(0.05, remaining))
            if rlist:
                chunk = os.read(out_fd, 4096)
                if chunk:
                    buf.extend(chunk)
                    while b"\n" in buf:
                        nl = buf.index(b"\n")
                        line = bytes(buf[:nl]).decode("utf-8", errors="replace").rstrip("\r")
                        del buf[: nl + 1]
                        seen_lines.append(line)
                        if regex.search(line):
                            vm.power_cut()
                            return line
                    continue
                # EOF reached on stdout.
                if buf:
                    tail = bytes(buf).decode("utf-8", errors="replace").rstrip("\r")
                    buf.clear()
                    seen_lines.append(tail)
                    if regex.search(tail):
                        vm.power_cut()
                        return tail
                if program.poll() is None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        program.wait(timeout=1.0)
                break
            if program.poll() is not None:
                # Drain any unread bytes left in the pipe after exit.
                while True:
                    r_tail, _, _ = select.select([out_fd], [], [], 0.05)
                    if not r_tail:
                        break
                    chunk = os.read(out_fd, 4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                for tail_line in bytes(buf).decode("utf-8", errors="replace").splitlines():
                    seen_lines.append(tail_line)
                    if regex.search(tail_line):
                        vm.power_cut()
                        return tail_line
                break
        stderr_text = program.stderr.read() if program.stderr is not None else ""
        raise VmError(
            f"guest program exited (code {program.returncode}) without matching "
            f"{regex.pattern!r}:\nSTDOUT:\n"
            + "\n".join(seen_lines[-40:])
            + f"\nSTDERR:\n{stderr_text}"
        )
    finally:
        reap_process(program)


__all__ = [
    "FirmwareStationVm",
    "GuestExitRecord",
    "SupportsPowerCutSpawn",
    "build_firmware_qemu_cmd",
    "classify_qmp_exit",
    "power_cut_on_file",
    "power_cut_on_line",
    "resolve_open_timeout_s",
]
