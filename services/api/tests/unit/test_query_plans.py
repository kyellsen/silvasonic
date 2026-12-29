"""The Station API's reads seek an index, most of them those migration 0002 made.

Each test runs the real query function against the station schema at head,
empty and without statistics as on a new station (the station never runs
``ANALYZE``), records the statements it sends, and asks SQLite for each plan.
A schema that lost an index, or a query that no longer fits one, shows as a
walk of the wrong index or a temporary B-tree.
"""

import sqlite3
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from silvasonic.api import coverage, environment
from silvasonic.api.routes import microphones, species, station, storage, sync
from silvasonic.core.archive import archived_bytes
from silvasonic.core.database.schema import migrate
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

RECORDINGS_INDEX = "ix_recordings_microphone_id_started_at"
UPLOADS_INDEX = "ix_uploads_success_attempted_at"
MICROPHONES = [uuid.UUID(int=1), uuid.UUID(int=2)]
NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
NOW_US = int(NOW.timestamp() * 1_000_000)

Read = Callable[[AsyncSession], Awaitable[Any]]


@dataclass(frozen=True)
class Planner:
    """Runs a read on the empty schema and returns SQLite's plan of every statement it sent."""

    path: Path

    async def plans(self, read: Read) -> list[str]:
        """One plan per statement, one step per line."""
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.path}")
        sent: list[tuple[str, Any]] = []

        def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
            sent.append((statement, parameters))

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            async with async_sessionmaker(engine)() as session:
                await read(session)
        finally:
            await engine.dispose()
        # closing(): sqlite3's own context manager commits but leaves the connection open.
        with closing(sqlite3.connect(self.path)) as connection:
            return [
                "\n".join(
                    step[3]
                    for step in connection.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                )
                for statement, parameters in sent
            ]


@pytest.fixture
async def planner(tmp_path: Path) -> AsyncIterator[Planner]:
    """The station schema at head in a file, empty, without statistics."""
    path = tmp_path / "silvasonic.db"
    connection = sqlite3.connect(path, isolation_level=None)
    migrate(connection)
    connection.close()
    yield Planner(path)


def scans_no_big_table(plan: str) -> bool:
    """Neither recordings, uploads nor environmental observation/fetch tables are scanned whole."""
    return (
        "SCAN recordings" not in plan
        and "SCAN uploads" not in plan
        and "SCAN environment_observations" not in plan
        and "SCAN environment_fetches" not in plan
    )


def sorts_nothing(plan: str) -> bool:
    """No temporary B-tree: the index gives the order, or one step answers."""
    return "TEMP B-TREE" not in plan


@pytest.mark.unit
class TestUploadReads:
    """``GET /sync`` and the archive budget read uploads by success and time."""

    async def test_failing_since(self, planner: Planner) -> None:
        """The last success and the first failure after it: seeks on the success index."""
        (plan,) = await planner.plans(sync.failing_since)
        reads = [step for step in plan.splitlines() if step.startswith("SEARCH uploads")]
        assert len(reads) == 3
        assert all(UPLOADS_INDEX in step for step in reads)
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_last_failure_kind(self, planner: Planner) -> None:
        """The newest failure: one step down the success index, no sort."""
        (plan,) = await planner.plans(sync.last_failure_kind)
        assert f"SEARCH uploads USING INDEX {UPLOADS_INDEX} (success=?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_archive_budget_sum(self, planner: Planner) -> None:
        """The bytes of the period: a range of the success index."""
        start = datetime(2026, 12, 1, tzinfo=UTC)
        (plan,) = await planner.plans(lambda session: archived_bytes(session, start, NOW))
        assert f"{UPLOADS_INDEX} (success=? AND attempted_at>? AND attempted_at<?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)


