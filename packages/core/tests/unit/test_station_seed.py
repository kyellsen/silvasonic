"""Unit tests for the station-seed.yml schema (ADR-0057 §2.5, ND6 R1-R3)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas.station_seed import (
    STATION_SEED_MAX_BYTES,
    STATION_SEED_SCHEMA_VERSION,
    StationSeed,
    StationSeedStation,
)


@pytest.mark.unit
class TestStationSeedSchema:
    """Validate the station-seed.yml Pydantic contract in core schemas."""

    def test_valid_full_seed_matching_provision_writer_format(self) -> None:
        """Accepts the exact shape emitted by the workstation provision writer."""
        seed = StationSeed.model_validate(
            {
                "schema_version": 1,
                "station": {
                    "name": "Meadow North",
                    "latitude": 53.55,
                    "longitude": 9.99,
                    "timezone": "Europe/Berlin",
                },
                "microphone_profile": "ultramic_384_evo",
            }
        )
        assert seed.schema_version == STATION_SEED_SCHEMA_VERSION == 1
        assert STATION_SEED_MAX_BYTES == 64 * 1024
        assert seed.station == StationSeedStation(
            name="Meadow North",
            latitude=53.55,
            longitude=9.99,
            timezone="Europe/Berlin",
        )
        assert seed.microphone_profile == "ultramic_384_evo"

    def test_valid_seed_with_null_optional_fields_and_integer_coords(self) -> None:
        """Accepts null coordinates/timezone/profile and integer coordinates from YAML."""
        seed = StationSeed.model_validate(
            {
                "schema_version": 1,
                "station": {
                    "name": "Bench 01",
                    "latitude": None,
                    "longitude": None,
                    "timezone": None,
                },
                "microphone_profile": None,
            }
        )
        assert seed.station.name == "Bench 01"
        assert seed.station.latitude is None
        assert seed.station.longitude is None
        assert seed.station.timezone is None
        assert seed.microphone_profile is None

        int_coords = StationSeed.model_validate(
            {
                "schema_version": 1,
                "station": {"name": "Bench 02", "latitude": 54, "longitude": 10},
            }
        )
        assert int_coords.station.latitude == 54.0
        assert int_coords.station.longitude == 10.0

    @pytest.mark.parametrize("bad_version", [0, 2, "1", True, None])
    def test_rejects_unknown_schema_version(self, bad_version: object) -> None:
        """Only schema_version 1 (int, not bool) is accepted."""
        with pytest.raises(ValidationError) as exc_info:
            StationSeed.model_validate(
                {
                    "schema_version": bad_version,
                    "station": {"name": "Bench 01"},
                }
            )
        locs = {".".join(str(p) for p in err["loc"]) for err in exc_info.value.errors()}
        assert "schema_version" in locs

    def test_rejects_unknown_top_level_and_nested_keys(self) -> None:
        """Unknown keys at top level or inside station are refused."""
        with pytest.raises(ValidationError) as top_exc:
            StationSeed.model_validate(
                {
                    "schema_version": 1,
                    "station": {"name": "Bench 01"},
                    "extra_field": "unexpected",
                }
            )
        assert any(err["loc"] == ("extra_field",) for err in top_exc.value.errors())

        with pytest.raises(ValidationError) as nested_exc:
            StationSeed.model_validate(
                {
                    "schema_version": 1,
                    "station": {"name": "Bench 01", "language": "de"},
                }
            )
        assert any(err["loc"] == ("station", "language") for err in nested_exc.value.errors())

    @pytest.mark.parametrize(
        ("station_patch", "expected_field"),
        [
            ({"name": ""}, "station.name"),
            ({"name": "   "}, "station.name"),
            ({"name": "x" * 101}, "station.name"),
            ({"name": "bad\nname"}, "station.name"),
            ({"name": None}, "station.name"),
            ({"name": 123}, "station.name"),
            ({"latitude": 91.0}, "station.latitude"),
            ({"latitude": -91.0}, "station.latitude"),
            ({"latitude": float("nan")}, "station.latitude"),
            ({"latitude": float("inf")}, "station.latitude"),
            ({"latitude": "53.5"}, "station.latitude"),
            ({"latitude": True}, "station.latitude"),
            ({"longitude": 181.0}, "station.longitude"),
            ({"longitude": -181.0}, "station.longitude"),
            ({"longitude": "9.9"}, "station.longitude"),
            ({"timezone": "Not/A_Real_Zone"}, "station.timezone"),
            ({"timezone": 42}, "station.timezone"),
        ],
    )
    def test_rejects_invalid_station_fields(
        self, station_patch: dict[str, object], expected_field: str
    ) -> None:
        """Invalid station field values fail validation on the exact field path."""
        station_data: dict[str, object] = {
            "name": "Bench 01",
            "latitude": 53.5,
            "longitude": 9.9,
            "timezone": "Europe/Berlin",
        }
        station_data.update(station_patch)
        with pytest.raises(ValidationError) as exc_info:
            StationSeed.model_validate({"schema_version": 1, "station": station_data})
        locs = {".".join(str(p) for p in err["loc"]) for err in exc_info.value.errors()}
        assert expected_field in locs
