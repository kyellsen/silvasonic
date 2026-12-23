"""Ext4 inspection, bitmap tail accounting, extent lookup, e2fsck, and resize2fs wrappers."""

from __future__ import annotations

import fcntl
import os
import re
import signal
import struct
import subprocess
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from _convert.common import ConvertError

#: Ext4 features that ``resize2fs`` cannot shrink safely (ADR-0044 §5.6, R2).
UNSHRINKABLE_EXT4_FEATURES: frozenset[str] = frozenset(
    {"bigalloc", "encrypt", "verity", "fast_commit", "ea_inode"}
)

#: Linux ``FS_IOC_FIEMAP`` ioctl number (``_IOWR('f', 11, struct fiemap)``).
_FS_IOC_FIEMAP = 0xC020660B
_FIEMAP_FLAG_SYNC = 0x00000001
_FIEMAP_EXTENT_LAST = 0x00000001
_FIEMAP_EXTENT_UNKNOWN = 0x00000002
_FIEMAP_HEADER_FMT = "<QQIIII"  # start, length, flags, mapped_extents, extent_count, reserved
_FIEMAP_EXTENT_FMT = "<QQQQQIIII"  # logical, physical, length, rsv64*2, flags, rsv32*3
_FIEMAP_HEADER_SIZE = struct.calcsize(_FIEMAP_HEADER_FMT)
_FIEMAP_EXTENT_SIZE = struct.calcsize(_FIEMAP_EXTENT_FMT)


class E2fsckOutcome(StrEnum):
    """Named meaning of ``e2fsck`` exit codes (e2fsck(8))."""

    CLEAN = "clean"
    CORRECTED = "corrected"
    CORRECTED_REBOOT_NEEDED = "corrected_reboot_needed"
    ERRORS_UNCORRECTED = "errors_uncorrected"
    OPERATIONAL_ERROR = "operational_error"
    USAGE_ERROR = "usage_error"
    CANCELED = "canceled"
    SHARED_LIB_ERROR = "shared_lib_error"
    KILLED_BY_SIGNAL = "killed_by_signal"
    UNKNOWN = "unknown"


class Resize2fsOutcome(StrEnum):
    """Named meaning of ``resize2fs`` exit codes."""

    OK = "ok"
    FAILED = "failed"
    USAGE_ERROR = "usage_error"
    KILLED_BY_SIGNAL = "killed_by_signal"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class E2fsckResult:
    """Decoded result of an ``e2fsck`` invocation."""

    returncode: int
    outcome: E2fsckOutcome
    flags: tuple[str, ...]
    signal_name: str | None
    elapsed_s: float
    stdout: str
    stderr: str

    @property
    def ok_before_shrink(self) -> bool:
        """True iff exit code is strictly CLEAN (0) or CORRECTED (1) (R8)."""
        return self.returncode in (0, 1)


@dataclass(frozen=True)
class Resize2fsResult:
    """Decoded result of a ``resize2fs`` invocation."""

    returncode: int
    outcome: Resize2fsOutcome
    signal_name: str | None
    elapsed_s: float
    stdout: str
    stderr: str


def _signal_name(returncode: int) -> str | None:
    """Return signal name if *returncode* indicates termination by signal."""
    if returncode >= 0:
        return None
    sig_num = -returncode
    try:
        return signal.Signals(sig_num).name
    except ValueError:
        return f"SIG{sig_num}"


def decode_e2fsck_exit(returncode: int) -> tuple[E2fsckOutcome, tuple[str, ...], str | None]:
    """Decode an ``e2fsck`` exit code into its primary named outcome and bit flags."""
    if returncode < 0:
        sig = _signal_name(returncode)
        return E2fsckOutcome.KILLED_BY_SIGNAL, (sig or "SIGNAL",), sig
    if returncode == 0:
        return E2fsckOutcome.CLEAN, ("clean",), None

    bit_map: tuple[tuple[int, str, E2fsckOutcome], ...] = (
        (1, "corrected", E2fsckOutcome.CORRECTED),
        (2, "corrected_reboot_needed", E2fsckOutcome.CORRECTED_REBOOT_NEEDED),
        (4, "errors_uncorrected", E2fsckOutcome.ERRORS_UNCORRECTED),
        (8, "operational_error", E2fsckOutcome.OPERATIONAL_ERROR),
        (16, "usage_error", E2fsckOutcome.USAGE_ERROR),
        (32, "canceled", E2fsckOutcome.CANCELED),
        (128, "shared_lib_error", E2fsckOutcome.SHARED_LIB_ERROR),
    )
    flags: list[str] = []
    highest_outcome = E2fsckOutcome.UNKNOWN
    remaining = returncode
    for bit, name, outcome in bit_map:
        if returncode & bit:
            flags.append(name)
            highest_outcome = outcome
            remaining &= ~bit
    if remaining:
        flags.append(f"unknown_bits_{remaining:#x}")
        highest_outcome = E2fsckOutcome.UNKNOWN
    return highest_outcome, tuple(flags), None


