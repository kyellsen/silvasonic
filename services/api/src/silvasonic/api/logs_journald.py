"""Live log streaming backed by ``systemd-journald`` (ADR-0042 §2.5, §2.10, S7-1).

Spawns ``journalctl --output=json --follow`` restricted strictly to the 9
allowlisted Silvasonic systemd units, using stdlib
:func:`asyncio.create_subprocess_exec` with a fixed argument vector and a minimal
environment (never a shell).

Every parsed entry is attributed strictly by journald's own ``_SYSTEMD_UNIT``
field (or, for PID 1 systemd manager messages where journald sets both
``_SYSTEMD_UNIT=init.scope`` and ``_PID=1``, by the allowlisted ``UNIT``
named in the manager entry) — never by untrusted fields or JSON keys inside
``MESSAGE``.  Entries are normalised to the existing OpenAPI ``LogLine`` shape
and sanitised through the shared ``clean_text()``, ``logged_fields()`` /
``clean_value()``, ``_SECRETS``, and ``MAX_PAYLOAD_BYTES`` guards in
:mod:`silvasonic.api.logs`.

Reconnects resume from the last recorded journal ``__CURSOR`` via
``--after-cursor=<cursor>`` (falling back to ``-n 0`` only when the buffer is
non-empty and no cursor is known yet) and deduplicate replayed cursors so
neither the ring buffer nor live SSE streams emit an entry twice.  Availability
is advertised only once either a trusted journal entry arrives or a
non-following history probe exits cleanly without a journal-permission hint on
stderr.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn, TypeGuard

import structlog
from silvasonic.api.logs import (
    _CONSOLE_PREFIX,
    DEFAULT_CAPACITY,
    DEFAULT_HEARTBEAT_S,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_STREAMS,
    MAX_FIELD_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_NAME_CHARS,
    MAX_PAYLOAD_BYTES,
    RETRY_DELAYS_S,
    STREAM_QUEUE_LINES,
    LogEntry,
    LogHub,
    _time_of,
    clean_text,
    component_id_of,
    contract_level,
    logged_fields,
)
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.recorder import INSTANCE_ID_PATTERN

logger = structlog.get_logger()

#: Default ``journalctl`` executable name when ``SILVASONIC_JOURNALCTL_BIN`` is unset.
DEFAULT_JOURNALCTL_BIN = "journalctl"

#: Seconds to wait for the first entry or an immediate exit before probing history access.
DEFAULT_STARTUP_GRACE_S = 0.2

#: Seconds to wait for the non-following journal access probe before treating it as failed.
DEFAULT_PROBE_TIMEOUT_S = 2.0

#: Minimum subprocess lifetime (seconds) before reconnect backoff resets to attempt 0.
DEFAULT_STABLE_UPTIME_S = 5.0

#: Seconds to wait for ``journalctl`` after SIGTERM before sending SIGKILL.
DEFAULT_STOP_TIMEOUT_S = 2.0

#: Maximum bytes kept from ``journalctl`` stderr for unavailability diagnostics.
_STDERR_TAIL_BYTES = 512

#: Maximum bytes buffered for one incomplete stderr line while scanning for hints.
_STDERR_LINE_LIMIT_BYTES = 4096

#: Maximum accepted length of a journald ``__CURSOR`` token.
_MAX_CURSOR_CHARS = 1024

#: Minimum deduplication window of seen journal cursors.
_MIN_SEEN_CURSORS = 4096

#: Chunk size (bytes) for bounded reads from ``journalctl`` stdout.
_READ_CHUNK_BYTES = 16 * 1024

#: Substrings (case-insensitive) in ``journalctl`` stderr indicating missing journal access.
_PERMISSION_HINT_MARKERS: tuple[str, ...] = (
    "not seeing messages from other users",
    "insufficient permissions",
    "permission denied",
    "access denied",
    "systemd-journal",
)

#: Minimal fixed environment passed to ``journalctl`` — never inherits host secrets.
CHILD_ENV: Mapping[str, str] = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C.UTF-8",
}

#: Allowlisted singleton Silvasonic systemd units mapped to their service name.
_STATIC_UNIT_TO_SERVICE: Mapping[str, str] = {
    "silvasonic-controller.service": "controller",
    "silvasonic-processor.service": "processor",
    "silvasonic-api.service": "api",
    "silvasonic-birdnet.service": "birdnet",
    "silvasonic-bats.service": "bats",
    "silvasonic-fleet-agent.service": "fleet-agent",
    "silvasonic-network-helper.service": "network-helper",
    "silvasonic-database-migrate.service": "database-migrate",
}

#: Prefix and suffix of templated native Recorder systemd units.
_RECORDER_UNIT_PREFIX = "silvasonic-recorder@"
_UNIT_SUFFIX = ".service"

#: Pattern matching templated native Recorder units in ``journalctl -u``.
ALLOWED_RECORDER_UNIT_PATTERN = f"{_RECORDER_UNIT_PREFIX}*{_UNIT_SUFFIX}"

#: Complete allowlist of ``-u`` unit filters passed to ``journalctl`` (9 entries).
ALLOWED_UNIT_ARGS: tuple[str, ...] = (
    *_STATIC_UNIT_TO_SERVICE.keys(),
    ALLOWED_RECORDER_UNIT_PATTERN,
)

#: Compiled regex for valid native Recorder instance IDs.
_INSTANCE_ID_RE = re.compile(INSTANCE_ID_PATTERN)

#: Syslog ``PRIORITY`` (RFC 5424 / systemd-journald) to contract ``LogLevel``.
SYSLOG_PRIORITY_TO_LEVEL: Mapping[int, v1.LogLevel] = {
    0: "critical",  # emerg
    1: "critical",  # alert
    2: "critical",  # crit
    3: "error",  # err
    4: "warning",  # warning
    5: "info",  # notice
    6: "info",  # info
    7: "debug",  # debug
}

#: Keys of a structured JSON ``MESSAGE`` handled directly rather than copied into ``fields``.
_JSON_HEADER_KEYS = frozenset(
    {
        "event",
        "level",
        "timestamp",
        "service",
        "instance_id",
        "logger",
        "exc_info",
        "stack_info",
    }
)


@dataclass(frozen=True, slots=True)
class _ParsedJournalRecord:
    """Result of parsing one raw ``journalctl --output=json`` line."""

    line: v1.LogLine | None
    cursor: str | None
    trusted_origin: bool


def validate_journalctl_bin(value: str) -> str:
    """Validate ``SILVASONIC_JOURNALCTL_BIN`` as an absolute path or bare executable name.

    Rejects relative paths (``./journalctl``, ``../...``, ``dir/bin``), whitespace,
    and NUL characters so executable resolution never depends on the working
    directory or shell splitting.  Error messages never echo *value*.

    Raises:
        ValueError: If *value* is not a valid absolute path or bare name.
    """
    cleaned = value.strip()
    if not cleaned:
        msg = "SILVASONIC_JOURNALCTL_BIN must not be empty."
        raise ValueError(msg)
    if "\x00" in cleaned or any(ch.isspace() for ch in cleaned):
        msg = (
            "SILVASONIC_JOURNALCTL_BIN must be a single executable path or bare name "
            "without whitespace or NUL bytes."
        )
        raise ValueError(msg)
    if cleaned in (".", ".."):
        msg = "SILVASONIC_JOURNALCTL_BIN must be an absolute path or bare executable name."
        raise ValueError(msg)
    if not os.path.isabs(cleaned) and "/" in cleaned:
        msg = (
            "SILVASONIC_JOURNALCTL_BIN must be an absolute path or a bare executable name, "
            "not a relative path."
        )
        raise ValueError(msg)
    return cleaned


def journalctl_args(lines: int, *, after_cursor: str | None = None) -> tuple[str, ...]:
    """Build the fixed ``journalctl`` argument vector restricted to Silvasonic units.

    When *after_cursor* is given, passes ``--after-cursor=<cursor>`` without
    ``-n`` so ``journalctl`` resumes strictly after the last processed entry.
    """
    args: list[str] = ["--output=json", "--follow"]
    if after_cursor is not None:
        args.append(f"--after-cursor={after_cursor}")
    else:
        args.extend(("-n", str(lines)))
    args.append("--no-pager")
    for unit in ALLOWED_UNIT_ARGS:
        args.extend(("-u", unit))
    return tuple(args)


def journalctl_probe_args() -> tuple[str, ...]:
    """Build a non-following ``journalctl`` argument vector to probe journal read access."""
    args: list[str] = ["--output=json", "-n", "1", "--no-pager"]
    for unit in ALLOWED_UNIT_ARGS:
        args.extend(("-u", unit))
    return tuple(args)


def map_unit(unit: str) -> tuple[str, str] | None:
    """Map an allowlisted systemd unit name to ``(service, instance_id)``.

    Returns ``None`` for any non-Silvasonic or malformed unit name.
    """
    static_service = _STATIC_UNIT_TO_SERVICE.get(unit)
    if static_service is not None:
        return static_service, static_service
    if unit.startswith(_RECORDER_UNIT_PREFIX) and unit.endswith(_UNIT_SUFFIX):
        instance_id = unit[len(_RECORDER_UNIT_PREFIX) : -len(_UNIT_SUFFIX)]
        if _INSTANCE_ID_RE.fullmatch(instance_id):
            return "recorder", instance_id
    return None


def _resolve_origin(entry: Mapping[str, Any]) -> tuple[str, str] | None:
    """Resolve ``(service, instance_id)`` strictly from journald-trusted origin fields.

    1. If journald's ``_SYSTEMD_UNIT`` is itself an allowlisted Silvasonic unit,
       that unit always wins (ignoring any ``UNIT`` or ``USER_UNIT`` field a
       process may have attached).
    2. Otherwise, if journald set both ``_SYSTEMD_UNIT="init.scope"`` and
       ``_PID="1"`` (the system systemd manager, unforgeable by unprivileged
       services) and ``UNIT`` names an allowlisted Silvasonic unit, attribute
       the manager lifecycle message ("Started ...", "Main process exited") to
       that unit.
    3. Everything else is rejected.
    """
    raw_unit = entry.get("_SYSTEMD_UNIT")
    if not isinstance(raw_unit, str):
        return None
    mapped = map_unit(raw_unit)
    if mapped is not None:
        return mapped
    if raw_unit == "init.scope" and entry.get("_PID") == "1":
        target_unit = entry.get("UNIT")
        if isinstance(target_unit, str):
            return map_unit(target_unit)
    return None


def _extract_cursor(entry: Mapping[str, Any]) -> str | None:
    """Extract a safe printable-ASCII journald ``__CURSOR`` string, or ``None``."""
    raw = entry.get("__CURSOR")
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_CURSOR_CHARS:
        return None
    if not all(0x21 <= ord(ch) <= 0x7E for ch in raw):
        return None
    return raw


def _extract_permission_hint(text: str) -> str | None:
    """Return the first bounded stderr line indicating missing journal access, if any."""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if any(marker in lowered for marker in _PERMISSION_HINT_MARKERS):
            return clean_text(stripped, 200)[0]
    return None


def _is_byte_array(value: object) -> TypeGuard[list[int]]:
    """Whether *value* is a non-empty JSON array of byte values (0..255)."""
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(
            isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= 255
            for item in value
        )
    )


def _decode_journal_message(raw: object) -> str | None:
    """Decode journald's ``MESSAGE`` field: string, byte array, or repeated-field array.

    Returns ``None`` for ``null`` (omitted oversized field) or unusable types.
    """
    if isinstance(raw, str):
        return raw
    if _is_byte_array(raw):
        return bytes(raw).decode("utf-8", errors="replace")
    if isinstance(raw, list):
        if not raw:
            return None
        parts: list[str] = []
        for item in raw:
            if item is None:
                continue
            if isinstance(item, str):
                parts.append(item)
            elif _is_byte_array(item):
                parts.append(bytes(item).decode("utf-8", errors="replace"))
            else:
                return None
        return "\n".join(parts) if parts else None
    return None


def _decode_scalar_field(raw: object) -> str | None:
    """Decode an auxiliary journald field (``PRIORITY``, ``__REALTIME_TIMESTAMP``)."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    if _is_byte_array(raw):
        return bytes(raw).decode("utf-8", errors="replace")
    if isinstance(raw, list):
        for item in raw:
            if item is None:
                continue
            if isinstance(item, str):
                return item
            if isinstance(item, int) and not isinstance(item, bool):
                return str(item)
            if _is_byte_array(item):
                return bytes(item).decode("utf-8", errors="replace")
    return None


