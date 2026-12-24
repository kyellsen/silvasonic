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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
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


def atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    mode: int | None = None,
    uid: int | None = None,
    gid: int | None = None,
    chunk_size: int = 1024 * 1024,
    hook: KillHook | None = None,
    hook_prefix: str = "atomic",
) -> None:
    """Copy *src* to *dst* in *chunk_size* chunks via temp-file, fsync, replace, fsync-dir (L4)."""
    parent = dst.parent
    parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_atomic_temps(dst)
    effective_mode = mode
    if effective_mode is None and dst.exists() and not dst.is_symlink():
        effective_mode = stat.S_IMODE(dst.lstat().st_mode)

    tmp_name = f".{dst.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = parent / tmp_name
    emit_kill_point(hook, f"{hook_prefix}.before_write_tmp")
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        effective_mode if effective_mode is not None else 0o600,
    )
    try:
        with src.open("rb") as in_fh:
            while True:
                buf = in_fh.read(chunk_size)
                if not buf:
                    break
                view = memoryview(buf)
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
    os.replace(tmp_path, dst)
    emit_kill_point(hook, f"{hook_prefix}.after_replace")
    _cleanup_stale_atomic_temps(dst)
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


def require_step12_not_started(state: dict[str, Any], *, action: str) -> None:
    """Refuse any rollback of Steps 1..11 once Step 12 has started removing legacy trees (M1)."""
    step12_status = state.get("steps", {}).get("12", {}).get("status")
    if isinstance(state.get("step12_pending"), dict) or step12_status in ("in_progress", "proven"):
        raise PreconditionError(
            f"cannot {action}: step 12 has already started removing legacy-root/ and "
            "legacy-boot/; run step 12 again to completion instead"
        )


def require_no_later_step_active_or_proven(
    state: dict[str, Any],
    step_num: int,
    *,
    action: str,
) -> None:
    """Shared rollback gate for Steps 1..10: refuse while any later step is active/proven (H1).

    Refuses whenever Step 12 has started or any step ``k > step_num`` has status
    ``proven``, ``in_progress``, or ``rolling_back`` — except rolling back Step 7 when
    Step 8 is ``proven`` or ``in_progress`` (Step 8 has no rollback of its own; Step 7's
    rollback still enforces ``pending_trial is None`` and live DT guards). Always names
    the highest later rollback command to run first.
    """
    require_step12_not_started(state, action=action)
    steps = state.get("steps", {})
    blocking: list[tuple[int, str]] = []
    for spec in STEP_REGISTRY:
        if spec.number <= step_num:
            continue
        entry = steps.get(str(spec.number))
        if not isinstance(entry, dict):
            continue
        st = str(entry.get("status") or "")
        if st not in ("proven", "in_progress", "rolling_back"):
            continue
        if step_num == 7 and spec.number == 8 and st in ("proven", "in_progress"):
            continue
        blocking.append((spec.number, st))

    if not blocking:
        return

    highest_num, highest_st = blocking[-1]
    rollback_target: int | None = None
    for spec in reversed(STEP_REGISTRY):
        if step_num < spec.number <= highest_num and spec.has_rollback:
            rollback_target = spec.number
            break
    hint = (
        f"run step{rollback_target}-rollback first"
        if rollback_target is not None
        else "roll back later steps first"
    )
    raise PreconditionError(f"cannot {action}: later step {highest_num} is {highest_st}; {hint}")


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


#: Top-level names belonging to a Debian root filesystem (LF19b).
DEBIAN_TOP_LEVEL_ENTRIES: frozenset[str] = frozenset(
    {
        "bin",
        "boot",
        "dev",
        "etc",
        "home",
        "lib",
        "lib64",
        "lost+found",
        "media",
        "mnt",
        "opt",
        "proc",
        "root",
        "run",
        "sbin",
        "srv",
        "sys",
        "tmp",
        "usr",
        "var",
    }
)

#: Top-level names belonging to the A/B layout or the conversion tool itself (LF11, LF19b).
AB_AND_TOOL_TOP_LEVEL_ENTRIES: frozenset[str] = frozenset(
    {
        "silvasonic",
        "identity",
        "host",
        "update",
        "kept",
        "legacy-root",
        "legacy-boot",
        "silvasonic-convert",
    }
)


