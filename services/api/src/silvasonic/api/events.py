"""In-memory station event feed and Server-Sent Events hub.

Events are kept in a bounded ring buffer for ``GET /events`` (newest first)
and fanned out to live subscribers on ``GET /events/stream`` as Server-Sent
Events.  Each SSE frame carries ``event: <type>``, ``id: <uuid>`` and
``data: <Event JSON>``.  Reconnects with ``Last-Event-ID`` replay missed
events still in the buffer, or start with a ``stream.reset`` event when the
requested ID is no longer retained.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import deque
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1

#: Events kept in memory for ``GET /events`` and ``Last-Event-ID`` replay.
DEFAULT_EVENT_CAPACITY = 1000

#: Maximum concurrent ``GET /events/stream`` connections.
DEFAULT_EVENT_MAX_STREAMS = 8

#: Seconds between SSE keep-alive comment lines on an idle stream.
DEFAULT_EVENT_HEARTBEAT_S = 15.0

#: Bounded per-stream queue depth; oldest frame is dropped for a slow client.
STREAM_QUEUE_EVENTS = 256

#: Severity ordering, lowest first.
SEVERITY_RANK: Mapping[str, int] = {
    "info": 0,
    "warning": 1,
    "critical": 2,
}


class TooManyEventStreamsError(RuntimeError):
    """Raised when the concurrent event stream limit is reached."""


@dataclass(frozen=True)
class EventFilter:
    """Filter shared by ``GET /events`` and ``GET /events/stream``."""

    types: tuple[str, ...] = ()
    min_severity: v1.Severity | None = None

    def matches(self, event: v1.Event) -> bool:
        """Return ``True`` if *event* satisfies both type and severity filters."""
        if (
            self.min_severity is not None
            and SEVERITY_RANK[event.severity] < SEVERITY_RANK[self.min_severity]
        ):
            return False
        if not self.types:
            return True
        return any(
            event.type == pattern or (pattern.endswith(".") and event.type.startswith(pattern))
            for pattern in self.types
        )


def format_sse(event: v1.Event) -> bytes:
    """Serialize one :class:`v1.Event` as a Server-Sent Events frame."""
    return f"event: {event.type}\nid: {event.id}\ndata: {event.model_dump_json()}\n\n".encode()


@dataclass(frozen=True)
class EventEntry:
    """One retained event together with its arrival sequence and pre-encoded SSE frame."""

    seq: int
    event: v1.Event
    frame: bytes


class EventStream:
    """One subscriber's bounded queue of SSE frames."""

    def __init__(self, hub: EventHub, wanted: EventFilter, *, heartbeat_s: float) -> None:
        """Create a stream registered with *hub*."""
        self._hub = hub
        self.wanted = wanted
        self._heartbeat_s = heartbeat_s
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=STREAM_QUEUE_EVENTS)
        self._closed = False

    def put(self, frame: bytes) -> None:
        """Enqueue *frame*, dropping the oldest unread frame if the queue is full."""
        if self._closed:
            return
        if self._queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(frame)

    def close(self) -> None:
        """Detach from the hub and signal the consumer generator to finish."""
        if self._closed:
            return
        self._closed = True
        self._hub._detach(self)
        if self._queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)

    async def events(self) -> AsyncGenerator[bytes]:
        """Yield SSE frames and periodic keep-alive comments until closed."""
        try:
            while True:
                try:
                    item = await asyncio.wait_for(self._queue.get(), timeout=self._heartbeat_s)
                except TimeoutError:
                    yield b": keep-alive\n\n"
                    continue
                if item is None:
                    break
                yield item
        finally:
            self.close()


class EventHub:
    """Process-local ring buffer and live fan-out for station events."""

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_EVENT_CAPACITY,
        max_streams: int = DEFAULT_EVENT_MAX_STREAMS,
        heartbeat_s: float = DEFAULT_EVENT_HEARTBEAT_S,
    ) -> None:
        """Initialize an empty hub."""
        self._entries: deque[EventEntry] = deque(maxlen=capacity)
        self._max_streams = max_streams
        self._heartbeat_s = heartbeat_s
        self._streams: set[EventStream] = set()
        self._seq = 0

    def publish(
        self,
        event_type: str,
        *,
        severity: v1.Severity = "info",
        subject: v1.ResourceRef | None = None,
        data: dict[str, Any] | None = None,
        time: datetime | None = None,
        event_id: uuid.UUID | None = None,
    ) -> v1.Event:
        """Record an event in the ring buffer and deliver it to matching streams."""
        event = v1.Event(
            id=event_id or uuid7(),
            type=event_type,
            time=time or datetime.now(UTC),
            severity=severity,
            subject=subject,
            data=dict(data) if data else {},
        )
        self._seq += 1
        entry = EventEntry(seq=self._seq, event=event, frame=format_sse(event))
        self._entries.append(entry)
        for stream in list(self._streams):
            if stream.wanted.matches(event):
                stream.put(entry.frame)
        return event

    @property
    def stream_count(self) -> int:
        """Number of currently open event streams."""
        return len(self._streams)

    def recent(self) -> list[EventEntry]:
        """Return retained events, newest first."""
        return list(reversed(self._entries))

    def open_stream(
        self,
        wanted: EventFilter,
        *,
        last_event_id: str | None = None,
    ) -> EventStream:
        """Open a live stream, replaying missed events or emitting ``stream.reset``."""
        if len(self._streams) >= self._max_streams:
            raise TooManyEventStreamsError("Too many concurrent event streams.")
        stream = EventStream(self, wanted, heartbeat_s=self._heartbeat_s)
        if last_event_id is not None:
            entries = list(self._entries)
            found_index = next(
                (i for i, entry in enumerate(entries) if str(entry.event.id) == last_event_id),
                None,
            )
            if found_index is not None:
                for entry in entries[found_index + 1 :]:
                    if wanted.matches(entry.event):
                        stream.put(entry.frame)
            else:
                reset = v1.Event(
                    id=uuid7(),
                    type="stream.reset",
                    time=datetime.now(UTC),
                    severity="info",
                    subject=None,
                    data={
                        "reason": "last_event_id_not_retained",
                        "last_event_id": last_event_id,
                    },
                )
                stream.put(format_sse(reset))
        self._streams.add(stream)
        return stream

    def end_streams(self) -> None:
        """Close all open event streams (called on graceful shutdown)."""
        for stream in list(self._streams):
            stream.close()

    def _detach(self, stream: EventStream) -> None:
        self._streams.discard(stream)
