"""Integration tests for GET /environment/current and GET /environment/observations (ADR-0053)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.core.database.environment import write_observation_batch
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.environment import (
    Aggregation,
    FetchRecord,
    ObservationBatch,
    ObservationSeries,
    ObservationSource,
    ObservationValue,
)
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._factories import Station

PREFIX = "/api/v1"
PROBLEM = "application/problem+json"


def _session_factory(station: Station) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(station.engine, class_=AsyncSession, expire_on_commit=False)


def _sensor_source(**overrides: Any) -> ObservationSource:
    defaults: dict[str, Any] = {
        "kind": "sensor",
        "provider": "local",
        "provider_id": "i2c-1-0x44",
        "name": "Enclosure SHT45",
        "latitude": 0.0,
        "longitude": 0.0,
        "elevation_m": 12.0,
        "distance_m": 0.0,
        "attribution": None,
        "profile": {"driver": "sht4x", "bus": 1, "address": "0x44"},
    }
    defaults.update(overrides)
    return ObservationSource(**defaults)


def _provider_source(**overrides: Any) -> ObservationSource:
    defaults: dict[str, Any] = {
        "kind": "provider_station",
        "provider": "fixture_weather",
        "provider_id": "FX-0001",
        "name": "North Sea Buoy",
        "latitude": 54.5,
        "longitude": 4.5,
        "elevation_m": 3.0,
        "distance_m": 4200.0,
        "attribution": "Fixture Weather Service (CC BY 4.0)",
        "profile": {},
    }
    defaults.update(overrides)
    return ObservationSource(**defaults)


def _model_source(**overrides: Any) -> ObservationSource:
    defaults: dict[str, Any] = {
        "kind": "model_grid",
        "provider": "fixture_model",
        "provider_id": "GRID-0001",
        "name": "North Sea Grid Cell",
        "latitude": 54.6,
        "longitude": 4.6,
        "elevation_m": 0.0,
        "distance_m": 8500.0,
        "attribution": "Fixture Model Grid (CC BY 4.0)",
        "profile": {},
    }
    defaults.update(overrides)
    return ObservationSource(**defaults)


def _assert_same_module_unavailable(actual: httpx.Response, reference: httpx.Response) -> None:
    """Compare an unavailable environment response byte-for-byte with a planned operation's."""
    assert actual.status_code == reference.status_code == 404
    assert actual.headers["content-type"] == reference.headers["content-type"] == PROBLEM
    assert actual.headers["x-request-id"] == reference.headers["x-request-id"]
    ref_body = reference.json()
    expected_bytes = json.dumps(
        {**ref_body, "instance": actual.request.url.path},
        separators=(",", ":"),
    ).encode("utf-8")
    assert actual.content == expected_bytes


