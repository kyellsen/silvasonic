"""Fixed-length ``autoboot.txt`` generation, parsing, and in-place FAT commit (ADR-0044 §5.4).

``autoboot.txt`` on the ``bootsel`` FAT32 partition always has one of two
equal-length 64-byte contents naming partition 3 (``boot-a``) and partition 4
(``boot-b``).  A commit overwrites the file's bytes strictly in place (same
inode, same size, no truncation, no temp file, no rename) so the FAT allocation
table and directory structure never change.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import mmap
import os
import secrets
import stat
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Literal

SlotId = Literal["a", "b"]
AutobootState = Literal["valid_a", "valid_b", "missing", "garbage"]

#: Exact 64-byte content when slot A (partition 3) is confirmed and slot B (4) is tryboot.
AUTOBOOT_CONTENT_A = b"[all]\ntryboot_a_b=1\nboot_partition=3\n[tryboot]\nboot_partition=4\n"

#: Exact 64-byte content when slot B (partition 4) is confirmed and slot A (3) is tryboot.
AUTOBOOT_CONTENT_B = b"[all]\ntryboot_a_b=1\nboot_partition=4\n[tryboot]\nboot_partition=3\n"

assert len(AUTOBOOT_CONTENT_A) == len(AUTOBOOT_CONTENT_B) <= 512

#: Exact fixed byte length of a valid ``autoboot.txt``.
AUTOBOOT_BYTE_LEN = len(AUTOBOOT_CONTENT_A)

_FAT_TARGET_SHORT_NAME = b"AUTOBOOTTXT"
#: Linux block-device ioctl flushing and invalidating the buffer/page cache.
_BLKFLSBUF = 0x1261
#: Page-aligned unit used for ``O_DIRECT`` reads past the kernel page cache.
_DIRECT_ALIGN = 4096


def _drop_page_cache(fd: int) -> None:
    """Drop cached pages for ``fd`` (``BLKFLSBUF`` for block devices, ``POSIX_FADV_DONTNEED``)."""
    with contextlib.suppress(OSError):
        st = os.fstat(fd)
        if stat.S_ISBLK(st.st_mode):
            fcntl.ioctl(fd, _BLKFLSBUF)
        else:
            fadvise = getattr(os, "posix_fadvise", None)
            dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
            if fadvise is not None and dontneed is not None:
                fadvise(fd, 0, 0, dontneed)


def _open_for_uncached_read(path: Path, *, extra_flags: int = 0) -> tuple[int, bool]:
    """Open ``path`` bypassing the page cache (``O_DIRECT``, falling back to cache drop)."""
    o_direct = getattr(os, "O_DIRECT", 0)
    base_flags = os.O_RDONLY | extra_flags | os.O_CLOEXEC
    if o_direct:
        try:
            fd = os.open(path, base_flags | o_direct)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
                raise
        else:
            _drop_page_cache(fd)
            return fd, True
    fd = os.open(path, base_flags)
    _drop_page_cache(fd)
    return fd, False


def _pread_direct(fd: int, length: int, offset: int) -> bytes:
    """Read ``length`` bytes at ``offset`` using a page-aligned ``O_DIRECT`` ``mmap`` buffer."""
    if length <= 0:
        return b""
    aligned_start = (offset // _DIRECT_ALIGN) * _DIRECT_ALIGN
    delta = offset - aligned_start
    aligned_len = ((delta + length + _DIRECT_ALIGN - 1) // _DIRECT_ALIGN) * _DIRECT_ALIGN
    buf = mmap.mmap(-1, aligned_len)
    try:
        total = 0
        while total < aligned_len:
            view = memoryview(buf)[total:]
            try:
                n = os.preadv(fd, [view], aligned_start + total)
            finally:
                view.release()
            if n <= 0:
                break
            total += n
        if total <= delta:
            return b""
        return bytes(buf[delta : min(total, delta + length)])
    finally:
        buf.close()


class AutobootError(RuntimeError):
    """Raised when ``autoboot.txt`` cannot be read or safely overwritten in place."""


def other_slot(slot: SlotId) -> SlotId:
    """Return the opposite slot identifier."""
    return "b" if slot == "a" else "a"


def autoboot_content_for_slot(slot: SlotId) -> bytes:
    """Return the canonical 64-byte ``autoboot.txt`` bytes naming ``slot`` under ``[all]``."""
    if slot == "a":
        return AUTOBOOT_CONTENT_A
    if slot == "b":
        return AUTOBOOT_CONTENT_B
    raise AutobootError(f"unknown slot identifier: {slot!r}")


def parse_autoboot_bytes(raw: bytes) -> SlotId | None:
    """Return ``'a'`` or ``'b'`` if ``raw`` matches one of the two exact valid contents."""
    if raw == AUTOBOOT_CONTENT_A:
        return "a"
    if raw == AUTOBOOT_CONTENT_B:
        return "b"
    return None


def inspect_autoboot_file(path: Path, *, bypass_page_cache: bool = False) -> AutobootState:
    """Read ``path`` without modifying it and classify its state."""
    direct = False
    try:
        if bypass_page_cache:
            fd, direct = _open_for_uncached_read(path, extra_flags=os.O_NOFOLLOW)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "garbage"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024:
            return "garbage"
        raw = _pread_direct(fd, st.st_size, 0) if direct else os.read(fd, 1025)
    except OSError:
        return "garbage"
    finally:
        os.close(fd)

    parsed = parse_autoboot_bytes(raw)
    if parsed == "a":
        return "valid_a"
    if parsed == "b":
        return "valid_b"
    return "garbage"


def write_autoboot_in_place(path: Path, slot: SlotId) -> None:
    """Overwrite an existing valid ``autoboot.txt`` strictly in place and fsync it.

    Refuses missing files, symlinks, non-regular files, and files whose length
    or current content does not match one of the two canonical 64-byte bodies,
    guaranteeing no allocation or directory entry growth happens during commit.
    """
    payload = autoboot_content_for_slot(slot)
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise AutobootError(f"cannot open {path} for in-place commit: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AutobootError(f"{path} is not a regular file")
        if st.st_size != AUTOBOOT_BYTE_LEN:
            raise AutobootError(
                f"{path} has length {st.st_size}, expected {AUTOBOOT_BYTE_LEN} for in-place commit"
            )
        current = os.pread(fd, AUTOBOOT_BYTE_LEN + 1, 0)
        if parse_autoboot_bytes(current) is None:
            raise AutobootError(
                f"{path} does not hold a valid autoboot.txt content; refuse in-place commit"
            )
        written = os.pwrite(fd, payload, 0)
        if written != len(payload):
            raise AutobootError(
                f"short write committing {path}: wrote {written} of {len(payload)} bytes"
            )
        os.fsync(fd)
    finally:
        os.close(fd)


def repair_autoboot_file(path: Path, confirmed_slot: SlotId) -> None:
    """Recreate a missing or corrupt ``autoboot.txt`` naming ``confirmed_slot`` durably.

    Used only by the guard when ``autoboot.txt`` is missing or garbage — never
    for normal trial commit.
    """
    payload = autoboot_content_for_slot(confirmed_slot)
    tmp_path = path.with_name(f".autoboot.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    replaced = False
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(tmp_path, path)
        replaced = True
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        raise AutobootError(f"failed to repair {path}: {exc}") from exc
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _locate_fat_autoboot_offset(
    fd: int,
    *,
    pread: Callable[[int, int, int], bytes] = os.pread,
) -> int:
    """Return the exact byte offset of ``AUTOBOOT.TXT``'s 64-byte data inside a FAT image."""
    bpb = pread(fd, 512, 0)
    if len(bpb) != 512 or bpb[510:512] != b"\x55\xaa":
        raise AutobootError("image does not start with a valid FAT boot sector")

    bytes_per_sector = struct.unpack_from("<H", bpb, 11)[0]
    sectors_per_cluster = bpb[13]
    reserved_sectors = struct.unpack_from("<H", bpb, 14)[0]
    num_fats = bpb[16]
    root_entry_count = struct.unpack_from("<H", bpb, 17)[0]
    fat_size_16 = struct.unpack_from("<H", bpb, 22)[0]
    fat_size_32 = struct.unpack_from("<I", bpb, 36)[0]
    fat_size = fat_size_16 if fat_size_16 != 0 else fat_size_32

    if bytes_per_sector < 512 or sectors_per_cluster < 1 or num_fats < 1 or fat_size < 1:
        raise AutobootError("invalid FAT BPB geometry")

    cluster_bytes = bytes_per_sector * sectors_per_cluster
    root_dir_sectors = ((root_entry_count * 32) + (bytes_per_sector - 1)) // bytes_per_sector
    fat_start = reserved_sectors * bytes_per_sector
    first_data_sector = reserved_sectors + (num_fats * fat_size) + root_dir_sectors

    def _cluster_offset(cluster: int) -> int:
        if cluster < 2:
            raise AutobootError(f"invalid FAT cluster number: {cluster}")
        return (first_data_sector + (cluster - 2) * sectors_per_cluster) * bytes_per_sector

    def _scan_dir_block(block: bytes) -> tuple[int, int] | None:
        for off in range(0, len(block), 32):
            entry = block[off : off + 32]
            if len(entry) < 32:
                break
            first = entry[0]
            if first == 0x00:
                return None
            if first == 0xE5:
                continue
            attr = entry[11]
            if attr == 0x0F or (attr & 0x18):
                continue
            if entry[0:11] == _FAT_TARGET_SHORT_NAME:
                hi = struct.unpack_from("<H", entry, 20)[0]
                lo = struct.unpack_from("<H", entry, 26)[0]
                size = struct.unpack_from("<I", entry, 28)[0]
                return ((hi << 16) | lo), size
        return None

    found: tuple[int, int] | None = None
    if root_entry_count > 0:
        # FAT12 / FAT16 fixed root directory
        root_off = (reserved_sectors + num_fats * fat_size) * bytes_per_sector
        root_bytes = pread(fd, root_dir_sectors * bytes_per_sector, root_off)
        found = _scan_dir_block(root_bytes)
    else:
        # FAT32 root directory cluster chain
        cluster = struct.unpack_from("<I", bpb, 44)[0] & 0x0FFFFFFF
        visited: set[int] = set()
        while 2 <= cluster < 0x0FFFFFF8 and cluster not in visited:
            visited.add(cluster)
            block = pread(fd, cluster_bytes, _cluster_offset(cluster))
            found = _scan_dir_block(block)
            if found is not None:
                break
            fat_entry_bytes = pread(fd, 4, fat_start + cluster * 4)
            if len(fat_entry_bytes) != 4:
                break
            cluster = struct.unpack("<I", fat_entry_bytes)[0] & 0x0FFFFFFF

    if found is None:
        raise AutobootError("AUTOBOOT.TXT not found in FAT root directory")
    file_cluster, file_size = found
    if file_size != AUTOBOOT_BYTE_LEN:
        raise AutobootError(
            f"AUTOBOOT.TXT size is {file_size}, expected {AUTOBOOT_BYTE_LEN} for in-place commit"
        )
    data_offset = _cluster_offset(file_cluster)
    # Must fit cleanly within one 512-byte sector.
    if (data_offset % 512) + AUTOBOOT_BYTE_LEN > 512:
        raise AutobootError("AUTOBOOT.TXT crosses a 512-byte sector boundary")
    return data_offset


