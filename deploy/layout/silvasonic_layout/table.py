"""GPT partition layout arithmetic, Pi 5 firmware numbering, and sector-0-last writer.

Single definition of the six-partition A/B station table (ADR-0044 §5.2,
ADR-0057 §2.2 and §2.4). Standard library only; no CLI.
"""

from __future__ import annotations

import fcntl
import itertools
import os
import stat
import struct
import uuid
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

#: Binary unit constants.
MIB: int = 1024 * 1024
GIB: int = 1024 * 1024 * 1024

#: Only 512-byte logical sectors are supported on station media.
SECTOR_SIZE: int = 512

#: Partition alignment boundary (1 MiB).
ALIGNMENT_BYTES: int = 1 * MIB

#: Fresh-medium start offset and fixed partition sizes (ADR-0044 §5.2, ADR-0057 §2.2).
BOOTSEL_START_BYTES: int = 1 * MIB
BOOTSEL_SIZE_BYTES: int = 512 * MIB
BOOT_SLOT_SIZE_BYTES: int = 512 * MIB
ROOT_SLOT_SIZE_BYTES: int = 12 * GIB

#: Minimum usable size of the ``data`` partition (ADR-0057 §2.4).
MIN_DATA_SIZE_BYTES: int = 16 * GIB

#: UEFI Microsoft Basic Data partition type GUID.
#: Used on ``bootsel``, ``data``, ``boot-a``, and ``boot-b`` so the Raspberry Pi 5
#: firmware numbers partitions 1..4 identically to GPT numbers 1..4.
GUID_BASIC_DATA: uuid.UUID = uuid.UUID("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")

#: UEFI Linux Filesystem Data partition type GUID (used on ``root-a`` and ``root-b``).
GUID_LINUX_FS: uuid.UUID = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4")

#: Canonical six-partition labels in ascending GPT partition number order (1..6).
PARTITION_LABELS: tuple[str, ...] = (
    "bootsel",
    "data",
    "boot-a",
    "boot-b",
    "root-a",
    "root-b",
)

#: Mapping from GPT/firmware boot partition number to slot letter.
BOOT_PARTITION_SLOTS: dict[int, str] = {
    3: "a",
    4: "b",
}

#: Standard UEFI GPT geometry parameters (UEFI Spec §5.3).
GPT_SIGNATURE: bytes = b"EFI PART"
GPT_REVISION: int = 0x00010000
GPT_HEADER_SIZE: int = 92
GPT_ENTRY_COUNT: int = 128
GPT_ENTRY_SIZE: int = 128
GPT_ENTRIES_BYTES: int = GPT_ENTRY_COUNT * GPT_ENTRY_SIZE

#: Protective MBR constants.
MBR_SIGNATURE: bytes = b"\x55\xaa"
MBR_TYPE_PROTECTIVE_GPT: int = 0xEE

#: Exact write order for atomic-style GPT creation (sector 0 strictly last).
GPT_WRITE_ORDER: tuple[str, ...] = (
    "backup_entries",
    "backup_header",
    "primary_entries",
    "primary_header",
    "protective_mbr",
)

#: Exact write order for clearing an existing table (sector 0 strictly first).
GPT_CLEAR_ORDER: tuple[str, ...] = (
    "clear_sector0",
    "clear_primary_header",
    "clear_primary_entries",
    "clear_backup_entries",
    "clear_backup_header",
)

#: Linux ioctl number for ``BLKGETSIZE64`` (read block device size in bytes).
_BLKGETSIZE64: int = 0x80081272

#: Callback invoked before and after each GPT disk write for fault injection or tracing.
WriteHook = Callable[[str], None]


class LayoutError(Exception):
    """Base error for ``silvasonic_layout``."""


class InvalidLayoutError(LayoutError, ValueError):
    """Raised when disk geometry, sector size, or partition parameters are invalid."""


class TableParseError(LayoutError):
    """Raised when a disk image or device does not carry a valid GPT partition table."""


