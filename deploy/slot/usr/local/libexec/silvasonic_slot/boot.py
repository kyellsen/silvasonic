"""Boot firmware abstraction for Raspberry Pi 5 ``tryboot`` and fakes (ADR-0044 §5.2, §5.4).

Defines the four verbs shared with a future RAUC custom backend:

* ``default_slot()`` — read which slot ``autoboot.txt`` names under ``[all]``
* ``booted_slot()`` — read which partition booted and whether as a trial
* ``arm(slot)`` — arm one trial boot of ``slot`` without changing ``[all]``
* ``commit(slot)`` — overwrite ``autoboot.txt`` in place so ``[all]`` names ``slot``

Device-tree numbers under ``/proc/device-tree/chosen/bootloader/{partition,tryboot}``
are always decoded as big-endian unsigned 32-bit integers (``>I``).
"""

from __future__ import annotations

import abc
import contextlib
import struct
import subprocess
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path

from .autoboot import (
    AutobootError,
    AutobootState,
    SlotId,
    autoboot_content_for_slot,
    inspect_autoboot_fat_image,
    inspect_autoboot_file,
    other_slot,
    repair_autoboot_file,
    write_autoboot_fat_image_in_place,
    write_autoboot_in_place,
)

#: Partition labels from ADR-0044 §5.2.
PARTLABEL_BOOTSEL = "bootsel"
PARTLABEL_DATA = "data"
PARTLABEL_BOOT_A = "boot-a"
PARTLABEL_BOOT_B = "boot-b"
PARTLABEL_ROOT_A = "root-a"
PARTLABEL_ROOT_B = "root-b"

ALL_PARTITION_LABELS: tuple[str, ...] = (
    PARTLABEL_BOOTSEL,
    PARTLABEL_DATA,
    PARTLABEL_BOOT_A,
    PARTLABEL_BOOT_B,
    PARTLABEL_ROOT_A,
    PARTLABEL_ROOT_B,
)

SLOT_BOOT_PARTITION: dict[SlotId, int] = {"a": 3, "b": 4}
BOOT_PARTITION_TO_SLOT: dict[int, SlotId] = {3: "a", 4: "b"}
SLOT_BOOT_PARTLABEL: dict[SlotId, str] = {"a": PARTLABEL_BOOT_A, "b": PARTLABEL_BOOT_B}
SLOT_ROOT_PARTLABEL: dict[SlotId, str] = {"a": PARTLABEL_ROOT_A, "b": PARTLABEL_ROOT_B}

DEFAULT_DEVICE_TREE_ROOT = Path("/proc/device-tree")
DEFAULT_BOOTSEL_DEVICE = Path("/dev/disk/by-partlabel") / PARTLABEL_BOOTSEL
DEFAULT_BOOTSEL_MOUNTPOINT = Path("/run/silvasonic-slot/bootsel")


class BootBackendError(RuntimeError):
    """Raised when reading firmware state, arming a trial, or committing fails."""


@dataclass(frozen=True)
class BootedInfo:
    """Slot and trial flag reported by the firmware for the current boot."""

    slot: SlotId
    partition: int
    is_trial: bool


def _read_dt_be_u32(path: Path, *, label: str) -> int:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BootBackendError(f"cannot read device-tree {label} at {path}: {exc}") from exc
    if len(raw) != 4:
        raise BootBackendError(
            f"device-tree {label} at {path} must be 4 big-endian bytes, got {len(raw)} bytes"
        )
    value: int = struct.unpack(">I", raw)[0]
    return value


