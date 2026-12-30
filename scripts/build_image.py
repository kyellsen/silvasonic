#!/usr/bin/env python3
"""Build immutable A/B slot images (``boot.img``, ``root.img``, manifest).

Implements ADR-0044 §5.2, §5.3, §5.7 (cases 1-2), and §5.8 (package AB1).

The build needs no root privileges on the host:
1. On the host, :class:`ArchiveFetcher` fetches signed ``InRelease`` and
   ``Packages`` indices strictly from the two allowed archives
   (``deb.debian.org`` and ``archive.raspberrypi.com``), verifies ``InRelease``
   signatures with ``gpgv``, verifies every index and ``.deb`` SHA-256,
   compares the resolved package set against ``deploy/image/packages.lock``
   (failing with the diff unless ``--update-lock`` is passed), and caches every
   file under ``--cache-dir`` so repeat builds work offline (``--offline``).
2. Inside a rootless container (``podman`` preferred, ``docker`` supported)
   running the pinned Debian 13 builder image with ``--network=none`` and
   container ``--user=0:0``, the script assembles the empty root from the
   verified local ``.deb`` cache, installs the Stage 2 release bundle through
   ``install.py --root``, overlays :data:`ROOT_OVERLAY_TREES`, cleans up all
   installer artefacts, runs every static check (including the image's own
   ``systemd-fstab-generator``), and packs ``boot.img`` (FAT32) and ``root.img``
   (ext4) without host root or loop mounts.

Standard library only (Python 3.12+).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import dataclasses
import datetime as dt
import email.utils
import gzip
import hashlib
import inspect
import io
import json
import lzma
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_IMAGE_DIR = PROJECT_ROOT / "deploy" / "image"
DEFAULT_PACKAGES_FILE = DEPLOY_IMAGE_DIR / "packages.txt"
DEFAULT_LOCK_FILE = DEPLOY_IMAGE_DIR / "packages.lock"
DEFAULT_PERSISTENCE_FILE = DEPLOY_IMAGE_DIR / "persistence.tsv"
DEFAULT_CONFIG_TXT = DEPLOY_IMAGE_DIR / "boot" / "config.txt"
DEFAULT_SLOT_KEYRING = DEPLOY_IMAGE_DIR / "keyring" / "slot-keyring.pem"
DEFAULT_DEBIAN_KEYRING = DEPLOY_IMAGE_DIR / "keyrings" / "debian-archive-keyring.gpg"
DEFAULT_RPI_KEYRING = DEPLOY_IMAGE_DIR / "keyrings" / "raspberrypi-archive-keyring.gpg"

#: Local builder container tag imported from locked Debian 13 ``.deb`` files (M1).
#: Zero ``docker.io`` pull and zero ``apt-get`` outside ``ArchiveFetcher``.
BUILDER_IMAGE_TAG = "localhost/silvasonic-image-builder:trixie"

#: Debian 13 packages resolved from ``deb.debian.org`` and locked to import the builder image (M1).
BUILDER_PACKAGES: tuple[str, ...] = (
    "bash",
    "coreutils",
    "dash",
    "dosfstools",
    "dpkg",
    "e2fsprogs",
    "mtools",
    "python3",
    "systemd",
    "tar",
    "zstd",
)

#: External tools checked up front inside the builder container before assembly (H2).
BUILDER_REQUIRED_TOOLS: tuple[str, ...] = (
    "python3",
    "tar",
    "zstd",
    "dpkg",
    "dpkg-deb",
    "chroot",
    "systemd-sysusers",
    "mke2fs",
    "mkfs.vfat",
    "mcopy",
)

#: Static Debian ``base-passwd`` fallback entries when bootstrapping synthetic test roots (L1).
_DEBIAN_STATIC_PASSWD = (
    "root:x:0:0:root:/root:/bin/bash\n"
    "daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n"
    "bin:x:2:2:bin:/bin:/usr/sbin/nologin\n"
    "sys:x:3:3:sys:/dev:/usr/sbin/nologin\n"
    "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n"
)
_DEBIAN_STATIC_GROUP = (
    "root:x:0:\n"
    "daemon:x:1:\n"
    "bin:x:2:\n"
    "sys:x:3:\n"
    "adm:x:4:\n"
    "tty:x:5:\n"
    "disk:x:6:\n"
    "dialout:x:20:\n"
    "sudo:x:27:\n"
    "audio:x:29:\n"
    "plugdev:x:46:\n"
    "users:x:100:\n"
    "nogroup:x:65534:\n"
)

#: Partition and A-3 size limits (ADR-0044 §5.2, §5.10 A-3).
MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
BOOT_PARTITION_BYTES = 512 * MIB
ROOT_PARTITION_BYTES = 12 * GIB
ROOT_SIZE_LIMIT_BYTES = 6 * GIB  # ADR-0044 §5.10 A-3

#: Mapping from GPT boot partition number to slot letter (ADR-0044 §5.2).
BOOT_PARTITION_SLOTS: dict[int, str] = {
    3: "a",
    4: "b",
}

#: Only the two APT archive hosts named in ADR-0044 §5.3 may ever be contacted.
ALLOWED_ARCHIVE_HOSTS: frozenset[str] = frozenset(
    {
        "deb.debian.org",
        "archive.raspberrypi.com",
    }
)

#: Repository trees overlaid into the target root in order (ADR-0044 §5.8).
#: ``deploy/slot`` is the slot switcher: nothing else puts it into ``root.img``.
ROOT_OVERLAY_TREES: tuple[Path, ...] = (Path("deploy/image/rootfs"), Path("deploy/slot"))


class ImageBuildError(Exception):
    """Raised when any image build invariant, lock check, or verification fails."""


@dataclasses.dataclass(frozen=True)
class ArchiveSpec:
    """One allowed APT archive (ADR-0044 §5.3)."""

    name: str
    host: str
    base_url: str
    suites: tuple[str, ...]
    components: tuple[str, ...]
    security_url: str | None = None

    def suite_base_url(self, suite: str) -> str:
        """Return the base URL serving ``suite``."""
        if suite.endswith("-security") and self.security_url is not None:
            return self.security_url
        return self.base_url


ALLOWED_ARCHIVES: dict[str, ArchiveSpec] = {
    "debian": ArchiveSpec(
        name="debian",
        host="deb.debian.org",
        base_url="https://deb.debian.org/debian",
        security_url="https://deb.debian.org/debian-security",
        suites=("trixie", "trixie-updates", "trixie-security"),
        components=("main", "non-free-firmware"),
    ),
    "raspberrypi": ArchiveSpec(
        name="raspberrypi",
        host="archive.raspberrypi.com",
        base_url="https://archive.raspberrypi.com/debian",
        suites=("trixie",),
        components=("main",),
    ),
}


@dataclasses.dataclass(frozen=True)
class ArchProfile:
    """Everything that differs between target architectures (R3, ADR-0044 §5.3)."""

    arch: str
    platform: str
    deb_arch: str
    archives: tuple[str, ...]
    extra_packages: tuple[str, ...]
    boot_kind: str
    console_args: tuple[str, ...]


#: One short table of every difference between Raspberry Pi 5 (arm64) and Station VM (amd64).
ARCH_PROFILES: dict[str, ArchProfile] = {
    "arm64": ArchProfile(
        arch="arm64",
        platform="rpi5-arm64",
        deb_arch="arm64",
        archives=("debian", "raspberrypi"),
        extra_packages=(
            "linux-image-rpi-2712",
            "raspi-firmware",
            "rpi-eeprom",
            "firmware-brcm80211",
        ),
        boot_kind="rpi5",
        console_args=("console=serial0,115200", "console=tty1"),
    ),
    "amd64": ArchProfile(
        arch="amd64",
        platform="vm-amd64",
        deb_arch="amd64",
        archives=("debian",),
        extra_packages=("linux-image-amd64",),
        boot_kind="vm-debian",
        console_args=("console=ttyS0,115200", "console=tty0"),
    ),
}

MACHINE_TO_ARCH: dict[str, str] = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
}


@dataclasses.dataclass(frozen=True)
class FixedAccount:
    """Numeric account ID pinned across slots (ADR-0044 §5.3, A-24)."""

    name: str
    uid: int | None  # None for group-only entries (e.g. systemd-journal)
    gid: int


FIXED_ACCOUNTS: tuple[FixedAccount, ...] = (
    FixedAccount(name="root", uid=0, gid=0),
    FixedAccount(name="silvasonic", uid=450, gid=450),
    FixedAccount(name="caddy", uid=451, gid=451),
    FixedAccount(name="systemd-timesync", uid=452, gid=452),
    FixedAccount(name="systemd-journal", uid=None, gid=453),
    FixedAccount(name="silvasonic-update-fetch", uid=454, gid=454),
    FixedAccount(name="station", uid=1000, gid=1000),
)

FIXED_UIDS: dict[str, int] = {a.name: a.uid for a in FIXED_ACCOUNTS if a.uid is not None}
FIXED_GIDS: dict[str, int] = {a.name: a.gid for a in FIXED_ACCOUNTS}


@dataclasses.dataclass(frozen=True)
class TmpfsMount:
    """Volatile in-memory writable mount for a read-only root (ADR-0044 §5.3)."""

    target: str
    options: str


VOLATILE_TMPFS_MOUNTS: tuple[TmpfsMount, ...] = (
    TmpfsMount("/tmp", "defaults,nosuid,nodev,mode=1777,size=256M"),
    TmpfsMount("/var/tmp", "defaults,nosuid,nodev,mode=1777,size=128M"),
    TmpfsMount("/var/log", "defaults,nosuid,nodev,noexec,mode=0755,size=64M"),
    TmpfsMount("/var/cache", "defaults,nosuid,nodev,mode=0755,size=128M"),
    TmpfsMount("/var/spool", "defaults,nosuid,nodev,mode=0755,size=32M"),
)

#: Units masked to ``/dev/null`` in every slot image (ADR-0044 §5.3, R6).
MASKED_UNITS: tuple[str, ...] = (
    # Never update bootloader EEPROM from an A/B slot (ADR-0044 §5.3).
    "rpi-eeprom-update.service",
    # Never write into read-only /etc, /usr, or unpersisted /var/lib/systemd at boot.
    "systemd-firstboot.service",
    "systemd-machine-id-commit.service",
    "systemd-sysusers.service",
    "systemd-update-done.service",
    "systemd-random-seed.service",
    "ldconfig.service",
    "systemd-hwdb-update.service",
    # Never run package/metadata timers on an immutable OS image.
    "apt-daily.timer",
    "apt-daily.service",
    "apt-daily-upgrade.timer",
    "apt-daily-upgrade.service",
    "dpkg-db-backup.timer",
    "dpkg-db-backup.service",
    "man-db.timer",
    "man-db.service",
    "e2scrub_all.timer",
    "e2scrub_reap.service",
    # Prevent Debian's secondary caddy-api server from answering on our port.
    "caddy-api.service",
)

#: Units that must never exist in the built root (ADR-0044 §5.3, R6).
FORBIDDEN_UNITS: tuple[str, ...] = (
    "cloud-init.service",
    "cloud-init-local.service",
    "cloud-config.service",
    "cloud-final.service",
    "podman.service",
    "podman.socket",
    "podman-auto-update.service",
    "podman-auto-update.timer",
    "cron.service",
    "anacron.service",
    "anacron.timer",
    "dphys-swapfile.service",
    "userconfig.service",
    "unattended-upgrades.service",
)

#: Packages that must never be listed or installed (ADR-0044 §5.3, R6).
FORBIDDEN_PACKAGES: tuple[str, ...] = (
    "cloud-init",
    "cloud-guest-utils",
    "podman",
    "podman-compose",
    "buildah",
    "skopeo",
    "containers-common",
    "cron",
    "anacron",
    "dphys-swapfile",
    "unattended-upgrades",
    "rpi-update",
    "raspi-config",
    "rpi-connect",
    "rpi-connect-lite",
    "gcc",
    "g++",
    "clang",
    "make",
    "cmake",
    "build-essential",
    "rustc",
    "cargo",
)

#: Static enablement links created and verified in the finished root (R1, R6).
#: Mapping from unit filename to the ``<target>.wants`` directory under
#: ``/etc/systemd/system``.
REQUIRED_ENABLED_UNITS: dict[str, str] = {
    "silvasonic.target": "multi-user.target.wants",
    "caddy.service": "multi-user.target.wants",
    "NetworkManager.service": "multi-user.target.wants",
    "ssh.service": "multi-user.target.wants",
    "systemd-timesyncd.service": "sysinit.target.wants",
    "silvasonic-hostname.service": "sysinit.target.wants",
    "silvasonic-wifi-country.service": "multi-user.target.wants",
    "silvasonic-wifi-watchdog.timer": "timers.target.wants",
}

#: Passive systemd synchronization targets that must never be used in ``WantedBy=`` (M1).
_PASSIVE_SYSTEMD_WANTS: frozenset[str] = frozenset(
    {
        "network-pre.target.wants",
        "network.target.wants",
        "time-sync.target.wants",
    }
)

#: Helper scripts installed into ``/usr/local/sbin`` that must carry executable bits (L3, AB3b R2).
_REQUIRED_EXECUTABLE_HELPERS: tuple[str, ...] = (
    "usr/local/sbin/silvasonic-set-hostname",
    "usr/local/sbin/silvasonic-set-wifi-country",
    "usr/local/sbin/silvasonic-wifi-watchdog.py",
    "usr/local/sbin/silvasonic-slot",
    "usr/local/sbin/silvasonic-hardware",
    "usr/local/sbin/silvasonic-update",
)

#: Slot switcher units installed from ``deploy/slot`` and checked statically (AB3b R2).
REQUIRED_SLOT_UNITS: tuple[str, ...] = (
    "silvasonic-slot-guard.service",
    "silvasonic-slot-confirm.service",
    "silvasonic-slot-deadline.timer",
    "silvasonic-slot-deadline.service",
    "silvasonic-slot-outer-deadline.timer",
    "silvasonic-slot-outer-deadline.service",
)

#: Slot switcher enablement symlinks checked statically in ``etc/systemd/system`` (AB3b R2).
REQUIRED_SLOT_ENABLED_UNITS: dict[str, str] = {
    "silvasonic-slot-guard.service": "multi-user.target.wants",
    "silvasonic-slot-confirm.service": "multi-user.target.wants",
    "silvasonic-slot-deadline.timer": "timers.target.wants",
    "silvasonic-slot-outer-deadline.timer": "sysinit.target.wants",
}

#: Slot switcher library entrypoints that must ship alongside ``silvasonic-slot`` (AB3b R2).
_REQUIRED_SLOT_LIB_FILES: tuple[str, ...] = (
    "usr/local/libexec/silvasonic_slot/__init__.py",
    "usr/local/libexec/silvasonic_slot/cli.py",
    "usr/local/libexec/silvasonic_slot/switcher.py",
)

#: Hardware inventory/bench units and library files installed from ``deploy/slot`` (hw1 R8).
REQUIRED_HARDWARE_UNITS: tuple[str, ...] = (
    "silvasonic-hardware-inventory.service",
    "silvasonic-hardware-inventory.timer",
)

REQUIRED_HARDWARE_ENABLED_UNITS: dict[str, str] = {
    "silvasonic-hardware-inventory.service": "multi-user.target.wants",
    "silvasonic-hardware-inventory.timer": "timers.target.wants",
}

_REQUIRED_HARDWARE_LIB_FILES: tuple[str, ...] = (
    "usr/local/libexec/silvasonic_hardware/__init__.py",
    "usr/local/libexec/silvasonic_hardware/io_utils.py",
    "usr/local/libexec/silvasonic_hardware/profiles.py",
    "usr/local/libexec/silvasonic_hardware/cli.py",
    "usr/local/libexec/silvasonic_hardware/inventory.py",
    "usr/local/libexec/silvasonic_hardware/bench.py",
)

#: Pull-update client units and library files installed from ``deploy/slot`` (up2 R10).
REQUIRED_UPDATE_UNITS: tuple[str, ...] = (
    "silvasonic-update.timer",
    "silvasonic-update-fetch.service",
    "silvasonic-update-apply.service",
)

REQUIRED_UPDATE_ENABLED_UNITS: dict[str, str] = {
    "silvasonic-update.timer": "timers.target.wants",
}

_REQUIRED_UPDATE_LIB_FILES: tuple[str, ...] = (
    "usr/local/libexec/silvasonic_update/__init__.py",
    "usr/local/libexec/silvasonic_update/config.py",
    "usr/local/libexec/silvasonic_update/judge.py",
    "usr/local/libexec/silvasonic_update/state.py",
    "usr/local/libexec/silvasonic_update/fetch.py",
    "usr/local/libexec/silvasonic_update/apply.py",
    "usr/local/libexec/silvasonic_update/cli.py",
)

_VALID_PERSISTENCE_KINDS: frozenset[str] = frozenset(
    {
        "bind",
        "data_only",
        "config_path",
        "oneshot",
        "seeded",
        "converted_unused",
        "image",
        "volatile",
        "absent",
    }
)

_REQUIRED_CMDLINE_TOKENS: tuple[str, ...] = (
    "ro",
    "rootwait",
    "fsck.repair=yes",
    "panic=10",
    "watchdog.open_timeout=120",
    "cgroup_enable=memory",
)

_SYSTEMD_GENERATOR_CANDIDATES: tuple[Path, ...] = (
    Path("/usr/lib/systemd/system-generators/systemd-fstab-generator"),
    Path("/lib/systemd/system-generators/systemd-fstab-generator"),
)

_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9.-]{0,61}[a-zA-Z0-9])?$")
_WIFI_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_DEP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+")
_SAFE_ESCAPE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:")


# ---------------------------------------------------------------------------
# R4: Persistence table (single source of truth) and derivations
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class PersistenceEntry:
    """One row of ``deploy/image/persistence.tsv`` (ADR-0044 §5.2, §5.3)."""

    adr_item: str
    kind: str
    data_rel: str
    target_path: str
    owner: str
    group: str
    mode: int | None
    mount_dep_units: tuple[str, ...]
    notes: str


def load_persistence_table(path: Path = DEFAULT_PERSISTENCE_FILE) -> tuple[PersistenceEntry, ...]:
    """Load and validate ``deploy/image/persistence.tsv``."""
    raw_lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not raw_lines:
        raise ImageBuildError(f"Persistence table {path} is empty")
    reader = csv.DictReader(raw_lines, delimiter="\t")
    required_cols = {
        "adr_item",
        "kind",
        "data_rel",
        "target_path",
        "owner",
        "group",
        "mode",
        "mount_dep_units",
        "notes",
    }
    if reader.fieldnames is None or not required_cols.issubset(set(reader.fieldnames)):
        raise ImageBuildError(
            f"Persistence table {path} missing required columns: {reader.fieldnames}"
        )

    entries: list[PersistenceEntry] = []
    seen_targets: set[str] = set()
    for row_num, row in enumerate(reader, start=2):
        adr_item = (row["adr_item"] or "").strip()
        kind = (row["kind"] or "").strip()
        data_rel = (row["data_rel"] or "").strip().strip("/")
        target_path = (row["target_path"] or "").strip()
        owner = (row["owner"] or "").strip()
        group = (row["group"] or "").strip()
        mode_raw = (row["mode"] or "").strip()
        dep_raw = (row["mount_dep_units"] or "").strip()
        notes = (row["notes"] or "").strip()

        if kind not in _VALID_PERSISTENCE_KINDS:
            raise ImageBuildError(f"{path}:{row_num}: invalid kind {kind!r}")
        if kind == "bind":
            if not data_rel or not target_path.startswith("/"):
                raise ImageBuildError(
                    f"{path}:{row_num}: bind row requires data_rel and absolute target_path"
                )
            if target_path in seen_targets:
                raise ImageBuildError(f"{path}:{row_num}: duplicate bind target {target_path}")
            seen_targets.add(target_path)
        if data_rel:
            if owner not in FIXED_UIDS:
                raise ImageBuildError(
                    f"{path}:{row_num}: persistent path {data_rel!r} owner {owner!r} "
                    f"is not in FIXED_UIDS ({sorted(FIXED_UIDS)})"
                )
            if group not in FIXED_GIDS:
                raise ImageBuildError(
                    f"{path}:{row_num}: persistent path {data_rel!r} group {group!r} "
                    f"is not in FIXED_GIDS ({sorted(FIXED_GIDS)})"
                )
        mode: int | None = int(mode_raw, 8) if mode_raw else None
        dep_units = tuple(u.strip() for u in dep_raw.split(",") if u.strip())
        entries.append(
            PersistenceEntry(
                adr_item=adr_item,
                kind=kind,
                data_rel=data_rel,
                target_path=target_path,
                owner=owner,
                group=group,
                mode=mode,
                mount_dep_units=dep_units,
                notes=notes,
            )
        )
    return tuple(entries)


def render_fstab(entries: Sequence[PersistenceEntry]) -> str:
    """Derive ``/etc/fstab`` from the persistence table and volatile mounts (R4, R8)."""
    lines = [
        "# Generated by scripts/build_image.py from deploy/image/persistence.tsv (ADR-0044 §5.2).",
        "# Root (/) is mounted ro,noatime by the kernel command line (PARTLABEL=root-a|b).",
        "# data and every bind are wanted, not required, and ordered before local-fs.target.",
        "",
        "PARTLABEL=data /data ext4 "
        "rw,noatime,nodev,nosuid,nofail,x-systemd.before=local-fs.target,"
        "x-systemd.device-timeout=30s 0 2",
        "",
        "# Volatile in-memory mounts for a read-only root",
    ]
    tmpfs_targets = tuple(m.target for m in VOLATILE_TMPFS_MOUNTS)
    for mount in VOLATILE_TMPFS_MOUNTS:
        lines.append(f"tmpfs {mount.target} tmpfs {mount.options} 0 0")

    lines.append("")
    lines.append("# Persistent bind mounts derived from deploy/image/persistence.tsv")
    for entry in entries:
        if entry.kind != "bind":
            continue
        opts = [
            "bind",
            "nofail",
            "x-systemd.before=local-fs.target",
            "x-systemd.requires-mounts-for=/data",
        ]
        # If a bind mount sits beneath a volatile tmpfs (e.g. /var/log/journal under
        # /var/log), declare explicit ordering after that parent tmpfs too.
        for parent in tmpfs_targets:
            if entry.target_path.startswith(f"{parent}/"):
                opts.append(f"x-systemd.requires-mounts-for={parent}")
        lines.append(f"/data/{entry.data_rel} {entry.target_path} none {','.join(opts)} 0 0")
    return "\n".join(lines) + "\n"


def render_mount_dropins(entries: Sequence[PersistenceEntry]) -> dict[str, str]:
    """Derive ``etc/systemd/system/<unit>.d/10-silvasonic-mounts.conf`` from the table (R4)."""
    per_unit: dict[str, set[str]] = {}
    for entry in entries:
        if not entry.mount_dep_units:
            continue
        if entry.kind == "bind":
            mount_path = entry.target_path
        elif entry.kind in {"config_path", "oneshot", "data_only"}:
            mount_path = "/data"
        else:
            continue
        for unit in entry.mount_dep_units:
            per_unit.setdefault(unit, set()).add(mount_path)

    rendered: dict[str, str] = {}
    for unit, mounts in sorted(per_unit.items()):
        rel_path = f"etc/systemd/system/{unit}.d/10-silvasonic-mounts.conf"
        mounts_str = " ".join(sorted(mounts))
        rendered[rel_path] = (
            "# Generated by scripts/build_image.py from deploy/image/persistence.tsv.\n"
            "[Unit]\n"
            f"RequiresMountsFor={mounts_str}\n"
        )
    return rendered


def seed_root_mountpoints(
    root: Path,
    entries: Sequence[PersistenceEntry],
    *,
    apply_chown: bool = False,
) -> None:
    """Create empty mountpoint directories and empty ``/etc/machine-id`` inside ``root``."""
    data_mp = root / "data"
    data_mp.mkdir(parents=True, exist_ok=True)
    data_mp.chmod(0o755)

    for mount in VOLATILE_TMPFS_MOUNTS:
        mp = root / mount.target.lstrip("/")
        mp.mkdir(parents=True, exist_ok=True)

    for entry in entries:
        if entry.kind == "bind":
            mp = root / entry.target_path.lstrip("/")
            mp.mkdir(parents=True, exist_ok=True)
            if entry.mode is not None:
                mp.chmod(entry.mode)
            if apply_chown:
                os.chown(mp, FIXED_UIDS[entry.owner], FIXED_GIDS[entry.group])
        elif entry.kind == "seeded" and entry.target_path:
            target = root / entry.target_path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"")
            target.chmod(entry.mode if entry.mode is not None else 0o444)


def seed_data_partition(
    data_root: Path,
    entries: Sequence[PersistenceEntry],
    *,
    machine_id: str | None = None,
    hostname: str | None = None,
    wifi_country: str | None = None,
    apply_chown: bool = False,
) -> None:
    """Create the ``/data`` directory tree and optional seeded files from the table (R4)."""
    data_root.mkdir(parents=True, exist_ok=True)
    data_root.chmod(0o755)
    (data_root / "host").mkdir(parents=True, exist_ok=True)
    (data_root / "host").chmod(0o755)

    for entry in entries:
        if not entry.data_rel:
            continue
        dest = data_root / entry.data_rel
        if entry.kind in {"bind", "data_only", "config_path"}:
            dest.mkdir(parents=True, exist_ok=True)
            if entry.mode is not None:
                dest.chmod(entry.mode)
            if apply_chown:
                os.chown(dest, FIXED_UIDS[entry.owner], FIXED_GIDS[entry.group])
            # Also ensure login account home directory exists under host/home.
            if entry.data_rel == "host/home":
                station_home = dest / "station"
                station_home.mkdir(parents=True, exist_ok=True)
                station_home.chmod(0o750)
                if apply_chown:
                    os.chown(station_home, FIXED_UIDS["station"], FIXED_GIDS["station"])
        elif entry.kind in {"oneshot", "seeded", "converted_unused"}:
            dest.parent.mkdir(parents=True, exist_ok=True)

    if machine_id is not None:
        cleaned = machine_id.strip().lower()
        if not _MACHINE_ID_RE.match(cleaned):
            raise ImageBuildError(
                f"Invalid machine-id (expected 32 lowercase hex chars): {cleaned!r}"
            )
        mid_path = data_root / "host" / "machine-id"
        mid_path.write_text(f"{cleaned}\n", encoding="utf-8")
        mid_path.chmod(0o444)

    if hostname is not None:
        cleaned_host = hostname.strip()
        if not _HOSTNAME_RE.match(cleaned_host):
            raise ImageBuildError(f"Invalid hostname: {cleaned_host!r}")
        host_path = data_root / "host" / "hostname"
        host_path.write_text(f"{cleaned_host}\n", encoding="utf-8")
        host_path.chmod(0o644)

    if wifi_country is not None:
        cleaned_cc = wifi_country.strip().upper()
        if not _WIFI_COUNTRY_RE.match(cleaned_cc):
            raise ImageBuildError(f"Invalid 2-letter Wi-Fi country code: {cleaned_cc!r}")
        cc_path = data_root / "host" / "wifi-country"
        cc_path.write_text(f"{cleaned_cc}\n", encoding="utf-8")
        cc_path.chmod(0o644)


def seed_slot_machine_id(slot_root: Path, data_root: Path) -> None:
    """Seed ``<slot_root>/etc/machine-id`` from ``<data_root>/host/machine-id`` (A-23)."""
    src = data_root / "host" / "machine-id"
    if not src.is_file():
        raise ImageBuildError(f"Missing persisted machine-id source: {src}")
    value = src.read_text(encoding="utf-8").strip().lower()
    if not _MACHINE_ID_RE.match(value):
        raise ImageBuildError(f"Malformed machine-id in {src}: {value!r}")
    dest = slot_root / "etc" / "machine-id"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.chmod(0o644)
    dest.write_text(f"{value}\n", encoding="utf-8")
    dest.chmod(0o444)


# ---------------------------------------------------------------------------
# R5: Boot config (`config.txt`) and kernel command lines (`cmdline-{a,b}.txt`)
# ---------------------------------------------------------------------------


def _require_profile(arch: str) -> ArchProfile:
    if arch not in ARCH_PROFILES:
        raise ImageBuildError(
            f"Unsupported architecture {arch!r}; expected one of {sorted(ARCH_PROFILES)}"
        )
    return ARCH_PROFILES[arch]


def render_cmdline(slot: str, arch: str) -> str:
    """Render ``cmdline-a.txt`` or ``cmdline-b.txt`` for ``arch`` (ADR-0044 §5.2)."""
    if slot not in ("a", "b"):
        raise ImageBuildError(f"Invalid slot {slot!r}; expected 'a' or 'b'")
    profile = _require_profile(arch)
    tokens = [
        *profile.console_args,
        f"root=PARTLABEL=root-{slot}",
        "rootfstype=ext4",
        "rootflags=noatime",
        *_REQUIRED_CMDLINE_TOKENS,
        f"silvasonic.slot={slot}",
    ]
    return " ".join(tokens) + "\n"


def parse_config_txt_for_partition(config_text: str, partition: int) -> dict[str, str]:
    """Evaluate Raspberry Pi ``config.txt`` conditional filters for ``boot_partition=N``."""
    active = True
    result: dict[str, str] = {}
    for raw_line in config_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section == "all":
                active = True
            elif section.startswith("boot_partition="):
                try:
                    num = int(section.split("=", 1)[1].strip())
                except ValueError:
                    active = False
                else:
                    active = num == partition
            else:
                active = False
            continue
        if active and "=" in line:
            key, val = line.split("=", 1)
            result[key.strip()] = val.strip()
    return result


def stage_boot_tree(
    boot_dir: Path,
    *,
    arch: str,
    config_src: Path = DEFAULT_CONFIG_TXT,
    root: Path | None = None,
) -> None:
    """Populate ``boot_dir`` with ``config.txt``, ``cmdline-{a,b}.txt``, and kernel/firmware."""
    profile = _require_profile(arch)
    boot_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(config_src, boot_dir / "config.txt")
    for slot in ("a", "b"):
        (boot_dir / f"cmdline-{slot}.txt").write_text(render_cmdline(slot, arch), encoding="utf-8")
    stray = boot_dir / "cmdline.txt"
    if stray.exists():
        stray.unlink()

    if root is None:
        return

    if profile.boot_kind == "rpi5":
        _copy_rpi5_boot_files(root, boot_dir)
    elif profile.boot_kind == "vm-debian":
        _copy_vm_debian_boot_files(root, boot_dir)
    else:
        raise ImageBuildError(f"Unknown boot_kind {profile.boot_kind!r}")


def _copy_rpi5_boot_files(root: Path, boot_dir: Path) -> None:
    """Copy Pi 5 firmware, device trees, kernel, and initramfs from ``root`` into ``boot_dir``."""
    firmware_dir = root / "boot" / "firmware"
    if firmware_dir.is_dir():
        for item in sorted(firmware_dir.iterdir()):
            if item.name in {"config.txt", "cmdline.txt", "cmdline-a.txt", "cmdline-b.txt"}:
                continue
            dest = boot_dir / item.name
            if item.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(item, dest)
            elif item.is_file():
                shutil.copy2(item, dest)

    boot_src = root / "boot"
    if not (boot_dir / "kernel_2712.img").is_file():
        kernels = sorted(boot_src.glob("vmlinuz-*"))
        if not kernels:
            raise ImageBuildError(f"No Pi 5 kernel found under {boot_src} or {firmware_dir}")
        shutil.copy2(kernels[-1], boot_dir / "kernel_2712.img")

    if not (boot_dir / "initramfs_2712").is_file():
        initrds = sorted(boot_src.glob("initrd.img-*"))
        if not initrds:
            raise ImageBuildError(f"No Pi 5 initramfs found under {boot_src} or {firmware_dir}")
        shutil.copy2(initrds[-1], boot_dir / "initramfs_2712")

    # Fallback: Debian's linux-image-rpi-2712 puts DTBs under /usr/lib/linux-image-*/broadcom/.
    if not list(boot_dir.glob("bcm2712*.dtb")):
        for dtb in sorted(root.glob("usr/lib/linux-image-*/broadcom/bcm2712*.dtb")):
            shutil.copy2(dtb, boot_dir / dtb.name)
    if not (boot_dir / "overlays").is_dir():
        for ov_dir in sorted(root.glob("usr/lib/linux-image-*/overlays")):
            if ov_dir.is_dir():
                shutil.copytree(ov_dir, boot_dir / "overlays")
                break


def _copy_vm_debian_boot_files(root: Path, boot_dir: Path) -> None:
    """Copy Debian VM kernel (``vmlinuz``) and initramfs (``initrd.img``) into ``boot_dir``."""
    boot_src = root / "boot"
    kernels = sorted(boot_src.glob("vmlinuz-*"))
    initrds = sorted(boot_src.glob("initrd.img-*"))
    if not kernels:
        raise ImageBuildError(f"No Debian kernel vmlinuz-* found under {boot_src}")
    if not initrds:
        raise ImageBuildError(f"No Debian initramfs initrd.img-* found under {boot_src}")
    shutil.copy2(kernels[-1], boot_dir / "vmlinuz")
    shutil.copy2(initrds[-1], boot_dir / "initrd.img")


def validate_boot_tree(
    boot_dir: Path,
    *,
    arch: str,
    require_payload: bool = False,
) -> list[str]:
    """Verify R5/L4 invariants: boot partition N only names root N and carries kernel/DTB."""
    profile = _require_profile(arch)
    violations: list[str] = []

    if (boot_dir / "cmdline.txt").exists():
        violations.append("cmdline.txt must not exist on boot partition (ADR-0044 §5.2)")

    config_path = boot_dir / "config.txt"
    if not config_path.is_file():
        return [*violations, f"missing {config_path}"]

    config_text = config_path.read_text(encoding="utf-8")

    # Refuse any cmdline= directive outside [boot_partition=N].
    current_section = "all"
    seen_boot_sections: set[int] = set()
    for raw_line in config_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1].strip()
            if current_section.startswith("boot_partition="):
                try:
                    part_num = int(current_section.split("=", 1)[1].strip())
                except ValueError:
                    violations.append(f"invalid boot_partition filter: [{current_section}]")
                else:
                    if part_num not in BOOT_PARTITION_SLOTS:
                        violations.append(
                            f"unexpected [boot_partition={part_num}] (expected 3 or 4)"
                        )
                    else:
                        seen_boot_sections.add(part_num)
            continue
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if key == "cmdline" and not current_section.startswith("boot_partition="):
                violations.append(
                    "cmdline= must only appear inside [boot_partition=N], "
                    f"found in [{current_section}]"
                )

    if seen_boot_sections != set(BOOT_PARTITION_SLOTS):
        violations.append(
            f"config.txt boot_partition sections {sorted(seen_boot_sections)} "
            f"!= {sorted(BOOT_PARTITION_SLOTS)}"
        )

    for part_num, slot in sorted(BOOT_PARTITION_SLOTS.items()):
        resolved = parse_config_txt_for_partition(config_text, part_num)
        if "kernel_watchdog_timeout" not in resolved:
            violations.append(
                f"config.txt for boot_partition={part_num} missing kernel_watchdog_timeout"
            )
        expected_file = f"cmdline-{slot}.txt"
        actual_file = resolved.get("cmdline")
        if actual_file != expected_file:
            violations.append(
                f"boot_partition={part_num} selects cmdline={actual_file!r}, "
                f"expected {expected_file!r}"
            )
            continue
        cmd_path = boot_dir / actual_file
        if not cmd_path.is_file():
            violations.append(f"missing {cmd_path}")
            continue
        raw_cmd = cmd_path.read_text(encoding="utf-8")
        non_empty_lines = [ln for ln in raw_cmd.splitlines() if ln.strip()]
        if len(non_empty_lines) != 1:
            violations.append(
                f"{actual_file} must have exactly one command line, found {len(non_empty_lines)}"
            )
            continue
        tokens = non_empty_lines[0].split()
        expected_root = f"root=PARTLABEL=root-{slot}"
        other_slot = "b" if slot == "a" else "a"
        root_tokens = [tok for tok in tokens if tok.startswith("root=")]
        if root_tokens != [expected_root]:
            violations.append(f"{actual_file} root tokens {root_tokens!r} != [{expected_root!r}]")
        slot_tokens = [tok for tok in tokens if tok.startswith("silvasonic.slot=")]
        if slot_tokens != [f"silvasonic.slot={slot}"]:
            violations.append(
                f"{actual_file} slot tokens {slot_tokens!r} != ['silvasonic.slot={slot}']"
            )
        if any(f"root-{other_slot}" in tok for tok in tokens):
            violations.append(f"{actual_file} references other slot root-{other_slot}")
        for req in _REQUIRED_CMDLINE_TOKENS:
            if req not in tokens:
                violations.append(f"{actual_file} missing required parameter {req!r}")
        for console in profile.console_args:
            if console not in tokens:
                violations.append(f"{actual_file} missing console argument {console!r}")
        if any("ieee80211_regdom" in tok for tok in tokens):
            violations.append(f"{actual_file} must not carry Wi-Fi country (ADR-0044 §5.3)")

    if require_payload:
        if profile.boot_kind == "rpi5":
            if not (boot_dir / "kernel_2712.img").is_file():
                violations.append("missing Pi 5 kernel kernel_2712.img in boot tree")
            if not (boot_dir / "initramfs_2712").is_file():
                violations.append("missing Pi 5 initramfs initramfs_2712 in boot tree")
            if not list(boot_dir.glob("bcm2712*.dtb")):
                violations.append("missing Pi 5 device tree (bcm2712*.dtb) in boot tree")
            overlays_dir = boot_dir / "overlays"
            if not overlays_dir.is_dir() or not list(overlays_dir.glob("*.dtbo")):
                violations.append("missing Pi 5 overlays/ directory with .dtbo files in boot tree")
        elif profile.boot_kind == "vm-debian":
            if not (boot_dir / "vmlinuz").is_file():
                violations.append("missing VM kernel vmlinuz in boot tree")
            if not (boot_dir / "initrd.img").is_file():
                violations.append("missing VM initramfs initrd.img in boot tree")

    return violations


# ---------------------------------------------------------------------------
# R2: Package list, lockfile diff/update, signed archive fetcher, offline cache
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class LockedPackage:
    """One resolved and locked Debian/RPi package entry (R2)."""

    name: str
    version: str
    arch: str
    archive: str
    filename: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a deterministic JSON-compatible dict."""
        return {
            "name": self.name,
            "version": self.version,
            "arch": self.arch,
            "archive": self.archive,
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LockedPackage:
        """Parse from a lockfile JSON dict."""
        return cls(
            name=str(data["name"]),
            version=str(data["version"]),
            arch=str(data["arch"]),
            archive=str(data["archive"]),
            filename=str(data["filename"]),
            size=int(data["size"]),
            sha256=str(data["sha256"]).lower(),
        )


@dataclasses.dataclass(frozen=True)
class DepAtom:
    """One alternative inside a Debian ``Depends`` / ``Pre-Depends`` clause (L6)."""

    name: str
    op: str | None = None
    version: str | None = None


@dataclasses.dataclass(frozen=True)
class PackageIndexEntry:
    """One stanza parsed from a verified APT ``Packages`` index."""

    package: LockedPackage
    depends: tuple[tuple[DepAtom, ...], ...]
    provides: tuple[str, ...]
    essential: bool
    priority: str


@dataclasses.dataclass(frozen=True)
class LockDiff:
    """Difference between locked and resolved package sets."""

    added: tuple[LockedPackage, ...]
    removed: tuple[LockedPackage, ...]
    changed: tuple[tuple[LockedPackage, LockedPackage], ...]

    @property
    def is_empty(self) -> bool:
        """Return ``True`` when locked and resolved packages are identical."""
        return not (self.added or self.removed or self.changed)


@dataclasses.dataclass(frozen=True)
class DownloadRecord:
    """One network download performed during a build (R2)."""

    host: str
    size_bytes: int
    url: str


def load_package_list(path: Path = DEFAULT_PACKAGES_FILE, arch: str = "arm64") -> tuple[str, ...]:
    """Read common packages from ``packages.txt`` and add ``ARCH_PROFILES[arch].extra_packages``."""
    profile = _require_profile(arch)
    pkgs: list[str] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        pkg = raw_line.split("#", 1)[0].strip()
        if not pkg:
            continue
        if pkg not in seen:
            seen.add(pkg)
            pkgs.append(pkg)
    for extra in profile.extra_packages:
        if extra not in seen:
            seen.add(extra)
            pkgs.append(extra)
    forbidden = sorted(set(pkgs) & set(FORBIDDEN_PACKAGES))
    if forbidden:
        raise ImageBuildError(f"Forbidden packages in package list: {', '.join(forbidden)}")
    return tuple(pkgs)


def load_package_lock(path: Path = DEFAULT_LOCK_FILE) -> dict[str, Any]:
    """Load ``deploy/image/packages.lock`` JSON."""
    if not path.is_file():
        return {"schema_version": 1, "archives": {}, "architectures": {}}
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ImageBuildError(f"Malformed lockfile {path}: expected JSON object")
    return data


def save_package_lock(path: Path, lock_data: dict[str, Any]) -> None:
    """Write ``packages.lock`` deterministically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lock_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def diff_package_lock(
    locked: Sequence[LockedPackage],
    resolved: Sequence[LockedPackage],
) -> LockDiff:
    """Compare locked and resolved packages by ``(name, arch)``."""
    locked_map = {(p.name, p.arch): p for p in locked}
    resolved_map = {(p.name, p.arch): p for p in resolved}

    added = tuple(resolved_map[k] for k in sorted(resolved_map.keys() - locked_map.keys()))
    removed = tuple(locked_map[k] for k in sorted(locked_map.keys() - resolved_map.keys()))
    changed_list: list[tuple[LockedPackage, LockedPackage]] = []
    for key in sorted(locked_map.keys() & resolved_map.keys()):
        old = locked_map[key]
        new = resolved_map[key]
        if (old.version, old.sha256, old.archive, old.filename, old.size) != (
            new.version,
            new.sha256,
            new.archive,
            new.filename,
            new.size,
        ):
            changed_list.append((old, new))
    return LockDiff(added=added, removed=removed, changed=tuple(changed_list))


def format_lock_diff(diff: LockDiff) -> str:
    """Format a human-readable package lock diff."""
    lines: list[str] = []
    for pkg in diff.added:
        lines.append(f"+ {pkg.name}:{pkg.arch} {pkg.version} sha256={pkg.sha256[:12]}")
    for pkg in diff.removed:
        lines.append(f"- {pkg.name}:{pkg.arch} {pkg.version} sha256={pkg.sha256[:12]}")
    for old, new in diff.changed:
        lines.append(
            f"~ {old.name}:{old.arch} {old.version} ({old.sha256[:12]}) "
            f"-> {new.version} ({new.sha256[:12]})"
        )
    return "\n".join(lines)


def enforce_or_update_lock(
    lock_path: Path,
    *,
    arch: str,
    requested: Sequence[str],
    resolved: Sequence[LockedPackage],
    builder_resolved: Sequence[LockedPackage] | None = None,
    update_lock: bool = False,
) -> None:
    """Enforce ``packages.lock`` for ``arch``, or rewrite it when ``update_lock=True`` (R2)."""
    _require_profile(arch)
    lock_data = load_package_lock(lock_path)
    archs = lock_data.setdefault("architectures", {})
    arch_entry = archs.get(arch, {"requested": [], "packages": [], "builder_packages": []})
    locked_pkgs = tuple(LockedPackage.from_dict(p) for p in arch_entry.get("packages", []))
    sorted_resolved = tuple(sorted(resolved, key=lambda p: (p.name, p.arch)))
    sorted_builder = (
        tuple(sorted(builder_resolved, key=lambda p: (p.name, p.arch)))
        if builder_resolved is not None
        else None
    )

    if update_lock:
        lock_data["schema_version"] = 1
        lock_data["archives"] = {
            name: {
                "host": spec.host,
                "base_url": spec.base_url,
                **({"security_url": spec.security_url} if spec.security_url else {}),
                "suites": list(spec.suites),
                "components": list(spec.components),
            }
            for name, spec in sorted(ALLOWED_ARCHIVES.items())
        }
        updated_arch: dict[str, Any] = {
            "requested": sorted(set(requested)),
            "packages": [p.to_dict() for p in sorted_resolved],
            "builder_packages": (
                [p.to_dict() for p in sorted_builder]
                if sorted_builder is not None
                else list(arch_entry.get("builder_packages", []))
            ),
        }
        archs[arch] = updated_arch
        save_package_lock(lock_path, lock_data)
        return

    diff = diff_package_lock(locked_pkgs, sorted_resolved)
    builder_diff = (
        diff_package_lock(
            tuple(LockedPackage.from_dict(p) for p in arch_entry.get("builder_packages", [])),
            sorted_builder,
        )
        if sorted_builder is not None
        else LockDiff(added=(), removed=(), changed=())
    )
    locked_requested = sorted(set(arch_entry.get("requested", [])))
    wanted_requested = sorted(set(requested))
    if not diff.is_empty or not builder_diff.is_empty or locked_requested != wanted_requested:
        parts = [f"Package set for {arch} differs from {lock_path} (pass --update-lock to update):"]
        if locked_requested != wanted_requested:
            parts.append(
                f"  requested packages changed: locked={len(locked_requested)} "
                f"vs packages.txt={len(wanted_requested)}"
            )
        if not diff.is_empty:
            parts.append(format_lock_diff(diff))
        if not builder_diff.is_empty:
            parts.append("builder packages:")
            parts.append(format_lock_diff(builder_diff))
        raise ImageBuildError("\n".join(parts))


def validate_archive_url(url: str) -> str:
    """Ensure ``url`` uses HTTPS and targets one of the two allowed ADR-0044 archives."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ImageBuildError(f"Refusing non-HTTPS archive URL: {url}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_ARCHIVE_HOSTS:
        raise ImageBuildError(
            f"Refusing archive host {host!r} "
            f"(only {sorted(ALLOWED_ARCHIVE_HOSTS)} are permitted): {url}"
        )
    return host


def verify_inrelease_signature(
    inrelease_path: Path,
    keyring_path: Path,
    *,
    gpgv_bin: str = "gpgv",
) -> str:
    """Verify a clearsigned APT ``InRelease`` file with ``gpgv`` and return its plaintext."""
    if not keyring_path.is_file():
        raise ImageBuildError(
            f"Missing archive GPG keyring {keyring_path}; refusing unsigned archive metadata"
        )
    if not inrelease_path.is_file():
        raise ImageBuildError(f"Missing InRelease file {inrelease_path}")
    if shutil.which(gpgv_bin) is None:
        raise ImageBuildError(f"Required signature verifier {gpgv_bin!r} not found on PATH")

    with tempfile.TemporaryDirectory(dir=inrelease_path.parent) as td:
        verified_out = Path(td) / "Release.verified"
        proc = subprocess.run(
            [
                gpgv_bin,
                "--keyring",
                str(keyring_path),
                "--output",
                str(verified_out),
                str(inrelease_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not verified_out.is_file():
            detail = (proc.stderr or proc.stdout).strip()
            raise ImageBuildError(
                f"InRelease signature verification failed for {inrelease_path}: {detail}"
            )
        return verified_out.read_text(encoding="utf-8", errors="replace")


def parse_inrelease_sha256(plaintext: str) -> dict[str, tuple[str, int]]:
    """Parse the ``SHA256:`` section of a verified ``InRelease`` plaintext."""
    entries: dict[str, tuple[str, int]] = {}
    in_sha256 = False
    for line in plaintext.splitlines():
        if not in_sha256:
            if line.strip() == "SHA256:":
                in_sha256 = True
            continue
        if not line.startswith((" ", "\t")):
            break
        parts = line.split()
        if len(parts) == 3:
            digest, size_str, rel_path = parts
            entries[rel_path] = (digest.lower(), int(size_str))
    return entries


def check_inrelease_valid_until(
    plaintext: str,
    *,
    now: dt.datetime | None = None,
    allow_expired: bool = False,
) -> dt.datetime | None:
    """Verify the ``Valid-Until`` header of a signed ``InRelease`` plaintext (M2)."""
    valid_until_raw: str | None = None
    for line in plaintext.splitlines():
        if line.startswith("Valid-Until:"):
            valid_until_raw = line.split(":", 1)[1].strip()
            break
    if not valid_until_raw:
        return None
    try:
        valid_until = email.utils.parsedate_to_datetime(valid_until_raw)
    except (TypeError, ValueError) as exc:
        raise ImageBuildError(
            f"Malformed InRelease Valid-Until header {valid_until_raw!r}"
        ) from exc
    if valid_until.tzinfo is None:
        valid_until = valid_until.replace(tzinfo=dt.UTC)
    current = now if now is not None else dt.datetime.now(dt.UTC)
    if valid_until < current and not allow_expired:
        raise ImageBuildError(
            f"InRelease Valid-Until expired at {valid_until.isoformat()} "
            f"(current time {current.isoformat()})"
        )
    return valid_until


def _deb_char_order(ch: str) -> int:
    """Debian Policy §5.6.12 non-digit character sort key."""
    if ch == "~":
        return -1
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _compare_deb_part(a: str, b: str) -> int:
    """Compare Debian upstream_version or debian_revision strings (Debian Policy §5.6.12)."""
    i = 0
    j = 0
    na = len(a)
    nb = len(b)
    while i < na or j < nb:
        # Compare non-digit prefixes character by character.
        while (i < na and not a[i].isdigit()) or (j < nb and not b[j].isdigit()):
            ca = _deb_char_order(a[i]) if (i < na and not a[i].isdigit()) else 0
            cb = _deb_char_order(b[j]) if (j < nb and not b[j].isdigit()) else 0
            if ca != cb:
                return -1 if ca < cb else 1
            if i < na and not a[i].isdigit():
                i += 1
            if j < nb and not b[j].isdigit():
                j += 1
        # Compare numeric runs by integer value.
        i0 = i
        while i < na and a[i].isdigit():
            i += 1
        j0 = j
        while j < nb and b[j].isdigit():
            j += 1
        va = int(a[i0:i]) if i > i0 else 0
        vb = int(b[j0:j]) if j > j0 else 0
        if va != vb:
            return -1 if va < vb else 1
    return 0


def compare_debian_versions(v1: str, v2: str) -> int:
    """Compare two Debian package versions per Debian Policy §5.6.12 (L6).

    Returns ``-1`` if ``v1 < v2``, ``0`` if equal, ``1`` if ``v1 > v2``.
    """

    def _split(ver: str) -> tuple[int, str, str]:
        epoch = 0
        rest = ver.strip()
        if ":" in rest:
            ep_str, rest = rest.split(":", 1)
            epoch = int(ep_str)
        if "-" in rest:
            upstream, revision = rest.rsplit("-", 1)
        else:
            upstream, revision = rest, ""
        return epoch, upstream, revision

    e1, u1, r1 = _split(v1)
    e2, u2, r2 = _split(v2)
    if e1 != e2:
        return -1 if e1 < e2 else 1
    cmp_u = _compare_deb_part(u1, u2)
    if cmp_u != 0:
        return cmp_u
    return _compare_deb_part(r1, r2)


def _version_satisfies(installed: str, op: str | None, required: str | None) -> bool:
    """Return ``True`` when ``installed`` satisfies ``(op, required)``."""
    if op is None or required is None:
        return True
    cmp = compare_debian_versions(installed, required)
    if op == "=":
        return cmp == 0
    if op == ">=":
        return cmp >= 0
    if op == ">>":
        return cmp > 0
    if op == "<=":
        return cmp <= 0
    if op == "<<":
        return cmp < 0
    return True


_DEP_ATOM_RE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9+.-]+)(?::[a-z0-9-]+)?\s*"
    r"(?:\(\s*(?P<op>>>|>=|<=|<<|=)\s*(?P<ver>[^)\s]+)\s*\))?$"
)


def _parse_dep_field(raw: str) -> list[tuple[DepAtom, ...]]:
    """Parse Debian ``Depends`` / ``Pre-Depends`` into alternative :class:`DepAtom` tuples."""
    groups: list[tuple[DepAtom, ...]] = []
    for clause in raw.split(","):
        alts: list[DepAtom] = []
        for alt in clause.split("|"):
            cleaned = alt.strip()
            match = _DEP_ATOM_RE.match(cleaned)
            if match:
                alts.append(
                    DepAtom(
                        name=match.group("name"),
                        op=match.group("op"),
                        version=match.group("ver"),
                    )
                )
            else:
                name_match = _DEP_NAME_RE.match(cleaned.split(":", 1)[0].split("(", 1)[0].strip())
                if name_match:
                    alts.append(DepAtom(name=name_match.group(0)))
        if alts:
            groups.append(tuple(alts))
    return groups


def parse_packages_index(text: str, *, archive: str) -> list[PackageIndexEntry]:
    """Parse a Debian ``Packages`` index text into :class:`PackageIndexEntry` records."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last_key: str | None = None
    for line in text.splitlines():
        if not line.strip():
            if current:
                stanzas.append(current)
                current = {}
                last_key = None
            continue
        if line[0] in (" ", "\t"):
            if last_key is not None:
                current[last_key] = current[last_key] + "\n" + line.strip()
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            last_key = key.strip()
            current[last_key] = val.strip()
    if current:
        stanzas.append(current)

    entries: list[PackageIndexEntry] = []
    for stanza in stanzas:
        name = stanza.get("Package")
        version = stanza.get("Version")
        arch = stanza.get("Architecture")
        filename = stanza.get("Filename")
        size_raw = stanza.get("Size")
        sha256 = stanza.get("SHA256")
        if not (name and version and arch and filename and size_raw and sha256):
            continue
        deps: list[tuple[DepAtom, ...]] = []
        for field in ("Pre-Depends", "Depends"):
            if field in stanza:
                deps.extend(_parse_dep_field(stanza[field]))
        provides: list[str] = []
        if "Provides" in stanza:
            for item in stanza["Provides"].split(","):
                tok = item.strip().split("(", 1)[0].strip()
                if tok:
                    provides.append(tok)
        entries.append(
            PackageIndexEntry(
                package=LockedPackage(
                    name=name,
                    version=version,
                    arch=arch,
                    archive=archive,
                    filename=filename,
                    size=int(size_raw),
                    sha256=sha256.lower(),
                ),
                depends=tuple(deps),
                provides=tuple(provides),
                essential=stanza.get("Essential", "").lower() == "yes",
                priority=stanza.get("Priority", "").lower(),
            )
        )
    return entries


def resolve_packages_from_indices(
    index_entries: Sequence[PackageIndexEntry],
    requested: Sequence[str],
    *,
    include_essential: bool = True,
    allow_forbidden: bool = False,
) -> tuple[LockedPackage, ...]:
    """Compute a deterministic dependency closure picking highest Debian versions (L6)."""
    by_name: dict[str, PackageIndexEntry] = {}
    providers: dict[str, set[str]] = {}
    for entry in index_entries:
        existing = by_name.get(entry.package.name)
        if (
            existing is None
            or compare_debian_versions(entry.package.version, existing.package.version) > 0
        ):
            by_name[entry.package.name] = entry
        for virtual in entry.provides:
            providers.setdefault(virtual, set()).add(entry.package.name)

    selected: dict[str, PackageIndexEntry] = {}
    queue: list[str] = []
    if include_essential:
        for name, entry in sorted(by_name.items()):
            if entry.essential or entry.priority == "required":
                queue.append(name)
    queue.extend(requested)

    while queue:
        name = queue.pop(0)
        if name in selected:
            continue
        if name in by_name:
            chosen = by_name[name]
        elif providers.get(name):
            chosen = by_name[sorted(providers[name])[0]]
        else:
            raise ImageBuildError(f"Requested or required package not found in indices: {name!r}")
        if not allow_forbidden and chosen.package.name in FORBIDDEN_PACKAGES:
            raise ImageBuildError(
                f"Dependency resolution pulled forbidden package {chosen.package.name!r}"
            )
        selected[chosen.package.name] = chosen
        for alt_group in chosen.depends:
            satisfied = False
            for alt in alt_group:
                if alt.name in selected and _version_satisfies(
                    selected[alt.name].package.version, alt.op, alt.version
                ):
                    satisfied = True
                    break
            if satisfied:
                continue

            picked: str | None = None
            for alt in alt_group:
                cand = by_name.get(alt.name)
                if (
                    cand is not None
                    and (allow_forbidden or alt.name not in FORBIDDEN_PACKAGES)
                    and _version_satisfies(cand.package.version, alt.op, alt.version)
                ):
                    picked = alt.name
                    break
                if alt.name in providers:
                    cands = [
                        c
                        for c in sorted(providers[alt.name])
                        if allow_forbidden or c not in FORBIDDEN_PACKAGES
                    ]
                    if cands and alt.op is None:
                        picked = cands[0]
                        break
            if picked is None:
                desc = " | ".join(
                    f"{a.name} ({a.op} {a.version})" if a.op else a.name for a in alt_group
                )
                raise ImageBuildError(
                    f"Unsatisfied dependency for {chosen.package.name} "
                    f"({chosen.package.version}): {desc}"
                )
            if picked not in selected:
                queue.append(picked)

    return tuple(
        sorted((entry.package for entry in selected.values()), key=lambda p: (p.name, p.arch))
    )


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects to any host outside ``ALLOWED_ARCHIVE_HOSTS`` or non-HTTPS (L2)."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_archive_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_url_opener(url: str) -> bytes:
    # A mirror is the operator's own choice and may be plain HTTP: its files are checked by digest.
    opener = urllib.request.build_opener(_AllowlistedRedirectHandler)
    req = urllib.request.Request(url, headers={"User-Agent": "silvasonic-build-image/1"})
    with opener.open(req, timeout=60) as resp:
        return bytes(resp.read())


class ArchiveFetcher:
    """Verified, host-allowlisted, cache-backed downloader for Debian/RPi archives (R2)."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        offline: bool = False,
        url_opener: Callable[[str], bytes] | None = None,
        gpgv_bin: str = "gpgv",
        debian_mirror: str | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        """Initialize the archive fetcher with cache directory and offline policy.

        ``debian_mirror`` serves only files whose SHA-256 the signed metadata or the lock already
        names; the metadata itself always comes from the archive.
        """
        self._mirror = debian_mirror.rstrip("/") if debian_mirror else None
        self.cache_dir = cache_dir
        self.offline = offline
        self._opener = url_opener if url_opener is not None else _default_url_opener
        self._gpgv_bin = gpgv_bin
        self._log = log
        self.downloads: list[DownloadRecord] = []

    def fetch_bytes(
        self,
        url: str,
        *,
        cache_rel: Path,
        expected_sha256: str | None = None,
    ) -> tuple[bytes, bool]:
        """Return ``(bytes, from_cache)`` for ``url``, enforcing host allow-list and SHA-256."""
        host = validate_archive_url(url)
        cached = self.cache_dir / cache_rel
        # Unhashed mutable metadata (e.g. InRelease) is served from cache ONLY in --offline mode;
        # online mode always re-fetches it so --update-lock and drift checks never freeze on stale
        # indices (M2). Content-addressed files (expected_sha256 != None) reuse verified cache.
        if cached.is_file() and (self.offline or expected_sha256 is not None):
            data = cached.read_bytes()
            if (
                expected_sha256 is None
                or hashlib.sha256(data).hexdigest() == expected_sha256.lower()
            ):
                return data, True
            if self.offline:
                raise ImageBuildError(
                    f"Cached file {cached} failed SHA-256 check in offline mode "
                    f"(expected {expected_sha256})"
                )

        if self.offline:
            raise ImageBuildError(f"Cache miss in --offline mode for {url} ({cached})")

        debian_base = f"{ALLOWED_ARCHIVES['debian'].base_url}/"
        data: bytes | None = None
        if self._mirror and expected_sha256 is not None and url.startswith(debian_base):
            mirror_url = f"{self._mirror}/{url.removeprefix(debian_base)}"
            try:
                candidate = self._opener(mirror_url)
            except OSError as exc:
                self._log(f"mirror: {mirror_url}: {exc}; asking {host}")
            else:
                if hashlib.sha256(candidate).hexdigest() == expected_sha256.lower():
                    data, url = candidate, mirror_url
                    host = urllib.parse.urlparse(mirror_url).hostname or host
                else:
                    self._log(f"mirror: {mirror_url} has other content; asking {host}")
        if data is None:
            data = self._opener(url)
        if expected_sha256 is not None:
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256.lower():
                raise ImageBuildError(
                    f"SHA-256 mismatch for {url}: got {actual}, expected {expected_sha256}"
                )
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(cached.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(cached)

        record = DownloadRecord(host=host, size_bytes=len(data), url=url)
        self.downloads.append(record)
        self._log(f"download: host={record.host} size={record.size_bytes} url={record.url}")
        return data, False

    def fetch_verified_inrelease(
        self,
        archive: str,
        suite: str,
        keyring_path: Path,
    ) -> tuple[str, dict[str, tuple[str, int]]]:
        """Download (or load cached) ``InRelease``, verify with ``gpgv``, and parse SHA256 map."""
        if archive not in ALLOWED_ARCHIVES:
            raise ImageBuildError(f"Unknown archive {archive!r}")
        spec = ALLOWED_ARCHIVES[archive]
        base = spec.suite_base_url(suite)
        url = f"{base}/dists/{suite}/InRelease"
        cache_rel = Path("lists") / archive / suite / "InRelease"
        self.fetch_bytes(url, cache_rel=cache_rel)
        inrelease_path = self.cache_dir / cache_rel
        verified = verify_inrelease_signature(inrelease_path, keyring_path, gpgv_bin=self._gpgv_bin)
        check_inrelease_valid_until(verified, allow_expired=self.offline)
        return verified, parse_inrelease_sha256(verified)

    def fetch_verified_packages_index(
        self,
        archive: str,
        suite: str,
        component: str,
        deb_arch: str,
        sha256_map: dict[str, tuple[str, int]],
    ) -> list[PackageIndexEntry]:
        """Download and verify ``Packages.{xz,gz,}`` against ``sha256_map`` and parse it."""
        spec = ALLOWED_ARCHIVES[archive]
        base = spec.suite_base_url(suite)
        for suffix in (".xz", ".gz", ""):
            rel = f"{component}/binary-{deb_arch}/Packages{suffix}"
            if rel in sha256_map:
                expected_sha, expected_size = sha256_map[rel]
                url = f"{base}/dists/{suite}/{rel}"
                cache_rel = Path("lists") / archive / suite / rel
                raw, _ = self.fetch_bytes(url, cache_rel=cache_rel, expected_sha256=expected_sha)
                if len(raw) != expected_size:
                    raise ImageBuildError(
                        f"Index size mismatch for {url}: got {len(raw)}, expected {expected_size}"
                    )
                if suffix == ".xz":
                    text = lzma.decompress(raw).decode("utf-8", errors="replace")
                elif suffix == ".gz":
                    text = gzip.decompress(raw).decode("utf-8", errors="replace")
                else:
                    text = raw.decode("utf-8", errors="replace")
                return parse_packages_index(text, archive=archive)
        raise ImageBuildError(
            f"No Packages index for {component}/binary-{deb_arch} in {archive}/{suite} InRelease"
        )

    def fetch_package_deb(self, pkg: LockedPackage) -> Path:
        """Download (or reuse cached) ``.deb`` for ``pkg`` with strict SHA-256 check."""
        if pkg.archive not in ALLOWED_ARCHIVES:
            raise ImageBuildError(f"Disallowed archive {pkg.archive!r} for package {pkg.name}")
        spec = ALLOWED_ARCHIVES[pkg.archive]
        rel_filename = pkg.filename.lstrip("/")
        if rel_filename.startswith("pool/updates/") and spec.security_url is not None:
            base = spec.security_url
        else:
            base = spec.base_url
        url = f"{base}/{rel_filename}"
        deb_name = Path(rel_filename).name
        cache_rel = Path("pool") / pkg.sha256[:2] / pkg.sha256 / deb_name
        data, _ = self.fetch_bytes(url, cache_rel=cache_rel, expected_sha256=pkg.sha256)
        if len(data) != pkg.size:
            raise ImageBuildError(
                f"Size mismatch for {pkg.name} ({url}): got {len(data)}, expected {pkg.size}"
            )
        return self.cache_dir / cache_rel

    def fetch_package_debs(self, pkgs: Sequence[LockedPackage]) -> list[Path]:
        """Fetch several ``.deb`` files at once and return their paths in the given order."""
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(self.fetch_package_deb, pkgs))


def resolve_packages_from_archives(
    fetcher: ArchiveFetcher,
    *,
    arch: str,
    requested: Sequence[str],
    keyrings: dict[str, Path],
    archives: Sequence[str] | None = None,
    allow_forbidden: bool = False,
) -> tuple[LockedPackage, ...]:
    """Fetch signed archive indices for ``arch`` and resolve ``requested`` packages."""
    profile = _require_profile(arch)
    target_archives = archives if archives is not None else profile.archives
    all_entries: list[PackageIndexEntry] = []
    for archive_name in target_archives:
        spec = ALLOWED_ARCHIVES[archive_name]
        keyring = keyrings.get(archive_name)
        if keyring is None or not keyring.is_file():
            raise ImageBuildError(
                f"Missing GPG keyring for archive {archive_name!r} ({keyring}); "
                "refusing unsigned archive metadata"
            )
        for suite in spec.suites:
            _, sha_map = fetcher.fetch_verified_inrelease(archive_name, suite, keyring)
            for component in spec.components:
                entries = fetcher.fetch_verified_packages_index(
                    archive_name, suite, component, profile.deb_arch, sha_map
                )
                all_entries.extend(entries)
    return resolve_packages_from_indices(all_entries, requested, allow_forbidden=allow_forbidden)


# ---------------------------------------------------------------------------
# R1 / R6: Overlay trees, watchdog, keyring, cleanup, enablement & static checks
# ---------------------------------------------------------------------------


def apply_overlay_trees(
    root: Path,
    repo_root: Path = PROJECT_ROOT,
    trees: Sequence[Path] = ROOT_OVERLAY_TREES,
) -> list[str]:
    """Overlay each tree in ``trees`` into ``root`` preserving symlinks and permissions."""
    copied: list[str] = []
    for tree in trees:
        src_root = tree if tree.is_absolute() else repo_root / tree
        if not src_root.is_dir():
            raise ImageBuildError(f"Overlay tree does not exist: {src_root}")
        for dirpath, _dirnames, filenames in os.walk(src_root):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(src_root)
            dest_dir = root / rel_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            for fname in sorted(filenames):
                src = cur / fname
                rel = (rel_dir / fname).as_posix()
                if rel == "README.md":
                    continue
                dest = root / rel
                if dest.is_symlink() or dest.exists():
                    dest.unlink()
                if src.is_symlink():
                    dest.symlink_to(os.readlink(src))
                else:
                    shutil.copy2(src, dest)
                    if rel.startswith("etc/sudoers.d/"):
                        dest.chmod(0o440)
                copied.append(rel)
    return copied


def install_wifi_watchdog(root: Path, repo_root: Path = PROJECT_ROOT) -> None:
    """Install the Wi-Fi watchdog script and units into ``root`` (ADR-0044 §5.3)."""
    wd_dir = repo_root / "deploy" / "wifi-watchdog"
    mapping = (
        (
            wd_dir / "silvasonic-wifi-watchdog.py",
            root / "usr/local/sbin/silvasonic-wifi-watchdog.py",
            0o755,
        ),
        (
            wd_dir / "silvasonic-wifi-watchdog.service",
            root / "etc/systemd/system/silvasonic-wifi-watchdog.service",
            0o644,
        ),
        (
            wd_dir / "silvasonic-wifi-watchdog.timer",
            root / "etc/systemd/system/silvasonic-wifi-watchdog.timer",
            0o644,
        ),
    )
    for src, dest, mode in mapping:
        if not src.is_file():
            raise ImageBuildError(f"Missing Wi-Fi watchdog file: {src}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        dest.chmod(mode)


def install_slot_keyring(root: Path, keyring_cert: Path) -> Path:
    """Install the public X.509 slot-bundle signing certificate into ``root`` (ADR-0044 §5.3)."""
    if not keyring_cert.is_file():
        raise ImageBuildError(f"Missing slot keyring certificate: {keyring_cert}")
    text = keyring_cert.read_text(encoding="utf-8")
    if "PRIVATE KEY" in text:
        raise ImageBuildError(
            f"Refusing to install private key into image slot keyring: {keyring_cert}"
        )
    if "-----BEGIN CERTIFICATE-----" not in text or "-----END CERTIFICATE-----" not in text:
        raise ImageBuildError(
            f"Slot keyring {keyring_cert} does not contain a PEM X.509 certificate"
        )
    dest = root / "usr" / "share" / "silvasonic" / "slot-keyring.pem"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    dest.chmod(0o644)
    return dest


def create_masked_units(root: Path) -> None:
    """Create ``/dev/null`` mask symlinks under ``<root>/etc/systemd/system/`` (R6)."""
    sys_dir = root / "etc" / "systemd" / "system"
    sys_dir.mkdir(parents=True, exist_ok=True)
    for unit in MASKED_UNITS:
        link = sys_dir / unit
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to("/dev/null")


def _find_unit_target_in_root(root: Path, unit: str) -> str | None:
    """Locate an unmasked unit file inside ``root`` and return its absolute in-root path."""
    for base in ("etc/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"):
        candidate = root / base / unit
        if candidate.is_symlink() and os.readlink(candidate) == "/dev/null":
            continue
        if candidate.is_file():
            return f"/{base}/{unit}"
    return None


def create_enablement_links(root: Path) -> None:
    """Create static systemd enablement symlinks inside ``root`` (ADR-0044 §5.3)."""
    sys_dir = root / "etc" / "systemd" / "system"
    for unit, wants_dir_name in sorted(REQUIRED_ENABLED_UNITS.items()):
        target = _find_unit_target_in_root(root, unit)
        if target is None:
            raise ImageBuildError(f"Cannot enable {unit}: unit file not found in {root}")
        wants_dir = sys_dir / wants_dir_name
        wants_dir.mkdir(parents=True, exist_ok=True)
        link = wants_dir / unit
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)


def _empty_directory(path: Path, *, mode: int | None = None) -> None:
    """Remove every child of ``path`` while keeping ``path`` itself as an empty directory."""
    if path.is_symlink():
        path.unlink()
    path.mkdir(parents=True, exist_ok=True)
    for child in list(path.iterdir()):
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
    if mode is not None:
        path.chmod(mode)


def create_first_boot_state(
    root: Path,
    entries: Sequence[PersistenceEntry],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Create now what the first boot would create below a writable ``/etc`` and ``/var/lib``.

    Two mechanisms do that on a normal system: ``systemd-tmpfiles`` and ``StateDirectory=``. On
    a read-only root both find their work done and write nothing. Paths that are mounted at boot
    are left out: they belong to the data partition or to memory.
    """
    mounted = [e.target_path for e in entries if e.kind == "bind"]
    excluded = [
        "/dev",
        "/proc",
        "/run",
        "/sys",
        *(m.target for m in VOLATILE_TMPFS_MOUNTS),
        *mounted,
    ]
    runner(
        [
            "systemd-tmpfiles",
            f"--root={root}",
            "--create",
            "--boot",
            *[f"--exclude-prefix={path}" for path in excluded],
        ],
        check=True,
    )

    owners = _parse_passwd_uids(root / "etc" / "passwd")
    for unit in sorted((root / "usr" / "lib" / "systemd" / "system").glob("*.service")):
        settings = dict(
            line.split("=", 1)
            for line in unit.read_text(encoding="utf-8").splitlines()
            if line.startswith(("StateDirectory=", "StateDirectoryMode=", "User=", "DynamicUser="))
        )
        if settings.get("DynamicUser", "no").strip().lower() in {"yes", "true", "1", "on"}:
            continue
        for name in settings.get("StateDirectory", "").split():
            directory = root / "var" / "lib" / name.split(":")[0]
            if "%" in name or directory.exists():
                continue
            if any(f"/var/lib/{name}".startswith(f"{path}/") for path in mounted):
                continue
            directory.mkdir(parents=True)
            directory.chmod(int(settings.get("StateDirectoryMode", "0755"), 8))
            if (user := settings.get("User", "root").strip()) != "root":
                os.chown(directory, *owners[user])


def cleanup_root_after_install(
    root: Path,
    entries: Sequence[PersistenceEntry],
) -> None:
    """Strip installer artefacts, secrets, and runtime leftovers from ``root`` (ADR-0044 §5.3)."""
    # 1. Remove installer state directory and any `previous` link.
    install_state = root / "var" / "lib" / "silvasonic-install"
    if install_state.is_symlink() or install_state.is_file():
        install_state.unlink()
    elif install_state.is_dir():
        shutil.rmtree(install_state)

    prev_link = root / "opt" / "silvasonic" / "previous"
    if prev_link.is_symlink() or prev_link.exists():
        prev_link.unlink()

    # 2. Remove transient /run contents (e.g. silvasonic-install.lock).
    run_dir = root / "run"
    if run_dir.is_dir():
        _empty_directory(run_dir, mode=0o755)

    # 3. Remove any host-specific 10-silvasonic-station.conf drop-ins (standard image has none).
    sys_dir = root / "etc" / "systemd" / "system"
    if sys_dir.is_dir():
        for dropin in sys_dir.glob("*.d/10-silvasonic-station.conf"):
            dropin.unlink()

    # 4. Empty every bind mountpoint (including /etc/silvasonic and /var/lib/silvasonic).
    for entry in entries:
        if entry.kind == "bind":
            _empty_directory(root / entry.target_path.lstrip("/"), mode=entry.mode)

    # 5. Remove build-time SSH host keys so no shared private key ships in the image.
    ssh_dir = root / "etc" / "ssh"
    if ssh_dir.is_dir():
        for key_file in ssh_dir.glob("ssh_host_*"):
            if key_file.is_file() or key_file.is_symlink():
                key_file.unlink()

    # 6. Ensure /etc/resolv.conf points into writable /run (for read-only /etc).
    resolv = root / "etc" / "resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    if resolv.is_symlink() or resolv.exists():
        resolv.unlink()
    resolv.symlink_to("/run/NetworkManager/resolv.conf")

    # 7. Ensure UTC timezone symlink and empty 0444 /etc/machine-id.
    localtime = root / "etc" / "localtime"
    if localtime.is_symlink() or localtime.exists():
        localtime.unlink()
    localtime.symlink_to("/usr/share/zoneinfo/UTC")

    machine_id = root / "etc" / "machine-id"
    if machine_id.is_symlink():
        machine_id.unlink()
    elif machine_id.exists():
        machine_id.chmod(0o644)
    machine_id.write_bytes(b"")
    machine_id.chmod(0o444)
    # The dbus package writes an id of its own while it is installed. Without the link every
    # station of this image would share it, and systemd takes it when /etc/machine-id is empty.
    dbus_id = root / "var" / "lib" / "dbus" / "machine-id"
    if dbus_id.is_symlink() or dbus_id.exists():
        dbus_id.unlink()
        dbus_id.symlink_to("/etc/machine-id")


# ---------------------------------------------------------------------------
# R8: systemd-fstab-generator check
# ---------------------------------------------------------------------------


def _systemd_escape_path(path: str) -> str:
    """Escape an absolute mount path to its systemd ``.mount`` unit base name."""
    stripped = path.strip("/")
    if not stripped:
        return "-"
    out: list[str] = []
    for idx, ch in enumerate(stripped):
        if ch == "/":
            out.append("-")
        elif ch in _SAFE_ESCAPE_CHARS and not (idx == 0 and ch == "."):
            out.append(ch)
        else:
            for byte in ch.encode("utf-8"):
                out.append(f"\\x{byte:02x}")
    return "".join(out)


@dataclasses.dataclass(frozen=True)
class FstabGeneratorResult:
    """Outcome of running ``systemd-fstab-generator`` on an image's ``fstab`` (R8)."""

    generator_available: bool
    generator_path: Path | None
    skipped_reason: str | None
    checked_binds: tuple[str, ...]
    data_mount_checked: bool
    data_skipped_readonly_sys: bool
    violations: tuple[str, ...]


def _find_fstab_generator(override: Path | None = None) -> Path | None:
    if override is not None:
        return override if override.is_file() and os.access(override, os.X_OK) else None
    for candidate in _SYSTEMD_GENERATOR_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _check_static_data_fstab_line(fstab_text: str) -> list[str]:
    """Statically verify the ``PARTLABEL=data`` line options (ADR-0044 §5.2)."""
    violations: list[str] = []
    data_lines = [
        line.split()
        for line in fstab_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and line.split()[1] == "/data"
    ]
    if len(data_lines) != 1:
        return [f"expected exactly 1 /data entry in fstab, found {len(data_lines)}"]
    dev, _mp, fstype, opts_raw, _dump, passno = data_lines[0]
    if dev != "PARTLABEL=data":
        violations.append(f"/data device {dev!r} != 'PARTLABEL=data'")
    if fstype != "ext4":
        violations.append(f"/data fstype {fstype!r} != 'ext4'")
    if passno != "2":
        violations.append(f"/data passno {passno!r} != '2' (fsck before mount required)")
    opts = set(opts_raw.split(","))
    for req in (
        "rw",
        "noatime",
        "nodev",
        "nosuid",
        "nofail",
        "x-systemd.before=local-fs.target",
        "x-systemd.device-timeout=30s",
    ):
        if req not in opts:
            violations.append(f"/data fstab line missing required option {req!r}")
    return violations


def check_fstab_with_generator(
    fstab_path: Path,
    entries: Sequence[PersistenceEntry],
    *,
    generator_path: Path | None = None,
    work_dir: Path | None = None,
    chroot_root: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    log: Callable[[str], None] = print,
) -> FstabGeneratorResult:
    """Run ``systemd-fstab-generator`` on ``fstab_path`` and verify R8/L5 invariants."""
    fstab_text = fstab_path.read_text(encoding="utf-8")
    static_violations = _check_static_data_fstab_line(fstab_text)

    if chroot_root is not None:
        in_root_gen: str | None = None
        for cand in _SYSTEMD_GENERATOR_CANDIDATES:
            cand_in_root = chroot_root / str(cand).lstrip("/")
            if cand_in_root.is_file() and os.access(cand_in_root, os.X_OK):
                in_root_gen = str(cand)
                break
        if in_root_gen is None:
            reason = f"systemd-fstab-generator not found inside root {chroot_root}"
            log(f"fstab-generator: skipped ({reason})")
            return FstabGeneratorResult(
                generator_available=False,
                generator_path=None,
                skipped_reason=reason,
                checked_binds=(),
                data_mount_checked=False,
                data_skipped_readonly_sys=False,
                violations=tuple(static_violations),
            )
        gen = chroot_root / in_root_gen.lstrip("/")
        chroot_work_rel = "/run/silvasonic-fstab-gen"
        base_dir = chroot_root / chroot_work_rel.lstrip("/")
        if base_dir.exists():
            shutil.rmtree(base_dir)
        tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    else:
        gen = _find_fstab_generator(generator_path)
        if gen is None:
            reason = (
                f"systemd-fstab-generator not found at {generator_path}"
                if generator_path is not None
                else "systemd-fstab-generator not found on host"
            )
            log(f"fstab-generator: skipped ({reason})")
            return FstabGeneratorResult(
                generator_available=False,
                generator_path=None,
                skipped_reason=reason,
                checked_binds=(),
                data_mount_checked=False,
                data_skipped_readonly_sys=False,
                violations=tuple(static_violations),
            )
        in_root_gen = None
        chroot_work_rel = ""
        tmp_ctx = None
        if work_dir is None:
            tmp_ctx = tempfile.TemporaryDirectory(dir=fstab_path.parent)
            base_dir = Path(tmp_ctx.name)
        else:
            work_dir.mkdir(parents=True, exist_ok=True)
            base_dir = work_dir

    try:
        normal = base_dir / "normal"
        early = base_dir / "early"
        late = base_dir / "late"
        for d in (normal, early, late):
            d.mkdir(parents=True, exist_ok=True)

        if chroot_root is not None and in_root_gen is not None:
            env = {**os.environ, "SYSTEMD_FSTAB": "/etc/fstab"}
            cmd = [
                "chroot",
                str(chroot_root),
                in_root_gen,
                f"{chroot_work_rel}/normal",
                f"{chroot_work_rel}/early",
                f"{chroot_work_rel}/late",
            ]
        else:
            env = {**os.environ, "SYSTEMD_FSTAB": str(fstab_path)}
            cmd = [str(gen), str(normal), str(early), str(late)]

        proc = runner(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        violations = list(static_violations)
        if proc.returncode != 0:
            violations.append(
                f"systemd-fstab-generator exited {proc.returncode}: {proc.stderr.strip()}"
            )

        wants_dir = normal / "local-fs.target.wants"
        requires_dir = normal / "local-fs.target.requires"

        checked_binds: list[str] = []
        for entry in entries:
            if entry.kind != "bind":
                continue
            unit_name = f"{_systemd_escape_path(entry.target_path)}.mount"
            unit_file = normal / unit_name
            if not unit_file.is_file() and chroot_root is None:
                # On ostree/Fedora Atomic hosts (e.g. /home -> /var/home), the host
                # generator canonicalizes symlinked mountpoints against host /.
                real_target = os.path.realpath(entry.target_path)
                if real_target != entry.target_path:
                    alt_name = f"{_systemd_escape_path(real_target)}.mount"
                    alt_file = normal / alt_name
                    if alt_file.is_file():
                        unit_name = alt_name
                        unit_file = alt_file
            if not unit_file.is_file():
                violations.append(f"generator did not emit {unit_name} for {entry.target_path}")
                continue
            checked_binds.append(entry.target_path)
            if not (wants_dir / unit_name).is_symlink():
                violations.append(f"{unit_name} not in local-fs.target.wants")
            if (requires_dir / unit_name).exists() or (requires_dir / unit_name).is_symlink():
                violations.append(f"{unit_name} must NOT be in local-fs.target.requires")
            text = unit_file.read_text(encoding="utf-8")
            if "Before=local-fs.target" not in text:
                violations.append(f"{unit_name} missing Before=local-fs.target")
            mounts_for = [
                path
                for line in text.splitlines()
                if line.startswith("RequiresMountsFor=")
                for path in line.partition("=")[2].split()
            ]
            if "/data" not in mounts_for:
                violations.append(f"{unit_name} missing RequiresMountsFor=/data")

        data_unit = normal / "data.mount"
        data_mount_checked = False
        data_skipped_ro_sys = False
        if data_unit.is_file():
            data_mount_checked = True
            if not (wants_dir / "data.mount").is_symlink():
                violations.append("data.mount not in local-fs.target.wants")
            if (requires_dir / "data.mount").exists() or (requires_dir / "data.mount").is_symlink():
                violations.append("data.mount must NOT be in local-fs.target.requires")
            data_text = data_unit.read_text(encoding="utf-8")
            if "Before=local-fs.target" not in data_text:
                violations.append("data.mount missing Before=local-fs.target")
        elif "/sys/ is read-only" in proc.stderr:
            # ADR-0044 A-22: systemd-fstab-generator ignores block device lines when
            # /sys is read-only inside a container/sandbox. Record and log it explicitly (L5).
            data_skipped_ro_sys = True
            log(
                "fstab-generator: data.mount skipped (/sys is read-only in container/sandbox; "
                "verified PARTLABEL=data options statically, ADR-0044 A-22)"
            )
        else:
            violations.append(f"generator did not emit data.mount (stderr={proc.stderr.strip()!r})")

        return FstabGeneratorResult(
            generator_available=True,
            generator_path=gen,
            skipped_reason=None,
            checked_binds=tuple(checked_binds),
            data_mount_checked=data_mount_checked,
            data_skipped_readonly_sys=data_skipped_ro_sys,
            violations=tuple(violations),
        )
    finally:
        if chroot_root is not None and base_dir.exists():
            shutil.rmtree(base_dir)
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


# ---------------------------------------------------------------------------
# R6: Static checks on the finished root without booting it
# ---------------------------------------------------------------------------


def _parse_passwd_uids(passwd_path: Path) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    if not passwd_path.is_file():
        return result
    for line in passwd_path.read_text(encoding="utf-8").splitlines():
        parts = line.split(":")
        if len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
            result[parts[0]] = (int(parts[2]), int(parts[3]))
    return result


def _parse_group_gids(group_path: Path) -> dict[str, int]:
    result: dict[str, int] = {}
    if not group_path.is_file():
        return result
    for line in group_path.read_text(encoding="utf-8").splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[2].isdigit():
            result[parts[0]] = int(parts[2])
    return result


def _parse_installed_dpkg_packages(status_path: Path) -> set[str]:
    installed: set[str] = set()
    if not status_path.is_file():
        return installed
    pkg: str | None = None
    is_installed = False
    for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            if pkg and is_installed:
                installed.add(pkg)
            pkg = None
            is_installed = False
        elif line.startswith("Package: "):
            pkg = line.split(": ", 1)[1].strip()
        elif line.startswith("Status: "):
            is_installed = "installed" in line and "deinstall" not in line
    if pkg and is_installed:
        installed.add(pkg)
    return installed


def check_root_static(
    root: Path,
    *,
    arch: str,
    entries: Sequence[PersistenceEntry] | None = None,
    check_fstab_generator: bool = True,
    generator_path: Path | None = None,
    work_dir: Path | None = None,
    chroot_fstab_generator: bool = False,
    log: Callable[[str], None] = print,
) -> list[str]:
    """Run all static root checks without booting (ADR-0044 §5.3, §5.7 Case 1, R6, R8)."""
    _require_profile(arch)
    pers = entries if entries is not None else load_persistence_table()
    findings: list[str] = []

    # 1. Fixed numeric UIDs and GIDs (ADR-0044 §5.3, A-24).
    passwd_uids = _parse_passwd_uids(root / "etc" / "passwd")
    group_gids = _parse_group_gids(root / "etc" / "group")
    for acct in FIXED_ACCOUNTS:
        if acct.uid is not None:
            got = passwd_uids.get(acct.name)
            if got != (acct.uid, acct.gid):
                findings.append(
                    f"fixed user {acct.name} expected {acct.uid}:{acct.gid} "
                    f"in /etc/passwd, got {got}"
                )
        got_gid = group_gids.get(acct.name)
        if got_gid != acct.gid:
            findings.append(
                f"fixed group {acct.name} expected GID {acct.gid} in /etc/group, got {got_gid}"
            )

    # 2. Release tree & fixed `current` link; no installer records or `previous`.
    current_link = root / "opt" / "silvasonic" / "current"
    if not current_link.is_symlink():
        findings.append("/opt/silvasonic/current is not a symlink")
    else:
        target_rel = os.readlink(current_link)
        resolved_release = (current_link.parent / target_rel).resolve()
        if not resolved_release.is_dir():
            findings.append(f"/opt/silvasonic/current target missing: {target_rel}")
    if (root / "opt" / "silvasonic" / "previous").exists() or (
        root / "opt" / "silvasonic" / "previous"
    ).is_symlink():
        findings.append("/opt/silvasonic/previous must not exist in an image")
    if (root / "var" / "lib" / "silvasonic-install").exists() or (
        root / "var" / "lib" / "silvasonic-install"
    ).is_symlink():
        findings.append("/var/lib/silvasonic-install must not exist in an image")
    if (root / "run" / "silvasonic-install.lock").exists():
        findings.append("/run/silvasonic-install.lock must not exist in an image")

    # 3. Every bind target directory exists and is completely empty (no secrets under mountpoints).
    for entry in pers:
        if entry.kind != "bind":
            continue
        mp = root / entry.target_path.lstrip("/")
        if not mp.is_dir() or mp.is_symlink():
            findings.append(f"bind mountpoint {entry.target_path} missing or not a directory")
        else:
            children = sorted(p.name for p in mp.iterdir())
            if children:
                findings.append(
                    f"bind mountpoint {entry.target_path} must be empty in image, found: {children}"
                )

    # 4. No baked-in SSH host keys, empty /etc/machine-id, symlinked /etc/resolv.conf.
    ssh_dir = root / "etc" / "ssh"
    if ssh_dir.is_dir():
        baked_keys = sorted(p.name for p in ssh_dir.glob("ssh_host_*"))
        if baked_keys:
            findings.append(f"baked SSH host keys must not ship in image: {baked_keys}")

    mid = root / "etc" / "machine-id"
    if not mid.is_file() or mid.is_symlink() or mid.read_bytes() != b"":
        findings.append("/etc/machine-id must exist as an empty regular file in the built image")
    dbus_id = root / "var" / "lib" / "dbus" / "machine-id"
    if dbus_id.exists() and not dbus_id.is_symlink():
        findings.append("/var/lib/dbus/machine-id must link to /etc/machine-id, not hold an id")

    resolv = root / "etc" / "resolv.conf"
    if not resolv.is_symlink() or not os.readlink(resolv).startswith("/run/"):
        findings.append("/etc/resolv.conf must symlink into /run/ on a read-only root")

    # 5. Masked units must be symlinks to /dev/null.
    sys_dir = root / "etc" / "systemd" / "system"
    for unit in MASKED_UNITS:
        link = sys_dir / unit
        if not link.is_symlink() or os.readlink(link) != "/dev/null":
            findings.append(f"unit {unit} must be masked to /dev/null")

    # 6. Forbidden units, packages, and files must be absent.
    for unit in FORBIDDEN_UNITS:
        for base in ("etc/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"):
            cand = root / base / unit
            if cand.exists() or cand.is_symlink():
                if cand.is_symlink() and os.readlink(cand) == "/dev/null":
                    continue
                findings.append(f"forbidden unit present: /{base}/{unit}")

    installed_pkgs = _parse_installed_dpkg_packages(root / "var" / "lib" / "dpkg" / "status")
    for pkg in sorted(installed_pkgs & set(FORBIDDEN_PACKAGES)):
        findings.append(f"forbidden package installed: {pkg}")

    for forbidden_path in (
        "etc/cloud",
        "etc/systemd/network/73-usb-net-by-mac.link",
        "usr/bin/podman",
        "usr/bin/cloud-init",
        "etc/crontab",
    ):
        cand = root / forbidden_path
        if cand.exists() or cand.is_symlink():
            findings.append(f"forbidden path present: /{forbidden_path}")

    if sys_dir.is_dir():
        stale_dropins = sorted(
            str(p.relative_to(root)) for p in sys_dir.glob("*.d/10-silvasonic-station.conf")
        )
        for rel in stale_dropins:
            findings.append(f"unexpected host-override drop-in in standard image: /{rel}")

    # 7. Required enablement links must exist, resolve to unmasked units, and use active targets.
    for unit, wants_dir_name in sorted(REQUIRED_ENABLED_UNITS.items()):
        if wants_dir_name in _PASSIVE_SYSTEMD_WANTS:
            findings.append(
                f"unit {unit} enabled under passive target {wants_dir_name} (would never start)"
            )
        link = sys_dir / wants_dir_name / unit
        if not link.is_symlink():
            findings.append(f"missing enablement link /etc/systemd/system/{wants_dir_name}/{unit}")
            continue
        target = os.readlink(link)
        target_in_root = root / target.lstrip("/")
        if not target_in_root.is_file() or (
            target_in_root.is_symlink() and os.readlink(target_in_root) == "/dev/null"
        ):
            findings.append(f"broken enablement link for {unit} -> {target}")

    # 7b. Helper scripts installed in /usr/local/sbin must be executable (L3, AB3b R2).
    for helper_rel in _REQUIRED_EXECUTABLE_HELPERS:
        helper_path = root / helper_rel
        if not helper_path.is_file():
            findings.append(f"missing helper script /{helper_rel}")
        elif (helper_path.stat().st_mode & 0o111) != 0o111:
            findings.append(f"helper script /{helper_rel} is not executable")

    # 7c. Slot switcher, hardware & update library, units, and links (AB3b R2, hw1 R8, up2 R10).
    for lib_rel in (
        *_REQUIRED_SLOT_LIB_FILES,
        *_REQUIRED_HARDWARE_LIB_FILES,
        *_REQUIRED_UPDATE_LIB_FILES,
    ):
        if not (root / lib_rel).is_file():
            findings.append(f"missing slot/hardware/update library file /{lib_rel}")

    for unit in (*REQUIRED_SLOT_UNITS, *REQUIRED_HARDWARE_UNITS, *REQUIRED_UPDATE_UNITS):
        if _find_unit_target_in_root(root, unit) is None:
            findings.append(f"missing or masked slot/hardware/update unit {unit}")

    # 7d. Static privilege-separation & Recorder-safety checks for pull-update units (up2 R10).
    for upd_unit in REQUIRED_UPDATE_UNITS:
        target_rel = _find_unit_target_in_root(root, upd_unit)
        if target_rel is None:
            continue
        unit_text = (root / target_rel.lstrip("/")).read_text(encoding="utf-8", errors="replace")
        for raw_line in unit_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")) or "=" not in line:
                continue
            key, val = (p.strip() for p in line.split("=", 1))
            if key == "Before" and any(
                tok.startswith(("silvasonic-recorder@", "silvasonic-capture.slice"))
                for tok in val.split()
            ):
                findings.append(f"update unit {upd_unit} orders Before={val} (forbidden)")
            elif key == "FailureAction" and val.lower() not in ("", "none"):
                findings.append(f"update unit {upd_unit} must not set FailureAction={val}")
            elif key == "Requires" and val:
                findings.append(f"update unit {upd_unit} must not set Requires={val}")
        if upd_unit == "silvasonic-update-fetch.service" and (
            "User=silvasonic-update-fetch" not in unit_text
        ):
            findings.append(f"update unit {upd_unit} must run as User=silvasonic-update-fetch")
        if upd_unit == "silvasonic-update-apply.service" and "PrivateNetwork=yes" not in unit_text:
            findings.append(f"update unit {upd_unit} must set PrivateNetwork=yes")

    # 7e. Boot-time tmpfiles.d creator for every /data ReadWritePaths= of shipped units (up2 H1).
    tmpfiles_entries: dict[str, tuple[str, str, str]] = {}
    for tf_dir in (root / "etc" / "tmpfiles.d", root / "usr" / "lib" / "tmpfiles.d"):
        if not tf_dir.is_dir():
            continue
        for conf in sorted(tf_dir.glob("*.conf")):
            for raw_line in conf.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parts = stripped.split()
                if len(parts) >= 5 and parts[0] in ("d", "D"):
                    tmpfiles_entries[parts[1]] = (
                        parts[2].lstrip(":"),
                        parts[3].lstrip(":"),
                        parts[4].lstrip(":"),
                    )
    spool_entry = tmpfiles_entries.get("/data/update-spool")
    if spool_entry is None:
        findings.append(
            "missing tmpfiles.d entry creating /data/update-spool for silvasonic-update-fetch"
        )
    elif spool_entry != ("0750", "silvasonic-update-fetch", "silvasonic-update-fetch"):
        findings.append(
            "tmpfiles.d entry for /data/update-spool must be "
            f"0750 silvasonic-update-fetch:silvasonic-update-fetch, got {spool_entry}"
        )

    resolved_root = root.resolve()
    all_slot_enabled = {
        **REQUIRED_SLOT_ENABLED_UNITS,
        **REQUIRED_HARDWARE_ENABLED_UNITS,
        **REQUIRED_UPDATE_ENABLED_UNITS,
    }
    for unit, wants_dir_name in sorted(all_slot_enabled.items()):
        link = sys_dir / wants_dir_name / unit
        if not link.is_symlink():
            findings.append(
                f"missing slot switcher enablement link /etc/systemd/system/{wants_dir_name}/{unit}"
            )
            continue
        raw_target = os.readlink(link)
        if raw_target == "/dev/null":
            findings.append(f"slot switcher enablement link for {unit} is masked")
            continue
        if raw_target.startswith("/"):
            target_in_root = root / raw_target.lstrip("/")
        else:
            target_in_root = Path(os.path.normpath(str(link.parent / raw_target)))
        if (
            not target_in_root.resolve().is_relative_to(resolved_root)
            or not target_in_root.is_file()
        ):
            findings.append(f"broken slot switcher enablement link for {unit} -> {raw_target}")

    # 8. fstab and mount drop-ins present and valid.
    fstab_path = root / "etc" / "fstab"
    if not fstab_path.is_file():
        findings.append("missing /etc/fstab")
    else:
        if check_fstab_generator:
            gen_res = check_fstab_with_generator(
                fstab_path,
                pers,
                generator_path=generator_path,
                work_dir=work_dir,
                chroot_root=root if chroot_fstab_generator else None,
                log=log,
            )
            findings.extend(gen_res.violations)
        else:
            findings.extend(_check_static_data_fstab_line(fstab_path.read_text(encoding="utf-8")))

    for rel_dropin in sorted(render_mount_dropins(pers)):
        if not (root / rel_dropin).is_file():
            findings.append(f"missing derived mount drop-in /{rel_dropin}")

    return findings


# ---------------------------------------------------------------------------
# R7: Image size checks and manifest
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ImageSizeReport:
    """Measured image sizes against partition and A-3 limits (R7)."""

    boot_bytes: int
    root_bytes: int
    boot_limit_bytes: int = BOOT_PARTITION_BYTES
    root_limit_bytes: int = ROOT_SIZE_LIMIT_BYTES
    root_partition_bytes: int = ROOT_PARTITION_BYTES


def validate_image_sizes(
    boot_bytes: int,
    root_bytes: int,
    *,
    log: Callable[[str], None] = print,
) -> ImageSizeReport:
    """Print both image sizes and enforce 512 MiB boot and 6 GiB A-3 root limits (R7)."""
    log(
        f"image size: boot.img = {boot_bytes / MIB:.1f} MiB ({boot_bytes} bytes) "
        f"/ limit {BOOT_PARTITION_BYTES / MIB:.1f} MiB"
    )
    log(
        f"image size: root.img = {root_bytes / GIB:.2f} GiB ({root_bytes} bytes) "
        f"/ A-3 limit {ROOT_SIZE_LIMIT_BYTES / GIB:.2f} GiB "
        f"(partition {ROOT_PARTITION_BYTES / GIB:.2f} GiB)"
    )

    errors: list[str] = []
    if boot_bytes <= 0:
        errors.append("boot.img is empty")
    elif boot_bytes > BOOT_PARTITION_BYTES:
        errors.append(f"boot.img ({boot_bytes / MIB:.1f} MiB) exceeds 512 MiB boot partition limit")
    if root_bytes <= 0:
        errors.append("root.img is empty")
    elif root_bytes > ROOT_SIZE_LIMIT_BYTES:
        errors.append(
            f"root.img ({root_bytes / GIB:.2f} GiB) exceeds 6.00 GiB A-3 limit "
            f"(partition is 12.00 GiB)"
        )
    if errors:
        raise ImageBuildError("; ".join(errors))
    return ImageSizeReport(boot_bytes=boot_bytes, root_bytes=root_bytes)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_image_manifest(
    output_dir: Path,
    *,
    arch: str,
    release_id: str,
    boot_img: Path,
    root_img: Path,
    lock_path: Path,
    package_count: int,
    built_at: str | None = None,
) -> Path:
    """Write ``image-manifest.json`` alongside ``boot.img`` and ``root.img`` (R1)."""
    profile = _require_profile(arch)
    timestamp = built_at or dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "schema_version": 1,
        "arch": profile.arch,
        "platform": profile.platform,
        "release_id": release_id,
        "built_at": timestamp,
        "package_count": package_count,
        "packages_lock_sha256": _sha256_file(lock_path) if lock_path.is_file() else None,
        "boot": {
            "filename": boot_img.name,
            "filesystem": "vfat",
            "partition_bytes": BOOT_PARTITION_BYTES,
            "size_bytes": boot_img.stat().st_size,
            "sha256": _sha256_file(boot_img),
        },
        "root": {
            "filename": root_img.name,
            "filesystem": "ext4",
            "partition_bytes": ROOT_PARTITION_BYTES,
            "a3_limit_bytes": ROOT_SIZE_LIMIT_BYTES,
            "size_bytes": root_img.stat().st_size,
            "sha256": _sha256_file(root_img),
        },
    }
    manifest_path = output_dir / "image-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest_path


# ---------------------------------------------------------------------------
# Filesystem image creation (no host root, no loop mounts)
# ---------------------------------------------------------------------------


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(directory):
        for fname in filenames:
            path = Path(dirpath) / fname
            if not path.is_symlink():
                total += path.stat().st_size
    return total


def _align_up(value: int, alignment: int) -> int:
    return ((value + alignment - 1) // alignment) * alignment


def build_fat32_image(boot_dir: Path, output_path: Path) -> Path:
    """Pack ``boot_dir`` into a FAT32 ``boot.img`` without root using ``mkfs.vfat`` + ``mcopy``."""
    content_bytes = _dir_size_bytes(boot_dir)
    # FAT32 needs >= 65525 clusters (~33 MiB minimum); allocate compactly with 32 MiB headroom.
    img_bytes = min(
        BOOT_PARTITION_BYTES, _align_up(max(64 * MIB, content_bytes + 32 * MIB), 4 * MIB)
    )
    if output_path.exists():
        output_path.unlink()
    with output_path.open("wb") as fh:
        fh.truncate(img_bytes)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "BOOT", str(output_path)], check=True)
    for item in sorted(boot_dir.iterdir()):
        subprocess.run(["mcopy", "-i", str(output_path), "-s", str(item), "::/"], check=True)
    return output_path


def build_ext4_image(
    root_dir: Path,
    output_path: Path,
    *,
    boot_bytes: int | None = None,
    log: Callable[[str], None] = print,
) -> Path:
    """Pack ``root_dir`` into an ext4 ``root.img`` without root using ``mke2fs -d``."""
    content_bytes = _dir_size_bytes(root_dir)
    # 20% metadata/inode headroom + 64 MiB, aligned to 4 MiB.
    img_bytes = _align_up(max(256 * MIB, int(content_bytes * 1.2) + 64 * MIB), 4 * MIB)
    if img_bytes > ROOT_SIZE_LIMIT_BYTES:
        # Always print both sizes before failing above A-3 (R7, L1).
        if boot_bytes is not None:
            validate_image_sizes(boot_bytes, img_bytes, log=log)
        else:
            log(
                f"image size: root.img (estimated) = {img_bytes / GIB:.2f} GiB ({img_bytes} bytes) "
                f"/ A-3 limit {ROOT_SIZE_LIMIT_BYTES / GIB:.2f} GiB "
                f"(partition {ROOT_PARTITION_BYTES / GIB:.2f} GiB)"
            )
            raise ImageBuildError(
                f"Estimated root.img size ({img_bytes / GIB:.2f} GiB) exceeds 6.00 GiB A-3 limit"
            )
    if output_path.exists():
        output_path.unlink()
    with output_path.open("wb") as fh:
        fh.truncate(img_bytes)
    subprocess.run(
        [
            "mke2fs",
            "-t",
            "ext4",
            "-d",
            str(root_dir),
            "-L",
            "root",
            "-m",
            "0",
            "-F",
            str(output_path),
        ],
        check=True,
    )
    return output_path


# ---------------------------------------------------------------------------
# Rootless container orchestration (R1, H2, M3)
# ---------------------------------------------------------------------------


def verify_builder_tools(tools: Sequence[str] = BUILDER_REQUIRED_TOOLS) -> None:
    """Ensure every external tool required inside the builder container is on PATH (H2)."""
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise ImageBuildError(
            "Builder container is missing required tools: "
            f"{', '.join(missing)} (re-import {BUILDER_IMAGE_TAG} from locked Debian 13 .deb files)"
        )


def _extract_deb_data_tar_bytes(deb_path: Path) -> tuple[str, bytes]:
    """Read a POSIX ``ar`` ``.deb`` archive and return ``(member_name, data_tar_bytes)``."""
    raw = deb_path.read_bytes()
    if not raw.startswith(b"!<arch>\n"):
        raise ImageBuildError(f"Not a valid .deb (ar) archive: {deb_path}")
    pos = 8
    while pos + 60 <= len(raw):
        header = raw[pos : pos + 60]
        pos += 60
        if header[58:60] != b"`\n":
            raise ImageBuildError(f"Corrupt ar header in {deb_path} at offset {pos - 60}")
        name = header[0:16].decode("ascii", errors="replace").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip())
        payload = raw[pos : pos + size]
        pos += size + (size % 2)
        if name.startswith("data.tar"):
            return name, payload
    raise ImageBuildError(f"No data.tar.* member found in {deb_path}")


