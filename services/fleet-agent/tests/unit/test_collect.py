"""A report from the Station API: each part, or ``null`` (ADR-0047 §2.1)."""

import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.auth.crypto import generate_api_token
from silvasonic.api.auth.tokens import _stage_secret_file
from silvasonic.fleet_agent.collect import (
    Collector,
    _merge_timelines,
    _shaped,
    coarse,
    read_station_token,
    timeline_start,
)
from structlog.testing import capture_logs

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

    async def test_station_software_slot_passes_through_collector(
        self, station_api: StationApi
    ) -> None:
        """R6: station.software.slot from GET /station travels intact in the collected report."""
        station_api.documents["station"]["software"]["slot"] = {"booted": "b", "accepted": True}

        parts = await _collect(station_api)

        assert parts is not None
        assert parts["station"]["software"]["slot"] == {"booted": "b", "accepted": True}

    async def test_missing_count_passes_through_collector(self, station_api: StationApi) -> None:
        """mic2 R4: status.recording.missing_count travels intact and stays optional."""
        station_api.documents["status"]["recording"]["missing_count"] = 2

        parts = await _collect(station_api)

        assert parts is not None
        assert parts["status"]["recording"]["missing_count"] == 2

        station_api.documents["status"]["recording"].pop("missing_count", None)
        legacy_parts = await _collect(station_api)
        assert legacy_parts is not None
        assert "missing_count" not in legacy_parts["status"]["recording"]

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

    def test_half_hour_zones_and_microseconds_ceil_to_whole_utc_hour(self) -> None:
        now_with_us = NOW.replace(microsecond=987654)
        kolkata = timeline_start("Asia/Kolkata", now_with_us)
        st_johns = timeline_start("America/St_Johns", now_with_us)
        utc = timeline_start("UTC", now_with_us)

        # 2026-12-25 00:00+05:30 == 2026-12-24 18:30Z -> ceiled to 19:00Z
        assert kolkata == datetime(2026, 12, 24, 19, 0, tzinfo=UTC)
        assert (kolkata.minute, kolkata.second, kolkata.microsecond) == (0, 0, 0)
        # 2026-12-25 00:00-03:30 == 2026-12-25 03:30Z -> ceiled to 04:00Z
        assert st_johns == datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
        assert (st_johns.minute, st_johns.second, st_johns.microsecond) == (0, 0, 0)
        assert utc == datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        assert (utc.minute, utc.second, utc.microsecond) == (0, 0, 0)

    @pytest.mark.parametrize(
        ("zone", "expected_from"),
        [
            ("Asia/Kolkata", "2026-12-24T19:00:00Z"),
            ("America/St_Johns", "2026-12-25T04:00:00Z"),
        ],
    )
    async def test_collector_sends_ceiled_utc_hour_from_for_half_hour_zones(
        self, station_api: StationApi, zone: str, expected_from: str
    ) -> None:
        station_api.documents["station"]["timezone"] = zone
        now_with_us = NOW.replace(microsecond=654321)

        await _collect(station_api, now=now_with_us)

        [request] = station_api.asked("detection_timeline")
        assert request.url.params["bucket"] == "day"
        assert request.url.params["from"] == expected_from

    async def test_mixed_model_422_selects_active_model_and_merges_other_analyzers(
        self, station_api: StationApi
    ) -> None:
        old_id = "birdnet-plus-3-0-10k-bnl-11111111"
        new_id = "birdnet-global-12k-3-0-1486452f"
        original_handle = station_api.handle

        def mixed_handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/stats/detections/timeline":
                station_api.requests.append(request)
                model_id = request.url.params.get("model_id")
                analyzer = request.url.params.get("analyzer")
                bucket = request.url.params.get("bucket")
                if analyzer == "bats":
                    return httpx.Response(
                        200,
                        json={
                            "bucket": "day",
                            "timezone": "UTC",
                            "items": [
                                {
                                    "start": "2026-12-29T00:00:00Z",
                                    "detection_count": 2,
                                    "species_count": 1,
                                }
                            ],
                        },
                    )
                if model_id is None:
                    return httpx.Response(
                        422,
                        json={
                            "code": "validation_failed",
                            "detail": "The request has an invalid parameter.",
                            "errors": [
                                {
                                    "pointer": "model_id",
                                    "code": "not_supported",
                                    "detail": (
                                        f"These counts come from 2 models of birdnet "
                                        f"({old_id}, {new_id}); they are not added up. "
                                        "Choose with model_id."
                                    ),
                                }
                            ],
                        },
                    )
                if bucket == "hour":
                    items = (
                        [
                            {
                                "start": "2026-12-30T20:00:00Z",
                                "detection_count": 5,
                                "species_count": 2,
                            }
                        ]
                        if model_id == old_id
                        else [
                            {
                                "start": "2027-01-01T06:00:00Z",
                                "detection_count": 3,
                                "species_count": 1,
                            }
                        ]
                    )
                    return httpx.Response(
                        200, json={"bucket": "hour", "timezone": "UTC", "items": items}
                    )
                return httpx.Response(
                    200,
                    json={
                        "bucket": "day",
                        "timezone": "UTC",
                        "items": [
                            {
                                "start": "2027-01-01T00:00:00Z",
                                "detection_count": 3,
                                "species_count": 1,
                            }
                        ],
                    },
                )
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(mixed_handle), base_url="http://api:8000"
            ) as client:
                collector = Collector(client)
                first = await collector.collect(NOW)
                second = await collector.collect(NOW + timedelta(minutes=15))

        assert first is not None and first["detection_timeline"] is not None
        assert first["detection_timeline"]["items"] == [
            {"start": "2026-12-29T00:00:00Z", "detection_count": 2, "species_count": 1},
            {"start": "2027-01-01T00:00:00Z", "detection_count": 3, "species_count": 1},
        ]
        assert second is not None and second["detection_timeline"] is not None
        selected = [
            entry for entry in logs if entry["event"] == "fleet_agent.timeline_model_selected"
        ]
        assert len(selected) == 1
        assert selected[0]["model_id"] == new_id
        assert [entry for entry in logs if entry["event"] == "fleet_agent.read_failed"] == []

    async def test_mixed_model_422_reads_structured_fields_without_parsing_prose(
        self, station_api: StationApi
    ) -> None:
        """Structured ``analyzer`` and ``model_ids`` on the 422 problem avoid prose parsing."""
        old_id = "birdnet-plus-3-0-10k-bnl-11111111"
        new_id = "birdnet-global-12k-3-0-1486452f"
        original_handle = station_api.handle

        def structured_handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/stats/detections/timeline":
                station_api.requests.append(request)
                model_id = request.url.params.get("model_id")
                analyzer = request.url.params.get("analyzer")
                bucket = request.url.params.get("bucket")
                if analyzer == "bats":
                    return httpx.Response(
                        200,
                        json={"bucket": "day", "timezone": "UTC", "items": []},
                    )
                if model_id is None:
                    return httpx.Response(
                        422,
                        json={
                            "code": "validation_failed",
                            "detail": "The request has an invalid parameter.",
                            "analyzer": "birdnet",
                            "model_ids": [old_id, new_id],
                            "errors": [
                                {
                                    "pointer": "model_id",
                                    "code": "not_supported",
                                    "detail": "Multiple models cannot be summed.",
                                }
                            ],
                        },
                    )
                if bucket == "hour":
                    start = "2026-12-30T20:00:00Z" if model_id == old_id else "2027-01-01T06:00:00Z"
                    return httpx.Response(
                        200,
                        json={
                            "bucket": "hour",
                            "timezone": "UTC",
                            "items": [{"start": start, "detection_count": 3, "species_count": 1}],
                        },
                    )
                assert model_id == new_id
                return httpx.Response(
                    200,
                    json={
                        "bucket": "day",
                        "timezone": "UTC",
                        "items": [
                            {
                                "start": "2027-01-01T00:00:00Z",
                                "detection_count": 7,
                                "species_count": 2,
                            }
                        ],
                    },
                )
            return original_handle(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(structured_handle), base_url="http://api:8000"
        ) as client:
            report = await Collector(client).collect(NOW)

        assert report is not None
        assert report["detection_timeline"] == {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                {
                    "start": "2027-01-01T00:00:00Z",
                    "detection_count": 7,
                    "species_count": 2,
                }
            ],
        }

    async def test_mixed_model_422_logs_failure_when_probes_fail(
        self, station_api: StationApi
    ) -> None:
        original_handle = station_api.handle

        def broken_mixed_handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/stats/detections/timeline":
                station_api.requests.append(request)
                if request.url.params.get("model_id") is None:
                    return httpx.Response(
                        422,
                        json={
                            "code": "validation_failed",
                            "detail": "The request has an invalid parameter.",
                            "errors": [
                                {
                                    "pointer": "model_id",
                                    "code": "not_supported",
                                    "detail": (
                                        "These counts come from 2 models of birdnet "
                                        "(m-a, m-b); they are not added up. Choose with model_id."
                                    ),
                                }
                            ],
                        },
                    )
                return httpx.Response(500, json={"detail": "boom"})
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(broken_mixed_handle), base_url="http://api:8000"
            ) as client:
                parts = await Collector(client).collect(NOW)

        assert parts is not None and parts["detection_timeline"] is None
        failures = [entry for entry in logs if entry["event"] == "fleet_agent.read_failed"]
        assert len(failures) == 1
        assert failures[0]["status"] == 422
        assert "Choose with model_id." in failures[0]["detail"]

    async def test_daily_timeline_requests_ask_for_categories_and_keep_them_through_shaped(
        self, station_api: StationApi
    ) -> None:
        """Daily timeline requests send include_categories=true and _shaped preserves groups."""
        cats = [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 30,
                "species_count": 5,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 2,
                "species_count": 1,
            },
        ]
        station_api.documents["detection_timeline"] = {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                {
                    "start": "2027-01-01T00:00:00Z",
                    "detection_count": 32,
                    "species_count": 5,
                    "categories": cats,
                },
                {
                    "start": "2026-12-31T00:00:00Z",
                    "detection_count": 0,
                    "species_count": 0,
                    "categories": [],
                },
            ],
        }

        parts = await _collect(station_api)

        [request] = station_api.asked("detection_timeline")
        assert request.url.params["bucket"] == "day"
        assert request.url.params["include_categories"] == "true"
        assert parts is not None
        assert parts["detection_timeline"]["items"][0]["categories"] == cats
        assert parts["detection_timeline"]["items"][1]["categories"] == []
        # Invalid categories fail _shaped cleanly rather than leaking into a report.
        malformed = {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                {
                    "start": "2027-01-01T00:00:00Z",
                    "detection_count": 1,
                    "species_count": 1,
                    "categories": [{"category": "bird", "record_type": "bogus"}],
                }
            ],
        }
        assert _shaped("detection_timeline", malformed) is None

    async def test_mixed_model_fallback_asks_categories_on_daily_only_not_hourly_probes(
        self, station_api: StationApi
    ) -> None:
        """Every daily timeline request asks for categories; hourly model probes do not."""
        old_id = "birdnet-plus-3-0-10k-bnl-11111111"
        new_id = "birdnet-global-12k-3-0-1486452f"
        original_handle = station_api.handle

        def mixed_handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/stats/detections/timeline":
                station_api.requests.append(request)
                bucket = request.url.params.get("bucket")
                analyzer = request.url.params.get("analyzer")
                model_id = request.url.params.get("model_id")
                if analyzer == "bats":
                    return httpx.Response(
                        200,
                        json={
                            "bucket": "day",
                            "timezone": "UTC",
                            "items": [
                                {
                                    "start": "2027-01-01T00:00:00Z",
                                    "detection_count": 4,
                                    "species_count": 2,
                                    "categories": [
                                        {
                                            "category": "bat",
                                            "record_type": "species",
                                            "detection_count": 4,
                                            "species_count": 2,
                                        }
                                    ],
                                }
                            ],
                        },
                    )
                if model_id is None:
                    return httpx.Response(
                        422,
                        json={
                            "code": "validation_failed",
                            "detail": "Mixed models.",
                            "analyzer": "birdnet",
                            "model_ids": [old_id, new_id],
                            "errors": [
                                {
                                    "pointer": "model_id",
                                    "code": "not_supported",
                                    "detail": "Mixed models.",
                                }
                            ],
                        },
                    )
                if bucket == "hour":
                    start = "2026-12-30T20:00:00Z" if model_id == old_id else "2027-01-01T06:00:00Z"
                    return httpx.Response(
                        200,
                        json={
                            "bucket": "hour",
                            "timezone": "UTC",
                            "items": [{"start": start, "detection_count": 3, "species_count": 1}],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "bucket": "day",
                        "timezone": "UTC",
                        "items": [
                            {
                                "start": "2027-01-01T00:00:00Z",
                                "detection_count": 11,
                                "species_count": 4,
                                "categories": [
                                    {
                                        "category": "bird",
                                        "record_type": "species",
                                        "detection_count": 9,
                                        "species_count": 3,
                                    },
                                    {
                                        "category": "bat",
                                        "record_type": "species",
                                        "detection_count": 2,
                                        "species_count": 1,
                                    },
                                ],
                            }
                        ],
                    },
                )
            return original_handle(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(mixed_handle), base_url="http://api:8000"
        ) as client:
            parts = await Collector(client).collect(NOW)

        timeline_reqs = station_api.asked("detection_timeline")
        daily_reqs = [r for r in timeline_reqs if r.url.params.get("bucket") == "day"]
        hourly_reqs = [r for r in timeline_reqs if r.url.params.get("bucket") == "hour"]
        assert len(daily_reqs) >= 3
        assert len(hourly_reqs) == 2
        assert all(r.url.params.get("include_categories") == "true" for r in daily_reqs)
        assert all("include_categories" not in r.url.params for r in hourly_reqs)
        assert parts is not None
        assert parts["detection_timeline"]["items"] == [
            {
                "start": "2027-01-01T00:00:00Z",
                "detection_count": 15,
                "species_count": 6,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 9,
                        "species_count": 3,
                    },
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 6,
                        "species_count": 3,
                    },
                ],
            }
        ]

    def test_merge_timelines_merges_categories_and_drops_half_counted_days(self) -> None:
        """_merge_timelines sums shared groups, keeps disjoint ones, omits if one doc lacks it."""
        birdnet_doc = {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                {
                    "start": "2026-12-29T00:00:00Z",
                    "detection_count": 12,
                    "species_count": 4,
                    "categories": [
                        {
                            "category": "bird",
                            "record_type": "species",
                            "detection_count": 10,
                            "species_count": 3,
                        },
                        {
                            "category": "bat",
                            "record_type": "species",
                            "detection_count": 2,
                            "species_count": 1,
                        },
                    ],
                },
                {
                    "start": "2026-12-30T00:00:00Z",
                    "detection_count": 5,
                    "species_count": 2,
                    "categories": [
                        {
                            "category": "bird",
                            "record_type": "species",
                            "detection_count": 5,
                            "species_count": 2,
                        }
                    ],
                },
                {
                    "start": "2026-12-31T00:00:00Z",
                    "detection_count": 0,
                    "species_count": 0,
                    "categories": [],
                },
                {
                    "start": "2027-01-01T00:00:00Z",
                    "detection_count": 8,
                    "species_count": 3,
                    "categories": [
                        {
                            "category": "bird",
                            "record_type": "species",
                            "detection_count": 8,
                            "species_count": 3,
                        }
                    ],
                },
            ],
        }
        bats_doc = {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                # Day 1: shares bat with birdnet, adds environment (sound_class)
                {
                    "start": "2026-12-29T00:00:00Z",
                    "detection_count": 7,
                    "species_count": 2,
                    "categories": [
                        {
                            "category": "bat",
                            "record_type": "species",
                            "detection_count": 5,
                            "species_count": 2,
                        },
                        {
                            "category": "environment",
                            "record_type": "sound_class",
                            "detection_count": 2,
                            "species_count": 1,
                        },
                    ],
                },
                # Day 2: absent from bats (bats heard nothing that day -> birdnet's categories stay)
                # Day 3: empty categories list on both -> merged keeps empty list []
                {
                    "start": "2026-12-31T00:00:00Z",
                    "detection_count": 0,
                    "species_count": 0,
                    "categories": [],
                },
                # Day 4: lacks categories field -> merged day omits categories rather than half
                {
                    "start": "2027-01-01T00:00:00Z",
                    "detection_count": 3,
                    "species_count": 1,
                },
            ],
        }

        merged = _merge_timelines([birdnet_doc, bats_doc])
        by_start = {item["start"]: item for item in merged["items"]}

        assert by_start["2026-12-29T00:00:00Z"]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 10,
                "species_count": 3,
            },
            {
                "category": "bat",
                "record_type": "species",
                "detection_count": 7,
                "species_count": 3,
            },
            {
                "category": "environment",
                "record_type": "sound_class",
                "detection_count": 2,
                "species_count": 1,
            },
        ]
        assert by_start["2026-12-30T00:00:00Z"]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 5,
                "species_count": 2,
            }
        ]
        assert by_start["2026-12-31T00:00:00Z"]["categories"] == []
        assert "categories" not in by_start["2027-01-01T00:00:00Z"]
        assert (
            by_start["2027-01-01T00:00:00Z"]["detection_count"],
            by_start["2027-01-01T00:00:00Z"]["species_count"],
        ) == (11, 4)


