"""Integration tests: GET /microphones and /microphones/{microphone_id}."""

from datetime import timedelta

import httpx
import pytest

from ._factories import (
    T0,
    StaticStatus,
    Station,
    microphone,
    profile,
    recorder_heartbeat,
    recording,
)


@pytest.mark.integration
class TestMicrophones:
    """Microphones with capture configuration and recording state."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """A station that has seen no microphone lists none."""
        response = await client.get("/api/v1/microphones")
        assert (response.status_code, response.json()) == (200, {"items": [], "next_cursor": None})

    async def test_list_with_profile_and_last_segment(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A microphone shows its profile's capture settings and its latest segment."""
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        await station.add(recording(mic, T0), recording(mic, T0 + timedelta(seconds=10)))
        status.beats.append(recorder_heartbeat(mic, watchdog_restarts=1))

        response = await client.get("/api/v1/microphones")
        assert response.status_code == 200
        [item] = response.json()["items"]
        assert item["id"] == str(mic.id)
        assert item["capture"]["sample_rate_hz"] == 384000
        assert item["capture"]["segment_duration_s"] == 10
        assert item["recording"] == {
            "state": "recording",
            "last_segment_at": "2026-11-09T06:00:10Z",
            "segment_count": 42,
            "restart_count": 1,
            "restart_limit": 5,
            "failure_reason": None,
        }
        assert item["hardware"]["alsa_name"] == "UltraMic384K"

    async def test_recording_state_from_the_heartbeats(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Without a Recorder it failed; with a gave-up watchdog too; unknown without status."""
        await station.add(profile())
        silent = microphone(profile_slug="ultramic_384_evo")
        broken = microphone(profile_slug="ultramic_384_evo")
        bare = microphone()
        await station.add(silent, broken, bare)
        status.beats.append(
            recorder_heartbeat(
                broken, active=False, watchdog_giving_up=True, watchdog_last_failure="stall"
            )
        )

        response = await client.get("/api/v1/microphones")
        states = {
            item["id"]: (item["recording"]["state"], item["recording"]["failure_reason"])
            for item in response.json()["items"]
        }
        assert states == {
            str(silent.id): ("failed", "no_heartbeat"),
            str(broken.id): ("failed", "stall"),
            str(bare.id): ("failed", "no_profile"),
        }

        status.available = False
        response = await client.get(f"/api/v1/microphones/{silent.id}")
        assert response.json()["recording"] == {
            "state": "unknown",
            "last_segment_at": None,
            "failure_reason": None,
        }

    async def test_filters(self, client: httpx.AsyncClient, station: Station) -> None:
        """Enrollment and connection state filter the list."""
        pending = microphone(enrollment_state="pending")
        gone = microphone(connection_state="disconnected")
        await station.add(pending, gone)

        response = await client.get("/api/v1/microphones", params={"enrollment_state": "pending"})
        assert [item["id"] for item in response.json()["items"]] == [str(pending.id)]
        assert response.json()["items"][0]["recording"]["state"] == "stopped"
        response = await client.get(
            "/api/v1/microphones", params={"connection_state": "disconnected"}
        )
        assert [item["id"] for item in response.json()["items"]] == [str(gone.id)]

    async def test_invalid_filter(self, client: httpx.AsyncClient) -> None:
        """A state outside the enum is a 422 naming the parameter."""
        response = await client.get("/api/v1/microphones", params={"enrollment_state": "maybe"})
        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "enrollment_state"
        assert response.json()["errors"][0]["code"] == "not_allowed"

    async def test_get_one(self, client: httpx.AsyncClient, station: Station) -> None:
        """One microphone by id; without profile it has no capture configuration."""
        mic = microphone()
        await station.add(mic)
        response = await client.get(f"/api/v1/microphones/{mic.id}")
        assert response.status_code == 200
        assert response.json()["capture"] is None
        assert response.json()["recording"]["last_segment_at"] is None

    async def test_unknown_id(self, client: httpx.AsyncClient) -> None:
        """An id nobody has is a 404 problem."""
        response = await client.get("/api/v1/microphones/0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"

    async def test_malformed_id(self, client: httpx.AsyncClient) -> None:
        """An id that is no UUID is a 422, not a 404."""
        response = await client.get("/api/v1/microphones/teich")
        assert response.status_code == 422
        assert response.json()["errors"][0] == {
            "pointer": "microphone_id",
            "code": "invalid_format",
            "detail": response.json()["errors"][0]["detail"],
        }
