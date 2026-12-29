"""Disk discovery, safety refusals (N5), real size figures, and ``rpiboot`` (ADR-0057 §2.4).

Every row of ADR-0057 §2.4's "Which disk" table and every extra rule of
``chief_1.md`` is implemented as its own check function. Disk facts are read by
one replaceable function (:func:`read_disk_facts`) so tests never open a real
block device. No environment variable or CLI flag can enable sparse-file mode.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import ensure_repo_import_paths
from _provision.secrets import SecretRedactor, run_clean_subprocess

ensure_repo_import_paths()

from silvasonic_layout import filesystems, table  # noqa: E402

#: Rule identifiers for each individual disk-safety refusal (N5).
RULE_NODE_TYPE: str = "node_type"
RULE_SYSTEM_DISK: str = "system_disk"
RULE_FIXED_DISK: str = "fixed_disk"
RULE_SERIAL: str = "serial"
RULE_MOUNTED: str = "mounted"
RULE_MIN_SIZE: str = "min_size"
RULE_STATION_DATA: str = "station_data"
RULE_BUSY: str = "busy"
RULE_READ_ONLY: str = "read_only"
RULE_PRE_WRITE: str = "pre_write"
RULE_DIRTY_FS: str = "dirty_filesystem"

#: Transport strings accepted as removable/external media without override (ADR-0057 §2.4).
ALLOWED_REMOVABLE_TRANSPORTS: frozenset[str] = frozenset({"usb", "mmc"})

#: Mountpoint prefixes recognised as desktop automounts (safe to unmount after confirmation).
_DESKTOP_MOUNT_PREFIXES: tuple[str, ...] = ("/run/media/", "/media/")

#: Block-device holder types and filesystem types that identify a system/volume-managed disk.
_SYSTEM_HOLDER_TYPES: frozenset[str] = frozenset(
    {"crypt", "lvm", "dm", "md", "mpath", "linear", "raid0", "raid1", "raid5", "raid6", "raid10"}
)
_SYSTEM_HOLDER_FSTYPES: frozenset[str] = frozenset(
    {"crypto_LUKS", "LVM2_member", "linux_raid_member"}
)

#: ``rpiboot`` mass-storage boot image directory name and default timeout (ADR-0057 §2.4, §2.11).
RPIBOOT_GADGET: str = "mass-storage-gadget64"
RPIBOOT_TIMEOUT_S: int = 120
_TIMEOUT_EXIT_CODE: int = 124

#: Disk appearance wait defaults.
APPEAR_TIMEOUT_S: float = 120.0
SETTLE_S: float = 3.0

#: Audio storage rates from ADR-0049 §2.2 / ADR-0057 §2.4 (GB/day -> GiB/day).
_GB_PER_GIB: float = (1024.0**3) / (1000.0**3)
_SYSTEM_RESERVED_GIB: float = 4.0
_AUDIO_MONO_48K_GIB_DAY: float = 8.3 / _GB_PER_GIB
_AUDIO_STEREO_48K_GIB_DAY: float = 16.6 / _GB_PER_GIB
_AUDIO_ULTRASONIC_GIB_DAY: float = 74.7 / _GB_PER_GIB
_AUDIO_ULTRASONIC_STEREO_GIB_DAY: float = 91.3 / _GB_PER_GIB

_DEBUGFS_BANNER_RE: re.Pattern[str] = re.compile(r"^debugfs\s+\d+\.\d+")
_DEBUGFS_STAT_GID_RE: re.Pattern[str] = re.compile(r"User:\s*(\d+)\s+Group:\s*(\d+)")

#: Candidate directories on ``data`` where recordings may reside.
_RECORDING_DIRS: tuple[str, ...] = (
    "/silvasonic/recorder",
    "/silvasonic/recordings",
    "/silvasonic/audio",
)


class DiskError(RuntimeError):
    """Base error for disk discovery and inspection."""


class DiskRefusalError(DiskError):
    """Raised when a safety check refuses to write to a disk."""

    def __init__(self, rule: str, message: str) -> None:
        """Record the failing safety *rule* identifier and operator-facing *message*."""
        self.rule = rule
        super().__init__(f"[{rule}] {message}")


class RpibootError(DiskError):
    """Raised when ``rpiboot`` cannot be found, times out, or fails."""


@dataclass(frozen=True)
class DiskChild:
    """One partition or descendant block node below a whole disk."""

    path: str
    name: str
    node_type: str
    fstype: str
    mountpoints: tuple[str, ...]
    is_swap: bool
    children: tuple[DiskChild, ...] = ()
    label: str = ""
    partlabel: str = ""
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "path": self.path,
            "name": self.name,
            "node_type": self.node_type,
            "fstype": self.fstype,
            "mountpoints": list(self.mountpoints),
            "is_swap": self.is_swap,
            "children": [c.to_dict() for c in self.children],
            "label": self.label,
            "partlabel": self.partlabel,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> DiskChild:
        """Deserialize from a JSON dictionary."""
        raw_size = doc.get("size_bytes", 0)
        size_bytes = (
            int(raw_size)
            if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
            else 0
        )
        return cls(
            path=str(doc["path"]),
            name=str(doc["name"]),
            node_type=str(doc["node_type"]),
            fstype=str(doc.get("fstype", "")),
            mountpoints=tuple(str(m) for m in doc.get("mountpoints", ())),
            is_swap=bool(doc.get("is_swap", False)),
            children=tuple(cls.from_dict(c) for c in doc.get("children", ())),
            label=str(doc.get("label", "")),
            partlabel=str(doc.get("partlabel", "")),
            size_bytes=size_bytes,
        )


@dataclass(frozen=True)
class DiskInfo:
    """Complete read-only facts of one block device or test target."""

    name: str
    path: str
    real_path: str
    size_bytes: int
    tran: str
    removable: bool
    disk_type: str
    model: str
    serial: str
    mountpoints: tuple[str, ...] = ()
    fstype: str = ""
    is_swap: bool = False
    children: tuple[DiskChild, ...] = ()
    is_symlink: bool = False
    st_rdev: int = 0
    st_ino: int = 0
    is_block_device: bool = True
    is_regular_file: bool = False
    logical_sector_size: int = table.SECTOR_SIZE
    diskseq: int | None = None
    usb_port: str | None = None
    usb_speed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        out: dict[str, Any] = {
            "name": self.name,
            "path": self.path,
            "real_path": self.real_path,
            "size_bytes": self.size_bytes,
            "tran": self.tran,
            "removable": self.removable,
            "disk_type": self.disk_type,
            "model": self.model,
            "serial": self.serial,
            "mountpoints": list(self.mountpoints),
            "fstype": self.fstype,
            "is_swap": self.is_swap,
            "children": [c.to_dict() for c in self.children],
            "is_symlink": self.is_symlink,
            "st_rdev": self.st_rdev,
            "st_ino": self.st_ino,
            "is_block_device": self.is_block_device,
            "is_regular_file": self.is_regular_file,
            "logical_sector_size": self.logical_sector_size,
            "diskseq": self.diskseq,
        }
        if self.usb_port is not None:
            out["usb_port"] = self.usb_port
        if self.usb_speed is not None:
            out["usb_speed"] = self.usb_speed
        return out

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> DiskInfo:
        """Deserialize from a JSON dictionary."""
        raw_diskseq = doc.get("diskseq")
        diskseq: int | None = None
        if raw_diskseq is not None and not isinstance(raw_diskseq, bool):
            diskseq = int(raw_diskseq)
        raw_usb_port = doc.get("usb_port")
        raw_usb_speed = doc.get("usb_speed")
        return cls(
            name=str(doc["name"]),
            path=str(doc["path"]),
            real_path=str(doc["real_path"]),
            size_bytes=int(doc["size_bytes"]),
            tran=str(doc.get("tran", "")),
            removable=bool(doc.get("removable", False)),
            disk_type=str(doc["disk_type"]),
            model=str(doc.get("model", "")),
            serial=str(doc.get("serial", "")),
            mountpoints=tuple(str(m) for m in doc.get("mountpoints", ())),
            fstype=str(doc.get("fstype", "")),
            is_swap=bool(doc.get("is_swap", False)),
            children=tuple(DiskChild.from_dict(c) for c in doc.get("children", ())),
            is_symlink=bool(doc.get("is_symlink", False)),
            st_rdev=int(doc.get("st_rdev", 0)),
            st_ino=int(doc.get("st_ino", 0)),
            is_block_device=bool(doc.get("is_block_device", True)),
            is_regular_file=bool(doc.get("is_regular_file", False)),
            logical_sector_size=int(doc.get("logical_sector_size", table.SECTOR_SIZE)),
            diskseq=diskseq,
            usb_port=str(raw_usb_port) if isinstance(raw_usb_port, str) else None,
            usb_speed=str(raw_usb_speed) if isinstance(raw_usb_speed, str) else None,
        )

    def _walk_children(self) -> list[DiskChild]:
        out: list[DiskChild] = []
        stack = list(self.children)
        while stack:
            item = stack.pop(0)
            out.append(item)
            stack.extend(item.children)
        return out

    def all_mountpoints(self) -> tuple[str, ...]:
        """Return every non-swap filesystem mountpoint on the disk or any descendant."""
        mounts: list[str] = []
        for mp in self.mountpoints:
            if mp and mp != "[SWAP]":
                mounts.append(mp)
        for child in self._walk_children():
            for mp in child.mountpoints:
                if mp and mp != "[SWAP]":
                    mounts.append(mp)
        return tuple(mounts)

    def desktop_mountpoints(self) -> tuple[str, ...]:
        """Return mountpoints recognised as desktop automounts (``/run/media/``, ``/media/``)."""
        return tuple(mp for mp in self.all_mountpoints() if mp.startswith(_DESKTOP_MOUNT_PREFIXES))

    def system_mountpoints(self) -> tuple[str, ...]:
        """Return mountpoints outside desktop automount directories."""
        return tuple(
            mp for mp in self.all_mountpoints() if not mp.startswith(_DESKTOP_MOUNT_PREFIXES)
        )

    def has_swap(self) -> bool:
        """Return True if the disk or any descendant is active swap."""
        if self.is_swap or "[SWAP]" in self.mountpoints:
            return True
        return any(
            child.is_swap or "[SWAP]" in child.mountpoints for child in self._walk_children()
        )

    def has_dm_crypt_lvm_holder(self) -> bool:
        """Return True if any descendant is an encrypted, LVM, DM, or RAID volume."""
        if self.disk_type in _SYSTEM_HOLDER_TYPES or self.fstype in _SYSTEM_HOLDER_FSTYPES:
            return True
        return any(
            child.node_type in _SYSTEM_HOLDER_TYPES or child.fstype in _SYSTEM_HOLDER_FSTYPES
            for child in self._walk_children()
        )

    def describe(self) -> str:
        """Human-readable one-line summary of the disk."""
        gib = self.size_bytes / table.GIB
        model = self.model or "unknown model"
        serial = self.serial or "(no serial)"
        tran = self.tran or ("removable" if self.removable else "fixed")
        return f"{self.path} ({model}, {gib:.1f} GiB, {tran}, serial={serial})"


@dataclass(frozen=True)
class ExistingStationProbe:
    """Result of inspecting a disk's GPT and ``data`` partition without mounting."""

    has_six_labels: bool
    station_id: str | None = None
    has_recordings: bool = False
    recording_samples: tuple[str, ...] = ()
    probe_error: str | None = None
    unreadable_io_error: bool = False
    permission_denied: bool = False
    has_fleet_env: bool = False
    has_fleet_token: bool = False
    has_update_state: bool = False
    has_credentials_dir: bool = False
    data_needs_recovery: bool = False
    data_fs_state: str | None = None
    data_offset_bytes: int | None = None
    data_size_bytes: int | None = None
    data_silvasonic_gid: int | None = None
    gpt_guid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "has_six_labels": self.has_six_labels,
            "station_id": self.station_id,
            "has_recordings": self.has_recordings,
            "recording_samples": list(self.recording_samples),
            "probe_error": self.probe_error,
            "unreadable_io_error": self.unreadable_io_error,
            "permission_denied": self.permission_denied,
            "has_fleet_env": self.has_fleet_env,
            "has_fleet_token": self.has_fleet_token,
            "has_update_state": self.has_update_state,
            "has_credentials_dir": self.has_credentials_dir,
            "data_needs_recovery": self.data_needs_recovery,
            "data_fs_state": self.data_fs_state,
            "data_offset_bytes": self.data_offset_bytes,
            "data_size_bytes": self.data_size_bytes,
            "data_silvasonic_gid": self.data_silvasonic_gid,
            "gpt_guid": self.gpt_guid,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> ExistingStationProbe:
        """Deserialize from a JSON dictionary."""
        sid = doc.get("station_id")
        perr = doc.get("probe_error")
        fs_state = doc.get("data_fs_state")
        gpt_guid = doc.get("gpt_guid")

        def _opt_int(key: str) -> int | None:
            val = doc.get(key)
            if val is None or isinstance(val, bool):
                return None
            return int(val)

        return cls(
            has_six_labels=bool(doc.get("has_six_labels", False)),
            station_id=str(sid) if isinstance(sid, str) else None,
            has_recordings=bool(doc.get("has_recordings", False)),
            recording_samples=tuple(str(s) for s in doc.get("recording_samples", ())),
            probe_error=str(perr) if isinstance(perr, str) else None,
            unreadable_io_error=bool(doc.get("unreadable_io_error", False)),
            permission_denied=bool(doc.get("permission_denied", False)),
            has_fleet_env=bool(doc.get("has_fleet_env", False)),
            has_fleet_token=bool(doc.get("has_fleet_token", False)),
            has_update_state=bool(doc.get("has_update_state", False)),
            has_credentials_dir=bool(doc.get("has_credentials_dir", False)),
            data_needs_recovery=bool(doc.get("data_needs_recovery", False)),
            data_fs_state=str(fs_state) if isinstance(fs_state, str) else None,
            data_offset_bytes=_opt_int("data_offset_bytes"),
            data_size_bytes=_opt_int("data_size_bytes"),
            data_silvasonic_gid=_opt_int("data_silvasonic_gid"),
            gpt_guid=str(gpt_guid) if isinstance(gpt_guid, str) else None,
        )


