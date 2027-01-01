"""Durable first-boot provisioning mark (``data/update/provisioned.json``, ADR-0057 §2.6).

The mark is a separate, versioned file beside ``state.json`` so ``state.json`` and
its schema stay unchanged.  Every write uses temp-file + ``fsync`` + atomic
``os.replace`` + parent-directory ``fsync``, matching ``state.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .state import KillHook

#: Current major schema version of ``update/provisioned.json``.
PROVISIONED_SCHEMA_VERSION = 1

#: First-boot ``failed_check`` values retried automatically on the next plain boot (mic1 R6).
RETRYABLE_FIRST_BOOT_FAILURES: frozenset[str] = frozenset(
    {
        "check1_recorder",
        "hardware_microphone",
        "recorders_not_recording",
    }
)

ProvisionedState = Literal[
    "pending",
    "slot_a_passed",
    "trial_armed",
    "failed",
    "trial_unconfirmed",
]

_VALID_PROVISIONED_STATES: frozenset[str] = frozenset(
    {
        "pending",
        "slot_a_passed",
        "trial_armed",
        "failed",
        "trial_unconfirmed",
    }
)


def _parse_provisioned_state(raw: Any) -> ProvisionedState:
    if raw == "pending":
        return "pending"
    if raw == "slot_a_passed":
        return "slot_a_passed"
    if raw == "trial_armed":
        return "trial_armed"
    if raw == "failed":
        return "failed"
    if raw == "trial_unconfirmed":
        return "trial_unconfirmed"
    raise ProvisionedMarkError(f"invalid provisioned.json state {raw!r}")


class ProvisionedMarkError(RuntimeError):
    """Raised when ``update/provisioned.json`` exists but cannot be parsed or validated."""


def sanitize_single_line(text: str | None) -> str | None:
    """Collapse line breaks and excess whitespace into a single clean line."""
    if text is None:
        return None
    cleaned = " ".join(text.split())
    return cleaned or None


@dataclass
class ProvisionedMark:
    """Versioned first-boot acceptance mark stored at ``data/update/provisioned.json``."""

    microphones_expected: int
    state: ProvisionedState = "pending"
    schema_version: int = PROVISIONED_SCHEMA_VERSION
    hardware_expected: dict[str, Any] | None = None
    provisioned_at: str | None = None
    slot_a_passed_at: str | None = None
    trial_armed_at: str | None = None
    trial_id: str | None = None
    failed_check: str | None = None
    failure_reason: str | None = None
    failed_at: str | None = None
    updated_at: str = ""

    def __post_init__(self) -> None:
        """Keep diagnostic fields single-line regardless of caller or tool output (L3)."""
        self.failed_check = sanitize_single_line(self.failed_check)
        self.failure_reason = sanitize_single_line(self.failure_reason)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "microphones_expected": self.microphones_expected,
            "state": self.state,
            "provisioned_at": self.provisioned_at,
            "slot_a_passed_at": self.slot_a_passed_at,
            "trial_armed_at": self.trial_armed_at,
            "trial_id": self.trial_id,
            "failed_check": sanitize_single_line(self.failed_check),
            "failure_reason": sanitize_single_line(self.failure_reason),
            "failed_at": self.failed_at,
            "updated_at": self.updated_at,
        }
        if self.hardware_expected is not None:
            out["hardware_expected"] = dict(self.hardware_expected)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProvisionedMark:
        """Validate and parse a :class:`ProvisionedMark` from JSON object data."""
        raw_ver = data.get("schema_version")
        if (
            isinstance(raw_ver, bool)
            or not isinstance(raw_ver, int)
            or raw_ver < 1
            or raw_ver > PROVISIONED_SCHEMA_VERSION
        ):
            raise ProvisionedMarkError(
                f"unsupported provisioned.json schema_version {raw_ver!r} "
                f"(expected 1..{PROVISIONED_SCHEMA_VERSION})"
            )

        raw_mics = data.get("microphones_expected")
        if isinstance(raw_mics, bool) or not isinstance(raw_mics, int) or raw_mics < 0:
            raise ProvisionedMarkError(
                f"invalid microphones_expected {raw_mics!r} (expected non-negative integer)"
            )

        state = _parse_provisioned_state(data.get("state", "pending"))

        def _opt_str(key: str) -> str | None:
            val = data.get(key)
            return val if isinstance(val, str) and val else None

        raw_hw = data.get("hardware_expected")
        hardware_expected: dict[str, Any] | None
        if raw_hw is None:
            hardware_expected = None
        elif isinstance(raw_hw, dict):
            hardware_expected = dict(raw_hw)
        else:
            raise ProvisionedMarkError(
                f"invalid hardware_expected {type(raw_hw).__name__} (expected object or null)"
            )

        raw_updated = data.get("updated_at", "")
        updated_at = raw_updated if isinstance(raw_updated, str) else ""

        return cls(
            schema_version=raw_ver,
            microphones_expected=raw_mics,
            state=state,
            hardware_expected=hardware_expected,
            provisioned_at=_opt_str("provisioned_at"),
            slot_a_passed_at=_opt_str("slot_a_passed_at"),
            trial_armed_at=_opt_str("trial_armed_at"),
            trial_id=_opt_str("trial_id"),
            failed_check=_opt_str("failed_check"),
            failure_reason=_opt_str("failure_reason"),
            failed_at=_opt_str("failed_at"),
            updated_at=updated_at,
        )


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _cleanup_stale_temps(path: Path) -> None:
    with contextlib.suppress(OSError):
        for entry in path.parent.glob(f".{path.name}.tmp.*"):
            with contextlib.suppress(OSError):
                if not entry.is_symlink() and entry.is_file():
                    entry.unlink(missing_ok=True)


def provisioned_mark_exists(path: Path) -> bool:
    """Return True if ``path`` exists on disk (including a dangling symlink)."""
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def read_provisioned_mark(path: Path) -> ProvisionedMark | None:
    """Read and validate ``update/provisioned.json``, returning ``None`` if absent."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProvisionedMarkError(f"cannot stat {path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ProvisionedMarkError(f"refusing symlink or non-regular file at {path}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProvisionedMarkError(f"cannot parse {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ProvisionedMarkError(f"provisioned.json at {path} must be a JSON object")

    return ProvisionedMark.from_dict(raw)


def write_provisioned_mark_durable(
    path: Path,
    mark: ProvisionedMark,
    *,
    kill_hook: KillHook | None = None,
    before_point: str | None = None,
    after_point: str | None = None,
) -> None:
    """Write ``update/provisioned.json`` to temp file, fsync, replace, and fsync dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_temps(path)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    payload = (json.dumps(mark.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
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


def remove_provisioned_mark_durable(
    path: Path,
    *,
    kill_hook: KillHook | None = None,
    before_point: str | None = None,
    after_point: str | None = None,
) -> None:
    """Remove ``update/provisioned.json`` idempotently and fsync its parent directory."""
    if kill_hook is not None and before_point is not None:
        kill_hook(before_point)
    path.unlink(missing_ok=True)
    if path.parent.is_dir():
        _fsync_dir(path.parent)
    if kill_hook is not None and after_point is not None:
        kill_hook(after_point)


def format_first_boot_status_line(
    mark: ProvisionedMark | None,
    *,
    error: str | None = None,
    can_activate: bool = True,
    in_trial: bool = False,
) -> str:
    """Format one single-line status summary describing first-boot provisioning state."""
    if error is not None or mark is None:
        clean_err = sanitize_single_line(error) or "unreadable mark"
        return f"invalid ({clean_err}); write the medium again"
    remedy = (
        "run 'silvasonic-slot activate' to complete" if can_activate else "write the medium again"
    )
    if mark.state == "pending":
        if can_activate:
            return (
                f"pending (awaiting first-boot acceptance, "
                f"microphones_expected={mark.microphones_expected})"
            )
        return (
            f"pending (microphones_expected={mark.microphones_expected}, "
            "inactive slot not written); write the medium again"
        )
    if mark.state == "slot_a_passed":
        if can_activate:
            return "slot_a_passed (slot a passed; run 'silvasonic-slot activate' to try slot b)"
        return "slot_a_passed (inactive slot not written); write the medium again"
    if mark.state == "trial_armed":
        if in_trial or can_activate:
            return "trial_armed (slot b trial armed)"
        return "trial_armed (inactive slot not written); write the medium again"
    if mark.state == "failed":
        detail = _format_failure_detail(mark.failed_check, mark.failure_reason)
        return f"failed ({detail}); {remedy}"
    detail = _format_failure_detail(mark.failed_check, mark.failure_reason)
    return f"trial_unconfirmed ({detail}); {remedy}"


def _format_failure_detail(failed_check: str | None, failure_reason: str | None) -> str:
    clean_check = sanitize_single_line(failed_check)
    clean_reason = sanitize_single_line(failure_reason)
    if clean_check and clean_reason:
        if clean_reason.startswith(f"{clean_check}:"):
            return clean_reason
        return f"{clean_check}: {clean_reason}"
    return clean_reason or clean_check or "not accepted"


#: Supported major schema version of ``data/update/hardware-check.json`` (R6).
HARDWARE_CHECK_SCHEMA_VERSION = 1


class HardwareCheckError(RuntimeError):
    """Raised when ``data/update/hardware-check.json`` exists but cannot be parsed or validated."""


def read_hardware_check_file(path: Path) -> dict[str, Any] | None:
    """Read and validate ``hardware-check.json`` (tolerant of unknown v1 keys), or ``None``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HardwareCheckError(f"cannot stat {path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise HardwareCheckError(f"refusing symlink or non-regular file at {path}")

    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HardwareCheckError(f"cannot parse {path}: {exc}") from exc

    if not isinstance(doc, dict):
        raise HardwareCheckError(f"hardware-check.json at {path} must be a JSON object")
    ver = doc.get("schema_version")
    if (
        isinstance(ver, bool)
        or not isinstance(ver, int)
        or ver < 1
        or ver > HARDWARE_CHECK_SCHEMA_VERSION
    ):
        raise HardwareCheckError(
            f"unsupported hardware-check.json schema_version {ver!r} "
            f"(expected 1..{HARDWARE_CHECK_SCHEMA_VERSION})"
        )
    if not isinstance(doc.get("checks"), list):
        raise HardwareCheckError("hardware-check.json missing checks list")
    return doc


def format_hardware_check_status_lines(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ``(status, plain_line)`` for every ``fail`` and ``warn`` check (R5)."""
    lines: list[tuple[str, str]] = []
    checks = doc.get("checks")
    if not isinstance(checks, list):
        return lines
    for item in checks:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status not in ("fail", "warn"):
            continue
        name = sanitize_single_line(str(item.get("name") or "hardware")) or "hardware"
        summary = sanitize_single_line(str(item.get("summary") or status)) or status
        remedy = sanitize_single_line(
            item.get("remedy") if isinstance(item.get("remedy"), str) else None
        )
        text = f"{name}: {summary}; {remedy}" if remedy else f"{name}: {summary}"
        lines.append((status, text))
    return lines
