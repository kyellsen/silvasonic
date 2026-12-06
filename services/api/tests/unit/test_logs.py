"""Unit tests of the live log lines: parsing, the hub, its streams and the routes.

Redis is replaced by a fake subscription whose messages the test hands over
one by one; nothing waits on a clock.  Time-driven behaviour (the heartbeat,
the reconnect backoff) is triggered by calling the hub directly or by a
backoff of zero seconds.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api import logs as logs_module
from silvasonic.api.app import create_app
from silvasonic.api.logs import (
    END,
    HEARTBEAT,
    HEARTBEAT_COMMENT,
    LIVENESS_S,
    MAX_MESSAGE_CHARS,
    MAX_PAYLOAD_BYTES,
    REJECT_LOG_INTERVAL_S,
    STREAM_OPENING,
    LogFilter,
    LogHub,
    LogsUnavailableError,
    TooManyStreamsError,
    clean_text,
    parse_payload,
)
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.logs import LOGS_CHANNEL

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


def payload(
    message: object = "Recording started",
    *,
    service: str = "recorder",
    instance_id: str = "0869-0389-1",
    level: object = "info",
    timestamp: object = "2026-12-06T09:59:58.123456Z",
    **extra: object,
) -> str:
    """One message as the Controller's log forwarder publishes it."""
    return json.dumps(
        {
            "service": service,
            "instance_id": instance_id,
            "container_name": f"silvasonic-{service}-{instance_id}",
            "level": level,
            "message": message,
            "timestamp": timestamp,
            **extra,
        }
    )


def line_of(data: str) -> v1.LogLine:
    """The LogLine of ``data``, which must be one."""
    line = parse_payload(data, NOW)
    assert line is not None
    return line


# --- Fakes -----------------------------------------------------------------


class FakePubSub:
    """A subscription whose messages the test hands over with :meth:`send`."""

    def __init__(self, refuse: Exception | None = None, *, answers_pings: bool = True) -> None:
        """A subscription; with ``refuse``, one whose subscribe fails.

        ``None`` handed over with :meth:`send` reads as a silent interval.
        A ping is answered with a ``pong`` message, or, without
        ``answers_pings``, with another silent interval.
        """
        self.refuse = refuse
        self.answers_pings = answers_pings
        self.pings = 0
        self.channels: tuple[str, ...] = ()
        self.closed = False
        self.inbox: asyncio.Queue[object] = asyncio.Queue()
        self.idle = asyncio.Event()

    async def subscribe(self, *channels: str) -> None:
        if self.refuse is not None:
            raise self.refuse
        self.channels = channels

    async def get_message(
        self, ignore_subscribe_messages: bool = False, timeout: float | None = 0.0
    ) -> object:
        if self.inbox.empty():
            self.idle.set()
        item = await self.inbox.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def ping(self, message: str | None = None) -> None:
        self.pings += 1
        answer = {"type": "pong", "channel": None, "data": message}
        self.inbox.put_nowait(answer if self.answers_pings else None)

    async def aclose(self) -> None:
        self.closed = True

    async def send(self, *items: object) -> None:
        """Hand ``items`` over and return once the hub has read them all."""
        self.idle.clear()
        for item in items:
            self.inbox.put_nowait(item)
        await self.idle.wait()


class FakeRedis:
    """A client that hands out one prepared subscription."""

    def __init__(self, pubsub: FakePubSub) -> None:
        """A client of ``pubsub``."""
        self._pubsub = pubsub
        self.closed = False

    def pubsub(self) -> FakePubSub:
        return self._pubsub

    async def aclose(self) -> None:
        self.closed = True


class FakeRedisFactory:
    """Hands out one client per connection attempt, in order."""

    def __init__(self, *pubsubs: FakePubSub) -> None:
        """One client per subscription in ``pubsubs``."""
        self.clients = [FakeRedis(p) for p in pubsubs]
        self.urls: list[str] = []

    def __call__(self, url: str) -> FakeRedis:
        self.urls.append(url)
        return self.clients[len(self.urls) - 1]


