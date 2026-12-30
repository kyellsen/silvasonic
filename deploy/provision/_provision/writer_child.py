#!/usr/bin/env python3
"""Privileged disk-writer child process (ADR-0057 §2.4, R2-R5).

Invoked as a single root child via ``sudo`` with ONLY ``--plan <plan.json>``.
Never trusts its parent: re-reads block-device facts, re-verifies symlink
targets, model, serial, size, and every disk-safety refusal itself, opens the
device exclusively (``O_EXCL`` + ``flock``), executes steps 1 through 6 in
strict ADR-0057 §2.4 order without mounting any partition, verifies every write
by read-back, and writes the protective MBR at sector 0 strictly last.

No CLI flag or environment variable can enable sparse-file test mode; that
switch exists solely as a private Python parameter on :func:`execute_write_plan`.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# Allow direct execution ``python3 deploy/provision/_provision/writer_child.py --plan ...``
# without shadowing stdlib modules (such as ``secrets``) with this script's own directory (R9).
_SCRIPT_DIR = Path(__file__).resolve().parent


def _is_script_dir_entry(entry: str) -> bool:
    try:
        return Path(entry or ".").resolve() == _SCRIPT_DIR
    except OSError:
        return False


sys.path[:] = [entry for entry in sys.path if not _is_script_dir_entry(entry)]
_PROVISION_ROOT = _SCRIPT_DIR.parent
if str(_PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROVISION_ROOT))

from _provision import disks, ensure_repo_import_paths  # noqa: E402
from _provision.secrets import (  # noqa: E402
    SecretRedactor,
    assert_clean_subprocess_args,
    run_clean_subprocess,
)

ensure_repo_import_paths()

from silvasonic_layout import filesystems, table  # noqa: E402

#: Linux ``BLKRRPART`` ioctl number (``_IO(0x12, 95)``) to make the kernel drop old partitions.
BLKRRPART: int = 0x125F

#: Stderr progress marker emitted right before the child modifies the first byte on the medium.
CHILD_WRITE_STARTED_MARKER: str = "  [write-start] modifying medium"

#: Stderr progress marker emitted right before ``enrol`` writes ``identity/fleet.env`` (R10).
CHILD_ENROL_FLEET_ENV_STARTED_MARKER: str = "  [enrol-fleet-env] writing fleet.env"

#: Sentinel file name inside the ``0700`` staging root marking that ``fleet.env`` write began.
ENROL_FLEET_ENV_SENTINEL_NAME: str = ".enrol-fleet-env-started"

#: Streaming I/O chunk size (4 MiB; bounded per-medium buffer, mass1 R8).
_CHUNK_BYTES: int = 4 * 1024 * 1024

#: Bootloader recovery SD card geometry (mass1 R9): single 64 MiB FAT32 partition at 1 MiB.
BOOTLOADER_CARD_PART_OFFSET_BYTES: int = 1 * table.MIB
BOOTLOADER_CARD_PART_SIZE_BYTES: int = 64 * table.MIB
BOOTLOADER_CARD_MIN_DISK_BYTES: int = 66 * table.MIB
BOOTLOADER_CARD_VOLUME_LABEL: str = "PI5BOOT"
_MBR_FAT32_LBA_TYPE: int = 0x0C

#: Minimum ``data`` size used ONLY when N5 tests explicitly skip ``RULE_MIN_SIZE``.
_N5_SKIP_MIN_DATA_BYTES: int = 1 * table.GIB

_DEBUGFS_BANNER_RE: re.Pattern[str] = re.compile(r"^debugfs\s+\d+\.\d+")
_STAT_TYPE_MODE_RE: re.Pattern[str] = re.compile(r"Type:\s*(\S+)\s+Mode:\s*0?([0-7]+)")
_STAT_UID_GID_RE: re.Pattern[str] = re.compile(r"User:\s*(\d+)\s+Group:\s*(\d+)")

StepHook = Callable[[str], None]
ProgressFn = Callable[[str], None]
BlkrrpartFn = Callable[[int, Path], None]


class WriterChildError(RuntimeError):
    """Base error raised by the privileged disk-writer child."""


class PartitionRereadError(WriterChildError):
    """Raised when ``BLKRRPART`` fails or the kernel still reports old partitions (R5)."""


class ReadbackError(WriterChildError):
    """Raised when read-back verification disagrees with what was supposed to be written (R4)."""


class PreWriteInterruptError(KeyboardInterrupt):
    """Raised on Ctrl-C before the first byte of the medium has been modified (R1, F4)."""


class PostWriteInterruptError(KeyboardInterrupt):
    """Raised on Ctrl-C AFTER the medium is finished and verified by read-back (Review 4 L3)."""


@dataclass(frozen=True)
class PlanManifestEntry:
    """Serialized numeric ownership and mode entry for one ``data/`` path."""

    rel_path: str
    kind: Literal["dir", "file"]
    uid: int
    gid: int
    mode: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "rel_path": self.rel_path,
            "kind": self.kind,
            "uid": self.uid,
            "gid": self.gid,
            "mode": f"{self.mode:04o}",
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> PlanManifestEntry:
        """Validate and deserialize a :class:`PlanManifestEntry`."""
        rel = doc.get("rel_path")
        kind = doc.get("kind")
        uid = doc.get("uid")
        gid = doc.get("gid")
        mode_raw = doc.get("mode")
        if not isinstance(rel, str):
            raise WriterChildError(f"invalid manifest entry rel_path: {rel!r}")
        if kind not in {"dir", "file"}:
            raise WriterChildError(f"invalid manifest entry kind: {kind!r}")
        if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
            raise WriterChildError(f"invalid manifest entry uid: {uid!r}")
        if isinstance(gid, bool) or not isinstance(gid, int) or gid < 0:
            raise WriterChildError(f"invalid manifest entry gid: {gid!r}")
        if isinstance(mode_raw, str):
            mode = int(mode_raw, 8)
        elif isinstance(mode_raw, int) and not isinstance(mode_raw, bool):
            mode = mode_raw
        else:
            raise WriterChildError(f"invalid manifest entry mode: {mode_raw!r}")
        kind_lit: Literal["dir", "file"] = "dir" if kind == "dir" else "file"
        return cls(rel_path=rel, kind=kind_lit, uid=uid, gid=gid, mode=mode)


@dataclass(frozen=True)
class PlanModelFile:
    """Verified on-disk model file written directly into ext4 by the child (mass1 M1)."""

    rel_path: str
    src_path: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "rel_path": self.rel_path,
            "src_path": self.src_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> PlanModelFile:
        """Validate and deserialize a :class:`PlanModelFile`."""
        rel = doc.get("rel_path")
        src = doc.get("src_path")
        sha = doc.get("sha256")
        sz = doc.get("size_bytes")
        if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in rel.split("/"):
            raise WriterChildError(f"invalid model_file rel_path: {rel!r}")
        if not isinstance(src, str) or not src:
            raise WriterChildError(f"invalid model_file src_path: {src!r}")
        if not isinstance(sha, str) or len(sha) != 64:
            raise WriterChildError(f"invalid model_file sha256: {sha!r}")
        if isinstance(sz, bool) or not isinstance(sz, int) or sz < 0:
            raise WriterChildError(f"invalid model_file size_bytes: {sz!r}")
        return cls(rel_path=rel, src_path=src, sha256=sha.lower(), size_bytes=sz)


@dataclass(frozen=True)
class WritePlan:
    """Non-secret execution plan passed from parent to privileged writer child."""

    device_path: str
    expected_real_path: str
    expected_model: str
    expected_serial: str
    expected_size_bytes: int
    expected_st_rdev: int
    expected_st_ino: int
    boot_img_path: str
    boot_size_bytes: int
    boot_sha256: str
    root_img_path: str
    root_size_bytes: int
    root_sha256: str
    bootsel_dir: str
    data_dir: str
    data_manifest: tuple[PlanManifestEntry, ...]
    readback_files: tuple[str, ...]
    explicit_device: bool = False
    confirmed_serial: str | None = None
    confirmed_model: str | None = None
    confirmed_size_gib: str | None = None
    wipe: bool = False
    confirmed_wipe_serial: str | None = None
    allow_resume_station_id: str | None = None
    allow_replace_station_id: str | None = None
    confirmed_replace_serial: str | None = None
    unmount_desktop_mounts: bool = False
    expected_sector_size: int = table.SECTOR_SIZE
    check_inspected_contents: bool = False
    expected_children: tuple[disks.DiskChild, ...] = ()
    expected_mountpoints: tuple[str, ...] = ()
    expected_fstype: str = ""
    expected_contents_summary: str | None = None
    expected_diskseq: int | None = None
    expected_has_six_labels: bool = False
    expected_station_id: str | None = None
    expected_has_recordings: bool = False
    require_series_blank_eligibility: bool = False
    series_source: Literal["usb", "readers"] = "readers"
    model_files: tuple[PlanModelFile, ...] = ()
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize the non-secret plan to JSON-compatible dict."""
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "device_path": self.device_path,
            "expected_real_path": self.expected_real_path,
            "expected_model": self.expected_model,
            "expected_serial": self.expected_serial,
            "expected_size_bytes": self.expected_size_bytes,
            "expected_st_rdev": self.expected_st_rdev,
            "expected_st_ino": self.expected_st_ino,
            "boot_img_path": self.boot_img_path,
            "boot_size_bytes": self.boot_size_bytes,
            "boot_sha256": self.boot_sha256,
            "root_img_path": self.root_img_path,
            "root_size_bytes": self.root_size_bytes,
            "root_sha256": self.root_sha256,
            "bootsel_dir": self.bootsel_dir,
            "data_dir": self.data_dir,
            "data_manifest": [e.to_dict() for e in self.data_manifest],
            "readback_files": list(self.readback_files),
            "explicit_device": self.explicit_device,
            "confirmed_serial": self.confirmed_serial,
            "confirmed_model": self.confirmed_model,
            "confirmed_size_gib": self.confirmed_size_gib,
            "wipe": self.wipe,
            "confirmed_wipe_serial": self.confirmed_wipe_serial,
            "allow_resume_station_id": self.allow_resume_station_id,
            "allow_replace_station_id": self.allow_replace_station_id,
            "confirmed_replace_serial": self.confirmed_replace_serial,
            "unmount_desktop_mounts": self.unmount_desktop_mounts,
            "expected_sector_size": self.expected_sector_size,
            "check_inspected_contents": self.check_inspected_contents,
            "expected_children": [c.to_dict() for c in self.expected_children],
            "expected_mountpoints": list(self.expected_mountpoints),
            "expected_fstype": self.expected_fstype,
            "expected_contents_summary": self.expected_contents_summary,
            "expected_diskseq": self.expected_diskseq,
            "expected_has_six_labels": self.expected_has_six_labels,
            "expected_station_id": self.expected_station_id,
            "expected_has_recordings": self.expected_has_recordings,
        }
        if self.require_series_blank_eligibility:
            out["require_series_blank_eligibility"] = True
            out["series_source"] = self.series_source
        if self.model_files:
            out["model_files"] = [m.to_dict() for m in self.model_files]
        return out

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> WritePlan:
        """Validate and parse a :class:`WritePlan` from JSON."""
        if doc.get("schema_version") != 1:
            raise WriterChildError(
                f"unsupported write plan schema_version: {doc.get('schema_version')!r}"
            )
        raw_manifest = doc.get("data_manifest")
        if not isinstance(raw_manifest, list):
            raise WriterChildError("write plan missing 'data_manifest' list")
        raw_rb = doc.get("readback_files")
        if not isinstance(raw_rb, list) or not all(isinstance(x, str) for x in raw_rb):
            raise WriterChildError("write plan missing 'readback_files' list of strings")

        def _req_str(key: str) -> str:
            val = doc.get(key)
            if not isinstance(val, str):
                raise WriterChildError(f"write plan field {key!r} must be a string")
            return val

        def _req_int(key: str) -> int:
            val = doc.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(f"write plan field {key!r} must be a non-negative integer")
            return val

        def _opt_str(key: str) -> str | None:
            val = doc.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise WriterChildError(f"write plan field {key!r} must be a string or null")
            return val

        def _opt_int(key: str) -> int | None:
            val = doc.get(key)
            if val is None:
                return None
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(
                    f"write plan field {key!r} must be a non-negative integer or null"
                )
            return val

        raw_children = doc.get("expected_children", ())
        if not isinstance(raw_children, (list, tuple)):
            raise WriterChildError("write plan field 'expected_children' must be a list")
        raw_mounts = doc.get("expected_mountpoints", ())
        if not isinstance(raw_mounts, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_mounts
        ):
            raise WriterChildError("write plan field 'expected_mountpoints' must be a string list")
        raw_fstype = doc.get("expected_fstype", "")
        if not isinstance(raw_fstype, str):
            raise WriterChildError("write plan field 'expected_fstype' must be a string")

        raw_models = doc.get("model_files") or []
        if not isinstance(raw_models, list):
            raise WriterChildError("write plan field 'model_files' must be a list")

        return cls(
            schema_version=1,
            device_path=_req_str("device_path"),
            expected_real_path=_req_str("expected_real_path"),
            expected_model=_req_str("expected_model"),
            expected_serial=_req_str("expected_serial"),
            expected_size_bytes=_req_int("expected_size_bytes"),
            expected_st_rdev=_req_int("expected_st_rdev"),
            expected_st_ino=_req_int("expected_st_ino"),
            boot_img_path=_req_str("boot_img_path"),
            boot_size_bytes=_req_int("boot_size_bytes"),
            boot_sha256=_req_str("boot_sha256"),
            root_img_path=_req_str("root_img_path"),
            root_size_bytes=_req_int("root_size_bytes"),
            root_sha256=_req_str("root_sha256"),
            bootsel_dir=_req_str("bootsel_dir"),
            data_dir=_req_str("data_dir"),
            data_manifest=tuple(PlanManifestEntry.from_dict(item) for item in raw_manifest),
            readback_files=tuple(raw_rb),
            explicit_device=bool(doc.get("explicit_device", False)),
            confirmed_serial=_opt_str("confirmed_serial"),
            confirmed_model=_opt_str("confirmed_model"),
            confirmed_size_gib=_opt_str("confirmed_size_gib"),
            wipe=bool(doc.get("wipe", False)),
            confirmed_wipe_serial=_opt_str("confirmed_wipe_serial"),
            allow_resume_station_id=_opt_str("allow_resume_station_id"),
            allow_replace_station_id=_opt_str("allow_replace_station_id"),
            confirmed_replace_serial=_opt_str("confirmed_replace_serial"),
            unmount_desktop_mounts=bool(doc.get("unmount_desktop_mounts", False)),
            expected_sector_size=(
                _req_int("expected_sector_size")
                if "expected_sector_size" in doc
                else table.SECTOR_SIZE
            ),
            check_inspected_contents=bool(doc.get("check_inspected_contents", False)),
            expected_children=tuple(disks.DiskChild.from_dict(c) for c in raw_children),
            expected_mountpoints=tuple(raw_mounts),
            expected_fstype=raw_fstype,
            expected_contents_summary=_opt_str("expected_contents_summary"),
            expected_diskseq=_opt_int("expected_diskseq"),
            expected_has_six_labels=bool(doc.get("expected_has_six_labels", False)),
            expected_station_id=_opt_str("expected_station_id"),
            expected_has_recordings=bool(doc.get("expected_has_recordings", False)),
            require_series_blank_eligibility=bool(
                doc.get("require_series_blank_eligibility", False)
            ),
            series_source="usb" if doc.get("series_source") == "usb" else "readers",
            model_files=tuple(PlanModelFile.from_dict(m) for m in raw_models),
        )


