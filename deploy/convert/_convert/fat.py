"""Pure-Python FAT32 parser and sector-ordered in-place file updater (R9, A-30)."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

from _convert.common import ConvertError, KillHook, PreconditionError, emit_kill_point

_FAT32_EOC_MIN = 0x0FFFFFF8
_FAT32_MASK = 0x0FFFFFFF


class FatParseError(ConvertError):
    """Raised when a FAT32 boot partition or file entry cannot be parsed safely."""


@dataclass(frozen=True)
class Fat32FileLocation:
    """Exact on-disk sector coordinates of a single-sector root-directory file on FAT32."""

    bytes_per_sector: int
    sectors_per_cluster: int
    data_sector: int
    dir_entry_sector: int
    dir_entry_offset: int
    first_cluster: int
    file_size: int
    content: bytes


def _to_83_name(filename: str) -> bytes:
    """Convert an ASCII 8.3 filename (e.g. ``cmdline.txt``) to its 11-byte FAT directory key."""
    if "/" in filename or "\\" in filename:
        raise ValueError(f"only root-directory 8.3 filenames are supported: {filename!r}")
    if "." in filename:
        stem, ext = filename.rsplit(".", 1)
    else:
        stem, ext = filename, ""
    if not (1 <= len(stem) <= 8) or len(ext) > 3:
        raise ValueError(f"filename does not fit FAT 8.3 format: {filename!r}")
    return stem.upper().encode("ascii").ljust(8, b" ") + ext.upper().encode("ascii").ljust(3, b" ")


def _pwrite_sync(fd: int, offset: int, data: bytes) -> None:
    """Write all bytes of *data* at *offset* on *fd* and fsync."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)
    os.fsync(fd)


def read_fat32_volume_uuid(fat_path: Path) -> str:
    """Read the 32-bit FAT32 volume serial number directly from the BPB as ``XXXX-XXXX``."""
    with fat_path.open("rb") as fh:
        bpb = fh.read(512)
    if len(bpb) < 512 or bpb[510:512] != b"\x55\xaa":
        raise FatParseError(f"{fat_path} lacks a valid FAT boot sector signature")

    bytes_per_sector = struct.unpack_from("<H", bpb, 11)[0]
    sectors_per_cluster = bpb[13]
    root_entry_count = struct.unpack_from("<H", bpb, 17)[0]
    sectors_per_fat_16 = struct.unpack_from("<H", bpb, 22)[0]
    sectors_per_fat_32 = struct.unpack_from("<I", bpb, 36)[0]
    if (
        bytes_per_sector < 512
        or (bytes_per_sector & (bytes_per_sector - 1)) != 0
        or sectors_per_cluster == 0
        or root_entry_count != 0
        or sectors_per_fat_16 != 0
        or sectors_per_fat_32 == 0
    ):
        raise FatParseError(f"{fat_path} is not a valid FAT32 volume")

    vol_id = struct.unpack_from("<I", bpb, 67)[0]
    return f"{vol_id >> 16:04X}-{vol_id & 0xFFFF:04X}"


