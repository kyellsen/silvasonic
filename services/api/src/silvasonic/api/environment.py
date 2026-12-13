"""Read-only queries and aggregations over the station's environmental tables (ADR-0053 §2.4).

Every read on ``environment_sources``, ``environment_series``, ``environment_fetches``
and ``environment_observations`` lives in this module; the HTTP routes hold no SQL.
This module never writes any table.

Design choices where the contract leaves room:

*   **Module switch:** both operations are served only while the ``modules`` table
    holds a row ``weather`` with ``enabled = True``; absent or disabled they raise
    ``404 module_unavailable``, identical to a planned operation.
*   **Current-value selection:** one entry per catalogue quantity, choosing first by
    source kind (``sensor`` < ``provider_station`` < ``model_grid``), then newest
    ``observed_at``, then nearer source (smaller ``distance_m``, ``None`` last),
    then finer temporal resolution (``instant`` = 0 before smaller ``interval_s``),
    and finally ``str(series.id)`` so ties are always deterministic.  A ``suspect``
    newest reading is kept and reported as ``suspect``.
*   **Age clamping:** ``age_s`` is ``max(0.0, (time - observed_at).total_seconds())``
    so slight clock skew on an unsynchronised station cannot violate ``age_s >= 0``.
*   **Window limits:** bounded per bucket mode so no request can scan unbounded
    history — 14 days for ``native``, 93 days for ``hour``, and 366 days for ``day``.
*   **Circular mean:** unit-vector mean normalized into ``[0, 360)`` (mapping float
    noise near 360° or 0° cleanly to ``0.0``).  If opposing directions cancel to a
    near-zero resultant vector (``hypot < 1e-12``), falls back deterministically to
    the bucket's last observed angle in ``[0, 360)``.
*   **Empty series/buckets:** buckets with zero observations and series with zero
    observations in the requested window are omitted from ``EnvironmentObservations``,
    and ``sources`` carries exactly the sources referenced by the returned series.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import structlog
from silvasonic.core.database.models import (
    EnvironmentFetch,
    EnvironmentObservation,
    EnvironmentSeries,
    EnvironmentSource,
    Module,
)
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.environment import Aggregation, ObservationQuality, SourceKind
from silvasonic.core.schemas.quantities import QUANTITIES, QUANTITY_CATALOGUE, BucketReduction
from sqlalchemy import Integer, Select, and_, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = structlog.get_logger()

#: Module row in ``modules`` that switches the environmental read routes on or off.
WEATHER_MODULE = "weather"

#: Allowed ``bucket`` query values for ``GET /environment/observations``.
EnvironmentBucket = Literal["native", "hour", "day"]

#: Maximum allowed time span ``to - from`` per bucket mode (ADR-0053, E6).
MAX_WINDOW_BY_BUCKET: Mapping[EnvironmentBucket, timedelta] = {
    "native": timedelta(days=14),
    "hour": timedelta(days=93),
    "day": timedelta(days=366),
}

#: Preference order for ``GET /environment/current``: smaller rank wins (ADR-0053 §2.4).
SOURCE_KIND_RANK: Mapping[SourceKind, int] = {
    "sensor": 0,
    "provider_station": 1,
    "model_grid": 2,
}

#: Quality severity for coarser buckets: larger rank is worse (``suspect > unchecked > checked``).
QUALITY_SEVERITY: Mapping[ObservationQuality, int] = {
    "checked": 0,
    "unchecked": 1,
    "suspect": 2,
}

_QUALITY_BY_SEVERITY: tuple[ObservationQuality, ...] = ("checked", "unchecked", "suspect")

_SOURCE_KINDS: Mapping[str, SourceKind] = {
    "sensor": "sensor",
    "provider_station": "provider_station",
    "model_grid": "model_grid",
}

_AGGREGATIONS: Mapping[str, Aggregation] = {
    "instant": "instant",
    "mean": "mean",
    "sum": "sum",
    "min": "min",
    "max": "max",
}

_QUALITIES: Mapping[str, ObservationQuality] = {
    "unchecked": "unchecked",
    "checked": "checked",
    "suspect": "suspect",
}

#: Canonical display order of quantities from the core catalogue.
_QUANTITY_RANK: Mapping[str, int] = {
    entry.key: index for index, entry in enumerate(QUANTITY_CATALOGUE)
}

_CIRCULAR_ZERO_EPS = 1e-12
_PARTITION_SIZE = 2000


def _decode_timestamp(value: datetime | int | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC)
    return from_epoch_us(int(value))


def _normalise_degrees(angle: float) -> float:
    normalised = angle % 360.0
    if (
        normalised == 360.0
        or math.isclose(normalised, 360.0, abs_tol=_CIRCULAR_ZERO_EPS)
        or math.isclose(normalised, 0.0, abs_tol=_CIRCULAR_ZERO_EPS)
    ):
        return 0.0
    return normalised


def effective_reduction(aggregation: Aggregation, quantity: str) -> BucketReduction:
    """Return the bucket reduction rule for a series of ``(aggregation, quantity)``.

    Series whose own aggregation already fixes the reduction (``max``, ``min``,
    ``sum``) keep that reduction; ``instant`` and ``mean`` series follow the
    quantity's natural reduction declared in :mod:`silvasonic.core.schemas.quantities`.
    """
    if aggregation == "max":
        return "max"
    if aggregation == "min":
        return "min"
    if aggregation == "sum":
        return "sum"
    return QUANTITIES[quantity].reduction


def reduce_values(values: Sequence[float], reduction: BucketReduction) -> float:
    """Combine a non-empty sequence of finite observation values under ``reduction``."""
    if not values:
        msg = "Cannot reduce an empty sequence of values"
        raise ValueError(msg)
    if reduction == "mean":
        return float(values[0]) if len(values) == 1 else sum(values) / len(values)
    if reduction == "sum":
        return float(values[0]) if len(values) == 1 else sum(values)
    if reduction == "min":
        return float(min(values))
    if reduction == "max":
        return float(max(values))
    if len(values) == 1:
        return _normalise_degrees(values[0])
    sin_sum = sum(math.sin(math.radians(angle)) for angle in values)
    cos_sum = sum(math.cos(math.radians(angle)) for angle in values)
    if math.hypot(sin_sum, cos_sum) < _CIRCULAR_ZERO_EPS:
        return _normalise_degrees(values[-1])
    return _normalise_degrees(math.degrees(math.atan2(sin_sum, cos_sum)))


def worst_quality(qualities: Sequence[ObservationQuality]) -> ObservationQuality:
    """Return the worst quality among ``qualities`` (``suspect`` > ``unchecked`` > ``checked``)."""
    if not qualities:
        msg = "Cannot determine worst quality of an empty sequence"
        raise ValueError(msg)
    worst_rank = max(QUALITY_SEVERITY[quality] for quality in qualities)
    return _QUALITY_BY_SEVERITY[worst_rank]


def compute_age_s(now: datetime, observed_at: datetime) -> float:
    """Seconds elapsed between ``observed_at`` and ``now``, clamped at 0.0."""
    return max(0.0, (now.astimezone(UTC) - observed_at.astimezone(UTC)).total_seconds())


def _floor_local_hour(moment_utc: datetime, zone: ZoneInfo) -> datetime:
    local = moment_utc.astimezone(zone)
    return local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)


def bucket_boundaries_us(
    start_utc: datetime,
    end_utc: datetime,
    bucket: Literal["hour", "day"],
    zone: ZoneInfo,
) -> list[int]:
    """Strictly increasing UTC epoch-µs bucket edges covering ``[start_utc, end_utc]``.

    The first boundary lies strictly before ``start_utc`` and the last boundary
    is ``>= end_utc``, so every observation in ``[start_utc, end_utc)`` (instant)
    or ``(start_utc, end_utc]`` (aggregated) maps to a unique bucket end edge.
    """
    end_us = to_epoch_us(end_utc)
    if bucket == "day":
        day = (start_utc - timedelta(days=1)).astimezone(zone).date()
        boundaries: list[int] = []
        while True:
            edge = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
            edge_us = to_epoch_us(edge)
            if not boundaries or edge_us > boundaries[-1]:
                boundaries.append(edge_us)
            if edge_us >= end_us:
                break
            day += timedelta(days=1)
        return boundaries

    current = _floor_local_hour(start_utc - timedelta(hours=1), zone)
    boundaries = [to_epoch_us(current)]
    while boundaries[-1] < end_us:
        step = current + timedelta(hours=1)
        candidate = _floor_local_hour(step, zone)
        candidate_us = to_epoch_us(candidate)
        if candidate_us <= boundaries[-1]:
            candidate = step
            candidate_us = to_epoch_us(candidate)
        current = candidate
        boundaries.append(candidate_us)
    return boundaries


class _BucketAccumulator:
    """Streaming O(1)-memory accumulator for one time bucket of one series."""

    __slots__ = (
        "cos_sum",
        "count",
        "last_value",
        "maximum",
        "minimum",
        "quality_rank",
        "reduction",
        "sin_sum",
        "total",
    )

    def __init__(self, reduction: BucketReduction) -> None:
        self.reduction = reduction
        self.count = 0
        self.total = 0.0
        self.minimum = 0.0
        self.maximum = 0.0
        self.sin_sum = 0.0
        self.cos_sum = 0.0
        self.last_value = 0.0
        self.quality_rank = 0

    def reset(self) -> None:
        self.count = 0
        self.total = 0.0
        self.minimum = 0.0
        self.maximum = 0.0
        self.sin_sum = 0.0
        self.cos_sum = 0.0
        self.last_value = 0.0
        self.quality_rank = 0

    def add(self, value: float, quality: str) -> None:
        rank = QUALITY_SEVERITY[_QUALITIES[quality]]
        if self.count == 0:
            self.count = 1
            self.total = value
            self.minimum = value
            self.maximum = value
            self.last_value = value
            self.quality_rank = rank
            if self.reduction == "circular_mean":
                rad = math.radians(value)
                self.sin_sum = math.sin(rad)
                self.cos_sum = math.cos(rad)
            return

        self.count += 1
        self.last_value = value
        if rank > self.quality_rank:
            self.quality_rank = rank
        if self.reduction in ("mean", "sum"):
            self.total += value
        elif self.reduction == "min":
            if value < self.minimum:
                self.minimum = value
        elif self.reduction == "max":
            if value > self.maximum:
                self.maximum = value
        else:
            rad = math.radians(value)
            self.sin_sum += math.sin(rad)
            self.cos_sum += math.cos(rad)

    def finish(self) -> tuple[float, ObservationQuality]:
        quality = _QUALITY_BY_SEVERITY[self.quality_rank]
        if self.reduction == "mean":
            val = self.last_value if self.count == 1 else self.total / self.count
        elif self.reduction == "sum":
            val = self.total
        elif self.reduction == "min":
            val = self.minimum
        elif self.reduction == "max":
            val = self.maximum
        elif self.count == 1 or math.hypot(self.sin_sum, self.cos_sum) < _CIRCULAR_ZERO_EPS:
            val = _normalise_degrees(self.last_value)
        else:
            val = _normalise_degrees(math.degrees(math.atan2(self.sin_sum, self.cos_sum)))
        return val, quality


# ── Database reads (read-only ORM queries) ────────────────────────────────────


async def weather_module_enabled(session: AsyncSession) -> bool:
    """Return whether the ``weather`` row exists in ``modules`` and is enabled."""
    row = await session.get(Module, WEATHER_MODULE)
    return row is not None and bool(row.enabled)


async def sources_with_last_fetched(
    session: AsyncSession,
    source_ids: Sequence[uuid.UUID] | None = None,
) -> list[tuple[EnvironmentSource, datetime | None]]:
    """Read environmental sources with each source's newest ``fetched_at`` timestamp.

    Uses ``ix_environment_fetches_source_fetched_at`` as a covering index seek
    per source and never scans ``environment_fetches``.
    """
    if source_ids is not None and not source_ids:
        return []
    last_fetched_us = (
        select(func.max(type_coerce(EnvironmentFetch.fetched_at, Integer())))
        .where(EnvironmentFetch.source_id == EnvironmentSource.id)
        .scalar_subquery()
    )
    stmt = select(EnvironmentSource, last_fetched_us)
    if source_ids is not None:
        stmt = stmt.where(EnvironmentSource.id.in_(source_ids))
    rows = (await session.execute(stmt)).all()
    return [(row[0], _decode_timestamp(row[1])) for row in rows]


async def latest_observations_by_series(
    session: AsyncSession,
) -> list[tuple[EnvironmentSeries, datetime | None, float | None, str | None]]:
    """Read every series together with its newest observation (or ``None`` if empty).

    ``LEFT OUTER JOIN`` anchors ``environment_series`` as the outer table so
    SQLite always seeks ``environment_observations`` via ``PRIMARY KEY
    (series_id, observed_at)`` without ever scanning the observations table.
    """
    latest_obs = aliased(EnvironmentObservation)
    max_observed = (
        select(func.max(latest_obs.observed_at))
        .where(latest_obs.series_id == EnvironmentSeries.id)
        .scalar_subquery()
    )
    stmt = select(
        EnvironmentSeries,
        EnvironmentObservation.observed_at,
        EnvironmentObservation.value,
        EnvironmentObservation.quality,
    ).outerjoin(
        EnvironmentObservation,
        and_(
            EnvironmentObservation.series_id == EnvironmentSeries.id,
            EnvironmentObservation.observed_at == max_observed,
        ),
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], _decode_timestamp(row[1]), row[2], row[3]) for row in rows]


async def matching_series(
    session: AsyncSession,
    *,
    quantities: Sequence[str] = (),
    source_ids: Sequence[uuid.UUID] = (),
) -> list[EnvironmentSeries]:
    """Read ``environment_series`` rows matching optional quantity and source filters."""
    stmt = select(EnvironmentSeries)
    if quantities:
        stmt = stmt.where(EnvironmentSeries.quantity.in_(quantities))
    if source_ids:
        stmt = stmt.where(EnvironmentSeries.source_id.in_(source_ids))
    return list((await session.execute(stmt)).scalars())


def series_observations_statement(
    series_id: uuid.UUID,
    aggregation: str,
    start_us: int,
    end_us: int,
) -> Select[int, float, str]:
    """Build the PK-ordered observation range query for one series.

    *   ``instant`` series use ``[start_us, end_us)``.
    *   Aggregated end-of-interval series use ``(start_us, end_us]``.
    """
    observed_us = type_coerce(EnvironmentObservation.observed_at, Integer())
    if aggregation == "instant":
        range_pred = and_(observed_us >= start_us, observed_us < end_us)
    else:
        range_pred = and_(observed_us > start_us, observed_us <= end_us)
    return (
        select(observed_us, EnvironmentObservation.value, EnvironmentObservation.quality)
        .where(EnvironmentObservation.series_id == series_id, range_pred)
        .order_by(observed_us.asc())
    )


async def source_last_observed(
    session: AsyncSession,
    source_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, datetime | None]:
    """Return the newest ``observed_at`` across all series of each source in ``source_ids``."""
    if not source_ids:
        return {}
    max_observed_us = (
        select(func.max(type_coerce(EnvironmentObservation.observed_at, Integer())))
        .where(EnvironmentObservation.series_id == EnvironmentSeries.id)
        .scalar_subquery()
    )
    stmt = select(EnvironmentSeries.source_id, max_observed_us).where(
        EnvironmentSeries.source_id.in_(source_ids)
    )
    rows = (await session.execute(stmt)).all()
    latest: dict[uuid.UUID, int] = {}
    for source_id, observed_us in rows:
        if observed_us is not None:
            ts_us = int(observed_us)
            previous = latest.get(source_id)
            if previous is None or ts_us > previous:
                latest[source_id] = ts_us
    return {
        source_id: from_epoch_us(latest[source_id]) if source_id in latest else None
        for source_id in source_ids
    }


# ── Response builders ─────────────────────────────────────────────────────────


def _source_sort_key(source: EnvironmentSource) -> tuple[int, bool, float, str, str, str]:
    kind = _SOURCE_KINDS[source.kind]
    return (
        SOURCE_KIND_RANK[kind],
        source.distance_m is None,
        source.distance_m or 0.0,
        source.provider,
        source.provider_id,
        str(source.id),
    )


def _quantity_sort_key(quantity: str) -> tuple[int, str]:
    return (_QUANTITY_RANK.get(quantity, len(_QUANTITY_RANK)), quantity)


def _source_model(
    source: EnvironmentSource,
    *,
    last_observed_at: datetime | None,
    last_fetched_at: datetime | None,
) -> v1.EnvironmentSource:
    location = (
        v1.Location(
            latitude=source.latitude,
            longitude=source.longitude,
            elevation_m=source.elevation_m,
        )
        if source.latitude is not None and source.longitude is not None
        else None
    )
    return v1.EnvironmentSource(
        id=source.id,
        kind=_SOURCE_KINDS[source.kind],
        provider=source.provider,
        provider_id=source.provider_id,
        name=source.name,
        location=location,
        distance_m=source.distance_m,
        attribution=source.attribution,
        last_observed_at=last_observed_at,
        last_fetched_at=last_fetched_at,
    )


async def read_current_environment(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> v1.EnvironmentCurrent:
    """Build ``EnvironmentCurrent`` from the station database."""
    response_time = (now or datetime.now(UTC)).astimezone(UTC)
    source_rows = await sources_with_last_fetched(session)
    series_rows = await latest_observations_by_series(session)

    sources_by_id: dict[uuid.UUID, EnvironmentSource] = {src.id: src for src, _ in source_rows}
    last_observed_by_source: dict[uuid.UUID, datetime] = {}

    type _Winner = tuple[
        tuple[int, int, bool, float, int, str],
        EnvironmentSeries,
        EnvironmentSource,
        datetime,
        float,
        ObservationQuality,
    ]
    best_by_quantity: dict[str, _Winner] = {}

    for series, observed_at, value, raw_quality in series_rows:
        if observed_at is None or value is None or raw_quality is None:
            continue
        prev_src_obs = last_observed_by_source.get(series.source_id)
        if prev_src_obs is None or observed_at > prev_src_obs:
            last_observed_by_source[series.source_id] = observed_at

        source = sources_by_id.get(series.source_id)
        if source is None:
            continue
        if series.quantity not in QUANTITIES:
            logger.warning(
                "api.environment_unknown_quantity",
                quantity=series.quantity,
                series_id=str(series.id),
            )
            continue

        kind = _SOURCE_KINDS[source.kind]
        candidate_rank = (
            SOURCE_KIND_RANK[kind],
            -to_epoch_us(observed_at),
            source.distance_m is None,
            source.distance_m or 0.0,
            series.interval_s or 0,
            str(series.id),
        )
        existing = best_by_quantity.get(series.quantity)
        if existing is None or candidate_rank < existing[0]:
            best_by_quantity[series.quantity] = (
                candidate_rank,
                series,
                source,
                observed_at,
                float(value),
                _QUALITIES[raw_quality],
            )

    items: list[v1.EnvironmentCurrentValue] = []
    for quantity in sorted(best_by_quantity, key=_quantity_sort_key):
        _, series, source, observed_at, value, quality = best_by_quantity[quantity]
        entry = QUANTITIES[quantity]
        items.append(
            v1.EnvironmentCurrentValue(
                quantity=quantity,
                labels=dict(entry.labels),
                unit=series.unit,
                value=value,
                observed_at=observed_at,
                age_s=compute_age_s(response_time, observed_at),
                quality=quality,
                aggregation=_AGGREGATIONS[series.aggregation],
                interval_s=series.interval_s,
                height_m=series.height_m,
                source_id=source.id,
                source_kind=_SOURCE_KINDS[source.kind],
            )
        )

    ordered_sources = sorted(source_rows, key=lambda pair: _source_sort_key(pair[0]))
    sources = [
        _source_model(
            src,
            last_observed_at=last_observed_by_source.get(src.id),
            last_fetched_at=last_fetched_at,
        )
        for src, last_fetched_at in ordered_sources
    ]
    return v1.EnvironmentCurrent(time=response_time, items=items, sources=sources)


async def _read_native_points(
    session: AsyncSession,
    series: EnvironmentSeries,
    start_us: int,
    end_us: int,
) -> list[v1.EnvironmentObservationPoint]:
    stmt = series_observations_statement(series.id, series.aggregation, start_us, end_us)
    points: list[v1.EnvironmentObservationPoint] = []
    stream = await session.stream(stmt)
    try:
        async for partition in stream.partitions(_PARTITION_SIZE):
            for observed_us, value, quality in partition:
                points.append(
                    v1.EnvironmentObservationPoint(
                        observed_at=from_epoch_us(int(observed_us)),
                        value=float(value),
                        quality=_QUALITIES[quality],
                    )
                )
    finally:
        await stream.close()
    return points


async def _read_bucketed_points(
    session: AsyncSession,
    series: EnvironmentSeries,
    start_us: int,
    end_us: int,
    boundaries: Sequence[int],
) -> list[v1.EnvironmentObservationPoint]:
    aggregation = _AGGREGATIONS[series.aggregation]
    is_instant = aggregation == "instant"
    reduction = effective_reduction(aggregation, series.quantity)
    stmt = series_observations_statement(series.id, aggregation, start_us, end_us)

    points: list[v1.EnvironmentObservationPoint] = []
    acc = _BucketAccumulator(reduction)
    bucket_idx = 0
    current_end_us: int | None = None
    last_idx = len(boundaries) - 1

    stream = await session.stream(stmt)
    try:
        async for partition in stream.partitions(_PARTITION_SIZE):
            for observed_us_raw, value, quality in partition:
                obs_us = int(observed_us_raw)
                if is_instant:
                    while bucket_idx < last_idx and obs_us >= boundaries[bucket_idx]:
                        bucket_idx += 1
                else:
                    while bucket_idx < last_idx and obs_us > boundaries[bucket_idx]:
                        bucket_idx += 1
                edge_us = boundaries[bucket_idx]

                if current_end_us is not None and edge_us != current_end_us:
                    val, worst = acc.finish()
                    points.append(
                        v1.EnvironmentObservationPoint(
                            observed_at=from_epoch_us(current_end_us),
                            value=val,
                            quality=worst,
                        )
                    )
                    acc.reset()
                current_end_us = edge_us
                acc.add(float(value), quality)
    finally:
        await stream.close()

    if current_end_us is not None and acc.count > 0:
        val, worst = acc.finish()
        points.append(
            v1.EnvironmentObservationPoint(
                observed_at=from_epoch_us(current_end_us),
                value=val,
                quality=worst,
            )
        )
    return points


async def read_environment_observations(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    bucket: EnvironmentBucket,
    zone: ZoneInfo | None,
    quantities: Sequence[str] = (),
    source_ids: Sequence[uuid.UUID] = (),
) -> v1.EnvironmentObservations:
    """Build ``EnvironmentObservations`` over ``[start, end)`` / ``(start, end]``."""
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    response_timezone = "UTC" if bucket == "native" or zone is None else zone.key

    matched = await matching_series(session, quantities=quantities, source_ids=source_ids)
    known_series: list[EnvironmentSeries] = []
    for series in matched:
        if series.quantity not in QUANTITIES:
            logger.warning(
                "api.environment_unknown_quantity",
                quantity=series.quantity,
                series_id=str(series.id),
            )
            continue
        known_series.append(series)

    if not known_series:
        return v1.EnvironmentObservations(
            bucket=bucket, timezone=response_timezone, sources=[], series=[]
        )

    start_us = to_epoch_us(start_utc)
    end_us = to_epoch_us(end_utc)
    boundaries = (
        bucket_boundaries_us(start_utc, end_utc, bucket, zone)
        if bucket != "native" and zone is not None
        else ()
    )

    populated: list[tuple[EnvironmentSeries, list[v1.EnvironmentObservationPoint]]] = []
    for series in known_series:
        points = (
            await _read_native_points(session, series, start_us, end_us)
            if bucket == "native"
            else await _read_bucketed_points(session, series, start_us, end_us, boundaries)
        )
        if points:
            populated.append((series, points))

    if not populated:
        return v1.EnvironmentObservations(
            bucket=bucket, timezone=response_timezone, sources=[], series=[]
        )

    referenced_ids = sorted({series.source_id for series, _ in populated}, key=str)
    source_rows = await sources_with_last_fetched(session, referenced_ids)
    last_observed = await source_last_observed(session, referenced_ids)

    ordered_sources = sorted(source_rows, key=lambda pair: _source_sort_key(pair[0]))
    source_rank = {src.id: index for index, (src, _) in enumerate(ordered_sources)}
    sources = [
        _source_model(
            src,
            last_observed_at=last_observed.get(src.id),
            last_fetched_at=last_fetched_at,
        )
        for src, last_fetched_at in ordered_sources
    ]

    populated.sort(
        key=lambda pair: (
            _quantity_sort_key(pair[0].quantity),
            source_rank.get(pair[0].source_id, len(source_rank)),
            pair[0].aggregation,
            pair[0].interval_s or 0,
            pair[0].height_m is None,
            pair[0].height_m or 0.0,
            str(pair[0].id),
        )
    )
    series_models = [
        v1.EnvironmentSeries(
            id=series.id,
            source_id=series.source_id,
            quantity=series.quantity,
            labels=dict(QUANTITIES[series.quantity].labels),
            unit=series.unit,
            aggregation=_AGGREGATIONS[series.aggregation],
            interval_s=series.interval_s,
            height_m=series.height_m,
            items=points,
        )
        for series, points in populated
    ]
    return v1.EnvironmentObservations(
        bucket=bucket,
        timezone=response_timezone,
        sources=sources,
        series=series_models,
    )