@dataclass(frozen=True)
class PartitionSpec:
    """One planned GPT partition entry."""

    number: int
    label: str
    type_guid: uuid.UUID
    start_lba: int
    size_sectors: int

    @property
    def last_lba(self) -> int:
        """Inclusive last LBA of this partition."""
        return self.start_lba + self.size_sectors - 1

    def offset_bytes(self, sector_size: int = SECTOR_SIZE) -> int:
        """Return byte offset of this partition from the start of the disk."""
        return self.start_lba * sector_size

    def size_bytes(self, sector_size: int = SECTOR_SIZE) -> int:
        """Return byte length of this partition."""
        return self.size_sectors * sector_size


@dataclass(frozen=True)
class DiskLayout:
    """Complete six-partition GPT geometry for one disk."""

    disk_bytes: int
    sector_size: int
    total_sectors: int
    entry_array_sectors: int
    first_usable_lba: int
    last_usable_lba: int
    partitions: tuple[PartitionSpec, ...]

    def partition_by_label(self, label: str) -> PartitionSpec:
        """Return the partition carrying *label*, or raise ``KeyError``."""
        for part in self.partitions:
            if part.label == label:
                return part
        raise KeyError(f"partition label not found: {label!r}")

    def partition_by_number(self, number: int) -> PartitionSpec:
        """Return the partition carrying 1-based *number*, or raise ``KeyError``."""
        for part in self.partitions:
            if part.number == number:
                return part
        raise KeyError(f"partition number not found: {number}")


@dataclass(frozen=True)
class GptIdentifiers:
    """Unique GPT disk and partition GUIDs written to a medium."""

    disk_guid: uuid.UUID
    partition_guids: tuple[uuid.UUID, ...]


@dataclass(frozen=True)
class EncodedGpt:
    """Encoded binary GPT structures and their target LBA positions."""

    sector_size: int
    total_sectors: int
    primary_header_lba: int
    primary_entries_lba: int
    backup_entries_lba: int
    backup_header_lba: int
    protective_mbr: bytes
    primary_header: bytes
    primary_entries: bytes
    backup_entries: bytes
    backup_header: bytes


@dataclass(frozen=True)
class ParsedPartition:
    """One non-empty GPT partition entry parsed from disk."""

    number: int
    start_lba: int
    size_sectors: int
    label: str
    type_guid: uuid.UUID
    unique_guid: uuid.UUID
    attributes: int = 0

    @property
    def last_lba(self) -> int:
        """Inclusive last LBA of this partition."""
        return self.start_lba + self.size_sectors - 1


@dataclass(frozen=True)
class ParsedGpt:
    """Validated GPT parsed from disk (primary or backup header)."""

    sector_size: int
    total_sectors: int
    disk_guid: uuid.UUID
    first_usable_lba: int
    last_usable_lba: int
    partitions: tuple[ParsedPartition, ...]
    source: Literal["primary", "backup"]


def _validate_sector_size(sector_size: int) -> None:
    if isinstance(sector_size, bool) or not isinstance(sector_size, int) or sector_size != 512:
        raise InvalidLayoutError(
            f"unsupported sector_size {sector_size!r}: only 512-byte sectors are supported"
        )


def _get_disk_size_bytes(disk_path: Path) -> int:
    """Return total byte size of a regular file or Linux block device."""
    st = os.stat(disk_path)
    if stat.S_ISBLK(st.st_mode):
        fd = os.open(str(disk_path), os.O_RDONLY)
        try:
            try:
                buf = bytearray(8)
                fcntl.ioctl(fd, _BLKGETSIZE64, buf)
                return struct.unpack("<Q", buf)[0]
            except OSError:
                return os.lseek(fd, 0, os.SEEK_END)
        finally:
            os.close(fd)
    return st.st_size


def generate_gpt_identifiers(count: int = 6) -> GptIdentifiers:
    """Generate fresh random UUIDv4 identifiers for a GPT disk and its partitions."""
    if isinstance(count, bool) or count < 1 or count > GPT_ENTRY_COUNT:
        raise InvalidLayoutError(f"invalid partition count: {count!r}")
    return GptIdentifiers(
        disk_guid=uuid.uuid4(),
        partition_guids=tuple(uuid.uuid4() for _ in range(count)),
    )


def entry_array_sectors(sector_size: int = SECTOR_SIZE) -> int:
    """Return the number of sectors occupied by the 128-entry GPT partition array."""
    _validate_sector_size(sector_size)
    return (GPT_ENTRIES_BYTES + sector_size - 1) // sector_size


