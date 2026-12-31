"""Append-only ledger with flock locking, fsync, and torn-line detection (ADR-0057 §2.3-§2.4).

One JSON object per line in ``<batch>.ledger.jsonl`` beside the batch file.
Every write holds an exclusive ``fcntl.flock`` lock, verifies the file has no
torn last line, rejects any secret material, writes one newline-terminated UTF-8
line with ``O_APPEND | O_NOFOLLOW``, and calls ``os.fsync`` on the file and its
parent directory.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import stat
import threading
import uuid
from collections.abc import Collection, Generator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import load_abp4_install_module
from _provision.secrets import BCRYPT_INLINE_RE, SecretLeakError, SecretRedactor

#: Current ledger line schema version.
LEDGER_SCHEMA_VERSION: int = 1

LedgerEventKind = Literal["started", "written", "enrolled", "delivered", "replaced", "retired"]

#: Closed set of ledger event types (ADR-0057 §2.3).
VALID_EVENTS: frozenset[str] = frozenset(
    {"started", "written", "enrolled", "delivered", "replaced", "retired"}
)


def _parse_event_kind(raw: Any) -> LedgerEventKind:
    if raw == "started":
        return "started"
    if raw == "written":
        return "written"
    if raw == "enrolled":
        return "enrolled"
    if raw == "delivered":
        return "delivered"
    if raw == "replaced":
        return "replaced"
    if raw == "retired":
        return "retired"
    raise ValueError(f"invalid ledger event kind: {raw!r}")


#: Short public prefix of a fleet token (urlsafe base64 alphabet, never a full token).
_TOKEN_PREFIX_RE: re.Pattern[str] = re.compile(r"^sft_[A-Za-z0-9_-]{4,12}$")

#: Full fleet token pattern (forbidden anywhere in the ledger).
_FULL_FLEET_TOKEN_RE: re.Pattern[str] = re.compile(r"\bsft_[A-Za-z0-9._-]{17,}\b")

#: PEM private key marker (forbidden anywhere in the ledger).
_PEM_PRIVATE_KEY_RE: re.Pattern[str] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE
)

#: Allowed top-level keys of a serialized ledger event (closed set).
_ALLOWED_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "event",
        "batch_id",
        "station_id",
        "name",
        "host",
        "bundle_release",
        "bundle_sha256",
        "medium",
        "previous_medium",
        "way",
        "board_serial_suffix",
        "bootloader",
        "token_id",
        "token_prefix",
        "token_status",
        "token_may_exist_on_server",
        "token_pending_reason",
        "unrevoked_token_ids",
        "ssh_host_key_fingerprints",
        "timestamp",
        "attempt_id",
    }
)

ProvisionWay = Literal["usb", "reader"]
_BOOTLOADER_DATE_RE: re.Pattern[str] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BOOTLOADER_SHA_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")
_BOARD_SUFFIX_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9]{1,12}$")


class LedgerError(RuntimeError):
    """Base error for ledger read, write, or claim failures."""


class TornLedgerError(LedgerError):
    """Raised when the last line of a ledger file is truncated, malformed, or lacks a newline."""

    def __init__(self, path: Path, *, line_number: int, reason: str) -> None:
        """Record the path, 1-based line number, and cause of the torn tail."""
        self.path = path
        self.line_number = line_number
        self.reason = reason
        super().__init__(
            f"torn last line in ledger {path} at line {line_number}: {reason} "
            "(repair or inspect manually; never dropped automatically)"
        )


class LedgerCorruptionError(LedgerError):
    """Raised when an interior line of a ledger file is malformed or unreadable."""

    def __init__(self, path: Path, *, line_number: int, reason: str) -> None:
        """Record the path, 1-based line number, and cause of interior corruption."""
        self.path = path
        self.line_number = line_number
        self.reason = reason
        super().__init__(f"corrupt ledger {path} at line {line_number}: {reason}")


@dataclass(frozen=True)
class MediumRecord:
    """Non-secret hardware metadata of the provisioned medium (ADR-0057 §2.3)."""

    model: str | None = None
    size_bytes: int | None = None
    serial: str | None = None
    gpt_guid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "model": self.model,
            "size_bytes": self.size_bytes,
            "serial": self.serial,
            "gpt_guid": self.gpt_guid,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MediumRecord:
        """Validate and parse a :class:`MediumRecord`."""
        size = data.get("size_bytes")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
            raise ValueError(f"invalid medium.size_bytes: {size!r}")
        return cls(
            model=data.get("model") if isinstance(data.get("model"), str) else None,
            size_bytes=size,
            serial=data.get("serial") if isinstance(data.get("serial"), str) else None,
            gpt_guid=data.get("gpt_guid") if isinstance(data.get("gpt_guid"), str) else None,
        )


@dataclass(frozen=True)
class BootloaderRecord:
    """Non-secret bootloader update outcome recorded in the ledger (usb1, D3, R5)."""

    status: Literal["written", "skipped"]
    date: str | None = None
    sha256: str | None = None
    reason: Literal["already_current", "never"] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        out: dict[str, Any] = {"status": self.status}
        if self.date is not None:
            out["date"] = self.date
        if self.sha256 is not None:
            out["sha256"] = self.sha256
        if self.reason is not None:
            out["reason"] = self.reason
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BootloaderRecord:
        """Validate and parse a :class:`BootloaderRecord`."""
        extra = set(data) - {"status", "date", "sha256", "reason"}
        if extra:
            raise ValueError(f"unexpected bootloader keys: {sorted(extra)}")
        raw_status = data.get("status")
        if raw_status == "written":
            status: Literal["written", "skipped"] = "written"
        elif raw_status == "skipped":
            status = "skipped"
        else:
            raise ValueError(f"invalid bootloader.status: {raw_status!r}")
        raw_date = data.get("date")
        date_val: str | None = None
        if raw_date is not None:
            if not isinstance(raw_date, str) or not _BOOTLOADER_DATE_RE.fullmatch(raw_date):
                raise ValueError(f"invalid bootloader.date: {raw_date!r}")
            date_val = raw_date
        raw_sha = data.get("sha256")
        sha_val: str | None = None
        if raw_sha is not None:
            if not isinstance(raw_sha, str) or not _BOOTLOADER_SHA_RE.fullmatch(raw_sha.lower()):
                raise ValueError(f"invalid bootloader.sha256: {raw_sha!r}")
            sha_val = raw_sha.lower()
        raw_reason = data.get("reason")
        reason_val: Literal["already_current", "never"] | None = None
        if raw_reason is not None:
            if raw_reason == "already_current":
                reason_val = "already_current"
            elif raw_reason == "never":
                reason_val = "never"
            else:
                raise ValueError(f"invalid bootloader.reason: {raw_reason!r}")
        return cls(status=status, date=date_val, sha256=sha_val, reason=reason_val)


@dataclass(frozen=True)
class LedgerEvent:
    """One append-only event line in ``<batch>.ledger.jsonl``."""

    event: LedgerEventKind
    batch_id: str
    station_id: str
    name: str
    host: str
    bundle_release: str | None = None
    bundle_sha256: str | None = None
    medium: MediumRecord | None = None
    previous_medium: MediumRecord | None = None
    way: ProvisionWay | None = None
    board_serial_suffix: str | None = None
    bootloader: BootloaderRecord | None = None
    token_id: str | None = None
    token_prefix: str | None = None
    token_status: str | None = None
    token_may_exist_on_server: bool = False
    token_pending_reason: str | None = None
    unrevoked_token_ids: tuple[str, ...] = ()
    ssh_host_key_fingerprints: Mapping[str, str] | None = None
    timestamp: str = ""
    attempt_id: str | None = None
    schema_version: int = LEDGER_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a compact deterministic dictionary."""
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "event": self.event,
            "batch_id": self.batch_id,
            "station_id": self.station_id,
            "name": self.name,
            "host": self.host,
            "bundle_release": self.bundle_release,
            "bundle_sha256": self.bundle_sha256,
            "medium": self.medium.to_dict() if self.medium is not None else None,
            "token_id": self.token_id,
            "token_prefix": self.token_prefix,
            "token_status": self.token_status,
            "ssh_host_key_fingerprints": (
                dict(sorted(self.ssh_host_key_fingerprints.items()))
                if self.ssh_host_key_fingerprints is not None
                else None
            ),
            "timestamp": self.timestamp or utc_now_iso(),
        }
        if self.previous_medium is not None:
            out["previous_medium"] = self.previous_medium.to_dict()
        if self.way is not None:
            out["way"] = self.way
        if self.board_serial_suffix is not None:
            out["board_serial_suffix"] = self.board_serial_suffix
        if self.bootloader is not None:
            out["bootloader"] = self.bootloader.to_dict()
        if self.attempt_id is not None:
            out["attempt_id"] = self.attempt_id
        if self.token_may_exist_on_server:
            out["token_may_exist_on_server"] = True
        if self.token_pending_reason is not None:
            out["token_pending_reason"] = self.token_pending_reason
        if self.unrevoked_token_ids:
            out["unrevoked_token_ids"] = list(self.unrevoked_token_ids)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LedgerEvent:
        """Validate and parse a :class:`LedgerEvent` from decoded JSON."""
        extra = set(data) - _ALLOWED_EVENT_KEYS
        if extra:
            raise ValueError(f"unexpected ledger event keys: {sorted(extra)}")
        raw_ver = data.get("schema_version")
        if isinstance(raw_ver, bool) or raw_ver != LEDGER_SCHEMA_VERSION:
            raise ValueError(f"unsupported ledger schema_version: {raw_ver!r}")
        event_kind = _parse_event_kind(data.get("event"))
        batch_id = data.get("batch_id")
        station_id = data.get("station_id")
        name = data.get("name")
        host = data.get("host")
        timestamp = data.get("timestamp")
        for label, val in (
            ("batch_id", batch_id),
            ("station_id", station_id),
            ("name", name),
            ("host", host),
            ("timestamp", timestamp),
        ):
            if not isinstance(val, str) or not val:
                raise ValueError(f"missing or invalid required string field {label!r}")
        assert isinstance(batch_id, str)
        assert isinstance(station_id, str)
        assert isinstance(name, str)
        assert isinstance(host, str)
        assert isinstance(timestamp, str)
        # Validate station_id is a valid UUID.
        uuid.UUID(station_id)

        raw_medium = data.get("medium")
        medium: MediumRecord | None = None
        if raw_medium is not None:
            if not isinstance(raw_medium, Mapping):
                raise ValueError("medium must be an object or null")
            medium = MediumRecord.from_dict(raw_medium)

        raw_prev_medium = data.get("previous_medium")
        previous_medium: MediumRecord | None = None
        if raw_prev_medium is not None:
            if not isinstance(raw_prev_medium, Mapping):
                raise ValueError("previous_medium must be an object or null")
            previous_medium = MediumRecord.from_dict(raw_prev_medium)

        raw_way = data.get("way")
        way: ProvisionWay | None = None
        if raw_way is not None:
            if raw_way == "usb":
                way = "usb"
            elif raw_way == "reader":
                way = "reader"
            else:
                raise ValueError(f"invalid ledger way: {raw_way!r}")

        raw_board_suffix = data.get("board_serial_suffix")
        board_serial_suffix: str | None = None
        if raw_board_suffix is not None:
            if not isinstance(raw_board_suffix, str) or not _BOARD_SUFFIX_RE.fullmatch(
                raw_board_suffix
            ):
                raise ValueError(f"invalid ledger board_serial_suffix: {raw_board_suffix!r}")
            board_serial_suffix = raw_board_suffix

        raw_bootloader = data.get("bootloader")
        bootloader: BootloaderRecord | None = None
        if raw_bootloader is not None:
            if not isinstance(raw_bootloader, Mapping):
                raise ValueError("bootloader must be an object or null")
            bootloader = BootloaderRecord.from_dict(raw_bootloader)

        raw_unrevoked = data.get("unrevoked_token_ids")
        unrevoked_token_ids: tuple[str, ...] = ()
        if raw_unrevoked is not None:
            if not isinstance(raw_unrevoked, list) or not all(
                isinstance(tid, str) and bool(tid) for tid in raw_unrevoked
            ):
                raise ValueError("unrevoked_token_ids must be a list of UUID strings or null")
            for tid in raw_unrevoked:
                uuid.UUID(tid)
            unrevoked_token_ids = tuple(raw_unrevoked)

        raw_fps = data.get("ssh_host_key_fingerprints")
        fps: dict[str, str] | None = None
        if raw_fps is not None:
            if not isinstance(raw_fps, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_fps.items()
            ):
                raise ValueError("ssh_host_key_fingerprints must be a string map or null")
            fps = dict(raw_fps)

        raw_attempt_id = data.get("attempt_id")
        attempt_id: str | None = None
        if raw_attempt_id is not None:
            if not isinstance(raw_attempt_id, str) or not raw_attempt_id:
                raise ValueError("attempt_id must be a non-empty UUID string or null")
            uuid.UUID(raw_attempt_id)
            attempt_id = raw_attempt_id

        raw_may_exist = data.get("token_may_exist_on_server")
        if raw_may_exist is not None and not isinstance(raw_may_exist, bool):
            raise ValueError("token_may_exist_on_server must be a boolean or null")
        raw_pending_reason = data.get("token_pending_reason")
        if raw_pending_reason is not None and (
            not isinstance(raw_pending_reason, str) or not raw_pending_reason
        ):
            raise ValueError("token_pending_reason must be a non-empty string or null")

        return cls(
            schema_version=LEDGER_SCHEMA_VERSION,
            event=event_kind,
            batch_id=batch_id,
            station_id=station_id,
            name=name,
            host=host,
            bundle_release=(
                data.get("bundle_release") if isinstance(data.get("bundle_release"), str) else None
            ),
            bundle_sha256=(
                data.get("bundle_sha256") if isinstance(data.get("bundle_sha256"), str) else None
            ),
            medium=medium,
            previous_medium=previous_medium,
            way=way,
            board_serial_suffix=board_serial_suffix,
            bootloader=bootloader,
            token_id=data.get("token_id") if isinstance(data.get("token_id"), str) else None,
            token_prefix=(
                data.get("token_prefix") if isinstance(data.get("token_prefix"), str) else None
            ),
            token_status=(
                data.get("token_status") if isinstance(data.get("token_status"), str) else None
            ),
            token_may_exist_on_server=bool(raw_may_exist) if raw_may_exist is not None else False,
            token_pending_reason=raw_pending_reason,
            unrevoked_token_ids=unrevoked_token_ids,
            ssh_host_key_fingerprints=fps,
            timestamp=timestamp,
            attempt_id=attempt_id,
        )


