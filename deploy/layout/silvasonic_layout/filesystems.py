"""Filesystem labels and ``mkfs.vfat`` / ``mke2fs`` argument builders (ADR-0057 §2.2, §2.4).

Pure data and command-argument builders using the Python standard library only.
Callers execute the returned argument tuples; this module runs no subprocesses.
"""

from __future__ import annotations

from pathlib import Path

from silvasonic_layout.table import GIB, MIB, SECTOR_SIZE, InvalidLayoutError

#: Volume labels for the four station filesystems.
BOOTSEL_LABEL: str = "BOOTSEL"
BOOT_LABEL: str = "BOOT"
ROOT_LABEL: str = "root"
DATA_LABEL: str = "data"

#: Default FAT size in bits and sectors/cluster for 512 MiB ``bootsel`` (130,811 clusters).
FAT_BITS_DEFAULT: int = 32
BOOTSEL_SECTORS_PER_CLUSTER: int = 8

#: Default ext4 parameters for ``data`` and ``root`` (ADR-0057 §2.4, N-5).
EXT4_TYPE: str = "ext4"
EXT4_BLOCK_SIZE: int = 4096
DATA_RESERVED_BLOCKS_PERCENT: int = 0
ROOT_RESERVED_BLOCKS_PERCENT: int = 0
DATA_BYTES_PER_INODE: int = 64 * 1024
DATA_ROOT_OWNER: str = "0:0"

_VALID_FAT_BITS: frozenset[int] = frozenset({12, 16, 32})
_VALID_FAT_SECTORS_PER_CLUSTER: frozenset[int] = frozenset({1, 2, 4, 8, 16, 32, 64, 128})
_VALID_EXT4_BLOCK_SIZES: frozenset[int] = frozenset({1024, 2048, 4096})


def _fat32_sectors_per_cluster(size_bytes: int, sector_size: int = SECTOR_SIZE) -> int:
    """Choose a FAT32 cluster size (in sectors) from *size_bytes*, never from the whole disk.

    Without ``-s``, ``mkfs.vfat --offset`` derives the cluster size from the size of the
    enclosing disk (picking 64 sectors/cluster on 64 GB..1 TB media), which yields only
    16,378 clusters on a 512 MiB ``bootsel`` partition — below the FAT32 specification
    minimum of 65,525 clusters.
    """
    if isinstance(sector_size, bool) or sector_size != SECTOR_SIZE:
        raise InvalidLayoutError(
            f"unsupported sector_size {sector_size!r}: only 512-byte sectors are supported"
        )
    if size_bytes <= 260 * MIB:
        return 1
    if size_bytes <= 8 * GIB:
        return BOOTSEL_SECTORS_PER_CLUSTER
    if size_bytes <= 16 * GIB:
        return 16
    if size_bytes <= 32 * GIB:
        return 32
    return 64


def _validate_fat_label(label: str) -> None:
    if not label or len(label) > 11 or not label.isascii():
        raise InvalidLayoutError(f"FAT volume label must be 1..11 ASCII characters, got {label!r}")


