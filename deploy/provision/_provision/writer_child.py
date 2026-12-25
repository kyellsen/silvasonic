#!/usr/bin/env python3
"""Privileged disk-writer child process (ADR-0057 §2.4, R2-R5).

Invoked as a single root child via ``sudo`` with ONLY ``--plan <plan.json>``.
Never trusts its parent: re-reads block-device facts, re-verifies symlink
targets, model, serial, size, and every disk-safety refusal itself, opens the
device exclusively (``O_EXCL`` + ``flock``), executes steps 1 through 6 in
strict ADR-0057 §2.4 order without mounting any partition, verifies every write
by read-back, and writes the protective MBR at sector 0 strictly last.

No CLI flag or environment variable can enable sparse-file test mode; that
switch exists solely as a private Python parameter on :func:`execute_write_plan`.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# Allow direct execution ``python3 deploy/provision/_provision/writer_child.py --plan ...``.
_PROVISION_ROOT = Path(__file__).resolve().parents[1]
if str(_PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROVISION_ROOT))

from _provision import disks, ensure_repo_import_paths  # noqa: E402
from _provision.secrets import SecretRedactor, run_clean_subprocess  # noqa: E402

ensure_repo_import_paths()

from silvasonic_layout import filesystems, table  # noqa: E402

#: Linux ``BLKRRPART`` ioctl number (``_IO(0x12, 95)``) to make the kernel drop old partitions.
BLKRRPART: int = 0x125F

#: Streaming I/O chunk size (4 MiB).
_CHUNK_BYTES: int = 4 * 1024 * 1024

#: Minimum ``data`` size used ONLY when N5 tests explicitly skip ``RULE_MIN_SIZE``.
_N5_SKIP_MIN_DATA_BYTES: int = 1 * table.GIB

_DEBUGFS_BANNER_RE: re.Pattern[str] = re.compile(r"^debugfs\s+\d+\.\d+")
_STAT_TYPE_MODE_RE: re.Pattern[str] = re.compile(r"Type:\s*(\S+)\s+Mode:\s*0?([0-7]+)")
_STAT_UID_GID_RE: re.Pattern[str] = re.compile(r"User:\s*(\d+)\s+Group:\s*(\d+)")

StepHook = Callable[[str], None]
ProgressFn = Callable[[str], None]
BlkrrpartFn = Callable[[int, Path], None]


class WriterChildError(RuntimeError):
    """Base error raised by the privileged disk-writer child."""


class PartitionRereadError(WriterChildError):
    """Raised when ``BLKRRPART`` fails or the kernel still reports old partitions (R5)."""


class ReadbackError(WriterChildError):
    """Raised when read-back verification disagrees with what was supposed to be written (R4)."""


@dataclass(frozen=True)
class PlanManifestEntry:
    """Serialized numeric ownership and mode entry for one ``data/`` path."""

    rel_path: str
    kind: Literal["dir", "file"]
    uid: int
    gid: int
    mode: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secret material)."""
        return {
            "rel_path": self.rel_path,
            "kind": self.kind,
            "uid": self.uid,
            "gid": self.gid,
            "mode": f"{self.mode:04o}",
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> PlanManifestEntry:
        """Validate and deserialize a :class:`PlanManifestEntry`."""
        rel = doc.get("rel_path")
        kind = doc.get("kind")
        uid = doc.get("uid")
        gid = doc.get("gid")
        mode_raw = doc.get("mode")
        if not isinstance(rel, str):
            raise WriterChildError(f"invalid manifest entry rel_path: {rel!r}")
        if kind not in {"dir", "file"}:
            raise WriterChildError(f"invalid manifest entry kind: {kind!r}")
        if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
            raise WriterChildError(f"invalid manifest entry uid: {uid!r}")
        if isinstance(gid, bool) or not isinstance(gid, int) or gid < 0:
            raise WriterChildError(f"invalid manifest entry gid: {gid!r}")
        if isinstance(mode_raw, str):
            mode = int(mode_raw, 8)
        elif isinstance(mode_raw, int) and not isinstance(mode_raw, bool):
            mode = mode_raw
        else:
            raise WriterChildError(f"invalid manifest entry mode: {mode_raw!r}")
        kind_lit: Literal["dir", "file"] = "dir" if kind == "dir" else "file"
        return cls(rel_path=rel, kind=kind_lit, uid=uid, gid=gid, mode=mode)


@dataclass(frozen=True)
class WritePlan:
    """Non-secret execution plan passed from parent to privileged writer child."""

    device_path: str
    expected_real_path: str
    expected_model: str
    expected_serial: str
    expected_size_bytes: int
    expected_st_rdev: int
    expected_st_ino: int
    boot_img_path: str
    boot_size_bytes: int
    boot_sha256: str
    root_img_path: str
    root_size_bytes: int
    root_sha256: str
    bootsel_dir: str
    data_dir: str
    data_manifest: tuple[PlanManifestEntry, ...]
    readback_files: tuple[str, ...]
    explicit_device: bool = False
    confirmed_serial: str | None = None
    confirmed_model: str | None = None
    confirmed_size_gib: str | None = None
    wipe: bool = False
    confirmed_wipe_serial: str | None = None
    allow_resume_station_id: str | None = None
    unmount_desktop_mounts: bool = False
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize the non-secret plan to JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "device_path": self.device_path,
            "expected_real_path": self.expected_real_path,
            "expected_model": self.expected_model,
            "expected_serial": self.expected_serial,
            "expected_size_bytes": self.expected_size_bytes,
            "expected_st_rdev": self.expected_st_rdev,
            "expected_st_ino": self.expected_st_ino,
            "boot_img_path": self.boot_img_path,
            "boot_size_bytes": self.boot_size_bytes,
            "boot_sha256": self.boot_sha256,
            "root_img_path": self.root_img_path,
            "root_size_bytes": self.root_size_bytes,
            "root_sha256": self.root_sha256,
            "bootsel_dir": self.bootsel_dir,
            "data_dir": self.data_dir,
            "data_manifest": [e.to_dict() for e in self.data_manifest],
            "readback_files": list(self.readback_files),
            "explicit_device": self.explicit_device,
            "confirmed_serial": self.confirmed_serial,
            "confirmed_model": self.confirmed_model,
            "confirmed_size_gib": self.confirmed_size_gib,
            "wipe": self.wipe,
            "confirmed_wipe_serial": self.confirmed_wipe_serial,
            "allow_resume_station_id": self.allow_resume_station_id,
            "unmount_desktop_mounts": self.unmount_desktop_mounts,
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> WritePlan:
        """Validate and parse a :class:`WritePlan` from JSON."""
        if doc.get("schema_version") != 1:
            raise WriterChildError(
                f"unsupported write plan schema_version: {doc.get('schema_version')!r}"
            )
        raw_manifest = doc.get("data_manifest")
        if not isinstance(raw_manifest, list):
            raise WriterChildError("write plan missing 'data_manifest' list")
        raw_rb = doc.get("readback_files")
        if not isinstance(raw_rb, list) or not all(isinstance(x, str) for x in raw_rb):
            raise WriterChildError("write plan missing 'readback_files' list of strings")

        def _req_str(key: str) -> str:
            val = doc.get(key)
            if not isinstance(val, str):
                raise WriterChildError(f"write plan field {key!r} must be a string")
            return val

        def _req_int(key: str) -> int:
            val = doc.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise WriterChildError(f"write plan field {key!r} must be a non-negative integer")
            return val

        def _opt_str(key: str) -> str | None:
            val = doc.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise WriterChildError(f"write plan field {key!r} must be a string or null")
            return val

        return cls(
            schema_version=1,
            device_path=_req_str("device_path"),
            expected_real_path=_req_str("expected_real_path"),
            expected_model=_req_str("expected_model"),
            expected_serial=_req_str("expected_serial"),
            expected_size_bytes=_req_int("expected_size_bytes"),
            expected_st_rdev=_req_int("expected_st_rdev"),
            expected_st_ino=_req_int("expected_st_ino"),
            boot_img_path=_req_str("boot_img_path"),
            boot_size_bytes=_req_int("boot_size_bytes"),
            boot_sha256=_req_str("boot_sha256"),
            root_img_path=_req_str("root_img_path"),
            root_size_bytes=_req_int("root_size_bytes"),
            root_sha256=_req_str("root_sha256"),
            bootsel_dir=_req_str("bootsel_dir"),
            data_dir=_req_str("data_dir"),
            data_manifest=tuple(PlanManifestEntry.from_dict(item) for item in raw_manifest),
            readback_files=tuple(raw_rb),
            explicit_device=bool(doc.get("explicit_device", False)),
            confirmed_serial=_opt_str("confirmed_serial"),
            confirmed_model=_opt_str("confirmed_model"),
            confirmed_size_gib=_opt_str("confirmed_size_gib"),
            wipe=bool(doc.get("wipe", False)),
            confirmed_wipe_serial=_opt_str("confirmed_wipe_serial"),
            allow_resume_station_id=_opt_str("allow_resume_station_id"),
            unmount_desktop_mounts=bool(doc.get("unmount_desktop_mounts", False)),
        )


@dataclass(frozen=True)
class StepTiming:
    """Recorded bytes and elapsed time for one write step."""

    step: str
    bytes_transferred: int
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "step": self.step,
            "bytes_transferred": self.bytes_transferred,
            "seconds": round(self.seconds, 4),
        }