def compute_layout(
    disk_bytes: int,
    sector_size: int = SECTOR_SIZE,
    *,
    min_data_bytes: int = MIN_DATA_SIZE_BYTES,
    bootsel_start_lba: int | None = None,
    bootsel_size_bytes: int = BOOTSEL_SIZE_BYTES,
    data_start_lba: int | None = None,
    boot_slot_bytes: int = BOOT_SLOT_SIZE_BYTES,
    root_slot_bytes: int = ROOT_SLOT_SIZE_BYTES,
) -> DiskLayout:
    """Compute the six-partition GPT layout for a station medium.

    By default, computes the fresh-medium table (ADR-0057 §2.2, §2.4):
    ``bootsel`` starts at 1 MiB (512 MiB), ``data`` fills the middle (refused
    below 16 GiB), and ``boot-a`` (512 MiB), ``boot-b`` (512 MiB), ``root-a``
    (12 GiB), and ``root-b`` (12 GiB) sit backwards from the highest 1 MiB
    boundary within the usable LBA range.

    ``data`` carries ``GUID_BASIC_DATA`` so the Raspberry Pi 5 firmware numbers
    partitions 1..4 identically to GPT numbers 1..4.
    """
    _validate_sector_size(sector_size)
    if isinstance(disk_bytes, bool) or not isinstance(disk_bytes, int) or disk_bytes <= 0:
        raise InvalidLayoutError(f"disk_bytes must be a positive integer, got {disk_bytes!r}")
    if (
        isinstance(min_data_bytes, bool)
        or not isinstance(min_data_bytes, int)
        or min_data_bytes <= 0
    ):
        raise InvalidLayoutError(f"min_data_bytes must be positive, got {min_data_bytes!r}")

    total_sectors = disk_bytes // sector_size
    ent_sectors = entry_array_sectors(sector_size)
    first_usable = 2 + ent_sectors
    last_usable = total_sectors - 2 - ent_sectors
    if last_usable < first_usable:
        raise InvalidLayoutError(
            f"disk too small for GPT headers: total_sectors={total_sectors}, "
            f"first_usable={first_usable}, last_usable={last_usable}"
        )

    for label, byte_size in (
        ("bootsel_size_bytes", bootsel_size_bytes),
        ("boot_slot_bytes", boot_slot_bytes),
        ("root_slot_bytes", root_slot_bytes),
    ):
        if (
            isinstance(byte_size, bool)
            or not isinstance(byte_size, int)
            or byte_size <= 0
            or byte_size % sector_size != 0
        ):
            raise InvalidLayoutError(
                f"{label} ({byte_size!r}) must be a positive multiple of {sector_size}"
            )

    align_sectors = ALIGNMENT_BYTES // sector_size
    p1_start = (
        BOOTSEL_START_BYTES // sector_size if bootsel_start_lba is None else bootsel_start_lba
    )
    if isinstance(p1_start, bool) or not isinstance(p1_start, int) or p1_start < first_usable:
        raise InvalidLayoutError(
            f"bootsel start LBA {p1_start!r} lies inside primary GPT area (< {first_usable})"
        )
    p1_size = bootsel_size_bytes // sector_size
    p1_end = p1_start + p1_size - 1

    p2_start = (p1_end + 1) if data_start_lba is None else data_start_lba
    if isinstance(p2_start, bool) or not isinstance(p2_start, int) or p2_start <= p1_end:
        raise InvalidLayoutError(f"data start LBA {p2_start!r} overlaps bootsel end LBA {p1_end}")

    boot_sectors = boot_slot_bytes // sector_size
    root_sectors = root_slot_bytes // sector_size

    # Place #3..#6 backwards from the highest 1 MiB boundary <= last_usable + 1.
    end_excl = ((last_usable + 1) // align_sectors) * align_sectors
    p6_start = end_excl - root_sectors
    p5_start = p6_start - root_sectors
    p4_start = p5_start - boot_sectors
    p3_start = p4_start - boot_sectors

    p2_size = p3_start - p2_start
    p2_bytes = p2_size * sector_size
    if p2_size <= 0 or p2_bytes < min_data_bytes:
        raise InvalidLayoutError(
            f"disk too small: data partition would be {max(0, p2_bytes)} bytes "
            f"(minimum is {min_data_bytes} bytes)"
        )

    partitions = (
        PartitionSpec(1, "bootsel", GUID_BASIC_DATA, p1_start, p1_size),
        PartitionSpec(2, "data", GUID_BASIC_DATA, p2_start, p2_size),
        PartitionSpec(3, "boot-a", GUID_BASIC_DATA, p3_start, boot_sectors),
        PartitionSpec(4, "boot-b", GUID_BASIC_DATA, p4_start, boot_sectors),
        PartitionSpec(5, "root-a", GUID_LINUX_FS, p5_start, root_sectors),
        PartitionSpec(6, "root-b", GUID_LINUX_FS, p6_start, root_sectors),
    )

    # Defensive verification of non-overlap and usable-range bounds.
    prev_last = first_usable - 1
    for part in partitions:
        if part.size_sectors <= 0 or part.start_lba <= prev_last or part.last_lba > last_usable:
            raise InvalidLayoutError(
                f"computed partition {part.label!r} ({part.start_lba}..{part.last_lba}) "
                f"violates usable range [{first_usable}, {last_usable}] or overlaps predecessor"
            )
        prev_last = part.last_lba

    return DiskLayout(
        disk_bytes=disk_bytes,
        sector_size=sector_size,
        total_sectors=total_sectors,
        entry_array_sectors=ent_sectors,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        partitions=partitions,
    )


def firmware_partition_number(
    partitions: Sequence[PartitionSpec | ParsedPartition],
    target: int | str | PartitionSpec | ParsedPartition,
) -> int | None:
    """Return the Raspberry Pi 5 firmware's 1-based partition number for *target*, or ``None``.

    The Pi 5 bootloader numbers only GPT partitions carrying the Microsoft
    Basic Data type GUID (``GUID_BASIC_DATA``), in ascending GPT partition
    number order. Any partition with another type GUID (such as
    ``GUID_LINUX_FS``) is skipped by the firmware's counter and returns
    ``None``.

    *target* may be a partition entry, a 1-based GPT partition number, or a
    partition label. Raises ``KeyError`` if *target* is not in *partitions*.
    """
    ordered = sorted(partitions, key=lambda part: part.number)
    fw_counter = 0
    for part in ordered:
        fw_num: int | None
        if part.type_guid == GUID_BASIC_DATA:
            fw_counter += 1
            fw_num = fw_counter
        else:
            fw_num = None

        matched = False
        if isinstance(target, (PartitionSpec, ParsedPartition)):
            matched = part == target
        elif isinstance(target, int) and not isinstance(target, bool):
            matched = part.number == target
        elif isinstance(target, str):
            matched = part.label == target

        if matched:
            return fw_num

    raise KeyError(f"partition not found in table: {target!r}")


def encode_protective_mbr(total_sectors: int, sector_size: int = SECTOR_SIZE) -> bytes:
    """Encode a UEFI-compliant protective MBR covering the disk."""
    _validate_sector_size(sector_size)
    if total_sectors < 2:
        raise InvalidLayoutError(f"total_sectors must be >= 2, got {total_sectors}")
    mbr = bytearray(sector_size)
    size_lba = min(total_sectors - 1, 0xFFFFFFFF)
    mbr[446:462] = struct.pack(
        "<B3sB3sII",
        0x00,
        b"\x00\x02\x00",
        MBR_TYPE_PROTECTIVE_GPT,
        b"\xff\xff\xff",
        1,
        size_lba,
    )
    mbr[510:512] = MBR_SIGNATURE
    return bytes(mbr)


def _encode_gpt_entries(layout: DiskLayout, identifiers: GptIdentifiers) -> bytes:
    """Encode the 128-entry GPT partition array padded to whole sectors."""
    if len(identifiers.partition_guids) != len(layout.partitions):
        raise InvalidLayoutError(
            f"partition_guids count ({len(identifiers.partition_guids)}) "
            f"does not match layout partitions count ({len(layout.partitions)})"
        )
    buf = bytearray(GPT_ENTRIES_BYTES)
    for part, pguid in zip(layout.partitions, identifiers.partition_guids, strict=True):
        if part.number < 1 or part.number > GPT_ENTRY_COUNT:
            raise InvalidLayoutError(f"invalid partition number {part.number}")
        off = (part.number - 1) * GPT_ENTRY_SIZE
        buf[off : off + 16] = part.type_guid.bytes_le
        buf[off + 16 : off + 32] = pguid.bytes_le
        struct.pack_into("<QQQ", buf, off + 32, part.start_lba, part.last_lba, 0)
        encoded_label = part.label.encode("utf-16le")
        if len(encoded_label) > 72:
            raise InvalidLayoutError(
                f"partition label exceeds 36 UTF-16 code units: {part.label!r}"
            )
        buf[off + 56 : off + 56 + len(encoded_label)] = encoded_label
    pad_len = layout.entry_array_sectors * layout.sector_size - len(buf)
    return bytes(buf) + (b"\x00" * pad_len)


def _encode_gpt_header(
    layout: DiskLayout,
    identifiers: GptIdentifiers,
    entries_crc: int,
    *,
    my_lba: int,
    alt_lba: int,
    entries_lba: int,
) -> bytes:
    """Encode a 92-byte UEFI GPT header with CRC32, zero-padded to one sector."""
    hdr = bytearray(GPT_HEADER_SIZE)
    struct.pack_into(
        "<8sIIIIQQQQ16sQIII",
        hdr,
        0,
        GPT_SIGNATURE,
        GPT_REVISION,
        GPT_HEADER_SIZE,
        0,
        0,
        my_lba,
        alt_lba,
        layout.first_usable_lba,
        layout.last_usable_lba,
        identifiers.disk_guid.bytes_le,
        entries_lba,
        GPT_ENTRY_COUNT,
        GPT_ENTRY_SIZE,
        entries_crc,
    )
    crc = zlib.crc32(hdr) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, 16, crc)
    return bytes(hdr) + (b"\x00" * (layout.sector_size - GPT_HEADER_SIZE))


