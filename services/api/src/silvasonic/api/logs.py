"""Live log lines of the Tier 2 containers, as the Controller forwards them.

**What exists (ADR-0022, ADR-0051).**  The Controller follows the output of
every Tier 2 analysis worker container it manages (BirdNET, bats) and publishes
each line as JSON (``LogPayload``) on the Redis Pub/Sub channel
``silvasonic:logs``.  Native Recorder units log directly to ``systemd-journald``
(``journalctl -u 'silvasonic-recorder@*'``) and are no longer forwarded to
this stream; the Tier 1 services (Controller, Processor, API, Gateway, Redis)
are not forwarded either.  Pub/Sub keeps nothing: a line reaches whoever is
subscribed at that moment.

**What the API makes of it.**  One :class:`LogHub` per process holds one
subscription, from start to shutdown, whether anyone watches or not:

*   It keeps the newest lines in a ring buffer (``GET /logs``): what arrived
    since the API started, at most ``capacity`` lines, gone with a restart.
*   It hands each line to the open streams (``GET /logs/stream``), serialised
    once for all of them.  A stream is a bounded queue, filtered as the line
    is handed over, and sends what it holds as one chunk; a client that
    reads too slowly loses lines, never the API's memory.  A stream holds no
    Redis connection of its own, so an idle open stream costs one queue, one
    task and one heartbeat comment per interval.
*   At most ``max_streams`` streams are open at once; one more is refused.
*   One timer puts a heartbeat into every stream, so proxies keep idle ones.
*   :meth:`LogHub.end_streams` ends every stream at once.  The server calls
    it before it waits for open connections on SIGTERM; an open stream would
    otherwise hold the shutdown.
*   While Redis cannot be read the hub is unavailable: the routes answer
    ``503``, open streams end, and it reconnects with backoff.

**A log line is data.**  It is turned into a ``LogLine`` here, once: texts
are cut to a fixed length, then control characters, terminal escapes and
bidirectional overrides are removed and what looks like a secret is masked
(best effort: a URL's user information, ``password=``-style values, bearer
tokens, ``enc:`` values); a payload too large or not of the forwarder's
shape is dropped and counted.  The client shows the text as text.

**Fields.**  The keys a service logged beside the event (the forwarder's
``fields``, ``exception`` among them) reach ``LogLine.fields`` as they were
logged, cleaned the same way at every level: every text and key is cleaned
and masked, a value under a key that names a secret (``password``,
``token`` …, the rule of ``redaction.is_secret_key``) becomes ``***``, an
object or list keeps its first
``MAX_FIELD_ENTRIES`` entries, and below ``MAX_FIELD_DEPTH`` levels a value
becomes its text.  ``exception`` keeps longer texts (``MAX_EXCEPTION_CHARS``).
A logged key that the API sets itself (``service``, ``raw`` …) gives way.
The forwarder's notes (``truncated_fields``, ``dropped_fields``,
``truncated_line``) come first, ahead of the cap.

**Levels.**  A structlog JSON line has its level.  A line the forwarder
marks ``raw`` (not JSON) is read for the console renderer's ``[level]``
token, which every Tier 2 service prints while
``SILVASONIC_DEVELOPMENT_MODE`` is not ``false`` in its container; without
one it is ``info`` and carries ``fields.raw``.

ADR-0041 (proposed) moves the lines into files the API tails; the source of
the hub changes then, the routes do not.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, get_args

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from silvasonic.api.redaction import is_secret_key
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.logs import FORWARDER_NOTES, LOGS_CHANNEL, RAW_LEVEL, LogPayload

logger = structlog.get_logger()

#: The contract's levels by name.
LEVELS: Mapping[str, v1.LogLevel] = {level: level for level in get_args(v1.LogLevel)}

#: The contract's levels by rank, lowest first.
LEVEL_RANK: Mapping[str, int] = {level: rank for rank, level in enumerate(LEVELS)}

#: Level names structlog or the standard library use that the contract spells otherwise.
_LEVEL_ALIASES: Mapping[str, str] = {
    "warn": "warning",
    "exception": "error",
    "fatal": "critical",
    "notset": "debug",
    "trace": "debug",
}

#: Lines kept for ``GET /logs`` unless the settings say otherwise.
DEFAULT_CAPACITY = 1000

#: Bytes of published payload the kept lines may hold together.  A line with
#: large ``fields`` (the forwarder allows 32 KiB) would otherwise let 1000 to
#: 2000 lines take a quarter of the API's memory limit; the oldest go first.
DEFAULT_MAX_BYTES = 8 * 1024 * 1024

#: Streams open at once unless the settings say otherwise.
DEFAULT_MAX_STREAMS = 4

#: Lines one stream holds for a client that reads slowly; more are dropped.
STREAM_QUEUE_LINES = 256

#: Seconds between heartbeats unless the settings say otherwise.
DEFAULT_HEARTBEAT_S = 15.0

#: Longest message kept; a longer one is cut and carries ``fields.truncated``.
MAX_MESSAGE_CHARS = 2000

#: Longest text of one entry of ``fields``.
MAX_FIELD_CHARS = 1000

#: Longest text inside ``fields.exception``: a traceback is worth more room.
MAX_EXCEPTION_CHARS = 8000

#: Levels of objects and lists of a logged field kept as structure.
MAX_FIELD_DEPTH = 4

#: Entries of one object or list of a logged field kept; the rest are counted.
MAX_FIELD_ENTRIES = 50

#: Keys of ``LogLine.fields`` the API sets itself; a logged key of that name gives way.
_OWN_FIELDS = frozenset(
    {"service", "instance_id", "container_name", "level", "raw", "truncated"}
    | {"logger", "exc_info", "stack_info"}
)


#: Longest service, instance or container name.
MAX_NAME_CHARS = 200

#: A published payload larger than this is dropped unread.
MAX_PAYLOAD_BYTES = 64 * 1024

#: Seconds before the next attempt to reach Redis, by attempt; the last repeats.
RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)

#: Seconds a connection to Redis may take.
CONNECT_TIMEOUT_S = 2.0

#: Seconds of silence after which the subscription pings Redis.
HEALTH_CHECK_S = 30.0

#: Seconds since Redis last answered after which the lines count as not live:
#: a silent interval, then a ping and the wait for its answer.
LIVENESS_S = HEALTH_CHECK_S + 3 * CONNECT_TIMEOUT_S

#: The text of the hub's own ping, so its answer is told from redis-py's.
PING_MESSAGE = "silvasonic-api-logs"

#: Seconds between two warnings about rejected messages; never one per line.
REJECT_LOG_INTERVAL_S = 60.0

# Terminal escape sequences (CSI); C0 control characters but tab and newline;
# DEL and the C1 controls (``\x9b`` is an 8-bit CSI); zero-width characters,
# line and paragraph separators and the bidirectional overrides and isolates,
# which can make a line read in another order than it was written.
_CONTROL = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]"
)

# What looks like a secret, masked on a best-effort basis: a log line should
# hold none (and no Tier 2 service logs one today).  Every pattern is bounded,
# so the cost is linear in the length of the (already cut) text.
_SECRETS: tuple[tuple[re.Pattern[str], str], ...] = (
    # The user information of a URL, password or token alike: ``scheme://…@``.
    (
        re.compile(r"(?P<scheme>\b[A-Za-z][A-Za-z0-9+.-]{0,31}://)[^\s/?#]{1,256}@"),
        r"\g<scheme>***@",
    ),
    # ``password=…``, ``token: …``, ``Authorization: Bearer …``.
    (
        re.compile(
            r"(?i)\b(?P<key>password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key"
            r"|authorization)(?P<sep>[\"']?[ \t]{0,8}[=:][ \t]{0,8}[\"']?)"
            r"(?:(?:bearer|basic)[ \t]{1,8})?[^\s\"',;]{1,512}"
        ),
        r"\g<key>\g<sep>***",
    ),
    # A bearer token on its own.
    (re.compile(r"(?i)\b(?P<kind>bearer)[ \t]{1,8}[A-Za-z0-9._~+/=-]{8,512}"), r"\g<kind> ***"),
    # A value the station stores encrypted (``enc:…``).
    (re.compile(r"\benc:[A-Za-z0-9+/=_-]{1,512}"), "enc:***"),
)

# The console renderer's prefix: ``10:01:58 [info     ] event  key=value``.
_CONSOLE_PREFIX = re.compile(r"^(?:[0-9][0-9:T.+\-Z]* )?\[(?P<level>[a-z]+)\s*\] ?")


# --- One line --------------------------------------------------------------


def clean_text(value: object, limit: int) -> tuple[str, bool]:
    """``value`` as plain text without control characters and with secrets masked.

    The text is cut before it is cleaned, so no pattern ever reads more than
    twice ``limit`` characters, whatever the payload holds.

    Returns:
        The text, cut to ``limit`` characters (``…`` marks the cut), and
        whether it was cut.
    """
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    cut = len(text) > 2 * limit
    text = _CONTROL.sub("", text[: 2 * limit])
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    if not cut and len(text) <= limit:
        return text, False
    return text[: limit - 1] + "…", True


def clean_value(value: object, limit: int, depth: int = 0) -> object:
    """A logged value with every text cleaned (:func:`clean_text`) and secrets masked.

    Numbers, booleans and ``null`` stay as they are (a float that is not
    finite becomes its text); an object or list keeps its first
    ``MAX_FIELD_ENTRIES`` entries, and one level below ``MAX_FIELD_DEPTH``
    becomes its text.
    """
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return clean_text(value, limit)[0]
    if depth >= MAX_FIELD_DEPTH or not isinstance(value, dict | list):
        return clean_text(value, limit)[0]
    if isinstance(value, list):
        kept: list[object] = [
            clean_value(item, limit, depth + 1) for item in value[:MAX_FIELD_ENTRIES]
        ]
        if len(value) > MAX_FIELD_ENTRIES:
            kept.append(f"… {len(value) - MAX_FIELD_ENTRIES} more")
        return kept
    cleaned: dict[str, object] = {}
    for count, (key, item) in enumerate(value.items()):
        if count == MAX_FIELD_ENTRIES:
            cleaned["…"] = f"{len(value) - MAX_FIELD_ENTRIES} more"
            break
        name = clean_text(str(key), MAX_NAME_CHARS)[0]
        # A key that names a secret (``db_password``, ``auth_token``, ``api_key``;
        # the rule of ``redaction.py``) has its value masked whatever it holds.
        secret = is_secret_key(name) and item is not None
        cleaned[name] = "***" if secret else clean_value(item, limit, depth + 1)
    return cleaned


def logged_fields(fields: Mapping[str, object]) -> dict[str, object]:
    """The forwarder's ``fields`` for ``LogLine.fields``, cleaned; see the module docstring.

    The forwarder's notes (``FORWARDER_NOTES``) go first, so the cap of
    ``MAX_FIELD_ENTRIES`` never cuts the notes that explain its own cuts.
    """
    notes = {key: fields[key] for key in FORWARDER_NOTES if key in fields}
    ordered = {**notes, **{key: value for key, value in fields.items() if key not in notes}}
    cleaned = clean_value(ordered, MAX_FIELD_CHARS)
    if not isinstance(cleaned, dict):
        return {}
    if "exception" in fields and isinstance(cleaned.get("exception"), str | list | dict):
        cleaned["exception"] = clean_value(fields["exception"], MAX_EXCEPTION_CHARS, 1)
    return {key: value for key, value in cleaned.items() if key not in _OWN_FIELDS}


def contract_level(name: str) -> v1.LogLevel | None:
    """The contract's level for a level name, or ``None`` if it is not one."""
    lowered = name.strip().lower()
    return LEVELS.get(_LEVEL_ALIASES.get(lowered, lowered))