def mkfs_vfat_args(
    target: str | Path,
    *,
    label: str,
    fat_bits: int = FAT_BITS_DEFAULT,
    sectors_per_cluster: int | None = None,
    offset_bytes: int | None = None,
    size_bytes: int | None = None,
    sector_size: int = SECTOR_SIZE,
) -> tuple[str, ...]:
    """Build ``mkfs.vfat`` arguments for a FAT image file or offset inside a disk.

    When formatting FAT32 at a byte offset, derives ``-s <sectors_per_cluster>``
    from *size_bytes* unless *sectors_per_cluster* is given explicitly, so
    ``mkfs.vfat`` never sizes clusters from the enclosing whole-disk size.
    ``--mbr=n`` keeps it from adding a partition entry of its own to the boot
    sector, which it does on a whole fixed disk. It refuses a disk for which the
    kernel still lists partitions, see ``table.clear_table``.
    """
    _validate_fat_label(label)
    if isinstance(fat_bits, bool) or fat_bits not in _VALID_FAT_BITS:
        raise InvalidLayoutError(f"unsupported FAT size: {fat_bits!r} (expected 12, 16, or 32)")
    if isinstance(sector_size, bool) or sector_size != SECTOR_SIZE:
        raise InvalidLayoutError(
            f"unsupported sector_size {sector_size!r}: only 512-byte sectors are supported"
        )

    if size_bytes is not None and (
        isinstance(size_bytes, bool) or size_bytes <= 0 or size_bytes % 1024 != 0
    ):
        raise InvalidLayoutError(f"size_bytes ({size_bytes!r}) must be a positive multiple of 1024")

    effective_spc = sectors_per_cluster
    if offset_bytes is not None:
        if isinstance(offset_bytes, bool) or offset_bytes < 0 or offset_bytes % sector_size != 0:
            raise InvalidLayoutError(
                f"offset_bytes ({offset_bytes!r}) must be a non-negative multiple of {sector_size}"
            )
        if size_bytes is None:
            raise InvalidLayoutError(
                "size_bytes is required when offset_bytes is set so mkfs.vfat stays "
                "inside the partition"
            )
        if effective_spc is None and fat_bits == 32:
            effective_spc = _fat32_sectors_per_cluster(size_bytes, sector_size)

    args: list[str] = ["mkfs.vfat", "-F", str(fat_bits), "-n", label]

    if effective_spc is not None:
        if isinstance(effective_spc, bool) or effective_spc not in _VALID_FAT_SECTORS_PER_CLUSTER:
            raise InvalidLayoutError(
                f"unsupported sectors_per_cluster: {effective_spc!r} "
                f"(expected power of two in 1..128)"
            )
        args.extend(["-s", str(effective_spc)])

    if offset_bytes is not None:
        args.extend(["--offset", str(offset_bytes // sector_size), "--mbr=n"])

    args.append(str(target))

    if size_bytes is not None:
        args.append(str(size_bytes // 1024))

    return tuple(args)


def bootsel_mkfs_args(
    target: str | Path,
    *,
    offset_bytes: int | None = None,
    size_bytes: int | None = None,
    sectors_per_cluster: int | None = None,
    sector_size: int = SECTOR_SIZE,
) -> tuple[str, ...]:
    """Build ``mkfs.vfat`` arguments for the ``bootsel`` partition (FAT32, label ``BOOTSEL``)."""
    effective_spc = sectors_per_cluster
    if effective_spc is None:
        if size_bytes is not None:
            effective_spc = _fat32_sectors_per_cluster(size_bytes, sector_size)
        else:
            effective_spc = BOOTSEL_SECTORS_PER_CLUSTER
    return mkfs_vfat_args(
        target,
        label=BOOTSEL_LABEL,
        fat_bits=FAT_BITS_DEFAULT,
        sectors_per_cluster=effective_spc,
        offset_bytes=offset_bytes,
        size_bytes=size_bytes,
        sector_size=sector_size,
    )


def boot_mkfs_args(target: str | Path) -> tuple[str, ...]:
    """Build ``mkfs.vfat`` arguments for a slot ``boot.img`` (FAT32, label ``BOOT``)."""
    return mkfs_vfat_args(target, label=BOOT_LABEL, fat_bits=FAT_BITS_DEFAULT)


def mke2fs_data_args(
    target: str | Path,
    *,
    source_dir: str | Path | None = None,
    offset_bytes: int | None = None,
    size_bytes: int | None = None,
    block_size: int = EXT4_BLOCK_SIZE,
    bytes_per_inode: int = DATA_BYTES_PER_INODE,
    reserved_percent: int = DATA_RESERVED_BLOCKS_PERCENT,
) -> tuple[str, ...]:
    """Build ``mke2fs`` arguments for the ``data`` ext4 partition (ADR-0057 §2.4, N-5).

    Uses label ``data``, 0 % root reserve (``-m 0``), one inode per 64 KiB
    (``-i 65536``), 4 KiB blocks, and ``root_owner=0:0``. When *offset_bytes* is
    set, passes ``-E offset=<bytes>,root_owner=0:0`` and an explicit block
    count derived from *size_bytes*.
    """
    if isinstance(block_size, bool) or block_size not in _VALID_EXT4_BLOCK_SIZES:
        raise InvalidLayoutError(f"unsupported ext4 block_size: {block_size!r}")
    if isinstance(bytes_per_inode, bool) or bytes_per_inode < block_size:
        raise InvalidLayoutError(
            f"bytes_per_inode ({bytes_per_inode!r}) must be >= block_size ({block_size})"
        )
    if isinstance(reserved_percent, bool) or not (0 <= reserved_percent <= 50):
        raise InvalidLayoutError(
            f"reserved_percent ({reserved_percent!r}) must be between 0 and 50"
        )

    ext_opts: list[str] = []
    if offset_bytes is not None:
        if isinstance(offset_bytes, bool) or offset_bytes < 0 or offset_bytes % SECTOR_SIZE != 0:
            raise InvalidLayoutError(
                f"offset_bytes ({offset_bytes!r}) must be a non-negative multiple of {SECTOR_SIZE}"
            )
        if size_bytes is None:
            raise InvalidLayoutError(
                "size_bytes is required when offset_bytes is set so mke2fs stays "
                "inside the partition"
            )
        ext_opts.append(f"offset={offset_bytes}")
    ext_opts.append(f"root_owner={DATA_ROOT_OWNER}")

    args: list[str] = [
        "mke2fs",
        "-t",
        EXT4_TYPE,
        "-L",
        DATA_LABEL,
        "-m",
        str(reserved_percent),
        "-i",
        str(bytes_per_inode),
        "-b",
        str(block_size),
        "-E",
        ",".join(ext_opts),
    ]
    if source_dir is not None:
        args.extend(["-d", str(source_dir)])
    args.extend(["-F", str(target)])

    if size_bytes is not None:
        if isinstance(size_bytes, bool) or size_bytes <= 0 or size_bytes % block_size != 0:
            raise InvalidLayoutError(
                f"size_bytes ({size_bytes!r}) must be a positive multiple of {block_size}"
            )
        args.append(str(size_bytes // block_size))

    return tuple(args)


def mke2fs_root_args(target: str | Path, *, source_dir: str | Path) -> tuple[str, ...]:
    """Build ``mke2fs`` arguments for a slot ``root.img`` (ext4, label ``root``, ``-m 0``)."""
    return (
        "mke2fs",
        "-t",
        EXT4_TYPE,
        "-d",
        str(source_dir),
        "-L",
        ROOT_LABEL,
        "-m",
        str(ROOT_RESERVED_BLOCKS_PERCENT),
        "-F",
        str(target),
    )


def mcopy_target(disk_path: str | Path, *, offset_bytes: int | None = None) -> str:
    """Format an ``mcopy -i`` image specifier, optionally at a byte offset."""
    if offset_bytes is None:
        return str(disk_path)
    if isinstance(offset_bytes, bool) or offset_bytes < 0:
        raise InvalidLayoutError(f"offset_bytes must be non-negative, got {offset_bytes!r}")
    return f"{disk_path}@@{offset_bytes}"


def ext4_offset_target(disk_path: str | Path, *, offset_bytes: int | None = None) -> str:
    """Format an ``e2fsck`` / ``debugfs`` device specifier, optionally at a byte offset."""
    if offset_bytes is None:
        return str(disk_path)
    if isinstance(offset_bytes, bool) or offset_bytes < 0:
        raise InvalidLayoutError(f"offset_bytes must be non-negative, got {offset_bytes!r}")
    return f"{disk_path}?offset={offset_bytes}"


def estimate_data_inodes(
    data_bytes: int,
    *,
    bytes_per_inode: int = DATA_BYTES_PER_INODE,
) -> int:
    """Return the approximate ext4 inode count for a ``data`` partition of *data_bytes*."""
    if isinstance(data_bytes, bool) or data_bytes <= 0:
        raise InvalidLayoutError(f"data_bytes must be positive, got {data_bytes!r}")
    if isinstance(bytes_per_inode, bool) or bytes_per_inode <= 0:
        raise InvalidLayoutError(f"bytes_per_inode must be positive, got {bytes_per_inode!r}")
    return data_bytes // bytes_per_inode