def encode_gpt(layout: DiskLayout, identifiers: GptIdentifiers) -> EncodedGpt:
    """Encode protective MBR, primary GPT, and backup GPT for *layout* and *identifiers*."""
    _validate_sector_size(layout.sector_size)
    backup_header_lba = layout.total_sectors - 1
    backup_entries_lba = backup_header_lba - layout.entry_array_sectors

    entries_raw = _encode_gpt_entries(layout, identifiers)
    entries_crc = zlib.crc32(entries_raw[:GPT_ENTRIES_BYTES]) & 0xFFFFFFFF

    primary_header = _encode_gpt_header(
        layout,
        identifiers,
        entries_crc,
        my_lba=1,
        alt_lba=backup_header_lba,
        entries_lba=2,
    )
    backup_header = _encode_gpt_header(
        layout,
        identifiers,
        entries_crc,
        my_lba=backup_header_lba,
        alt_lba=1,
        entries_lba=backup_entries_lba,
    )
    protective_mbr = encode_protective_mbr(layout.total_sectors, layout.sector_size)

    return EncodedGpt(
        sector_size=layout.sector_size,
        total_sectors=layout.total_sectors,
        primary_header_lba=1,
        primary_entries_lba=2,
        backup_entries_lba=backup_entries_lba,
        backup_header_lba=backup_header_lba,
        protective_mbr=protective_mbr,
        primary_header=primary_header,
        primary_entries=entries_raw,
        backup_entries=entries_raw,
        backup_header=backup_header,
    )


