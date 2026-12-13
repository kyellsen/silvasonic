"""Catalogue of environmental quantities and their UCUM storage units (ADR-0053).

Every environmental observation stored on a station carries a ``quantity`` key
and its storage ``unit`` from this catalogue.  Keys and UCUM storage units
match the sister product Arbosphere so values read across both systems without
a mapping.  Adding a quantity is a new entry here and needs no database
migration.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: Languages every quantity entry must supply a label for.
REQUIRED_LABEL_LANGUAGES: frozenset[str] = frozenset({"en", "de"})

#: Natural reduction rule when aggregating a quantity into coarser time buckets (ADR-0053 §2.4).
BucketReduction = Literal["mean", "sum", "min", "max", "circular_mean"]


class QuantityDefinition(BaseModel):
    """One environmental quantity in the station catalogue."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1, description="Canonical snake_case quantity key")
    unit: str = Field(min_length=1, description="UCUM storage unit code")
    cf_standard_name: str | None = Field(
        default=None,
        description="CF Convention standard name where one exists",
    )
    labels: dict[str, str] = Field(
        description="Display labels by BCP 47 language tag (at least 'en' and 'de')",
    )
    reduction: BucketReduction = Field(
        description="Natural reduction rule when aggregating into coarser time buckets",
    )

    @field_validator("labels")
    @classmethod
    def _validate_required_labels(cls, value: dict[str, str]) -> dict[str, str]:
        missing = sorted(REQUIRED_LABEL_LANGUAGES - set(value))
        if missing:
            msg = f"Quantity labels must include required languages {missing}"
            raise ValueError(msg)
        for lang in sorted(REQUIRED_LABEL_LANGUAGES):
            if not value[lang].strip():
                msg = f"Quantity label for language {lang!r} must be non-empty"
                raise ValueError(msg)
        return value


QUANTITY_CATALOGUE: tuple[QuantityDefinition, ...] = (
    QuantityDefinition(
        key="air_temperature",
        unit="Cel",
        cf_standard_name="air_temperature",
        labels={"en": "Air temperature", "de": "Lufttemperatur"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="air_temperature_near_ground",
        unit="Cel",
        cf_standard_name=None,
        labels={"en": "Air temperature near ground", "de": "Bodennahe Lufttemperatur"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="dew_point_temperature",
        unit="Cel",
        cf_standard_name="dew_point_temperature",
        labels={"en": "Dew point temperature", "de": "Taupunkttemperatur"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="relative_humidity",
        unit="1",
        cf_standard_name="relative_humidity",
        labels={"en": "Relative humidity", "de": "Relative Luftfeuchtigkeit"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="air_pressure_station",
        unit="hPa",
        cf_standard_name="air_pressure",
        labels={"en": "Station air pressure", "de": "Stationsluftdruck"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="wind_speed",
        unit="m/s",
        cf_standard_name="wind_speed",
        labels={"en": "Wind speed", "de": "Windgeschwindigkeit"},
        reduction="mean",
    ),
    QuantityDefinition(
        key="wind_speed_minimum",
        unit="m/s",
        cf_standard_name=None,
        labels={"en": "Minimum wind speed", "de": "Minimale Windgeschwindigkeit"},
        reduction="min",
    ),
    QuantityDefinition(
        key="wind_speed_rolling_mean_maximum",
        unit="m/s",
        cf_standard_name=None,
        labels={
            "en": "Maximum rolling mean wind speed",
            "de": "Maximales gleitendes Windmittel",
        },
        reduction="max",
    ),
    QuantityDefinition(
        key="wind_gust_maximum",
        unit="m/s",
        cf_standard_name="wind_speed_of_gust",
        labels={"en": "Maximum wind gust", "de": "Maximale Windböe"},
        reduction="max",
    ),
    QuantityDefinition(
        key="wind_direction",
        unit="deg",
        cf_standard_name="wind_from_direction",
        labels={"en": "Wind direction", "de": "Windrichtung"},
        reduction="circular_mean",
    ),
    QuantityDefinition(
        key="wind_gust_direction",
        unit="deg",
        cf_standard_name=None,
        labels={"en": "Wind gust direction", "de": "Windböenrichtung"},
        reduction="circular_mean",
    ),
    QuantityDefinition(
        key="precipitation_amount",
        unit="mm",
        cf_standard_name=None,
        labels={"en": "Precipitation amount", "de": "Niederschlagsmenge"},
        reduction="sum",
    ),
    QuantityDefinition(
        key="precipitation_duration",
        unit="s",
        cf_standard_name=None,
        labels={"en": "Precipitation duration", "de": "Niederschlagsdauer"},
        reduction="sum",
    ),
    QuantityDefinition(
        key="precipitation_index",
        unit="1",
        cf_standard_name=None,
        labels={"en": "Precipitation indicator", "de": "Niederschlagsindikator"},
        reduction="max",
    ),
)


def _index_catalogue(
    entries: tuple[QuantityDefinition, ...],
) -> Mapping[str, QuantityDefinition]:
    indexed: dict[str, QuantityDefinition] = {}
    for entry in entries:
        if entry.key in indexed:
            msg = f"Duplicate quantity key in catalogue: {entry.key!r}"
            raise ValueError(msg)
        indexed[entry.key] = entry
    return MappingProxyType(indexed)


#: Read-only lookup table of every quantity by its canonical key.
QUANTITIES: Mapping[str, QuantityDefinition] = _index_catalogue(QUANTITY_CATALOGUE)


def get_quantity(key: str) -> QuantityDefinition | None:
    """Return the catalogue entry for ``key``, or ``None`` if unknown."""
    return QUANTITIES.get(key)


def is_catalogue_quantity_unit(key: str, unit: str) -> bool:
    """Return whether ``(key, unit)`` matches a quantity and storage unit in the catalogue."""
    entry = QUANTITIES.get(key)
    return entry is not None and entry.unit == unit


def require_catalogue_quantity_unit(key: str, unit: str) -> QuantityDefinition:
    """Return the catalogue entry for ``(key, unit)`` or raise ``ValueError``."""
    entry = QUANTITIES.get(key)
    if entry is None:
        msg = f"Unknown quantity {key!r}: not in the environmental quantity catalogue"
        raise ValueError(msg)
    if entry.unit != unit:
        msg = (
            f"Unit {unit!r} for quantity {key!r} does not match the catalogue storage unit "
            f"{entry.unit!r}"
        )
        raise ValueError(msg)
    return entry
