"""Rootless A/B slot rehearsal disk builder, image preparer, and VM harness (ADR-0044 §5).

Implements the rehearsal module of ADR-0044 §5.2 to §5.5 and §5.7 (cases 1, 2,
3, 7, 8, and 13, and the shared foundation for cases 4, 5, 6, 10, and 11):

- Builds a 6-partition GPT disk of ADR-0044 §5.2 (``bootsel``, ``data``,
  ``boot-a``, ``boot-b``, ``root-a``, ``root-b``) from built slot images and a
  freshly seeded ``data`` partition **without root, without Podman, and without
  downloads** using ``sfdisk``, ``mkfs.vfat``, ``mcopy``, ``mke2fs``, and
  ``debugfs -w``.
- Adapts built slot images for the VM rig rootlessly via ``debugfs -w``:
  wires the rig's boot channel (``vm_boot_channel.py``) behind
  ``/usr/local/sbin/reboot``, adds ``SILVASONIC_SLOT_DT_ROOT`` and
  ``SILVASONIC_SLOT_PLATFORM`` drop-ins (plus ``ExecCondition`` on
  ``silvasonic-slot-confirm.service`` on non-DT ``amd64``), installs the
  virtual USB microphone under ``vm-usb-mic.service`` (never named
  ``silvasonic-*``), and seeds ``/etc/machine-id`` on slot A.
- Generates ephemeral X.509 signing certificates at run time (never committed).
- Creates instant per-case disk overlays (QCOW2 backing overlays or CoW/sparse
  raw copies where host-side fault injection uses ``debugfs -w`` / ``mtools``).
- Provides pure, unit-tested evaluators for Case 1 (read-only boot guest
  report), Case 2 (every non-``image``/non-``absent`` row of
  ``deploy/image/persistence.tsv``), R9 (parallel VM worker cap), and R12
  (virtual USB microphone segment finished after the last boot).
"""

from __future__ import annotations

import base64
import contextlib
import csv
import dataclasses
import datetime as dt
import hashlib
import importlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from silvasonic.test_utils.station_box.bundle import (
    BundleInfo,
    compute_bundle_content_key,
    host_arch,
)
from silvasonic.test_utils.station_vm.audio import (
    DEFAULT_SIGNAL_AMPLITUDE,
    DEFAULT_SIGNAL_FREQ_HZ,
    DEFAULT_USB_MIC,
    USB_MIC_UNIT,
    UsbMicSpec,
    render_usb_mic_service_unit,
)
from silvasonic.test_utils.station_vm.bundles import ensure_vm_bundles
from silvasonic.test_utils.station_vm.disk_io import (
    GPT_TYPE_BASIC_DATA,
    GPT_TYPE_LINUX_FS,
    copy_sparse_file,
    detect_disk_format,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
)
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR, VmError
from silvasonic.test_utils.station_vm.firmware import (
    BootPlan,
    OnInvalidBootPartition,
    render_autoboot_txt,
    resolve_boot_plan,
)
from silvasonic.test_utils.station_vm.firmware_vm import FirmwareStationVm, GuestExitRecord
from silvasonic.test_utils.station_vm.image import ensure_ssh_keypair
from silvasonic.test_utils.station_vm.legacy_station import ensure_fixed_ssh_host_keys
from silvasonic.test_utils.station_vm.vm import VmCommandResult, build_ssh_cmd

#: Environment variable pointing at a prepared slot rehearsal directory (skips default lookup).
VM_SLOT_REHEARSAL_DIR_ENV: str = "SILVASONIC_VM_SLOT_DIR"

#: Environment variable overriding parallel VM workers for the slot rehearsal suite (R9).
VM_SLOT_WORKERS_ENV: str = "SILVASONIC_VM_SLOT_WORKERS"

#: Memory per running rehearsal guest in MiB (R9: 2 GiB per guest).
VM_SLOT_RAM_MIB: int = 2048

#: Hard upper bound on concurrent rehearsal guests (R9: at most four guests).
VM_SLOT_MAX_PARALLEL_GUESTS: int = 4

#: Default deterministic 32-hex machine-id for the VM slot rehearsal station.
DEFAULT_MACHINE_ID: str = "0123456789abcdef0123456789abcdef"

#: Default station hostname seeded onto /data/host/hostname.
DEFAULT_VM_HOSTNAME: str = "silvasonic-vm"

#: Default Gateway login credentials seeded onto /data/identity/gateway.env.
DEFAULT_GATEWAY_USER: str = "vm"
DEFAULT_GATEWAY_PASSWORD_HASH: str = "$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa"

#: MiB in bytes.
MIB: int = 1024 * 1024

#: Platform token per architecture matching ``scripts/build_image.py::ARCH_PROFILES``.
ARCH_TO_PLATFORM: dict[str, str] = {
    "amd64": "vm-amd64",
    "arm64": "rpi5-arm64",
}

#: Fixed numeric accounts matching ADR-0044 §5.3 and ``scripts/build_image.py::FIXED_ACCOUNTS``.
FIXED_UIDS: dict[str, int] = {
    "root": 0,
    "silvasonic": 450,
    "caddy": 451,
    "systemd-timesync": 452,
    "station": 1000,
}
FIXED_GIDS: dict[str, int] = {
    "root": 0,
    "silvasonic": 450,
    "caddy": 451,
    "systemd-timesync": 452,
    "systemd-journal": 453,
    "station": 1000,
}

#: Required enabled systemd units verified in the booted guest for Case 1 (ADR-0044 §5.3, R2, R3).
CASE1_REQUIRED_ENABLED_UNITS: dict[str, str] = {
    "silvasonic.target": "multi-user.target.wants",
    "caddy.service": "multi-user.target.wants",
    "NetworkManager.service": "multi-user.target.wants",
    "ssh.service": "multi-user.target.wants",
    "systemd-timesyncd.service": "sysinit.target.wants",
    "silvasonic-hostname.service": "sysinit.target.wants",
    "silvasonic-wifi-country.service": "multi-user.target.wants",
    "silvasonic-wifi-watchdog.timer": "timers.target.wants",
    "silvasonic-slot-guard.service": "multi-user.target.wants",
    "silvasonic-slot-confirm.service": "multi-user.target.wants",
    "silvasonic-slot-deadline.timer": "timers.target.wants",
    "silvasonic-slot-outer-deadline.timer": "sysinit.target.wants",
}

#: Complete set of non-``image``/non-``absent`` rows from ``deploy/image/persistence.tsv`` (R4).
#: Keyed by ``(kind, data_rel, target_path)``. Any new row added to ``persistence.tsv`` that is
#: not ``image`` or ``absent`` MUST be added here and verified by Case 2, or tests fail loudly.
KNOWN_PERSISTENCE_ROWS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("bind", "silvasonic", "/var/lib/silvasonic"),
        ("data_only", "update", ""),
        (
            "bind",
            "host/NetworkManager/system-connections",
            "/etc/NetworkManager/system-connections",
        ),
        ("bind", "host/NetworkManager/state", "/var/lib/NetworkManager"),
        ("bind", "host/rfkill", "/var/lib/systemd/rfkill"),
        ("oneshot", "host/wifi-country", ""),
        ("config_path", "host/ssh", ""),
        ("config_path", "host/ssh/authorized_keys", ""),
        ("bind", "host/home", "/home"),
        ("oneshot", "host/hostname", ""),
        ("converted_unused", "host/timezone", ""),
        ("seeded", "host/machine-id", "/etc/machine-id"),
        ("bind", "host/journal", "/var/log/journal"),
        ("bind", "host/timesync", "/var/lib/systemd/timesync"),
        ("bind", "host/caddy", "/var/lib/caddy"),
        ("bind", "identity", "/etc/silvasonic"),
        ("volatile", "", ""),
    }
)

_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_CHUNK_BYTES = 1024 * 1024
_SLOT_UNIT_DROPIN_NAMES: tuple[str, ...] = (
    "silvasonic-slot-guard.service",
    "silvasonic-slot-confirm.service",
    "silvasonic-slot-deadline.service",
    "silvasonic-slot-outer-deadline.service",
)


# ── Data classes ──────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class SlotDiskLayout:
    """Six-partition GPT disk geometry matching ADR-0044 §5.2."""

    bootsel_mib: int = 512
    data_mib: int = 3072
    boot_mib: int = 512
    root_mib: int = 12288

    def partitions(self) -> tuple[tuple[int, str, int, str], ...]:
        """Return ``(index, label, size_mib, gpt_type_guid)`` in §5.2 partition order."""
        return (
            (1, "bootsel", self.bootsel_mib, GPT_TYPE_BASIC_DATA),
            # Basic data, so that the firmware counts it and boot-a stays its partition 3.
            (2, "data", self.data_mib, GPT_TYPE_BASIC_DATA),
            (3, "boot-a", self.boot_mib, GPT_TYPE_BASIC_DATA),
            (4, "boot-b", self.boot_mib, GPT_TYPE_BASIC_DATA),
            (5, "root-a", self.root_mib, GPT_TYPE_LINUX_FS),
            (6, "root-b", self.root_mib, GPT_TYPE_LINUX_FS),
        )

    def partition_offsets_mib(self) -> dict[str, tuple[int, int]]:
        """Return ``{label: (start_mib, size_mib)}`` starting at 1 MiB."""
        offsets: dict[str, tuple[int, int]] = {}
        cursor = 1
        for _idx, label, size_mib, _tguid in self.partitions():
            offsets[label] = (cursor, size_mib)
            cursor += size_mib
        return offsets

    @property
    def total_mib(self) -> int:
        """Total virtual disk size in MiB including 1 MiB header + 2 MiB backup GPT margin."""
        return 1 + sum(size for _i, _l, size, _t in self.partitions()) + 2

    @property
    def total_bytes(self) -> int:
        """Total virtual disk size in bytes."""
        return self.total_mib * MIB


#: Production ADR-0044 §5.2 layout (sparse virtual ~28.5 GiB).
DEFAULT_SLOT_DISK_LAYOUT = SlotDiskLayout()


@dataclasses.dataclass(frozen=True)
class PersistenceRow:
    """One parsed row of ``deploy/image/persistence.tsv``."""

    adr_item: str
    kind: str
    data_rel: str
    target_path: str
    owner: str
    group: str
    mode: int | None
    mount_dep_units: tuple[str, ...]
    notes: str

    @property
    def key(self) -> tuple[str, str, str]:
        """Stable identifying key ``(kind, data_rel, target_path)``."""
        return (self.kind, self.data_rel, self.target_path)


@dataclasses.dataclass(frozen=True)
class SigningKeyPair:
    """Ephemeral X.509 signing key and self-signed PEM certificate (never committed)."""

    key_path: Path
    cert_path: Path
    cert_sha256: str