def _validate_protective_mbr(sector0: bytes) -> None:
    """Raise ``TableParseError`` unless *sector0* is a valid UEFI GPT protective MBR."""
    if len(sector0) < 512 or sector0[510:512] != MBR_SIGNATURE:
        raise TableParseError("sector 0 lacks MBR 0x55AA signature")
    non_empty: list[tuple[int, int, int]] = []
    for idx in range(4):
        off = 446 + idx * 16
        _boot, _s_chs, ptype, _e_chs, start_lba, size_lba = struct.unpack_from(
            "<B3sB3sII", sector0, off
        )
        if ptype != 0 and size_lba != 0:
            non_empty.append((ptype, start_lba, size_lba))
    if len(non_empty) != 1 or non_empty[0][0] != MBR_TYPE_PROTECTIVE_GPT:
        raise TableParseError("sector 0 is not a UEFI protective MBR (type 0xEE)")


def _parse_gpt_header(
    raw_sector: bytes, expected_my_lba: int
) -> tuple[int, int, int, int, uuid.UUID, int, int, int, int]:
    """Validate and unpack one GPT header sector."""
    if len(raw_sector) < GPT_HEADER_SIZE:
        raise TableParseError("truncated GPT header sector")
    (
        sig,
        rev,
        hdr_size,
        hdr_crc,
        reserved,
        my_lba,
        alt_lba,
        first_usable,
        last_usable,
        disk_guid_raw,
        entries_lba,
        num_entries,
        entry_size,
        entries_crc,
    ) = struct.unpack_from("<8sIIIIQQQQ16sQIII", raw_sector, 0)

    if sig != GPT_SIGNATURE:
        raise TableParseError(f"invalid GPT signature at LBA {expected_my_lba}")
    if rev != GPT_REVISION or hdr_size < GPT_HEADER_SIZE or hdr_size > len(raw_sector):
        raise TableParseError(f"unsupported GPT revision/header size at LBA {expected_my_lba}")
    if reserved != 0:
        raise TableParseError(f"non-zero reserved field in GPT header at LBA {expected_my_lba}")
    if my_lba != expected_my_lba:
        raise TableParseError(f"GPT header my_lba={my_lba} != expected {expected_my_lba}")

    hdr_check = bytearray(raw_sector[:hdr_size])
    struct.pack_into("<I", hdr_check, 16, 0)
    computed_crc = zlib.crc32(hdr_check) & 0xFFFFFFFF
    if computed_crc != hdr_crc:
        raise TableParseError(
            f"GPT header CRC32 mismatch at LBA {expected_my_lba}: "
            f"{computed_crc:#010x} != {hdr_crc:#010x}"
        )

    return (
        my_lba,
        alt_lba,
        first_usable,
        last_usable,
        uuid.UUID(bytes_le=disk_guid_raw),
        entries_lba,
        num_entries,
        entry_size,
        entries_crc,
    )


