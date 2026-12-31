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

import ast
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
import shlex
import shutil
import statistics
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
    derive_higher_version,
    derive_second_commit,
    find_derived_bundles,
    host_arch,
    read_bundle_info,
    repack_bundle,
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
    "silvasonic-update-fetch": 454,
    "station": 1000,
}
FIXED_GIDS: dict[str, int] = {
    "root": 0,
    "silvasonic": 450,
    "caddy": 451,
    "systemd-timesync": 452,
    "systemd-journal": 453,
    "silvasonic-update-fetch": 454,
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
    "silvasonic-update.timer": "timers.target.wants",
}

#: Complete set of non-``image``/non-``absent`` rows from ``deploy/image/persistence.tsv`` (R4).
#: Keyed by ``(kind, data_rel, target_path)``. Any new row added to ``persistence.tsv`` that is
#: not ``image`` or ``absent`` MUST be added here and verified by Case 2, or tests fail loudly.
KNOWN_PERSISTENCE_ROWS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("bind", "silvasonic", "/var/lib/silvasonic"),
        ("data_only", "update", ""),
        ("data_only", "update-spool", ""),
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
    days: int = 365,
    min_remaining_days: int = 200,
) -> SigningKeyPair:
    """Create (or reuse if still valid) a runtime-only RSA-2048 X.509 signing keypair.

    The defaults keep a reused certificate above the 180 days the provisioning writer asks of
    a bundle's signer (``bundle_cache.MIN_CERT_VALIDITY_DAYS``).
    """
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


def standin_models_files() -> dict[str, bytes]:
    """Return ``{rel_path: bytes}`` for the offline stand-in models in ``station_box`` bundles.

    Derived directly from
    :func:`silvasonic.test_utils.station_box.bundle.create_standin_models_cache` so ``data.img``
    and VM checkpoints stay in exact SHA-256 sync with the release manifests.
    """
    import zipfile

    from silvasonic.test_utils.station_box.bundle import create_standin_models_cache

    out: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix=".standin-models-") as td:
        models, cache_dir = create_standin_models_cache(Path(td))
        for entry in models:
            rel = str(entry["path"]).lstrip("/")
            direct = cache_dir / rel
            if direct.is_file():
                out[rel] = direct.read_bytes()
                continue
            archive_url = str(entry.get("archive_url") or "")
            archive_member = str(entry.get("archive_member") or "")
            if archive_url and archive_member:
                archive_path = cache_dir / Path(archive_url).name
                with zipfile.ZipFile(archive_path, "r") as zf:
                    out[rel] = zf.read(archive_member)
                continue
            raise VmError(f"cannot extract stand-in model bytes for {entry!r}")
    return out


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
    models_files: Mapping[str, bytes] | None = None,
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

        # Optional offline stand-in models under /data/silvasonic/models (live run 2: 05a/05b/05c).
        if models_files:
            silv_uid = FIXED_UIDS["silvasonic"]
            silv_gid = FIXED_GIDS["silvasonic"]
            model_dirs: set[str] = {"silvasonic/models"}
            for rel, payload in sorted(models_files.items()):
                clean_rel = rel.lstrip("/")
                full_rel = f"silvasonic/models/{clean_rel}"
                _write_file(full_rel, payload, uid=silv_uid, gid=silv_gid, mode=0o644)
                cur_parent = Path(full_rel).parent
                while cur_parent.as_posix().startswith("silvasonic/models"):
                    model_dirs.add(cur_parent.as_posix())
                    cur_parent = cur_parent.parent
            for mdir in sorted(model_dirs):
                _mkdir(mdir, uid=silv_uid, gid=silv_gid, mode=0o755)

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


def _ext4_partition_needs_recovery(spec: str) -> bool:
    """Return True if an ext4 superblock has ``needs_recovery`` or a non-clean state (LX2)."""
    debugfs = _require_tool("debugfs")
    proc = _run_tool([debugfs, "-R", "stats", spec], context=f"debugfs stats {spec}")
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line.startswith("Filesystem features:") and "needs_recovery" in line.split():
            return True
        if line.startswith("Filesystem state:"):
            state = line.split(":", 1)[1].strip()
            if state != "clean":
                return True
    return False


