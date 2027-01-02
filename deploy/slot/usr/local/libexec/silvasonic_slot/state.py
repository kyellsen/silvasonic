"""Durable state (``data/update/state.json``) and audit log (``update-log.jsonl``).

All writes to ``state.json`` follow the crash-safe protocol of ADR-0044 §5.4:
write temporary file, ``fsync`` file, optional kill-hook check, atomic
``os.replace``, ``fsync`` parent directory, optional post-write kill-hook check.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from .autoboot import SlotId

SlotStatus = Literal["empty", "writing", "written", "confirmed"]
SlotKind = Literal["image", "legacy"]
TrialKind = Literal["update", "rollback"]
TrialStatus = Literal["armed", "started"]

KillHook = Callable[[str], None]


def utc_now_iso(now: dt.datetime | None = None) -> str:
    """Format an aware UTC timestamp in RFC 3339 format with trailing ``Z``."""
    ts = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class SlotRecord:
    """Recorded metadata for one slot (``a`` or ``b``) in ``state.json``."""

    slot: SlotId
    status: SlotStatus = "empty"
    kind: SlotKind = "image"
    confirmed_once: bool = False
    release: str | None = None
    platform: str | None = None
    schema_head: int | None = None
    built_at: str | None = None
    boot_size_bytes: int | None = None
    boot_sha256: str | None = None
    root_size_bytes: int | None = None
    root_sha256: str | None = None
    bundle_name: str | None = None
    bundle_sha256: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, slot: SlotId) -> SlotRecord:
        """Build a :class:`SlotRecord` tolerantly from JSON data."""
        raw_status = data.get("status", "empty")
        status: SlotStatus = (
            raw_status if raw_status in ("empty", "writing", "written", "confirmed") else "empty"
        )
        raw_kind = data.get("kind", "image")
        kind: SlotKind = "legacy" if raw_kind == "legacy" else "image"
        return cls(
            slot=slot,
            status=status,
            kind=kind,
            confirmed_once=bool(data.get("confirmed_once", False)),
            release=data.get("release") if isinstance(data.get("release"), str) else None,
            platform=data.get("platform") if isinstance(data.get("platform"), str) else None,
            schema_head=(
                data.get("schema_head")
                if isinstance(data.get("schema_head"), int)
                and not isinstance(data.get("schema_head"), bool)
                else None
            ),
            built_at=data.get("built_at") if isinstance(data.get("built_at"), str) else None,
            boot_size_bytes=(
                data.get("boot_size_bytes")
                if isinstance(data.get("boot_size_bytes"), int)
                and not isinstance(data.get("boot_size_bytes"), bool)
                else None
            ),
            boot_sha256=(
                data.get("boot_sha256") if isinstance(data.get("boot_sha256"), str) else None
            ),
            root_size_bytes=(
                data.get("root_size_bytes")
                if isinstance(data.get("root_size_bytes"), int)
                and not isinstance(data.get("root_size_bytes"), bool)
                else None
            ),
            root_sha256=(
                data.get("root_sha256") if isinstance(data.get("root_sha256"), str) else None
            ),
            bundle_name=(
                data.get("bundle_name") if isinstance(data.get("bundle_name"), str) else None
            ),
            bundle_sha256=(
                data.get("bundle_sha256") if isinstance(data.get("bundle_sha256"), str) else None
            ),
        )


@dataclass
class PendingTrial:
    """In-flight update or rollback trial recorded in ``state.json`` during steps 6-10."""

    kind: TrialKind
    from_slot: SlotId
    to_slot: SlotId
    from_release: str | None
    to_release: str | None
    bundle_name: str | None
    bundle_sha256: str | None
    status: TrialStatus
    armed_at: str
    started_at: str | None = None
    boot_wall_s: float = 0.0
    recorders: dict[str, dict[str, Any]] = field(default_factory=dict)
    recorders_known: bool = False
    confirm_refused_reason: str | None = None
    trial_id: str = ""
    repair: bool = False
    repair_switched_on_before: bool = False
    missing_microphones: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingTrial | None:
        """Build a :class:`PendingTrial` from JSON data, or ``None`` if invalid."""
        from_slot = data.get("from_slot")
        to_slot = data.get("to_slot")
        if from_slot not in ("a", "b") or to_slot not in ("a", "b"):
            return None
        raw_kind = data.get("kind", "update")
        kind: TrialKind = "rollback" if raw_kind == "rollback" else "update"
        raw_status = data.get("status", "armed")
        status: TrialStatus = "started" if raw_status == "started" else "armed"
        raw_recorders = data.get("recorders")
        recorders: dict[str, dict[str, Any]] = (
            dict(raw_recorders) if isinstance(raw_recorders, dict) else {}
        )
        # G1: an older state.json without recorders_known reads as not known (False).
        raw_known = data.get("recorders_known")
        recorders_known = raw_known if isinstance(raw_known, bool) else False
        raw_wall = data.get("boot_wall_s", 0.0)
        boot_wall_s = float(raw_wall) if isinstance(raw_wall, (int, float)) else 0.0
        raw_armed = str(data.get("armed_at", ""))
        raw_tid = data.get("trial_id")
        trial_id = raw_tid if isinstance(raw_tid, str) and raw_tid else raw_armed
        raw_missing = data.get("missing_microphones", 0)
        missing_microphones = (
            raw_missing
            if isinstance(raw_missing, int)
            and not isinstance(raw_missing, bool)
            and raw_missing >= 0
            else 0
        )
        return cls(
            kind=kind,
            from_slot=from_slot,
            to_slot=to_slot,
            from_release=(
                data.get("from_release") if isinstance(data.get("from_release"), str) else None
            ),
            to_release=(
                data.get("to_release") if isinstance(data.get("to_release"), str) else None
            ),
            bundle_name=(
                data.get("bundle_name") if isinstance(data.get("bundle_name"), str) else None
            ),
            bundle_sha256=(
                data.get("bundle_sha256") if isinstance(data.get("bundle_sha256"), str) else None
            ),
            status=status,
            armed_at=raw_armed,
            started_at=(
                data.get("started_at") if isinstance(data.get("started_at"), str) else None
            ),
            boot_wall_s=boot_wall_s,
            recorders=recorders,
            recorders_known=recorders_known,
            confirm_refused_reason=(
                data.get("confirm_refused_reason")
                if isinstance(data.get("confirm_refused_reason"), str)
                else None
            ),
            trial_id=trial_id,
            repair=bool(data.get("repair", False)),
            repair_switched_on_before=bool(data.get("repair_switched_on_before", False)),
            missing_microphones=missing_microphones,
        )


@dataclass
class PendingInstallLog:
    """Durable Step 5 ``installed`` audit log record surviving a kill after state write (G3)."""

    from_slot: SlotId
    to_slot: SlotId
    from_release: str | None
    to_release: str | None
    bundle_name: str | None
    bundle_sha256: str | None
    timestamp: str
    repair: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingInstallLog | None:
        """Build a :class:`PendingInstallLog` from JSON data, or ``None`` if invalid."""
        from_slot = data.get("from_slot")
        to_slot = data.get("to_slot")
        if from_slot not in ("a", "b") or to_slot not in ("a", "b"):
            return None
        return cls(
            from_slot=from_slot,
            to_slot=to_slot,
            from_release=(
                data.get("from_release") if isinstance(data.get("from_release"), str) else None
            ),
            to_release=(
                data.get("to_release") if isinstance(data.get("to_release"), str) else None
            ),
            bundle_name=(
                data.get("bundle_name") if isinstance(data.get("bundle_name"), str) else None
            ),
            bundle_sha256=(
                data.get("bundle_sha256") if isinstance(data.get("bundle_sha256"), str) else None
            ),
            timestamp=str(data.get("timestamp", "")),
            repair=bool(data.get("repair", False)),
        )


@dataclass
class PendingFinalize:
    """Durable Step 10 log/prune completion record surviving a kill after state write (F13)."""

    from_slot: SlotId
    to_slot: SlotId
    from_release: str | None
    to_release: str | None
    bundle_name: str | None
    bundle_sha256: str | None
    timestamp: str
    log_written: bool = False
    pruned: bool = False
    reason_note: str | None = None
    repair: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingFinalize | None:
        """Build a :class:`PendingFinalize` from JSON data, or ``None`` if invalid."""
        from_slot = data.get("from_slot")
        to_slot = data.get("to_slot")
        if from_slot not in ("a", "b") or to_slot not in ("a", "b"):
            return None
        return cls(
            from_slot=from_slot,
            to_slot=to_slot,
            from_release=(
                data.get("from_release") if isinstance(data.get("from_release"), str) else None
            ),
            to_release=(
                data.get("to_release") if isinstance(data.get("to_release"), str) else None
            ),
            bundle_name=(
                data.get("bundle_name") if isinstance(data.get("bundle_name"), str) else None
            ),
            bundle_sha256=(
                data.get("bundle_sha256") if isinstance(data.get("bundle_sha256"), str) else None
            ),
            timestamp=str(data.get("timestamp", "")),
            log_written=bool(data.get("log_written", False)),
            pruned=bool(data.get("pruned", False)),
            reason_note=(
                data.get("reason_note") if isinstance(data.get("reason_note"), str) else None
            ),
            repair=bool(data.get("repair", False)),
        )


@dataclass
class SlotState:
    """Top-level ``data/update/state.json`` state document."""

    confirmed_slot: SlotId
    slots: dict[SlotId, SlotRecord]
    pending_trial: PendingTrial | None = None
    pending_install_log: PendingInstallLog | None = None
    pending_finalize: PendingFinalize | None = None
    last_updated_at: str = ""
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "confirmed_slot": self.confirmed_slot,
            "slots": {
                "a": asdict(self.slots["a"]),
                "b": asdict(self.slots["b"]),
            },
            "pending_trial": asdict(self.pending_trial) if self.pending_trial is not None else None,
            "pending_install_log": (
                asdict(self.pending_install_log) if self.pending_install_log is not None else None
            ),
            "pending_finalize": (
                asdict(self.pending_finalize) if self.pending_finalize is not None else None
            ),
            "last_updated_at": self.last_updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SlotState | None:
        """Parse a :class:`SlotState` from JSON data, or ``None`` if invalid."""
        confirmed = data.get("confirmed_slot")
        if confirmed not in ("a", "b"):
            return None
        raw_slots = data.get("slots")
        if not isinstance(raw_slots, dict):
            raw_slots = {}
        slot_a_val = raw_slots.get("a")
        slot_b_val = raw_slots.get("b")
        slot_a_raw: dict[str, Any] = slot_a_val if isinstance(slot_a_val, dict) else {}
        slot_b_raw: dict[str, Any] = slot_b_val if isinstance(slot_b_val, dict) else {}
        raw_pending = data.get("pending_trial")
        pending = PendingTrial.from_dict(raw_pending) if isinstance(raw_pending, dict) else None
        raw_inst_log = data.get("pending_install_log")
        pending_inst = (
            PendingInstallLog.from_dict(raw_inst_log) if isinstance(raw_inst_log, dict) else None
        )
        raw_fin = data.get("pending_finalize")
        pending_fin = PendingFinalize.from_dict(raw_fin) if isinstance(raw_fin, dict) else None
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            confirmed_slot=confirmed,
            slots={
                "a": SlotRecord.from_dict(slot_a_raw, slot="a"),
                "b": SlotRecord.from_dict(slot_b_raw, slot="b"),
            },
            pending_trial=pending,
            pending_install_log=pending_inst,
            pending_finalize=pending_fin,
            last_updated_at=str(data.get("last_updated_at", "")),
        )


def read_state(path: Path) -> SlotState | None:
    """Read and parse ``state.json``, returning ``None`` if missing or corrupt."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return SlotState.from_dict(raw)


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _cleanup_stale_state_temps(path: Path) -> None:
    with contextlib.suppress(OSError):
        for entry in path.parent.glob(f".{path.name}.tmp.*"):
            with contextlib.suppress(OSError):
                if not entry.is_symlink() and entry.is_file():
                    entry.unlink(missing_ok=True)