def _parse_gpt_entries(
    raw_entries: bytes,
    num_entries: int,
    entry_size: int,
    expected_crc: int,
    *,
    first_usable: int,
    last_usable: int,
) -> tuple[ParsedPartition, ...]:
    """Validate CRC32, usable-range bounds, and non-overlap of GPT partition entries."""
    if num_entries <= 0 or entry_size < GPT_ENTRY_SIZE:
        raise TableParseError(f"invalid GPT entry geometry: count={num_entries}, size={entry_size}")
    total_len = num_entries * entry_size
    if len(raw_entries) < total_len:
        raise TableParseError("truncated GPT partition entry array")
    array_bytes = raw_entries[:total_len]
    computed_crc = zlib.crc32(array_bytes) & 0xFFFFFFFF
    if computed_crc != expected_crc:
        raise TableParseError(
            f"GPT partition entry CRC32 mismatch: {computed_crc:#010x} != {expected_crc:#010x}"
        )

    zero_guid = b"\x00" * 16
    partitions: list[ParsedPartition] = []
    for idx in range(num_entries):
        off = idx * entry_size
        tguid_raw = array_bytes[off : off + 16]
        if tguid_raw == zero_guid:
            continue
        pguid_raw = array_bytes[off + 16 : off + 32]
        start_lba, end_lba, attrs = struct.unpack_from("<QQQ", array_bytes, off + 32)
        name_raw = array_bytes[off + 56 : off + 128]
        try:
            label = name_raw.decode("utf-16le", errors="strict").split("\x00", 1)[0]
        except UnicodeDecodeError as exc:
            raise TableParseError(f"GPT partition {idx + 1} has invalid UTF-16LE label") from exc
        if end_lba < start_lba:
            raise TableParseError(f"GPT partition {idx + 1} has end_lba < start_lba")
        if start_lba < first_usable or end_lba > last_usable:
            raise TableParseError(
                f"GPT partition {idx + 1} ({start_lba}..{end_lba}) lies outside "
                f"usable range [{first_usable}, {last_usable}]"
            )
        partitions.append(
            ParsedPartition(
                number=idx + 1,
                start_lba=start_lba,
                size_sectors=end_lba - start_lba + 1,
                label=label,
                type_guid=uuid.UUID(bytes_le=tguid_raw),
                unique_guid=uuid.UUID(bytes_le=pguid_raw),
                attributes=attrs,
            )
        )

    by_start = sorted(partitions, key=lambda part: (part.start_lba, part.number))
    for prev, curr in itertools.pairwise(by_start):
        if prev.last_lba >= curr.start_lba:
            raise TableParseError(
                f"GPT partitions {prev.number} ({prev.start_lba}..{prev.last_lba}) and "
                f"{curr.number} ({curr.start_lba}..{curr.last_lba}) overlap"
            )
    return tuple(partitions)