def decode_resize2fs_exit(returncode: int) -> tuple[Resize2fsOutcome, str | None]:
    """Decode a ``resize2fs`` exit code into a named outcome."""
    if returncode < 0:
        return Resize2fsOutcome.KILLED_BY_SIGNAL, _signal_name(returncode)
    if returncode == 0:
        return Resize2fsOutcome.OK, None
    if returncode == 1:
        return Resize2fsOutcome.FAILED, None
    if returncode == 2:
        return Resize2fsOutcome.USAGE_ERROR, None
    return Resize2fsOutcome.UNKNOWN, None


@dataclass(frozen=True)
class Ext4Info:
    """Read-only metadata parsed from ``dumpe2fs``."""

    uuid: str
    block_size: int
    block_count: int
    free_blocks: int
    blocks_per_group: int
    features: tuple[str, ...]
    state: str
    used_blocks_behind_target: int
    group_count: int


_GROUP_RE = re.compile(r"^Group\s+(\d+):\s+\(Blocks\s+(\d+)-(\d+)\)")


def _parse_block_ranges(spec: str) -> list[tuple[int, int]]:
    """Parse ``dumpe2fs`` block range lists like ``1598-8191, 9000, 9010-9020``."""
    ranges: list[tuple[int, int]] = []
    for token in spec.split(","):
        tok = token.strip()
        if not tok:
            continue
        if "-" in tok:
            lo_s, hi_s = tok.split("-", 1)
            ranges.append((int(lo_s), int(hi_s)))
        else:
            val = int(tok)
            ranges.append((val, val))
    return ranges


#: On a mounted file system a bitmap can be read between its change and its checksum's; such a
#: read is repeated after these waits. A checksum that stays wrong is an error.
LIVE_READ_WAITS_S = (0.5, 1.0, 2.0)


def inspect_ext4(
    target: Path,
    *,
    new_block_count: int | None = None,
    dumpe2fs_bin: str = "dumpe2fs",
) -> Ext4Info:
    """Inspect an ext4 filesystem or image read-only via ``dumpe2fs``.

    When *new_block_count* is provided, computes the exact count of used blocks
    at block index ``>= new_block_count`` directly from the block group bitmaps.
    """
    for wait_s in (*LIVE_READ_WAITS_S, None):
        proc = subprocess.run(
            [dumpe2fs_bin, str(target)], capture_output=True, text=True, check=False
        )
        if proc.returncode == 0 or wait_s is None or "checksum does not match" not in proc.stderr:
            break
        time.sleep(wait_s)
    if proc.returncode != 0:
        raise ConvertError(f"dumpe2fs failed on {target} (rc={proc.returncode}): {proc.stderr}")

    uuid_val = ""
    block_size = 0
    block_count = 0
    free_blocks = 0
    blocks_per_group = 0
    features: tuple[str, ...] = ()
    state = ""

    group_ranges: list[tuple[int, int, list[tuple[int, int]]]] = []
    current_group: tuple[int, int] | None = None
    current_free: list[tuple[int, int]] = []
    in_free_blocks = False

    for raw_line in proc.stdout.splitlines():
        line = raw_line.rstrip()
        if line.startswith("Filesystem UUID:"):
            uuid_val = line.split(":", 1)[1].strip()
        elif line.startswith("Block size:"):
            block_size = int(line.split(":", 1)[1].strip())
        elif line.startswith("Block count:"):
            block_count = int(line.split(":", 1)[1].strip())
        elif line.startswith("Free blocks:"):
            free_blocks = int(line.split(":", 1)[1].strip())
        elif line.startswith("Blocks per group:"):
            blocks_per_group = int(line.split(":", 1)[1].strip())
        elif line.startswith("Filesystem features:"):
            features = tuple(line.split(":", 1)[1].split())
        elif line.startswith("Filesystem state:"):
            state = line.split(":", 1)[1].strip()
        else:
            m_grp = _GROUP_RE.match(line)
            if m_grp:
                if current_group is not None:
                    group_ranges.append((current_group[0], current_group[1], current_free))
                current_group = (int(m_grp.group(2)), int(m_grp.group(3)))
                current_free = []
                in_free_blocks = False
            elif current_group is not None:
                stripped = line.strip()
                if stripped.startswith("Free blocks:"):
                    in_free_blocks = True
                    rest = stripped.split(":", 1)[1].strip()
                    if rest:
                        current_free.extend(_parse_block_ranges(rest))
                elif stripped.startswith("Free inodes:") or ":" in stripped:
                    in_free_blocks = False
                elif in_free_blocks and stripped:
                    current_free.extend(_parse_block_ranges(stripped))

    if current_group is not None:
        group_ranges.append((current_group[0], current_group[1], current_free))

    if not uuid_val or block_size <= 0 or block_count <= 0:
        raise ConvertError(f"failed to parse ext4 metadata from dumpe2fs output for {target}")

    used_tail = 0
    if new_block_count is not None and new_block_count < block_count:
        tail_lo = new_block_count
        tail_hi = block_count - 1
        for g_lo, g_hi, free_list in group_ranges:
            ov_lo = max(g_lo, tail_lo)
            ov_hi = min(g_hi, tail_hi)
            if ov_lo > ov_hi:
                continue
            total_in_tail = ov_hi - ov_lo + 1
            free_in_tail = 0
            for f_lo, f_hi in free_list:
                fl = max(f_lo, ov_lo)
                fh = min(f_hi, ov_hi)
                if fl <= fh:
                    free_in_tail += fh - fl + 1
            used_tail += max(0, total_in_tail - free_in_tail)

    return Ext4Info(
        uuid=uuid_val,
        block_size=block_size,
        block_count=block_count,
        free_blocks=free_blocks,
        blocks_per_group=blocks_per_group,
        features=features,
        state=state,
        used_blocks_behind_target=used_tail,
        group_count=len(group_ranges),
    )


