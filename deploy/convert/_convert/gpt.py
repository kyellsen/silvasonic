"""Pure-Python MBR and GPT parser, §5.2 layout arithmetic, and atomic-order GPT writer."""

from __future__ import annotations

import os
import struct
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    emit_kill_point,
    get_disk_size_bytes,
)

#: UEFI Microsoft Basic Data partition type GUID (ADR-0044 §5.2, A-2).
GUID_BASIC_DATA = uuid.UUID("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")

#: UEFI Linux Filesystem Data partition type GUID (ADR-0044 §5.2).
GUID_LINUX_FS = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4")

#: ADR-0044 §5.2 fixed slot sizes.
BOOT_SLOT_SIZE_BYTES = 512 * 1024 * 1024
ROOT_SLOT_SIZE_BYTES = 12 * 1024 * 1024 * 1024

#: Partition alignment (1 MiB).
ALIGNMENT_BYTES = 1024 * 1024

#: Safety margin keeping the shrunk ext4 strictly below the end of partition 2.
SHRINK_SAFETY_MARGIN_BYTES = 1024 * 1024

#: Standard GPT table geometry parameters (UEFI Spec §5.3).
GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
GPT_HEADER_SIZE = 92
GPT_ENTRY_COUNT = 128
GPT_ENTRY_SIZE = 128
GPT_ENTRIES_BYTES = GPT_ENTRY_COUNT * GPT_ENTRY_SIZE

MBR_SIGNATURE = b"\x55\xaa"
MBR_TYPE_PROTECTIVE_GPT = 0xEE


class TableParseError(ConvertError):
    """Raised when a disk image or block device has no valid MBR or GPT table."""


@dataclass(frozen=True)
class PartitionInfo:
    """One partition entry parsed from an MBR or GPT table."""

    number: int
    start_lba: int
    size_sectors: int
    label: str = ""
    mbr_type: int | None = None
    type_guid: uuid.UUID | None = None
    unique_guid: uuid.UUID | None = None

    @property
    def last_lba(self) -> int:
        """Inclusive last LBA of this partition."""
        return self.start_lba + self.size_sectors - 1


@dataclass(frozen=True)
class DiskTable:
    """Parsed partition table of a disk (MBR or GPT)."""

    table_type: str  # "mbr" | "gpt"
    sector_size: int
    total_sectors: int
    partitions: tuple[PartitionInfo, ...]
    mbr_disk_id: int | None = None
    gpt_disk_guid: uuid.UUID | None = None
    first_usable_lba: int | None = None
    last_usable_lba: int | None = None