@dataclasses.dataclass(frozen=True)
class SlotImageMeta:
    """Metadata of one prepared slot image (``boot.img`` + ``root.img``)."""

    boot_img: Path
    root_img: Path
    release: str
    platform: str
    schema_head: int
    built_at: str
    boot_size_bytes: int
    boot_sha256: str
    root_size_bytes: int
    root_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize metadata to a JSON-safe dictionary."""
        return {
            "boot_img": str(self.boot_img),
            "root_img": str(self.root_img),
            "release": self.release,
            "platform": self.platform,
            "schema_head": self.schema_head,
            "built_at": self.built_at,
            "boot_size_bytes": self.boot_size_bytes,
            "boot_sha256": self.boot_sha256,
            "root_size_bytes": self.root_size_bytes,
            "root_sha256": self.root_sha256,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> SlotImageMeta:
        """Deserialize metadata from JSON."""
        return cls(
            boot_img=Path(str(doc["boot_img"])),
            root_img=Path(str(doc["root_img"])),
            release=str(doc["release"]),
            platform=str(doc["platform"]),
            schema_head=int(doc["schema_head"]),
            built_at=str(doc["built_at"]),
            boot_size_bytes=int(doc["boot_size_bytes"]),
            boot_sha256=str(doc["boot_sha256"]),
            root_size_bytes=int(doc["root_size_bytes"]),
            root_sha256=str(doc["root_sha256"]),
        )


@dataclasses.dataclass(frozen=True)
class PreparedSlotRehearsal:
    """All pre-built offline artifacts required by ``tests/vm/test_slot_rehearsal.py``."""

    arch: str
    platform: str
    rehearsal_dir: Path
    base_disk: Path
    ssh_private_key: Path
    ssh_public_key: Path
    host_keys_dir: Path
    signing_cert: Path
    signing_key: Path
    foreign_cert: Path
    foreign_key: Path
    image_a: SlotImageMeta
    image_b_same: SlotImageMeta
    image_b_schema: SlotImageMeta
    bundle_b_same: Path
    bundle_b_schema: Path
    bundle_unsigned: Path
    bundle_foreign: Path
    bundle_tampered: Path
    machine_id: str
    hostname: str


# ── Parallel worker calculation (R9) ──────────────────────────────────────────


def read_host_available_ram_bytes(*, meminfo_path: Path = Path("/proc/meminfo")) -> int:
    """Return host available RAM in bytes (``MemAvailable``, fallback ``MemTotal``)."""
    try:
        text = meminfo_path.read_text(encoding="utf-8")
    except OSError:
        return 4 * 1024 * MIB
    values_kib: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            values_kib[parts[0].rstrip(":")] = int(parts[1])
    kib = values_kib.get("MemAvailable") or values_kib.get("MemTotal") or (4 * 1024 * 1024)
    return kib * 1024


def compute_parallel_vm_workers(
    *,
    available_ram_bytes: int | None = None,
    ram_per_guest_mib: int = VM_SLOT_RAM_MIB,
    host_headroom_mib: int = 2048,
    max_guests: int = VM_SLOT_MAX_PARALLEL_GUESTS,
    env: Mapping[str, str] | None = None,
) -> int:
    """Compute concurrent VM guest count bounded by host RAM and ``max_guests`` (R9)."""
    source = os.environ if env is None else env
    raw_override = source.get(VM_SLOT_WORKERS_ENV, "").strip()
    if raw_override:
        try:
            parsed = int(raw_override)
        except ValueError as exc:
            raise VmError(f"invalid {VM_SLOT_WORKERS_ENV}={raw_override!r}") from exc
        return max(1, min(max_guests, parsed))

    avail = (
        read_host_available_ram_bytes()
        if available_ram_bytes is None
        else max(0, available_ram_bytes)
    )
    avail_mib = avail // MIB
    usable_mib = max(0, avail_mib - host_headroom_mib)
    by_ram = usable_mib // max(1, ram_per_guest_mib)
    return max(1, min(max_guests, by_ram))


# ── Low-level helpers ─────────────────────────────────────────────────────────


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise VmError(f"required host tool {name!r} not found on PATH")
    return found


def _run_tool(
    cmd: Sequence[str],
    *,
    input_text: str | None = None,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
    context: str = "",
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(c) for c in cmd],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=dict(env) if env is not None else None,
        check=False,
    )
    if proc.returncode != 0:
        label = context or " ".join(str(c) for c in cmd[:3])
        raise VmError(
            f"{label} failed (exit {proc.returncode}):\n"
            f"STDOUT: {proc.stdout[-1500:].strip()}\n"
            f"STDERR: {proc.stderr[-1500:].strip()}"
        )
    return proc


def _copy_sparse_or_reflink(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    cp_bin = shutil.which("cp")
    if cp_bin is not None:
        proc = subprocess.run(
            [cp_bin, "--reflink=auto", "--sparse=always", str(src), str(dst)],
            capture_output=True,
            text=True,
            timeout=300.0,
            check=False,
        )
        if proc.returncode == 0 and dst.is_file():
            return dst
        dst.unlink(missing_ok=True)
    return copy_sparse_file(src, dst)


def _run_debugfs_script(
    spec: str,
    commands: Sequence[str],
    *,
    ignore_mkdir_exists: bool = True,
    ignore_rm_missing: bool = True,
) -> str:
    """Execute ``debugfs -w`` commands on ``spec`` and fail loudly on unexpected errors."""
    debugfs = _require_tool("debugfs")
    script = "\n".join(commands) + "\n"
    proc = subprocess.run(
        [debugfs, "-w", spec],
        input=script,
        capture_output=True,
        text=True,
        timeout=300.0,
        check=False,
    )
    err_lines: list[str] = []
    for raw_line in proc.stderr.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("debugfs "):
            continue
        if ignore_mkdir_exists and (
            "Ext2 directory already exists" in line or "Ext2 file already exists" in line
        ):
            continue
        if ignore_rm_missing and "File not found by ext2_lookup" in line and line.startswith("rm:"):
            continue
        err_lines.append(line)
    if proc.returncode != 0 or err_lines:
        raise VmError(f"debugfs -w {spec} failed (rc={proc.returncode}): {'; '.join(err_lines)}")
    return proc.stdout


def _check_ext4_clean(image_path: Path) -> None:
    e2fsck = shutil.which("e2fsck")
    if e2fsck is None:
        return
    proc = subprocess.run(
        [e2fsck, "-fn", str(image_path)],
        capture_output=True,
        text=True,
        timeout=120.0,
        check=False,
    )
    if proc.returncode != 0:
        raise VmError(
            f"e2fsck -fn failed on {image_path} (exit {proc.returncode}): "
            f"{proc.stdout.strip()} {proc.stderr.strip()}"
        )


# ── Persistence table loader (R4) ─────────────────────────────────────────────


def load_persistence_rows(persistence_path: Path) -> tuple[PersistenceRow, ...]:
    """Parse ``deploy/image/persistence.tsv`` into :class:`PersistenceRow` objects."""
    if not persistence_path.is_file():
        raise VmError(f"persistence table not found: {persistence_path}")
    raw_lines = [
        line
        for line in persistence_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not raw_lines:
        raise VmError(f"persistence table is empty: {persistence_path}")
    reader = csv.DictReader(raw_lines, delimiter="\t")
    rows: list[PersistenceRow] = []
    for row in reader:
        mode_raw = (row.get("mode") or "").strip()
        dep_raw = (row.get("mount_dep_units") or "").strip()
        rows.append(
            PersistenceRow(
                adr_item=(row.get("adr_item") or "").strip(),
                kind=(row.get("kind") or "").strip(),
                data_rel=(row.get("data_rel") or "").strip().strip("/"),
                target_path=(row.get("target_path") or "").strip(),
                owner=(row.get("owner") or "").strip(),
                group=(row.get("group") or "").strip(),
                mode=int(mode_raw, 8) if mode_raw else None,
                mount_dep_units=tuple(u.strip() for u in dep_raw.split(",") if u.strip()),
                notes=(row.get("notes") or "").strip(),
            )
        )
    return tuple(rows)


def validate_persistence_table_coverage(persistence_path: Path) -> tuple[PersistenceRow, ...]:
    """Return every non-``image``/non-``absent`` row and fail loudly on unknown rows (R4)."""
    rows = load_persistence_rows(persistence_path)
    active = tuple(r for r in rows if r.kind not in {"image", "absent"})
    actual_keys = {r.key for r in active}
    unknown = sorted(actual_keys - KNOWN_PERSISTENCE_ROWS)
    if unknown:
        raise VmError(
            f"persistence.tsv contains rows Case 2 does not know how to verify: {unknown}"
        )
    missing = sorted(KNOWN_PERSISTENCE_ROWS - actual_keys)
    if missing:
        raise VmError(f"persistence.tsv is missing expected rows known to Case 2: {missing}")
    return active


# ── Ephemeral signing certificate (R2) ────────────────────────────────────────


def _cert_has_remaining_validity(cert_path: Path, *, min_remaining_seconds: int) -> bool:
    """Return True if ``cert_path`` stays valid for at least ``min_remaining_seconds``."""
    openssl = shutil.which("openssl")
    if openssl is None or not cert_path.is_file():
        return False
    proc = subprocess.run(
        [
            openssl,
            "x509",
            "-in",
            str(cert_path),
            "-noout",
            "-checkend",
            str(max(0, min_remaining_seconds)),
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    return proc.returncode == 0


def ensure_ephemeral_signing_cert(
    key_dir: Path,
    *,
    common_name: str = "Silvasonic VM Slot Test Signer",
    days: int = 30,
    min_remaining_days: int = 7,
) -> SigningKeyPair:
    """Create (or reuse if still valid) a runtime-only RSA-2048 X.509 signing keypair."""
    key_dir.mkdir(parents=True, exist_ok=True)
    key_path = key_dir / "signing-key.pem"
    cert_path = key_dir / "signing-cert.pem"
    min_sec = max(0, min_remaining_days) * 86400
    if (
        key_path.is_file()
        and cert_path.is_file()
        and _cert_has_remaining_validity(cert_path, min_remaining_seconds=min_sec)
    ):
        os.chmod(key_path, 0o600)
        return SigningKeyPair(
            key_path=key_path,
            cert_path=cert_path,
            cert_sha256=_sha256_file(cert_path),
        )

    openssl = _require_tool("openssl")
    key_path.unlink(missing_ok=True)
    cert_path.unlink(missing_ok=True)
    _run_tool(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            str(days),
            "-subj",
            f"/CN={common_name}",
        ],
        context="openssl req -x509",
    )
    os.chmod(key_path, 0o600)
    os.chmod(cert_path, 0o644)
    return SigningKeyPair(
        key_path=key_path,
        cert_path=cert_path,
        cert_sha256=_sha256_file(cert_path),
    )


# ── Rootless data partition builder (R1) ──────────────────────────────────────


def _build_initial_state_json(
    *,
    slot_a: SlotImageMeta,
    slot_b: SlotImageMeta | None,
    confirmed_slot: Literal["a", "b"] = "a",
) -> dict[str, Any]:
    now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _rec(slot: Literal["a", "b"], meta: SlotImageMeta | None) -> dict[str, Any]:
        if meta is None:
            return {
                "slot": slot,
                "status": "empty",
                "kind": "image",
                "confirmed_once": False,
                "release": None,
                "platform": None,
                "schema_head": None,
                "built_at": None,
                "boot_size_bytes": None,
                "boot_sha256": None,
                "root_size_bytes": None,
                "root_sha256": None,
                "bundle_name": None,
                "bundle_sha256": None,
            }
        is_confirmed = slot == confirmed_slot
        return {
            "slot": slot,
            "status": "confirmed" if is_confirmed else "written",
            "kind": "image",
            "confirmed_once": is_confirmed,
            "release": meta.release,
            "platform": meta.platform,
            "schema_head": meta.schema_head,
            "built_at": meta.built_at,
            "boot_size_bytes": meta.boot_size_bytes,
            "boot_sha256": meta.boot_sha256,
            "root_size_bytes": meta.root_size_bytes,
            "root_sha256": meta.root_sha256,
            "bundle_name": None,
            "bundle_sha256": None,
        }

    return {
        "schema_version": 1,
        "confirmed_slot": confirmed_slot,
        "slots": {"a": _rec("a", slot_a), "b": _rec("b", slot_b)},
        "pending_trial": None,
        "pending_finalize": None,
        "pending_install_log": None,
        "last_updated_at": now_iso,
    }


def build_data_partition_image(
    output_path: Path,
    *,
    size_mib: int,
    persistence_path: Path,
    ssh_login_pub: Path,
    host_keys_dir: Path,
    slot_a_meta: SlotImageMeta,
    slot_b_meta: SlotImageMeta | None = None,
    machine_id: str = DEFAULT_MACHINE_ID,
    hostname: str = DEFAULT_VM_HOSTNAME,
    wifi_country: str | None = None,
    gateway_user: str = DEFAULT_GATEWAY_USER,
    gateway_password_hash: str = DEFAULT_GATEWAY_PASSWORD_HASH,
) -> Path:
    """Create a seeded ext4 ``data`` partition image completely without root or Podman (R1)."""
    cleaned_mid = machine_id.strip().lower()
    if not _MACHINE_ID_RE.fullmatch(cleaned_mid):
        raise VmError(f"invalid machine_id: {machine_id!r}")
    if not ssh_login_pub.is_file():
        raise VmError(f"SSH login public key missing: {ssh_login_pub}")

    rows = load_persistence_rows(persistence_path)
    mke2fs = _require_tool("mke2fs")
    ensure_fixed_ssh_host_keys(host_keys_dir)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_path.parent, prefix=".data-stage-") as td:
        stage = Path(td)
        # Track explicit (uid, gid, octal_mode_with_ftype) for every ext4 inode.
        inode_attrs: dict[str, tuple[int, int, int]] = {"/": (0, 0, 0o040755)}

        def _mkdir(rel: str, *, uid: int = 0, gid: int = 0, mode: int = 0o755) -> Path:
            clean = rel.strip("/")
            cur = Path()
            for part in Path(clean).parts:
                cur = cur / part
                p = stage / cur
                p.mkdir(exist_ok=True)
                key = "/" + cur.as_posix()
                inode_attrs.setdefault(key, (0, 0, 0o040755))
            inode_attrs["/" + clean] = (uid, gid, 0o040000 | mode)
            return stage / clean

        def _write_file(
            rel: str,
            data: bytes,
            *,
            uid: int = 0,
            gid: int = 0,
            mode: int = 0o644,
        ) -> Path:
            clean = rel.strip("/")
            parent_rel = Path(clean).parent.as_posix()
            if parent_rel and parent_rel != ".":
                _mkdir(parent_rel)
            dest = stage / clean
            dest.write_bytes(data)
            inode_attrs["/" + clean] = (uid, gid, 0o100000 | mode)
            return dest

        _mkdir("host", uid=0, gid=0, mode=0o755)
        for row in rows:
            if not row.data_rel:
                continue
            uid = FIXED_UIDS[row.owner]
            gid = FIXED_GIDS[row.group]
            mode = row.mode if row.mode is not None else 0o755
            if row.kind in {"bind", "data_only", "config_path"}:
                _mkdir(row.data_rel, uid=uid, gid=gid, mode=mode)
                if row.data_rel == "host/home":
                    _mkdir(
                        "host/home/station",
                        uid=FIXED_UIDS["station"],
                        gid=FIXED_GIDS["station"],
                        mode=0o750,
                    )
            elif row.kind in {"oneshot", "seeded", "converted_unused"}:
                parent = Path(row.data_rel).parent.as_posix()
                if parent and parent != ".":
                    _mkdir(parent)

        # SSH host keys (ed25519, ecdsa, rsa) and operator authorized_keys.
        for algo in ("ed25519", "ecdsa", "rsa"):
            priv_src = host_keys_dir / f"ssh_host_{algo}_key"
            pub_src = host_keys_dir / f"ssh_host_{algo}_key.pub"
            _write_file(f"host/ssh/ssh_host_{algo}_key", priv_src.read_bytes(), mode=0o600)
            _write_file(f"host/ssh/ssh_host_{algo}_key.pub", pub_src.read_bytes(), mode=0o644)
        _write_file(
            "host/ssh/authorized_keys/station",
            ssh_login_pub.read_bytes(),
            mode=0o644,
        )
        _write_file(
            "host/ssh/authorized_keys/root",
            ssh_login_pub.read_bytes(),
            mode=0o644,
        )

        # Identity: gateway.env + random encryption-key.
        _write_file(
            "identity/gateway.env",
            (
                f"SILVASONIC_GATEWAY_USER={gateway_user}\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={gateway_password_hash}\n"
            ).encode(),
            mode=0o600,
        )
        _mkdir("identity/credentials", uid=0, gid=0, mode=0o700)
        enc_key = base64.urlsafe_b64encode(secrets.token_bytes(32)) + b"\n"
        _write_file("identity/credentials/encryption-key", enc_key, mode=0o600)

        # Persisted machine-id, hostname, optional wifi-country.
        _write_file("host/machine-id", f"{cleaned_mid}\n".encode("ascii"), mode=0o444)
        _write_file("host/hostname", f"{hostname.strip()}\n".encode(), mode=0o644)
        if wifi_country is not None:
            _write_file(
                "host/wifi-country",
                f"{wifi_country.strip().upper()}\n".encode("ascii"),
                mode=0o644,
            )

        # Initial switcher state (Slot A confirmed, with full boot/root hashes so rollback works).
        state_doc = _build_initial_state_json(slot_a=slot_a_meta, slot_b=slot_b_meta)
        _write_file(
            "update/state.json",
            (json.dumps(state_doc, indent=2) + "\n").encode("utf-8"),
            mode=0o600,
        )
        _mkdir("update/bundles", uid=0, gid=0, mode=0o700)

        if output_path.exists():
            output_path.unlink()
        _run_tool(
            [
                mke2fs,
                "-q",
                "-F",
                "-t",
                "ext4",
                "-E",
                "root_owner=0:0",
                "-L",
                "data",
                "-d",
                str(stage),
                str(output_path),
                f"{size_mib}M",
            ],
            context="mke2fs data.img",
        )

        # Set exact numeric UID/GID/mode for every created inode without root.
        cmds: list[str] = []
        for path_key in sorted(inode_attrs):
            uid, gid, mode = inode_attrs[path_key]
            cmds.append(f"sif {path_key} uid {uid}")
            cmds.append(f"sif {path_key} gid {gid}")
            cmds.append(f"sif {path_key} mode 0{mode:o}")
        _run_debugfs_script(str(output_path), cmds)
        _check_ext4_clean(output_path)

    return output_path


# ── Rootless VM slot image patcher (R1, R2, R12) ─────────────────────────────


def render_vm_reboot_wrapper() -> str:
    """Render ``/usr/local/sbin/reboot`` routing Pi reboot args through ``vm_boot_channel.py``."""
    return (
        "#!/bin/sh\n"
        'case "${1:-}" in\n'
        '  ""|-*) exec /usr/sbin/reboot "$@" ;;\n'
        "  *) exec /usr/bin/python3 -I -B /usr/local/lib/silvasonic-vm/vm_boot_channel.py "
        'reboot "$1" ;;\n'
        "esac\n"
    )


def render_vm_slot_unit_dropin(
    *,
    arch: str,
    platform: str,
    is_confirm_unit: bool,
) -> str:
    """Render the VM drop-in for one of the four ``silvasonic-slot-*`` units (R2)."""
    env_parts = [f"SILVASONIC_SLOT_PLATFORM={platform}"]
    if arch != "arm64":
        env_parts.insert(0, "SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt")
    lines = ["[Service]", f"Environment={' '.join(env_parts)}"]
    if is_confirm_unit and arch != "arm64":
        lines.append("ExecCondition=")
        lines.append(
            "ExecCondition=/usr/bin/sh -c "
            "'test \"$(od -An -tx1 -N4 /run/silvasonic-dt/chosen/bootloader/tryboot "
            '2>/dev/null | tr -d " \\n")" = "00000001"\''
        )
    return "\n".join(lines) + "\n"


def render_vm_sshd_dropin() -> str:
    """Render ``/etc/ssh/sshd_config.d/10-vm.conf`` allowing test-harness root logins.

    Intentionally does NOT override ``HostKey`` or ``AuthorizedKeysFile`` so both
    come from the image's ``50-silvasonic.conf`` (L3).
    """
    return "PermitRootLogin prohibit-password\nAllowUsers root station\n"


def _expand_dir_prefixes(paths: Sequence[str]) -> list[str]:
    """Expand directory paths into sorted unique ancestor prefixes."""
    prefixes: set[str] = set()
    for path in paths:
        cur = ""
        for part in path.strip("/").split("/"):
            if not part:
                continue
            cur = f"{cur}/{part}"
            prefixes.add(cur)
    return sorted(prefixes)


def _existing_ext4_dirs(spec: str, candidate_dirs: Sequence[str]) -> set[str]:
    """Return the subset of ``candidate_dirs`` (and ancestors) already present in ``spec`` (LV1).

    ``debugfs -w`` allocates and leaks an unconnected inode when ``mkdir`` is
    called on an existing directory, causing ``e2fsck -fn`` to fail. Checking
    with read-only ``debugfs -R 'stat <path>'`` first prevents any duplicate
    ``mkdir``.
    """
    debugfs = _require_tool("debugfs")
    existing: set[str] = set()
    for prefix in _expand_dir_prefixes(candidate_dirs):
        proc = subprocess.run(
            [debugfs, "-R", f"stat {prefix}", spec],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        if proc.returncode == 0 and "Inode:" in proc.stdout:
            existing.add(prefix)
    return existing


def _ensure_debugfs_mkdir_chain(path: str, created: set[str], cmds: list[str]) -> None:
    parts = [p for p in path.strip("/").split("/") if p]
    cur = ""
    for part in parts:
        cur = f"{cur}/{part}"
        if cur not in created:
            cmds.append(f"mkdir {cur}")
            cmds.append(f"sif {cur} uid 0")
            cmds.append(f"sif {cur} gid 0")
            created.add(cur)


def prepare_vm_slot_image(
    src_root_img: Path,
    dst_root_img: Path,
    *,
    arch: str,
    platform: str,
    machine_id: str | None = None,
    usb_mic: UsbMicSpec = DEFAULT_USB_MIC,
    assets_dir: Path = VM_ASSETS_DIR,
) -> Path:
    """Create a VM-ready copy of ``src_root_img`` rootlessly via ``debugfs -w`` (R1, R2, R12)."""
    if not src_root_img.is_file():
        raise VmError(f"source root.img not found: {src_root_img}")
    assert not USB_MIC_UNIT.startswith("silvasonic-"), USB_MIC_UNIT

    _copy_sparse_or_reflink(src_root_img, dst_root_img)

    with tempfile.TemporaryDirectory(dir=dst_root_img.parent, prefix=".slot-prep-") as td:
        stage = Path(td)
        reboot_sh = stage / "reboot"
        reboot_sh.write_text(render_vm_reboot_wrapper(), encoding="utf-8")

        ssh_conf = stage / "10-vm.conf"
        ssh_conf.write_text(render_vm_sshd_dropin(), encoding="utf-8")

        mic_unit = stage / USB_MIC_UNIT
        mic_unit.write_text(
            render_usb_mic_service_unit(
                usb_mic,
                signal_freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
                amplitude=DEFAULT_SIGNAL_AMPLITUDE,
            ),
            encoding="utf-8",
        )

        dropin_env = stage / "slot-env.conf"
        dropin_env.write_text(
            render_vm_slot_unit_dropin(arch=arch, platform=platform, is_confirm_unit=False),
            encoding="utf-8",
        )
        dropin_confirm = stage / "slot-confirm.conf"
        dropin_confirm.write_text(
            render_vm_slot_unit_dropin(arch=arch, platform=platform, is_confirm_unit=True),
            encoding="utf-8",
        )

        candidate_dirs = [
            "/usr/local/lib/silvasonic-vm",
            "/usr/local/sbin",
            "/etc/ssh/sshd_config.d",
            "/etc/systemd/system/multi-user.target.wants",
            *(f"/etc/systemd/system/{unit}.d" for unit in _SLOT_UNIT_DROPIN_NAMES),
            "/etc",
            "/var/lib/dbus",
        ]
        created_dirs: set[str] = _existing_ext4_dirs(str(dst_root_img), candidate_dirs)
        cmds: list[str] = []

        def _put_file(host_src: Path, guest_dst: str, *, mode: int) -> None:
            parent = str(Path(guest_dst).parent)
            if parent not in ("", "/"):
                _ensure_debugfs_mkdir_chain(parent, created_dirs, cmds)
            cmds.append(f"rm {guest_dst}")
            cmds.append(f"write {host_src} {guest_dst}")
            cmds.append(f"sif {guest_dst} uid 0")
            cmds.append(f"sif {guest_dst} gid 0")
            cmds.append(f"sif {guest_dst} mode 0{0o100000 | mode:o}")

        # 1. Rig boot channel, virtual USB mic, and audio verifier scripts.
        for asset_name in ("vm_boot_channel.py", "vm_usb_mic.py", "vm_audio_verify.py"):
            _put_file(
                assets_dir / asset_name,
                f"/usr/local/lib/silvasonic-vm/{asset_name}",
                mode=0o755,
            )

        # 2. /usr/local/sbin/reboot wrapper routing tryboot through vm_boot_channel.py.
        _put_file(reboot_sh, "/usr/local/sbin/reboot", mode=0o755)

        # 3. VM SSH drop-in (allows both root and station with test key).
        _put_file(ssh_conf, "/etc/ssh/sshd_config.d/10-vm.conf", mode=0o644)

        # 4. Virtual USB microphone unit (NOT named silvasonic-*, R12).
        _put_file(mic_unit, f"/etc/systemd/system/{USB_MIC_UNIT}", mode=0o644)
        _ensure_debugfs_mkdir_chain(
            "/etc/systemd/system/multi-user.target.wants", created_dirs, cmds
        )
        mic_link = f"/etc/systemd/system/multi-user.target.wants/{USB_MIC_UNIT}"
        cmds.append(f"rm {mic_link}")
        cmds.append(f"symlink {mic_link} /etc/systemd/system/{USB_MIC_UNIT}")

        # 5. Drop-ins for the four slot switcher units (DT root + platform + confirm ExecCondition).
        for unit in _SLOT_UNIT_DROPIN_NAMES:
            src_dropin = dropin_confirm if unit == "silvasonic-slot-confirm.service" else dropin_env
            _put_file(src_dropin, f"/etc/systemd/system/{unit}.d/90-vm.conf", mode=0o644)

        # 6. Optional initial machine-id (slot A on the initial disk, A-23).
        if machine_id is not None:
            cleaned = machine_id.strip().lower()
            if not _MACHINE_ID_RE.fullmatch(cleaned):
                raise VmError(f"invalid machine_id: {machine_id!r}")
            mid_file = stage / "machine-id"
            mid_file.write_text(f"{cleaned}\n", encoding="ascii")
            _put_file(mid_file, "/etc/machine-id", mode=0o444)

        # Keep /var/lib/dbus/machine-id linked to /etc/machine-id so dbus shares one id.
        _ensure_debugfs_mkdir_chain("/var/lib/dbus", created_dirs, cmds)
        cmds.append("rm /var/lib/dbus/machine-id")
        cmds.append("symlink /var/lib/dbus/machine-id /etc/machine-id")

        _run_debugfs_script(str(dst_root_img), cmds, ignore_mkdir_exists=False)
        _check_ext4_clean(dst_root_img)

    return dst_root_img


# ── Rootless 6-partition GPT disk assembler (R1) ──────────────────────────────


def _write_sparse_into_disk(disk_path: Path, src_path: Path, *, offset_bytes: int) -> None:
    """Copy ``src_path`` into ``disk_path`` at ``offset_bytes``, skipping all-zero blocks."""
    block = 4096
    zero_block = b"\x00" * block
    dst_fd = os.open(disk_path, os.O_RDWR)
    try:
        with src_path.open("rb") as src_fh:
            pos = 0
            while chunk := src_fh.read(_CHUNK_BYTES):
                if any(chunk):
                    for rel in range(0, len(chunk), block):
                        piece = chunk[rel : rel + block]
                        if piece != zero_block and any(piece):
                            os.pwrite(dst_fd, piece, offset_bytes + pos + rel)
                pos += len(chunk)
    finally:
        os.close(dst_fd)


def assemble_ab_slot_disk(
    output_path: Path,
    *,
    boot_a_img: Path,
    root_a_img: Path,
    data_img: Path,
    boot_b_img: Path | None = None,
    root_b_img: Path | None = None,
    default_partition: int = 3,
    trial_partition: int = 4,
    layout: SlotDiskLayout = DEFAULT_SLOT_DISK_LAYOUT,
) -> Path:
    """Assemble a sparse 6-partition ADR-0044 §5.2 GPT disk without root or downloads (R1)."""
    sfdisk = _require_tool("sfdisk")
    mkfs_vfat = _require_tool("mkfs.vfat")
    mcopy = _require_tool("mcopy")

    offsets = layout.partition_offsets_mib()
    images_by_label: list[tuple[str, Path]] = [
        ("data", data_img),
        ("boot-a", boot_a_img),
        ("root-a", root_a_img),
    ]
    if boot_b_img is not None:
        images_by_label.append(("boot-b", boot_b_img))
    if root_b_img is not None:
        images_by_label.append(("root-b", root_b_img))

    for label, img_path in images_by_label:
        if not img_path.is_file():
            raise VmError(f"partition image for {label!r} not found: {img_path}")
        max_bytes = offsets[label][1] * MIB
        actual_bytes = img_path.stat().st_size
        if actual_bytes > max_bytes:
            raise VmError(
                f"image {img_path} ({actual_bytes} B) exceeds partition {label!r} ({max_bytes} B)"
            )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()
    with output_path.open("wb") as fh:
        fh.truncate(layout.total_bytes)

    sfdisk_lines = ["label: gpt"]
    for _idx, label, size_mib, type_guid in layout.partitions():
        start_mib = offsets[label][0]
        sfdisk_lines.append(
            f"start={start_mib}MiB, size={size_mib}MiB, name={label}, type={type_guid}"
        )
    _run_tool(
        [sfdisk, "-q", str(output_path)],
        input_text="\n".join(sfdisk_lines) + "\n",
        context="sfdisk GPT layout",
    )

    with tempfile.TemporaryDirectory(dir=output_path.parent, prefix=".bootsel-") as td:
        td_path = Path(td)
        bootsel_img = td_path / "bootsel.img"
        with bootsel_img.open("wb") as fh:
            fh.truncate(layout.bootsel_mib * MIB)
        fat_bits = (
            "32" if layout.bootsel_mib >= 34 else ("16" if layout.bootsel_mib >= 16 else "12")
        )
        _run_tool(
            [mkfs_vfat, "-F", fat_bits, "-n", "BOOTSEL", str(bootsel_img)],
            context="mkfs.vfat bootsel",
        )
        ab_file = td_path / "autoboot.txt"
        ab_file.write_bytes(render_autoboot_txt(default_partition, trial_partition))
        _run_tool(
            [mcopy, "-i", str(bootsel_img), str(ab_file), "::autoboot.txt"],
            context="mcopy autoboot.txt",
        )
        _write_sparse_into_disk(output_path, bootsel_img, offset_bytes=offsets["bootsel"][0] * MIB)

    for label, img_path in images_by_label:
        _write_sparse_into_disk(output_path, img_path, offset_bytes=offsets[label][0] * MIB)

    # Verify table and initial boot plan directly from the finished disk.
    table = read_partition_table(output_path)
    if table.scheme != "gpt" or [p.label for p in table.partitions] != [
        "bootsel",
        "data",
        "boot-a",
        "boot-b",
        "root-a",
        "root-b",
    ]:
        raise VmError(f"assembled disk has unexpected GPT partitions: {table.partitions}")

    plan = resolve_boot_plan(output_path, tryboot=False)
    if plan.outcome != "boot" or plan.partition_index != default_partition:
        raise VmError(
            f"assembled disk failed initial boot plan check: outcome={plan.outcome!r} "
            f"partition={plan.partition_index} reason={plan.halt_reason!r}"
        )

    return output_path


def create_case_disk(
    base_disk: Path,
    dest_path: Path,
    *,
    writable_raw: bool = False,
) -> Path:
    """Create an isolated per-case disk overlay (QCOW2 default, or CoW/sparse raw) (R1)."""
    if not base_disk.is_file():
        raise VmError(f"base slot disk not found: {base_disk}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        dest_path.unlink()
    if writable_raw:
        return _copy_sparse_or_reflink(base_disk, dest_path)
    qemu_img = _require_tool("qemu-img")
    backing_fmt = detect_disk_format(base_disk)
    _run_tool(
        [
            qemu_img,
            "create",
            "-q",
            "-f",
            "qcow2",
            "-F",
            backing_fmt,
            "-b",
            str(base_disk.resolve()),
            str(dest_path),
        ],
        context="qemu-img create overlay",
    )
    return dest_path


# ── Host-side rootless fault-injection helpers (controls) ─────────────────────


def inject_root_files(
    disk_path: Path,
    partition: int | str,
    *,
    files: Mapping[str, bytes] | None = None,
    modes: Mapping[str, int] | None = None,
    symlinks: Sequence[tuple[str, str]] = (),
    removals: Sequence[str] = (),
) -> None:
    """Mutate files/symlinks inside an ext4 partition of a raw disk image without root."""
    table = read_partition_table(disk_path)
    entry = table.find_partition(partition)
    spec = f"{disk_path}?offset={entry.start_bytes}"

    with tempfile.TemporaryDirectory(dir=disk_path.parent, prefix=".inject-") as td:
        td_path = Path(td)
        parent_dirs: list[str] = []
        for guest_path in files or {}:
            norm = guest_path if guest_path.startswith("/") else f"/{guest_path}"
            parent = str(Path(norm).parent)
            if parent not in ("", "/"):
                parent_dirs.append(parent)
        for link_path, _target in symlinks:
            norm = link_path if link_path.startswith("/") else f"/{link_path}"
            parent = str(Path(norm).parent)
            if parent not in ("", "/"):
                parent_dirs.append(parent)
        created_dirs: set[str] = _existing_ext4_dirs(spec, parent_dirs)
        cmds: list[str] = []

        for rem in removals:
            norm = rem if rem.startswith("/") else f"/{rem}"
            cmds.append(f"rm {norm}")

        for idx, (guest_path, data) in enumerate(sorted((files or {}).items())):
            norm = guest_path if guest_path.startswith("/") else f"/{guest_path}"
            parent = str(Path(norm).parent)
            if parent not in ("", "/"):
                _ensure_debugfs_mkdir_chain(parent, created_dirs, cmds)
            src_tmp = td_path / f"f{idx}.bin"
            src_tmp.write_bytes(data)
            mode = (modes or {}).get(guest_path, (modes or {}).get(norm, 0o644))
            cmds.append(f"rm {norm}")
            cmds.append(f"write {src_tmp} {norm}")
            cmds.append(f"sif {norm} uid 0")
            cmds.append(f"sif {norm} gid 0")
            cmds.append(f"sif {norm} mode 0{0o100000 | mode:o}")

        for link_path, target in symlinks:
            norm = link_path if link_path.startswith("/") else f"/{link_path}"
            parent = str(Path(norm).parent)
            if parent not in ("", "/"):
                _ensure_debugfs_mkdir_chain(parent, created_dirs, cmds)
            cmds.append(f"rm {norm}")
            cmds.append(f"symlink {norm} {target}")

        if cmds:
            _run_debugfs_script(spec, cmds, ignore_mkdir_exists=False)


def mutate_root_fstab_remove_bind(
    disk_path: Path,
    partition: int | str,
    target_path: str,
) -> None:
    """Remove the bind mount line for ``target_path`` from ``/etc/fstab`` (Case 2 control)."""
    raw = read_ext4_file(disk_path, partition, "/etc/fstab").decode("utf-8")
    kept: list[str] = []
    removed = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            cols = stripped.split()
            if len(cols) >= 2 and cols[1] == target_path:
                removed += 1
                continue
        kept.append(line)
    if removed == 0:
        raise VmError(f"no /etc/fstab bind line found for {target_path!r} on {partition}")
    inject_root_files(
        disk_path,
        partition,
        files={"/etc/fstab": ("\n".join(kept) + "\n").encode("utf-8")},
        modes={"/etc/fstab": 0o644},
    )


def mutate_boot_cmdline(
    disk_path: Path,
    partition: int | str,
    cmdline_name: str,
    *,
    append_tokens: Sequence[str] = (),
    remove_tokens: Sequence[str] = (),
) -> str:
    """Modify a ``cmdline-*.txt`` file inside a FAT boot partition without root (Case 1 ctrl)."""
    mcopy = _require_tool("mcopy")
    table = read_partition_table(disk_path)
    entry = table.find_partition(partition)
    current = read_fat_file(disk_path, partition, cmdline_name).decode("utf-8").strip()
    remove_set = set(remove_tokens)
    tokens = [tok for tok in current.split() if tok not in remove_set]
    tokens.extend(append_tokens)
    updated = " ".join(tokens) + "\n"

    with tempfile.TemporaryDirectory(dir=disk_path.parent, prefix=".cmdline-") as td:
        tmp_f = Path(td) / cmdline_name
        tmp_f.write_text(updated, encoding="utf-8")
        _run_tool(
            [
                mcopy,
                "-o",
                "-i",
                f"{disk_path}@@{entry.start_bytes}",
                str(tmp_f),
                f"::{cmdline_name}",
            ],
            env={**os.environ, "MTOOLS_SKIP_CHECK": "1"},
            context=f"mcopy {cmdline_name}",
        )
    return updated


def write_bootsel_autoboot(disk_path: Path, content: bytes | None) -> None:
    """Write ``content`` to ``::autoboot.txt`` on ``bootsel`` (or delete it when ``None``)."""
    table = read_partition_table(disk_path)
    entry = table.find_partition("bootsel")
    spec = f"{disk_path}@@{entry.start_bytes}"
    env = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
    if content is None:
        mdel = _require_tool("mdel")
        _run_tool([mdel, "-i", spec, "::autoboot.txt"], env=env, context="mdel autoboot.txt")
        return
    mcopy = _require_tool("mcopy")
    with tempfile.TemporaryDirectory(dir=disk_path.parent, prefix=".autoboot-") as td:
        tmp_f = Path(td) / "autoboot.txt"
        tmp_f.write_bytes(content)
        _run_tool(
            [mcopy, "-o", "-i", spec, str(tmp_f), "::autoboot.txt"],
            env=env,
            context="mcopy autoboot.txt",
        )


def read_ext4_file_optional(disk_path: Path, partition: int | str, guest_path: str) -> bytes | None:
    """Read a file from an ext4 partition, returning ``None`` when the file is absent."""
    try:
        return read_ext4_file(disk_path, partition, guest_path)
    except (VmError, FileNotFoundError) as exc:
        low = str(exc).lower()
        if "not found" in low or "no such file" in low or "does not exist" in low:
            return None
        raise


def snapshot_sqlite_files(
    disk_path: Path,
    *,
    partition: int | str = "data",
    db_rel_path: str = "/silvasonic/database/silvasonic.db",
) -> dict[str, bytes | None]:
    """Snapshot the main SQLite database plus ``-wal`` sidecar (L2, LV6).

    Excludes ``-shm``, which is a shared-memory WAL index cache rebuilt by the
    first opener after every reboot.
    """
    base_name = Path(db_rel_path).name
    return {
        base_name: read_ext4_file_optional(disk_path, partition, db_rel_path),
        f"{base_name}-wal": read_ext4_file_optional(disk_path, partition, f"{db_rel_path}-wal"),
    }


def parse_accept_station_resources(stdout: str, *, returncode: int) -> tuple[bool, str]:
    """Parse ``accept_station.py`` JSON output for the ``resources`` check (LV3).

    ``accept_station.py`` emits JSON unconditionally (no ``--json`` flag) and
    reports check problems under ``issues``, or top-level ``error`` with an
    empty ``checks`` list on usage/runtime errors.
    """
    try:
        doc = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return False, f"parse error: {exc}; rc={returncode}"
    if not isinstance(doc, Mapping):
        return False, f"unexpected accept_station JSON type (rc={returncode})"
    err = doc.get("error")
    if err:
        return False, f"accept_station error (rc={returncode}): {err}"
    checks = doc.get("checks")
    if not isinstance(checks, list) or not checks:
        return False, f"accept_station returned empty checks list (rc={returncode})"
    res_checks = [c for c in checks if isinstance(c, Mapping) and c.get("name") == "resources"]
    if not res_checks:
        return False, f"accept_station output missing 'resources' check (rc={returncode})"
    entry = res_checks[0]
    ok = bool(entry.get("ok"))
    raw_issues = entry.get("issues")
    if isinstance(raw_issues, list):
        detail = "; ".join(str(item) for item in raw_issues if str(item))
    elif raw_issues:
        detail = str(raw_issues)
    else:
        detail = ""
    return ok, detail


#: Algorithms every Silvasonic station ``sshd`` serves from ``/data/host/ssh/`` (LV4).
REQUIRED_SSH_HOST_KEY_TYPES: tuple[str, ...] = ("ssh-rsa", "ecdsa-sha2-nistp256", "ssh-ed25519")


def _missing_ssh_host_key_types(keys: Mapping[str, str]) -> list[str]:
    missing: list[str] = []
    if "ssh-rsa" not in keys:
        missing.append("ssh-rsa")
    if not any(k.startswith("ecdsa-sha2-") for k in keys):
        missing.append("ecdsa-sha2-nistp256")
    if "ssh-ed25519" not in keys:
        missing.append("ssh-ed25519")
    return missing


def scan_vm_ssh_host_keys(
    port: int,
    *,
    host: str = "127.0.0.1",
    timeout: float = 60.0,
    attempts: int = 3,
    retry_delay_s: float = 1.0,
) -> dict[str, str]:
    """Read all three SSH host public keys served by ``sshd`` over TCP via ``ssh-keyscan`` (LV4).

    Demands ``rsa``, ``ecdsa``, and ``ed25519`` with retries under host load; an
    incomplete scan raises :class:`VmError` (rig error), never a partial dict.
    """
    keyscan = _require_tool("ssh-keyscan")
    keys: dict[str, str] = {}
    last_missing: list[str] = list(REQUIRED_SSH_HOST_KEY_TYPES)
    for attempt in range(max(1, attempts)):
        proc = _run_tool(
            [keyscan, "-T", "30", "-t", "rsa,ecdsa,ed25519", "-p", str(port), host],
            timeout=timeout,
            context=f"ssh-keyscan {host}:{port} (attempt {attempt + 1})",
        )
        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) >= 3:
                keys[parts[1]] = f"{parts[1]} {parts[2]}"
        last_missing = _missing_ssh_host_key_types(keys)
        if not last_missing:
            return keys
        if attempt + 1 < max(1, attempts):
            time.sleep(retry_delay_s)
    raise VmError(
        f"incomplete ssh-keyscan from {host}:{port} after {max(1, attempts)} attempts: "
        f"missing {', '.join(last_missing)} (got {sorted(keys.keys())})"
    )


def parse_iw_reg_country(iw_output: str) -> str | None:
    """Extract the active global regulatory domain country code from ``iw reg get`` (M2)."""
    in_global = False
    for raw in iw_output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == "global":
            in_global = True
            continue
        if line.startswith("phy#"):
            in_global = False
            continue
        if in_global or not line.startswith("("):
            m = re.match(r"^country\s+([A-Z0-9]{2}):", line)
            if m is not None:
                return m.group(1)
    return None


def verify_pinned_ssh_login(
    *,
    port: int,
    key_path: Path,
    served_host_keys: Mapping[str, str],
    work_dir: Path,
    user: str = "station",
    host: str = "127.0.0.1",
    timeout: float = 15.0,
) -> bool:
    """Authenticate via SSH with ``StrictHostKeyChecking=yes`` pinned to ``served_host_keys``."""
    if not served_host_keys:
        return False
    ssh = _require_tool("ssh")
    kh = work_dir / f"pinned-known-hosts-{port}"
    kh.parent.mkdir(parents=True, exist_ok=True)
    host_token = f"[{host}]:{port}"
    kh.write_text(
        "".join(f"{host_token} {key_line}\n" for key_line in sorted(served_host_keys.values())),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            ssh,
            "-i",
            str(key_path),
            "-p",
            str(port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={kh}",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "LogLevel=ERROR",
            f"{user}@{host}",
            "id -un",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == user


def evaluate_sshd_effective_policy(sshd_t_output: str) -> list[str]:
    """Verify ``sshd -T -C user=station`` applies ``50-silvasonic.conf`` HostKey/AuthorizedKeys."""
    findings: list[str] = []
    host_keys: list[str] = []
    auth_keys: list[str] = []
    for raw in sshd_t_output.splitlines():
        line = raw.strip()
        if line.startswith("hostkey "):
            host_keys.append(line.split(" ", 1)[1].strip())
        elif line.startswith("authorizedkeysfile "):
            auth_keys.append(line.split(" ", 1)[1].strip())
    for expected in (
        "/data/host/ssh/ssh_host_ed25519_key",
        "/data/host/ssh/ssh_host_ecdsa_key",
        "/data/host/ssh/ssh_host_rsa_key",
    ):
        if expected not in host_keys:
            findings.append(f"effective sshd HostKey missing {expected}: {host_keys}")
    if not any("/data/host/ssh/authorized_keys/%u" in entry.split() for entry in auth_keys):
        findings.append(
            f"effective sshd AuthorizedKeysFile missing /data/host/ssh/authorized_keys/%u: "
            f"{auth_keys}"
        )
    return findings


def evaluate_case3_pruned_set_asides(
    remaining_paths: Sequence[str],
    *,
    seeded_timestamps: Sequence[str],
) -> list[str]:
    """Verify Case 3 step 10 pruned every seeded set-aside and kept at most one newer file (L6)."""
    findings: list[str] = []
    if len(remaining_paths) > 1:
        findings.append(
            f"expected at most 1 surviving set-aside database, got {len(remaining_paths)}: "
            f"{list(remaining_paths)}"
        )
    seeded_set = set(seeded_timestamps)
    max_seeded = max(seeded_timestamps) if seeded_timestamps else ""
    ts_re = re.compile(r"\.rollback-(\d{8}T\d{6}Z)$")
    for path in remaining_paths:
        for ts in seeded_set:
            if ts in path:
                findings.append(f"seeded set-aside timestamp {ts} was not pruned: {path}")
        match = ts_re.search(path)
        if match is None:
            findings.append(f"unexpected set-aside filename without UTC timestamp: {path}")
        elif max_seeded and match.group(1) <= max_seeded:
            findings.append(
                f"surviving set-aside {path} is not newer than seeded timestamp {max_seeded}"
            )
    return findings


def make_unsigned_slot_bundle(src_bundle: Path, dst_bundle: Path) -> Path:
    """Derive an unsigned slot bundle by omitting ``manifest.json.cms`` (Case 7)."""
    dst_bundle.parent.mkdir(parents=True, exist_ok=True)
    with (
        tarfile.open(src_bundle, "r:") as in_tf,
        tarfile.open(dst_bundle, "w:", format=tarfile.PAX_FORMAT) as out_tf,
    ):
        for member in in_tf.getmembers():
            if member.name == "manifest.json.cms":
                continue
            extracted = in_tf.extractfile(member)
            if extracted is None:
                continue
            payload = extracted.read()
            info = tarfile.TarInfo(name=member.name)
            info.size = len(payload)
            info.mode = member.mode
            info.mtime = member.mtime
            out_tf.addfile(info, io.BytesIO(payload))
    return dst_bundle


def make_tampered_slot_bundle(
    src_bundle: Path,
    dst_bundle: Path,
    *,
    target_member: Literal["boot.img.zst", "root.img.zst"] = "boot.img.zst",
) -> Path:
    """Derive a tampered slot bundle with a modified image payload under the valid CMS sig."""
    dst_bundle.parent.mkdir(parents=True, exist_ok=True)
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None

    with (
        tarfile.open(src_bundle, "r:") as in_tf,
        tarfile.open(dst_bundle, "w:", format=tarfile.PAX_FORMAT) as out_tf,
    ):
        for member in in_tf.getmembers():
            extracted = in_tf.extractfile(member)
            if extracted is None:
                continue
            payload = extracted.read()
            if member.name == target_member:
                if stdlib_zstd is not None:
                    raw = bytearray(stdlib_zstd.decompress(payload))
                    if not raw:
                        raise VmError(f"{target_member} decompressed empty")
                    raw[0] ^= 0xFF
                    payload = stdlib_zstd.compress(bytes(raw))
                else:
                    zstd_bin = _require_tool("zstd")
                    dec = subprocess.run(
                        [zstd_bin, "-q", "-d", "-c"],
                        input=payload,
                        capture_output=True,
                        check=True,
                    ).stdout
                    raw = bytearray(dec)
                    raw[0] ^= 0xFF
                    payload = subprocess.run(
                        [zstd_bin, "-q", "-c"],
                        input=bytes(raw),
                        capture_output=True,
                        check=True,
                    ).stdout
            info = tarfile.TarInfo(name=member.name)
            info.size = len(payload)
            info.mode = member.mode
            info.mtime = member.mtime
            out_tf.addfile(info, io.BytesIO(payload))
    return dst_bundle


# ── Pure verification evaluators (Case 1, Case 2, R12) ────────────────────────


def evaluate_case1_guest_report(report: Mapping[str, Any]) -> list[str]:
    """Evaluate the Case 1 inspection payload read inside the booted guest (R3)."""
    findings: list[str] = []

    mount_opts = set(str(report.get("root_mount_options", "")).split(","))
    if "ro" not in mount_opts or "rw" in mount_opts:
        findings.append(f"root is not mounted read-only: options={sorted(mount_opts)}")

    failed_units = list(report.get("failed_units", ()))
    if failed_units:
        findings.append(f"failed systemd units in guest: {failed_units}")

    ro_lines = list(report.get("readonly_fs_journal_lines", ()))
    if ro_lines:
        findings.append(f"journal contains Read-only file system errors: {ro_lines[:5]}")

    controllers = set(str(report.get("cgroup_controllers", "")).split())
    if "memory" not in controllers:
        findings.append(f"kernel cgroup v2 memory controller missing: {sorted(controllers)}")

    if report.get("accept_resources_ok") is not True:
        findings.append(
            f"accept_station.py resource check failed: {report.get('accept_resources_detail')}"
        )

    accounts = report.get("accounts", {})
    groups = report.get("groups", {})
    for name, expected_uid in sorted(FIXED_UIDS.items()):
        got = accounts.get(name)
        expected_gid = FIXED_GIDS[name]
        if (
            not isinstance(got, Mapping)
            or got.get("uid") != expected_uid
            or got.get("gid") != expected_gid
        ):
            findings.append(
                f"account {name!r} expected uid={expected_uid} gid={expected_gid}, got {got!r}"
            )
    for name, expected_gid in sorted(FIXED_GIDS.items()):
        if groups.get(name) != expected_gid:
            findings.append(f"group {name!r} expected gid={expected_gid}, got {groups.get(name)!r}")

    if report.get("installer_records_exist"):
        findings.append(
            f"installer records present in root: {report.get('installer_records_exist')}"
        )

    underlying = report.get("underlying_mountpoints", {})
    for req_mp in ("/etc/silvasonic", "/var/lib/silvasonic"):
        if req_mp not in underlying:
            findings.append(f"underlying mountpoint {req_mp} not inspected in booted guest")
    for mp, children in sorted(underlying.items()):
        if children:
            findings.append(f"underlying root mountpoint {mp} is not empty: {children}")

    enabled_links = report.get("enabled_links", {})
    for unit in sorted(CASE1_REQUIRED_ENABLED_UNITS):
        if enabled_links.get(unit) is not True:
            findings.append(f"required enablement link missing or broken in guest: {unit}")

    return findings


def evaluate_case2_persistence(
    slot_a: Mapping[str, Any],
    slot_b: Mapping[str, Any],
    *,
    persistence_path: Path,
) -> list[str]:
    """Verify every non-``image``/non-``absent`` row of ``persistence.tsv`` survived A -> B (R4)."""
    active_rows = validate_persistence_table_coverage(persistence_path)
    findings: list[str] = []

    for row in active_rows:
        key = row.key
        if row.kind == "volatile":
            # Swap is volatile zram (no swap file in slot).
            if slot_b.get("swap_has_file_in_slot") is True:
                findings.append("volatile Swap row: unexpected swap file present inside slot B")
            continue

        if key == ("bind", "silvasonic", "/var/lib/silvasonic"):
            sid_a, sid_b = slot_a.get("station_id"), slot_b.get("station_id")
            if not sid_a or sid_a != sid_b:
                findings.append(f"station_id did not survive slot switch: A={sid_a!r} B={sid_b!r}")
            if slot_a.get("data_root_marker") != slot_b.get("data_root_marker") or not slot_b.get(
                "data_root_marker"
            ):
                findings.append("data root marker under /var/lib/silvasonic missing in slot B")
        elif key == ("data_only", "update", ""):
            if slot_a.get("update_marker") != slot_b.get("update_marker") or not slot_b.get(
                "update_marker"
            ):
                findings.append("/data/update marker missing in slot B")
        elif key == (
            "bind",
            "host/NetworkManager/system-connections",
            "/etc/NetworkManager/system-connections",
        ):
            if slot_a.get("wifi_profile") != slot_b.get("wifi_profile") or not slot_b.get(
                "wifi_profile"
            ):
                findings.append("Wi-Fi profile under /etc/NetworkManager/system-connections lost")
        elif key == ("bind", "host/NetworkManager/state", "/var/lib/NetworkManager"):
            if slot_a.get("nm_state_marker") != slot_b.get("nm_state_marker") or not slot_b.get(
                "nm_state_marker"
            ):
                findings.append("NetworkManager state marker under /var/lib/NetworkManager lost")
        elif key == ("bind", "host/rfkill", "/var/lib/systemd/rfkill"):
            if slot_a.get("rfkill_marker") != slot_b.get("rfkill_marker") or not slot_b.get(
                "rfkill_marker"
            ):
                findings.append("rfkill state marker under /var/lib/systemd/rfkill lost")
        elif key == ("oneshot", "host/wifi-country", ""):
            country_a = slot_a.get("wifi_country")
            country_b = slot_b.get("wifi_country")
            if country_a != country_b or not country_b:
                findings.append(f"Wi-Fi country mismatch: A={country_a!r} B={country_b!r}")
            if slot_b.get("wifi_country_unit_ok") is not True:
                findings.append("silvasonic-wifi-country.service did not succeed in slot B")
            eff_b = slot_b.get("wifi_country_effective")
            if not eff_b or eff_b != country_a:
                findings.append(
                    f"effective Wi-Fi regulatory domain (iw reg get) in slot B is {eff_b!r}, "
                    f"expected {country_a!r}"
                )
            default_cc = slot_a.get("wifi_country_default")
            if default_cc and eff_b == default_cc:
                findings.append(
                    f"effective Wi-Fi regulatory domain in slot B still equals "
                    f"default {default_cc!r}"
                )
        elif key == ("config_path", "host/ssh", ""):
            served_a = slot_a.get("ssh_served_host_keys")
            served_b = slot_b.get("ssh_served_host_keys")
            if not served_a or not served_b or served_a != served_b:
                findings.append(
                    f"SSH host keys served by sshd changed across slot switch: "
                    f"A={served_a!r} B={served_b!r}"
                )
            default_keys = slot_a.get("ssh_default_host_keys")
            if default_keys and served_a == default_keys:
                findings.append(
                    "SSH host keys in slot A still equal the prep default keys (not rotated)"
                )
            if slot_b.get("ssh_pinned_login_ok") is not True:
                findings.append("pinned SSH client check against slot A host keys failed in slot B")
        elif key == ("config_path", "host/ssh/authorized_keys", ""):
            if slot_b.get("station_ssh_login_ok") is not True:
                findings.append("SSH login as operator user 'station' failed in slot B")
            if slot_b.get("station_sudo_ok") is not True:
                findings.append("passwordless sudo for user 'station' failed in slot B")
            if slot_b.get("old_station_key_refused") is not True:
                findings.append(
                    "old prep SSH login key for 'station' was not refused in slot B "
                    "(or rotation not verified)"
                )
        elif key == ("bind", "host/home", "/home"):
            if slot_a.get("home_marker") != slot_b.get("home_marker") or not slot_b.get(
                "home_marker"
            ):
                findings.append("/home/station marker missing in slot B")
        elif key == ("oneshot", "host/hostname", ""):
            if slot_a.get("hostname") != slot_b.get("hostname") or not slot_b.get("hostname"):
                findings.append(
                    f"hostname mismatch: A={slot_a.get('hostname')!r} B={slot_b.get('hostname')!r}"
                )
            if slot_b.get("hostname") == "silvasonic":
                findings.append("hostname in slot B is still the generic image default")
        elif key == ("converted_unused", "host/timezone", ""):
            if slot_a.get("timezone_file") != slot_b.get("timezone_file") or not slot_b.get(
                "timezone_file"
            ):
                findings.append("/data/host/timezone marker missing in slot B")
        elif key == ("seeded", "host/machine-id", "/etc/machine-id"):
            mid_a = slot_a.get("machine_id")
            mid_b = slot_b.get("machine_id")
            if mid_a != mid_b or not mid_b:
                findings.append(f"machine-id mismatch: A={mid_a!r} B={mid_b!r}")
            expected_mid = slot_a.get("expected_machine_id")
            if expected_mid and (mid_a != expected_mid or mid_b != expected_mid):
                findings.append(
                    f"machine-id does not match seeded prep id {expected_mid!r}: "
                    f"A={mid_a!r} B={mid_b!r}"
                )
            preinstall_b = slot_a.get("slot_b_preinstall_machine_id")
            if preinstall_b is not None and str(preinstall_b).strip() != "":
                findings.append(
                    f"slot B pre-install bundle image already held a machine-id: {preinstall_b!r}"
                )
            default_mid = slot_a.get("default_machine_id")
            if default_mid and mid_b == default_mid:
                findings.append(
                    f"machine-id in slot B still equals the prep default {default_mid!r}"
                )
        elif key == ("bind", "host/journal", "/var/log/journal"):
            boots_b_norm = [
                str(b).strip().replace("-", "").lower()
                for b in slot_b.get("journal_boot_ids", ())
                if str(b).strip()
            ]
            boot_a_norm = str(slot_a.get("boot_id") or "").strip().replace("-", "").lower()
            if not boot_a_norm or boot_a_norm not in boots_b_norm:
                findings.append(
                    f"slot B journal does not contain slot A boot_id "
                    f"{slot_a.get('boot_id')!r}: {list(slot_b.get('journal_boot_ids', ()))!r}"
                )
            if slot_b.get("journal_marker_found") is not True:
                findings.append("slot A journal marker not visible in slot B journal")
        elif key == ("bind", "host/timesync", "/var/lib/systemd/timesync"):
            if slot_a.get("timesync_marker") != slot_b.get("timesync_marker") or not slot_b.get(
                "timesync_marker"
            ):
                findings.append("/var/lib/systemd/timesync marker missing in slot B")
        elif key == ("bind", "host/caddy", "/var/lib/caddy"):
            if slot_a.get("caddy_marker") != slot_b.get("caddy_marker") or not slot_b.get(
                "caddy_marker"
            ):
                findings.append("/var/lib/caddy marker missing in slot B")
        elif key == ("bind", "identity", "/etc/silvasonic"):
            if slot_a.get("identity_marker") != slot_b.get("identity_marker") or not slot_b.get(
                "identity_marker"
            ):
                findings.append("/etc/silvasonic marker missing in slot B")
        else:
            findings.append(f"unhandled persistence row: {key!r}")

    return findings


def evaluate_recording_after_boot(report: Mapping[str, Any]) -> list[str]:
    """Verify R12: non-silvasonic virtual mic running and Recorder finished a FLAC after boot."""
    findings: list[str] = []
    mic_unit = str(report.get("mic_unit", ""))
    if not mic_unit or mic_unit.startswith("silvasonic-"):
        findings.append(f"virtual USB mic unit must not be named silvasonic-*: {mic_unit!r}")
    if report.get("mic_unit_active") is not True:
        findings.append(f"virtual USB mic unit {mic_unit!r} is not active")
    if report.get("recorder_unit_active") is not True:
        findings.append("Recorder systemd unit is not active")
    boot_wall_s = float(report.get("boot_wall_s", 0.0))
    if boot_wall_s <= 0:
        findings.append(f"invalid boot_wall_s: {boot_wall_s}")
    segments = list(report.get("segments", ()))
    after_boot = [
        seg
        for seg in segments
        if isinstance(seg, Mapping)
        and float(seg.get("mtime", 0.0)) > boot_wall_s
        and int(seg.get("size", 0)) > 0
        and seg.get("flac_ok") is True
    ]
    if not after_boot:
        findings.append(
            f"no valid promoted FLAC segment finished after boot_wall_s={boot_wall_s:.1f} "
            f"(observed {len(segments)} total segments)"
        )
    return findings


# ── Content-keyed build & offline lookup (R1, R2) ─────────────────────────────


def compute_slot_rehearsal_key(
    repo_root: Path,
    *,
    arch: str,
    bundle_key: str,
    cert_sha256: str,
) -> str:
    """Compute a 16-hex content key for cached VM slot images and bundles."""
    digest = hashlib.sha256()
    digest.update(f"arch={arch}\nbundle={bundle_key}\ncert={cert_sha256}\n".encode())
    for rel in (
        "scripts/build_image.py",
        "scripts/build_slot_bundle.py",
        "deploy/image/packages.txt",
        "deploy/image/packages.lock",
        "deploy/image/persistence.tsv",
        "deploy/image/boot/config.txt",
        "packages/test-utils/src/silvasonic/test_utils/station_vm/audio.py",
        "packages/test-utils/src/silvasonic/test_utils/station_vm/assets/vm_boot_channel.py",
        "packages/test-utils/src/silvasonic/test_utils/station_vm/assets/vm_usb_mic.py",
        "packages/test-utils/src/silvasonic/test_utils/station_vm/assets/vm_audio_verify.py",
    ):
        p = repo_root / rel
        if p.is_file():
            digest.update(f"F:{rel}\0".encode())
            digest.update(p.read_bytes())
    for tree in (repo_root / "deploy" / "image" / "rootfs", repo_root / "deploy" / "slot"):
        if tree.is_dir():
            for dp, dnames, fnames in os.walk(tree):
                dnames.sort()
                for fn in sorted(fnames):
                    fp = Path(dp) / fn
                    if fp.is_symlink():
                        digest.update(
                            f"L:{fp.relative_to(repo_root)}->{os.readlink(fp)}\0".encode()
                        )
                    elif fp.is_file():
                        digest.update(f"F:{fp.relative_to(repo_root)}\0".encode())
                        digest.update(fp.read_bytes())
    this_mod = Path(__file__).resolve()
    digest.update(b"F:slot_rehearsal.py\0")
    digest.update(this_mod.read_bytes())
    return digest.hexdigest()[:16]


def _build_one_slot_image(
    repo_root: Path,
    *,
    arch: str,
    bundle: BundleInfo,
    signing_cert: Path,
    cache_dir: Path,
    out_dir: Path,
    offline: bool,
) -> SlotImageMeta:
    manifest_path = out_dir / "image-manifest.json"
    boot_img = out_dir / "boot.img"
    root_img = out_dir / "root.img"
    if manifest_path.is_file() and boot_img.is_file() and root_img.is_file():
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        if doc.get("release_id") == bundle.release_id:
            return SlotImageMeta(
                boot_img=boot_img,
                root_img=root_img,
                release=bundle.release_id,
                platform=str(doc["platform"]),
                schema_head=bundle.min_schema_version,
                built_at=str(doc["built_at"]),
                boot_size_bytes=int(doc["boot"]["size_bytes"]),
                boot_sha256=str(doc["boot"]["sha256"]),
                root_size_bytes=int(doc["root"]["size_bytes"]),
                root_sha256=str(doc["root"]["sha256"]),
            )

    cmd = [
        sys.executable,
        str(repo_root / "scripts" / "build_image.py"),
        "--arch",
        arch,
        "--bundle",
        str(bundle.tarball_path),
        "--slot-keyring",
        str(signing_cert),
        "--cache-dir",
        str(cache_dir),
        "--output-dir",
        str(out_dir),
    ]
    if offline:
        cmd.append("--offline")
    _run_tool(cmd, timeout=1800.0, context=f"build_image.py ({bundle.release_id})")
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    return SlotImageMeta(
        boot_img=boot_img,
        root_img=root_img,
        release=bundle.release_id,
        platform=str(doc["platform"]),
        schema_head=bundle.min_schema_version,
        built_at=str(doc["built_at"]),
        boot_size_bytes=int(doc["boot"]["size_bytes"]),
        boot_sha256=str(doc["boot"]["sha256"]),
        root_size_bytes=int(doc["root"]["size_bytes"]),
        root_sha256=str(doc["root"]["sha256"]),
    )


def _sign_slot_bundle(
    repo_root: Path,
    *,
    meta: SlotImageMeta,
    key_path: Path,
    cert_path: Path,
    output_path: Path,
) -> Path:
    _run_tool(
        [
            sys.executable,
            str(repo_root / "scripts" / "build_slot_bundle.py"),
            "--boot-image",
            str(meta.boot_img),
            "--root-image",
            str(meta.root_img),
            "--release",
            meta.release,
            "--platform",
            meta.platform,
            "--schema-head",
            str(meta.schema_head),
            "--key",
            str(key_path),
            "--cert",
            str(cert_path),
            "--output",
            str(output_path),
        ],
        timeout=600.0,
        context=f"build_slot_bundle.py ({output_path.name})",
    )
    return output_path


def prepare_slot_rehearsal(
    repo_root: Path,
    *,
    arch: str | None = None,
    offline_image_cache: bool = False,
) -> PreparedSlotRehearsal:
    """Build and cache slot images, ephemeral signing certs, bundles, and base GPT disk (R1)."""
    target_arch = arch or host_arch()
    platform = ARCH_TO_PLATFORM.get(target_arch)
    if platform is None:
        raise VmError(f"unsupported architecture for slot rehearsal: {target_arch!r}")

    # 1. Reuse Stage 2 bundles from station_box (base, same-schema B, higher-schema B).
    base_tarball, derived_manifest, _slow = ensure_vm_bundles(repo_root, arch=target_arch)
    from silvasonic.test_utils.station_box.bundle import find_derived_bundles

    box_set = find_derived_bundles(
        base_tarball,
        derived_base=repo_root / ".tmp" / "box-derived",
        env={"SILVASONIC_BOX_DERIVED_MANIFEST": str(derived_manifest)},
    )

    rehearsal_root = repo_root / ".tmp" / "vm-slot-rehearsal" / target_arch
    rehearsal_root.mkdir(parents=True, exist_ok=True)

    # 2. Ephemeral signing certs + SSH login/host keys (never committed, R2).
    trusted_pair = ensure_ephemeral_signing_cert(
        rehearsal_root / "keys" / "trusted",
        common_name="Silvasonic VM Slot Test Signer",
    )
    foreign_pair = ensure_ephemeral_signing_cert(
        rehearsal_root / "keys" / "foreign",
        common_name="Silvasonic VM Foreign Untrusted Signer",
    )
    ssh_priv, ssh_pub = ensure_ssh_keypair(rehearsal_root / "keys" / "ssh")
    host_keys_dir = rehearsal_root / "keys" / "host-ssh"
    ensure_fixed_ssh_host_keys(host_keys_dir)

    bundle_key = compute_bundle_content_key(repo_root, arch=target_arch)
    content_key = compute_slot_rehearsal_key(
        repo_root,
        arch=target_arch,
        bundle_key=bundle_key,
        cert_sha256=trusted_pair.cert_sha256,
    )
    keyed_dir = rehearsal_root / f"set-{content_key}"
    keyed_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = keyed_dir / "rehearsal-manifest.json"
    current_link = rehearsal_root / "rehearsal-manifest.json"

    if manifest_file.is_file():
        with contextlib.suppress(VmError, KeyError, json.JSONDecodeError):
            prepared = _load_rehearsal_manifest(manifest_file)
            shutil.copy2(manifest_file, current_link)
            return prepared

    apt_cache = repo_root / ".tmp" / "image-cache"
    raw_a = _build_one_slot_image(
        repo_root,
        arch=target_arch,
        bundle=box_set.release_a,
        signing_cert=trusted_pair.cert_path,
        cache_dir=apt_cache,
        out_dir=keyed_dir / "raw-a",
        offline=offline_image_cache,
    )
    raw_b_same = _build_one_slot_image(
        repo_root,
        arch=target_arch,
        bundle=box_set.release_b,
        signing_cert=trusted_pair.cert_path,
        cache_dir=apt_cache,
        out_dir=keyed_dir / "raw-b-same",
        offline=True,
    )
    raw_b_schema = _build_one_slot_image(
        repo_root,
        arch=target_arch,
        bundle=box_set.release_b_schema,
        signing_cert=trusted_pair.cert_path,
        cache_dir=apt_cache,
        out_dir=keyed_dir / "raw-b-schema",
        offline=True,
    )

    vm_dir = keyed_dir / "vm-images"
    vm_dir.mkdir(parents=True, exist_ok=True)

    def _make_vm_meta(raw: SlotImageMeta, tag: str, *, mid: str | None) -> SlotImageMeta:
        vm_root = prepare_vm_slot_image(
            raw.root_img,
            vm_dir / f"{tag}-root.img",
            arch=target_arch,
            platform=platform,
            machine_id=mid,
        )
        return SlotImageMeta(
            boot_img=raw.boot_img,
            root_img=vm_root,
            release=raw.release,
            platform=platform,
            schema_head=raw.schema_head,
            built_at=raw.built_at,
            boot_size_bytes=raw.boot_size_bytes,
            boot_sha256=raw.boot_sha256,
            root_size_bytes=vm_root.stat().st_size,
            root_sha256=_sha256_file(vm_root),
        )

    vm_a = _make_vm_meta(raw_a, "a", mid=DEFAULT_MACHINE_ID)
    vm_b_same = _make_vm_meta(raw_b_same, "b-same", mid=None)
    vm_b_schema = _make_vm_meta(raw_b_schema, "b-schema", mid=None)

    bundles_dir = keyed_dir / "bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    bundle_b_same = _sign_slot_bundle(
        repo_root,
        meta=vm_b_same,
        key_path=trusted_pair.key_path,
        cert_path=trusted_pair.cert_path,
        output_path=bundles_dir / "b-same.slot",
    )
    bundle_b_schema = _sign_slot_bundle(
        repo_root,
        meta=vm_b_schema,
        key_path=trusted_pair.key_path,
        cert_path=trusted_pair.cert_path,
        output_path=bundles_dir / "b-schema.slot",
    )
    bundle_unsigned = make_unsigned_slot_bundle(bundle_b_same, bundles_dir / "unsigned.slot")
    bundle_foreign = _sign_slot_bundle(
        repo_root,
        meta=vm_b_same,
        key_path=foreign_pair.key_path,
        cert_path=foreign_pair.cert_path,
        output_path=bundles_dir / "foreign.slot",
    )
    bundle_tampered = make_tampered_slot_bundle(
        bundle_b_same, bundles_dir / "tampered.slot", target_member="boot.img.zst"
    )

    data_img = build_data_partition_image(
        keyed_dir / "data.img",
        size_mib=DEFAULT_SLOT_DISK_LAYOUT.data_mib,
        persistence_path=repo_root / "deploy" / "image" / "persistence.tsv",
        ssh_login_pub=ssh_pub,
        host_keys_dir=host_keys_dir,
        slot_a_meta=vm_a,
        machine_id=DEFAULT_MACHINE_ID,
        hostname=DEFAULT_VM_HOSTNAME,
    )
    base_disk = assemble_ab_slot_disk(
        keyed_dir / "slot-base.raw",
        boot_a_img=vm_a.boot_img,
        root_a_img=vm_a.root_img,
        data_img=data_img,
        default_partition=3,
        trial_partition=4,
        layout=DEFAULT_SLOT_DISK_LAYOUT,
    )

    manifest_doc: dict[str, Any] = {
        "schema_version": 1,
        "arch": target_arch,
        "platform": platform,
        "content_key": content_key,
        "rehearsal_dir": str(keyed_dir),
        "base_disk": str(base_disk),
        "ssh_private_key": str(ssh_priv),
        "ssh_public_key": str(ssh_pub),
        "host_keys_dir": str(host_keys_dir),
        "signing_cert": str(trusted_pair.cert_path),
        "signing_key": str(trusted_pair.key_path),
        "foreign_cert": str(foreign_pair.cert_path),
        "foreign_key": str(foreign_pair.key_path),
        "image_a": vm_a.to_dict(),
        "image_b_same": vm_b_same.to_dict(),
        "image_b_schema": vm_b_schema.to_dict(),
        "bundle_b_same": str(bundle_b_same),
        "bundle_b_schema": str(bundle_b_schema),
        "bundle_unsigned": str(bundle_unsigned),
        "bundle_foreign": str(bundle_foreign),
        "bundle_tampered": str(bundle_tampered),
        "machine_id": DEFAULT_MACHINE_ID,
        "hostname": DEFAULT_VM_HOSTNAME,
    }
    manifest_text = json.dumps(manifest_doc, indent=2) + "\n"
    manifest_file.write_text(manifest_text, encoding="utf-8")
    current_link.write_text(manifest_text, encoding="utf-8")
    return _load_rehearsal_manifest(manifest_file)


def _load_rehearsal_manifest(manifest_path: Path) -> PreparedSlotRehearsal:
    if not manifest_path.is_file():
        raise VmError(
            f"prepared slot rehearsal manifest missing at {manifest_path}. "
            "Run 'just build-vm-slots' first; tests build and download nothing."
        )
    doc: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    prepared = PreparedSlotRehearsal(
        arch=str(doc["arch"]),
        platform=str(doc["platform"]),
        rehearsal_dir=Path(str(doc["rehearsal_dir"])),
        base_disk=Path(str(doc["base_disk"])),
        ssh_private_key=Path(str(doc["ssh_private_key"])),
        ssh_public_key=Path(str(doc["ssh_public_key"])),
        host_keys_dir=Path(str(doc["host_keys_dir"])),
        signing_cert=Path(str(doc["signing_cert"])),
        signing_key=Path(str(doc["signing_key"])),
        foreign_cert=Path(str(doc["foreign_cert"])),
        foreign_key=Path(str(doc["foreign_key"])),
        image_a=SlotImageMeta.from_dict(doc["image_a"]),
        image_b_same=SlotImageMeta.from_dict(doc["image_b_same"]),
        image_b_schema=SlotImageMeta.from_dict(doc["image_b_schema"]),
        bundle_b_same=Path(str(doc["bundle_b_same"])),
        bundle_b_schema=Path(str(doc["bundle_b_schema"])),
        bundle_unsigned=Path(str(doc["bundle_unsigned"])),
        bundle_foreign=Path(str(doc["bundle_foreign"])),
        bundle_tampered=Path(str(doc["bundle_tampered"])),
        machine_id=str(doc["machine_id"]),
        hostname=str(doc["hostname"]),
    )
    required_files = (
        prepared.base_disk,
        prepared.ssh_private_key,
        prepared.ssh_public_key,
        prepared.signing_cert,
        prepared.signing_key,
        prepared.foreign_cert,
        prepared.foreign_key,
        prepared.image_a.boot_img,
        prepared.image_a.root_img,
        prepared.image_b_same.boot_img,
        prepared.image_b_same.root_img,
        prepared.image_b_schema.boot_img,
        prepared.image_b_schema.root_img,
        prepared.bundle_b_same,
        prepared.bundle_b_schema,
        prepared.bundle_unsigned,
        prepared.bundle_foreign,
        prepared.bundle_tampered,
    )
    missing = [str(p) for p in required_files if not p.is_file()]
    if missing:
        raise VmError(
            "prepared slot rehearsal artifacts missing (run 'just build-vm-slots' first): "
            + ", ".join(missing)
        )
    if not _cert_has_remaining_validity(prepared.signing_cert, min_remaining_seconds=0):
        raise VmError(
            f"prepared slot rehearsal signing certificate expired: {prepared.signing_cert}. "
            "Re-run 'just build-vm-slots' to renew the ephemeral certificate and bundles."
        )
    return prepared


def find_prepared_slot_rehearsal(
    repo_root: Path,
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
) -> PreparedSlotRehearsal:
    """Locate pre-built slot rehearsal images, bundles, and base disk without building (R1)."""
    target_arch = arch or host_arch()
    source = os.environ if env is None else env
    raw_dir = source.get(VM_SLOT_REHEARSAL_DIR_ENV, "").strip()
    if raw_dir:
        base = Path(raw_dir).expanduser().resolve()
        manifest_path = base if base.is_file() else base / "rehearsal-manifest.json"
    else:
        manifest_path = (
            repo_root / ".tmp" / "vm-slot-rehearsal" / target_arch / "rehearsal-manifest.json"
        )
    return _load_rehearsal_manifest(manifest_path)


# ── Runtime VM wrapper (R1, R2, R9, R12) ──────────────────────────────────────


class SlotRehearsalVm:
    """Ergonomic wrapper over :class:`FirmwareStationVm` for real A/B slot rehearsal cases."""

    def __init__(
        self,
        disk_path: Path,
        *,
        work_dir: Path,
        ssh_key: Path,
        arch: str,
        platform: str,
        case_name: str,
        ram_mb: int = VM_SLOT_RAM_MIB,
        disk_cache: str = "unsafe",
        watchdog_enabled: bool = True,
        on_invalid_partition: OnInvalidBootPartition = "halt",
        walk_preferred_partition: int | None = None,
    ) -> None:
        """Create a slot-rehearsal VM handle on ``disk_path`` (not yet started)."""
        self.disk_path = disk_path
        self.work_dir = work_dir
        self.arch = arch
        self.platform = platform
        self.case_name = case_name
        self.journal_log = work_dir / "guest-journal.log"
        self.vm = FirmwareStationVm(
            disk_path,
            work_dir=work_dir,
            ssh_key=ssh_key,
            arch=arch,
            case_name=case_name,
            restrict_network=True,
            disk_cache=disk_cache,
            ram_mb=ram_mb,
            cpus=2,
            watchdog_enabled=watchdog_enabled,
            on_invalid_partition=on_invalid_partition,
            walk_preferred_partition=walk_preferred_partition,
        )

    def slot_env(self) -> dict[str, str]:
        """Environment variables directing ``silvasonic-slot`` to the rig's DT and platform."""
        env = {"SILVASONIC_SLOT_PLATFORM": self.platform}
        if self.arch != "arm64":
            env["SILVASONIC_SLOT_DT_ROOT"] = "/run/silvasonic-dt"
        return env

    def start(
        self,
        *,
        boot_timeout: float = 180.0,
        wait_ssh: bool = True,
        wait_systemd: bool = True,
    ) -> BootPlan:
        """Start the guest through the firmware stand-in."""
        return self.vm.start(
            boot_timeout=boot_timeout,
            wait_ssh=wait_ssh,
            wait_systemd=wait_systemd,
        )

    def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
        check: bool = False,
        input_text: str | None = None,
    ) -> VmCommandResult:
        """Run ``cmd`` as root inside the guest over SSH."""
        return self.vm.exec(cmd, env=env, timeout=timeout, check=check, input_text=input_text)

    def exec_as_user(
        self,
        user: str,
        cmd: Sequence[str],
        *,
        timeout: float = 60.0,
        check: bool = False,
    ) -> VmCommandResult:
        """Run ``cmd`` inside the guest over SSH authenticated as ``user`` (e.g. ``station``)."""
        if self.vm.ssh_port <= 0:
            raise VmError(f"VM {self.case_name} has no active SSH port")
        argv = build_ssh_cmd(
            port=self.vm.ssh_port,
            key_path=self.vm.ssh_key,
            remote_cmd=cmd,
            user=user,
        )
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        res = VmCommandResult(
            args=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
        if check and res.returncode != 0:
            raise VmError(
                f"SSH ({user}) command failed (exit {res.returncode}): {cmd}\n"
                f"STDOUT: {res.stdout[-1500:]}\nSTDERR: {res.stderr[-1500:]}"
            )
        return res

    def slot_cmd(
        self,
        *args: str,
        json_output: bool = False,
        extra_env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
        check: bool = False,
    ) -> VmCommandResult:
        """Run ``silvasonic-slot`` inside the guest with the rig's DT/platform env vars."""
        cmd = ["/usr/local/sbin/silvasonic-slot"]
        if json_output:
            cmd.append("--json")
        cmd.extend(args)
        env = self.slot_env()
        if extra_env:
            env.update(extra_env)
        return self.vm.exec(cmd, env=env, timeout=timeout, check=check)

    def slot_status(self) -> dict[str, Any]:
        """Return parsed JSON output of ``silvasonic-slot --json status``."""
        res = self.slot_cmd("status", json_output=True, check=True)
        parsed: dict[str, Any] = json.loads(res.stdout)
        return parsed

    def wait_for_exit(self, *, timeout: float = 180.0) -> GuestExitRecord:
        """Wait for QEMU to exit and update the firmware state machine."""
        return self.vm.wait_for_exit(timeout=timeout)

    def shutdown(self, *, timeout: float = 60.0) -> GuestExitRecord | None:
        """Cleanly power off the guest."""
        return self.vm.shutdown(timeout=timeout)

    def power_cut(self) -> GuestExitRecord:
        """Hard-kill QEMU with ``SIGKILL``."""
        return self.vm.power_cut()

    def close(self) -> None:
        """Stop QEMU and release sockets."""
        self.vm.close()

    def wait_for_trial_confirmation(self, *, timeout: float = 180.0) -> dict[str, Any]:
        """Wait until ``silvasonic-slot-confirm.service`` settles and return ``slot_status()``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            res = self.exec(
                [
                    "systemctl",
                    "show",
                    "silvasonic-slot-confirm.service",
                    "--property=ActiveState,SubState,Result",
                ],
                timeout=20.0,
                check=False,
            )
            props = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
            state = props.get("ActiveState", "")
            if state in ("active", "failed"):
                return self.slot_status()
            time.sleep(1.0)
        raise VmError(
            f"silvasonic-slot-confirm.service did not finish within {timeout}s in {self.case_name}"
        )

    def wait_for_recorder_segment_after_boot(
        self,
        *,
        mic: UsbMicSpec = DEFAULT_USB_MIC,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Wait for the virtual USB mic's Recorder to finish a valid FLAC after last boot (R12)."""
        probe_py = (
            "import json, subprocess\n"
            "from pathlib import Path\n"
            "def _valid_flac(path):\n"
            "    try:\n"
            "        with path.open('rb') as fh:\n"
            "            if fh.read(4) != b'fLaC':\n"
            "                return False\n"
            "            first = True\n"
            "            while True:\n"
            "                hdr = fh.read(4)\n"
            "                if len(hdr) != 4:\n"
            "                    return False\n"
            "                is_last = bool(hdr[0] & 0x80)\n"
            "                btype = hdr[0] & 0x7F\n"
            "                blen = int.from_bytes(hdr[1:4], 'big')\n"
            "                if btype == 127:\n"
            "                    return False\n"
            "                if first:\n"
            "                    if btype != 0 or blen != 34:\n"
            "                        return False\n"
            "                    body = fh.read(34)\n"
            "                    if len(body) != 34:\n"
            "                        return False\n"
            "                    v = int.from_bytes(body[10:18], 'big')\n"
            "                    sr = (v >> 44) & 0xFFFFF\n"
            "                    ch = ((v >> 41) & 0x7) + 1\n"
            "                    bps = ((v >> 36) & 0x1F) + 1\n"
            "                    total = v & 0xFFFFFFFFF\n"
            "                    if sr <= 0 or ch < 1 or bps < 4 or total <= 0:\n"
            "                        return False\n"
            "                    if not any(body[18:34]):\n"
            "                        return False\n"
            "                    first = False\n"
            "                else:\n"
            "                    skipped = fh.read(blen)\n"
            "                    if len(skipped) != blen:\n"
            "                        return False\n"
            "                if is_last:\n"
            "                    break\n"
            "            frame_head = fh.read(6)\n"
            "            if len(frame_head) < 6:\n"
            "                return False\n"
            "            sync = int.from_bytes(frame_head[:2], 'big')\n"
            "            return (sync & 0xFFFE) == 0xFFF8\n"
            "    except OSError:\n"
            "        return False\n"
            "btime = 0.0\n"
            "for ln in Path('/proc/stat').read_text().splitlines():\n"
            "    if ln.startswith('btime '):\n"
            "        btime = float(ln.split()[1])\n"
            "        break\n"
            "boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()\n"
            f"mic_unit = {USB_MIC_UNIT!r}\n"
            f"rec_unit = {mic.recorder_unit!r}\n"
            "mic_ok = subprocess.run(['systemctl', 'is-active', '-q', mic_unit]).returncode == 0\n"
            "rec_ok = subprocess.run(['systemctl', 'is-active', '-q', rec_unit]).returncode == 0\n"
            "rec_root = Path('/var/lib/silvasonic/recorder')\n"
            "segs = []\n"
            "if rec_root.is_dir():\n"
            "    for p in sorted(rec_root.glob('*/data/raw/**/*.flac')):\n"
            "        try:\n"
            "            st = p.stat()\n"
            "        except OSError:\n"
            "            continue\n"
            "        flac_ok = (\n"
            "            _valid_flac(p) if (st.st_mtime > btime and st.st_size > 0) else False\n"
            "        )\n"
            "        segs.append({'path': str(p), 'mtime': st.st_mtime, "
            "'size': st.st_size, 'flac_ok': flac_ok})\n"
            "print(json.dumps({'boot_wall_s': btime, 'boot_id': boot_id, "
            "'mic_unit': mic_unit, 'mic_unit_active': mic_ok, "
            "'recorder_unit_active': rec_ok, 'segments': segs}))\n"
        )
        deadline = time.monotonic() + timeout
        last_report: dict[str, Any] = {}
        last_findings: list[str] = ["no probe executed"]
        while time.monotonic() < deadline:
            res = self.exec(["python3", "-I", "-B", "-c", probe_py], timeout=30.0, check=False)
            if res.returncode == 0 and res.stdout.strip():
                last_report = json.loads(res.stdout.strip())
                last_findings = evaluate_recording_after_boot(last_report)
                if not last_findings:
                    return last_report
            else:
                detail = (res.stderr or res.stdout).strip()[-400:]
                last_findings = [f"guest probe failed (rc={res.returncode}): {detail}"]
                if "Traceback" in res.stderr or "FileNotFoundError" in res.stderr:
                    raise VmError(
                        f"R12 guest probe crashed in {self.case_name}: {last_findings[0]}"
                    )
            time.sleep(1.5)
        raise VmError(
            f"R12 recording-after-boot check failed within {timeout}s in {self.case_name}: "
            f"{'; '.join(last_findings)} (last={last_report!r})"
        )

    def capture_guest_journal(self, dest_path: Path | None = None) -> str:
        """Save the guest's systemd journal to disk and return a failure summary (R9)."""
        target = dest_path or self.journal_log
        chunks: list[str] = [self.vm.collect_diagnostics(lines=120)]
        if self.vm.is_running and self.vm.ssh_port > 0:
            for label, cmd in (
                ("boots", ["journalctl", "--list-boots", "--no-pager"]),
                ("failed-units", ["systemctl", "--failed", "--no-legend"]),
                ("journal-current-boot", ["journalctl", "-b", "--no-pager", "-n", "400"]),
                ("journal-previous-boot", ["journalctl", "-b", "-1", "--no-pager", "-n", "120"]),
            ):
                with contextlib.suppress(VmError, subprocess.SubprocessError):
                    r = self.exec(cmd, timeout=20.0, check=False)
                    if r.stdout.strip():
                        chunks.append(f"--- {label} ---\n{r.stdout.strip()}")
        full_text = "\n\n".join(chunks) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(full_text, encoding="utf-8")
        return f"guest journal saved to {target}\n" + "\n".join(full_text.splitlines()[-120:])


__all__ = [
    "ARCH_TO_PLATFORM",
    "CASE1_REQUIRED_ENABLED_UNITS",
    "DEFAULT_GATEWAY_PASSWORD_HASH",
    "DEFAULT_GATEWAY_USER",
    "DEFAULT_MACHINE_ID",
    "DEFAULT_SLOT_DISK_LAYOUT",
    "DEFAULT_VM_HOSTNAME",
    "FIXED_GIDS",
    "FIXED_UIDS",
    "KNOWN_PERSISTENCE_ROWS",
    "REQUIRED_SSH_HOST_KEY_TYPES",
    "VM_SLOT_MAX_PARALLEL_GUESTS",
    "VM_SLOT_RAM_MIB",
    "VM_SLOT_REHEARSAL_DIR_ENV",
    "VM_SLOT_WORKERS_ENV",
    "PersistenceRow",
    "PreparedSlotRehearsal",
    "SigningKeyPair",
    "SlotDiskLayout",
    "SlotImageMeta",
    "SlotRehearsalVm",
    "assemble_ab_slot_disk",
    "build_data_partition_image",
    "compute_parallel_vm_workers",
    "compute_slot_rehearsal_key",
    "create_case_disk",
    "ensure_ephemeral_signing_cert",
    "evaluate_case1_guest_report",
    "evaluate_case2_persistence",
    "evaluate_case3_pruned_set_asides",
    "evaluate_recording_after_boot",
    "evaluate_sshd_effective_policy",
    "find_prepared_slot_rehearsal",
    "inject_root_files",
    "load_persistence_rows",
    "make_tampered_slot_bundle",
    "make_unsigned_slot_bundle",
    "mutate_boot_cmdline",
    "mutate_root_fstab_remove_bind",
    "parse_accept_station_resources",
    "parse_iw_reg_country",
    "prepare_slot_rehearsal",
    "prepare_vm_slot_image",
    "read_ext4_file_optional",
    "read_host_available_ram_bytes",
    "render_vm_reboot_wrapper",
    "render_vm_slot_unit_dropin",
    "render_vm_sshd_dropin",
    "scan_vm_ssh_host_keys",
    "snapshot_sqlite_files",
    "validate_persistence_table_coverage",
    "verify_pinned_ssh_login",
    "write_bootsel_autoboot",
]