@dataclass(frozen=True)
class DiskInspection:
    """Read-only root inspection result returned by ``writer_child.py --inspect`` (chief_2 #1)."""

    disk: disks.DiskInfo
    all_disks: tuple[disks.DiskInfo, ...]
    station_probe: disks.ExistingStationProbe
    contents_summary: str
    blank_probe: disks.BlankMediumProbe | None = None
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to one JSON-compatible document (zero secret material)."""
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "disk": self.disk.to_dict(),
            "all_disks": [d.to_dict() for d in self.all_disks],
            "station_probe": self.station_probe.to_dict(),
            "contents_summary": self.contents_summary,
        }
        if self.blank_probe is not None:
            out["blank_probe"] = self.blank_probe.to_dict()
        return out

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> DiskInspection:
        """Validate and deserialize a :class:`DiskInspection`."""
        if doc.get("schema_version") != 1:
            raise WriterChildError(
                f"unsupported inspection schema_version: {doc.get('schema_version')!r}"
            )
        raw_disk = doc.get("disk")
        raw_all = doc.get("all_disks")
        raw_probe = doc.get("station_probe")
        contents = doc.get("contents_summary")
        if (
            not isinstance(raw_disk, Mapping)
            or not isinstance(raw_all, list)
            or not isinstance(raw_probe, Mapping)
            or not isinstance(contents, str)
        ):
            raise WriterChildError("malformed disk inspection JSON document")
        raw_blank = doc.get("blank_probe")
        blank_probe = (
            disks.BlankMediumProbe.from_dict(raw_blank) if isinstance(raw_blank, Mapping) else None
        )
        return cls(
            schema_version=1,
            disk=disks.DiskInfo.from_dict(raw_disk),
            all_disks=tuple(disks.DiskInfo.from_dict(item) for item in raw_all),
            station_probe=disks.ExistingStationProbe.from_dict(raw_probe),
            contents_summary=contents,
            blank_probe=blank_probe,
        )


def inspect_target_disk(
    device_path: Path,
    *,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    redactor: SecretRedactor | None = None,
    _allow_sparse_file_for_tests: bool = False,
) -> DiskInspection:
    """Read-only inspection of *device_path* (opens read-only, writes nothing, chief_2 #1)."""
    all_disks = facts_reader()
    disk = disks.resolve_device_disk(
        device_path,
        all_disks,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
    )
    if not disk.is_block_device and not (_allow_sparse_file_for_tests and disk.is_regular_file):
        raise disks.DiskRefusalError(
            disks.RULE_NODE_TYPE,
            f"{disk.path} is not a block device; refusing to inspect",
        )
    if disk.disk_type == "disk":
        station_probe = disks.probe_existing_station_data(Path(disk.real_path), redactor=redactor)
        contents_summary = disks.summarize_disk_contents(disk, station_probe)
        blank_probe: disks.BlankMediumProbe | None = disks.probe_blank_or_factory_formatted(
            Path(disk.real_path), disk, station_probe, redactor=redactor
        )
    else:
        station_probe = disks.ExistingStationProbe(has_six_labels=False)
        contents_summary = f"non-disk node ({disk.disk_type})"
        blank_probe = None
    return DiskInspection(
        disk=disk,
        all_disks=tuple(all_disks),
        station_probe=station_probe,
        contents_summary=contents_summary,
        blank_probe=blank_probe,
    )


@dataclass(frozen=True)
class StepTiming:
    """Recorded bytes and elapsed time for one write step."""

    step: str
    bytes_transferred: int
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "step": self.step,
            "bytes_transferred": self.bytes_transferred,
            "seconds": round(self.seconds, 4),
        }


@dataclass(frozen=True)
class WriteResult:
    """Non-secret result emitted by the privileged writer child."""

    gpt_guid: str
    total_bytes: int
    total_seconds: float
    steps: tuple[StepTiming, ...]
    images_seconds: float | None = None
    images_bytes: int | None = None
    readback_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        out: dict[str, Any] = {
            "gpt_guid": self.gpt_guid,
            "total_bytes": self.total_bytes,
            "total_seconds": round(self.total_seconds, 4),
            "steps": [s.to_dict() for s in self.steps],
        }
        if self.images_seconds is not None:
            out["images_seconds"] = round(self.images_seconds, 4)
        if self.images_bytes is not None:
            out["images_bytes"] = self.images_bytes
        if self.readback_seconds is not None:
            out["readback_seconds"] = round(self.readback_seconds, 4)
        return out