class Clock:
    """A monotonic clock the test moves."""

    def __init__(self) -> None:
        """Start at an arbitrary point."""
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def message(data: str | bytes) -> dict[str, Any]:
    """A Pub/Sub message on the logs channel."""
    return {"type": "message", "channel": LOGS_CHANNEL, "data": data}


@pytest.fixture
async def running() -> AsyncIterator[tuple[LogHub, FakePubSub]]:
    """A started hub on a fake subscription, stopped after the test."""
    pubsub = FakePubSub()
    hub = LogHub(
        "redis://fake", capacity=5, max_streams=2, queue_lines=3,
        retry_delays_s=(0.0,), client_factory=FakeRedisFactory(pubsub), clock=lambda: NOW,
    )  # fmt: skip
    await hub.start()
    await hub.wait_available()
    yield hub, pubsub
    await hub.stop()


# --- One line --------------------------------------------------------------


@pytest.mark.unit
class TestLogLine:
    """A forwarded payload becomes a LogLine, treated as data."""

    def test_structlog_line(self) -> None:
        """Level, time in UTC, component and context come from the payload."""
        line = line_of(payload(level="warning", timestamp="2026-12-06T10:59:58+01:00"))
        assert line.level == "warning"
        assert line.time == datetime(2026, 12, 6, 9, 59, 58, tzinfo=UTC)
        assert line.component_id == "recorder:0869-0389-1"
        assert line.message == "Recording started"
        assert line.fields == {
            "service": "recorder",
            "instance_id": "0869-0389-1",
            "container_name": "silvasonic-recorder-0869-0389-1",
        }
        assert json.loads(line.model_dump_json())["time"] == "2026-12-06T09:59:58Z"

    def test_singleton_worker_is_named_by_its_service(self) -> None:
        """A worker whose instance id is its service name has the plain id."""
        assert line_of(payload(service="birdnet", instance_id="birdnet")).component_id == "birdnet"

    def test_level_names_of_the_standard_library(self) -> None:
        """``warn``, ``exception`` and ``fatal`` take the contract's names; unknown is info."""
        assert line_of(payload(level="WARN")).level == "warning"
        assert line_of(payload(level="exception")).level == "error"
        assert line_of(payload(level="fatal")).level == "critical"
        assert line_of(payload(level="loud")).level == "info"

    def test_console_renderer_line(self) -> None:
        """A raw line of the console renderer gives its level; the prefix goes."""
        raw = "10:01:58 [error    ] recorder.ffmpeg_failed         code=1"
        line = line_of(payload(raw, level="raw"))
        assert line.level == "error"
        assert line.message == "recorder.ffmpeg_failed         code=1"
        assert line.fields["raw"] is True

    def test_raw_line_without_a_level(self) -> None:
        """A traceback line is ``info``, kept whole and marked raw."""
        line = line_of(payload("Traceback (most recent call last):", level="raw"))
        assert line.level == "info"
        assert line.message == "Traceback (most recent call last):"
        assert line.fields["raw"] is True

    def test_line_time_falls_back_to_the_reception(self) -> None:
        """A time that is not RFC 3339 is replaced by when the API read the line."""
        assert line_of(payload(timestamp="10:01:58")).time == NOW
        assert line_of(payload(timestamp=None)).time == NOW
        assert line_of(payload(timestamp="2026-12-06T09:00:00")).time == datetime(
            2026, 12, 6, 9, tzinfo=UTC
        )

    def test_time_whose_offset_overflows_falls_back_to_the_reception(self) -> None:
        """An offset that moves the time past year 1 or 9999 does not raise."""
        assert line_of(payload(timestamp="0001-01-01T00:00:00+01:00")).time == NOW
        assert line_of(payload(timestamp="9999-12-31T23:59:59-01:00")).time == NOW

    def test_level_of_another_scheme(self) -> None:
        """A numeric level (pino's ``30``) keeps the line: ``info``, the value in fields."""
        line = line_of(payload(level=30))
        assert line.level == "info"
        assert line.fields["level"] == "30"

    def test_control_characters_and_escapes_are_removed(self) -> None:
        """Terminal colours, bells and carriage returns do not reach a client."""
        line = line_of(payload("\x1b[31mred\x1b[0m\x07 done\r\n\tnext"))
        assert line.message == "red done\n\tnext"

    def test_c1_controls_and_bidirectional_overrides_are_removed(self) -> None:
        """An 8-bit CSI, zero-width characters and bidi overrides do not reach a client."""
        line = line_of(payload("\x9b31mred \u202eevil\u202c \u2066iso\u2069 zero\u200bwidth\ufeff"))
        assert line.message == "31mred evil iso zerowidth"

    def test_markup_stays_text(self) -> None:
        """HTML is not interpreted or escaped here: the client shows text as text."""
        assert line_of(payload("<script>alert(1)</script>")).message == (
            "<script>alert(1)</script>"
        )

    def test_url_credentials_are_masked(self) -> None:
        """A password in a URL never leaves the API."""
        line = line_of(payload("redis_connected url=redis://user:s3cret@redis:6379/0"))
        assert line.message == "redis_connected url=redis://***@redis:6379/0"
        assert "s3cret" not in line.model_dump_json()
        plain = line_of(payload("fetching https://example.org/a:b@c"))
        assert plain.message == "fetching https://example.org/a:b@c"

    def test_what_looks_like_a_secret_is_masked(self) -> None:
        """Best effort: user information, key=value secrets, bearer tokens, enc: values."""
        cases = {
            "postgres://u:p@ss@h/db": "postgres://***@h/db",
            "clone https://TOKEN123@github.com/x": "clone https://***@github.com/x",
            "login password=hunter2 user=kyell": "login password=*** user=kyell",
            'config {"token": "abc.def"}': 'config {"token": "***"}',
            "Authorization: Bearer eyJhbGciOi.x.y": "Authorization: ***",
            "sent bearer abcdefgh12345678": "sent bearer ***",
            "stored enc:QUJDREVGRw== ok": "stored enc:*** ok",
            "token_count=5 secretary=ok": "token_count=5 secretary=ok",
        }
        for raw, masked in cases.items():
            assert line_of(payload(raw)).message == masked, raw

    def test_a_pathological_line_is_cleaned_in_bounded_time(self) -> None:
        """A long run of dotted tokens is cut before any pattern reads it."""
        started = time.perf_counter()
        line = line_of(payload("a." * 32_000))
        assert time.perf_counter() - started < 0.5
        assert line.fields["truncated"] is True
        started = time.perf_counter()
        text, _ = clean_text("a." * 32_000 + "://x@" + "-a" * 16_000, 200_000)
        assert time.perf_counter() - started < 1.0
        assert len(text) > 90_000

    def test_long_message_is_cut_and_marked(self) -> None:
        """A message longer than the cap is cut, and the line says so."""
        line = line_of(payload("x" * (MAX_MESSAGE_CHARS + 50)))
        assert len(line.message) == MAX_MESSAGE_CHARS
        assert line.message.endswith("…")
        assert line.fields["truncated"] is True

    def test_non_text_message_and_context(self) -> None:
        """A structured event becomes JSON text; logger and exception are kept, capped."""
        line = line_of(payload({"a": 1}, logger="silvasonic.recorder", exc_info="E" * 5000))
        assert line.message == '{"a": 1}'
        assert line.fields["logger"] == "silvasonic.recorder"
        assert len(line.fields["exc_info"]) <= 1000

    def test_what_is_not_a_log_line_is_dropped(self) -> None:
        """Broken JSON, a missing service or an oversized payload gives no line."""
        assert parse_payload("{not json", NOW) is None
        assert parse_payload(json.dumps({"message": "x"}), NOW) is None
        assert parse_payload(json.dumps([1, 2]), NOW) is None
        assert parse_payload(payload("x" * MAX_PAYLOAD_BYTES), NOW) is None
        assert parse_payload(payload("café").encode(), NOW) is not None


