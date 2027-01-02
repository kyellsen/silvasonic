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
import struct
import subprocess
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import ensure_repo_import_paths, poll
from _provision.secrets import (
    SecretRedactor,
    ensure_foreground_sudo_auth,
    run_clean_subprocess,
    run_uninterruptible_subprocess,
)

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
RULE_SERIES_ELIGIBILITY: str = "series_eligibility"

#: Nominal size bounds for ``write-many`` automatic selection (mass1 D3: 64 GB nominal .. 2 TB).
#: Real 64 GB cards can be up to ~9% below 64e9 bytes; 2 TB SSDs can be up to 2 TiB.
SERIES_MIN_DISK_BYTES: int = 58 * 1000**3
SERIES_MAX_DISK_BYTES: int = 2 * 1024**4

#: Default Linux stable disk-path directory (mass1 R1).
DEFAULT_BY_PATH_DIR: Path = Path("/dev/disk/by-path")

#: MBR partition type bytes recognised as FAT or exFAT (mass1 D3).
_MBR_FAT_TYPES: frozenset[int] = frozenset({0x01, 0x04, 0x06, 0x0B, 0x0C, 0x0E})
_MBR_EXFAT_CANDIDATE_TYPES: frozenset[int] = frozenset({0x07})
_MBR_EXTENDED_TYPES: frozenset[int] = frozenset({0x05, 0x0F, 0x85})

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
#: Limit of every try but the last to enter USB disk mode. A try that works takes about 10 s.
RPIBOOT_DISK_MODE_TRY_S: int = 45
#: Number of trailing ``rpiboot`` output lines named in an error.
RPIBOOT_ERROR_TAIL_LINES: int = 4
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