def _save_json_plan_file(payload_dict: Mapping[str, Any], path: Path) -> None:
    """Write a non-secret JSON plan with mode ``0600`` and ``O_NOFOLLOW``."""
    payload = (json.dumps(dict(payload_dict), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_json_plan_file(path: Path, *, label: str) -> dict[str, Any]:
    """Load a JSON plan object from *path*, refusing symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WriterChildError(f"refusing symlink or non-regular {label}: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WriterChildError(f"cannot read {label} {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise WriterChildError(f"{label} must be a JSON object")
    return doc


def save_write_plan(plan: WritePlan, path: Path) -> None:
    """Write a non-secret :class:`WritePlan` with mode ``0600`` and ``O_NOFOLLOW``."""
    _save_json_plan_file(plan.to_dict(), path)


def load_write_plan(path: Path) -> WritePlan:
    """Load and validate a :class:`WritePlan` from *path*, refusing symlinks."""
    return WritePlan.from_dict(_load_json_plan_file(path, label="write plan"))


@dataclass(frozen=True)
class EnrolPlan:
    """Non-secret execution plan for ``provision.py enrol`` in the privileged root child (R8)."""

    device_path: str
    expected_real_path: str
    expected_model: str
    expected_serial: str
    expected_size_bytes: int
    expected_st_rdev: int
    expected_st_ino: int
    expected_station_id: str
    fleet_env_path: str
    fleet_token_path: str
    expected_silvasonic_gid: int | None
    explicit_device: bool = False
    confirmed_serial: str | None = None
    confirmed_model: str | None = None
    confirmed_size_gib: str | None = None
    unmount_desktop_mounts: bool = False
    expected_sector_size: int = table.SECTOR_SIZE
    check_inspected_contents: bool = True
    expected_children: tuple[disks.DiskChild, ...] = ()
    expected_mountpoints: tuple[str, ...] = ()
    expected_fstype: str = ""
    expected_contents_summary: str | None = None
    expected_diskseq: int | None = None
    expected_has_six_labels: bool = True
    expected_has_recordings: bool = False
    allow_existing_fleet_env: bool = False
    expected_gpt_guid: str | None = None
    wipe: bool = False
    confirmed_wipe_serial: str | None = None
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "schema_version": self.schema_version,
            "device_path": self.device_path,
            "expected_real_path": self.expected_real_path,
            "expected_model": self.expected_model,
            "expected_serial": self.expected_serial,
            "expected_size_bytes": self.expected_size_bytes,
            "expected_st_rdev": self.expected_st_rdev,
            "expected_st_ino": self.expected_st_ino,
            "expected_station_id": self.expected_station_id,
            "fleet_env_path": self.fleet_env_path,
            "fleet_token_path": self.fleet_token_path,
            "expected_silvasonic_gid": self.expected_silvasonic_gid,
            "explicit_device": self.explicit_device,
            "confirmed_serial": self.confirmed_serial,
            "confirmed_model": self.confirmed_model,
            "confirmed_size_gib": self.confirmed_size_gib,
            "unmount_desktop_mounts": self.unmount_desktop_mounts,
            "expected_sector_size": self.expected_sector_size,
            "check_inspected_contents": self.check_inspected_contents,
            "expected_children": [c.to_dict() for c in self.expected_children],
            "expected_mountpoints": list(self.expected_mountpoints),
            "expected_fstype": self.expected_fstype,
            "expected_contents_summary": self.expected_contents_summary,
            "expected_diskseq": self.expected_diskseq,
            "expected_has_six_labels": self.expected_has_six_labels,
            "expected_has_recordings": self.expected_has_recordings,
            "allow_existing_fleet_env": self.allow_existing_fleet_env,
            "expected_gpt_guid": self.expected_gpt_guid,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> EnrolPlan:
        """Validate and parse an :class:`EnrolPlan` from JSON."""
        if doc.get("schema_version") != 1:
            raise WriterChildError(
                f"unsupported enrol plan schema_version: {doc.get('schema_version')!r}"
            )

        def _req_str(key: str) -> str:
            val = doc.get(key)
            if not isinstance(val, str):
                raise WriterChildError(f"enrol plan field {key!r} must be a string")
            return val

        def _req_int(key: str) -> int:
            val = doc.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(f"enrol plan field {key!r} must be a non-negative integer")
            return val

        def _opt_str(key: str) -> str | None:
            val = doc.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise WriterChildError(f"enrol plan field {key!r} must be a string or null")
            return val

        def _opt_int(key: str) -> int | None:
            val = doc.get(key)
            if val is None:
                return None
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(
                    f"enrol plan field {key!r} must be a non-negative integer or null"
                )
            return val

        raw_children = doc.get("expected_children", ())
        if not isinstance(raw_children, (list, tuple)):
            raise WriterChildError("enrol plan field 'expected_children' must be a list")
        raw_mounts = doc.get("expected_mountpoints", ())
        if not isinstance(raw_mounts, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_mounts
        ):
            raise WriterChildError("enrol plan field 'expected_mountpoints' must be a string list")
        raw_fstype = doc.get("expected_fstype", "")
        if not isinstance(raw_fstype, str):
            raise WriterChildError("enrol plan field 'expected_fstype' must be a string")

        return cls(
            schema_version=1,
            device_path=_req_str("device_path"),
            expected_real_path=_req_str("expected_real_path"),
            expected_model=_req_str("expected_model"),
            expected_serial=_req_str("expected_serial"),
            expected_size_bytes=_req_int("expected_size_bytes"),
            expected_st_rdev=_req_int("expected_st_rdev"),
            expected_st_ino=_req_int("expected_st_ino"),
            expected_station_id=_req_str("expected_station_id"),
            fleet_env_path=_req_str("fleet_env_path"),
            fleet_token_path=_req_str("fleet_token_path"),
            expected_silvasonic_gid=_opt_int("expected_silvasonic_gid"),
            explicit_device=bool(doc.get("explicit_device", False)),
            confirmed_serial=_opt_str("confirmed_serial"),
            confirmed_model=_opt_str("confirmed_model"),
            confirmed_size_gib=_opt_str("confirmed_size_gib"),
            unmount_desktop_mounts=bool(doc.get("unmount_desktop_mounts", False)),
            expected_sector_size=(
                _req_int("expected_sector_size")
                if "expected_sector_size" in doc
                else table.SECTOR_SIZE
            ),
            check_inspected_contents=bool(doc.get("check_inspected_contents", True)),
            expected_children=tuple(disks.DiskChild.from_dict(c) for c in raw_children),
            expected_mountpoints=tuple(raw_mounts),
            expected_fstype=raw_fstype,
            expected_contents_summary=_opt_str("expected_contents_summary"),
            expected_diskseq=_opt_int("expected_diskseq"),
            expected_has_six_labels=bool(doc.get("expected_has_six_labels", True)),
            expected_has_recordings=bool(doc.get("expected_has_recordings", False)),
            allow_existing_fleet_env=bool(doc.get("allow_existing_fleet_env", False)),
            expected_gpt_guid=_opt_str("expected_gpt_guid"),
        )


@dataclass(frozen=True)
class EnrolResult:
    """Non-secret result emitted by the privileged child after ``enrol`` read-back."""

    gpt_guid: str
    data_offset_bytes: int
    silvasonic_gid: int
    total_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "gpt_guid": self.gpt_guid,
            "data_offset_bytes": self.data_offset_bytes,
            "silvasonic_gid": self.silvasonic_gid,
            "total_seconds": round(self.total_seconds, 4),
        }


def save_enrol_plan(plan: EnrolPlan, path: Path) -> None:
    """Write a non-secret :class:`EnrolPlan` with mode ``0600`` and ``O_NOFOLLOW``."""
    _save_json_plan_file(plan.to_dict(), path)


def load_enrol_plan(path: Path) -> EnrolPlan:
    """Load and validate an :class:`EnrolPlan` from *path*, refusing symlinks."""
    return EnrolPlan.from_dict(_load_json_plan_file(path, label="enrol plan"))


def _format_step_line(step: str, nbytes: int, elapsed_s: float) -> str:
    mib = nbytes / (1024 * 1024)
    rate_mibs = mib / max(elapsed_s, 1e-6)
    return f"  [{step}] {mib:.2f} MiB in {elapsed_s:.2f} s ({rate_mibs:.1f} MiB/s)"


def _format_total_line(total_bytes: int, total_s: float) -> str:
    mib = total_bytes / (1024 * 1024)
    rate_mibs = mib / max(total_s, 1e-6)
    return f"Total: {mib:.2f} MiB in {total_s:.2f} s ({rate_mibs:.1f} MiB/s)"


def is_sparse_target_zero(fd: int, offset: int, size: int) -> bool:
    """Return True ONLY when *fd* is a regular file whose ``[offset, offset+size)`` is all holes.

    On a block device (SD card or NVMe SSD) or a file with allocated data blocks in the
    target range, we cannot guarantee that skipped blocks read as zeros, so this returns
    ``False`` and the caller writes every byte (chief_1 Speed).
    """
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        return False
    if not hasattr(os, "SEEK_DATA"):
        return False
    try:
        next_data = os.lseek(fd, offset, os.SEEK_DATA)
    except OSError as exc:
        return exc.errno == errno.ENXIO
    return next_data >= offset + size


def _pwrite_all(fd: int, data: bytes | memoryview, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)


def write_image_to_fd(
    src_path: Path,
    dst_fd: int,
    dst_offset: int,
    expected_size: int,
    *,
    allow_sparse_skip: bool = True,
) -> int:
    """Stream *src_path* to *dst_fd* at *dst_offset* and fsync.

    Skips all-zero chunks ONLY when *allow_sparse_skip* is True AND
    :func:`is_sparse_target_zero` proves the target range reads as zeros.
    """
    target_zero = allow_sparse_skip and is_sparse_target_zero(dst_fd, dst_offset, expected_size)
    zero_buf = (b"\x00" * _CHUNK_BYTES) if target_zero else b""
    copied = 0
    with src_path.open("rb") as src_fh:
        while copied < expected_size:
            to_read = min(_CHUNK_BYTES, expected_size - copied)
            chunk = src_fh.read(to_read)
            if not chunk:
                raise WriterChildError(
                    f"source image {src_path.name} shorter than expected {expected_size} bytes"
                )
            skip = target_zero and (
                chunk == zero_buf[: len(chunk)] if len(chunk) <= len(zero_buf) else not any(chunk)
            )
            if not skip:
                _pwrite_all(dst_fd, chunk, dst_offset + copied)
            copied += len(chunk)
    os.fsync(dst_fd)
    return copied


def _drop_page_cache(fd: int, offset: int, size: int) -> None:
    """Flush dirty pages and drop page cache over ``[offset, offset+size)`` before read-back."""
    os.fsync(fd)
    if hasattr(os, "posix_fadvise") and size > 0:
        with contextlib.suppress(OSError):
            os.posix_fadvise(fd, offset, size, os.POSIX_FADV_DONTNEED)


def hash_fd_range(fd: int, offset: int, size: int) -> str:
    """Flush and drop page cache for ``[offset, offset+size)`` and return lowercase SHA-256."""
    _drop_page_cache(fd, offset, size)
    digest = hashlib.sha256()
    remaining = size
    pos = offset
    while remaining > 0:
        chunk = os.pread(fd, min(_CHUNK_BYTES, remaining), pos)
        if not chunk:
            raise ReadbackError(
                f"short read at offset {pos}: expected {remaining} more bytes from target"
            )
        digest.update(chunk)
        pos += len(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _default_blkrrpart(fd: int, target_path: Path) -> None:
    try:
        fcntl.ioctl(fd, BLKRRPART)
    except OSError as exc:
        raise PartitionRereadError(
            f"failed to re-read partition table (BLKRRPART) on {target_path}: "
            f"{exc.strerror or exc}; kernel may still list old partitions"
        ) from exc


def _run_tool(
    cmd: Sequence[str],
    *,
    redactor: SecretRedactor | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[bytes]:
    if not cmd:
        raise WriterChildError("empty tool command")
    resolved = shutil.which(cmd[0]) if not os.path.isabs(cmd[0]) else cmd[0]
    if resolved is None:
        raise WriterChildError(f"required workstation tool not found on PATH: {cmd[0]!r}")
    return run_clean_subprocess([resolved, *cmd[1:]], redactor=redactor, timeout=timeout)


def _assert_safe_debugfs_path(path_str: str) -> str:
    if any(ch in path_str for ch in ('"', "\n", "\r", "\x00")):
        raise WriterChildError(f"unsafe character in debugfs path: {path_str!r}")
    return path_str


def _run_debugfs_script(
    ext4_target: str,
    commands: Sequence[str],
    *,
    write: bool,
    work_dir: Path,
    redactor: SecretRedactor | None = None,
) -> tuple[str, list[str]]:
    """Run a batch of ``debugfs`` commands from a ``0600`` temp file; return stdout + errors."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=work_dir,
        prefix=".dbg-",
        suffix=".cmd",
        delete=False,
    ) as tf:
        cmd_path = Path(tf.name)
        os.chmod(cmd_path, 0o600)
        tf.write("\n".join(commands) + "\n")
    try:
        argv = ["debugfs"]
        if write:
            argv.append("-w")
        argv.extend(["-f", str(cmd_path), ext4_target])
        proc = _run_tool(argv, redactor=redactor)
        stderr_lines = [
            line.strip()
            for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
            if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
        ]
        if proc.returncode != 0:
            raise WriterChildError(
                f"debugfs exited with status {proc.returncode}: {'; '.join(stderr_lines)}"
            )
        return proc.stdout.decode("utf-8", errors="replace"), stderr_lines
    finally:
        with contextlib.suppress(OSError):
            cmd_path.unlink(missing_ok=True)


def _debugfs_cat_bytes(
    ext4_target: str,
    inner_path: str,
    *,
    redactor: SecretRedactor | None = None,
) -> bytes:
    safe_path = _assert_safe_debugfs_path(inner_path)
    proc = _run_tool(["debugfs", "-R", f'cat "{safe_path}"', ext4_target], redactor=redactor)
    stderr_lines = [
        line.strip()
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
    ]
    if proc.returncode != 0 or stderr_lines:
        raise ReadbackError(
            f"debugfs read-back failed for {inner_path}: "
            f"{'; '.join(stderr_lines) or f'exit {proc.returncode}'}"
        )
    return proc.stdout


def _debugfs_hash_file(
    ext4_target: str,
    inner_path: str,
    *,
    redactor: SecretRedactor | None = None,
    timeout_s: float = 300.0,
) -> tuple[int, str]:
    """Stream ``debugfs -R 'cat ...'`` in 1 MiB chunks and return ``(size_bytes, sha256)`` (M-B)."""
    safe_path = _assert_safe_debugfs_path(inner_path)
    argv = ["debugfs", "-R", f'cat "{safe_path}"', ext4_target]
    clean_env = assert_clean_subprocess_args(argv, redactor=redactor)
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_env,
    ) as popen:
        out_stream = popen.stdout
        err_stream = popen.stderr
        assert out_stream is not None and err_stream is not None
        stderr_chunks: list[bytes] = []

        def _drain_err() -> None:
            stderr_chunks.append(err_stream.read())

        err_thread = threading.Thread(target=_drain_err, daemon=True)
        err_thread.start()
        digest = hashlib.sha256()
        total_len = 0
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                if time.monotonic() > deadline:
                    with contextlib.suppress(OSError):
                        popen.kill()
                    raise ReadbackError(
                        f"debugfs streamed read-back timed out after {timeout_s:.0f}s "
                        f"for {inner_path}"
                    )
                chunk = out_stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                total_len += len(chunk)
            remaining = max(1.0, deadline - time.monotonic())
            returncode = popen.wait(timeout=remaining)
            err_thread.join(timeout=5.0)
        except subprocess.TimeoutExpired as exc:
            with contextlib.suppress(OSError):
                popen.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                popen.wait(timeout=2.0)
            raise ReadbackError(
                f"debugfs streamed read-back timed out after {timeout_s:.0f}s for {inner_path}"
            ) from exc
        finally:
            if popen.poll() is None:
                with contextlib.suppress(OSError):
                    popen.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    popen.wait(timeout=2.0)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if redactor is not None:
            stderr_text = redactor.redact(stderr_text)
        stderr_lines = [
            line.strip()
            for line in stderr_text.splitlines()
            if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
        ]
        if returncode != 0 or stderr_lines:
            raise ReadbackError(
                f"debugfs read-back failed for {inner_path}: "
                f"{'; '.join(stderr_lines) or f'exit {returncode}'}"
            )
        return total_len, digest.hexdigest()


def _parse_debugfs_stat_blocks(
    stdout: str, expected_paths: Sequence[str]
) -> dict[str, tuple[str, int, int, int]]:
    """Parse batched ``stat "<path>"`` output into ``{path: (type, uid, gid, perm_mode)}``."""
    results: dict[str, tuple[str, int, int, int]] = {}
    current_path: str | None = None
    cur_type: str | None = None
    cur_mode: int | None = None
    cur_uid: int | None = None
    cur_gid: int | None = None
    path_iter = iter(expected_paths)

    def _flush() -> None:
        nonlocal current_path, cur_type, cur_mode, cur_uid, cur_gid
        if current_path is not None and (
            cur_type is not None
            and cur_mode is not None
            and cur_uid is not None
            and cur_gid is not None
        ):
            results[current_path] = (cur_type, cur_uid, cur_gid, cur_mode)
        cur_type = None
        cur_mode = None
        cur_uid = None
        cur_gid = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("debugfs:") and "stat " in line:
            _flush()
            current_path = next(path_iter, None)
            continue
        if current_path is None:
            continue
        m_tm = _STAT_TYPE_MODE_RE.search(line)
        if m_tm is not None:
            cur_type = m_tm.group(1).lower()
            cur_mode = int(m_tm.group(2), 8)
            continue
        m_ug = _STAT_UID_GID_RE.search(line)
        if m_ug is not None:
            cur_uid = int(m_ug.group(1))
            cur_gid = int(m_ug.group(2))
            continue
    _flush()
    return results


def _verify_single_inode_stat(
    ext4_target: str,
    inner_path: str,
    *,
    expected_kind: Literal["dir", "file"],
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    work_dir: Path,
    redactor: SecretRedactor | None = None,
) -> None:
    safe_path = _assert_safe_debugfs_path(inner_path)
    stdout, stderr_lines = _run_debugfs_script(
        ext4_target,
        [f'stat "{safe_path}"'],
        write=False,
        work_dir=work_dir,
        redactor=redactor,
    )
    if stderr_lines:
        raise ReadbackError(f"debugfs stat error for {inner_path}: {'; '.join(stderr_lines)}")
    parsed = _parse_debugfs_stat_blocks(stdout, [inner_path])
    if inner_path not in parsed:
        raise ReadbackError(f"debugfs stat returned no inode record for {inner_path}")
    actual_type, actual_uid, actual_gid, actual_mode = parsed[inner_path]
    want_type = "directory" if expected_kind == "dir" else "regular"
    if (
        actual_type != want_type
        or actual_uid != expected_uid
        or actual_gid != expected_gid
        or actual_mode != expected_mode
    ):
        raise ReadbackError(
            f"read-back inode mismatch for {inner_path}: "
            f"expected ({want_type}, {expected_uid}:{expected_gid}, {expected_mode:04o}), "
            f"got ({actual_type}, {actual_uid}:{actual_gid}, {actual_mode:04o})"
        )