def _time_of(value: object, received: datetime) -> datetime:
    """The line's own time in UTC if it is an RFC 3339 time, else ``received``."""
    if not isinstance(value, str):
        return received
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        # An offset that moves the time past year 1 or 9999 overflows.
        return parsed.astimezone(UTC)
    except ValueError, OverflowError:
        return received


def component_id_of(service: str, instance_id: str) -> str:
    """``service``, and ``service:instance`` where a service runs more than once."""
    if not instance_id or instance_id == service:
        return service
    return f"{service}:{instance_id}"


def to_log_line(payload: LogPayload, received: datetime) -> v1.LogLine:
    """Turn a forwarded payload into the contract's ``LogLine``, treated as data."""
    service, _ = clean_text(payload.service, MAX_NAME_CHARS)
    instance_id, _ = clean_text(payload.instance_id, MAX_NAME_CHARS)
    container, _ = clean_text(payload.container_name, MAX_NAME_CHARS)
    fields: dict[str, Any] = logged_fields(payload.fields)
    fields.update(service=service, instance_id=instance_id)
    if container:
        fields["container_name"] = container

    raw_message = payload.message
    if isinstance(payload.level, str):
        level = contract_level(payload.level)
    else:
        # A level of another scheme (pino's ``30``): kept, but not ranked.
        level = None
        fields["level"] = clean_text(payload.level, MAX_FIELD_CHARS)[0]
    if payload.level == RAW_LEVEL:
        fields["raw"] = True
        if isinstance(raw_message, str) and (prefix := _CONSOLE_PREFIX.match(raw_message)):
            level = contract_level(prefix["level"])
            if level is not None:
                raw_message = raw_message[prefix.end() :]
    message, cut = clean_text(raw_message, MAX_MESSAGE_CHARS)
    if cut:
        fields["truncated"] = True

    for key in ("logger", "exc_info", "stack_info"):
        value = getattr(payload, key)
        if value is not None and value is not False:
            fields[key] = clean_text(value, MAX_FIELD_CHARS)[0]

    return v1.LogLine(
        time=_time_of(payload.timestamp, received),
        component_id=component_id_of(service, instance_id),
        level=level or "info",
        message=message.rstrip(),
        fields=fields,
    )