def inspect_autoboot_fat_image(
    image_path: Path, *, bypass_page_cache: bool = False
) -> AutobootState:
    """Read ``AUTOBOOT.TXT`` directly from an unmounted FAT image/device without mounting."""
    direct = False
    try:
        if bypass_page_cache:
            fd, direct = _open_for_uncached_read(image_path)
        else:
            fd = os.open(image_path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError as exc:
        raise AutobootError(f"cannot open FAT image {image_path}: {exc}") from exc
    pread_fn = _pread_direct if direct else os.pread
    try:
        try:
            offset = _locate_fat_autoboot_offset(fd, pread=pread_fn)
        except AutobootError as exc:
            if "not found in FAT root directory" in str(exc):
                return "missing"
            if "size is" in str(exc):
                return "garbage"
            raise
        raw = pread_fn(fd, AUTOBOOT_BYTE_LEN, offset)
    except OSError as exc:
        raise AutobootError(f"cannot read FAT image {image_path}: {exc}") from exc
    finally:
        os.close(fd)
    parsed = parse_autoboot_bytes(raw)
    if parsed == "a":
        return "valid_a"
    if parsed == "b":
        return "valid_b"
    return "garbage"


def write_autoboot_fat_image_in_place(image_path: Path, slot: SlotId) -> int:
    """Overwrite ``AUTOBOOT.TXT`` inside a FAT image/device in place, touching one sector.

    Follows udev symlinks (such as ``/dev/disk/by-partlabel/bootsel``) and verifies
    the opened descriptor refers to a regular file or block device (F1).
    Returns the byte offset of the updated 64-byte payload inside ``image_path``.
    """
    payload = autoboot_content_for_slot(slot)
    try:
        fd = os.open(image_path, os.O_RDWR | os.O_CLOEXEC)
    except OSError as exc:
        raise AutobootError(f"cannot open FAT image {image_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISBLK(st.st_mode)):
            raise AutobootError(
                f"FAT target {image_path} is neither a regular file nor block device"
            )
        offset = _locate_fat_autoboot_offset(fd)
        current = os.pread(fd, AUTOBOOT_BYTE_LEN, offset)
        if parse_autoboot_bytes(current) is None:
            raise AutobootError(
                f"FAT image {image_path} AUTOBOOT.TXT at offset {offset} holds invalid content"
            )
        written = os.pwrite(fd, payload, offset)
        if written != len(payload):
            raise AutobootError(f"short write to FAT image {image_path}: {written} bytes")
        os.fsync(fd)
        return offset
    finally:
        os.close(fd)
