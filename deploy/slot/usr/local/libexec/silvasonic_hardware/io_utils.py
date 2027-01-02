"""Injectable environment, safe sysfs/device-tree readers, and atomic ``0644`` JSON I/O."""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import errno
import json
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Schema major version shared by ``status.json`` and ``hardware-check.json`` (R6).
HARDWARE_SCHEMA_VERSION = 1

#: Default runtime inventory output path (D2).
DEFAULT_INVENTORY_OUTPUT_PATH = Path("/run/silvasonic-hardware/status.json")

#: Default durable first-boot bench output path (D2).
DEFAULT_BENCH_OUTPUT_PATH = Path("/data/update/hardware-check.json")

#: Silvasonic GPT partition labels (matching ``silvasonic_slot.boot.ALL_PARTITION_LABELS``).
SILVASONIC_PARTITION_LABELS: frozenset[str] = frozenset(
    {"bootsel", "data", "boot-a", "boot-b", "root-a", "root-b"}
)

#: Every external command this package may invoke and the Debian package shipping it (R8, M1).
EXTERNAL_TOOL_PACKAGES: dict[str, str] = {
    "ip": "iproute2",
    "nmcli": "network-manager",
    "systemctl": "systemd",
    "timedatectl": "systemd",
    "systemd-run": "systemd",
    "blkid": "util-linux",
    "findmnt": "util-linux",
    "vcgencmd": "raspi-utils-core",
}

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
LoadRunner = Callable[[float, Any], None]
SignalAnalyzer = Callable[[Path], dict[str, Any]]

# Linux ioprio_set constants for idle I/O scheduling (D5).
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_IDLE = 3
_IOPRIO_CLASS_SHIFT = 13

# Predictable USB network interface names embedding a 12-hex MAC address (R6, L4).
_MAC_IFACE_RE = re.compile(r"^(enx|wlx)[0-9a-fA-F]{12}$")

# Recorder instance IDs embed USB serial numbers: <vendor>-<product>-<serial> (R6, M1).
_RECORDER_VID_PID_SERIAL_RE = re.compile(r"^([0-9a-fA-F]{4}-[0-9a-fA-F]{4})-(.+)$")
_USB_ROOT_HUB_RE = re.compile(r"^usb\d+$")
_USB_ROOT_HUB_IFACE_DEV_RE = re.compile(r"^\d+-0$")


@dataclass(frozen=True)
class UsbAudioProbe:
    """Result of counting USB devices exposing an audio-class interface (``01``, D2)."""

    readable: bool
    audio_device_count: int | None
    root_hub_count: int = 0
    reason: str = "ok"


class _UsbSysfsUnreadableError(OSError):
    """Internal signal that a sysfs USB attribute existed but could not be read."""


def _usb_iface_is_audio(iface_dir: Path) -> bool:
    cls_path = iface_dir / "bInterfaceClass"
    try:
        raw = cls_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _UsbSysfsUnreadableError(f"cannot read {cls_path}: {exc}") from exc
    if not raw:
        return False
    try:
        return int(raw, 16) == 1
    except ValueError:
        return False


def probe_usb_audio(sys_root: Path = Path("/sys")) -> UsbAudioProbe:
    """Count unique USB devices with at least one ``bInterfaceClass == 01`` interface (D2)."""
    usb_dir = sys_root / "bus" / "usb" / "devices"
    try:
        entries = sorted(usb_dir.iterdir())
    except OSError as exc:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=0,
            reason=f"usb sysfs unreadable ({usb_dir}): {exc}",
        )

    root_hub_count = 0
    audio_devices: set[str] = set()
    try:
        for entry in entries:
            name = entry.name
            if _USB_ROOT_HUB_RE.fullmatch(name):
                if entry.is_dir():
                    root_hub_count += 1
                continue
            if ":" in name:
                dev_key = name.split(":", 1)[0]
                if _USB_ROOT_HUB_IFACE_DEV_RE.fullmatch(dev_key):
                    continue
                if _usb_iface_is_audio(entry):
                    audio_devices.add(dev_key)
                continue
            if entry.is_dir():
                try:
                    children = sorted(entry.iterdir())
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise _UsbSysfsUnreadableError(f"cannot list {entry}: {exc}") from exc
                for child in children:
                    if ":" in child.name and child.is_dir() and _usb_iface_is_audio(child):
                        audio_devices.add(name)
    except _UsbSysfsUnreadableError as exc:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=root_hub_count,
            reason=str(exc),
        )

    if root_hub_count < 1:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=0,
            reason="no USB root hub listed in sysfs",
        )
    return UsbAudioProbe(
        readable=True,
        audio_device_count=len(audio_devices),
        root_hub_count=root_hub_count,
        reason="ok",
    )