def parse_payload(data: str | bytes, received: datetime) -> v1.LogLine | None:
    """The ``LogLine`` of one published message, or ``None`` if it is not one."""
    if len(data) > MAX_PAYLOAD_BYTES:
        return None
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    try:
        payload = LogPayload.model_validate_json(text)
    except ValidationError:
        return None
    return to_log_line(payload, received)


@dataclass(frozen=True, slots=True)
class LogEntry:
    """A kept line and its place in the order of arrival."""

    seq: int
    line: v1.LogLine
    #: Length of the published message, counted against ``max_bytes``.
    size: int = 0


@dataclass(frozen=True)
class LogFilter:
    """Which lines a reader wants.

    Attributes:
        components: Component ids; a value matches the id itself and every id
            that starts with it and a colon (``recorder`` matches
            ``recorder:<hardware id>``).  Empty: every component.
        min_level: The lowest level wanted; ``None``: every level.
    """

    components: tuple[str, ...] = ()
    min_level: str | None = None

    def matches(self, line: v1.LogLine) -> bool:
        """Whether ``line`` passes the filter."""
        if self.min_level is not None and LEVEL_RANK[line.level] < LEVEL_RANK[self.min_level]:
            return False
        if not self.components:
            return True
        return any(
            line.component_id == wanted or line.component_id.startswith(wanted + ":")
            for wanted in self.components
        )


