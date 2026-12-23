"""Rootless host-side disk image I/O, MBR/GPT/FAT/ext4 readers, and sector diff (R1, R6).

Reads raw and QCOW2 (v2/v3, backing chains, zero and zlib-compressed clusters)
disk images directly on the host without root privileges or loop mounts:
- Partition tables: MBR (primary + EBR logical chain) and GPT (primary with
  backup header fallback and full CRC32 verification).
- FAT12/FAT16/FAT32 filesystems: pure-Python read-only parser supporting 8.3
  names, VFAT long file names (LFN), subdirectories, and corruption checks.
- ext4 filesystems: rootless ``debugfs`` extraction at partition byte offset
  (direct on raw images; temporary sparse raw conversion on QCOW2).
- Sector-by-sector diffing between two disk states using sparse allocated ranges
  so 1 TiB sparse images compare in milliseconds, tagging every changed sector
  with its partition owner (or MBR / GPT / unallocated region).
"""

from __future__ import annotations

import abc
import dataclasses
import errno
import os
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from silvasonic.test_utils.station_vm.errors import VmError

#: Standard disk logical block size in bytes.
SECTOR_SIZE: int = 512

_QCOW2_MAGIC = b"QFI\xfb"
_GPT_SIGNATURE = b"EFI PART"
_MBR_SIGNATURE = b"\x55\xaa"
_MBR_EXTENDED_TYPES: frozenset[int] = frozenset({0x05, 0x0F, 0x85})
_MBR_PROTECTIVE_GPT = 0xEE
_MAX_EBR_CHAIN = 128
_MAX_BACKING_DEPTH = 16
_MAX_FAT_PATH_DEPTH = 64

# QCOW2 L2 entry bit masks (QEMU QCOW2 spec).
_QCOW2_L2_COMPRESSED_BIT = 1 << 62
_QCOW2_L2_OFFSET_MASK = 0x00FF_FFFF_FFFF_FE00
_QCOW2_L2_ZERO_FLAG = 1

# GPT standard type GUIDs (lowercase canonical form).
GPT_TYPE_EFI_SYSTEM = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
GPT_TYPE_BASIC_DATA = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
GPT_TYPE_LINUX_FS = "0fc63daf-8483-4772-8e79-3d69d8477de4"

_DEBUGFS_UNSAFE_RE = re.compile(r'[\x00-\x1f\x7f"\\;\n\r]')


class FatError(VmError):
    """Raised when a FAT filesystem or file inside it is missing, corrupt, or truncated."""