@pytest.mark.integration
class TestEnvironmentModuleSwitch:
    """R3 & E1: switched by the weather module in modules; GET /info names it when present."""

    async def test_absent_weather_module_answers_as_planned_operation(
        self, client: httpx.AsyncClient
    ) -> None:
        """Without a weather row, both routes answer 404 module_unavailable byte-for-byte."""
        headers = {"X-Request-Id": "env-switch-absent"}
        planned = await client.get(f"{PREFIX}/station/metrics", headers=headers)

        for path, params in (
            ("/environment/current", {}),
            ("/environment/observations", {}),
            (
                "/environment/observations",
                {"from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z"},
            ),
            ("/environment/observations", {"from": "not-a-date"}),
        ):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            _assert_same_module_unavailable(response, planned)

        info = await client.get(f"{PREFIX}/info")
        assert "weather" not in info.json()["capabilities"]

    async def test_disabled_weather_module_answers_as_planned_operation(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """With weather disabled, both routes still answer 404 module_unavailable byte-for-byte."""
        await station.modules(weather=False)
        headers = {"X-Request-Id": "env-switch-disabled"}
        planned = await client.get(f"{PREFIX}/station/metrics", headers=headers)

        for path, params in (
            ("/environment/current", {}),
            ("/environment/observations", {}),
            (
                "/environment/observations",
                {"from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z"},
            ),
        ):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            _assert_same_module_unavailable(response, planned)

        # GET /info lists every row in modules as a capability.
        info = await client.get(f"{PREFIX}/info")
        assert "weather" in info.json()["capabilities"]

    async def test_enabled_weather_module_serves_and_appears_in_info(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """With weather enabled, GET /info names it and both operations answer 200."""
        await station.modules(birdnet=True, weather=True)
        info = await client.get(f"{PREFIX}/info")
        assert info.status_code == 200
        assert "weather" in info.json()["capabilities"]

        current = await client.get(f"{PREFIX}/environment/current")
        assert current.status_code == 200
        assert current.json()["items"] == []
        assert current.json()["sources"] == []

        obs = await client.get(
            f"{PREFIX}/environment/observations",
            params={"from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z"},
        )
        assert obs.status_code == 200
        assert obs.json()["series"] == []
        assert obs.json()["sources"] == []


@pytest.mark.integration
class TestCurrentEnvironment:
    """R1, E4 & E7: GET /environment/current."""

    async def test_preference_sensor_over_provider_over_model_and_attribution(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Sensor wins even when provider and model are newer; model-only quantity still returns."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        t_sensor = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t_provider = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
        t_model = datetime(2026, 6, 1, 12, 50, tzinfo=UTC)
        win_from = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        win_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        sensor_res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        height_m=1.5,
                        observations=[
                            ObservationValue(observed_at=t_sensor, value=19.2, quality="checked")
                        ],
                    )
                ],
            ),
            pause_s=0.0,
        )
        provider_res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        height_m=2.0,
                        observations=[
                            ObservationValue(observed_at=t_provider, value=20.5, quality="checked")
                        ],
                    ),
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        height_m=10.0,
                        observations=[
                            ObservationValue(observed_at=t_provider, value=5.4, quality="unchecked")
                        ],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )
        model_res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_model_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        height_m=2.0,
                        observations=[
                            ObservationValue(observed_at=t_model, value=21.1, quality="unchecked")
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_pressure_station",
                        unit="hPa",
                        aggregation="instant",
                        observations=[
                            ObservationValue(observed_at=t_model, value=1013.2, quality="unchecked")
                        ],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=datetime(2026, 6, 1, 13, 6, tzinfo=UTC),
                    adapter="fixture_model_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        response = await client.get(f"{PREFIX}/environment/current")
        assert response.status_code == 200
        body = response.json()

        sources_by_id = {s["id"]: s for s in body["sources"]}
        assert set(sources_by_id) == {
            str(sensor_res.source_id),
            str(provider_res.source_id),
            str(model_res.source_id),
        }
        assert sources_by_id[str(sensor_res.source_id)]["last_fetched_at"] is None
        assert (
            sources_by_id[str(sensor_res.source_id)]["last_observed_at"] == "2026-06-01T12:00:00Z"
        )
        assert (
            sources_by_id[str(provider_res.source_id)]["attribution"]
            == "Fixture Weather Service (CC BY 4.0)"
        )
        assert (
            sources_by_id[str(provider_res.source_id)]["last_fetched_at"] == "2026-06-01T13:05:00Z"
        )
        assert (
            sources_by_id[str(model_res.source_id)]["attribution"]
            == "Fixture Model Grid (CC BY 4.0)"
        )

        items_by_qty = {item["quantity"]: item for item in body["items"]}
        assert set(items_by_qty) == {"air_temperature", "air_pressure_station", "wind_speed"}

        # Sensor beats newer provider and model for air_temperature.
        temp = items_by_qty["air_temperature"]
        assert temp["source_id"] == str(sensor_res.source_id)
        assert temp["source_kind"] == "sensor"
        assert temp["value"] == pytest.approx(19.2)
        assert temp["aggregation"] == "instant"
        assert temp["interval_s"] is None
        assert temp["height_m"] == pytest.approx(1.5)
        assert temp["labels"] == {"en": "Air temperature", "de": "Lufttemperatur"}

        # Provider wins for wind_speed.
        wind = items_by_qty["wind_speed"]
        assert wind["source_id"] == str(provider_res.source_id)
        assert wind["source_kind"] == "provider_station"
        assert wind["value"] == pytest.approx(5.4)
        assert wind["interval_s"] == 600

        # Model-only quantity is returned and says source_kind == "model_grid".
        pressure = items_by_qty["air_pressure_station"]
        assert pressure["source_id"] == str(model_res.source_id)
        assert pressure["source_kind"] == "model_grid"
        assert pressure["value"] == pytest.approx(1013.2)

        # E7: every referenced source appears in sources.
        for item in body["items"]:
            assert item["source_id"] in sources_by_id

    async def test_two_series_of_one_quantity_from_one_source(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Two series of one quantity on one source pick the newer reading and expose its facts."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        win_from = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        win_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        height_m=2.0,
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                                value=18.0,
                                quality="checked",
                            )
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        height_m=0.05,
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 20, tzinfo=UTC),
                                value=15.5,
                                quality="checked",
                            )
                        ],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=datetime(2026, 6, 1, 12, 25, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        body = (await client.get(f"{PREFIX}/environment/current")).json()
        assert len(body["items"]) == 1
        item = body["items"][0]
        assert item["quantity"] == "air_temperature"
        assert item["value"] == pytest.approx(15.5)
        assert item["height_m"] == pytest.approx(0.05)
        assert item["observed_at"] == "2026-06-01T12:20:00Z"

    async def test_two_series_of_one_quantity_same_timestamp_prefers_finer_interval(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """At an identical timestamp on one source, the finer interval (instant/smaller) wins."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        ts = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=3600,
                        height_m=2.0,
                        observations=[ObservationValue(observed_at=ts, value=17.0)],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        height_m=2.0,
                        observations=[ObservationValue(observed_at=ts, value=17.4)],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
                    window_to_at=ts,
                    fetched_at=datetime(2026, 6, 1, 12, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        body = (await client.get(f"{PREFIX}/environment/current")).json()
        assert len(body["items"]) == 1
        assert body["items"][0]["interval_s"] == 600
        assert body["items"][0]["value"] == pytest.approx(17.4)

    async def test_suspect_newest_value_is_returned_not_hidden(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A suspect newest reading still wins over an older checked one and reports suspect."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                                value=19.0,
                                quality="checked",
                            ),
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 5, tzinfo=UTC),
                                value=48.7,
                                quality="suspect",
                            ),
                        ],
                    )
                ],
            ),
            pause_s=0.0,
        )

        body = (await client.get(f"{PREFIX}/environment/current")).json()
        assert len(body["items"]) == 1
        item = body["items"][0]
        assert item["value"] == pytest.approx(48.7)
        assert item["quality"] == "suspect"
        assert item["observed_at"] == "2026-06-01T12:05:00Z"

    async def test_no_observations_returns_empty_items_and_known_sources(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A station with a recorded source whose fetch failed returns empty items + that source."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        win_from = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        win_to = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        fetched_at = datetime(2026, 6, 1, 12, 5, tzinfo=UTC)

        res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=fetched_at,
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=0,
                    outcome="failed",
                    error_message="provider timeout",
                ),
            ),
            pause_s=0.0,
        )

        response = await client.get(f"{PREFIX}/environment/current")
        assert response.status_code == 200
        body = response.json()
        assert body["items"] == []
        assert len(body["sources"]) == 1
        src = body["sources"][0]
        assert src["id"] == str(res.source_id)
        assert src["last_observed_at"] is None
        assert src["last_fetched_at"] == "2026-06-01T12:05:00Z"
        assert src["location"] == {"latitude": 54.5, "longitude": 4.5, "elevation_m": 3.0}

    async def test_age_s_matches_response_time_and_clamps_future(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """age_s equals (time - observed_at) for past readings and clamps future readings to 0."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        past = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=120)
        future = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=10)

        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=past, value=14.0)],
                    ),
                    ObservationSeries(
                        quantity="relative_humidity",
                        unit="1",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=future, value=0.65)],
                    ),
                ],
            ),
            pause_s=0.0,
        )

        body = (await client.get(f"{PREFIX}/environment/current")).json()
        response_time = datetime.fromisoformat(body["time"])
        items_by_qty = {item["quantity"]: item for item in body["items"]}

        past_item = items_by_qty["air_temperature"]
        expected_age = (response_time - past).total_seconds()
        assert past_item["age_s"] == pytest.approx(expected_age, abs=1e-3)
        assert past_item["age_s"] >= 120.0

        future_item = items_by_qty["relative_humidity"]
        assert future_item["age_s"] == 0.0


