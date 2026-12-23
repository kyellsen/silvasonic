"""Host-side stand-in for the Raspberry Pi 5 bootloader (ADR-0044 §5, R1-R3).

Before every start of a firmware-booted VM, this module reads the disk image
directly without root:
1. Parses the MBR or GPT partition table via :mod:`disk_io`.
2. Reads ``autoboot.txt`` (capped at 512 bytes) from the first readable FAT
   partition, evaluating ``[all]``, ``[tryboot]``, and ``[none]`` filters.
3. Falls back to a partition walk across ascending partition numbers when
   ``autoboot.txt`` is missing, unreadable, corrupt, truncated, or sets
   ``boot_partition=0``, booting the first FAT partition that holds a kernel.
4. Reads ``config.txt`` (or ``tryboot.txt`` when ``tryboot_a_b=0``) from the
   chosen partition, evaluating ``[boot_partition=N]`` and ``[tryboot]``, then
   extracts the kernel, initramfs, and command-line file.
5. Supplies the two big-endian 32-bit firmware values (``partition`` and
   ``tryboot``) via real FDT patching on ``arm64`` and via an early initramfs
   ``newc`` CPIO overlay populating ``/run/silvasonic-dt/chosen/bootloader/``
   on ``amd64`` (which has no device tree).
6. Tracks one-shot ``tryboot`` requests received over the ``virtio-serial``
   ``org.silvasonic.bootctl`` Unix socket: ``[tryboot]`` is granted once only
   after a clean guest reset with a valid request, and cleared before launch.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import select
import socket
import struct
import tempfile
import threading
from pathlib import Path
from typing import Literal

from silvasonic.test_utils.station_vm.assets.vm_boot_channel import (
    BOOTCTL_DEVICE_PATH,
    BOOTCTL_PORT_NAME,
    PI_BOOTLOADER_DT_DIR,
    VM_BOOTLOADER_DT_DIR,
    BootedState,
    FirmwareBootClient,
    decode_dt_u32,
    encode_dt_u32,
    parse_reboot_arg,
)
from silvasonic.test_utils.station_vm.disk_io import (
    FatError,
    FatFilesystem,
    PartitionEntry,
    open_disk_image,
    read_partition_table,
)
from silvasonic.test_utils.station_vm.errors import VmError

#: Maximum byte count the Pi 5 firmware reads from ``autoboot.txt`` (ADR-0044 §5.2).
AUTOBOOT_MAX_BYTES: int = 512

#: Default kernel filename search order when ``config.txt`` omits ``kernel=``.
DEFAULT_KERNEL_CANDIDATES: tuple[str, ...] = (
    "vmlinuz",
    "kernel_2712.img",
    "kernel8.img",
    "Image",
    "bzImage",
)

#: Default initramfs search order when ``config.txt`` is absent or sets ``auto_initramfs=1``.
DEFAULT_INITRAMFS_CANDIDATES: tuple[str, ...] = (
    "initrd.img",
    "initramfs_2712",
    "initramfs8",
)

#: Guest exit categories classified by the VM runner and evaluated by ``FirmwareStateMachine``.
GuestExitKind = Literal[
    "guest_reset",
    "guest_shutdown",
    "panic",
    "watchdog",
    "watchdog_open_timeout",
    "power_cut",
    "host_stop",
    "unexpected_exit",
]

_SECTION_RE = re.compile(r"^\[([^\]]+)\]$")
_BOOT_PARTITION_FILTER_RE = re.compile(r"^boot_partition=(\d+)$")
_CMDLINE_OPEN_TIMEOUT_RE = re.compile(r"(?:^|\s)watchdog\.open_timeout=(\d+)(?:\s|$)")
_CMDLINE_PANIC_RE = re.compile(r"(?:^|\s)panic=(-?\d+)(?:\s|$)")

# FDT header & structure constants (Devicetree Specification v0.4).
_FDT_MAGIC = 0xD00DFEED
_FDT_BEGIN_NODE = 1
_FDT_END_NODE = 2
_FDT_PROP = 3
_FDT_NOP = 4
_FDT_END = 9


class BootloaderError(VmError):
    """Raised when the stand-in firmware cannot resolve or validate boot artifacts."""


@dataclasses.dataclass(frozen=True)
class AutobootConfig:
    """Parsed ``autoboot.txt`` result for one boot."""

    boot_partition: int
    tryboot_a_b: bool


@dataclasses.dataclass(frozen=True)
class ConfigTxt:
    """Parsed ``config.txt`` directives relevant to the stand-in bootloader."""

    kernel: str | None = None
    initramfs: str | None = None
    auto_initramfs: bool = False
    cmdline: str | None = None
    kernel_watchdog_timeout_s: int | None = None


@dataclasses.dataclass(frozen=True)
class BootPlan:
    """Complete boot inputs resolved from the disk image before one QEMU start."""

    partition_index: int
    partition_label: str | None
    tryboot: bool
    selection_source: Literal["autoboot", "partition_walk", "explicit_partition"]
    kernel_name: str
    kernel_bytes: bytes
    initramfs_name: str | None
    initramfs_bytes: bytes | None
    cmdline_name: str
    cmdline: str
    kernel_watchdog_timeout_s: int | None
    watchdog_open_timeout_s: int | None
    panic_timeout_s: int | None


def render_autoboot_txt(default_partition: int, trial_partition: int) -> bytes:
    """Render ADR-0044 §5.4's fixed-format ``autoboot.txt`` (equal length for 3/4 and 4/3)."""
    if default_partition < 1 or trial_partition < 1:
        raise BootloaderError(
            f"autoboot partitions must be >= 1, got {default_partition}, {trial_partition}"
        )
    text = (
        "[all]\n"
        "tryboot_a_b=1\n"
        f"boot_partition={default_partition}\n"
        "[tryboot]\n"
        f"boot_partition={trial_partition}\n"
    )
    raw = text.encode("ascii")
    if len(raw) > AUTOBOOT_MAX_BYTES:
        raise BootloaderError(f"rendered autoboot.txt exceeds {AUTOBOOT_MAX_BYTES} bytes")
    return raw