@pytest.mark.unit
class TestLogFilter:
    """Which lines a reader wants."""

    def test_min_level(self) -> None:
        """Lines below the level are left out."""
        wanted = LogFilter(min_level="warning")
        assert not wanted.matches(line_of(payload(level="info")))
        assert wanted.matches(line_of(payload(level="warning")))
        assert wanted.matches(line_of(payload(level="critical")))

    def test_component_and_its_instances(self) -> None:
        """``recorder`` matches every Recorder, not a service that only starts alike."""
        wanted = LogFilter(components=("recorder",))
        assert wanted.matches(line_of(payload()))
        assert not wanted.matches(line_of(payload(service="recorderx", instance_id="recorderx")))
        assert not wanted.matches(line_of(payload(service="bats", instance_id="bats")))
        exact = LogFilter(components=("recorder:0869-0389-1", "bats"))
        assert exact.matches(line_of(payload()))
        assert exact.matches(line_of(payload(service="bats", instance_id="bats")))
        assert not exact.matches(line_of(payload(instance_id="other")))


# --- The hub ---------------------------------------------------------------


@pytest.mark.unit
class TestLogHub:
    """The ring buffer and the streams."""

    async def test_unavailable_before_the_subscription(self) -> None:
        """Before it subscribed, the hub answers neither reads nor streams."""
        hub = LogHub("redis://fake")
        with pytest.raises(LogsUnavailableError):
            hub.recent()
        with pytest.raises(LogsUnavailableError):
            hub.open_stream(LogFilter())

    async def test_ring_buffer_keeps_the_newest_lines(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """The buffer never grows past its capacity; the oldest lines go first."""
        hub, pubsub = running
        await pubsub.send(*(message(payload(f"line {i}")) for i in range(8)))
        kept = hub.recent()
        assert [entry.line.message for entry in kept] == [f"line {i}" for i in range(3, 8)]
        assert [entry.seq for entry in kept] == [4, 5, 6, 7, 8]

    async def test_other_messages_are_ignored_or_counted(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """A subscribe confirmation is skipped; a payload of another shape is counted."""
        hub, pubsub = running
        await pubsub.send(
            {"type": "subscribe", "channel": LOGS_CHANNEL, "data": 1},
            message(b"{not json"),
            message(payload().encode()),
        )
        assert [entry.line.message for entry in hub.recent()] == ["Recording started"]
        assert hub.rejected == 1

    async def test_stream_cap(self, running: tuple[LogHub, FakePubSub]) -> None:
        """One stream more than allowed is refused; a closed one frees its place."""
        hub, _ = running
        first = hub.open_stream(LogFilter())
        hub.open_stream(LogFilter())
        with pytest.raises(TooManyStreamsError):
            hub.open_stream(LogFilter())
        first.close()
        first.close()  # idempotent
        assert hub.stream_count == 1
        hub.open_stream(LogFilter())
        assert hub.stream_count == 2

    async def test_streams_get_what_they_filter_for(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """A line reaches only the streams whose filter it passes."""
        hub, pubsub = running
        errors = hub.open_stream(LogFilter(min_level="error"))
        bats = hub.open_stream(LogFilter(components=("bats",)))
        await pubsub.send(
            message(payload("ok")),
            message(payload("broken", level="error")),
            message(payload("call", service="bats", instance_id="bats")),
        )
        assert messages_of(errors) == ["broken"]
        assert messages_of(bats) == ["call"]

    async def test_a_line_is_serialised_once_for_every_stream(
        self, running: tuple[LogHub, FakePubSub], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two streams that want a line share its bytes; none wanting it costs nothing."""
        hub, pubsub = running
        calls: list[v1.LogLine] = []
        real = logs_module.sse_message

        def counting(line: v1.LogLine) -> bytes:
            calls.append(line)
            return real(line)

        monkeypatch.setattr(logs_module, "sse_message", counting)
        first = hub.open_stream(LogFilter())
        second = hub.open_stream(LogFilter())
        await pubsub.send(message(payload("shared")))
        assert len(calls) == 1
        assert drain_one(first) is drain_one(second)
        first.close()
        second.close()
        await pubsub.send(message(payload("nobody")))
        assert len(calls) == 1

    async def test_a_slow_stream_loses_lines_not_memory(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """A full queue drops lines and heartbeats, but the end still arrives."""
        hub, pubsub = running
        stream = hub.open_stream(LogFilter())
        await pubsub.send(*(message(payload(f"line {i}")) for i in range(5)))
        hub.beat()
        assert stream.queue.qsize() == 3
        assert stream.dropped == 2
        hub.end_streams()
        items = list(drain(stream))
        assert items[-1] is END
        assert len(items) == 3

    async def test_heartbeat_reaches_every_stream(self, running: tuple[LogHub, FakePubSub]) -> None:
        """One beat puts one heartbeat into each open stream."""
        hub, _ = running
        streams = [hub.open_stream(LogFilter()), hub.open_stream(LogFilter())]
        hub.beat()
        assert [list(drain(s)) for s in streams] == [[HEARTBEAT], [HEARTBEAT]]

    async def test_end_streams_on_shutdown(self, running: tuple[LogHub, FakePubSub]) -> None:
        """Ending for shutdown ends every stream and opens no new one."""
        hub, _ = running
        stream = hub.open_stream(LogFilter())
        hub.end_streams()
        assert list(drain(stream)) == [END]
        assert hub.stream_count == 0
        assert not hub.available
        with pytest.raises(LogsUnavailableError):
            hub.open_stream(LogFilter())


def drain(stream: Any) -> Iterator[Any]:
    """What a stream's queue holds now."""
    while not stream.queue.empty():
        yield stream.queue.get_nowait()


def drain_one(stream: Any) -> Any:
    """The one item a stream's queue holds."""
    items = list(drain(stream))
    assert len(items) == 1
    return items[0]


def messages_of(stream: Any) -> list[str]:
    """The messages of the lines a stream's queue holds now, in order."""
    return [json.loads(item[len(b"data: ") :])["message"] for item in drain(stream)]


@pytest.mark.unit
class TestLogStreamEvents:
    """The bytes of one stream."""

    async def test_events_until_the_end(self, running: tuple[LogHub, FakePubSub]) -> None:
        """Opening comment, a message per line, a comment per heartbeat, then the end."""
        hub, pubsub = running
        stream = hub.open_stream(LogFilter())
        events = stream.events()
        assert await anext(events) == STREAM_OPENING
        await pubsub.send(message(payload("hello <b>")))
        data = await anext(events)
        assert data.startswith(b"data: ") and data.endswith(b"\n\n")
        assert b"\n" not in data[:-2]
        assert json.loads(data[6:])["message"] == "hello <b>"
        hub.beat()
        assert await anext(events) == HEARTBEAT_COMMENT
        hub.end_streams()
        with pytest.raises(StopAsyncIteration):
            await anext(events)
        assert hub.stream_count == 0

    async def test_queued_lines_go_out_as_one_chunk(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """What piled up while the client was written to goes out in one write."""
        hub, pubsub = running
        stream = hub.open_stream(LogFilter())
        events = stream.events()
        assert await anext(events) == STREAM_OPENING
        await pubsub.send(message(payload("one")), message(payload("two")))
        hub.beat()
        chunk = await anext(events)
        parts = chunk.split(b"\n\n")
        assert [json.loads(part[6:])["message"] for part in parts[:2]] == ["one", "two"]
        assert parts[2] + b"\n\n" == HEARTBEAT_COMMENT
        hub.end_streams()
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    async def test_a_client_that_goes_away_releases_the_stream(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """Closing the iteration mid-stream (a disconnect) leaves the hub."""
        hub, _ = running
        stream = hub.open_stream(LogFilter())
        events = stream.events()
        await anext(events)
        assert hub.stream_count == 1
        await events.aclose()
        assert hub.stream_count == 0


@pytest.mark.unit
class TestLogHubSource:
    """The subscription: up, down, back, stopped."""

    async def test_subscribes_to_the_logs_channel(self, running: tuple[LogHub, FakePubSub]) -> None:
        """The hub subscribes once, to the forwarder's channel."""
        hub, pubsub = running
        assert pubsub.channels == (LOGS_CHANNEL,)
        assert hub.available

    async def test_redis_away_ends_streams_and_reconnects(self) -> None:
        """A lost connection makes the hub unavailable, ends streams, and it comes back."""
        first, refused, second = FakePubSub(), FakePubSub(ConnectionError("refused")), FakePubSub()
        factory = FakeRedisFactory(first, refused, second)
        hub = LogHub("redis://fake", retry_delays_s=(0.0,), client_factory=factory)
        await hub.start()
        try:
            await hub.wait_available()
            stream = hub.open_stream(LogFilter())
            first.inbox.put_nowait(ConnectionError("gone"))
            await hub.wait_available(False)
            assert list(drain(stream)) == [END]
            assert hub.stream_count == 0
            with pytest.raises(LogsUnavailableError):
                hub.recent()
            await hub.wait_available()
            await second.send(message(payload()))
            assert len(hub.recent()) == 1
            assert first.closed and refused.closed
            assert factory.clients[0].closed and factory.clients[1].closed
            assert factory.urls == ["redis://fake"] * 3
        finally:
            await hub.stop()

    async def test_a_bad_message_costs_only_that_message(
        self, running: tuple[LogHub, FakePubSub], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An error while reading one message neither ends the streams nor the subscription."""
        hub, pubsub = running
        real_parse = logs_module.parse_payload

        def parse(data: str | bytes, received: datetime) -> v1.LogLine | None:
            if b"boom" in (data if isinstance(data, bytes) else data.encode()):
                raise RuntimeError("a bug in reading one line")
            return real_parse(data, received)

        monkeypatch.setattr(logs_module, "parse_payload", parse)
        stream = hub.open_stream(LogFilter())
        await pubsub.send(
            message(payload("boom")),
            message(payload(timestamp="0001-01-01T00:00:00+01:00")),
            message(payload("after")),
        )
        assert hub.available
        assert hub.stream_count == 1
        assert hub.rejected == 1
        assert messages_of(stream) == ["Recording started", "after"]

    async def test_rejections_are_warned_at_a_bounded_rate(self) -> None:
        """Many bad messages give one warning per interval, with the count."""
        clock = Clock()
        pubsub = FakePubSub()
        hub = LogHub("redis://fake", client_factory=FakeRedisFactory(pubsub), monotonic=clock)
        await hub.start()
        try:
            await hub.wait_available()
            with structlog.testing.capture_logs() as logged:
                await pubsub.send(*(message(b"{not json") for _ in range(50)))
                clock.now += REJECT_LOG_INTERVAL_S
                await pubsub.send(message(b"{not json"))
            warnings = [event for event in logged if event["event"] == "api.log_lines_rejected"]
            assert [w["since_last_warning"] for w in warnings] == [1, 50]
            assert hub.rejected == 51
        finally:
            await hub.stop()

    async def test_a_silent_connection_is_asked_and_stays(
        self, running: tuple[LogHub, FakePubSub]
    ) -> None:
        """After a silent interval the hub pings; an answer keeps it available."""
        hub, pubsub = running
        await pubsub.send(None)
        assert pubsub.pings == 1
        assert hub.available
        await pubsub.send(message(payload()))
        assert len(hub.recent()) == 1

    async def test_a_silent_connection_that_does_not_answer_is_dropped(self) -> None:
        """No answer to the ping is a lost connection: streams end, the hub reconnects."""
        silent, second = FakePubSub(answers_pings=False), FakePubSub()
        factory = FakeRedisFactory(silent, second)
        hub = LogHub("redis://fake", retry_delays_s=(0.0,), client_factory=factory)
        await hub.start()
        try:
            await hub.wait_available()
            stream = hub.open_stream(LogFilter())
            silent.inbox.put_nowait(None)
            await hub.wait_available(False)
            assert list(drain(stream)) == [END]
            await hub.wait_available()
            assert silent.closed
            assert len(factory.urls) == 2
        finally:
            await hub.stop()

    async def test_lines_not_confirmed_live_are_not_served(self) -> None:
        """Without an answer from Redis for too long, the lines count as not live."""
        clock = Clock()
        pubsub = FakePubSub()
        hub = LogHub("redis://fake", client_factory=FakeRedisFactory(pubsub), monotonic=clock)
        await hub.start()
        try:
            await hub.wait_available()
            clock.now += LIVENESS_S + 1
            assert not hub.available
            with pytest.raises(LogsUnavailableError):
                hub.recent()
            with pytest.raises(LogsUnavailableError):
                hub.open_stream(LogFilter())
            await pubsub.send(message(payload()))
            assert hub.available
        finally:
            await hub.stop()

    async def test_a_client_that_cannot_be_made_is_an_outage(self) -> None:
        """A URL redis-py refuses is reported and retried; stopping still works."""
        pubsub = FakePubSub()
        calls: list[str] = []

        def factory(url: str) -> FakeRedis:
            calls.append(url)
            if len(calls) == 1:
                raise ValueError("Redis URL must specify one of the following schemes")
            return FakeRedis(pubsub)

        hub = LogHub("redis://fake", retry_delays_s=(0.0,), client_factory=factory)
        await hub.start()
        try:
            await hub.wait_available(False)
            await hub.wait_available()
            assert len(calls) == 2
        finally:
            await hub.stop()

    async def test_stop_closes_the_subscription(self) -> None:
        """Stopping cancels the read and closes subscription and client."""
        pubsub = FakePubSub()
        factory = FakeRedisFactory(pubsub)
        hub = LogHub("redis://fake", client_factory=factory)
        await hub.start()
        await hub.start()  # a second start changes nothing
        await hub.wait_available()
        stream = hub.open_stream(LogFilter())
        await hub.stop()
        assert pubsub.closed
        assert factory.clients[0].closed
        assert list(drain(stream)) == [END]
        assert not hub.available


# --- The routes ------------------------------------------------------------


@pytest.fixture
async def api(
    running: tuple[LogHub, FakePubSub], tmp_path: Path
) -> AsyncIterator[tuple[httpx.AsyncClient, LogHub, FakePubSub]]:
    """The API with the running hub, without a lifespan."""
    hub, pubsub = running
    app = create_app(
        engine=create_station_engine(tmp_path / "unused.db", read_only=True), log_hub=hub
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
        yield client, hub, pubsub


@pytest.mark.unit
class TestLogRoutes:
    """``GET /logs`` and the refusals of ``GET /logs/stream``."""

    async def test_recent_lines_newest_first_with_paging(
        self, api: tuple[httpx.AsyncClient, LogHub, FakePubSub]
    ) -> None:
        """Pages run from the newest line back; the cursor continues where one ended."""
        client, _, pubsub = api
        await pubsub.send(*(message(payload(f"line {i}")) for i in range(4)))
        first = (await client.get("/api/v1/logs", params={"limit": 3})).json()
        assert [item["message"] for item in first["items"]] == ["line 3", "line 2", "line 1"]
        rest = (
            await client.get("/api/v1/logs", params={"limit": 3, "cursor": first["next_cursor"]})
        ).json()
        assert [item["message"] for item in rest["items"]] == ["line 0"]
        assert rest["next_cursor"] is None

    async def test_filters(self, api: tuple[httpx.AsyncClient, LogHub, FakePubSub]) -> None:
        """Component, level, text and time narrow the lines."""
        client, _, pubsub = api
        await pubsub.send(
            message(payload("Segment written", timestamp="2026-12-06T09:00:00Z")),
            message(payload("Disk FULL", level="error", timestamp="2026-12-06T09:30:00Z")),
            message(payload("call", service="bats", instance_id="bats")),
        )

        async def messages(**params: str) -> list[str]:
            response = await client.get("/api/v1/logs", params=params)
            assert response.status_code == 200, response.text
            return [item["message"] for item in response.json()["items"]]

        assert await messages(component_id="bats") == ["call"]
        assert await messages(component_id="recorder,bats") == [
            "call",
            "Disk FULL",
            "Segment written",
        ]
        assert await messages(min_level="error") == ["Disk FULL"]
        assert await messages(q="disk full") == ["Disk FULL"]
        assert await messages(**{"from": "2026-12-06T09:00:00Z", "to": "2026-12-06T09:30:00Z"}) == [
            "Segment written"
        ]

    async def test_invalid_parameters(
        self, api: tuple[httpx.AsyncClient, LogHub, FakePubSub]
    ) -> None:
        """A level outside the contract, a page too large or a reversed range is 422."""
        client, _, _ = api
        too_many = ",".join(f"recorder:{i}" for i in range(21))
        for params in (
            {"min_level": "loud"},
            {"limit": 501},
            {"q": "x" * 201},
            {"from": "2026-12-06T10:00:00Z", "to": "2026-12-06T09:00:00Z"},
            {"cursor": "not-a-cursor"},
            {"component_id": too_many},
            {"component_id": "r" * 201},
        ):
            response = await client.get("/api/v1/logs", params=params)
            assert response.status_code == 422, params
            assert response.json()["code"] == "validation_failed"
        for params in ({"min_level": "loud"}, {"component_id": too_many}):
            response = await client.get("/api/v1/logs/stream", params=params)
            assert response.status_code == 422, params
        twenty = ",".join(f"recorder:{i}" for i in range(20))
        assert (
            await client.get("/api/v1/logs", params={"component_id": twenty})
        ).status_code == 200

    async def test_unavailable_is_503_with_retry_after(
        self, api: tuple[httpx.AsyncClient, LogHub, FakePubSub]
    ) -> None:
        """While the lines cannot be read both operations say so, never 500."""
        client, hub, _ = api
        hub.end_streams()  # the hub is closing: as unavailable as Redis away
        for path in ("/api/v1/logs", "/api/v1/logs/stream"):
            response = await client.get(path)
            assert response.status_code == 503, path
            assert response.json()["code"] == "log_source_unavailable"
            assert response.headers["retry-after"] == "5"
            assert response.headers["content-type"] == "application/problem+json"

    async def test_too_many_streams_is_429(
        self, api: tuple[httpx.AsyncClient, LogHub, FakePubSub]
    ) -> None:
        """With every place taken, one more stream is refused with Retry-After."""
        client, hub, _ = api
        hub.open_stream(LogFilter())
        hub.open_stream(LogFilter())
        response = await client.get("/api/v1/logs/stream")
        assert response.status_code == 429
        assert response.json()["code"] == "rate_limited"
        assert response.headers["retry-after"] == "30"


# --- The contract ----------------------------------------------------------

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"


def null_keys(node: object, path: str = "") -> Iterator[str]:
    """The paths of every key whose value is null.

    In a YAML flow mapping an unquoted comma ends the value, and the rest of
    the text becomes a key of its own without a value.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if value is None and key != "default":
                yield f"{path}/{key}"
            yield from null_keys(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from null_keys(value, f"{path}/{index}")


@pytest.mark.unit
def test_the_contracts_log_entries_parse_as_written() -> None:
    """No description of the log operations and schemas is cut by a comma."""
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    entries = {
        "/logs": contract["paths"]["/logs"],
        "/logs/stream": contract["paths"]["/logs/stream"],
        "LogLine": contract["components"]["schemas"]["LogLine"],
        "LogLinePage": contract["components"]["schemas"]["LogLinePage"],
        "LogSourceUnavailable": contract["components"]["responses"]["LogSourceUnavailable"],
    }
    assert [key for name, entry in entries.items() for key in null_keys(entry, name)] == []