@pytest.mark.unit
class TestClientErrorLogging:
    """Every 4xx from the Station API is logged once per cycle with status and truncated detail."""

    @pytest.mark.parametrize(
        ("part", "expected_path"),
        [(part, path) for part, path in PATHS.items()],
    )
    async def test_4xx_from_any_endpoint_is_logged_once_per_cycle_with_status_and_detail(
        self, station_api: StationApi, part: str, expected_path: str
    ) -> None:
        original_handle = station_api.handle

        def handle_4xx(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1" + expected_path:
                station_api.requests.append(request)
                return httpx.Response(422, json={"detail": f"bad request for {part}"})
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle_4xx), base_url="http://api:8000"
            ) as client:
                collector = Collector(client)
                await collector.collect(NOW)
                await collector.collect(NOW + timedelta(minutes=1))

        failures = [entry for entry in logs if entry["event"] == "fleet_agent.read_failed"]
        assert len(failures) == 2
        for entry in failures:
            assert entry["path"] == expected_path
            assert entry["status"] == 422
            assert entry["detail"] == f"bad request for {part}"

    async def test_4xx_detail_is_truncated_to_300_characters(self, station_api: StationApi) -> None:
        long_detail = "x" * 500
        original_handle = station_api.handle

        def handle_long_4xx(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/storage":
                station_api.requests.append(request)
                return httpx.Response(400, json={"detail": long_detail})
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle_long_4xx), base_url="http://api:8000"
            ) as client:
                parts = await Collector(client).collect(NOW)

        assert parts is not None and parts["storage"] is None
        [entry] = [log for log in logs if log["event"] == "fleet_agent.read_failed"]
        assert entry["path"] == "/storage"
        assert entry["status"] == 400
        assert entry["detail"] == "x" * 300
        assert len(entry["detail"]) == 300

    async def test_4xx_validation_errors_include_field_detail_capped_at_300_chars(
        self, station_api: StationApi
    ) -> None:
        original_handle = station_api.handle

        def handle_422(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/stats/detections/timeline":
                station_api.requests.append(request)
                return httpx.Response(
                    422,
                    json={
                        "detail": "The request has an invalid parameter.",
                        "errors": [
                            {
                                "pointer": "timezone",
                                "code": "not_supported",
                                "detail": "Asia/Kolkata is not a whole number of hours from UTC.",
                            }
                        ],
                    },
                )
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle_422), base_url="http://api:8000"
            ) as client:
                parts = await Collector(client).collect(NOW)

        assert parts is not None and parts["detection_timeline"] is None
        [entry] = [log for log in logs if log["event"] == "fleet_agent.read_failed"]
        assert entry["status"] == 422
        assert "Asia/Kolkata" in entry["detail"]
        assert len(entry["detail"]) <= 300

    async def test_4xx_recovery_logs_read_recovered_while_5xx_stays_deduplicated(
        self, station_api: StationApi
    ) -> None:
        async with station_api.client() as client:
            collector = Collector(client)
            station_api.failing["storage"] = 500
            station_api.failing["alerts"] = 403
            with capture_logs() as logs:
                await collector.collect(NOW)
                await collector.collect(NOW + timedelta(minutes=1))
                del station_api.failing["alerts"]
                await collector.collect(NOW + timedelta(minutes=2))

        storage_logs = [e for e in logs if e.get("path") == "/storage"]
        alerts_logs = [e for e in logs if e.get("path") == "/alerts"]
        assert len(storage_logs) == 1
        assert [e["event"] for e in alerts_logs] == [
            "fleet_agent.read_failed",
            "fleet_agent.read_failed",
            "fleet_agent.read_recovered",
        ]
        assert alerts_logs[0]["status"] == 403
        assert alerts_logs[1]["status"] == 403


