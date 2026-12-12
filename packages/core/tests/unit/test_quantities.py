"""Unit tests for the environmental quantity catalogue (ADR-0053, R1)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas.quantities import (
    QUANTITIES,
    QUANTITY_CATALOGUE,
    REQUIRED_LABEL_LANGUAGES,
    QuantityDefinition,
    get_quantity,
    is_catalogue_quantity_unit,
    require_catalogue_quantity_unit,
)

EXPECTED_ENTRIES: list[tuple[str, str, str | None]] = [
    ("air_temperature", "Cel", "air_temperature"),
    ("air_temperature_near_ground", "Cel", None),
    ("dew_point_temperature", "Cel", "dew_point_temperature"),
    ("relative_humidity", "1", "relative_humidity"),
    ("air_pressure_station", "hPa", "air_pressure"),
    ("wind_speed", "m/s", "wind_speed"),
    ("wind_speed_minimum", "m/s", None),
    ("wind_speed_rolling_mean_maximum", "m/s", None),
    ("wind_gust_maximum", "m/s", "wind_speed_of_gust"),
    ("wind_direction", "deg", "wind_from_direction"),
    ("wind_gust_direction", "deg", None),
    ("precipitation_amount", "mm", None),
    ("precipitation_duration", "s", None),
    ("precipitation_index", "1", None),
]


@pytest.mark.unit
class TestQuantityCatalogue:
    """The catalogue starts with Arbosphere's keys and UCUM storage units."""

    def test_keys_are_unique(self) -> None:
        """No quantity key appears twice in the catalogue."""
        keys = [entry.key for entry in QUANTITY_CATALOGUE]
        assert len(keys) == len(set(keys))
        assert set(QUANTITIES) == set(keys)

    def test_every_entry_has_en_and_de_labels(self) -> None:
        """Every entry carries non-empty English and German display labels."""
        for entry in QUANTITY_CATALOGUE:
            assert set(entry.labels) >= REQUIRED_LABEL_LANGUAGES, entry.key
            for lang in REQUIRED_LABEL_LANGUAGES:
                assert entry.labels[lang].strip(), f"{entry.key} has empty {lang!r} label"

    def test_initial_entries_match_reference_keys_units_and_cf_names(self) -> None:
        """Keys, UCUM units and CF standard names match quantities_reference.md."""
        actual = [(entry.key, entry.unit, entry.cf_standard_name) for entry in QUANTITY_CATALOGUE]
        assert actual == EXPECTED_ENTRIES

    @pytest.mark.parametrize(("key", "unit", "_cf"), EXPECTED_ENTRIES)
    def test_accepts_every_catalogue_key_and_unit_pair(
        self, key: str, unit: str, _cf: str | None
    ) -> None:
        """Every declared key with its UCUM storage unit is accepted."""
        assert is_catalogue_quantity_unit(key, unit) is True
        entry = require_catalogue_quantity_unit(key, unit)
        assert entry == get_quantity(key)
        assert entry.unit == unit

    @pytest.mark.parametrize(
        ("key", "unit"),
        [
            pytest.param("cloud_cover", "%", id="unknown-key"),
            pytest.param("temperature_c", "Cel", id="old-wide-column-name"),
            pytest.param("", "Cel", id="empty-key"),
        ],
    )
    def test_refuses_quantity_outside_catalogue(self, key: str, unit: str) -> None:
        """A quantity outside the catalogue is refused."""
        assert get_quantity(key) is None
        assert is_catalogue_quantity_unit(key, unit) is False
        with pytest.raises(ValueError, match="Unknown quantity"):
            require_catalogue_quantity_unit(key, unit)

    @pytest.mark.parametrize(
        ("key", "wrong_unit"),
        [
            pytest.param("air_temperature", "K", id="kelvin-instead-of-celsius"),
            pytest.param("air_temperature", "°C", id="symbol-instead-of-ucum"),
            pytest.param("relative_humidity", "%", id="percent-instead-of-fraction"),
            pytest.param("wind_speed", "km/h", id="kmh-instead-of-ms"),
            pytest.param("air_pressure_station", "Pa", id="pa-instead-of-hpa"),
            pytest.param("precipitation_duration", "min", id="minutes-instead-of-seconds"),
        ],
    )
    def test_refuses_known_quantity_with_wrong_unit(self, key: str, wrong_unit: str) -> None:
        """A known key paired with any unit other than its storage unit is refused."""
        assert is_catalogue_quantity_unit(key, wrong_unit) is False
        with pytest.raises(ValueError, match="does not match the catalogue storage unit"):
            require_catalogue_quantity_unit(key, wrong_unit)

    @pytest.mark.parametrize(
        "bad_labels",
        [
            pytest.param({"en": "Only English"}, id="missing-de"),
            pytest.param({"de": "Nur Deutsch"}, id="missing-en"),
            pytest.param({"en": "   ", "de": "Lufttemperatur"}, id="blank-en"),
            pytest.param({"en": "Air temperature", "de": ""}, id="empty-de"),
        ],
    )
    def test_quantity_definition_refuses_missing_or_blank_required_labels(
        self, bad_labels: dict[str, str]
    ) -> None:
        """QuantityDefinition itself enforces non-empty 'en' and 'de' labels."""
        with pytest.raises(ValidationError, match="label"):
            QuantityDefinition(key="custom_metric", unit="1", labels=bad_labels)
