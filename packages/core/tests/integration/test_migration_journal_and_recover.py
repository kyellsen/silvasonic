"""Integration tests on real SQLite files for migration journal and recovery (ADR-0056 P1).

Covers all integration requirements of brief.md ("Tests that decide") and
ADR-0056 §6.1 row P1:
- migrate -> restore -> migrate again (with earlier clock) -> restores second
  backup and never the first
- hold or missing backup on the second migration refuses (never falls back to
  the first backup)
- more than three backups (with backward clock) keeps the three highest-numbered
- two restores, three later migrations pruning the spent entries, and a
  completed update (--prune-set-aside) leave one set-aside file even when the
  clock ran backwards, while spent entries stay spent
- WAL sidecars are set aside with the displaced database and never replayed over
  the restored backup
- full subprocess boot chain: recover -> migrate
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from silvasonic.core.database import migrate as mig
from silvasonic.core.database import recover as rec
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate
from silvasonic.core.schemas.migration_journal import MigrationJournal
from silvasonic.test_utils.schema import (
    REBUILD_MODULES,
    connect,
    next_release,
    schema_version,
)

V = SCHEMA_VERSION
_ROOT = Path(__file__).resolve().parents[4]
_JOURNAL_SCHEMA = json.loads(
    (_ROOT / "contracts" / "migration-journal" / "schema.json").read_text(encoding="utf-8")
)
_SCHEMA_VALIDATOR = Draft202012Validator(_JOURNAL_SCHEMA)


def _station_db(path: Path, marker: str = "initial") -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL").fetchall()
        migrate(conn)
        conn.execute(
            "INSERT INTO modules (id, enabled, updated_at) VALUES (?, 1, 100)",
            (marker,),
        )
    finally:
        conn.close()


def _module_ids(path: Path) -> set[str]:
    conn = connect(path)
    try:
        return {str(row[0]) for row in conn.execute("SELECT id FROM modules").fetchall()}
    finally:
        conn.close()


def _read_journal(db_path: Path) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(mig.journal_path(db_path).read_text(encoding="utf-8"))
    assert list(_SCHEMA_VALIDATOR.iter_errors(raw)) == []
    MigrationJournal.model_validate(raw)
    return raw


def _extra_sql(n: int) -> list[str]:
    return [f"CREATE TABLE p1_int_{i} (id INTEGER PRIMARY KEY) STRICT;\n" for i in range(1, n + 1)]


@pytest.mark.integration
class TestMigrationJournalAndRecoverIntegration:
    """End-to-end real SQLite scenarios for ADR-0056 P1."""

    def test_migrate_restore_migrate_again_restores_second_backup_even_with_earlier_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path, marker="week1")

        clock_time = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

        class _Clock:
            @staticmethod
            def now(_tz: Any = None) -> datetime:
                return clock_time

        monkeypatch.setattr(mig, "datetime", _Clock)
        monkeypatch.setattr(rec, "datetime", _Clock)

        rel_next = next_release(REBUILD_MODULES)

        # 1. First migration V -> V+1 (entry #1, timestamp 2026-12-24).
        res1 = mig.run(db_path, available=rel_next)
        assert res1.backup is not None
        assert schema_version(db_path) == V + 1

        # 2. Recover back to V (entry #2 spends #1).
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        assert schema_version(db_path) == V
        assert _module_ids(db_path) == {"week1"}

        # 3. Weeks of data arrive, clock runs BACKWARDS to 2026-12-20, second migration runs.
        conn = connect(db_path)
        try:
            conn.execute("INSERT INTO modules (id, enabled, updated_at) VALUES ('week2', 1, 200)")
        finally:
            conn.close()

        clock_time = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)
        res3 = mig.run(db_path, available=rel_next)
        assert res3.backup is not None
        assert res3.backup != res1.backup
        assert schema_version(db_path) == V + 1

        # 4. Recover again -> MUST restore second backup (week1 + week2) and NEVER first!
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        assert schema_version(db_path) == V
        assert _module_ids(db_path) == {"week1", "week2"}

        doc = _read_journal(db_path)
        assert [(e["seq"], e["kind"]) for e in doc["entries"]] == [
            (1, "migration"),
            (2, "restore"),
            (3, "migration"),
            (4, "restore"),
        ]
        assert doc["entries"][3]["spends_seq"] == 3
        assert doc["entries"][3]["backup"] == res3.backup.name

    @pytest.mark.parametrize("second_fault", ["hold", "missing_backup"])
    def test_hold_or_missing_backup_on_second_migration_refuses_never_restores_first(
        self, tmp_path: Path, second_fault: str
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path, marker="week1")
        rel_next = next_release(REBUILD_MODULES)

        res1 = mig.run(db_path, available=rel_next)
        assert res1.backup is not None
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK

        conn = connect(db_path)
        try:
            conn.execute("INSERT INTO modules (id, enabled, updated_at) VALUES ('week2', 1, 200)")
        finally:
            conn.close()

        res3 = mig.run(db_path, available=rel_next)
        assert res3.backup is not None

        if second_fault == "hold":
            doc = _read_journal(db_path)
            doc["entries"][2]["hold"] = True
            mig.write_journal_durable(db_path, doc)
            expected_code = rec.EXIT_CANDIDATE_HOLD
        else:
            res3.backup.unlink()
            expected_code = rec.EXIT_BACKUP_INVALID

        assert rec.main(["--database", str(db_path)]) == expected_code
        # Newer DB untouched; first backup (week1 only) was NEVER substituted.
        assert schema_version(db_path) == V + 1
        assert _module_ids(db_path) == {"week1", "week2"}
        assert res1.backup.is_file()

    def test_more_than_three_backups_with_backward_clock_and_recover(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path)

        times = [
            datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC),
        ]
        now_box = [times[0]]

        class _Clock:
            @staticmethod
            def now(_tz: Any = None) -> datetime:
                return now_box[0]

        monkeypatch.setattr(mig, "datetime", _Clock)
        sqls = _extra_sql(5)
        backups: list[Path] = []
        for idx in range(5):
            now_box[0] = times[idx]
            res = mig.run(db_path, available=next_release(*sqls[: idx + 1]))
            assert res.backup is not None
            backups.append(res.backup)

        doc = _read_journal(db_path)
        assert [e["seq"] for e in doc["entries"]] == [3, 4, 5]
        assert not backups[0].exists()
        assert not backups[1].exists()
        assert all(b.is_file() for b in backups[2:])

        # Recovering to V+4 uses backup #5 cleanly.
        assert rec.main(["--database", str(db_path)], available=next_release(*sqls[:4])) == 0
        assert schema_version(db_path) == V + 4

    def test_two_restores_three_later_migrations_and_set_aside_prune_backward_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path)

        now_box = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)]

        class _Clock:
            @staticmethod
            def now(_tz: Any = None) -> datetime:
                return now_box[0]

        monkeypatch.setattr(mig, "datetime", _Clock)
        monkeypatch.setattr(rec, "datetime", _Clock)

        sqls = _extra_sql(3)

        # Migration #1 (V -> V+1) + Restore #2 (S1 at later time 2026-12-25)
        mig.run(db_path, available=next_release(sqls[0]))
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK

        # Clock runs backwards to 2026-12-20; Migration #3 (V -> V+1) + Restore #4 (S2)
        now_box[0] = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)
        mig.run(db_path, available=next_release(sqls[0]))
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK

        doc_two = _read_journal(db_path)
        s1 = tmp_path / doc_two["entries"][1]["set_aside"]
        s2 = tmp_path / doc_two["entries"][3]["set_aside"]
        assert s1.is_file() and s2.is_file() and s1 != s2

        # Three later migrations (#5, #6, #7) prune migration entries #1 and #3.
        now_box[0] = datetime(2026, 12, 21, 8, 0, 0, tzinfo=UTC)
        mig.run(db_path, available=next_release(sqls[0]))
        now_box[0] = datetime(2026, 12, 22, 8, 0, 0, tzinfo=UTC)
        mig.run(db_path, available=next_release(sqls[0], sqls[1]))
        now_box[0] = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
        mig.run(db_path, available=next_release(sqls[0], sqls[1], sqls[2]))

        # Both restore entries stayed while their set-aside files existed.
        doc_after_migs = _read_journal(db_path)
        assert [e["seq"] for e in doc_after_migs["entries"]] == [2, 4, 5, 6, 7]

        # Completed update prunes set-aside databases: only S2 (seq 4) survives!
        assert mig.main(["--database", str(db_path), "--prune-set-aside"]) == mig.EXIT_OK
        assert s2.is_file()
        assert not s1.exists()
        doc_final = _read_journal(db_path)
        assert [e["seq"] for e in doc_final["entries"]] == [4, 5, 6, 7]

    def test_wal_sidecars_are_set_aside_and_not_replayed_over_restored_db(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path, marker="before")
        mig.run(db_path, available=next_release(REBUILD_MODULES))

        # Write a row while an idle reader keeps -wal/-shm files materialized on disk.
        reader = connect(db_path)
        try:
            reader.execute("SELECT count(*) FROM modules").fetchall()
            writer = connect(db_path)
            try:
                writer.execute(
                    "INSERT INTO modules (id, enabled, note, updated_at) "
                    "VALUES ('after_mig', 1, 'wal_row', 999)"
                )
            finally:
                writer.close()

            wal_file = db_path.with_name(db_path.name + "-wal")
            assert wal_file.is_file() and wal_file.stat().st_size > 0

            assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        finally:
            reader.close()

        assert schema_version(db_path) == V
        assert _module_ids(db_path) == {"before"}
        doc = _read_journal(db_path)
        set_aside = tmp_path / doc["entries"][-1]["set_aside"]
        assert set_aside.is_file()
        assert set_aside.with_name(set_aside.name + "-wal").is_file()
        assert not db_path.with_name(db_path.name + "-wal").exists()

    def test_cli_recover_then_migrate_boot_chain_on_real_sqlite(self, tmp_path: Path) -> None:
        db_path = tmp_path / "silvasonic.db"
        _station_db(db_path, marker="boot_ok")
        mig.run(db_path, available=next_release(REBUILD_MODULES))
        assert schema_version(db_path) == V + 1

        rec_proc = subprocess.run(
            [sys.executable, "-m", "silvasonic.core.database.recover", "--database", str(db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert rec_proc.returncode == rec.EXIT_OK, rec_proc.stdout + rec_proc.stderr
        assert schema_version(db_path) == V

        mig_proc = subprocess.run(
            [sys.executable, "-m", "silvasonic.core.database.migrate", "--database", str(db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert mig_proc.returncode == mig.EXIT_OK, mig_proc.stdout + mig_proc.stderr
        assert schema_version(db_path) == V
        assert _module_ids(db_path) == {"boot_ok"}
