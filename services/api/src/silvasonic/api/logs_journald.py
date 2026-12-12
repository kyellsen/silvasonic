"""Live log streaming backed by ``systemd-journald`` (ADR-0042 §2.5, §2.10, S7-1).

Spawns ``journalctl --output=json --follow -n <capacity> --no-pager`` restricted
strictly to the 9 allowlisted Silvasonic systemd units, using stdlib
:func:`asyncio.create_subprocess_exec` with a fixed argument vector and a minimal
environment (never a shell).

Every parsed entry is attributed strictly by journald's own ``_SYSTEMD_UNIT``
field (never by untrusted fields or JSON keys inside ``MESSAGE``), normalised to
the existing OpenAPI ``LogLine`` shape, and sanitised through the shared
``clean_text()``, ``logged_fields()`` / ``clean_value()``, ``_SECRETS``, and
``MAX_PAYLOAD_BYTES`` guards in :mod:`silvasonic.api.logs`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, TypeGuard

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

#: Seconds to wait for the first line or an immediate exit before marking available.
DEFAULT_STARTUP_GRACE_S = 0.05

#: Minimum subprocess lifetime (seconds) before reconnect backoff resets to attempt 0.
DEFAULT_STABLE_UPTIME_S = 5.0

#: Seconds to wait for ``journalctl`` after SIGTERM before sending SIGKILL.
DEFAULT_STOP_TIMEOUT_S = 2.0

#: Maximum bytes kept from ``journalctl`` stderr for unavailability diagnostics.
_STDERR_TAIL_BYTES = 512

#: Chunk size (bytes) for bounded reads from ``journalctl`` stdout.
_READ_CHUNK_BYTES = 16 * 1024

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


def validate_journalctl_bin(value: str) -> str:
    """Validate ``SILVASONIC_JOURNALCTL_BIN`` as an absolute path or bare executable name.

    Rejects relative paths (``./journalctl``, ``../...``, ``dir/bin``), whitespace,
    and NUL characters so executable resolution never depends on the working
    directory or shell splitting.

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
            f"SILVASONIC_JOURNALCTL_BIN={cleaned!r} must be an absolute path or a bare "
            "executable name, not a relative path."
        )
        raise ValueError(msg)
    return cleaned


def journalctl_args(lines: int) -> tuple[str, ...]:
    """Build the fixed ``journalctl`` argument vector restricted to Silvasonic units."""
    args: list[str] = [
        "--output=json",
        "--follow",
        "-n",
        str(lines),
        "--no-pager",
    ]
    for unit in ALLOWED_UNIT_ARGS:
        args.extend(("-u", unit))
    return tuple(args)


def map_unit(unit: str) -> tuple[str, str] | None:
    """Map an allowlisted ``_SYSTEMD_UNIT`` value to ``(service, instance_id)``.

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


def parse_journal_entry(data: str | bytes, received: datetime) -> v1.LogLine | None:
    """Parse one ``journalctl --output=json`` line into a sanitised ``LogLine``.

    Returns ``None`` if the line exceeds :data:`MAX_PAYLOAD_BYTES`, is malformed
    JSON, lacks a trusted allowlisted ``_SYSTEMD_UNIT``, or carries a ``null`` /
    unusable ``MESSAGE``.
    """
    if len(data) > MAX_PAYLOAD_BYTES:
        return None
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    try:
        entry = json.loads(text)
    except ValueError, TypeError, RecursionError:
        return None
    if not isinstance(entry, dict):
        return None

    # Trust ONLY journald's leading-underscore _SYSTEMD_UNIT for origin.
    raw_unit = entry.get("_SYSTEMD_UNIT")
    if not isinstance(raw_unit, str):
        return None
    mapped = map_unit(raw_unit)
    if mapped is None:
        return None

    if "MESSAGE" not in entry:
        return None
    raw_message = _decode_journal_message(entry["MESSAGE"])
    if raw_message is None:
        return None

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
        return _from_structured_json(
            parsed,
            raw_message=raw_message,
            service=service,
            instance_id=instance_id,
            component_id=component_id,
            priority_level=priority_level,
            journal_time=journal_time,
        )

    return _from_raw_message(
        raw_message,
        service=service,
        instance_id=instance_id,
        component_id=component_id,
        priority_level=priority_level,
        journal_time=journal_time,
    )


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


async def _drain_stderr(stream: asyncio.StreamReader) -> bytes:
    """Drain child stderr continuously so its pipe never blocks; keep a bounded tail."""
    tail = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return bytes(tail)
        tail.extend(chunk)
        if len(tail) > _STDERR_TAIL_BYTES:
            del tail[: len(tail) - _STDERR_TAIL_BYTES]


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


async def _terminate_process(proc: asyncio.subprocess.Process, *, timeout_s: float) -> None:
    """Terminate and always reap *proc* so no zombie child remains."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