def _replay_ext4_partition_journal(
    disk_path: Path,
    start_bytes: int,
    size_bytes: int,
    work_dir: Path,
) -> None:
    """Extract an ext4 partition slice, run ``e2fsck -fy`` (exit 0/1 only), and write back (LX2).

    ``e2fsck`` strips ``?offset=`` when re-opening a filesystem after replaying its journal, so
    we replay on an extracted slice and copy only modified chunks back into ``disk_path``.
    """
    e2fsck = _require_tool("e2fsck")
    part_img = work_dir / "ext4-replay.img"
    chunk_size = 1024 * 1024
    with disk_path.open("rb") as src, part_img.open("wb") as dst:
        dst.truncate(size_bytes)
        src.seek(start_bytes)
        rem = size_bytes
        pos = 0
        while rem > 0:
            buf = src.read(min(chunk_size, rem))
            if not buf:
                break
            if any(buf):
                dst.seek(pos)
                dst.write(buf)
            pos += len(buf)
            rem -= len(buf)

    proc = subprocess.run(
        [e2fsck, "-fy", str(part_img)],
        capture_output=True,
        text=True,
        timeout=300.0,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise VmError(
            f"e2fsck -fy on ext4 partition slice (offset={start_bytes}) failed "
            f"(exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )

    with part_img.open("rb") as src, disk_path.open("r+b") as dst:
        rem = size_bytes
        pos = 0
        while rem > 0:
            n = min(chunk_size, rem)
            new_buf = src.read(n)
            dst.seek(start_bytes + pos)
            old_buf = dst.read(len(new_buf))
            if new_buf != old_buf:
                dst.seek(start_bytes + pos)
                dst.write(new_buf)
            pos += len(new_buf)
            rem -= len(new_buf)


def inject_root_files(
    disk_path: Path,
    partition: int | str,
    *,
    files: Mapping[str, bytes] | None = None,
    modes: Mapping[str, int] | None = None,
    symlinks: Sequence[tuple[str, str]] = (),
    removals: Sequence[str] = (),
) -> None:
    """Mutate files/symlinks inside an ext4 partition of a raw disk image without root (LX2).

    Replays any dirty ext4 journal via ``e2fsck -fy`` before writing (accepting exit 0/1 only)
    and verifies every written file and removal by reading back from the image.
    """
    table = read_partition_table(disk_path)
    entry = table.find_partition(partition)
    spec = f"{disk_path}?offset={entry.start_bytes}"

    with tempfile.TemporaryDirectory(dir=disk_path.parent, prefix=".inject-") as td:
        td_path = Path(td)
        if _ext4_partition_needs_recovery(spec):
            _replay_ext4_partition_journal(disk_path, entry.start_bytes, entry.size_bytes, td_path)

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

        for guest_path, expected in sorted((files or {}).items()):
            norm = guest_path if guest_path.startswith("/") else f"/{guest_path}"
            actual = read_ext4_file(disk_path, partition, norm)
            if actual != expected:
                raise VmError(
                    f"inject_root_files read-back mismatch for {norm} on {partition}: "
                    f"expected {len(expected)} bytes, got {len(actual)} bytes"
                )
        for rem in removals:
            norm = rem if rem.startswith("/") else f"/{rem}"
            if read_ext4_file_optional(disk_path, partition, norm) is not None:
                raise VmError(
                    f"inject_root_files removal verification failed: {norm} still exists "
                    f"on {partition}"
                )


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


def mutate_boot_config_txt(
    disk_path: Path,
    partition: int | str,
    *,
    remove_keys: Sequence[str] = (),
    set_keys: Mapping[str, str] | None = None,
) -> str:
    """Modify ``config.txt`` inside a FAT boot partition without root (Case 6 controls)."""
    mcopy = _require_tool("mcopy")
    table = read_partition_table(disk_path)
    entry = table.find_partition(partition)
    current = read_fat_file(disk_path, partition, "config.txt").decode("utf-8")
    remove_set = {k.strip().lower() for k in remove_keys}
    updates = {k.strip().lower(): (k.strip(), str(v)) for k, v in (set_keys or {}).items()}
    seen_updates: set[str] = set()

    out_lines: list[str] = []
    for raw_line in current.splitlines():
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip().lower()
            if key in remove_set:
                continue
            if key in updates:
                orig_k, new_v = updates[key]
                out_lines.append(f"{orig_k}={new_v}")
                seen_updates.add(key)
                continue
        out_lines.append(raw_line)
    for key, (orig_k, new_v) in updates.items():
        if key not in seen_updates:
            out_lines.append(f"{orig_k}={new_v}")
    updated = "\n".join(out_lines) + "\n"

    with tempfile.TemporaryDirectory(dir=disk_path.parent, prefix=".configtxt-") as td:
        tmp_f = Path(td) / "config.txt"
        tmp_f.write_text(updated, encoding="utf-8")
        _run_tool(
            [
                mcopy,
                "-o",
                "-i",
                f"{disk_path}@@{entry.start_bytes}",
                str(tmp_f),
                "::config.txt",
            ],
            env={**os.environ, "MTOOLS_SKIP_CHECK": "1"},
            context="mcopy config.txt",
        )
    return updated


def mutate_root_fstab_option(
    disk_path: Path,
    partition: int | str,
    target_path: str,
    *,
    remove_options: Sequence[str] = (),
    add_options: Sequence[str] = (),
) -> str:
    """Mutate mount options for ``target_path`` inside ``/etc/fstab`` on an ext4 partition."""
    raw = read_ext4_file(disk_path, partition, "/etc/fstab").decode("utf-8")
    remove_set = set(remove_options)
    out_lines: list[str] = []
    changed = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            cols = stripped.split()
            if len(cols) >= 4 and cols[1] == target_path:
                opts = [o for o in cols[3].split(",") if o and o not in remove_set]
                for extra in add_options:
                    if extra not in opts:
                        opts.append(extra)
                cols[3] = ",".join(opts) if opts else "defaults"
                out_lines.append(" ".join(cols))
                changed += 1
                continue
        out_lines.append(line)
    if changed == 0:
        raise VmError(f"no /etc/fstab entry found for {target_path!r} on {partition}")
    updated = "\n".join(out_lines) + "\n"
    inject_root_files(
        disk_path,
        partition,
        files={"/etc/fstab": updated.encode("utf-8")},
        modes={"/etc/fstab": 0o644},
    )
    return updated


def mutate_gpt_partition_label(
    disk_path: Path,
    partition_index: int,
    new_label: str,
) -> None:
    """Change the GPT PARTLABEL of ``partition_index`` in place without root (Case 10)."""
    sfdisk = _require_tool("sfdisk")
    _run_tool(
        [sfdisk, "--part-label", str(disk_path), str(partition_index), new_label],
        context=f"sfdisk --part-label {partition_index} {new_label}",
    )


def mutate_root_remove_unit_directive(
    disk_path: Path,
    partition: int | str,
    unit_paths: Sequence[str],
    *,
    key: str,
) -> int:
    """Strip only lines setting ``key=...`` from systemd unit/drop-in files on ext4 (L1).

    Preserves every other directive (``ExecStart``, ``EnvironmentFile``, hardening)
    verbatim and fails loudly if no matching line existed across ``unit_paths``.
    """
    prefix = f"{key.strip()}="
    updated_files: dict[str, bytes] = {}
    modes: dict[str, int] = {}
    removed_count = 0
    for guest_path in unit_paths:
        raw_bytes = read_ext4_file_optional(disk_path, partition, guest_path)
        if raw_bytes is None:
            continue
        text = raw_bytes.decode("utf-8")
        kept: list[str] = []
        file_removed = 0
        for line in text.splitlines():
            if line.strip().startswith(prefix):
                file_removed += 1
                continue
            kept.append(line)
        if file_removed > 0:
            updated_files[guest_path] = ("\n".join(kept) + "\n").encode("utf-8")
            modes[guest_path] = 0o644
            removed_count += file_removed
    if removed_count == 0:
        raise VmError(
            f"no {prefix!r} directive found in {list(unit_paths)!r} on partition {partition!r}"
        )
    inject_root_files(disk_path, partition, files=updated_files, modes=modes)
    return removed_count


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
    """Verify step 10 kept exactly one set-aside, the newest seeded one or a newer one (L6).

    One copy stays for a rollback (ADR-0056 P1 R4); a trial that restored nothing adds none.
    """
    findings: list[str] = []
    if len(remaining_paths) != 1:
        findings.append(
            f"expected exactly 1 surviving set-aside database, got {len(remaining_paths)}: "
            f"{list(remaining_paths)}"
        )
    max_seeded = max(seeded_timestamps)
    ts_re = re.compile(r"\.rollback-(\d{8}T\d{6}Z)$")
    for path in remaining_paths:
        match = ts_re.search(path)
        if match is None:
            findings.append(f"unexpected set-aside filename without UTC timestamp: {path}")
        elif match.group(1) < max_seeded:
            findings.append(f"older set-aside {path} was kept instead of {max_seeded}")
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
        elif key == ("data_only", "update-spool", ""):
            if slot_a.get("update_spool_marker") != slot_b.get(
                "update_spool_marker"
            ) or not slot_b.get("update_spool_marker"):
                findings.append("/data/update-spool marker missing in slot B")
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


_SEGMENT_RUN_ID_RE = re.compile(r"_([0-9a-f]{8})_\d{8}(?:_unsynced)?\.flac$")
_RUN_ID_HEX_RE = re.compile(r"^[0-9a-f]{8}$")


def extract_segment_run_id(filename_or_path: str) -> str | None:
    """Extract the 8-hex ``run_id`` from a promoted Recorder ``.flac`` filename (LX6)."""
    name = Path(filename_or_path).name
    if name.endswith(".part.flac"):
        return None
    m = _SEGMENT_RUN_ID_RE.search(name)
    return m.group(1) if m is not None else None


def filter_set_aside_db_paths(paths: Sequence[str]) -> list[str]:
    """Return sorted set-aside SQLite DB paths excluding ``-wal``/``-shm`` sidecars (LX5)."""
    return sorted(
        p
        for p in paths
        if "silvasonic.db.rollback-" in Path(p).name and not p.endswith(("-wal", "-shm"))
    )


def evaluate_recording_after_boot(report: Mapping[str, Any]) -> list[str]:
    """Verify R12/R8/LX6: virtual mic active and Recorder finished a FLAC for the current run."""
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

    enforce_run = "current_run_id" in report
    current_run_id: str | None = None
    if enforce_run:
        raw_run = report.get("current_run_id")
        if not isinstance(raw_run, str) or not _RUN_ID_HEX_RE.fullmatch(raw_run):
            findings.append(f"current boot Recorder run_id not yet observed: {raw_run!r}")
        else:
            current_run_id = raw_run
        if "status_state" in report and report.get("status_state") != "recording":
            st_val = report.get("status_state")
            findings.append(f"Recorder status.json state is {st_val!r}, expected 'recording'")
        if "status_segments_promoted" in report:
            promoted = report.get("status_segments_promoted")
            if not isinstance(promoted, int) or promoted < 1:
                findings.append(
                    f"Recorder status.json segments_promoted={promoted!r}, expected >= 1"
                )
        if (
            "journal_has_current_run" in report
            and report.get("journal_has_current_run") is not True
        ):
            findings.append(
                f"Recorder segment journal does not yet contain current_run_id={current_run_id!r}"
            )

    segments = list(report.get("segments", ()))
    after_boot: list[Mapping[str, Any]] = []
    for seg in segments:
        if not isinstance(seg, Mapping):
            continue
        path_str = str(seg.get("path", ""))
        if path_str.endswith(".part.flac"):
            continue
        if not (
            float(seg.get("mtime", 0.0)) > boot_wall_s
            and int(seg.get("size", 0)) > 0
            and seg.get("flac_ok") is True
        ):
            continue
        if enforce_run:
            seg_run = seg.get("run_id")
            if not isinstance(seg_run, str) or not seg_run:
                seg_run = extract_segment_run_id(path_str)
            if current_run_id is None or seg_run != current_run_id:
                continue
        after_boot.append(seg)
    if not after_boot:
        if enforce_run:
            findings.append(
                f"no valid promoted FLAC segment finished for current_run_id={current_run_id!r} "
                f"after boot_wall_s={boot_wall_s:.1f} (observed {len(segments)} total segments)"
            )
        else:
            findings.append(
                f"no valid promoted FLAC segment finished after boot_wall_s={boot_wall_s:.1f} "
                f"(observed {len(segments)} total segments)"
            )
    return findings


# ── AB3c fault rehearsal constants, renderers, parsers, and evaluators ─────────

#: Serial/stdout marker emitted by the trial-only guest kill hook before blocking for SIGKILL.
KILL_HOOK_MARKER_PREFIX: str = "SILVASONIC_KILL_HOOK_REACHED"

#: Arm file on ``/data`` telling trial-only guard/confirm drop-ins which point to stop at.
KILL_HOOK_ARM_FILE: str = "/data/update/.vm-kill-point"

#: Synthetic point name for Case 4 step 7 (power cut in trial boot before step 8 guard writes).
CASE4_STEP7_POINT: str = "step7.trial_boot_before_guard"

#: All five SQLite database-client systemd services (ADR-0056 §2.4, §6.3).
DB_CLIENT_UNITS: tuple[str, ...] = (
    "silvasonic-controller.service",
    "silvasonic-processor.service",
    "silvasonic-api.service",
    "silvasonic-birdnet.service",
    "silvasonic-bats.service",
)

#: All six slot switcher units forbidden from appearing in the Recorder's start chain (R5).
SWITCHER_UNIT_NAMES: tuple[str, ...] = (
    "silvasonic-slot-guard.service",
    "silvasonic-slot-confirm.service",
    "silvasonic-slot-deadline.timer",
    "silvasonic-slot-deadline.service",
    "silvasonic-slot-outer-deadline.timer",
    "silvasonic-slot-outer-deadline.service",
)

#: Case 11 limits (seconds) on KVM with four guests at a time: the slowest of ten boots took
#: 6.3 s from the kernel's start to the first sample and left a gap of 7.9 s; more than twice that.
CASE11_DEFAULT_MAX_BOOT_S: float = 15.0
CASE11_DEFAULT_MAX_GAP_S: float = 20.0


@dataclasses.dataclass(frozen=True)
class Case4CutExpectation:
    """Expected post-power-cut state for one write point of ADR-0044 §5.4 steps 2-10."""

    point: str
    expected_boot_slot: Literal["a", "b"]
    expected_confirmed_slot: Literal["a", "b"]
    expected_slot_b_status: Literal["empty", "writing", "written", "confirmed"]
    retry_action: Literal["install", "activate", "verify_confirmed_idempotent"]


def _load_switcher_constant_tuple(repo_root: Path, constant_name: str) -> tuple[str, ...]:
    switcher_py = (
        repo_root
        / "deploy"
        / "slot"
        / "usr"
        / "local"
        / "libexec"
        / "silvasonic_slot"
        / "switcher.py"
    )
    if not switcher_py.is_file():
        raise VmError(f"switcher.py not found: {switcher_py}")
    tree = ast.parse(switcher_py.read_text(encoding="utf-8"))
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == constant_name for t in node.targets):
                value = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == constant_name
        ):
            value = node.value
        if value is not None:
            parsed = ast.literal_eval(value)
            if isinstance(parsed, (tuple, list)):
                return tuple(str(x) for x in parsed)
    raise VmError(f"{constant_name} not found in {switcher_py}")