def locate_fat32_file(fat_path: Path, filename: str) -> Fat32FileLocation:
    """Locate *filename* in the root directory of a FAT32 image/partition without mounting."""
    target_83 = _to_83_name(filename)
    with fat_path.open("rb") as fh:
        bpb = fh.read(512)
        if len(bpb) < 512 or bpb[510:512] != b"\x55\xaa":
            raise FatParseError(f"{fat_path} lacks a valid FAT boot sector signature")

        bytes_per_sector = struct.unpack_from("<H", bpb, 11)[0]
        sectors_per_cluster = bpb[13]
        reserved_sectors = struct.unpack_from("<H", bpb, 14)[0]
        num_fats = bpb[16]
        root_entry_count = struct.unpack_from("<H", bpb, 17)[0]
        sectors_per_fat_16 = struct.unpack_from("<H", bpb, 22)[0]
        sectors_per_fat_32 = struct.unpack_from("<I", bpb, 36)[0]
        root_cluster = struct.unpack_from("<I", bpb, 44)[0]

        if (
            bytes_per_sector < 512
            or (bytes_per_sector & (bytes_per_sector - 1)) != 0
            or sectors_per_cluster == 0
            or root_entry_count != 0
            or sectors_per_fat_16 != 0
            or sectors_per_fat_32 == 0
            or root_cluster < 2
        ):
            raise FatParseError(f"{fat_path} is not a valid FAT32 volume")

        fat_start_byte = reserved_sectors * bytes_per_sector
        data_start_sector = reserved_sectors + num_fats * sectors_per_fat_32
        cluster_bytes = sectors_per_cluster * bytes_per_sector

        def _next_cluster(cluster: int) -> int:
            fh.seek(fat_start_byte + cluster * 4)
            raw = fh.read(4)
            if len(raw) < 4:
                return _FAT32_EOC_MIN
            return struct.unpack("<I", raw)[0] & _FAT32_MASK

        cluster = root_cluster
        visited: set[int] = set()
        while 2 <= cluster < _FAT32_EOC_MIN and cluster not in visited:
            visited.add(cluster)
            cluster_sector = data_start_sector + (cluster - 2) * sectors_per_cluster
            fh.seek(cluster_sector * bytes_per_sector)
            raw_cluster = fh.read(cluster_bytes)
            if len(raw_cluster) < cluster_bytes:
                break
            for entry_idx in range(cluster_bytes // 32):
                off = entry_idx * 32
                entry = raw_cluster[off : off + 32]
                first_byte = entry[0]
                if first_byte == 0x00:
                    raise FatParseError(f"{filename!r} not found in FAT32 root directory")
                if first_byte == 0xE5:
                    continue
                attr = entry[11]
                if (attr & 0x0F) == 0x0F or (attr & 0x18) != 0:
                    continue
                if entry[0:11] == target_83:
                    cluster_hi = struct.unpack_from("<H", entry, 20)[0]
                    cluster_lo = struct.unpack_from("<H", entry, 26)[0]
                    first_cluster = (cluster_hi << 16) | cluster_lo
                    file_size = struct.unpack_from("<I", entry, 28)[0]
                    if first_cluster < 2:
                        raise FatParseError(
                            f"{filename!r} has invalid start cluster {first_cluster}"
                        )
                    if file_size > bytes_per_sector:
                        raise PreconditionError(
                            f"{filename!r} ({file_size} B) exceeds 1 sector ({bytes_per_sector} B)"
                        )
                    data_sector = data_start_sector + (first_cluster - 2) * sectors_per_cluster
                    fh.seek(data_sector * bytes_per_sector)
                    raw_data = fh.read(bytes_per_sector)
                    dir_sector = cluster_sector + (off // bytes_per_sector)
                    dir_off_in_sec = off % bytes_per_sector
                    return Fat32FileLocation(
                        bytes_per_sector=bytes_per_sector,
                        sectors_per_cluster=sectors_per_cluster,
                        data_sector=data_sector,
                        dir_entry_sector=dir_sector,
                        dir_entry_offset=dir_off_in_sec,
                        first_cluster=first_cluster,
                        file_size=file_size,
                        content=raw_data[:file_size],
                    )
            cluster = _next_cluster(cluster)

    raise FatParseError(f"{filename!r} not found in FAT32 root directory")


def write_fat32_file_in_place(
    fat_path: Path,
    filename: str,
    new_bytes: bytes,
    *,
    hook: KillHook | None = None,
    hook_prefix: str = "step4.cmdline",
) -> Fat32FileLocation:
    """Overwrite *filename* in place on a FAT32 volume in strict two-sector crash-safe order.

    - Growing (``len(new_bytes) > old_size``): writes data sector FIRST (fsync),
      then updates the 4-byte file size in the directory entry sector SECOND (fsync).
    - Shrinking (``len(new_bytes) < old_size``): updates directory entry file size
      FIRST (fsync), then writes the data sector SECOND (fsync).
    - Equal length: single atomic data sector write (fsync).

    No FAT table entry, cluster allocation, or other sector is ever modified.
    """
    loc = locate_fat32_file(fat_path, filename)
    sec_sz = loc.bytes_per_sector
    if len(new_bytes) > sec_sz:
        raise PreconditionError(
            f"new {filename!r} ({len(new_bytes)} B) exceeds one sector ({sec_sz} B)"
        )

    data_sector_bytes = new_bytes + (b"\x00" * (sec_sz - len(new_bytes)))

    with fat_path.open("rb") as fh:
        fh.seek(loc.dir_entry_sector * sec_sz)
        dir_sector_buf = bytearray(fh.read(sec_sz))
    struct.pack_into("<I", dir_sector_buf, loc.dir_entry_offset + 28, len(new_bytes))
    dir_sector_bytes = bytes(dir_sector_buf)

    data_offset = loc.data_sector * sec_sz
    dir_offset = loc.dir_entry_sector * sec_sz

    fd = os.open(str(fat_path), os.O_RDWR)
    try:
        if len(new_bytes) > loc.file_size:
            # Growing: data sector FIRST, directory entry SECOND (R9, A-30)
            emit_kill_point(hook, f"{hook_prefix}.before_data_sector")
            _pwrite_sync(fd, data_offset, data_sector_bytes)
            emit_kill_point(hook, f"{hook_prefix}.after_data_sector")

            emit_kill_point(hook, f"{hook_prefix}.before_dir_entry")
            _pwrite_sync(fd, dir_offset, dir_sector_bytes)
            emit_kill_point(hook, f"{hook_prefix}.after_dir_entry")
        elif len(new_bytes) < loc.file_size:
            # Shrinking (rollback): directory entry FIRST, data sector SECOND
            emit_kill_point(hook, f"{hook_prefix}.before_dir_entry")
            _pwrite_sync(fd, dir_offset, dir_sector_bytes)
            emit_kill_point(hook, f"{hook_prefix}.after_dir_entry")

            emit_kill_point(hook, f"{hook_prefix}.before_data_sector")
            _pwrite_sync(fd, data_offset, data_sector_bytes)
            emit_kill_point(hook, f"{hook_prefix}.after_data_sector")
        else:
            emit_kill_point(hook, f"{hook_prefix}.before_data_sector")
            _pwrite_sync(fd, data_offset, data_sector_bytes)
            emit_kill_point(hook, f"{hook_prefix}.after_data_sector")
    finally:
        os.close(fd)

    after = locate_fat32_file(fat_path, filename)
    if after.content != new_bytes:
        raise ConvertError(f"in-place FAT32 readback verification failed for {filename!r}")
    return after
