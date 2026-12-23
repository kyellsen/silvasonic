#!/usr/bin/env python3
"""Unwritten-extent filesystem filler using Linux ``fallocate(2)`` and ``FS_IOC_FIEMAP`` (R5).

Allocates ext4 extents that hold no data blocks (``EXT4_EXT_UNWRITTEN``) so a
1 TiB virtual disk can be filled to e.g. 70 % overall and 70 % in its tail
while costing almost nothing on the host filesystem. Stdlib-only and Python
3.13-compatible so it runs directly inside Debian 13 guests.
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import fcntl
import json
import os
import struct
import sys
from collections.abc import Sequence
from pathlib import Path

#: Linux ``FS_IOC_FIEMAP`` ioctl number (``_IOWR('f', 11, struct fiemap)``).
FS_IOC_FIEMAP: int = 0xC020660B
#: Linux ``BLKGETSIZE64`` ioctl number (``_IOR(0x12, 114, size_t)``).
BLKGETSIZE64: int = 0x80081272
#: ``FIEMAP_FLAG_SYNC`` — sync file metadata before reading extent map.
FIEMAP_FLAG_SYNC: int = 0x00000001
#: ``FIEMAP_EXTENT_LAST`` — marks the final extent of a file.
FIEMAP_EXTENT_LAST: int = 0x00000001
#: ``FIEMAP_EXTENT_UNWRITTEN`` — space allocated without writing data blocks.
FIEMAP_EXTENT_UNWRITTEN: int = 0x00000800

_FIEMAP_HDR_FMT = "=QQIIII"
_FIEMAP_EXT_FMT = "=QQQQQIIII"
_FIEMAP_HDR_SIZE = struct.calcsize(_FIEMAP_HDR_FMT)  # 32
_FIEMAP_EXT_SIZE = struct.calcsize(_FIEMAP_EXT_FMT)  # 56

_libc: ctypes.CDLL | None = None


def _get_libc() -> ctypes.CDLL:
    global _libc
    if _libc is None:
        lib = ctypes.CDLL("libc.so.6", use_errno=True)
        lib.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
        lib.fallocate.restype = ctypes.c_int
        _libc = lib
    return _libc


@dataclasses.dataclass(frozen=True)
class FiemapExtent:
    """One physical extent reported by Linux ``FS_IOC_FIEMAP``."""

    logical: int
    physical: int
    length: int
    flags: int


@dataclasses.dataclass(frozen=True)
class ChunkExtents:
    """Physical byte split of one allocated spacer chunk between body and tail."""

    name: str
    body_bytes: int
    tail_bytes: int


def fallocate_unwritten(path: Path, size_bytes: int) -> None:
    """Create ``path`` and allocate ``size_bytes`` of unwritten extents via ``fallocate(2)``."""
    if size_bytes <= 0:
        raise ValueError(f"size_bytes must be > 0, got {size_bytes}")
    libc = _get_libc()
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        rc = libc.fallocate(fd, 0, 0, size_bytes)
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(path))
    finally:
        os.close(fd)


def read_fiemap_extents(path: Path, *, max_extents: int = 2048) -> list[FiemapExtent]:
    """Query all physical extents of ``path`` via ``FS_IOC_FIEMAP``."""
    extents: list[FiemapExtent] = []
    start = 0
    batch = min(max_extents, 256)
    fd = os.open(path, os.O_RDONLY)
    try:
        while True:
            buf = bytearray(_FIEMAP_HDR_SIZE + batch * _FIEMAP_EXT_SIZE)
            struct.pack_into(
                _FIEMAP_HDR_FMT,
                buf,
                0,
                start,
                (1 << 64) - 1 - start,
                FIEMAP_FLAG_SYNC,
                0,
                batch,
                0,
            )
            fcntl.ioctl(fd, FS_IOC_FIEMAP, buf, True)
            _s, _l, _f, mapped, _cnt, _res = struct.unpack_from(_FIEMAP_HDR_FMT, buf, 0)
            if mapped == 0:
                break
            done = False
            for idx in range(mapped):
                off = _FIEMAP_HDR_SIZE + idx * _FIEMAP_EXT_SIZE
                logical, physical, length, _r1, _r2, flags, _a, _b, _c = struct.unpack_from(
                    _FIEMAP_EXT_FMT, buf, off
                )
                extents.append(FiemapExtent(logical, physical, length, flags))
                start = logical + length
                if flags & FIEMAP_EXTENT_LAST:
                    done = True
            if done or mapped < batch or len(extents) >= max_extents:
                break
    finally:
        os.close(fd)
    return extents


def classify_extents_body_tail(
    extents: Sequence[FiemapExtent], *, tail_start_bytes: int
) -> tuple[int, int]:
    """Split physical extent bytes into ``(body_bytes, tail_bytes)`` around ``tail_start_bytes``."""
    body = 0
    tail = 0
    for ext in extents:
        s = ext.physical
        e = ext.physical + ext.length
        if e <= tail_start_bytes:
            body += ext.length
        elif s >= tail_start_bytes:
            tail += ext.length
        else:
            body += tail_start_bytes - s
            tail += e - tail_start_bytes
    return body, tail


def select_chunks_for_fill(
    chunks: Sequence[ChunkExtents],
    *,
    target_body_bytes: int,
    target_tail_bytes: int,
) -> tuple[list[ChunkExtents], list[ChunkExtents]]:
    """Choose which spacer chunks to keep vs unlink to match body and tail fill targets.

    Picks tail-bearing chunks first until ``target_tail_bytes`` is reached,
    then picks body-only chunks until ``target_body_bytes`` is reached.
    """
    keep: list[ChunkExtents] = []
    drop: list[ChunkExtents] = []
    tail_acc = 0
    body_acc = 0

    tail_chunks = [c for c in chunks if c.tail_bytes > 0]
    body_chunks = [c for c in chunks if c.tail_bytes == 0]
    tail_chunks.sort(key=lambda c: c.tail_bytes, reverse=True)
    body_chunks.sort(key=lambda c: c.body_bytes, reverse=True)

    for chunk in tail_chunks:
        if tail_acc < target_tail_bytes and (
            tail_acc + chunk.tail_bytes <= target_tail_bytes or tail_acc == 0
        ):
            keep.append(chunk)
            tail_acc += chunk.tail_bytes
            body_acc += chunk.body_bytes
        else:
            drop.append(chunk)

    for chunk in body_chunks:
        if body_acc < target_body_bytes and body_acc + chunk.body_bytes <= target_body_bytes + (
            chunk.body_bytes // 2
        ):
            keep.append(chunk)
            body_acc += chunk.body_bytes
        else:
            drop.append(chunk)

    return keep, drop


def get_block_device_size_bytes(path: Path) -> int:
    """Return the exact byte size of the block device (partition) backing ``path`` (M2).

    Reads ``/sys/dev/block/<major>:<minor>/size`` (512-byte sectors) first,
    which needs no elevated privileges, and falls back to ``BLKGETSIZE64`` on
    the matching device node from ``/dev/block/`` or ``/proc/self/mounts``.
    """
    st = os.stat(path)
    dev = st.st_dev
    major = os.major(dev)
    minor = os.minor(dev)
    sysfs_size = Path(f"/sys/dev/block/{major}:{minor}/size")
    if sysfs_size.is_file():
        sectors = int(sysfs_size.read_text(encoding="ascii").strip())
        if sectors > 0:
            return sectors * 512

    candidates: list[Path] = [Path(f"/dev/block/{major}:{minor}")]
    try:
        mounts = Path("/proc/self/mounts").read_text(encoding="utf-8")
    except OSError:
        mounts = ""
    for line in mounts.splitlines():
        parts = line.split()
        if not parts:
            continue
        src = parts[0]
        if not src.startswith("/dev/"):
            continue
        try:
            if os.stat(src).st_rdev == dev:
                candidates.append(Path(src))
        except OSError:
            continue

    for dev_path in candidates:
        try:
            fd = os.open(dev_path, os.O_RDONLY)
        except OSError:
            continue
        try:
            buf = bytearray(8)
            fcntl.ioctl(fd, BLKGETSIZE64, buf, True)
            size_bytes = struct.unpack("=Q", buf)[0]
            if size_bytes > 0:
                return int(size_bytes)
        except OSError:
            continue
        finally:
            os.close(fd)

    raise RuntimeError(
        f"cannot determine block device size for {path} (dev {major}:{minor}); "
        "neither /sys/dev/block nor BLKGETSIZE64 succeeded"
    )


def fill_filesystem_unwritten(
    target_dir: Path,
    *,
    fill_fraction: float,
    tail_fill_fraction: float,
    tail_size_bytes: int,
) -> dict[str, int | float]:
    """Fill the filesystem holding ``target_dir`` using unwritten ``fallocate(2)`` extents."""
    target_dir.mkdir(parents=True, exist_ok=True)
    # Remove any prior filler chunks before measuring baseline usage.
    for existing in target_dir.glob("chunk-*.bin"):
        existing.unlink()

    st0 = os.statvfs(target_dir)
    fs_total = st0.f_blocks * st0.f_frsize
    fs_free0 = st0.f_bfree * st0.f_frsize
    fs_used0 = fs_total - fs_free0
    partition_size = get_block_device_size_bytes(target_dir)
    # FIEMAP fe_physical is an offset on the block device (partition), so the tail boundary must
    # come from the partition size, not statvfs f_blocks (which omits ext4 metadata overhead).
    tail_start = max(0, partition_size - tail_size_bytes)

    target_total = int(fs_total * fill_fraction)
    target_tail = int(tail_size_bytes * tail_fill_fraction)
    target_body = max(0, target_total - fs_used0 - target_tail)

    if target_tail <= 0 and target_body <= 0:
        return {
            "partition_size_bytes": partition_size,
            "tail_start_bytes": tail_start,
            "fs_total_bytes": fs_total,
            "fs_used_bytes": fs_used0,
            "fill_fraction_actual": fs_used0 / fs_total if fs_total else 0.0,
            "tail_size_bytes": tail_size_bytes,
            "tail_used_bytes": 0,
            "tail_fill_fraction_actual": 0.0,
            "kept_chunks": 0,
        }

    # Phase 1: allocate coarse chunks (~90 % of free space) + fine chunks (~10 %) leaving only a
    # small fixed 256 MiB margin so ext4's mballoc reaches all the way into the final tail blocks.
    reserve_free = min(256 * 1024 * 1024, fs_free0 // 10)
    allocatable = max(0, fs_free0 - reserve_free)
    coarse_budget = int(allocatable * 0.90)
    fine_budget = max(0, allocatable - coarse_budget)

    coarse_size = max(16 * 1024 * 1024, coarse_budget // 180)

    created: list[Path] = []
    idx = 0
    remaining = coarse_budget
    while remaining >= coarse_size:
        p = target_dir / f"chunk-{idx:04d}.bin"
        try:
            fallocate_unwritten(p, coarse_size)
        except OSError:
            p.unlink(missing_ok=True)
            break
        created.append(p)
        idx += 1
        remaining -= coarse_size

    remaining_fine = fine_budget + remaining
    fine_size = max(
        4 * 1024 * 1024,
        remaining_fine // 200,
        min(tail_size_bytes // 16, max(4 * 1024 * 1024, remaining_fine // 32)),
    )
    while remaining_fine >= fine_size and idx < 600:
        p = target_dir / f"chunk-{idx:04d}.bin"
        try:
            fallocate_unwritten(p, fine_size)
        except OSError:
            p.unlink(missing_ok=True)
            break
        created.append(p)
        idx += 1
        remaining_fine -= fine_size

    # Phase 2: inspect physical extent positions with FS_IOC_FIEMAP and keep only what hits targets.
    measured: list[ChunkExtents] = []
    for p in created:
        exts = read_fiemap_extents(p)
        body_b, tail_b = classify_extents_body_tail(exts, tail_start_bytes=tail_start)
        measured.append(ChunkExtents(name=p.name, body_bytes=body_b, tail_bytes=tail_b))

    keep, drop = select_chunks_for_fill(
        measured,
        target_body_bytes=target_body,
        target_tail_bytes=target_tail,
    )
    for item in drop:
        (target_dir / item.name).unlink(missing_ok=True)

    os.sync()
    st1 = os.statvfs(target_dir)
    fs_used1 = (st1.f_blocks - st1.f_bfree) * st1.f_frsize
    tail_used = sum(c.tail_bytes for c in keep)
    return {
        "partition_size_bytes": partition_size,
        "tail_start_bytes": tail_start,
        "fs_total_bytes": fs_total,
        "fs_used_bytes": fs_used1,
        "fill_fraction_actual": round(fs_used1 / fs_total, 4) if fs_total else 0.0,
        "tail_size_bytes": tail_size_bytes,
        "tail_used_bytes": tail_used,
        "tail_fill_fraction_actual": (
            round(tail_used / tail_size_bytes, 4) if tail_size_bytes else 0.0
        ),
        "kept_chunks": len(keep),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for guest-side unwritten-extent filesystem filling."""
    parser = argparse.ArgumentParser(description="Fill an ext4 filesystem with unwritten extents.")
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--fill-fraction", type=float, required=True)
    parser.add_argument("--tail-fill-fraction", type=float, required=True)
    parser.add_argument("--tail-size-mib", type=int, required=True)
    args = parser.parse_args(argv)
    report = fill_filesystem_unwritten(
        args.dir,
        fill_fraction=args.fill_fraction,
        tail_fill_fraction=args.tail_fill_fraction,
        tail_size_bytes=args.tail_size_mib * 1024 * 1024,
    )
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
