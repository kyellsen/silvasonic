"""Shared constants, errors, kill hooks, atomic writes, and state store for A/B conversion."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_BLOCKED = 4
EXIT_FINGERPRINT_MISMATCH = 5

#: Default directory for conversion state and reports (outside converted root trees).
DEFAULT_STATE_DIR = Path("/silvasonic-convert")

#: Fixed station user/group ID mandated by ADR-0056 §2.6 and ADR-0044 §5.3.
TARGET_STATION_UID = 450
TARGET_STATION_GID = 450

#: Maximum remaining tail bytes allowed to move during step 3 resize2fs (ADR-0044 §5.6).
DEFAULT_MAX_TAIL_MOVE_BYTES = 2 * 1024 * 1024 * 1024

#: Signature for fault-injection kill hooks called at every write point.
KillHook = Callable[[str], None]


class SimulatedKillError(BaseException):
    """Raised by a kill hook to simulate an abrupt SIGKILL or power cut."""


class ConvertError(Exception):
    """Base error for conversion failures with a mapped exit code."""

    exit_code: int = EXIT_ERROR


class PreconditionError(ConvertError):
    """A required precondition (step order, verified copies, root, etc.) was not met."""

    exit_code: int = EXIT_PRECONDITION


class BlockedError(ConvertError):
    """Step 0 found one or more hard blockers that make conversion impossible."""

    exit_code: int = EXIT_BLOCKED


class FingerprintMismatchError(ConvertError):
    """Live disk, partition table, sizes, or identifiers differ from recorded step 0 state."""

    exit_code: int = EXIT_FINGERPRINT_MISMATCH


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit_kill_point(hook: KillHook | None, point: str) -> None:
    """Invoke *hook* at *point* if a kill/trace hook is installed."""
    if hook is not None:
        hook(point)


def fsync_directory(directory: Path) -> None:
    """Fsync *directory* so renames and file creations within it are durable."""
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _cleanup_stale_atomic_temps(path: Path) -> None:
    """Remove leftover ``.<name>.tmp.*`` siblings left by an interrupted atomic write (L1)."""
    prefix = f".{path.name}.tmp."
    if not path.parent.is_dir():
        return
    for entry in path.parent.iterdir():
        if entry.name.startswith(prefix):
            with contextlib.suppress(OSError):
                entry.unlink(missing_ok=True)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int | None = None,
    uid: int | None = None,
    gid: int | None = None,
    hook: KillHook | None = None,
    hook_prefix: str = "atomic",
) -> None:
    """Write *data* to *path* by write-temp, fsync, replace, fsync-dir.

    Preserves existing mode when *mode* is ``None`` and *path* already exists.
    Cleans any stale ``.<name>.tmp.*`` files from prior interrupted runs (R17, L1).
    Calls *hook* around every write/sync/rename step.
    """
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_atomic_temps(path)
    effective_mode = mode
    if effective_mode is None and path.exists() and not path.is_symlink():
        effective_mode = stat.S_IMODE(path.lstat().st_mode)

    tmp_name = f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = parent / tmp_name
    emit_kill_point(hook, f"{hook_prefix}.before_write_tmp")
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        effective_mode if effective_mode is not None else 0o600,
    )
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)

    if effective_mode is not None:
        os.chmod(tmp_path, effective_mode)
    if uid is not None or gid is not None:
        os.chown(tmp_path, -1 if uid is None else uid, -1 if gid is None else gid)

    emit_kill_point(hook, f"{hook_prefix}.after_sync_tmp")
    emit_kill_point(hook, f"{hook_prefix}.before_replace")
    os.replace(tmp_path, path)
    emit_kill_point(hook, f"{hook_prefix}.after_replace")
    _cleanup_stale_atomic_temps(path)
    fsync_directory(parent)
    emit_kill_point(hook, f"{hook_prefix}.after_dir_sync")


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Compute the SHA-256 hex digest of *path* without loading it whole into RAM."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def ensure_root(allow_non_root: bool) -> None:
    """Raise PreconditionError unless running as root or *allow_non_root* is set."""
    if not allow_non_root and os.geteuid() != 0:
        raise PreconditionError(
            "this command must run as root (pass --allow-non-root only in unprivileged tests)"
        )


def under_root(root: Path, rel_or_abs: str) -> Path:
    """Join *rel_or_abs* strictly below *root*, stripping any leading slash."""
    return root / rel_or_abs.lstrip("/")


@dataclass(frozen=True)
class StepSpec:
    """Metadata describing one conversion step (extensible to AB4b steps 6..12)."""

    number: int
    name: str
    title: str
    has_rollback: bool
    implemented: bool = True


#: Registry of all conversion steps (ADR-0044 §5.6, steps 0 to 12).
STEP_REGISTRY: tuple[StepSpec, ...] = (
    StepSpec(0, "step0", "Prepare and read-only inventory", has_rollback=False),
    StepSpec(1, "step1", "Dry run of the memory system", has_rollback=False),
    StepSpec(2, "step2", "Migrate station user/group to 450", has_rollback=True),
    StepSpec(3, "step3", "Thin tail and shrink ext4 filesystem", has_rollback=True),
    StepSpec(4, "step4", "Leave MBR identifier (UUID root & fstab)", has_rollback=True),
    StepSpec(5, "step5", "Write 6-partition GPT in atomic order", has_rollback=True),
    StepSpec(6, "step6", "Today's system becomes slot A", has_rollback=True),
    StepSpec(7, "step7", "Stage A/B image into slot B and data layout", has_rollback=True),
    StepSpec(8, "step8", "Run firmware trials on slot B", has_rollback=False),
    StepSpec(9, "step9", "Clean rewrite of slot B, activate, and commit", has_rollback=True),
    StepSpec(10, "step10", "First switcher update into slot A", has_rollback=True),
    StepSpec(11, "step11", "Retire today's system by atomic renames", has_rollback=True),
    StepSpec(12, "step12", "Remove retired legacy-root and legacy-boot", has_rollback=False),
)


def new_initial_state(
    *,
    disk_fingerprint: dict[str, Any],
    target_layout: dict[str, Any],
    saved_sector0_path: str | None = None,
    saved_sector0_sha256: str | None = None,
    station_user: dict[str, Any] | None = None,
    mbr_id_files: list[str] | None = None,
) -> dict[str, Any]:
    """Create a fresh conversion state dictionary (schema version 1)."""
    return {
        "schema_version": 1,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "disk_fingerprint": disk_fingerprint,
        "target_layout": target_layout,
        "saved_sector0_path": saved_sector0_path,
        "saved_sector0_sha256": saved_sector0_sha256,
        "station_user": station_user or {},
        "mbr_id_files": list(mbr_id_files or []),
        "copies": {
            "taken": False,
            "verified": False,
            "manifest_path": None,
            "manifest_sha256": None,
            "receipt_sha256": None,
            "verified_at": None,
        },
        "gpt_identifiers": None,
        "step2_migration": None,
        "step4_backups": {},
        "steps": {},
    }


class StateStore:
    """Persistent atomic JSON store for conversion state outside converted partitions."""

    def __init__(self, state_dir: Path) -> None:
        """Initialize the store at ``state_dir / 'state.json'``."""
        self.state_dir = state_dir
        self.state_path = state_dir / "state.json"

    def exists(self) -> bool:
        """Return True iff the state file exists."""
        return self.state_path.is_file()

    def load(self) -> dict[str, Any]:
        """Read and validate the conversion state file."""
        if not self.state_path.is_file():
            raise PreconditionError(
                f"conversion state file not found at {self.state_path}; run step0 --apply first"
            )
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PreconditionError(
                f"cannot read conversion state {self.state_path}: {exc}"
            ) from exc
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise PreconditionError(f"unsupported or corrupt conversion state at {self.state_path}")
        return data

    def save(self, state: dict[str, Any], *, hook: KillHook | None = None) -> None:
        """Atomically persist *state* to ``state.json`` with directory sync."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        state["updated_at"] = utc_now_iso()
        payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
        atomic_write_bytes(
            self.state_path,
            payload,
            mode=0o600,
            hook=hook,
            hook_prefix="state_save",
        )


