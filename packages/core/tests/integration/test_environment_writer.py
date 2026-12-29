"""Integration tests for the environmental observation writer (ADR-0053, R4)."""

from __future__ import annotations

import asyncio
import itertools
import json
import multiprocessing as mp
import random
import sqlite3
import sys
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
import silvasonic.core.database.environment as env_writer
from silvasonic.core.database.environment import (
    MAX_ROWS_PER_TRANSACTION,
    EnvironmentWriteError,
    write_observation_batch,
)
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.environment import (
    Aggregation,
    FetchRecord,
    ObservationBatch,
    ObservationQuality,
    ObservationSeries,
    ObservationSource,
    ObservationValue,
)
from silvasonic.test_utils.schema import connect, table_rows
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


def _start_spawned(proc: Any) -> None:
    """Start a spawned child process so that it can import this module.

    A spawned child unpickles its target by module name.  Under pytest's
    importlib mode that name is this file's path below the directory pytest
    took as its root (``packages.core.tests...``), importable only with that
    directory on ``sys.path``; ``pytest`` started as a script does not put it
    there.  The child takes over the parent's ``sys.path`` at start.
    """
    base = str(Path(__file__).resolve().parents[__name__.count(".")])
    with patch.object(sys, "path", [base, *sys.path]):
        proc.start()


def _concurrent_writer_worker(
    db_path: str,
    ready: Any,
    stop: Any,
    out: Any,
) -> None:
    """Separate OS process writing one small row every 30 ms while a batch runs."""
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=60)
    try:
        ready.set()
        waits: list[tuple[float, float]] = []
        seq = 0
        while not stop.is_set():
            started = time.perf_counter()
            conn.execute("BEGIN IMMEDIATE")
            waits.append((started, time.perf_counter()))
            conn.execute(
                "INSERT OR REPLACE INTO modules (id, enabled, updated_at) "
                "VALUES ('concurrent_indexer', 1, ?)",
                (seq,),
            )
            conn.execute("COMMIT")
            seq += 1
            time.sleep(0.03)
        out.put(waits)
    finally:
        conn.close()


def _clock_shifted_process_writer(
    db_path: str,
    clock_offset_s: float,
    observations_payload: list[tuple[str, float, ObservationQuality]],
    window_from_iso: str,
    window_to_iso: str,
    out: Any,
) -> None:
    """Separate OS process writing one provider batch with an optional wall-clock offset."""
    real_time_ns = time.time_ns

    async def _run() -> tuple[str, int, int]:
        engine = create_station_engine(db_path)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            w_from = datetime.fromisoformat(window_from_iso)
            w_to = datetime.fromisoformat(window_to_iso)
            obs = [
                ObservationValue(
                    observed_at=datetime.fromisoformat(ts_iso),
                    value=value,
                    quality=quality,
                )
                for ts_iso, value, quality in observations_payload
            ]
            batch = ObservationBatch(
                source=_provider_source(provider_id="FX-PROC-CLOCK"),
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=obs,
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=len(obs)),
            )
            result = await write_observation_batch(factory, batch, pause_s=0.0)
            assert result.fetch_id is not None
            return (result.fetch_id.hex, result.rows_inserted, result.rows_deleted)
        finally:
            await engine.dispose()

    with ExitStack() as stack:
        if clock_offset_s != 0.0:
            offset_ns = int(clock_offset_s * 1_000_000_000)

            def shifted_time_ns() -> int:
                return real_time_ns() + offset_ns

            stack.enter_context(patch.object(time, "time_ns", shifted_time_ns))
        out.put(asyncio.run(_run()))


@pytest.fixture
async def writer_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """Isolated station SQLite database at HEAD with a writing session factory."""
    path = tmp_path / "environment.db"
    engine = create_station_engine(path)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        # Touch the engine once so the schema is created before any test starts.
        async with engine.connect():
            pass
        yield path, engine, factory
    finally:
        await engine.dispose()