def read_device_tree_booted(device_tree_root: Path = DEFAULT_DEVICE_TREE_ROOT) -> BootedInfo:
    """Read ``chosen/bootloader/{partition,tryboot}`` as big-endian ``u32`` values."""
    base = device_tree_root / "chosen" / "bootloader"
    partition = _read_dt_be_u32(base / "partition", label="chosen/bootloader/partition")
    slot = BOOT_PARTITION_TO_SLOT.get(partition)
    if slot is None:
        raise BootBackendError(
            f"unexpected boot partition {partition} in device tree (expected 3 or 4)"
        )

    tryboot_path = base / "tryboot"
    if tryboot_path.exists():
        tryboot_val = _read_dt_be_u32(tryboot_path, label="chosen/bootloader/tryboot")
        if tryboot_val not in (0, 1):
            raise BootBackendError(
                f"unexpected tryboot value {tryboot_val} in device tree (expected 0 or 1)"
            )
        is_trial = tryboot_val == 1
    else:
        is_trial = False

    return BootedInfo(slot=slot, partition=partition, is_trial=is_trial)


class BootBackend(abc.ABC):
    """Small four-verb boot interface with firmware and fake implementations (R7)."""

    @abc.abstractmethod
    def default_slot(self) -> SlotId | None:
        """Return the slot named by ``[all]`` in ``autoboot.txt``, or ``None`` if invalid."""

    @abc.abstractmethod
    def inspect_autoboot(self) -> AutobootState:
        """Return ``'valid_a'``, ``'valid_b'``, ``'missing'``, or ``'garbage'`` (read-only)."""

    def inspect_autoboot_uncached(self) -> AutobootState:
        """Read ``autoboot.txt`` back past the kernel page cache (F5 read-back check)."""
        return self.inspect_autoboot()

    @abc.abstractmethod
    def booted_slot(self) -> BootedInfo:
        """Return which slot booted and whether the firmware booted it as a trial."""

    @abc.abstractmethod
    def arm(self, slot: SlotId) -> None:
        """Arm one trial boot into ``slot`` without changing ``[all]``."""

    @abc.abstractmethod
    def commit(self, slot: SlotId) -> None:
        """Overwrite ``autoboot.txt`` in place so ``[all]`` names ``slot``.

        Refuses unless the current boot is an active trial of ``slot``.
        """

    @abc.abstractmethod
    def repair_autoboot(self, confirmed_slot: SlotId) -> None:
        """Rewrite a missing or corrupt ``autoboot.txt`` naming ``confirmed_slot``."""

    @abc.abstractmethod
    def reboot_plain(self, *, force: bool = False) -> None:
        """Trigger a plain reboot (falling back to ``[all]``), optionally forced."""


CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