@pytest.mark.integration
class TestEnvironmentObservations:
    """R2, E5 & E7: GET /environment/observations."""

    async def test_edge_rules_for_instant_and_aggregated_series(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Instant uses [from, to) while aggregated end-of-interval uses (from, to]."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        t_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t_mid = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
        t_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        t_before = datetime(2026, 6, 1, 11, 50, tzinfo=UTC)
        t_after = datetime(2026, 6, 1, 13, 10, tzinfo=UTC)

        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[
                            ObservationValue(observed_at=t_before, value=10.0),
                            ObservationValue(observed_at=t_from, value=11.0),
                            ObservationValue(observed_at=t_mid, value=12.0),
                            ObservationValue(observed_at=t_to, value=13.0),
                            ObservationValue(observed_at=t_after, value=14.0),
                        ],
                    )
                ],
            ),
            pause_s=0.0,
        )
        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t_before, value=20.0),
                            ObservationValue(observed_at=t_from, value=21.0),
                            ObservationValue(observed_at=t_mid, value=22.0),
                            ObservationValue(observed_at=t_to, value=23.0),
                            ObservationValue(observed_at=t_after, value=24.0),
                        ],
                    )
                ],
                fetch=FetchRecord(
                    window_from_at=datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
                    window_to_at=datetime(2026, 6, 1, 14, 0, tzinfo=UTC),
                    fetched_at=datetime(2026, 6, 1, 14, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=5,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        response = await client.get(
            f"{PREFIX}/environment/observations",
            params={
                "from": t_from.isoformat().replace("+00:00", "Z"),
                "to": t_to.isoformat().replace("+00:00", "Z"),
                "bucket": "native",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["bucket"] == "native"
        assert body["timezone"] == "UTC"

        by_agg = {s["aggregation"]: s for s in body["series"]}
        # Instant [from, to): includes t_from (11.0) and t_mid (12.0), excludes t_to (13.0).
        assert [(p["observed_at"], p["value"]) for p in by_agg["instant"]["items"]] == [
            ("2026-06-01T12:00:00Z", 11.0),
            ("2026-06-01T12:30:00Z", 12.0),
        ]
        # Aggregated (from, to]: excludes t_from (21.0), includes t_mid (22.0) and t_to (23.0).
        assert [(p["observed_at"], p["value"]) for p in by_agg["mean"]["items"]] == [
            ("2026-06-01T12:30:00Z", 22.0),
            ("2026-06-01T13:00:00Z", 23.0),
        ]

        # Under bucket=hour both series collapse into the single hour ending 13:00Z:
        # instant [12:00, 13:00) averages 11.0 and 12.0 -> 11.5;
        # aggregated (12:00, 13:00] averages 22.0 and 23.0 -> 22.5.
        hourly = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={
                    "from": t_from.isoformat().replace("+00:00", "Z"),
                    "to": t_to.isoformat().replace("+00:00", "Z"),
                    "bucket": "hour",
                    "timezone": "UTC",
                },
            )
        ).json()
        hourly_by_agg = {s["aggregation"]: s for s in hourly["series"]}
        assert [(p["observed_at"], p["value"]) for p in hourly_by_agg["instant"]["items"]] == [
            ("2026-06-01T13:00:00Z", 11.5),
        ]
        assert [(p["observed_at"], p["value"]) for p in hourly_by_agg["mean"]["items"]] == [
            ("2026-06-01T13:00:00Z", 22.5),
        ]

    async def test_all_reduction_classes_and_worst_quality_in_hour_bucket(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Each reduction class produces a distinct number and buckets take worst quality."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        t1 = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        t2 = datetime(2026, 6, 1, 12, 20, tzinfo=UTC)
        t3 = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
        win_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        win_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    # circular_mean: 350 and 10 -> 0.0 (arithmetic mean would be 180.0!)
                    ObservationSeries(
                        quantity="wind_direction",
                        unit="deg",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=350.0, quality="checked"),
                            ObservationValue(observed_at=t2, value=10.0, quality="checked"),
                        ],
                    ),
                    # sum: 1.2 + 2.3 + 0.5 -> 4.0 (mean would be 1.333, max 2.3)
                    ObservationSeries(
                        quantity="precipitation_amount",
                        unit="mm",
                        aggregation="sum",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=1.2, quality="checked"),
                            ObservationValue(observed_at=t2, value=2.3, quality="unchecked"),
                            ObservationValue(observed_at=t3, value=0.5, quality="checked"),
                        ],
                    ),
                    # max: max(8.0, 15.5, 11.0) -> 15.5 (mean 11.5, sum 34.5)
                    ObservationSeries(
                        quantity="wind_gust_maximum",
                        unit="m/s",
                        aggregation="max",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=8.0, quality="checked"),
                            ObservationValue(observed_at=t2, value=15.5, quality="suspect"),
                            ObservationValue(observed_at=t3, value=11.0, quality="unchecked"),
                        ],
                    ),
                    # min: min(3.5, 1.2, 4.8) -> 1.2 (mean 3.167, max 4.8)
                    ObservationSeries(
                        quantity="wind_speed_minimum",
                        unit="m/s",
                        aggregation="min",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=3.5, quality="checked"),
                            ObservationValue(observed_at=t2, value=1.2, quality="checked"),
                            ObservationValue(observed_at=t3, value=4.8, quality="checked"),
                        ],
                    ),
                    # mean: mean(10.0, 14.0, 18.0) -> 14.0 (sum 42.0, min 10.0, max 18.0)
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=10.0, quality="checked"),
                            ObservationValue(observed_at=t2, value=14.0, quality="checked"),
                            ObservationValue(observed_at=t3, value=18.0, quality="checked"),
                        ],
                    ),
                    # Series aggregation='max' on a mean-default quantity still reduces by max.
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="max",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t1, value=10.0, quality="checked"),
                            ObservationValue(observed_at=t2, value=14.0, quality="checked"),
                            ObservationValue(observed_at=t3, value=18.0, quality="checked"),
                        ],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=17,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        response = await client.get(
            f"{PREFIX}/environment/observations",
            params={
                "from": "2026-06-01T12:00:00Z",
                "to": "2026-06-01T13:00:00Z",
                "bucket": "hour",
                "timezone": "UTC",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["bucket"] == "hour"
        assert body["timezone"] == "UTC"

        # Every referenced source is present with its attribution (E7).
        assert len(body["sources"]) == 1
        assert body["sources"][0]["id"] == str(res.source_id)
        assert body["sources"][0]["attribution"] == "Fixture Weather Service (CC BY 4.0)"

        by_key = {(s["quantity"], s["aggregation"]): s for s in body["series"]}
        for series in body["series"]:
            # Native interval_s stays 600 while top-level bucket is "hour".
            assert series["interval_s"] == 600
            assert len(series["items"]) == 1
            assert series["items"][0]["observed_at"] == "2026-06-01T13:00:00Z"

        wind_dir = by_key[("wind_direction", "mean")]["items"][0]
        assert wind_dir["value"] == pytest.approx(0.0, abs=1e-9)
        assert wind_dir["quality"] == "checked"

        precip = by_key[("precipitation_amount", "sum")]["items"][0]
        assert precip["value"] == pytest.approx(4.0)
        assert precip["quality"] == "unchecked"

        gust = by_key[("wind_gust_maximum", "max")]["items"][0]
        assert gust["value"] == pytest.approx(15.5)
        assert gust["quality"] == "suspect"

        min_wind = by_key[("wind_speed_minimum", "min")]["items"][0]
        assert min_wind["value"] == pytest.approx(1.2)
        assert min_wind["quality"] == "checked"

        temp_mean = by_key[("air_temperature", "mean")]["items"][0]
        assert temp_mean["value"] == pytest.approx(14.0)
        assert temp_mean["quality"] == "checked"

        temp_max = by_key[("air_temperature", "max")]["items"][0]
        assert temp_max["value"] == pytest.approx(18.0)
        assert temp_max["quality"] == "checked"

    async def test_day_bucket_respects_requested_and_station_timezone(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Day buckets split UTC timestamps according to the requested or station timezone."""
        await station.modules(weather=True)
        await station.identity(timezone="Europe/Berlin")
        sf = _session_factory(station)

        # In June, Europe/Berlin is CEST (UTC+2), so local midnight is 22:00 UTC.
        # 21:30Z = 23:30 CEST on June 1; 22:30Z = 00:30 CEST on June 2.
        await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 21, 30, tzinfo=UTC),
                                value=16.0,
                            ),
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 22, 30, tzinfo=UTC),
                                value=12.0,
                            ),
                        ],
                    )
                ],
            ),
            pause_s=0.0,
        )

        # Default timezone comes from station settings (Europe/Berlin) -> two local days.
        berlin = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={
                    "from": "2026-06-01T00:00:00Z",
                    "to": "2026-06-02T00:00:00Z",
                    "bucket": "day",
                },
            )
        ).json()
        assert berlin["timezone"] == "Europe/Berlin"
        assert [(p["observed_at"], p["value"]) for p in berlin["series"][0]["items"]] == [
            ("2026-06-01T22:00:00Z", 16.0),
            ("2026-06-02T22:00:00Z", 12.0),
        ]

        # Explicit UTC merges both readings into the single UTC day ending 2026-06-02T00:00:00Z.
        utc = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={
                    "from": "2026-06-01T00:00:00Z",
                    "to": "2026-06-02T00:00:00Z",
                    "bucket": "day",
                    "timezone": "UTC",
                },
            )
        ).json()
        assert utc["timezone"] == "UTC"
        assert [(p["observed_at"], p["value"]) for p in utc["series"][0]["items"]] == [
            ("2026-06-02T00:00:00Z", 14.0),
        ]

    async def test_filters_alone_and_combined_and_sources_scoping(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Filters ``quantity`` and ``source_id`` work alone and combined with scoped sources."""
        await station.modules(weather=True)
        sf = _session_factory(station)
        ts = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        win_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        win_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        s_res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_sensor_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=ts, value=19.0)],
                    ),
                    ObservationSeries(
                        quantity="relative_humidity",
                        unit="1",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=ts, value=0.60)],
                    ),
                ],
            ),
            pause_s=0.0,
        )
        p_res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=_provider_source(),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=ts, value=20.0)],
                    ),
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=ts, value=4.0)],
                    ),
                ],
                fetch=FetchRecord(
                    window_from_at=win_from,
                    window_to_at=win_to,
                    fetched_at=datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )
        base = {"from": "2026-06-01T12:00:00Z", "to": "2026-06-01T13:00:00Z"}

        # quantity filter alone (comma-separated).
        by_qty = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={**base, "quantity": "wind_speed"},
            )
        ).json()
        assert [(s["source_id"], s["quantity"]) for s in by_qty["series"]] == [
            (str(p_res.source_id), "wind_speed")
        ]
        assert [s["id"] for s in by_qty["sources"]] == [str(p_res.source_id)]

        # source_id filter alone.
        by_src = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={**base, "source_id": str(s_res.source_id)},
            )
        ).json()
        assert {s["quantity"] for s in by_src["series"]} == {
            "air_temperature",
            "relative_humidity",
        }
        assert [s["id"] for s in by_src["sources"]] == [str(s_res.source_id)]

        # Combined quantity + source_id filter.
        combined = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={
                    **base,
                    "quantity": "air_temperature,wind_speed",
                    "source_id": str(s_res.source_id),
                },
            )
        ).json()
        assert [(s["source_id"], s["quantity"]) for s in combined["series"]] == [
            (str(s_res.source_id), "air_temperature")
        ]
        assert [s["id"] for s in combined["sources"]] == [str(s_res.source_id)]

        # Non-matching valid UUID returns empty 200.
        empty = (
            await client.get(
                f"{PREFIX}/environment/observations",
                params={**base, "source_id": str(uuid.UUID(int=9999))},
            )
        ).json()
        assert empty["series"] == []
        assert empty["sources"] == []

    @pytest.mark.parametrize(
        ("params", "expected_pointer", "expected_code"),
        [
            pytest.param(
                {"to": "2026-06-01T13:00:00Z"},
                "from",
                "required",
                id="missing-from",
            ),
            pytest.param(
                {"from": "2026-06-01T12:00:00Z"},
                "to",
                "required",
                id="missing-to",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "quantity": "not_a_real_quantity",
                },
                "quantity",
                "unknown_quantity",
                id="unknown-quantity",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T12:00:00Z",
                },
                "to",
                "invalid_range",
                id="to-equals-from",
            ),
            pytest.param(
                {
                    "from": "2026-06-02T12:00:00Z",
                    "to": "2026-06-01T12:00:00Z",
                },
                "to",
                "invalid_range",
                id="to-before-from",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T00:00:00Z",
                    "to": "2026-06-15T00:00:01Z",
                    "bucket": "native",
                },
                "from",
                "range_too_large",
                id="native-window-over-limit",
            ),
            pytest.param(
                {
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-04-05T00:00:00Z",
                    "bucket": "hour",
                },
                "from",
                "range_too_large",
                id="hour-window-over-limit",
            ),
            pytest.param(
                {
                    "from": "2025-01-01T00:00:00Z",
                    "to": "2026-01-03T00:00:00Z",
                    "bucket": "day",
                },
                "from",
                "range_too_large",
                id="day-window-over-limit",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "source_id": "not-a-uuid",
                },
                "source_id",
                "invalid_format",
                id="invalid-source-id",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "bucket": "week",
                },
                "bucket",
                "not_allowed",
                id="invalid-bucket",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "bucket": "day",
                    "timezone": "Mars/Olympus",
                },
                "timezone",
                "unknown_timezone",
                id="invalid-timezone-day",
            ),
            pytest.param(
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "bucket": "native",
                    "timezone": "Mars/Olympus",
                },
                "timezone",
                "unknown_timezone",
                id="invalid-timezone-native",
            ),
        ],
    )
    async def test_validation_refusals_report_parameter_pointer(
        self,
        client: httpx.AsyncClient,
        station: Station,
        params: dict[str, str],
        expected_pointer: str,
        expected_code: str,
    ) -> None:
        """Invalid parameters return 422 validation_failed with the offending parameter pointer."""
        await station.modules(weather=True)
        response = await client.get(f"{PREFIX}/environment/observations", params=params)
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "validation_failed"
        assert any(
            err["pointer"] == expected_pointer and err["code"] == expected_code
            for err in body["errors"]
        ), body["errors"]