@dataclass(frozen=True)
class AudioDaysEstimate:
    """Estimated ring-buffer capacity in days at 70 % (Housekeeping) and 90 % (Panic)."""

    days_70: float
    days_90: float


@dataclass(frozen=True)
class SizeFigures:
    """Real medium capacity and ADR-0057 §2.4 ring-buffer figures for one disk."""

    disk_bytes: int
    medium_gib: float
    data_bytes: int
    data_gib: float
    writable_bytes: int
    writable_gib: float
    mono_48k: AudioDaysEstimate
    stereo_48k: AudioDaysEstimate
    ultrasonic: AudioDaysEstimate
    ultrasonic_and_stereo: AudioDaysEstimate


#: Type alias for the single replaceable disk-facts reader (R1).
DiskFactsReader = Callable[[], list[DiskInfo]]

#: Type alias for a subprocess runner (used for ``rpiboot`` / ``umount``).
SubprocessRunner = Callable[..., subprocess.CompletedProcess[bytes]]


def _parse_swaps_file(swaps_path: Path = Path("/proc/swaps")) -> set[str]:
    active: set[str] = set()
    try:
        lines = swaps_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return active
    for line in lines[1:]:
        parts = line.split()
        if parts:
            dev = parts[0]
            active.add(dev)
            with contextlib.suppress(OSError):
                active.add(os.path.realpath(dev))
    return active


def _clean_mountpoints(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, list):
        return tuple(str(m) for m in raw if isinstance(m, str) and m)
    if isinstance(raw, str) and raw:
        return (raw,)
    return ()


_USB_IFACE_PORT_RE: re.Pattern[str] = re.compile(r"^(\d+-\d+(?:\.\d+)*):")
_USB_PORT_SEGMENT_RE: re.Pattern[str] = re.compile(r"^\d+-\d+(?:\.\d+)*$")