def _syslog_level(raw_priority: object) -> v1.LogLevel:
    """Map syslog ``PRIORITY`` (0..7) to the contract's ``LogLevel``; default ``info``."""
    text = _decode_scalar_field(raw_priority)
    if text is None:
        return "info"
    try:
        priority = int(text.strip())
    except ValueError:
        return "info"
    return SYSLOG_PRIORITY_TO_LEVEL.get(priority, "info")


def _realtime_timestamp(entry: Mapping[str, Any], received: datetime) -> datetime:
    """Parse journald's ``__REALTIME_TIMESTAMP`` (microseconds since epoch) as UTC."""
    text = _decode_scalar_field(entry.get("__REALTIME_TIMESTAMP"))
    if text is None:
        return received
    try:
        micros = int(text.strip())
    except ValueError:
        return received
    if micros < 0:
        return received
    try:
        return datetime.fromtimestamp(micros / 1_000_000, tz=UTC)
    except ValueError, OverflowError, OSError:
        return received


def _parse_journal_record(data: str | bytes, received: datetime) -> _ParsedJournalRecord:
    """Parse one ``journalctl --output=json`` line along with its ``__CURSOR``."""
    if len(data) > MAX_PAYLOAD_BYTES:
        return _ParsedJournalRecord(None, None, False)
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    try:
        entry = json.loads(text)
    except ValueError, TypeError, RecursionError:
        return _ParsedJournalRecord(None, None, False)
    if not isinstance(entry, dict):
        return _ParsedJournalRecord(None, None, False)

    cursor = _extract_cursor(entry)
    mapped = _resolve_origin(entry)
    if mapped is None:
        return _ParsedJournalRecord(None, cursor, False)

    if "MESSAGE" not in entry:
        return _ParsedJournalRecord(None, cursor, True)
    raw_message = _decode_journal_message(entry["MESSAGE"])
    if raw_message is None:
        return _ParsedJournalRecord(None, cursor, True)

    service, _ = clean_text(mapped[0], MAX_NAME_CHARS)
    instance_id, _ = clean_text(mapped[1], MAX_NAME_CHARS)
    component_id = component_id_of(service, instance_id)
    priority_level = _syslog_level(entry.get("PRIORITY"))
    journal_time = _realtime_timestamp(entry, received)

    parsed: object = None
    try:
        parsed = json.loads(raw_message)
    except ValueError, TypeError, RecursionError:
        parsed = None

    if isinstance(parsed, dict):
        line = _from_structured_json(
            parsed,
            raw_message=raw_message,
            service=service,
            instance_id=instance_id,
            component_id=component_id,
            priority_level=priority_level,
            journal_time=journal_time,
        )
    else:
        line = _from_raw_message(
            raw_message,
            service=service,
            instance_id=instance_id,
            component_id=component_id,
            priority_level=priority_level,
            journal_time=journal_time,
        )
    return _ParsedJournalRecord(line, cursor, True)


