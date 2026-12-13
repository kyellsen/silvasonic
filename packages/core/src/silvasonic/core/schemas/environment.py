"""Write-side environmental observation schemas (ADR-0053, §2.1-2.3).

Every origin of environmental data — a local sensor, a weather service station
or a weather model grid cell — passes through :class:`ObservationBatch` before
reaching the station database.  Values must already use the UCUM storage units
declared in :mod:`silvasonic.core.schemas.quantities`; nothing here converts
units.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from silvasonic.core.schemas.quantities import require_catalogue_quantity_unit

#: Origin kind of an environmental source (ADR-0053 §2.1).
SourceKind = Literal["sensor", "provider_station", "model_grid"]

#: Temporal aggregation of a series (ADR-0053 §2.2).
Aggregation = Literal["instant", "mean", "sum", "min", "max"]

#: Quality state of a stored observation (ADR-0053 §2.2).
ObservationQuality = Literal["unchecked", "checked", "suspect"]

#: Result of one fetch from a weather service or model provider (ADR-0053 §2.2).
#:
#: *   ``success`` — complete window read with at least one observation; replaces
#:     all stored rows of the batch's series in the window.
#: *   ``empty`` — complete window read with zero observations; clears stored rows
#:     of the batch's series in the window.
#: *   ``partial`` — incomplete window read (e.g. mid-fetch timeout) with at least
#:     one observation; upserts delivered rows and never deletes older rows.
#: *   ``failed`` — failed fetch with zero observations; records the attempt and
#:     leaves stored rows untouched.
#: *   ``superseded`` — a later fetch of the same source with an overlapping
#:     window took the write lock before this fetch finished writing; the writer
#:     stopped without writing or deleting further rows and recorded the number
#:     of rows it did write.
FetchOutcome = Literal["success", "empty", "partial", "failed", "superseded"]

#: Natural key of one series under its source.
type SeriesIdentity = tuple[str, Aggregation, int | None, float | None]


def is_in_fetch_window(
    aggregation: Aggregation,
    observed_at: datetime,
    window_from: datetime,
    window_to: datetime,
) -> bool:
    """Return whether ``observed_at`` belongs to the fetch window for ``aggregation``.

    *   ``instant`` series use half-open ``[window_from, window_to)`` so adjacent
        windows partition point readings without overlap or gap.
    *   Aggregated series (``mean``, ``sum``, ``min``, ``max``) carry end-of-interval
        timestamps (ADR-0053 §2.2) and therefore use ``(window_from, window_to]``:
        an interval ending at ``window_to`` belongs to this window, while one
        ending at ``window_from`` belongs to the preceding window.
    """
    if aggregation == "instant":
        return window_from <= observed_at < window_to
    return window_from < observed_at <= window_to


def format_fetch_window(
    aggregation: Aggregation,
    window_from: datetime,
    window_to: datetime,
) -> str:
    """Format the fetch window bounds for diagnostic messages."""
    left, right = ("[", ")") if aggregation == "instant" else ("(", "]")
    return f"{left}{window_from.isoformat()}, {window_to.isoformat()}{right}"


def _reject_bool(value: object) -> object:
    """Refuse Python booleans where a number is expected."""
    if isinstance(value, bool):
        msg = "Boolean values are not allowed for numeric fields"
        raise ValueError(msg)
    return value


def _normalise_utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC."""
    return value.astimezone(UTC)


def normalise_json_object(value: dict[str, Any], *, field_name: str) -> dict[str, Any]:
    """Validate strict JSON serializability (no NaN/Inf/non-JSON types) and canonicalise.

    Round-tripping through :func:`json.dumps` / :func:`json.loads` also converts
    Python tuples to JSON lists so stored and incoming metadata compare equal
    row for row.
    """
    try:
        encoded = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        msg = (
            f"{field_name} must be strictly JSON-serialisable "
            f"(no NaN, Infinity or non-JSON objects): {exc}"
        )
        raise ValueError(msg) from exc
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):
        msg = f"{field_name} must be a JSON object"
        raise ValueError(msg)
    return decoded