class RpibootTransferError(RpibootError):
    """Raised when ``rpiboot`` ran but the board did not take its boot files: worth a retry."""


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
    by_path: str | None = None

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
        if self.by_path is not None:
            out["by_path"] = self.by_path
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
        raw_by_path = doc.get("by_path")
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
            by_path=str(raw_by_path) if isinstance(raw_by_path, str) else None,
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
class BlankMediumProbe:
    """Result of checking whether a disk is blank or factory-formatted empty FAT/exFAT (D3)."""

    status: Literal["blank", "empty_fat", "empty_exfat", "not_blank"]
    reason: str
    partition_kind: str | None = None
    partition_offset_bytes: int | None = None
    partition_size_bytes: int | None = None

    @property
    def is_eligible(self) -> bool:
        """Return True iff the medium is blank or holds one empty FAT/exFAT partition (D3)."""
        return self.status in {"blank", "empty_fat", "empty_exfat"}

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        out: dict[str, Any] = {
            "status": self.status,
            "reason": self.reason,
        }
        if self.partition_kind is not None:
            out["partition_kind"] = self.partition_kind
        if self.partition_offset_bytes is not None:
            out["partition_offset_bytes"] = self.partition_offset_bytes
        if self.partition_size_bytes is not None:
            out["partition_size_bytes"] = self.partition_size_bytes
        return out

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> BlankMediumProbe:
        """Deserialize from a JSON dictionary."""
        raw_status = doc.get("status")
        status: Literal["blank", "empty_fat", "empty_exfat", "not_blank"]
        if raw_status == "blank":
            status = "blank"
        elif raw_status == "empty_fat":
            status = "empty_fat"
        elif raw_status == "empty_exfat":
            status = "empty_exfat"
        else:
            status = "not_blank"
        pk = doc.get("partition_kind")
        poff = doc.get("partition_offset_bytes")
        psize = doc.get("partition_size_bytes")
        return cls(
            status=status,
            reason=str(doc.get("reason", "")),
            partition_kind=str(pk) if isinstance(pk, str) else None,
            partition_offset_bytes=(
                int(poff) if isinstance(poff, int) and not isinstance(poff, bool) else None
            ),
            partition_size_bytes=(
                int(psize) if isinstance(psize, int) and not isinstance(psize, bool) else None
            ),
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


def read_disk_by_path_map(
    *,
    by_path_dir: Path = DEFAULT_BY_PATH_DIR,
) -> dict[str, str]:
    """Map resolved whole-disk device paths to stable ``/dev/disk/by-path`` names (R1).

    Skips partition entries (``-partN``) and preserves the full SCSI logical unit
    suffix (e.g. ``...-scsi-0:0:0:1``) for multi-slot card readers.
    """
    if not by_path_dir.is_dir():
        return {}
    mapping: dict[str, str] = {}
    try:
        entries = sorted(by_path_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    for entry in entries:
        name = entry.name
        if "-part" in name:
            continue
        try:
            target = os.path.realpath(str(entry))
        except OSError:
            continue
        mapping.setdefault(target, name)
    return mapping


def resolve_disk_by_path(
    disk: DiskInfo,
    *,
    by_path_dir: Path = DEFAULT_BY_PATH_DIR,
) -> str | None:
    """Return ``disk.by_path`` if set, else resolve it from *by_path_dir* (R1)."""
    if disk.by_path:
        return disk.by_path
    mapping = read_disk_by_path_map(by_path_dir=by_path_dir)
    return mapping.get(disk.real_path) or mapping.get(disk.path)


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
    by_path_map: Mapping[str, str] | None = None,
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
        by_path = (
            (by_path_map.get(real_path) or by_path_map.get(path))
            if by_path_map is not None and disk_type == "disk"
            else None
        )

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
                by_path=by_path,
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
        by_path_map=read_disk_by_path_map(),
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
                    by_path=disk.by_path,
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
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> list[DiskInfo]:
    """Poll *facts_reader* until newly inserted disk(s) appear and stabilize; return latest poll."""
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=timeout_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )
    seen_names: list[str] = []
    seen_disks: list[DiskInfo] = []
    stable_since = budget.start

    while not budget.expired():
        if budget.should_stop():
            return seen_disks
        try:
            polled_disks = facts_reader()
        except DiskError:
            budget.record_poll("wait_for_new_disk")
            budget.sleep_and_track(sleep_fn, poll_interval_s)
            continue
        current = find_new_disks(before, polled_disks)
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
        budget.record_poll("wait_for_new_disk")
        budget.sleep_and_track(sleep_fn, poll_interval_s)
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


def _bytes_all_blank(buf: bytes) -> bool:
    """Return True iff every byte in *buf* is ``0x00`` or every byte is ``0xFF``."""
    if not buf:
        return True
    return all(b == 0 for b in buf) or all(b == 0xFF for b in buf)


def _check_exfat_empty_root(
    fd: int,
    part_offset: int,
    part_size: int,
) -> BlankMediumProbe:
    """Verify an exFAT volume's root directory contains no user files or directories (D3)."""
    try:
        vbr = os.pread(fd, table.SECTOR_SIZE, part_offset)
    except OSError as exc:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"cannot read exFAT boot sector ({exc.strerror or exc})",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    if len(vbr) < table.SECTOR_SIZE or vbr[3:11] != b"EXFAT   " or vbr[510:512] != b"\x55\xaa":
        return BlankMediumProbe(
            status="not_blank",
            reason="invalid exFAT volume boot record",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )

    fat_offset_sec = struct.unpack_from("<I", vbr, 80)[0]
    fat_length_sec = struct.unpack_from("<I", vbr, 84)[0]
    heap_offset_sec = struct.unpack_from("<I", vbr, 88)[0]
    cluster_count = struct.unpack_from("<I", vbr, 92)[0]
    root_cluster = struct.unpack_from("<I", vbr, 96)[0]
    bps_shift = vbr[108]
    spc_shift = vbr[109]
    num_fats = vbr[110]

    if not (9 <= bps_shift <= 12) or spc_shift > (25 - bps_shift) or num_fats not in {1, 2}:
        return BlankMediumProbe(
            status="not_blank",
            reason="exFAT geometry parameters are invalid or unreadable",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    bps = 1 << bps_shift
    cluster_size = bps << spc_shift
    if (
        cluster_count < 1
        or root_cluster < 2
        or root_cluster >= cluster_count + 2
        or fat_offset_sec == 0
        or fat_length_sec == 0
        or heap_offset_sec < fat_offset_sec + fat_length_sec * num_fats
        or heap_offset_sec * bps >= part_size
    ):
        return BlankMediumProbe(
            status="not_blank",
            reason="exFAT layout bounds are invalid or unreadable",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )

    fat_byte_off = part_offset + fat_offset_sec * bps
    heap_byte_off = part_offset + heap_offset_sec * bps
    visited: set[int] = set()
    cur_cluster = root_cluster
    saw_bitmap = False
    saw_upcase = False
    read_chunk_bytes = 64 * 1024
    max_root_clusters = 1024

    while len(visited) < max_root_clusters:
        if cur_cluster in visited or cur_cluster < 2 or cur_cluster >= cluster_count + 2:
            return BlankMediumProbe(
                status="not_blank",
                reason="exFAT root directory cluster chain is corrupt or unreadable",
                partition_kind="exfat",
                partition_offset_bytes=part_offset,
                partition_size_bytes=part_size,
            )
        visited.add(cur_cluster)
        cl_off = heap_byte_off + (cur_cluster - 2) * cluster_size
        if cl_off + cluster_size > part_offset + part_size:
            return BlankMediumProbe(
                status="not_blank",
                reason="exFAT root directory cluster extends past partition end",
                partition_kind="exfat",
                partition_offset_bytes=part_offset,
                partition_size_bytes=part_size,
            )

        end_of_dir = False
        pos = 0
        while pos < cluster_size:
            step = min(read_chunk_bytes, cluster_size - pos)
            try:
                chunk = os.pread(fd, step, cl_off + pos)
            except OSError as exc:
                return BlankMediumProbe(
                    status="not_blank",
                    reason=f"cannot read exFAT root directory ({exc.strerror or exc})",
                    partition_kind="exfat",
                    partition_offset_bytes=part_offset,
                    partition_size_bytes=part_size,
                )
            if len(chunk) != step:
                return BlankMediumProbe(
                    status="not_blank",
                    reason="short read while inspecting exFAT root directory",
                    partition_kind="exfat",
                    partition_offset_bytes=part_offset,
                    partition_size_bytes=part_size,
                )
            for off in range(0, len(chunk), 32):
                etype = chunk[off]
                if etype == 0x00:
                    end_of_dir = True
                    break
                if (etype & 0x80) == 0:
                    # Deleted/unused entry (or empty volume label 0x03).
                    continue
                if etype == 0x81:
                    saw_bitmap = True
                elif etype == 0x82:
                    saw_upcase = True
                elif etype in {0x83, 0xA0}:
                    # Volume label or volume GUID metadata entry.
                    continue
                elif etype == 0x85:
                    return BlankMediumProbe(
                        status="not_blank",
                        reason="exFAT partition holds files or directories",
                        partition_kind="exfat",
                        partition_offset_bytes=part_offset,
                        partition_size_bytes=part_size,
                    )
                else:
                    return BlankMediumProbe(
                        status="not_blank",
                        reason=f"exFAT partition contains unexpected active entry 0x{etype:02x}",
                        partition_kind="exfat",
                        partition_offset_bytes=part_offset,
                        partition_size_bytes=part_size,
                    )
            if end_of_dir:
                break
            pos += step

        if end_of_dir:
            break

        fat_entry_off = fat_byte_off + cur_cluster * 4
        if fat_entry_off + 4 > fat_byte_off + fat_length_sec * bps:
            return BlankMediumProbe(
                status="not_blank",
                reason="exFAT FAT lookup out of bounds",
                partition_kind="exfat",
                partition_offset_bytes=part_offset,
                partition_size_bytes=part_size,
            )
        try:
            raw_next = os.pread(fd, 4, fat_entry_off)
        except OSError as exc:
            return BlankMediumProbe(
                status="not_blank",
                reason=f"cannot read exFAT FAT table ({exc.strerror or exc})",
                partition_kind="exfat",
                partition_offset_bytes=part_offset,
                partition_size_bytes=part_size,
            )
        if len(raw_next) != 4:
            return BlankMediumProbe(
                status="not_blank",
                reason="short read in exFAT FAT table",
                partition_kind="exfat",
                partition_offset_bytes=part_offset,
                partition_size_bytes=part_size,
            )
        next_cluster = struct.unpack("<I", raw_next)[0]
        if next_cluster >= 0xFFFFFFF8:
            break
        cur_cluster = next_cluster
    else:
        return BlankMediumProbe(
            status="not_blank",
            reason="exFAT root directory exceeds safe scan limit",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )

    if not (saw_bitmap and saw_upcase):
        return BlankMediumProbe(
            status="not_blank",
            reason="exFAT root directory is missing required allocation bitmap or up-case table",
            partition_kind="exfat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    return BlankMediumProbe(
        status="empty_exfat",
        reason="factory-formatted empty exFAT partition",
        partition_kind="exfat",
        partition_offset_bytes=part_offset,
        partition_size_bytes=part_size,
    )


def _check_single_fat_or_exfat_partition(
    fd: int,
    disk_path: Path,
    *,
    part_offset: int,
    part_size: int,
    redactor: SecretRedactor | None = None,
) -> BlankMediumProbe:
    """Verify one partition at *part_offset* is readable FAT or exFAT with zero files (D3)."""
    try:
        vbr = os.pread(fd, table.SECTOR_SIZE, part_offset)
    except OSError as exc:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"cannot read partition boot sector ({exc.strerror or exc})",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    if len(vbr) < table.SECTOR_SIZE or vbr[510:512] != b"\x55\xaa":
        return BlankMediumProbe(
            status="not_blank",
            reason="partition does not carry a readable FAT or exFAT boot sector",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    if vbr[3:11] == b"EXFAT   ":
        return _check_exfat_empty_root(fd, part_offset, part_size)

    # Check FAT BPB sanity and list root directory with mdir -a -b (read-only, no mount).
    bps = struct.unpack_from("<H", vbr, 11)[0]
    if bps not in {512, 1024, 2048, 4096} or vbr[13] == 0:
        return BlankMediumProbe(
            status="not_blank",
            reason="partition filesystem is not FAT or exFAT",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )

    mdir_bin = shutil.which("mdir")
    if mdir_bin is None:
        return BlankMediumProbe(
            status="not_blank",
            reason="mdir (mtools) is unavailable; cannot verify FAT partition is empty",
            partition_kind="fat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    target = filesystems.mcopy_target(disk_path, offset_bytes=part_offset)
    try:
        proc = run_clean_subprocess(
            [mdir_bin, "-a", "-b", "-i", target, "::/"],
            redactor=redactor,
            timeout=30.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"FAT filesystem cannot be read ({exc})",
            partition_kind="fat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    stdout_lines = [
        ln.strip()
        for ln in proc.stdout.decode("utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    if proc.returncode != 0 or stderr_text:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"FAT filesystem cannot be read ({stderr_text or f'exit {proc.returncode}'})",
            partition_kind="fat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    if stdout_lines:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"FAT partition holds files ({stdout_lines[0]})",
            partition_kind="fat",
            partition_offset_bytes=part_offset,
            partition_size_bytes=part_size,
        )
    return BlankMediumProbe(
        status="empty_fat",
        reason="factory-formatted empty FAT partition",
        partition_kind="fat",
        partition_offset_bytes=part_offset,
        partition_size_bytes=part_size,
    )


def probe_blank_or_factory_formatted(
    disk_path: Path,
    disk: DiskInfo,
    station_probe: ExistingStationProbe,
    *,
    redactor: SecretRedactor | None = None,
) -> BlankMediumProbe:
    """Classify *disk_path* under mass1 D3 without mounting (fail closed on any read error).

    Eligible only when the medium has no partition table and no leftover
    filesystem/BOOTSEL data, OR has exactly one FAT or exFAT partition whose
    root directory holds no files.
    """
    if station_probe.unreadable_io_error:
        return BlankMediumProbe(
            status="not_blank",
            reason=station_probe.probe_error or "medium cannot be read",
        )
    if station_probe.has_six_labels:
        sid_note = f" (station-id={station_probe.station_id})" if station_probe.station_id else ""
        return BlankMediumProbe(
            status="not_blank",
            reason=f"existing Silvasonic station medium{sid_note}",
        )
    if len(disk.children) > 1:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"multiple partitions present ({len(disk.children)})",
        )
    if len(disk.children) == 1:
        child = disk.children[0]
        if child.children:
            return BlankMediumProbe(
                status="not_blank",
                reason="partition has nested volume holders",
            )
        child_fs = child.fstype.strip().lower()
        if child_fs and child_fs not in {"vfat", "fat", "fat16", "fat32", "exfat"}:
            return BlankMediumProbe(
                status="not_blank",
                reason=f"partition filesystem is {child_fs}, not FAT or exFAT",
            )

    sector_size = disk.logical_sector_size
    if (
        sector_size != table.SECTOR_SIZE
        or disk.size_bytes < table.BOOTSEL_START_BYTES + sector_size
    ):
        return BlankMediumProbe(
            status="not_blank",
            reason="unsupported sector size or disk smaller than minimum inspection bounds",
        )

    try:
        fd = os.open(str(disk_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        return BlankMediumProbe(
            status="not_blank",
            reason=f"cannot open medium to verify blankness ({exc.strerror or exc})",
        )
    try:
        try:
            sector0 = os.pread(fd, sector_size, 0)
            lba1 = os.pread(fd, sector_size, sector_size)
            ext4_sb = os.pread(fd, 1024, 1024)
            bootsel_sec = os.pread(fd, sector_size, table.BOOTSEL_START_BYTES)
            backup_lba_off = disk.size_bytes - sector_size
            backup_hdr = os.pread(fd, sector_size, backup_lba_off)
        except OSError as exc:
            return BlankMediumProbe(
                status="not_blank",
                reason=f"cannot read medium headers ({exc.strerror or exc})",
            )

        if len(sector0) < sector_size or len(lba1) < sector_size:
            return BlankMediumProbe(status="not_blank", reason="short read on medium headers")

        has_mbr_sig = sector0[510:512] == b"\x55\xaa"
        mbr_entries: list[tuple[int, int, int]] = []
        has_protective_gpt = False
        if has_mbr_sig:
            for idx in range(4):
                ent = sector0[446 + idx * 16 : 446 + (idx + 1) * 16]
                ptype = ent[4]
                start_lba, sec_count = struct.unpack_from("<II", ent, 8)
                if ptype == 0 and start_lba == 0 and sec_count == 0:
                    continue
                if ptype == table.MBR_TYPE_PROTECTIVE_GPT:
                    has_protective_gpt = True
                mbr_entries.append((ptype, start_lba, sec_count))

        # Case 1: GPT partition table (protective MBR or EFI PART header).
        if has_protective_gpt or lba1[:8] == table.GPT_SIGNATURE:
            try:
                parsed_gpt = table.parse_gpt(disk_path, sector_size=sector_size)
            except (table.TableParseError, table.InvalidLayoutError, OSError) as exc:
                return BlankMediumProbe(
                    status="not_blank",
                    reason=f"GPT partition table cannot be read ({exc})",
                )
            if len(parsed_gpt.partitions) == 0:
                return BlankMediumProbe(
                    status="not_blank",
                    reason="empty GPT partition table present (not blank or factory-formatted)",
                )
            if len(parsed_gpt.partitions) != 1:
                return BlankMediumProbe(
                    status="not_blank",
                    reason=f"GPT has {len(parsed_gpt.partitions)} partitions (expected 1)",
                )
            part = parsed_gpt.partitions[0]
            part_off = part.start_lba * sector_size
            part_size = part.size_sectors * sector_size
            if part_off <= 0 or part_size <= 0 or part_off + part_size > disk.size_bytes:
                return BlankMediumProbe(
                    status="not_blank",
                    reason="GPT partition geometry out of bounds",
                )
            return _check_single_fat_or_exfat_partition(
                fd, disk_path, part_offset=part_off, part_size=part_size, redactor=redactor
            )

        # Case 2: MBR partition table with non-empty entries.
        if has_mbr_sig and mbr_entries:
            if len(mbr_entries) != 1:
                return BlankMediumProbe(
                    status="not_blank",
                    reason=f"MBR has {len(mbr_entries)} partitions (expected 1)",
                )
            ptype, start_lba, sec_count = mbr_entries[0]
            if ptype in _MBR_EXTENDED_TYPES:
                return BlankMediumProbe(
                    status="not_blank",
                    reason="MBR contains an extended partition",
                )
            if ptype not in (_MBR_FAT_TYPES | _MBR_EXFAT_CANDIDATE_TYPES):
                return BlankMediumProbe(
                    status="not_blank",
                    reason=f"MBR partition type 0x{ptype:02x} is not FAT or exFAT",
                )
            part_off = start_lba * sector_size
            part_size = sec_count * sector_size
            if start_lba == 0 or sec_count == 0 or part_off + part_size > disk.size_bytes:
                return BlankMediumProbe(
                    status="not_blank",
                    reason="MBR partition bounds are invalid",
                )
            return _check_single_fat_or_exfat_partition(
                fd, disk_path, part_offset=part_off, part_size=part_size, redactor=redactor
            )

        # Case 3: No partition table -> must be truly blank (no raw FS, no backup GPT,
        # and no leftover BOOTSEL signature at 1 MiB from an interrupted Silvasonic write).
        if disk.children:
            return BlankMediumProbe(
                status="not_blank",
                reason="kernel reports partitions without a readable FAT/exFAT partition table",
            )
        if disk.fstype or disk.mountpoints:
            return BlankMediumProbe(
                status="not_blank",
                reason=f"unpartitioned filesystem present ({disk.fstype or 'mounted'})",
            )
        if not _bytes_all_blank(sector0):
            return BlankMediumProbe(
                status="not_blank",
                reason="sector 0 contains non-blank data without a valid FAT/exFAT partition table",
            )
        if backup_hdr[:8] == table.GPT_SIGNATURE or not _bytes_all_blank(lba1):
            return BlankMediumProbe(
                status="not_blank",
                reason="GPT metadata present on disk",
            )
        if len(ext4_sb) >= 58 and struct.unpack_from("<H", ext4_sb, 56)[0] == 0xEF53:
            return BlankMediumProbe(
                status="not_blank",
                reason="unpartitioned ext2/ext3/ext4 filesystem present",
            )
        if not _bytes_all_blank(bootsel_sec):
            return BlankMediumProbe(
                status="not_blank",
                reason=(
                    "existing data at 1 MiB (possible interrupted Silvasonic medium; "
                    "use 'provision.py write' to inspect or overwrite)"
                ),
            )
        return BlankMediumProbe(
            status="blank",
            reason="blank (no partition table)",
        )
    finally:
        os.close(fd)


def check_series_medium_eligibility(
    disk: DiskInfo,
    blank_probe: BlankMediumProbe,
    *,
    source: Literal["usb", "readers"],
) -> str | None:
    """Return ``None`` if *disk* satisfies mass1 D3 for automatic series writing, else a reason."""
    if disk.disk_type != "disk":
        return f"not a whole disk ({disk.disk_type})"
    if disk.size_bytes <= 0:
        return "no medium inserted"
    if disk.logical_sector_size != table.SECTOR_SIZE:
        return f"unsupported logical sector size ({disk.logical_sector_size} bytes)"
    if disk.has_swap():
        return "holds active swap"
    if disk.has_dm_crypt_lvm_holder():
        return "held by encrypted, LVM, device-mapper, or RAID volume"
    if disk.system_mountpoints():
        return f"has system mount(s): {', '.join(disk.system_mountpoints())}"

    if source == "readers":
        is_usb_or_mmc = disk.tran in ALLOWED_REMOVABLE_TRANSPORTS or disk.name.startswith("mmcblk")
        if not (disk.removable and is_usb_or_mmc):
            return (
                f"not a removable USB/MMC medium "
                f"(tran={disk.tran or 'unknown'}, removable={disk.removable})"
            )
    else:
        if disk.tran not in ALLOWED_REMOVABLE_TRANSPORTS and not disk.removable:
            return (
                f"not a removable or USB medium "
                f"(tran={disk.tran or 'unknown'}, removable={disk.removable})"
            )

    if disk.size_bytes < SERIES_MIN_DISK_BYTES:
        return (
            f"medium too small ({disk.size_bytes / table.GIB:.1f} GiB; "
            "series requires at least 64 GB nominal)"
        )
    if disk.size_bytes > SERIES_MAX_DISK_BYTES:
        return (
            f"medium too large ({disk.size_bytes / (1000**4):.2f} TB; series allows at most 2 TB)"
        )
    try:
        table.compute_layout(disk.size_bytes)
    except table.InvalidLayoutError as exc:
        return f"medium layout invalid ({exc})"

    if not blank_probe.is_eligible:
        return f"not blank or empty FAT/exFAT ({blank_probe.reason})"
    return None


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


def _rpiboot_output_tail(stdout: bytes | None, *, redactor: SecretRedactor | None) -> str:
    """Return the last lines ``rpiboot -v`` printed, so a stuck board names where it stopped."""
    lines = [
        line.strip()
        for line in (stdout or b"").decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if not lines:
        return ""
    tail = " | ".join(lines[-RPIBOOT_ERROR_TAIL_LINES:])
    return f" Last rpiboot output: {redactor.redact(tail) if redactor is not None else tail}"


def boot_rpiboot_usb_disk_mode(
    rpiboot_bin: str,
    gadget_dir: Path,
    *,
    serial: str | None = None,
    timeout_s: int = RPIBOOT_TIMEOUT_S,
    sudo_non_interactive: bool = False,
    redactor: SecretRedactor | None = None,
    runner: SubprocessRunner = run_clean_subprocess,
    progress_fn: Callable[[str], None] | None = None,
) -> None:
    """Put a connected Raspberry Pi 5 into USB mass-storage mode via ``rpiboot``."""
    if not gadget_dir.is_dir():
        raise RpibootError(f"rpiboot gadget directory does not exist: {gadget_dir}")
    if timeout_s <= 0:
        raise RpibootError(f"rpiboot timeout must be positive, got {timeout_s}")

    use_uninterruptible = runner is run_clean_subprocess
    effective_non_interactive = sudo_non_interactive
    foreground_sudo_validated = False
    if use_uninterruptible and not sudo_non_interactive:
        if not ensure_foreground_sudo_auth(redactor=redactor):
            raise RpibootError("sudo authentication failed; refusing to run rpiboot")
        effective_non_interactive = True
        foreground_sudo_validated = True

    sudo_prefix = ["sudo", "-n"] if effective_non_interactive else ["sudo"]
    cmd = [*sudo_prefix, "timeout", str(timeout_s), rpiboot_bin]
    if serial is not None:
        cmd.extend(["-i", serial])
    cmd.extend(["-v", "-d", str(gadget_dir)])

    def _emit_rpiboot_notice(msg: str) -> None:
        if progress_fn is not None:
            progress_fn(msg)
        else:
            import sys

            print(msg, file=sys.stderr, flush=True)

    was_interrupted = False
    try:
        if use_uninterruptible:

            def _on_ctrl_c(count: int) -> None:
                if count == 1:
                    _emit_rpiboot_notice(
                        "Interrupt received: letting the running rpiboot command finish within "
                        f"its time limit (at most {timeout_s} s) before exiting. Keep the board "
                        "connected."
                    )
                else:
                    _emit_rpiboot_notice(
                        "Second interrupt received: a running rpiboot command is never cut off; "
                        f"waiting for it to finish within its time limit (at most {timeout_s} s) "
                        "before exiting. Keep the board connected."
                    )

            proc, was_interrupted = run_uninterruptible_subprocess(
                cmd,
                redactor=redactor,
                timeout=float(timeout_s) + 15.0,
                on_interrupt=_on_ctrl_c,
            )
        else:
            proc = runner(cmd, redactor=redactor, timeout=None)
    except FileNotFoundError as exc:
        raise RpibootError(f"required tool not found for rpiboot: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RpibootTransferError(f"rpiboot timed out after {timeout_s} s") from exc

    # After Ctrl-C the operator wants to leave: never offer another try then.
    failure_type = RpibootError if was_interrupted else RpibootTransferError
    if proc.returncode == _TIMEOUT_EXIT_CODE:
        raise failure_type(
            f"rpiboot did not finish within {timeout_s} s. Either no Pi in USB boot "
            "mode was found, or it stopped while loading boot files (use a short USB-C "
            "cable directly on a host port and remove load from the Pi)."
            f"{_rpiboot_output_tail(proc.stdout, redactor=redactor)}"
        )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            err = redactor.redact(err)
        detail = f": {err}" if err else ""
        is_sudo_pw_err = (
            "a password is required" in err.lower()
            or "password is required" in err.lower()
            or "no tty present" in err.lower()
        )
        timeout_zero_hint = (
            "; sudo rejected non-interactive authentication immediately after 'sudo -v' — "
            "check whether sudoers sets timestamp_timeout=0"
            if (foreground_sudo_validated and is_sudo_pw_err)
            else ""
        )
        raise (RpibootError if is_sudo_pw_err else failure_type)(
            f"rpiboot failed with exit code {proc.returncode}{detail}{timeout_zero_hint}"
            f"{_rpiboot_output_tail(proc.stdout, redactor=redactor)}"
        )
    if was_interrupted:
        raise KeyboardInterrupt("cancelled after running rpiboot command finished")