def utc_now_iso(now: dt.datetime | None = None) -> str:
    """Return an aware UTC timestamp formatted as RFC 3339 with trailing ``Z``."""
    ts = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


def generate_uuid7() -> str:
    """Generate an RFC 9562 UUIDv7 string through imported ``deploy/native/install.py``."""
    return str(load_abp4_install_module()._generate_uuid7())


def ledger_path_for_batch(batch_path: Path) -> Path:
    """Return ``<batch>.ledger.jsonl`` beside *batch_path* (ADR-0057 §2.3)."""
    if batch_path.suffix == ".toml":
        return batch_path.with_suffix(".ledger.jsonl")
    return batch_path.with_name(f"{batch_path.name}.ledger.jsonl")


def _lock_path_for_ledger(ledger_path: Path) -> Path:
    return ledger_path.with_name(f".{ledger_path.name}.lock")


def _claims_path_for_ledger(ledger_path: Path) -> Path:
    return ledger_path.with_name(f".{ledger_path.name}.claims.json")


def _proc_starttime(pid: int) -> str | None:
    """Read Linux ``/proc/<pid>/stat`` start time (field 22) to guard against PID reuse."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    return fields[19] if len(fields) > 19 else None


def _pid_is_live(pid: int, starttime: str | None) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if starttime is not None:
        current_start = _proc_starttime(pid)
        if current_start is not None and current_start != starttime:
            return False
    return True


def _validate_claims_mapping(claims_path: Path, doc: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(doc, dict):
        raise LedgerError(f"claims file {claims_path} must contain a JSON object")
    validated: dict[str, dict[str, Any]] = {}
    for station_name, entry in doc.items():
        if not isinstance(station_name, str) or not station_name:
            raise LedgerError(f"claims file {claims_path} contains an invalid station name key")
        if not isinstance(entry, dict):
            raise LedgerError(
                f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                "(expected JSON object)"
            )
        pid = entry.get("pid")
        has_refused_marks = bool(
            entry.get("refused_started_attempt_ids") or entry.get("refused_started_timestamps")
        )
        is_released_refusal_holder = (
            pid is None
            and has_refused_marks
            and entry.get("starttime") is None
            and entry.get("station_id") is None
        )
        if not is_released_refusal_holder and (
            isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
        ):
            raise LedgerError(
                f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                "(missing or invalid integer 'pid')"
            )
        starttime = entry.get("starttime")
        if starttime is not None and (not isinstance(starttime, str) or not starttime):
            raise LedgerError(
                f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                "(invalid 'starttime')"
            )
        station_id = entry.get("station_id")
        if station_id is not None:
            if not isinstance(station_id, str):
                raise LedgerError(
                    f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                    "(invalid 'station_id')"
                )
            try:
                uuid.UUID(station_id)
            except ValueError as exc:
                raise LedgerError(
                    f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                    "(invalid UUID 'station_id')"
                ) from exc
        refused_ts = entry.get("refused_started_timestamps")
        if refused_ts is not None and (
            not isinstance(refused_ts, list)
            or not all(isinstance(ts, str) and bool(ts) for ts in refused_ts)
        ):
            raise LedgerError(
                f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                "(invalid 'refused_started_timestamps')"
            )
        refused_aids = entry.get("refused_started_attempt_ids")
        if refused_aids is not None and (
            not isinstance(refused_aids, list)
            or not all(isinstance(aid, str) and bool(aid) for aid in refused_aids)
        ):
            raise LedgerError(
                f"claims file {claims_path} has malformed claim entry for {station_name!r} "
                "(invalid 'refused_started_attempt_ids')"
            )
        extra_keys = set(entry) - {
            "pid",
            "starttime",
            "station_id",
            "refused_started_timestamps",
            "refused_started_attempt_ids",
        }
        if extra_keys:
            raise LedgerError(
                f"claims file {claims_path} has unexpected keys {sorted(extra_keys)} "
                f"in claim entry for {station_name!r}"
            )
        validated[station_name] = dict(entry)
    return validated


def _is_live_claim_entry(entry: Mapping[str, Any] | None, *, exclude_self: bool = True) -> bool:
    """Return True if *entry* holds an active claim owned by a live process."""
    if entry is None:
        return False
    owner_pid = entry.get("pid")
    if owner_pid is None or isinstance(owner_pid, bool) or not isinstance(owner_pid, int):
        return False
    if exclude_self and owner_pid == os.getpid():
        return False
    return _pid_is_live(owner_pid, entry.get("starttime"))


def _read_active_claims_unlocked(ledger_path: Path) -> dict[str, dict[str, Any]]:
    claims_path = _claims_path_for_ledger(ledger_path)
    try:
        st = os.lstat(claims_path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise LedgerError(f"cannot stat claims file {claims_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise LedgerError(f"refusing symlink or non-regular claims file {claims_path}")
    try:
        doc = json.loads(claims_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerError(
            f"claims file {claims_path} is unreadable or corrupt; "
            f"refusing to ignore active station claims ({exc})"
        ) from exc
    return _validate_claims_mapping(claims_path, doc)


def _write_active_claims_unlocked(
    ledger_path: Path, claims: Mapping[str, Mapping[str, Any]]
) -> None:
    claims_path = _claims_path_for_ledger(ledger_path)
    tmp_path = claims_path.with_name(
        f"{claims_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    )
    payload = (json.dumps(dict(claims), sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, claims_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise LedgerError(f"cannot write claims file {claims_path}: {exc}") from exc


def _record_active_claim_unlocked(
    ledger_path: Path, station_name: str, *, station_id: str | None = None
) -> dict[str, dict[str, Any]]:
    claims = _read_active_claims_unlocked(ledger_path)
    previous = {k: dict(v) for k, v in claims.items()}
    pid = os.getpid()
    entry: dict[str, Any] = {"pid": pid, "starttime": _proc_starttime(pid)}
    if station_id is not None:
        entry["station_id"] = station_id
    prior_entry = previous.get(station_name)
    if prior_entry is not None:
        if "refused_started_timestamps" in prior_entry:
            entry["refused_started_timestamps"] = list(prior_entry["refused_started_timestamps"])
        if "refused_started_attempt_ids" in prior_entry:
            entry["refused_started_attempt_ids"] = list(prior_entry["refused_started_attempt_ids"])
    claims[station_name] = entry
    _write_active_claims_unlocked(ledger_path, claims)
    return previous


def _clear_active_claim_unlocked(ledger_path: Path, station_name: str) -> None:
    claims = _read_active_claims_unlocked(ledger_path)
    if station_name in claims:
        del claims[station_name]
        _write_active_claims_unlocked(ledger_path, claims)


_LEDGER_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _exclusive_ledger_lock(ledger_path: Path) -> Generator[None]:
    """Acquire an intra-process and inter-process exclusive lock on the ledger."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path_for_ledger(ledger_path)
    with _LEDGER_THREAD_LOCK:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _assert_no_secrets_in_event(
    event: LedgerEvent,
    payload_dict: Mapping[str, Any],
    *,
    redactor: SecretRedactor | None,
) -> None:
    """Refuse writing any secret value or full fleet token into the ledger."""
    if event.token_prefix is not None and not _TOKEN_PREFIX_RE.fullmatch(event.token_prefix):
        raise SecretLeakError(
            "ledger token_prefix must be a short public prefix (e.g. 'sft_9c1e'), not a full token"
        )

    def _walk(obj: Any, path: str) -> None:
        if isinstance(obj, str):
            if BCRYPT_INLINE_RE.search(obj) or _PEM_PRIVATE_KEY_RE.search(obj):
                raise SecretLeakError(f"refusing secret material in ledger field {path}")
            if path != "token_prefix" and _FULL_FLEET_TOKEN_RE.search(obj):
                raise SecretLeakError(f"refusing fleet token in ledger field {path}")
            if redactor is not None:
                cause = redactor.explain_match(obj)
                if cause is not None:
                    raise SecretLeakError(f"refusing ledger field {path}: {cause}")
        elif isinstance(obj, Mapping):
            for k, v in obj.items():
                sub = f"{path}.{k}" if path else str(k)
                _walk(v, sub)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")

    _walk(payload_dict, "")