@contextlib.contextmanager
def _exclusive_device_handle(
    real_path: Path,
    *,
    expected_st_rdev: int,
    expected_st_ino: int,
    allow_regular_file: bool,
    defer_oexcl_on_ebusy: bool = False,
) -> Any:
    """Open *real_path* exclusively with ``O_EXCL`` + ``flock`` and verify inode/rdev."""
    try:
        lock_fd = os.open(str(real_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        rule = (
            disks.RULE_STATION_DATA
            if exc.errno == errno.EACCES
            else (disks.RULE_READ_ONLY if exc.errno == errno.EROFS else disks.RULE_NODE_TYPE)
        )
        raise disks.DiskRefusalError(
            rule,
            f"cannot read {real_path} to open exclusive lock before writing: {exc.strerror or exc}",
        ) from exc
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise disks.DiskRefusalError(
                disks.RULE_BUSY,
                f"device {real_path} is busy (locked by another provisioning process)",
            ) from exc
        except OSError as exc:
            raise disks.DiskRefusalError(
                disks.RULE_BUSY,
                f"cannot lock {real_path} before writing: {exc.strerror or exc}",
            ) from exc

        class _Handle:
            def __init__(self) -> None:
                self.fd: int = -1
                self.is_blk: bool = False
                self._opened_once: bool = False
                self.acquire(allow_defer_on_ebusy=defer_oexcl_on_ebusy)

            def acquire(self, *, allow_defer_on_ebusy: bool = False) -> None:
                if self.fd >= 0:
                    return
                try:
                    fd = os.open(
                        str(real_path),
                        os.O_RDWR | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    )
                except OSError as exc:
                    if not self._opened_once:
                        if exc.errno == errno.EBUSY and allow_defer_on_ebusy:
                            # On Linux, a real block device with a mounted desktop partition
                            # returns EBUSY on O_EXCL until unmounted; verify lock_fd fstat now,
                            # verify inspected contents before unmount, then acquire O_EXCL after.
                            st_lock = os.fstat(lock_fd)
                            if not stat.S_ISBLK(st_lock.st_mode) and not (
                                allow_regular_file and stat.S_ISREG(st_lock.st_mode)
                            ):
                                raise disks.DiskRefusalError(
                                    disks.RULE_NODE_TYPE,
                                    f"{real_path} is not a block device on open",
                                ) from exc
                            return
                        if exc.errno == errno.EBUSY:
                            raise disks.DiskRefusalError(
                                disks.RULE_BUSY,
                                f"device {real_path} is busy (O_EXCL): {exc.strerror or exc}",
                            ) from exc
                        if exc.errno in {errno.EROFS, errno.EACCES}:
                            raise disks.DiskRefusalError(
                                disks.RULE_READ_ONLY,
                                f"device {real_path} is write-protected or not writable: "
                                f"{exc.strerror or exc}",
                            ) from exc
                        raise disks.DiskRefusalError(
                            disks.RULE_NODE_TYPE,
                            f"cannot open {real_path} exclusively before writing: "
                            f"{exc.strerror or exc}",
                        ) from exc
                    raise WriterChildError(
                        f"cannot open {real_path} exclusively (O_EXCL): {exc.strerror or exc}"
                    ) from exc
                st = os.fstat(fd)
                is_blk = stat.S_ISBLK(st.st_mode)
                is_reg = stat.S_ISREG(st.st_mode)
                if not is_blk and not (allow_regular_file and is_reg):
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"{real_path} is not a block device on open",
                    )
                if expected_st_rdev and st.st_rdev != expected_st_rdev:
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"device major/minor for {real_path} changed at open",
                    )
                if expected_st_ino and st.st_ino != expected_st_ino:
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"device inode for {real_path} changed at open",
                    )
                self.fd = fd
                self.is_blk = is_blk
                self._opened_once = True

            def release_for_tool(self) -> None:
                if self.fd >= 0 and self.is_blk:
                    os.fsync(self.fd)
                    os.close(self.fd)
                    self.fd = -1

            def close(self) -> None:
                if self.fd >= 0:
                    with contextlib.suppress(OSError):
                        os.fsync(self.fd)
                    os.close(self.fd)
                    self.fd = -1

            @contextlib.contextmanager
            def yield_to_external_tool(self) -> Any:
                # External tools (mkfs.vfat/mke2fs/e2fsck) open real block devices with O_EXCL
                # themselves; release our O_EXCL fd while keeping the flock anchor held, then
                # immediately re-acquire O_EXCL and re-verify fstat.
                if self.is_blk:
                    self.release_for_tool()
                    try:
                        yield
                    finally:
                        self.acquire()
                else:
                    os.fsync(self.fd)
                    yield

        handle = _Handle()
        try:
            yield handle
        finally:
            handle.close()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _clear_table_on_fd(fd: int, layout: table.DiskLayout) -> None:
    """Zero sector 0 and both GPT areas directly through the open ``O_EXCL`` *fd* (L2)."""
    sector_size = layout.sector_size
    ent_sectors = table.entry_array_sectors(sector_size)
    backup_header_lba = layout.total_sectors - 1
    backup_entries_lba = backup_header_lba - ent_sectors
    zero_sector = b"\x00" * sector_size
    zero_entries = b"\x00" * (ent_sectors * sector_size)
    steps: tuple[tuple[int, bytes], ...] = (
        (0, zero_sector),
        (1 * sector_size, zero_sector),
        (2 * sector_size, zero_entries),
        (backup_entries_lba * sector_size, zero_entries),
        (backup_header_lba * sector_size, zero_sector),
    )
    for offset, payload in steps:
        _pwrite_all(fd, payload, offset)
        os.fsync(fd)


def _write_gpt_on_fd(
    fd: int,
    layout: table.DiskLayout,
    identifiers: table.GptIdentifiers,
    *,
    hook: table.WriteHook | None = None,
) -> None:
    """Write GPT structures directly through the open ``O_EXCL`` *fd*, sector 0 strictly last."""
    encoded = table.encode_gpt(layout, identifiers)
    sector_size = encoded.sector_size
    sector0 = os.pread(fd, sector_size, 0)
    if len(sector0) != sector_size or any(sector0):
        raise table.InvalidLayoutError(
            "sector 0 is not blank; clear_table must run before write_gpt"
        )
    steps: tuple[tuple[str, int, bytes], ...] = (
        ("backup_entries", encoded.backup_entries_lba * sector_size, encoded.backup_entries),
        ("backup_header", encoded.backup_header_lba * sector_size, encoded.backup_header),
        ("primary_entries", encoded.primary_entries_lba * sector_size, encoded.primary_entries),
        ("primary_header", encoded.primary_header_lba * sector_size, encoded.primary_header),
        ("protective_mbr", 0, encoded.protective_mbr),
    )
    for name, offset, payload in steps:
        if hook is not None:
            hook(f"before_{name}")
        _pwrite_all(fd, payload, offset)
        os.fsync(fd)
        if hook is not None:
            hook(f"after_{name}")


def _child_identity_key(child: disks.DiskChild, *, include_mounts: bool = True) -> tuple[Any, ...]:
    """Canonical tuple of inspected partition attributes (fstype, label, size, optional mounts)."""
    return (
        child.path,
        child.name,
        child.node_type,
        child.fstype,
        child.label,
        child.partlabel,
        child.size_bytes,
        child.mountpoints if include_mounts else (),
        child.is_swap,
        tuple(_child_identity_key(c, include_mounts=include_mounts) for c in child.children),
    )


def _verify_inspected_medium_unchanged(
    plan: WritePlan | EnrolPlan | BootloaderCardPlan,
    disk: disks.DiskInfo,
    *,
    redactor: SecretRedactor | None,
    include_mounts: bool,
    check_station_probe_fields: bool = True,
) -> disks.ExistingStationProbe:
    """Re-read medium probe, summary, partitions, and diskseq; refuse on any difference (R1, R3)."""
    fresh_probe = disks.probe_existing_station_data(Path(disk.real_path), redactor=redactor)
    if check_station_probe_fields and fresh_probe.unreadable_io_error:
        raise disks.DiskRefusalError(
            disks.RULE_STATION_DATA,
            fresh_probe.probe_error or f"cannot read {disk.path} in writer child",
        )
    diffs: list[str] = []
    if disk.diskseq != plan.expected_diskseq:
        diffs.append(f"diskseq expected {plan.expected_diskseq!r}, got {disk.diskseq!r}")
    expected_parts = tuple(
        _child_identity_key(c, include_mounts=include_mounts) for c in plan.expected_children
    )
    actual_parts = tuple(
        _child_identity_key(c, include_mounts=include_mounts) for c in disk.children
    )
    if actual_parts != expected_parts:
        diffs.append(f"partitions expected {plan.expected_children!r}, got {disk.children!r}")
    if disk.fstype != plan.expected_fstype:
        diffs.append(f"fstype expected {plan.expected_fstype!r}, got {disk.fstype!r}")
    if include_mounts:
        if disk.mountpoints != plan.expected_mountpoints:
            diffs.append(f"mounts expected {plan.expected_mountpoints!r}, got {disk.mountpoints!r}")
        if check_station_probe_fields and plan.expected_contents_summary is not None:
            fresh_summary = disks.summarize_disk_contents(disk, fresh_probe)
            if fresh_summary != plan.expected_contents_summary:
                diffs.append(
                    f"contents expected {plan.expected_contents_summary!r}, got {fresh_summary!r}"
                )
    if check_station_probe_fields and (
        fresh_probe.has_six_labels != plan.expected_has_six_labels
        or fresh_probe.station_id != plan.expected_station_id
        or fresh_probe.has_recordings != plan.expected_has_recordings
    ):
        diffs.append(
            f"station data expected (six_labels={plan.expected_has_six_labels}, "
            f"station_id={plan.expected_station_id!r}, "
            f"recordings={plan.expected_has_recordings}), "
            f"got (six_labels={fresh_probe.has_six_labels}, "
            f"station_id={fresh_probe.station_id!r}, "
            f"recordings={fresh_probe.has_recordings})"
        )
    if diffs:
        raise disks.DiskRefusalError(
            disks.RULE_STATION_DATA,
            f"medium {disk.path} changed since it was shown ({'; '.join(diffs)})",
        )
    return fresh_probe


def _verify_disk_identity_fields(
    plan: WritePlan | EnrolPlan | BootloaderCardPlan, disk: disks.DiskInfo
) -> None:
    if disk.real_path != plan.expected_real_path:
        raise disks.DiskRefusalError(
            disks.RULE_NODE_TYPE,
            f"resolved device path mismatch: plan={plan.expected_real_path!r}, "
            f"actual={disk.real_path!r}",
        )
    if disk.model != plan.expected_model:
        raise disks.DiskRefusalError(
            disks.RULE_SERIAL,
            f"disk model changed since plan: plan={plan.expected_model!r}, actual={disk.model!r}",
        )
    if disk.serial != plan.expected_serial:
        raise disks.DiskRefusalError(
            disks.RULE_SERIAL,
            f"disk serial changed since plan: plan={plan.expected_serial!r}, "
            f"actual={disk.serial!r}",
        )
    if disk.size_bytes != plan.expected_size_bytes:
        raise disks.DiskRefusalError(
            disks.RULE_MIN_SIZE,
            f"disk size changed since plan: plan={plan.expected_size_bytes}, "
            f"actual={disk.size_bytes}",
        )
    if disk.logical_sector_size != plan.expected_sector_size:
        raise disks.DiskRefusalError(
            disks.RULE_NODE_TYPE,
            f"disk logical sector size mismatch: plan={plan.expected_sector_size}, "
            f"actual={disk.logical_sector_size}",
        )
    if plan.wipe and (
        not disk.serial.strip()
        or plan.confirmed_wipe_serial is None
        or plan.confirmed_wipe_serial.strip() != disk.serial.strip()
    ):
        raise disks.DiskRefusalError(
            disks.RULE_STATION_DATA,
            f"--wipe on {disk.path} requires matching confirmed disk serial",
        )


def _child_reverify_medium(
    plan: WritePlan | EnrolPlan | BootloaderCardPlan,
    *,
    handle: Any,
    facts_reader: disks.DiskFactsReader,
    unmount_runner: disks.SubprocessRunner,
    redactor: SecretRedactor | None,
    _allow_sparse_file_for_tests: bool,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
    allow_resume_station_id: str | None = None,
    allow_replace_station_id: str | None = None,
    confirmed_replace_serial: str | None = None,
    extra_probe_check: Callable[[disks.DiskInfo, disks.ExistingStationProbe], None] | None = None,
) -> tuple[disks.DiskInfo, table.DiskLayout | None, disks.ExistingStationProbe | None]:
    """Shared child opening sequence: link/identity check, inspection compare, unmount, O_EXCL."""

    def _resolve_verified_disk() -> tuple[list[disks.DiskInfo], disks.DiskInfo]:
        disks.verify_symlink_unchanged(
            Path(plan.device_path),
            expected_real_path=plan.expected_real_path,
            expected_st_rdev=plan.expected_st_rdev,
            expected_st_ino=plan.expected_st_ino,
        )
        try:
            disks_list = list(facts_reader())
            resolved = disks.resolve_device_disk(
                Path(plan.device_path),
                disks_list,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            )
        except disks.DiskRefusalError:
            raise
        except disks.DiskError as exc:
            raise disks.DiskRefusalError(disks.RULE_NODE_TYPE, str(exc)) from exc
        _verify_disk_identity_fields(plan, resolved)
        return disks_list, resolved

    def _check_and_validate(
        disks_list: Sequence[disks.DiskInfo],
        disk_obj: disks.DiskInfo,
        *,
        include_mounts: bool,
        allow_desktop_unmount: bool,
        run_extra_probe: bool = True,
        check_station_probe_fields: bool = True,
    ) -> tuple[table.DiskLayout | None, disks.ExistingStationProbe | None]:
        probe: disks.ExistingStationProbe | None = None
        if plan.check_inspected_contents:
            probe = _verify_inspected_medium_unchanged(
                plan,
                disk_obj,
                redactor=redactor,
                include_mounts=include_mounts,
                check_station_probe_fields=check_station_probe_fields,
            )
        elif extra_probe_check is not None and run_extra_probe:
            probe = disks.probe_existing_station_data(Path(disk_obj.real_path), redactor=redactor)
        if extra_probe_check is not None and run_extra_probe:
            assert probe is not None
            extra_probe_check(disk_obj, probe)
        layout = disks.validate_target_disk(
            disk_obj,
            disks_list,
            explicit_device=plan.explicit_device,
            confirmed_serial=plan.confirmed_serial,
            confirmed_model=plan.confirmed_model,
            confirmed_size_gib=plan.confirmed_size_gib,
            wipe=plan.wipe,
            confirmed_wipe_serial=plan.confirmed_wipe_serial,
            allow_resume_station_id=allow_resume_station_id,
            allow_replace_station_id=allow_replace_station_id,
            confirmed_replace_serial=confirmed_replace_serial,
            allow_desktop_mounts_to_unmount=allow_desktop_unmount,
            probe_fn=(lambda _p: probe) if probe is not None else None,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=_skip_checks_for_tests,
        )
        return layout, probe

    all_disks, disk = _resolve_verified_disk()
    will_unmount = bool(
        plan.unmount_desktop_mounts
        and disk.desktop_mountpoints()
        and disks.RULE_MOUNTED not in _skip_checks_for_tests
    )
    # Review 4 M1: when enrolling a desktop-automounted medium, defer ext4 dirty/station-id
    # probe checks until AFTER unmounting and dropping the device page cache.
    defer_mounted_enrol_probe = extra_probe_check is not None and will_unmount
    layout, active_probe = _check_and_validate(
        all_disks,
        disk,
        include_mounts=True,
        allow_desktop_unmount=plan.unmount_desktop_mounts,
        run_extra_probe=not defer_mounted_enrol_probe,
        check_station_probe_fields=not defer_mounted_enrol_probe,
    )

    if will_unmount:
        disks.unmount_desktop_mounts(
            disk,
            use_sudo=False,
            redactor=redactor,
            runner=unmount_runner,
        )
        handle.acquire(allow_defer_on_ebusy=False)
        if extra_probe_check is not None:
            # Review 4 M1: drop cached block pages after unmount so probe_existing_station_data
            # and e2fsck -fn read the freshly unmounted on-disk superblock and ext4 metadata.
            _drop_page_cache(handle.fd, 0, disk.size_bytes)
        all_disks, disk = _resolve_verified_disk()
        layout, active_probe = _check_and_validate(
            all_disks,
            disk,
            include_mounts=False,
            allow_desktop_unmount=False,
            run_extra_probe=True,
            check_station_probe_fields=not defer_mounted_enrol_probe,
        )
    else:
        handle.acquire(allow_defer_on_ebusy=False)

    return disk, layout, active_probe


