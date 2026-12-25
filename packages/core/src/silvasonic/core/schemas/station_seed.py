"""Pydantic schema for ``/etc/silvasonic/station-seed.yml`` (ADR-0057 §2.5, ND6).

The workstation provisioner writes this file to ``data/identity/station-seed.yml``
(mounted at ``/etc/silvasonic/station-seed.yml``).  The Controller's
``ConfigSeeder`` reads it only when inserting a missing ``station`` section
into SQLite, taking ``name``, ``latitude``, ``longitude`` and ``timezone`` over
``defaults.yml`` and ``defaults.override.yml``.

``microphone_profile`` is an expectation for bench verification, not an
instruction for the Controller's profile matcher (ADR-0057 §7 N-11): the schema
accepts it and the seeder applies nothing for it.
"""

from __future__ import annotations

import unicodedata
from functools import cache
from typing import Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

#: Supported major schema version of ``station-seed.yml``.
STATION_SEED_SCHEMA_VERSION = 1

#: Maximum accepted byte size of ``station-seed.yml`` (64 KiB).
STATION_SEED_MAX_BYTES = 64 * 1024

#: Unicode categories refused in station names (control ``Cc`` and format ``Cf``).
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})


@cache
def _timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def _tidy_station_name(value: object) -> object:
    """Normalise to NFC, trim whitespace, and refuse control or invisible characters."""
    if not isinstance(value, str):
        return value
    cleaned = unicodedata.normalize("NFC", value).strip()
    if any(unicodedata.category(ch) in _HIDDEN_CATEGORIES for ch in cleaned):
        raise PydanticCustomError(
            "hidden_character", "A name holds no control or invisible characters"
        )
    return cleaned


class StationSeedStation(BaseModel):
    """Initial station metadata under ``station:`` in ``station-seed.yml``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, max_length=100)
    latitude: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    timezone: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> object:
        return _tidy_station_name(value)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        if value is not None and value not in _timezones():
            raise PydanticCustomError(
                "unknown_timezone", "Not an IANA time zone this station knows"
            )
        return value


class StationSeed(BaseModel):
    """Top-level document of ``/etc/silvasonic/station-seed.yml`` (ADR-0057 §2.5)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    station: StationSeedStation
    microphone_profile: str | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _reject_bool_version(cls, value: object) -> object:
        if isinstance(value, bool):
            raise PydanticCustomError("int_type", "schema_version must be an integer")
        return value