def parse_gpt(disk_path: Path, *, sector_size: int = SECTOR_SIZE) -> ParsedGpt:
    """Parse and validate a GPT partition table from *disk_path*.

    Requires a valid protective MBR at sector 0; validates the primary GPT at
    LBA 1 and falls back to the backup GPT at ``total_sectors - 1`` if the
    primary copy is damaged. Raises ``TableParseError`` if sector 0 is not a
    protective MBR, if neither GPT copy is valid, or if any partition lies
    outside the usable LBA range or overlaps another partition.
    """
    _validate_sector_size(sector_size)
    disk_size = _get_disk_size_bytes(disk_path)
    total_sectors = disk_size // sector_size
    if total_sectors < 68:
        raise TableParseError(f"disk too small for GPT ({total_sectors} sectors)")

    with disk_path.open("rb") as fh:
        fh.seek(0)
        sector0 = fh.read(sector_size)
        _validate_protective_mbr(sector0)

        errors: list[str] = []
        candidates: tuple[tuple[Literal["primary", "backup"], int], ...] = (
            ("primary", 1),
            ("backup", total_sectors - 1),
        )
        for source, header_lba in candidates:
            try:
                fh.seek(header_lba * sector_size)
                raw_hdr = fh.read(sector_size)
                (
                    _my_lba,
                    _alt_lba,
                    first_usable,
                    last_usable,
                    disk_guid,
                    entries_lba,
                    num_entries,
                    entry_size,
                    entries_crc,
                ) = _parse_gpt_header(raw_hdr, expected_my_lba=header_lba)
                entries_len = num_entries * entry_size
                ent_sectors = (entries_len + sector_size - 1) // sector_size
                if (
                    first_usable < 2 + ent_sectors
                    or last_usable > total_sectors - 2 - ent_sectors
                    or first_usable > last_usable
                ):
                    raise TableParseError(
                        f"GPT usable range [{first_usable}, {last_usable}] is invalid "
                        f"for disk of {total_sectors} sectors"
                    )
                if not 2 <= entries_lba <= total_sectors - 1 - ent_sectors:
                    raise TableParseError(
                        f"GPT entries at sector {entries_lba} are not on a disk of "
                        f"{total_sectors} sectors"
                    )
                fh.seek(entries_lba * sector_size)
                raw_entries = fh.read(entries_len)
                parts = _parse_gpt_entries(
                    raw_entries,
                    num_entries,
                    entry_size,
                    entries_crc,
                    first_usable=first_usable,
                    last_usable=last_usable,
                )
                return ParsedGpt(
                    sector_size=sector_size,
                    total_sectors=total_sectors,
                    disk_guid=disk_guid,
                    first_usable_lba=first_usable,
                    last_usable_lba=last_usable,
                    partitions=parts,
                    source=source,
                )
            except TableParseError as exc:
                errors.append(f"{source}: {exc}")

    raise TableParseError(f"protective MBR present but no valid GPT found: {'; '.join(errors)}")