def _child_reverify_plan(
    plan: WritePlan,
    *,
    handle: Any,
    facts_reader: disks.DiskFactsReader,
    unmount_runner: disks.SubprocessRunner,
    redactor: SecretRedactor | None,
    _allow_sparse_file_for_tests: bool,
    _skip_checks_for_tests: frozenset[str],
) -> tuple[disks.DiskInfo, table.DiskLayout]:
    """Re-verify disk identity, inspected contents, and refusal rules for ``write``/``replace``."""
    effective_skip = set(_skip_checks_for_tests)
    extra_check: Callable[[disks.DiskInfo, disks.ExistingStationProbe], None] | None = None
    if plan.require_series_blank_eligibility:
        if plan.wipe or plan.explicit_device:
            raise disks.DiskRefusalError(
                disks.RULE_SERIES_ELIGIBILITY,
                "series write plan must never enable --wipe or explicit_device overrides",
            )

        def _series_d3_check(disk_obj: disks.DiskInfo, probe: disks.ExistingStationProbe) -> None:
            blank_probe = disks.probe_blank_or_factory_formatted(
                Path(disk_obj.real_path), disk_obj, probe, redactor=redactor
            )
            reason = disks.check_series_medium_eligibility(
                disk_obj, blank_probe, source=plan.series_source
            )
            if reason is not None:
                raise disks.DiskRefusalError(disks.RULE_SERIES_ELIGIBILITY, reason)

        extra_check = _series_d3_check
        # Multi-slot USB card readers share one USB serial across logical units (mass1 R1);
        # series mode enforces strictly stronger D3 blank + 64 GB..2 TB + removable checks.
        effective_skip.add(disks.RULE_SERIAL)

    disk, layout, _probe = _child_reverify_medium(
        plan,
        handle=handle,
        facts_reader=facts_reader,
        unmount_runner=unmount_runner,
        redactor=redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=frozenset(effective_skip),
        allow_resume_station_id=plan.allow_resume_station_id,
        allow_replace_station_id=plan.allow_replace_station_id,
        confirmed_replace_serial=plan.confirmed_replace_serial,
        extra_probe_check=extra_check,
    )
    if layout is None:
        layout = table.compute_layout(
            disk.size_bytes,
            min_data_bytes=_N5_SKIP_MIN_DATA_BYTES,
        )
    return disk, layout


@contextlib.contextmanager
def _pre_write_refusal_guard(device_path: str) -> Any:
    """Convert any failure or Ctrl-C before first byte into a pre-write refusal (R1, F4)."""
    try:
        yield
    except disks.DiskRefusalError:
        raise
    except KeyboardInterrupt as exc:
        raise PreWriteInterruptError(f"cancelled before touching {device_path}") from exc
    except Exception as exc:
        raise disks.DiskRefusalError(
            disks.RULE_PRE_WRITE,
            f"pre-write check failed before touching {device_path}: {exc}",
        ) from exc


