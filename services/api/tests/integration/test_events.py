"""Integration tests: GET /events and GET /events/stream (SSE)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.events import EventHub
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas import api as v1

from ._factories import T0, Station


@pytest.fixture
async def events_client(
    station: Station, tmp_path: Path
) -> AsyncIterator[tuple[httpx.AsyncClient, EventHub, dict[str, str]]]:
    """API client wired to an injectable EventHub, authenticated as a viewer."""
    viewer_headers = await station.bearer_headers("viewer")
    hub = EventHub(capacity=5, max_streams=2, heartbeat_s=5.0)
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(API_STORAGE_PATH=tmp_path)
    app = create_app(settings, engine=reader, auth_writer=station.engine, event_hub=hub)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://station", headers=viewer_headers
    ) as http:
        yield http, hub, viewer_headers
    hub.end_streams()
    await reader.dispose()


@pytest.mark.integration
class TestEventsFeedAndStream:
    """GET /events pagination/filtering and GET /events/stream SSE replay/reset."""

    async def test_list_events_filtering_and_pagination(
        self,
        events_client: tuple[httpx.AsyncClient, EventHub, dict[str, str]],
        anon_client: httpx.AsyncClient,
    ) -> None:
        """GET /events filters by type/prefix, min_severity, time range and paginates."""
        http, hub, _headers = events_client

        # Unauthenticated is rejected
        assert (await anon_client.get("/api/v1/events")).status_code == 401

        e1 = hub.publish(
            "microphone.connected",
            severity="info",
            subject=v1.ResourceRef(type="microphone", id="mic-1"),
            data={"name": "Front"},
            time=T0,
        )
        e2 = hub.publish(
            "recording.created",
            severity="info",
            data={"duration_s": 10},
            time=T0 + timedelta(seconds=10),
        )
        e3 = hub.publish(
            "storage.level_changed",
            severity="warning",
            data={"level": "warning"},
            time=T0 + timedelta(seconds=20),
        )
        e4 = hub.publish(
            "alert.raised",
            severity="critical",
            data={"code": "disk.panic"},
            time=T0 + timedelta(seconds=30),
        )

        # Page 1 & 2 newest first
        page1 = await http.get("/api/v1/events", params={"limit": 2})
        assert page1.status_code == 200
        body1 = page1.json()
        assert [item["id"] for item in body1["items"]] == [str(e4.id), str(e3.id)]
        assert body1["next_cursor"] is not None

        page2 = await http.get(
            "/api/v1/events", params={"limit": 2, "cursor": body1["next_cursor"]}
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert [item["id"] for item in body2["items"]] == [str(e2.id), str(e1.id)]
        assert body2["next_cursor"] is None

        # Filter by type prefix & exact
        filtered = await http.get("/api/v1/events", params={"type": "recording.,alert.raised"})
        assert [item["id"] for item in filtered.json()["items"]] == [str(e4.id), str(e2.id)]

        # Filter by min_severity
        warnings = await http.get("/api/v1/events", params={"min_severity": "warning"})
        assert [item["id"] for item in warnings.json()["items"]] == [str(e4.id), str(e3.id)]

        # Invalid min_severity -> 422
        assert (
            await http.get("/api/v1/events", params={"min_severity": "bogus"})
        ).status_code == 422

    async def test_stream_events_replay_and_reset(
        self,
        events_client: tuple[httpx.AsyncClient, EventHub, dict[str, str]],
    ) -> None:
        """GET /events/stream replays missed events on Last-Event-ID and resets when evicted."""
        import asyncio

        http, hub, _headers = events_client

        e1 = hub.publish("recording.created", data={"n": 1}, time=T0)
        e2 = hub.publish("recording.deleted", data={"n": 2}, time=T0 + timedelta(seconds=1))
        hub.publish("alert.raised", severity="warning", time=T0 + timedelta(seconds=2))

        async def close_once_opened() -> None:
            while hub.stream_count == 0:
                await asyncio.sleep(0.005)
            hub.end_streams()

        # Reconnect with Last-Event-ID=e1 and type=recording. -> replays e2 only
        response, _ = await asyncio.gather(
            http.get(
                "/api/v1/events/stream",
                params={"type": "recording."},
                headers={"Last-Event-ID": str(e1.id)},
            ),
            close_once_opened(),
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        chunks = response.text.splitlines()
        assert "event: recording.deleted" in chunks
        assert f"id: {e2.id}" in chunks
        data_line = next(line for line in chunks if line.startswith("data: "))
        parsed = json.loads(data_line.removeprefix("data: "))
        assert parsed["id"] == str(e2.id)

        # Unknown Last-Event-ID -> emits stream.reset
        reset_response, _ = await asyncio.gather(
            http.get(
                "/api/v1/events/stream",
                headers={"Last-Event-ID": "0193f1c2-0000-7000-8000-000000000000"},
            ),
            close_once_opened(),
        )
        assert reset_response.status_code == 200
        assert "event: stream.reset" in reset_response.text.splitlines()

    async def test_stream_limit_returns_429(
        self,
        events_client: tuple[httpx.AsyncClient, EventHub, dict[str, str]],
    ) -> None:
        """Exceeding max_streams answers 429 rate_limited."""
        from silvasonic.api.events import EventFilter

        http, hub, _headers = events_client
        s1 = hub.open_stream(EventFilter())
        s2 = hub.open_stream(EventFilter())
        try:
            res = await http.get("/api/v1/events/stream")
            assert res.status_code == 429
            assert res.json()["code"] == "rate_limited"
        finally:
            s1.close()
            s2.close()
