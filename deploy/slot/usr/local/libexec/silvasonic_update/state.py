"""Durable client state on ``data`` and atomic ``0644`` runtime status (D1, R2, R3, R7, R9)."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import json
import os
import secrets
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from silvasonic_slot.state import utc_now_iso

from .config import canonical_url_key
from .judge import MAX_CHANNEL_SEQUENCE, VALID_PHASES, VALID_REASONS

#: Schema version of ``/data/update/client-state.json`` and ``/run/silvasonic-update/status.json``.
CLIENT_STATE_SCHEMA_VERSION = 1
STATUS_SCHEMA_VERSION = 1

#: Base timer interval (6 hours) and maximum failure backoff (24 hours, R1, R3).
BASE_TIMER_INTERVAL_S = 6 * 3600
MAX_BACKOFF_S = 24 * 3600

#: Maximum processed audit log keys retained for deduplication across ``retry`` (R7).
_MAX_PROCESSED_LOG_KEYS = 500


def sequence_key(url: str, platform: str, channel: str) -> str:
    """Stable key identifying ``(url, platform, channel)`` for anti-replay sequence storage."""
    return f"{canonical_url_key(url)}|{platform}|{channel}"


def compute_backoff_seconds(consecutive_failures: int) -> int:
    """Compute exponential backoff delay never faster than the 6 h timer (R3)."""
    if consecutive_failures <= 0:
        return 0
    delay = BASE_TIMER_INTERVAL_S * (2 ** min(consecutive_failures - 1, 4))
    return min(delay, MAX_BACKOFF_S)


@dataclass
class FailedReleaseRecord:
    """Recorded failed release preventing automatic retries until a higher release or ``retry``."""

    release: str
    reason: str
    failed_at: str
    result: str
    trial_id: str | None = None
    repair: bool = False
    repair_no_recorder_only: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, release: str) -> FailedReleaseRecord:
        """Parse one failure record tolerantly."""
        return cls(
            release=release,
            reason=str(data.get("reason") or "trial_failed"),
            failed_at=str(data.get("failed_at") or ""),
            result=str(data.get("result") or "trial_fallback"),
            trial_id=data.get("trial_id") if isinstance(data.get("trial_id"), str) else None,
            repair=bool(data.get("repair", False)),
            repair_no_recorder_only=bool(data.get("repair_no_recorder_only", False)),
        )


@dataclass
class ClientState:
    """Authoritative persistent update-client state written ONLY by Apply (``0600``, root)."""

    schema_version: int = CLIENT_STATE_SCHEMA_VERSION
    sequences: dict[str, int] = field(default_factory=dict)
    failed_releases: dict[str, FailedReleaseRecord] = field(default_factory=dict)
    failed_install_bundles: dict[str, str] = field(default_factory=dict)
    processed_log_keys: list[str] = field(default_factory=list)
    processed_log_count: int = 0
    recording_unmet_since: str | None = None
    recording_unmet_last_seen: str | None = None
    recording_met_since: str | None = None
    recording_met_last_seen: str | None = None
    consecutive_failures: int = 0
    next_attempt_at: str | None = None
    last_check: str | None = None
    last_success: str | None = None
    offered_release: str | None = None
    phase: str = "idle"
    reason: str = "idle"
    percent: int | None = None
    repair: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to deterministic JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "sequences": dict(sorted(self.sequences.items())),
            "failed_releases": {
                rel: asdict(rec) for rel, rec in sorted(self.failed_releases.items())
            },
            "failed_install_bundles": dict(sorted(self.failed_install_bundles.items())),
            "processed_log_keys": self.processed_log_keys[-_MAX_PROCESSED_LOG_KEYS:],
            "processed_log_count": self.processed_log_count,
            "recording_unmet_since": self.recording_unmet_since,
            "recording_unmet_last_seen": self.recording_unmet_last_seen,
            "recording_met_since": self.recording_met_since,
            "recording_met_last_seen": self.recording_met_last_seen,
            "consecutive_failures": self.consecutive_failures,
            "next_attempt_at": self.next_attempt_at,
            "last_check": self.last_check,
            "last_success": self.last_success,
            "offered_release": self.offered_release,
            "phase": self.phase,
            "reason": self.reason,
            "percent": self.percent,
            "repair": self.repair,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClientState:
        """Parse :class:`ClientState` tolerantly from JSON data."""
        raw_seqs = data.get("sequences")
        seqs: dict[str, int] = {}
        if isinstance(raw_seqs, dict):
            for k, v in raw_seqs.items():
                if (
                    isinstance(k, str)
                    and isinstance(v, int)
                    and not isinstance(v, bool)
                    and 1 <= v <= MAX_CHANNEL_SEQUENCE
                ):
                    seqs[k] = v

        raw_failed = data.get("failed_releases")
        failed: dict[str, FailedReleaseRecord] = {}
        if isinstance(raw_failed, dict):
            for rel, rec in raw_failed.items():
                if isinstance(rel, str) and rel and isinstance(rec, dict):
                    failed[rel] = FailedReleaseRecord.from_dict(rec, release=rel)

        raw_fib = data.get("failed_install_bundles")
        failed_install_bundles: dict[str, str] = {}
        if isinstance(raw_fib, dict):
            for k, v in raw_fib.items():
                if isinstance(k, str) and k and isinstance(v, str) and v:
                    failed_install_bundles[k] = v

        raw_keys = data.get("processed_log_keys")
        keys = (
            [k for k in raw_keys if isinstance(k, str)][-_MAX_PROCESSED_LOG_KEYS:]
            if isinstance(raw_keys, list)
            else []
        )
        raw_lc = data.get("processed_log_count", 0)
        log_count = (
            raw_lc
            if isinstance(raw_lc, int) and not isinstance(raw_lc, bool) and raw_lc >= 0
            else 0
        )

        raw_cf = data.get("consecutive_failures", 0)
        cf = (
            raw_cf
            if isinstance(raw_cf, int) and not isinstance(raw_cf, bool) and raw_cf >= 0
            else 0
        )

        raw_pct = data.get("percent")
        pct = (
            raw_pct
            if isinstance(raw_pct, int) and not isinstance(raw_pct, bool) and 0 <= raw_pct <= 100
            else None
        )

        raw_phase = data.get("phase", "idle")
        phase = raw_phase if isinstance(raw_phase, str) and raw_phase in VALID_PHASES else "idle"

        raw_reason = data.get("reason", "idle")
        reason = (
            raw_reason if isinstance(raw_reason, str) and raw_reason in VALID_REASONS else "idle"
        )

        return cls(
            schema_version=CLIENT_STATE_SCHEMA_VERSION,
            sequences=seqs,
            failed_releases=failed,
            failed_install_bundles=failed_install_bundles,
            processed_log_keys=keys,
            processed_log_count=log_count,
            recording_unmet_since=(
                data.get("recording_unmet_since")
                if isinstance(data.get("recording_unmet_since"), str)
                else None
            ),
            recording_unmet_last_seen=(
                data.get("recording_unmet_last_seen")
                if isinstance(data.get("recording_unmet_last_seen"), str)
                else None
            ),
            recording_met_since=(
                data.get("recording_met_since")
                if isinstance(data.get("recording_met_since"), str)
                else None
            ),
            recording_met_last_seen=(
                data.get("recording_met_last_seen")
                if isinstance(data.get("recording_met_last_seen"), str)
                else None
            ),
            consecutive_failures=cf,
            next_attempt_at=(
                data.get("next_attempt_at")
                if isinstance(data.get("next_attempt_at"), str)
                else None
            ),
            last_check=data.get("last_check") if isinstance(data.get("last_check"), str) else None,
            last_success=(
                data.get("last_success") if isinstance(data.get("last_success"), str) else None
            ),
            offered_release=(
                data.get("offered_release")
                if isinstance(data.get("offered_release"), str)
                else None
            ),
            phase=phase,
            reason=reason,
            percent=pct,
            repair=bool(data.get("repair", False)),
        )


def _refuse_symlink_or_non_regular(path: Path, *, dir_fd: int) -> None:
    try:
        st_target = os.lstat(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st_target.st_mode) or not stat.S_ISREG(st_target.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-regular file: {path}")


def write_json_atomic(path: Path, payload: dict[str, Any], *, mode: int) -> None:
    """Atomically write UTF-8 JSON with explicit ``fchmod``, ``fsync``, and symlink refusal."""
    parent = path.parent
    try:
        st_parent = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o755 if (mode & 0o044) else 0o700)
        st_parent = os.lstat(parent)
    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-directory parent: {parent}")

    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            mode,
            dir_fd=dir_fd,
        )
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)
        os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)


def read_client_state(path: Path) -> ClientState:
    """Read Apply's authoritative ``client-state.json``, defaulting to empty on missing/corrupt."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return ClientState()
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ClientState()
    if not isinstance(raw, dict):
        return ClientState()
    return ClientState.from_dict(raw)