def _parse_ledger_bytes(
    ledger_path: Path, raw: bytes, *, tolerate_torn_tail: bool
) -> tuple[list[LedgerEvent], str | None]:
    if not raw:
        return [], None

    raw_lines = raw.split(b"\n")
    has_trailing_nl = raw.endswith(b"\n")
    tail_warning: str | None = None
    if has_trailing_nl:
        raw_lines = raw_lines[:-1]
    elif tolerate_torn_tail:
        tail_warning = (
            f"last line of ledger {ledger_path.name} (line {len(raw_lines)}) is incomplete "
            "(missing trailing newline; a write may be in progress or was interrupted)"
        )
        raw_lines = raw_lines[:-1]
    else:
        raise TornLedgerError(
            ledger_path,
            line_number=len(raw_lines),
            reason="missing trailing newline (interrupted write)",
        )

    events: list[LedgerEvent] = []
    total_lines = len(raw_lines)
    for line_no, raw_line in enumerate(raw_lines, start=1):
        is_last = line_no == total_lines and has_trailing_nl
        if not raw_line.strip():
            if is_last and tolerate_torn_tail:
                tail_warning = (
                    f"last line of ledger {ledger_path.name} (line {line_no}) is blank/incomplete"
                )
                break
            err_cls = TornLedgerError if is_last else LedgerCorruptionError
            raise err_cls(ledger_path, line_number=line_no, reason="blank line in JSONL ledger")
        try:
            text_line = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            if is_last and tolerate_torn_tail:
                tail_warning = (
                    f"last line of ledger {ledger_path.name} (line {line_no}) has incomplete "
                    f"UTF-8 ({exc})"
                )
                break
            err_cls = TornLedgerError if is_last else LedgerCorruptionError
            raise err_cls(
                ledger_path, line_number=line_no, reason=f"invalid UTF-8 bytes ({exc})"
            ) from exc
        try:
            parsed = json.loads(text_line)
        except json.JSONDecodeError as exc:
            if is_last and tolerate_torn_tail:
                tail_warning = (
                    f"last line of ledger {ledger_path.name} (line {line_no}) is truncated JSON "
                    f"({exc.msg})"
                )
                break
            err_cls = TornLedgerError if is_last else LedgerCorruptionError
            raise err_cls(
                ledger_path, line_number=line_no, reason=f"invalid JSON ({exc.msg})"
            ) from exc
        if not isinstance(parsed, dict):
            if is_last and tolerate_torn_tail:
                tail_warning = (
                    f"last line of ledger {ledger_path.name} (line {line_no}) is not a JSON object"
                )
                break
            err_cls = TornLedgerError if is_last else LedgerCorruptionError
            raise err_cls(ledger_path, line_number=line_no, reason="JSON value must be an object")
        try:
            events.append(LedgerEvent.from_dict(parsed))
        except ValueError as exc:
            # A complete JSON object with an unsupported schema/event kind is schema corruption,
            # not an interrupted/torn write (L7).
            raise LedgerCorruptionError(ledger_path, line_number=line_no, reason=str(exc)) from exc

    return events, tail_warning