def _sensor_source(**overrides: Any) -> ObservationSource:
    defaults: dict[str, Any] = {
        "kind": "sensor",
        "provider": "local",
        "provider_id": "i2c-1-0x44",
        "name": "Enclosure SHT45",
        "latitude": 0.0,
        "longitude": 0.0,
        "elevation_m": 5.0,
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


def _fetch(
    window_from: datetime,
    window_to: datetime,
    *,
    row_count: int,
    outcome: str = "success",
    fetched_at: datetime | None = None,
    error_message: str | None = None,
    options: dict[str, Any] | None = None,
) -> FetchRecord:
    return FetchRecord.model_validate(
        {
            "window_from_at": window_from,
            "window_to_at": window_to,
            "fetched_at": fetched_at or (window_to + timedelta(minutes=5)),
            "adapter": "fixture_adapter",
            "adapter_version": "0.1.0",
            "library": "fixture_lib",
            "library_version": "1.0.0",
            "options": {"si_units": False} if options is None else options,
            "row_count": row_count,
            "outcome": outcome,
            "error_message": error_message,
        }
    )


def _snapshot(path: Path) -> dict[str, list[dict[str, Any]]]:
    conn = connect(path)
    try:
        return table_rows(conn)
    finally:
        conn.close()


def _assert_fetch_row_matches(
    row: dict[str, Any],
    *,
    fetch_id: Any,
    source_id: Any,
    record: FetchRecord,
) -> None:
    """Compare every column of an ``environment_fetches`` row with its ``FetchRecord``."""
    assert row["id"] == fetch_id.hex
    assert row["source_id"] == source_id.hex
    assert row["window_from_at"] == to_epoch_us(record.window_from_at)
    assert row["window_to_at"] == to_epoch_us(record.window_to_at)
    assert row["fetched_at"] == to_epoch_us(record.fetched_at)
    assert row["adapter"] == record.adapter
    assert row["adapter_version"] == record.adapter_version
    assert row["library"] == record.library
    assert row["library_version"] == record.library_version
    assert json.loads(row["options"]) == record.options
    assert row["row_count"] == record.row_count
    assert row["outcome"] == record.outcome
    assert row["error_message"] == record.error_message


@pytest.mark.integration
class TestSensorBatchWrites:
    """Behaviour 1: a sensor batch adds values and ignores existing ones."""

    async def test_second_delivery_of_same_sensor_batch_changes_nothing_row_for_row(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Re-delivering a sensor batch leaves every table row identical."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 6, 1, 12, 1, tzinfo=UTC)
        batch = ObservationBatch(
            source=_sensor_source(),
            series=[
                ObservationSeries(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    interval_s=None,
                    height_m=None,
                    observations=[
                        ObservationValue(observed_at=t0, value=19.2, quality="unchecked"),
                        ObservationValue(observed_at=t1, value=19.4, quality="unchecked"),
                    ],
                )
            ],
            fetch=None,
        )

        first = await write_observation_batch(factory, batch)
        after_first = _snapshot(path)

        second = await write_observation_batch(factory, batch)
        after_second = _snapshot(path)

        assert first.fetch_id is None
        assert first.rows_inserted == 2
        assert first.rows_deleted == 0
        assert second.source_id == first.source_id
        assert second.series_ids == first.series_ids
        assert second.rows_inserted == 0
        assert after_second == after_first
        assert after_first["environment_fetches"] == []

    async def test_sensor_redelivery_with_tuple_profile_changes_nothing_row_for_row(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A sensor profile containing Python tuples stays row-for-row idempotent (L4)."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

        def make_batch() -> ObservationBatch:
            return ObservationBatch(
                source=_sensor_source(profile={"driver": "sht4x", "pins": (2, 3)}),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=t0, value=18.5)],
                    )
                ],
            )

        await write_observation_batch(factory, make_batch())
        after_first = _snapshot(path)
        await asyncio.sleep(0.01)
        await write_observation_batch(factory, make_batch())
        after_second = _snapshot(path)

        assert after_second == after_first

    async def test_sensor_batch_keeps_existing_value_and_adds_only_new_timestamps(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A later sensor delivery with an overlapping timestamp never overwrites the stored row."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 6, 1, 12, 1, tzinfo=UTC)
        first_batch = ObservationBatch(
            source=_sensor_source(),
            series=[
                ObservationSeries(
                    quantity="relative_humidity",
                    unit="1",
                    aggregation="instant",
                    observations=[
                        ObservationValue(observed_at=t0, value=0.65, quality="unchecked")
                    ],
                )
            ],
        )
        second_batch = ObservationBatch(
            source=_sensor_source(),
            series=[
                ObservationSeries(
                    quantity="relative_humidity",
                    unit="1",
                    aggregation="instant",
                    observations=[
                        ObservationValue(observed_at=t0, value=0.99, quality="suspect"),
                        ObservationValue(observed_at=t1, value=0.67, quality="unchecked"),
                    ],
                )
            ],
        )

        await write_observation_batch(factory, first_batch)
        second = await write_observation_batch(factory, second_batch)

        assert second.rows_inserted == 1
        rows = _snapshot(path)["environment_observations"]
        assert [(row["value"], row["quality"], row["fetch_id"]) for row in rows] == [
            (0.65, "unchecked", None),
            (0.67, "unchecked", None),
        ]


@pytest.mark.integration
class TestProviderAndModelBatchWrites:
    """Behaviour 2: a provider or model batch replaces its window for its series and logs fetch."""

    @pytest.mark.parametrize("kind", ["provider_station", "model_grid"])
    async def test_provider_or_model_replaces_window_for_its_series_and_records_fetch(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        kind: str,
    ) -> None:
        """Values inside the window are replaced (updates and retractions); outside stays."""
        path, _, factory = writer_db
        source = _provider_source(kind=kind, provider_id=f"FX-{kind}")
        t_before = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)  # end of 11:50..12:00 (outside (12, 13])
        t1 = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        t2 = datetime(2026, 6, 1, 12, 20, tzinfo=UTC)
        t3 = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)  # end of 12:50..13:00 (inside (12, 13])
        t_after = datetime(2026, 6, 1, 13, 10, tzinfo=UTC)

        initial_fetch = _fetch(
            datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
            datetime(2026, 6, 1, 14, 0, tzinfo=UTC),
            row_count=5,
        )
        initial = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    height_m=10.0,
                    observations=[
                        ObservationValue(observed_at=t_before, value=2.0, quality="checked"),
                        ObservationValue(observed_at=t1, value=3.0, quality="unchecked"),
                        ObservationValue(observed_at=t2, value=3.5, quality="unchecked"),
                        ObservationValue(observed_at=t_after, value=4.0, quality="unchecked"),
                    ],
                ),
                ObservationSeries(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    height_m=2.0,
                    observations=[
                        ObservationValue(observed_at=t1, value=14.0, quality="unchecked"),
                    ],
                ),
            ],
            fetch=initial_fetch,
        )
        first = await write_observation_batch(factory, initial)
        assert first.fetch_id is not None

        # Second fetch covers (12:00, 13:00] for wind_speed ONLY:
        # t1 is corrected & checked, t2 is retracted, t3 (at window_to) is new;
        # t_before (at window_from), t_after and air_temperature must stay untouched.
        refetch_record = _fetch(
            datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
            row_count=2,
            options={"si_units": False, "dataset": "wind"},
        )
        refetch = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    height_m=10.0,
                    observations=[
                        ObservationValue(observed_at=t1, value=3.2, quality="checked"),
                        ObservationValue(observed_at=t3, value=3.8, quality="checked"),
                    ],
                ),
            ],
            fetch=refetch_record,
        )
        second = await write_observation_batch(factory, refetch)

        assert second.source_id == first.source_id
        assert second.series_ids == (first.series_ids[0],)
        assert second.fetch_id is not None
        assert second.fetch_id != first.fetch_id
        assert second.rows_inserted == 2
        assert second.rows_deleted == 1  # only retracted t2 is deleted; t1 updated in place

        rows = _snapshot(path)
        assert len(rows["environment_fetches"]) == 2
        fetches_by_id = {r["id"]: r for r in rows["environment_fetches"]}
        _assert_fetch_row_matches(
            fetches_by_id[first.fetch_id.hex],
            fetch_id=first.fetch_id,
            source_id=first.source_id,
            record=initial_fetch,
        )
        _assert_fetch_row_matches(
            fetches_by_id[second.fetch_id.hex],
            fetch_id=second.fetch_id,
            source_id=second.source_id,
            record=refetch_record,
        )

        wind_id = first.series_ids[0].hex
        temp_id = first.series_ids[1].hex
        wind_rows = [
            (r["observed_at"], r["value"], r["quality"], r["fetch_id"])
            for r in rows["environment_observations"]
            if r["series_id"] == wind_id
        ]
        assert wind_rows == [
            (to_epoch_us(t_before), 2.0, "checked", first.fetch_id.hex),
            (to_epoch_us(t1), 3.2, "checked", second.fetch_id.hex),
            (to_epoch_us(t3), 3.8, "checked", second.fetch_id.hex),
            (to_epoch_us(t_after), 4.0, "unchecked", first.fetch_id.hex),
        ]

        temp_rows = [
            (r["observed_at"], r["value"], r["quality"])
            for r in rows["environment_observations"]
            if r["series_id"] == temp_id
        ]
        assert temp_rows == [(to_epoch_us(t1), 14.0, "unchecked")]

    async def test_instant_series_window_replace_uses_half_open_from_inclusive_to_exclusive(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """For instant series, [window_from, window_to) replaces window_from and keeps window_to."""
        path, _, factory = writer_db
        source = _provider_source(provider_id="FX-INSTANT")
        t_before = datetime(2026, 6, 1, 11, 59, tzinfo=UTC)
        t_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t_mid = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
        t_new = datetime(2026, 6, 1, 12, 15, tzinfo=UTC)
        t_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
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
                        ],
                    )
                ],
                fetch=_fetch(
                    datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
                    datetime(2026, 6, 1, 14, 0, tzinfo=UTC),
                    row_count=4,
                ),
            ),
        )
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=t_new, value=11.5)],
                    )
                ],
                fetch=_fetch(t_from, t_to, row_count=1),
            ),
        )
        obs = [(r["observed_at"], r["value"]) for r in _snapshot(path)["environment_observations"]]
        assert obs == [
            (to_epoch_us(t_before), 10.0),
            (to_epoch_us(t_new), 11.5),
            (to_epoch_us(t_to), 13.0),
        ]

    async def test_partial_fetch_upserts_delivered_rows_without_deleting_existing_window(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A partial fetch updates delivered rows and preserves other stored rows (M1)."""
        path, _, factory = writer_db
        source = _provider_source(provider_id="FX-PARTIAL")
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)
        times = [w_from + timedelta(minutes=10 * i) for i in range(1, 10)]

        first = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=ts, value=1.0, quality="checked")
                            for ts in times
                        ],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=9),
            ),
        )
        assert first.fetch_id is not None

        partial_record = _fetch(w_from, w_to, row_count=2, outcome="partial")
        partial = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=times[0], value=2.5, quality="checked"),
                            ObservationValue(observed_at=times[1], value=2.6, quality="checked"),
                        ],
                    )
                ],
                fetch=partial_record,
            ),
        )
        assert partial.fetch_id is not None
        assert partial.rows_deleted == 0
        assert partial.rows_inserted == 2

        rows = _snapshot(path)
        obs = rows["environment_observations"]
        assert len(obs) == 9
        assert [(r["value"], r["fetch_id"]) for r in obs[:2]] == [
            (2.5, partial.fetch_id.hex),
            (2.6, partial.fetch_id.hex),
        ]
        assert all(
            r["value"] == 1.0 and r["quality"] == "checked" and r["fetch_id"] == first.fetch_id.hex
            for r in obs[2:]
        )
        fetches = {r["id"]: r for r in rows["environment_fetches"]}
        _assert_fetch_row_matches(
            fetches[partial.fetch_id.hex],
            fetch_id=partial.fetch_id,
            source_id=partial.source_id,
            record=partial_record,
        )

    async def test_empty_fetch_clears_window_for_named_series_only(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """An empty fetch clears in-window rows of the named series only."""
        path, _, factory = writer_db
        source = _provider_source(provider_id="FX-EMPTY")
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        t_in = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        t_out = datetime(2026, 6, 1, 13, 10, tzinfo=UTC)

        initial = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t_in, value=3.0),
                            ObservationValue(observed_at=t_out, value=4.0),
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=t_in, value=15.0)],
                    ),
                ],
                fetch=_fetch(
                    datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
                    datetime(2026, 6, 1, 14, 0, tzinfo=UTC),
                    row_count=3,
                ),
            ),
        )
        empty_record = _fetch(w_from, w_to, row_count=0, outcome="empty")
        empty_res = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[],
                    )
                ],
                fetch=empty_record,
            ),
        )
        assert empty_res.fetch_id is not None
        assert empty_res.rows_deleted == 1
        assert empty_res.rows_inserted == 0

        rows = _snapshot(path)
        wind_id, temp_id = initial.series_ids[0].hex, initial.series_ids[1].hex
        remaining = [
            (r["series_id"], r["observed_at"], r["value"]) for r in rows["environment_observations"]
        ]
        assert sorted(remaining) == sorted(
            [
                (wind_id, to_epoch_us(t_out), 4.0),
                (temp_id, to_epoch_us(t_in), 15.0),
            ]
        )
        fetches = {r["id"]: r for r in rows["environment_fetches"]}
        _assert_fetch_row_matches(
            fetches[empty_res.fetch_id.hex],
            fetch_id=empty_res.fetch_id,
            source_id=empty_res.source_id,
            record=empty_record,
        )

    async def test_failed_fetch_records_outcome_without_deleting_existing_window(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A failed fetch leaves previously stored observations in place."""
        path, _, factory = writer_db
        source = _provider_source()
        window_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        window_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        t1 = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=t1, value=5.0)],
                    )
                ],
                fetch=_fetch(window_from, window_to, row_count=1),
            ),
        )
        failed_record = _fetch(
            window_from,
            window_to,
            row_count=0,
            outcome="failed",
            error_message="provider timeout",
        )
        failed = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[],
                    )
                ],
                fetch=failed_record,
            ),
        )

        assert failed.fetch_id is not None
        assert failed.rows_deleted == 0
        assert failed.rows_inserted == 0
        rows = _snapshot(path)
        assert len(rows["environment_observations"]) == 1
        assert [r["outcome"] for r in rows["environment_fetches"]] == ["success", "failed"]
        fetches = {r["id"]: r for r in rows["environment_fetches"]}
        _assert_fetch_row_matches(
            fetches[failed.fetch_id.hex],
            fetch_id=failed.fetch_id,
            source_id=failed.source_id,
            record=failed_record,
        )

    @pytest.mark.parametrize("die_at", [1, 2, 3, 4, 5])
    async def test_interrupted_replacement_preserves_values_and_never_marks_fetch_success(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        die_at: int,
    ) -> None:
        """Crashing at any tx loses no replaced value and never records success (H2)."""
        path, _, factory = writer_db
        source = _provider_source(provider_id=f"FX-CRASH-{die_at}")
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        times = [w_from + timedelta(minutes=10 * i) for i in range(1, 10)]

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=ts, value=1.0, quality="checked")
                            for ts in times
                        ],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=9),
            ),
            chunk_size=4,
        )

        tx_seen = 0

        @asynccontextmanager
        async def dying_factory() -> AsyncGenerator[AsyncSession]:
            nonlocal tx_seen
            tx_seen += 1
            if tx_seen == die_at:
                msg = f"simulated crash before tx {die_at}"
                raise RuntimeError(msg)
            async with factory() as session:
                yield session

        with pytest.raises(RuntimeError, match="simulated crash"):
            await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], dying_factory),
                ObservationBatch(
                    source=source,
                    series=[
                        ObservationSeries(
                            quantity="wind_speed",
                            unit="m/s",
                            aggregation="mean",
                            interval_s=600,
                            observations=[
                                ObservationValue(observed_at=ts, value=2.0, quality="checked")
                                for ts in times
                            ],
                        )
                    ],
                    fetch=_fetch(w_from, w_to, row_count=9),
                ),
                chunk_size=4,
            )

        rows = _snapshot(path)
        obs_by_ts = {r["observed_at"]: r["value"] for r in rows["environment_observations"]}
        # Every timestamp with a replacement must still exist with either old (1.0) or new (2.0).
        assert set(obs_by_ts) == {to_epoch_us(ts) for ts in times}
        assert all(val in (1.0, 2.0) for val in obs_by_ts.values())
        # Only the original fetch may be marked 'success'; an interrupted write must never be.
        success_fetches = [r for r in rows["environment_fetches"] if r["outcome"] == "success"]
        assert len(success_fetches) == 1

    async def test_reader_never_sees_empty_window_during_replacement(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A concurrent reader sees no gap while a provider re-fetches a window (H2)."""
        path, _, factory = writer_db
        source = _provider_source(provider_id="FX-NOHOLE")
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        times = [w_from + timedelta(minutes=10 * i) for i in range(1, 10)]

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=ts, value=1.0) for ts in times],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=9),
            ),
            chunk_size=4,
        )

        counts_seen: list[int] = []

        @asynccontextmanager
        async def spying_factory() -> AsyncGenerator[AsyncSession]:
            async with factory() as session:
                yield session
            conn = connect(path)
            try:
                count = int(
                    conn.execute("SELECT count(*) FROM environment_observations").fetchone()[0]
                )
                counts_seen.append(count)
            finally:
                conn.close()

        await write_observation_batch(
            cast(async_sessionmaker[AsyncSession], spying_factory),
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=ts, value=2.0) for ts in times],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=9),
            ),
            chunk_size=4,
        )

        assert counts_seen
        assert all(count == 9 for count in counts_seen)


@pytest.mark.integration
class TestSourceAndSeriesLookupAndValidation:
    """Behaviour 3: source & series reuse on second sight, kind immutability and no conversion."""

    async def test_source_and_series_are_created_once_and_reused_including_null_keys(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Same (provider, provider_id) and (quantity, aggregation, interval_s, height_m) reuse."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 6, 1, 12, 5, tzinfo=UTC)

        first = await write_observation_batch(
            factory,
            ObservationBatch(
                source=_sensor_source(name="Enclosure A"),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        interval_s=None,
                        height_m=None,
                        observations=[ObservationValue(observed_at=t0, value=16.0)],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        interval_s=None,
                        height_m=2.0,
                        observations=[ObservationValue(observed_at=t0, value=15.5)],
                    ),
                ],
            ),
        )
        second = await write_observation_batch(
            factory,
            ObservationBatch(
                source=_sensor_source(name="Enclosure A renamed"),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        interval_s=None,
                        height_m=None,
                        observations=[ObservationValue(observed_at=t1, value=16.1)],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        interval_s=None,
                        height_m=2.0,
                        observations=[ObservationValue(observed_at=t1, value=15.6)],
                    ),
                ],
            ),
        )

        assert second.source_id == first.source_id
        assert second.series_ids == first.series_ids
        assert first.series_ids[0] != first.series_ids[1]

        rows = _snapshot(path)
        assert len(rows["environment_sources"]) == 1
        assert rows["environment_sources"][0]["name"] == "Enclosure A renamed"
        assert len(rows["environment_series"]) == 2
        assert len(rows["environment_observations"]) == 4

    @pytest.mark.parametrize(
        ("source_b_overrides", "series_b_overrides", "expect_two_sources"),
        [
            pytest.param({"provider": "local_other"}, {}, True, id="provider"),
            pytest.param({"provider_id": "i2c-1-0x45"}, {}, True, id="provider_id"),
            pytest.param({}, {"aggregation": "max"}, False, id="aggregation"),
            pytest.param({}, {"interval_s": 3600}, False, id="interval_s"),
            pytest.param({}, {"height_m": 2.0}, False, id="height_m"),
        ],
    )
    async def test_distinct_source_and_series_identity_keys_stay_separate(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        source_b_overrides: dict[str, Any],
        series_b_overrides: dict[str, Any],
        expect_two_sources: bool,
    ) -> None:
        """Varying any part of source or series identity creates a separate series and row (F1)."""
        path, _, factory = writer_db
        ts = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        base_source: dict[str, Any] = {"provider": "local_a", "provider_id": "i2c-1-0x44"}
        base_series: dict[str, Any] = {
            "quantity": "wind_speed",
            "unit": "m/s",
            "aggregation": "mean",
            "interval_s": 600,
            "height_m": None,
        }
        res_a = await write_observation_batch(
            factory,
            ObservationBatch(
                source=_sensor_source(**base_source),
                series=[
                    ObservationSeries(
                        **base_series,
                        observations=[ObservationValue(observed_at=ts, value=1.0)],
                    )
                ],
            ),
            pause_s=0.0,
        )
        res_b = await write_observation_batch(
            factory,
            ObservationBatch(
                source=_sensor_source(**(base_source | source_b_overrides)),
                series=[
                    ObservationSeries(
                        **(base_series | series_b_overrides),
                        observations=[ObservationValue(observed_at=ts, value=2.0)],
                    )
                ],
            ),
            pause_s=0.0,
        )

        rows = _snapshot(path)
        assert (res_a.source_id != res_b.source_id) is expect_two_sources
        assert len(rows["environment_sources"]) == (2 if expect_two_sources else 1)
        assert res_a.series_ids != res_b.series_ids
        assert len(rows["environment_series"]) == 2
        assert sorted(r["value"] for r in rows["environment_observations"]) == [1.0, 2.0]

    async def test_two_sensors_with_same_series_shape_keep_separate_series_and_values(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Two sensors delivering the same quantity, shape and timestamp never collide (F1)."""
        path, _, factory = writer_db
        ts = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        results = []
        for pid, value in (("i2c-1-0x44", 18.1), ("i2c-1-0x45", 19.4)):
            results.append(
                await write_observation_batch(
                    factory,
                    ObservationBatch(
                        source=_sensor_source(provider_id=pid),
                        series=[
                            ObservationSeries(
                                quantity="air_temperature",
                                unit="Cel",
                                aggregation="instant",
                                observations=[ObservationValue(observed_at=ts, value=value)],
                            )
                        ],
                    ),
                    pause_s=0.0,
                )
            )

        assert results[0].source_id != results[1].source_id
        assert results[0].series_ids != results[1].series_ids
        rows = _snapshot(path)
        assert len(rows["environment_sources"]) == 2
        assert len(rows["environment_series"]) == 2
        assert sorted(r["value"] for r in rows["environment_observations"]) == [18.1, 19.4]

    async def test_multi_series_provider_refetch_retracts_stale_rows_in_every_series(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A multi-series provider re-fetch deletes retracted rows in every named series (F1)."""
        path, _, factory = writer_db
        source = _provider_source(provider_id="FX-MULTI")
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        t1 = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        t2 = datetime(2026, 6, 1, 12, 20, tzinfo=UTC)

        def _both(obs: list[ObservationValue]) -> list[ObservationSeries]:
            return [
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=obs,
                ),
                ObservationSeries(
                    quantity="wind_gust_maximum",
                    unit="m/s",
                    aggregation="max",
                    interval_s=600,
                    observations=obs,
                ),
            ]

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=_both(
                    [
                        ObservationValue(observed_at=t1, value=3.0),
                        ObservationValue(observed_at=t2, value=4.0),
                    ]
                ),
                fetch=_fetch(w_from, w_to, row_count=4),
            ),
            pause_s=0.0,
        )
        refetch = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=_both([ObservationValue(observed_at=t1, value=3.5, quality="checked")]),
                fetch=_fetch(w_from, w_to, row_count=2),
            ),
            pause_s=0.0,
        )

        assert refetch.rows_inserted == 2
        assert refetch.rows_deleted == 2
        rows = _snapshot(path)
        assert len(rows["environment_observations"]) == 2
        assert [r["value"] for r in rows["environment_observations"]] == [3.5, 3.5]
        assert all(r["observed_at"] == to_epoch_us(t1) for r in rows["environment_observations"])

    async def test_source_metadata_preserves_optional_fields_when_omitted_and_updates_when_given(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Omitting optional metadata preserves it; passing new values updates it (L4, M2, F2)."""
        path, _, factory = writer_db
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)

        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_provider_source(
                    attribution="Original Weather Service (CC BY 4.0)",
                    distance_m=4200.0,
                    elevation_m=3.0,
                    profile={"dataset": "wind", "tier": "initial"},
                ),
                series=[],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="empty"),
            ),
        )
        # Failed fetch omitting optional fields or setting profile must not alter stored metadata.
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_provider_source(
                    name="Transient Failure Name",
                    latitude=None,
                    longitude=None,
                    elevation_m=None,
                    distance_m=None,
                    attribution=None,
                    profile={"dataset": "transient"},
                ),
                series=[],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="failed", error_message="timeout"),
            ),
        )
        src_after_failed = _snapshot(path)["environment_sources"][0]
        assert src_after_failed["name"] == "North Sea Buoy"
        assert src_after_failed["attribution"] == "Original Weather Service (CC BY 4.0)"
        assert src_after_failed["distance_m"] == 4200.0
        assert src_after_failed["elevation_m"] == 3.0
        assert src_after_failed["latitude"] == 54.5
        assert src_after_failed["longitude"] == 4.5
        assert json.loads(src_after_failed["profile"]) == {"dataset": "wind", "tier": "initial"}

        # Non-failed fetch omitting attribution/distance_m/profile still preserves stored values.
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_provider_source(attribution=None, distance_m=None, profile={}),
                series=[],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="empty"),
            ),
        )
        src_after_omitted = _snapshot(path)["environment_sources"][0]
        assert src_after_omitted["attribution"] == "Original Weather Service (CC BY 4.0)"
        assert src_after_omitted["distance_m"] == 4200.0
        assert json.loads(src_after_omitted["profile"]) == {"dataset": "wind", "tier": "initial"}
        updated_before = src_after_omitted["updated_at"]

        # Providing updated non-null metadata persists and bumps updated_at.
        await asyncio.sleep(0.01)
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_provider_source(
                    latitude=55.0,
                    longitude=5.0,
                    elevation_m=4.5,
                    attribution="Updated Weather Service (CC BY 4.0)",
                    distance_m=3900.0,
                    profile={},
                ),
                series=[],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="empty"),
            ),
        )
        src_after_update = _snapshot(path)["environment_sources"][0]
        assert src_after_update["latitude"] == 55.0
        assert src_after_update["longitude"] == 5.0
        assert src_after_update["elevation_m"] == 4.5
        assert src_after_update["attribution"] == "Updated Weather Service (CC BY 4.0)"
        assert src_after_update["distance_m"] == 3900.0
        assert json.loads(src_after_update["profile"]) == {"dataset": "wind", "tier": "initial"}
        assert src_after_update["updated_at"] > updated_before

        # Updating only profile persists the new profile and bumps updated_at again.
        updated_before_profile = src_after_update["updated_at"]
        await asyncio.sleep(0.01)
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_provider_source(
                    latitude=55.0,
                    longitude=5.0,
                    elevation_m=4.5,
                    attribution="Updated Weather Service (CC BY 4.0)",
                    distance_m=3900.0,
                    profile={"dataset": "wind", "tier": "checked"},
                ),
                series=[],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="empty"),
            ),
        )
        src_after_profile = _snapshot(path)["environment_sources"][0]
        assert json.loads(src_after_profile["profile"]) == {"dataset": "wind", "tier": "checked"}
        assert src_after_profile["updated_at"] > updated_before_profile

    async def test_refuses_changing_existing_source_kind(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """An existing (provider, provider_id) cannot switch between sensor and provider_station."""
        _, _, factory = writer_db
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=_sensor_source(provider="shared", provider_id="ID-1"),
                series=[],
            ),
        )
        with pytest.raises(EnvironmentWriteError, match="kind"):
            await write_observation_batch(
                factory,
                ObservationBatch(
                    source=_provider_source(provider="shared", provider_id="ID-1"),
                    series=[],
                    fetch=_fetch(
                        datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                        datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
                        row_count=0,
                        outcome="empty",
                    ),
                ),
            )

    async def test_refuses_unit_clash_against_existing_series(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A stored series with another unit raises EnvironmentWriteError (M2)."""
        path, _, factory = writer_db
        source = _sensor_source(provider="clash", provider_id="S-1")
        created = await write_observation_batch(
            factory,
            ObservationBatch(source=source, series=[]),
        )
        conn = connect(path)
        try:
            conn.execute(
                "INSERT INTO environment_series "
                "(id, source_id, quantity, unit, aggregation, interval_s, height_m) "
                "VALUES ('019ad5c0000070008000000000000099', ?, "
                "'wind_speed', 'km/h', 'instant', NULL, NULL)",
                (created.source_id.hex,),
            )
        finally:
            conn.close()

        with pytest.raises(EnvironmentWriteError, match="unit"):
            await write_observation_batch(
                factory,
                ObservationBatch(
                    source=source,
                    series=[
                        ObservationSeries(
                            quantity="wind_speed",
                            unit="m/s",
                            aggregation="instant",
                            observations=[
                                ObservationValue(
                                    observed_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                                    value=5.0,
                                )
                            ],
                        )
                    ],
                ),
            )

    async def test_writer_refuses_unconverted_unit_even_when_model_validation_bypassed(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """The writer converts nothing: a non-catalogue unit is refused before touching the DB."""
        path, _, factory = writer_db
        bad_series = ObservationSeries.model_construct(
            quantity="wind_speed",
            unit="km/h",
            aggregation="instant",
            interval_s=None,
            height_m=None,
            observations=[
                ObservationValue(
                    observed_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                    value=36.0,
                )
            ],
        )
        bad_batch = ObservationBatch.model_construct(
            source=_sensor_source(),
            series=[bad_series],
            fetch=None,
        )

        with pytest.raises(ValueError, match="storage unit"):
            await write_observation_batch(factory, bad_batch)

        rows = _snapshot(path)
        assert rows["environment_sources"] == []
        assert rows["environment_series"] == []
        assert rows["environment_observations"] == []

    async def test_writer_refuses_out_of_window_observation_when_validation_bypassed(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Even with model_construct, an observation outside the fetch window is refused (M2)."""
        path, _, factory = writer_db
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        bad_series = ObservationSeries.model_construct(
            quantity="wind_speed",
            unit="m/s",
            aggregation="mean",
            interval_s=600,
            height_m=10.0,
            observations=[
                ObservationValue(
                    observed_at=datetime(2026, 6, 1, 14, 0, tzinfo=UTC),
                    value=4.0,
                )
            ],
        )
        bad_batch = ObservationBatch.model_construct(
            source=_provider_source(),
            series=[bad_series],
            fetch=_fetch(w_from, w_to, row_count=1),
        )

        with pytest.raises(ValueError, match="window"):
            await write_observation_batch(factory, bad_batch)

        rows = _snapshot(path)
        assert rows["environment_sources"] == []
        assert rows["environment_fetches"] == []
        assert rows["environment_observations"] == []

    async def test_writer_refuses_naive_timestamps_and_non_finite_values_before_any_transaction(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Bypassed naive timestamps or NaN/Inf/bool values are refused before opening a tx (F3)."""
        path, _, factory = writer_db

        # 1. Naive observed_at in a bypassed sensor batch.
        naive_obs = ObservationValue.model_construct(
            observed_at=datetime(2026, 6, 1, 12, 0),
            value=12.5,
            quality="unchecked",
        )
        naive_batch = ObservationBatch.model_construct(
            source=_sensor_source(provider_id="naive-sensor"),
            series=[
                ObservationSeries.model_construct(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    interval_s=None,
                    height_m=None,
                    observations=[naive_obs],
                )
            ],
            fetch=None,
        )
        with pytest.raises(ValueError, match="timezone"):
            await write_observation_batch(factory, naive_batch, pause_s=0.0)

        # 2. Mutated NaN, Inf or bool value on an otherwise validated batch.
        for bad_value in (float("nan"), float("inf"), float("-inf"), True):
            mutated = ObservationBatch(
                source=_sensor_source(provider_id="mutated-sensor"),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                                value=15.0,
                            )
                        ],
                    )
                ],
            )
            mutated.series[0].observations[0].value = cast(float, bad_value)
            with pytest.raises(ValueError, match=r"finite|bool|Boolean"):
                await write_observation_batch(factory, mutated, pause_s=0.0)

        # 3. Naive timestamp on a bypassed FetchRecord.
        naive_fetch = FetchRecord.model_construct(
            window_from_at=datetime(2026, 6, 1, 12, 0),
            window_to_at=datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
            adapter="a",
            adapter_version="1",
            library="l",
            library_version="1",
            options={},
            row_count=0,
            outcome="empty",
            error_message=None,
        )
        naive_fetch_batch = ObservationBatch.model_construct(
            source=_provider_source(provider_id="naive-fetch"),
            series=[],
            fetch=naive_fetch,
        )
        with pytest.raises(ValueError, match="timezone"):
            await write_observation_batch(factory, naive_fetch_batch, pause_s=0.0)

        rows = _snapshot(path)
        assert rows["environment_sources"] == []
        assert rows["environment_series"] == []
        assert rows["environment_fetches"] == []
        assert rows["environment_observations"] == []

    async def test_writer_works_with_default_expire_on_commit_sessionmaker(
        self, tmp_path: Path
    ) -> None:
        """SQLAlchemy's default async_sessionmaker (expire_on_commit=True) works cleanly (F4)."""
        path = tmp_path / "default_factory.db"
        engine = create_station_engine(path)
        factory = async_sessionmaker(engine, class_=AsyncSession)  # expire_on_commit=True
        try:
            t0 = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
            sensor_res = await write_observation_batch(
                factory,
                ObservationBatch(
                    source=_sensor_source(provider_id="default-sm-sensor"),
                    series=[
                        ObservationSeries(
                            quantity="air_temperature",
                            unit="Cel",
                            aggregation="instant",
                            observations=[ObservationValue(observed_at=t0, value=19.0)],
                        )
                    ],
                ),
                pause_s=0.0,
            )
            assert sensor_res.rows_inserted == 1

            provider_res = await write_observation_batch(
                factory,
                ObservationBatch(
                    source=_provider_source(provider_id="default-sm-provider"),
                    series=[
                        ObservationSeries(
                            quantity="wind_speed",
                            unit="m/s",
                            aggregation="mean",
                            interval_s=600,
                            observations=[ObservationValue(observed_at=t0, value=3.5)],
                        )
                    ],
                    fetch=_fetch(
                        datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                        datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
                        row_count=1,
                    ),
                ),
                pause_s=0.0,
            )
            assert provider_res.rows_inserted == 1
            assert provider_res.fetch_id is not None
        finally:
            await engine.dispose()

    async def test_overlapping_fetches_do_not_delete_or_clobber_newer_values(
        self, tmp_path: Path
    ) -> None:
        """An older backfill overlapping a newer fetch neither deletes nor overwrites it (F1)."""
        path = tmp_path / "overlap.db"
        engine_a = create_station_engine(path)
        engine_b = create_station_engine(path)
        factory_a = async_sessionmaker(engine_a, class_=AsyncSession, expire_on_commit=False)
        factory_b = async_sessionmaker(engine_b, class_=AsyncSession, expire_on_commit=False)
        try:
            t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
            source = _provider_source(provider_id="FX-OVERLAP")
            # Backfill A covers 1..12 across two series (wind_speed and air_temperature).
            # Newer hourly fetch B covers 10..12 with updated checked values (2.0),
            # running completely in the middle of A (after A upserts wind_speed, before A
            # upserts air_temperature and before A runs its stale scan).
            backfill = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(
                                observed_at=t0 + timedelta(minutes=10 * k),
                                value=1.0,
                                quality="unchecked",
                            )
                            for k in range(1, 13)
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(
                                observed_at=t0 + timedelta(minutes=10 * k),
                                value=10.0,
                                quality="unchecked",
                            )
                            for k in range(1, 13)
                        ],
                    ),
                ],
                fetch=_fetch(t0, t0 + timedelta(minutes=120), row_count=24),
            )
            hourly = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(
                                observed_at=t0 + timedelta(minutes=10 * k),
                                value=2.0,
                                quality="checked",
                            )
                            for k in range(10, 13)
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(
                                observed_at=t0 + timedelta(minutes=10 * k),
                                value=20.0,
                                quality="checked",
                            )
                            for k in range(10, 13)
                        ],
                    ),
                ],
                fetch=_fetch(
                    t0 + timedelta(minutes=90),
                    t0 + timedelta(minutes=120),
                    row_count=6,
                ),
            )

            tx_count = 0
            hourly_result: env_writer.WriteResult | None = None

            @asynccontextmanager
            async def interleaved_a() -> AsyncGenerator[AsyncSession]:
                nonlocal tx_count, hourly_result
                async with factory_a() as session:
                    yield session
                tx_count += 1
                # After tx 3 (metadata + 2 upsert chunks of 6 = all 12 wind_speed rows),
                # before air_temperature is upserted and before A's stale scan runs,
                # execute the newer hourly job B to completion.
                if tx_count == 3 and hourly_result is None:
                    hourly_result = await write_observation_batch(
                        factory_b, hourly, chunk_size=6, pause_s=0.0
                    )

            backfill_result = await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], interleaved_a),
                backfill,
                chunk_size=6,
                pause_s=0.0,
            )
            assert hourly_result is not None
            assert backfill_result.fetch_id is not None
            assert hourly_result.fetch_id is not None
            # Under P3, once hourly B overlaps A's window, A writes nothing more and ends
            # superseded with the 12 wind_speed rows it had already written (0 air_temperature).
            assert backfill_result.outcome == "superseded"
            assert backfill_result.rows_inserted == 12
            assert backfill_result.rows_deleted == 0

            conn = connect(path)
            try:
                counts = dict(
                    conn.execute(
                        "SELECT s.quantity, count(*) FROM environment_series s "
                        "JOIN environment_observations o ON o.series_id = s.id "
                        "GROUP BY s.quantity"
                    ).fetchall()
                )
                assert counts == {"wind_speed": 12, "air_temperature": 3}

                # Both series must keep newer hourly B's values (2.0 / 20.0, checked) for k=10..12.
                recent_wind = conn.execute(
                    "SELECT o.value, o.quality FROM environment_observations o "
                    "JOIN environment_series s ON s.id = o.series_id "
                    "WHERE s.quantity = 'wind_speed' AND o.observed_at >= ? "
                    "ORDER BY o.observed_at",
                    (to_epoch_us(t0 + timedelta(minutes=100)),),
                ).fetchall()
                assert recent_wind == [(2.0, "checked")] * 3

                recent_temp = conn.execute(
                    "SELECT o.value, o.quality FROM environment_observations o "
                    "JOIN environment_series s ON s.id = o.series_id "
                    "WHERE s.quantity = 'air_temperature' AND o.observed_at >= ? "
                    "ORDER BY o.observed_at",
                    (to_epoch_us(t0 + timedelta(minutes=100)),),
                ).fetchall()
                assert recent_temp == [(20.0, "checked")] * 3

                fetches = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT id, outcome, row_count, error_message FROM environment_fetches"
                    ).fetchall()
                }
                assert fetches[backfill_result.fetch_id.hex] == ("superseded", 12, None)
                assert fetches[hourly_result.fetch_id.hex] == ("success", 6, None)
            finally:
                conn.close()
        finally:
            await engine_a.dispose()
            await engine_b.dispose()