@pytest.mark.unit
class TestRecordingReads:
    """Per-microphone reads of recordings seek the microphone and time index."""

    async def test_newest_segment_per_microphone_of_the_station(self, planner: Planner) -> None:
        """``GET /station``: max(started_at) per microphone is a seek, not a walk."""
        (plan,) = await planner.plans(station.microphone_rows)
        assert (
            f"SEARCH recordings USING COVERING INDEX {RECORDINGS_INDEX} (microphone_id=?)" in plan
        )
        assert scans_no_big_table(plan)  # the one sort orders the microphones, a handful

    async def test_newest_segment_per_microphone_of_the_list(self, planner: Planner) -> None:
        """``GET /microphones``: the same correlated max(started_at)."""
        statement = microphones._statement()
        (plan,) = await planner.plans(lambda session: session.execute(statement))
        assert (
            f"SEARCH recordings USING COVERING INDEX {RECORDINGS_INDEX} (microphone_id=?)" in plan
        )
        assert scans_no_big_table(plan)  # the one sort orders the microphones, a handful

    async def test_coverage_islands_of_chosen_microphones(self, planner: Planner) -> None:
        """A microphone filter is a range per microphone, not a walk of every start time."""
        day = 24 * 3600 * 1_000_000
        (plan,) = await planner.plans(
            lambda session: coverage.islands_by_microphone(
                session, NOW_US - day, NOW_US, MICROPHONES
            )
        )
        expected = f"{RECORDINGS_INDEX} (microphone_id=? AND started_at>? AND started_at<?)"
        assert expected in plan
        assert "ix_recordings_started_at" not in plan

    async def test_coverage_first_recording_of_chosen_microphones(self, planner: Planner) -> None:
        """One min(started_at) seek per microphone."""
        plans = await planner.plans(
            lambda session: coverage.first_recorded(session, NOW_US, MICROPHONES)
        )
        assert len(plans) == len(MICROPHONES)
        for plan in plans:
            assert f"{RECORDINGS_INDEX} (microphone_id=? AND started_at<?)" in plan
            assert scans_no_big_table(plan)
            assert sorts_nothing(plan)

    async def test_coverage_recorded_before(self, planner: Planner) -> None:
        """Whether a microphone recorded before a moment: one seek."""
        (plan,) = await planner.plans(
            lambda session: coverage.recorded_before(session, MICROPHONES[0], NOW_US)
        )
        assert f"{RECORDINGS_INDEX} (microphone_id=? AND started_at<?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)


@pytest.mark.unit
class TestGrowthRead:
    """``GET /storage`` measures the growth on the last day's recordings only."""

    async def test_growth_reads_the_last_day_only(self, planner: Planner) -> None:
        """A range of start times, not a walk of every recording."""
        since = datetime(2026, 12, 5, 12, tzinfo=UTC)
        (plan,) = await planner.plans(
            lambda session: storage.written_per_microphone(session, since)
        )
        (read,) = [step for step in plan.splitlines() if "recordings" in step]
        assert read.startswith("SEARCH recordings")
        assert "started_at>?" in read
        assert scans_no_big_table(plan)  # the one sort groups the microphones, a handful