def asound_absent_with_no_sound_cards(
    *,
    proc_root: Path = Path("/proc"),
    sys_root: Path = Path("/sys"),
) -> bool:
    """Return True iff ``/proc/asound`` is absent, ``/proc`` readable, and sysfs has no card."""
    asound_dir = proc_root / "asound"
    try:
        os.lstat(asound_dir)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False

    try:
        os.listdir(proc_root)
    except OSError:
        return False

    sys_sound = sys_root / "class" / "sound"
    try:
        os.lstat(sys_sound)
    except FileNotFoundError:
        try:
            os.listdir(sys_root / "class")
        except OSError:
            return False
        return True
    except OSError:
        return False

    try:
        entries = os.listdir(sys_sound)
    except OSError:
        return False
    return not any(name.startswith("card") for name in entries)


def sanitize_interface_name(name: str) -> str:
    """Redact a MAC address embedded in a predictable USB NIC name (``enx``/``wlx``, R6)."""
    match = _MAC_IFACE_RE.match(name)
    if match is not None:
        return f"{match.group(1)}-redacted"
    return name


def sanitize_recorder_instance_id(instance_id: str, *, index: int = 1) -> str:
    """Redact a USB serial embedded in a Recorder instance ID (R6, M1).

    ``silvasonic-recorder`` names instances ``<vendor>-<product>-<serial>``.
    Keep vendor/product and at most the last four characters (matching
    ``serial_last4``); fall back to a neutral ``recorder-<index>`` label so no
    full serial number is ever written to ``hardware-check.json`` or status lines.
    """
    match = _RECORDER_VID_PID_SERIAL_RE.match(instance_id)
    if match is not None:
        vid_pid, suffix = match.group(1), match.group(2)
        if len(suffix) > 4:
            return f"{vid_pid}-...{suffix[-4:]}"
        return f"{vid_pid}-redacted"
    return f"recorder-{index}"


def set_idle_io_priority() -> None:
    """Best-effort switch of the current process to Linux ``IOPRIO_CLASS_IDLE`` (D5)."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # SYS_ioprio_set: x86_64=251, aarch64=30.
        machine = os.uname().machine
        sys_nr = 30 if machine in ("aarch64", "arm64") else (251 if machine == "x86_64" else -1)
        if sys_nr < 0:
            return
        ioprio = (_IOPRIO_CLASS_IDLE << _IOPRIO_CLASS_SHIFT) | 0
        libc.syscall(sys_nr, _IOPRIO_WHO_PROCESS, 0, ioprio)
    except (OSError, AttributeError):
        return


def set_lowest_cpu_priority() -> None:
    """Best-effort drop of the current process to nice +19 and ``SCHED_IDLE`` (D5)."""
    with contextlib.suppress(OSError):
        os.nice(19)
    sched_idle = getattr(os, "SCHED_IDLE", None)
    sched_set = getattr(os, "sched_setscheduler", None)
    sched_param = getattr(os, "sched_param", None)
    if sched_idle is not None and sched_set is not None and sched_param is not None:
        with contextlib.suppress(OSError, ValueError):
            sched_set(0, sched_idle, sched_param(0))


def utc_now_iso(now: dt.datetime | None = None) -> str:
    """Return an RFC 3339 UTC timestamp string ending in ``Z``."""
    cur = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    return cur.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_text_opt(path: Path) -> str | None:
    """Read UTF-8 / NUL-terminated text from ``path``; return ``None`` if unreadable or empty."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
    return text or None


