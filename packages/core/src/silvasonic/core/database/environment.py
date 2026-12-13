"""Single write path for the station's environmental tables (ADR-0053, §2.3).

This module is the only writer of ``environment_sources``, ``environment_series``,
``environment_fetches`` and ``environment_observations`` (enforced by
``tests/unit/test_gate_table_writers.py``).

*   **No unit conversion:** every series must already carry its UCUM storage
    unit from :mod:`silvasonic.core.schemas.quantities`; anything else is
    refused before any transaction opens.
*   **Sensor batches** (``kind == "sensor"``) add new observations and ignore
    timestamps already stored (``ON CONFLICT DO NOTHING``), so repeated
    deliveries change nothing row for row.
*   **Provider and model batches** (``kind in {"provider_station", "model_grid"}``)
    record the fetch in ``environment_fetches`` with crash-safe ordering:
    a provisional ``failed`` fetch row is written first, new observations are
    upserted chunk by chunk so readers never see an empty window and a crash
    never loses a replaced value, stale rows outside the batch (for ``success``
    and ``empty`` outcomes only; ``partial`` never deletes) are removed in
    chunks within the series' window (``[window_from_at, window_to_at)`` for
    ``instant``, ``(window_from_at, window_to_at]`` for aggregated series),
    and the final commit atomically marks the fetch's final outcome.  Fetches
    of one source are ordered by the order in which they took the write lock
    (``BEGIN IMMEDIATE``) when recording their fetch row, not by the wall
    clock: inside the metadata transaction the writer reads the source's
    highest stored fetch id and, where a fresh UUIDv7 does not sort after it,
    mints a UUIDv7 that does.  Inside every subsequent write transaction,
    before writing or deleting anything, the writer checks whether a later
    fetch of the same source with an overlapping window exists; if so it
    writes nothing more, deletes nothing, and ends with outcome ``superseded``
    and the count of rows it did write.  Row-level upserts
    (``fetch_id <= excluded.fetch_id``) and stale deletions
    (``fetch_id < :fetch_id``) compare those write-lock-ordered fetch
    identifiers as defense in depth.
*   **Bounded short transactions without starving other writers:** the SQLite
    station database has one writer at a time (ADR-0037), and SQLite's default
    busy handler sleeps up to 100 ms between lock polls.  Every transaction
    writes or deletes at most :data:`MAX_ROWS_PER_TRANSACTION` (500) rows,
    scans at most :data:`MAX_SCAN_ROWS_PER_TRANSACTION` (10,000) rows when
    checking for retracted observations, and pauses
    :data:`INTER_TRANSACTION_PAUSE_S` (120 ms) before opening each subsequent
    write transaction of a batch so a waiting writer (such as the Indexer)
    wakes into an unlocked gap instead of starving across chunks.  The pause
    runs between consecutive transactions within one batch (not before the
    first transaction or after the last); callers looping over many
    back-to-back batches should pause :data:`INTER_TRANSACTION_PAUSE_S` between
    calls if the inter-batch seam matters.  The wall-clock cost is ~0.12 s per
    extra transaction (~5 s for 20,000 rows, ~13 s for one 10-minute annual
    series of 52,560 rows, and ~4 min for a 1,000,000-row multi-series
    backfill).
"""

from __future__ import annotations

import asyncio
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Any, cast

from silvasonic.core.database.models.environment import (
    EnvironmentFetch,
    EnvironmentObservation,
    EnvironmentSeries,
    EnvironmentSource,
)
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.environment import (
    Aggregation,
    FetchOutcome,
    FetchRecord,
    ObservationBatch,
    ObservationSeries,
    ObservationSource,
    format_fetch_window,
    is_in_fetch_window,
    normalise_json_object,
)
from silvasonic.core.schemas.quantities import require_catalogue_quantity_unit
from sqlalchemy import ColumnElement, CursorResult, and_, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Maximum number of observation rows deleted or inserted in one write transaction.
MAX_ROWS_PER_TRANSACTION = 500

#: Maximum number of observation rows scanned for stale cleanup in one write transaction.
MAX_SCAN_ROWS_PER_TRANSACTION = 10_000