@pytest.mark.unit
class TestEnvironmentReads:
    """``GET /environment/*`` seeks the wx1 indexes and never scans observations or fetches."""

    async def test_sources_with_last_fetched_uses_covering_fetch_index(
        self, planner: Planner
    ) -> None:
        """``last_fetched_at`` per source seeks ``ix_environment_fetches_source_fetched_at``."""
        (plan,) = await planner.plans(environment.sources_with_last_fetched)
        assert (
            "SEARCH environment_fetches USING COVERING INDEX "
            "ix_environment_fetches_source_fetched_at (source_id=?)"
        ) in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_filtered_sources_with_last_fetched_seeks_primary_key(
        self, planner: Planner
    ) -> None:
        """Filtering sources by ID seeks the source PK and the covering fetch index."""
        (plan,) = await planner.plans(
            lambda session: environment.sources_with_last_fetched(session, MICROPHONES)
        )
        assert "SEARCH environment_sources USING INDEX" in plan
        assert "ix_environment_fetches_source_fetched_at (source_id=?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_latest_observations_by_series_seeks_observations_pk(
        self, planner: Planner
    ) -> None:
        """``GET /environment/current`` joins each series to its newest row via the PK B-tree."""
        (plan,) = await planner.plans(environment.latest_observations_by_series)
        assert (
            "SEARCH environment_observations USING PRIMARY KEY (series_id=? AND observed_at=?)"
            in plan
        )
        assert "SEARCH environment_observations_1 USING PRIMARY KEY (series_id=?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_matching_series_uses_quantity_and_source_indexes(self, planner: Planner) -> None:
        """Series filters seek ``ix_environment_series_quantity`` and the source unique index."""
        (by_qty,) = await planner.plans(
            lambda session: environment.matching_series(
                session, quantities=("air_temperature", "wind_speed")
            )
        )
        assert (
            "SEARCH environment_series USING INDEX ix_environment_series_quantity (quantity=?)"
            in by_qty
        )
        assert sorts_nothing(by_qty)

        (by_src,) = await planner.plans(
            lambda session: environment.matching_series(session, source_ids=MICROPHONES)
        )
        assert "SEARCH environment_series USING INDEX" in by_src
        assert "(source_id=?)" in by_src
        assert sorts_nothing(by_src)

        (by_both,) = await planner.plans(
            lambda session: environment.matching_series(
                session, quantities=("air_temperature",), source_ids=MICROPHONES
            )
        )
        assert (
            "SEARCH environment_series USING INDEX ix_environment_series_quantity "
            "(quantity=? AND source_id=?)"
        ) in by_both
        assert sorts_nothing(by_both)

    @pytest.mark.parametrize("aggregation", ["instant", "mean"])
    async def test_series_observations_range_uses_primary_key_without_sort(
        self, planner: Planner, aggregation: str
    ) -> None:
        """A time range on one series walks ``PRIMARY KEY (series_id, observed_at)`` in order."""
        day_us = 24 * 3600 * 1_000_000
        stmt = environment.series_observations_statement(
            MICROPHONES[0], aggregation, NOW_US - day_us, NOW_US
        )
        (plan,) = await planner.plans(lambda session: session.execute(stmt))
        assert (
            "SEARCH environment_observations USING PRIMARY KEY "
            "(series_id=? AND observed_at>? AND observed_at<?)"
        ) in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)

    async def test_source_last_observed_uses_series_index_and_observations_pk(
        self, planner: Planner
    ) -> None:
        """``last_observed_at`` for referenced sources seeks each series' rightmost PK leaf."""
        (plan,) = await planner.plans(
            lambda session: environment.source_last_observed(session, MICROPHONES)
        )
        assert "SEARCH environment_series USING INDEX" in plan
        assert "SEARCH environment_observations USING PRIMARY KEY (series_id=?)" in plan
        assert scans_no_big_table(plan)
        assert sorts_nothing(plan)


@pytest.mark.unit
class TestSpeciesReads:
    """``GET /species`` keeps its time-range and species-id indexes when ``analyzer=`` is set."""

    @pytest.mark.parametrize("analyzer", ["birdnet", "bats"])
    async def test_window_stats_with_analyzer_seeks_started_at(
        self, planner: Planner, analyzer: str
    ) -> None:
        """A time-bounded ``window_stats`` with ``analyzer=`` seeks ``ix_detections_started_at``."""
        start = datetime(2026, 12, 5, 12, tzinfo=UTC)
        stmt = select(species.window_stats(start, NOW, None, [analyzer]))
        (plan,) = await planner.plans(lambda session: session.execute(stmt))
        assert "SEARCH detections USING INDEX ix_detections_started_at" in plan
        assert "ix_detections_analyzer" not in plan

    @pytest.mark.parametrize(
        "species_ids",
        [["turdus-merula"], ["turdus-merula", "vespertilio-murinus"]],
    )
    async def test_first_ever_with_analyzer_seeks_species_id(
        self, planner: Planner, species_ids: list[str]
    ) -> None:
        """``first_ever`` for the page's species seeks ``ix_detections_species_id``."""
        stmt = species.first_ever(species_ids, None, ["birdnet"])
        (plan,) = await planner.plans(lambda session: session.execute(stmt))
        assert "SEARCH detections USING INDEX ix_detections_species_id" in plan
        assert "ix_detections_analyzer" not in plan

    async def test_list_species_undetected_with_analyzer_never_walks_analyzer_index(
        self, planner: Planner
    ) -> None:
        """``detected=false&analyzer=`` keeps the time-range and species-id indexes."""
        start = datetime(2026, 12, 5, 12, tzinfo=UTC)
        plans = await planner.plans(
            lambda session: species.list_species(
                session,
                detected=False,
                analyzer=["birdnet"],
                from_=start,
                to=NOW,
            )
        )
        assert plans
        combined = "\n".join(plans)
        assert "SEARCH detections USING INDEX ix_detections_started_at" in combined
        assert "SEARCH detections USING INDEX ix_detections_species_id" in combined
        assert "ix_detections_analyzer" not in combined