class ObservationSource(BaseModel):
    """Origin of a batch of environmental observations (ADR-0053 §2.1)."""

    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    provider: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0, allow_inf_nan=False)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0, allow_inf_nan=False)
    elevation_m: float | None = Field(default=None, allow_inf_nan=False)
    distance_m: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    attribution: str | None = None
    profile: dict[str, Any] = Field(default_factory=dict)

    @field_validator("latitude", "longitude", "elevation_m", "distance_m", mode="before")
    @classmethod
    def _no_bool_numbers(cls, value: object) -> object:
        return _reject_bool(value)

    @field_validator("profile", mode="after")
    @classmethod
    def _json_profile(cls, value: dict[str, Any]) -> dict[str, Any]:
        return normalise_json_object(value, field_name="profile")

    @model_validator(mode="after")
    def _position_pair(self) -> ObservationSource:
        if (self.latitude is None) != (self.longitude is None):
            msg = "Both latitude and longitude must be provided together or both omitted"
            raise ValueError(msg)
        return self


class ObservationValue(BaseModel):
    """One environmental measurement at a UTC instant (ADR-0053 §2.2).

    For an aggregated series ``observed_at`` is the end of the aggregation
    interval in UTC.
    """

    model_config = ConfigDict(extra="forbid")

    observed_at: AwareDatetime
    value: float = Field(allow_inf_nan=False)
    quality: ObservationQuality = "unchecked"

    @field_validator("value", mode="before")
    @classmethod
    def _no_bool_value(cls, value: object) -> object:
        return _reject_bool(value)

    @field_validator("value", mode="after")
    @classmethod
    def _finite_value(cls, value: float) -> float:
        if not math.isfinite(value):
            msg = "Observation value must be finite"
            raise ValueError(msg)
        return value

    @field_validator("observed_at", mode="after")
    @classmethod
    def _utc_observed_at(cls, value: datetime) -> datetime:
        return _normalise_utc(value)


class ObservationSeries(BaseModel):
    """One environmental quantity as delivered by a source (ADR-0053 §2.2)."""

    model_config = ConfigDict(extra="forbid")

    quantity: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    aggregation: Aggregation
    interval_s: int | None = Field(default=None, gt=0)
    height_m: float | None = Field(default=None, allow_inf_nan=False)
    observations: list[ObservationValue] = Field(default_factory=list)

    @field_validator("interval_s", "height_m", mode="before")
    @classmethod
    def _no_bool_metadata(cls, value: object) -> object:
        return _reject_bool(value)

    @model_validator(mode="after")
    def _validate_catalogue_and_interval(self) -> ObservationSeries:
        require_catalogue_quantity_unit(self.quantity, self.unit)
        if self.aggregation == "instant" and self.interval_s is not None:
            msg = "An 'instant' series must not specify interval_s"
            raise ValueError(msg)
        if self.aggregation != "instant" and self.interval_s is None:
            msg = f"Aggregated series ({self.aggregation!r}) must specify interval_s"
            raise ValueError(msg)
        seen_timestamps: set[datetime] = set()
        for obs in self.observations:
            if obs.observed_at in seen_timestamps:
                msg = (
                    f"Duplicate observed_at timestamp {obs.observed_at.isoformat()} "
                    f"in series {self.quantity!r}"
                )
                raise ValueError(msg)
            seen_timestamps.add(obs.observed_at)
        return self

    def identity(self) -> SeriesIdentity:
        """Return the series identity under its source."""
        return (self.quantity, self.aggregation, self.interval_s, self.height_m)