def read_int_opt(path: Path) -> int | None:
    """Read a base-10 integer from ``path``; return ``None`` if unreadable or invalid."""
    text = read_text_opt(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def read_be_u32_opt(path: Path) -> int | None:
    """Read a big-endian 4-byte unsigned integer from device-tree ``path``."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) != 4:
        return None
    val: int = struct.unpack(">I", raw)[0]
    return val


def read_be_uint_opt(path: Path) -> int | None:
    """Read a big-endian 4-byte or 8-byte unsigned integer from device-tree ``path``."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) == 4:
        val4: int = struct.unpack(">I", raw)[0]
        return val4
    if len(raw) == 8:
        val8: int = struct.unpack(">Q", raw)[0]
        return val8
    return None


def _refuse_symlink_or_non_regular(path: Path, *, dir_fd: int) -> None:
    try:
        st_target = os.lstat(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st_target.st_mode) or not stat.S_ISREG(st_target.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-regular output file: {path}")


def write_json_atomic_0644(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write ``payload`` as UTF-8 JSON with mode ``0644``, refusing symlinks (R6)."""
    parent = path.parent
    try:
        st_parent = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o755)
        st_parent = os.lstat(parent)

    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-directory parent: {parent}")

    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)
        os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)


def default_cmd_runner(
    cmd: list[str], *, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """Run an external command safely without raising on missing binary or timeout."""
    eff_timeout = timeout if timeout is not None else (2.0 if cmd[:1] == ["vcgencmd"] else 15.0)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=eff_timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _default_free_space_bytes(path: Path) -> int:
    target = path if path.exists() else path.parent
    return int(shutil.disk_usage(target).free)


def _default_cpu_count() -> int:
    return max(1, os.cpu_count() or 1)


@dataclass
class HardwareEnvironment:
    """Injectable filesystem roots, command runners, clocks, and limits for probes (R7)."""

    dt_root: Path = Path("/proc/device-tree")
    proc_root: Path = Path("/proc")
    sys_root: Path = Path("/sys")
    data_dir: Path = Path("/data")
    run_dir: Path = Path("/run/silvasonic-hardware")
    recorder_run_dir: Path = Path("/run/silvasonic")
    recorder_data_dir: Path = Path("/var/lib/silvasonic/recorder")
    profiles_dir: Path = Path("/opt/silvasonic/current/share/config/profiles")
    release_python: Path = Path("/opt/silvasonic/current/venv/bin/python")
    cmd_runner: CommandRunner = default_cmd_runner
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    now_utc: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC)
    free_space_bytes: Callable[[Path], int] = _default_free_space_bytes
    cpu_count: Callable[[], int] = _default_cpu_count
    load_runner: LoadRunner | None = None
    signal_analyzer: SignalAnalyzer | None = None
    mem_test_max_mib: int = 256
    medium_test_mib: int = 256
    medium_chunk_mib: int = 4
    load_duration_s: float = 30.0
    network_timeout_s: float = 90.0
    fan_sample_count: int = 8
    fan_sample_interval_s: float = 0.5
    _vcgencmd_last_m: float | None = field(default=None, init=False, repr=False)
    _vcgencmd_last_val: int | None = field(default=None, init=False, repr=False)


def build_default_environment(
    *,
    data_dir: Path | None = None,
    run_dir: Path | None = None,
) -> HardwareEnvironment:
    """Build a :class:`HardwareEnvironment` honoring ``SILVASONIC_HARDWARE_*`` overrides."""
    dt_env = os.environ.get("SILVASONIC_HARDWARE_DT_ROOT") or os.environ.get(
        "SILVASONIC_SLOT_DT_ROOT"
    )
    dt_root = Path(dt_env) if dt_env else Path("/proc/device-tree")
    eff_data = data_dir or Path(os.environ.get("SILVASONIC_HARDWARE_DATA_DIR", "/data"))
    eff_run = run_dir or Path(
        os.environ.get("SILVASONIC_HARDWARE_RUN_DIR", "/run/silvasonic-hardware")
    )
    rec_data = Path(
        os.environ.get(
            "SILVASONIC_HARDWARE_RECORDER_DATA_DIR",
            str(eff_data / "silvasonic" / "recorder")
            if (eff_data / "silvasonic" / "recorder").is_dir()
            else "/var/lib/silvasonic/recorder",
        )
    )
    release_py_env = os.environ.get("SILVASONIC_HARDWARE_RELEASE_PYTHON")
    release_py = (
        Path(release_py_env) if release_py_env else Path("/opt/silvasonic/current/venv/bin/python")
    )
    if not release_py.is_file():
        release_py = Path(sys.executable)
    return HardwareEnvironment(
        dt_root=dt_root,
        data_dir=eff_data,
        run_dir=eff_run,
        recorder_data_dir=rec_data,
        release_python=release_py,
    )