# --- Streams ---------------------------------------------------------------


class _Marker:
    """A queue item that is not a line."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"<{self.name}>"


#: Queue item: send a heartbeat comment.
HEARTBEAT = _Marker("heartbeat")

#: Queue item: end the stream.
END = _Marker("end")

#: A line as its SSE message (serialised once, by the hub), or a marker.
type StreamItem = bytes | _Marker

#: The first bytes of a stream: sent at once, so a proxy passes the headers on.
STREAM_OPENING = b": stream open\n\n"

#: A heartbeat on the wire: an SSE comment, which clients ignore.
HEARTBEAT_COMMENT = b": heartbeat\n\n"


def sse_message(line: v1.LogLine) -> bytes:
    """One SSE message carrying ``line`` as JSON; JSON holds no raw newline."""
    return b"data: " + line.model_dump_json().encode() + b"\n\n"


class LogStream:
    """One open ``GET /logs/stream``: a bounded queue the hub fills."""

    def __init__(self, hub: LogHub, log_filter: LogFilter, queue_lines: int) -> None:
        """Register nothing; :meth:`LogHub.open_stream` does."""
        self.filter = log_filter
        self.queue: asyncio.Queue[StreamItem] = asyncio.Queue(maxsize=queue_lines)
        self.dropped = 0
        self._hub = hub

    def offer(self, item: StreamItem) -> None:
        """Queue ``item`` without waiting; a full queue drops lines, never the end."""
        if self.queue.full():
            if item is not END:
                if item is not HEARTBEAT:
                    self.dropped += 1
                return
            self.queue.get_nowait()  # make room: the end must arrive
            self.dropped += 1
        self.queue.put_nowait(item)

    def close(self) -> None:
        """Leave the hub; idempotent."""
        self._hub.release(self)

    async def events(self) -> AsyncGenerator[bytes]:
        """The bytes of the response, until the hub ends the stream.

        Whatever the queue holds when the stream wakes up goes out as one
        chunk, so a flood of lines costs one write per wake-up, not one per
        line.  A client that goes away cancels the iteration (Starlette
        listens for the disconnect); either way the stream leaves the hub.
        """
        try:
            yield STREAM_OPENING
            while True:
                item = await self.queue.get()
                chunk: list[bytes] = []
                while item is not END:
                    if isinstance(item, bytes):
                        chunk.append(item)
                    elif item is HEARTBEAT:
                        chunk.append(HEARTBEAT_COMMENT)
                    if self.queue.empty():
                        break
                    item = self.queue.get_nowait()
                if chunk:
                    yield b"".join(chunk)
                if item is END:
                    return
        finally:
            self.close()


class LogsUnavailableError(Exception):
    """The log lines cannot be read now (Redis away, or the API stopping)."""


class TooManyStreamsError(Exception):
    """As many streams are open as the API allows."""


# --- The hub ---------------------------------------------------------------


class PubSubLike(Protocol):
    """The part of redis-py's ``PubSub`` the hub uses."""

    async def subscribe(self, *channels: str) -> Any:
        """Subscribe to ``channels``."""
        ...

    async def get_message(
        self, ignore_subscribe_messages: bool = False, timeout: float | None = 0.0
    ) -> Any:
        """The next message, or ``None`` after ``timeout`` seconds."""
        ...

    async def ping(self, message: str | None = None) -> Any:
        """Send a PING; its answer arrives as a ``pong`` message."""
        ...

    async def aclose(self) -> None:
        """Close the subscription's connection."""
        ...