def parse_journal_entry(data: str | bytes, received: datetime) -> v1.LogLine | None:
    """Parse one ``journalctl --output=json`` line into a sanitised ``LogLine``.

    Returns ``None`` if the line exceeds :data:`MAX_PAYLOAD_BYTES`, is malformed
    JSON, lacks a trusted allowlisted origin, or carries a ``null`` / unusable
    ``MESSAGE``.
    """
    return _parse_journal_record(data, received).line


def _from_structured_json(
    parsed: dict[str, Any],
    *,
    raw_message: str,
    service: str,
    instance_id: str,
    component_id: str,
    priority_level: v1.LogLevel,
    journal_time: datetime,
) -> v1.LogLine:
    """Build a ``LogLine`` from a structlog or Rust JSON object in ``MESSAGE``."""
    message_key = "event" if "event" in parsed else "message"
    raw_msg_value = parsed.get(message_key, raw_message)

    remaining = {
        key: value
        for key, value in parsed.items()
        if key not in _JSON_HEADER_KEYS and key != message_key
    }
    fields: dict[str, Any] = logged_fields(remaining)
    fields.update(service=service, instance_id=instance_id)

    level: v1.LogLevel
    if "level" in parsed:
        raw_level = parsed["level"]
        if isinstance(raw_level, str):
            level = contract_level(raw_level) or priority_level
        else:
            level = priority_level
            fields["level"] = clean_text(raw_level, MAX_FIELD_CHARS)[0]
    else:
        level = priority_level

    message, cut = clean_text(raw_msg_value, MAX_MESSAGE_CHARS)
    if cut:
        fields["truncated"] = True

    for key in ("logger", "exc_info", "stack_info"):
        value = parsed.get(key)
        if value is not None and value is not False:
            fields[key] = clean_text(value, MAX_FIELD_CHARS)[0]

    return v1.LogLine(
        time=_time_of(parsed.get("timestamp"), journal_time),
        component_id=component_id,
        level=level,
        message=message.rstrip(),
        fields=fields,
    )