def dir_file_count_and_bytes(directory: Path) -> tuple[int, int]:
    """Count regular files and total byte size under *directory* without following symlinks."""
    if not directory.exists() or directory.is_symlink():
        if directory.is_file() and not directory.is_symlink():
            return 1, int(directory.lstat().st_size)
        return 0, 0
    if directory.is_file():
        return 1, int(directory.lstat().st_size)
    files = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(directory, followlinks=False):
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            with contextlib.suppress(OSError):
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    files += 1
                    total += int(st.st_size)
    return files, total


def find_unknown_top_level_entries(
    root_dir: Path,
    *,
    exempt_names: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Return top-level entries under *root_dir* outside Debian + A/B + *exempt_names* (LF19b)."""
    allowed = DEBIAN_TOP_LEVEL_ENTRIES | AB_AND_TOOL_TOP_LEVEL_ENTRIES | set(exempt_names)
    found: list[dict[str, Any]] = []
    if not root_dir.is_dir():
        return found
    for entry in sorted(root_dir.iterdir(), key=lambda p: p.name):
        if entry.name in allowed:
            continue
        fc, tb = dir_file_count_and_bytes(entry)
        found.append(
            {
                "name": entry.name,
                "path": f"/{entry.name}",
                "is_dir": entry.is_dir() and not entry.is_symlink(),
                "file_count": fc,
                "total_bytes": tb,
            }
        )
    return found


@dataclass(frozen=True)
class ResolvedKeeps:
    """Validated ``--keep`` selections shared by Step 0, copies, Step 3, and Step 11 (LF17-19)."""

    recording_rels: tuple[str, ...] = ()
    recording_entries: tuple[str, ...] = ()
    external_dirs: tuple[dict[str, Any], ...] = ()
    resolved_recording_paths: tuple[Path, ...] = ()
    all_resolved_paths: tuple[Path, ...] = ()
    external_dir_names: frozenset[str] = field(default_factory=frozenset)

    def to_state_spec(self) -> dict[str, Any]:
        """Serialize into ``state['kept_spec']`` for Step 3 and Step 11 reuse (LF18, LF19a)."""
        return {
            "recordings": list(self.recording_entries),
            "external_dirs": [dict(d) for d in self.external_dirs],
        }


def _collect_regular_rels(target: Path, base: Path) -> list[str]:
    base_res = base.resolve()
    target_res = target.resolve()
    if not target_res.is_relative_to(base_res):
        return []
    if target_res.is_file() and not target_res.is_symlink():
        return [target_res.relative_to(base_res).as_posix()]
    if target_res.is_dir():
        out: list[str] = []
        for dirpath, dirnames, filenames in os.walk(target_res):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                p = cur / name
                if p.is_file() and not p.is_symlink():
                    out.append(p.relative_to(base_res).as_posix())
        return out
    return []


def resolve_keep_paths(
    keep_paths: Sequence[Path],
    *,
    root_dir: Path,
    recorder_dir: Path,
    kept_root: Path | None = None,
    already_moved_recordings: Sequence[str] = (),
    already_moved_external_dirs: Sequence[str] = (),
    allow_unrecorded_kept_resume: bool = False,
) -> ResolvedKeeps:
    """Validate and classify every ``--keep`` path in one shared function (LF17, LF19a).

    Accepts:
    - Recording files or directories inside *recorder_dir* (recorder-relative,
      ``var/lib/silvasonic/recorder/...``, ``/var/lib/silvasonic/recorder/...``,
      ``/data/silvasonic/recorder/...``, or absolute path below *recorder_dir*).
    - An absolute path naming a top-level directory on *root_dir* outside
      *recorder_dir* and outside standard Debian / A/B system directories
      (e.g. ``/old-disk-20261205`` or ``<root>/old-disk-20261205``).

    Refuses any missing path — except that on a resumed or repeated Step 11
    (when *kept_root* is given), paths recorded in *already_moved_recordings* /
    *already_moved_external_dirs* (or present under *kept_root* while Step 11 is
    ``in_progress``) are accepted.
    """
    root_res = root_dir.resolve()
    rec_res = recorder_dir.resolve() if recorder_dir.exists() else recorder_dir
    kept_res = kept_root.resolve() if kept_root is not None and kept_root.exists() else None
    moved_rec_set = set(already_moved_recordings)
    moved_ext_set = set(already_moved_external_dirs)

    recording_rels: set[str] = set()
    recording_entries: list[str] = []
    resolved_rec_paths: list[Path] = []
    all_resolved: list[Path] = []
    ext_by_name: dict[str, dict[str, Any]] = {}

    for raw_kp in keep_paths:
        kp = Path(raw_kp)
        kp_str = str(kp).rstrip("/") or "/"
        is_recording = False
        rec_rel_hint: Path | None = None

        # Detect recording paths in all accepted forms
        for prefix in (
            "/var/lib/silvasonic/recorder/",
            "/data/silvasonic/recorder/",
            "var/lib/silvasonic/recorder/",
            "silvasonic/recorder/",
        ):
            if kp_str.startswith(prefix):
                rec_rel_hint = Path(kp_str.removeprefix(prefix))
                is_recording = True
                break

        if not is_recording and kp.is_absolute():
            cand_abs = kp.resolve(strict=False)
            if cand_abs == rec_res or cand_abs.is_relative_to(rec_res):
                rec_rel_hint = cand_abs.relative_to(rec_res)
                is_recording = True

        if not is_recording and not kp.is_absolute():
            rec_rel_hint = kp
            is_recording = True

        if is_recording:
            assert rec_rel_hint is not None
            rel_posix = rec_rel_hint.as_posix().strip("/")
            if not rel_posix or rel_posix == "." or ".." in Path(rel_posix).parts:
                raise PreconditionError(f"invalid --keep recording path: {kp}")
            live_cand = recorder_dir / rel_posix
            matched: list[str] = []
            if live_cand.exists():
                matched.extend(_collect_regular_rels(live_cand, recorder_dir))
                resolved_rec_paths.append(live_cand.resolve())
                all_resolved.append(live_cand.resolve())

            if kept_res is not None:
                kept_cand = kept_res / rel_posix
                if kept_cand.exists():
                    kept_rels_found = _collect_regular_rels(kept_cand, kept_res)
                    allowed_rels = [
                        r
                        for r in kept_rels_found
                        if allow_unrecorded_kept_resume or r in moved_rec_set
                    ]
                    if allowed_rels:
                        matched.extend(allowed_rels)
                        if not live_cand.exists():
                            all_resolved.append(kept_cand.resolve())

            if not matched:
                raise PreconditionError(
                    f"--keep path does not exist and does not match any file: {kp} "
                    f"(checked under {recorder_dir}"
                    + (f" and {kept_root}" if kept_root is not None else "")
                    + ")"
                )
            recording_rels.update(matched)
            if rel_posix not in recording_entries:
                recording_entries.append(rel_posix)
            continue

        # Absolute path outside recorder_dir: must name a top-level external directory (LF19a)
        cand_abs = kp.resolve(strict=False)
        if root_res != Path("/") and cand_abs.is_relative_to(root_res):
            rel_on_root = cand_abs.relative_to(root_res)
        elif kp_str.startswith("/data/") and root_res != Path("/"):
            rel_on_root = Path(kp_str.removeprefix("/data/"))
        else:
            rel_on_root = Path(kp_str.lstrip("/"))

        if len(rel_on_root.parts) != 1:
            raise PreconditionError(
                f"--keep path {kp} resolves outside recorder directory {recorder_dir} "
                "and is not a top-level directory on the root filesystem"
            )
        top_name = rel_on_root.parts[0]
        if top_name in DEBIAN_TOP_LEVEL_ENTRIES or top_name in AB_AND_TOOL_TOP_LEVEL_ENTRIES:
            raise PreconditionError(
                f"--keep path {kp} cannot name a system or A/B directory ({top_name!r})"
            )

        live_ext = root_dir / top_name
        kept_ext = (kept_res / top_name) if kept_res is not None else None
        if live_ext.is_dir() and not live_ext.is_symlink():
            fc, tb = dir_file_count_and_bytes(live_ext)
            ext_by_name[top_name] = {
                "name": top_name,
                "abs_path": f"/{top_name}",
                "file_count": fc,
                "total_bytes": tb,
            }
            all_resolved.append(live_ext.resolve())
        elif (
            kept_ext is not None
            and kept_ext.is_dir()
            and not kept_ext.is_symlink()
            and (allow_unrecorded_kept_resume or top_name in moved_ext_set)
        ):
            fc, tb = dir_file_count_and_bytes(kept_ext)
            ext_by_name[top_name] = {
                "name": top_name,
                "abs_path": f"/{top_name}",
                "file_count": fc,
                "total_bytes": tb,
            }
            all_resolved.append(kept_ext.resolve())
        else:
            raise PreconditionError(
                f"--keep external directory does not exist: {kp} (expected directory {live_ext})"
            )

    ext_list = tuple(ext_by_name[k] for k in sorted(ext_by_name))
    return ResolvedKeeps(
        recording_rels=tuple(sorted(recording_rels)),
        recording_entries=tuple(recording_entries),
        external_dirs=ext_list,
        resolved_recording_paths=tuple(resolved_rec_paths),
        all_resolved_paths=tuple(all_resolved),
        external_dir_names=frozenset(ext_by_name.keys()),
    )


def merge_and_enforce_recorded_keeps(
    state: dict[str, Any],
    explicit_keep_paths: Sequence[Path],
    *,
    root_dir: Path,
    recorder_dir: Path,
    kept_root: Path | None = None,
    already_moved_recordings: Sequence[str] = (),
    already_moved_external_dirs: Sequence[str] = (),
    allow_unrecorded_kept_resume: bool = False,
) -> tuple[ResolvedKeeps, bool]:
    """Use Step 0's recorded ``kept_spec`` when omitted, and refuse omissions (LF18, LF17).

    Returns ``(resolved_keeps, used_recorded_defaults)``.
    """
    raw_spec = state.get("kept_spec")
    rec_recordings: list[str] = []
    rec_ext_dirs: list[dict[str, Any]] = []
    if isinstance(raw_spec, dict):
        rec_recordings = [str(x) for x in (raw_spec.get("recordings") or []) if str(x).strip()]
        rec_ext_dirs = [
            dict(x) for x in (raw_spec.get("external_dirs") or []) if isinstance(x, dict)
        ]

    has_recorded = bool(rec_recordings or rec_ext_dirs)
    recorded_paths: list[Path] = [Path(r) for r in rec_recordings] + [
        Path(str(d.get("abs_path") or f"/{d['name']}")) for d in rec_ext_dirs if d.get("name")
    ]

    if not explicit_keep_paths:
        if not has_recorded:
            return ResolvedKeeps(), False
        resolved = resolve_keep_paths(
            recorded_paths,
            root_dir=root_dir,
            recorder_dir=recorder_dir,
            kept_root=kept_root,
            already_moved_recordings=already_moved_recordings,
            already_moved_external_dirs=already_moved_external_dirs,
            allow_unrecorded_kept_resume=allow_unrecorded_kept_resume,
        )
        return resolved, True

    resolved_explicit = resolve_keep_paths(
        explicit_keep_paths,
        root_dir=root_dir,
        recorder_dir=recorder_dir,
        kept_root=kept_root,
        already_moved_recordings=already_moved_recordings,
        already_moved_external_dirs=already_moved_external_dirs,
        allow_unrecorded_kept_resume=allow_unrecorded_kept_resume,
    )
    if has_recorded:
        resolved_recorded = resolve_keep_paths(
            recorded_paths,
            root_dir=root_dir,
            recorder_dir=recorder_dir,
            kept_root=kept_root,
            already_moved_recordings=already_moved_recordings,
            already_moved_external_dirs=already_moved_external_dirs,
            allow_unrecorded_kept_resume=allow_unrecorded_kept_resume,
        )
        missing_recs = sorted(
            set(resolved_recorded.recording_rels) - set(resolved_explicit.recording_rels)
        )
        missing_exts = sorted(
            resolved_recorded.external_dir_names - resolved_explicit.external_dir_names
        )
        if missing_recs or missing_exts:
            missing_desc = [*missing_recs, *(f"/{n}" for n in missing_exts)]
            raise PreconditionError(
                "explicit --keep leaves out path(s) recorded in step 0: "
                + ", ".join(missing_desc[:10])
            )
    return resolved_explicit, False


#: How long the last lines stay readable before a session that reboots by itself does so.
REBOOT_NOTICE_S = 10.0


def notice_before_reboot() -> None:
    """Let the output reach the operator: the reboot ends the SSH session that carries it."""
    print(f"Rebooting into today's system in {REBOOT_NOTICE_S:.0f} s.", flush=True)
    sys.stderr.flush()
    time.sleep(REBOOT_NOTICE_S)