_USB_SPEED_LABELS: Mapping[str, str] = {
    "1.5": "1.5 Mb/s (USB 1.0)",
    "12": "12 Mb/s (USB 1.1)",
    "480": "480 Mb/s (USB 2.0)",
    "5000": "5000 Mb/s (USB 3.0)",
    "10000": "10000 Mb/s (USB 3.1)",
    "20000": "20000 Mb/s (USB 3.2)",
}


def read_sysfs_diskseq(disk_name: str, *, sys_block_root: Path = Path("/sys/block")) -> int | None:
    """Read the kernel's ``/sys/block/<disk>/diskseq`` sequence number if offered (R1)."""
    base = Path(disk_name).name
    if not base:
        return None
    seq_path = sys_block_root / base / "diskseq"
    try:
        raw = seq_path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def read_disk_usb_port(
    disk_name: str,
    *,
    sys_block_root: Path = Path("/sys/block"),
) -> str | None:
    """Resolve the sysfs USB port path (e.g. ``1-2.3``) backing block device *disk_name* (R2)."""
    base = Path(disk_name).name
    if not base:
        return None
    dev_link = sys_block_root / base / "device"
    candidate = dev_link if (dev_link.exists() or dev_link.is_symlink()) else sys_block_root / base
    if not candidate.exists() and not candidate.is_symlink():
        return None
    try:
        resolved = Path(os.path.realpath(str(candidate)))
    except OSError:
        return None

    # Prefer the deepest USB interface segment (<port>:<cfg>.<iface>) so a port behind a hub
    # (1-2.3) never matches its parent hub port (1-2).
    parts = resolved.parts
    for seg in reversed(parts):
        m = _USB_IFACE_PORT_RE.match(seg)
        if m is not None:
            return m.group(1)
    for seg in reversed(parts):
        if _USB_PORT_SEGMENT_RE.match(seg):
            return seg
    return None


def _format_usb_speed_mbps(raw_speed: str) -> str | None:
    cleaned = raw_speed.strip()
    if not cleaned:
        return None
    if cleaned in _USB_SPEED_LABELS:
        return _USB_SPEED_LABELS[cleaned]
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if val <= 0:
        return None
    return f"{cleaned} Mb/s"


def read_disk_usb_speed(
    disk_name: str,
    *,
    sys_block_root: Path = Path("/sys/block"),
    sys_usb_root: Path = Path("/sys/bus/usb/devices"),
) -> str | None:
    """Read the negotiated USB link speed for *disk_name* from sysfs if available (R7)."""
    port = read_disk_usb_port(disk_name, sys_block_root=sys_block_root)
    if port is not None:
        speed_file = sys_usb_root / port / "speed"
        try:
            raw = speed_file.read_text(encoding="ascii").strip()
            formatted = _format_usb_speed_mbps(raw)
            if formatted is not None:
                return formatted
        except OSError:
            pass
    # Fallback: walk up from resolved /sys/block/<disk>/device to find a USB device speed file.
    base = Path(disk_name).name
    if not base:
        return None
    dev_link = sys_block_root / base / "device"
    if not dev_link.exists() and not dev_link.is_symlink():
        return None
    try:
        cur = Path(os.path.realpath(str(dev_link)))
    except OSError:
        return None
    for ancestor in (cur, *cur.parents):
        if port is not None and ancestor.name == port:
            try:
                raw = (ancestor / "speed").read_text(encoding="ascii").strip()
                formatted = _format_usb_speed_mbps(raw)
                if formatted is not None:
                    return formatted
            except OSError:
                break
    return None


def resolve_disk_usb_port(
    disk: DiskInfo,
    *,
    sys_block_root: Path = Path("/sys/block"),
) -> str | None:
    """Return ``disk.usb_port`` if populated, else look it up in *sys_block_root* (R2)."""
    if disk.usb_port is not None:
        return disk.usb_port
    return read_disk_usb_port(disk.name, sys_block_root=sys_block_root)


def resolve_disk_usb_speed(
    disk: DiskInfo,
    *,
    sys_block_root: Path = Path("/sys/block"),
    sys_usb_root: Path = Path("/sys/bus/usb/devices"),
) -> str | None:
    """Return ``disk.usb_speed`` if populated, else read it from sysfs (R7)."""
    if disk.usb_speed is not None:
        return disk.usb_speed
    return read_disk_usb_speed(disk.name, sys_block_root=sys_block_root, sys_usb_root=sys_usb_root)


def _parse_child_node(entry: Mapping[str, Any], swaps: Collection[str]) -> DiskChild:
    path = str(entry.get("path") or f"/dev/{entry.get('name', '')}")
    name = str(entry.get("name") or "")
    node_type = str(entry.get("type") or "").lower()
    fstype = str(entry.get("fstype") or "").strip()
    label = str(entry.get("label") or "").strip()
    partlabel = str(entry.get("partlabel") or "").strip()
    size_raw = entry.get("size")
    size_bytes = int(size_raw) if isinstance(size_raw, (int, float)) and size_raw >= 0 else 0
    mountpoints = _clean_mountpoints(entry.get("mountpoints"))
    is_swap = "[SWAP]" in mountpoints or path in swaps
    raw_children = entry.get("children") or []
    children = tuple(_parse_child_node(c, swaps) for c in raw_children if isinstance(c, Mapping))
    return DiskChild(
        path=path,
        name=name,
        node_type=node_type,
        fstype=fstype,
        mountpoints=mountpoints,
        is_swap=is_swap,
        children=children,
        label=label,
        partlabel=partlabel,
        size_bytes=size_bytes,
    )


def parse_lsblk_disks(
    lsblk_json: str,
    *,
    swaps: Collection[str] = (),
    stat_fn: Callable[[str], os.stat_result | None] | None = None,
    diskseq_fn: Callable[[str], int | None] | None = None,
    usb_port_fn: Callable[[str], str | None] | None = None,
    usb_speed_fn: Callable[[str], str | None] | None = None,
) -> list[DiskInfo]:
    """Parse ``lsblk --json --bytes --paths`` output into :class:`DiskInfo` objects."""
    try:
        doc = json.loads(lsblk_json)
    except json.JSONDecodeError as exc:
        raise DiskError(f"cannot parse lsblk JSON output: {exc}") from exc
    raw_devices = doc.get("blockdevices")
    if not isinstance(raw_devices, list):
        raise DiskError("lsblk JSON output missing 'blockdevices' list")

    disks: list[DiskInfo] = []
    for entry in raw_devices:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "")
        path = str(entry.get("path") or f"/dev/{name}")
        size_raw = entry.get("size")
        size_bytes = int(size_raw) if isinstance(size_raw, (int, float)) else 0
        tran = str(entry.get("tran") or "").strip().lower()
        rm_raw = entry.get("rm")
        removable = bool(rm_raw) if not isinstance(rm_raw, str) else rm_raw.strip() in {"1", "true"}
        disk_type = str(entry.get("type") or "").strip().lower()
        model = str(entry.get("model") or "").strip()
        serial = str(entry.get("serial") or "").strip()
        fstype = str(entry.get("fstype") or "").strip()
        mountpoints = _clean_mountpoints(entry.get("mountpoints"))
        is_swap = "[SWAP]" in mountpoints or path in swaps
        raw_children = entry.get("children") or []
        children = tuple(
            _parse_child_node(c, swaps) for c in raw_children if isinstance(c, Mapping)
        )

        st_rdev = 0
        st_ino = 0
        is_block = disk_type == "disk"
        is_reg = False
        is_sym = False
        real_path = path
        if stat_fn is not None:
            st = stat_fn(path)
            if st is not None:
                st_rdev = st.st_rdev
                st_ino = st.st_ino
                is_block = stat.S_ISBLK(st.st_mode)
                is_reg = stat.S_ISREG(st.st_mode)
                is_sym = stat.S_ISLNK(st.st_mode)
            try:
                real_path = os.path.realpath(path)
            except OSError:
                real_path = path

        raw_log_sec = entry.get("log-sec")
        try:
            logical_sector_size = int(raw_log_sec) if raw_log_sec is not None else table.SECTOR_SIZE
        except (TypeError, ValueError):
            logical_sector_size = table.SECTOR_SIZE

        diskseq = diskseq_fn(name) if diskseq_fn is not None and disk_type == "disk" else None
        usb_port = usb_port_fn(name) if usb_port_fn is not None and disk_type == "disk" else None
        usb_speed = usb_speed_fn(name) if usb_speed_fn is not None and disk_type == "disk" else None

        disks.append(
            DiskInfo(
                name=name,
                path=path,
                real_path=real_path,
                size_bytes=size_bytes,
                tran=tran,
                removable=removable,
                disk_type=disk_type,
                model=model,
                serial=serial,
                mountpoints=mountpoints,
                fstype=fstype,
                is_swap=is_swap,
                children=children,
                is_symlink=is_sym,
                st_rdev=st_rdev,
                st_ino=st_ino,
                is_block_device=is_block,
                is_regular_file=is_reg,
                logical_sector_size=logical_sector_size,
                diskseq=diskseq,
                usb_port=usb_port,
                usb_speed=usb_speed,
            )
        )
    return disks