def _interleaving_factory(
    factory: async_sessionmaker[AsyncSession],
    on_session_closed: Callable[[int], None],
) -> async_sessionmaker[AsyncSession]:
    """Wrap ``factory`` so ``on_session_closed(n)`` runs after the n-th session closes."""
    closed = 0

    @asynccontextmanager
    async def _open() -> AsyncGenerator[AsyncSession]:
        nonlocal closed
        async with factory() as session:
            yield session
        closed += 1
        on_session_closed(closed)

    return cast(async_sessionmaker[AsyncSession], _open)


@pytest.mark.integration
class TestShortChunkedTransactions:
    """Bounded transactions and inter-chunk yield keep other writers from starving."""

    async def test_chunk_size_and_pause_bounds_are_enforced(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Out-of-range chunk_size and pause_s values are refused before opening any tx (F2)."""
        path, _, factory = writer_db
        batch = ObservationBatch(
            source=_sensor_source(provider_id="i2c-bounds"),
            series=[
                ObservationSeries(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    observations=[
                        ObservationValue(
                            observed_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                            value=15.0,
                        )
                    ],
                )
            ],
        )

        for bad_chunk in (0, -1, MAX_ROWS_PER_TRANSACTION + 1, True):
            with pytest.raises(ValueError, match="chunk_size"):
                await write_observation_batch(factory, batch, chunk_size=bad_chunk)

        for bad_pause in (-0.1, float("nan"), float("inf"), True):
            with pytest.raises(ValueError, match="pause_s"):
                await write_observation_batch(factory, batch, pause_s=bad_pause)

        rows = _snapshot(path)
        assert rows["environment_sources"] == []
        assert rows["environment_observations"] == []

    async def test_default_chunk_size_splits_1001_rows_into_bounded_transactions(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Without passing chunk_size, 1,001 rows still commit in bounded chunks of <= 500 (M2)."""
        _, _, factory = writer_db
        start = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        total_rows = 2 * MAX_ROWS_PER_TRANSACTION + 1
        batch = ObservationBatch(
            source=_sensor_source(provider_id="i2c-default-bound"),
            series=[
                ObservationSeries(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    observations=[
                        ObservationValue(
                            observed_at=start + timedelta(minutes=i),
                            value=15.0 + (i % 10) * 0.1,
                        )
                        for i in range(total_rows)
                    ],
                )
            ],
        )

        result = await write_observation_batch(factory, batch)

        assert result.rows_inserted == total_rows
        assert result.transactions == 4  # 1 metadata + 3 observation chunks (500 + 500 + 1)

    async def test_second_connection_writes_between_two_chunks_of_a_batch(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A second connection with zero wait writes cleanly between chunk 1 and chunk 2."""
        path, _, factory = writer_db
        chunk_size = 5
        total_rows = 13  # metadata tx + 3 observation chunks (5 + 5 + 3)
        start = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        observations = [
            ObservationValue(
                observed_at=start + timedelta(minutes=idx),
                value=10.0 + idx * 0.1,
                quality="unchecked",
            )
            for idx in range(total_rows)
        ]
        batch = ObservationBatch(
            source=_sensor_source(),
            series=[
                ObservationSeries(
                    quantity="air_temperature",
                    unit="Cel",
                    aggregation="instant",
                    observations=observations,
                )
            ],
        )

        interleaved_after_tx: list[int] = []
        observed_mid_batch_counts: list[int] = []

        def on_session_closed(tx_number: int) -> None:
            if tx_number == 2:
                other = sqlite3.connect(path, isolation_level=None, timeout=0)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    count_so_far = int(
                        other.execute("SELECT count(*) FROM environment_observations").fetchone()[0]
                    )
                    observed_mid_batch_counts.append(count_so_far)
                    other.execute(
                        "INSERT INTO modules (id, enabled, updated_at) "
                        "VALUES ('interleaved_writer', 1, 1)"
                    )
                    other.execute("COMMIT")
                    interleaved_after_tx.append(tx_number)
                finally:
                    other.close()

        wrapped = _interleaving_factory(factory, on_session_closed)
        result = await write_observation_batch(wrapped, batch, chunk_size=chunk_size)

        assert result.rows_inserted == total_rows
        assert result.transactions == 4  # 1 metadata + 3 chunks
        assert interleaved_after_tx == [2]
        assert observed_mid_batch_counts == [chunk_size]

        rows = _snapshot(path)
        assert len(rows["environment_observations"]) == total_rows
        assert any(row["id"] == "interleaved_writer" for row in rows["modules"])

    async def test_second_connection_writes_during_chunked_provider_window_replace(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Chunked upserts and stale-row deletes on a provider replacement yield between chunks."""
        path, _, factory = writer_db
        chunk_size = 4
        start = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        window_end = start + timedelta(hours=3)
        source = _provider_source()

        initial = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(
                            observed_at=start + timedelta(minutes=10 * i),
                            value=2.0 + i * 0.1,
                            quality="unchecked",
                        )
                        for i in range(1, 11)
                    ],
                )
            ],
            fetch=_fetch(start, window_end, row_count=10),
        )
        await write_observation_batch(factory, initial, chunk_size=chunk_size)

        # Replace with 5 rows (i=1..5) so 5 rows are retracted (requiring 2 stale-delete tx).
        replacement = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(
                            observed_at=start + timedelta(minutes=10 * i),
                            value=5.0 + i * 0.1,
                            quality="checked",
                        )
                        for i in range(1, 6)
                    ],
                )
            ],
            fetch=_fetch(start, window_end, row_count=5),
        )

        interleaved_writes: list[tuple[int, int]] = []

        def on_session_closed(tx_number: int) -> None:
            # Tx 1: metadata + provisional fetch.
            # Tx 2: upsert chunk 1 (4 rows); Tx 3: upsert chunk 2 (1 row).
            # Tx 4: stale delete chunk 1 (4 of 5 retracted rows removed, 6 left).
            # Tx 5: stale delete chunk 2 (1 row) + finalize fetch.
            if tx_number in (2, 4):
                other = sqlite3.connect(path, isolation_level=None, timeout=0)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    count = int(
                        other.execute("SELECT count(*) FROM environment_observations").fetchone()[0]
                    )
                    other.execute(
                        "INSERT INTO modules (id, enabled, updated_at) VALUES (?, 1, ?)",
                        (f"interleaved_{tx_number}", tx_number),
                    )
                    other.execute("COMMIT")
                    interleaved_writes.append((tx_number, count))
                finally:
                    other.close()

        wrapped = _interleaving_factory(factory, on_session_closed)
        result = await write_observation_batch(wrapped, replacement, chunk_size=chunk_size)

        assert result.rows_inserted == 5
        assert result.rows_deleted == 5
        assert result.transactions == 5
        assert interleaved_writes == [(2, 10), (4, 6)]

        rows = _snapshot(path)
        assert len(rows["environment_observations"]) == 5
        assert all(r["quality"] == "checked" for r in rows["environment_observations"])
        module_ids = {r["id"] for r in rows["modules"]}
        assert {"interleaved_2", "interleaved_4"} <= module_ids

    async def test_concurrent_process_writer_is_not_starved_during_large_batch(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A second OS process gets the write lock between the chunks of a large batch (H1).

        No limit here is a duration a busy machine can exceed: load only lengthens the gaps
        between the batch's transactions, and a wait is judged by how many of them passed it.
        """
        path, _, factory = writer_db
        start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        row_count = 20_000
        window_end = start + timedelta(minutes=10 * (row_count + 1))
        source = _provider_source(provider_id="FX-STARVE")

        # Seed source, series and 20,000 existing rows directly so setup stays fast.
        seed_res = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(
                                observed_at=start + timedelta(minutes=10),
                                value=1.0,
                            )
                        ],
                    )
                ],
                fetch=_fetch(start, window_end, row_count=1),
            ),
        )
        assert seed_res.fetch_id is not None
        series_hex = seed_res.series_ids[0].hex
        fetch_hex = seed_res.fetch_id.hex
        raw = connect(path)
        try:
            raw.execute("BEGIN IMMEDIATE")
            raw.executemany(
                "INSERT OR IGNORE INTO environment_observations "
                "(series_id, observed_at, value, quality, fetch_id) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        series_hex,
                        to_epoch_us(start + timedelta(minutes=10 * i)),
                        1.0,
                        "unchecked",
                        fetch_hex,
                    )
                    for i in range(1, row_count + 1)
                ],
            )
            raw.execute("COMMIT")
        finally:
            raw.close()

        replacement = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(
                            observed_at=start + timedelta(minutes=10 * i),
                            value=2.0,
                            quality="checked",
                        )
                        for i in range(1, row_count + 1)
                    ],
                )
            ],
            fetch=_fetch(start, window_end, row_count=row_count),
        )

        transactions: list[tuple[float, float]] = []

        @asynccontextmanager
        async def timed_factory() -> AsyncGenerator[AsyncSession]:
            async with factory() as session:
                await session.connection()
                started = time.perf_counter()
                yield session
            transactions.append((started, time.perf_counter()))

        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        stop = ctx.Event()
        out = ctx.Queue()
        proc = ctx.Process(
            target=_concurrent_writer_worker,
            args=(str(path), ready, stop, out),
        )
        _start_spawned(proc)
        try:
            assert ready.wait(timeout=60)
            await asyncio.sleep(0.1)
            await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], timed_factory),
                replacement,
            )
        finally:
            stop.set()
            waits: list[tuple[float, float]] = out.get(timeout=60)
            proc.join(timeout=60)

        assert proc.exitcode == 0
        assert len(waits) >= 3
        # SQLite's busy handler polls at least every 100 ms, so a gap longer than that is
        # one in which a waiting writer wakes up to a free lock.
        gaps = [after[0] - before[1] for before, after in itertools.pairwise(transactions)]
        assert len(gaps) >= row_count // MAX_ROWS_PER_TRANSACTION
        assert min(gaps) > 0.1, f"shortest gap between transactions: {min(gaps) * 1000:.0f} ms"
        # perf_counter is CLOCK_MONOTONIC, the same in both processes.
        passed = max(
            sum(1 for tx in transactions if asked <= tx[0] and tx[1] <= granted)
            for asked, granted in waits
        )
        # With the pause none or one passes, without it a third to a half of them.
        assert passed < len(transactions) // 4, (
            f"{passed} of {len(transactions)} transactions passed one waiting writer"
        )

    async def test_stale_scan_is_bounded_when_no_rows_are_stale(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Scanning >10,000 non-stale rows splits across bounded transactions (F5)."""
        path, _, factory = writer_db
        start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        row_count = 10_001
        window_end = start + timedelta(minutes=10 * row_count)
        source = _provider_source(provider_id="FX-SCAN-BOUND")

        seed_res = await write_observation_batch(
            factory,
            ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=start + timedelta(minutes=10), value=1.0)
                        ],
                    )
                ],
                fetch=_fetch(start, window_end, row_count=1),
            ),
            pause_s=0.0,
        )
        assert seed_res.fetch_id is not None
        series_hex = seed_res.series_ids[0].hex
        fetch_hex = seed_res.fetch_id.hex
        raw = connect(path)
        try:
            raw.execute("BEGIN IMMEDIATE")
            raw.executemany(
                "INSERT OR IGNORE INTO environment_observations "
                "(series_id, observed_at, value, quality, fetch_id) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        series_hex,
                        to_epoch_us(start + timedelta(minutes=10 * i)),
                        1.0,
                        "unchecked",
                        fetch_hex,
                    )
                    for i in range(1, row_count + 1)
                ],
            )
            raw.execute("COMMIT")
        finally:
            raw.close()

        replacement = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(
                            observed_at=start + timedelta(minutes=10 * i),
                            value=2.0,
                            quality="checked",
                        )
                        for i in range(1, row_count + 1)
                    ],
                )
            ],
            fetch=_fetch(start, window_end, row_count=row_count),
        )
        result = await write_observation_batch(factory, replacement, pause_s=0.0)

        assert result.rows_inserted == row_count
        assert result.rows_deleted == 0
        # 1 metadata + 21 upsert chunks (ceil(10001/500)) + >=2 bounded stale-scan tx (>=24 total).
        assert result.transactions >= 24

    async def test_keyset_stale_scan_resets_cursor_and_honours_window_right_edge_across_series(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keyset scan resets cursor between series and preserves exact window right edges (F2)."""
        path, _, factory = writer_db
        w_from = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        w_to = datetime(2026, 6, 1, 12, 40, tzinfo=UTC)
        ts = [w_from + timedelta(minutes=10 * i) for i in range(5)]  # 12:00..12:40

        # Part 1: single-slice scan (no cursor) must retract an aggregated value right at window_to.
        edge_source = _provider_source(provider_id="FX-EDGE-SINGLE")
        await write_observation_batch(
            factory,
            ObservationBatch(
                source=edge_source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=w_to, value=3.2)],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=1),
            ),
            pause_s=0.0,
        )
        edge_clear = await write_observation_batch(
            factory,
            ObservationBatch(
                source=edge_source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[],
                    )
                ],
                fetch=_fetch(w_from, w_to, row_count=0, outcome="empty"),
            ),
            pause_s=0.0,
        )
        assert edge_clear.rows_deleted == 1
        assert _snapshot(path)["environment_observations"] == []

        # Part 2: multi-slice scan across two series with MAX_SCAN_ROWS_PER_TRANSACTION = 2.
        # Series 1 (aggregated mean, (12:00, 12:40]) advances its cursor to 12:40 and retracts
        # the value right at window_to (12:40) after a cursor advance, while leaving 12:00 intact.
        # Series 2 (instant, [12:00, 12:40)) must reset cursor_at to None so earlier retracted
        # 12:20 is removed, and must NOT delete 12:40 (outside [12:00, 12:40)) after a cursor step.
        monkeypatch.setattr(env_writer, "MAX_SCAN_ROWS_PER_TRANSACTION", 2)
        multi_source = _provider_source(provider_id="FX-EDGE-MULTI")
        seed_from = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        seed_to = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        seed_res = await write_observation_batch(
            factory,
            ObservationBatch(
                source=multi_source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[ObservationValue(observed_at=t, value=2.0) for t in ts],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[ObservationValue(observed_at=t, value=14.0) for t in ts],
                    ),
                ],
                fetch=_fetch(seed_from, seed_to, row_count=len(ts) * 2),
            ),
            pause_s=0.0,
        )
        wind_series_id, temp_series_id = seed_res.series_ids

        replace_res = await write_observation_batch(
            factory,
            ObservationBatch(
                source=multi_source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t, value=4.0, quality="checked")
                            for t in ts[1:4]  # 12:10, 12:20, 12:30; 12:40 retracted!
                        ],
                    ),
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="instant",
                        observations=[
                            ObservationValue(observed_at=t, value=16.0, quality="checked")
                            for t in (ts[0], ts[1], ts[3])  # 12:20 retracted; 12:40 outside window
                        ],
                    ),
                ],
                fetch=_fetch(w_from, w_to, row_count=6),
            ),
            chunk_size=10,
            pause_s=0.0,
        )
        assert replace_res.rows_deleted == 2

        rows = _snapshot(path)["environment_observations"]
        wind_ts = {r["observed_at"] for r in rows if r["series_id"] == wind_series_id.hex}
        temp_ts = {r["observed_at"] for r in rows if r["series_id"] == temp_series_id.hex}
        assert wind_ts == {to_epoch_us(t) for t in (ts[0], ts[1], ts[2], ts[3])}
        assert temp_ts == {to_epoch_us(t) for t in (ts[0], ts[1], ts[3], ts[4])}

    @pytest.mark.parametrize("seed", range(8))
    async def test_differential_random_batches_match_reference_model(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
        seed: int,
    ) -> None:
        """Random sensor, provider and model batches match an independent in-memory model (F2)."""
        path, _, factory = writer_db
        rng = random.Random(seed)
        base = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        grid = [base + timedelta(minutes=10 * i) for i in range(21)]

        sources: list[ObservationSource] = [
            _sensor_source(provider="local", provider_id="fuzz-sensor"),
            _provider_source(provider="fixture_weather", provider_id="FX-FUZZ"),
            ObservationSource(
                kind="model_grid",
                provider="fixture_model",
                provider_id="GRID-FUZZ",
                name="North Sea Grid Point",
                latitude=54.5,
                longitude=4.5,
                elevation_m=0.0,
                distance_m=1500.0,
                attribution="Fixture Model (CC BY 4.0)",
                profile={"model": "fixture"},
            ),
        ]
        series_pool: list[tuple[str, str, Aggregation, int | None, float | None]] = [
            ("air_temperature", "Cel", "instant", None, 2.0),
            ("wind_speed", "m/s", "mean", 600, 10.0),
            ("wind_speed", "m/s", "mean", 600, None),
            ("precipitation_amount", "mm", "sum", 600, None),
        ]
        qualities = ("unchecked", "checked", "suspect")

        # Expected observation map:
        # (provider, provider_id, quantity, aggregation, interval_s, height_m, observed_at_us)
        # -> (value, quality)
        expected: dict[
            tuple[str, str, str, str, int | None, float | None, int], tuple[float, str]
        ] = {}

        for step in range(20):
            source = rng.choice(sources)
            chosen_specs = rng.sample(series_pool, k=rng.randint(1, len(series_pool)))
            scan_limit = rng.choice((1, 2, 3, 7))
            chunk_size = rng.randint(1, 4)
            monkeypatch.setattr(env_writer, "MAX_SCAN_ROWS_PER_TRANSACTION", scan_limit)

            if source.kind == "sensor":
                series_list: list[ObservationSeries] = []
                for qty, unit, agg, interval_s, height_m in chosen_specs:
                    picked_idx = sorted(rng.sample(range(len(grid)), k=rng.randint(0, 6)))
                    obs_list = [
                        ObservationValue(
                            observed_at=grid[idx],
                            value=round(rng.uniform(-5.0, 35.0), 2),
                            quality=rng.choice(qualities),
                        )
                        for idx in picked_idx
                    ]
                    series_list.append(
                        ObservationSeries(
                            quantity=qty,
                            unit=unit,
                            aggregation=agg,
                            interval_s=interval_s,
                            height_m=height_m,
                            observations=obs_list,
                        )
                    )
                    for obs in obs_list:
                        key = (
                            source.provider,
                            source.provider_id,
                            qty,
                            agg,
                            interval_s,
                            height_m,
                            to_epoch_us(obs.observed_at),
                        )
                        expected.setdefault(key, (obs.value, obs.quality))

                batch = ObservationBatch(source=source, series=series_list)
            else:
                wf_idx = rng.randint(0, 15)
                wt_idx = rng.randint(wf_idx + 1, 20)
                w_from = grid[wf_idx]
                w_to = grid[wt_idx]
                outcome = rng.choice(
                    ("success", "success", "success", "partial", "empty", "failed")
                )

                series_list = []
                total_obs = 0
                if outcome in ("empty", "failed"):
                    if rng.random() < 0.8:
                        for qty, unit, agg, interval_s, height_m in chosen_specs:
                            series_list.append(
                                ObservationSeries(
                                    quantity=qty,
                                    unit=unit,
                                    aggregation=agg,
                                    interval_s=interval_s,
                                    height_m=height_m,
                                    observations=[],
                                )
                            )
                else:
                    for pos, (qty, unit, agg, interval_s, height_m) in enumerate(chosen_specs):
                        eligible = (
                            list(range(wf_idx, wt_idx))
                            if agg == "instant"
                            else list(range(wf_idx + 1, wt_idx + 1))
                        )
                        count = rng.randint(0, min(len(eligible), 6))
                        if pos == len(chosen_specs) - 1 and total_obs == 0 and count == 0:
                            count = 1
                        picked_idx = sorted(rng.sample(eligible, k=count))
                        obs_list = [
                            ObservationValue(
                                observed_at=grid[idx],
                                value=round(rng.uniform(0.0, 25.0), 2),
                                quality=rng.choice(qualities),
                            )
                            for idx in picked_idx
                        ]
                        total_obs += len(obs_list)
                        series_list.append(
                            ObservationSeries(
                                quantity=qty,
                                unit=unit,
                                aggregation=agg,
                                interval_s=interval_s,
                                height_m=height_m,
                                observations=obs_list,
                            )
                        )

                fetch = _fetch(
                    w_from,
                    w_to,
                    row_count=total_obs,
                    outcome=outcome,
                    fetched_at=base + timedelta(hours=step + 1),
                    error_message="upstream error" if outcome == "failed" else None,
                )
                batch = ObservationBatch(source=source, series=series_list, fetch=fetch)

                # Apply the reference model for provider / model batches.
                if outcome != "failed":
                    wf_us = to_epoch_us(w_from)
                    wt_us = to_epoch_us(w_to)
                    for item in series_list:
                        delivered_us: set[int] = set()
                        for obs in item.observations:
                            ts_us = to_epoch_us(obs.observed_at)
                            delivered_us.add(ts_us)
                            expected[
                                (
                                    source.provider,
                                    source.provider_id,
                                    item.quantity,
                                    item.aggregation,
                                    item.interval_s,
                                    item.height_m,
                                    ts_us,
                                )
                            ] = (obs.value, obs.quality)

                        if outcome in ("success", "empty"):
                            to_remove = [
                                key
                                for key in expected
                                if key[:6]
                                == (
                                    source.provider,
                                    source.provider_id,
                                    item.quantity,
                                    item.aggregation,
                                    item.interval_s,
                                    item.height_m,
                                )
                                and key[6] not in delivered_us
                                and (
                                    (wf_us <= key[6] < wt_us)
                                    if item.aggregation == "instant"
                                    else (wf_us < key[6] <= wt_us)
                                )
                            ]
                            for key in to_remove:
                                del expected[key]

            await write_observation_batch(factory, batch, chunk_size=chunk_size, pause_s=0.0)

        conn = connect(path)
        try:
            actual = {
                (r[0], r[1], r[2], r[3], r[4], r[5], r[6]): (r[7], r[8])
                for r in conn.execute(
                    "SELECT src.provider, src.provider_id, ser.quantity, ser.aggregation, "
                    "ser.interval_s, ser.height_m, obs.observed_at, obs.value, obs.quality "
                    "FROM environment_observations AS obs "
                    "JOIN environment_series AS ser ON ser.id = obs.series_id "
                    "JOIN environment_sources AS src ON src.id = ser.source_id"
                ).fetchall()
            }
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            interrupted = conn.execute(
                "SELECT count(*) FROM environment_fetches "
                "WHERE error_message = 'write interrupted before completion'"
            ).fetchone()[0]
        finally:
            conn.close()

        assert actual == expected
        assert fk_issues == []
        assert interrupted == 0


@pytest.mark.integration
class TestFetchOrderingAndSuperseding:
    """Fetches of one source follow write-lock order; overlapping older fetches stop (P3)."""

    async def test_sequential_replacement_ignores_backward_clock_uuid7(
        self,
        writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two sequential batches on one window: second sorts first via patched uuid7 (P3, F1)."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t10 = t0 + timedelta(minutes=10)
        t20 = t0 + timedelta(minutes=20)
        t30 = t0 + timedelta(minutes=30)
        source = _provider_source(provider_id="FX-F1-CLOCK")

        # Two valid RFC 9562 UUIDv7s where the second sorts strictly before the first.
        high_ts_ms = (int(time.time() * 1000) + 7_200_000) & ((1 << 48) - 1)
        low_ts_ms = (int(time.time() * 1000) - 7_200_000) & ((1 << 48) - 1)
        high_id = uuid.UUID(int=(high_ts_ms << 80) | (0x7 << 76) | (0b10 << 62) | 0x101)
        low_id = uuid.UUID(int=(low_ts_ms << 80) | (0x7 << 76) | (0b10 << 62) | 0x202)
        assert low_id < high_id

        first_batch = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(observed_at=t10, value=1.0, quality="unchecked"),
                        ObservationValue(observed_at=t20, value=9.0, quality="unchecked"),
                    ],
                )
            ],
            fetch=_fetch(t0, t30, row_count=2),
        )
        second_batch = ObservationBatch(
            source=source,
            series=[
                ObservationSeries(
                    quantity="wind_speed",
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    observations=[
                        ObservationValue(observed_at=t10, value=2.0, quality="checked"),
                    ],
                )
            ],
            fetch=_fetch(t0, t30, row_count=1),
        )

        # First batch: source and series get fresh ids; fetch gets high_id.
        real_uuid7 = env_writer.uuid7
        first_calls = 0

        def first_uuid7() -> uuid.UUID:
            nonlocal first_calls
            first_calls += 1
            return high_id if first_calls == 3 else real_uuid7()

        monkeypatch.setattr(env_writer, "uuid7", first_uuid7)
        res1 = await write_observation_batch(factory, first_batch, pause_s=0.0)
        assert res1.fetch_id == high_id

        # Second batch: source and series already exist; uuid7 returns low_id (< high_id).
        monkeypatch.setattr(env_writer, "uuid7", lambda: low_id)
        res2 = await write_observation_batch(factory, second_batch, pause_s=0.0)

        assert res2.fetch_id is not None
        assert res2.fetch_id > high_id
        assert res2.fetch_id.version == 7
        assert res2.fetch_id.variant == uuid.RFC_4122
        assert res2.rows_inserted == 1
        assert res2.rows_deleted == 1

        rows = _snapshot(path)["environment_observations"]
        assert [(r["observed_at"], r["value"], r["quality"], r["fetch_id"]) for r in rows] == [
            (to_epoch_us(t10), 2.0, "checked", res2.fetch_id.hex)
        ]
        fetches = {
            r["id"]: (r["outcome"], r["row_count"]) for r in _snapshot(path)["environment_fetches"]
        }
        assert fetches == {
            high_id.hex: ("success", 2),
            res2.fetch_id.hex: ("success", 1),
        }

    async def test_older_overlapping_fetch_is_superseded_and_does_not_reinsert_retracted_row(
        self, tmp_path: Path
    ) -> None:
        """Review probe for F2: older holds 12:10+12:20, newer holds 12:10 only (P3, F2)."""
        path = tmp_path / "f2_retract.db"
        engine_a = create_station_engine(path)
        engine_b = create_station_engine(path)
        factory_a = async_sessionmaker(engine_a, class_=AsyncSession, expire_on_commit=False)
        factory_b = async_sessionmaker(engine_b, class_=AsyncSession, expire_on_commit=False)
        try:
            t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
            t10 = t0 + timedelta(minutes=10)
            t20 = t0 + timedelta(minutes=20)
            t30 = t0 + timedelta(minutes=30)
            source = _provider_source(provider_id="FX-F2-RETRACT")

            older = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=1.0, quality="unchecked"),
                            ObservationValue(observed_at=t20, value=1.0, quality="unchecked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t30, row_count=2),
            )
            newer = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=2.0, quality="checked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t30, row_count=1),
            )

            tx_count = 0
            newer_result: env_writer.WriteResult | None = None

            @asynccontextmanager
            async def interleaved_older() -> AsyncGenerator[AsyncSession]:
                nonlocal tx_count, newer_result
                async with factory_a() as session:
                    yield session
                tx_count += 1
                # Run the newer batch to completion right after the older batch's first tx.
                if tx_count == 1 and newer_result is None:
                    newer_result = await write_observation_batch(factory_b, newer, pause_s=0.0)

            older_result = await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], interleaved_older),
                older,
                pause_s=0.0,
            )
            assert newer_result is not None
            assert older_result.fetch_id is not None
            assert newer_result.fetch_id is not None
            assert older_result.rows_inserted == 0
            assert older_result.rows_deleted == 0

            snap = _snapshot(path)
            obs = [
                (r["observed_at"], r["value"], r["quality"], r["fetch_id"])
                for r in snap["environment_observations"]
            ]
            # 12:20 must be gone; only 12:10 from the newer fetch remains.
            assert obs == [(to_epoch_us(t10), 2.0, "checked", newer_result.fetch_id.hex)]

            fetches = {
                r["id"]: (r["outcome"], r["row_count"], r["error_message"])
                for r in snap["environment_fetches"]
            }
            assert fetches[older_result.fetch_id.hex] == ("superseded", 0, None)
            assert fetches[newer_result.fetch_id.hex] == ("success", 1, None)
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    async def test_three_processes_first_clock_two_hours_ahead_each_replaces_previous(
        self, tmp_path: Path
    ) -> None:
        """Three real OS processes on one DB; first clock +2 h; each replaces prior (P3)."""
        path = tmp_path / "three_procs_clock.db"
        engine = create_station_engine(path)
        try:
            async with engine.connect():
                pass
        finally:
            await engine.dispose()

        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t10 = t0 + timedelta(minutes=10)
        t20 = t0 + timedelta(minutes=20)
        t30 = t0 + timedelta(minutes=30)

        ctx = mp.get_context("spawn")

        def run_proc(
            clock_offset_s: float,
            observations: list[tuple[datetime, float, ObservationQuality]],
        ) -> tuple[str, int, int]:
            out = ctx.Queue()
            payload = [(ts.isoformat(), val, qual) for ts, val, qual in observations]
            proc = ctx.Process(
                target=_clock_shifted_process_writer,
                args=(str(path), clock_offset_s, payload, t0.isoformat(), t30.isoformat(), out),
            )
            _start_spawned(proc)
            proc.join(timeout=30)
            assert proc.exitcode == 0, f"worker process exited with {proc.exitcode}"
            return cast(tuple[str, int, int], out.get(timeout=5))

        # Process 1: wall clock 2 hours ahead.
        f1_hex, ins1, del1 = run_proc(7200.0, [(t10, 1.0, "unchecked"), (t20, 10.0, "unchecked")])
        assert (ins1, del1) == (2, 0)
        assert [
            (r["observed_at"], r["value"]) for r in _snapshot(path)["environment_observations"]
        ] == [(to_epoch_us(t10), 1.0), (to_epoch_us(t20), 10.0)]

        # Process 2: real wall clock (2 hours behind Process 1); updates 12:10 and retracts 12:20.
        f2_hex, ins2, del2 = run_proc(0.0, [(t10, 2.0, "checked")])
        assert f2_hex > f1_hex
        assert (ins2, del2) == (1, 1)
        assert [
            (r["observed_at"], r["value"]) for r in _snapshot(path)["environment_observations"]
        ] == [(to_epoch_us(t10), 2.0)]

        # Process 3: real wall clock (still behind Process 1 and 2); replaces with 3.0 and 30.0.
        f3_hex, ins3, del3 = run_proc(0.0, [(t10, 3.0, "checked"), (t20, 30.0, "checked")])
        assert f3_hex > f2_hex > f1_hex
        assert (ins3, del3) == (2, 0)
        assert [
            (r["observed_at"], r["value"]) for r in _snapshot(path)["environment_observations"]
        ] == [(to_epoch_us(t10), 3.0), (to_epoch_us(t20), 30.0)]

        for hex_id in (f1_hex, f2_hex, f3_hex):
            parsed = uuid.UUID(hex=hex_id)
            assert parsed.version == 7
            assert parsed.variant == uuid.RFC_4122

        fetches = {
            r["id"]: (r["outcome"], r["row_count"]) for r in _snapshot(path)["environment_fetches"]
        }
        assert fetches == {
            f1_hex: ("success", 2),
            f2_hex: ("success", 1),
            f3_hex: ("success", 2),
        }

    async def test_superseded_mid_chunk_and_before_stale_delete_records_rows_written(
        self, tmp_path: Path
    ) -> None:
        """An older fetch overtaken after writing some rows stops and records the exact count."""
        path = tmp_path / "superseded_mid.db"
        engine_a = create_station_engine(path)
        engine_b = create_station_engine(path)
        factory_a = async_sessionmaker(engine_a, class_=AsyncSession, expire_on_commit=False)
        factory_b = async_sessionmaker(engine_b, class_=AsyncSession, expire_on_commit=False)
        try:
            t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
            t10, t20, t30 = (t0 + timedelta(minutes=m) for m in (10, 20, 30))
            source = _provider_source(provider_id="FX-MID-SUPER")

            # Seed an old observation at 12:30 that older A would retract if not superseded.
            await write_observation_batch(
                factory_b,
                ObservationBatch(
                    source=source,
                    series=[
                        ObservationSeries(
                            quantity="wind_speed",
                            unit="m/s",
                            aggregation="mean",
                            interval_s=600,
                            observations=[
                                ObservationValue(observed_at=t30, value=0.5, quality="unchecked")
                            ],
                        )
                    ],
                    fetch=_fetch(t0, t30, row_count=1),
                ),
                pause_s=0.0,
            )

            older = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=1.0, quality="unchecked"),
                            ObservationValue(observed_at=t20, value=1.0, quality="unchecked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t30, row_count=2),
            )
            newer = ObservationBatch(
                source=source,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=2.0, quality="checked"),
                            ObservationValue(observed_at=t30, value=3.0, quality="checked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t30, row_count=2),
            )

            # Case 1: overtaken after chunk 1 (1 row), before chunk 2 (12:20) and stale delete.
            tx_count = 0
            newer_res: env_writer.WriteResult | None = None

            @asynccontextmanager
            async def interleave_after_chunk1() -> AsyncGenerator[AsyncSession]:
                nonlocal tx_count, newer_res
                async with factory_a() as session:
                    yield session
                tx_count += 1
                if tx_count == 2 and newer_res is None:
                    newer_res = await write_observation_batch(factory_b, newer, pause_s=0.0)

            older_res = await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], interleave_after_chunk1),
                older,
                chunk_size=1,
                pause_s=0.0,
            )
            assert newer_res is not None
            assert older_res.fetch_id is not None
            assert newer_res.fetch_id is not None
            assert older_res.outcome == "superseded"
            assert older_res.rows_inserted == 1
            assert older_res.rows_deleted == 0

            obs = [
                (r["observed_at"], r["value"]) for r in _snapshot(path)["environment_observations"]
            ]
            assert obs == [(to_epoch_us(t10), 2.0), (to_epoch_us(t30), 3.0)]
            fetches = {
                r["id"]: (r["outcome"], r["row_count"], r["error_message"])
                for r in _snapshot(path)["environment_fetches"]
            }
            assert fetches[older_res.fetch_id.hex] == ("superseded", 1, None)

            # Case 2: overtaken right before the stale-delete/finalise transaction.
            tx_count2 = 0
            newer_res2: env_writer.WriteResult | None = None

            @asynccontextmanager
            async def interleave_before_stale_scan() -> AsyncGenerator[AsyncSession]:
                nonlocal tx_count2, newer_res2
                async with factory_a() as session:
                    yield session
                tx_count2 += 1
                # tx 1 = metadata, tx 2 = single upsert chunk (2 rows); newer runs before tx 3.
                if tx_count2 == 2 and newer_res2 is None:
                    newer_res2 = await write_observation_batch(factory_b, newer, pause_s=0.0)

            older_res2 = await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], interleave_before_stale_scan),
                older,
                chunk_size=10,
                pause_s=0.0,
            )
            assert newer_res2 is not None
            assert older_res2.fetch_id is not None
            assert older_res2.outcome == "superseded"
            assert older_res2.rows_inserted == 2
            assert older_res2.rows_deleted == 0
            fetches2 = {
                r["id"]: (r["outcome"], r["row_count"], r["error_message"])
                for r in _snapshot(path)["environment_fetches"]
            }
            assert fetches2[older_res2.fetch_id.hex] == ("superseded", 2, None)
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    async def test_disjoint_window_and_other_source_do_not_supersede_inflight_fetch(
        self, tmp_path: Path
    ) -> None:
        """Adjacent disjoint windows and other sources' overlapping windows do not supersede."""
        path = tmp_path / "non_overlapping.db"
        engine_a = create_station_engine(path)
        engine_b = create_station_engine(path)
        factory_a = async_sessionmaker(engine_a, class_=AsyncSession, expire_on_commit=False)
        factory_b = async_sessionmaker(engine_b, class_=AsyncSession, expire_on_commit=False)
        try:
            t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
            t10, t20, t30, t40 = (t0 + timedelta(minutes=m) for m in (10, 20, 30, 40))
            source_a = _provider_source(provider_id="FX-SRC-A")
            source_other = _provider_source(provider_id="FX-SRC-B")

            batch_a = ObservationBatch(
                source=source_a,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=1.5, quality="checked"),
                            ObservationValue(observed_at=t20, value=2.5, quality="checked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t20, row_count=2),
            )
            # Same source, adjacent non-overlapping window (t20, t40].
            batch_disjoint = ObservationBatch(
                source=source_a,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t30, value=3.5, quality="checked"),
                            ObservationValue(observed_at=t40, value=4.5, quality="checked"),
                        ],
                    )
                ],
                fetch=_fetch(t20, t40, row_count=2),
            )
            # Different source, identical overlapping window (t0, t20].
            batch_other_source = ObservationBatch(
                source=source_other,
                series=[
                    ObservationSeries(
                        quantity="wind_speed",
                        unit="m/s",
                        aggregation="mean",
                        interval_s=600,
                        observations=[
                            ObservationValue(observed_at=t10, value=9.0, quality="checked"),
                        ],
                    )
                ],
                fetch=_fetch(t0, t20, row_count=1),
            )

            tx_count = 0

            @asynccontextmanager
            async def interleave_non_superseding() -> AsyncGenerator[AsyncSession]:
                nonlocal tx_count
                async with factory_a() as session:
                    yield session
                tx_count += 1
                if tx_count == 1:
                    await write_observation_batch(factory_b, batch_disjoint, pause_s=0.0)
                    await write_observation_batch(factory_b, batch_other_source, pause_s=0.0)

            res_a = await write_observation_batch(
                cast(async_sessionmaker[AsyncSession], interleave_non_superseding),
                batch_a,
                chunk_size=1,
                pause_s=0.0,
            )
            assert res_a.outcome == "success"
            assert res_a.rows_inserted == 2
            assert res_a.fetch_id is not None
            fetches = {
                r["id"]: (r["outcome"], r["row_count"])
                for r in _snapshot(path)["environment_fetches"]
            }
            assert fetches[res_a.fetch_id.hex] == ("success", 2)
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

    async def test_bypassed_superseded_input_batch_is_refused(
        self, writer_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A model_construct batch carrying outcome='superseded' is refused before opening a tx."""
        path, _, factory = writer_db
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        t10 = t0 + timedelta(minutes=10)
        bypassed = ObservationBatch.model_construct(
            source=_provider_source(provider_id="FX-BYPASS-SUP"),
            series=[],
            fetch=_fetch(t0, t10, row_count=0, outcome="superseded"),
        )
        with pytest.raises(ValueError, match="superseded"):
            await write_observation_batch(factory, bypassed, pause_s=0.0)
        assert _snapshot(path)["environment_fetches"] == []