def execute_write_plan(
    plan: WritePlan,
    *,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
    _step_hook: StepHook | None = None,
    _blkrrpart_fn: BlkrrpartFn | None = None,
    _force_blkrrpart_for_tests: bool = False,
) -> WriteResult:
    """Execute steps 1b..6 of ADR-0057 §2.4 after independently re-verifying every guard."""

    def _emit_step(point: str) -> None:
        if _step_hook is not None:
            _step_hook(point)

    def _report(line: str) -> None:
        if progress_fn is not None:
            progress_fn(line)

    with _pre_write_refusal_guard(plan.device_path):
        # Pre-open TOCTOU guard on device path before opening exclusively.
        disks.verify_symlink_unchanged(
            Path(plan.device_path),
            expected_real_path=plan.expected_real_path,
            expected_st_rdev=plan.expected_st_rdev,
            expected_st_ino=plan.expected_st_ino,
        )
    real_path = Path(plan.expected_real_path)

    boot_img = Path(plan.boot_img_path)
    root_img = Path(plan.root_img_path)
    bootsel_dir = Path(plan.bootsel_dir)
    data_dir = Path(plan.data_dir)
    work_dir = data_dir.parent

    steps_log: list[StepTiming] = []
    total_start = time.monotonic()
    total_bytes = 0
    images_seconds = 0.0
    images_bytes = 0
    readback_seconds = 0.0

    def _record_step(name: str, nbytes: int, t0: float) -> None:
        nonlocal total_bytes
        elapsed = time.monotonic() - t0
        total_bytes += nbytes
        steps_log.append(StepTiming(step=name, bytes_transferred=nbytes, seconds=elapsed))
        _report(_format_step_line(name, nbytes, elapsed))

    handle_cm = _exclusive_device_handle(
        real_path,
        expected_st_rdev=plan.expected_st_rdev,
        expected_st_ino=plan.expected_st_ino,
        allow_regular_file=_allow_sparse_file_for_tests,
        defer_oexcl_on_ebusy=plan.unmount_desktop_mounts,
    )
    with _pre_write_refusal_guard(plan.device_path):
        handle = handle_cm.__enter__()
    write_started = False
    try:
        with _pre_write_refusal_guard(plan.device_path):
            # R1: re-read facts, diskseq, partitions, contents summary, and station probe AFTER
            # exclusive open and BEFORE unmounting or writing a single byte.
            disk, layout = _child_reverify_plan(
                plan,
                handle=handle,
                facts_reader=facts_reader,
                unmount_runner=unmount_runner,
                redactor=redactor,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
                _skip_checks_for_tests=_skip_checks_for_tests,
            )
            bootsel_part = layout.partition_by_label("bootsel")
            if bootsel_part.start_lba != 2048:
                raise disks.DiskRefusalError(
                    disks.RULE_MIN_SIZE,
                    f"bootsel start LBA must be 2048 (1 MiB), got {bootsel_part.start_lba}",
                )

            # Final post-facts/post-open TOCTOU guard right before clearing the partition table.
            disks.verify_symlink_unchanged(
                Path(plan.device_path),
                expected_real_path=plan.expected_real_path,
                expected_st_rdev=plan.expected_st_rdev,
                expected_st_ino=plan.expected_st_ino,
            )
            _emit_step("before_clear_table")

        # ── Step 1: clear sector 0 and both GPT areas on O_EXCL fd, then BLKRRPART (R2, R5, L2) ──
        t0 = time.monotonic()
        write_started = True
        _report(CHILD_WRITE_STARTED_MARKER)
        _clear_table_on_fd(handle.fd, layout)
        _emit_step("after_clear_table")

        run_blkrrpart = handle.is_blk or _force_blkrrpart_for_tests or _blkrrpart_fn is not None
        if run_blkrrpart:
            reread = _blkrrpart_fn if _blkrrpart_fn is not None else _default_blkrrpart
            reread(handle.fd, real_path)
            # Confirm the kernel dropped all old partitions before mkfs.vfat (R5).
            post_disks = facts_reader()
            for post_d in post_disks:
                if post_d.real_path == disk.real_path and post_d.children:
                    part_names = [c.name for c in post_d.children]
                    raise PartitionRereadError(
                        f"kernel still lists old partition(s) after BLKRRPART on {real_path}: "
                        f"{', '.join(part_names)}; refusing before mkfs.vfat"
                    )
        _emit_step("after_blkrrpart")
        _record_step("clear-table", 68 * table.SECTOR_SIZE, t0)

        # ── Step 2: bootsel FAT32 at sector 2048 + autoboot.txt + read-back (R2, R5) ──
        t0 = time.monotonic()
        _emit_step("before_bootsel")
        bootsel_off = bootsel_part.offset_bytes(layout.sector_size)
        bootsel_size = bootsel_part.size_bytes(layout.sector_size)
        autoboot_src = bootsel_dir / "autoboot.txt"
        expected_autoboot = autoboot_src.read_bytes()

        mkfs_cmd = filesystems.bootsel_mkfs_args(
            real_path,
            offset_bytes=bootsel_off,
            size_bytes=bootsel_size,
            sector_size=layout.sector_size,
        )
        mcopy_img = filesystems.mcopy_target(real_path, offset_bytes=bootsel_off)
        with handle.yield_to_external_tool():
            t_w = time.monotonic()
            p_vfat = _run_tool(mkfs_cmd, redactor=redactor)
            if p_vfat.returncode != 0:
                err = p_vfat.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mkfs.vfat failed on bootsel: {err}")
            p_mcopy = _run_tool(
                ["mcopy", "-i", mcopy_img, str(autoboot_src), "::/autoboot.txt"],
                redactor=redactor,
            )
            if p_mcopy.returncode != 0:
                err = p_mcopy.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mcopy autoboot.txt failed: {err}")
            images_seconds += time.monotonic() - t_w
        t_rb = time.monotonic()
        _drop_page_cache(handle.fd, bootsel_off, bootsel_size)
        with handle.yield_to_external_tool():
            p_mtype = _run_tool(
                ["mtype", "-i", mcopy_img, "::/autoboot.txt"],
                redactor=redactor,
            )
            if p_mtype.returncode != 0 or p_mtype.stdout != expected_autoboot:
                raise ReadbackError("bootsel autoboot.txt read-back mismatch")
        readback_seconds += time.monotonic() - t_rb
        _emit_step("after_bootsel")
        _record_step("bootsel", len(expected_autoboot), t0)

        # ── Step 3: boot-a, root-a, boot-b, root-b + uncached read-back hash (R2, R4) ──
        slot_specs: tuple[tuple[str, Path, int, str, bool], ...] = (
            ("boot-a", boot_img, plan.boot_size_bytes, plan.boot_sha256, False),
            ("root-a", root_img, plan.root_size_bytes, plan.root_sha256, True),
            ("boot-b", boot_img, plan.boot_size_bytes, plan.boot_sha256, False),
            ("root-b", root_img, plan.root_size_bytes, plan.root_sha256, True),
        )
        for label, img_path, img_size, expected_sha, allow_sparse in slot_specs:
            t0 = time.monotonic()
            _emit_step(f"before_{label}")
            part = layout.partition_by_label(label)
            if img_size > part.size_bytes(layout.sector_size):
                raise WriterChildError(
                    f"image {img_path.name} ({img_size} B) exceeds partition {label} "
                    f"({part.size_bytes(layout.sector_size)} B)"
                )
            off = part.offset_bytes(layout.sector_size)
            t_w = time.monotonic()
            written_bytes = write_image_to_fd(
                img_path,
                handle.fd,
                off,
                img_size,
                allow_sparse_skip=allow_sparse,
            )
            images_seconds += time.monotonic() - t_w
            images_bytes += written_bytes
            t_rb = time.monotonic()
            actual_sha = hash_fd_range(handle.fd, off, img_size)
            readback_seconds += time.monotonic() - t_rb
            if actual_sha != expected_sha:
                raise ReadbackError(
                    f"{label} image read-back SHA-256 mismatch: "
                    f"expected {expected_sha}, got {actual_sha}"
                )
            _emit_step(f"after_{label}")
            _record_step(label, written_bytes * 2, t0)

        # ── Step 4: machine-id into both roots + read-back + post-mid hash (R2, R4, R5) ──
        mid_src = data_dir / "host" / "machine-id"
        expected_mid_bytes = mid_src.read_bytes()
        post_mid_root_hashes: dict[str, str] = {}

        for root_label in ("root-a", "root-b"):
            t0 = time.monotonic()
            _emit_step(f"before_machine_id_{root_label}")
            r_part = layout.partition_by_label(root_label)
            r_off = r_part.offset_bytes(layout.sector_size)
            r_target = filesystems.ext4_offset_target(real_path, offset_bytes=r_off)

            safe_src = _assert_safe_debugfs_path(str(mid_src))
            t_w = time.monotonic()
            with handle.yield_to_external_tool():
                _run_debugfs_script(
                    r_target,
                    [
                        "rm /etc/machine-id",
                        f'write "{safe_src}" /etc/machine-id',
                        "set_inode_field /etc/machine-id uid 0",
                        "set_inode_field /etc/machine-id gid 0",
                        f"set_inode_field /etc/machine-id mode 0{stat.S_IFREG | 0o444:o}",
                    ],
                    write=True,
                    work_dir=work_dir,
                    redactor=redactor,
                )
            images_seconds += time.monotonic() - t_w

            t_rb = time.monotonic()
            _drop_page_cache(handle.fd, r_off, r_part.size_bytes(layout.sector_size))
            with handle.yield_to_external_tool():
                actual_mid = _debugfs_cat_bytes(r_target, "/etc/machine-id", redactor=redactor)
                if actual_mid != expected_mid_bytes:
                    raise ReadbackError(f"{root_label} /etc/machine-id read-back content mismatch")
                _verify_single_inode_stat(
                    r_target,
                    "/etc/machine-id",
                    expected_kind="file",
                    expected_uid=0,
                    expected_gid=0,
                    expected_mode=0o444,
                    work_dir=work_dir,
                    redactor=redactor,
                )

            post_mid_root_hashes[root_label] = hash_fd_range(handle.fd, r_off, plan.root_size_bytes)
            readback_seconds += time.monotonic() - t_rb
            _emit_step(f"after_machine_id_{root_label}")
            _record_step(f"machine-id-{root_label}", len(expected_mid_bytes), t0)

        # ── Step 5: data ext4 + uid/gid/mode + e2fsck + full read-back + 4-slot re-hash ──
        t0 = time.monotonic()
        _emit_step("before_data")
        data_part = layout.partition_by_label("data")
        data_off = data_part.offset_bytes(layout.sector_size)
        data_size = data_part.size_bytes(layout.sector_size)
        data_target = filesystems.ext4_offset_target(real_path, offset_bytes=data_off)

        mke2fs_cmd = filesystems.mke2fs_data_args(
            real_path,
            source_dir=data_dir,
            offset_bytes=data_off,
            size_bytes=data_size,
        )
        t_w = time.monotonic()
        # M1: verify any off-RAM cached model files in bounded 1 MiB chunks before writing.
        model_write_cmds: list[str] = []
        model_bytes_written = 0
        for mf in plan.model_files:
            src_p = Path(mf.src_path)
            try:
                st_m = os.lstat(src_p)
            except OSError as exc:
                raise WriterChildError(
                    f"cached model file missing or unreadable ({mf.rel_path}): {exc}"
                ) from exc
            if stat.S_ISLNK(st_m.st_mode) or not stat.S_ISREG(st_m.st_mode):
                raise WriterChildError(
                    f"refusing symlink or non-regular cached model file ({mf.rel_path})"
                )
            m_hash = hashlib.sha256()
            m_len = 0
            m_fd = os.open(src_p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                while True:
                    chunk = os.read(m_fd, 1024 * 1024)
                    if not chunk:
                        break
                    m_hash.update(chunk)
                    m_len += len(chunk)
            finally:
                os.close(m_fd)
            if m_len != mf.size_bytes:
                raise WriterChildError(
                    f"cached model {mf.rel_path} size mismatch ({m_len} != {mf.size_bytes})"
                )
            if m_hash.hexdigest() != mf.sha256:
                raise WriterChildError(f"cached model {mf.rel_path} SHA-256 mismatch")
            safe_src_m = _assert_safe_debugfs_path(str(src_p))
            safe_dst_m = _assert_safe_debugfs_path(f"/{mf.rel_path}")
            model_write_cmds.append(f'write "{safe_src_m}" "{safe_dst_m}"')
            model_bytes_written += m_len

        with handle.yield_to_external_tool():
            p_mkfs = _run_tool(mke2fs_cmd, redactor=redactor)
            if p_mkfs.returncode != 0:
                err = p_mkfs.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mke2fs failed on data partition: {err}")

            # Build debugfs -w model writes + ownership & mode commands from the manifest.
            owner_cmds: list[str] = list(model_write_cmds)
            for entry in plan.data_manifest:
                inner = "/" if entry.rel_path == "" else f"/{entry.rel_path}"
                safe_inner = _assert_safe_debugfs_path(inner)
                type_bits = stat.S_IFDIR if entry.kind == "dir" else stat.S_IFREG
                full_mode = type_bits | entry.mode

                owner_cmds.append(f'set_inode_field "{safe_inner}" uid {entry.uid}')
                owner_cmds.append(f'set_inode_field "{safe_inner}" gid {entry.gid}')
                owner_cmds.append(f'set_inode_field "{safe_inner}" mode 0{full_mode:o}')

            if owner_cmds:
                _write_out, write_errs = _run_debugfs_script(
                    data_target,
                    owner_cmds,
                    write=True,
                    work_dir=work_dir,
                    redactor=redactor,
                )
                if write_errs:
                    raise WriterChildError(
                        f"debugfs write/metadata errors on data partition: {'; '.join(write_errs)}"
                    )
        images_seconds += time.monotonic() - t_w
        images_bytes += model_bytes_written

        t_rb = time.monotonic()
        _drop_page_cache(handle.fd, data_off, data_size)
        with handle.yield_to_external_tool():
            # e2fsck -fn read-only consistency check.
            p_fsck = _run_tool(["e2fsck", "-fn", data_target], redactor=redactor)
            if p_fsck.returncode != 0:
                err = p_fsck.stderr.decode("utf-8", errors="replace").strip()
                raise ReadbackError(
                    f"e2fsck -fn failed on data partition (exit {p_fsck.returncode}): {err}"
                )

            # Read back owner, group, and mode of EVERY manifest entry (R4).
            if plan.data_manifest:
                stat_paths = [
                    "/" if e.rel_path == "" else f"/{e.rel_path}" for e in plan.data_manifest
                ]
                stat_cmds = [f'stat "{_assert_safe_debugfs_path(p)}"' for p in stat_paths]
                stat_out, stat_errs = _run_debugfs_script(
                    data_target,
                    stat_cmds,
                    write=False,
                    work_dir=work_dir,
                    redactor=redactor,
                )
                if stat_errs:
                    raise ReadbackError(
                        f"debugfs stat errors during data read-back: {'; '.join(stat_errs)}"
                    )
                parsed_stats = _parse_debugfs_stat_blocks(stat_out, stat_paths)
                for entry, inner in zip(plan.data_manifest, stat_paths, strict=True):
                    if inner not in parsed_stats:
                        raise ReadbackError(f"data read-back missing inode stat for {inner}")
                    actual_type, actual_uid, actual_gid, actual_mode = parsed_stats[inner]
                    want_type = "directory" if entry.kind == "dir" else "regular"
                    if (
                        actual_type != want_type
                        or actual_uid != entry.uid
                        or actual_gid != entry.gid
                        or actual_mode != entry.mode
                    ):
                        raise ReadbackError(
                            f"data read-back mismatch for {inner}: "
                            f"expected ({want_type}, {entry.uid}:{entry.gid}, {entry.mode:04o}), "
                            f"got ({actual_type}, {actual_uid}:{actual_gid}, {actual_mode:04o})"
                        )

            # Read back every identity and critical file's exact bytes (R4, never logging content).
            rb_bytes_total = 0
            for rel in plan.readback_files:
                expected_bytes = (data_dir / rel).read_bytes()
                actual_bytes = _debugfs_cat_bytes(data_target, f"/{rel}", redactor=redactor)
                if actual_bytes != expected_bytes:
                    raise ReadbackError(
                        f"data read-back content mismatch for /{rel} "
                        f"(expected {len(expected_bytes)} B, got {len(actual_bytes)} B)"
                    )
                rb_bytes_total += len(actual_bytes)

            # M-B: stream every off-RAM model file back from the uncached ext4 partition and
            # verify exact byte length and SHA-256 against the manifest (bounded 1 MiB buffer).
            for mf in plan.model_files:
                got_len, got_sha = _debugfs_hash_file(
                    data_target, f"/{mf.rel_path}", redactor=redactor
                )
                if got_len != mf.size_bytes:
                    raise ReadbackError(
                        f"model read-back size mismatch for /{mf.rel_path} "
                        f"(expected {mf.size_bytes} B, got {got_len} B)"
                    )
                if got_sha != mf.sha256:
                    raise ReadbackError(
                        f"model read-back SHA-256 mismatch for /{mf.rel_path} "
                        f"(expected {mf.sha256}, got {got_sha})"
                    )
                rb_bytes_total += got_len

        # Re-hash all four slot partitions after data creation (R5).
        recheck_specs = (
            ("boot-a", plan.boot_size_bytes, plan.boot_sha256),
            ("boot-b", plan.boot_size_bytes, plan.boot_sha256),
            ("root-a", plan.root_size_bytes, post_mid_root_hashes["root-a"]),
            ("root-b", plan.root_size_bytes, post_mid_root_hashes["root-b"]),
        )
        rehash_bytes = 0
        for label, img_size, want_sha in recheck_specs:
            part = layout.partition_by_label(label)
            got_sha = hash_fd_range(handle.fd, part.offset_bytes(layout.sector_size), img_size)
            rehash_bytes += img_size
            if got_sha != want_sha:
                raise ReadbackError(
                    f"slot {label} hash changed after creating data partition "
                    f"(expected {want_sha}, got {got_sha})"
                )
        readback_seconds += time.monotonic() - t_rb

        _emit_step("after_data")
        _record_step("data", rb_bytes_total + rehash_bytes, t0)

        # ── Step 6: write GPT (backup first, sector 0 last) on O_EXCL fd and parse again ──
        t0 = time.monotonic()
        _emit_step("before_gpt")
        identifiers = table.generate_gpt_identifiers(len(layout.partitions))

        def _gpt_hook(point: str) -> None:
            _emit_step(f"gpt_{point}")

        t_w = time.monotonic()
        _write_gpt_on_fd(handle.fd, layout, identifiers, hook=_gpt_hook)
        images_seconds += time.monotonic() - t_w
        t_rb = time.monotonic()
        ent_sectors = table.entry_array_sectors(layout.sector_size)
        primary_table_size = (2 + ent_sectors) * layout.sector_size
        backup_entries_lba = (layout.total_sectors - 1) - ent_sectors
        backup_table_offset = backup_entries_lba * layout.sector_size
        backup_table_size = (ent_sectors + 1) * layout.sector_size
        _drop_page_cache(handle.fd, 0, primary_table_size)
        _drop_page_cache(handle.fd, backup_table_offset, backup_table_size)
        parsed = table.parse_gpt(real_path, sector_size=layout.sector_size)

        if parsed.disk_guid != identifiers.disk_guid:
            raise ReadbackError(
                f"GPT read-back disk_guid mismatch: {parsed.disk_guid} != {identifiers.disk_guid}"
            )
        if len(parsed.partitions) != len(layout.partitions):
            raise ReadbackError(
                f"GPT read-back partition count mismatch: "
                f"{len(parsed.partitions)} != {len(layout.partitions)}"
            )
        for want_p, got_p, want_guid in zip(
            layout.partitions, parsed.partitions, identifiers.partition_guids, strict=True
        ):
            if (
                got_p.number != want_p.number
                or got_p.label != want_p.label
                or got_p.type_guid != want_p.type_guid
                or got_p.start_lba != want_p.start_lba
                or got_p.size_sectors != want_p.size_sectors
                or got_p.unique_guid != want_guid
            ):
                raise ReadbackError(
                    f"GPT read-back partition {want_p.label!r} mismatch: got {got_p!r}"
                )

        readback_seconds += time.monotonic() - t_rb
        _emit_step("after_gpt")
        _record_step("gpt", 68 * table.SECTOR_SIZE, t0)
    except disks.DiskRefusalError as exc:
        handle_cm.__exit__(*sys.exc_info())
        if write_started:
            raise WriterChildError(
                f"write interrupted on {plan.device_path} after modifying medium: {exc}"
            ) from exc
        raise
    except BaseException:
        handle_cm.__exit__(*sys.exc_info())
        raise
    else:
        handle_cm.__exit__(None, None, None)

    total_elapsed = time.monotonic() - total_start
    _report(_format_total_line(total_bytes, total_elapsed))
    return WriteResult(
        gpt_guid=str(identifiers.disk_guid),
        total_bytes=total_bytes,
        total_seconds=total_elapsed,
        steps=tuple(steps_log),
        images_seconds=images_seconds,
        images_bytes=images_bytes,
        readback_seconds=readback_seconds,
    )


def _child_reverify_enrol_plan(
    plan: EnrolPlan,
    *,
    handle: Any,
    facts_reader: disks.DiskFactsReader,
    unmount_runner: disks.SubprocessRunner,
    redactor: SecretRedactor | None,
    _allow_sparse_file_for_tests: bool,
) -> tuple[disks.DiskInfo, disks.ExistingStationProbe]:
    """Re-verify disk identity, safety rules, R7/R9 checks, and desktop unmounts for ``enrol``."""

    def _enrol_probe_check(disk_obj: disks.DiskInfo, probe: disks.ExistingStationProbe) -> None:
        disks.check_enrol_target_medium(
            disk_obj,
            probe,
            expected_station_id=plan.expected_station_id,
            allow_existing_fleet_env=plan.allow_existing_fleet_env,
            expected_gpt_guid=plan.expected_gpt_guid,
        )

    disk, _layout, active_probe = _child_reverify_medium(
        plan,
        handle=handle,
        facts_reader=facts_reader,
        unmount_runner=unmount_runner,
        redactor=redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=frozenset({disks.RULE_STATION_DATA}),
        extra_probe_check=_enrol_probe_check,
    )
    assert active_probe is not None
    return disk, active_probe


def execute_enrol_plan(
    plan: EnrolPlan,
    *,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _step_hook: StepHook | None = None,
) -> EnrolResult:
    """Write ``fleet-token`` then ``fleet.env`` onto ``data`` without mounting (R8, R9, R10)."""

    def _emit_step(point: str) -> None:
        if _step_hook is not None:
            _step_hook(point)

    def _report(line: str) -> None:
        if progress_fn is not None:
            progress_fn(line)

    total_start = time.monotonic()

    with _pre_write_refusal_guard(plan.device_path):
        disks.verify_symlink_unchanged(
            Path(plan.device_path),
            expected_real_path=plan.expected_real_path,
            expected_st_rdev=plan.expected_st_rdev,
            expected_st_ino=plan.expected_st_ino,
        )
    real_path = Path(plan.expected_real_path)
    fleet_env_src = Path(plan.fleet_env_path)
    fleet_token_src = Path(plan.fleet_token_path)
    staging_root = fleet_env_src.parent.parent.parent
    work_dir = staging_root
    sentinel_path = staging_root / ENROL_FLEET_ENV_SENTINEL_NAME

    handle_cm = _exclusive_device_handle(
        real_path,
        expected_st_rdev=plan.expected_st_rdev,
        expected_st_ino=plan.expected_st_ino,
        allow_regular_file=_allow_sparse_file_for_tests,
        defer_oexcl_on_ebusy=plan.unmount_desktop_mounts,
    )
    with _pre_write_refusal_guard(plan.device_path):
        handle = handle_cm.__enter__()
    write_started = False
    try:
        with _pre_write_refusal_guard(plan.device_path):
            _disk, active_probe = _child_reverify_enrol_plan(
                plan,
                handle=handle,
                facts_reader=facts_reader,
                unmount_runner=unmount_runner,
                redactor=redactor,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            )
            disks.verify_symlink_unchanged(
                Path(plan.device_path),
                expected_real_path=plan.expected_real_path,
                expected_st_rdev=plan.expected_st_rdev,
                expected_st_ino=plan.expected_st_ino,
            )
            parsed = table.parse_gpt(real_path, sector_size=plan.expected_sector_size)
            data_part = next(
                (p for p in parsed.partitions if p.label == "data"),
                None,
            )
            if data_part is None:
                raise disks.DiskRefusalError(
                    disks.RULE_STATION_DATA,
                    f"{plan.device_path} has no 'data' partition",
                )
            data_off = data_part.start_lba * parsed.sector_size
            data_size = data_part.size_sectors * parsed.sector_size
            data_target = filesystems.ext4_offset_target(real_path, offset_bytes=data_off)

            # Read-only consistency check BEFORE modifying any byte on data (R9).
            with handle.yield_to_external_tool():
                p_pre_fsck = _run_tool(["e2fsck", "-fn", data_target], redactor=redactor)
            if p_pre_fsck.returncode != 0:
                err = p_pre_fsck.stderr.decode("utf-8", errors="replace").strip()
                raise disks.DiskRefusalError(
                    disks.RULE_DIRTY_FS,
                    f"data filesystem on {plan.device_path} failed read-only e2fsck -fn "
                    f"(exit {p_pre_fsck.returncode}: {err}); refusing to modify or repair behind "
                    "your back. Remedy: run e2fsck on the data partition manually, then re-run "
                    "'provision.py enrol'.",
                )

            silv_gid = active_probe.data_silvasonic_gid
            if silv_gid is None:
                raise disks.DiskRefusalError(
                    disks.RULE_STATION_DATA,
                    f"cannot determine numeric silvasonic GID from /silvasonic on "
                    f"{plan.device_path}",
                )
            if (
                plan.expected_silvasonic_gid is not None
                and silv_gid != plan.expected_silvasonic_gid
            ):
                raise disks.DiskRefusalError(
                    disks.RULE_STATION_DATA,
                    f"numeric silvasonic GID on {plan.device_path} changed since inspection "
                    f"(expected {plan.expected_silvasonic_gid}, got {silv_gid})",
                )

            expected_tok_bytes = fleet_token_src.read_bytes()
            expected_env_bytes = fleet_env_src.read_bytes()
            safe_tok_src = _assert_safe_debugfs_path(str(fleet_token_src))
            safe_env_src = _assert_safe_debugfs_path(str(fleet_env_src))
            _emit_step("before_write_token")

        # ── Step 1: write identity/credentials/fleet-token FIRST (R10, F3) ──
        # On retry of an unfinished enrol where fleet.env already exists, remove the stale
        # fleet.env in its own debugfs invocation BEFORE replacing fleet-token so even a
        # partial flush before Step 2 can never leave fleet.env beside a revoked token.
        write_started = True
        _report(CHILD_WRITE_STARTED_MARKER)
        if active_probe.has_fleet_env:
            with handle.yield_to_external_tool():
                _run_debugfs_script(
                    data_target,
                    ["rm /identity/fleet.env"],
                    write=True,
                    work_dir=work_dir,
                    redactor=redactor,
                )
        tok_cmds: list[str] = []
        if active_probe.has_fleet_token:
            tok_cmds.append("rm /identity/credentials/fleet-token")
        tok_cmds.extend(
            [
                f'write "{safe_tok_src}" /identity/credentials/fleet-token',
                "set_inode_field /identity/credentials/fleet-token uid 0",
                "set_inode_field /identity/credentials/fleet-token gid 0",
                f"set_inode_field /identity/credentials/fleet-token mode 0{stat.S_IFREG | 0o600:o}",
            ]
        )
        with handle.yield_to_external_tool():
            _run_debugfs_script(
                data_target,
                tok_cmds,
                write=True,
                work_dir=work_dir,
                redactor=redactor,
            )

        _emit_step("before_token_readback")
        _drop_page_cache(handle.fd, data_off, data_size)
        with handle.yield_to_external_tool():
            actual_tok = _debugfs_cat_bytes(
                data_target, "/identity/credentials/fleet-token", redactor=redactor
            )
            if actual_tok != expected_tok_bytes:
                raise ReadbackError(
                    "enrol read-back mismatch for /identity/credentials/fleet-token"
                )
            _verify_single_inode_stat(
                data_target,
                "/identity/credentials/fleet-token",
                expected_kind="file",
                expected_uid=0,
                expected_gid=0,
                expected_mode=0o600,
                work_dir=work_dir,
                redactor=redactor,
            )
        _emit_step("after_write_token")

        # ── Step 2: write identity/fleet.env SECOND (R10: never fleet.env without token) ──
        _emit_step("before_write_fleet_env")
        sentinel_path.write_text("1\n", encoding="ascii")
        _report(CHILD_ENROL_FLEET_ENV_STARTED_MARKER)
        env_cmds = [
            f'write "{safe_env_src}" /identity/fleet.env',
            "set_inode_field /identity/fleet.env uid 0",
            f"set_inode_field /identity/fleet.env gid {silv_gid}",
            f"set_inode_field /identity/fleet.env mode 0{stat.S_IFREG | 0o640:o}",
        ]
        with handle.yield_to_external_tool():
            _run_debugfs_script(
                data_target,
                env_cmds,
                write=True,
                work_dir=work_dir,
                redactor=redactor,
            )
        _emit_step("after_write_fleet_env")

        # ── Step 3: uncached read-back of BOTH files + e2fsck -fn (R8) ──
        _drop_page_cache(handle.fd, data_off, data_size)
        with handle.yield_to_external_tool():
            p_post_fsck = _run_tool(["e2fsck", "-fn", data_target], redactor=redactor)
            if p_post_fsck.returncode != 0:
                err = p_post_fsck.stderr.decode("utf-8", errors="replace").strip()
                raise ReadbackError(
                    f"e2fsck -fn failed after enrol (exit {p_post_fsck.returncode}): {err}"
                )
            actual_tok_final = _debugfs_cat_bytes(
                data_target, "/identity/credentials/fleet-token", redactor=redactor
            )
            if actual_tok_final != expected_tok_bytes:
                raise ReadbackError(
                    "enrol final read-back mismatch for /identity/credentials/fleet-token"
                )
            _verify_single_inode_stat(
                data_target,
                "/identity/credentials/fleet-token",
                expected_kind="file",
                expected_uid=0,
                expected_gid=0,
                expected_mode=0o600,
                work_dir=work_dir,
                redactor=redactor,
            )
            actual_env_final = _debugfs_cat_bytes(
                data_target, "/identity/fleet.env", redactor=redactor
            )
            if actual_env_final != expected_env_bytes:
                raise ReadbackError("enrol final read-back mismatch for /identity/fleet.env")
            _verify_single_inode_stat(
                data_target,
                "/identity/fleet.env",
                expected_kind="file",
                expected_uid=0,
                expected_gid=silv_gid,
                expected_mode=0o640,
                work_dir=work_dir,
                redactor=redactor,
            )
        _emit_step("after_readback")
    except disks.DiskRefusalError as exc:
        handle_cm.__exit__(*sys.exc_info())
        if write_started:
            raise WriterChildError(
                f"enrol interrupted on {plan.device_path} after modifying medium: {exc}"
            ) from exc
        raise
    except BaseException:
        handle_cm.__exit__(*sys.exc_info())
        raise
    else:
        handle_cm.__exit__(None, None, None)

    total_elapsed = time.monotonic() - total_start
    return EnrolResult(
        gpt_guid=str(parsed.disk_guid),
        data_offset_bytes=data_off,
        silvasonic_gid=silv_gid,
        total_seconds=total_elapsed,
    )


@dataclass(frozen=True)
class BootloaderCardPlan:
    """Non-secret execution plan for ``provision.py bootloader-card`` (mass1 R9)."""

    device_path: str
    expected_real_path: str
    expected_model: str
    expected_serial: str
    expected_size_bytes: int
    expected_st_rdev: int
    expected_st_ino: int
    staging_dir: str
    files: tuple[str, ...]
    explicit_device: bool = True
    confirmed_serial: str | None = None
    confirmed_model: str | None = None
    confirmed_size_gib: str | None = None
    wipe: bool = False
    confirmed_wipe_serial: str | None = None
    unmount_desktop_mounts: bool = False
    expected_sector_size: int = table.SECTOR_SIZE
    check_inspected_contents: bool = True
    expected_children: tuple[disks.DiskChild, ...] = ()
    expected_mountpoints: tuple[str, ...] = ()
    expected_fstype: str = ""
    expected_contents_summary: str | None = None
    expected_diskseq: int | None = None
    expected_has_six_labels: bool = False
    expected_station_id: str | None = None
    expected_has_recordings: bool = False
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "schema_version": self.schema_version,
            "device_path": self.device_path,
            "expected_real_path": self.expected_real_path,
            "expected_model": self.expected_model,
            "expected_serial": self.expected_serial,
            "expected_size_bytes": self.expected_size_bytes,
            "expected_st_rdev": self.expected_st_rdev,
            "expected_st_ino": self.expected_st_ino,
            "staging_dir": self.staging_dir,
            "files": list(self.files),
            "explicit_device": self.explicit_device,
            "confirmed_serial": self.confirmed_serial,
            "confirmed_model": self.confirmed_model,
            "confirmed_size_gib": self.confirmed_size_gib,
            "wipe": self.wipe,
            "confirmed_wipe_serial": self.confirmed_wipe_serial,
            "unmount_desktop_mounts": self.unmount_desktop_mounts,
            "expected_sector_size": self.expected_sector_size,
            "check_inspected_contents": self.check_inspected_contents,
            "expected_children": [c.to_dict() for c in self.expected_children],
            "expected_mountpoints": list(self.expected_mountpoints),
            "expected_fstype": self.expected_fstype,
            "expected_contents_summary": self.expected_contents_summary,
            "expected_diskseq": self.expected_diskseq,
            "expected_has_six_labels": self.expected_has_six_labels,
            "expected_station_id": self.expected_station_id,
            "expected_has_recordings": self.expected_has_recordings,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> BootloaderCardPlan:
        """Validate and parse a :class:`BootloaderCardPlan` from JSON."""
        if doc.get("schema_version") != 1:
            raise WriterChildError(
                f"unsupported bootloader-card plan schema_version: {doc.get('schema_version')!r}"
            )
        raw_files = doc.get("files")
        if not isinstance(raw_files, list) or not all(
            isinstance(x, str) and bool(x) for x in raw_files
        ):
            raise WriterChildError("bootloader-card plan missing 'files' string list")

        def _req_str(key: str) -> str:
            val = doc.get(key)
            if not isinstance(val, str):
                raise WriterChildError(f"bootloader-card plan field {key!r} must be a string")
            return val

        def _req_int(key: str) -> int:
            val = doc.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(
                    f"bootloader-card plan field {key!r} must be a non-negative integer"
                )
            return val

        def _opt_str(key: str) -> str | None:
            val = doc.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise WriterChildError(
                    f"bootloader-card plan field {key!r} must be a string or null"
                )
            return val

        def _opt_int(key: str) -> int | None:
            val = doc.get(key)
            if val is None:
                return None
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(
                    f"bootloader-card plan field {key!r} must be a non-negative integer or null"
                )
            return val

        raw_children = doc.get("expected_children", ())
        if not isinstance(raw_children, (list, tuple)):
            raise WriterChildError("bootloader-card plan 'expected_children' must be a list")
        raw_mounts = doc.get("expected_mountpoints", ())
        if not isinstance(raw_mounts, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_mounts
        ):
            raise WriterChildError(
                "bootloader-card plan 'expected_mountpoints' must be a string list"
            )
        raw_fstype = doc.get("expected_fstype", "")
        if not isinstance(raw_fstype, str):
            raise WriterChildError("bootloader-card plan 'expected_fstype' must be a string")

        return cls(
            schema_version=1,
            device_path=_req_str("device_path"),
            expected_real_path=_req_str("expected_real_path"),
            expected_model=_req_str("expected_model"),
            expected_serial=_req_str("expected_serial"),
            expected_size_bytes=_req_int("expected_size_bytes"),
            expected_st_rdev=_req_int("expected_st_rdev"),
            expected_st_ino=_req_int("expected_st_ino"),
            staging_dir=_req_str("staging_dir"),
            files=tuple(raw_files),
            explicit_device=bool(doc.get("explicit_device", True)),
            confirmed_serial=_opt_str("confirmed_serial"),
            confirmed_model=_opt_str("confirmed_model"),
            confirmed_size_gib=_opt_str("confirmed_size_gib"),
            wipe=bool(doc.get("wipe", False)),
            confirmed_wipe_serial=_opt_str("confirmed_wipe_serial"),
            unmount_desktop_mounts=bool(doc.get("unmount_desktop_mounts", False)),
            expected_sector_size=(
                _req_int("expected_sector_size")
                if "expected_sector_size" in doc
                else table.SECTOR_SIZE
            ),
            check_inspected_contents=bool(doc.get("check_inspected_contents", True)),
            expected_children=tuple(disks.DiskChild.from_dict(c) for c in raw_children),
            expected_mountpoints=tuple(raw_mounts),
            expected_fstype=raw_fstype,
            expected_contents_summary=_opt_str("expected_contents_summary"),
            expected_diskseq=_opt_int("expected_diskseq"),
            expected_has_six_labels=bool(doc.get("expected_has_six_labels", False)),
            expected_station_id=_opt_str("expected_station_id"),
            expected_has_recordings=bool(doc.get("expected_has_recordings", False)),
        )


@dataclass(frozen=True)
class BootloaderCardResult:
    """Non-secret result emitted by the privileged child after writing a bootloader card (R9)."""

    files_written: tuple[str, ...]
    partition_offset_bytes: int
    partition_size_bytes: int
    total_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "files_written": list(self.files_written),
            "partition_offset_bytes": self.partition_offset_bytes,
            "partition_size_bytes": self.partition_size_bytes,
            "total_seconds": round(self.total_seconds, 4),
        }