def read_disk_facts(*, redactor: SecretRedactor | None = None) -> list[DiskInfo]:
    """Read facts for all block devices on this machine (single replaceable reader, R1)."""
    lsblk_bin = shutil.which("lsblk")
    if lsblk_bin is None:
        raise DiskError("lsblk (util-linux) is required to inspect disks")
    proc = run_clean_subprocess(
        [
            lsblk_bin,
            "--json",
            "--bytes",
            "--paths",
            "-o",
            "NAME,PATH,SIZE,TRAN,RM,TYPE,MODEL,SERIAL,MOUNTPOINTS,FSTYPE,LABEL,PARTLABEL,LOG-SEC",
        ],
        redactor=redactor,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise DiskError(f"lsblk failed (exit {proc.returncode}): {err}")

    swaps = _parse_swaps_file()

    def _safe_stat(p: str) -> os.stat_result | None:
        try:
            return os.stat(p)
        except OSError:
            return None

    return parse_lsblk_disks(
        proc.stdout.decode("utf-8", errors="replace"),
        swaps=swaps,
        stat_fn=_safe_stat,
        diskseq_fn=read_sysfs_diskseq,
        usb_port_fn=read_disk_usb_port,
        usb_speed_fn=read_disk_usb_speed,
    )


def resolve_device_disk(
    device_path: Path,
    all_disks: Sequence[DiskInfo],
    *,
    _allow_sparse_file_for_tests: bool = False,
) -> DiskInfo:
    """Locate *device_path* in *all_disks*, checking symlink resolution and node type."""
    raw_str = str(device_path)
    try:
        lst = os.lstat(device_path)
        is_symlink = stat.S_ISLNK(lst.st_mode)
    except OSError:
        is_symlink = False

    resolved_str = os.path.realpath(raw_str)
    try:
        st = os.stat(resolved_str)
    except OSError:
        st = None

    # First check top-level disks by exact path or resolved path.
    for disk in all_disks:
        if disk.path == raw_str or disk.real_path == resolved_str or disk.path == resolved_str:
            if is_symlink and not disk.is_symlink:
                return DiskInfo(
                    name=disk.name,
                    path=raw_str,
                    real_path=resolved_str,
                    size_bytes=disk.size_bytes,
                    tran=disk.tran,
                    removable=disk.removable,
                    disk_type=disk.disk_type,
                    model=disk.model,
                    serial=disk.serial,
                    mountpoints=disk.mountpoints,
                    fstype=disk.fstype,
                    is_swap=disk.is_swap,
                    children=disk.children,
                    is_symlink=True,
                    st_rdev=st.st_rdev if st is not None else disk.st_rdev,
                    st_ino=st.st_ino if st is not None else disk.st_ino,
                    is_block_device=stat.S_ISBLK(st.st_mode)
                    if st is not None
                    else disk.is_block_device,
                    is_regular_file=stat.S_ISREG(st.st_mode)
                    if st is not None
                    else disk.is_regular_file,
                    logical_sector_size=disk.logical_sector_size,
                    diskseq=disk.diskseq,
                    usb_port=disk.usb_port,
                    usb_speed=disk.usb_speed,
                )
            return disk

    # Check if device_path names a partition or child device-mapper node -> explicit refusal!
    for disk in all_disks:
        for child in disk._walk_children():
            if child.path in {raw_str, resolved_str}:
                raise DiskRefusalError(
                    RULE_NODE_TYPE,
                    f"{device_path} is a {child.node_type or 'child'} node, not a whole disk",
                )

    # Check direct path patterns for /dev/mapper, /dev/dm-*, /dev/loop* even if not in lsblk.
    base = Path(resolved_str).name
    if resolved_str.startswith("/dev/mapper/") or base.startswith("dm-"):
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{device_path} is a device-mapper node, not a whole disk"
        )
    if base.startswith("loop"):
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{device_path} is a loop device, not a physical whole disk"
        )
    if st is not None and stat.S_ISREG(st.st_mode) and not _allow_sparse_file_for_tests:
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{device_path} is a regular file, not a block device"
        )
    raise DiskError(f"device {device_path} not found in block device list")


def verify_symlink_unchanged(
    original_path: Path,
    *,
    expected_real_path: str,
    expected_st_rdev: int = 0,
    expected_st_ino: int = 0,
) -> None:
    """Refuse if *original_path* (or any symlink along it) changed target since validation."""
    current_real = os.path.realpath(str(original_path))
    if current_real != expected_real_path:
        raise DiskRefusalError(
            RULE_NODE_TYPE,
            f"device path {original_path} changed target between check and open "
            f"({expected_real_path!r} -> {current_real!r})",
        )
    try:
        st = os.stat(current_real)
    except OSError as exc:
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"device path {original_path} disappeared before open: {exc}"
        ) from exc
    if expected_st_rdev and st.st_rdev != expected_st_rdev:
        raise DiskRefusalError(
            RULE_NODE_TYPE,
            f"device major/minor for {original_path} changed between check and open",
        )
    if expected_st_ino and st.st_ino != expected_st_ino:
        raise DiskRefusalError(
            RULE_NODE_TYPE,
            f"device inode for {original_path} changed between check and open",
        )


def find_new_disks(before: Sequence[DiskInfo], after: Sequence[DiskInfo]) -> list[DiskInfo]:
    """Return whole disks with non-zero size present in *after* that held no medium in *before*."""
    # Only disks that held a medium (size_bytes > 0) count as present before start (L1):
    # an attached empty USB card reader slot has size 0 until a card is inserted.
    before_with_media = [d for d in before if d.size_bytes > 0]
    before_keys = {d.real_path for d in before_with_media} | {d.name for d in before_with_media}
    return [
        d
        for d in sorted(after, key=lambda item: item.name)
        if d.name not in before_keys
        and d.real_path not in before_keys
        and d.disk_type == "disk"
        and d.size_bytes > 0
    ]