class FetchRecord(BaseModel):
    """Provenance record of one fetch from a provider or model (ADR-0053 §2.2).

    Window membership depends on the series' aggregation: ``instant`` series
    use ``[window_from_at, window_to_at)`` while aggregated end-of-interval
    series use ``(window_from_at, window_to_at]`` in UTC.
    """

    model_config = ConfigDict(extra="forbid")

    window_from_at: AwareDatetime
    window_to_at: AwareDatetime
    fetched_at: AwareDatetime
    adapter: str = Field(min_length=1)
    adapter_version: str = Field(min_length=1)
    library: str = Field(min_length=1)
    library_version: str = Field(min_length=1)
    options: dict[str, Any] = Field(default_factory=dict)
    row_count: int = Field(ge=0)
    outcome: FetchOutcome
    error_message: str | None = None

    @field_validator("row_count", mode="before")
    @classmethod
    def _no_bool_row_count(cls, value: object) -> object:
        return _reject_bool(value)

    @field_validator("options", mode="after")
    @classmethod
    def _json_options(cls, value: dict[str, Any]) -> dict[str, Any]:
        return normalise_json_object(value, field_name="options")

    @field_validator("window_from_at", "window_to_at", "fetched_at", mode="after")
    @classmethod
    def _utc_timestamps(cls, value: datetime) -> datetime:
        return _normalise_utc(value)

    @model_validator(mode="after")
    def _window_order(self) -> FetchRecord:
        if self.window_to_at <= self.window_from_at:
            msg = "window_to_at must be strictly after window_from_at"
            raise ValueError(msg)
        return self


class ObservationBatch(BaseModel):
    """One batch of environmental observations handed to core's writer (ADR-0053 §2.3)."""

    model_config = ConfigDict(extra="forbid")

    source: ObservationSource
    series: list[ObservationSeries]
    fetch: FetchRecord | None = None

    @model_validator(mode="after")
    def _validate_batch_invariants(self) -> ObservationBatch:
        if self.source.kind == "sensor" and self.fetch is not None:
            msg = "A 'sensor' batch must not carry a fetch record"
            raise ValueError(msg)
        if self.source.kind != "sensor" and self.fetch is None:
            msg = f"A {self.source.kind!r} batch must carry a fetch record"
            raise ValueError(msg)

        seen: set[SeriesIdentity] = set()
        for item in self.series:
            key = item.identity()
            if key in seen:
                msg = f"Duplicate series identity in batch: {key!r}"
                raise ValueError(msg)
            seen.add(key)

        if self.fetch is not None:
            total_observations = sum(len(item.observations) for item in self.series)
            if self.fetch.outcome == "superseded":
                msg = (
                    "'superseded' is assigned by the writer when a later overlapping fetch "
                    "arrives and cannot be submitted on an incoming batch"
                )
                raise ValueError(msg)
            if self.fetch.outcome == "failed" and total_observations > 0:
                msg = "A failed fetch batch must not carry observations"
                raise ValueError(msg)
            if self.fetch.outcome == "empty" and total_observations > 0:
                msg = "An 'empty' fetch batch must not carry observations"
                raise ValueError(msg)
            if self.fetch.outcome in ("success", "partial") and total_observations == 0:
                msg = (
                    f"A {self.fetch.outcome!r} fetch batch must carry at least one observation "
                    "(use outcome='empty' when the source returned no rows)"
                )
                raise ValueError(msg)
            if self.fetch.row_count != total_observations:
                msg = (
                    f"fetch.row_count ({self.fetch.row_count}) does not match the number of "
                    f"observations in the batch ({total_observations})"
                )
                raise ValueError(msg)

            window_from = self.fetch.window_from_at
            window_to = self.fetch.window_to_at
            for item in self.series:
                for obs in item.observations:
                    if not is_in_fetch_window(
                        item.aggregation, obs.observed_at, window_from, window_to
                    ):
                        bounds = format_fetch_window(item.aggregation, window_from, window_to)
                        msg = (
                            f"Observation timestamp {obs.observed_at.isoformat()} lies outside "
                            f"fetch window {bounds}"
                        )
                        raise ValueError(msg)
        return self
