"""A report from the Station API: each part, or ``null`` (ADR-0047 §2.1)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.fleet_agent.collect import Collector, coarse, timeline_start

from ..conftest import PATHS, StationApi

NOW = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)


async def _collect(station_api: StationApi, now: datetime = NOW) -> dict[str, Any] | None:
    async with station_api.client() as client:
        return await Collector(client).collect(now)


@pytest.mark.unit
class TestParts:
    async def test_every_part_is_the_document_the_api_served(
        self, station_api: StationApi, example: dict[str, Any]
    ) -> None:
        parts = await _collect(station_api)

        assert parts is not None
        assert parts["status"] == example["status"]
        assert parts["microphones"] == example["microphones"]
        assert parts["storage"] == example["storage"]
        assert parts["detection_timeline"] == example["detection_timeline"]
        assert parts["alerts"] == example["alerts"]
        assert parts["station"]["id"] == example["station"]["id"]

    @pytest.mark.parametrize(
        "part", ["status", "microphones", "storage", "detection_timeline", "alerts"]
    )
    @pytest.mark.parametrize("failure", [500, 404, 0])
    async def test_a_part_that_cannot_be_read_is_null(
        self, station_api: StationApi, part: str, failure: int
    ) -> None:
        station_api.failing[part] = failure

        parts = await _collect(station_api)

        assert parts is not None
        assert parts[part] is None
        assert all(parts[other] is not None for other in PATHS if other != part)

    async def test_a_document_without_the_contracts_shape_is_null(
        self, station_api: StationApi
    ) -> None:
        station_api.documents["storage"] = {"used_percent": "much"}

        parts = await _collect(station_api)

        assert parts is not None and parts["storage"] is None

    async def test_a_status_without_the_contracts_shape_is_null(
        self, station_api: StationApi
    ) -> None:
        """``status`` is checked against ``StationStatus`` like every other part."""
        del station_api.documents["status"]["clock"]

        parts = await _collect(station_api)

        assert parts is not None and parts["status"] is None
        assert parts["storage"] is not None

    async def test_unknown_fields_pass_as_the_api_served_them(
        self, station_api: StationApi
    ) -> None:
        station_api.documents["storage"]["newer_field"] = 7

        parts = await _collect(station_api)

        assert parts is not None and parts["storage"]["newer_field"] == 7

    async def test_microphones_on_several_pages_are_read_whole(
        self, station_api: StationApi, example: dict[str, Any]
    ) -> None:
        first, second = example["microphones"]
        pages = iter(
            [{"items": [first], "next_cursor": "c2"}, {"items": [second], "next_cursor": None}]
        )
        original = station_api.handle

        def paged(request: Any) -> Any:
            if request.url.path == "/api/v1/microphones":
                import httpx

                station_api.requests.append(request)
                return httpx.Response(200, json=next(pages))
            return original(request)

        station_api.handle = paged  # a test seam
        parts = await _collect(station_api)

        assert parts is not None and parts["microphones"] == [first, second]
        assert station_api.asked("microphones")[1].url.params["cursor"] == "c2"

    async def test_malformed_alerts_fall_back_to_null(self, station_api: StationApi) -> None:
        station_api.documents["alerts"] = [{"code": "storage.critical"}]

        parts = await _collect(station_api)

        assert parts is not None and parts["alerts"] is None
        assert parts["storage"] is not None


@pytest.mark.unit
class TestIdentity:
    async def test_without_ever_reading_the_station_there_is_no_report(
        self, station_api: StationApi
    ) -> None:
        station_api.failing["station"] = 503

        assert await _collect(station_api) is None

    async def test_the_last_station_document_stands_in_when_it_cannot_be_read(
        self, station_api: StationApi, example: dict[str, Any]
    ) -> None:
        async with station_api.client() as client:
            collector = Collector(client)
            await collector.collect(NOW)
            station_api.failing["station"] = 0
            parts = await collector.collect(NOW + timedelta(minutes=1))

        assert parts is not None and parts["station"]["id"] == example["station"]["id"]

    async def test_the_location_leaves_with_two_decimals_and_no_elevation(
        self, station_api: StationApi
    ) -> None:
        station_api.documents["station"]["location"] = {
            "latitude": 54.323456,
            "longitude": 10.139876,
            "elevation_m": 31.5,
        }

        parts = await _collect(station_api)

        assert parts is not None
        assert parts["station"]["location"] == {
            "latitude": 54.32,
            "longitude": 10.14,
            "elevation_m": None,
        }

    def test_a_station_without_a_location_keeps_none(self, example: dict[str, Any]) -> None:
        station = example["station"] | {"location": None}
        assert coarse(station)["location"] is None


@pytest.mark.unit
class TestTimeline:
    async def test_the_days_are_read_once_every_15_minutes(self, station_api: StationApi) -> None:
        async with station_api.client() as client:
            collector = Collector(client)
            for minute in range(16):
                await collector.collect(NOW + timedelta(minutes=minute))

        assert len(station_api.asked("detection_timeline")) == 2
        assert len(station_api.asked("status")) == 16

    async def test_a_failed_read_of_the_days_is_tried_again_next_time(
        self, station_api: StationApi
    ) -> None:
        async with station_api.client() as client:
            collector = Collector(client)
            station_api.failing["detection_timeline"] = 500
            first = await collector.collect(NOW)
            del station_api.failing["detection_timeline"]
            second = await collector.collect(NOW + timedelta(minutes=1))

        assert first is not None and first["detection_timeline"] is None
        assert second is not None and second["detection_timeline"] is not None

    async def test_the_days_are_asked_from_midnight_seven_days_ago(
        self, station_api: StationApi
    ) -> None:
        await _collect(station_api)

        [request] = station_api.asked("detection_timeline")
        assert request.url.params["bucket"] == "day"
        assert request.url.params["from"] == "2026-12-25T00:00:00Z"

    def test_midnight_is_the_stations_midnight(self) -> None:
        assert timeline_start("Europe/Berlin", NOW) == datetime(2026, 12, 24, 23, tzinfo=UTC)

    def test_a_zone_nobody_knows_is_read_as_utc(self) -> None:
        assert timeline_start("Mars/Olympus", NOW) == datetime(2026, 12, 25, tzinfo=UTC)


@pytest.mark.unit
class TestStationTokenAuth:
    """Bearer token from ``token_file`` and one-shot reload on ``401`` (ADR-0034 §5.2)."""

    async def test_reads_token_file_and_sends_bearer_header(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text("sst_initial_token_value\n", encoding="utf-8")

        async with station_api.client() as client:
            parts = await Collector(client, token_file=token_file).collect(NOW)

        assert parts is not None
        assert all(
            req.headers.get("authorization") == "Bearer sst_initial_token_value"
            for req in station_api.requests
        )

    async def test_reloads_token_file_once_after_401_on_api_restart(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text("sst_old_token\n", encoding="utf-8")
        accepted = {"sst_new_token"}
        original = station_api.handle

        def authed(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            token = auth.removeprefix("Bearer ")
            if token not in accepted:
                # Simulate API restart rotating the token file before retry.
                token_file.write_text("sst_new_token\n", encoding="utf-8")
                station_api.requests.append(request)
                return httpx.Response(401, json={"code": "unauthenticated"})
            return original(request)

        station_api.handle = authed
        async with station_api.client() as client:
            parts = await Collector(client, token_file=token_file).collect(NOW)

        assert parts is not None
        station_reqs = station_api.asked("station")
        assert len(station_reqs) == 2
        assert station_reqs[0].headers["authorization"] == "Bearer sst_old_token"
        assert station_reqs[1].headers["authorization"] == "Bearer sst_new_token"