def _from_raw_message(
    raw_message: str,
    *,
    service: str,
    instance_id: str,
    component_id: str,
    priority_level: v1.LogLevel,
    journal_time: datetime,
) -> v1.LogLine:
    """Build a ``LogLine`` from a non-JSON ``MESSAGE`` using console prefix or syslog priority."""
    fields: dict[str, Any] = {"service": service, "instance_id": instance_id, "raw": True}
    level = priority_level
    text = raw_message
    if (prefix := _CONSOLE_PREFIX.match(text)) is not None:
        parsed_level = contract_level(prefix["level"])
        if parsed_level is not None:
            level = parsed_level
            text = text[prefix.end() :]
    message, cut = clean_text(text, MAX_MESSAGE_CHARS)
    if cut:
        fields["truncated"] = True
    return v1.LogLine(
        time=journal_time,
        component_id=component_id,
        level=level,
        message=message.rstrip(),
        fields=fields,
    )


class _BoundedLineReader:
    r"""Read newline-delimited lines from an ``asyncio.StreamReader`` with bounded memory.

    Unlike :meth:`asyncio.StreamReader.readline`, a line larger than ``max_bytes``
    never raises ``LimitOverrunError`` or buffers unbounded bytes: excess bytes
    are discarded until the terminating ``\n`` and reported as ``oversized=True``
    so the caller counts it in ``rejected`` and keeps reading subsequent lines.
    """

    def __init__(self, stream: asyncio.StreamReader, *, max_bytes: int = MAX_PAYLOAD_BYTES) -> None:
        """Prepare a reader capped at *max_bytes* per line."""
        self._stream = stream
        self._max_bytes = max_bytes
        self._buf = bytearray()
        self._discarding = False
        self._discarded_bytes = 0

    async def read_line(self) -> tuple[bytes, int, bool] | None:
        """Return ``(line_bytes, raw_size, oversized)``, or ``None`` on EOF."""
        while True:
            newline = self._buf.find(b"\n")
            if newline != -1:
                segment = bytes(self._buf[:newline]).removesuffix(b"\r")
                del self._buf[: newline + 1]
                if self._discarding:
                    total = self._discarded_bytes + len(segment)
                    self._discarding = False
                    self._discarded_bytes = 0
                    return b"", total, True
                if len(segment) > self._max_bytes:
                    return b"", len(segment), True
                return segment, len(segment), False

            if not self._discarding and len(self._buf) > self._max_bytes:
                self._discarding = True
                self._discarded_bytes = len(self._buf)
                self._buf.clear()
            elif self._discarding and self._buf:
                self._discarded_bytes += len(self._buf)
                self._buf.clear()

            chunk = await self._stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                if self._discarding:
                    total = self._discarded_bytes
                    self._discarding = False
                    self._discarded_bytes = 0
                    return b"", total, True
                if self._buf:
                    segment = bytes(self._buf).removesuffix(b"\r")
                    self._buf.clear()
                    if len(segment) > self._max_bytes:
                        return b"", len(segment), True
                    return segment, len(segment), False
                return None
            self._buf.extend(chunk)