def write_client_state_durable(path: Path, state: ClientState) -> None:
    """Persist Apply's authoritative ``client-state.json`` durably with mode ``0600``."""
    write_json_atomic(path, state.to_dict(), mode=0o600)


def write_fetch_hint(spool_dir: Path, state: ClientState) -> None:
    """Mirror non-authoritative sequence/failure hints for Fetch (Apply never trusts this file).

    Never creates ``spool_dir`` (which must be owned by ``silvasonic-update-fetch``, H1) and
    refuses symlinks at ``spool_dir``.
    """
    try:
        dir_fd = os.open(spool_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return
    os.close(dir_fd)
    hint = {
        "schema_version": 1,
        "sequences": dict(sorted(state.sequences.items())),
        "failed_releases": sorted(state.failed_releases.keys()),
        "consecutive_failures": state.consecutive_failures,
        "next_attempt_at": state.next_attempt_at,
    }
    with contextlib.suppress(OSError):
        write_json_atomic(spool_dir / "apply-hints.json", hint, mode=0o644)


def read_fetch_hint(spool_dir: Path) -> dict[str, Any]:
    """Read Apply's non-authoritative hints from the spool (used by Fetch only)."""
    hint_path = spool_dir / "apply-hints.json"
    try:
        st = os.lstat(hint_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {}
        raw = json.loads(hint_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def build_status_document(
    *,
    mode: str,
    channel: str,
    group: str,
    running_release: str | None,
    offered_release: str | None,
    phase: str,
    reason: str,
    percent: int | None,
    last_check: str | None,
    last_success: str | None,
    next_window: str | None,
    repair: bool = False,
) -> dict[str, Any]:
    """Build the ``/run/silvasonic-update/status.json`` schema v1 document (R9).

    Never includes URLs with credentials or ``station_id``.
    """
    eff_phase = phase if phase in VALID_PHASES else "idle"
    eff_reason = reason if reason in VALID_REASONS else "idle"
    eff_pct = percent if isinstance(percent, int) and 0 <= percent <= 100 else None
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "mode": mode,
        "channel": channel,
        "group": group,
        "running_release": running_release,
        "offered_release": offered_release,
        "phase": eff_phase,
        "reason": eff_reason,
        "percent": eff_pct,
        "repair": bool(repair),
        "last_check": last_check,
        "last_success": last_success,
        "next_window": next_window,
    }


def write_status_file(path: Path, status_doc: dict[str, Any]) -> None:
    """Atomically write ``/run/silvasonic-update/status.json`` with mode ``0644`` (R9)."""
    if "station_id" in status_doc:
        raise ValueError("status.json must never contain station_id")
    write_json_atomic(path, status_doc, mode=0o644)


def read_status_file(path: Path) -> dict[str, Any] | None:
    """Read ``/run/silvasonic-update/status.json`` if present and valid."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def format_utc(ts: dt.datetime | None) -> str | None:
    """Format an optional aware UTC datetime as RFC 3339 ``Z`` string."""
    if ts is None:
        return None
    return utc_now_iso(ts)