# ── Raw & QCOW2 disk readers ──────────────────────────────────────────────────


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Coalesce overlapping or adjacent half-open byte ranges ``[start, end)``."""
    non_empty = sorted((s, e) for s, e in ranges if e > s)
    if not non_empty:
        return []
    merged: list[tuple[int, int]] = [non_empty[0]]
    for start, end in non_empty[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


class DiskReader(abc.ABC):
    """Read-only random-access view of a raw or QCOW2 disk image."""

    @property
    @abc.abstractmethod
    def path(self) -> Path:
        """Filesystem path of this disk image."""

    @property
    @abc.abstractmethod
    def format_name(self) -> Literal["raw", "qcow2"]:
        """Image container format (``"raw"`` or ``"qcow2"``)."""

    @property
    @abc.abstractmethod
    def size_bytes(self) -> int:
        """Virtual disk size in bytes."""

    @abc.abstractmethod
    def read_at(self, offset: int, length: int) -> bytes:
        """Read ``length`` bytes starting at virtual byte ``offset``."""

    @abc.abstractmethod
    def allocated_ranges(self) -> list[tuple[int, int]]:
        """Return sorted merged ``[start, end)`` byte ranges that may hold non-zero data."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release underlying file descriptors."""

    def __enter__(self) -> DiskReader:
        """Enter context manager and return this reader."""
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Close the reader on context exit."""
        self.close()


class RawDiskReader(DiskReader):
    """Direct random-access reader for a raw (possibly sparse) disk image."""

    def __init__(self, path: Path) -> None:
        """Open ``path`` read-only."""
        self._path = path
        self._fd = os.open(path, os.O_RDONLY)
        self._size = os.fstat(self._fd).st_size

    @property
    def path(self) -> Path:
        """Filesystem path of this raw image."""
        return self._path

    @property
    def format_name(self) -> Literal["raw", "qcow2"]:
        """Return ``"raw"``."""
        return "raw"

    @property
    def size_bytes(self) -> int:
        """Total byte size of the raw image."""
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        """Read ``length`` bytes from ``offset``; raises ``VmError`` past EOF."""
        if offset < 0 or length < 0:
            raise VmError(f"negative read range: offset={offset}, length={length}")
        if offset + length > self._size:
            raise VmError(
                f"read past end of {self._path}: offset={offset} length={length} size={self._size}"
            )
        if length == 0:
            return b""
        chunks: list[bytes] = []
        remaining = length
        pos = offset
        while remaining > 0:
            chunk = os.pread(self._fd, remaining, pos)
            if not chunk:
                raise VmError(f"unexpected EOF reading {self._path} at offset {pos}")
            chunks.append(chunk)
            pos += len(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def allocated_ranges(self) -> list[tuple[int, int]]:
        """Discover non-hole extents via ``SEEK_DATA``/``SEEK_HOLE`` (fallback: whole disk)."""
        if self._size == 0:
            return []
        seek_data = getattr(os, "SEEK_DATA", None)
        seek_hole = getattr(os, "SEEK_HOLE", None)
        if seek_data is None or seek_hole is None:
            return [(0, self._size)]
        ranges: list[tuple[int, int]] = []
        pos = 0
        while pos < self._size:
            try:
                data_start = os.lseek(self._fd, pos, seek_data)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                return [(0, self._size)]
            if data_start >= self._size:
                break
            try:
                hole_start = os.lseek(self._fd, data_start, seek_hole)
            except OSError:
                hole_start = self._size
            end = min(hole_start, self._size)
            if end > data_start:
                ranges.append((data_start, end))
            pos = end
        return _merge_ranges(ranges)

    def close(self) -> None:
        """Close the raw file descriptor."""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


class Qcow2DiskReader(DiskReader):
    """Pure-Python read-only QCOW2 v2/v3 reader with backing-chain and zlib support."""

    def __init__(self, path: Path, *, _depth: int = 0) -> None:
        """Open and parse a QCOW2 image and any backing file chain."""
        if _depth > _MAX_BACKING_DEPTH:
            raise VmError(f"QCOW2 backing chain exceeds {_MAX_BACKING_DEPTH} levels at {path}")
        self._path = path
        self._fd = os.open(path, os.O_RDONLY)
        self._file_size = os.fstat(self._fd).st_size
        self._backing: DiskReader | None = None
        self._l2_cache: dict[int, bytes] = {}
        try:
            self._parse_header(_depth=_depth)
        except BaseException:
            self.close()
            raise

    def _pread_exact(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self._file_size:
            raise VmError(
                f"QCOW2 read out of bounds in {self._path}: "
                f"offset={offset} length={length} file_size={self._file_size}"
            )
        chunks: list[bytes] = []
        pos = offset
        remaining = length
        while remaining > 0:
            data = os.pread(self._fd, remaining, pos)
            if not data:
                raise VmError(f"unexpected EOF in QCOW2 file {self._path} at {pos}")
            chunks.append(data)
            pos += len(data)
            remaining -= len(data)
        return b"".join(chunks)

    def _parse_header(self, *, _depth: int) -> None:
        if self._file_size < 72:
            raise VmError(f"QCOW2 image too small ({self._file_size} bytes): {self._path}")
        hdr = self._pread_exact(0, min(112, self._file_size))
        magic = hdr[0:4]
        if magic != _QCOW2_MAGIC:
            raise VmError(f"not a QCOW2 image: {self._path}")
        (
            version,
            backing_offset,
            backing_size,
            cluster_bits,
            virtual_size,
            crypt_method,
            l1_size,
            l1_table_offset,
        ) = struct.unpack_from(">IQIIQIIQ", hdr, 4)
        if version not in (2, 3):
            raise VmError(f"unsupported QCOW2 version {version} in {self._path}")
        if crypt_method != 0:
            raise VmError(f"encrypted QCOW2 images are not supported: {self._path}")
        if cluster_bits < 9 or cluster_bits > 21:
            raise VmError(f"invalid QCOW2 cluster_bits={cluster_bits} in {self._path}")
        if version == 3 and len(hdr) >= 104:
            incompatible_features = struct.unpack_from(">Q", hdr, 72)[0]
            # Bit 3 = zstd compression (not supported by this reader).
            if incompatible_features & (1 << 3):
                raise VmError(f"QCOW2 zstd compression is not supported: {self._path}")

        self._version = version
        self._cluster_bits = cluster_bits
        self._cluster_size = 1 << cluster_bits
        self._l2_entries = self._cluster_size // 8
        self._l2_bits = cluster_bits - 3
        self._virtual_size = virtual_size
        self._l1_size = l1_size
        self._l1_entries: tuple[int, ...] = (
            struct.unpack(f">{l1_size}Q", self._pread_exact(l1_table_offset, l1_size * 8))
            if l1_size > 0
            else ()
        )

        if backing_offset and backing_size:
            raw_backing = self._pread_exact(backing_offset, backing_size).decode(
                "utf-8", errors="surrogateescape"
            )
            backing_path = Path(raw_backing)
            if not backing_path.is_absolute():
                backing_path = (self._path.parent / backing_path).resolve()
            if not backing_path.is_file():
                raise VmError(f"QCOW2 backing file missing: {backing_path}")
            self._backing = open_disk_image(backing_path, _depth=_depth + 1)

    @property
    def path(self) -> Path:
        """Filesystem path of this QCOW2 image."""
        return self._path

    @property
    def format_name(self) -> Literal["raw", "qcow2"]:
        """Return ``"qcow2"``."""
        return "qcow2"

    @property
    def size_bytes(self) -> int:
        """Virtual disk size in bytes."""
        return self._virtual_size

    def _get_l2_table(self, l2_offset: int) -> bytes:
        cached = self._l2_cache.get(l2_offset)
        if cached is not None:
            return cached
        table = self._pread_exact(l2_offset, self._cluster_size)
        if len(self._l2_cache) > 256:
            self._l2_cache.clear()
        self._l2_cache[l2_offset] = table
        return table

    def _read_cluster(self, cluster_index: int) -> bytes:
        l1_index = cluster_index >> self._l2_bits
        l2_index = cluster_index & (self._l2_entries - 1)

        if l1_index >= len(self._l1_entries):
            return self._read_from_backing_or_zero(cluster_index)
        l2_offset = self._l1_entries[l1_index] & _QCOW2_L2_OFFSET_MASK
        if l2_offset == 0:
            return self._read_from_backing_or_zero(cluster_index)

        l2_table = self._get_l2_table(l2_offset)
        entry = struct.unpack_from(">Q", l2_table, l2_index * 8)[0]

        if entry & _QCOW2_L2_COMPRESSED_BIT:
            # Compressed cluster descriptor (QCOW2 spec):
            # x = 62 - (cluster_bits - 8); low x bits = host offset; next bits = extra sectors.
            x = 62 - (self._cluster_bits - 8)
            host_offset = entry & ((1 << x) - 1)
            extra_sectors = (entry >> x) & ((1 << (62 - x)) - 1)
            compressed_len = (extra_sectors + 1) * 512 - (host_offset & 511)
            comp_end = min(host_offset + compressed_len, self._file_size)
            raw_comp = self._pread_exact(host_offset, comp_end - host_offset)
            try:
                decompressed = zlib.decompress(raw_comp, -15)
            except zlib.error as exc:
                raise VmError(
                    f"failed to decompress QCOW2 cluster {cluster_index} in {self._path}: {exc}"
                ) from exc
            if len(decompressed) < self._cluster_size:
                decompressed += b"\x00" * (self._cluster_size - len(decompressed))
            return decompressed[: self._cluster_size]

        if self._version >= 3 and (entry & _QCOW2_L2_ZERO_FLAG):
            return b"\x00" * self._cluster_size

        host_cluster_offset = entry & _QCOW2_L2_OFFSET_MASK
        if host_cluster_offset == 0:
            return self._read_from_backing_or_zero(cluster_index)

        return self._pread_exact(host_cluster_offset, self._cluster_size)

    def _read_from_backing_or_zero(self, cluster_index: int) -> bytes:
        if self._backing is None:
            return b"\x00" * self._cluster_size
        start = cluster_index * self._cluster_size
        if start >= self._backing.size_bytes:
            return b"\x00" * self._cluster_size
        avail = min(self._cluster_size, self._backing.size_bytes - start)
        data = self._backing.read_at(start, avail)
        if avail < self._cluster_size:
            data += b"\x00" * (self._cluster_size - avail)
        return data

    def read_at(self, offset: int, length: int) -> bytes:
        """Read ``length`` virtual bytes starting at ``offset``."""
        if offset < 0 or length < 0:
            raise VmError(f"negative read range: offset={offset}, length={length}")
        if offset + length > self._virtual_size:
            raise VmError(
                f"read past end of QCOW2 {self._path}: "
                f"offset={offset} length={length} virtual_size={self._virtual_size}"
            )
        if length == 0:
            return b""
        out = bytearray()
        pos = offset
        remaining = length
        while remaining > 0:
            cluster_index = pos >> self._cluster_bits
            in_cluster = pos & (self._cluster_size - 1)
            take = min(remaining, self._cluster_size - in_cluster)
            cluster = self._read_cluster(cluster_index)
            out.extend(cluster[in_cluster : in_cluster + take])
            pos += take
            remaining -= take
        return bytes(out)

    def allocated_ranges(self) -> list[tuple[int, int]]:
        """Return merged allocated cluster byte ranges across this image and its backing chain."""
        ranges: list[tuple[int, int]] = []
        if self._backing is not None:
            for s, e in self._backing.allocated_ranges():
                clamped_e = min(e, self._virtual_size)
                if clamped_e > s:
                    ranges.append((s, clamped_e))

        for l1_index, l1_entry in enumerate(self._l1_entries):
            l2_offset = l1_entry & _QCOW2_L2_OFFSET_MASK
            if l2_offset == 0:
                continue
            l2_table = self._get_l2_table(l2_offset)
            base_cluster = l1_index << self._l2_bits
            for l2_index in range(self._l2_entries):
                entry = struct.unpack_from(">Q", l2_table, l2_index * 8)[0]
                if entry == 0:
                    continue
                is_compressed = bool(entry & _QCOW2_L2_COMPRESSED_BIT)
                is_zero = (not is_compressed) and self._version >= 3 and bool(entry & 1)
                has_offset = bool(entry & _QCOW2_L2_OFFSET_MASK)
                if is_compressed or is_zero or has_offset:
                    start = (base_cluster + l2_index) * self._cluster_size
                    if start >= self._virtual_size:
                        break
                    end = min(start + self._cluster_size, self._virtual_size)
                    ranges.append((start, end))
        return _merge_ranges(ranges)

    def close(self) -> None:
        """Close this QCOW2 file descriptor and any backing reader."""
        if self._backing is not None:
            self._backing.close()
            self._backing = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


def detect_disk_format(path: Path) -> Literal["raw", "qcow2"]:
    """Inspect the first 4 bytes of ``path`` to distinguish QCOW2 from raw images."""
    if not path.is_file():
        raise VmError(f"disk image not found: {path}")
    with path.open("rb") as fh:
        magic = fh.read(4)
    return "qcow2" if magic == _QCOW2_MAGIC else "raw"


def open_disk_image(path: Path, *, _depth: int = 0) -> DiskReader:
    """Open a raw or QCOW2 disk image read-only without root privileges."""
    fmt = detect_disk_format(path)
    if fmt == "qcow2":
        return Qcow2DiskReader(path, _depth=_depth)
    return RawDiskReader(path)


# ── Partition tables (MBR + GPT) ──────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class PartitionEntry:
    """One partition parsed from an MBR or GPT table."""

    index: int
    first_lba: int
    last_lba: int
    sector_count: int
    type_code: int | None
    type_guid: str | None
    partuuid: str
    label: str | None

    @property
    def start_bytes(self) -> int:
        """Byte offset of this partition from the start of the disk."""
        return self.first_lba * SECTOR_SIZE

    @property
    def size_bytes(self) -> int:
        """Partition length in bytes."""
        return self.sector_count * SECTOR_SIZE


@dataclasses.dataclass(frozen=True)
class PartitionTable:
    """Parsed MBR or GPT partition table of a disk image."""

    scheme: Literal["mbr", "gpt"]
    disk_id: str
    disk_size_bytes: int
    sector_size: int
    partitions: tuple[PartitionEntry, ...]
    gpt_first_usable_lba: int | None = None
    gpt_last_usable_lba: int | None = None

    def find_partition(self, selector: int | str) -> PartitionEntry:
        """Locate a partition by 1-based index or case-sensitive GPT label."""
        if isinstance(selector, int):
            for entry in self.partitions:
                if entry.index == selector:
                    return entry
            raise VmError(f"partition {selector} not found in {self.scheme} table")
        for entry in self.partitions:
            if entry.label == selector:
                return entry
        raise VmError(f"partition with label {selector!r} not found in {self.scheme} table")


def _format_mixed_endian_guid(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=raw))


def _decode_gpt_name(raw_72: bytes) -> str:
    text = raw_72.decode("utf-16-le", errors="replace")
    return text.split("\x00", 1)[0]


def _validate_partition_bounds(
    first_lba: int, last_lba: int, total_sectors: int, desc: str
) -> None:
    if first_lba < 0 or last_lba < first_lba or last_lba >= total_sectors:
        raise VmError(
            f"{desc} extends past end of truncated disk image "
            f"(lba {first_lba}..{last_lba}, disk has {total_sectors} sectors)"
        )


def _try_parse_gpt_at(reader: DiskReader, header_lba: int) -> PartitionTable | None:
    total_sectors = reader.size_bytes // SECTOR_SIZE
    if header_lba < 0 or header_lba >= total_sectors:
        return None
    sector = reader.read_at(header_lba * SECTOR_SIZE, SECTOR_SIZE)
    if sector[0:8] != _GPT_SIGNATURE:
        return None
    header_size, header_crc = struct.unpack_from("<II", sector, 12)
    if header_size < 92 or header_size > SECTOR_SIZE:
        return None
    header_for_crc = bytearray(sector[:header_size])
    struct.pack_into("<I", header_for_crc, 16, 0)
    if (zlib.crc32(header_for_crc) & 0xFFFFFFFF) != header_crc:
        return None

    my_lba, _alt_lba, first_usable, last_usable = struct.unpack_from("<QQQQ", sector, 24)
    if my_lba != header_lba:
        return None
    disk_guid = _format_mixed_endian_guid(sector[56:72])
    entry_lba, num_entries, entry_size, array_crc = struct.unpack_from("<QIII", sector, 72)
    if entry_size < 128 or entry_size > 4096 or num_entries == 0 or num_entries > 4096:
        return None
    array_bytes_len = num_entries * entry_size
    array_offset = entry_lba * SECTOR_SIZE
    if array_offset + array_bytes_len > reader.size_bytes:
        return None
    array = reader.read_at(array_offset, array_bytes_len)
    if (zlib.crc32(array) & 0xFFFFFFFF) != array_crc:
        return None

    partitions: list[PartitionEntry] = []
    zero_guid = b"\x00" * 16
    for idx in range(num_entries):
        off = idx * entry_size
        type_raw = array[off : off + 16]
        if type_raw == zero_guid:
            continue
        part_raw = array[off + 16 : off + 32]
        first_lba, last_lba = struct.unpack_from("<QQ", array, off + 32)
        _validate_partition_bounds(first_lba, last_lba, total_sectors, f"GPT partition {idx + 1}")
        label = _decode_gpt_name(array[off + 56 : off + 128]) or None
        partitions.append(
            PartitionEntry(
                index=idx + 1,
                first_lba=first_lba,
                last_lba=last_lba,
                sector_count=last_lba - first_lba + 1,
                type_code=None,
                type_guid=_format_mixed_endian_guid(type_raw),
                partuuid=_format_mixed_endian_guid(part_raw),
                label=label,
            )
        )

    return PartitionTable(
        scheme="gpt",
        disk_id=disk_guid,
        disk_size_bytes=reader.size_bytes,
        sector_size=SECTOR_SIZE,
        partitions=tuple(partitions),
        gpt_first_usable_lba=first_usable,
        gpt_last_usable_lba=last_usable,
    )


def _parse_mbr(reader: DiskReader, mbr_sector: bytes) -> PartitionTable:
    total_sectors = reader.size_bytes // SECTOR_SIZE
    disk_id_int = struct.unpack_from("<I", mbr_sector, 440)[0]
    disk_id_hex = f"{disk_id_int:08x}"

    raw_entries: list[tuple[int, int, int, int]] = []
    for idx in range(4):
        off = 446 + idx * 16
        ptype = mbr_sector[off + 4]
        first_lba, sector_count = struct.unpack_from("<II", mbr_sector, off + 8)
        raw_entries.append((idx + 1, ptype, first_lba, sector_count))

    # Protective MBR -> GPT (ADR-0044 §5.6, A-27).
    if any(ptype == _MBR_PROTECTIVE_GPT and count > 0 for _, ptype, _, count in raw_entries):
        primary = _try_parse_gpt_at(reader, 1)
        if primary is not None:
            return primary
        backup = _try_parse_gpt_at(reader, total_sectors - 1) if total_sectors >= 2 else None
        if backup is not None:
            return backup
        raise VmError(
            f"protective MBR present but neither primary nor backup GPT is valid: {reader.path}"
        )

    partitions: list[PartitionEntry] = []
    extended_base: int | None = None
    for slot, ptype, first_lba, sector_count in raw_entries:
        if ptype == 0 or sector_count == 0:
            continue
        last_lba = first_lba + sector_count - 1
        _validate_partition_bounds(first_lba, last_lba, total_sectors, f"MBR partition {slot}")
        if ptype in _MBR_EXTENDED_TYPES:
            if extended_base is None:
                extended_base = first_lba
            continue
        partitions.append(
            PartitionEntry(
                index=slot,
                first_lba=first_lba,
                last_lba=last_lba,
                sector_count=sector_count,
                type_code=ptype,
                type_guid=None,
                partuuid=f"{disk_id_hex}-{slot:02x}",
                label=None,
            )
        )

    if extended_base is not None:
        ebr_lba = extended_base
        visited: set[int] = set()
        logical_idx = 5
        while True:
            if ebr_lba in visited:
                raise VmError(f"EBR chain cycle detected at LBA {ebr_lba} in {reader.path}")
            if len(visited) >= _MAX_EBR_CHAIN:
                raise VmError(f"EBR chain exceeds {_MAX_EBR_CHAIN} entries in {reader.path}")
            visited.add(ebr_lba)
            if ebr_lba >= total_sectors:
                raise VmError(f"EBR at LBA {ebr_lba} past end of truncated disk {reader.path}")
            ebr = reader.read_at(ebr_lba * SECTOR_SIZE, SECTOR_SIZE)
            if ebr[510:512] != _MBR_SIGNATURE:
                raise VmError(f"invalid EBR signature at LBA {ebr_lba} in {reader.path}")

            # Entry 0: logical partition relative to current EBR.
            l_type = ebr[446 + 4]
            l_rel_lba, l_count = struct.unpack_from("<II", ebr, 446 + 8)
            if l_type != 0 and l_count > 0:
                l_first = ebr_lba + l_rel_lba
                l_last = l_first + l_count - 1
                _validate_partition_bounds(
                    l_first, l_last, total_sectors, f"MBR logical partition {logical_idx}"
                )
                partitions.append(
                    PartitionEntry(
                        index=logical_idx,
                        first_lba=l_first,
                        last_lba=l_last,
                        sector_count=l_count,
                        type_code=l_type,
                        type_guid=None,
                        partuuid=f"{disk_id_hex}-{logical_idx:02x}",
                        label=None,
                    )
                )
                logical_idx += 1

            # Entry 1: next EBR relative to extended_base.
            n_type = ebr[462 + 4]
            n_rel_lba, n_count = struct.unpack_from("<II", ebr, 462 + 8)
            if n_type == 0 or n_count == 0:
                break
            ebr_lba = extended_base + n_rel_lba

    return PartitionTable(
        scheme="mbr",
        disk_id=disk_id_hex,
        disk_size_bytes=reader.size_bytes,
        sector_size=SECTOR_SIZE,
        partitions=tuple(partitions),
    )


def read_partition_table(disk: Path | DiskReader) -> PartitionTable:
    """Parse MBR or GPT directly from ``disk`` without any sidecar metadata."""
    if isinstance(disk, Path):
        with open_disk_image(disk) as reader:
            return read_partition_table(reader)
    if disk.size_bytes < SECTOR_SIZE:
        raise VmError(
            f"disk image too small ({disk.size_bytes} bytes, need >= {SECTOR_SIZE}): {disk.path}"
        )
    mbr = disk.read_at(0, SECTOR_SIZE)
    if mbr[510:512] != _MBR_SIGNATURE:
        raise VmError(f"missing MBR 0x55AA signature at sector 0 of {disk.path}")
    return _parse_mbr(disk, mbr)


# ── Pure-Python FAT12 / FAT16 / FAT32 reader ──────────────────────────────────


@dataclasses.dataclass(frozen=True)
class FatDirEntry:
    """One file or directory entry inside a FAT filesystem."""

    name: str
    is_dir: bool
    first_cluster: int
    size_bytes: int


def _lfn_checksum(short_11: bytes) -> int:
    chk = 0
    for b in short_11:
        chk = (((chk & 1) << 7) + (chk >> 1) + b) & 0xFF
    return chk


def _decode_short_name(short_11: bytes, nt_res: int) -> str:
    base = short_11[0:8].rstrip(b" ").decode("ascii", errors="replace")
    ext = short_11[8:11].rstrip(b" ").decode("ascii", errors="replace")
    if nt_res & 0x08:
        base = base.lower()
    if nt_res & 0x10:
        ext = ext.lower()
    return f"{base}.{ext}" if ext else base


def _decode_lfn_fragment(entry: bytes) -> str:
    raw = entry[1:11] + entry[14:26] + entry[28:32]
    chars: list[str] = []
    for idx in range(0, len(raw), 2):
        code = struct.unpack_from("<H", raw, idx)[0]
        if code in (0x0000, 0xFFFF):
            break
        chars.append(chr(code))
    return "".join(chars)


class FatFilesystem:
    """Pure-Python read-only FAT12/FAT16/FAT32 filesystem parser on a ``DiskReader``."""

    def __init__(self, reader: DiskReader, *, offset_bytes: int, size_bytes: int) -> None:
        """Validate the BIOS Parameter Block and initialize FAT geometry."""
        self._reader = reader
        self._offset = offset_bytes
        self._size = size_bytes
        if size_bytes < SECTOR_SIZE or offset_bytes + size_bytes > reader.size_bytes:
            raise FatError(
                f"FAT partition out of bounds (offset={offset_bytes}, size={size_bytes})"
            )
        bpb = reader.read_at(offset_bytes, SECTOR_SIZE)
        if bpb[510:512] != _MBR_SIGNATURE:
            raise FatError("FAT boot sector missing 0x55AA signature")
        if bpb[0] not in (0xEB, 0xE9):
            raise FatError(f"FAT boot sector invalid jump opcode: 0x{bpb[0]:02x}")

        bytes_per_sec = struct.unpack_from("<H", bpb, 11)[0]
        sec_per_clus = bpb[13]
        rsvd_sec = struct.unpack_from("<H", bpb, 14)[0]
        num_fats = bpb[16]
        root_ent_cnt = struct.unpack_from("<H", bpb, 17)[0]
        tot_sec16 = struct.unpack_from("<H", bpb, 19)[0]
        fat_sz16 = struct.unpack_from("<H", bpb, 22)[0]
        tot_sec32 = struct.unpack_from("<I", bpb, 32)[0]

        if bytes_per_sec not in (512, 1024, 2048, 4096):
            raise FatError(f"invalid FAT bytes_per_sector={bytes_per_sec}")
        if sec_per_clus == 0 or (sec_per_clus & (sec_per_clus - 1)) != 0:
            raise FatError(f"invalid FAT sectors_per_cluster={sec_per_clus}")
        if rsvd_sec == 0 or num_fats == 0 or num_fats > 4:
            raise FatError(f"invalid FAT geometry: reserved={rsvd_sec}, num_fats={num_fats}")

        fat_sz = fat_sz16 if fat_sz16 != 0 else struct.unpack_from("<I", bpb, 36)[0]
        tot_sec = tot_sec16 if tot_sec16 != 0 else tot_sec32
        if fat_sz == 0 or tot_sec == 0:
            raise FatError(f"invalid FAT sizes: fat_sz={fat_sz}, tot_sec={tot_sec}")

        root_dir_sectors = ((root_ent_cnt * 32) + (bytes_per_sec - 1)) // bytes_per_sec
        first_data_sector = rsvd_sec + (num_fats * fat_sz) + root_dir_sectors
        if first_data_sector >= tot_sec:
            raise FatError("FAT data region starts past partition end")

        data_sectors = tot_sec - first_data_sector
        cluster_count = data_sectors // sec_per_clus
        if cluster_count < 4085:
            fat_type = 12
        elif cluster_count < 65525:
            fat_type = 16
        else:
            fat_type = 32

        fat_region_end = (rsvd_sec + num_fats * fat_sz) * bytes_per_sec
        if fat_region_end > size_bytes:
            raise FatError("FAT table extends past partition boundary")

        self.fat_type: Literal[12, 16, 32] = fat_type
        self._bytes_per_sec = bytes_per_sec
        self._sec_per_clus = sec_per_clus
        self._cluster_bytes = bytes_per_sec * sec_per_clus
        self._fat_offset = offset_bytes + rsvd_sec * bytes_per_sec
        self._fat_size_bytes = fat_sz * bytes_per_sec
        self._root_dir_offset = offset_bytes + (rsvd_sec + num_fats * fat_sz) * bytes_per_sec
        self._root_dir_bytes = root_dir_sectors * bytes_per_sec
        self._data_offset = offset_bytes + first_data_sector * bytes_per_sec
        self._max_cluster = cluster_count + 1
        self._root_cluster = struct.unpack_from("<I", bpb, 44)[0] if fat_type == 32 else 0
        if fat_type == 32 and (self._root_cluster < 2 or self._root_cluster > self._max_cluster):
            raise FatError(f"invalid FAT32 root cluster {self._root_cluster}")

    def _next_cluster(self, cluster: int) -> int | None:
        if cluster < 2 or cluster > self._max_cluster:
            raise FatError(f"FAT cluster {cluster} out of range (max {self._max_cluster})")
        if self.fat_type == 12:
            fat_off = cluster + (cluster // 2)
            if fat_off + 2 > self._fat_size_bytes:
                raise FatError(f"FAT12 entry for cluster {cluster} truncated")
            val = struct.unpack_from("<H", self._reader.read_at(self._fat_offset + fat_off, 2), 0)[
                0
            ]
            nxt = (val >> 4) if (cluster & 1) else (val & 0x0FFF)
            if nxt >= 0xFF8:
                return None
            if nxt in (0, 1, 0xFF7):
                raise FatError(f"corrupt FAT12 cluster chain value 0x{nxt:x} at cluster {cluster}")
            return nxt
        if self.fat_type == 16:
            fat_off = cluster * 2
            if fat_off + 2 > self._fat_size_bytes:
                raise FatError(f"FAT16 entry for cluster {cluster} truncated")
            nxt = struct.unpack_from("<H", self._reader.read_at(self._fat_offset + fat_off, 2), 0)[
                0
            ]
            if nxt >= 0xFFF8:
                return None
            if nxt in (0, 1, 0xFFF7):
                raise FatError(f"corrupt FAT16 cluster chain value 0x{nxt:x} at cluster {cluster}")
            return nxt
        fat_off = cluster * 4
        if fat_off + 4 > self._fat_size_bytes:
            raise FatError(f"FAT32 entry for cluster {cluster} truncated")
        nxt = (
            struct.unpack_from("<I", self._reader.read_at(self._fat_offset + fat_off, 4), 0)[0]
            & 0x0FFF_FFFF
        )
        if nxt >= 0x0FFF_FFF8:
            return None
        if nxt in (0, 1, 0x0FFF_FFF7):
            raise FatError(f"corrupt FAT32 cluster chain value 0x{nxt:x} at cluster {cluster}")
        return nxt

    def _read_cluster_chain(self, start_cluster: int, *, expected_size: int | None = None) -> bytes:
        if start_cluster == 0:
            if expected_size and expected_size > 0:
                raise FatError(f"non-empty file (size={expected_size}) has start_cluster=0")
            return b""
        chunks: list[bytes] = []
        visited: set[int] = set()
        cluster: int | None = start_cluster
        collected = 0
        part_end = self._offset + self._size
        while cluster is not None:
            if cluster in visited:
                raise FatError(f"corrupt FAT cluster loop detected at cluster {cluster}")
            visited.add(cluster)
            if cluster < 2 or cluster > self._max_cluster:
                raise FatError(f"FAT cluster {cluster} out of bounds (max {self._max_cluster})")
            disk_off = self._data_offset + (cluster - 2) * self._cluster_bytes
            if disk_off + self._cluster_bytes > part_end:
                raise FatError(f"FAT cluster {cluster} extends past truncated partition")
            chunks.append(self._reader.read_at(disk_off, self._cluster_bytes))
            collected += self._cluster_bytes
            if expected_size is not None and collected >= expected_size:
                break
            cluster = self._next_cluster(cluster)
        data = b"".join(chunks)
        if expected_size is not None:
            if len(data) < expected_size:
                raise FatError(
                    f"truncated FAT file: cluster chain holds {len(data)} bytes, "
                    f"directory entry declares {expected_size}"
                )
            return data[:expected_size]
        return data

    def _parse_directory(self, raw: bytes) -> list[FatDirEntry]:
        entries: list[FatDirEntry] = []
        lfn_parts: dict[int, str] = {}
        lfn_checksum: int | None = None
        for off in range(0, len(raw) - 31, 32):
            rec = raw[off : off + 32]
            first = rec[0]
            if first == 0x00:
                break
            if first == 0xE5:
                lfn_parts.clear()
                lfn_checksum = None
                continue
            attr = rec[11]
            if attr == 0x0F:
                seq = first & 0x1F
                if first & 0x40:
                    lfn_parts.clear()
                    lfn_checksum = rec[13]
                if lfn_checksum == rec[13] and seq >= 1:
                    lfn_parts[seq] = _decode_lfn_fragment(rec)
                else:
                    lfn_parts.clear()
                    lfn_checksum = None
                continue
            if attr & 0x08:  # Volume label
                lfn_parts.clear()
                lfn_checksum = None
                continue
            short_11 = rec[0:11]
            if lfn_parts and lfn_checksum == _lfn_checksum(short_11):
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts))
            else:
                name = _decode_short_name(short_11, rec[12])
            lfn_parts.clear()
            lfn_checksum = None
            if name in (".", ".."):
                continue
            clus_hi = struct.unpack_from("<H", rec, 20)[0] if self.fat_type == 32 else 0
            clus_lo = struct.unpack_from("<H", rec, 26)[0]
            first_cluster = (clus_hi << 16) | clus_lo
            file_size = struct.unpack_from("<I", rec, 28)[0]
            entries.append(
                FatDirEntry(
                    name=name,
                    is_dir=bool(attr & 0x10),
                    first_cluster=first_cluster,
                    size_bytes=file_size,
                )
            )
        return entries

    def list_dir(self, path: str = "/") -> list[FatDirEntry]:
        """List entries in directory ``path`` (case-insensitive)."""
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) > _MAX_FAT_PATH_DEPTH:
            raise FatError(f"FAT path depth exceeds {_MAX_FAT_PATH_DEPTH}: {path!r}")
        if self.fat_type == 32:
            raw = self._read_cluster_chain(self._root_cluster)
        else:
            raw = self._reader.read_at(self._root_dir_offset, self._root_dir_bytes)
        entries = self._parse_directory(raw)
        for seg in parts:
            seg_lower = seg.lower()
            match = next((e for e in entries if e.name.lower() == seg_lower), None)
            if match is None:
                raise FatError(f"FAT directory not found: {path!r}")
            if not match.is_dir:
                raise FatError(f"FAT path component is not a directory: {seg!r} in {path!r}")
            raw = self._read_cluster_chain(match.first_cluster)
            entries = self._parse_directory(raw)
        return entries

    def read_file(self, path: str) -> bytes:
        """Read the complete raw bytes of file ``path`` (case-insensitive)."""
        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            raise FatError(f"FAT file path is empty: {path!r}")
        parent = "/".join(parts[:-1])
        target = parts[-1].lower()
        entries = self.list_dir(parent)
        match = next((e for e in entries if e.name.lower() == target), None)
        if match is None:
            raise FatError(f"FAT file not found: {path!r}")
        if match.is_dir:
            raise FatError(f"FAT path is a directory, not a file: {path!r}")
        return self._read_cluster_chain(match.first_cluster, expected_size=match.size_bytes)

    def file_exists(self, path: str) -> bool:
        """Return True iff ``path`` exists as a regular file inside this FAT volume."""
        try:
            parts = [p for p in path.strip("/").split("/") if p]
            if not parts:
                return False
            entries = self.list_dir("/".join(parts[:-1]))
            target = parts[-1].lower()
            return any((not e.is_dir) and e.name.lower() == target for e in entries)
        except FatError:
            return False


def is_fat_partition(reader: DiskReader, entry: PartitionEntry) -> bool:
    """Return True iff ``entry`` contains a readable FAT12/FAT16/FAT32 boot sector."""
    try:
        FatFilesystem(reader, offset_bytes=entry.start_bytes, size_bytes=entry.size_bytes)
    except FatError, VmError:
        return False
    return True


def read_fat_file(disk: Path | DiskReader, partition: int | str, file_path: str) -> bytes:
    """Read ``file_path`` from FAT ``partition`` (1-based index or GPT label) without root."""
    if isinstance(disk, Path):
        with open_disk_image(disk) as reader:
            return read_fat_file(reader, partition, file_path)
    table = read_partition_table(disk)
    entry = table.find_partition(partition)
    fs = FatFilesystem(disk, offset_bytes=entry.start_bytes, size_bytes=entry.size_bytes)
    return fs.read_file(file_path)


def list_fat_dir(
    disk: Path | DiskReader, partition: int | str, dir_path: str = "/"
) -> list[FatDirEntry]:
    """List directory ``dir_path`` inside FAT ``partition`` without root."""
    if isinstance(disk, Path):
        with open_disk_image(disk) as reader:
            return list_fat_dir(reader, partition, dir_path)
    table = read_partition_table(disk)
    entry = table.find_partition(partition)
    fs = FatFilesystem(disk, offset_bytes=entry.start_bytes, size_bytes=entry.size_bytes)
    return fs.list_dir(dir_path)


# ── Rootless ext4 file reader (debugfs) ───────────────────────────────────────


def _validate_debugfs_path(file_path: str) -> str:
    cleaned = file_path.strip()
    if not cleaned:
        raise VmError("ext4 file path must not be empty")
    if _DEBUGFS_UNSAFE_RE.search(cleaned):
        raise VmError(f"ext4 file path contains unsafe characters: {file_path!r}")
    return cleaned if cleaned.startswith("/") else f"/{cleaned}"


def read_ext4_file(
    disk_path: Path,
    partition: int | str,
    file_path: str,
    *,
    work_dir: Path | None = None,
) -> bytes:
    """Read one regular file from an ext4 partition without root via ``debugfs``.

    On raw images, ``debugfs`` opens ``<disk_path>?offset=<start_bytes>``
    directly with zero copy. On QCOW2 images, converts to a temporary sparse raw
    image inside ``work_dir`` (or ``disk_path.parent``) and removes it on return.
    """
    debugfs = shutil.which("debugfs")
    if debugfs is None:
        raise VmError("debugfs (e2fsprogs) is required to read ext4 files without root")
    norm_path = _validate_debugfs_path(file_path)
    table = read_partition_table(disk_path)
    entry = table.find_partition(partition)

    scratch_base = work_dir if work_dir is not None else disk_path.parent
    scratch_base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch_base, prefix=".ext4read-") as td:
        td_path = Path(td)
        if detect_disk_format(disk_path) == "qcow2":
            qemu_img = shutil.which("qemu-img")
            if qemu_img is None:
                raise VmError("qemu-img is required to inspect ext4 inside a QCOW2 image")
            raw_target = td_path / "sparse.raw"
            conv = subprocess.run(
                [qemu_img, "convert", "-f", "qcow2", "-O", "raw", str(disk_path), str(raw_target)],
                capture_output=True,
                text=True,
                timeout=300.0,
                check=False,
            )
            if conv.returncode != 0:
                raise VmError(f"qemu-img convert failed for {disk_path}: {conv.stderr.strip()}")
        else:
            raw_target = disk_path

        spec = f"{raw_target}?offset={entry.start_bytes}"
        stat_res = subprocess.run(
            [debugfs, "-R", f'stat "{norm_path}"', spec],
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
        if "Type: regular" not in stat_res.stdout:
            raise VmError(
                f"ext4 file not found or not regular ({norm_path} on partition {partition}): "
                f"{stat_res.stderr.strip() or stat_res.stdout.strip()}"
            )

        out_file = td_path / "dumped.bin"
        dump_res = subprocess.run(
            [debugfs, "-R", f'dump "{norm_path}" "{out_file}"', spec],
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if dump_res.returncode != 0 or not out_file.is_file():
            raise VmError(
                f"debugfs dump failed for {norm_path} on partition {partition}: "
                f"{dump_res.stderr.strip()}"
            )
        return out_file.read_bytes()


# ── Sector-by-sector disk diff with partition ownership ───────────────────────


@dataclasses.dataclass(frozen=True)
class SectorOwner:
    """Partition or table region that owns a given LBA."""

    kind: Literal["mbr", "gpt_primary", "gpt_backup", "partition", "unallocated"]
    partition_index: int | None
    label: str | None
    partition_lba: int | None

    @property
    def display_key(self) -> str:
        """Stable grouping key for reporting changed sectors by region/partition."""
        if self.kind == "partition":
            return self.label if self.label else f"p{self.partition_index}"
        return self.kind


@dataclasses.dataclass(frozen=True)
class SectorDiff:
    """One 512-byte sector that differs between two disk image states."""

    lba: int
    before_owner: SectorOwner
    after_owner: SectorOwner


@dataclasses.dataclass(frozen=True)
class DiskSectorDiff:
    """Complete sector-by-sector comparison between two disk states."""

    sector_size: int
    disk_size_bytes: int
    sectors: tuple[SectorDiff, ...]

    @property
    def total_changed_sectors(self) -> int:
        """Total number of differing sectors."""
        return len(self.sectors)

    @property
    def changed_lbas(self) -> tuple[int, ...]:
        """Sorted tuple of differing sector LBAs."""
        return tuple(s.lba for s in self.sectors)

    def sectors_by_partition(self, *, use_after: bool = True) -> dict[str, tuple[int, ...]]:
        """Group changed LBAs by partition label/index or metadata region."""
        grouped: dict[str, list[int]] = {}
        for item in self.sectors:
            owner = item.after_owner if use_after else item.before_owner
            grouped.setdefault(owner.display_key, []).append(item.lba)
        return {k: tuple(v) for k, v in sorted(grouped.items())}


def classify_sector(table: PartitionTable | None, lba: int) -> SectorOwner:
    """Map ``lba`` to MBR, GPT primary/backup metadata, a partition, or unallocated space."""
    if lba == 0:
        return SectorOwner("mbr", None, None, 0)
    if table is None:
        return SectorOwner("unallocated", None, None, None)
    for part in table.partitions:
        if part.first_lba <= lba <= part.last_lba:
            return SectorOwner("partition", part.index, part.label, lba - part.first_lba)
    if table.scheme == "gpt":
        if table.gpt_first_usable_lba is not None and 1 <= lba < table.gpt_first_usable_lba:
            return SectorOwner("gpt_primary", None, None, None)
        if table.gpt_last_usable_lba is not None and lba > table.gpt_last_usable_lba:
            return SectorOwner("gpt_backup", None, None, None)
    return SectorOwner("unallocated", None, None, None)


def _try_read_table(reader: DiskReader) -> PartitionTable | None:
    try:
        return read_partition_table(reader)
    except VmError:
        return None


def _iter_aligned_chunks(
    ranges: list[tuple[int, int]],
    *,
    sector_size: int,
    max_chunk_bytes: int = 1024 * 1024,
) -> Iterator[tuple[int, int]]:
    aligned: list[tuple[int, int]] = []
    for start, end in ranges:
        s = (start // sector_size) * sector_size
        e = ((end + sector_size - 1) // sector_size) * sector_size
        aligned.append((s, e))
    for start, end in _merge_ranges(aligned):
        pos = start
        while pos < end:
            step = min(max_chunk_bytes, end - pos)
            yield pos, step
            pos += step


def copy_sparse_file(src: Path, dst: Path, *, chunk_bytes: int = 4 * 1024 * 1024) -> Path:
    """Copy ``src`` to ``dst`` while preserving sparse holes on any filesystem (M3).

    Uses ``SEEK_DATA``/``SEEK_HOLE`` via :class:`RawDiskReader` and skips
    all-zero 4 KiB blocks when writing so a 1 TiB sparse image never turns
    dense on non-reflink filesystems such as ext4.
    """
    if chunk_bytes <= 0:
        raise VmError(f"chunk_bytes must be > 0, got {chunk_bytes}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    block = 4096
    zero_block = b"\x00" * block
    with RawDiskReader(src) as reader:
        total = reader.size_bytes
        ranges = reader.allocated_ranges()
        dst_fd = os.open(dst, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
        try:
            os.ftruncate(dst_fd, total)
            for start, end in ranges:
                pos = start
                while pos < end:
                    step = min(chunk_bytes, end - pos)
                    data = reader.read_at(pos, step)
                    if any(data):
                        for rel in range(0, len(data), block):
                            piece = data[rel : rel + block]
                            if piece != zero_block and any(piece):
                                os.pwrite(dst_fd, piece, pos + rel)
                    pos += step
        except BaseException:
            os.close(dst_fd)
            dst.unlink(missing_ok=True)
            raise
        os.close(dst_fd)
    return dst


def diff_disk_sectors(
    before_path: Path,
    after_path: Path,
    *,
    sector_size: int = SECTOR_SIZE,
) -> DiskSectorDiff:
    """Compare two disk image states sector-by-sector using sparse allocated ranges (R6).

    Works on raw and QCOW2 images of any size (including 1 TiB sparse images)
    without root, attributing every changed sector to its before/after partition.
    """
    if sector_size <= 0 or sector_size % SECTOR_SIZE != 0:
        raise VmError(f"sector_size must be a positive multiple of {SECTOR_SIZE}: {sector_size}")
    with open_disk_image(before_path) as before_rd, open_disk_image(after_path) as after_rd:
        if before_rd.size_bytes != after_rd.size_bytes:
            raise VmError(
                f"disk sizes differ: {before_path} ({before_rd.size_bytes} B) vs "
                f"{after_path} ({after_rd.size_bytes} B)"
            )
        before_table = _try_read_table(before_rd)
        after_table = _try_read_table(after_rd)

        combined_ranges = _merge_ranges(before_rd.allocated_ranges() + after_rd.allocated_ranges())
        diffs: list[SectorDiff] = []
        disk_size = before_rd.size_bytes
        for chunk_off, chunk_len in _iter_aligned_chunks(combined_ranges, sector_size=sector_size):
            effective_len = min(chunk_len, disk_size - chunk_off)
            b_bytes = before_rd.read_at(chunk_off, effective_len)
            a_bytes = after_rd.read_at(chunk_off, effective_len)
            if b_bytes == a_bytes:
                continue
            for rel in range(0, effective_len, sector_size):
                if b_bytes[rel : rel + sector_size] != a_bytes[rel : rel + sector_size]:
                    lba = (chunk_off + rel) // sector_size
                    diffs.append(
                        SectorDiff(
                            lba=lba,
                            before_owner=classify_sector(before_table, lba),
                            after_owner=classify_sector(after_table, lba),
                        )
                    )

        return DiskSectorDiff(
            sector_size=sector_size,
            disk_size_bytes=disk_size,
            sectors=tuple(diffs),
        )


__all__ = [
    "GPT_TYPE_BASIC_DATA",
    "GPT_TYPE_EFI_SYSTEM",
    "GPT_TYPE_LINUX_FS",
    "SECTOR_SIZE",
    "DiskReader",
    "DiskSectorDiff",
    "FatDirEntry",
    "FatError",
    "FatFilesystem",
    "PartitionEntry",
    "PartitionTable",
    "Qcow2DiskReader",
    "RawDiskReader",
    "SectorDiff",
    "SectorOwner",
    "classify_sector",
    "copy_sparse_file",
    "detect_disk_format",
    "diff_disk_sectors",
    "is_fat_partition",
    "list_fat_dir",
    "open_disk_image",
    "read_ext4_file",
    "read_fat_file",
    "read_partition_table",
]