def wait_for_new_disk(
    before: Sequence[DiskInfo],
    *,
    facts_reader: DiskFactsReader = read_disk_facts,
    disk_filter: Callable[[DiskInfo], bool] | None = None,
    timeout_s: float = APPEAR_TIMEOUT_S,
    settle_s: float = SETTLE_S,
    poll_interval_s: float = 0.5,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[DiskInfo]:
    """Poll *facts_reader* until newly inserted disk(s) appear and stabilize; return latest poll."""
    deadline = monotonic() + timeout_s
    seen_names: list[str] = []
    seen_disks: list[DiskInfo] = []
    stable_since = monotonic()

    while monotonic() < deadline:
        current = find_new_disks(before, facts_reader())
        if disk_filter is not None:
            current = [d for d in current if disk_filter(d)]
        current_names = [d.name for d in current]
        if current_names != seen_names:
            seen_names = current_names
            seen_disks = current
            stable_since = monotonic()
        else:
            seen_disks = current
            if seen_disks and (monotonic() - stable_since) >= settle_s:
                return seen_disks
        sleep_fn(poll_interval_s)
    return seen_disks


def summarize_disk_contents(disk: DiskInfo, probe: ExistingStationProbe) -> str:
    """Return a concise human summary of what is currently on *disk* (read-only)."""
    if probe.unreadable_io_error:
        return f"unreadable ({probe.probe_error or 'read error'})"
    if probe.has_six_labels:
        parts: list[str] = []
        if probe.station_id:
            parts.append(f"station-id={probe.station_id}")
        if probe.has_recordings:
            parts.append("recordings present")
        if probe.probe_error:
            parts.append(probe.probe_error)
        detail = ", ".join(parts) if parts else "empty data partition"
        return f"existing Silvasonic station medium ({detail})"
    child_parts: list[str] = []
    for child in disk._walk_children():
        desc = child.path
        meta: list[str] = []
        if child.fstype:
            meta.append(child.fstype)
        lbl = child.label or child.partlabel
        if lbl:
            meta.append(f"label={lbl}")
        if child.size_bytes > 0:
            meta.append(f"{child.size_bytes / table.GIB:.1f} GiB")
        if child.mountpoints:
            meta.append(f"mounted at {', '.join(child.mountpoints)}")
        if meta:
            desc = f"{desc} ({'; '.join(meta)})"
        child_parts.append(desc)
    if child_parts:
        return f"existing partitions: {', '.join(child_parts)}"
    if disk.fstype or disk.mountpoints:
        meta = [m for m in (disk.fstype, ", ".join(disk.mountpoints)) if m]
        return f"existing filesystem ({'; '.join(meta)})"
    try:
        fd = os.open(disk.real_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            sector0 = os.pread(fd, table.SECTOR_SIZE, 0)
        finally:
            os.close(fd)
        if any(sector0):
            return "existing data (non-Silvasonic)"
    except OSError:
        return "existing data (could not read sector 0)"
    return "blank"


def _is_debugfs_not_found(returncode: int, stderr_lines: list[str]) -> bool:
    """Return True only when ``debugfs`` explicitly reports a missing file or directory (R2)."""
    return (
        returncode == 0
        and len(stderr_lines) == 1
        and stderr_lines[0].endswith(": File not found by ext2_lookup")
    )


def _run_debugfs_ro_status(
    disk_path: Path,
    offset_bytes: int,
    command: str,
    *,
    redactor: SecretRedactor | None = None,
) -> tuple[Literal["ok", "absent", "error"], bytes, str]:
    debugfs_bin = shutil.which("debugfs")
    if debugfs_bin is None:
        return ("error", b"", "debugfs (e2fsprogs) is not available on PATH")
    target = filesystems.ext4_offset_target(disk_path, offset_bytes=offset_bytes)
    try:
        proc = run_clean_subprocess(
            [debugfs_bin, "-R", command, target],
            redactor=redactor,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ("error", b"", f"debugfs could not be started or timed out ({exc})")
    stderr_lines = [
        line.strip()
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
    ]
    if proc.returncode == 0 and not stderr_lines:
        return ("ok", proc.stdout, "")
    if _is_debugfs_not_found(proc.returncode, stderr_lines):
        return ("absent", b"", "; ".join(stderr_lines))
    detail = "; ".join(stderr_lines) if stderr_lines else f"exit status {proc.returncode}"
    return ("error", proc.stdout, detail)


def _run_debugfs_ro(
    disk_path: Path,
    offset_bytes: int,
    command: str,
    *,
    redactor: SecretRedactor | None = None,
) -> tuple[bool, bytes, str]:
    status, stdout, err = _run_debugfs_ro_status(
        disk_path, offset_bytes, command, redactor=redactor
    )
    return status == "ok", stdout, err


def _list_debugfs_entries_recursive(
    disk_path: Path,
    offset_bytes: int,
    root_dir: str,
    *,
    max_depth: int = 4,
    redactor: SecretRedactor | None = None,
) -> tuple[list[str], str | None]:
    """Return regular file paths under *root_dir* inside ext4 and any non-absent probe error."""
    found: list[str] = []
    queue: list[tuple[str, int]] = [(root_dir, 0)]
    while queue:
        cur_dir, depth = queue.pop(0)
        status, stdout, err = _run_debugfs_ro_status(
            disk_path, offset_bytes, f'ls -p "{cur_dir}"', redactor=redactor
        )
        if status == "absent":
            continue
        if status == "error":
            return found, f"cannot list {cur_dir} on data ext4 ({err})"
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line.startswith("/"):
                continue
            parts = line.split("/")
            # /inode/mode/uid/gid/name/size/
            if len(parts) < 6:
                continue
            mode_str, entry_name = parts[2], parts[5]
            if not entry_name or entry_name in {".", ".."}:
                continue
            full_path = f"{cur_dir.rstrip('/')}/{entry_name}"
            try:
                mode_int = int(mode_str, 8)
            except ValueError:
                mode_int = 0
            if stat.S_ISDIR(mode_int):
                if depth < max_depth:
                    queue.append((full_path, depth + 1))
            elif stat.S_ISREG(mode_int):
                found.append(full_path)
                if len(found) >= 5:
                    return found, None
    return found, None


def probe_existing_station_data(
    disk_path: Path,
    *,
    redactor: SecretRedactor | None = None,
) -> ExistingStationProbe:
    """Inspect *disk_path* for the 6 Silvasonic GPT labels, ``station-id``, and recordings.

    Never mounts the disk: reads GPT headers directly and inspects ``data`` at
    its byte offset with read-only ``debugfs``.
    """
    try:
        parsed = table.parse_gpt(disk_path)
    except (table.TableParseError, table.InvalidLayoutError):
        return ExistingStationProbe(has_six_labels=False)
    except PermissionError as exc:
        return ExistingStationProbe(
            has_six_labels=False,
            unreadable_io_error=True,
            permission_denied=True,
            probe_error=(
                f"cannot read {disk_path} to check for existing station data "
                f"({exc.strerror or 'permission denied'})"
            ),
        )
    except OSError as exc:
        return ExistingStationProbe(
            has_six_labels=False,
            unreadable_io_error=True,
            probe_error=(
                f"cannot read {disk_path} to check for existing station data "
                f"({exc.strerror or exc})"
            ),
        )

    labels = {part.label for part in parsed.partitions}
    if labels != set(table.PARTITION_LABELS):
        return ExistingStationProbe(has_six_labels=False)

    data_part = next(part for part in parsed.partitions if part.label == "data")
    data_offset = data_part.start_lba * parsed.sector_size
    data_size = data_part.size_sectors * parsed.sector_size
    gpt_guid = str(parsed.disk_guid)

    # Verify the data ext4 filesystem can actually be opened by debugfs.
    root_status, _out_root, err_root = _run_debugfs_ro_status(
        disk_path, data_offset, "stat /", redactor=redactor
    )
    if root_status != "ok":
        return ExistingStationProbe(
            has_six_labels=True,
            data_offset_bytes=data_offset,
            data_size_bytes=data_size,
            gpt_guid=gpt_guid,
            probe_error=f"cannot inspect data ext4 on existing station disk ({err_root})",
        )

    probe_errors: list[str] = []

    # Read superblock features & state to detect unclean unmount / dirty journal (R9).
    data_needs_recovery = False
    data_fs_state: str | None = None
    stats_status, out_stats, err_stats = _run_debugfs_ro_status(
        disk_path, data_offset, "stats -h", redactor=redactor
    )
    if stats_status == "ok":
        for raw_line in out_stats.decode("utf-8", errors="replace").splitlines():
            if raw_line.startswith("Filesystem features:"):
                features = raw_line.split(":", 1)[1].split()
                if "needs_recovery" in features:
                    data_needs_recovery = True
            elif raw_line.startswith("Filesystem state:"):
                data_fs_state = raw_line.split(":", 1)[1].strip()
                if data_fs_state.lower() != "clean":
                    data_needs_recovery = True
    else:
        probe_errors.append(f"cannot read data ext4 superblock stats ({err_stats})")

    # Read /identity/station-id if present; only ext2_lookup not-found counts as absent (R2).
    station_id: str | None = None
    id_status, out_id, err_id = _run_debugfs_ro_status(
        disk_path, data_offset, "cat /identity/station-id", redactor=redactor
    )
    if id_status == "ok":
        candidate = out_id.decode("utf-8", errors="replace").strip()
        if candidate:
            station_id = candidate
    elif id_status == "error":
        probe_errors.append(f"cannot read /identity/station-id ({err_id})")

    # Check enrol-relevant identity/state entries on data (read-only).
    def _stat_presence(inner: str) -> tuple[bool, bytes]:
        st_status, st_out, st_err = _run_debugfs_ro_status(
            disk_path, data_offset, f'stat "{inner}"', redactor=redactor
        )
        if st_status == "ok":
            return True, st_out
        if st_status == "error":
            probe_errors.append(f"cannot stat {inner} ({st_err})")
        return False, b""

    has_fleet_env, _ = _stat_presence("/identity/fleet.env")
    has_fleet_token, _ = _stat_presence("/identity/credentials/fleet-token")
    has_update_state, _ = _stat_presence("/update/state.json")
    has_credentials_dir, _ = _stat_presence("/identity/credentials")
    has_silvasonic_dir, silv_out = _stat_presence("/silvasonic")
    data_silvasonic_gid: int | None = None
    if has_silvasonic_dir:
        m_ug = _DEBUGFS_STAT_GID_RE.search(silv_out.decode("utf-8", errors="replace"))
        if m_ug is not None:
            data_silvasonic_gid = int(m_ug.group(2))

    # Search recording directories for any recorded file; any non-absent error is a probe error.
    recordings: list[str] = []
    for rec_dir in _RECORDING_DIRS:
        rec_found, rec_err = _list_debugfs_entries_recursive(
            disk_path, data_offset, rec_dir, redactor=redactor
        )
        if rec_err is not None:
            probe_errors.append(rec_err)
        if rec_found:
            recordings.extend(rec_found)
            break

    return ExistingStationProbe(
        has_six_labels=True,
        station_id=station_id,
        has_recordings=bool(recordings),
        recording_samples=tuple(recordings[:5]),
        probe_error="; ".join(probe_errors) if probe_errors else None,
        has_fleet_env=has_fleet_env,
        has_fleet_token=has_fleet_token,
        has_update_state=has_update_state,
        has_credentials_dir=has_credentials_dir,
        data_needs_recovery=data_needs_recovery,
        data_fs_state=data_fs_state,
        data_offset_bytes=data_offset,
        data_size_bytes=data_size,
        data_silvasonic_gid=data_silvasonic_gid,
        gpt_guid=gpt_guid,
    )


def check_enrol_target_medium(
    disk: DiskInfo,
    probe: ExistingStationProbe,
    *,
    expected_station_id: str,
    allow_existing_fleet_env: bool = False,
    expected_gpt_guid: str | None = None,
    station_already_minted: bool = False,
) -> None:
    """Validate that *disk* is a cleanly unmounted, finished, pending medium for one station."""
    if probe.unreadable_io_error or probe.probe_error is not None:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            probe.probe_error or f"cannot read {disk.path} to inspect station data",
        )
    if not probe.has_six_labels:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} is not a finished Silvasonic medium (missing the six station partitions)",
        )
    if probe.data_needs_recovery:
        state_desc = probe.data_fs_state or "needs_recovery"
        fs_state_dirty = probe.data_fs_state is not None and probe.data_fs_state.lower() != "clean"
        if fs_state_dirty:
            remedy = (
                "Remedy: run 'sudo e2fsck -f <data-partition>', then re-run 'provision.py enrol'."
            )
            detail = (
                f"data filesystem on {disk.path} was not cleanly unmounted or has errors "
                f"(state={state_desc}); refusing to write or repair behind your back because "
                "recordings may be present. " + remedy
            )
        else:
            remedy = (
                "Remedy: run 'sudo e2fsck -E journal_only <data-partition>' "
                "(or mount and cleanly unmount the data partition), then re-run "
                "'provision.py enrol'."
            )
            detail = (
                f"data filesystem on {disk.path} was not cleanly unmounted "
                f"(state={state_desc}; journal needs recovery); refusing to write or repair "
                "behind your back because recordings may be present. " + remedy
            )
        raise DiskRefusalError(RULE_DIRTY_FS, detail)
    if not probe.station_id:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} has no identity/station-id; refusing to enrol a medium without an "
            "identifier",
        )
    if (
        not probe.has_update_state
        or not probe.has_credentials_dir
        or probe.data_silvasonic_gid is None
    ):
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} is an unfinished Silvasonic medium "
            "(missing update/state.json, identity/credentials, or silvasonic directory)",
        )
    if probe.station_id != expected_station_id:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} carries station-id {probe.station_id}, which belongs to another "
            f"station (expected {expected_station_id})",
        )
    if expected_gpt_guid is not None and (
        probe.gpt_guid is None or probe.gpt_guid.lower() != expected_gpt_guid.lower()
    ):
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} does not match the station's current ledger medium "
            f"(GPT GUID {probe.gpt_guid or 'unknown'} != expected {expected_gpt_guid}); "
            "refusing to enrol an older or mismatched medium",
        )
    if probe.has_fleet_env and not allow_existing_fleet_env:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} already has a fleet token on the medium "
            "(identity/fleet.env is already present)",
        )
    if station_already_minted:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"station {expected_station_id} already has a minted fleet token in the ledger "
            "with no pending revocations",
        )


