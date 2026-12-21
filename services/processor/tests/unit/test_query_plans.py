"""EXPLAIN QUERY PLAN guards for Processor reads (R3).

Runs the real SQL statements executed by Indexer, Reconciliation, and Janitor
against the station schema at head (empty, without ANALYZE statistics, matching
a fresh station) and asserts every query uses an index with no full-table scan
of ``recordings``, ``detections``, or ``microphones``.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.schema import migrate
from silvasonic.processor import indexer, janitor, reconciliation
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.unit

Read = Callable[[AsyncSession], Awaitable[Any]]


@dataclass(frozen=True)
class Planner:
    """Records every SQL statement emitted against the empty schema and returns its plan."""

    path: Path

    async def plans(self, read: Read) -> list[tuple[str, str]]:
        """Return ``[(sql, plan), ...]`` for every statement *read* sends."""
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

        with closing(sqlite3.connect(self.path)) as connection:
            out: list[tuple[str, str]] = []
            for statement, parameters in sent:
                stripped = statement.lstrip().upper()
                if stripped.startswith(("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA")):
                    continue
                plan = "\n".join(
                    step[3]
                    for step in connection.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                )
                out.append((statement, plan))
            return out


@pytest.fixture
async def planner(tmp_path: Path) -> AsyncIterator[Planner]:
    """Station schema at head in a file, empty, without ANALYZE statistics."""
    path = tmp_path / "silvasonic.db"
    connection = sqlite3.connect(path, isolation_level=None)
    migrate(connection)
    connection.close()
    yield Planner(path)


def _assert_indexed(plans: list[tuple[str, str]]) -> None:
    assert plans, "expected at least one SQL statement"
    for sql, plan in plans:
        for table in ("recordings", "detections", "microphones"):
            # Full table scans appear as "SCAN <table>" without an index clause
            for line in plan.splitlines():
                if f"SCAN {table}" in line:
                    assert "USING INDEX" in line or "USING COVERING INDEX" in line, (
                        f"unindexed table scan on {table}:\nSQL: {sql}\nPLAN:\n{plan}"
                    )


class TestProcessorQueryPlans:
    """Every Processor query uses an index on the station schema."""

    async def test_indexer_existing_rows_uses_raw_path_index(self, planner: Planner) -> None:
        plans = await planner.plans(
            lambda session: indexer._existing_rows(
                session,
                [
                    "mic-01/data/raw/2026-11-01T00-00-00Z_10s_a1b2c3d4_00000000.flac",
                    "mic-01/data/raw/2026-11-01T00-00-10Z_10s_a1b2c3d4_00000001.flac",
                ],
            )
        )
        _assert_indexed(plans)
        assert any("ix_recordings_raw_path" in plan for _, plan in plans)

    async def test_reconciliation_audit_uses_pending_index(
        self, planner: Planner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """First page and keyset continuation page both use ix_recordings_analysis_pending."""
        rec_dir = tmp_path / "recordings"
        raw_dir = rec_dir / "mic-qp" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        (raw_dir / "a.flac").write_bytes(b"x")
        (raw_dir / "b.flac").write_bytes(b"y")

        with closing(sqlite3.connect(planner.path)) as con:
            mic_id = uuid.UUID("01930000-0000-7000-8000-000000000009").hex
            con.execute(
                """
                INSERT INTO microphones (
                    id, hardware_id, name, serial_number, model,
                    connection_state, enrollment_state, enabled, hardware, workspace_name
                ) VALUES (
                    ?, 'hw-rec', 'Rec Mic', 'SN-REC', 'Model',
                    'connected', 'enrolled', 1, '{}', 'mic-qp'
                )
                """,
                (mic_id,),
            )
            con.executemany(
                """
                INSERT INTO recordings (
                    id, started_at, microphone_id, raw_path, processed_path,
                    duration_s, sample_rate_hz, channels, raw_size_bytes,
                    processed_size_bytes, clock_synced, time_quality
                ) VALUES (?, ?, ?, ?, NULL, 10.0, 48000, 1, 16, 0, 1, 'synced')
                """,
                [
                    (
                        "01930000000070008000000000000010",
                        1700000000000000,
                        mic_id,
                        "mic-qp/data/raw/a.flac",
                    ),
                    (
                        "01930000000070008000000000000011",
                        1700000010000000,
                        mic_id,
                        "mic-qp/data/raw/b.flac",
                    ),
                ],
            )
            con.commit()

        monkeypatch.setattr(reconciliation, "_SCAN_BATCH", 1)
        plans = await planner.plans(lambda session: reconciliation.run_audit(session, rec_dir))
        _assert_indexed(plans)
        assert len(plans) >= 2, f"expected first and keyset pages, got {plans}"
        assert any("ix_recordings_analysis_pending" in plan for _, plan in plans), plans
        assert any(
            "SEARCH recordings USING INDEX ix_recordings_analysis_pending (started_at>?)" in plan
            for _, plan in plans
        ), plans

    async def test_janitor_find_deletable_uses_pending_index(self, planner: Planner) -> None:
        for mode in (
            janitor.RetentionMode.HOUSEKEEPING,
            janitor.RetentionMode.DEFENSIVE,
            janitor.RetentionMode.PANIC,
        ):
            plans_first = await planner.plans(
                lambda session, m=mode: janitor.find_deletable(
                    session, m, 100, cloud_sync_active=True, analyzers=["birdnet"]
                )
            )
            _assert_indexed(plans_first)
            assert any("ix_recordings_analysis_pending" in plan for _, plan in plans_first)

            plans_after = await planner.plans(
                lambda session, m=mode: janitor.find_deletable(
                    session,
                    m,
                    100,
                    cloud_sync_active=True,
                    analyzers=["birdnet"],
                    after=(1_700_000_000_000_000, uuid.UUID(int=1).hex),
                )
            )
            _assert_indexed(plans_after)
            assert any("ix_recordings_analysis_pending" in plan for _, plan in plans_after)

    async def test_indexer_clock_reanchor_queries_use_indexes(self, planner: Planner) -> None:
        """Both the unsynced-run lookup and overlap guard seek indexes on recordings."""
        with closing(sqlite3.connect(planner.path)) as con:
            mic_id = uuid.UUID("01930000-0000-7000-8000-000000000002").hex
            con.execute(
                """
                INSERT INTO microphones (
                    id, hardware_id, name, serial_number, model,
                    connection_state, enrollment_state, enabled, hardware, workspace_name
                ) VALUES (
                    ?, 'hw-qp', 'QP Mic', 'SN-QP', 'Model',
                    'connected', 'enrolled', 1, '{}', 'mic-qp'
                )
                """,
                (mic_id,),
            )
            con.execute(
                """
                INSERT INTO recordings (
                    id, started_at, microphone_id, raw_path, processed_path,
                    duration_s, sample_rate_hz, channels, raw_size_bytes,
                    processed_size_bytes, clock_synced, time_quality, run_id, sequence
                ) VALUES (
                    '01930000000070008000000000000001',
                    1700000000000000, ?, 'mic-qp/data/raw/a.flac', NULL,
                    10.0, 48000, 1, 16, 0, 0, 'unsynced', 'aaaa1111', 0
                )
                """,
                (mic_id,),
            )
            con.commit()

        state = indexer.IndexerState()
        reanchor = indexer._RunReanchor(
            workspace="mic-qp", run_id="aaaa1111", at_sequence=1, offset_s=100.0
        )
        state._enqueue_reanchor(reanchor)

        plans = await planner.plans(
            lambda session: indexer._apply_clock_reanchors(session, state, {})
        )
        _assert_indexed(plans)
        all_plans = "\n".join(plan for _, plan in plans)
        assert "ix_recordings_unsynced_run" in all_plans, all_plans
        assert "ix_recordings_microphone_id_started_at" in all_plans, all_plans

    async def test_janitor_journal_prune_lookup_uses_raw_path_index(
        self, planner: Planner, tmp_path: Path
    ) -> None:
        ws_dir = tmp_path / "recordings" / "mic-qp"
        jdir = ws_dir / "journal"
        jdir.mkdir(parents=True)
        jfile = jdir / "segments-2026-01-01.jsonl"
        jfile.write_text(
            '{"v":1,"segment":"2026-01-01T00-00-00Z_10s_a1b2c3d4_00000000",'
            '"run_id":"a1b2c3d4","sequence":0,"started_at":"2026-01-01T00:00:00Z",'
            '"clock_synced":true,"frames_lost_before":0,"files":{"raw":{'
            '"name":"2026-01-01T00-00-00Z_10s_a1b2c3d4_00000000.flac",'
            '"sample_rate_hz":48000,"channels":1,"frames":480000,"size_bytes":16,'
            '"sha256":"' + ("0" * 64) + '"}}}\n',
            encoding="utf-8",
        )
        plans = await planner.plans(
            lambda session: janitor.prune_closed_journals(
                session,
                tmp_path / "recordings",
                now=datetime(2026, 2, 1, tzinfo=UTC),
            )
        )
        _assert_indexed(plans)
        assert any("ix_recordings_raw_path" in plan for _, plan in plans)