class RedisLike(Protocol):
    """The part of redis-py's ``Redis`` the hub uses."""

    def pubsub(self) -> Any:
        """A new subscription object."""
        ...

    async def aclose(self) -> None:
        """Close the connection pool."""
        ...


def redis_client(url: str) -> RedisLike:
    """A client for the subscription: no retries of its own (the hub retries)."""
    # No ``health_check_interval``: redis-py would only send its ping and never
    # wait for the answer.  The hub pings after a silent interval itself and
    # waits for the answer (:meth:`LogHub._confirm`).
    return Redis.from_url(
        url,
        socket_connect_timeout=CONNECT_TIMEOUT_S,
        socket_keepalive=True,
        retry=Retry(NoBackoff(), 0),
    )


class LogHub:
    """The API's one subscription to the live log lines; see the module docstring."""

    def __init__(
        self,
        url: str,
        *,
        capacity: int = DEFAULT_CAPACITY,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_streams: int = DEFAULT_MAX_STREAMS,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        queue_lines: int = STREAM_QUEUE_LINES,
        retry_delays_s: Iterable[float] = RETRY_DELAYS_S,
        client_factory: Callable[[str], RedisLike] = redis_client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Prepare the hub; nothing connects before :meth:`start`."""
        self._url = url
        self._lines: deque[LogEntry] = deque(maxlen=capacity)
        self._max_bytes = max_bytes
        self._bytes = 0
        self._seq = 0
        self._streams: set[LogStream] = set()
        self._max_streams = max_streams
        self._heartbeat_s = heartbeat_s
        self._queue_lines = queue_lines
        self._retry_delays_s = tuple(retry_delays_s) or (1.0,)
        self._client_factory = client_factory
        self._clock = clock
        self._monotonic = monotonic
        # ``None`` until the first attempt, so a first failure is logged too.
        self._available: bool | None = None
        # When Redis last answered: a message, the subscription or a pong.
        self._live_at = monotonic()
        self._reject_logged_at: float | None = None
        self._rejected_reported = 0
        self._closing = False
        self._up = asyncio.Event()
        self._down = asyncio.Event()
        self._stopping = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        #: Published messages that were not log lines of the forwarder's shape.
        self.rejected = 0

    # -- what the routes use --

    @property
    def available(self) -> bool:
        """Whether the subscription is up, Redis answered lately, and the API is not stopping.

        A connection that went half-open (no FIN, no RST) reads like a quiet
        channel; the ping after a silent interval finds it out, and until
        then lines older than :data:`LIVENESS_S` are not served as live.
        """
        return (
            self._available is True
            and not self._closing
            and self._monotonic() - self._live_at <= LIVENESS_S
        )

    @property
    def stream_count(self) -> int:
        """Streams open now."""
        return len(self._streams)

    def recent(self) -> list[LogEntry]:
        """The kept lines, oldest first.

        Raises:
            LogsUnavailableError: While the lines cannot be read.
        """
        if not self.available:
            raise LogsUnavailableError
        return list(self._lines)

    def open_stream(self, log_filter: LogFilter) -> LogStream:
        """Register a new stream.

        Raises:
            LogsUnavailableError: While the lines cannot be read.
            TooManyStreamsError: While ``max_streams`` streams are open.
        """
        if not self.available:
            raise LogsUnavailableError
        if len(self._streams) >= self._max_streams:
            raise TooManyStreamsError
        stream = LogStream(self, log_filter, self._queue_lines)
        self._streams.add(stream)
        return stream

    def release(self, stream: LogStream) -> None:
        """Forget ``stream``; idempotent."""
        self._streams.discard(stream)

    # -- what the source and the timer do --

    def accept(self, data: str | bytes) -> LogEntry | None:
        """Keep one published message and hand it to the streams that want it."""
        line = parse_payload(data, self._clock())
        if line is None:
            self._reject(len(data))
            return None
        return self._record_line(line, len(data))

    def _record_line(self, line: v1.LogLine, size: int) -> LogEntry:
        """Append one parsed ``LogLine`` to the ring buffer and fan out to streams."""
        self._seq += 1
        entry = LogEntry(self._seq, line, size)
        self._keep(entry)
        # Serialised once for every stream that wants it, and only if one does.
        encoded: bytes | None = None
        for stream in list(self._streams):
            if stream.filter.matches(line):
                if encoded is None:
                    encoded = sse_message(line)
                stream.offer(encoded)
        return entry

    def _keep(self, entry: LogEntry) -> None:
        """Append ``entry``; drop the oldest lines beyond the line or byte limit.

        The newest line is always kept, however large.
        """
        lines = self._lines
        if lines.maxlen is not None and len(lines) == lines.maxlen and lines:
            self._bytes -= lines[0].size  # the deque drops it on append
        lines.append(entry)
        self._bytes += entry.size
        while self._bytes > self._max_bytes and len(lines) > 1:
            self._bytes -= lines.popleft().size

    def receive(self, message: object) -> None:
        """Take one message of the subscription; a bad one costs that message only.

        Whatever a published message holds, it never ends the subscription:
        an error while turning it into a line is counted like a payload of
        another shape, apart from the errors of the connection.
        """
        self._live_at = self._monotonic()
        if not isinstance(message, Mapping) or message.get("type") != "message":
            return
        data = message.get("data")
        if not isinstance(data, str | bytes):
            return
        try:
            self.accept(data)
        except Exception as exc:
            self._reject(len(data), exc)

    def _reject(self, size: int, error: Exception | None = None) -> None:
        """Count a message that gave no line; warn at most every few seconds."""
        self.rejected += 1
        now = self._monotonic()
        if self._reject_logged_at is not None and (
            now - self._reject_logged_at < REJECT_LOG_INTERVAL_S
        ):
            return
        logger.warning(
            "api.log_lines_rejected",
            rejected=self.rejected,
            since_last_warning=self.rejected - self._rejected_reported,
            size=size,
            error=repr(error) if error is not None else None,
        )
        self._reject_logged_at = now
        self._rejected_reported = self.rejected

    def beat(self) -> None:
        """Put a heartbeat into every stream."""
        for stream in list(self._streams):
            stream.offer(HEARTBEAT)

    def end_streams(self, *, closing: bool = True) -> None:
        """End every open stream; with ``closing``, open no new one (shutdown)."""
        if closing:
            self._closing = True
        for stream in list(self._streams):
            stream.offer(END)
            self._streams.discard(stream)

    def _set_available(self, available: bool, error: Exception | None = None) -> None:
        # Logged once per change, not once per attempt.
        if available and self._available is not True:
            logger.info("api.log_source_available", channel=LOGS_CHANNEL)
        elif not available and self._available is not False:
            logger.warning("api.log_source_unavailable", channel=LOGS_CHANNEL, error=str(error))
        if not available:
            self.end_streams(closing=False)
        self._available = available
        (self._up if available else self._down).set()
        (self._down if available else self._up).clear()

    async def wait_available(self, available: bool = True) -> None:
        """Return once the subscription is up (or, with ``False``, down)."""
        await (self._up if available else self._down).wait()

    # -- lifecycle --

    async def start(self) -> None:
        """Subscribe in the background and start the heartbeat timer."""
        if self._tasks:
            return
        self._stopping.clear()
        self._closing = False
        self._tasks = [
            asyncio.create_task(self.run(), name="log-hub-source"),
            asyncio.create_task(self._tick(), name="log-hub-heartbeat"),
        ]

    async def stop(self) -> None:
        """End the streams, stop both tasks and close the subscription."""
        self.end_streams()
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        self._available = None
        self._up.clear()
        self._down.clear()

    async def run(self) -> None:
        """Read the channel until :meth:`stop`; reconnect with backoff when Redis goes."""
        attempt = 0
        while not self._stopping.is_set():
            client: RedisLike | None = None
            pubsub: PubSubLike | None = None
            try:
                # Inside the ``try``: a URL redis-py refuses is an outage the
                # routes report and the log names, not a task that dies quietly.
                client = self._client_factory(self._url)
                pubsub = client.pubsub()
                await pubsub.subscribe(LOGS_CHANNEL)
                self._live_at = self._monotonic()
                self._set_available(True)
                attempt = 0
                while not self._stopping.is_set():
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=HEALTH_CHECK_S
                    )
                    if message is None:
                        message = await self._confirm(pubsub)
                    self.receive(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Redis away, restarting, refusing or silent: the routes say so
                # (503), open streams end, and the next attempt follows the backoff.
                self._set_available(False, exc)
            finally:
                if pubsub is not None:
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.aclose()
            delay = self._retry_delays_s[min(attempt, len(self._retry_delays_s) - 1)]
            attempt += 1
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), delay)

    async def _confirm(self, pubsub: PubSubLike) -> object:
        """Ask a silent connection whether Redis is still there.

        Returns:
            The next message: the answer to the ping, or a line that came first.

        Raises:
            TimeoutError: Redis did not answer within ``CONNECT_TIMEOUT_S``.
        """
        await asyncio.wait_for(pubsub.ping(PING_MESSAGE), CONNECT_TIMEOUT_S)
        message = await asyncio.wait_for(
            pubsub.get_message(ignore_subscribe_messages=True, timeout=CONNECT_TIMEOUT_S),
            CONNECT_TIMEOUT_S + 1.0,
        )
        if message is None:
            raise TimeoutError("Redis did not answer the ping of the log subscription")
        return message

    async def _tick(self) -> None:
        """Put a heartbeat into every stream each ``heartbeat_s`` until :meth:`stop`."""
        while True:
            try:
                await asyncio.wait_for(self._stopping.wait(), self._heartbeat_s)
            except TimeoutError:
                self.beat()
            else:
                return