#: Pause between consecutive write transactions of one batch, in seconds.
#:
#: Exceeds SQLite's maximum 100 ms ``sqliteDefaultBusyCallback`` sleep step so
#: another process waiting on ``BEGIN IMMEDIATE`` acquires the write lock after
#: waiting at most for one chunk instead of starving across dozens of chunks.
INTER_TRANSACTION_PAUSE_S = 0.12

_INTERRUPTED_MESSAGE = "write interrupted before completion"

_UUID7_MAX_TS_MS = (1 << 48) - 1
_UUID7_RAND_A_MASK = (1 << 12) - 1
_UUID7_RAND_B_MASK = (1 << 62) - 1


class EnvironmentWriteError(RuntimeError):
    """The batch contradicts stored source or series metadata."""


@dataclass(frozen=True)
class WriteResult:
    """Outcome of writing one :class:`ObservationBatch`."""

    source_id: uuid.UUID
    series_ids: tuple[uuid.UUID, ...]
    fetch_id: uuid.UUID | None
    rows_inserted: int
    rows_deleted: int
    transactions: int
    outcome: FetchOutcome | None = None


def _mint_ordered_fetch_id(previous: uuid.UUID | None) -> uuid.UUID:
    """Return a UUIDv7 for a fetch that sorts strictly after ``previous``.

    Fetches of one source are ordered by write-lock acquisition order rather
    than by wall-clock time: when a fresh UUIDv7 does not sort after the
    source's highest stored fetch id (for instance after a clock step back),
    mint a valid RFC 9562 UUIDv7 strictly greater than ``previous``.
    """
    candidate = uuid7()
    if previous is None or candidate > previous:
        return candidate

    prev_int = previous.int
    prev_ts_ms = prev_int >> 80
    if prev_ts_ms < _UUID7_MAX_TS_MS:
        next_ts_ms = prev_ts_ms + 1
        rand_a = (candidate.int >> 64) & _UUID7_RAND_A_MASK
        rand_b = candidate.int & _UUID7_RAND_B_MASK
        minted = uuid.UUID(
            int=(next_ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
        )
        assert minted > previous
        return minted

    prev_payload = (((prev_int >> 64) & _UUID7_RAND_A_MASK) << 62) | (prev_int & _UUID7_RAND_B_MASK)
    next_payload = prev_payload + 1
    if next_payload >= (1 << 74):
        msg = "Cannot mint a UUIDv7 greater than the maximum representable UUIDv7"
        raise OverflowError(msg)
    rand_a = next_payload >> 62
    rand_b = next_payload & _UUID7_RAND_B_MASK
    minted = uuid.UUID(
        int=(prev_ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    )
    if minted <= previous:
        msg = "Cannot mint a UUIDv7 strictly greater than the stored fetch id"
        raise OverflowError(msg)
    return minted


def _require_aware_utc(value: datetime, *, field_name: str) -> datetime:
    """Refuse naive datetimes and convert aware ones to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        msg = f"{field_name} must be timezone-aware (got naive datetime {value.isoformat()})"
        raise ValueError(msg)
    return value.astimezone(UTC)


def _validate_batch_for_write(
    batch: ObservationBatch, chunk_size: int, pause_s: float
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Re-check write invariants so unvalidated or bypassed batches cannot enter the DB."""
    if isinstance(chunk_size, bool) or not (1 <= chunk_size <= MAX_ROWS_PER_TRANSACTION):
        msg = f"chunk_size must be between 1 and {MAX_ROWS_PER_TRANSACTION}, got {chunk_size!r}"
        raise ValueError(msg)
    if isinstance(pause_s, bool) or not math.isfinite(pause_s) or pause_s < 0.0:
        msg = f"pause_s must be a finite non-negative number, got {pause_s!r}"
        raise ValueError(msg)

    if batch.source.kind == "sensor" and batch.fetch is not None:
        msg = "A 'sensor' batch must not carry a fetch record"
        raise ValueError(msg)
    if batch.source.kind != "sensor" and batch.fetch is None:
        msg = f"A {batch.source.kind!r} batch must carry a fetch record"
        raise ValueError(msg)

    profile = normalise_json_object(batch.source.profile, field_name="profile")
    options = (
        normalise_json_object(batch.fetch.options, field_name="options")
        if batch.fetch is not None
        else None
    )

    seen_series: set[tuple[str, Aggregation, int | None, float | None]] = set()
    total_observations = 0
    for item in batch.series:
        require_catalogue_quantity_unit(item.quantity, item.unit)
        if item.aggregation == "instant" and item.interval_s is not None:
            msg = "An 'instant' series must not specify interval_s"
            raise ValueError(msg)
        if item.aggregation != "instant" and item.interval_s is None:
            msg = f"Aggregated series ({item.aggregation!r}) must specify interval_s"
            raise ValueError(msg)
        key = item.identity()
        if key in seen_series:
            msg = f"Duplicate series identity in batch: {key!r}"
            raise ValueError(msg)
        seen_series.add(key)

        seen_timestamps: set[datetime] = set()
        for obs in item.observations:
            observed_utc = _require_aware_utc(obs.observed_at, field_name="observed_at")
            if isinstance(obs.value, bool) or not math.isfinite(obs.value):
                msg = f"Observation value must be a finite non-boolean number, got {obs.value!r}"
                raise ValueError(msg)
            if observed_utc in seen_timestamps:
                msg = (
                    f"Duplicate observed_at timestamp {observed_utc.isoformat()} "
                    f"in series {item.quantity!r}"
                )
                raise ValueError(msg)
            seen_timestamps.add(observed_utc)
        total_observations += len(item.observations)

    if batch.fetch is not None:
        window_from = _require_aware_utc(batch.fetch.window_from_at, field_name="window_from_at")
        window_to = _require_aware_utc(batch.fetch.window_to_at, field_name="window_to_at")
        _require_aware_utc(batch.fetch.fetched_at, field_name="fetched_at")
        if window_to <= window_from:
            msg = "window_to_at must be strictly after window_from_at"
            raise ValueError(msg)

        if batch.fetch.outcome == "superseded":
            msg = (
                "'superseded' is assigned by the writer when a later overlapping fetch "
                "arrives and cannot be submitted on an incoming batch"
            )
            raise ValueError(msg)
        if batch.fetch.outcome == "failed" and total_observations > 0:
            msg = "A failed fetch batch must not carry observations"
            raise ValueError(msg)
        if batch.fetch.outcome == "empty" and total_observations > 0:
            msg = "An 'empty' fetch batch must not carry observations"
            raise ValueError(msg)
        if batch.fetch.outcome in ("success", "partial") and total_observations == 0:
            msg = f"A {batch.fetch.outcome!r} fetch batch must carry at least one observation"
            raise ValueError(msg)
        if batch.fetch.row_count != total_observations:
            msg = (
                f"fetch.row_count ({batch.fetch.row_count}) does not match the number of "
                f"observations in the batch ({total_observations})"
            )
            raise ValueError(msg)

        for item in batch.series:
            for obs in item.observations:
                observed_utc = obs.observed_at.astimezone(UTC)
                if not is_in_fetch_window(item.aggregation, observed_utc, window_from, window_to):
                    bounds = format_fetch_window(item.aggregation, window_from, window_to)
                    msg = (
                        f"Observation timestamp {observed_utc.isoformat()} lies outside "
                        f"fetch window {bounds}"
                    )
                    raise ValueError(msg)

    return profile, options


def _window_clause(
    aggregation: Aggregation,
    window_from: datetime,
    window_to: datetime,
) -> ColumnElement[bool]:
    """SQL predicate for observation timestamps belonging to the fetch window."""
    if aggregation == "instant":
        return and_(
            EnvironmentObservation.observed_at >= window_from,
            EnvironmentObservation.observed_at < window_to,
        )
    return and_(
        EnvironmentObservation.observed_at > window_from,
        EnvironmentObservation.observed_at <= window_to,
    )


def _window_clause_after_cursor(
    aggregation: Aggregation,
    cursor_at: datetime,
    window_to: datetime,
) -> ColumnElement[bool]:
    """SQL predicate for remaining in-window timestamps strictly after ``cursor_at``."""
    if aggregation == "instant":
        return and_(
            EnvironmentObservation.observed_at > cursor_at,
            EnvironmentObservation.observed_at < window_to,
        )
    return and_(
        EnvironmentObservation.observed_at > cursor_at,
        EnvironmentObservation.observed_at <= window_to,
    )


async def _get_or_create_source(
    session: AsyncSession,
    spec: ObservationSource,
    normalised_profile: dict[str, Any],
    *,
    allow_metadata_update: bool,
) -> EnvironmentSource:
    """Find ``(provider, provider_id)`` or insert it; never erase stored optional metadata."""
    existing = (
        await session.execute(
            select(EnvironmentSource).where(
                EnvironmentSource.provider == spec.provider,
                EnvironmentSource.provider_id == spec.provider_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.kind != spec.kind:
            msg = (
                f"Environment source ({spec.provider!r}, {spec.provider_id!r}) is recorded with "
                f"kind {existing.kind!r} and cannot change to {spec.kind!r}"
            )
            raise EnvironmentWriteError(msg)
        if not allow_metadata_update:
            return existing

        changed = False
        if existing.name != spec.name:
            existing.name = spec.name
            changed = True
        if (
            spec.latitude is not None
            and spec.longitude is not None
            and (existing.latitude != spec.latitude or existing.longitude != spec.longitude)
        ):
            existing.latitude = spec.latitude
            existing.longitude = spec.longitude
            changed = True
        for attr, value in (
            ("elevation_m", spec.elevation_m),
            ("distance_m", spec.distance_m),
            ("attribution", spec.attribution),
        ):
            if value is not None and getattr(existing, attr) != value:
                setattr(existing, attr, value)
                changed = True
        if normalised_profile and existing.profile != normalised_profile:
            existing.profile = normalised_profile
            changed = True
        if changed:
            existing.updated_at = datetime.now(UTC)
        return existing

    now = datetime.now(UTC)
    row = EnvironmentSource(
        id=uuid7(),
        kind=spec.kind,
        provider=spec.provider,
        provider_id=spec.provider_id,
        name=spec.name,
        latitude=spec.latitude,
        longitude=spec.longitude,
        elevation_m=spec.elevation_m,
        distance_m=spec.distance_m,
        attribution=spec.attribution,
        profile=normalised_profile,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    return row


async def _get_or_create_series(
    session: AsyncSession, source_id: uuid.UUID, spec: ObservationSeries
) -> EnvironmentSeries:
    """Find ``(source_id, quantity, aggregation, interval_s, height_m)`` or insert it."""
    interval_clause = (
        EnvironmentSeries.interval_s.is_(None)
        if spec.interval_s is None
        else EnvironmentSeries.interval_s == spec.interval_s
    )
    height_clause = (
        EnvironmentSeries.height_m.is_(None)
        if spec.height_m is None
        else EnvironmentSeries.height_m == spec.height_m
    )
    existing = (
        await session.execute(
            select(EnvironmentSeries).where(
                EnvironmentSeries.source_id == source_id,
                EnvironmentSeries.quantity == spec.quantity,
                EnvironmentSeries.aggregation == spec.aggregation,
                interval_clause,
                height_clause,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.unit != spec.unit:
            msg = (
                f"Series {existing.id} for quantity {spec.quantity!r} is stored with unit "
                f"{existing.unit!r}, not {spec.unit!r}"
            )
            raise EnvironmentWriteError(msg)
        return existing

    row = EnvironmentSeries(
        id=uuid7(),
        source_id=source_id,
        quantity=spec.quantity,
        unit=spec.unit,
        aggregation=spec.aggregation,
        interval_s=spec.interval_s,
        height_m=spec.height_m,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    return row


def _build_fetch_row(
    fetch_id: uuid.UUID,
    source_id: uuid.UUID,
    record: FetchRecord,
    normalised_options: dict[str, Any],
    *,
    provisional: bool,
) -> EnvironmentFetch:
    return EnvironmentFetch(
        id=fetch_id,
        source_id=source_id,
        window_from_at=record.window_from_at,
        window_to_at=record.window_to_at,
        fetched_at=record.fetched_at,
        adapter=record.adapter,
        adapter_version=record.adapter_version,
        library=record.library,
        library_version=record.library_version,
        options=normalised_options,
        row_count=0 if provisional else record.row_count,
        outcome="failed" if provisional else record.outcome,
        error_message=_INTERRUPTED_MESSAGE if provisional else record.error_message,
    )


async def _has_superseding_fetch(
    session: AsyncSession,
    source_id: uuid.UUID,
    fetch_id: uuid.UUID,
    window_from: datetime,
    window_to: datetime,
) -> bool:
    """Return whether a later fetch of ``source_id`` has a window overlapping this fetch."""
    found = (
        await session.execute(
            select(EnvironmentFetch.id)
            .where(
                EnvironmentFetch.source_id == source_id,
                EnvironmentFetch.id > fetch_id,
                EnvironmentFetch.window_from_at < window_to,
                EnvironmentFetch.window_to_at > window_from,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None


async def _mark_fetch_superseded(
    session: AsyncSession,
    fetch_id: uuid.UUID,
    rows_written: int,
    error_message: str | None,
) -> None:
    """Finalise an overtaken fetch as ``superseded`` with the rows it wrote so far."""
    await session.execute(
        update(EnvironmentFetch)
        .where(EnvironmentFetch.id == fetch_id)
        .values(
            outcome="superseded",
            row_count=rows_written,
            error_message=error_message,
        )
    )


async def _pause_between_transactions(pause_s: float) -> None:
    """Release the write lock long enough for SQLite's busy poller in other processes to win it."""
    if pause_s > 0.0:
        await asyncio.sleep(pause_s)


async def _write_sensor_observations(
    session_factory: async_sessionmaker[AsyncSession],
    rows: Sequence[dict[str, Any]],
    chunk_size: int,
    pause_s: float,
) -> tuple[int, int]:
    """Insert sensor observations in bounded chunks, ignoring existing timestamps."""
    inserted = 0
    transactions = 0
    for chunk in batched(rows, chunk_size, strict=False):
        await _pause_between_transactions(pause_s)
        async with session_factory() as session:
            stmt = (
                sqlite_insert(EnvironmentObservation)
                .values(list(chunk))
                .on_conflict_do_nothing(index_elements=["series_id", "observed_at"])
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            inserted += max(result.rowcount, 0)
            transactions += 1
    return inserted, transactions


async def _upsert_provider_observations(
    session_factory: async_sessionmaker[AsyncSession],
    rows: Sequence[dict[str, Any]],
    *,
    source_id: uuid.UUID,
    fetch_id: uuid.UUID,
    record: FetchRecord,
    chunk_size: int,
    pause_s: float,
) -> tuple[int, int, bool]:
    """Upsert provider/model observations in bounded chunks, stopping if superseded."""
    inserted = 0
    transactions = 0
    for chunk in batched(rows, chunk_size, strict=False):
        await _pause_between_transactions(pause_s)
        async with session_factory() as session:
            if await _has_superseding_fetch(
                session, source_id, fetch_id, record.window_from_at, record.window_to_at
            ):
                await _mark_fetch_superseded(session, fetch_id, inserted, record.error_message)
                await session.commit()
                transactions += 1
                return inserted, transactions, True

            stmt = sqlite_insert(EnvironmentObservation).values(list(chunk))
            upsert = stmt.on_conflict_do_update(
                index_elements=["series_id", "observed_at"],
                set_={
                    "value": stmt.excluded.value,
                    "quality": stmt.excluded.quality,
                    "fetch_id": stmt.excluded.fetch_id,
                },
                where=or_(
                    EnvironmentObservation.fetch_id.is_(None),
                    EnvironmentObservation.fetch_id <= stmt.excluded.fetch_id,
                ),
            )
            result = cast(CursorResult[Any], await session.execute(upsert))
            await session.commit()
            inserted += max(result.rowcount, 0)
            transactions += 1
    return inserted, transactions, False


async def _delete_stale_and_finalise_fetch(
    session_factory: async_sessionmaker[AsyncSession],
    series_specs: Sequence[tuple[uuid.UUID, Aggregation]],
    *,
    source_id: uuid.UUID,
    fetch_id: uuid.UUID,
    record: FetchRecord,
    rows_written: int,
    chunk_size: int,
    pause_s: float,
    delete_stale: bool,
) -> tuple[int, int, bool]:
    """Remove retracted in-window rows in bounded scan/delete chunks and mark fetch final."""
    deleted = 0
    transactions = 0
    series_idx = 0 if delete_stale else len(series_specs)
    cursor_at: datetime | None = None

    while True:
        await _pause_between_transactions(pause_s)
        async with session_factory() as session:
            if await _has_superseding_fetch(
                session, source_id, fetch_id, record.window_from_at, record.window_to_at
            ):
                await _mark_fetch_superseded(session, fetch_id, rows_written, record.error_message)
                await session.commit()
                transactions += 1
                return deleted, transactions, True

            remaining_delete = chunk_size
            remaining_scan = MAX_SCAN_ROWS_PER_TRANSACTION
            while series_idx < len(series_specs) and remaining_delete > 0 and remaining_scan > 0:
                series_id, aggregation = series_specs[series_idx]
                window_pred = (
                    _window_clause(aggregation, record.window_from_at, record.window_to_at)
                    if cursor_at is None
                    else _window_clause_after_cursor(aggregation, cursor_at, record.window_to_at)
                )
                limit_asked = remaining_scan
                scanned = (
                    await session.execute(
                        select(
                            EnvironmentObservation.observed_at,
                            EnvironmentObservation.fetch_id,
                        )
                        .where(
                            EnvironmentObservation.series_id == series_id,
                            window_pred,
                        )
                        .order_by(EnvironmentObservation.observed_at)
                        .limit(limit_asked)
                    )
                ).all()
                remaining_scan -= len(scanned)

                stale_timestamps: list[datetime] = []
                hit_delete_cap = False
                last_processed: datetime | None = None
                for observed_at, row_fetch_id in scanned:
                    if row_fetch_id is None or row_fetch_id < fetch_id:
                        stale_timestamps.append(observed_at)
                        if len(stale_timestamps) == remaining_delete:
                            last_processed = observed_at
                            hit_delete_cap = True
                            break

                if stale_timestamps:
                    result = cast(
                        CursorResult[Any],
                        await session.execute(
                            delete(EnvironmentObservation).where(
                                EnvironmentObservation.series_id == series_id,
                                EnvironmentObservation.observed_at.in_(stale_timestamps),
                            )
                        ),
                    )
                    deleted += max(result.rowcount, 0)
                    remaining_delete -= len(stale_timestamps)

                if hit_delete_cap:
                    cursor_at = last_processed
                elif len(scanned) == limit_asked:
                    cursor_at = scanned[-1][0]
                else:
                    series_idx += 1
                    cursor_at = None

            finished = series_idx >= len(series_specs)
            if finished:
                await session.execute(
                    update(EnvironmentFetch)
                    .where(EnvironmentFetch.id == fetch_id)
                    .values(
                        outcome=record.outcome,
                        row_count=record.row_count,
                        error_message=record.error_message,
                    )
                )
            await session.commit()
            transactions += 1
            if finished:
                break

    return deleted, transactions, False


async def write_observation_batch(
    session_factory: async_sessionmaker[AsyncSession],
    batch: ObservationBatch,
    *,
    chunk_size: int = MAX_ROWS_PER_TRANSACTION,
    pause_s: float = INTER_TRANSACTION_PAUSE_S,
) -> WriteResult:
    """Persist one :class:`ObservationBatch` in bounded, non-starving write transactions.

    Args:
        session_factory: Async session factory bound to the station database.
        batch: Validated environmental observation batch in catalogue storage units.
        chunk_size: Maximum observation rows deleted or inserted per transaction
            (``1 <= chunk_size <= MAX_ROWS_PER_TRANSACTION``).
        pause_s: Pause in seconds between consecutive write transactions within
            this batch (defaults to :data:`INTER_TRANSACTION_PAUSE_S`, 0.12 s,
            so concurrent SQLite writers wake into an unlocked gap; not applied
            before the first transaction or after the last).

    Returns:
        Identifiers written and counts of rows deleted/inserted and transactions
        committed.

    Raises:
        ValueError: If ``chunk_size`` or ``pause_s`` is out of bounds or the
            batch violates catalogue, JSON or window invariants.
        EnvironmentWriteError: If an existing source has a different ``kind`` or
            an existing series has a different ``unit``.
    """
    normalised_profile, normalised_options = _validate_batch_for_write(batch, chunk_size, pause_s)

    is_failed_fetch = batch.fetch is not None and batch.fetch.outcome == "failed"
    needs_provisional_fetch = batch.fetch is not None and not (
        is_failed_fetch or (batch.fetch.outcome == "empty" and not batch.series)
    )

    transactions = 0
    async with session_factory() as session:
        source_row = await _get_or_create_source(
            session,
            batch.source,
            normalised_profile,
            allow_metadata_update=not is_failed_fetch,
        )
        await session.flush()
        series_rows = [
            await _get_or_create_series(session, source_row.id, item) for item in batch.series
        ]
        fetch_row: EnvironmentFetch | None = None
        if batch.fetch is not None:
            assert normalised_options is not None
            latest_fetch_id = (
                await session.execute(
                    select(EnvironmentFetch.id)
                    .where(EnvironmentFetch.source_id == source_row.id)
                    .order_by(EnvironmentFetch.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            ordered_fetch_id = _mint_ordered_fetch_id(latest_fetch_id)
            fetch_row = _build_fetch_row(
                ordered_fetch_id,
                source_row.id,
                batch.fetch,
                normalised_options,
                provisional=needs_provisional_fetch,
            )
            session.add(fetch_row)
        await session.flush()
        source_id = source_row.id
        series_ids = tuple(row.id for row in series_rows)
        fetch_id = fetch_row.id if fetch_row is not None else None
        await session.commit()
        transactions += 1

    rows_inserted = 0
    rows_deleted = 0
    final_outcome: FetchOutcome | None = (
        batch.fetch.outcome if (batch.fetch is not None and not needs_provisional_fetch) else None
    )

    if batch.source.kind == "sensor":
        sensor_rows = [
            {
                "series_id": series_id,
                "observed_at": obs.observed_at,
                "value": obs.value,
                "quality": obs.quality,
                "fetch_id": None,
            }
            for series_id, item in zip(series_ids, batch.series, strict=True)
            for obs in item.observations
        ]
        inserted, tx_count = await _write_sensor_observations(
            session_factory, sensor_rows, chunk_size, pause_s
        )
        rows_inserted += inserted
        transactions += tx_count
    elif needs_provisional_fetch:
        assert batch.fetch is not None
        assert fetch_id is not None
        provider_rows = [
            {
                "series_id": series_id,
                "observed_at": obs.observed_at,
                "value": obs.value,
                "quality": obs.quality,
                "fetch_id": fetch_id,
            }
            for series_id, item in zip(series_ids, batch.series, strict=True)
            for obs in item.observations
        ]
        inserted, ins_tx, superseded = await _upsert_provider_observations(
            session_factory,
            provider_rows,
            source_id=source_id,
            fetch_id=fetch_id,
            record=batch.fetch,
            chunk_size=chunk_size,
            pause_s=pause_s,
        )
        rows_inserted += inserted
        transactions += ins_tx

        if superseded:
            final_outcome = "superseded"
        else:
            series_specs = tuple(
                (series_id, item.aggregation)
                for series_id, item in zip(series_ids, batch.series, strict=True)
            )
            deleted, fin_tx, superseded = await _delete_stale_and_finalise_fetch(
                session_factory,
                series_specs,
                source_id=source_id,
                fetch_id=fetch_id,
                record=batch.fetch,
                rows_written=rows_inserted,
                chunk_size=chunk_size,
                pause_s=pause_s,
                delete_stale=batch.fetch.outcome in ("success", "empty"),
            )
            rows_deleted += deleted
            transactions += fin_tx
            final_outcome = "superseded" if superseded else batch.fetch.outcome

    return WriteResult(
        source_id=source_id,
        series_ids=series_ids,
        fetch_id=fetch_id,
        rows_inserted=rows_inserted,
        rows_deleted=rows_deleted,
        transactions=transactions,
        outcome=final_outcome,
    )