_TOKEN_A = "sst_" + "a1b2c3d4" * 5 + "xyz"
_TOKEN_B = "sst_" + "e5f6g7h8" * 5 + "uvw"
_TOKEN_C = "sst_" + "m9n0p1q2" * 5 + "rst"


class _AuthStationApi(StationApi):
    """Stand-in Station API that enforces a mutable set of accepted Bearer tokens."""

    def __init__(self, example: dict[str, Any], accepted_tokens: set[str] | None = None) -> None:
        super().__init__(example)
        self.accepted_tokens = accepted_tokens

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.accepted_tokens is not None:
            auth = request.headers.get("Authorization")
            valid = {f"Bearer {token}" for token in self.accepted_tokens}
            if auth not in valid:
                self.requests.append(request)
                return httpx.Response(401, json={"code": "unauthorized"})
        return super().handle(request)


def _assert_no_secret_in_logs(logs: Sequence[Mapping[str, Any]], *secrets: str) -> None:
    serialized = repr(logs)
    for secret in secrets:
        assert secret not in serialized
        assert secret[:12] not in serialized
        assert secret[4:16] not in serialized


@pytest.mark.unit
class TestStationTokenAuth:
    async def test_initial_token_is_sent_on_all_six_endpoints(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"  {_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})

        with capture_logs() as logs:
            async with api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all(parts[part] is not None for part in PATHS)
        assert len(api.requests) == len(PATHS)
        for part in PATHS:
            [request] = api.asked(part)
            assert request.headers["Authorization"] == f"Bearer {_TOKEN_A}"
        assert logs == []

    async def test_token_is_cached_in_memory_across_cycles(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})

        async with api.client() as client:
            collector = Collector(client, token_path=token_file)
            first = await collector.collect(NOW)
            token_file.unlink()
            api.requests.clear()
            second = await collector.collect(NOW + timedelta(minutes=1))

        assert first is not None and second is not None
        assert api.requests
        assert all(req.headers["Authorization"] == f"Bearer {_TOKEN_A}" for req in api.requests)

    async def test_unset_token_path_omits_authorization_header_without_warning(
        self, station_api: StationApi
    ) -> None:
        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=None).collect(NOW)

        assert parts is not None
        assert len(station_api.requests) == len(PATHS)
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert logs == []

    async def test_missing_token_file_omits_authorization_and_logs_warning(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        missing = tmp_path / "missing.token"

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=missing).collect(NOW)

        assert parts is not None
        assert len(station_api.requests) == len(PATHS)
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(missing)
        assert logs[0]["reason"] == "missing"

    @pytest.mark.parametrize("content", ["", "   \n\t\r\n"])
    async def test_empty_token_file_omits_authorization_and_logs_warning(
        self, station_api: StationApi, tmp_path: Path, content: str
    ) -> None:
        token_file = tmp_path / "empty.token"
        token_file.write_text(content, encoding="utf-8")

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(token_file)
        assert logs[0]["reason"] == "empty"

    async def test_symlinked_token_file_is_refused_and_never_sends_target_secret(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        target = tmp_path / "real.token"
        target.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        link = tmp_path / "link.token"
        link.symlink_to(target)

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=link).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(link)
        assert logs[0]["reason"] == "symlink"
        _assert_no_secret_in_logs(logs, _TOKEN_A)

    async def test_fifo_is_refused_without_blocking(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        fifo = tmp_path / "token.fifo"
        os.mkfifo(fifo)

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=fifo).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(fifo)
        assert logs[0]["reason"] == "not_regular_file"

    async def test_directory_is_refused_as_non_regular_file(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        token_dir = tmp_path / "token_dir"
        token_dir.mkdir()

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=token_dir).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(token_dir)
        assert logs[0]["reason"] == "not_regular_file"

    async def test_oversized_token_file_is_refused_without_leaking_contents(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        oversized = "sst_" + "z" * 4096
        token_file = tmp_path / "oversized.token"
        token_file.write_text(oversized, encoding="utf-8")

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["reason"] == "too_large"
        _assert_no_secret_in_logs(logs, oversized)

    async def test_invalid_utf8_token_file_is_refused_without_leaking_bytes(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        token_file = tmp_path / "binary.token"
        token_file.write_bytes(b"\xff\xfe" + _TOKEN_A.encode("ascii"))

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["reason"] == "invalid_utf8"
        _assert_no_secret_in_logs(logs, _TOKEN_A)

    async def test_token_with_embedded_control_chars_is_refused(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        token_file = tmp_path / "crlf.token"
        token_file.write_text(f"{_TOKEN_A}\r\nX-Injected: yes\n", encoding="utf-8")

        with capture_logs() as logs:
            async with station_api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["reason"] == "invalid_format"
        _assert_no_secret_in_logs(logs, _TOKEN_A)

    async def test_unreadable_token_file_is_refused_and_logs_warning(
        self, station_api: StationApi, tmp_path: Path
    ) -> None:
        if os.geteuid() == 0:
            pytest.skip("root ignores mode 0000 permissions")
        token_file = tmp_path / "unreadable.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        token_file.chmod(0o000)
        try:
            with capture_logs() as logs:
                async with station_api.client() as client:
                    parts = await Collector(client, token_path=token_file).collect(NOW)
        finally:
            token_file.chmod(0o600)

        assert parts is not None
        assert all("Authorization" not in req.headers for req in station_api.requests)
        assert len(logs) == 1
        assert logs[0]["event"] == "fleet_agent.station_token_unavailable"
        assert logs[0]["path"] == str(token_file)
        assert logs[0]["reason"] == "PermissionError"
        _assert_no_secret_in_logs(logs, _TOKEN_A)

    async def test_exact_max_length_token_file_is_accepted(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        exact = "sst_" + "k" * 4092
        token_file = tmp_path / "exact.token"
        token_file.write_text(exact, encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={exact})

        async with api.client() as client:
            parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert api.asked("station")[0].headers["Authorization"] == f"Bearer {exact}"

    async def test_reads_and_rotates_token_produced_by_api_secret_file_writer(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        """Accepts the exact mode-0600 ``sst_`` file written by the Station API writer."""
        token_file = tmp_path / "fleet-agent.token"
        first_secret, _, _ = generate_api_token()
        staged_first = _stage_secret_file(token_file, first_secret)
        os.replace(staged_first, token_file)

        assert read_station_token(token_file) == first_secret
        api = _AuthStationApi(example, accepted_tokens={first_secret})

        async with api.client() as client:
            collector = Collector(client, token_path=token_file)
            first = await collector.collect(NOW)
            assert first is not None
            assert api.asked("station")[0].headers["Authorization"] == f"Bearer {first_secret}"

            second_secret, _, _ = generate_api_token()
            staged_second = _stage_secret_file(token_file, second_secret)
            os.replace(staged_second, token_file)
            api.accepted_tokens = {second_secret}
            api.requests.clear()

            second = await collector.collect(NOW + timedelta(minutes=1))

        assert second is not None
        station_reqs = api.asked("station")
        assert len(station_reqs) == 2
        assert station_reqs[0].headers["Authorization"] == f"Bearer {first_secret}"
        assert station_reqs[1].headers["Authorization"] == f"Bearer {second_secret}"


@pytest.mark.unit
class TestStationTokenRotation:
    async def test_401_rereads_atomically_replaced_token_and_retries_once(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})

        async with api.client() as client:
            collector = Collector(client, token_path=token_file)
            first = await collector.collect(NOW)
            assert first is not None

            staged = tmp_path / ".token.next"
            staged.write_text(f"{_TOKEN_B}\n", encoding="utf-8")
            old_inode = token_file.stat().st_ino
            os.replace(staged, token_file)
            assert token_file.stat().st_ino != old_inode
            api.accepted_tokens = {_TOKEN_B}
            api.requests.clear()

            with capture_logs() as logs:
                second = await collector.collect(NOW + timedelta(minutes=15))

        assert second is not None
        assert all(second[part] is not None for part in PATHS)
        station_reqs = api.asked("station")
        assert len(station_reqs) == 2
        assert station_reqs[0].headers["Authorization"] == f"Bearer {_TOKEN_A}"
        assert station_reqs[1].headers["Authorization"] == f"Bearer {_TOKEN_B}"
        for part in PATHS:
            if part != "station":
                [req] = api.asked(part)
                assert req.headers["Authorization"] == f"Bearer {_TOKEN_B}"
        assert len(api.requests) == len(PATHS) + 1
        assert logs == []
        _assert_no_secret_in_logs(logs, _TOKEN_A, _TOKEN_B)

    async def test_401_mid_collect_rotates_and_retries_single_endpoint(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})
        original_handle = api.handle
        rotated = False

        def rotating_handle(request: httpx.Request) -> httpx.Response:
            nonlocal rotated
            if not rotated and request.url.path == "/api/v1/storage":
                rotated = True
                staged = tmp_path / ".token.mid"
                staged.write_text(f"{_TOKEN_B}\n", encoding="utf-8")
                os.replace(staged, token_file)
                api.accepted_tokens = {_TOKEN_B}
            return original_handle(request)

        with capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(rotating_handle), base_url="http://api:8000"
            ) as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all(parts[part] is not None for part in PATHS)
        storage_reqs = api.asked("storage")
        assert len(storage_reqs) == 2
        assert storage_reqs[0].headers["Authorization"] == f"Bearer {_TOKEN_A}"
        assert storage_reqs[1].headers["Authorization"] == f"Bearer {_TOKEN_B}"
        assert api.asked("alerts")[0].headers["Authorization"] == f"Bearer {_TOKEN_B}"
        assert logs == []

    async def test_401_retry_preserves_query_params(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})
        original_handle = api.handle
        rotated = False

        def rotate_on_timeline(request: httpx.Request) -> httpx.Response:
            nonlocal rotated
            if not rotated and request.url.path == "/api/v1/stats/detections/timeline":
                rotated = True
                staged = tmp_path / ".token.timeline"
                staged.write_text(f"{_TOKEN_B}\n", encoding="utf-8")
                os.replace(staged, token_file)
                api.accepted_tokens = {_TOKEN_B}
            return original_handle(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(rotate_on_timeline), base_url="http://api:8000"
        ) as client:
            parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None and parts["detection_timeline"] is not None
        timeline_reqs = api.asked("detection_timeline")
        assert len(timeline_reqs) == 2
        assert dict(timeline_reqs[0].url.params) == dict(timeline_reqs[1].url.params)
        assert timeline_reqs[1].url.params["bucket"] == "day"
        assert timeline_reqs[1].headers["Authorization"] == f"Bearer {_TOKEN_B}"

    async def test_persistent_401_is_bounded_to_two_requests_and_never_leaks_token(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_B})

        with capture_logs() as logs:
            async with api.client() as client:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is None
        assert len(api.requests) == 2
        assert all(req.url.path == "/api/v1/station" for req in api.requests)
        assert all(req.headers["Authorization"] == f"Bearer {_TOKEN_A}" for req in api.requests)
        assert [entry["event"] for entry in logs] == ["fleet_agent.read_failed"]
        _assert_no_secret_in_logs(logs, _TOKEN_A, _TOKEN_B)

    async def test_persistent_401_with_rejected_replacement_token_is_bounded_to_two_requests(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_C})
        original_handle = api.handle
        swapped = False

        def swap_to_bad_token(request: httpx.Request) -> httpx.Response:
            nonlocal swapped
            response = original_handle(request)
            if not swapped:
                swapped = True
                staged = tmp_path / ".token.bad"
                staged.write_text(f"{_TOKEN_B}\n", encoding="utf-8")
                os.replace(staged, token_file)
            return response

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(swap_to_bad_token), base_url="http://api:8000"
        ) as client:
            with capture_logs() as logs:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is None
        assert len(api.requests) == 2
        assert api.requests[0].headers["Authorization"] == f"Bearer {_TOKEN_A}"
        assert api.requests[1].headers["Authorization"] == f"Bearer {_TOKEN_B}"
        assert [entry["event"] for entry in logs] == ["fleet_agent.read_failed"]
        _assert_no_secret_in_logs(logs, _TOKEN_A, _TOKEN_B, _TOKEN_C)

    @pytest.mark.parametrize("broken_kind", ["missing", "empty", "symlink"])
    async def test_401_with_unavailable_file_stops_without_retrying(
        self, example: dict[str, Any], tmp_path: Path, broken_kind: str
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})

        async with api.client() as client:
            collector = Collector(client, token_path=token_file)
            assert await collector.collect(NOW) is not None

            if broken_kind == "missing":
                token_file.unlink()
            elif broken_kind == "empty":
                token_file.write_text(" \n", encoding="utf-8")
            else:
                target = tmp_path / "other.token"
                target.write_text(f"{_TOKEN_B}\n", encoding="utf-8")
                token_file.unlink()
                token_file.symlink_to(target)

            api.accepted_tokens = None
            api.failing["storage"] = 401
            api.requests.clear()

            with capture_logs() as logs:
                second = await collector.collect(NOW + timedelta(minutes=1))

        assert second is not None
        assert second["storage"] is None
        assert len(api.asked("storage")) == 1
        assert api.asked("storage")[0].headers["Authorization"] == f"Bearer {_TOKEN_A}"
        # After clearing the stale token on failed refresh, later requests omit Authorization.
        assert "Authorization" not in api.asked("alerts")[0].headers
        events = [entry["event"] for entry in logs]
        assert events == ["fleet_agent.station_token_unavailable", "fleet_agent.read_failed"]
        assert logs[0]["reason"] == broken_kind
        _assert_no_secret_in_logs(logs, _TOKEN_A, _TOKEN_B)

    async def test_401_with_unset_token_path_does_not_retry(self, example: dict[str, Any]) -> None:
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})

        with capture_logs() as logs:
            async with api.client() as client:
                parts = await Collector(client, token_path=None).collect(NOW)

        assert parts is None
        assert len(api.requests) == 1
        assert "Authorization" not in api.requests[0].headers
        assert [entry["event"] for entry in logs] == ["fleet_agent.read_failed"]

    async def test_401_recovers_when_initially_missing_file_appears_before_retry(
        self, example: dict[str, Any], tmp_path: Path
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        api = _AuthStationApi(example, accepted_tokens={_TOKEN_A})
        original_handle = api.handle

        def write_token_on_first_401(request: httpx.Request) -> httpx.Response:
            response = original_handle(request)
            if response.status_code == 401 and not token_file.exists():
                token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
            return response

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(write_token_on_first_401), base_url="http://api:8000"
        ) as client:
            with capture_logs() as logs:
                parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None
        assert all(parts[part] is not None for part in PATHS)
        station_reqs = api.asked("station")
        assert len(station_reqs) == 2
        assert "Authorization" not in station_reqs[0].headers
        assert station_reqs[1].headers["Authorization"] == f"Bearer {_TOKEN_A}"
        assert [entry["event"] for entry in logs] == ["fleet_agent.station_token_unavailable"]
        _assert_no_secret_in_logs(logs, _TOKEN_A)

    @pytest.mark.parametrize("status", [403, 500])
    async def test_non_401_errors_do_not_retry(
        self, station_api: StationApi, tmp_path: Path, status: int
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        token_file.write_text(f"{_TOKEN_A}\n", encoding="utf-8")
        station_api.failing["storage"] = status

        async with station_api.client() as client:
            parts = await Collector(client, token_path=token_file).collect(NOW)

        assert parts is not None and parts["storage"] is None
        assert len(station_api.asked("storage")) == 1