class _StderrWatcher:
    """Drain ``journalctl`` stderr continuously, keeping a bounded tail and detecting hints."""

    def __init__(self, stream: asyncio.StreamReader) -> None:
        """Watch *stream* for permission notices while keeping at most ``_STDERR_TAIL_BYTES``."""
        self._stream = stream
        self._tail = bytearray()
        self._line_buf = bytearray()
        self.permission_hint: str | None = None
        self.hint_event = asyncio.Event()

    @property
    def tail(self) -> bytes:
        """Bounded tail of stderr bytes observed so far."""
        return bytes(self._tail)

    def _inspect_line(self, raw_line: bytes) -> None:
        if self.permission_hint is not None or not raw_line:
            return
        hint = _extract_permission_hint(raw_line.decode("utf-8", errors="replace"))
        if hint is not None:
            self.permission_hint = hint
            self.hint_event.set()

    async def drain(self) -> bytes:
        """Drain child stderr until EOF so its pipe never blocks."""
        while True:
            chunk = await self._stream.read(4096)
            if not chunk:
                if self._line_buf:
                    self._inspect_line(bytes(self._line_buf))
                    self._line_buf.clear()
                return bytes(self._tail)

            self._tail.extend(chunk)
            if len(self._tail) > _STDERR_TAIL_BYTES:
                del self._tail[: len(self._tail) - _STDERR_TAIL_BYTES]

            self._line_buf.extend(chunk)
            while True:
                newline = self._line_buf.find(b"\n")
                if newline == -1:
                    break
                line = bytes(self._line_buf[:newline])
                del self._line_buf[: newline + 1]
                self._inspect_line(line)
            if len(self._line_buf) > _STDERR_LINE_LIMIT_BYTES:
                self._inspect_line(bytes(self._line_buf))
                self._line_buf.clear()