def save_bootloader_card_plan(plan: BootloaderCardPlan, path: Path) -> None:
    """Write a non-secret :class:`BootloaderCardPlan` with mode ``0600`` and ``O_NOFOLLOW``."""
    _save_json_plan_file(plan.to_dict(), path)


def load_bootloader_card_plan(path: Path) -> BootloaderCardPlan:
    """Load and validate a :class:`BootloaderCardPlan` from *path*, refusing symlinks."""
    return BootloaderCardPlan.from_dict(_load_json_plan_file(path, label="bootloader-card plan"))


def _encode_single_fat32_mbr(start_lba: int, size_sectors: int) -> bytes:
    """Build a 512-byte MBR with one FAT32 LBA (``0x0C``) primary partition entry."""
    mbr = bytearray(table.SECTOR_SIZE)
    # Partition 1 entry at byte offset 446: status, CHS start, type 0x0C, CHS end, LBA, sectors.
    struct.pack_into(
        "<BBBBBBBBII",
        mbr,
        446,
        0x00,
        0xFE,
        0xFF,
        0xFF,
        _MBR_FAT32_LBA_TYPE,
        0xFE,
        0xFF,
        0xFF,
        start_lba,
        size_sectors,
    )
    mbr[510:512] = table.MBR_SIGNATURE
    return bytes(mbr)