class Pi5FirmwareBootBackend(BootBackend):
    """Real Raspberry Pi 5 firmware backend using device tree, ``bootsel``, and ``reboot``."""

    def __init__(
        self,
        *,
        device_tree_root: Path = DEFAULT_DEVICE_TREE_ROOT,
        bootsel_device: Path = DEFAULT_BOOTSEL_DEVICE,
        mountpoint: Path = DEFAULT_BOOTSEL_MOUNTPOINT,
        runner: CommandRunner = _default_runner,
        manage_mounts: bool = True,
    ) -> None:
        """Configure paths and command runner for the Pi 5 firmware backend."""
        self._dt_root = device_tree_root
        self._bootsel_device = bootsel_device
        self._mountpoint = mountpoint
        self._runner = runner
        self._manage_mounts = manage_mounts

    @contextlib.contextmanager
    def _mount_bootsel(self, *, writable: bool) -> Generator[Path]:
        if not self._manage_mounts:
            yield self._mountpoint
            return
        self._mountpoint.mkdir(parents=True, exist_ok=True)
        opts = "rw,noatime" if writable else "ro,noatime"
        proc = self._runner(
            ["mount", "-t", "vfat", "-o", opts, str(self._bootsel_device), str(self._mountpoint)]
        )
        if proc.returncode != 0:
            raise BootBackendError(
                f"failed to mount bootsel ({opts}) at {self._mountpoint}: {proc.stderr.strip()}"
            )
        try:
            yield self._mountpoint
        finally:
            self._runner(["umount", str(self._mountpoint)])

    def inspect_autoboot(self) -> AutobootState:
        """Read ``autoboot.txt`` from ``bootsel`` (directly from FAT when unmounted, else RO)."""
        if not self._manage_mounts:
            return inspect_autoboot_file(self._mountpoint / "autoboot.txt")
        try:
            return inspect_autoboot_fat_image(self._bootsel_device)
        except AutobootError:
            with self._mount_bootsel(writable=False) as mnt:
                return inspect_autoboot_file(mnt / "autoboot.txt")

    def inspect_autoboot_uncached(self) -> AutobootState:
        """Read ``autoboot.txt`` back from the medium past the page cache (F5)."""
        if not self._manage_mounts:
            return inspect_autoboot_file(self._mountpoint / "autoboot.txt", bypass_page_cache=True)
        try:
            return inspect_autoboot_fat_image(self._bootsel_device, bypass_page_cache=True)
        except AutobootError:
            return "garbage"

    def default_slot(self) -> SlotId | None:
        """Return the slot currently named by ``[all]`` in ``autoboot.txt``."""
        state = self.inspect_autoboot()
        if state == "valid_a":
            return "a"
        if state == "valid_b":
            return "b"
        return None

    def booted_slot(self) -> BootedInfo:
        """Read the booted partition and trial flag from big-endian device-tree files."""
        return read_device_tree_booted(self._dt_root)

    def arm(self, slot: SlotId) -> None:
        """Verify ``autoboot.txt`` targets ``slot`` under ``[tryboot]`` and run ``reboot``."""
        expected_default = other_slot(slot)
        current_default = self.default_slot()
        if current_default != expected_default:
            raise BootBackendError(
                f"refusing to arm slot {slot!r}: autoboot.txt [all] is {current_default!r}, "
                f"expected {expected_default!r}"
            )
        proc = self._runner(["reboot", "0 tryboot"])
        if proc.returncode != 0:
            raise BootBackendError(f"reboot '0 tryboot' failed: {proc.stderr.strip()}")

    def commit(self, slot: SlotId) -> None:
        """Overwrite ``autoboot.txt`` in place after verifying current boot is a trial of slot.

        When ``manage_mounts=True`` (real unmounted ``bootsel`` FAT32 partition or image),
        writes the 64-byte data sector directly in place via
        :func:`write_autoboot_fat_image_in_place` so exactly one 512-byte sector changes
        without mounting VFAT writable or touching directory timestamps (F9, ADR-0044 §5.4).
        """
        booted = self.booted_slot()
        if not booted.is_trial or booted.slot != slot:
            raise BootBackendError(
                f"refusing to commit slot {slot!r}: current boot is "
                f"slot={booted.slot!r} is_trial={booted.is_trial}"
            )
        try:
            if not self._manage_mounts:
                write_autoboot_in_place(self._mountpoint / "autoboot.txt", slot)
            else:
                write_autoboot_fat_image_in_place(self._bootsel_device, slot)
        except AutobootError as exc:
            raise BootBackendError(str(exc)) from exc

    def repair_autoboot(self, confirmed_slot: SlotId) -> None:
        """Rewrite a missing or corrupt ``autoboot.txt`` naming ``confirmed_slot``."""
        try:
            with self._mount_bootsel(writable=True) as mnt:
                repair_autoboot_file(mnt / "autoboot.txt", confirmed_slot)
        except AutobootError as exc:
            raise BootBackendError(str(exc)) from exc

    def reboot_plain(self, *, force: bool = False) -> None:
        """Trigger a plain (or forced) reboot into ``[all]``."""
        cmd = ["systemctl", "reboot", "--force"] if force else ["systemctl", "reboot"]
        proc = self._runner(cmd)
        if proc.returncode != 0:
            raise BootBackendError(f"{' '.join(cmd)} failed: {proc.stderr.strip()}")