# ── Individual safety checks (R1 / N5) ───────────────────────────────────────


def check_whole_disk_and_node_type(
    disk: DiskInfo,
    *,
    _allow_sparse_file_for_tests: bool = False,
) -> None:
    """Refuse partitions, loop devices, device-mapper nodes, and non-block files."""
    base = Path(disk.real_path).name
    if disk.disk_type == "part":
        raise DiskRefusalError(RULE_NODE_TYPE, f"{disk.path} is a partition, not a whole disk")
    if disk.disk_type == "loop" or disk.name.startswith("loop") or base.startswith("loop"):
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{disk.path} is a loop device; refusing outside whole-disk target"
        )
    if (
        disk.disk_type in _SYSTEM_HOLDER_TYPES
        or disk.name.startswith("dm-")
        or base.startswith("dm-")
        or disk.path.startswith("/dev/mapper/")
        or disk.real_path.startswith("/dev/mapper/")
    ):
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{disk.path} is a device-mapper/volume node, not a whole disk"
        )
    if disk.disk_type != "disk":
        raise DiskRefusalError(
            RULE_NODE_TYPE,
            f"{disk.path} has unsupported device type {disk.disk_type!r} (expected 'disk')",
        )
    if not disk.is_block_device and not (_allow_sparse_file_for_tests and disk.is_regular_file):
        raise DiskRefusalError(
            RULE_NODE_TYPE, f"{disk.path} is not a block device; refusing to write"
        )
    if disk.logical_sector_size != table.SECTOR_SIZE:
        raise DiskRefusalError(
            RULE_NODE_TYPE,
            f"{disk.path} has unsupported logical sector size "
            f"{disk.logical_sector_size} bytes (only {table.SECTOR_SIZE}-byte logical "
            "sectors are supported)",
        )


def check_not_system_disk(disk: DiskInfo) -> None:
    """Refuse a disk with system mounts, active swap, or crypt/LVM/DM/RAID holders."""
    if disk.has_swap():
        raise DiskRefusalError(RULE_SYSTEM_DISK, f"{disk.path} holds active swap")
    if disk.has_dm_crypt_lvm_holder():
        raise DiskRefusalError(
            RULE_SYSTEM_DISK,
            f"{disk.path} is held by an encrypted, LVM, device-mapper, or RAID volume",
        )
    sys_mounts = disk.system_mountpoints()
    if sys_mounts:
        raise DiskRefusalError(
            RULE_SYSTEM_DISK,
            f"{disk.path} has system mount(s): {', '.join(sys_mounts)}",
        )