def _open_deb_data_tar(name: str, payload: bytes) -> tarfile.TarFile:
    """Open a ``data.tar.{xz,gz,zst,}`` payload as a readable ``TarFile``."""
    if name.endswith(".xz"):
        raw_tar = lzma.decompress(payload)
        return tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:")
    if name.endswith(".gz"):
        raw_tar = gzip.decompress(payload)
        return tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:")
    if name.endswith(".zst"):
        if shutil.which("zstd") is None:
            raise ImageBuildError("zstd is required to unpack data.tar.zst builder .deb files")
        proc = subprocess.run(["zstd", "-dc"], input=payload, capture_output=True, check=True)
        return tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:")
    return tarfile.open(fileobj=io.BytesIO(payload), mode="r:")


def build_builder_tar_from_debs(
    deb_paths: Sequence[Path],
    output_tar: Path,
    *,
    arch: str,
) -> Path:
    """Assemble a rootfs tarball from locked Debian 13 ``.deb`` files for ``podman import`` (M1)."""
    _require_profile(arch)
    output_tar.parent.mkdir(parents=True, exist_ok=True)
    seen_paths: set[str] = set()

    def _add_symlink(out_tf: tarfile.TarFile, name: str, linkname: str) -> None:
        if name in seen_paths:
            return
        seen_paths.add(name)
        info = tarfile.TarInfo(name=name)
        info.type = tarfile.SYMTYPE
        info.linkname = linkname
        info.mode = 0o777
        out_tf.addfile(info)

    def _add_file(out_tf: tarfile.TarFile, name: str, content: bytes, mode: int = 0o644) -> None:
        if name in seen_paths:
            return
        seen_paths.add(name)
        info = tarfile.TarInfo(name=name)
        info.size = len(content)
        info.mode = mode
        out_tf.addfile(info, io.BytesIO(content))

    with tarfile.open(output_tar, mode="w:") as out_tf:
        for usr_sub in ("bin", "sbin", "lib"):
            _add_symlink(out_tf, usr_sub, f"usr/{usr_sub}")
        if arch == "amd64":
            _add_symlink(out_tf, "lib64", "usr/lib64")
        _add_file(out_tf, "etc/passwd", _DEBIAN_STATIC_PASSWD.encode("utf-8"))
        _add_file(out_tf, "etc/group", _DEBIAN_STATIC_GROUP.encode("utf-8"))

        for deb in deb_paths:
            member_name, payload = _extract_deb_data_tar_bytes(deb)
            with _open_deb_data_tar(member_name, payload) as src_tf:
                for member in src_tf.getmembers():
                    clean = member.name.removeprefix("./").rstrip("/")
                    if clean in {"", ".", "bin", "sbin", "lib", "lib64"}:
                        continue
                    if clean in seen_paths:
                        if member.isdir():
                            continue
                        raise ImageBuildError(f"{deb.name} brings {clean}, which is there already")
                    seen_paths.add(clean)
                    copy_info = tarfile.TarInfo(name=clean)
                    copy_info.type = member.type
                    copy_info.mode = member.mode
                    copy_info.size = member.size if member.isfile() else 0
                    copy_info.linkname = (
                        member.linkname.removeprefix("./") if member.islnk() else member.linkname
                    )
                    copy_info.uid = 0
                    copy_info.gid = 0
                    if member.isfile():
                        fh = src_tf.extractfile(member)
                        out_tf.addfile(copy_info, fh)
                    else:
                        out_tf.addfile(copy_info)
    return output_tar