@pytest.mark.integration
class TestEnvironmentBoundedPerformance:
    """R4 & E6: a year of 10-minute values across five series stays bounded in latency."""

    #: Upper bounds (seconds) for a day's native read, a month's daily read, and current read.
    NATIVE_DAY_BOUND_S = 0.5
    DAY_MONTH_BOUND_S = 1.0
    CURRENT_BOUND_S = 0.2

    async def test_year_of_five_10min_series_reads_within_bounds(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Seed 365 days x 5 series (262,800 rows) and verify bounded reads and PK plans."""
        await station.modules(weather=True)
        sf = _session_factory(station)

        year_start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        steps = 365 * 24 * 6  # 52,560 10-minute observations per series
        year_end = year_start + timedelta(minutes=10 * steps)
        start_us = to_epoch_us(year_start)
        step_us = 10 * 60 * 1_000_000
        first_ts = year_start + timedelta(minutes=10)

        # Register source, 5 series, and fetch provenance via core's writer (1 row per series),
        # then bulk-insert the remaining 262,795 rows in one SQLite transaction via executemany
        # so the fixture takes ~0.2 s instead of 12-30+ s on a 2-core runner.
        series_meta: list[tuple[str, str, Aggregation, float]] = [
            ("air_temperature", "Cel", "mean", 10.0),
            ("wind_speed", "m/s", "mean", 2.0),
            ("wind_direction", "deg", "mean", 350.0),
            ("wind_gust_maximum", "m/s", "max", 5.0),
            ("precipitation_amount", "mm", "sum", 0.2),
        ]
        seed_batch = ObservationBatch(
            source=_provider_source(),
            series=[
                ObservationSeries(
                    quantity=qty,
                    unit=unit,
                    aggregation=agg,
                    interval_s=600,
                    observations=[
                        ObservationValue(observed_at=first_ts, value=v0, quality="checked")
                    ],
                )
                for qty, unit, agg, v0 in series_meta
            ],
            fetch=FetchRecord(
                window_from_at=year_start,
                window_to_at=year_end,
                fetched_at=year_end + timedelta(minutes=5),
                adapter="fixture_adapter",
                adapter_version="0.1.0",
                library="fixture_lib",
                library_version="1.0.0",
                options={},
                row_count=len(series_meta),
                outcome="success",
            ),
        )
        result = await write_observation_batch(sf, seed_batch, pause_s=0.0)
        assert result.rows_inserted == 5
        assert result.fetch_id is not None
        fetch_hex = result.fetch_id.hex
        series_hexes = [sid.hex for sid in result.series_ids]

        insert_sql = (
            "INSERT INTO environment_observations "
            "(series_id, observed_at, value, quality, fetch_id) "
            "VALUES (?, ?, ?, ?, ?)"
        )
        async with station.engine.begin() as conn:
            raw_conn = await conn.get_raw_connection()
            driver_conn = raw_conn.driver_connection
            assert driver_conn is not None
            await driver_conn.executemany(
                insert_sql,
                (
                    (
                        series_hexes[0],
                        start_us + step_us * (i + 1),
                        10.0 + (i % 15),
                        "checked",
                        fetch_hex,
                    )
                    for i in range(1, steps)
                ),
            )
            await driver_conn.executemany(
                insert_sql,
                (
                    (
                        series_hexes[1],
                        start_us + step_us * (i + 1),
                        2.0 + (i % 8) * 0.5,
                        "checked",
                        fetch_hex,
                    )
                    for i in range(1, steps)
                ),
            )
            await driver_conn.executemany(
                insert_sql,
                (
                    (
                        series_hexes[2],
                        start_us + step_us * (i + 1),
                        float((350 + (i % 20)) % 360),
                        "checked",
                        fetch_hex,
                    )
                    for i in range(1, steps)
                ),
            )
            await driver_conn.executemany(
                insert_sql,
                (
                    (
                        series_hexes[3],
                        start_us + step_us * (i + 1),
                        5.0 + (i % 12),
                        "checked",
                        fetch_hex,
                    )
                    for i in range(1, steps)
                ),
            )
            await driver_conn.executemany(
                insert_sql,
                (
                    (
                        series_hexes[4],
                        start_us + step_us * (i + 1),
                        0.2 if i % 6 == 0 else 0.0,
                        "checked",
                        fetch_hex,
                    )
                    for i in range(1, steps)
                ),
            )
            await conn.execute(
                text("UPDATE environment_fetches SET row_count = :total WHERE id = :fid"),
                {"total": steps * len(series_meta), "fid": fetch_hex},
            )
            total_rows = (
                await conn.execute(text("SELECT COUNT(*) FROM environment_observations"))
            ).scalar_one()
            fetch_row_count = (
                await conn.execute(
                    text("SELECT row_count FROM environment_fetches WHERE id = :fid"),
                    {"fid": fetch_hex},
                )
            ).scalar_one()
        assert total_rows == 262_800
        assert fetch_row_count == 262_800

        executed: list[tuple[str, Any]] = []

        def _record_query(
            _conn: Any,
            _cursor: Any,
            statement: str,
            parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if "environment_observations" in statement:
                executed.append((statement, parameters))

        async def _fastest_get(
            path: str, params: dict[str, str]
        ) -> tuple[Any, float, list[tuple[str, Any]]]:
            """Read three times: a slow query is slow each time, a busy machine is not."""
            fastest = float("inf")
            for _ in range(3):
                executed.clear()
                t0 = time.perf_counter()
                response = await client.get(f"{PREFIX}/environment/{path}", params=params)
                fastest = min(fastest, time.perf_counter() - t0)
            return response, fastest, list(executed)

        event.listen(Engine, "before_cursor_execute", _record_query)
        try:
            # 1. A day's native request (5 x 144 = 720 points).
            native_resp, native_elapsed, native_queries = await _fastest_get(
                "observations",
                {
                    "from": "2026-07-15T00:00:00Z",
                    "to": "2026-07-16T00:00:00Z",
                    "bucket": "native",
                },
            )

            # 2. A month's day request (31 days, 22,320 rows -> 155 points) in Europe/Berlin.
            month_resp, month_elapsed, month_queries = await _fastest_get(
                "observations",
                {
                    "from": "2026-06-30T22:00:00Z",
                    "to": "2026-07-31T22:00:00Z",
                    "bucket": "day",
                    "timezone": "Europe/Berlin",
                },
            )

            # 3. Current conditions on the 262,800-row table.
            current_resp, current_elapsed, current_queries = await _fastest_get("current", {})
        finally:
            event.remove(Engine, "before_cursor_execute", _record_query)

        assert native_resp.status_code == 200
        native_body = native_resp.json()
        assert len(native_body["series"]) == 5
        assert all(len(s["items"]) == 144 for s in native_body["series"])
        assert 1 <= len(native_queries) <= 6, (
            f"expected 1..6 observation queries, got {len(native_queries)}"
        )
        assert native_elapsed < self.NATIVE_DAY_BOUND_S, (
            f"1-day native read took {native_elapsed:.3f}s (bound {self.NATIVE_DAY_BOUND_S}s)"
        )

        assert month_resp.status_code == 200
        month_body = month_resp.json()
        assert len(month_body["series"]) == 5
        assert all(len(s["items"]) == 31 for s in month_body["series"])
        assert 1 <= len(month_queries) <= 6, (
            f"expected 1..6 observation queries, got {len(month_queries)}"
        )
        assert month_elapsed < self.DAY_MONTH_BOUND_S, (
            f"1-month day read took {month_elapsed:.3f}s (bound {self.DAY_MONTH_BOUND_S}s)"
        )

        assert current_resp.status_code == 200
        assert len(current_resp.json()["items"]) == 5
        assert 1 <= len(current_queries) <= 2, (
            f"expected 1..2 observation queries, got {len(current_queries)}"
        )
        assert current_elapsed < self.CURRENT_BOUND_S, (
            f"current read took {current_elapsed:.3f}s (bound {self.CURRENT_BOUND_S}s)"
        )

        # Verify SQLite uses PRIMARY KEY seeks (never a full table scan of 262,800 rows)
        # for every query that touches environment_observations.
        async with station.engine.connect() as conn:
            raw_conn = await conn.get_raw_connection()
            driver_conn = raw_conn.driver_connection
            assert driver_conn is not None
            for label, queries in (
                ("native", native_queries),
                ("month", month_queries),
                ("current", current_queries),
            ):
                for stmt, params in queries:
                    cursor = await driver_conn.execute(f"EXPLAIN QUERY PLAN {stmt}", params)
                    plan_lines = [row[3] for row in await cursor.fetchall()]
                    await cursor.close()
                    assert any(
                        "SEARCH environment_observations USING PRIMARY KEY" in line
                        for line in plan_lines
                    ), f"{label} query did not seek PK: {plan_lines}"
                    assert not any(
                        "SCAN environment_observations" in line for line in plan_lines
                    ), f"{label} query scanned environment_observations: {plan_lines}"