def _read_ledger_unlocked(ledger_path: Path) -> list[LedgerEvent]:
    try:
        st = os.lstat(ledger_path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise LedgerError(f"cannot stat ledger {ledger_path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise LedgerError(f"refusing symlink or non-regular ledger file: {ledger_path}")

    raw = ledger_path.read_bytes()
    events, _warning = _parse_ledger_bytes(ledger_path, raw, tolerate_torn_tail=False)
    return events


def read_ledger_lenient_tail(ledger_path: Path) -> tuple[list[LedgerEvent], str | None]:
    """Read-only lock-free ledger read that tolerates a half-written last line (R4)."""
    try:
        st = os.lstat(ledger_path)
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        raise LedgerError(f"cannot stat ledger {ledger_path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise LedgerError(f"refusing symlink or non-regular ledger file: {ledger_path}")

    raw = ledger_path.read_bytes()
    return _parse_ledger_bytes(ledger_path, raw, tolerate_torn_tail=True)


def read_claims_readonly(ledger_path: Path) -> dict[str, dict[str, Any]]:
    """Best-effort lock-free read of ``.claims.json`` for read-only status inspection (R4)."""
    try:
        return _read_active_claims_unlocked(ledger_path)
    except LedgerError:
        return {}


def is_started_event_refused(ev: LedgerEvent, claim_rec: Mapping[str, Any]) -> bool:
    """Return True if *ev* is a ``started`` event marked pre-write refused in claims."""
    return _is_started_event_refused(ev, claim_rec)


def is_live_claim_entry(entry: Mapping[str, Any] | None, *, exclude_self: bool = True) -> bool:
    """Return True if *entry* holds an active claim owned by a live process."""
    return _is_live_claim_entry(entry, exclude_self=exclude_self)


def read_ledger(ledger_path: Path) -> list[LedgerEvent]:
    """Read and strictly validate every event in *ledger_path*, reporting a torn tail."""
    return _read_ledger_unlocked(ledger_path)


def _append_event_unlocked(
    ledger_path: Path,
    event: LedgerEvent,
    *,
    redactor: SecretRedactor | None = None,
) -> None:
    if event.event not in VALID_EVENTS:
        raise LedgerError(f"unsupported ledger event kind: {event.event!r}")
    uuid.UUID(event.station_id)

    # Refuse to silently append past a torn or corrupt existing ledger.
    _read_ledger_unlocked(ledger_path)

    payload = event.to_dict()
    _assert_no_secrets_in_event(event, payload, redactor=redactor)

    line_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if "\n" in line_str or "\r" in line_str:
        raise LedgerError("serialized ledger event contains embedded newline")
    line_bytes = (line_str + "\n").encode("utf-8")

    existed = ledger_path.exists()
    fd = os.open(
        ledger_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o644,
    )
    try:
        view = memoryview(line_bytes)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    if not existed:
        _fsync_dir(ledger_path.parent)


def append_event(
    ledger_path: Path,
    event: LedgerEvent,
    *,
    redactor: SecretRedactor | None = None,
) -> None:
    """Durably append one event line to *ledger_path* under an exclusive lock."""
    with _exclusive_ledger_lock(ledger_path):
        _append_event_unlocked(ledger_path, event, redactor=redactor)
        if event.event in {"written", "enrolled", "delivered", "replaced", "retired"}:
            _clear_active_claim_unlocked(ledger_path, event.name)


def claim_next_station(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    bundle_release: str,
    bundle_sha256: str,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent | None:
    """Atomically claim the next unclaimed ``(name, host)`` station under the ledger lock.

    Returns the durably recorded ``started`` event, or ``None`` when every
    candidate has already been claimed or written.
    """
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        # R0/L1: read and validate claims file BEFORE appending any started line.
        claims = _read_active_claims_unlocked(ledger_path)
        taken_names = {ev.name for ev in events}
        taken_hosts = {ev.host.lower() for ev in events}
        for cname, centry in claims.items():
            if _is_live_claim_entry(centry, exclude_self=False):
                taken_names.add(cname)

        for name, host in candidates:
            if name in taken_names or host.lower() in taken_hosts:
                continue
            started = LedgerEvent(
                event="started",
                batch_id=batch_id,
                station_id=generate_uuid7(),
                name=name,
                host=host,
                bundle_release=bundle_release,
                bundle_sha256=bundle_sha256,
                timestamp=utc_now_iso(),
                attempt_id=generate_uuid7(),
            )
            previous_claims = _record_active_claim_unlocked(
                ledger_path, name, station_id=started.station_id
            )
            try:
                _append_event_unlocked(ledger_path, started, redactor=redactor)
            except Exception:
                with contextlib.suppress(LedgerError):
                    _write_active_claims_unlocked(ledger_path, previous_claims)
                raise
            return started
        return None


_COMPLETED_EVENT_KINDS: frozenset[LedgerEventKind] = frozenset(
    {"written", "enrolled", "delivered", "replaced"}
)


def _last_completed_event(events: Sequence[LedgerEvent]) -> LedgerEvent | None:
    """Return the most recent completed medium event for one station, or ``None``."""
    for ev in reversed(events):
        if ev.event in _COMPLETED_EVENT_KINDS:
            return ev
    return None


def claim_station_for_retry_or_replace(
    ledger_path: Path,
    *,
    batch_id: str,
    name: str,
    host: str,
    bundle_release: str,
    bundle_sha256: str,
    replace: bool = False,
    retry_interrupted: bool = False,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent:
    """Claim one named station under the ledger lock, enforcing exclusivity and lifecycle rules.

    - Refuses a ``retired`` station.
    - Refuses a ``host`` already owned by a different station in the ledger.
    - Refuses a ``written`` / ``enrolled`` / ``delivered`` station unless ``replace=True``
      (ADR-0057 §2.3).
    - Refuses an already ``started`` station unless ``retry_interrupted=True`` AND no other live
      process holds the active claim.
    - Reuses the station's recorded ``station_id`` on retry or replace.
    """
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        # R0/L1 & L2: read and validate claims file BEFORE appending any started line.
        claims = _read_active_claims_unlocked(ledger_path)
        host_lower = host.lower()
        for ev in events:
            if ev.host.lower() == host_lower and ev.name != name:
                raise LedgerError(
                    f"host {host!r} already belongs to another station ({ev.name!r}) in the ledger"
                )

        active = claims.get(name)
        if _is_live_claim_entry(active):
            assert active is not None
            raise LedgerError(
                f"station {name!r} has an active claim held by live process {active['pid']}"
            )

        station_events = [ev for ev in events if ev.name == name]
        if station_events:
            last = station_events[-1]
            if last.host.lower() != host_lower:
                raise LedgerError(
                    f"station {name!r} is recorded with host {last.host!r}, not {host!r}"
                )
            if last.event == "retired":
                raise LedgerError(f"station {name!r} is retired and cannot be replaced or retried")
            last_completed = _last_completed_event(station_events)
            if last_completed is not None and not replace:
                raise LedgerError(
                    f"station {name!r} is already {last_completed.event} in the ledger; "
                    "pass replace=True to replace its medium"
                )
            if last.event in _COMPLETED_EVENT_KINDS:
                pass
            elif last.event == "started":
                if not retry_interrupted:
                    raise LedgerError(
                        f"station {name!r} is already started (in progress); "
                        "pass retry_interrupted=True only after an interrupted write"
                    )
            else:
                raise LedgerError(
                    f"station {name!r} has unrecognized ledger state {last.event!r}; refusing claim"
                )
            station_id = last.station_id
        else:
            if replace:
                raise LedgerError(
                    f"cannot replace station {name!r}: no existing record in the ledger"
                )
            station_id = generate_uuid7()

        started = LedgerEvent(
            event="started",
            batch_id=batch_id,
            station_id=station_id,
            name=name,
            host=host,
            bundle_release=bundle_release,
            bundle_sha256=bundle_sha256,
            timestamp=utc_now_iso(),
            attempt_id=generate_uuid7(),
        )
        previous_claims = _record_active_claim_unlocked(
            ledger_path, name, station_id=started.station_id
        )
        try:
            _append_event_unlocked(ledger_path, started, redactor=redactor)
        except Exception:
            with contextlib.suppress(LedgerError):
                _write_active_claims_unlocked(ledger_path, previous_claims)
            raise
        return started


@dataclass(frozen=True)
class StationReservation:
    """In-flight station reservation held in ``.claims.json`` before step 1 writes ``started``."""

    name: str
    host: str
    station_id: str
    is_retry: bool
    prior_token_ids: tuple[str, ...]
    prior_medium_serial: str | None = None
    prior_medium_serials: tuple[str, ...] = ()
    prior_token_may_exist_on_server: bool = False
    previous_medium: MediumRecord | None = None
    unrevoked_token_ids: tuple[str, ...] = ()
    prior_bundle_release: str | None = None
    prior_bundle_sha256: str | None = None
    prior_ssh_host_key_fingerprints: Mapping[str, str] | None = None
    last_completed_event: LedgerEventKind | None = None
    last_token_status: str | None = None
    last_token_id: str | None = None
    last_token_prefix: str | None = None
    pending_revocation_token_ids: tuple[str, ...] = ()
    last_token_may_exist_on_server: bool = False
    has_unfinished_replace: bool = False
    unfinished_replace_serials: tuple[str, ...] = ()


def _is_started_event_refused(ev: LedgerEvent, claim_rec: Mapping[str, Any]) -> bool:
    """Return True if a ``started`` event was marked refused before touching the medium."""
    if ev.event != "started":
        return False
    refused_aids = set(claim_rec.get("refused_started_attempt_ids", ()))
    refused_ts = set(claim_rec.get("refused_started_timestamps", ()))
    return (
        ev.attempt_id in refused_aids if ev.attempt_id is not None else ev.timestamp in refused_ts
    )


def _prior_interrupted_medium_serials(
    st_events: Sequence[LedgerEvent],
    claim_rec: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return every distinct non-refused ``started`` medium serial in chronological order (R6)."""
    serials: list[str] = []
    for ev in st_events:
        if ev.event != "started" or _is_started_event_refused(ev, claim_rec):
            continue
        if ev.medium is not None and ev.medium.serial and ev.medium.serial.strip():
            serials.append(ev.medium.serial.strip())
    return tuple(dict.fromkeys(serials))


def peek_station_for_write(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str | None = None,
    in_flight_names: Collection[str] = (),
) -> tuple[str, str, str | None] | None:
    """Read-only pre-check of station availability before touching any board (R11 L2).

    Never creates or writes ``.claims.json`` or any lock file; the real atomic
    reservation stays in :func:`reserve_station_for_write`.
    """
    events = _read_ledger_unlocked(ledger_path) if ledger_path.exists() else []
    for ev in events:
        if ev.batch_id != batch_id:
            raise LedgerError(
                f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
            )
    claims = read_claims_readonly(ledger_path)
    live_claims = {cname for cname, centry in claims.items() if _is_live_claim_entry(centry)}
    live_claims.update(in_flight_names)

    events_by_name: dict[str, list[LedgerEvent]] = {}
    host_owner: dict[str, str] = {}
    for ev in events:
        events_by_name.setdefault(ev.name, []).append(ev)
        host_owner[ev.host.lower()] = ev.name

    if station_name is not None:
        matched = [(n, h) for n, h in candidates if n == station_name]
        if not matched:
            raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
        name, host = matched[0]
        if name in live_claims:
            owner_pid = claims[name]["pid"]
            raise LedgerError(
                f"station {name!r} has an active claim held by live process {owner_pid}"
            )
        existing_host_owner = host_owner.get(host.lower())
        if existing_host_owner is not None and existing_host_owner != name:
            raise LedgerError(
                f"host {host!r} already belongs to station {existing_host_owner!r} in ledger"
            )
        st_events = events_by_name.get(name, [])
        if st_events:
            last = st_events[-1]
            if last.host.lower() != host.lower():
                raise LedgerError(
                    f"station {name!r} is recorded with host {last.host!r}, not {host!r}"
                )
            if last.event == "retired":
                raise LedgerError(f"station {name!r} is retired and cannot be written")
            last_completed = _last_completed_event(st_events)
            if last_completed is not None:
                raise LedgerError(
                    f"station {name!r} is already {last_completed.event} in the ledger; "
                    "use 'replace' to replace its medium"
                )
            if last.event != "started":
                raise LedgerError(f"station {name!r} has unexpected ledger state {last.event!r}")
            return name, host, last.station_id
        claim_entry = claims.get(name)
        claimed_sid = (
            claim_entry.get("station_id")
            if claim_entry is not None and isinstance(claim_entry.get("station_id"), str)
            else None
        )
        return name, host, claimed_sid

    # Auto-pick order mirrors reserve_station_for_write: interrupted started, claimed-sid, new.
    for name, host in candidates:
        if name in live_claims:
            continue
        st_events = events_by_name.get(name, [])
        if (
            st_events
            and st_events[-1].event == "started"
            and _last_completed_event(st_events) is None
        ):
            if st_events[-1].host.lower() != host.lower():
                continue
            return name, host, st_events[-1].station_id

    for name, host in candidates:
        if name in live_claims:
            continue
        if events_by_name.get(name):
            continue
        claim_entry = claims.get(name)
        claimed_sid = (
            claim_entry.get("station_id")
            if claim_entry is not None and isinstance(claim_entry.get("station_id"), str)
            else None
        )
        if claimed_sid is not None:
            return name, host, claimed_sid

    for name, host in candidates:
        if name in live_claims:
            continue
        if events_by_name.get(name):
            continue
        existing_host_owner = host_owner.get(host.lower())
        if existing_host_owner is not None and existing_host_owner != name:
            continue
        return name, host, None

    return None


def peek_station_for_replace(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str,
    allow_reported_started: bool = False,
) -> tuple[str, str, str]:
    """Read-only pre-check of station eligibility for ``replace`` before touching a board (L2)."""
    completed_kinds = {"written", "enrolled", "delivered", "replaced"}
    events = _read_ledger_unlocked(ledger_path) if ledger_path.exists() else []
    for ev in events:
        if ev.batch_id != batch_id:
            raise LedgerError(
                f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
            )
    claims = read_claims_readonly(ledger_path)
    matched = [(n, h) for n, h in candidates if n == station_name]
    if not matched:
        raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
    name, host = matched[0]
    active = claims.get(name)
    if _is_live_claim_entry(active):
        assert active is not None
        raise LedgerError(
            f"station {name!r} has an active claim held by live process {active['pid']}"
        )
    st_events = [ev for ev in events if ev.name == name]
    if not st_events:
        raise LedgerError(
            f"station {name!r} has never been written in the ledger and cannot be replaced"
        )
    last = st_events[-1]
    if last.host.lower() != host.lower():
        raise LedgerError(f"station {name!r} is recorded with host {last.host!r}, not {host!r}")
    if last.event == "retired":
        raise LedgerError(f"station {name!r} is retired and cannot be replaced")
    completed_indices = [idx for idx, ev in enumerate(st_events) if ev.event in completed_kinds]
    if not completed_indices and not allow_reported_started:
        raise LedgerError(
            f"station {name!r} has never finished writing; resume with 'write' instead of 'replace'"
        )
    return name, host, last.station_id


def reserve_station_for_write(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str | None = None,
    in_flight_names: Collection[str] = (),
) -> StationReservation | None:
    """Atomically reserve one station in ``.claims.json`` without appending ``started`` yet.

    This prevents two parallel ``write`` processes (or parallel ``write-many``
    workers in the same process via *in_flight_names*) from picking the same
    station while ensuring an early refusal (disk safety, operator decline, or
    fleet 409 conflict) leaves zero ledger lines behind.
    """
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        live_claims = {cname for cname, centry in claims.items() if _is_live_claim_entry(centry)}
        live_claims.update(in_flight_names)

        events_by_name: dict[str, list[LedgerEvent]] = {}
        host_owner: dict[str, str] = {}
        for ev in events:
            events_by_name.setdefault(ev.name, []).append(ev)
            host_owner[ev.host.lower()] = ev.name

        if station_name is not None:
            matched = [(n, h) for n, h in candidates if n == station_name]
            if not matched:
                raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
            name, host = matched[0]
            if name in live_claims:
                owner_pid = claims[name]["pid"]
                raise LedgerError(
                    f"station {name!r} has an active claim held by live process {owner_pid}"
                )
            existing_host_owner = host_owner.get(host.lower())
            if existing_host_owner is not None and existing_host_owner != name:
                raise LedgerError(
                    f"host {host!r} already belongs to station {existing_host_owner!r} in ledger"
                )
            st_events = events_by_name.get(name, [])
            if st_events:
                last = st_events[-1]
                if last.host.lower() != host.lower():
                    raise LedgerError(
                        f"station {name!r} is recorded with host {last.host!r}, not {host!r}"
                    )
                if last.event == "retired":
                    raise LedgerError(f"station {name!r} is retired and cannot be written")
                last_completed = _last_completed_event(st_events)
                if last_completed is not None:
                    raise LedgerError(
                        f"station {name!r} is already {last_completed.event} in the ledger; "
                        "use 'replace' to replace its medium"
                    )
                if last.event != "started":
                    raise LedgerError(
                        f"station {name!r} has unexpected ledger state {last.event!r}"
                    )
                prior_ids = tuple(
                    dict.fromkeys(ev.token_id for ev in st_events if ev.token_id is not None)
                )
                prior_may_exist = any(ev.token_may_exist_on_server for ev in st_events)
                claim_rec = claims.get(name, {})
                prior_serials = _prior_interrupted_medium_serials(st_events, claim_rec)
                prior_serial = prior_serials[-1] if prior_serials else None
                station_id = last.station_id
                is_retry = True
            else:
                prior_ids = ()
                prior_may_exist = False
                prior_serial = None
                prior_serials = ()
                claim_entry = claims.get(name)
                claimed_sid = (
                    claim_entry.get("station_id")
                    if claim_entry is not None and isinstance(claim_entry.get("station_id"), str)
                    else None
                )
                if claimed_sid is not None:
                    station_id = claimed_sid
                    is_retry = True
                else:
                    station_id = generate_uuid7()
                    is_retry = False

            _record_active_claim_unlocked(ledger_path, name, station_id=station_id)
            return StationReservation(
                name=name,
                host=host,
                station_id=station_id,
                is_retry=is_retry,
                prior_token_ids=prior_ids,
                prior_medium_serial=prior_serial,
                prior_medium_serials=prior_serials,
                prior_token_may_exist_on_server=prior_may_exist,
            )

        # Auto-pick mode: first resume any interrupted (dead-PID) `started` station in this batch,
        # or any station whose `.claims.json` holds a persisted `station_id` from a pre-`started`
        # registration before crash (H1).
        for name, host in candidates:
            if name in live_claims:
                continue
            st_events = events_by_name.get(name, [])
            if (
                st_events
                and st_events[-1].event == "started"
                and _last_completed_event(st_events) is None
            ):
                if st_events[-1].host.lower() != host.lower():
                    continue
                prior_ids = tuple(
                    dict.fromkeys(ev.token_id for ev in st_events if ev.token_id is not None)
                )
                prior_may_exist = any(ev.token_may_exist_on_server for ev in st_events)
                claim_rec = claims.get(name, {})
                prior_serials = _prior_interrupted_medium_serials(st_events, claim_rec)
                prior_serial = prior_serials[-1] if prior_serials else None
                station_id = st_events[-1].station_id
                _record_active_claim_unlocked(ledger_path, name, station_id=station_id)
                return StationReservation(
                    name=name,
                    host=host,
                    station_id=station_id,
                    is_retry=True,
                    prior_token_ids=prior_ids,
                    prior_medium_serial=prior_serial,
                    prior_medium_serials=prior_serials,
                    prior_token_may_exist_on_server=prior_may_exist,
                )
            if not st_events and host.lower() not in host_owner:
                claim_entry = claims.get(name)
                if claim_entry is not None and isinstance(claim_entry.get("station_id"), str):
                    station_id = claim_entry["station_id"]
                    _record_active_claim_unlocked(ledger_path, name, station_id=station_id)
                    return StationReservation(
                        name=name,
                        host=host,
                        station_id=station_id,
                        is_retry=True,
                        prior_token_ids=(),
                    )

        # Otherwise pick the next unclaimed station.
        for name, host in candidates:
            if name in live_claims or name in events_by_name or host.lower() in host_owner:
                continue
            station_id = generate_uuid7()
            _record_active_claim_unlocked(ledger_path, name, station_id=station_id)
            return StationReservation(
                name=name,
                host=host,
                station_id=station_id,
                is_retry=False,
                prior_token_ids=(),
            )
        return None


def _release_active_claim_unlocked(
    ledger_path: Path, station_name: str, *, owner_pid: int | None = None
) -> None:
    """Release an active claim while preserving ``refused_started_*`` marks (L3, Review 3 L6)."""
    claims = _read_active_claims_unlocked(ledger_path)
    entry = claims.get(station_name)
    if entry is None:
        return
    if owner_pid is not None and entry.get("pid") != owner_pid:
        return
    refused_aids = list(entry.get("refused_started_attempt_ids", ()))
    refused_ts = list(entry.get("refused_started_timestamps", ()))
    if refused_aids or refused_ts:
        preserved: dict[str, Any] = {"pid": None}
        if refused_aids:
            preserved["refused_started_attempt_ids"] = refused_aids
        if refused_ts:
            preserved["refused_started_timestamps"] = refused_ts
        claims[station_name] = preserved
    else:
        del claims[station_name]
    _write_active_claims_unlocked(ledger_path, claims)


def release_station_reservation(ledger_path: Path, station_name: str) -> None:
    """Release an active claim in ``.claims.json`` while preserving refused-attempt marks (L3)."""
    with _exclusive_ledger_lock(ledger_path):
        _release_active_claim_unlocked(ledger_path, station_name, owner_pid=os.getpid())


def mark_started_refused(
    ledger_path: Path,
    station_name: str,
    started_timestamp: str = "",
    *,
    attempt_id: str | None = None,
) -> None:
    """Record that a ``started`` attempt was refused by the child before touching the medium."""
    with _exclusive_ledger_lock(ledger_path):
        claims = _read_active_claims_unlocked(ledger_path)
        entry = claims.get(station_name)
        if entry is None:
            return
        updated = dict(entry)
        if attempt_id is not None:
            refused_aids = list(entry.get("refused_started_attempt_ids", ()))
            if attempt_id not in refused_aids:
                refused_aids.append(attempt_id)
            updated["refused_started_attempt_ids"] = refused_aids
        elif started_timestamp:
            refused = list(entry.get("refused_started_timestamps", ()))
            if started_timestamp not in refused:
                refused.append(started_timestamp)
            updated["refused_started_timestamps"] = refused
        claims[station_name] = updated
        _write_active_claims_unlocked(ledger_path, claims)


def record_write_started(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str | None,
    bundle_sha256: str | None,
    medium: MediumRecord | None = None,
    way: ProvisionWay | None = None,
    board_serial_suffix: str | None = None,
    bootloader: BootloaderRecord | None = None,
    token_id: str | None = None,
    token_prefix: str | None = None,
    token_status: str | None = None,
    token_may_exist_on_server: bool = False,
    token_pending_reason: str | None = None,
    unrevoked_token_ids: Sequence[str] = (),
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent:
    """Step 1: durably append a ``started`` event before any byte is written to disk."""
    event = LedgerEvent(
        event="started",
        batch_id=batch_id,
        station_id=station_id,
        name=name,
        host=host,
        bundle_release=bundle_release,
        bundle_sha256=bundle_sha256,
        medium=medium,
        way=way,
        board_serial_suffix=board_serial_suffix,
        bootloader=bootloader,
        token_id=token_id,
        token_prefix=token_prefix,
        token_status=token_status,
        token_may_exist_on_server=token_may_exist_on_server,
        token_pending_reason=token_pending_reason,
        unrevoked_token_ids=tuple(dict.fromkeys(unrevoked_token_ids)),
        ssh_host_key_fingerprints=ssh_host_key_fingerprints,
        timestamp=utc_now_iso(),
        attempt_id=generate_uuid7(),
    )
    with _exclusive_ledger_lock(ledger_path):
        _append_event_unlocked(ledger_path, event, redactor=redactor)
        _record_active_claim_unlocked(ledger_path, name, station_id=station_id)
    return event


def record_write_completed(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str,
    bundle_sha256: str,
    medium: MediumRecord,
    way: ProvisionWay | None = None,
    board_serial_suffix: str | None = None,
    bootloader: BootloaderRecord | None = None,
    token_id: str | None = None,
    token_prefix: str | None = None,
    token_status: str | None = None,
    token_may_exist_on_server: bool = False,
    token_pending_reason: str | None = None,
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent:
    """Step 7: durably append a ``written`` event and clear the active claim."""
    event = LedgerEvent(
        event="written",
        batch_id=batch_id,
        station_id=station_id,
        name=name,
        host=host,
        bundle_release=bundle_release,
        bundle_sha256=bundle_sha256,
        medium=medium,
        way=way,
        board_serial_suffix=board_serial_suffix,
        bootloader=bootloader,
        token_id=token_id,
        token_prefix=token_prefix,
        token_status=token_status,
        token_may_exist_on_server=token_may_exist_on_server,
        token_pending_reason=token_pending_reason,
        ssh_host_key_fingerprints=ssh_host_key_fingerprints,
        timestamp=utc_now_iso(),
    )
    append_event(ledger_path, event, redactor=redactor)
    return event


def reserve_station_for_enrol(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str,
) -> StationReservation:
    """Atomically reserve a finished station in ``.claims.json`` for ``enrol`` (R7, R17)."""
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        matched = [(n, h) for n, h in candidates if n == station_name]
        if not matched:
            raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
        name, host = matched[0]

        active = claims.get(name)
        if _is_live_claim_entry(active):
            assert active is not None
            raise LedgerError(
                f"station {name!r} has an active claim held by live process {active['pid']}"
            )

        st_events = [ev for ev in events if ev.name == name]
        if not st_events:
            raise LedgerError(f"station {name!r} has never been written in the ledger")
        last = st_events[-1]
        if last.host.lower() != host.lower():
            raise LedgerError(f"station {name!r} is recorded with host {last.host!r}, not {host!r}")
        if last.event == "retired":
            raise LedgerError(f"station {name!r} is retired and cannot be enrolled")

        claim_rec = claims.get(name, {})
        effective_last = last
        has_unfinished_replace = False
        unfinished_replace_serials: tuple[str, ...] = ()
        refused_tail_started: list[LedgerEvent] = []
        if last.event == "started":
            completed_indices = [
                idx for idx, ev in enumerate(st_events) if ev.event in _COMPLETED_EVENT_KINDS
            ]
            if not completed_indices:
                raise LedgerError(
                    f"station {name!r} has an unfinished write in the ledger; "
                    "finish or retry 'write' before enrolling"
                )
            last_completed_idx = completed_indices[-1]
            effective_last = st_events[last_completed_idx]
            tail_started = [
                ev for ev in st_events[last_completed_idx + 1 :] if ev.event == "started"
            ]
            all_tail_refused = all(_is_started_event_refused(ev, claim_rec) for ev in tail_started)
            effective_pending_rev = tuple(
                dict.fromkeys(
                    tid
                    for tid in effective_last.unrevoked_token_ids
                    if tid != effective_last.token_id
                )
            )
            effective_needs_enrol = (
                effective_last.token_status == "pending"
                or bool(effective_pending_rev)
                or effective_last.token_may_exist_on_server
            )
            if not all_tail_refused:
                if not effective_needs_enrol:
                    raise LedgerError(
                        f"station {name!r} has an unfinished replacement in the ledger; "
                        "finish or retry 'replace' before enrolling"
                    )
                # Review 4 L5: allow enrolling the intact medium of the last completed event
                # (enforced by expected_gpt_guid) and abandoning the unfinished replacement.
                has_unfinished_replace = True
                unfinished_replace_serials = _prior_interrupted_medium_serials(
                    tail_started, claim_rec
                )
            else:
                refused_tail_started = tail_started
        elif last.event not in _COMPLETED_EVENT_KINDS:
            raise LedgerError(f"station {name!r} has unexpected ledger state {last.event!r}")

        prior_ids = tuple(
            dict.fromkeys(
                tid
                for ev in st_events
                for tid in (
                    *((ev.token_id,) if ev.token_id is not None else ()),
                    *ev.unrevoked_token_ids,
                )
            )
        )
        pending_revocation_ids = tuple(
            dict.fromkeys(
                tid
                for ev in (effective_last, *refused_tail_started)
                for tid in ev.unrevoked_token_ids
                if tid != effective_last.token_id
            )
        )
        last_or_refused_tail_may_exist = effective_last.token_may_exist_on_server or any(
            ev.token_may_exist_on_server for ev in refused_tail_started
        )
        _record_active_claim_unlocked(ledger_path, name, station_id=effective_last.station_id)
        return StationReservation(
            name=name,
            host=host,
            station_id=effective_last.station_id,
            is_retry=False,
            prior_token_ids=prior_ids,
            prior_token_may_exist_on_server=any(ev.token_may_exist_on_server for ev in st_events),
            previous_medium=effective_last.medium,
            unrevoked_token_ids=prior_ids,
            prior_bundle_release=effective_last.bundle_release,
            prior_bundle_sha256=effective_last.bundle_sha256,
            prior_ssh_host_key_fingerprints=effective_last.ssh_host_key_fingerprints,
            last_completed_event=effective_last.event,
            last_token_status=effective_last.token_status,
            last_token_id=effective_last.token_id,
            last_token_prefix=effective_last.token_prefix,
            pending_revocation_token_ids=pending_revocation_ids,
            last_token_may_exist_on_server=last_or_refused_tail_may_exist,
            has_unfinished_replace=has_unfinished_replace,
            unfinished_replace_serials=unfinished_replace_serials,
        )


def record_enrolled(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str | None,
    bundle_sha256: str | None,
    medium: MediumRecord,
    way: ProvisionWay | None = None,
    board_serial_suffix: str | None = None,
    token_id: str,
    token_prefix: str,
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    unrevoked_token_ids: Sequence[str] = (),
    token_may_exist_on_server: bool = False,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent:
    """Durably append an ``enrolled`` event after read-back and clear the active claim (R11)."""
    event = LedgerEvent(
        event="enrolled",
        batch_id=batch_id,
        station_id=station_id,
        name=name,
        host=host,
        bundle_release=bundle_release,
        bundle_sha256=bundle_sha256,
        medium=medium,
        way=way,
        board_serial_suffix=board_serial_suffix,
        token_id=token_id,
        token_prefix=token_prefix,
        token_status="minted",
        token_may_exist_on_server=token_may_exist_on_server,
        token_pending_reason=None,
        unrevoked_token_ids=tuple(dict.fromkeys(unrevoked_token_ids)),
        ssh_host_key_fingerprints=ssh_host_key_fingerprints,
        timestamp=utc_now_iso(),
    )
    append_event(ledger_path, event, redactor=redactor)
    return event


def started_only_station_id_for_replace(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str,
) -> str | None:
    """Return ``station_id`` if *station_name* has only ``started`` events in the ledger (L4)."""
    completed_kinds = {"written", "enrolled", "delivered", "replaced"}
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                return None
        matched = [(n, h) for n, h in candidates if n == station_name]
        if not matched:
            return None
        name, host = matched[0]
        st_events = [ev for ev in events if ev.name == name]
        if not st_events:
            return None
        last = st_events[-1]
        if last.host.lower() != host.lower() or last.event == "retired":
            return None
        if any(ev.event in completed_kinds for ev in st_events):
            return None
        return last.station_id


def reserve_station_for_replace(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str,
    allow_reported_started: bool = False,
) -> StationReservation:
    """Atomically reserve an eligible station in ``.claims.json`` for ``replace`` (R12, R17)."""
    completed_kinds = {"written", "enrolled", "delivered", "replaced"}
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        matched = [(n, h) for n, h in candidates if n == station_name]
        if not matched:
            raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
        name, host = matched[0]

        active = claims.get(name)
        if _is_live_claim_entry(active):
            assert active is not None
            raise LedgerError(
                f"station {name!r} has an active claim held by live process {active['pid']}"
            )

        st_events = [ev for ev in events if ev.name == name]
        if not st_events:
            raise LedgerError(
                f"station {name!r} has never been written in the ledger and cannot be replaced"
            )
        last = st_events[-1]
        if last.host.lower() != host.lower():
            raise LedgerError(f"station {name!r} is recorded with host {last.host!r}, not {host!r}")
        if last.event == "retired":
            raise LedgerError(f"station {name!r} is retired and cannot be replaced")

        completed_indices = [idx for idx, ev in enumerate(st_events) if ev.event in completed_kinds]
        if not completed_indices:
            if not allow_reported_started:
                raise LedgerError(
                    f"station {name!r} has never finished writing; resume with 'write' instead of "
                    "'replace'"
                )
            # Review 4 L4: server confirmed this station_id has already reported, proving a
            # medium was finished even though the ledger lost its `written` line.
            anchor = st_events[-1]
            unrevoked_ids = tuple(
                dict.fromkeys(
                    tid
                    for ev in st_events
                    for tid in (
                        *((ev.token_id,) if ev.token_id is not None else ()),
                        *ev.unrevoked_token_ids,
                    )
                )
            )
            prior_may_exist = any(ev.token_may_exist_on_server for ev in st_events)
            claim_rec = claims.get(name, {})
            prior_serials = _prior_interrupted_medium_serials(st_events, claim_rec)
            prior_serial = prior_serials[-1] if prior_serials else None
            _record_active_claim_unlocked(ledger_path, name, station_id=anchor.station_id)
            return StationReservation(
                name=name,
                host=host,
                station_id=anchor.station_id,
                is_retry=True,
                prior_token_ids=unrevoked_ids,
                prior_medium_serial=prior_serial,
                prior_medium_serials=prior_serials,
                prior_token_may_exist_on_server=prior_may_exist,
                previous_medium=anchor.medium,
                unrevoked_token_ids=unrevoked_ids,
                prior_bundle_release=anchor.bundle_release,
                prior_bundle_sha256=anchor.bundle_sha256,
                prior_ssh_host_key_fingerprints=None,
                last_completed_event=None,
            )

        last_completed_idx = completed_indices[-1]
        last_completed = st_events[last_completed_idx]
        tail_events = st_events[last_completed_idx + 1 :]
        is_retry = bool(tail_events and tail_events[-1].event == "started")

        unrevoked_ids = tuple(
            dict.fromkeys(
                tid
                for ev in (last_completed, *tail_events)
                for tid in (
                    *((ev.token_id,) if ev.token_id is not None else ()),
                    *ev.unrevoked_token_ids,
                )
            )
        )
        prior_may_exist = any(ev.token_may_exist_on_server for ev in (last_completed, *tail_events))
        claim_rec = claims.get(name, {})
        prior_serials = _prior_interrupted_medium_serials(tail_events, claim_rec)
        prior_serial = prior_serials[-1] if prior_serials else None

        _record_active_claim_unlocked(ledger_path, name, station_id=last_completed.station_id)
        return StationReservation(
            name=name,
            host=host,
            station_id=last_completed.station_id,
            is_retry=is_retry,
            prior_token_ids=unrevoked_ids,
            prior_medium_serial=prior_serial,
            prior_medium_serials=prior_serials,
            prior_token_may_exist_on_server=prior_may_exist,
            previous_medium=last_completed.medium,
            unrevoked_token_ids=unrevoked_ids,
            prior_bundle_release=last_completed.bundle_release,
            prior_bundle_sha256=last_completed.bundle_sha256,
            prior_ssh_host_key_fingerprints=last_completed.ssh_host_key_fingerprints,
            last_completed_event=last_completed.event,
        )


def record_replaced(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str,
    bundle_sha256: str,
    medium: MediumRecord,
    previous_medium: MediumRecord | None,
    way: ProvisionWay | None = None,
    board_serial_suffix: str | None = None,
    bootloader: BootloaderRecord | None = None,
    token_id: str | None = None,
    token_prefix: str | None = None,
    token_status: str | None = None,
    token_may_exist_on_server: bool = False,
    token_pending_reason: str | None = None,
    unrevoked_token_ids: Sequence[str] = (),
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
) -> LedgerEvent:
    """Durably append a ``replaced`` event with old and new media and clear active claim (R16)."""
    event = LedgerEvent(
        event="replaced",
        batch_id=batch_id,
        station_id=station_id,
        name=name,
        host=host,
        bundle_release=bundle_release,
        bundle_sha256=bundle_sha256,
        medium=medium,
        previous_medium=previous_medium,
        way=way,
        board_serial_suffix=board_serial_suffix,
        bootloader=bootloader,
        token_id=token_id,
        token_prefix=token_prefix,
        token_status=token_status,
        token_may_exist_on_server=token_may_exist_on_server,
        token_pending_reason=token_pending_reason,
        unrevoked_token_ids=tuple(dict.fromkeys(unrevoked_token_ids)),
        ssh_host_key_fingerprints=ssh_host_key_fingerprints,
        timestamp=utc_now_iso(),
    )
    append_event(ledger_path, event, redactor=redactor)
    return event


def assert_no_live_claims(
    ledger_path: Path,
    *,
    batch_id: str,
    station_names: Sequence[str],
) -> None:
    """Verify no live process holds an active claim on *station_names* without altering claims."""
    unique_names = tuple(dict.fromkeys(station_names))
    if not unique_names:
        return
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        for name in unique_names:
            active = claims.get(name)
            if _is_live_claim_entry(active):
                assert active is not None
                raise LedgerError(
                    f"station {name!r} has an active claim held by live process {active['pid']}"
                )


def reserve_stations_for_deliver(
    ledger_path: Path,
    *,
    batch_id: str,
    station_names: Sequence[str],
    station_ids: Mapping[str, str | None] | None = None,
) -> tuple[str, ...]:
    """Atomically claim *station_names* in ``.claims.json`` for ``deliver`` (R14)."""
    unique_names = tuple(dict.fromkeys(station_names))
    if not unique_names:
        return ()
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        for name in unique_names:
            active = claims.get(name)
            if _is_live_claim_entry(active):
                assert active is not None
                raise LedgerError(
                    f"station {name!r} has an active claim held by live process {active['pid']}"
                )
        pid = os.getpid()
        starttime = _proc_starttime(pid)
        for name in unique_names:
            prior_entry = claims.get(name)
            entry: dict[str, Any] = {"pid": pid, "starttime": starttime}
            sid = station_ids.get(name) if station_ids is not None else None
            if sid is not None:
                entry["station_id"] = sid
            elif prior_entry is not None and isinstance(prior_entry.get("station_id"), str):
                entry["station_id"] = prior_entry["station_id"]
            if prior_entry is not None:
                if "refused_started_timestamps" in prior_entry:
                    entry["refused_started_timestamps"] = list(
                        prior_entry["refused_started_timestamps"]
                    )
                if "refused_started_attempt_ids" in prior_entry:
                    entry["refused_started_attempt_ids"] = list(
                        prior_entry["refused_started_attempt_ids"]
                    )
            claims[name] = entry
        _write_active_claims_unlocked(ledger_path, claims)
    return unique_names


def release_stations_reservations(ledger_path: Path, station_names: Sequence[str]) -> None:
    """Release active claims held by the current process for *station_names* (R14)."""
    for name in dict.fromkeys(station_names):
        release_station_reservation(ledger_path, name)


def reserve_station_for_retire(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    station_name: str,
) -> StationReservation:
    """Atomically claim *station_name* in ``.claims.json`` for ``retire`` (R10, R14)."""
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        matched = [(n, h) for n, h in candidates if n == station_name]
        if not matched:
            raise LedgerError(f"station {station_name!r} is not listed in batch {batch_id!r}")
        name, host = matched[0]

        active = claims.get(name)
        if _is_live_claim_entry(active):
            assert active is not None
            raise LedgerError(
                f"station {name!r} has an active claim held by live process {active['pid']}"
            )

        st_events = [ev for ev in events if ev.name == name]
        if not st_events:
            raise LedgerError(
                f"station {name!r} has never been written in the ledger and cannot be retired"
            )
        last = st_events[-1]
        if last.host.lower() != host.lower():
            raise LedgerError(f"station {name!r} is recorded with host {last.host!r}, not {host!r}")
        last_completed = _last_completed_event(st_events)
        anchor = last_completed if last_completed is not None else last
        prior_token_ids = tuple(
            dict.fromkeys(ev.token_id for ev in st_events if ev.token_id is not None)
        )
        prior_may_exist = any(
            ev.token_may_exist_on_server or ev.token_status == "minted" or ev.token_id is not None
            for ev in st_events
        )
        _record_active_claim_unlocked(ledger_path, name, station_id=last.station_id)
        return StationReservation(
            name=name,
            host=host,
            station_id=last.station_id,
            is_retry=False,
            prior_token_ids=prior_token_ids,
            prior_token_may_exist_on_server=prior_may_exist,
            previous_medium=anchor.medium,
            prior_bundle_release=anchor.bundle_release,
            prior_bundle_sha256=anchor.bundle_sha256,
            prior_ssh_host_key_fingerprints=anchor.ssh_host_key_fingerprints,
            last_completed_event=last.event,
            last_token_status=anchor.token_status,
            last_token_id=anchor.token_id,
            last_token_prefix=anchor.token_prefix,
        )


def record_delivered(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str | None = None,
    bundle_sha256: str | None = None,
    medium: MediumRecord | None = None,
    token_id: str | None = None,
    token_prefix: str | None = None,
    token_status: str | None = "minted",
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    timestamp: str | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[LedgerEvent, bool]:
    """Durably append one ``delivered`` event if not already recorded (R6, R9).

    Returns ``(event, appended)`` where ``appended`` is ``False`` when the
    station already has a ``delivered`` line in the ledger (exactly one
    ``delivered`` line per delivery).
    """
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        station_events = [ev for ev in events if ev.station_id == station_id]
        if station_events and station_events[-1].event == "retired":
            raise LedgerError(f"station {name!r} is retired and cannot be marked delivered")
        for ev in station_events:
            if ev.event == "delivered":
                _release_active_claim_unlocked(ledger_path, name)
                return ev, False
        event = LedgerEvent(
            event="delivered",
            batch_id=batch_id,
            station_id=station_id,
            name=name,
            host=host,
            bundle_release=bundle_release,
            bundle_sha256=bundle_sha256,
            medium=medium,
            token_id=token_id,
            token_prefix=token_prefix,
            token_status=token_status,
            ssh_host_key_fingerprints=ssh_host_key_fingerprints,
            timestamp=timestamp or utc_now_iso(),
        )
        _append_event_unlocked(ledger_path, event, redactor=redactor)
        _release_active_claim_unlocked(ledger_path, name)
        return event, True


@dataclass(frozen=True)
class StationLabelRow:
    """Non-secret label fields for one written station (mass1 R6)."""

    name: str
    host: str
    group: str
    short_id: str
    written_at: str


def count_remaining_stations(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    in_flight_names: Collection[str] = (),
) -> tuple[int, list[str]]:
    """Return ``(count, station_names)`` still eligible for ``write`` / ``write-many``."""
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        live_claims = {cname for cname, centry in claims.items() if _is_live_claim_entry(centry)}
        live_claims.update(in_flight_names)

        events_by_name: dict[str, list[LedgerEvent]] = {}
        host_owner: dict[str, str] = {}
        for ev in events:
            events_by_name.setdefault(ev.name, []).append(ev)
            host_owner[ev.host.lower()] = ev.name

        remaining: list[str] = []
        for name, host in candidates:
            if name in live_claims:
                continue
            st_events = events_by_name.get(name, [])
            if st_events:
                last = st_events[-1]
                if (
                    last.event == "started"
                    and _last_completed_event(st_events) is None
                    and last.host.lower() == host.lower()
                ):
                    remaining.append(name)
            elif host.lower() not in host_owner:
                remaining.append(name)
        return len(remaining), remaining


def list_externally_held_stations(
    ledger_path: Path,
    *,
    batch_id: str,
    candidates: Sequence[tuple[str, str]],
    in_flight_names: Collection[str] = (),
) -> list[str]:
    """Return unfinished station names currently claimed by another live process."""
    my_pid = os.getpid()
    in_flight = set(in_flight_names)
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.batch_id != batch_id:
                raise LedgerError(
                    f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
                )
        claims = _read_active_claims_unlocked(ledger_path)
        external_claims = {
            cname
            for cname, centry in claims.items()
            if _is_live_claim_entry(centry)
            and cname not in in_flight
            and centry.get("pid") != my_pid
        }
        if not external_claims:
            return []

        events_by_name: dict[str, list[LedgerEvent]] = {}
        for ev in events:
            events_by_name.setdefault(ev.name, []).append(ev)

        held: list[str] = []
        for name, _host in candidates:
            if name not in external_claims:
                continue
            st_events = events_by_name.get(name, [])
            if st_events and (
                st_events[-1].event == "retired" or _last_completed_event(st_events) is not None
            ):
                continue
            held.append(name)
        return held


def collect_written_station_labels(
    ledger_path: Path,
    *,
    batch_id: str,
    group: str,
    batch_stations: Sequence[tuple[str, str]],
) -> list[StationLabelRow]:
    """Collect label rows for all written (non-retired) stations in batch order (R6)."""
    events = read_ledger(ledger_path)
    for ev in events:
        if ev.batch_id != batch_id:
            raise LedgerError(
                f"ledger {ledger_path.name} belongs to batch {ev.batch_id!r}, not {batch_id!r}"
            )
    events_by_name: dict[str, list[LedgerEvent]] = {}
    for ev in events:
        events_by_name.setdefault(ev.name, []).append(ev)

    rows: list[StationLabelRow] = []
    for name, _host in batch_stations:
        st_events = events_by_name.get(name, [])
        if not st_events:
            continue
        if st_events[-1].event == "retired":
            continue
        last_completed = _last_completed_event(st_events)
        if last_completed is None:
            continue
        written_ts: str | None = None
        for ev in reversed(st_events):
            if ev.event in {"written", "replaced"}:
                written_ts = ev.timestamp
                break
        if written_ts is None:
            written_ts = last_completed.timestamp
        rows.append(
            StationLabelRow(
                name=name,
                host=last_completed.host,
                group=group,
                short_id=last_completed.station_id[-6:],
                written_at=written_ts,
            )
        )
    return rows


def record_retired(
    ledger_path: Path,
    *,
    batch_id: str,
    station_id: str,
    name: str,
    host: str,
    bundle_release: str | None = None,
    bundle_sha256: str | None = None,
    medium: MediumRecord | None = None,
    ssh_host_key_fingerprints: Mapping[str, str] | None = None,
    timestamp: str | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[LedgerEvent, bool]:
    """Durably append one ``retired`` event if not already recorded (R11, R12)."""
    with _exclusive_ledger_lock(ledger_path):
        events = _read_ledger_unlocked(ledger_path)
        for ev in events:
            if ev.station_id == station_id and ev.event == "retired":
                _clear_active_claim_unlocked(ledger_path, name)
                return ev, False
        event = LedgerEvent(
            event="retired",
            batch_id=batch_id,
            station_id=station_id,
            name=name,
            host=host,
            bundle_release=bundle_release,
            bundle_sha256=bundle_sha256,
            medium=medium,
            token_id=None,
            token_prefix=None,
            token_status="revoked",
            ssh_host_key_fingerprints=ssh_host_key_fingerprints,
            timestamp=timestamp or utc_now_iso(),
        )
        _append_event_unlocked(ledger_path, event, redactor=redactor)
        _clear_active_claim_unlocked(ledger_path, name)
        return event, True