def check_not_fixed_disk(
    disk: DiskInfo,
    *,
    explicit_device: bool = False,
    confirmed_serial: str | None = None,
) -> None:
    """Refuse fixed (non-USB/MMC, non-removable) disks unless --device + typed serial."""
    if disk.tran in ALLOWED_REMOVABLE_TRANSPORTS or disk.removable:
        return
    if (
        explicit_device
        and disk.serial.strip()
        and confirmed_serial is not None
        and confirmed_serial.strip() == disk.serial.strip()
    ):
        return
    raise DiskRefusalError(
        RULE_FIXED_DISK,
        f"{disk.path} is a fixed disk (tran={disk.tran or 'unknown'}, removable=False); "
        "override requires --device and typing its serial number",
    )


def _normalize_size_gib_text(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.lower().endswith("gib"):
        cleaned = cleaned[:-3].strip()
    return cleaned


def check_serial_present_and_unique(
    disk: DiskInfo,
    all_disks: Sequence[DiskInfo],
    *,
    explicit_device: bool = False,
    confirmed_model: str | None = None,
    confirmed_size_gib: str | None = None,
) -> None:
    """Refuse empty or duplicate disk serial unless --device + typed size and model."""
    serial = disk.serial.strip()
    duplicate_with = [
        other.path
        for other in all_disks
        if other.real_path != disk.real_path and serial and other.serial.strip() == serial
    ]
    if serial and not duplicate_with:
        return

    expected_gib = f"{disk.size_bytes / table.GIB:.1f}"
    expected_model = disk.model.strip()
    if (
        explicit_device
        and confirmed_model is not None
        and confirmed_size_gib is not None
        and confirmed_model.strip() == expected_model
        and _normalize_size_gib_text(confirmed_size_gib) == expected_gib
    ):
        return

    if not serial:
        reason = f"{disk.path} reports an empty serial number"
    else:
        reason = (
            f"{disk.path} shares serial {serial!r} with another disk present: "
            f"{', '.join(duplicate_with)}"
        )
    raise DiskRefusalError(
        RULE_SERIAL,
        f"{reason}; requires --device and typing its size ({expected_gib} GiB) and model "
        f"({expected_model or 'unknown'})",
    )


def check_not_mounted(
    disk: DiskInfo,
    *,
    allow_desktop_mounts_to_unmount: bool = False,
) -> None:
    """Refuse any mounted disk or partition."""
    mounts = disk.all_mountpoints()
    if not mounts:
        return
    if allow_desktop_mounts_to_unmount:
        non_desktop = disk.system_mountpoints()
        if not non_desktop:
            return
        raise DiskRefusalError(
            RULE_MOUNTED,
            f"{disk.path} has mount(s) that are not desktop automounts: {', '.join(non_desktop)}",
        )
    raise DiskRefusalError(
        RULE_MOUNTED,
        f"{disk.path} still has mounted partition(s): {', '.join(mounts)}",
    )


def check_minimum_size(disk: DiskInfo) -> table.DiskLayout:
    """Refuse media whose ``data`` partition would hold less than 16 GiB (ADR-0057 §2.4)."""
    try:
        return table.compute_layout(disk.size_bytes)
    except table.InvalidLayoutError as exc:
        raise DiskRefusalError(
            RULE_MIN_SIZE,
            f"{disk.path} ({disk.size_bytes / table.GIB:.1f} GiB) is too small: {exc}",
        ) from exc


def check_no_existing_station_data(
    disk: DiskInfo,
    *,
    wipe: bool = False,
    confirmed_wipe_serial: str | None = None,
    allow_resume_station_id: str | None = None,
    allow_replace_station_id: str | None = None,
    confirmed_replace_serial: str | None = None,
    probe_fn: Callable[[Path], ExistingStationProbe] | None = None,
    redactor: SecretRedactor | None = None,
) -> ExistingStationProbe:
    """Refuse an existing Silvasonic station medium with ``station-id`` or recordings."""
    try:
        probe = (
            probe_fn(Path(disk.real_path))
            if probe_fn is not None
            else probe_existing_station_data(Path(disk.real_path), redactor=redactor)
        )
    except OSError as exc:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"cannot read {disk.path} to check for existing station data: {exc.strerror or exc}",
        ) from exc

    if probe.unreadable_io_error:
        raise DiskRefusalError(
            RULE_STATION_DATA,
            probe.probe_error or f"cannot read {disk.path} to inspect for existing station data",
        )

    if wipe and (
        not disk.serial.strip()
        or confirmed_wipe_serial is None
        or confirmed_wipe_serial.strip() != disk.serial.strip()
    ):
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"--wipe on {disk.path} requires typing the disk serial to confirm",
        )

    if not probe.has_six_labels:
        return probe

    has_protected = bool(probe.station_id or probe.has_recordings or probe.probe_error)
    if not has_protected:
        return probe

    if (
        allow_resume_station_id is not None
        and probe.probe_error is None
        and not probe.has_recordings
        and probe.station_id == allow_resume_station_id
    ):
        return probe

    if (
        allow_replace_station_id is not None
        and probe.probe_error is None
        and probe.station_id == allow_replace_station_id
    ):
        serial_clean = disk.serial.strip()
        replace_confirmed = (
            bool(serial_clean)
            and confirmed_replace_serial is not None
            and confirmed_replace_serial.strip() == serial_clean
        )
        wipe_confirmed = (
            wipe
            and bool(serial_clean)
            and confirmed_wipe_serial is not None
            and confirmed_wipe_serial.strip() == serial_clean
        )
        if replace_confirmed or wipe_confirmed:
            return probe
        rec_note = (
            f"recordings found ({', '.join(probe.recording_samples)})"
            if probe.has_recordings
            else "no recordings found"
        )
        raise DiskRefusalError(
            RULE_STATION_DATA,
            f"{disk.path} carries this station's old medium "
            f"(station-id={probe.station_id}; {rec_note}); overwriting it requires typing "
            "the disk serial to confirm that its recordings will be lost",
        )

    if (
        wipe
        and disk.serial.strip()
        and confirmed_wipe_serial is not None
        and confirmed_wipe_serial.strip() == disk.serial.strip()
    ):
        return probe

    details: list[str] = []
    if probe.station_id:
        details.append(f"station-id={probe.station_id}")
    if probe.has_recordings:
        details.append(f"recordings present ({', '.join(probe.recording_samples)})")
    if probe.probe_error:
        details.append(probe.probe_error)
    raise DiskRefusalError(
        RULE_STATION_DATA,
        f"{disk.path} already carries a Silvasonic station medium ({'; '.join(details)}); "
        "pass --wipe and type the disk serial to overwrite it",
    )


def validate_target_disk(
    disk: DiskInfo,
    all_disks: Sequence[DiskInfo],
    *,
    explicit_device: bool = False,
    confirmed_serial: str | None = None,
    confirmed_model: str | None = None,
    confirmed_size_gib: str | None = None,
    wipe: bool = False,
    confirmed_wipe_serial: str | None = None,
    allow_resume_station_id: str | None = None,
    allow_replace_station_id: str | None = None,
    confirmed_replace_serial: str | None = None,
    allow_desktop_mounts_to_unmount: bool = False,
    probe_fn: Callable[[Path], ExistingStationProbe] | None = None,
    redactor: SecretRedactor | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
) -> table.DiskLayout | None:
    """Run every disk-safety refusal check in order; returns the computed layout when valid."""
    if RULE_NODE_TYPE not in _skip_checks_for_tests:
        check_whole_disk_and_node_type(
            disk, _allow_sparse_file_for_tests=_allow_sparse_file_for_tests
        )
    if RULE_SYSTEM_DISK not in _skip_checks_for_tests:
        check_not_system_disk(disk)
    if RULE_FIXED_DISK not in _skip_checks_for_tests:
        check_not_fixed_disk(
            disk,
            explicit_device=explicit_device,
            confirmed_serial=confirmed_serial,
        )
    if RULE_SERIAL not in _skip_checks_for_tests:
        check_serial_present_and_unique(
            disk,
            all_disks,
            explicit_device=explicit_device,
            confirmed_model=confirmed_model,
            confirmed_size_gib=confirmed_size_gib,
        )
    if RULE_MOUNTED not in _skip_checks_for_tests:
        check_not_mounted(disk, allow_desktop_mounts_to_unmount=allow_desktop_mounts_to_unmount)
    layout: table.DiskLayout | None = None
    if RULE_MIN_SIZE not in _skip_checks_for_tests:
        layout = check_minimum_size(disk)
    if RULE_STATION_DATA not in _skip_checks_for_tests:
        check_no_existing_station_data(
            disk,
            wipe=wipe,
            confirmed_wipe_serial=confirmed_wipe_serial,
            allow_resume_station_id=allow_resume_station_id,
            allow_replace_station_id=allow_replace_station_id,
            confirmed_replace_serial=confirmed_replace_serial,
            probe_fn=probe_fn,
            redactor=redactor,
        )
    return layout


