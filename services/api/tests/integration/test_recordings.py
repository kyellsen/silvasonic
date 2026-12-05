"""Integration tests: GET /recordings and /recordings/{recording_id}."""

from datetime import timedelta
from typing import Any

import httpx
import pytest

from ._factories import T0, Station, detection, microphone, recording, species


@pytest.mark.integration
class TestRecordings:
    """Recorded segments with filters, sorting and cursor paging."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No recordings, one empty page."""
        response = await client.get("/api/v1/recordings")
        assert (response.status_code, response.json()) == (200, {"items": [], "next_cursor": None})

    async def test_representation(self, client: httpx.AsyncClient, station: Station) -> None:
        """Streams become files with URLs; analysis follows the enabled modules."""
        await station.modules(birdnet=True)
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Blackbird", "de": "Amsel"})
        rec = recording(
            mic,
            analysis_state={
                "birdnet": {
                    "state": "done",
                    "finished_at": "2026-11-09T06:01:00Z",
                    "detection_count": 1,
                }
            },
        )
        await station.add(mic, blackbird)
        await station.add(rec)
        await station.detect(detection(rec, blackbird))

        response = await client.get(f"/api/v1/recordings/{rec.id}")
        assert response.status_code == 200
        body = response.json()
        assert body["started_at"] == "2026-11-09T06:00:00Z"
        assert body["raw"] == {
            "available": True,
            "size_bytes": 7_680_044,
            "sample_rate_hz": 384000,
            "audio_url": f"/api/v1/recordings/{rec.id}/audio?stream=raw",
        }
        assert body["processed"]["sample_rate_hz"] == 48000
        assert body["analysis"] == {
            "birdnet": {
                "state": "done",
                "reason": None,
                "finished_at": "2026-11-09T06:01:00Z",
                "detection_count": 1,
            }
        }
        assert body["detection_count"] == 1
        assert body["deleted_at"] is None

    async def test_deleted_recordings(self, client: httpx.AsyncClient, station: Station) -> None:
        """Deleted audio is hidden by default, listed with ``only``/``include``."""
        mic = microphone()
        kept = recording(mic, T0)
        gone = recording(
            mic,
            T0 + timedelta(seconds=10),
            deleted_at=T0 + timedelta(days=1),
            deletion_reason="retention",
            processed_path=None,
        )
        await station.add(mic)
        await station.add(kept, gone)

        ids = await _ids(client)
        assert ids == [str(kept.id)]
        assert await _ids(client, deleted="only") == [str(gone.id)]
        assert await _ids(client, deleted="include") == [str(gone.id), str(kept.id)]

        body = (await client.get(f"/api/v1/recordings/{gone.id}")).json()
        assert body["raw"]["available"] is False
        assert body["raw"]["audio_url"] is None
        assert body["processed"] is None
        assert body["deletion_reason"] == "retention"

    async def test_filters(self, client: httpx.AsyncClient, station: Station) -> None:
        """Microphone, window, detections, upload and clock filters."""
        first, second = microphone(), microphone()
        blackbird = species("Turdus merula", {"en": "Blackbird"})
        early = recording(first, T0, uploaded_at=T0 + timedelta(hours=1))
        late = recording(first, T0 + timedelta(hours=2), clock_synced=False)
        other = recording(second, T0 + timedelta(hours=1))
        await station.add(first, second, blackbird)
        await station.add(early, late, other)
        await station.detect(detection(late, blackbird))

        assert await _ids(client, microphone_id=str(second.id)) == [str(other.id)]
        window = {"from": "2026-11-09T06:30:00Z", "to": "2026-11-09T08:00:00Z"}
        assert await _ids(client, **window) == [str(other.id)]  # ``to`` is exclusive
        window["to"] = "2026-11-09T08:00:00.000001Z"
        assert await _ids(client, **window) == [str(late.id), str(other.id)]
        assert await _ids(client, has_detections="true") == [str(late.id)]
        assert await _ids(client, has_detections="false") == [str(other.id), str(early.id)]
        assert await _ids(client, uploaded="true") == [str(early.id)]
        assert await _ids(client, uploaded="false") == [str(late.id), str(other.id)]
        assert await _ids(client, clock_synced="false") == [str(late.id)]
        assert await _ids(client, sort="started_at") == [
            str(early.id),
            str(other.id),
            str(late.id),
        ]

    async def test_paging_walks_every_recording_once(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Pages of two over five recordings: every one exactly once, in order."""
        mic = microphone()
        rows = [recording(mic, T0 + timedelta(seconds=10 * i)) for i in range(5)]
        await station.add(mic)
        await station.add(*rows)

        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            body = (await client.get("/api/v1/recordings", params=params)).json()
            seen += [item["id"] for item in body["items"]]
            pages += 1
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert pages == 3
        assert seen == [str(row.id) for row in reversed(rows)]

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({"limit": 501}, "limit"),
            ({"limit": "many"}, "limit"),
            ({"sort": "duration"}, "sort"),
            ({"deleted": "never"}, "deleted"),
            ({"from": "2026-11-09T06:00:00"}, "from"),
            ({"microphone_id": "teich"}, "microphone_id"),
            ({"cursor": "garbage"}, "cursor"),
            ({"from": "2026-11-10T00:00:00Z", "to": "2026-11-09T00:00:00Z"}, "to"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """Each invalid parameter is a 422 problem that names it."""
        response = await client.get("/api/v1/recordings", params=params)
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "validation_failed"
        assert [error["pointer"] for error in body["errors"]] == [pointer]

    async def test_cursor_of_another_sort_is_refused(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A cursor is only valid with the sort it was made for."""
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0), recording(mic, T0 + timedelta(seconds=10)))
        cursor = (await client.get("/api/v1/recordings", params={"limit": 1})).json()["next_cursor"]
        response = await client.get(
            "/api/v1/recordings", params={"limit": 1, "cursor": cursor, "sort": "started_at"}
        )
        assert response.status_code == 422
        assert response.json()["errors"][0]["code"] == "invalid_cursor"

    async def test_unknown_and_malformed_id(self, client: httpx.AsyncClient) -> None:
        """404 for an unknown UUID, 422 for something that is none."""
        missing = await client.get("/api/v1/recordings/0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
        malformed = await client.get("/api/v1/recordings/latest")
        assert malformed.status_code == 422


async def _ids(client: httpx.AsyncClient, **params: Any) -> list[str]:
    response = await client.get("/api/v1/recordings", params=params)
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]