def load_switcher_write_kill_points(repo_root: Path) -> tuple[str, ...]:
    """Read ``ALL_WRITE_KILL_POINTS`` statically from ``deploy/slot/.../switcher.py``."""
    return _load_switcher_constant_tuple(repo_root, "ALL_WRITE_KILL_POINTS")


def load_switcher_guard_write_kill_points(repo_root: Path) -> tuple[str, ...]:
    """Read ``GUARD_WRITE_KILL_POINTS`` statically from ``deploy/slot/.../switcher.py`` (M3)."""
    return _load_switcher_constant_tuple(repo_root, "GUARD_WRITE_KILL_POINTS")


def expected_case4_cut_outcome(point: str) -> Case4CutExpectation:
    """Return the ADR-0044 §5.4 expected post-power-cut outcome for ``point``."""
    if point == "step2.before_state_writing":
        return Case4CutExpectation(
            point=point,
            expected_boot_slot="a",
            expected_confirmed_slot="a",
            expected_slot_b_status="empty",
            retry_action="install",
        )
    if point in (
        "step2.after_state_writing",
        "step3.after_boot_write",
        "step3.after_boot_verify",
        "step3.after_root_write",
        "step3.after_root_verify",
        "step4.after_machine_id_write",
        "step4.after_root_unmount",
        "step5.before_state_written",
    ):
        return Case4CutExpectation(
            point=point,
            expected_boot_slot="a",
            expected_confirmed_slot="a",
            expected_slot_b_status="writing",
            retry_action="install",
        )
    if point in (
        "step5.after_state_written",
        "step5.after_install_log_append_before_state",
        "step5.after_install_log_append",
        "guard.install_log.after_append_before_state",
        "guard.install_log.after_append",
    ):
        return Case4CutExpectation(
            point=point,
            expected_boot_slot="a",
            expected_confirmed_slot="a",
            expected_slot_b_status="written",
            retry_action="install",
        )
    if point in (
        "step6.before_state_armed",
        "step6.after_state_armed",
        CASE4_STEP7_POINT,
        "step8.before_trial_started_state",
        "step8.after_trial_started_state",
        "step9.before_autoboot_commit",
        "guard.after_recovery_log_before_state",
        "guard.after_recovery_state",
    ):
        return Case4CutExpectation(
            point=point,
            expected_boot_slot="a",
            expected_confirmed_slot="a",
            expected_slot_b_status="written",
            retry_action="activate",
        )
    if point in (
        "step9.after_autoboot_commit",
        "step10.before_state_confirmed",
        "step10.after_state_confirmed",
        "step10.after_log_append_before_state",
        "step10.after_log_append",
        "step10.after_prune_set_aside",
        "guard.commit.before_state_confirmed",
        "guard.commit.after_state_confirmed",
        "guard.finalize.after_log_append_before_state",
        "guard.finalize.after_log_append",
        "guard.finalize.after_prune_set_aside",
    ):
        return Case4CutExpectation(
            point=point,
            expected_boot_slot="b",
            expected_confirmed_slot="b",
            expected_slot_b_status="confirmed",
            retry_action="verify_confirmed_idempotent",
        )
    raise VmError(f"unknown Case 4 write kill point: {point!r}")


def evaluate_case4_install_recovery_state(
    exp: Case4CutExpectation,
    *,
    activate_rc: int | None,
    activate_stderr: str,
    update_log: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Verify Case 4 install recovery state for ``empty``, ``writing``, or ``written`` (LX4)."""
    findings: list[str] = []
    if exp.expected_slot_b_status in ("empty", "writing"):
        if activate_rc != 3:
            findings.append(
                f"{exp.point}: expected activate rc=3 for slot B status "
                f"{exp.expected_slot_b_status!r}, got {activate_rc}"
            )
        if "slot_not_written" not in activate_stderr:
            findings.append(
                f"{exp.point}: expected 'slot_not_written' in activate stderr, got "
                f"{activate_stderr!r}"
            )
    elif exp.expected_slot_b_status == "written":
        installed = [
            e for e in update_log if e.get("result") == "installed" and e.get("to_slot") == "b"
        ]
        if len(installed) != 1:
            findings.append(
                f"{exp.point}: expected 1 installed log entry for slot B, got {len(installed)}"
            )
    else:
        findings.append(f"{exp.point}: unexpected slot B status {exp.expected_slot_b_status!r}")
    return findings


def render_vm_serial_output_lines(*, device_allow: bool = False) -> str:
    """Return ``[Service]`` directives routing test-only stdout directly to ``/dev/ttyS0`` (LX3).

    The VM command line carries ``console=ttyS0,115200 console=tty0``, making ``/dev/console``
    point to ``tty0``. ``StandardOutput=tty`` + ``TTYPath=/dev/ttyS0`` guarantees markers reach
    ``serial.log`` without modifying the image's kernel command line.

    Pass ``device_allow=True`` ONLY for units that already declare ``DevicePolicy=closed``
    (such as ``silvasonic-database-migrate.service``). Under systemd's default
    ``DevicePolicy=auto``, adding ``DeviceAllow=`` activates a device cgroup allowlist that
    blocks block devices like ``/dev/vda1`` (``bootsel``) needed by ``guard`` and ``confirm``.
    """
    lines = "StandardOutput=tty\nTTYPath=/dev/ttyS0\n"
    if device_allow:
        lines += "DeviceAllow=/dev/ttyS0 rw\n"
    return lines


def render_slot_kill_hook_script() -> str:
    """Render trial-only guest script stopping at a named write for SIGKILL (R1, R2).

    Never modifies any product file: invokes ``silvasonic_slot.switcher.SlotSwitcher``
    or ``silvasonic.core.database.migrate.run`` with a test-only ``kill_hook``/``fault_hook``
    that emits ``SILVASONIC_KILL_HOOK_REACHED <point>`` once to stdout and every second to
    ``/dev/ttyS0`` until the host kills QEMU: a kernel message may split one line of it.
    """
    return f'''#!/usr/bin/env python3
"""Trial-only guest kill-hook driver for AB3c Cases 4 and 5 (never part of product)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MARKER_PREFIX = {KILL_HOOK_MARKER_PREFIX!r}


def _emit_and_block(point: str) -> None:
    line = f"{{MARKER_PREFIX}} {{point}}\\n"
    sys.stdout.write(line)
    sys.stdout.flush()
    while True:
        try:
            fd = os.open("/dev/ttyS0", os.O_WRONLY | os.O_NOCTTY)
            try:
                os.write(fd, b"\\n" + line.encode("ascii"))
            finally:
                os.close(fd)
        except OSError:
            pass
        time.sleep(1.0)


def _resolve_target_point(point: str | None, arm_file: Path | None) -> str | None:
    if point:
        return point.strip()
    if arm_file is not None and arm_file.is_file():
        raw = arm_file.read_text(encoding="utf-8").strip()
        return raw or None
    return None


def _run_migrate(db_path: Path, target_point: str | None) -> int:
    from silvasonic.core.database.migrate import run as migrate_run

    def _fault_hook(stage: str) -> None:
        if target_point is not None and stage == target_point:
            _emit_and_block(stage)

    migrate_run(db_path, fault_hook=_fault_hook if target_point is not None else None)
    return 0


def _build_switcher(target_point: str | None) -> Any:
    sys.path.insert(0, "/usr/local/libexec")
    from silvasonic_slot.boot import (
        DEFAULT_BOOTSEL_DEVICE,
        DEFAULT_BOOTSEL_MOUNTPOINT,
        DEFAULT_DEVICE_TREE_ROOT,
        Pi5FirmwareBootBackend,
    )
    from silvasonic_slot.confirm import (
        DEFAULT_CONFIRM_TIMEOUT_S,
        DEFAULT_RECORDING_TIMEOUT_S,
        build_default_confirmation_environment,
    )
    from silvasonic_slot.switcher import SlotSwitcher, SwitcherConfig

    def _env_float(name: str, default: float) -> float:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return default
        try:
            v = float(raw)
            return v if v > 0 else default
        except ValueError:
            return default

    backend = Pi5FirmwareBootBackend(
        device_tree_root=Path(
            os.environ.get("SILVASONIC_SLOT_DT_ROOT", str(DEFAULT_DEVICE_TREE_ROOT))
        ),
        bootsel_device=Path(
            os.environ.get("SILVASONIC_SLOT_BOOTSEL_DEV", str(DEFAULT_BOOTSEL_DEVICE))
        ),
        mountpoint=Path(
            os.environ.get("SILVASONIC_SLOT_BOOTSEL_MNT", str(DEFAULT_BOOTSEL_MOUNTPOINT))
        ),
    )
    use_systemd_run = shutil.which("systemd-run") is not None and (
        os.environ.get("SILVASONIC_SLOT_NO_SYSTEMD_RUN", "") != "1"
    )
    data_dir = Path(os.environ.get("SILVASONIC_SLOT_DATA_DIR", "/data"))
    cfg = SwitcherConfig(
        platform=os.environ.get("SILVASONIC_SLOT_PLATFORM", "rpi5-arm64"),
        data_dir=data_dir,
        keyring_path=Path(
            os.environ.get("SILVASONIC_SLOT_KEYRING", "/usr/share/silvasonic/slot-keyring.pem")
        ),
        systemd_io_runner=(
            (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False))
            if use_systemd_run
            else None
        ),
        recording_timeout_s=_env_float(
            "SILVASONIC_SLOT_RECORDING_TIMEOUT_S", DEFAULT_RECORDING_TIMEOUT_S
        ),
        confirm_timeout_s=_env_float(
            "SILVASONIC_SLOT_CONFIRM_TIMEOUT_S", DEFAULT_CONFIRM_TIMEOUT_S
        ),
    )
    env = build_default_confirmation_environment(data_dir=data_dir)

    def _kill_hook(pt: str) -> None:
        if target_point is not None and pt == target_point:
            _emit_and_block(pt)

    return SlotSwitcher(
        boot_backend=backend,
        config=cfg,
        confirm_env=env,
        kill_hook=_kill_hook if target_point is not None else None,
    )


