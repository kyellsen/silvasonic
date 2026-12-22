"""Unit tests for migration journal writes, backup pruning, and set-aside pruning (ADR-0056 P1).

Covers R2 (durable intent before commit, then applied), R3 (journal-ordered backup
pruning with superseded-intent correction and entry-before-file crash safety),
and R4 (set-aside pruning entry point with highest-existing-restore correction),
including fault hooks at every write point.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from silvasonic.core.database import migrate as step
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate
from silvasonic.core.schemas.migration_journal import MigrationJournal
from silvasonic.test_utils.schema import (
    FAILING,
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


class _InjectedCrashError(RuntimeError):
    """Simulated power cut / SIGKILL raised by a fault hook."""


def _make_station_db(path: Path) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL").fetchall()
        migrate(conn)
    finally:
        conn.close()


def _read_journal_raw(db_path: Path) -> dict[str, Any]:
    jp = step.journal_path(db_path)
    data: dict[str, Any] = json.loads(jp.read_text(encoding="utf-8"))
    assert list(_SCHEMA_VALIDATOR.iter_errors(data)) == []
    MigrationJournal.model_validate(data)
    return data


def _completed_backups(db_path: Path) -> list[Path]:
    return sorted(
        p
        for p in db_path.parent.glob(f"{db_path.name}.pre-migration-*")
        if not p.name.endswith(".partial")
    )


def _set_aside_files(db_path: Path) -> list[Path]:
    return sorted(
        p
        for p in db_path.parent.glob(f"{db_path.name}.rollback-*")
        if not p.name.endswith(("-wal", "-shm"))
    )


def _extra_sql(n: int) -> list[str]:
    return [
        f"CREATE TABLE p1_extra_{i} (id INTEGER PRIMARY KEY) STRICT;\n" for i in range(1, n + 1)
    ]


@pytest.mark.unit
class TestR2IntentBeforeCommit:
    """R2: durable intent entry before commit, applied after commit, nothing on no-op."""

    def test_nothing_pending_and_new_db_write_no_journal(self, tmp_path: Path) -> None:
        db_path = tmp_path / "silvasonic.db"
        assert step.main(["--database", str(db_path)]) == step.EXIT_OK
        assert not step.journal_path(db_path).exists()

        # Second run with nothing pending still writes no journal.
        assert step.main(["--database", str(db_path)]) == step.EXIT_OK
        assert not step.journal_path(db_path).exists()

    def test_intent_is_durable_before_commit_then_marked_applied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.14.0+11111111")

        observed_before_commit: dict[str, Any] = {}

        def hook(stage: str) -> None:
            if stage == "journal.intent.after_write":
                # Journal must already hold durable intent while DB is still at V!
                doc = _read_journal_raw(db_path)
                observed_before_commit["journal"] = doc
                observed_before_commit["db_version"] = schema_version(db_path)

        res = step.run(
            db_path,
            available=next_release(REBUILD_MODULES),
            fault_hook=hook,
        )
        assert res.before == V
        assert res.after == V + 1
        assert res.backup is not None

        assert observed_before_commit["db_version"] == V
        [intent_entry] = observed_before_commit["journal"]["entries"]
        assert intent_entry["seq"] == 1
        assert intent_entry["kind"] == "migration"
        assert intent_entry["state"] == "intent"
        assert intent_entry["from_version"] == V
        assert intent_entry["to_version"] == V + 1
        assert intent_entry["backup"] == res.backup.name
        assert intent_entry["release"] == "0.14.0+11111111"
        assert intent_entry["hold"] is False

        final_doc = _read_journal_raw(db_path)
        [applied_entry] = final_doc["entries"]
        assert applied_entry["seq"] == 1
        assert applied_entry["state"] == "applied"
        assert applied_entry["applied_at"] is not None

    def test_unwritable_or_corrupt_journal_fails_migration_before_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        # Case 1: journal directory is corrupt JSON -> refuses before commit.
        step.journal_path(db_path).write_text("{not valid json", encoding="utf-8")
        assert (
            step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
            == step.EXIT_FAILED
        )
        assert schema_version(db_path) == V

        # Case 2: unsupported future contract_version -> refuses before commit.
        step.journal_path(db_path).write_text(
            json.dumps({"contract_version": 2, "entries": []}), encoding="utf-8"
        )
        assert (
            step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
            == step.EXIT_FAILED
        )
        assert schema_version(db_path) == V

        # Case 3: os.replace fails on journal write -> fails before commit.
        step.journal_path(db_path).unlink()
        real_replace = os.replace

        def fail_journal_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            if Path(dst).name == step.JOURNAL_FILENAME:
                raise OSError("disk read-only")
            real_replace(src, dst)

        monkeypatch.setattr(step.os, "replace", fail_journal_replace)
        assert (
            step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
            == step.EXIT_FAILED
        )
        assert schema_version(db_path) == V

    @pytest.mark.parametrize(
        "crash_stage",
        [
            "backup.after_write",
            "journal.intent.before_replace",
            "journal.intent.after_write",
            "migrate.after_commit",
            "journal.applied.before_replace",
            "journal.applied.after_write",
        ],
    )
    def test_fault_hook_at_every_r2_write_then_rerun_converges(
        self, tmp_path: Path, crash_stage: str
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        release = next_release(REBUILD_MODULES)

        def crash(stage: str) -> None:
            if stage == crash_stage:
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError, match=crash_stage):
            step.run(db_path, available=release, fault_hook=crash)

        if crash_stage in ("backup.after_write", "journal.intent.before_replace"):
            # Transaction did not commit; journal has no entry yet.
            assert schema_version(db_path) == V
            assert not step.journal_path(db_path).exists()
        elif crash_stage == "journal.intent.after_write":
            # Intent is durable; transaction did not commit.
            assert schema_version(db_path) == V
            doc = _read_journal_raw(db_path)
            assert [e["state"] for e in doc["entries"]] == ["intent"]
        elif crash_stage in ("migrate.after_commit", "journal.applied.before_replace"):
            # Transaction committed; durable intent names the backup at to_version == V+1.
            assert schema_version(db_path) == V + 1
            doc = _read_journal_raw(db_path)
            assert len(doc["entries"]) == 1
            assert doc["entries"][0]["state"] == "intent"
            assert doc["entries"][0]["to_version"] == V + 1
            assert (tmp_path / doc["entries"][0]["backup"]).is_file()
        else:
            # Already applied.
            assert schema_version(db_path) == V + 1
            doc = _read_journal_raw(db_path)
            assert [e["state"] for e in doc["entries"]] == ["applied"]

        # No stale journal temp files remain after the crash.
        assert not list(tmp_path.glob(f".{step.JOURNAL_FILENAME}.tmp.*"))

        # Re-run always converges cleanly to V+1 with a valid journal and backup.
        rerun = step.run(db_path, available=release)
        assert rerun.after == V + 1
        assert schema_version(db_path) == V + 1
        final_doc = _read_journal_raw(db_path)
        assert len(final_doc["entries"]) == 1
        assert final_doc["entries"][0]["to_version"] == V + 1
        assert (tmp_path / final_doc["entries"][0]["backup"]).is_file()


@pytest.mark.unit
class TestR3BackupPruning:
    """R3: journal-ordered backup pruning, superseded-intent rule, and crash safety."""

    def test_keeps_three_highest_seq_even_when_clock_runs_backwards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        # Wall clock runs BACKWARDS on each successive migration.
        stamps = iter(
            [
                datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC),
            ]
        )
        current = next(stamps)

        class _Clock:
            @staticmethod
            def now(_tz: Any = None) -> datetime:
                return current

        monkeypatch.setattr(step, "datetime", _Clock)
        sqls = _extra_sql(4)
        backups: list[Path] = []
        for idx in range(4):
            if idx > 0:
                current = next(stamps)
            res = step.run(db_path, available=next_release(*sqls[: idx + 1]))
            assert res.backup is not None
            backups.append(res.backup)

        doc = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc["entries"]] == [2, 3, 4]
        assert not backups[0].exists()
        assert all(b.exists() for b in backups[1:])
        assert _completed_backups(db_path) == sorted(backups[1:])

    def test_superseded_uncommitted_intents_do_not_count_toward_three_kept(
        self, tmp_path: Path
    ) -> None:
        """ADR-0056 review Finding 2 / Brief R3 correction."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        s1, s2 = _extra_sql(2)

        # Committed migration #1: V -> V+1
        res1 = step.run(db_path, available=next_release(s1))
        assert res1.backup is not None

        # Two failing upgrade attempts to V+2 leave uncommitted intent entries #2 and #3.
        for _ in range(2):
            assert (
                step.main(["--database", str(db_path)], available=next_release(s1, FAILING))
                == step.EXIT_FAILED
            )
        doc_mid = _read_journal_raw(db_path)
        assert [(e["seq"], e["state"]) for e in doc_mid["entries"]] == [
            (1, "applied"),
            (2, "intent"),
            (3, "intent"),
        ]
        failed_backups = [
            tmp_path / doc_mid["entries"][1]["backup"],
            tmp_path / doc_mid["entries"][2]["backup"],
        ]
        assert all(b.is_file() for b in failed_backups)

        # Fixed release #4 commits V+1 -> V+2.
        res4 = step.run(db_path, available=next_release(s1, s2))
        assert res4.backup is not None

        doc_after = _read_journal_raw(db_path)
        # Superseded intents #2 and #3 are gone; committed #1 and #4 are both kept!
        assert [(e["seq"], e["state"]) for e in doc_after["entries"]] == [
            (1, "applied"),
            (4, "applied"),
        ]
        assert res1.backup.is_file()
        assert res4.backup.is_file()
        assert all(not b.exists() for b in failed_backups)

    def test_committed_intent_without_applied_mark_is_not_pruned_as_superseded(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        s1, s2 = _extra_sql(2)

        # Crash right after commit of #1 (DB is at V+1, journal has seq=1 state='intent').
        def crash_after_commit(stage: str) -> None:
            if stage == "migrate.after_commit":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            step.run(db_path, available=next_release(s1), fault_hook=crash_after_commit)
        assert schema_version(db_path) == V + 1

        # Next migration #2 moves V+1 -> V+2 and commits.
        step.run(db_path, available=next_release(s1, s2))
        doc = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc["entries"]] == [1, 2]
        assert all((tmp_path / e["backup"]).is_file() for e in doc["entries"])

    def test_kill_between_journal_removal_and_backup_unlink_never_leaves_entry_without_file(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        sqls = _extra_sql(5)

        backups: list[Path] = []
        for idx in range(3):
            res = step.run(db_path, available=next_release(*sqls[: idx + 1]))
            assert res.backup is not None
            backups.append(res.backup)

        def crash_between(stage: str) -> None:
            if stage == "prune.after_journal_write":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            step.run(db_path, available=next_release(*sqls[:4]), fault_hook=crash_between)

        # Entry #1 is ALREADY removed from the journal, while backups[0] still sits on disk.
        doc = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc["entries"]] == [2, 3, 4]
        assert all((tmp_path / e["backup"]).is_file() for e in doc["entries"])
        assert backups[0].is_file()

        # Next migration treats the leftover unnamed file as older than every entry and unlinks it.
        step.run(db_path, available=next_release(*sqls[:5]))
        doc2 = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc2["entries"]] == [3, 4, 5]
        assert not backups[0].exists()
        assert not backups[1].exists()

    def test_unnamed_pre_journal_backups_count_as_older_than_journal_entries(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        old1 = tmp_path / "silvasonic.db.pre-migration-20261201T000000Z"
        old2 = tmp_path / "silvasonic.db.pre-migration-20261202T000000Z"
        old3 = tmp_path / "silvasonic.db.pre-migration-20261203T000000Z"
        for f in (old1, old2, old3):
            f.write_bytes(b"pre-journal-backup")

        res = step.run(db_path, available=next_release(REBUILD_MODULES))
        assert res.backup is not None
        # 1 journal entry + 2 newest unnamed = 3 kept; oldest unnamed (old1) removed.
        assert res.backup.is_file()
        assert old3.is_file()
        assert old2.is_file()
        assert not old1.exists()

    def test_prune_failure_is_reported_and_does_not_fail_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        sqls = _extra_sql(4)
        for idx in range(3):
            step.run(db_path, available=next_release(*sqls[: idx + 1]))

        real_unlink = Path.unlink

        def fail_unlink(self: Path, missing_ok: bool = False) -> None:
            if ".pre-migration-" in self.name and not self.name.endswith(".partial"):
                raise OSError("permission denied")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fail_unlink)
        capsys.readouterr()
        code = step.main(["--database", str(db_path)], available=next_release(*sqls[:4]))
        assert code == step.EXIT_OK
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert any(e["event"] == "migrate.prune_failed" for e in events)
        assert any(e["event"] == "migrate.migrated" for e in events)


