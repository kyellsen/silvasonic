"""Unit tests for ObservationBatch and FetchRecord schemas (ADR-0053, R2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas.environment import (
    FetchRecord,
    ObservationBatch,
    ObservationSeries,
    ObservationSource,
    ObservationValue,
)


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


def _fetch_record(**overrides: Any) -> FetchRecord:
    defaults: dict[str, Any] = {
        "window_from_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
        "window_to_at": datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
        "fetched_at": datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
        "adapter": "fixture_adapter",
        "adapter_version": "0.1.0",
        "library": "fixture_lib",
        "library_version": "1.2.3",
        "options": {"si_units": False, "skip_empty": False},
        "row_count": 1,
        "outcome": "success",
    }
    defaults.update(overrides)
    return FetchRecord(**defaults)


def _instant_series(**overrides: Any) -> ObservationSeries:
    defaults: dict[str, Any] = {
        "quantity": "air_temperature",
        "unit": "Cel",
        "aggregation": "instant",
        "interval_s": None,
        "height_m": 1.5,
        "observations": [
            ObservationValue(
                observed_at=datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                value=18.4,
                quality="unchecked",
            )
        ],
    }
    defaults.update(overrides)
    return ObservationSeries(**defaults)


def _mean_series(**overrides: Any) -> ObservationSeries:
    defaults: dict[str, Any] = {
        "quantity": "wind_speed",
        "unit": "m/s",
        "aggregation": "mean",
        "interval_s": 600,
        "height_m": 10.0,
        "observations": [
            ObservationValue(
                observed_at=datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                value=4.2,
                quality="checked",
            )
        ],
    }
    defaults.update(overrides)
    return ObservationSeries(**defaults)


@pytest.mark.unit
class TestObservationBatchValid:
    """Valid sensor, provider_station and model_grid batches pass validation."""

    def test_valid_sensor_batch_without_fetch_record(self) -> None:
        """A sensor batch has no fetch record and accepts instant readings."""
        batch = ObservationBatch(
            source=_sensor_source(),
            series=[_instant_series()],
            fetch=None,
        )
        assert batch.source.kind == "sensor"
        assert batch.fetch is None
        assert batch.series[0].observations[0].observed_at.tzinfo == UTC

    def test_valid_provider_station_and_model_grid_batches_carry_fetch_record(self) -> None:
        """Both provider_station and model_grid batches carry their fetch record."""
        for kind in ("provider_station", "model_grid"):
            batch = ObservationBatch(
                source=_provider_source(kind=kind),
                series=[_mean_series()],
                fetch=_fetch_record(),
            )
            assert batch.source.kind == kind
            assert batch.fetch is not None
            assert batch.fetch.outcome == "success"

    def test_non_utc_aware_datetimes_are_normalised_to_utc(self) -> None:
        """An aware datetime with another offset is stored in UTC."""
        plus_two = timezone(timedelta(hours=2))
        obs = ObservationValue(
            observed_at=datetime(2026, 6, 1, 14, 10, tzinfo=plus_two),
            value=21.0,
            quality="suspect",
        )
        assert obs.observed_at == datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        assert obs.observed_at.tzinfo == UTC

        fetch = _fetch_record(
            window_from_at=datetime(2026, 6, 1, 14, 0, tzinfo=plus_two),
            window_to_at=datetime(2026, 6, 1, 15, 0, tzinfo=plus_two),
            fetched_at=datetime(2026, 6, 1, 15, 5, tzinfo=plus_two),
        )
        assert fetch.window_from_at == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        assert fetch.window_to_at == datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        assert fetch.fetched_at == datetime(2026, 6, 1, 13, 5, tzinfo=UTC)


@pytest.mark.unit
class TestObservationBatchRefusals:
    """Every refusal required by R2 and ADR-0053 §2.2-2.3."""

    def test_refuses_quantity_outside_catalogue(self) -> None:
        """A quantity not in the catalogue is refused."""
        with pytest.raises(ValidationError, match="Unknown quantity"):
            _instant_series(quantity="cloud_cover", unit="1")

    def test_refuses_unit_other_than_catalogue_storage_unit(self) -> None:
        """A known quantity with another unit is refused without conversion."""
        with pytest.raises(ValidationError, match="storage unit"):
            _mean_series(quantity="wind_speed", unit="km/h")

    def test_refuses_naive_observed_at(self) -> None:
        """An observation timestamp without time zone is refused."""
        with pytest.raises(ValidationError):
            ObservationValue(
                observed_at=datetime(2026, 6, 1, 12, 10),
                value=15.0,
                quality="unchecked",
            )

    @pytest.mark.parametrize("field_name", ["window_from_at", "window_to_at", "fetched_at"])
    def test_refuses_naive_fetch_timestamps(self, field_name: str) -> None:
        """Every timestamp on FetchRecord must carry a time zone."""
        with pytest.raises(ValidationError):
            _fetch_record(**{field_name: datetime(2026, 6, 1, 12, 0)})

    @pytest.mark.parametrize(
        "bad_value",
        [
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="pos-inf"),
            pytest.param(float("-inf"), id="neg-inf"),
            pytest.param(True, id="bool-true"),
        ],
    )
    def test_refuses_non_finite_or_boolean_value(self, bad_value: Any) -> None:
        """NaN, infinities and booleans are refused as observation values."""
        with pytest.raises(ValidationError):
            ObservationValue(
                observed_at=datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                value=bad_value,
                quality="unchecked",
            )

    def test_refuses_instant_series_with_interval(self) -> None:
        """An instant series must not carry interval_s."""
        with pytest.raises(ValidationError, match="instant"):
            _instant_series(aggregation="instant", interval_s=600)

    @pytest.mark.parametrize("aggregation", ["mean", "sum", "min", "max"])
    def test_refuses_aggregated_series_without_interval(self, aggregation: str) -> None:
        """An aggregated series must specify a positive interval_s."""
        with pytest.raises(ValidationError, match="interval_s"):
            _mean_series(aggregation=aggregation, interval_s=None)

    @pytest.mark.parametrize("bad_interval", [0, -60, True])
    def test_refuses_non_positive_or_boolean_interval(self, bad_interval: Any) -> None:
        """interval_s must be a strictly positive integer."""
        with pytest.raises(ValidationError):
            _mean_series(aggregation="mean", interval_s=bad_interval)

    def test_refuses_fetch_record_on_sensor_batch(self) -> None:
        """A sensor batch must not carry a fetch record."""
        with pytest.raises(ValidationError, match="sensor"):
            ObservationBatch(
                source=_sensor_source(),
                series=[_instant_series()],
                fetch=_fetch_record(),
            )

    @pytest.mark.parametrize("kind", ["provider_station", "model_grid"])
    def test_refuses_provider_or_model_batch_without_fetch_record(self, kind: str) -> None:
        """A provider_station or model_grid batch must carry a fetch record."""
        with pytest.raises(ValidationError, match="fetch"):
            ObservationBatch(
                source=_provider_source(kind=kind),
                series=[_mean_series()],
                fetch=None,
            )

    def test_refuses_unknown_quality_state(self) -> None:
        """Only the three quality states of §2.2 are accepted."""
        with pytest.raises(ValidationError):
            ObservationValue.model_validate(
                {
                    "observed_at": datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                    "value": 10.0,
                    "quality": "valid",
                }
            )

    def test_refuses_inverted_or_empty_fetch_window(self) -> None:
        """window_to_at must be strictly after window_from_at."""
        same = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        with pytest.raises(ValidationError, match="window_to_at"):
            _fetch_record(window_from_at=same, window_to_at=same)
        with pytest.raises(ValidationError, match="window_to_at"):
            _fetch_record(
                window_from_at=datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
                window_to_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            )

    def test_refuses_observation_outside_fetch_window(self) -> None:
        """Instant series use [from, to); aggregated end-of-interval series use (from, to]."""
        window_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        window_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        # Instant series: window_from is included, window_to is excluded.
        instant_ok = ObservationBatch(
            source=_provider_source(),
            series=[
                _instant_series(
                    observations=[
                        ObservationValue(observed_at=window_from, value=18.0, quality="checked")
                    ]
                )
            ],
            fetch=_fetch_record(window_from_at=window_from, window_to_at=window_to, row_count=1),
        )
        assert instant_ok.series[0].observations[0].observed_at == window_from

        with pytest.raises(ValidationError, match="window"):
            ObservationBatch(
                source=_provider_source(),
                series=[
                    _instant_series(
                        observations=[
                            ObservationValue(observed_at=window_to, value=18.0, quality="checked")
                        ]
                    )
                ],
                fetch=_fetch_record(
                    window_from_at=window_from, window_to_at=window_to, row_count=1
                ),
            )

        # Aggregated series (observed_at = end of interval):
        # window_to (12:50..13:00) is included; window_from (11:50..12:00) is excluded.
        agg_ok = ObservationBatch(
            source=_provider_source(),
            series=[
                _mean_series(
                    observations=[
                        ObservationValue(observed_at=window_to, value=3.0, quality="checked")
                    ]
                )
            ],
            fetch=_fetch_record(window_from_at=window_from, window_to_at=window_to, row_count=1),
        )
        assert agg_ok.series[0].observations[0].observed_at == window_to

        with pytest.raises(ValidationError, match="window"):
            ObservationBatch(
                source=_provider_source(),
                series=[
                    _mean_series(
                        observations=[
                            ObservationValue(observed_at=window_from, value=3.0, quality="checked")
                        ]
                    )
                ],
                fetch=_fetch_record(
                    window_from_at=window_from, window_to_at=window_to, row_count=1
                ),
            )

    def test_refuses_contradictory_fetch_outcome_or_row_count(self) -> None:
        """Fetch outcome and row_count must match the batch's actual observations (L1)."""
        with pytest.raises(ValidationError, match="empty"):
            ObservationBatch(
                source=_provider_source(),
                series=[_mean_series()],
                fetch=_fetch_record(outcome="empty", row_count=0),
            )

        with pytest.raises(ValidationError, match="row_count"):
            ObservationBatch(
                source=_provider_source(),
                series=[_mean_series()],
                fetch=_fetch_record(outcome="success", row_count=5),
            )

        for outcome in ("success", "partial"):
            with pytest.raises(ValidationError, match="observation"):
                ObservationBatch(
                    source=_provider_source(),
                    series=[_mean_series(observations=[])],
                    fetch=_fetch_record(outcome=outcome, row_count=0),
                )

        with pytest.raises(ValidationError, match="row_count"):
            ObservationBatch(
                source=_provider_source(),
                series=[],
                fetch=_fetch_record(outcome="failed", row_count=2),
            )

        with pytest.raises(ValidationError, match="failed"):
            ObservationBatch(
                source=_provider_source(),
                series=[_mean_series()],
                fetch=_fetch_record(outcome="failed", row_count=1),
            )

    def test_refuses_duplicate_timestamps_within_one_series(self) -> None:
        """A series must not carry two observations with the same observed_at (L1)."""
        ts = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        with pytest.raises(ValidationError, match="Duplicate"):
            _mean_series(
                observations=[
                    ObservationValue(observed_at=ts, value=3.0, quality="unchecked"),
                    ObservationValue(observed_at=ts, value=4.0, quality="checked"),
                ]
            )

    def test_profile_and_options_normalise_json_and_refuse_non_json_values(self) -> None:
        """JSON fields normalise tuples to lists and refuse NaN or datetimes at validation (L4)."""
        src = _sensor_source(profile={"pins": (1, 2), "nested": {"flags": (True, False)}})
        assert src.profile == {"pins": [1, 2], "nested": {"flags": [True, False]}}

        fetch = _fetch_record(options={"datasets": ("wind", "temperature_air")})
        assert fetch.options == {"datasets": ["wind", "temperature_air"]}

        for bad_mapping in (
            {"x": float("nan")},
            {"x": float("inf")},
            {"t": datetime(2026, 6, 1, 12, 0, tzinfo=UTC)},
        ):
            with pytest.raises(ValidationError, match="JSON"):
                _sensor_source(profile=bad_mapping)
            with pytest.raises(ValidationError, match="JSON"):
                _fetch_record(options=bad_mapping)

    def test_refuses_duplicate_series_in_same_batch(self) -> None:
        """Two series with the same identity in one batch are refused."""
        with pytest.raises(ValidationError, match="Duplicate series"):
            ObservationBatch(
                source=_sensor_source(),
                series=[_instant_series(), _instant_series()],
                fetch=None,
            )

    def test_refuses_half_specified_position(self) -> None:
        """Latitude and longitude must be given together or both omitted."""
        with pytest.raises(ValidationError, match="latitude and longitude"):
            _sensor_source(latitude=0.0, longitude=None)
        with pytest.raises(ValidationError, match="latitude and longitude"):
            _sensor_source(latitude=None, longitude=0.0)

    def test_superseded_is_a_valid_fetch_outcome_but_refused_as_batch_input(self) -> None:
        """P3: superseded is valid in FetchRecord and refused on an incoming ObservationBatch."""
        record = _fetch_record(outcome="superseded", row_count=0)
        assert record.outcome == "superseded"
        with pytest.raises(ValidationError, match="superseded"):
            ObservationBatch(
                source=_provider_source(),
                series=[_mean_series(observations=[])],
                fetch=record,
            )