def _clear_small_disk_tables(fd: int, disk_bytes: int, sector_size: int) -> None:
    """Zero sector 0 and primary/backup GPT header regions on *fd*."""
    ent_sectors = table.entry_array_sectors(sector_size)
    total_sectors = disk_bytes // sector_size
    zero_sector = b"\x00" * sector_size
    zero_entries = b"\x00" * (ent_sectors * sector_size)
    steps: list[tuple[int, bytes]] = [
        (0, zero_sector),
        (1 * sector_size, zero_sector),
        (2 * sector_size, zero_entries),
    ]
    if total_sectors > ent_sectors + 3:
        backup_hdr_lba = total_sectors - 1
        backup_ent_lba = backup_hdr_lba - ent_sectors
        steps.append((backup_ent_lba * sector_size, zero_entries))
        steps.append((backup_hdr_lba * sector_size, zero_sector))
    for off, payload in steps:
        _pwrite_all(fd, payload, off)
        os.fsync(fd)


def execute_bootloader_card_plan(
    plan: BootloaderCardPlan,
    *,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _blkrrpart_fn: BlkrrpartFn | None = None,
) -> BootloaderCardResult:
    """Write a reusable Pi 5 FAT32 bootloader recovery card protected by ``write`` refusals (R9)."""

    def _report(line: str) -> None:
        if progress_fn is not None:
            progress_fn(line)

    total_start = time.monotonic()
    with _pre_write_refusal_guard(plan.device_path):
        disks.verify_symlink_unchanged(
            Path(plan.device_path),
            expected_real_path=plan.expected_real_path,
            expected_st_rdev=plan.expected_st_rdev,
            expected_st_ino=plan.expected_st_ino,
        )
    real_path = Path(plan.expected_real_path)
    staging_dir = Path(plan.staging_dir)

    handle_cm = _exclusive_device_handle(
        real_path,
        expected_st_rdev=plan.expected_st_rdev,
        expected_st_ino=plan.expected_st_ino,
        allow_regular_file=_allow_sparse_file_for_tests,
        defer_oexcl_on_ebusy=plan.unmount_desktop_mounts,
    )
    with _pre_write_refusal_guard(plan.device_path):
        handle = handle_cm.__enter__()
    write_started = False
    try:
        with _pre_write_refusal_guard(plan.device_path):
            # Re-verify every write safety refusal (skip only station 64 GB RULE_MIN_SIZE,
            # replaced below by the 66 MiB small bootloader card floor).
            disk, _layout, _probe = _child_reverify_medium(
                plan,
                handle=handle,
                facts_reader=facts_reader,
                unmount_runner=unmount_runner,
                redactor=redactor,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
                _skip_checks_for_tests=frozenset({disks.RULE_MIN_SIZE}),
            )
            if disk.size_bytes < BOOTLOADER_CARD_MIN_DISK_BYTES:
                raise disks.DiskRefusalError(
                    disks.RULE_MIN_SIZE,
                    f"{disk.path} ({disk.size_bytes / table.MIB:.1f} MiB) is smaller than "
                    f"minimum {BOOTLOADER_CARD_MIN_DISK_BYTES // table.MIB} MiB for a bootloader "
                    "card",
                )
            for fname in plan.files:
                if "/" in fname or "\\" in fname or fname in {".", ".."}:
                    raise WriterChildError(f"invalid bootloader card filename: {fname!r}")
                if not (staging_dir / fname).is_file():
                    raise WriterChildError(f"staged bootloader card file missing: {fname}")
            disks.verify_symlink_unchanged(
                Path(plan.device_path),
                expected_real_path=plan.expected_real_path,
                expected_st_rdev=plan.expected_st_rdev,
                expected_st_ino=plan.expected_st_ino,
            )

        # Step 1: clear sector 0 / GPT + BLKRRPART.
        write_started = True
        _report(CHILD_WRITE_STARTED_MARKER)
        _clear_small_disk_tables(handle.fd, disk.size_bytes, disk.logical_sector_size)
        if handle.is_blk or _blkrrpart_fn is not None:
            reread = _blkrrpart_fn if _blkrrpart_fn is not None else _default_blkrrpart
            reread(handle.fd, real_path)
            post_disks = facts_reader()
            for post_d in post_disks:
                if post_d.real_path == disk.real_path and post_d.children:
                    part_names = [c.name for c in post_d.children]
                    raise PartitionRereadError(
                        f"kernel still lists old partition(s) after BLKRRPART on {real_path}: "
                        f"{', '.join(part_names)}"
                    )

        # Step 2: FAT32 at offset 1 MiB, size 64 MiB (1 sector/cluster -> valid FAT32).
        part_off = BOOTLOADER_CARD_PART_OFFSET_BYTES
        part_size = BOOTLOADER_CARD_PART_SIZE_BYTES
        mkfs_cmd = filesystems.mkfs_vfat_args(
            real_path,
            label=BOOTLOADER_CARD_VOLUME_LABEL,
            fat_bits=32,
            sectors_per_cluster=1,
            offset_bytes=part_off,
            size_bytes=part_size,
            sector_size=disk.logical_sector_size,
        )
        mcopy_img = filesystems.mcopy_target(real_path, offset_bytes=part_off)
        with handle.yield_to_external_tool():
            p_vfat = _run_tool(mkfs_cmd, redactor=redactor)
            if p_vfat.returncode != 0:
                err = p_vfat.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mkfs.vfat failed on bootloader card: {err}")
            for fname in plan.files:
                src_file = staging_dir / fname
                p_cp = _run_tool(
                    ["mcopy", "-i", mcopy_img, str(src_file), f"::/{fname}"],
                    redactor=redactor,
                )
                if p_cp.returncode != 0:
                    err = p_cp.stderr.decode("utf-8", errors="replace").strip()
                    raise WriterChildError(f"mcopy failed for {fname}: {err}")

        # Step 3: uncached read-back of every file byte-for-byte.
        _drop_page_cache(handle.fd, part_off, part_size)
        with handle.yield_to_external_tool():
            for fname in plan.files:
                expected_bytes = (staging_dir / fname).read_bytes()
                p_mt = _run_tool(
                    ["mtype", "-i", mcopy_img, f"::/{fname}"],
                    redactor=redactor,
                )
                if p_mt.returncode != 0 or p_mt.stdout != expected_bytes:
                    raise ReadbackError(f"bootloader card read-back mismatch for {fname}")

        # Step 4: write single-partition MBR at sector 0 strictly last, then read back.
        start_lba = part_off // disk.logical_sector_size
        size_sectors = part_size // disk.logical_sector_size
        mbr_bytes = _encode_single_fat32_mbr(start_lba, size_sectors)
        _pwrite_all(handle.fd, mbr_bytes, 0)
        _drop_page_cache(handle.fd, 0, disk.logical_sector_size)
        got_mbr = os.pread(handle.fd, disk.logical_sector_size, 0)
        if got_mbr != mbr_bytes:
            raise ReadbackError("bootloader card MBR sector 0 read-back mismatch")
    except disks.DiskRefusalError as exc:
        handle_cm.__exit__(*sys.exc_info())
        if write_started:
            raise WriterChildError(
                f"bootloader card write interrupted on {plan.device_path}: {exc}"
            ) from exc
        raise
    except BaseException:
        handle_cm.__exit__(*sys.exc_info())
        raise
    else:
        handle_cm.__exit__(None, None, None)

    return BootloaderCardResult(
        files_written=plan.files,
        partition_offset_bytes=BOOTLOADER_CARD_PART_OFFSET_BYTES,
        partition_size_bytes=BOOTLOADER_CARD_PART_SIZE_BYTES,
        total_seconds=time.monotonic() - total_start,
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="writer_child.py",
        description="Privileged Silvasonic disk inspector and writer child (invoked via sudo).",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--plan",
        help="Path to the non-secret WritePlan JSON file inside the 0700 RAM staging directory.",
    )
    group.add_argument(
        "--enrol-plan",
        help="Path to the non-secret EnrolPlan JSON file inside the 0700 RAM staging directory.",
    )
    group.add_argument(
        "--bootloader-card-plan",
        help="Path to the non-secret BootloaderCardPlan JSON file inside the 0700 RAM directory.",
    )
    group.add_argument(
        "--inspect",
        help="Device path to inspect read-only before confirmation (writes nothing).",
    )
    parser.add_argument(
        "--watch-stdin",
        action="store_true",
        help="Exit promptly if stdin hits EOF or receives STOP (parent death / 2nd Ctrl-C).",
    )
    parser.add_argument(
        "--ignore-sigint",
        action="store_true",
        help="Ignore SIGINT so first Ctrl-C in write-many lets running media finish.",
    )
    return parser


def start_parent_stdin_watcher() -> threading.Thread:
    """Watch FD 0 for EOF or ``STOP`` so this worker ends with ``provision.py`` (H1, M5).

    Works even when ``sudo`` sits between ``provision.py`` and ``writer_child.py``
    and survives ``provision.py``'s death or refuses ``SIGTERM`` from an unprivileged
    parent. When triggered, terminates this worker's own process group (including any
    active ``lsblk``/``mke2fs``/``debugfs`` child) before exiting.
    """

    def _watch() -> None:
        while True:
            try:
                chunk = os.read(0, 64)
            except OSError:
                chunk = b""
            if not chunk or b"STOP" in chunk:
                my_pid = os.getpid()
                with contextlib.suppress(OSError):
                    if os.getpgrp() == my_pid:
                        os.killpg(my_pid, signal.SIGTERM)
                    else:
                        os.kill(my_pid, signal.SIGTERM)
                time.sleep(0.1)
                with contextlib.suppress(OSError):
                    if os.getpgrp() == my_pid:
                        os.killpg(my_pid, signal.SIGKILL)
                os._exit(128 + signal.SIGTERM)

    thr = threading.Thread(target=_watch, name="silvasonic-stdin-watcher", daemon=True)
    thr.start()
    return thr


_PR_SET_PDEATHSIG: int = 1


def install_parent_death_signal(sig: int = signal.SIGTERM) -> bool:
    """Ask the Linux kernel to send *sig* when the parent process exits (mass1 R12).

    Guards against the ``fork``/``prctl`` race by recording ``os.getppid()``
    before calling ``prctl(PR_SET_PDEATHSIG, sig)`` and exiting immediately if
    the parent already disappeared in the meantime.
    """
    if sys.platform != "linux":
        return False
    initial_ppid = os.getppid()
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        prctl.restype = ctypes.c_int
        rc = prctl(_PR_SET_PDEATHSIG, ctypes.c_ulong(sig), 0, 0, 0)
    except OSError:
        return False
    if rc != 0:
        return False
    # If the parent exited before prctl ran, our parent PID changed (typically to 1 or a subreaper).
    if os.getppid() != initial_ppid:
        raise SystemExit(128 + sig)
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for privileged ``writer_child.py`` modes via ``sudo``.

    Supports ``--inspect``, ``--plan``, ``--enrol-plan``, and
    ``--bootloader-card-plan``. Always enforces real block-device mode
    (``_allow_sparse_file_for_tests=False``).
    """
    install_parent_death_signal()
    args = _build_cli_parser().parse_args(argv)
    if args.ignore_sigint:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    stdin_is_pipe = False
    with contextlib.suppress(OSError):
        stdin_is_pipe = stat.S_ISFIFO(os.fstat(0).st_mode)
    if args.watch_stdin or stdin_is_pipe:
        with contextlib.suppress(OSError):
            os.setpgrp()
        start_parent_stdin_watcher()
    redactor = SecretRedactor()
    try:
        if args.inspect is not None:
            inspection = inspect_target_disk(
                Path(args.inspect),
                redactor=redactor,
                _allow_sparse_file_for_tests=False,
            )
            print(json.dumps(inspection.to_dict(), sort_keys=True))
            return 0
        if args.enrol_plan is not None:
            enrol_plan = load_enrol_plan(Path(args.enrol_plan))
            enrol_res = execute_enrol_plan(
                enrol_plan,
                redactor=redactor,
                progress_fn=lambda line: print(redactor.redact(line), file=sys.stderr, flush=True),
                _allow_sparse_file_for_tests=False,
            )
            print(json.dumps(enrol_res.to_dict(), sort_keys=True))
            return 0
        if args.bootloader_card_plan is not None:
            card_plan = load_bootloader_card_plan(Path(args.bootloader_card_plan))
            card_res = execute_bootloader_card_plan(
                card_plan,
                redactor=redactor,
                progress_fn=lambda line: print(redactor.redact(line), file=sys.stderr, flush=True),
                _allow_sparse_file_for_tests=False,
            )
            print(json.dumps(card_res.to_dict(), sort_keys=True))
            return 0
        plan = load_write_plan(Path(args.plan))
        result = execute_write_plan(
            plan,
            redactor=redactor,
            progress_fn=lambda line: print(redactor.redact(line), file=sys.stderr, flush=True),
            _allow_sparse_file_for_tests=False,
        )
        print(json.dumps(result.to_dict(), sort_keys=True))
        return 0
    except disks.DiskRefusalError as exc:
        clean_detail = redactor.redact(str(exc).removeprefix(f"[{exc.rule}] "))
        print(
            json.dumps({"refusal_rule": exc.rule, "detail": clean_detail}, sort_keys=True),
            flush=True,
        )
        print(f"writer_child error: {redactor.redact(str(exc))}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"writer_child error: {redactor.redact(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