def _run_step2_skipped_control(bundle_path: Path) -> int:
    """Case 4 control: skip step 2 state write, half-write root-b tail, and block for SIGKILL."""
    sys.path.insert(0, "/usr/local/libexec")
    import silvasonic_slot.switcher as sw_mod
    from silvasonic_slot.state import read_state

    orig_write = sw_mod.write_state_durable

    def _skip_step2_write(path: Path, state: Any, **kwargs: Any) -> Any:
        if kwargs.get("before_point") == "step2.before_state_writing":
            return None
        return orig_write(path, state, **kwargs)

    sw_mod.write_state_durable = _skip_step2_write
    sw = _build_switcher(None)
    st_before = read_state(sw._cfg.state_path)
    assert st_before is not None
    root_size = st_before.slots["b"].root_size_bytes
    assert root_size is not None and root_size > 65536

    def _hook(pt: str) -> None:
        if pt == "step3.after_boot_verify":
            # Corrupt the unused tail of root-b so root-b is genuinely half-written (fails hash)
            # while ext4 superblock + /etc/systemd/system remain readable for unit validation.
            root_dev = sw._part_path("root-b")
            fd = os.open(root_dev, os.O_RDWR | os.O_SYNC)
            try:
                os.pwrite(fd, b"\\xA5" * 65536, root_size - 65536)
                os.fsync(fd)
            finally:
                os.close(fd)
            _emit_and_block("step2.control_half_written")

    sw._kill_hook = _hook
    sw.install(bundle_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--command",
        required=True,
        choices=("install", "activate", "guard", "confirm", "migrate", "step2-control"),
    )
    parser.add_argument("--bundle", type=Path, default=None)
    parser.add_argument("--database", type=Path, default=None)
    parser.add_argument("--point", default=None)
    parser.add_argument("--arm-file", type=Path, default=None)
    args = parser.parse_args(argv)

    target = _resolve_target_point(args.point, args.arm_file)
    if args.command == "migrate":
        assert args.database is not None
        return _run_migrate(args.database, target)
    if args.command == "step2-control":
        assert args.bundle is not None
        return _run_step2_skipped_control(args.bundle)

    # L5: When no kill point is armed (e.g. retries), exec the unmodified product binary directly.
    if target is None:
        product_bin = "/usr/local/sbin/silvasonic-slot"
        exec_argv = [product_bin, args.command]
        if args.command == "install":
            assert args.bundle is not None
            exec_argv.append(str(args.bundle))
        os.execv(product_bin, exec_argv)

    sw = _build_switcher(target)
    if args.command == "install":
        assert args.bundle is not None
        print(json.dumps(sw.install(args.bundle)))
        return 0
    if args.command == "activate":
        print(json.dumps(sw.activate()))
        return 0
    if args.command == "guard":
        res = sw.guard()
        print(json.dumps(res))
        return 1 if res.get("action") == "slot_lock_timeout" else 0
    if args.command == "confirm":
        res = sw.confirm()
        print(json.dumps(res))
        return 1 if res.get("result") == "failed" else 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_verify_slot_models_script(
    *,
    manifest_path: str = "/opt/silvasonic/current/manifest.json",
    models_root: str = "/var/lib/silvasonic/models",
    other_root_label: str | None = None,
) -> str:
    """Render guest snippet verifying a slot manifest's non-empty models on ``/data`` (L4)."""
    return (
        "import hashlib, json, subprocess, tempfile\n"
        "from pathlib import Path\n"
        f"other_label = {other_root_label!r}\n"
        f"default_manifest = {manifest_path!r}\n"
        f"models_root = Path({models_root!r})\n"
        "def _check(mp):\n"
        "    doc = json.loads(Path(mp).read_text(encoding='utf-8'))\n"
        "    models = doc.get('models')\n"
        "    if not isinstance(models, list) or not models:\n"
        "        return False\n"
        "    for m in models:\n"
        "        target = models_root / m['path']\n"
        "        if not target.is_file():\n"
        "            return False\n"
        "        h = hashlib.sha256()\n"
        "        with target.open('rb') as fh:\n"
        "            while chunk := fh.read(1048576):\n"
        "                h.update(chunk)\n"
        "        if h.hexdigest() != m['sha256']:\n"
        "            return False\n"
        "    return True\n"
        "if other_label is None:\n"
        "    ok = _check(default_manifest)\n"
        "else:\n"
        "    with tempfile.TemporaryDirectory(prefix='vm-chk-slot-') as td:\n"
        "        subprocess.run(\n"
        "            ['mount', '-o', 'ro', f'/dev/disk/by-partlabel/{other_label}', td],\n"
        "            check=True,\n"
        "        )\n"
        "        try:\n"
        "            cur = Path(td) / 'opt/silvasonic/current'\n"
        "            rel_target = cur.readlink() if cur.is_symlink() else Path('current')\n"
        "            if rel_target.is_absolute():\n"
        "                mf = Path(td) / str(rel_target).lstrip('/') / 'manifest.json'\n"
        "            else:\n"
        "                mf = (cur.parent / rel_target / 'manifest.json').resolve()\n"
        "            ok = _check(mf)\n"
        "        finally:\n"
        "            subprocess.run(['umount', td], check=False)\n"
        "print(json.dumps({'ok': ok}))\n"
    )


def evaluate_case5_in_every_case(
    *,
    pre_files: set[str],
    post_files: set[str],
    pre_entries: Sequence[RecorderSegmentJournalEntry],
    post_entries: Sequence[RecorderSegmentJournalEntry],
    max_reboot_gap_s: float,
    require_trial_run: bool = False,
    station_id_before: str | None,
    station_id_after: str | None,
    trial_station_id: str | None = None,
    login_ok_before: bool = True,
    login_ok_after: bool = True,
    trial_login_ok: bool | None = None,
    slot_a_models_ok: bool = True,
    slot_b_models_ok: bool = True,
) -> list[str]:
    """Verify ADR-0056 §6.3 'in every case' invariants for Case 5 (Review 3 M1, Review 4 M1)."""
    findings: list[str] = []
    if not pre_files:
        findings.append("no pre-activate Recorder segment files observed on /data")
    missing_pre = sorted(pre_files - post_files)
    if missing_pre:
        findings.append(f"pre-activate recordings missing after fallback: {missing_pre[:5]}")

    post_basenames = {Path(p).name for p in post_files}
    if not post_entries:
        findings.append("post-fallback Recorder segment journal is empty")
    else:
        for entry in post_entries:
            seg_name = Path(entry.raw_name).name
            if entry.raw_name not in post_files and seg_name not in post_basenames:
                findings.append(
                    f"journaled segment {seg_name} (run {entry.run_id}) missing on /data"
                )

    # Check consecutive cross-run gaps from the last pre-activate run onward.
    if pre_entries and post_entries:
        start_run = pre_entries[-1].run_id
        in_window = False
        window: list[RecorderSegmentJournalEntry] = []
        for entry in post_entries:
            if entry.run_id == start_run:
                in_window = True
            if in_window:
                window.append(entry)
        run_bounds: list[tuple[str, float, float]] = []
        for entry in window:
            if not run_bounds or run_bounds[-1][0] != entry.run_id:
                run_bounds.append((entry.run_id, entry.started_at_unix_s, entry.ended_at_unix_s))
            else:
                rid, r_start, r_end = run_bounds[-1]
                run_bounds[-1] = (
                    rid,
                    min(r_start, entry.started_at_unix_s),
                    max(r_end, entry.ended_at_unix_s),
                )
        min_runs = 3 if require_trial_run else 2
        if len(run_bounds) < min_runs:
            if require_trial_run:
                findings.append(
                    f"expected at least 3 Recorder runs (pre, trial, post) across trial+fallback, "
                    f"saw {[r[0] for r in run_bounds]}"
                )
            else:
                findings.append(
                    f"expected at least 2 Recorder runs across reboot, "
                    f"saw {[r[0] for r in run_bounds]}"
                )
        for idx in range(1, len(run_bounds)):
            prev_id, _ps, prev_end = run_bounds[idx - 1]
            curr_id, curr_start, _ce = run_bounds[idx]
            gap_s = curr_start - prev_end
            if gap_s > max_reboot_gap_s:
                findings.append(
                    f"cross-run recording gap {prev_id}->{curr_id} is {gap_s:.2f}s > "
                    f"max_reboot_gap_s={max_reboot_gap_s:.1f}s"
                )

    if not station_id_before or station_id_before != station_id_after:
        findings.append(
            f"station_id changed across fallback: before={station_id_before!r} "
            f"after={station_id_after!r}"
        )
    if trial_station_id is not None and trial_station_id != station_id_before:
        findings.append(
            f"trial slot reported different station_id: trial={trial_station_id!r} "
            f"slot_a={station_id_before!r}"
        )
    if not login_ok_before or not login_ok_after:
        findings.append(
            f"station SSH login failed on slot A: before={login_ok_before} after={login_ok_after}"
        )
    if trial_login_ok is False:
        findings.append("station SSH login failed on trial slot B")
    if not slot_a_models_ok:
        findings.append("slot A release models missing or digest mismatch on /data")
    if not slot_b_models_ok:
        findings.append("slot B release models missing or digest mismatch on /data")
    return findings