@dataclass(frozen=True)
class WriteResult:
    """Non-secret result emitted by the privileged writer child."""

    gpt_guid: str
    total_bytes: int
    total_seconds: float
    steps: tuple[StepTiming, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "gpt_guid": self.gpt_guid,
            "total_bytes": self.total_bytes,
            "total_seconds": round(self.total_seconds, 4),
            "steps": [s.to_dict() for s in self.steps],
        }


def save_write_plan(plan: WritePlan, path: Path) -> None:
    """Write a non-secret :class:`WritePlan` with mode ``0600`` and ``O_NOFOLLOW``."""
    payload = (json.dumps(plan.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def load_write_plan(path: Path) -> WritePlan:
    """Load and validate a :class:`WritePlan` from *path*, refusing symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WriterChildError(f"refusing symlink or non-regular write plan: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WriterChildError(f"cannot read write plan {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise WriterChildError("write plan must be a JSON object")
    return WritePlan.from_dict(doc)


def _format_step_line(step: str, nbytes: int, elapsed_s: float) -> str:
    mib = nbytes / (1024 * 1024)
    rate_mibs = mib / max(elapsed_s, 1e-6)
    return f"  [{step}] {mib:.2f} MiB in {elapsed_s:.2f} s ({rate_mibs:.1f} MiB/s)"


def _format_total_line(total_bytes: int, total_s: float) -> str:
    mib = total_bytes / (1024 * 1024)
    rate_mibs = mib / max(total_s, 1e-6)
    return f"Total: {mib:.2f} MiB in {total_s:.2f} s ({rate_mibs:.1f} MiB/s)"


def is_sparse_target_zero(fd: int, offset: int, size: int) -> bool:
    """Return True ONLY when *fd* is a regular file whose ``[offset, offset+size)`` is all holes.

    On a block device (SD card or NVMe SSD) or a file with allocated data blocks in the
    target range, we cannot guarantee that skipped blocks read as zeros, so this returns
    ``False`` and the caller writes every byte (chief_1 Speed).
    """
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        return False
    if not hasattr(os, "SEEK_DATA"):
        return False
    try:
        next_data = os.lseek(fd, offset, os.SEEK_DATA)
    except OSError as exc:
        return exc.errno == errno.ENXIO
    return next_data >= offset + size


def _pwrite_all(fd: int, data: bytes | memoryview, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)


def write_image_to_fd(
    src_path: Path,
    dst_fd: int,
    dst_offset: int,
    expected_size: int,
    *,
    allow_sparse_skip: bool = True,
) -> int:
    """Stream *src_path* to *dst_fd* at *dst_offset* and fsync.

    Skips all-zero chunks ONLY when *allow_sparse_skip* is True AND
    :func:`is_sparse_target_zero` proves the target range reads as zeros.
    """
    target_zero = allow_sparse_skip and is_sparse_target_zero(dst_fd, dst_offset, expected_size)
    zero_buf = b"\x00" * _CHUNK_BYTES
    copied = 0
    with src_path.open("rb") as src_fh:
        while copied < expected_size:
            to_read = min(_CHUNK_BYTES, expected_size - copied)
            chunk = src_fh.read(to_read)
            if not chunk:
                raise WriterChildError(
                    f"source image {src_path.name} shorter than expected {expected_size} bytes"
                )
            skip = target_zero and (
                chunk == zero_buf[: len(chunk)] if len(chunk) <= len(zero_buf) else not any(chunk)
            )
            if not skip:
                _pwrite_all(dst_fd, chunk, dst_offset + copied)
            copied += len(chunk)
    os.fsync(dst_fd)
    return copied


def hash_fd_range(fd: int, offset: int, size: int) -> str:
    """Drop page cache for ``[offset, offset+size)`` and return lowercase SHA-256."""
    if hasattr(os, "posix_fadvise") and size > 0:
        with contextlib.suppress(OSError):
            os.posix_fadvise(fd, offset, size, os.POSIX_FADV_DONTNEED)
    digest = hashlib.sha256()
    remaining = size
    pos = offset
    while remaining > 0:
        chunk = os.pread(fd, min(_CHUNK_BYTES, remaining), pos)
        if not chunk:
            raise ReadbackError(
                f"short read at offset {pos}: expected {remaining} more bytes from target"
            )
        digest.update(chunk)
        pos += len(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _default_blkrrpart(fd: int, target_path: Path) -> None:
    try:
        fcntl.ioctl(fd, BLKRRPART)
    except OSError as exc:
        raise PartitionRereadError(
            f"failed to re-read partition table (BLKRRPART) on {target_path}: "
            f"{exc.strerror or exc}; kernel may still list old partitions"
        ) from exc


def _run_tool(
    cmd: Sequence[str],
    *,
    redactor: SecretRedactor | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[bytes]:
    if not cmd:
        raise WriterChildError("empty tool command")
    resolved = shutil.which(cmd[0]) if not os.path.isabs(cmd[0]) else cmd[0]
    if resolved is None:
        raise WriterChildError(f"required workstation tool not found on PATH: {cmd[0]!r}")
    return run_clean_subprocess([resolved, *cmd[1:]], redactor=redactor, timeout=timeout)


def _assert_safe_debugfs_path(path_str: str) -> str:
    if any(ch in path_str for ch in ('"', "\n", "\r", "\x00")):
        raise WriterChildError(f"unsafe character in debugfs path: {path_str!r}")
    return path_str


def _run_debugfs_script(
    ext4_target: str,
    commands: Sequence[str],
    *,
    write: bool,
    work_dir: Path,
    redactor: SecretRedactor | None = None,
) -> tuple[str, list[str]]:
    """Run a batch of ``debugfs`` commands from a ``0600`` temp file; return stdout + errors."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=work_dir,
        prefix=".dbg-",
        suffix=".cmd",
        delete=False,
    ) as tf:
        cmd_path = Path(tf.name)
        os.chmod(cmd_path, 0o600)
        tf.write("\n".join(commands) + "\n")
    try:
        argv = ["debugfs"]
        if write:
            argv.append("-w")
        argv.extend(["-f", str(cmd_path), ext4_target])
        proc = _run_tool(argv, redactor=redactor)
        stderr_lines = [
            line.strip()
            for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
            if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
        ]
        if proc.returncode != 0:
            raise WriterChildError(
                f"debugfs exited with status {proc.returncode}: {'; '.join(stderr_lines)}"
            )
        return proc.stdout.decode("utf-8", errors="replace"), stderr_lines
    finally:
        with contextlib.suppress(OSError):
            cmd_path.unlink(missing_ok=True)


def _debugfs_cat_bytes(
    ext4_target: str,
    inner_path: str,
    *,
    redactor: SecretRedactor | None = None,
) -> bytes:
    safe_path = _assert_safe_debugfs_path(inner_path)
    proc = _run_tool(["debugfs", "-R", f'cat "{safe_path}"', ext4_target], redactor=redactor)
    stderr_lines = [
        line.strip()
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
    ]
    if proc.returncode != 0 or stderr_lines:
        raise ReadbackError(
            f"debugfs read-back failed for {inner_path}: "
            f"{'; '.join(stderr_lines) or f'exit {proc.returncode}'}"
        )
    return proc.stdout


def _parse_debugfs_stat_blocks(
    stdout: str, expected_paths: Sequence[str]
) -> dict[str, tuple[str, int, int, int]]:
    """Parse batched ``stat "<path>"`` output into ``{path: (type, uid, gid, perm_mode)}``."""
    results: dict[str, tuple[str, int, int, int]] = {}
    current_path: str | None = None
    cur_type: str | None = None
    cur_mode: int | None = None
    cur_uid: int | None = None
    cur_gid: int | None = None
    path_iter = iter(expected_paths)

    def _flush() -> None:
        nonlocal current_path, cur_type, cur_mode, cur_uid, cur_gid
        if current_path is not None and (
            cur_type is not None
            and cur_mode is not None
            and cur_uid is not None
            and cur_gid is not None
        ):
            results[current_path] = (cur_type, cur_uid, cur_gid, cur_mode)
        cur_type = None
        cur_mode = None
        cur_uid = None
        cur_gid = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("debugfs:") and "stat " in line:
            _flush()
            current_path = next(path_iter, None)
            continue
        if current_path is None:
            continue
        m_tm = _STAT_TYPE_MODE_RE.search(line)
        if m_tm is not None:
            cur_type = m_tm.group(1).lower()
            cur_mode = int(m_tm.group(2), 8)
            continue
        m_ug = _STAT_UID_GID_RE.search(line)
        if m_ug is not None:
            cur_uid = int(m_ug.group(1))
            cur_gid = int(m_ug.group(2))
            continue
    _flush()
    return results


def _verify_single_inode_stat(
    ext4_target: str,
    inner_path: str,
    *,
    expected_kind: Literal["dir", "file"],
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    work_dir: Path,
    redactor: SecretRedactor | None = None,
) -> None:
    safe_path = _assert_safe_debugfs_path(inner_path)
    stdout, stderr_lines = _run_debugfs_script(
        ext4_target,
        [f'stat "{safe_path}"'],
        write=False,
        work_dir=work_dir,
        redactor=redactor,
    )
    if stderr_lines:
        raise ReadbackError(f"debugfs stat error for {inner_path}: {'; '.join(stderr_lines)}")
    parsed = _parse_debugfs_stat_blocks(stdout, [inner_path])
    if inner_path not in parsed:
        raise ReadbackError(f"debugfs stat returned no inode record for {inner_path}")
    actual_type, actual_uid, actual_gid, actual_mode = parsed[inner_path]
    want_type = "directory" if expected_kind == "dir" else "regular"
    if (
        actual_type != want_type
        or actual_uid != expected_uid
        or actual_gid != expected_gid
        or actual_mode != expected_mode
    ):
        raise ReadbackError(
            f"read-back inode mismatch for {inner_path}: "
            f"expected ({want_type}, {expected_uid}:{expected_gid}, {expected_mode:04o}), "
            f"got ({actual_type}, {actual_uid}:{actual_gid}, {actual_mode:04o})"
        )


@contextlib.contextmanager
def _exclusive_device_handle(
    real_path: Path,
    *,
    expected_st_rdev: int,
    expected_st_ino: int,
    allow_regular_file: bool,
) -> Any:
    """Open *real_path* exclusively with ``O_EXCL`` + ``flock`` and verify inode/rdev."""
    lock_fd = os.open(str(real_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WriterChildError(
                f"device {real_path} is busy (locked by another provisioning process)"
            ) from exc

        class _Handle:
            def __init__(self) -> None:
                self.fd: int = -1
                self.is_blk: bool = False
                self.acquire()

            def acquire(self) -> None:
                if self.fd >= 0:
                    return
                try:
                    fd = os.open(
                        str(real_path),
                        os.O_RDWR | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    )
                except OSError as exc:
                    raise WriterChildError(
                        f"cannot open {real_path} exclusively (O_EXCL): {exc.strerror or exc}"
                    ) from exc
                st = os.fstat(fd)
                is_blk = stat.S_ISBLK(st.st_mode)
                is_reg = stat.S_ISREG(st.st_mode)
                if not is_blk and not (allow_regular_file and is_reg):
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"{real_path} is not a block device on open",
                    )
                if expected_st_rdev and st.st_rdev != expected_st_rdev:
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"device major/minor for {real_path} changed at open",
                    )
                if expected_st_ino and st.st_ino != expected_st_ino:
                    os.close(fd)
                    raise disks.DiskRefusalError(
                        disks.RULE_NODE_TYPE,
                        f"device inode for {real_path} changed at open",
                    )
                self.fd = fd
                self.is_blk = is_blk

            def release_for_tool(self) -> None:
                if self.fd >= 0 and self.is_blk:
                    os.fsync(self.fd)
                    os.close(self.fd)
                    self.fd = -1

            def close(self) -> None:
                if self.fd >= 0:
                    with contextlib.suppress(OSError):
                        os.fsync(self.fd)
                    os.close(self.fd)
                    self.fd = -1

            @contextlib.contextmanager
            def yield_to_external_tool(self) -> Any:
                # External tools (mkfs.vfat/mke2fs/e2fsck) open real block devices with O_EXCL
                # themselves; release our O_EXCL fd while keeping the flock anchor held, then
                # immediately re-acquire O_EXCL and re-verify fstat.
                if self.is_blk:
                    self.release_for_tool()
                    try:
                        yield
                    finally:
                        self.acquire()
                else:
                    os.fsync(self.fd)
                    yield

        handle = _Handle()
        try:
            yield handle
        finally:
            handle.close()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _clear_table_on_fd(fd: int, layout: table.DiskLayout) -> None:
    """Zero sector 0 and both GPT areas directly through the open ``O_EXCL`` *fd* (L2)."""
    sector_size = layout.sector_size
    ent_sectors = table.entry_array_sectors(sector_size)
    backup_header_lba = layout.total_sectors - 1
    backup_entries_lba = backup_header_lba - ent_sectors
    zero_sector = b"\x00" * sector_size
    zero_entries = b"\x00" * (ent_sectors * sector_size)
    steps: tuple[tuple[int, bytes], ...] = (
        (0, zero_sector),
        (1 * sector_size, zero_sector),
        (2 * sector_size, zero_entries),
        (backup_entries_lba * sector_size, zero_entries),
        (backup_header_lba * sector_size, zero_sector),
    )
    for offset, payload in steps:
        _pwrite_all(fd, payload, offset)
        os.fsync(fd)


def _write_gpt_on_fd(
    fd: int,
    layout: table.DiskLayout,
    identifiers: table.GptIdentifiers,
    *,
    hook: table.WriteHook | None = None,
) -> None:
    """Write GPT structures directly through the open ``O_EXCL`` *fd*, sector 0 strictly last."""
    encoded = table.encode_gpt(layout, identifiers)
    sector_size = encoded.sector_size
    sector0 = os.pread(fd, sector_size, 0)
    if len(sector0) != sector_size or any(sector0):
        raise table.InvalidLayoutError(
            "sector 0 is not blank; clear_table must run before write_gpt"
        )
    steps: tuple[tuple[str, int, bytes], ...] = (
        ("backup_entries", encoded.backup_entries_lba * sector_size, encoded.backup_entries),
        ("backup_header", encoded.backup_header_lba * sector_size, encoded.backup_header),
        ("primary_entries", encoded.primary_entries_lba * sector_size, encoded.primary_entries),
        ("primary_header", encoded.primary_header_lba * sector_size, encoded.primary_header),
        ("protective_mbr", 0, encoded.protective_mbr),
    )
    for name, offset, payload in steps:
        if hook is not None:
            hook(f"before_{name}")
        _pwrite_all(fd, payload, offset)
        os.fsync(fd)
        if hook is not None:
            hook(f"after_{name}")


def _child_reverify_plan(
    plan: WritePlan,
    *,
    facts_reader: disks.DiskFactsReader,
    unmount_runner: disks.SubprocessRunner,
    redactor: SecretRedactor | None,
    _allow_sparse_file_for_tests: bool,
    _skip_checks_for_tests: frozenset[str],
) -> tuple[disks.DiskInfo, table.DiskLayout]:
    """Re-read disk facts and verify every identity field and refusal rule independently (R3)."""
    disks.verify_symlink_unchanged(
        Path(plan.device_path),
        expected_real_path=plan.expected_real_path,
        expected_st_rdev=plan.expected_st_rdev,
        expected_st_ino=plan.expected_st_ino,
    )
    all_disks = facts_reader()
    disk = disks.resolve_device_disk(
        Path(plan.device_path),
        all_disks,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
    )
    if disk.real_path != plan.expected_real_path:
        raise disks.DiskRefusalError(
            disks.RULE_NODE_TYPE,
            f"resolved device path mismatch: plan={plan.expected_real_path!r}, "
            f"actual={disk.real_path!r}",
        )
    if disk.model != plan.expected_model:
        raise disks.DiskRefusalError(
            disks.RULE_SERIAL,
            f"disk model changed since plan: plan={plan.expected_model!r}, actual={disk.model!r}",
        )
    if disk.serial != plan.expected_serial:
        raise disks.DiskRefusalError(
            disks.RULE_SERIAL,
            f"disk serial changed since plan: plan={plan.expected_serial!r}, "
            f"actual={disk.serial!r}",
        )
    if disk.size_bytes != plan.expected_size_bytes:
        raise disks.DiskRefusalError(
            disks.RULE_MIN_SIZE,
            f"disk size changed since plan: plan={plan.expected_size_bytes}, "
            f"actual={disk.size_bytes}",
        )
    if plan.wipe and (
        not disk.serial.strip()
        or plan.confirmed_wipe_serial is None
        or plan.confirmed_wipe_serial.strip() != disk.serial.strip()
    ):
        raise disks.DiskRefusalError(
            disks.RULE_STATION_DATA,
            f"--wipe on {disk.path} requires matching confirmed disk serial",
        )

    # First validate all non-mount rules (and desktop-only mounts if plan allows unmount).
    layout = disks.validate_target_disk(
        disk,
        all_disks,
        explicit_device=plan.explicit_device,
        confirmed_serial=plan.confirmed_serial,
        confirmed_model=plan.confirmed_model,
        confirmed_size_gib=plan.confirmed_size_gib,
        wipe=plan.wipe,
        confirmed_wipe_serial=plan.confirmed_wipe_serial,
        allow_resume_station_id=plan.allow_resume_station_id,
        allow_desktop_mounts_to_unmount=plan.unmount_desktop_mounts,
        redactor=redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=_skip_checks_for_tests,
    )

    # L2: desktop automounts are unmounted directly inside this single root child (no extra sudo).
    if (
        plan.unmount_desktop_mounts
        and disk.desktop_mountpoints()
        and disks.RULE_MOUNTED not in _skip_checks_for_tests
    ):
        disks.unmount_desktop_mounts(
            disk,
            use_sudo=False,
            redactor=redactor,
            runner=unmount_runner,
        )
        all_disks = facts_reader()
        disk = disks.resolve_device_disk(
            Path(plan.device_path),
            all_disks,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        )
        layout = disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=plan.explicit_device,
            confirmed_serial=plan.confirmed_serial,
            confirmed_model=plan.confirmed_model,
            confirmed_size_gib=plan.confirmed_size_gib,
            wipe=plan.wipe,
            confirmed_wipe_serial=plan.confirmed_wipe_serial,
            allow_resume_station_id=plan.allow_resume_station_id,
            allow_desktop_mounts_to_unmount=False,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=_skip_checks_for_tests,
        )

    if layout is None:
        layout = table.compute_layout(
            disk.size_bytes,
            min_data_bytes=_N5_SKIP_MIN_DATA_BYTES,
        )
    return disk, layout


