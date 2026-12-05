"""Integration tests: GET /modules and GET /modules/{module_id}."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from silvasonic.core.database.models import Module

from ._factories import T0, StaticStatus, Station, heartbeat, microphone, recording

MODULES = "/api/v1/modules"

COUNTERS = {
    "backlog_pending": 9,
    "total_analyzed": 40,
    "total_detections": 3,
    "total_errors": 2,
    "avg_inference_ms": 812.5,
}


@pytest.mark.integration
class TestModules:
    """Switch, actual state and activity of every module the station can run."""

    async def test_list(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """An analyzer at work, the upload switched off, a module this API does not know."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.modules(birdnet=True, cloud_sync=False, future_thing=True)
        mic = microphone()
        await station.add(mic)
        done = {"birdnet": {"state": "done", "finished_at": "2026-11-09T06:01:00Z"}}
        await station.add(
            recording(mic, T0),
            recording(mic, T0 + timedelta(seconds=10)),
            recording(mic, T0 + timedelta(seconds=20), analysis_state=done),
        )
        status.beats = [
            heartbeat(
                "birdnet",
                components={"birdnet": {"healthy": True, "details": "ok"}},
                analysis=COUNTERS,
            ),
            heartbeat("processor"),
        ]
        body = (await client.get(MODULES)).json()
        assert body["next_cursor"] is None
        assert [item["id"] for item in body["items"]] == ["birdnet", "cloud_sync"]
        birdnet, cloud_sync = body["items"]
        assert {key: birdnet[key] for key in ("category", "available", "enabled", "state")} == {
            "category": "analysis",
            "available": True,
            "enabled": True,
            "state": "running",
        }
        assert birdnet["message"] == "ok"
        assert birdnet["activity"] == {
            "pending_count": 2,
            "processed_count": 40,
            "error_count": 2,
            "average_duration_ms": 812.5,
            "last_activity_at": None,
            "model_version": None,
        }
        assert (cloud_sync["category"], cloud_sync["enabled"]) == ("sync", False)
        assert (cloud_sync["state"], cloud_sync["message"]) == ("disabled", None)
        assert cloud_sync["activity"]["pending_count"] is None

        one = (await client.get(f"{MODULES}/birdnet")).json()
        assert one == birdnet
        for unknown in ("weather", "future_thing"):
            response = await client.get(f"{MODULES}/{unknown}")
            assert response.status_code == 404
            assert response.json()["code"] == "not_found"

    @pytest.mark.parametrize(
        ("switched", "available", "state", "message"),
        [
            (timedelta(minutes=1), True, "starting", None),
            (timedelta(hours=1), True, "failed", "no_heartbeat"),
            (timedelta(hours=1), False, "unknown", None),
        ],
        ids=["just-switched-on", "no-heartbeat", "heartbeats-unreadable"],
    )
    async def test_switched_on_without_heartbeat(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        switched: timedelta,
        available: bool,
        state: str,
        message: str | None,
    ) -> None:
        """Starting for a while after the switch, then failed; unknown while unreadable."""
        await station.identity(latitude=53.55, longitude=9.99)
        now = datetime.now(UTC)
        await station.add(Module(id="birdnet", enabled=True, updated_at=now - switched))
        status.available = available
        body = (await client.get(f"{MODULES}/birdnet")).json()
        assert (body["state"], body["message"]) == (state, message)

    async def test_switched_off_while_still_running(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A worker still beating after its switch went off shows what it does."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.modules(birdnet=False)
        status.beats = [
            heartbeat("birdnet", components={"birdnet": {"healthy": True, "details": "polling"}})
        ]
        body = (await client.get(f"{MODULES}/birdnet")).json()
        assert (body["enabled"], body["state"]) == (False, "idle")
        assert body["activity"]["pending_count"] is None  # nothing waits for it while off