def unshrinkable_features(features: tuple[str, ...]) -> list[str]:
    """Return sorted list of ext4 features present that ``resize2fs`` cannot shrink."""
    return sorted(f for f in features if f in UNSHRINKABLE_EXT4_FEATURES)


def run_e2fsck(
    target: Path,
    *,
    read_only: bool,
    force: bool = True,
    preen: bool = True,
    e2fsck_bin: str = "e2fsck",
    detached: bool = False,
) -> E2fsckResult:
    """Run ``e2fsck`` on *target* and decode its exit code.

    When ``read_only=True``, ALWAYS passes ``-n`` (never opens for writing).
    When ``detached=True``, spawns in its own session (``start_new_session=True``)
    so operator Ctrl-C / SSH SIGHUP cannot interrupt a live repair.
    """
    cmd = [e2fsck_bin]
    if force:
        cmd.append("-f")
    if read_only:
        cmd.append("-n")
    elif preen:
        cmd.append("-p")
    cmd.append(str(target))

    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        start_new_session=detached,
    )
    elapsed = time.monotonic() - t0
    outcome, flags, sig = decode_e2fsck_exit(proc.returncode)
    return E2fsckResult(
        returncode=proc.returncode,
        outcome=outcome,
        flags=flags,
        signal_name=sig,
        elapsed_s=elapsed,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def run_resize2fs(
    target: Path,
    new_blocks: int | None = None,
    *,
    resize2fs_bin: str = "resize2fs",
    progress: bool = False,
    detached: bool = False,
) -> Resize2fsResult:
    """Run ``resize2fs`` to shrink (or grow when *new_blocks* is None) *target*.

    When ``detached=True``, runs in a new session (``start_new_session=True``)
    so operator Ctrl-C (SIGINT to foreground group) or SSH disconnect (SIGHUP)
    cannot terminate ``resize2fs`` mid-move.
    """
    cmd = [resize2fs_bin]
    if progress:
        cmd.append("-p")
    cmd.append(str(target))
    if new_blocks is not None:
        cmd.append(str(new_blocks))

    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        start_new_session=detached,
    )
    elapsed = time.monotonic() - t0
    outcome, sig = decode_resize2fs_exit(proc.returncode)
    return Resize2fsResult(
        returncode=proc.returncode,
        outcome=outcome,
        signal_name=sig,
        elapsed_s=elapsed,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def file_extents_fiemap(path: Path) -> list[tuple[int, int]]:
    """Return physical ``(start_byte, length_bytes)`` extents of *path* via ``FS_IOC_FIEMAP``."""
    extents: list[tuple[int, int]] = []
    batch_count = 64
    fd = os.open(str(path), os.O_RDONLY)
    try:
        logical_offset = 0
        while True:
            buf = bytearray(_FIEMAP_HEADER_SIZE + batch_count * _FIEMAP_EXTENT_SIZE)
            struct.pack_into(
                _FIEMAP_HEADER_FMT,
                buf,
                0,
                logical_offset,
                (1 << 64) - 1 - logical_offset,
                _FIEMAP_FLAG_SYNC,
                0,
                batch_count,
                0,
            )
            fcntl.ioctl(fd, _FS_IOC_FIEMAP, buf, True)
            _st, _ln, _fl, mapped, _cnt, _rsv = struct.unpack_from(_FIEMAP_HEADER_FMT, buf, 0)
            if mapped == 0:
                break
            done = False
            for i in range(mapped):
                off = _FIEMAP_HEADER_SIZE + i * _FIEMAP_EXTENT_SIZE
                fe_log, fe_phys, fe_len, _r1, _r2, fe_flags, _r3, _r4, _r5 = struct.unpack_from(
                    _FIEMAP_EXTENT_FMT, buf, off
                )
                if not (fe_flags & _FIEMAP_EXTENT_UNKNOWN) and fe_len > 0:
                    extents.append((fe_phys, fe_len))
                logical_offset = fe_log + fe_len
                if fe_flags & _FIEMAP_EXTENT_LAST:
                    done = True
            if done or mapped < batch_count:
                break
    finally:
        os.close(fd)
    return extents


def find_tail_files_in_image(
    image_path: Path,
    new_block_count: int,
    *,
    prefix: str = "/",
    debugfs_bin: str = "debugfs",
) -> list[str]:
    """Find files inside an unmounted ext4 image with any block ``>= new_block_count``.

    Uses read-only ``debugfs`` (never ``-w``) to inspect exact filesystem block
    allocations without root or mounting.
    """
    # Walk directories inside the image via debugfs ls -p
    files_to_check: list[str] = []
    queue: list[str] = [prefix.rstrip("/") or "/"]
    seen_dirs: set[str] = set()
    while queue:
        cur = queue.pop(0)
        if cur in seen_dirs:
            continue
        seen_dirs.add(cur)
        proc = subprocess.run(
            [debugfs_bin, "-R", f"ls -p {cur}", str(image_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            if not line.startswith("/"):
                continue
            parts = line.split("/")
            # Format: /inode/mode/uid/gid/name/size/
            if len(parts) < 7:
                continue
            mode_oct = parts[2]
            name = parts[5]
            if name in (".", "..", "lost+found", ""):
                continue
            child = f"{cur.rstrip('/')}/{name}" if cur != "/" else f"/{name}"
            try:
                mode_int = int(mode_oct, 8)
            except ValueError:
                continue
            file_type = mode_int & 0o170000
            if file_type == 0o040000:
                queue.append(child)
            elif file_type == 0o100000:
                files_to_check.append(child)

    if not files_to_check:
        return []

    tail_files: list[str] = []
    for fpath in sorted(files_to_check):
        proc = subprocess.run(
            [debugfs_bin, "-R", f"blocks {fpath}", str(image_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            continue
        blocks: list[int] = []
        for tok in proc.stdout.split():
            if tok.isdigit():
                blocks.append(int(tok))
        if any(b >= new_block_count for b in blocks):
            tail_files.append(fpath)
    return tail_files


def find_tail_files_mounted(
    search_root: Path,
    new_end_bytes: int,
) -> list[Path]:
    """Find regular files below *search_root* with a physical extent at or past *new_end_bytes*."""
    tail_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                extents = file_extents_fiemap(p)
            except OSError:
                continue
            if any(phys + length > new_end_bytes for phys, length in extents):
                tail_files.append(p)
    return tail_files


def probe_vfat_uuid(boot_part_path: Path, *, blkid_bin: str = "blkid") -> str | None:
    """Read the FAT volume UUID from *boot_part_path* read-only via ``blkid``."""
    proc = subprocess.run(
        [blkid_bin, "-s", "UUID", "-o", "value", str(boot_part_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def summarize_e2fsck_result(res: E2fsckResult) -> dict[str, Any]:
    """Convert an ``E2fsckResult`` to a JSON-serializable report dict."""
    return {
        "returncode": res.returncode,
        "outcome": res.outcome.value,
        "flags": list(res.flags),
        "signal_name": res.signal_name,
        "elapsed_s": round(res.elapsed_s, 3),
    }