@dataclass(frozen=True)
class TargetPartitionSpec:
    """Planned GPT partition entry matching ADR-0044 §5.2."""

    number: int
    label: str
    type_guid: uuid.UUID
    start_lba: int
    size_sectors: int

    @property
    def last_lba(self) -> int:
        """Inclusive last LBA of this partition."""
        return self.start_lba + self.size_sectors - 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return {
            "number": self.number,
            "label": self.label,
            "type_guid": str(self.type_guid),
            "start_lba": self.start_lba,
            "size_sectors": self.size_sectors,
            "last_lba": self.last_lba,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetPartitionSpec:
        """Deserialize from JSON dictionary."""
        return cls(
            number=int(data["number"]),
            label=str(data["label"]),
            type_guid=uuid.UUID(str(data["type_guid"])),
            start_lba=int(data["start_lba"]),
            size_sectors=int(data["size_sectors"]),
        )


@dataclass(frozen=True)
class TargetLayout:
    """Complete 6-partition GPT geometry and shrunk ext4 block target (ADR-0044 §5.2)."""

    disk_size_bytes: int
    sector_size: int
    total_sectors: int
    entry_array_sectors: int
    first_usable_lba: int
    last_usable_lba: int
    fs_block_size: int
    new_fs_blocks: int
    partitions: tuple[TargetPartitionSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return {
            "disk_size_bytes": self.disk_size_bytes,
            "sector_size": self.sector_size,
            "total_sectors": self.total_sectors,
            "entry_array_sectors": self.entry_array_sectors,
            "first_usable_lba": self.first_usable_lba,
            "last_usable_lba": self.last_usable_lba,
            "fs_block_size": self.fs_block_size,
            "new_fs_blocks": self.new_fs_blocks,
            "partitions": [p.to_dict() for p in self.partitions],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetLayout:
        """Deserialize from JSON dictionary."""
        return cls(
            disk_size_bytes=int(data["disk_size_bytes"]),
            sector_size=int(data["sector_size"]),
            total_sectors=int(data["total_sectors"]),
            entry_array_sectors=int(data["entry_array_sectors"]),
            first_usable_lba=int(data["first_usable_lba"]),
            last_usable_lba=int(data["last_usable_lba"]),
            fs_block_size=int(data["fs_block_size"]),
            new_fs_blocks=int(data["new_fs_blocks"]),
            partitions=tuple(TargetPartitionSpec.from_dict(p) for p in data["partitions"]),
        )


@dataclass(frozen=True)
class GptIdentifiers:
    """Random GPT disk and partition GUIDs generated once and persisted in state."""

    disk_guid: uuid.UUID
    partition_guids: tuple[uuid.UUID, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return {
            "disk_guid": str(self.disk_guid),
            "partition_guids": [str(g) for g in self.partition_guids],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GptIdentifiers:
        """Deserialize from JSON dictionary."""
        return cls(
            disk_guid=uuid.UUID(str(data["disk_guid"])),
            partition_guids=tuple(uuid.UUID(str(g)) for g in data["partition_guids"]),
        )


def generate_gpt_identifiers(count: int = 6) -> GptIdentifiers:
    """Generate fresh random UUIDv4 identifiers for the GPT disk and partitions."""
    return GptIdentifiers(
        disk_guid=uuid.uuid4(),
        partition_guids=tuple(uuid.uuid4() for _ in range(count)),
    )


def entry_array_sectors(sector_size: int) -> int:
    """Return number of sectors occupied by the 128-entry GPT partition array."""
    if sector_size <= 0 or sector_size % 512 != 0:
        raise ValueError(f"unsupported sector_size: {sector_size}")
    return (GPT_ENTRIES_BYTES + sector_size - 1) // sector_size


def compute_target_layout(
    *,
    disk_size_bytes: int,
    sector_size: int,
    p1_start: int,
    p1_size: int,
    p2_start: int,
    fs_block_size: int,
    boot_slot_bytes: int = BOOT_SLOT_SIZE_BYTES,
    root_slot_bytes: int = ROOT_SLOT_SIZE_BYTES,
    safety_margin_bytes: int = SHRINK_SAFETY_MARGIN_BYTES,
) -> TargetLayout:
    """Compute the 6-partition §5.2 GPT layout and shrunk ext4 block count.

    Partition 1 (``bootsel``) keeps its exact start and size. Partition 2
    (``data``) keeps its exact start and ends right before partition 3.
    Partitions 3..6 (``boot-a``, ``boot-b``, ``root-a``, ``root-b``) sit at the
    end of the disk, aligned to 1 MiB. The shrunk ext4 size in blocks is
    strictly below the byte size of partition 2.
    """
    if sector_size <= 0 or sector_size % 512 != 0:
        raise ValueError(f"invalid sector_size: {sector_size}")
    if fs_block_size not in (1024, 2048, 4096):
        raise ValueError(f"unsupported ext4 block size: {fs_block_size}")
    if disk_size_bytes <= 0:
        raise ValueError(f"invalid disk_size_bytes: {disk_size_bytes}")

    total_sectors = disk_size_bytes // sector_size
    ent_sectors = entry_array_sectors(sector_size)
    first_usable = 2 + ent_sectors
    last_usable = total_sectors - 2 - ent_sectors

    if p1_start < first_usable:
        raise PreconditionError(
            f"partition 1 starts at LBA {p1_start}, inside primary GPT area (< {first_usable})"
        )
    if p1_size <= 0:
        raise PreconditionError(f"partition 1 has invalid size {p1_size}")
    p1_end = p1_start + p1_size - 1
    if p2_start <= p1_end:
        raise PreconditionError(
            f"partition 2 start LBA {p2_start} overlaps partition 1 end LBA {p1_end}"
        )

    align_sectors = max(1, ALIGNMENT_BYTES // sector_size)
    for name, byte_size in (("boot_slot", boot_slot_bytes), ("root_slot", root_slot_bytes)):
        if byte_size <= 0 or byte_size % sector_size != 0:
            raise ValueError(f"{name}_bytes ({byte_size}) must be a positive multiple of sector")

    boot_sectors = boot_slot_bytes // sector_size
    root_sectors = root_slot_bytes // sector_size

    # Place #3..#6 backwards from the highest 1 MiB boundary <= last_usable + 1
    end_excl = ((last_usable + 1) // align_sectors) * align_sectors
    p6_start = end_excl - root_sectors
    p5_start = p6_start - root_sectors
    p4_start = p5_start - boot_sectors
    p3_start = p4_start - boot_sectors

    if p3_start <= p2_start:
        raise PreconditionError(
            f"disk too small for §5.2 slot partitions: p3_start={p3_start} <= p2_start={p2_start}"
        )

    p2_size = p3_start - p2_start
    p2_bytes = p2_size * sector_size

    # Ensure shrunk ext4 size in blocks is strictly below partition 2's byte size
    effective_margin = min(safety_margin_bytes, max(fs_block_size, p2_bytes // 16))
    if effective_margin < fs_block_size:
        effective_margin = fs_block_size
    usable_fs_bytes = p2_bytes - effective_margin
    if usable_fs_bytes <= 0:
        raise PreconditionError(f"partition 2 too small ({p2_bytes} bytes) after shrink")
    new_fs_blocks = usable_fs_bytes // fs_block_size
    if new_fs_blocks <= 0 or new_fs_blocks * fs_block_size >= p2_bytes:
        raise PreconditionError(
            f"computed new_fs_blocks={new_fs_blocks} is not strictly below partition 2 end"
        )

    partitions = (
        TargetPartitionSpec(1, "bootsel", GUID_BASIC_DATA, p1_start, p1_size),
        # Typed as basic data although it holds ext4: see firmware_partition_number().
        TargetPartitionSpec(2, "data", GUID_BASIC_DATA, p2_start, p2_size),
        TargetPartitionSpec(3, "boot-a", GUID_BASIC_DATA, p3_start, boot_sectors),
        TargetPartitionSpec(4, "boot-b", GUID_BASIC_DATA, p4_start, boot_sectors),
        TargetPartitionSpec(5, "root-a", GUID_LINUX_FS, p5_start, root_sectors),
        TargetPartitionSpec(6, "root-b", GUID_LINUX_FS, p6_start, root_sectors),
    )

    return TargetLayout(
        disk_size_bytes=disk_size_bytes,
        sector_size=sector_size,
        total_sectors=total_sectors,
        entry_array_sectors=ent_sectors,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        fs_block_size=fs_block_size,
        new_fs_blocks=new_fs_blocks,
        partitions=partitions,
    )


def _is_protective_mbr_entries(entries: list[tuple[int, int, int]]) -> bool:
    """Return True iff the MBR entries represent a UEFI GPT protective MBR."""
    non_empty = [e for e in entries if e[0] != 0 and e[2] != 0]
    return len(non_empty) == 1 and non_empty[0][0] == MBR_TYPE_PROTECTIVE_GPT


def _parse_mbr_entries(sector0: bytes) -> tuple[int, list[tuple[int, int, int]]]:
    """Extract (disk_signature, [(ptype, start_lba, size_sectors) x 4]) from sector 0."""
    if len(sector0) < 512 or sector0[510:512] != MBR_SIGNATURE:
        raise TableParseError("sector 0 lacks MBR 0x55AA signature")
    disk_id = struct.unpack_from("<I", sector0, 440)[0]
    entries: list[tuple[int, int, int]] = []
    for idx in range(4):
        off = 446 + idx * 16
        _boot, _s_chs, ptype, _e_chs, start_lba, size_lba = struct.unpack_from(
            "<B3sB3sII", sector0, off
        )
        entries.append((ptype, start_lba, size_lba))
    return disk_id, entries


def _parse_gpt_header(
    raw_sector: bytes, expected_my_lba: int
) -> tuple[int, int, int, int, uuid.UUID, int, int, int, int]:
    """Validate and unpack a GPT header sector."""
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
    raw_entries: bytes, num_entries: int, entry_size: int, expected_crc: int
) -> tuple[PartitionInfo, ...]:
    """Validate CRC32 and unpack non-empty GPT partition entries."""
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
    partitions: list[PartitionInfo] = []
    for idx in range(num_entries):
        off = idx * entry_size
        tguid_raw = array_bytes[off : off + 16]
        if tguid_raw == zero_guid:
            continue
        pguid_raw = array_bytes[off + 16 : off + 32]
        start_lba, end_lba, _attrs = struct.unpack_from("<QQQ", array_bytes, off + 32)
        name_raw = array_bytes[off + 56 : off + 128]
        label = name_raw.decode("utf-16le", errors="strict").split("\x00", 1)[0]
        if end_lba < start_lba:
            raise TableParseError(f"GPT partition {idx + 1} has end_lba < start_lba")
        partitions.append(
            PartitionInfo(
                number=idx + 1,
                start_lba=start_lba,
                size_sectors=end_lba - start_lba + 1,
                label=label,
                type_guid=uuid.UUID(bytes_le=tguid_raw),
                unique_guid=uuid.UUID(bytes_le=pguid_raw),
            )
        )
    return tuple(partitions)


def parse_disk_table(disk_path: Path, *, sector_size: int = 512) -> DiskTable:
    """Parse an MBR or GPT partition table directly from *disk_path*.

    Follows UEFI / Linux / firmware precedence:
    - Sector 0 decides whether the disk carries an MBR or a GPT.
    - If Sector 0 is a valid non-protective MBR, returns ``table_type="mbr"``.
    - If Sector 0 is a protective MBR (type ``0xEE``), validates Primary GPT
      at LBA 1 (falling back to Backup GPT at ``total_sectors - 1`` if primary
      is damaged) and raises ``TableParseError`` if neither GPT copy is valid.
    """
    disk_size = get_disk_size_bytes(disk_path)
    total_sectors = disk_size // sector_size
    if total_sectors < 68:
        raise TableParseError(f"disk too small ({total_sectors} sectors)")

    with disk_path.open("rb") as fh:
        fh.seek(0)
        sector0 = fh.read(sector_size)
        disk_id, mbr_entries = _parse_mbr_entries(sector0)

        if not _is_protective_mbr_entries(mbr_entries):
            parts = tuple(
                PartitionInfo(
                    number=idx + 1,
                    start_lba=start,
                    size_sectors=size,
                    mbr_type=ptype,
                )
                for idx, (ptype, start, size) in enumerate(mbr_entries)
                if ptype != 0 and size != 0
            )
            if not parts:
                raise TableParseError("MBR contains no active partition entries")
            return DiskTable(
                table_type="mbr",
                sector_size=sector_size,
                total_sectors=total_sectors,
                partitions=parts,
                mbr_disk_id=disk_id,
            )

        # Protective MBR present -> must have a valid Primary or Backup GPT
        errors: list[str] = []
        for header_lba in (1, total_sectors - 1):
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
                fh.seek(entries_lba * sector_size)
                raw_entries = fh.read(entries_len)
                parts = _parse_gpt_entries(raw_entries, num_entries, entry_size, entries_crc)
                return DiskTable(
                    table_type="gpt",
                    sector_size=sector_size,
                    total_sectors=total_sectors,
                    partitions=parts,
                    gpt_disk_guid=disk_guid,
                    first_usable_lba=first_usable,
                    last_usable_lba=last_usable,
                )
            except TableParseError as exc:
                errors.append(str(exc))

    raise TableParseError(f"protective MBR present but no valid GPT found: {'; '.join(errors)}")


def _encode_gpt_entries(layout: TargetLayout, identifiers: GptIdentifiers) -> bytes:
    """Encode the 128-entry GPT partition array (zero-padded to full sector multiple)."""
    if len(identifiers.partition_guids) != len(layout.partitions):
        raise ValueError("partition_guids count must match layout partitions count")
    buf = bytearray(GPT_ENTRIES_BYTES)
    for part, pguid in zip(layout.partitions, identifiers.partition_guids, strict=True):
        if part.number < 1 or part.number > GPT_ENTRY_COUNT:
            raise ValueError(f"invalid partition number {part.number}")
        off = (part.number - 1) * GPT_ENTRY_SIZE
        buf[off : off + 16] = part.type_guid.bytes_le
        buf[off + 16 : off + 32] = pguid.bytes_le
        struct.pack_into("<QQQ", buf, off + 32, part.start_lba, part.last_lba, 0)
        encoded_label = part.label.encode("utf-16le")
        if len(encoded_label) > 72:
            raise ValueError(f"partition label too long: {part.label!r}")
        buf[off + 56 : off + 56 + len(encoded_label)] = encoded_label
    # Pad to exact sector multiple if needed
    pad_len = layout.entry_array_sectors * layout.sector_size - len(buf)
    return bytes(buf) + (b"\x00" * pad_len)


def _encode_gpt_header(
    layout: TargetLayout,
    identifiers: GptIdentifiers,
    entries_crc: int,
    *,
    my_lba: int,
    alt_lba: int,
    entries_lba: int,
) -> bytes:
    """Encode a 92-byte GPT header with CRC32, zero-padded to ``layout.sector_size``."""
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


def encode_protective_mbr(total_sectors: int, sector_size: int = 512) -> bytes:
    """Encode a UEFI-compliant protective MBR covering the disk."""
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


def _pwrite_sync(fd: int, offset: int, data: bytes) -> None:
    """Write all of *data* at *offset* on *fd* and fsync."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)
    os.fsync(fd)


def firmware_partition_number(table: DiskTable, number: int) -> int | None:
    """Return the number under which the Pi 5 firmware knows GPT partition *number*.

    The firmware counts only partitions of type "basic data" (seen in its own log on a
    station: with a Linux type on partition 2 its partition 3 was ``boot-b``). ``reboot N``
    and ``boot_partition=N`` mean ``boot-a`` and ``boot-b`` by 3 and 4 only while no
    partition before them has another type.
    """
    counted = [
        p.number
        for p in sorted(table.partitions, key=lambda p: p.number)
        if p.type_guid == GUID_BASIC_DATA
    ]
    return counted.index(number) + 1 if number in counted else None


def rewrite_gpt_types(disk_path: Path, layout: TargetLayout, identifiers: GptIdentifiers) -> None:
    """Write *layout* over a GPT that differs from it in partition types alone.

    The backup copy goes first. Header and entries of the primary copy lie side by side
    (LBA 1 onwards) and go in one write, so that no state between them reaches the disk.
    """
    sector_size = layout.sector_size
    backup_header_lba = layout.total_sectors - 1
    backup_entries_lba = backup_header_lba - layout.entry_array_sectors
    entries_raw = _encode_gpt_entries(layout, identifiers)
    crc = zlib.crc32(entries_raw[:GPT_ENTRIES_BYTES]) & 0xFFFFFFFF
    backup_hdr = _encode_gpt_header(
        layout,
        identifiers,
        crc,
        my_lba=backup_header_lba,
        alt_lba=1,
        entries_lba=backup_entries_lba,
    )
    primary_hdr = _encode_gpt_header(
        layout, identifiers, crc, my_lba=1, alt_lba=backup_header_lba, entries_lba=2
    )
    fd = os.open(str(disk_path), os.O_RDWR)
    try:
        _pwrite_sync(fd, backup_entries_lba * sector_size, entries_raw + backup_hdr)
        _pwrite_sync(fd, sector_size, primary_hdr + entries_raw)
    finally:
        os.close(fd)


def write_gpt_in_order(
    disk_path: Path,
    layout: TargetLayout,
    identifiers: GptIdentifiers,
    *,
    hook: KillHook | None = None,
) -> None:
    """Write the 6-partition GPT in ADR-0044 §5.6's exact deciding-sector order.

    Order:
    1. Backup GPT partition entry array (``total_sectors - 1 - entry_array_sectors``)
    2. Backup GPT header (``total_sectors - 1``)
    3. Primary GPT partition entry array (LBA 2)
    4. Primary GPT header (LBA 1)
    5. Protective MBR (LBA 0) — the single deciding sector.

    Touches ZERO bytes outside the GPT table sectors and sector 0.
    """
    sector_size = layout.sector_size
    total_sectors = layout.total_sectors
    ent_sectors = layout.entry_array_sectors
    backup_header_lba = total_sectors - 1
    backup_entries_lba = backup_header_lba - ent_sectors

    entries_raw = _encode_gpt_entries(layout, identifiers)
    entries_crc = zlib.crc32(entries_raw[:GPT_ENTRIES_BYTES]) & 0xFFFFFFFF

    backup_hdr = _encode_gpt_header(
        layout,
        identifiers,
        entries_crc,
        my_lba=backup_header_lba,
        alt_lba=1,
        entries_lba=backup_entries_lba,
    )
    primary_hdr = _encode_gpt_header(
        layout,
        identifiers,
        entries_crc,
        my_lba=1,
        alt_lba=backup_header_lba,
        entries_lba=2,
    )
    protective_mbr = encode_protective_mbr(total_sectors, sector_size)

    fd = os.open(str(disk_path), os.O_RDWR)
    try:
        emit_kill_point(hook, "step5.before_backup_entries")
        _pwrite_sync(fd, backup_entries_lba * sector_size, entries_raw)
        emit_kill_point(hook, "step5.after_backup_entries")

        emit_kill_point(hook, "step5.before_backup_header")
        _pwrite_sync(fd, backup_header_lba * sector_size, backup_hdr)
        emit_kill_point(hook, "step5.after_backup_header")

        emit_kill_point(hook, "step5.before_primary_entries")
        _pwrite_sync(fd, 2 * sector_size, entries_raw)
        emit_kill_point(hook, "step5.after_primary_entries")

        emit_kill_point(hook, "step5.before_primary_header")
        _pwrite_sync(fd, 1 * sector_size, primary_hdr)
        emit_kill_point(hook, "step5.after_primary_header")

        emit_kill_point(hook, "step5.before_protective_mbr")
        _pwrite_sync(fd, 0, protective_mbr)
        emit_kill_point(hook, "step5.after_protective_mbr")
    finally:
        os.close(fd)


def rollback_gpt_in_order(
    disk_path: Path,
    saved_sector0: bytes,
    *,
    sector_size: int = 512,
    hook: KillHook | None = None,
) -> None:
    """Restore the saved MBR and clear both GPT copies in ADR-0044 §5.6's safe order.

    Order (reverse of forward):
    1. Restore saved sector 0 (LBA 0) + fsync — the single deciding sector.
    2. Clear Primary GPT header (LBA 1) + fsync.
    3. Clear Primary GPT partition entry array (LBA 2..2+ent_sectors-1) + fsync.
    4. Clear Backup GPT partition entry array + fsync.
    5. Clear Backup GPT header (``total_sectors - 1``) + fsync — the last trace of this
       conversion's GPT: once it is gone nothing is left to clear, only the state to record.
    """
    if len(saved_sector0) != sector_size:
        raise PreconditionError(
            f"saved sector 0 length ({len(saved_sector0)}) != sector_size ({sector_size})"
        )
    # Verify saved sector 0 is a valid non-protective MBR before touching the disk
    _disk_id, entries = _parse_mbr_entries(saved_sector0)
    if _is_protective_mbr_entries(entries):
        raise PreconditionError("saved sector 0 is a protective MBR, not the original DOS MBR")
    if not any(ptype != 0 and size != 0 for ptype, _start, size in entries):
        raise PreconditionError("saved sector 0 contains no partition entries")

    disk_size = get_disk_size_bytes(disk_path)
    total_sectors = disk_size // sector_size
    ent_sectors = entry_array_sectors(sector_size)
    backup_header_lba = total_sectors - 1
    backup_entries_lba = backup_header_lba - ent_sectors

    zero_sector = b"\x00" * sector_size
    zero_entries = b"\x00" * (ent_sectors * sector_size)

    fd = os.open(str(disk_path), os.O_RDWR)
    try:
        emit_kill_point(hook, "step5_rollback.before_restore_mbr")
        _pwrite_sync(fd, 0, saved_sector0)
        emit_kill_point(hook, "step5_rollback.after_restore_mbr")

        emit_kill_point(hook, "step5_rollback.before_clear_primary_header")
        _pwrite_sync(fd, 1 * sector_size, zero_sector)
        emit_kill_point(hook, "step5_rollback.after_clear_primary_header")

        emit_kill_point(hook, "step5_rollback.before_clear_primary_entries")
        _pwrite_sync(fd, 2 * sector_size, zero_entries)
        emit_kill_point(hook, "step5_rollback.after_clear_primary_entries")

        emit_kill_point(hook, "step5_rollback.before_clear_backup_entries")
        _pwrite_sync(fd, backup_entries_lba * sector_size, zero_entries)
        emit_kill_point(hook, "step5_rollback.after_clear_backup_entries")

        emit_kill_point(hook, "step5_rollback.before_clear_backup_header")
        _pwrite_sync(fd, backup_header_lba * sector_size, zero_sector)
        emit_kill_point(hook, "step5_rollback.after_clear_backup_header")
    finally:
        os.close(fd)


def has_gpt_header_with_guid(
    disk_path: Path, expected_guid: uuid.UUID, *, sector_size: int = 512
) -> bool:
    """Return True iff LBA 1 or last LBA holds a valid GPT header with *expected_guid*."""
    disk_size = get_disk_size_bytes(disk_path)
    total_sectors = disk_size // sector_size
    with disk_path.open("rb") as fh:
        for hdr_lba in (1, total_sectors - 1):
            fh.seek(hdr_lba * sector_size)
            raw = fh.read(sector_size)
            try:
                parsed = _parse_gpt_header(raw, expected_my_lba=hdr_lba)
            except TableParseError:
                continue
            if parsed[4] == expected_guid:
                return True
    return False