def execute_write_plan(
    plan: WritePlan,
    *,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
    _step_hook: StepHook | None = None,
    _blkrrpart_fn: BlkrrpartFn | None = None,
    _force_blkrrpart_for_tests: bool = False,
    _seeded_fault_for_tests: str | None = None,
) -> WriteResult:
    """Execute steps 1b..6 of ADR-0057 §2.4 after independently re-verifying every guard."""

    def _emit_step(point: str) -> None:
        if _step_hook is not None:
            _step_hook(point)

    def _report(line: str) -> None:
        if progress_fn is not None:
            progress_fn(line)

    disk, layout = _child_reverify_plan(
        plan,
        facts_reader=facts_reader,
        unmount_runner=unmount_runner,
        redactor=redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=_skip_checks_for_tests,
    )
    real_path = Path(disk.real_path)
    bootsel_part = layout.partition_by_label("bootsel")
    if bootsel_part.start_lba != 2048:
        raise WriterChildError(
            f"bootsel start LBA must be 2048 (1 MiB), got {bootsel_part.start_lba}"
        )

    boot_img = Path(plan.boot_img_path)
    root_img = Path(plan.root_img_path)
    bootsel_dir = Path(plan.bootsel_dir)
    data_dir = Path(plan.data_dir)
    work_dir = data_dir.parent

    steps_log: list[StepTiming] = []
    total_start = time.monotonic()
    total_bytes = 0

    def _record_step(name: str, nbytes: int, t0: float) -> None:
        nonlocal total_bytes
        elapsed = time.monotonic() - t0
        total_bytes += nbytes
        steps_log.append(StepTiming(step=name, bytes_transferred=nbytes, seconds=elapsed))
        _report(_format_step_line(name, nbytes, elapsed))

    with _exclusive_device_handle(
        real_path,
        expected_st_rdev=plan.expected_st_rdev,
        expected_st_ino=plan.expected_st_ino,
        allow_regular_file=_allow_sparse_file_for_tests,
    ) as handle:
        # TOCTOU guard: re-verify original path/symlink AFTER exclusive open.
        disks.verify_symlink_unchanged(
            Path(plan.device_path),
            expected_real_path=plan.expected_real_path,
            expected_st_rdev=plan.expected_st_rdev,
            expected_st_ino=plan.expected_st_ino,
        )

        # ── Step 1: clear sector 0 and both GPT areas on O_EXCL fd, then BLKRRPART (R2, R5, L2) ──
        t0 = time.monotonic()
        _emit_step("before_clear_table")
        _clear_table_on_fd(handle.fd, layout)
        _emit_step("after_clear_table")

        run_blkrrpart = handle.is_blk or _force_blkrrpart_for_tests or _blkrrpart_fn is not None
        if run_blkrrpart:
            reread = _blkrrpart_fn if _blkrrpart_fn is not None else _default_blkrrpart
            reread(handle.fd, real_path)
            # Confirm the kernel dropped all old partitions before mkfs.vfat (R5).
            post_disks = facts_reader()
            for post_d in post_disks:
                if post_d.real_path == disk.real_path and post_d.children:
                    part_names = [c.name for c in post_d.children]
                    raise PartitionRereadError(
                        f"kernel still lists old partition(s) after BLKRRPART on {real_path}: "
                        f"{', '.join(part_names)}; refusing before mkfs.vfat"
                    )
        _emit_step("after_blkrrpart")
        _record_step("clear-table", 68 * table.SECTOR_SIZE, t0)

        # ── Step 2: bootsel FAT32 at sector 2048 + autoboot.txt + read-back (R2, R5) ──
        t0 = time.monotonic()
        _emit_step("before_bootsel")
        bootsel_off = bootsel_part.offset_bytes(layout.sector_size)
        bootsel_size = bootsel_part.size_bytes(layout.sector_size)
        autoboot_src = bootsel_dir / "autoboot.txt"
        expected_autoboot = autoboot_src.read_bytes()

        mkfs_cmd = filesystems.bootsel_mkfs_args(
            real_path,
            offset_bytes=bootsel_off,
            size_bytes=bootsel_size,
            sector_size=layout.sector_size,
        )
        mcopy_img = filesystems.mcopy_target(real_path, offset_bytes=bootsel_off)
        with handle.yield_to_external_tool():
            p_vfat = _run_tool(mkfs_cmd, redactor=redactor)
            if p_vfat.returncode != 0:
                err = p_vfat.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mkfs.vfat failed on bootsel: {err}")
            p_mcopy = _run_tool(
                ["mcopy", "-i", mcopy_img, str(autoboot_src), "::/autoboot.txt"],
                redactor=redactor,
            )
            if p_mcopy.returncode != 0:
                err = p_mcopy.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mcopy autoboot.txt failed: {err}")
            if _seeded_fault_for_tests == "bootsel_autoboot":
                bad_ab = work_dir / ".bad-autoboot.tmp"
                bad_ab.write_bytes(b"[all]\nboot_partition=9\n")
                try:
                    _run_tool(
                        ["mcopy", "-o", "-i", mcopy_img, str(bad_ab), "::/autoboot.txt"],
                        redactor=redactor,
                    )
                finally:
                    bad_ab.unlink(missing_ok=True)
            p_mtype = _run_tool(
                ["mtype", "-i", mcopy_img, "::/autoboot.txt"],
                redactor=redactor,
            )
            if p_mtype.returncode != 0 or p_mtype.stdout != expected_autoboot:
                raise ReadbackError("bootsel autoboot.txt read-back mismatch")
        _emit_step("after_bootsel")
        _record_step("bootsel", len(expected_autoboot), t0)

        # ── Step 3: boot-a, root-a, boot-b, root-b + uncached read-back hash (R2, R4) ──
        slot_specs: tuple[tuple[str, Path, int, str, bool], ...] = (
            ("boot-a", boot_img, plan.boot_size_bytes, plan.boot_sha256, False),
            ("root-a", root_img, plan.root_size_bytes, plan.root_sha256, True),
            ("boot-b", boot_img, plan.boot_size_bytes, plan.boot_sha256, False),
            ("root-b", root_img, plan.root_size_bytes, plan.root_sha256, True),
        )
        for label, img_path, img_size, expected_sha, allow_sparse in slot_specs:
            t0 = time.monotonic()
            _emit_step(f"before_{label}")
            part = layout.partition_by_label(label)
            if img_size > part.size_bytes(layout.sector_size):
                raise WriterChildError(
                    f"image {img_path.name} ({img_size} B) exceeds partition {label} "
                    f"({part.size_bytes(layout.sector_size)} B)"
                )
            off = part.offset_bytes(layout.sector_size)
            written_bytes = write_image_to_fd(
                img_path,
                handle.fd,
                off,
                img_size,
                allow_sparse_skip=allow_sparse,
            )
            if _seeded_fault_for_tests == f"image_{label}":
                orig = os.pread(handle.fd, 1, off)
                _pwrite_all(handle.fd, bytes([orig[0] ^ 0xFF]), off)
                os.fsync(handle.fd)
            actual_sha = hash_fd_range(handle.fd, off, img_size)
            if actual_sha != expected_sha:
                raise ReadbackError(
                    f"{label} image read-back SHA-256 mismatch: "
                    f"expected {expected_sha}, got {actual_sha}"
                )
            _emit_step(f"after_{label}")
            _record_step(label, written_bytes * 2, t0)

        # ── Step 4: machine-id into both roots + read-back + post-mid hash (R2, R4, R5) ──
        mid_src = data_dir / "host" / "machine-id"
        expected_mid_bytes = mid_src.read_bytes()
        post_mid_root_hashes: dict[str, str] = {}

        for root_label in ("root-a", "root-b"):
            t0 = time.monotonic()
            _emit_step(f"before_machine_id_{root_label}")
            r_part = layout.partition_by_label(root_label)
            r_off = r_part.offset_bytes(layout.sector_size)
            r_target = filesystems.ext4_offset_target(real_path, offset_bytes=r_off)

            if _seeded_fault_for_tests != f"machine_id_{root_label}":
                safe_src = _assert_safe_debugfs_path(str(mid_src))
                mid_mode = (
                    0o644
                    if _seeded_fault_for_tests == "machine_id_mode" and root_label == "root-a"
                    else 0o444
                )
                with handle.yield_to_external_tool():
                    _run_debugfs_script(
                        r_target,
                        [
                            "rm /etc/machine-id",
                            f'write "{safe_src}" /etc/machine-id',
                            "set_inode_field /etc/machine-id uid 0",
                            "set_inode_field /etc/machine-id gid 0",
                            f"set_inode_field /etc/machine-id mode 0{stat.S_IFREG | mid_mode:o}",
                        ],
                        write=True,
                        work_dir=work_dir,
                        redactor=redactor,
                    )

            with handle.yield_to_external_tool():
                actual_mid = _debugfs_cat_bytes(r_target, "/etc/machine-id", redactor=redactor)
                if actual_mid != expected_mid_bytes:
                    raise ReadbackError(f"{root_label} /etc/machine-id read-back content mismatch")
                _verify_single_inode_stat(
                    r_target,
                    "/etc/machine-id",
                    expected_kind="file",
                    expected_uid=0,
                    expected_gid=0,
                    expected_mode=0o444,
                    work_dir=work_dir,
                    redactor=redactor,
                )

            post_mid_root_hashes[root_label] = hash_fd_range(handle.fd, r_off, plan.root_size_bytes)
            _emit_step(f"after_machine_id_{root_label}")
            _record_step(f"machine-id-{root_label}", len(expected_mid_bytes), t0)

        # ── Step 5: data ext4 + uid/gid/mode + e2fsck + full read-back + 4-slot re-hash ──
        t0 = time.monotonic()
        _emit_step("before_data")
        data_part = layout.partition_by_label("data")
        data_off = data_part.offset_bytes(layout.sector_size)
        data_size = data_part.size_bytes(layout.sector_size)
        data_target = filesystems.ext4_offset_target(real_path, offset_bytes=data_off)

        mke2fs_cmd = filesystems.mke2fs_data_args(
            real_path,
            source_dir=data_dir,
            offset_bytes=data_off,
            size_bytes=data_size,
        )
        with handle.yield_to_external_tool():
            p_mkfs = _run_tool(mke2fs_cmd, redactor=redactor)
            if p_mkfs.returncode != 0:
                err = p_mkfs.stderr.decode("utf-8", errors="replace").strip()
                raise WriterChildError(f"mke2fs failed on data partition: {err}")

            # Build debugfs -w ownership & mode commands from the manifest.
            owner_cmds: list[str] = []
            for entry in plan.data_manifest:
                inner = "/" if entry.rel_path == "" else f"/{entry.rel_path}"
                safe_inner = _assert_safe_debugfs_path(inner)
                type_bits = stat.S_IFDIR if entry.kind == "dir" else stat.S_IFREG
                full_mode = type_bits | entry.mode

                uid_val = entry.uid
                gid_val = entry.gid
                mode_val = full_mode
                if _seeded_fault_for_tests == "data_chown_uid" and entry.rel_path == "silvasonic":
                    uid_val = 0
                elif (
                    _seeded_fault_for_tests == "data_chown_gid" and entry.rel_path == "host/journal"
                ):
                    gid_val = 0
                elif (
                    _seeded_fault_for_tests == "data_chmod_mode"
                    and entry.rel_path == "identity/gateway.env"
                ):
                    mode_val = stat.S_IFREG | 0o644

                owner_cmds.append(f'set_inode_field "{safe_inner}" uid {uid_val}')
                owner_cmds.append(f'set_inode_field "{safe_inner}" gid {gid_val}')
                owner_cmds.append(f'set_inode_field "{safe_inner}" mode 0{mode_val:o}')

            if owner_cmds:
                _run_debugfs_script(
                    data_target,
                    owner_cmds,
                    write=True,
                    work_dir=work_dir,
                    redactor=redactor,
                )

            if _seeded_fault_for_tests == "data_entry_kind":
                # Replace empty directory /host/caddy (not in readback_files) with a regular file
                # of identical uid/gid/mode so ONLY the entry-kind check in stat read-back catches
                # it (e2fsck stays clean and readback_files never opens /host/caddy).
                caddy_entry = next(
                    (e for e in plan.data_manifest if e.rel_path == "host/caddy"), None
                )
                if caddy_entry is not None:
                    empty_tmp = work_dir / ".kind-seed.tmp"
                    empty_tmp.write_bytes(b"")
                    file_mode = stat.S_IFREG | caddy_entry.mode
                    try:
                        _run_debugfs_script(
                            data_target,
                            [
                                "rmdir /host/caddy",
                                f'write "{_assert_safe_debugfs_path(str(empty_tmp))}" /host/caddy',
                                f"set_inode_field /host/caddy uid {caddy_entry.uid}",
                                f"set_inode_field /host/caddy gid {caddy_entry.gid}",
                                f"set_inode_field /host/caddy mode 0{file_mode:o}",
                            ],
                            write=True,
                            work_dir=work_dir,
                            redactor=redactor,
                        )
                    finally:
                        empty_tmp.unlink(missing_ok=True)

            if _seeded_fault_for_tests == "e2fsck_corrupt":
                _run_debugfs_script(
                    data_target,
                    ["set_inode_field / links_count 99"],
                    write=True,
                    work_dir=work_dir,
                    redactor=redactor,
                )

            if _seeded_fault_for_tests == "corrupt_identity_file":
                corrupt_tmp = work_dir / ".corrupt-seed.tmp"
                corrupt_tmp.write_bytes(b"CORRUPTED\n")
                try:
                    _run_debugfs_script(
                        data_target,
                        [
                            "rm /identity/station-id",
                            f'write "{_assert_safe_debugfs_path(str(corrupt_tmp))}" '
                            "/identity/station-id",
                            "set_inode_field /identity/station-id uid 0",
                            "set_inode_field /identity/station-id gid 0",
                            f"set_inode_field /identity/station-id mode 0{stat.S_IFREG | 0o644:o}",
                        ],
                        write=True,
                        work_dir=work_dir,
                        redactor=redactor,
                    )
                finally:
                    corrupt_tmp.unlink(missing_ok=True)

            # e2fsck -fn read-only consistency check.
            p_fsck = _run_tool(["e2fsck", "-fn", data_target], redactor=redactor)
            if p_fsck.returncode != 0:
                err = p_fsck.stderr.decode("utf-8", errors="replace").strip()
                raise ReadbackError(
                    f"e2fsck -fn failed on data partition (exit {p_fsck.returncode}): {err}"
                )

            # Read back owner, group, and mode of EVERY manifest entry (R4).
            if plan.data_manifest:
                stat_paths = [
                    "/" if e.rel_path == "" else f"/{e.rel_path}" for e in plan.data_manifest
                ]
                stat_cmds = [f'stat "{_assert_safe_debugfs_path(p)}"' for p in stat_paths]
                stat_out, stat_errs = _run_debugfs_script(
                    data_target,
                    stat_cmds,
                    write=False,
                    work_dir=work_dir,
                    redactor=redactor,
                )
                if stat_errs:
                    raise ReadbackError(
                        f"debugfs stat errors during data read-back: {'; '.join(stat_errs)}"
                    )
                parsed_stats = _parse_debugfs_stat_blocks(stat_out, stat_paths)
                for entry, inner in zip(plan.data_manifest, stat_paths, strict=True):
                    if inner not in parsed_stats:
                        raise ReadbackError(f"data read-back missing inode stat for {inner}")
                    actual_type, actual_uid, actual_gid, actual_mode = parsed_stats[inner]
                    want_type = "directory" if entry.kind == "dir" else "regular"
                    if (
                        actual_type != want_type
                        or actual_uid != entry.uid
                        or actual_gid != entry.gid
                        or actual_mode != entry.mode
                    ):
                        raise ReadbackError(
                            f"data read-back mismatch for {inner}: "
                            f"expected ({want_type}, {entry.uid}:{entry.gid}, {entry.mode:04o}), "
                            f"got ({actual_type}, {actual_uid}:{actual_gid}, {actual_mode:04o})"
                        )

            # Read back every identity and critical file's exact bytes (R4, never logging content).
            rb_bytes_total = 0
            for rel in plan.readback_files:
                expected_bytes = (data_dir / rel).read_bytes()
                actual_bytes = _debugfs_cat_bytes(data_target, f"/{rel}", redactor=redactor)
                if actual_bytes != expected_bytes:
                    raise ReadbackError(
                        f"data read-back content mismatch for /{rel} "
                        f"(expected {len(expected_bytes)} B, got {len(actual_bytes)} B)"
                    )
                rb_bytes_total += len(actual_bytes)

        slot_corrupt_map = {
            "corrupt_slot_after_data": "boot-a",
            "corrupt_slot_after_data_boot-a": "boot-a",
            "corrupt_slot_after_data_boot-b": "boot-b",
            "corrupt_slot_after_data_root-a": "root-a",
            "corrupt_slot_after_data_root-b": "root-b",
        }
        corrupt_slot_label = slot_corrupt_map.get(_seeded_fault_for_tests or "")
        if corrupt_slot_label is not None:
            # Seed a simulated overrun into the named slot's first sector to prove R5 catches it.
            slot_off = layout.partition_by_label(corrupt_slot_label).offset_bytes(
                layout.sector_size
            )
            orig = os.pread(handle.fd, 1, slot_off)
            flipped = bytes([orig[0] ^ 0xFF])
            _pwrite_all(handle.fd, flipped, slot_off)
            os.fsync(handle.fd)

        # Re-hash all four slot partitions after data creation (R5).
        recheck_specs = (
            ("boot-a", plan.boot_size_bytes, plan.boot_sha256),
            ("boot-b", plan.boot_size_bytes, plan.boot_sha256),
            ("root-a", plan.root_size_bytes, post_mid_root_hashes["root-a"]),
            ("root-b", plan.root_size_bytes, post_mid_root_hashes["root-b"]),
        )
        rehash_bytes = 0
        for label, img_size, want_sha in recheck_specs:
            part = layout.partition_by_label(label)
            got_sha = hash_fd_range(handle.fd, part.offset_bytes(layout.sector_size), img_size)
            rehash_bytes += img_size
            if got_sha != want_sha:
                raise ReadbackError(
                    f"slot {label} hash changed after creating data partition "
                    f"(expected {want_sha}, got {got_sha})"
                )

        _emit_step("after_data")
        _record_step("data", rb_bytes_total + rehash_bytes, t0)

        # ── Step 6: write GPT (backup first, sector 0 last) on O_EXCL fd and parse again ──
        t0 = time.monotonic()
        _emit_step("before_gpt")
        identifiers = table.generate_gpt_identifiers(len(layout.partitions))

        def _gpt_hook(point: str) -> None:
            _emit_step(f"gpt_{point}")

        _write_gpt_on_fd(handle.fd, layout, identifiers, hook=_gpt_hook)
        if _seeded_fault_for_tests == "gpt_corrupt_guid":
            alt_ids = table.generate_gpt_identifiers(len(layout.partitions))
            bad_ids = table.GptIdentifiers(
                disk_guid=alt_ids.disk_guid,
                partition_guids=identifiers.partition_guids,
            )
            _clear_table_on_fd(handle.fd, layout)
            _write_gpt_on_fd(handle.fd, layout, bad_ids)
        parsed = table.parse_gpt(real_path, sector_size=layout.sector_size)

        if parsed.disk_guid != identifiers.disk_guid:
            raise ReadbackError(
                f"GPT read-back disk_guid mismatch: {parsed.disk_guid} != {identifiers.disk_guid}"
            )
        if len(parsed.partitions) != len(layout.partitions):
            raise ReadbackError(
                f"GPT read-back partition count mismatch: "
                f"{len(parsed.partitions)} != {len(layout.partitions)}"
            )
        for want_p, got_p, want_guid in zip(
            layout.partitions, parsed.partitions, identifiers.partition_guids, strict=True
        ):
            if (
                got_p.number != want_p.number
                or got_p.label != want_p.label
                or got_p.type_guid != want_p.type_guid
                or got_p.start_lba != want_p.start_lba
                or got_p.size_sectors != want_p.size_sectors
                or got_p.unique_guid != want_guid
            ):
                raise ReadbackError(
                    f"GPT read-back partition {want_p.label!r} mismatch: got {got_p!r}"
                )

        _emit_step("after_gpt")
        _record_step("gpt", 68 * table.SECTOR_SIZE, t0)

    total_elapsed = time.monotonic() - total_start
    _report(_format_total_line(total_bytes, total_elapsed))
    return WriteResult(
        gpt_guid=str(identifiers.disk_guid),
        total_bytes=total_bytes,
        total_seconds=total_elapsed,
        steps=tuple(steps_log),
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="writer_child.py",
        description="Privileged Silvasonic disk-writer child (invoked via sudo with --plan).",
    )
    parser.add_argument(
        "--plan",
        required=True,
        help="Path to the non-secret WritePlan JSON file inside the 0700 RAM staging directory.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``sudo python3 writer_child.py --plan <plan.json>``.

    Always enforces real block-device mode (``_allow_sparse_file_for_tests=False``).
    """
    args = _build_cli_parser().parse_args(argv)
    redactor = SecretRedactor()
    try:
        plan = load_write_plan(Path(args.plan))
        result = execute_write_plan(
            plan,
            redactor=redactor,
            progress_fn=lambda line: print(redactor.redact(line), file=sys.stderr, flush=True),
            _allow_sparse_file_for_tests=False,
        )
        print(json.dumps(result.to_dict(), sort_keys=True))
        return 0
    except Exception as exc:
        print(f"writer_child error: {redactor.redact(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