def require_step_proven(state: dict[str, Any], step_num: int) -> None:
    """Raise PreconditionError unless every prerequisite step ``0..step_num`` is ``proven``."""
    steps = state.get("steps", {})
    for req in range(step_num + 1):
        entry = steps.get(str(req))
        if not isinstance(entry, dict) or entry.get("status") != "proven":
            actual = entry.get("status") if isinstance(entry, dict) else "not run"
            raise PreconditionError(
                f"prerequisite step {req} is not proven (current status: {actual})"
            )


def require_no_later_step_proven(state: dict[str, Any], step_num: int) -> None:
    """Raise PreconditionError if any step strictly after *step_num* is currently ``proven``."""
    steps = state.get("steps", {})
    for later in sorted(spec.number for spec in STEP_REGISTRY):
        if later <= step_num:
            continue
        entry = steps.get(str(later))
        if isinstance(entry, dict) and entry.get("status") == "proven":
            raise PreconditionError(
                f"refusing to run step {step_num}: later step {later} is already proven "
                "(roll back later steps first)"
            )


def invalidate_steps_after(state: dict[str, Any], step_num: int) -> list[int]:
    """Mark every step ``k > step_num`` that was proven/in-progress as ``invalidated``."""
    steps = state.setdefault("steps", {})
    invalidated: list[int] = []
    now = utc_now_iso()
    for later in sorted(spec.number for spec in STEP_REGISTRY):
        if later <= step_num:
            continue
        entry = steps.get(str(later))
        if isinstance(entry, dict) and entry.get("status") in ("proven", "in_progress"):
            steps[str(later)] = {
                "status": "invalidated",
                "invalidated_by_rollback_of": step_num,
                "invalidated_at": now,
            }
            invalidated.append(later)
    return invalidated