def _decode_strict_text(raw: bytes, *, context: str) -> str:
    if b"\x00" in raw:
        raise BootloaderError(f"{context} contains NUL/binary garbage bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BootloaderError(f"{context} is not valid UTF-8 text: {exc}") from exc


def parse_autoboot_txt(raw: bytes, *, tryboot: bool) -> AutobootConfig:
    """Parse ``autoboot.txt`` (capped at 512 bytes) under Pi 5 conditional filter rules."""
    window = raw[:AUTOBOOT_MAX_BYTES]
    text = _decode_strict_text(window, context="autoboot.txt")

    active = True
    boot_partition: int | None = None
    tryboot_a_b = False
    saw_any_key = False

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        sec_match = _SECTION_RE.fullmatch(line)
        if sec_match is not None:
            sec = sec_match.group(1).strip().lower()
            if sec == "all":
                active = True
            elif sec == "none":
                active = False
            elif sec == "tryboot":
                active = tryboot
            else:
                active = False
            continue
        if not active:
            continue
        if "=" not in line:
            raise BootloaderError(f"invalid line in autoboot.txt: {line!r}")
        key, val = (part.strip() for part in line.split("=", 1))
        key_l = key.lower()
        if key_l == "boot_partition":
            saw_any_key = True
            if not val or not val.isdigit():
                raise BootloaderError(f"invalid or truncated boot_partition value: {val!r}")
            boot_partition = int(val)
        elif key_l == "tryboot_a_b":
            saw_any_key = True
            if val not in ("0", "1"):
                raise BootloaderError(f"invalid tryboot_a_b value: {val!r}")
            tryboot_a_b = val == "1"

    if not saw_any_key or boot_partition is None:
        raise BootloaderError("autoboot.txt defines no valid boot_partition")
    return AutobootConfig(boot_partition=boot_partition, tryboot_a_b=tryboot_a_b)


def parse_config_txt(raw: bytes, *, boot_partition: int, tryboot: bool) -> ConfigTxt:
    """Parse ``config.txt`` from ``boot_partition``, evaluating Pi 5 conditional filters."""
    text = _decode_strict_text(raw, context="config.txt")

    active = True
    kernel: str | None = None
    initramfs: str | None = None
    auto_initramfs = False
    cmdline: str | None = None
    kernel_watchdog_timeout_s: int | None = None

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        sec_match = _SECTION_RE.fullmatch(line)
        if sec_match is not None:
            sec = sec_match.group(1).strip().lower()
            bp_match = _BOOT_PARTITION_FILTER_RE.fullmatch(sec)
            if sec == "all":
                active = True
            elif sec == "none":
                active = False
            elif sec == "tryboot":
                active = tryboot
            elif bp_match is not None:
                active = int(bp_match.group(1)) == boot_partition
            else:
                active = False
            continue
        if not active:
            continue

        # Pi firmware uses space-separated syntax: `initramfs <file> followkernel`.
        if line.lower().startswith("initramfs "):
            parts = line.split()
            if len(parts) < 2:
                raise BootloaderError(f"truncated initramfs directive in config.txt: {line!r}")
            initramfs = parts[1].strip()
            continue

        if "=" not in line:
            continue
        key, val = (part.strip() for part in line.split("=", 1))
        key_l = key.lower()
        if key_l == "kernel":
            kernel = val or None
        elif key_l == "initramfs":
            initramfs = val.split()[0] if val else None
        elif key_l == "auto_initramfs":
            auto_initramfs = val == "1"
        elif key_l == "cmdline":
            cmdline = val or None
        elif key_l == "kernel_watchdog_timeout" and val.isdigit():
            parsed_wd = int(val)
            kernel_watchdog_timeout_s = parsed_wd if parsed_wd > 0 else None

    return ConfigTxt(
        kernel=kernel,
        initramfs=initramfs,
        auto_initramfs=auto_initramfs,
        cmdline=cmdline,
        kernel_watchdog_timeout_s=kernel_watchdog_timeout_s,
    )


def _find_default_kernel(fs: FatFilesystem) -> str | None:
    for candidate in DEFAULT_KERNEL_CANDIDATES:
        if fs.file_exists(candidate):
            return candidate
    return None


def _partition_has_bootable_kernel(
    fs: FatFilesystem, *, boot_partition: int, tryboot: bool
) -> bool:
    if fs.file_exists("config.txt"):
        try:
            cfg = parse_config_txt(
                fs.read_file("config.txt"), boot_partition=boot_partition, tryboot=tryboot
            )
        except FatError, BootloaderError:
            return False
        if cfg.kernel is not None:
            return fs.file_exists(cfg.kernel)
    return _find_default_kernel(fs) is not None


def _load_boot_plan_from_partition(
    fs: FatFilesystem,
    entry: PartitionEntry,
    *,
    tryboot: bool,
    tryboot_a_b: bool,
    selection_source: Literal["autoboot", "partition_walk", "explicit_partition"],
) -> BootPlan:
    cfg_filename = (
        "tryboot.txt"
        if (tryboot and not tryboot_a_b and fs.file_exists("tryboot.txt"))
        else "config.txt"
    )
    has_config = fs.file_exists(cfg_filename)
    if has_config:
        try:
            cfg_raw = fs.read_file(cfg_filename)
        except FatError as exc:
            raise BootloaderError(
                f"failed to read {cfg_filename} from partition {entry.index}: {exc}"
            ) from exc
        cfg = parse_config_txt(cfg_raw, boot_partition=entry.index, tryboot=tryboot)
    else:
        cfg = ConfigTxt()

    kernel_name = cfg.kernel or _find_default_kernel(fs)
    if kernel_name is None:
        raise BootloaderError(f"no bootable kernel found on partition {entry.index}")
    try:
        kernel_bytes = fs.read_file(kernel_name)
    except FatError as exc:
        raise BootloaderError(
            f"failed to read kernel {kernel_name!r} from partition {entry.index}: {exc}"
        ) from exc
    if not kernel_bytes:
        raise BootloaderError(f"kernel {kernel_name!r} on partition {entry.index} is empty")

    initramfs_name: str | None = cfg.initramfs
    initramfs_bytes: bytes | None = None
    if initramfs_name is not None:
        try:
            initramfs_bytes = fs.read_file(initramfs_name)
        except FatError as exc:
            raise BootloaderError(
                f"named initramfs {initramfs_name!r} missing/unreadable on partition "
                f"{entry.index}: {exc}"
            ) from exc
        if not initramfs_bytes:
            raise BootloaderError(
                f"named initramfs {initramfs_name!r} on partition {entry.index} is empty"
            )
    elif (not has_config) or cfg.auto_initramfs:
        for cand in DEFAULT_INITRAMFS_CANDIDATES:
            if fs.file_exists(cand):
                try:
                    initramfs_bytes = fs.read_file(cand)
                except FatError as exc:
                    raise BootloaderError(
                        f"failed to read initramfs {cand!r} from partition {entry.index}: {exc}"
                    ) from exc
                initramfs_name = cand
                break

    cmdline_name = cfg.cmdline or "cmdline.txt"
    try:
        cmdline_raw = fs.read_file(cmdline_name)
    except FatError as exc:
        raise BootloaderError(
            f"failed to read cmdline file {cmdline_name!r} from partition {entry.index}: {exc}"
        ) from exc
    cmdline_text = _decode_strict_text(cmdline_raw, context=f"cmdline ({cmdline_name})")
    cmdline_lines = [ln.strip() for ln in cmdline_text.splitlines() if ln.strip()]
    if not cmdline_lines:
        raise BootloaderError(f"cmdline file {cmdline_name!r} on partition {entry.index} is empty")
    cmdline = cmdline_lines[0]

    open_match = _CMDLINE_OPEN_TIMEOUT_RE.search(cmdline)
    panic_match = _CMDLINE_PANIC_RE.search(cmdline)

    return BootPlan(
        partition_index=entry.index,
        partition_label=entry.label,
        tryboot=tryboot,
        selection_source=selection_source,
        kernel_name=kernel_name,
        kernel_bytes=kernel_bytes,
        initramfs_name=initramfs_name,
        initramfs_bytes=initramfs_bytes,
        cmdline_name=cmdline_name,
        cmdline=cmdline,
        kernel_watchdog_timeout_s=cfg.kernel_watchdog_timeout_s,
        watchdog_open_timeout_s=int(open_match.group(1)) if open_match else None,
        panic_timeout_s=int(panic_match.group(1)) if panic_match else None,
    )


def resolve_boot_plan(
    disk_path: Path,
    *,
    tryboot: bool = False,
    explicit_partition: int | None = None,
) -> BootPlan:
    """Read ``disk_path`` directly and resolve the exact kernel, initramfs, and cmdline (R1)."""
    with open_disk_image(disk_path) as reader:
        table = read_partition_table(reader)
        fat_partitions: list[tuple[PartitionEntry, FatFilesystem]] = []
        for entry in sorted(table.partitions, key=lambda p: p.index):
            try:
                fs = FatFilesystem(
                    reader, offset_bytes=entry.start_bytes, size_bytes=entry.size_bytes
                )
            except FatError, VmError:
                continue
            fat_partitions.append((entry, fs))

        if not fat_partitions:
            raise BootloaderError(f"no readable FAT partition found in {disk_path}")

        fat_by_index = {entry.index: (entry, fs) for entry, fs in fat_partitions}

        # Case 1: explicit one-shot partition override (e.g. `reboot 3`, ADR-0044 A-28).
        if explicit_partition is not None:
            chosen = fat_by_index.get(explicit_partition)
            if chosen is None:
                raise BootloaderError(
                    f"explicit boot partition {explicit_partition} not found or not FAT"
                )
            return _load_boot_plan_from_partition(
                chosen[1],
                chosen[0],
                tryboot=tryboot,
                tryboot_a_b=True,
                selection_source="explicit_partition",
            )

        # Case 2: try reading autoboot.txt from the first readable FAT partition.
        _first_entry, first_fs = fat_partitions[0]
        autoboot_cfg: AutobootConfig | None = None
        if first_fs.file_exists("autoboot.txt"):
            try:
                ab_raw = first_fs.read_file("autoboot.txt")
                autoboot_cfg = parse_autoboot_txt(ab_raw, tryboot=tryboot)
            except FatError, BootloaderError:
                autoboot_cfg = None

        if autoboot_cfg is not None and autoboot_cfg.boot_partition >= 1:
            chosen = fat_by_index.get(autoboot_cfg.boot_partition)
            if chosen is None:
                raise BootloaderError(
                    f"autoboot.txt selects partition {autoboot_cfg.boot_partition}, "
                    "which does not exist or is not a readable FAT partition"
                )
            return _load_boot_plan_from_partition(
                chosen[1],
                chosen[0],
                tryboot=tryboot,
                tryboot_a_b=autoboot_cfg.tryboot_a_b,
                selection_source="autoboot",
            )

        # Case 3: missing, unreadable, garbage, truncated, or boot_partition=0 -> partition walk.
        for entry, fs in fat_partitions:
            if _partition_has_bootable_kernel(fs, boot_partition=entry.index, tryboot=tryboot):
                return _load_boot_plan_from_partition(
                    fs,
                    entry,
                    tryboot=tryboot,
                    tryboot_a_b=True,
                    selection_source="partition_walk",
                )

        raise BootloaderError(
            f"partition walk found no FAT partition with a bootable kernel: {disk_path}"
        )


# ── R2: Trial state machine & host-side bootctl Unix socket server ────────────


class FirmwareStateMachine:
    """Volatile one-shot ``tryboot`` state machine matching Pi 5 PM_RSTS rules (R2)."""

    def __init__(self) -> None:
        """Start in plain ``[all]`` boot state."""
        self._next_tryboot: bool = False
        self._next_partition: int | None = None

    @property
    def next_tryboot(self) -> bool:
        """Whether the next planned boot will enter ``[tryboot]``."""
        return self._next_tryboot

    @property
    def next_partition(self) -> int | None:
        """Explicit partition override for the next planned boot, if any."""
        return self._next_partition

    def plan_next_boot(self, disk_path: Path) -> BootPlan:
        """Consume the volatile trial flag (clearing it before launch) and resolve ``BootPlan``."""
        tryboot = self._next_tryboot
        explicit_partition = self._next_partition
        # ADR-0044 §5.4 step 7: the firmware clears the flag before starting the slot.
        self._next_tryboot = False
        self._next_partition = None
        return resolve_boot_plan(
            disk_path,
            tryboot=tryboot,
            explicit_partition=explicit_partition,
        )

    def record_guest_exit(
        self,
        exit_kind: GuestExitKind,
        *,
        pending_reboot_arg: str | None,
    ) -> None:
        """Update next-boot volatile state after QEMU exits.

        Grants ``[tryboot]`` (or an explicit one-shot partition) ONLY when the
        guest requested it and exited via a clean ``guest_reset``. Every other
        exit (plain reboot, power off, panic, watchdog, open timeout, SIGKILL)
        clears the flag so the next boot enters ``[all]``.
        """
        if exit_kind != "guest_reset" or not pending_reboot_arg:
            self._next_tryboot = False
            self._next_partition = None
            return
        try:
            explicit_part, tryboot = parse_reboot_arg(pending_reboot_arg)
        except ValueError:
            self._next_tryboot = False
            self._next_partition = None
            return
        self._next_partition = explicit_part
        self._next_tryboot = tryboot


#: Maximum length of a Linux Unix domain socket path (``sizeof(sun_path) - 1``).
MAX_UNIX_SOCKET_PATH_BYTES: int = 107


def make_short_socket_dir(*, prefix: str = "svm-") -> tempfile.TemporaryDirectory[str]:
    """Create a short temporary directory whose Unix socket paths stay within 107 bytes (R9).

    Honours ``TMPDIR`` when short enough (keeping sandbox runs inside the
    clone's ``.tmp/``) and falls back to ``/tmp`` when ``TMPDIR`` is deep.
    """
    env_tmp = os.environ.get("TMPDIR", "").strip()
    if env_tmp and len(env_tmp) <= 75 and Path(env_tmp).is_dir():
        return tempfile.TemporaryDirectory(prefix=prefix, dir=env_tmp)
    return tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp")


class BootctlServer:
    """Host-side Unix-socket listener for the guest ``org.silvasonic.bootctl`` channel (R2)."""

    def __init__(self, socket_path: Path) -> None:
        """Prepare a listener at ``socket_path`` (must fit Linux's 107-byte sun_path cap)."""
        if len(str(socket_path)) > 107:
            raise VmError(
                f"bootctl Unix socket path exceeds 107 bytes ({len(str(socket_path))}): "
                f"{socket_path}"
            )
        self.socket_path = socket_path
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending_reboot_arg: str | None = None
        self.watchdog_armed = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def pending_reboot_arg(self) -> str | None:
        """Return the last valid reboot argument received from the guest during this boot."""
        with self._lock:
            return self._pending_reboot_arg

    def reset_boot_state(self) -> None:
        """Clear per-boot pending reboot argument and watchdog-armed event."""
        with self._lock:
            self._pending_reboot_arg = None
        self.watchdog_armed.clear()

    def start(self) -> None:
        """Bind and start accepting connections in a background daemon thread."""
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        self._sock.listen(4)
        self._sock.setblocking(False)
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def _handle_line(self, raw_line: bytes) -> bytes:
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return b'{"ok":false,"error":"empty command"}\n'
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as exc:
            return (
                json.dumps({"ok": False, "error": f"invalid json: {exc}"}).encode("utf-8") + b"\n"
            )
        if not isinstance(msg, dict):
            return b'{"ok":false,"error":"message must be a JSON object"}\n'
        cmd = msg.get("cmd")
        if cmd == "reboot":
            arg = str(msg.get("arg", "")).strip()
            try:
                parse_reboot_arg(arg)
            except ValueError as exc:
                return json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n"
            with self._lock:
                self._pending_reboot_arg = arg if arg else None
            return b'{"ok":true}\n'
        if cmd == "watchdog_armed":
            self.watchdog_armed.set()
            return b'{"ok":true}\n'
        return json.dumps({"ok": False, "error": f"unknown cmd: {cmd!r}"}).encode("utf-8") + b"\n"

    def _serve_loop(self) -> None:
        assert self._sock is not None
        clients: dict[socket.socket, bytearray] = {}
        try:
            while not self._stop.is_set():
                watch = [self._sock, *clients.keys()]
                try:
                    readable, _, _ = select.select(watch, [], [], 0.05)
                except OSError:
                    break
                for fd_sock in readable:
                    if fd_sock is self._sock:
                        try:
                            conn, _ = self._sock.accept()
                            conn.setblocking(False)
                            clients[conn] = bytearray()
                        except OSError:
                            continue
                    else:
                        buf = clients[fd_sock]
                        try:
                            chunk = fd_sock.recv(4096)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            with contextlib.suppress(OSError):
                                fd_sock.close()
                            clients.pop(fd_sock, None)
                            continue
                        buf.extend(chunk)
                        while b"\n" in buf:
                            idx = buf.index(b"\n")
                            line = bytes(buf[:idx])
                            del buf[: idx + 1]
                            reply = self._handle_line(line)
                            with contextlib.suppress(OSError):
                                fd_sock.sendall(reply)
        finally:
            for conn in list(clients):
                with contextlib.suppress(OSError):
                    conn.close()

    def close(self) -> None:
        """Stop the server thread and remove the Unix socket file."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        with contextlib.suppress(OSError):
            if self.socket_path.exists():
                self.socket_path.unlink()


# ── R3: Non-DT initramfs CPIO overlay (amd64) & FDT patcher (arm64) ───────────


def _newc_entry(name: str, mode: int, data: bytes, *, ino: int) -> bytes:
    name_bytes = name.encode("ascii") + b"\x00"
    nlink = 2 if (mode & 0o170000) == 0o040000 else 1
    header = (
        f"070701"
        f"{ino:08x}"
        f"{mode:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{nlink:08x}"
        f"{0:08x}"
        f"{len(data):08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{len(name_bytes):08x}"
        f"{0:08x}"
    ).encode("ascii")
    head_plus_name = header + name_bytes
    pad_name = b"\x00" * ((4 - (len(head_plus_name) % 4)) % 4)
    pad_data = b"\x00" * ((4 - (len(data) % 4)) % 4)
    return head_plus_name + pad_name + data + pad_data


def build_dt_initramfs_overlay(*, partition: int, tryboot: bool) -> bytes:
    """Build a 4-byte-aligned uncompressed ``newc`` CPIO archive with R3 firmware files.

    Prepended before the guest initramfs on non-device-tree architectures
    (``amd64``) and activated with ``rdinit=/.silvasonic-dt/init`` so that
    ``/run/silvasonic-dt/chosen/bootloader/{partition,tryboot}`` exist with
    exact big-endian 4-byte values before PID 1 starts — even with a read-only
    root and before ``data`` mounts.
    """
    part_bytes = encode_dt_u32(partition)
    try_bytes = encode_dt_u32(1 if tryboot else 0)
    target_dir = str(VM_BOOTLOADER_DT_DIR)

    hook_script = (
        "#!/bin/sh\n"
        f"mkdir -p {target_dir}\n"
        f"cat /.silvasonic-dt/partition > {target_dir}/partition\n"
        f"cat /.silvasonic-dt/tryboot > {target_dir}/tryboot\n"
        f"chmod 0444 {target_dir}/partition {target_dir}/tryboot 2>/dev/null || true\n"
    ).encode("ascii")

    init_script = (
        "#!/bin/sh\n"
        "if [ -f /scripts/init-bottom/ORDER ]; then\n"
        "  printf '/.silvasonic-dt/hook \"$@\"\\n' >> /scripts/init-bottom/ORDER\n"
        "else\n"
        '  /.silvasonic-dt/hook "$@"\n'
        "fi\n"
        'exec /init "$@"\n'
    ).encode("ascii")

    parts = [
        _newc_entry(".silvasonic-dt", 0o040755, b"", ino=1),
        _newc_entry(".silvasonic-dt/partition", 0o100444, part_bytes, ino=2),
        _newc_entry(".silvasonic-dt/tryboot", 0o100444, try_bytes, ino=3),
        _newc_entry(".silvasonic-dt/hook", 0o100755, hook_script, ino=4),
        _newc_entry(".silvasonic-dt/init", 0o100755, init_script, ino=5),
        _newc_entry("TRAILER!!!", 0o100644, b"", ino=0),
    ]
    blob = b"".join(parts)
    # Pad archive end to 4-byte boundary so Linux unpack_to_rootfs reads the next archive cleanly.
    return blob + b"\x00" * ((4 - (len(blob) % 4)) % 4)


def _align4(value: int) -> int:
    return (value + 3) & ~3


def _fdt_pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + b"\x00" * (4 - rem)


def patch_fdt_bootloader_chosen(dtb: bytes, *, partition: int, tryboot: bool) -> bytes:
    """Inject ``/chosen/bootloader/{partition,tryboot}`` (big-endian u32) into an FDT (R3)."""
    if len(dtb) < 40:
        raise BootloaderError(f"FDT binary too small ({len(dtb)} bytes)")
    (
        magic,
        totalsize,
        off_struct,
        off_strings,
        off_mem_rsv,
        version,
        last_comp_version,
        boot_cpuid,
        size_strings,
        size_struct,
    ) = struct.unpack_from(">IIIIIIIIII", dtb, 0)
    if magic != _FDT_MAGIC:
        raise BootloaderError(f"invalid FDT magic: 0x{magic:08x}")
    if (
        totalsize > len(dtb)
        or off_struct + size_struct > len(dtb)
        or off_strings + size_strings > len(dtb)
    ):
        raise BootloaderError("truncated FDT binary")

    strings_buf = bytearray(dtb[off_strings : off_strings + size_strings])

    def intern_string(name: str) -> int:
        needle = name.encode("ascii") + b"\x00"
        idx = strings_buf.find(needle)
        if idx != -1:
            return idx
        offset = len(strings_buf)
        strings_buf.extend(needle)
        return offset

    part_nameoff = intern_string("partition")
    try_nameoff = intern_string("tryboot")

    def build_bootloader_node() -> bytes:
        out = bytearray()
        out += struct.pack(">I", _FDT_BEGIN_NODE) + _fdt_pad4(b"bootloader\x00")
        out += struct.pack(">III", _FDT_PROP, 4, part_nameoff) + encode_dt_u32(partition)
        out += struct.pack(">III", _FDT_PROP, 4, try_nameoff) + encode_dt_u32(1 if tryboot else 0)
        out += struct.pack(">I", _FDT_END_NODE)
        return bytes(out)

    struct_blk = dtb[off_struct : off_struct + size_struct]
    new_struct = bytearray()
    stack: list[str] = []
    pos = 0
    injected = False
    skip_depth: int | None = None

    while pos < len(struct_blk):
        tok = struct.unpack_from(">I", struct_blk, pos)[0]
        tok_start = pos
        pos += 4
        if tok == _FDT_BEGIN_NODE:
            nul = struct_blk.index(b"\x00", pos)
            name = struct_blk[pos:nul].decode("ascii", errors="replace")
            pos = _align4(nul + 1)
            stack.append(name)
            if skip_depth is None and stack == ["", "chosen", "bootloader"]:
                skip_depth = len(stack)
                continue
            if skip_depth is None:
                new_struct.extend(struct_blk[tok_start:pos])
        elif tok == _FDT_END_NODE:
            if skip_depth is not None:
                if len(stack) == skip_depth:
                    skip_depth = None
                stack.pop()
                continue
            if stack == ["", "chosen"] and not injected:
                new_struct.extend(build_bootloader_node())
                injected = True
            elif stack == [""] and not injected:
                # No /chosen node existed: create /chosen with bootloader child.
                new_struct += struct.pack(">I", _FDT_BEGIN_NODE) + _fdt_pad4(b"chosen\x00")
                new_struct.extend(build_bootloader_node())
                new_struct += struct.pack(">I", _FDT_END_NODE)
                injected = True
            stack.pop()
            new_struct.extend(struct.pack(">I", _FDT_END_NODE))
        elif tok == _FDT_PROP:
            plen, _nameoff = struct.unpack_from(">II", struct_blk, pos)
            pos = _align4(pos + 8 + plen)
            if skip_depth is None:
                new_struct.extend(struct_blk[tok_start:pos])
        elif tok == _FDT_NOP:
            if skip_depth is None:
                new_struct.extend(struct.pack(">I", _FDT_NOP))
        elif tok == _FDT_END:
            new_struct.extend(struct.pack(">I", _FDT_END))
            break
        else:
            raise BootloaderError(f"unknown FDT token 0x{tok:08x} at offset {tok_start}")

    # Copy memory reservation block intact.
    rsv_pos = off_mem_rsv
    while rsv_pos + 16 <= len(dtb):
        addr, size = struct.unpack_from(">QQ", dtb, rsv_pos)
        rsv_pos += 16
        if addr == 0 and size == 0:
            break
    mem_rsv = dtb[off_mem_rsv:rsv_pos]

    new_off_rsv = 40
    new_off_struct = new_off_rsv + len(mem_rsv)
    new_off_strings = new_off_struct + len(new_struct)
    new_totalsize = new_off_strings + len(strings_buf)

    header = struct.pack(
        ">IIIIIIIIII",
        _FDT_MAGIC,
        new_totalsize,
        new_off_struct,
        new_off_strings,
        new_off_rsv,
        version,
        last_comp_version,
        boot_cpuid,
        len(strings_buf),
        len(new_struct),
    )
    return header + mem_rsv + bytes(new_struct) + bytes(strings_buf)


__all__ = [
    "AUTOBOOT_MAX_BYTES",
    "BOOTCTL_DEVICE_PATH",
    "BOOTCTL_PORT_NAME",
    "DEFAULT_INITRAMFS_CANDIDATES",
    "DEFAULT_KERNEL_CANDIDATES",
    "MAX_UNIX_SOCKET_PATH_BYTES",
    "PI_BOOTLOADER_DT_DIR",
    "VM_BOOTLOADER_DT_DIR",
    "AutobootConfig",
    "BootPlan",
    "BootctlServer",
    "BootedState",
    "BootloaderError",
    "ConfigTxt",
    "FirmwareBootClient",
    "FirmwareStateMachine",
    "GuestExitKind",
    "build_dt_initramfs_overlay",
    "decode_dt_u32",
    "encode_dt_u32",
    "make_short_socket_dir",
    "parse_autoboot_txt",
    "parse_config_txt",
    "parse_reboot_arg",
    "patch_fdt_bootloader_chosen",
    "render_autoboot_txt",
    "resolve_boot_plan",
]