@pytest.mark.unit
class TestR4SetAsidePruning:
    """R4: set-aside pruning entry point, highest-existing-restore rule, and unnamed fallback."""

    def test_keeps_highest_restore_entry_even_when_clock_ran_backwards(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        s1 = tmp_path / "silvasonic.db.rollback-20261224T120000Z"
        s2 = tmp_path / "silvasonic.db.rollback-20261220T080000Z"
        for base in (s1, s2):
            base.write_bytes(b"db")
            base.with_name(base.name + "-wal").write_bytes(b"wal")
            base.with_name(base.name + "-shm").write_bytes(b"shm")

        journal = {
            "contract_version": 1,
            "entries": [
                {
                    "seq": 2,
                    "kind": "restore",
                    "spends_seq": 1,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261224T110000Z",
                    "set_aside": s1.name,
                    "recorded_at": "2026-12-24T12:00:00Z",
                },
                {
                    "seq": 4,
                    "kind": "restore",
                    "spends_seq": 3,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261220T070000Z",
                    "set_aside": s2.name,
                    "recorded_at": "2026-12-20T08:00:00Z",
                },
            ],
        }
        step.journal_path(db_path).write_text(json.dumps(journal), encoding="utf-8")

        code = step.main(["--database", str(db_path), "--prune-set-aside"])
        assert code == step.EXIT_OK
        assert s2.is_file()
        assert s2.with_name(s2.name + "-wal").is_file()
        assert s2.with_name(s2.name + "-shm").is_file()
        assert not s1.exists()
        assert not s1.with_name(s1.name + "-wal").exists()
        assert not s1.with_name(s1.name + "-shm").exists()
        # Migration #1 was already pruned and s1 is gone, so restore #2 is dropped while #4 stays.
        doc = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc["entries"]] == [4]

    def test_highest_restore_missing_keeps_lower_existing_restore(self, tmp_path: Path) -> None:
        """ADR-0056 review Finding 1 / Brief R4 correction."""
        db_path = tmp_path / "silvasonic.db"
        s1 = tmp_path / "silvasonic.db.rollback-20261220T100000Z"
        s1.write_bytes(b"surviving")
        s2_missing = "silvasonic.db.rollback-20261221T100000Z"

        journal = {
            "contract_version": 1,
            "entries": [
                {
                    "seq": 2,
                    "kind": "restore",
                    "spends_seq": 1,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261220T090000Z",
                    "set_aside": s1.name,
                    "recorded_at": "2026-12-20T10:00:00Z",
                },
                {
                    "seq": 4,
                    "kind": "restore",
                    "spends_seq": 3,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261221T090000Z",
                    "set_aside": s2_missing,
                    "recorded_at": "2026-12-21T10:00:00Z",
                },
            ],
        }
        step.journal_path(db_path).write_text(json.dumps(journal), encoding="utf-8")

        result = step.prune_set_aside(db_path)
        assert result.kept == s1
        assert result.removed == ()
        assert s1.is_file()

    def test_no_existing_named_restore_keeps_newest_unnamed_by_stamp_and_counter(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        u1 = tmp_path / "silvasonic.db.rollback-20261220T100000Z"
        u2 = tmp_path / "silvasonic.db.rollback-20261221T100000Z"
        u3 = tmp_path / "silvasonic.db.rollback-20261221T100000Z-1"
        for f in (u1, u2, u3):
            f.write_bytes(b"unnamed")
            f.with_name(f.name + "-wal").write_bytes(b"wal")

        result = step.prune_set_aside(db_path)
        assert result.kept == u3
        assert _set_aside_files(db_path) == [u3]
        assert u3.with_name(u3.name + "-wal").is_file()
        assert not u1.exists()
        assert not u2.exists()
        assert not u1.with_name(u1.name + "-wal").exists()
        assert not u2.with_name(u2.name + "-wal").exists()
        # No journal existed -> none created.
        assert not step.journal_path(db_path).exists()

    def test_restore_entry_whose_spent_migration_still_exists_is_retained_after_file_removed(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        s1 = tmp_path / "silvasonic.db.rollback-20261220T100000Z"
        s2 = tmp_path / "silvasonic.db.rollback-20261221T100000Z"
        s1.write_bytes(b"s1")
        s2.write_bytes(b"s2")

        journal = {
            "contract_version": 1,
            "entries": [
                {
                    "seq": 1,
                    "kind": "migration",
                    "state": "applied",
                    "from_version": 7,
                    "to_version": 8,
                    "backup": "silvasonic.db.pre-migration-20261220T090000Z",
                    "recorded_at": "2026-12-20T09:00:00Z",
                },
                {
                    "seq": 2,
                    "kind": "restore",
                    "spends_seq": 1,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261220T090000Z",
                    "set_aside": s1.name,
                    "recorded_at": "2026-12-20T10:00:00Z",
                },
                {
                    "seq": 3,
                    "kind": "migration",
                    "state": "applied",
                    "from_version": 7,
                    "to_version": 8,
                    "backup": "silvasonic.db.pre-migration-20261221T090000Z",
                    "recorded_at": "2026-12-21T09:00:00Z",
                },
                {
                    "seq": 4,
                    "kind": "restore",
                    "spends_seq": 3,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261221T090000Z",
                    "set_aside": s2.name,
                    "recorded_at": "2026-12-21T10:00:00Z",
                },
            ],
        }
        step.journal_path(db_path).write_text(json.dumps(journal), encoding="utf-8")

        result = step.prune_set_aside(db_path)
        assert result.kept == s2
        assert not s1.exists()
        assert s2.is_file()
        # Migration #1 is still in the journal -> restore #2 stays so #1 stays spent!
        doc = _read_journal_raw(db_path)
        assert [e["seq"] for e in doc["entries"]] == [1, 2, 3, 4]

    def test_set_aside_prune_does_not_migrate_pending_database(self, tmp_path: Path) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        code = step.main(
            ["--database", str(db_path), "--prune-set-aside"],
            available=next_release(REBUILD_MODULES),
        )
        assert code == step.EXIT_OK
        assert schema_version(db_path) == V

    def test_set_aside_prune_failure_reports_and_exits_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        u1 = tmp_path / "silvasonic.db.rollback-20261220T100000Z"
        u2 = tmp_path / "silvasonic.db.rollback-20261221T100000Z"
        u1.write_bytes(b"u1")
        u2.write_bytes(b"u2")

        real_unlink = Path.unlink

        def fail_unlink(self: Path, missing_ok: bool = False) -> None:
            if ".rollback-" in self.name:
                raise OSError("disk read-only")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fail_unlink)
        capsys.readouterr()
        code = step.main(["--database", str(db_path), "--prune-set-aside"])
        assert code == step.EXIT_OK
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert any(e["event"] == "migrate.set_aside_prune_failed" for e in events)


_CONTRACT_EXAMPLES_DIR = _ROOT / "contracts" / "migration-journal" / "examples"
_VECTOR_CASES = [
    (p, p.name.startswith("valid_")) for p in sorted(_CONTRACT_EXAMPLES_DIR.glob("*.json"))
]


@pytest.mark.unit
class TestReview1MigrateFindings:
    """Tests reproducing review_1 findings L1, L2, L3, L4, L5, L7, and L8."""

    def test_l1_failed_applied_journal_write_after_commit_warns_and_exits_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review L1: once COMMIT succeeded, a failed applied write warns and exits 0."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        real_replace = os.replace
        journal_replaces = 0

        def fail_second_journal_replace(
            src: str | os.PathLike[str], dst: str | os.PathLike[str]
        ) -> None:
            nonlocal journal_replaces
            if Path(dst).name == step.JOURNAL_FILENAME:
                journal_replaces += 1
                if journal_replaces == 2:
                    raise OSError("disk full on applied write")
            real_replace(src, dst)

        monkeypatch.setattr(step.os, "replace", fail_second_journal_replace)
        capsys.readouterr()

        code = step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
        assert code == step.EXIT_OK
        assert schema_version(db_path) == V + 1
        doc = _read_journal_raw(db_path)
        assert len(doc["entries"]) == 1
        assert doc["entries"][0]["state"] == "intent"
        assert doc["entries"][0]["to_version"] == V + 1

        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert any(
            e["event"] == "migrate.journal_applied_failed" and e["level"] == "warning"
            for e in events
        ), events
        assert any(e["event"] == "migrate.migrated" for e in events), events

    @pytest.mark.parametrize(
        "crash_stage",
        [
            "journal.intent.before_replace",
            "journal.applied.before_replace",
        ],
    )
    def test_l2_real_kill_leaves_no_stale_journal_temp_files_after_rerun(
        self, tmp_path: Path, crash_stage: str
    ) -> None:
        """Review L2: real os._exit(137) cleans up .migration-journal.json.tmp.* on next write."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        s1, s2 = _extra_sql(2)

        script = (
            "import os\n"
            "from pathlib import Path\n"
            "from silvasonic.core.database import migrate as step\n"
            "from silvasonic.test_utils.schema import next_release\n"
            f"target = {crash_stage!r}\n"
            "def hook(stage: str) -> None:\n"
            "    if stage == target:\n"
            "        os._exit(137)\n"
            f"step.run(Path({str(db_path)!r}), available=next_release({s1!r}), fault_hook=hook)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 137, proc.stdout + proc.stderr
        assert list(tmp_path.glob(f".{step.JOURNAL_FILENAME}.tmp.*")), (
            "expected a leftover journal temp file immediately after os._exit(137)"
        )

        # Next migration (either retrying s1 or advancing to s2) must clean up the stale temp file.
        step.run(db_path, available=next_release(s1, s2))
        assert list(tmp_path.glob(f".{step.JOURNAL_FILENAME}.tmp.*")) == []

    def test_l3_prune_set_aside_never_unlinks_files_outside_rollback_pattern(
        self, tmp_path: Path
    ) -> None:
        """Review L3: a restore entry naming silvasonic.db must never unlink the live database."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        s2 = tmp_path / "silvasonic.db.rollback-20261221T100000Z"
        s2.write_bytes(b"real-rollback")

        journal = {
            "contract_version": 1,
            "entries": [
                {
                    "seq": 2,
                    "kind": "restore",
                    "spends_seq": 1,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261220T090000Z",
                    "set_aside": db_path.name,
                    "recorded_at": "2026-12-20T10:00:00Z",
                },
                {
                    "seq": 4,
                    "kind": "restore",
                    "spends_seq": 3,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261221T090000Z",
                    "set_aside": s2.name,
                    "recorded_at": "2026-12-21T10:00:00Z",
                },
            ],
        }
        step.journal_path(db_path).write_text(json.dumps(journal), encoding="utf-8")

        result = step.prune_set_aside(db_path)
        assert db_path.is_file(), "live database was unlinked by prune_set_aside!"
        assert s2.is_file()
        assert result.kept == s2
        assert db_path not in result.removed

    def test_l3_prune_backups_never_unlinks_files_outside_pre_migration_pattern(
        self, tmp_path: Path
    ) -> None:
        """Review L3 defense-in-depth: prune_backups never unlinks non-backup files."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        precious = tmp_path / "keep-me.txt"
        precious.write_text("do not delete", encoding="utf-8")

        step.write_journal_durable(
            db_path,
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 1,
                        "to_version": 2,
                        "backup": precious.name,
                        "recorded_at": "2026-12-19T10:00:00Z",
                        "applied_at": "2026-12-19T10:00:01Z",
                    }
                ],
            },
        )
        sqls = _extra_sql(3)
        for idx in range(3):
            step.run(db_path, available=next_release(*sqls[: idx + 1]))

        assert precious.is_file(), "non-backup file was unlinked by prune_backups!"

    def test_l4_uncommitted_intent_superseded_by_committed_unmarked_intent_is_pruned(
        self, tmp_path: Path
    ) -> None:
        """Review L4: #1 failed intent, #2 committed-but-unmarked intent, #3 applied -> #1 gone."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        s1, s2 = _extra_sql(2)

        # #1: fails before commit -> uncommitted intent (V -> V+1).
        assert (
            step.main(["--database", str(db_path)], available=next_release(FAILING))
            == step.EXIT_FAILED
        )
        doc1 = _read_journal_raw(db_path)
        assert [(e["seq"], e["state"]) for e in doc1["entries"]] == [(1, "intent")]
        failed_backup = tmp_path / doc1["entries"][0]["backup"]
        assert failed_backup.is_file()

        # #2: commits V -> V+1 and dies before marking applied -> committed intent.
        def crash_after_commit(stage: str) -> None:
            if stage == "migrate.after_commit":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            step.run(db_path, available=next_release(s1), fault_hook=crash_after_commit)
        assert schema_version(db_path) == V + 1
        doc2 = _read_journal_raw(db_path)
        assert [(e["seq"], e["state"]) for e in doc2["entries"]] == [
            (1, "intent"),
            (2, "intent"),
        ]
        committed_intent_backup = tmp_path / doc2["entries"][1]["backup"]

        # #3: migrates V+1 -> V+2 and commits (applied).
        res3 = step.run(db_path, available=next_release(s1, s2))
        assert res3.backup is not None

        # #1 never committed and must be pruned; #2 (committed) and #3 (applied) stay.
        doc3 = _read_journal_raw(db_path)
        assert [(e["seq"], e["state"]) for e in doc3["entries"]] == [
            (2, "intent"),
            (3, "applied"),
        ]
        assert not failed_backup.exists()
        assert committed_intent_backup.is_file()
        assert res3.backup.is_file()

    def test_l5_journal_writes_fsync_temp_before_replace_and_dir_after(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review L5: every journal write fsyncs temp file before os.replace and dir after."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        sqls = _extra_sql(4)
        for idx in range(3):
            step.run(db_path, available=next_release(*sqls[: idx + 1]))

        events: list[tuple[str, str]] = []
        real_fsync = os.fsync
        real_replace = os.replace

        def _fd_target(fd: int) -> str:
            try:
                return os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                return f"fd:{fd}"

        def tracked_fsync(fd: int) -> None:
            events.append(("fsync", _fd_target(fd)))
            real_fsync(fd)

        def tracked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            events.append(("replace", f"{src}->{dst}"))
            real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", tracked_fsync)
        monkeypatch.setattr(os, "replace", tracked_replace)

        # 4th migration writes intent, applied, AND prune journal update (3 journal replaces).
        step.run(db_path, available=next_release(*sqls[:4]))

        j_replaces = [
            i
            for i, (op, detail) in enumerate(events)
            if op == "replace" and detail.endswith(f"->{step.journal_path(db_path)}")
        ]
        assert len(j_replaces) == 3, f"expected 3 journal replaces (intent/applied/prune): {events}"
        for idx in j_replaces:
            prev_events = events[:idx]
            next_events = events[idx + 1 :]
            assert any(
                op == "fsync" and f".{step.JOURNAL_FILENAME}.tmp." in detail
                for op, detail in prev_events
            ), f"missing temp file fsync before journal replace at {idx}: {events}"
            assert any(op == "fsync" and detail == str(tmp_path) for op, detail in next_events), (
                f"missing directory fsync after journal replace at {idx}: {events}"
            )

    def test_l7_backup_pruning_logs_removed_paths(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review L7: when backup pruning deletes files, a log line names every removed file."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        old1 = tmp_path / "silvasonic.db.pre-migration-20260101T000000Z"
        old2 = tmp_path / "silvasonic.db.pre-migration-20260102T000000Z"
        old3 = tmp_path / "silvasonic.db.pre-migration-20260103T000000Z"
        old4 = tmp_path / "silvasonic.db.pre-migration-20260104T000000Z"
        for bp in (old1, old2, old3, old4):
            bp.write_bytes(b"old-backup")

        capsys.readouterr()
        code = step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
        assert code == step.EXIT_OK
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

        pruned_events = [e for e in events if e["event"] == "migrate.backups_pruned"]
        assert len(pruned_events) == 1, events
        assert sorted(pruned_events[0]["removed"]) == sorted([str(old1), str(old2)])

        migrated_events = [e for e in events if e["event"] == "migrate.migrated"]
        assert len(migrated_events) == 1
        assert sorted(migrated_events[0]["pruned_backups"]) == sorted([str(old1), str(old2)])

    @pytest.mark.parametrize(
        ("vector_path", "expected_valid"),
        _VECTOR_CASES,
        ids=lambda item: item.name if isinstance(item, Path) else str(item),
    )
    def test_l8_stdlib_validator_matches_all_contract_vectors(
        self, vector_path: Path, expected_valid: bool
    ) -> None:
        """Review L8: runtime stdlib validator agrees with every contract example vector."""
        payload = json.loads(vector_path.read_text(encoding="utf-8"))
        if expected_valid:
            validated = step._validate_journal_doc(payload, source=vector_path)
            assert validated["contract_version"] == 1
        else:
            with pytest.raises(step.JournalError):
                step._validate_journal_doc(payload, source=vector_path)

    def test_l8_bare_filename_rejects_trailing_newline(self) -> None:
        """Review L8: trailing newline must be rejected identically to Pydantic/Rust."""
        assert step.is_bare_filename("abc\n") is False
        with pytest.raises(step.JournalError):
            step._validate_journal_doc(
                {
                    "contract_version": 1,
                    "entries": [
                        {
                            "seq": 1,
                            "kind": "migration",
                            "state": "applied",
                            "from_version": 7,
                            "to_version": 8,
                            "backup": "silvasonic.db.pre-migration-20261221T100000Z\n",
                            "recorded_at": "2026-12-21T10:00:00Z",
                        }
                    ],
                },
                source=Path("migration-journal.json"),
            )


@pytest.mark.unit
class TestReview2MigrateFindings:
    """Reproducers for review round 2 findings on migrate.py."""

    @pytest.mark.parametrize(
        "journal_payload",
        [
            "{not valid json",
            json.dumps({"contract_version": 2, "entries": []}),
        ],
        ids=["corrupt_json", "unsupported_contract_version"],
    )
    def test_r2_l3_unreadable_journal_writes_no_orphan_backup(
        self, tmp_path: Path, journal_payload: str
    ) -> None:
        """Review 2 L3: validate journal before writing VACUUM INTO backup."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)
        step.journal_path(db_path).write_text(journal_payload, encoding="utf-8")

        for _ in range(2):
            code = step.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
            assert code == step.EXIT_FAILED

        assert schema_version(db_path) == V
        assert _completed_backups(db_path) == []
        assert [p for p in tmp_path.iterdir() if ".pre-migration-" in p.name] == []


@pytest.mark.unit
class TestReview3MigrateFindings:
    """Reproducers for abp1 review round 3 findings (L2, L3, L7)."""

    def test_r3_l2_prune_set_aside_protects_pending_restore_marker_target(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L2: set-aside pruning never deletes a pending marker's set-aside."""
        from silvasonic.core.database import recover as rec

        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        # Cycle 1: migrate V -> V+1, insert first-epoch row, complete restore #1.
        step.run(db_path, available=next_release(REBUILD_MODULES))
        conn1 = connect(db_path)
        try:
            conn1.execute(
                "INSERT INTO modules (id, enabled, updated_at) VALUES ('first-epoch', 1, 1)"
            )
        finally:
            conn1.close()
        res1 = rec.run(db_path)
        assert res1.action == "restored" and res1.set_aside is not None
        sa1 = res1.set_aside

        # Cycle 2: migrate V -> V+1 again, insert second-epoch row, kill after os.replace.
        step.run(db_path, available=next_release(REBUILD_MODULES))
        conn2 = connect(db_path)
        try:
            conn2.execute(
                "INSERT INTO modules (id, enabled, updated_at) VALUES ('second-epoch', 1, 2)"
            )
        finally:
            conn2.close()

        def _kill_after_replace(stage: str) -> None:
            if stage == "recover.after_replace_db":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            rec.run(db_path, fault_hook=_kill_after_replace)

        pending = rec._read_pending_restore(db_path)
        assert pending is not None
        sa2 = tmp_path / str(pending["set_aside"])
        assert sa2.is_file() and sa2 != sa1

        # Prune set-aside before finalization runs: sa2 (named by pending marker) MUST survive!
        prune_res = step.prune_set_aside(db_path)
        assert sa2.is_file(), f"pending set-aside {sa2.name} was deleted: {prune_res}"
        assert prune_res.kept == sa2
        check_conn = connect(sa2)
        try:
            ids = {str(r[0]) for r in check_conn.execute("SELECT id FROM modules").fetchall()}
        finally:
            check_conn.close()
        assert "second-epoch" in ids

    @pytest.mark.parametrize(
        ("timestamp", "expected_valid"),
        [
            ("2026-12-21T00:00:00Z", True),
            ("2026-12-21t00:00:00z", True),
            ("2026-12-21T00:00:00.123456Z", True),
            ("2026-12-21T00:00:00+00:00", True),
            ("2026-12-21T00:00:00-05:30", True),
            ("2026-12-21T00:00:00.5+02:00", True),
            ("2026-12-21T00:00:00+0100", False),
            ("2026-12-21T00:00Z", False),
            ("2026-12-21 00:00:00Z", False),
            ("2026-12-21T00:00:00", False),
            ("2026-12-21", False),
            ("2026-12-21T00:00:00Z\n", False),
            ("2026-13-21T00:00:00Z", False),
            ("2026-12-21T25:00:00Z", False),
            ("2026-12-21T00:00:00+25:00", False),
            ("2026-12-21T00:00:60Z", False),
            ("", False),
            (1766275200, False),
        ],
    )
    def test_r3_l3_stdlib_validator_and_pydantic_model_agree_on_all_timestamp_forms(
        self, timestamp: object, expected_valid: bool
    ) -> None:
        """Review 3 L3: stdlib validator and Pydantic model agree on every timestamp form."""
        from pydantic import ValidationError
        from silvasonic.core.schemas.migration_journal import MigrationJournal

        doc: dict[str, Any] = {
            "contract_version": 1,
            "entries": [
                {
                    "seq": 1,
                    "kind": "migration",
                    "state": "applied",
                    "from_version": 7,
                    "to_version": 8,
                    "backup": "silvasonic.db.pre-migration-20261221T000000Z",
                    "recorded_at": timestamp,
                }
            ],
        }

        stdlib_ok = True
        try:
            step._validate_journal_doc(doc, source=Path("migration-journal.json"))
        except step.JournalError:
            stdlib_ok = False

        model_ok = True
        try:
            MigrationJournal.model_validate(doc)
        except ValidationError:
            model_ok = False

        assert stdlib_ok is expected_valid, f"stdlib mismatch for {timestamp!r}"
        assert model_ok is expected_valid, f"pydantic mismatch for {timestamp!r}"
        assert stdlib_ok is model_ok, f"validators disagreed on {timestamp!r}"

    @pytest.mark.parametrize("kill_stage", ["prune.before_journal_write", "prune.after_unlink"])
    def test_r3_l7_backup_prune_kills_at_unused_hook_stages_converge(
        self, tmp_path: Path, kill_stage: str
    ) -> None:
        """Review 3 L7: kills at prune.before_journal_write and prune.after_unlink converge."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        entries: list[dict[str, Any]] = []
        for idx in range(1, 6):
            bp = tmp_path / f"silvasonic.db.pre-migration-2026120{idx}T000000Z"
            bp.write_bytes(f"backup-{idx}".encode())
            entries.append(
                {
                    "seq": idx,
                    "kind": "migration",
                    "state": "applied",
                    "from_version": V + idx - 1,
                    "to_version": V + idx,
                    "backup": bp.name,
                    "recorded_at": f"2026-12-0{idx}T00:00:00Z",
                    "applied_at": f"2026-12-0{idx}T00:00:01Z",
                    "hold": False,
                }
            )
        step.write_journal_durable(db_path, {"contract_version": 1, "entries": entries})

        def _kill(stage: str) -> None:
            if stage == kill_stage:
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            step.prune_backups(db_path, fault_hook=_kill)

        # Invariant even right after crash: never a journal entry whose backup file is missing.
        mid_doc = step.read_journal(db_path)
        for entry in mid_doc["entries"]:
            assert (tmp_path / entry["backup"]).is_file()

        # Re-run converges to [3, 4, 5] and exactly 3 backups.
        step.prune_backups(db_path)
        final_doc = step.read_journal(db_path)
        assert [e["seq"] for e in final_doc["entries"]] == [3, 4, 5]
        assert sorted(p.name for p in _completed_backups(db_path)) == [
            f"silvasonic.db.pre-migration-2026120{i}T000000Z" for i in (3, 4, 5)
        ]

    def test_r3_l7_set_aside_prune_kill_at_after_unlink_converges(self, tmp_path: Path) -> None:
        """Review 3 L7: kill at prune_set_aside.after_unlink converges cleanly on re-run."""
        db_path = tmp_path / "silvasonic.db"
        _make_station_db(db_path)

        sa1 = tmp_path / "silvasonic.db.rollback-20261201T000000Z"
        sa2 = tmp_path / "silvasonic.db.rollback-20261202T000000Z"
        sa1.write_bytes(b"sa1")
        sa2.write_bytes(b"sa2")
        # Restore seq=2 spent migration seq=1 (already pruned); restore seq=4 spent migration seq=3.
        step.write_journal_durable(
            db_path,
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 2,
                        "kind": "restore",
                        "spends_seq": 1,
                        "from_version": V + 1,
                        "to_version": V,
                        "backup": "silvasonic.db.pre-migration-20261201T000000Z",
                        "set_aside": sa1.name,
                        "recorded_at": "2026-12-01T00:00:05Z",
                    },
                    {
                        "seq": 4,
                        "kind": "restore",
                        "spends_seq": 3,
                        "from_version": V + 1,
                        "to_version": V,
                        "backup": "silvasonic.db.pre-migration-20261202T000000Z",
                        "set_aside": sa2.name,
                        "recorded_at": "2026-12-02T00:00:05Z",
                    },
                ],
            },
        )

        def _kill(stage: str) -> None:
            if stage == "prune_set_aside.after_unlink":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            step.prune_set_aside(db_path, fault_hook=_kill)

        # Older set-aside was unlinked before the kill; journal cleanup happens on re-run.
        assert not sa1.exists()
        assert sa2.is_file()

        res = step.prune_set_aside(db_path)
        assert res.kept == sa2
        assert res.removed == ()
        final_doc = step.read_journal(db_path)
        assert [e["seq"] for e in final_doc["entries"]] == [4]