def require_copies_verified(state: dict[str, Any]) -> None:
    """Raise PreconditionError unless off-disk copies passed ``verify-copies``."""
    copies = state.get("copies", {})
    if not isinstance(copies, dict) or copies.get("verified") is not True:
        raise PreconditionError(
            "external copies have not been verified; run copies and verify-copies first"
        )


def fingerprint_from_table(
    disk_path: Path,
    table: Any,
    *,
    boot_fs_uuid: str | None = None,
    root_fs_uuid: str | None = None,
    root_block_size: int | None = None,
    root_block_count: int | None = None,
) -> dict[str, Any]:
    """Build a comparable disk fingerprint dict from a parsed DiskTable and optional FS metadata."""
    disk_size = get_disk_size_bytes(disk_path)
    fp: dict[str, Any] = {
        "disk_path": str(disk_path),
        "disk_size_bytes": disk_size,
        "sector_size": table.sector_size,
        "table_type": table.table_type,
        "mbr_disk_id": f"{table.mbr_disk_id:08x}" if table.mbr_disk_id is not None else None,
        "gpt_disk_guid": str(table.gpt_disk_guid) if table.gpt_disk_guid is not None else None,
        "partitions": [
            {
                "number": p.number,
                "start_lba": p.start_lba,
                "size_sectors": p.size_sectors,
            }
            for p in table.partitions
        ],
    }
    if boot_fs_uuid is not None:
        fp["boot_fs_uuid"] = boot_fs_uuid
    if root_fs_uuid is not None:
        fp["root_fs_uuid"] = root_fs_uuid
    if root_block_size is not None:
        fp["root_block_size"] = root_block_size
    if root_block_count is not None:
        fp["root_block_count"] = root_block_count
    return fp


def get_disk_size_bytes(disk_path: Path) -> int:
    """Return size in bytes of a regular image file or block device."""
    st = disk_path.stat()
    if stat.S_ISBLK(st.st_mode):
        fd = os.open(str(disk_path), os.O_RDONLY)
        try:
            return os.lseek(fd, 0, os.SEEK_END)
        finally:
            os.close(fd)
    return st.st_size


def verify_disk_fingerprint(state: dict[str, Any], live: dict[str, Any]) -> None:
    """Compare *live* disk fingerprint against recorded step 0 state; name every difference."""
    recorded = state.get("disk_fingerprint")
    if not isinstance(recorded, dict):
        raise FingerprintMismatchError("state file has no recorded disk_fingerprint")

    diffs: list[str] = []
    scalar_keys = (
        "disk_size_bytes",
        "sector_size",
        "table_type",
        "mbr_disk_id",
        "gpt_disk_guid",
        "boot_fs_uuid",
        "root_fs_uuid",
        "root_block_size",
        "root_block_count",
    )
    for key in scalar_keys:
        if key not in recorded or recorded[key] is None:
            continue
        if key not in live or live[key] is None:
            continue
        if recorded[key] != live[key]:
            diffs.append(f"{key}: recorded={recorded[key]!r}, live={live[key]!r}")

    rec_parts = recorded.get("partitions", [])
    live_parts = live.get("partitions", [])
    if len(rec_parts) != len(live_parts):
        diffs.append(f"partition_count: recorded={len(rec_parts)}, live={len(live_parts)}")
    else:
        for rp, lp in zip(rec_parts, live_parts, strict=True):
            for field in ("number", "start_lba", "size_sectors"):
                if rp.get(field) != lp.get(field):
                    diffs.append(
                        f"partition[{rp.get('number')}].{field}: "
                        f"recorded={rp.get(field)!r}, live={lp.get(field)!r}"
                    )

    if diffs:
        joined = "; ".join(diffs)
        raise FingerprintMismatchError(f"disk fingerprint mismatch: {joined}")


#: How long the last lines stay readable before a session that reboots by itself does so.
REBOOT_NOTICE_S = 10.0


def notice_before_reboot() -> None:
    """Let the output reach the operator: the reboot ends the SSH session that carries it."""
    print(f"Rebooting into today's system in {REBOOT_NOTICE_S:.0f} s.", flush=True)
    sys.stderr.flush()
    time.sleep(REBOOT_NOTICE_S)