def write_state_durable(
    path: Path,
    state: SlotState,
    *,
    kill_hook: KillHook | None = None,
    before_point: str | None = None,
    after_point: str | None = None,
) -> None:
    """Write ``state.json`` to a temp file, fsync, replace atomically, and fsync dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_state_temps(path)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    payload = (json.dumps(state.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    replaced = False
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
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

        if kill_hook is not None and before_point is not None:
            kill_hook(before_point)

        os.replace(tmp_path, path)
        replaced = True
        _fsync_dir(path.parent)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    if kill_hook is not None and after_point is not None:
        kill_hook(after_point)


def append_audit_log(
    log_path: Path,
    *,
    timestamp: str,
    from_slot: SlotId | None,
    to_slot: SlotId | None,
    from_release: str | None,
    to_release: str | None,
    bundle_name: str | None,
    bundle_sha256: str | None,
    result: str,
    reason: str,
    trial_id: str | None = None,
    repair: bool = False,
    failed_check: str | None = None,
) -> dict[str, Any]:
    """Append one JSONL audit entry to ``data/update/update-log.jsonl`` durably."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "timestamp": timestamp,
        "from_slot": from_slot,
        "to_slot": to_slot,
        "from_release": from_release,
        "to_release": to_release,
        "bundle_name": bundle_name,
        "bundle_sha256": bundle_sha256,
        "result": result,
        "reason": reason,
    }
    if trial_id:
        entry["trial_id"] = trial_id
    if repair:
        entry["repair"] = True
    if failed_check:
        entry["failed_check"] = failed_check
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(log_path.parent)
    return entry


def read_audit_log(log_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Read audit log entries from ``data/update/update-log.jsonl``."""
    if not log_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                entries.append(parsed)
    if limit is not None and limit >= 0:
        return entries[-limit:] if limit > 0 else []
    return entries