def ensure_builder_image(
    runtime: str,
    *,
    builder_deb_paths: Sequence[Path],
    arch: str,
    work_dir: Path,
    image_tag: str = BUILDER_IMAGE_TAG,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """Import the builder image from locked Debian 13 ``.deb`` files (M1) and return its tag.

    The tag carries a digest of the packages and of the code that unpacks them, so an image of
    another lock is never reused.
    """
    digest = hashlib.sha256(inspect.getsource(build_builder_tar_from_debs).encode())
    for deb in sorted(builder_deb_paths, key=lambda p: p.name):
        with deb.open("rb") as fh:
            digest.update(hashlib.file_digest(fh, "sha256").digest())
    image_tag = f"{image_tag}-{digest.hexdigest()[:12]}"
    check = runner(
        [runtime, "image", "exists", image_tag],
        capture_output=True,
        check=False,
    )
    if check.returncode == 0:
        return image_tag
    if not builder_deb_paths:
        raise ImageBuildError(
            f"Builder image {image_tag} not present locally "
            "and no locked builder .deb files provided"
        )
    work_dir.mkdir(parents=True, exist_ok=True)
    tar_path = build_builder_tar_from_debs(builder_deb_paths, work_dir / "builder.tar", arch=arch)
    try:
        runner([runtime, "import", str(tar_path), image_tag], check=True)
    finally:
        if tar_path.exists():
            tar_path.unlink()
    return image_tag


def detect_container_runtime(preferred: str = "auto") -> str:
    """Return ``podman`` or ``docker`` for rootless image builds."""
    if preferred in {"podman", "docker"}:
        if shutil.which(preferred) is None:
            raise ImageBuildError(f"Requested container runtime {preferred!r} not found on PATH")
        return preferred
    for candidate in ("podman", "docker"):
        if shutil.which(candidate) is not None:
            return candidate
    raise ImageBuildError("Neither podman nor docker found on PATH for rootless image build")


def build_container_command(
    *,
    runtime: str,
    repo_root: Path,
    bundle_path: Path,
    output_dir: Path,
    cache_dir: Path,
    arch: str,
    slot_keyring: Path | None = None,
    extra_args: Sequence[str] = (),
    image_tag: str = BUILDER_IMAGE_TAG,
) -> list[str]:
    """Build the rootless container command running offline root assembly inside Debian 13."""
    _require_profile(arch)
    cmd = [
        runtime,
        "run",
        "--rm",
        "--network=none",
        "--user=0:0",
        "-v",
        f"{repo_root.resolve()}:/work/repo:ro,z",
        "-v",
        f"{bundle_path.resolve()}:/work/bundle.tar.zst:ro,z",
        "-v",
        f"{cache_dir.resolve()}:/work/cache:ro,z",
        "-v",
        f"{output_dir.resolve()}:/work/out:rw,z",
    ]
    if slot_keyring is not None and slot_keyring.is_file():
        cmd.extend(["-v", f"{slot_keyring.resolve()}:/work/slot-keyring.pem:ro,z"])
    cmd.extend(
        [
            image_tag,
            "python3",
            "/work/repo/scripts/build_image.py",
            "--in-container",
            "--arch",
            arch,
            "--bundle",
            "/work/bundle.tar.zst",
            "--cache-dir",
            "/work/cache",
            "--output-dir",
            "/work/out",
        ]
    )
    if slot_keyring is not None and slot_keyring.is_file():
        cmd.extend(["--slot-keyring", "/work/slot-keyring.pem"])
    cmd.extend(extra_args)
    return cmd


def bootstrap_root_from_debs(
    root: Path,
    deb_paths: Sequence[Path],
    *,
    repo_root: Path = PROJECT_ROOT,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Bootstrap an empty Debian 13 root from locked ``.deb`` files offline (H2, L1)."""
    # 1. Debian 13 usrmerge symlinks so /bin/sh and /lib resolve consistently before unpack.
    for usr_sub in ("bin", "sbin", "lib"):
        (root / "usr" / usr_sub).mkdir(parents=True, exist_ok=True)
        link = root / usr_sub
        if not link.exists() and not link.is_symlink():
            link.symlink_to(f"usr/{usr_sub}")

    # 2. Stage A: extract .deb payloads first via dpkg-deb -x so /bin/sh, libc, and
    #    base-passwd's master files exist before sysusers or dpkg preinst scripts run (H2d, L1).
    for deb in deb_paths:
        runner(["dpkg-deb", "-x", str(deb), str(root)], check=True)

    # 3. Seed Debian static passwd/group (adm:4, sudo:27, audio:29, etc.) from base-passwd's
    #    master files when present (falling back to the static Debian table), THEN run
    #    systemd-sysusers BEFORE dpkg --unpack so fixed UIDs/GIDs win and m-lines join static
    #    groups instead of allocating dynamic 999/998/997 GIDs (A-24, H2c, L1).
    (root / "etc" / "sysusers.d").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        repo_root
        / "deploy"
        / "image"
        / "rootfs"
        / "etc"
        / "sysusers.d"
        / "00-silvasonic-image.conf",
        root / "etc" / "sysusers.d" / "00-silvasonic-image.conf",
    )
    shutil.copy2(
        repo_root / "deploy" / "native" / "sysusers" / "silvasonic.conf",
        root / "etc" / "sysusers.d" / "silvasonic.conf",
    )
    passwd_master = root / "usr" / "share" / "base-passwd" / "passwd.master"
    group_master = root / "usr" / "share" / "base-passwd" / "group.master"
    if passwd_master.is_file() and group_master.is_file():
        shutil.copy2(passwd_master, root / "etc" / "passwd")
        shutil.copy2(group_master, root / "etc" / "group")
    else:
        (root / "etc" / "passwd").write_text(_DEBIAN_STATIC_PASSWD, encoding="utf-8")
        (root / "etc" / "group").write_text(_DEBIAN_STATIC_GROUP, encoding="utf-8")
    runner(["systemd-sysusers", f"--root={root}"], check=True)

    # 4. Initialize dpkg admindir and prevent maintainer scripts from starting daemons.
    (root / "var" / "lib" / "dpkg" / "updates").mkdir(parents=True, exist_ok=True)
    (root / "var" / "lib" / "dpkg" / "info").mkdir(parents=True, exist_ok=True)
    (root / "var" / "lib" / "dpkg" / "triggers").mkdir(parents=True, exist_ok=True)
    (root / "var" / "lib" / "dpkg" / "status").touch()

    policy_rc = root / "usr" / "sbin" / "policy-rc.d"
    policy_rc.parent.mkdir(parents=True, exist_ok=True)
    policy_rc.write_text("#!/bin/sh\nexit 101\n", encoding="utf-8")
    policy_rc.chmod(0o755)
    # Without /proc `ischroot` cannot tell, and raspi-firmware's scripts then demand a mounted
    # /boot/firmware. This is a chroot: say so for as long as maintainer scripts run.
    ischroot = root / "usr" / "local" / "sbin" / "ischroot"
    ischroot.parent.mkdir(parents=True, exist_ok=True)
    ischroot.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ischroot.chmod(0o755)
    dpkg_env = {
        **os.environ,
        "DEBIAN_FRONTEND": "noninteractive",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }
    try:
        runner(
            [
                "dpkg",
                f"--root={root}",
                f"--admindir={root / 'var' / 'lib' / 'dpkg'}",
                "--force-depends",
                "--unpack",
                *[str(deb) for deb in deb_paths],
            ],
            env=dpkg_env,
            check=True,
        )
        runner(
            ["chroot", str(root), "dpkg", "--configure", "-a"],
            env=dpkg_env,
            check=True,
        )
        if (root / "sbin" / "ldconfig").is_file() or (root / "usr" / "sbin" / "ldconfig").is_file():
            runner(["chroot", str(root), "ldconfig"], check=True)
        if (root / "usr" / "bin" / "systemd-hwdb").is_file():
            runner(["chroot", str(root), "systemd-hwdb", "update"], check=True)
    finally:
        policy_rc.unlink(missing_ok=True)
        ischroot.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# In-container assembly from verified local cache (runs with --network=none)
# ---------------------------------------------------------------------------


def _extract_release_installer(bundle_path: Path, staging_dir: Path) -> tuple[Path, str]:
    """Extract ``install.py``, ``recorder_check.py``, and ``release_id`` from ``bundle_path``."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "tar",
            "--zstd",
            "-xf",
            str(bundle_path),
            "-C",
            str(staging_dir),
            "manifest.json",
            "deploy/native",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ImageBuildError(
            f"Failed to extract installer from {bundle_path}: {proc.stderr.strip()}"
        )
    manifest = json.loads((staging_dir / "manifest.json").read_text(encoding="utf-8"))
    release_id = str(manifest.get("release_id") or manifest.get("version") or "unknown")
    install_py = staging_dir / "deploy" / "native" / "install.py"
    if not install_py.is_file():
        raise ImageBuildError(f"Bundle {bundle_path} missing deploy/native/install.py")
    return install_py, release_id


def _create_install_shims(shim_dir: Path, root: Path) -> None:
    """Create minimal host-tool shims for ``install.py --root`` without running systemd.

    ``runuser`` runs the station's programs inside ``root``: with its accounts and its libraries,
    which the builder does not have, so the installer's checks speak about the image itself.
    """
    shim_dir.mkdir(parents=True, exist_ok=True)
    systemctl = shim_dir / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\nif [ "${1:-}" = "is-active" ]; then echo "inactive"; exit 3; fi\nexit 0\n',
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    for name in ("udevadm", "systemd-tmpfiles", "systemd-sysusers"):
        script = shim_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    runuser = shim_dir / "runuser"
    runuser.write_text(
        f"""#!{sys.executable} -I
import os, sys
ROOT = {str(root)!r}
flag, user, dashes, *command = sys.argv[1:]
if flag != "-u" or dashes != "--" or not command:
    sys.exit(f"runuser shim: unexpected call {{sys.argv[1:]}}")
command = [arg.replace(ROOT + "/", "/") for arg in command]
os.execvp("chroot", ["chroot", f"--userspec={{user}}", ROOT, *command])
""",
        encoding="utf-8",
    )
    runuser.chmod(0o755)


def _assemble_in_container(args: argparse.Namespace) -> int:
    """Assemble ``boot.img``, ``root.img``, and manifest inside the offline Debian 13 container."""
    verify_builder_tools()
    arch: str = args.arch
    _require_profile(arch)
    repo_root = Path("/work/repo")
    lock_path = repo_root / "deploy" / "image" / "packages.lock"
    persistence_path = repo_root / "deploy" / "image" / "persistence.tsv"
    config_src = repo_root / "deploy" / "image" / "boot" / "config.txt"
    bundle_path = Path(args.bundle)
    cache_dir = Path(args.cache_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    lock_data = load_package_lock(lock_path)
    arch_lock = lock_data.get("architectures", {}).get(arch, {})
    locked_pkgs = [LockedPackage.from_dict(p) for p in arch_lock.get("packages", [])]
    if not locked_pkgs:
        raise ImageBuildError(
            f"No locked packages for {arch} in {lock_path}; run with --update-lock first"
        )

    fetcher = ArchiveFetcher(cache_dir, offline=True)
    deb_paths = [fetcher.fetch_package_deb(pkg) for pkg in locked_pkgs]
    entries = load_persistence_table(persistence_path)

    with tempfile.TemporaryDirectory(dir=output_dir) as work_str:
        work = Path(work_str)
        root = work / "root"
        boot_dir = work / "boot"
        root.mkdir()

        # 1 & 2. Bootstrap fixed sysusers and locked .deb packages offline (H2).
        bootstrap_root_from_debs(root, deb_paths, repo_root=repo_root)

        # 3. Install release bundle through `install.py --root` into the root. The installer
        #    names owners from the accounts of the system it runs on, so this throwaway
        #    container takes the image's.
        for accounts in ("passwd", "group"):
            shutil.copyfile(root / "etc" / accounts, Path("/etc") / accounts)
        install_py, release_id = _extract_release_installer(bundle_path, work / "installer")
        shim_dir = work / "shims"
        _create_install_shims(shim_dir, root)
        seed_root_mountpoints(root, entries, apply_chown=True)
        # Temporary build-only placeholder for pre-P4 install.py preflight; removed by cleanup.
        temp_gw = root / "etc" / "silvasonic" / "gateway.env"
        temp_gw.parent.mkdir(parents=True, exist_ok=True)
        temp_gw.write_text(
            "SILVASONIC_GATEWAY_USER=build-placeholder\n"
            "SILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa\n",
            encoding="utf-8",
        )
        temp_gw.chmod(0o600)

        install_env = {
            **os.environ,
            "PATH": f"{shim_dir}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
        subprocess.run(
            [
                "python3",
                "-I",
                str(install_py),
                "--root",
                str(root),
                "install",
                "--skip-models",
                "--no-start-target",
                str(bundle_path),
            ],
            env=install_env,
            check=True,
        )

        # 4. Apply overlay trees (deploy/image/rootfs + AB2's deploy/slot), watchdog, keyring.
        apply_overlay_trees(root, repo_root, trees=ROOT_OVERLAY_TREES)
        install_wifi_watchdog(root, repo_root)
        if Path(args.slot_keyring).is_file():
            install_slot_keyring(root, Path(args.slot_keyring))

        # 5. Write derived fstab, mount drop-ins, masks, enablement links, and run cleanup.
        (root / "etc" / "fstab").write_text(render_fstab(entries), encoding="utf-8")
        for rel_dropin, content in render_mount_dropins(entries).items():
            dest = root / rel_dropin
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        create_masked_units(root)
        create_enablement_links(root)
        create_first_boot_state(root, entries)
        cleanup_root_after_install(root, entries)

        # 6. Run static checks on the finished root (running the root's own fstab generator
        #    via `chroot <root>` against the locked root's own libraries, L5).
        findings = check_root_static(
            root,
            arch=arch,
            entries=entries,
            check_fstab_generator=True,
            chroot_fstab_generator=True,
        )
        if findings:
            raise ImageBuildError(
                "Static root verification failed:\n  - " + "\n  - ".join(findings)
            )

        # 7. Stage and validate boot tree (including kernel, initramfs, and Pi 5 DTB/overlays).
        stage_boot_tree(boot_dir, arch=arch, config_src=config_src, root=root)
        boot_findings = validate_boot_tree(boot_dir, arch=arch, require_payload=True)
        if boot_findings:
            raise ImageBuildError(
                "Boot tree verification failed:\n  - " + "\n  - ".join(boot_findings)
            )

        # 8. Build boot.img (FAT32), root.img (ext4), check & print sizes, write manifest.
        boot_img = build_fat32_image(boot_dir, output_dir / "boot.img")
        root_img = build_ext4_image(
            root, output_dir / "root.img", boot_bytes=boot_img.stat().st_size
        )
        validate_image_sizes(boot_img.stat().st_size, root_img.stat().st_size)
        write_image_manifest(
            output_dir,
            arch=arch,
            release_id=release_id,
            boot_img=boot_img,
            root_img=root_img,
            lock_path=lock_path,
            package_count=len(locked_pkgs),
        )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _default_host_arch() -> str:
    return MACHINE_TO_ARCH.get(platform.machine().lower(), "amd64")


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/build_image.py``."""
    parser = argparse.ArgumentParser(
        description="Build immutable Silvasonic A/B slot images (boot.img, root.img, manifest)."
    )
    parser.add_argument(
        "--arch",
        choices=sorted(ARCH_PROFILES),
        default=_default_host_arch(),
        help="Target architecture: arm64 (Pi 5) or amd64 (Station VM).",
    )
    parser.add_argument("--bundle", type=Path, help="Path to Stage 2 release bundle (.tar.zst).")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROJECT_ROOT / ".tmp" / "images",
        help="Directory for boot.img, root.img, and image-manifest.json.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=PROJECT_ROOT / ".tmp" / "image-cache",
        help="Cache directory for signed APT metadata and .deb packages.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Fail instead of making any network request (uses populated cache only).",
    )
    parser.add_argument(
        "--update-lock",
        action="store_true",
        help="Resolve against signed archives and write a new deploy/image/packages.lock.",
    )
    parser.add_argument(
        "--slot-keyring",
        type=Path,
        default=DEFAULT_SLOT_KEYRING,
        help="Public X.509 certificate installed into the slot for bundle verification.",
    )
    parser.add_argument(
        "--debian-keyring",
        type=Path,
        default=DEFAULT_DEBIAN_KEYRING,
        help="GPG keyring verifying deb.debian.org InRelease signatures.",
    )
    parser.add_argument(
        "--rpi-keyring",
        type=Path,
        default=DEFAULT_RPI_KEYRING,
        help="GPG keyring verifying archive.raspberrypi.com InRelease signatures.",
    )
    parser.add_argument(
        "--debian-mirror",
        metavar="URL",
        help="Debian mirror to ask first for files whose SHA-256 is already known, e.g. "
        "http://ftp.nl.debian.org/debian. Signed metadata always comes from deb.debian.org.",
    )
    parser.add_argument(
        "--container-runtime",
        choices=("auto", "podman", "docker"),
        default="auto",
        help="Rootless container runtime for offline root assembly.",
    )
    parser.add_argument(
        "--check-root",
        type=Path,
        help="Run static root checks on an existing root directory and exit.",
    )
    parser.add_argument(
        "--in-container",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``scripts/build_image.py``."""
    args = build_parser().parse_args(argv)
    try:
        if args.in_container:
            return _assemble_in_container(args)

        if args.check_root is not None:
            findings = check_root_static(args.check_root, arch=args.arch)
            if findings:
                for item in findings:
                    print(f"FAIL: {item}", file=sys.stderr)
                return 1
            print(f"OK: {args.check_root} passed all static slot-image checks ({args.arch})")
            return 0

        if not args.update_lock:
            if args.bundle is None:
                raise ImageBuildError("--bundle is required to build a slot image")
            if not args.bundle.is_file():
                raise ImageBuildError(f"Release bundle not found: {args.bundle}")
        elif args.offline:
            raise ImageBuildError("--update-lock needs the archives; it excludes --offline")

        requested = load_package_list(DEFAULT_PACKAGES_FILE, args.arch)
        fetcher = ArchiveFetcher(
            args.cache_dir, offline=args.offline, debian_mirror=args.debian_mirror
        )

        if args.offline:
            lock_data = load_package_lock(DEFAULT_LOCK_FILE)
            arch_lock = lock_data.get("architectures", {}).get(args.arch, {})
            resolved = tuple(LockedPackage.from_dict(p) for p in arch_lock.get("packages", []))
            builder_resolved = tuple(
                LockedPackage.from_dict(p) for p in arch_lock.get("builder_packages", [])
            )
            if not resolved:
                raise ImageBuildError(
                    f"No locked packages for {args.arch} in {DEFAULT_LOCK_FILE} in --offline mode"
                )
        else:
            keyrings = {"debian": args.debian_keyring, "raspberrypi": args.rpi_keyring}
            resolved = resolve_packages_from_archives(
                fetcher,
                arch=args.arch,
                requested=requested,
                keyrings=keyrings,
            )
            builder_resolved = resolve_packages_from_archives(
                fetcher,
                arch=args.arch,
                requested=BUILDER_PACKAGES,
                keyrings=keyrings,
                archives=("debian",),
                allow_forbidden=True,
            )

        enforce_or_update_lock(
            DEFAULT_LOCK_FILE,
            arch=args.arch,
            requested=requested,
            resolved=resolved,
            builder_resolved=builder_resolved,
            update_lock=args.update_lock,
        )
        if args.update_lock:
            print(f"Wrote {DEFAULT_LOCK_FILE}: review and commit it, then build without the flag.")
            return 0

        # Fetch all locked target and builder .deb files strictly via ArchiveFetcher (M1, R2).
        fetcher.fetch_package_debs(resolved)
        builder_deb_paths = fetcher.fetch_package_debs(builder_resolved)

        args.output_dir.mkdir(parents=True, exist_ok=True)
        runtime = detect_container_runtime(args.container_runtime)
        if not args.slot_keyring.is_file():
            print(
                f"WARNING: no certificate at {args.slot_keyring}: the switcher in this image "
                "refuses every slot bundle",
                file=sys.stderr,
            )
        image_tag = ensure_builder_image(
            runtime,
            builder_deb_paths=builder_deb_paths,
            arch=args.arch,
            work_dir=args.cache_dir / "builder-import",
        )
        cmd = build_container_command(
            runtime=runtime,
            repo_root=PROJECT_ROOT,
            bundle_path=args.bundle,
            output_dir=args.output_dir,
            cache_dir=args.cache_dir,
            arch=args.arch,
            slot_keyring=args.slot_keyring if args.slot_keyring.is_file() else None,
            image_tag=image_tag,
        )
        subprocess.run(cmd, check=True)
        return 0
    except ImageBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"error: command failed (exit {exc.returncode}): {exc.cmd}", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