def _pwrite_sync(fd: int, offset: int, data: bytes) -> None:
    """Write all of *data* at *offset* on *fd* and fsync."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)
    os.fsync(fd)


def _emit(hook: WriteHook | None, point: str) -> None:
    if hook is not None:
        hook(point)


def clear_table(
    disk_path: Path,
    *,
    sector_size: int = SECTOR_SIZE,
    hook: WriteHook | None = None,
) -> None:
    """Zero sector 0 and both GPT areas on *disk_path*, clearing sector 0 first.

    Clearing order (ADR-0057 §2.4 step 1):
    1. Sector 0 (LBA 0) — clears MBR/protective MBR immediately so no table is
       recognized after this write.
    2. Primary GPT header (LBA 1)
    3. Primary GPT partition entry array (LBA 2..33)
    4. Backup GPT partition entry array
    5. Backup GPT header (``total_sectors - 1``)

    Every write is bracketed by ``before_<step>`` and ``after_<step>`` hook
    calls. Touches zero bytes outside sector 0 and the primary/backup GPT areas.

    The kernel keeps its list of the old partitions until it reads the table
    again (``BLKRRPART``). The caller has that done before the next step:
    ``mkfs.vfat`` refuses a disk for which partitions are still listed.
    """
    _validate_sector_size(sector_size)
    disk_size = _get_disk_size_bytes(disk_path)
    total_sectors = disk_size // sector_size
    if total_sectors < 68:
        raise InvalidLayoutError(f"disk too small to clear GPT areas ({total_sectors} sectors)")

    ent_sectors = entry_array_sectors(sector_size)
    backup_header_lba = total_sectors - 1
    backup_entries_lba = backup_header_lba - ent_sectors

    zero_sector = b"\x00" * sector_size
    zero_entries = b"\x00" * (ent_sectors * sector_size)
    steps: tuple[tuple[str, int, bytes], ...] = (
        ("clear_sector0", 0, zero_sector),
        ("clear_primary_header", 1 * sector_size, zero_sector),
        ("clear_primary_entries", 2 * sector_size, zero_entries),
        ("clear_backup_entries", backup_entries_lba * sector_size, zero_entries),
        ("clear_backup_header", backup_header_lba * sector_size, zero_sector),
    )

    fd = os.open(str(disk_path), os.O_RDWR)
    try:
        for name, offset, payload in steps:
            _emit(hook, f"before_{name}")
            _pwrite_sync(fd, offset, payload)
            _emit(hook, f"after_{name}")
    finally:
        os.close(fd)


def write_gpt(
    disk_path: Path,
    layout: DiskLayout,
    identifiers: GptIdentifiers,
    *,
    hook: WriteHook | None = None,
) -> None:
    """Write a GPT to a cleared *disk_path* with sector 0 strictly last behind a hook.

    Precondition: sector 0 must be all zeros (call ``clear_table()`` first on
    any disk that may carry an existing MBR or GPT). Refuses a non-blank sector
    0 with ``InvalidLayoutError`` before writing a single byte so an old
    protective MBR or DOS table can never expose a half-written table.

    Write order (ADR-0057 §2.4 step 6, ADR-0044 §5.6):
    1. Backup GPT partition entry array
    2. Backup GPT header (``total_sectors - 1``)
    3. Primary GPT partition entry array (LBA 2)
    4. Primary GPT header (LBA 1)
    5. Protective MBR (LBA 0) — the deciding sector.

    Stopping at any hook point before step 5 leaves no partition table
    recognizable by ``parse_gpt`` or ``sfdisk``. Touches zero bytes outside
    sector 0 and the primary/backup GPT areas.
    """
    _validate_sector_size(layout.sector_size)
    disk_size = _get_disk_size_bytes(disk_path)
    if disk_size // layout.sector_size != layout.total_sectors:
        raise InvalidLayoutError(
            f"disk size ({disk_size} bytes, {disk_size // layout.sector_size} sectors) "
            f"does not match layout.total_sectors ({layout.total_sectors})"
        )

    encoded = encode_gpt(layout, identifiers)
    sector_size = encoded.sector_size
    steps: tuple[tuple[str, int, bytes], ...] = (
        ("backup_entries", encoded.backup_entries_lba * sector_size, encoded.backup_entries),
        ("backup_header", encoded.backup_header_lba * sector_size, encoded.backup_header),
        ("primary_entries", encoded.primary_entries_lba * sector_size, encoded.primary_entries),
        ("primary_header", encoded.primary_header_lba * sector_size, encoded.primary_header),
        ("protective_mbr", 0, encoded.protective_mbr),
    )

    fd = os.open(str(disk_path), os.O_RDWR)
    try:
        sector0 = os.pread(fd, sector_size, 0)
        if len(sector0) != sector_size or any(sector0):
            raise InvalidLayoutError(
                "sector 0 is not blank; call clear_table() before write_gpt() so an "
                "interrupted write cannot expose a pre-existing or partial table"
            )
        for name, offset, payload in steps:
            _emit(hook, f"before_{name}")
            _pwrite_sync(fd, offset, payload)
            _emit(hook, f"after_{name}")
    finally:
        os.close(fd)
