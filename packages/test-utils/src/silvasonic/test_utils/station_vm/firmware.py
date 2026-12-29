"""Host-side stand-in for the Raspberry Pi 5 bootloader (ADR-0044 §5, R1-R3).

Before every start of a firmware-booted VM, this module reads the disk image
directly without root:
1. Parses the MBR or GPT partition table via :mod:`disk_io`.
2. Reads ``autoboot.txt`` (capped at 512 bytes) from partition 1 only,
   evaluating ``[all]``, ``[tryboot]``, and ``[none]`` filters.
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
    GPT_TYPE_BASIC_DATA,
    FatError,
    FatFilesystem,
    PartitionEntry,
    PartitionTable,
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

#: Policy when ``autoboot.txt`` or an explicit reboot arg names a missing/unbootable partition.
#: Pi 5 firmware behaviour in this corner case is not established; ``halt`` (default) models the
#: harsher station outcome while ``walk`` models falling back to the ascending partition walk.
OnInvalidBootPartition = Literal["halt", "walk"]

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
    """Complete boot inputs (or ``halt`` outcome) resolved from disk before one QEMU start."""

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
    outcome: Literal["boot", "halt"] = "boot"
    halt_reason: str | None = None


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
    """Parse ``autoboot.txt`` (capped at 512 bytes) under Pi 5 conditional filter rules.

    Lines without ``=`` inside an active section are skipped, mirroring
    ``config.txt``. That tolerance is an unverified assumption about the Pi 5
    firmware; no test case may rely on it.
    """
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
            # Unverified assumption about Pi 5 firmware (by analogy with config.txt):
            # skip lines without `=`. No test case may rest on this behaviour.
            continue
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
    fs: FatFilesystem,
    *,
    boot_partition: int,
    tryboot: bool,
    tryboot_a_b: bool = False,
) -> bool:
    cfg_filename = (
        "tryboot.txt"
        if (tryboot and not tryboot_a_b and fs.file_exists("tryboot.txt"))
        else "config.txt"
    )
    if fs.file_exists(cfg_filename):
        try:
            cfg = parse_config_txt(
                fs.read_file(cfg_filename), boot_partition=boot_partition, tryboot=tryboot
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


def _halt_boot_plan(
    *,
    partition_index: int,
    partition_label: str | None,
    tryboot: bool,
    selection_source: Literal["autoboot", "partition_walk", "explicit_partition"],
    reason: str,
) -> BootPlan:
    return BootPlan(
        partition_index=partition_index,
        partition_label=partition_label,
        tryboot=tryboot,
        selection_source=selection_source,
        kernel_name="",
        kernel_bytes=b"",
        initramfs_name=None,
        initramfs_bytes=None,
        cmdline_name="",
        cmdline="",
        kernel_watchdog_timeout_s=None,
        watchdog_open_timeout_s=None,
        panic_timeout_s=None,
        outcome="halt",
        halt_reason=reason,
    )


def _walk_bootable_partitions(
    fat_partitions: list[tuple[PartitionEntry, FatFilesystem]],
    *,
    tryboot: bool,
    disk_path: Path,
    tryboot_a_b: bool = False,
    walk_preferred_partition: int | None = None,
) -> BootPlan:
    ordered = list(fat_partitions)
    if walk_preferred_partition is not None:
        preferred = [p for p in ordered if p[0].index == walk_preferred_partition]
        if preferred:
            ordered = preferred + [p for p in ordered if p[0].index != walk_preferred_partition]
    reasons: list[str] = []
    for entry, fs in ordered:
        if not _partition_has_bootable_kernel(
            fs, boot_partition=entry.index, tryboot=tryboot, tryboot_a_b=tryboot_a_b
        ):
            continue
        try:
            return _load_boot_plan_from_partition(
                fs,
                entry,
                tryboot=tryboot,
                tryboot_a_b=tryboot_a_b,
                selection_source="partition_walk",
            )
        except BootloaderError as exc:
            reasons.append(f"p{entry.index}: {exc}")
    detail = f" ({'; '.join(reasons)})" if reasons else ""
    return _halt_boot_plan(
        partition_index=0,
        partition_label=None,
        tryboot=tryboot,
        selection_source="partition_walk",
        reason=f"partition walk found no bootable FAT partition in {disk_path}{detail}",
    )


def _as_the_firmware_counts(table: PartitionTable) -> list[PartitionEntry]:
    """Return the partitions the Pi 5 firmware sees, under the numbers it gives them.

    On a GPT it numbers the partitions of type "basic data" alone, from 1, in the order of
    the table; every other type is passed over without a number. Observed in the firmware's
    log on a Raspberry Pi 5 (bootloader of 2026-12-02).
    """
    ordered = sorted(table.partitions, key=lambda p: p.index)
    if all(p.type_guid is None for p in ordered):
        return ordered
    seen = [p for p in ordered if (p.type_guid or "").lower() == GPT_TYPE_BASIC_DATA]
    return [dataclasses.replace(p, index=n) for n, p in enumerate(seen, start=1)]


def resolve_boot_plan(
    disk_path: Path,
    *,
    tryboot: bool = False,
    explicit_partition: int | None = None,
    on_invalid_partition: OnInvalidBootPartition = "halt",
    walk_preferred_partition: int | None = None,
) -> BootPlan:
    """Read ``disk_path`` directly and resolve the boot plan or a ``halt`` outcome (R1, L2)."""
    if on_invalid_partition not in ("halt", "walk"):
        raise ValueError(
            f"unsupported on_invalid_partition={on_invalid_partition!r}; expected 'halt' or 'walk'"
        )
    with open_disk_image(disk_path) as reader:
        table = read_partition_table(reader)
        fat_partitions: list[tuple[PartitionEntry, FatFilesystem]] = []
        for entry in _as_the_firmware_counts(table):
            try:
                fs = FatFilesystem(
                    reader, offset_bytes=entry.start_bytes, size_bytes=entry.size_bytes
                )
            except FatError, VmError:
                continue
            fat_partitions.append((entry, fs))

        if not fat_partitions:
            return _halt_boot_plan(
                partition_index=explicit_partition or 0,
                partition_label=None,
                tryboot=tryboot,
                selection_source=(
                    "explicit_partition" if explicit_partition is not None else "partition_walk"
                ),
                reason=f"no readable FAT partition found in {disk_path}",
            )

        fat_by_index = {entry.index: (entry, fs) for entry, fs in fat_partitions}

        # Read autoboot.txt from partition 1 only (Pi 5 firmware rule, R11).
        part1 = fat_by_index.get(1)
        autoboot_cfg: AutobootConfig | None = None
        if part1 is not None and part1[1].file_exists("autoboot.txt"):
            try:
                ab_raw = part1[1].read_file("autoboot.txt")
                autoboot_cfg = parse_autoboot_txt(ab_raw, tryboot=tryboot)
            except FatError, BootloaderError:
                autoboot_cfg = None

        # Case 1: explicit one-shot partition override (e.g. `reboot 3`, ADR-0044 A-28).
        if explicit_partition is not None:
            chosen = fat_by_index.get(explicit_partition)
            if chosen is not None:
                try:
                    return _load_boot_plan_from_partition(
                        chosen[1],
                        chosen[0],
                        tryboot=tryboot,
                        tryboot_a_b=True,
                        selection_source="explicit_partition",
                    )
                except BootloaderError as exc:
                    reason = str(exc)
            else:
                reason = f"explicit boot partition {explicit_partition} not found or not FAT"
            if on_invalid_partition == "walk":
                return _walk_bootable_partitions(
                    fat_partitions,
                    tryboot=tryboot,
                    disk_path=disk_path,
                    tryboot_a_b=bool(autoboot_cfg.tryboot_a_b) if autoboot_cfg else False,
                    walk_preferred_partition=walk_preferred_partition,
                )
            return _halt_boot_plan(
                partition_index=explicit_partition,
                partition_label=chosen[0].label if chosen is not None else None,
                tryboot=tryboot,
                selection_source="explicit_partition",
                reason=reason,
            )

        # Case 2: autoboot.txt from partition 1 (already parsed above).

        if autoboot_cfg is not None and autoboot_cfg.boot_partition >= 1:
            chosen = fat_by_index.get(autoboot_cfg.boot_partition)
            if chosen is not None:
                try:
                    return _load_boot_plan_from_partition(
                        chosen[1],
                        chosen[0],
                        tryboot=tryboot,
                        tryboot_a_b=autoboot_cfg.tryboot_a_b,
                        selection_source="autoboot",
                    )
                except BootloaderError as exc:
                    reason = str(exc)
            else:
                reason = (
                    f"autoboot.txt selects partition {autoboot_cfg.boot_partition}, "
                    "which does not exist or is not a readable FAT partition"
                )
            if on_invalid_partition == "walk":
                return _walk_bootable_partitions(
                    fat_partitions,
                    tryboot=tryboot,
                    disk_path=disk_path,
                    tryboot_a_b=autoboot_cfg.tryboot_a_b,
                    walk_preferred_partition=walk_preferred_partition,
                )
            return _halt_boot_plan(
                partition_index=autoboot_cfg.boot_partition,
                partition_label=chosen[0].label if chosen is not None else None,
                tryboot=tryboot,
                selection_source="autoboot",
                reason=reason,
            )

        # Case 3: missing, unreadable, garbage, truncated, or boot_partition=0 -> partition walk.
        # Without a valid autoboot.txt (or with tryboot_a_b=0), trial boots read tryboot.txt.
        walk_tryboot_a_b = autoboot_cfg.tryboot_a_b if autoboot_cfg is not None else False
        return _walk_bootable_partitions(
            fat_partitions,
            tryboot=tryboot,
            disk_path=disk_path,
            tryboot_a_b=walk_tryboot_a_b,
            walk_preferred_partition=walk_preferred_partition,
        )


# ── R2: Trial state machine & host-side bootctl Unix socket server ────────────


class FirmwareStateMachine:
    """Volatile one-shot ``tryboot`` state machine matching Pi 5 PM_RSTS rules (R2)."""

    def __init__(
        self,
        *,
        on_invalid_partition: OnInvalidBootPartition = "halt",
        walk_preferred_partition: int | None = None,
    ) -> None:
        """Start in plain ``[all]`` boot state."""
        if on_invalid_partition not in ("halt", "walk"):
            raise ValueError(
                f"unsupported on_invalid_partition={on_invalid_partition!r}; "
                "expected 'halt' or 'walk'"
            )
        self.on_invalid_partition: OnInvalidBootPartition = on_invalid_partition
        self.walk_preferred_partition: int | None = walk_preferred_partition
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

    def plan_next_boot(
        self,
        disk_path: Path,
        *,
        on_invalid_partition: OnInvalidBootPartition | None = None,
        walk_preferred_partition: int | None = None,
    ) -> BootPlan:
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
            on_invalid_partition=(
                self.on_invalid_partition if on_invalid_partition is None else on_invalid_partition
            ),
            walk_preferred_partition=(
                self.walk_preferred_partition
                if walk_preferred_partition is None
                else walk_preferred_partition
            ),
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

    def _handle_line(self, raw_line: bytes) -> bytes | None:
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
            if msg.get("no_reply"):
                return None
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
                            if reply is not None:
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


#: Default VM stand-in Pi 5 bootloader build timestamp (2025-05-08T00:00:00Z, >= 2025-03-10).
DEFAULT_VM_BOOTLOADER_BUILD_TIMESTAMP: int = 1_746_662_400


def build_dt_initramfs_overlay(
    *,
    partition: int,
    tryboot: bool,
    include_dt_files: bool = True,
    watch_watchdog: bool = True,
    bootloader_build_timestamp: int | None = DEFAULT_VM_BOOTLOADER_BUILD_TIMESTAMP,
) -> bytes:
    """Build a 4-byte-aligned uncompressed ``newc`` CPIO archive for R3 DT files and M1 watcher.

    Prepended before the guest initramfs and activated with
    ``rdinit=/.silvasonic-dt/init`` so that:
    - When ``include_dt_files`` is True (``amd64``),
      ``/run/silvasonic-dt/chosen/bootloader/{partition,tryboot}`` exist with
      exact big-endian 4-byte values before PID 1 starts.
    - When ``watch_watchdog`` is True, a transient systemd unit under
      ``/run/systemd/system/`` (wanted by ``sysinit.target``,
      ``DefaultDependencies=no``) watches ``/sys/class/watchdog/*/state`` for
      ``active`` and writes a no-reply ``watchdog_armed`` message to the
      virtio-serial port without needing SSH, network, or ``data``. Because
      Debian mounts ``/run`` with ``noexec``, the unit invokes ``/bin/sh`` with
      the script path as its argument.
    """
    part_bytes = encode_dt_u32(partition)
    try_bytes = encode_dt_u32(1 if tryboot else 0)
    ts_bytes = (
        encode_dt_u32(bootloader_build_timestamp)
        if bootloader_build_timestamp is not None
        else None
    )
    target_dir = str(VM_BOOTLOADER_DT_DIR)

    hook_lines = ["#!/bin/sh"]
    if include_dt_files:
        hook_lines.extend(
            [
                f"mkdir -p {target_dir}",
                f"cat /.silvasonic-dt/partition > {target_dir}/partition",
                f"cat /.silvasonic-dt/tryboot > {target_dir}/tryboot",
                (f"chmod 0444 {target_dir}/partition {target_dir}/tryboot 2>/dev/null || true"),
            ]
        )
        if ts_bytes is not None:
            hook_lines.extend(
                [
                    f"cat /.silvasonic-dt/build-timestamp > {target_dir}/build-timestamp",
                    f"chmod 0444 {target_dir}/build-timestamp 2>/dev/null || true",
                ]
            )
    if watch_watchdog:
        hook_lines.extend(
            [
                "mkdir -p /run/silvasonic-dt /run/systemd/system/sysinit.target.wants",
                "cat /.silvasonic-dt/watchdog-watch.sh > /run/silvasonic-dt/watchdog-watch.sh",
                "chmod 0644 /run/silvasonic-dt/watchdog-watch.sh 2>/dev/null || true",
                (
                    "cat /.silvasonic-dt/watchdog-watch.service > "
                    "/run/systemd/system/silvasonic-vm-watchdog-watch.service"
                ),
                (
                    "chmod 0644 /run/systemd/system/silvasonic-vm-watchdog-watch.service "
                    "2>/dev/null || true"
                ),
                (
                    "rm -f /run/systemd/system/sysinit.target.wants/"
                    "silvasonic-vm-watchdog-watch.service"
                ),
                (
                    "ln -s ../silvasonic-vm-watchdog-watch.service "
                    "/run/systemd/system/sysinit.target.wants/"
                    "silvasonic-vm-watchdog-watch.service"
                ),
            ]
        )
    hook_script = ("\n".join(hook_lines) + "\n").encode("ascii")

    init_script = (
        "#!/bin/sh\n"
        "if [ -f /scripts/init-bottom/ORDER ]; then\n"
        "  printf '/.silvasonic-dt/hook \"$@\"\\n' >> /scripts/init-bottom/ORDER\n"
        "else\n"
        '  /.silvasonic-dt/hook "$@"\n'
        "fi\n"
        'exec /init "$@"\n'
    ).encode("ascii")

    watchdog_watch_sh = (
        "#!/bin/sh\n"
        "set -u\n"
        'payload=\'{"cmd":"watchdog_armed","no_reply":true}\'\n'
        "while :; do\n"
        "  armed=0\n"
        "  for st in /sys/class/watchdog/watchdog*/state; do\n"
        '    [ -r "$st" ] || continue\n'
        '    if [ "$(cat "$st" 2>/dev/null)" = "active" ]; then\n'
        "      armed=1\n"
        "      break\n"
        "    fi\n"
        "  done\n"
        '  if [ "$armed" = "1" ]; then\n'
        '    port=""\n'
        f"    if [ -c {BOOTCTL_DEVICE_PATH} ]; then\n"
        f"      port={BOOTCTL_DEVICE_PATH}\n"
        "    else\n"
        "      for nf in /sys/class/virtio-ports/vport*/name; do\n"
        '        [ -r "$nf" ] || continue\n'
        f'        if [ "$(cat "$nf" 2>/dev/null)" = "{BOOTCTL_PORT_NAME}" ]; then\n'
        '          d="${nf%/name}"\n'
        '          cand="/dev/${d##*/}"\n'
        '          if [ -c "$cand" ]; then\n'
        '            port="$cand"\n'
        "            break\n"
        "          fi\n"
        "        fi\n"
        "      done\n"
        "    fi\n"
        '    if [ -n "$port" ]; then\n'
        '      if printf \'%s\\n\' "$payload" > "$port" 2>/dev/null; then\n'
        "        exit 0\n"
        "      fi\n"
        "    fi\n"
        "  fi\n"
        "  sleep 0.2 2>/dev/null || sleep 1\n"
        "done\n"
    ).encode("ascii")

    watchdog_watch_service = (
        "[Unit]\n"
        "Description=Silvasonic VM watchdog-armed virtio-serial reporter\n"
        "DefaultDependencies=no\n"
        "Conflicts=shutdown.target\n"
        "Before=shutdown.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "ExecStart=/bin/sh /run/silvasonic-dt/watchdog-watch.sh\n"
        "Restart=no\n"
        "TimeoutStopSec=1s\n"
        "KillMode=process\n"
        "\n"
        "[Install]\n"
        "WantedBy=sysinit.target\n"
    ).encode("ascii")

    parts = [_newc_entry(".silvasonic-dt", 0o040755, b"", ino=1)]
    ino = 2
    if include_dt_files:
        parts.append(_newc_entry(".silvasonic-dt/partition", 0o100444, part_bytes, ino=ino))
        ino += 1
        parts.append(_newc_entry(".silvasonic-dt/tryboot", 0o100444, try_bytes, ino=ino))
        ino += 1
        if ts_bytes is not None:
            parts.append(_newc_entry(".silvasonic-dt/build-timestamp", 0o100444, ts_bytes, ino=ino))
            ino += 1
    if watch_watchdog:
        parts.append(
            _newc_entry(".silvasonic-dt/watchdog-watch.sh", 0o100644, watchdog_watch_sh, ino=ino)
        )
        ino += 1
        parts.append(
            _newc_entry(
                ".silvasonic-dt/watchdog-watch.service", 0o100644, watchdog_watch_service, ino=ino
            )
        )
        ino += 1
    parts.append(_newc_entry(".silvasonic-dt/hook", 0o100755, hook_script, ino=ino))
    ino += 1
    parts.append(_newc_entry(".silvasonic-dt/init", 0o100755, init_script, ino=ino))
    parts.append(_newc_entry("TRAILER!!!", 0o100644, b"", ino=0))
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
    "OnInvalidBootPartition",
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
