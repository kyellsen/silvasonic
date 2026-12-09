"""Unit tests for the station event hub and SSE framing."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from silvasonic.api.events import (
    EventFilter,
    EventHub,
    TooManyEventStreamsError,
    format_sse,
)
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1


@pytest.mark.unit
class TestEventFilter:
    """Filtering by event type (exact or prefix) and minimum severity."""

    def _event(self, event_type: str, severity: v1.Severity = "info") -> v1.Event:
        return v1.Event(
            id=uuid7(),
            type=event_type,
            time=datetime(2026, 12, 9, 12, 0, tzinfo=UTC),
            severity=severity,
            subject=None,
            data={},
        )

    def test_empty_filter_matches_everything(self) -> None:
        """An unconstrained filter accepts any event."""
        flt = EventFilter()
        assert flt.matches(self._event("recording.created", "info"))
        assert flt.matches(self._event("alert.raised", "critical"))

    def test_exact_and_prefix_type_matching(self) -> None:
        """A trailing dot matches a prefix; without it only the exact type matches."""
        flt = EventFilter(types=("recording.", "microphone.connected"))
        assert flt.matches(self._event("recording.created"))
        assert flt.matches(self._event("recording.deleted"))
        assert flt.matches(self._event("microphone.connected"))
        assert not flt.matches(self._event("microphone.disconnected"))
        assert not flt.matches(self._event("recordings.extra"))

    def test_min_severity_ordering(self) -> None:
        """Severity ranks info < warning < critical."""
        warn = EventFilter(min_severity="warning")
        assert not warn.matches(self._event("recording.created", "info"))
        assert warn.matches(self._event("storage.level_changed", "warning"))
        assert warn.matches(self._event("alert.raised", "critical"))


@pytest.mark.unit
class TestEventHub:
    """Ring buffer retention, SSE formatting, Last-Event-ID replay and stream limits."""

    def test_format_sse_matches_contract(self) -> None:
        """An SSE frame carries event:, id: and JSON data:."""
        event = v1.Event(
            id=uuid7(),
            type="microphone.connected",
            time=datetime(2026, 12, 9, 12, 0, tzinfo=UTC),
            severity="info",
            subject=v1.ResourceRef(type="microphone", id="mic-1"),
            data={"name": "Front"},
        )
        raw = format_sse(event).decode("utf-8")
        lines = raw.strip().splitlines()
        assert lines[0] == "event: microphone.connected"
        assert lines[1] == f"id: {event.id}"
        assert lines[2].startswith("data: ")
        payload = json.loads(lines[2].removeprefix("data: "))
        assert payload["id"] == str(event.id)
        assert payload["type"] == "microphone.connected"
        assert payload["subject"] == {"type": "microphone", "id": "mic-1"}

    def test_ring_buffer_eviction_and_newest_first(self) -> None:
        """Buffer retains at most capacity events and recent() returns newest first."""
        hub = EventHub(capacity=3)
        ids = [hub.publish(f"test.{i}").id for i in range(5)]
        recent = [entry.event.id for entry in hub.recent()]
        assert recent == [ids[4], ids[3], ids[2]]

    async def test_live_fanout_and_end_streams(self) -> None:
        """Published events reach matching open streams; end_streams closes them."""
        hub = EventHub(heartbeat_s=5.0)
        stream = hub.open_stream(EventFilter(types=("recording.",)))
        hub.publish("alert.raised", severity="warning")
        ev = hub.publish("recording.created", data={"count": 1})
        hub.end_streams()

        frames = [chunk async for chunk in stream.events()]
        assert len(frames) == 1
        text = frames[0].decode("utf-8")
        assert f"id: {ev.id}" in text
        assert "event: recording.created" in text

    async def test_last_event_id_replays_missed_events(self) -> None:
        """Reconnecting with a retained Last-Event-ID replays only newer matching events."""
        hub = EventHub(capacity=10, heartbeat_s=5.0)
        e1 = hub.publish("recording.created", data={"n": 1})
        hub.publish("alert.raised", severity="warning")
        e3 = hub.publish("recording.deleted", data={"n": 3})

        stream = hub.open_stream(EventFilter(types=("recording.",)), last_event_id=str(e1.id))
        hub.end_streams()
        frames = [chunk.decode("utf-8") async for chunk in stream.events()]
        assert len(frames) == 1
        assert f"id: {e3.id}" in frames[0]

    async def test_last_event_id_not_retained_emits_stream_reset(self) -> None:
        """An evicted or unknown Last-Event-ID starts the stream with stream.reset."""
        hub = EventHub(capacity=2, heartbeat_s=5.0)
        evicted = hub.publish("recording.created")
        hub.publish("recording.created")
        hub.publish("recording.created")

        stream = hub.open_stream(EventFilter(), last_event_id=str(evicted.id))
        hub.end_streams()
        frames = [chunk.decode("utf-8") async for chunk in stream.events()]
        assert len(frames) == 1
        assert "event: stream.reset" in frames[0]
        assert str(evicted.id) in frames[0]

    async def test_heartbeat_comment_sent_when_idle(self) -> None:
        """An idle stream yields a keep-alive comment line after heartbeat_s."""
        hub = EventHub(heartbeat_s=0.02)
        stream = hub.open_stream(EventFilter())
        gen = stream.events()
        first = await anext(gen)
        stream.close()
        await gen.aclose()
        assert first == b": keep-alive\n\n"

    def test_max_streams_enforced(self) -> None:
        """Opening more than max_streams raises TooManyEventStreamsError."""
        hub = EventHub(max_streams=2)
        s1 = hub.open_stream(EventFilter())
        s2 = hub.open_stream(EventFilter())
        with pytest.raises(TooManyEventStreamsError):
            hub.open_stream(EventFilter())
        s1.close()
        s2.close()