async def _collect_stderr(task: asyncio.Task[bytes]) -> bytes:
    """Await a finished or finishing stderr drain task with a short bound."""
    try:
        return await asyncio.wait_for(task, timeout=0.5)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        return b""
    except Exception:
        return b""


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel and await *task* if still pending, suppressing cancellation/errors."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def _terminate_process(proc: asyncio.subprocess.Process, *, timeout_s: float) -> None:
    """Terminate and always reap *proc* so no zombie child remains, even on cancellation."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    cancelled = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        while proc.returncode is None:
            try:
                await proc.wait()
            except asyncio.CancelledError:
                cancelled = True
    except asyncio.CancelledError:
        cancelled = True
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        while proc.returncode is None:
            with contextlib.suppress(asyncio.CancelledError):
                await proc.wait()
    if cancelled:
        raise asyncio.CancelledError


def _exit_message(returncode: int, stderr_tail: bytes) -> str:
    """Format a safe, bounded error message when ``journalctl`` exits unexpectedly."""
    detail = clean_text(stderr_tail.decode("utf-8", errors="replace").strip(), 200)[0]
    if detail:
        return f"journalctl exited with status {returncode}: {detail}"
    return f"journalctl exited with status {returncode}"


def _permission_error(hint: str) -> PermissionError:
    """Build a :class:`PermissionError` carrying the bounded journalctl permission hint."""
    return PermissionError(f"journalctl cannot read system journal: {hint}")


class JournaldLogHub(LogHub):
    """``LogHub`` backend streaming Silvasonic unit logs from ``systemd-journald``.

    Inherits ring-buffer sizing (line and byte caps), SSE stream fan-out,
    concurrent-stream limiting (``429``), heartbeat comments, and shutdown stream
    ending from :class:`~silvasonic.api.logs.LogHub`, replacing the Redis Pub/Sub
    source with a supervised ``journalctl --output=json --follow`` child process.
    """

    def __init__(
        self,
        *,
        journalctl_bin: str = DEFAULT_JOURNALCTL_BIN,
        capacity: int = DEFAULT_CAPACITY,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_streams: int = DEFAULT_MAX_STREAMS,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        queue_lines: int = STREAM_QUEUE_LINES,
        retry_delays_s: Iterable[float] = RETRY_DELAYS_S,
        startup_grace_s: float = DEFAULT_STARTUP_GRACE_S,
        probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        stable_uptime_s: float = DEFAULT_STABLE_UPTIME_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Prepare the journald hub; nothing spawns before :meth:`start`."""
        self._journalctl_bin = validate_journalctl_bin(journalctl_bin)
        self._capacity = capacity
        self._startup_grace_s = startup_grace_s
        self._probe_timeout_s = probe_timeout_s
        self._stable_uptime_s = stable_uptime_s
        self._stop_timeout_s = stop_timeout_s
        self._resolved_bin: str | None = None
        self._last_cursor: str | None = None
        self._seen_cursors: OrderedDict[str, None] = OrderedDict()
        self._max_seen_cursors = max(capacity * 4, _MIN_SEEN_CURSORS)
        super().__init__(
            "",
            capacity=capacity,
            max_bytes=max_bytes,
            max_streams=max_streams,
            heartbeat_s=heartbeat_s,
            queue_lines=queue_lines,
            retry_delays_s=retry_delays_s,
            clock=clock,
            monotonic=monotonic,
        )

    @property
    def available(self) -> bool:
        """Whether ``journalctl`` has proven journal access and is not closing."""
        return self._available is True and not self._closing

    def _spawn_args(self) -> tuple[str, ...]:
        """Choose startup or resume flags without replaying buffered history."""
        if self._last_cursor is not None:
            return journalctl_args(self._capacity, after_cursor=self._last_cursor)
        if self._lines:
            return journalctl_args(0)
        return journalctl_args(self._capacity)

    def _remember_cursor(self, cursor: str) -> None:
        """Record an unseen journal cursor and advance the resume watermark."""
        self._seen_cursors[cursor] = None
        while len(self._seen_cursors) > self._max_seen_cursors:
            self._seen_cursors.popitem(last=False)
        self._last_cursor = cursor

    def _resolve_once(self) -> str | None:
        """Resolve an absolute path as-is, or a bare executable name once via ``PATH``."""
        if os.path.isabs(self._journalctl_bin):
            return self._journalctl_bin
        return shutil.which(self._journalctl_bin)

    def _executable(self) -> str:
        """Return the once-resolved executable path, or raise :class:`FileNotFoundError`."""
        if self._resolved_bin is None:
            self._resolved_bin = self._resolve_once()
        if self._resolved_bin is None:
            msg = f"journalctl executable not found on PATH: {self._journalctl_bin!r}"
            raise FileNotFoundError(msg)
        return self._resolved_bin

    async def start(self) -> None:
        """Resolve the executable once and start the follower and heartbeat tasks."""
        if not self._tasks:
            self._resolved_bin = self._resolve_once()
        await super().start()

    async def stop(self) -> None:
        """End open streams, cancel tasks, terminate and reap ``journalctl``."""
        await super().stop()
        self._resolved_bin = None

    def _ingest(self, data: str | bytes) -> tuple[LogEntry | None, bool]:
        """Parse and deduplicate one journald line.

        Returns ``(entry, proved_access)`` where *proved_access* is ``True``
        when the entry came from a trusted allowlisted origin (either newly
        accepted or skipped as a previously seen cursor replay).
        """
        record = _parse_journal_record(data, self._clock())
        if record.cursor is not None and record.cursor in self._seen_cursors:
            # Duplicate replay (e.g. an older journalctl ignoring --after-cursor):
            # skip silently without buffering, emitting, rejecting, or rolling back.
            self._seen_cursors.move_to_end(record.cursor)
            return None, record.trusted_origin and record.line is not None

        if record.cursor is not None:
            self._remember_cursor(record.cursor)

        if record.line is None:
            self._reject(len(data))
            return None, False

        return self._record_line(record.line, len(data)), True

    def accept(self, data: str | bytes) -> LogEntry | None:
        """Parse one journald JSON line, keep it in the ring buffer, and fan out."""
        entry, _ = self._ingest(data)
        return entry

    def _handle_read_item(self, line_bytes: bytes, raw_size: int, oversized: bool) -> bool:
        """Ingest one line returned by :class:`_BoundedLineReader`; never raise."""
        if oversized:
            self._reject(raw_size)
            return False
        try:
            _, proved_access = self._ingest(line_bytes)
            return proved_access
        except Exception as exc:
            self._reject(raw_size, exc)
            return False

    def _set_available(self, available: bool, error: Exception | None = None) -> None:
        """Transition availability once per state change and end streams on outage."""
        if available and self._available is not True:
            logger.info("api.log_source_available", source="journald")
        elif not available and self._available is not False:
            logger.warning(
                "api.log_source_unavailable",
                source="journald",
                error=str(error),
            )
        if not available:
            self.end_streams(closing=False)
        self._available = available
        (self._up if available else self._down).set()
        (self._down if available else self._up).clear()

    async def _probe_history_access(self, executable: str) -> None:
        """Run a short non-following ``journalctl`` probe to prove journal readability."""
        probe: asyncio.subprocess.Process | None = None
        probe_stderr_task: asyncio.Task[bytes] | None = None
        try:
            probe = await asyncio.create_subprocess_exec(
                executable,
                *journalctl_probe_args(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=dict(CHILD_ENV),
            )
            assert probe.stderr is not None
            watcher = _StderrWatcher(probe.stderr)
            probe_stderr_task = asyncio.create_task(
                watcher.drain(), name="log-hub-journald-probe-stderr"
            )
            try:
                code = await asyncio.wait_for(probe.wait(), timeout=self._probe_timeout_s)
            except TimeoutError as exc:
                msg = "journalctl history probe timed out"
                raise RuntimeError(msg) from exc
            err_tail = await _collect_stderr(probe_stderr_task)
            probe_stderr_task = None
            if watcher.permission_hint is not None:
                raise _permission_error(watcher.permission_hint)
            if code != 0:
                raise RuntimeError(_exit_message(code, err_tail))
        finally:
            if probe is not None:
                await _terminate_process(probe, timeout_s=self._stop_timeout_s)
            await _cancel_task(probe_stderr_task)

    async def _raise_child_exit(
        self,
        proc: asyncio.subprocess.Process,
        stderr_watcher: _StderrWatcher,
        stderr_task: asyncio.Task[bytes],
    ) -> NoReturn:
        """Collect exit status and stderr after EOF and raise a descriptive error."""
        code = await proc.wait()
        err_tail = await _collect_stderr(stderr_task)
        if stderr_watcher.permission_hint is not None:
            raise _permission_error(stderr_watcher.permission_hint)
        raise RuntimeError(_exit_message(code, err_tail))

    async def run(self) -> None:
        """Spawn and follow ``journalctl`` until :meth:`stop`; reconnect with bounded backoff."""
        attempt = 0
        while not self._stopping.is_set():
            proc: asyncio.subprocess.Process | None = None
            stderr_task: asyncio.Task[bytes] | None = None
            hint_task: asyncio.Task[bool] | None = None
            read_task: asyncio.Task[tuple[bytes, int, bool] | None] | None = None
            probe_task: asyncio.Task[None] | None = None
            started_at = self._monotonic()
            failure: Exception | None = None
            try:
                executable = self._executable()
                proc = await asyncio.create_subprocess_exec(
                    executable,
                    *self._spawn_args(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=dict(CHILD_ENV),
                )
                assert proc.stdout is not None
                assert proc.stderr is not None
                stderr_watcher = _StderrWatcher(proc.stderr)
                stderr_task = asyncio.create_task(
                    stderr_watcher.drain(), name="log-hub-journald-stderr"
                )
                hint_task = asyncio.create_task(
                    stderr_watcher.hint_event.wait(), name="log-hub-journald-hint"
                )
                reader = _BoundedLineReader(proc.stdout, max_bytes=MAX_PAYLOAD_BYTES)
                read_task = asyncio.create_task(reader.read_line())

                # Availability gate: wait briefly for a first trusted entry, a permission
                # hint, or an immediate exit; if still silent, prove history access via a
                # non-following journalctl call before advertising availability (C1).
                proved_ready = False
                if self._startup_grace_s > 0:
                    done, _ = await asyncio.wait(
                        {read_task, hint_task},
                        timeout=self._startup_grace_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if hint_task in done or stderr_watcher.permission_hint is not None:
                        raise _permission_error(stderr_watcher.permission_hint or "access denied")
                    if read_task in done:
                        first_item = read_task.result()
                        read_task = None
                        if first_item is None:
                            await self._raise_child_exit(proc, stderr_watcher, stderr_task)
                        proved_ready = self._handle_read_item(*first_item)
                        await asyncio.sleep(0)
                        if stderr_watcher.permission_hint is not None:
                            raise _permission_error(stderr_watcher.permission_hint)

                if not proved_ready and not self._stopping.is_set():
                    probe_task = asyncio.create_task(
                        self._probe_history_access(executable),
                        name="log-hub-journald-probe",
                    )
                    while not self._stopping.is_set() and not proved_ready:
                        if read_task is None:
                            read_task = asyncio.create_task(reader.read_line())
                        wait_set: set[asyncio.Task[Any]] = {read_task, hint_task, probe_task}
                        done, _ = await asyncio.wait(
                            wait_set,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if hint_task in done or stderr_watcher.permission_hint is not None:
                            raise _permission_error(
                                stderr_watcher.permission_hint or "access denied"
                            )
                        if probe_task in done:
                            probe_task.result()
                            probe_task = None
                            if stderr_watcher.permission_hint is not None:
                                raise _permission_error(stderr_watcher.permission_hint)
                            if proc.returncode is not None:
                                await self._raise_child_exit(proc, stderr_watcher, stderr_task)
                            proved_ready = True
                            break
                        if read_task in done:
                            item = read_task.result()
                            read_task = None
                            if item is None:
                                await self._raise_child_exit(proc, stderr_watcher, stderr_task)
                            if self._handle_read_item(*item):
                                await asyncio.sleep(0)
                                if stderr_watcher.permission_hint is not None:
                                    raise _permission_error(stderr_watcher.permission_hint)
                                proved_ready = True
                                break

                if probe_task is not None:
                    await _cancel_task(probe_task)
                    probe_task = None

                if proved_ready and not self._stopping.is_set():
                    self._set_available(True)

                while not self._stopping.is_set():
                    if read_task is None:
                        read_task = asyncio.create_task(reader.read_line())
                    done, _ = await asyncio.wait(
                        {read_task, hint_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if hint_task in done or stderr_watcher.permission_hint is not None:
                        raise _permission_error(stderr_watcher.permission_hint or "access denied")
                    item = read_task.result()
                    read_task = None
                    if item is None:
                        break
                    self._handle_read_item(*item)

                if not self._stopping.is_set():
                    await self._raise_child_exit(proc, stderr_watcher, stderr_task)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure = exc
            finally:
                await _cancel_task(probe_task)
                await _cancel_task(hint_task)
                await _cancel_task(read_task)
                if proc is not None:
                    await _terminate_process(proc, timeout_s=self._stop_timeout_s)
                await _cancel_task(stderr_task)

            if failure is not None and not self._stopping.is_set():
                self._set_available(False, failure)

            if self._stopping.is_set():
                return
            if self._monotonic() - started_at >= self._stable_uptime_s:
                attempt = 0
            delay = self._retry_delays_s[min(attempt, len(self._retry_delays_s) - 1)]
            attempt += 1
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), delay)