def evaluate_case5_missing_backup_report(report: Mapping[str, Any]) -> list[str]:
    """Verify ADR-0056 §6.3 missing-backup outcome: Recorder up, 5 DB clients down, log reason."""
    findings: list[str] = []
    if report.get("booted_slot") != "a":
        findings.append(f"expected fallback to slot 'a', got {report.get('booted_slot')!r}")
    db_ver = report.get("db_user_version")
    slot_a_head = report.get("slot_a_schema_head")
    if not isinstance(db_ver, int) or not isinstance(slot_a_head, int) or db_ver <= slot_a_head:
        findings.append(
            f"expected unrestored DB version > slot A schema head ({slot_a_head!r}), got {db_ver!r}"
        )
    if report.get("recover_active_state") != "failed":
        findings.append(
            f"expected silvasonic-database-recover.service failed, got "
            f"{report.get('recover_active_state')!r}"
        )
    if report.get("recover_exec_status") != 14:
        findings.append(
            f"expected recover exit code 14 (EXIT_BACKUP_INVALID), got "
            f"{report.get('recover_exec_status')!r}"
        )
    journal_text = str(report.get("recover_journal", ""))
    has_refusal_event = False
    for raw_line in journal_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            rec = json.loads(line)
            if (
                isinstance(rec, Mapping)
                and rec.get("event") == "recover.backup_invalid"
                and bool(str(rec.get("resolution", "")).strip())
            ):
                has_refusal_event = True
                break
    if not has_refusal_event:
        findings.append(
            "recover journal does not contain structured 'recover.backup_invalid' refusal reason"
        )
    client_states = report.get("db_client_states", {})
    if not isinstance(client_states, Mapping):
        findings.append("db_client_states missing from report")
    else:
        for unit in DB_CLIENT_UNITS:
            st = client_states.get(unit)
            if st == "active":
                findings.append(f"database client {unit} must stay down, but is active")
            elif not st:
                findings.append(f"database client {unit} missing from report")
    if report.get("recorder_active") is not True:
        findings.append("Recorder must keep recording when recover refuses missing backup")
    return findings


def parse_adr_0044_section_5_5_fallback_table(adr_path: Path) -> tuple[str, ...]:
    """Extract every first-column row title from ADR-0044 §5.5's second markdown table (R3)."""
    if not adr_path.is_file():
        raise VmError(f"ADR-0044 not found: {adr_path}")
    lines = adr_path.read_text(encoding="utf-8").splitlines()
    in_5_5 = False
    tables: list[list[str]] = []
    cur_table: list[str] | None = None

    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("### 5.5 "):
            in_5_5 = True
            continue
        if in_5_5 and stripped.startswith("### "):
            break
        if not in_5_5:
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            if cur_table is None:
                cur_table = []
                tables.append(cur_table)
            cur_table.append(stripped)
        else:
            cur_table = None

    if len(tables) < 2:
        raise VmError(f"expected at least 2 tables in ADR-0044 §5.5, found {len(tables)}")
    second = tables[1]
    rows: list[str] = []
    for line in second[2:]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells and cells[0]:
            rows.append(cells[0])
    if not rows:
        raise VmError("ADR-0044 §5.5 second table has zero data rows")
    return tuple(rows)


def evaluate_case6_kernel_hang_exit(
    plan: BootPlan,
    exit_rec: GuestExitRecord,
    *,
    min_s: float = 10.0,
    max_s: float = 45.0,
) -> list[str]:
    """Verify Case 6 row 1 ('The kernel hangs') ended near ``kernel_watchdog_timeout`` (L6).

    In QEMU, the Pi 5 firmware pre-kernel watchdog is modelled by the rig's host stand-in
    timer at ``kernel_watchdog_timeout`` (``firmware_vm.resolve_open_timeout_s``).
    """
    findings: list[str] = []
    if plan.partition_index != 4 or not plan.tryboot:
        findings.append(
            f"expected trial boot on partition 4, got partition={plan.partition_index} "
            f"tryboot={plan.tryboot}"
        )
    if plan.watchdog_open_timeout_s is not None:
        findings.append(
            f"expected watchdog.open_timeout removed for row 1, got {plan.watchdog_open_timeout_s}"
        )
    if plan.kernel_watchdog_timeout_s is None or plan.kernel_watchdog_timeout_s <= 0:
        findings.append(
            f"expected positive kernel_watchdog_timeout in config.txt, got "
            f"{plan.kernel_watchdog_timeout_s}"
        )
    if exit_rec.exit_kind != "watchdog_open_timeout":
        findings.append(f"expected exit_kind='watchdog_open_timeout', got {exit_rec.exit_kind!r}")
    if not (min_s <= exit_rec.elapsed_s <= max_s):
        findings.append(
            f"kernel-hang exit elapsed {exit_rec.elapsed_s:.1f}s outside [{min_s:.1f}s, "
            f"{max_s:.1f}s] around kernel_watchdog_timeout={plan.kernel_watchdog_timeout_s}s"
        )
    return findings


def evaluate_case6_timer_controls(
    *,
    baseline_elapsed_s: float,
    no_deadline_elapsed_s: float,
    both_masked_survived_s: float,
    scaled_deadline_s: float,
    scaled_outer_s: float,
    margin_s: float = 15.0,
) -> list[str]:
    """Verify Case 6 deadline-removed and both-timers-removed controls are non-vacuous (M1).

    Requires ``scaled_outer_s > scaled_deadline_s + margin_s`` so:
    1. Unmasked baseline resets near ``scaled_deadline_s`` (strictly before ``scaled_outer_s``).
    2. Deadline-masked trial survives past ``scaled_deadline_s + margin_s`` and resets near
       ``scaled_outer_s``.
    3. Both-masked trial stays alive past ``scaled_outer_s + margin_s``.
    """
    findings: list[str] = []
    if scaled_deadline_s <= 0 or scaled_outer_s <= scaled_deadline_s + margin_s:
        findings.append(
            f"vacuous timer scaling: scaled_outer_s={scaled_outer_s:.1f}s must exceed "
            f"scaled_deadline_s={scaled_deadline_s:.1f}s + margin {margin_s:.1f}s"
        )
        return findings
    if baseline_elapsed_s < scaled_deadline_s - 5.0:
        findings.append(
            f"unmasked baseline exited too early ({baseline_elapsed_s:.1f}s < "
            f"{scaled_deadline_s - 5.0:.1f}s)"
        )
    if baseline_elapsed_s >= scaled_outer_s - margin_s:
        findings.append(
            f"unmasked baseline did not fire clearly before outer timer "
            f"({baseline_elapsed_s:.1f}s >= {scaled_outer_s - margin_s:.1f}s)"
        )
    if no_deadline_elapsed_s < scaled_outer_s - 10.0:
        findings.append(
            f"deadline-masked trial exited at {no_deadline_elapsed_s:.1f}s before outer timer "
            f"({scaled_outer_s:.1f}s); deadline timer may still be active"
        )
    if both_masked_survived_s < scaled_outer_s + margin_s:
        findings.append(
            f"both-masked trial only observed for {both_masked_survived_s:.1f}s, "
            f"must exceed outer timer {scaled_outer_s:.1f}s + {margin_s:.1f}s"
        )
    return findings


def evaluate_case6_watchdog_control(
    *,
    row7_max_s: float,
    control_survived_s: float,
    margin_s: float = 15.0,
) -> list[str]:
    """Verify Case 6 watchdog-lines control survived strictly past row 7's upper bound (L2)."""
    findings: list[str] = []
    if row7_max_s <= 0:
        findings.append(f"invalid row7_max_s: {row7_max_s}")
        return findings
    required = row7_max_s + margin_s
    if control_survived_s < required:
        findings.append(
            f"watchdog-lines control only observed for {control_survived_s:.1f}s, "
            f"must exceed row 7 upper bound {row7_max_s:.1f}s + margin {margin_s:.1f}s "
            f"({required:.1f}s)"
        )
    return findings


def render_slow_data_check_unit(delay_s: int) -> str:
    """Render test-only oneshot ordered before ``data`` fsck without touching ``data.mount``."""
    return (
        "[Unit]\n"
        "Description=Test-only slow data check delay (AB3c Case 10)\n"
        "DefaultDependencies=no\n"
        "After=dev-disk-by\\x2dpartlabel-data.device\n"
        "Before=systemd-fsck@dev-disk-by\\x2dpartlabel-data.service data.mount\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=/bin/sleep {int(delay_s)}\n"
        "\n"
        "[Install]\n"
        "WantedBy=sysinit.target\n"
    )


def parse_serial_report(text: str, prefix: str) -> dict[str, Any] | None:
    """Return the first intact ``<prefix> <JSON> END`` line of a serial log.

    The kernel writes to the same console: a copy with a message in its middle is passed over.
    """
    for match in re.finditer(rf"{re.escape(prefix)} (\{{.*\}}) END", text):
        try:
            report: dict[str, Any] = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        return report
    return None