class FakeBootBackend(BootBackend):
    """In-memory + file-backed Pi 5 firmware fake for unit tests and the station VM (R7)."""

    def __init__(
        self,
        *,
        bootsel_dir: Path,
        booted_slot: SlotId = "a",
        is_trial: bool = False,
        partition_walk_slot: SlotId = "a",
        repair_fails: bool = False,
    ) -> None:
        """Initialize the fake firmware pointing at ``bootsel_dir/autoboot.txt``."""
        self.bootsel_dir = bootsel_dir
        self._booted_slot: SlotId = booted_slot
        self._is_trial: bool = is_trial
        self.partition_walk_slot: SlotId = partition_walk_slot
        self.repair_fails: bool = repair_fails
        self.tryboot_armed: bool = False
        self.reboot_events: list[str] = []

    @property
    def autoboot_path(self) -> Path:
        """Path to ``autoboot.txt`` inside the fake ``bootsel`` directory."""
        return self.bootsel_dir / "autoboot.txt"

    def inspect_autoboot(self) -> AutobootState:
        """Inspect ``bootsel_dir/autoboot.txt`` without modifying it."""
        return inspect_autoboot_file(self.autoboot_path)

    def default_slot(self) -> SlotId | None:
        """Return the slot named by ``[all]`` in ``autoboot.txt``."""
        state = self.inspect_autoboot()
        if state == "valid_a":
            return "a"
        if state == "valid_b":
            return "b"
        return None

    def booted_slot(self) -> BootedInfo:
        """Return the currently booted slot and trial flag."""
        return BootedInfo(
            slot=self._booted_slot,
            partition=SLOT_BOOT_PARTITION[self._booted_slot],
            is_trial=self._is_trial,
        )

    def arm(self, slot: SlotId) -> None:
        """Verify ``autoboot.txt`` and set the one-shot ``tryboot`` flag."""
        expected_default = other_slot(slot)
        current_default = self.default_slot()
        if current_default != expected_default:
            raise BootBackendError(
                f"refusing to arm slot {slot!r}: autoboot.txt [all] is {current_default!r}, "
                f"expected {expected_default!r}"
            )
        self.tryboot_armed = True
        self.reboot_events.append(f"tryboot:{slot}")

    def commit(self, slot: SlotId) -> None:
        """Overwrite ``autoboot.txt`` in place if booted as a trial on ``slot``."""
        if not self._is_trial or self._booted_slot != slot:
            raise BootBackendError(
                f"refusing to commit slot {slot!r}: current boot is "
                f"slot={self._booted_slot!r} is_trial={self._is_trial}"
            )
        try:
            write_autoboot_in_place(self.autoboot_path, slot)
        except AutobootError as exc:
            raise BootBackendError(str(exc)) from exc

    def repair_autoboot(self, confirmed_slot: SlotId) -> None:
        """Rewrite ``autoboot.txt`` unless ``repair_fails`` simulates a read-only failure."""
        if self.repair_fails:
            raise BootBackendError("simulated bootsel repair failure")
        try:
            repair_autoboot_file(self.autoboot_path, confirmed_slot)
        except AutobootError as exc:
            raise BootBackendError(str(exc)) from exc

    def reboot_plain(self, *, force: bool = False) -> None:
        """Record a plain or forced reboot (never sets ``tryboot``)."""
        self.tryboot_armed = False
        self.reboot_events.append("force_reboot" if force else "plain_reboot")

    def simulate_boot(self) -> BootedInfo:
        """Simulate one Pi 5 firmware boot cycle, clearing ``tryboot_armed`` before start."""
        armed = self.tryboot_armed
        self.tryboot_armed = False
        default = self.default_slot()
        if default is None:
            # Firmware partition walk when autoboot.txt is missing or invalid.
            self._booted_slot = self.partition_walk_slot
            self._is_trial = False
            return self.booted_slot()

        if armed:
            self._booted_slot = other_slot(default)
            self._is_trial = True
        else:
            self._booted_slot = default
            self._is_trial = False
        return self.booted_slot()

    def seed_autoboot(self, slot: SlotId) -> None:
        """Helper to initialize ``autoboot.txt`` in test fixtures."""
        self.bootsel_dir.mkdir(parents=True, exist_ok=True)
        self.autoboot_path.write_bytes(autoboot_content_for_slot(slot))