def unmount_desktop_mounts(
    disk: DiskInfo,
    *,
    use_sudo: bool = False,
    redactor: SecretRedactor | None = None,
    runner: SubprocessRunner = run_clean_subprocess,
) -> list[str]:
    """Unmount desktop automounts on *disk*'s partitions; never touches non-desktop mounts."""
    unmounted: list[str] = []
    if disk.system_mountpoints():
        raise DiskRefusalError(
            RULE_SYSTEM_DISK,
            f"refusing to unmount non-desktop mount(s) on {disk.path}: "
            f"{', '.join(disk.system_mountpoints())}",
        )
    targets: list[str] = []
    for child in disk._walk_children():
        if any(mp.startswith(_DESKTOP_MOUNT_PREFIXES) for mp in child.mountpoints):
            targets.append(child.path)
    if any(mp.startswith(_DESKTOP_MOUNT_PREFIXES) for mp in disk.mountpoints):
        targets.append(disk.path)

    prefix = ["sudo"] if use_sudo else []
    for dev in targets:
        try:
            proc = (
                runner([*prefix, "umount", "--all-targets", dev], redactor=redactor, timeout=None)
                if use_sudo
                else runner([*prefix, "umount", "--all-targets", dev], redactor=redactor)
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DiskRefusalError(
                RULE_MOUNTED, f"failed to unmount desktop mount on {dev}: {exc}"
            ) from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise DiskRefusalError(RULE_MOUNTED, f"failed to unmount desktop mount on {dev}: {err}")
        unmounted.append(dev)
    return unmounted


# ── Real storage figures (ADR-0057 §2.4, ADR-0049 §2.2) ──────────────────────


def compute_size_figures(disk_bytes: int) -> SizeFigures:
    """Compute real capacity and Housekeeping (70 %) / Panic (90 %) audio days for *disk_bytes*."""
    layout = table.compute_layout(disk_bytes)
    data_bytes = layout.partition_by_label("data").size_bytes(layout.sector_size)

    # Ext4 overhead at -m 0 -i 65536 -b 4096: 256 B/inode + group descriptors/bitmaps + journal.
    inode_bytes = (data_bytes // filesystems.DATA_BYTES_PER_INODE) * 256
    group_overhead = (data_bytes // (128 * table.MIB)) * 28 * 1024
    if data_bytes >= 128 * table.GIB:
        journal_bytes = 1024 * table.MIB
    elif data_bytes >= 32 * table.GIB:
        journal_bytes = 512 * table.MIB
    else:
        journal_bytes = 128 * table.MIB
    writable_bytes = max(0, data_bytes - inode_bytes - group_overhead - journal_bytes)
    writable_gib = writable_bytes / table.GIB

    def _estimate(gib_per_day: float) -> AudioDaysEstimate:
        d70 = max(0.0, (0.70 * writable_gib - _SYSTEM_RESERVED_GIB) / gib_per_day)
        d90 = max(0.0, (0.90 * writable_gib - _SYSTEM_RESERVED_GIB) / gib_per_day)
        return AudioDaysEstimate(days_70=round(d70, 1), days_90=round(d90, 1))

    return SizeFigures(
        disk_bytes=disk_bytes,
        medium_gib=round(disk_bytes / table.GIB, 1),
        data_bytes=data_bytes,
        data_gib=round(data_bytes / table.GIB, 1),
        writable_bytes=writable_bytes,
        writable_gib=round(writable_gib, 1),
        mono_48k=_estimate(_AUDIO_MONO_48K_GIB_DAY),
        stereo_48k=_estimate(_AUDIO_STEREO_48K_GIB_DAY),
        ultrasonic=_estimate(_AUDIO_ULTRASONIC_GIB_DAY),
        ultrasonic_and_stereo=_estimate(_AUDIO_ULTRASONIC_STEREO_GIB_DAY),
    )


def format_size_figures_table(figures: SizeFigures) -> str:
    """Format ADR-0057 §2.4 real size and audio-days summary for pre-write confirmation."""
    lines = [
        f"  Medium: {figures.medium_gib:.1f} GiB  |  "
        f"data: {figures.data_gib:.1f} GiB  |  "
        f"writable: {figures.writable_gib:.1f} GiB",
        "  Estimated recording days at 70 % (Housekeeping) / 90 % (Panic):",
        f"    One 48 kHz mono:           {figures.mono_48k.days_70:.1f} / "
        f"{figures.mono_48k.days_90:.1f} days",
        f"    48 kHz stereo or two mono: {figures.stereo_48k.days_70:.1f} / "
        f"{figures.stereo_48k.days_90:.1f} days",
        f"    One ultrasonic:            {figures.ultrasonic.days_70:.1f} / "
        f"{figures.ultrasonic.days_90:.1f} days",
        f"    Ultrasonic and stereo:     {figures.ultrasonic_and_stereo.days_70:.1f} / "
        f"{figures.ultrasonic_and_stereo.days_90:.1f} days",
    ]
    return "\n".join(lines)


# ── rpiboot for USB-C medium writing (R1, R2, ADR-0057 §2.4 & §2.11) ─────────


def find_rpiboot_gadget(rpiboot_path: Path, *, gadget_dir: Path | None = None) -> Path:
    """Locate ``mass-storage-gadget64`` beside *rpiboot_path* or validate *gadget_dir*."""
    candidate = (
        gadget_dir
        if gadget_dir is not None
        else rpiboot_path.resolve().parents[1] / "share" / "rpiboot" / RPIBOOT_GADGET
    )
    if not candidate.is_dir():
        raise RpibootError(
            f"rpiboot gadget directory not found at {candidate}; pass --gadget-dir <dir>"
        )
    return candidate


def boot_rpiboot_usb_disk_mode(
    rpiboot_bin: str,
    gadget_dir: Path,
    *,
    serial: str | None = None,
    timeout_s: int = RPIBOOT_TIMEOUT_S,
    redactor: SecretRedactor | None = None,
    runner: SubprocessRunner = run_clean_subprocess,
) -> None:
    """Put a connected Raspberry Pi 5 into USB mass-storage mode via ``rpiboot``."""
    if not gadget_dir.is_dir():
        raise RpibootError(f"rpiboot gadget directory does not exist: {gadget_dir}")
    if timeout_s <= 0:
        raise RpibootError(f"rpiboot timeout must be positive, got {timeout_s}")

    cmd = ["sudo", "timeout", str(timeout_s), rpiboot_bin]
    if serial is not None:
        cmd.extend(["-i", serial])
    cmd.extend(["-d", str(gadget_dir)])
    try:
        proc = runner(cmd, redactor=redactor, timeout=None)
    except FileNotFoundError as exc:
        raise RpibootError(f"required tool not found for rpiboot: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RpibootError(f"rpiboot timed out after {timeout_s} s") from exc

    if proc.returncode == _TIMEOUT_EXIT_CODE:
        raise RpibootError(
            f"rpiboot did not finish within {timeout_s} s. Either no Pi in USB boot "
            "mode was found, or it stopped while loading boot files (use a short USB-C "
            "cable directly on a host port and remove load from the Pi)."
        )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            err = redactor.redact(err)
        detail = f": {err}" if err else ""
        raise RpibootError(f"rpiboot failed with exit code {proc.returncode}{detail}")