def render_no_data_observer_unit() -> str:
    """Render test-only serial observer for Case 10 when ``data`` does not mount (R4, LX3)."""
    py = (
        "import json, subprocess, sys, time; from pathlib import Path; "
        "rec_active = subprocess.run(['systemctl', 'is-active', '--quiet', "
        "'silvasonic-recorder@0869-0389-VM000001.service']).returncode == 0; "
        "emerg = subprocess.run(['systemctl', 'is-active', 'emergency.target'], "
        "capture_output=True, text=True).stdout.strip(); "
        "mu = subprocess.run(['systemctl', 'is-active', 'multi-user.target'], "
        "capture_output=True, text=True).stdout.strip(); "
        "data_mnt = subprocess.run(['findmnt', '-n', '/data'], "
        "capture_output=True, text=True).returncode == 0; "
        "empties = {p: sorted(x.name for x in Path(p).iterdir()) if Path(p).is_dir() else None "
        "for p in ('/data', '/var/lib/silvasonic', '/etc/silvasonic')}; "
        "api_props = subprocess.run(['systemctl', 'show', 'silvasonic-api.service', "
        "'--property=ActiveState,Result,ExecMainStartTimestampMonotonic'], "
        "capture_output=True, text=True).stdout.strip().splitlines(); "
        "caddy_props = subprocess.run(['systemctl', 'show', 'caddy.service', "
        "'--property=ActiveState,Result,ExecMainStartTimestampMonotonic'], "
        "capture_output=True, text=True).stdout.strip().splitlines(); "
        "report = json.dumps({"
        "'data_mounted': data_mnt, 'recorder_active': rec_active, "
        "'emergency_state': emerg, 'multi_user_state': mu, "
        "'dir_contents': empties, "
        "'api': dict(l.split('=', 1) for l in api_props if '=' in l), "
        "'caddy': dict(l.split('=', 1) for l in caddy_props if '=' in l)}); "
        # A kernel message may split one line, so the finished report goes out several times.
        "[(print('CASE10_NO_DATA_REPORT ' + report + ' END', flush=True), time.sleep(1)) "
        "for _ in range(10)]"
    )
    return (
        "[Unit]\n"
        "Description=Test-only observer when data does not mount (Case 10)\n"
        "After=multi-user.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{render_vm_serial_output_lines()}"
        f'ExecStart=/usr/bin/python3 -I -B -c "{py}"\n'
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_emergency_observer_unit() -> str:
    """Render test-only serial marker unit fired on ``emergency.target`` (Case 10 ctrl 2, LX3)."""
    return (
        "[Unit]\n"
        "Description=Test-only serial observer for emergency.target (Case 10 control 2)\n"
        "DefaultDependencies=no\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{render_vm_serial_output_lines()}"
        "ExecStart=/bin/sh -c 'echo CASE10_EMERGENCY_TARGET_REACHED'\n"
        "\n"
        "[Install]\n"
        "WantedBy=emergency.target\n"
    )


def evaluate_case10_outer_control(
    *,
    baseline_elapsed_s: float,
    control_survived_s: float,
    margin_s: float = 20.0,
) -> list[str]:
    """Verify Case 10 Control 4 survived past the same-scale outer-timer baseline + margin (L4)."""
    findings: list[str] = []
    if baseline_elapsed_s <= 0:
        findings.append(f"invalid outer-timer baseline_elapsed_s: {baseline_elapsed_s}")
        return findings
    required = baseline_elapsed_s + margin_s
    if control_survived_s < required:
        findings.append(
            f"outer-timer DefaultDependencies=yes control only observed for "
            f"{control_survived_s:.1f}s, must exceed baseline {baseline_elapsed_s:.1f}s + "
            f"margin {margin_s:.1f}s ({required:.1f}s)"
        )
    return findings


def _split_systemd_property_list(raw: str) -> list[str]:
    """Split a ``systemctl show`` list property, unquoting systemd's C-escaped quotes (LX7)."""
    tokens: list[str] = []
    for raw_tok in shlex.split(raw, posix=False):
        if len(raw_tok) >= 2 and raw_tok[0] == '"' and raw_tok[-1] == '"':
            tokens.append(shlex.split(raw_tok, posix=True)[0])
        else:
            tokens.append(raw_tok)
    return tokens


def systemd_mount_unit_name(mount_path: str) -> str:
    """Convert an absolute mount path (e.g. ``/var/lib/caddy``) to its systemd ``.mount`` unit."""
    cleaned = mount_path.strip("/")
    if not cleaned:
        return "-.mount"
    escaped = cleaned.replace("-", "\\x2d").replace("/", "-")
    return f"{escaped}.mount"


def evaluate_case10_fstab_units(
    local_fs_props: Mapping[str, str],
    mount_units_props: Mapping[str, Mapping[str, str]],
    *,
    persistence_path: Path,
) -> list[str]:
    """Verify ``systemctl show`` properties of ``data.mount`` and every bind unit (R4, LX7)."""
    rows = load_persistence_rows(persistence_path)
    bind_units = [systemd_mount_unit_name(r.target_path) for r in rows if r.kind == "bind"]
    all_expected = ["data.mount", *bind_units]

    wants = set(_split_systemd_property_list(local_fs_props.get("Wants", "")))
    requires = set(_split_systemd_property_list(local_fs_props.get("Requires", "")))
    after = set(_split_systemd_property_list(local_fs_props.get("After", "")))

    findings: list[str] = []
    for unit in all_expected:
        if unit not in wants:
            findings.append(f"{unit} is missing from local-fs.target Wants")
        if unit in requires:
            findings.append(f"{unit} must not be in local-fs.target Requires (missing nofail)")
        props = mount_units_props.get(unit)
        if props is None:
            findings.append(f"systemctl show properties missing for {unit}")
            continue
        before = set(_split_systemd_property_list(props.get("Before", "")))
        if "local-fs.target" not in before and unit not in after:
            findings.append(
                f"{unit} is not ordered Before=local-fs.target (missing x-systemd.before=)"
            )
        if unit != "data.mount":
            req_mounts = set(_split_systemd_property_list(props.get("RequiresMountsFor", "")))
            unit_requires = set(_split_systemd_property_list(props.get("Requires", "")))
            if "/data" not in req_mounts and "data.mount" not in unit_requires:
                findings.append(f"bind unit {unit} does not require /data mount")
    return findings


def parse_journal_unit_first_monotonic_s(journal_json_lines: str, unit_name: str) -> float | None:
    """Return earliest ``__MONOTONIC_TIMESTAMP`` (seconds) logged for ``unit_name``."""
    earliest: float | None = None
    for raw in journal_json_lines.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(doc, Mapping):
            continue
        if unit_name not in (doc.get("_SYSTEMD_UNIT"), doc.get("UNIT")):
            continue
        mono = doc.get("__MONOTONIC_TIMESTAMP")
        if mono is not None and str(mono).isdigit():
            val = int(str(mono)) / 1_000_000.0
            if earliest is None or val < earliest:
                earliest = val
    return earliest


def parse_journal_unit_last_monotonic_s(journal_json_lines: str, unit_name: str) -> float | None:
    """Return latest ``__MONOTONIC_TIMESTAMP`` (seconds) logged for ``unit_name`` (L5)."""
    latest: float | None = None
    for raw in journal_json_lines.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(doc, Mapping):
            continue
        if unit_name not in (doc.get("_SYSTEMD_UNIT"), doc.get("UNIT")):
            continue
        mono = doc.get("__MONOTONIC_TIMESTAMP")
        if mono is not None and str(mono).isdigit():
            val = int(str(mono)) / 1_000_000.0
            if latest is None or val > latest:
                latest = val
    return latest


def evaluate_case10_late_mount_order(
    *,
    data_mount_ready_s: float,
    unit_start_times_s: Mapping[str, float | None],
    required_units: Sequence[str],
    tolerance_s: float = 0.05,
) -> list[str]:
    """Verify every required unit started monotonically at or after ``data.mount`` (R4)."""
    findings: list[str] = []
    if data_mount_ready_s <= 0:
        findings.append(f"invalid data_mount_ready_s: {data_mount_ready_s}")
        return findings
    for unit in required_units:
        t_start = unit_start_times_s.get(unit)
        if t_start is None:
            findings.append(f"unit {unit} has no recorded monotonic start time in journal")
        elif t_start + tolerance_s < data_mount_ready_s:
            findings.append(
                f"unit {unit} started at {t_start:.3f}s BEFORE data.mount ready at "
                f"{data_mount_ready_s:.3f}s"
            )
    return findings


def extract_case10_late_mount_order_from_journal(
    journal_json_lines: str,
    *,
    data_mount_ready_s: float,
    required_units: Sequence[str],
    tolerance_s: float = 0.05,
) -> list[str]:
    """Verify Case 10 late-mount unit order strictly from journald monotonic timestamps (L8).

    Never falls back to ``systemctl show``: any required unit absent from the journal fails.
    """
    unit_times = {
        unit: parse_journal_unit_first_monotonic_s(journal_json_lines, unit)
        for unit in required_units
    }
    return evaluate_case10_late_mount_order(
        data_mount_ready_s=data_mount_ready_s,
        unit_start_times_s=unit_times,
        required_units=required_units,
        tolerance_s=tolerance_s,
    )


@dataclasses.dataclass(frozen=True)
class F4Measurement:
    """Measured Check 1 fallback timing under slow ``data`` mount (Finding F4, R6)."""

    slow_data_delay_s: float
    data_mount_ready_s: float
    local_fs_ready_s: float
    confirm_start_s: float
    fallback_monotonic_s: float
    host_elapsed_s: float

    @property
    def confirm_start_lag_s(self) -> float:
        """Seconds elapsed between ``local-fs.target`` and ``confirm.service`` start."""
        return round(self.confirm_start_s - self.local_fs_ready_s, 6)


def parse_f4_measurement_from_journal(
    journal_json_lines: str,
    *,
    slow_data_delay_s: float,
    host_elapsed_s: float,
) -> F4Measurement:
    """Extract exact monotonic timestamps for Finding F4 from journald JSON without fallbacks (L4).

    Raises :class:`VmError` if ``data.mount``, ``local-fs.target``, or
    ``silvasonic-slot-confirm.service`` has no monotonic timestamp in the journal.
    """
    by_unit: dict[str, list[float]] = {
        "data.mount": [],
        "local-fs.target": [],
        "silvasonic-slot-confirm.service": [],
    }
    for raw in journal_json_lines.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(doc, Mapping):
            continue
        for cand in (doc.get("_SYSTEMD_UNIT"), doc.get("UNIT")):
            if cand in by_unit:
                mono = doc.get("__MONOTONIC_TIMESTAMP")
                if mono is not None and str(mono).isdigit():
                    val = int(str(mono)) / 1_000_000.0
                    if val > 0:
                        by_unit[str(cand)].append(val)

    missing = [u for u, vals in by_unit.items() if not vals]
    if missing:
        raise VmError(
            f"F4 journal missing monotonic timestamps for required units: {', '.join(missing)}"
        )

    confirm_vals = sorted(by_unit["silvasonic-slot-confirm.service"])
    return F4Measurement(
        slow_data_delay_s=float(slow_data_delay_s),
        data_mount_ready_s=max(by_unit["data.mount"]),
        local_fs_ready_s=min(by_unit["local-fs.target"]),
        confirm_start_s=confirm_vals[0],
        fallback_monotonic_s=confirm_vals[-1],
        host_elapsed_s=float(host_elapsed_s),
    )


def write_f4_measurement_json(measurement: F4Measurement, output_path: Path) -> Path:
    """Persist a structured Finding F4 measurement JSON report atomically (M2, R6)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "slow_data_delay_s": measurement.slow_data_delay_s,
        "data_mount_ready_s": round(measurement.data_mount_ready_s, 3),
        "local_fs_ready_s": round(measurement.local_fs_ready_s, 3),
        "confirm_start_s": round(measurement.confirm_start_s, 3),
        "confirm_start_lag_s": round(measurement.confirm_start_lag_s, 3),
        "fallback_monotonic_s": round(measurement.fallback_monotonic_s, 3),
        "host_elapsed_s": round(measurement.host_elapsed_s, 3),
    }
    tmp_path = output_path.with_name(f".{output_path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(output_path)
    return output_path


def evaluate_f4_slow_data_fallback(
    measurement: F4Measurement,
    *,
    deadline_s: float = 600.0,
) -> list[str]:
    """Check whether kernel-start-to-fallback stays below the 600 s deadline (R6)."""
    findings: list[str] = []
    if measurement.fallback_monotonic_s <= 0:
        findings.append(f"invalid fallback_monotonic_s: {measurement.fallback_monotonic_s}")
    if measurement.fallback_monotonic_s >= deadline_s:
        findings.append(
            f"F4: kernel-start-to-fallback {measurement.fallback_monotonic_s:.2f}s "
            f"(confirm lag after local-fs: {measurement.confirm_start_lag_s:.2f}s, "
            f"slow data delay: {measurement.slow_data_delay_s:.1f}s) "
            f"reached/exceeded {deadline_s:.0f}s deadline"
        )
    if measurement.host_elapsed_s >= deadline_s:
        findings.append(
            f"F4: host wall elapsed {measurement.host_elapsed_s:.2f}s "
            f"reached/exceeded {deadline_s:.0f}s deadline"
        )
    return findings


@dataclasses.dataclass(frozen=True)
class RecorderSegmentJournalEntry:
    """Parsed entry from ``<workspace>/journal/segments-*.jsonl``."""

    run_id: str
    sequence: int
    started_at: str
    started_at_unix_s: float
    frames: int
    sample_rate_hz: int
    raw_name: str

    @property
    def duration_s(self) -> float:
        """Exact audio duration in seconds from frame count and sample rate."""
        return self.frames / float(self.sample_rate_hz)

    @property
    def ended_at_unix_s(self) -> float:
        """Exact UTC timestamp of the last sample in this segment."""
        return self.started_at_unix_s + self.duration_s


def _parse_rfc3339_unix_s(ts: str) -> float:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    return dt.datetime.fromisoformat(cleaned).timestamp()


def parse_recorder_segment_journal(jsonl_text: str) -> tuple[RecorderSegmentJournalEntry, ...]:
    """Parse concatenated ``segments-*.jsonl`` entries sorted by ``started_at``."""
    entries: list[RecorderSegmentJournalEntry] = []
    for raw in jsonl_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        doc = json.loads(line)
        raw_file = doc["files"]["raw"]
        started = str(doc["started_at"])
        entries.append(
            RecorderSegmentJournalEntry(
                run_id=str(doc["run_id"]),
                sequence=int(doc["sequence"]),
                started_at=started,
                started_at_unix_s=_parse_rfc3339_unix_s(started),
                frames=int(raw_file["frames"]),
                sample_rate_hz=int(raw_file["sample_rate_hz"]),
                raw_name=str(raw_file["name"]),
            )
        )
    entries.sort(key=lambda e: (e.started_at_unix_s, e.sequence))
    return tuple(entries)


@dataclasses.dataclass(frozen=True)
class Case11BootMeasurement:
    """One reboot measurement of Case 11 (R5)."""

    boot_index: int
    boot_id: str
    kernel_to_first_sample_s: float
    reboot_gap_s: float
    pipeline_starting_monotonic_s: float


@dataclasses.dataclass(frozen=True)
class Case11Summary:
    """Aggregated Case 11 ten-boot summary (R5)."""

    boots_count: int
    median_kernel_to_first_sample_s: float
    max_kernel_to_first_sample_s: float
    median_reboot_gap_s: float
    max_reboot_gap_s: float
    samples: tuple[Case11BootMeasurement, ...]


def compute_case11_boot_measurement(
    *,
    boot_index: int,
    boot_id: str,
    boot_realtime_s: float,
    last_entry_before: RecorderSegmentJournalEntry,
    first_entry_after: RecorderSegmentJournalEntry,
    pipeline_starting_monotonic_s: float,
) -> Case11BootMeasurement:
    """Compute kernel-start-to-first-sample and last-to-first-sample reboot gap (R5)."""
    kernel_to_first = first_entry_after.started_at_unix_s - boot_realtime_s
    gap = first_entry_after.started_at_unix_s - last_entry_before.ended_at_unix_s
    return Case11BootMeasurement(
        boot_index=boot_index,
        boot_id=boot_id,
        kernel_to_first_sample_s=round(kernel_to_first, 6),
        reboot_gap_s=round(gap, 6),
        pipeline_starting_monotonic_s=round(pipeline_starting_monotonic_s, 6),
    )


def summarize_case11_boots(
    samples: Sequence[Case11BootMeasurement],
    *,
    max_kernel_to_first_sample_s: float = CASE11_DEFAULT_MAX_BOOT_S,
    max_reboot_gap_s: float = CASE11_DEFAULT_MAX_GAP_S,
) -> tuple[Case11Summary, list[str]]:
    """Compute Case 11 median/max and check both against configured limits (R5)."""
    if not samples:
        raise VmError("Case 11 requires at least one boot measurement")
    boots = [s.kernel_to_first_sample_s for s in samples]
    gaps = [s.reboot_gap_s for s in samples]
    summary = Case11Summary(
        boots_count=len(samples),
        median_kernel_to_first_sample_s=round(statistics.median(boots), 6),
        max_kernel_to_first_sample_s=round(max(boots), 6),
        median_reboot_gap_s=round(statistics.median(gaps), 6),
        max_reboot_gap_s=round(max(gaps), 6),
        samples=tuple(samples),
    )
    findings: list[str] = []
    if summary.max_kernel_to_first_sample_s > max_kernel_to_first_sample_s:
        findings.append(
            f"max kernel-to-first-sample {summary.max_kernel_to_first_sample_s:.3f}s "
            f"exceeds limit {max_kernel_to_first_sample_s:.3f}s"
        )
    if summary.max_reboot_gap_s > max_reboot_gap_s:
        findings.append(
            f"max reboot recording gap {summary.max_reboot_gap_s:.3f}s "
            f"exceeds limit {max_reboot_gap_s:.3f}s"
        )
    for s in samples:
        if s.kernel_to_first_sample_s <= 0:
            findings.append(
                f"boot {s.boot_index} non-positive kernel_to_first_sample_s="
                f"{s.kernel_to_first_sample_s}"
            )
        if s.reboot_gap_s < 0:
            findings.append(f"boot {s.boot_index} negative reboot_gap_s={s.reboot_gap_s}")
    return summary, findings


def evaluate_recorder_dependency_chain(
    after_output: str,
    before_output: str,
    *,
    forbidden_units: Sequence[str] = SWITCHER_UNIT_NAMES,
) -> list[str]:
    """Verify ``systemctl list-dependencies --after/--before`` names no switcher unit (R5)."""
    findings: list[str] = []
    unit_re = re.compile(r"[A-Za-z0-9_@.:\\-]+\.(?:service|timer|target|mount|socket|slice)")
    for direction, text in (("after", after_output), ("before", before_output)):
        tokens = set(unit_re.findall(text))
        for unit in forbidden_units:
            if unit in tokens or unit in text:
                findings.append(
                    f"Recorder dependency chain (--{direction}) names switcher unit {unit}"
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

    # Slot B's releases are higher than slot A's, as on a station: a pull never offers an equal one.
    higher_dir = derived_manifest.parent / "higher-releases"
    higher_b, higher_b_schema = (
        read_bundle_info(
            repack_bundle(
                info.tarball_path,
                higher_dir / tag,
                new_commit=derive_second_commit(info.commit),
                new_version=derive_higher_version(info.version),
            )
        )
        for tag, info in (("same", box_set.release_b), ("schema", box_set.release_b_schema))
    )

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
        bundle=higher_b,
        signing_cert=trusted_pair.cert_path,
        cache_dir=apt_cache,
        out_dir=keyed_dir / "raw-b-same",
        offline=True,
    )
    raw_b_schema = _build_one_slot_image(
        repo_root,
        arch=target_arch,
        bundle=higher_b_schema,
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
        models_files=standin_models_files(),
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
        watchdog_open_timeout_s: float | None = None,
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
            watchdog_open_timeout_s=watchdog_open_timeout_s,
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

    def wait_for_serial_pattern(
        self,
        pattern: str | re.Pattern[str],
        *,
        timeout: float = 120.0,
    ) -> str:
        """Poll ``serial.log`` until a line matches ``pattern`` and return that line."""
        regex = re.compile(pattern) if isinstance(pattern, str) else pattern
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.vm.serial_log.is_file():
                with contextlib.suppress(OSError):
                    text = self.vm.serial_log.read_text(encoding="utf-8", errors="replace")
                    for line in text.splitlines():
                        if regex.search(line):
                            return line
            if not self.vm.is_running:
                raise VmError(
                    f"VM {self.case_name} exited before serial.log matched {regex.pattern!r}"
                )
            time.sleep(0.02)
        raise VmError(
            f"serial.log in {self.case_name} did not match {regex.pattern!r} within {timeout}s"
        )

    def wait_for_serial_report(self, prefix: str, *, timeout: float = 120.0) -> dict[str, Any]:
        """Poll ``serial.log`` for the first intact ``<prefix> <JSON> END`` line."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            running = self.vm.is_running
            if self.vm.serial_log.is_file():
                text = self.vm.serial_log.read_text(encoding="utf-8", errors="replace")
                report = parse_serial_report(text, prefix)
                if report is not None:
                    return report
            if not running:
                raise VmError(f"VM {self.case_name} exited before an intact {prefix} line")
            time.sleep(0.1)
        raise VmError(f"no intact {prefix} line in {self.case_name} within {timeout}s")

    def power_cut_on_serial_pattern(
        self,
        pattern: str | re.Pattern[str],
        *,
        timeout: float = 120.0,
    ) -> tuple[GuestExitRecord, str]:
        """Wait for ``serial.log`` to match ``pattern`` and immediately ``SIGKILL`` QEMU."""
        matched = self.wait_for_serial_pattern(pattern, timeout=timeout)
        exit_rec = self.power_cut()
        return exit_rec, matched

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

    def list_set_aside_dbs(self) -> list[str]:
        """List set-aside SQLite rollback files in Python without shell/grep flag issues (LX5)."""
        py = (
            "import json; from pathlib import Path\n"
            "d = Path('/var/lib/silvasonic/database')\n"
            "files = sorted(str(p) for p in d.glob('silvasonic.db.rollback-*')) "
            "if d.is_dir() else []\n"
            "print(json.dumps(files))\n"
        )
        res = self.exec(["python3", "-I", "-B", "-c", py], check=True)
        raw_paths: list[str] = json.loads(res.stdout.strip() or "[]")
        return filter_set_aside_db_paths(raw_paths)

    def wait_for_recorder_segment_after_boot(
        self,
        *,
        mic: UsbMicSpec = DEFAULT_USB_MIC,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Wait for the current boot's Recorder run to finish a valid FLAC + journal entry (LX6)."""
        probe_py = (
            "import json, re, shutil, subprocess\n"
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
            f"inst_id = {mic.instance_id!r}\n"
            "mic_ok = subprocess.run(['systemctl', 'is-active', '-q', mic_unit]).returncode == 0\n"
            "rec_ok = subprocess.run(['systemctl', 'is-active', '-q', rec_unit]).returncode == 0\n"
            "runtime_dir = Path('/run/silvasonic')\n"
            "has_journalctl = shutil.which('journalctl') is not None\n"
            "track_run = runtime_dir.is_dir() or has_journalctl\n"
            "status_state = None\n"
            "status_promoted = 0\n"
            "current_run_id = None\n"
            "status_path = runtime_dir / inst_id / 'status.json'\n"
            "if status_path.is_file():\n"
            "    try:\n"
            "        sdoc = json.loads(status_path.read_text(encoding='utf-8'))\n"
            "        rec_blk = sdoc.get('recorder') or {}\n"
            "        status_state = rec_blk.get('state')\n"
            "        status_promoted = int(rec_blk.get('segments_promoted') or 0)\n"
            "        meta_rec = (sdoc.get('meta') or {}).get('recording') or {}\n"
            "        cand_run = rec_blk.get('run_id') or meta_rec.get('run_id')\n"
            "        if isinstance(cand_run, str) and re.fullmatch(r'[0-9a-f]{8}', cand_run):\n"
            "            current_run_id = cand_run\n"
            "    except Exception:\n"
            "        pass\n"
            "if current_run_id is None and has_journalctl:\n"
            "    try:\n"
            "        jout = subprocess.run(\n"
            "            ['journalctl', '-b', '0', '-u', rec_unit, '-o', 'cat', '--no-pager'],\n"
            "            capture_output=True, text=True, check=False,\n"
            "        ).stdout\n"
            "    except OSError:\n"
            "        jout = ''\n"
            "    for ln in jout.splitlines():\n"
            "        ln = ln.strip()\n"
            "        if not ln.startswith('{'):\n"
            "            continue\n"
            "        try:\n"
            "            jd = json.loads(ln)\n"
            "        except Exception:\n"
            "            continue\n"
            "        if jd.get('event') == 'pipeline.starting':\n"
            "            rid = jd.get('run_id')\n"
            "            if isinstance(rid, str) and re.fullmatch(r'[0-9a-f]{8}', rid):\n"
            "                current_run_id = rid\n"
            "run_re = re.compile(r'_([0-9a-f]{8})_\\d{8}(?:_unsynced)?\\.flac$')\n"
            "rec_root = Path('/var/lib/silvasonic/recorder')\n"
            "segs = []\n"
            "journal_has_run = False\n"
            "if rec_root.is_dir():\n"
            "    for p in sorted(rec_root.glob('*/data/raw/**/*.flac')):\n"
            "        if p.name.endswith('.part.flac'):\n"
            "            continue\n"
            "        try:\n"
            "            st = p.stat()\n"
            "        except OSError:\n"
            "            continue\n"
            "        m = run_re.search(p.name)\n"
            "        s_run = m.group(1) if m else None\n"
            "        run_match = (not track_run) or (\n"
            "            current_run_id is not None and s_run == current_run_id\n"
            "        )\n"
            "        flac_ok = (\n"
            "            _valid_flac(p)\n"
            "            if (run_match and st.st_mtime > btime and st.st_size > 0)\n"
            "            else False\n"
            "        )\n"
            "        segs.append({'path': str(p), 'run_id': s_run, 'mtime': st.st_mtime, "
            "'size': st.st_size, 'flac_ok': flac_ok})\n"
            "    if track_run and current_run_id is not None:\n"
            "        for jf in sorted(rec_root.glob('*/journal/segments-*.jsonl')):\n"
            "            try:\n"
            "                for jln in jf.read_text(encoding='utf-8').splitlines():\n"
            "                    if current_run_id in jln:\n"
            "                        try:\n"
            "                            if json.loads(jln).get('run_id') == current_run_id:\n"
            "                                journal_has_run = True\n"
            "                                break\n"
            "                        except Exception:\n"
            "                            pass\n"
            "            except OSError:\n"
            "                continue\n"
            "            if journal_has_run:\n"
            "                break\n"
            "out = {'boot_wall_s': btime, 'boot_id': boot_id, "
            "'mic_unit': mic_unit, 'mic_unit_active': mic_ok, "
            "'recorder_unit_active': rec_ok, 'segments': segs}\n"
            "if track_run:\n"
            "    out['current_run_id'] = current_run_id\n"
            "    out['status_state'] = status_state\n"
            "    out['status_segments_promoted'] = status_promoted\n"
            "    out['journal_has_current_run'] = journal_has_run\n"
            "print(json.dumps(out))\n"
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
    "CASE4_STEP7_POINT",
    "CASE11_DEFAULT_MAX_BOOT_S",
    "CASE11_DEFAULT_MAX_GAP_S",
    "DB_CLIENT_UNITS",
    "DEFAULT_GATEWAY_PASSWORD_HASH",
    "DEFAULT_GATEWAY_USER",
    "DEFAULT_MACHINE_ID",
    "DEFAULT_SLOT_DISK_LAYOUT",
    "DEFAULT_VM_HOSTNAME",
    "FIXED_GIDS",
    "FIXED_UIDS",
    "KILL_HOOK_ARM_FILE",
    "KILL_HOOK_MARKER_PREFIX",
    "KNOWN_PERSISTENCE_ROWS",
    "REQUIRED_SSH_HOST_KEY_TYPES",
    "SWITCHER_UNIT_NAMES",
    "VM_SLOT_MAX_PARALLEL_GUESTS",
    "VM_SLOT_RAM_MIB",
    "VM_SLOT_REHEARSAL_DIR_ENV",
    "VM_SLOT_WORKERS_ENV",
    "Case4CutExpectation",
    "Case11BootMeasurement",
    "Case11Summary",
    "F4Measurement",
    "PersistenceRow",
    "PreparedSlotRehearsal",
    "RecorderSegmentJournalEntry",
    "SigningKeyPair",
    "SlotDiskLayout",
    "SlotImageMeta",
    "SlotRehearsalVm",
    "assemble_ab_slot_disk",
    "build_data_partition_image",
    "compute_case11_boot_measurement",
    "compute_parallel_vm_workers",
    "compute_slot_rehearsal_key",
    "create_case_disk",
    "ensure_ephemeral_signing_cert",
    "evaluate_case1_guest_report",
    "evaluate_case2_persistence",
    "evaluate_case3_pruned_set_asides",
    "evaluate_case5_missing_backup_report",
    "evaluate_case6_timer_controls",
    "evaluate_case10_fstab_units",
    "evaluate_case10_late_mount_order",
    "evaluate_f4_slow_data_fallback",
    "evaluate_recorder_dependency_chain",
    "evaluate_recording_after_boot",
    "evaluate_sshd_effective_policy",
    "expected_case4_cut_outcome",
    "find_prepared_slot_rehearsal",
    "inject_root_files",
    "load_persistence_rows",
    "load_switcher_guard_write_kill_points",
    "load_switcher_write_kill_points",
    "make_tampered_slot_bundle",
    "make_unsigned_slot_bundle",
    "mutate_boot_cmdline",
    "mutate_boot_config_txt",
    "mutate_gpt_partition_label",
    "mutate_root_fstab_option",
    "mutate_root_fstab_remove_bind",
    "mutate_root_remove_unit_directive",
    "parse_accept_station_resources",
    "parse_adr_0044_section_5_5_fallback_table",
    "parse_f4_measurement_from_journal",
    "parse_iw_reg_country",
    "parse_journal_unit_first_monotonic_s",
    "parse_recorder_segment_journal",
    "parse_serial_report",
    "prepare_slot_rehearsal",
    "prepare_vm_slot_image",
    "read_ext4_file_optional",
    "read_host_available_ram_bytes",
    "render_no_data_observer_unit",
    "render_slot_kill_hook_script",
    "render_slow_data_check_unit",
    "render_vm_reboot_wrapper",
    "render_vm_slot_unit_dropin",
    "render_vm_sshd_dropin",
    "scan_vm_ssh_host_keys",
    "summarize_case11_boots",
    "systemd_mount_unit_name",
    "validate_persistence_table_coverage",
    "verify_pinned_ssh_login",
    "write_bootsel_autoboot",
]