def _exit_message(returncode: int, stderr_tail: bytes) -> str:
    """Format a safe, bounded error message when ``journalctl`` exits unexpectedly."""
    detail = clean_text(stderr_tail.decode("utf-8", errors="replace").strip(), 200)[0]
    if detail:
        return f"journalctl exited with status {returncode}: {detail}"
    return f"journalctl exited with status {returncode}"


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
        stable_uptime_s: float = DEFAULT_STABLE_UPTIME_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Prepare the journald hub; nothing spawns before :meth:`start`."""
        self._journalctl_bin = validate_journalctl_bin(journalctl_bin)
        self._args = journalctl_args(capacity)
        self._startup_grace_s = startup_grace_s
        self._stable_uptime_s = stable_uptime_s
        self._stop_timeout_s = stop_timeout_s
        self._resolved_bin: str | None = None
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
        """Whether the ``journalctl`` follower process is running and not closing."""
        return self._available is True and not self._closing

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

    def accept(self, data: str | bytes) -> LogEntry | None:
        """Parse one journald JSON line, keep it in the ring buffer, and fan out."""
        line = parse_journal_entry(data, self._clock())
        if line is None:
            self._reject(len(data))
            return None
        return self._record_line(line, len(data))

    def _handle_read_item(self, line_bytes: bytes, raw_size: int, oversized: bool) -> None:
        """Ingest one line returned by :class:`_BoundedLineReader`; never raise."""
        if oversized:
            self._reject(raw_size)
            return
        try:
            self.accept(line_bytes)
        except Exception as exc:
            self._reject(raw_size, exc)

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

    async def run(self) -> None:
        """Spawn and follow ``journalctl`` until :meth:`stop`; reconnect with bounded backoff."""
        attempt = 0
        while not self._stopping.is_set():
            proc: asyncio.subprocess.Process | None = None
            stderr_task: asyncio.Task[bytes] | None = None
            read_task: asyncio.Task[tuple[bytes, int, bool] | None] | None = None
            started_at = self._monotonic()
            try:
                executable = self._executable()
                proc = await asyncio.create_subprocess_exec(
                    executable,
                    *self._args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=dict(CHILD_ENV),
                )
                assert proc.stdout is not None
                assert proc.stderr is not None
                stderr_task = asyncio.create_task(
                    _drain_stderr(proc.stderr), name="log-hub-journald-stderr"
                )
                reader = _BoundedLineReader(proc.stdout, max_bytes=MAX_PAYLOAD_BYTES)

                # Wait up to startup_grace_s for either a first line or an immediate
                # exit without cancelling the read task on timeout.
                read_task = asyncio.create_task(reader.read_line())
                if self._startup_grace_s > 0:
                    done, _ = await asyncio.wait({read_task}, timeout=self._startup_grace_s)
                    if read_task in done:
                        first_item = read_task.result()
                        read_task = None
                        if first_item is None:
                            code = await proc.wait()
                            err_tail = await _collect_stderr(stderr_task)
                            stderr_task = None
                            raise RuntimeError(_exit_message(code, err_tail))
                        self._set_available(True)
                        self._handle_read_item(*first_item)
                    else:
                        # Still running quietly (idle station with no lines yet).
                        self._set_available(True)
                else:
                    self._set_available(True)

                while not self._stopping.is_set():
                    if read_task is not None:
                        item = await read_task
                        read_task = None
                    else:
                        item = await reader.read_line()
                    if item is None:
                        break
                    self._handle_read_item(*item)

                if not self._stopping.is_set():
                    code = await proc.wait()
                    err_tail = await _collect_stderr(stderr_task)
                    stderr_task = None
                    raise RuntimeError(_exit_message(code, err_tail))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_available(False, exc)
            finally:
                if read_task is not None and not read_task.done():
                    read_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await read_task
                if proc is not None:
                    await _terminate_process(proc, timeout_s=self._stop_timeout_s)
                if stderr_task is not None:
                    if not stderr_task.done():
                        stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await stderr_task

            if self._stopping.is_set():
                return
            if self._monotonic() - started_at >= self._stable_uptime_s:
                attempt = 0
            delay = self._retry_delays_s[min(attempt, len(self._retry_delays_s) - 1)]
            attempt += 1
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), delay)
