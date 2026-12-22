"""Unit tests for ``silvasonic.core.database.recover`` (ADR-0056 §2.4, P1 R5).

Covers every row and every refusal of the §2.4 decision table, distinct exit
codes and resolution log lines, non-destructive guarantees, startup import
hygiene, and fault-hook crashes at every write boundary of restore.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from silvasonic.core.database import migrate as mig
from silvasonic.core.database import recover as rec
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate
from silvasonic.core.schemas.migration_journal import MigrationJournal
from silvasonic.test_utils.schema import (
    INDEX_MODULES,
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
    """Simulated crash raised from a recover fault hook."""


def _make_db_at(path: Path, extra_sql: tuple[str, ...] = ()) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL").fetchall()
        migrate(conn, next_release(*extra_sql) if extra_sql else None)
    finally:
        conn.close()


def _migrate_to_v_plus_1(path: Path) -> mig.MigrationResult:
    _make_db_at(path)
    return mig.run(path, available=next_release(REBUILD_MODULES))


def _read_journal(db_path: Path) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(mig.journal_path(db_path).read_text(encoding="utf-8"))
    assert list(_SCHEMA_VALIDATOR.iter_errors(raw)) == []
    MigrationJournal.model_validate(raw)
    return raw


@pytest.mark.unit
class TestRecoverDecisionTable:
    """Every row of ADR-0056 §2.4 decision table."""

    def test_no_database_file_succeeds_and_creates_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_OK
        assert not db_path.exists()
        assert not mig.journal_path(db_path).exists()
        [line] = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert line["event"] == "recover.no_database"
        assert line["service"] == "database-recover"

    def test_v_equal_h_does_nothing_even_with_corrupt_journal_or_open_intent(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)

        # Corrupt journal is ignored when V <= H ("nothing, whatever the journal holds").
        mig.journal_path(db_path).write_text("{broken json", encoding="utf-8")
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        assert schema_version(db_path) == V

        # Open intent at V+1 is also left untouched when V <= H.
        mig.journal_path(db_path).write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "entries": [
                        {
                            "seq": 1,
                            "kind": "migration",
                            "state": "intent",
                            "from_version": V,
                            "to_version": V + 1,
                            "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                            "recorded_at": "2026-12-21T10:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        assert schema_version(db_path) == V

    def test_v_less_than_h_does_nothing_and_never_migrates(self, tmp_path: Path) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)
        code = rec.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
        assert code == rec.EXIT_OK
        assert schema_version(db_path) == V

    def test_v_greater_than_h_restores_applied_candidate_and_records_restore_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        recordings_dir = tmp_path / "recorder"
        recordings_dir.mkdir()
        recording = recordings_dir / "sample.flac"
        recording.write_bytes(b"audio-bytes")

        res = _migrate_to_v_plus_1(db_path)
        assert res.backup is not None
        assert schema_version(db_path) == V + 1

        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.13.0+00000000")
        capsys.readouterr()
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_OK
        assert schema_version(db_path) == V

        # Backup is still intact (never deleted), set-aside holds V+1, recording untouched.
        assert res.backup.is_file()
        assert recording.read_bytes() == b"audio-bytes"

        doc = _read_journal(db_path)
        assert len(doc["entries"]) == 2
        restore_entry = doc["entries"][1]
        assert restore_entry["kind"] == "restore"
        assert restore_entry["seq"] == 2
        assert restore_entry["spends_seq"] == 1
        assert restore_entry["from_version"] == V + 1
        assert restore_entry["to_version"] == V
        assert restore_entry["backup"] == res.backup.name
        assert restore_entry["release"] == "0.13.0+00000000"
        set_aside = tmp_path / restore_entry["set_aside"]
        assert set_aside.is_file()
        assert schema_version(set_aside) == V + 1

        [line] = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert line["event"] == "recover.restored"
        assert line["set_aside"] == str(set_aside)

    def test_v_greater_than_h_treats_intent_at_v_as_applied_and_passes_over_other_targets(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)

        # Crash after commit of V -> V+1 leaves state='intent' at to_version == V+1.
        def crash_after_commit(stage: str) -> None:
            if stage == "migrate.after_commit":
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError):
            mig.run(db_path, available=next_release(REBUILD_MODULES), fault_hook=crash_after_commit)
        assert schema_version(db_path) == V + 1

        # Add a later uncommitted intent targeting V+2; it must be passed over.
        doc = _read_journal(db_path)
        doc["entries"].append(
            {
                "seq": 2,
                "kind": "migration",
                "state": "intent",
                "from_version": V + 1,
                "to_version": V + 2,
                "backup": "silvasonic.db.pre-migration-20261221T120000Z",
                "recorded_at": "2026-12-21T12:00:00Z",
                "hold": False,
            }
        )
        mig.write_journal_durable(db_path, doc)

        assert rec.main(["--database", str(db_path)]) == rec.EXIT_OK
        assert schema_version(db_path) == V
        doc_after = _read_journal(db_path)
        assert doc_after["entries"][-1]["kind"] == "restore"
        assert doc_after["entries"][-1]["spends_seq"] == 1

    def test_v_greater_than_h_restores_backup_below_h_leaving_forward_work_to_migrate(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)
        # Single jump V -> V+2; now code ships H = V+1 (so from_version V <= H < V+2).
        mig.run(db_path, available=next_release(REBUILD_MODULES, INDEX_MODULES))
        assert schema_version(db_path) == V + 2

        code = rec.main(["--database", str(db_path)], available=next_release(REBUILD_MODULES))
        assert code == rec.EXIT_OK
        assert schema_version(db_path) == V


@pytest.mark.unit
class TestRecoverRefusals:
    """Every refusal has its own exit code and one log line saying what resolves it."""

    def test_all_refusal_exit_codes_are_distinct(self) -> None:
        codes = [
            rec.EXIT_OK,
            rec.EXIT_FAILED,
            rec.EXIT_USAGE,
            rec.EXIT_LOCKED,
            rec.EXIT_NO_SPACE,
            rec.EXIT_FOREIGN,
            rec.EXIT_NO_CANDIDATE,
            rec.EXIT_CANDIDATE_SPENT,
            rec.EXIT_CANDIDATE_HOLD,
            rec.EXIT_CANDIDATE_ABOVE_HEAD,
            rec.EXIT_BACKUP_INVALID,
            rec.EXIT_JOURNAL_INVALID,
        ]
        assert len(codes) == len(set(codes))

    def _assert_one_refusal_line(
        self, capsys: pytest.CaptureFixture[str], expected_code: int
    ) -> dict[str, Any]:
        lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert len(lines) == 1, lines
        line = lines[0]
        assert line["level"] == "error"
        assert line["service"] == "database-recover"
        assert line["exit_code"] == expected_code
        assert isinstance(line.get("resolution"), str) and line["resolution"].strip()
        assert isinstance(line.get("error"), str) and line["error"].strip()
        return line

    def test_refuses_missing_journal_even_when_unrecorded_backup_exists(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        res = _migrate_to_v_plus_1(db_path)
        assert res.backup is not None and res.backup.is_file()
        mig.journal_path(db_path).unlink()
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_NO_CANDIDATE
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_NO_CANDIDATE)

    def test_refuses_when_no_entry_targets_v(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path, (REBUILD_MODULES, INDEX_MODULES))
        mig.write_journal_durable(
            db_path,
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": V,
                        "to_version": V + 1,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                    }
                ],
            },
        )
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_NO_CANDIDATE
        assert schema_version(db_path) == V + 2
        self._assert_one_refusal_line(capsys, rec.EXIT_NO_CANDIDATE)

    def test_refuses_spent_candidate_without_falling_back(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        res = _migrate_to_v_plus_1(db_path)
        assert res.backup is not None
        doc = _read_journal(db_path)
        doc["entries"].append(
            {
                "seq": 2,
                "kind": "restore",
                "spends_seq": 1,
                "from_version": V + 1,
                "to_version": V,
                "backup": res.backup.name,
                "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                "recorded_at": "2026-12-21T10:05:00Z",
            }
        )
        mig.write_journal_durable(db_path, doc)
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_CANDIDATE_SPENT
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_CANDIDATE_SPENT)

    def test_refuses_candidate_on_hold(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)
        doc = _read_journal(db_path)
        doc["entries"][0]["hold"] = True
        mig.write_journal_durable(db_path, doc)
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_CANDIDATE_HOLD
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_CANDIDATE_HOLD)

    def test_refuses_candidate_starting_above_head(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)
        mig.run(db_path, available=next_release(REBUILD_MODULES))
        mig.run(db_path, available=next_release(REBUILD_MODULES, INDEX_MODULES))
        assert schema_version(db_path) == V + 2
        capsys.readouterr()

        # Candidate for V+2 started from V+1, which is > H (V). Must refuse, never pick #1!
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_CANDIDATE_ABOVE_HEAD
        assert schema_version(db_path) == V + 2
        self._assert_one_refusal_line(capsys, rec.EXIT_CANDIDATE_ABOVE_HEAD)

    @pytest.mark.parametrize(
        "fault",
        ["missing", "symlink", "directory", "wrong_version", "wrong_app_id", "corrupt"],
    )
    def test_refuses_invalid_backup_variants(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], fault: str
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        res = _migrate_to_v_plus_1(db_path)
        assert res.backup is not None

        if fault == "missing":
            res.backup.unlink()
        elif fault == "symlink":
            outside = tmp_path / "elsewhere.db"
            res.backup.rename(outside)
            res.backup.symlink_to(outside)
        elif fault == "directory":
            res.backup.unlink()
            res.backup.mkdir()
        elif fault == "wrong_version":
            conn = connect(res.backup)
            try:
                conn.execute(f"PRAGMA user_version = {V - 1}")
            finally:
                conn.close()
        elif fault == "wrong_app_id":
            conn = connect(res.backup)
            try:
                conn.execute("PRAGMA application_id = 0")
            finally:
                conn.close()
        elif fault == "corrupt":
            res.backup.write_bytes(b"not a sqlite file at all")

        capsys.readouterr()
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_BACKUP_INVALID
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_BACKUP_INVALID)

    def test_refuses_corrupt_or_future_journal_when_v_greater_than_h(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)

        mig.journal_path(db_path).write_text("{corrupt", encoding="utf-8")
        capsys.readouterr()
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_JOURNAL_INVALID
        self._assert_one_refusal_line(capsys, rec.EXIT_JOURNAL_INVALID)

        mig.journal_path(db_path).write_text(
            json.dumps({"contract_version": 2, "entries": []}), encoding="utf-8"
        )
        capsys.readouterr()
        assert rec.main(["--database", str(db_path)]) == rec.EXIT_JOURNAL_INVALID
        self._assert_one_refusal_line(capsys, rec.EXIT_JOURNAL_INVALID)

    def test_refuses_not_enough_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)
        monkeypatch.setattr(rec.shutil, "disk_usage", lambda _p: types.SimpleNamespace(free=1))
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_NO_SPACE
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_NO_SPACE)

    def test_refuses_locked_database(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)
        holder = connect(db_path)
        try:
            holder.execute("BEGIN IMMEDIATE")
            capsys.readouterr()
            code = rec.main(["--database", str(db_path), "--lock-timeout", "0.1"])
            holder.execute("ROLLBACK")
        finally:
            holder.close()
        assert code == rec.EXIT_LOCKED
        assert schema_version(db_path) == V + 1
        self._assert_one_refusal_line(capsys, rec.EXIT_LOCKED)

    def test_refuses_foreign_database_at_v_greater_than_h(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            conn.execute("CREATE TABLE other (x INTEGER)")
            conn.execute(f"PRAGMA user_version = {V + 1}")
        finally:
            conn.close()
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_FOREIGN
        self._assert_one_refusal_line(capsys, rec.EXIT_FOREIGN)


@pytest.mark.unit
class TestRecoverFaultHooksAndHygiene:
    """Fault hook at every write of restore converges on re-run; zero heavy imports."""

    @pytest.mark.parametrize(
        "crash_stage",
        [
            "recover.after_copy_tmp",
            "recover.after_link_set_aside",
            "recover.after_move_sidecars",
            "recover.after_replace_db",
            "recover.before_journal_write",
            "recover.after_journal_write",
        ],
    )
    def test_fault_hook_at_every_restore_write_then_rerun_converges(
        self, tmp_path: Path, crash_stage: str
    ) -> None:
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)

        def crash(stage: str) -> None:
            if stage == crash_stage:
                raise _InjectedCrashError(stage)

        with pytest.raises(_InjectedCrashError, match=crash_stage):
            rec.run(db_path, fault_hook=crash)

        # Database file is NEVER missing at any crash point!
        assert db_path.is_file()

        # Re-run always converges cleanly to V <= H.
        res = rec.run(db_path)
        assert res.after == V
        assert schema_version(db_path) == V
        assert not list(tmp_path.glob(f".{db_path.name}.recover.*"))

    def test_recover_starts_without_heavy_service_libraries(self) -> None:
        code = (
            "import sys, silvasonic.core.database.recover\n"
            "heavy = ('sqlalchemy', 'aiosqlite', 'pydantic', 'pydantic_settings', 'structlog')\n"
            "print(sorted(name for name in heavy if name in sys.modules))"
        )
        loaded = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        assert loaded.stdout.strip() == "[]"

    def _kill_recover_in_child(self, db_path: Path, crash_stage: str) -> None:
        """Invoke ``recover.run`` in a child process and hard-kill via ``os._exit(137)``."""
        script = (
            "import os\n"
            "from pathlib import Path\n"
            "from silvasonic.core.database import recover\n"
            f"target_stage = {crash_stage!r}\n"
            "def hook(stage: str) -> None:\n"
            "    if stage == target_stage:\n"
            "        os._exit(137)\n"
            f"recover.run(Path({str(db_path)!r}), fault_hook=hook)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 137, (
            f"expected child os._exit(137) at {crash_stage}, got {proc.returncode}: "
            f"{proc.stdout}\n{proc.stderr}"
        )

    @pytest.mark.parametrize(
        "crash_stage",
        [
            "recover.after_replace_db",
            "recover.before_journal_write",
        ],
    )
    def test_m1_real_kill_after_swap_records_restore_on_rerun_and_keeps_newest_set_aside(
        self, tmp_path: Path, crash_stage: str
    ) -> None:
        """Review M1: hard kill between DB swap and journal append must not drop S2 on prune."""
        db_path = tmp_path / "silvasonic.db"
        rel_next = next_release(REBUILD_MODULES)

        # 1. First migration (#1) + completed restore (#2 -> S1).
        _make_db_at(db_path)
        mig.run(db_path, available=rel_next)
        res1 = rec.run(db_path)
        assert res1.set_aside is not None
        s1 = res1.set_aside

        # 2. Second migration (#3) + write sentinel row under newer release.
        mig.run(db_path, available=rel_next)
        conn = connect(db_path)
        try:
            conn.execute(
                "INSERT INTO modules (id, enabled, note, updated_at) "
                "VALUES ('written_under_new_release_2', 1, 'keep_me', 200)"
            )
        finally:
            conn.close()

        # 3. Hard-kill restore #2 via os._exit(137) after swap and before journal append.
        self._kill_recover_in_child(db_path, crash_stage)
        assert schema_version(db_path) == V

        # 4. Re-run recover (next boot) -> must finalize restore entry #4 spending #3!
        rec.run(db_path)
        doc = _read_journal(db_path)
        restore_entries = [e for e in doc["entries"] if e["kind"] == "restore"]
        assert [e["spends_seq"] for e in restore_entries] == [1, 3]
        s2 = tmp_path / restore_entries[-1]["set_aside"]
        assert s2.is_file() and s2 != s1

        # 5. Completed update prunes set-aside -> S2 (with sentinel row) survives, S1 removed!
        prune_res = mig.prune_set_aside(db_path)
        assert prune_res.kept == s2
        assert s2.is_file()
        assert not s1.exists()
        check_conn = connect(s2)
        try:
            ids = {str(r[0]) for r in check_conn.execute("SELECT id FROM modules").fetchall()}
        finally:
            check_conn.close()
        assert "written_under_new_release_2" in ids

    @pytest.mark.parametrize(
        "crash_stage",
        [
            "recover.after_copy_tmp",
            "recover.after_link_set_aside",
            "recover.after_move_sidecars",
            "recover.after_replace_db",
            "recover.before_journal_write",
            "recover.after_journal_write",
        ],
    )
    def test_l2_real_kill_temp_files_cleaned_up_on_rerun(
        self, tmp_path: Path, crash_stage: str
    ) -> None:
        """Review L2: real os._exit(137) leaves no DB-sized temp copy after re-run."""
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)

        self._kill_recover_in_child(db_path, crash_stage)
        assert db_path.is_file()

        res = rec.run(db_path)
        assert res.after == V
        assert schema_version(db_path) == V
        assert list(tmp_path.glob(f".{db_path.name}.recover.*")) == []
        assert list(tmp_path.glob(f".{db_path.name}.recover-pending*")) == []
        assert list(tmp_path.glob(f".{mig.JOURNAL_FILENAME}.tmp.*")) == []

        doc = _read_journal(db_path)
        restore_entries = [e for e in doc["entries"] if e["kind"] == "restore"]
        assert len(restore_entries) == 1
        assert restore_entries[0]["spends_seq"] == 1

    def test_l5_restore_fsyncs_temp_file_before_replace_and_directory_after(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review L5: prove file fsync precedes os.replace and directory fsync follows it."""
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)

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

        def tracked_replace(
            src: str | os.PathLike[str],
            dst: str | os.PathLike[str],
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
        ) -> None:
            src_s = str(src)
            dst_s = str(dst)
            events.append(("replace", f"{src_s}->{dst_s}"))
            if src_dir_fd is None and dst_dir_fd is None:
                real_replace(src, dst)
            else:
                real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr(os, "fsync", tracked_fsync)
        monkeypatch.setattr(os, "replace", tracked_replace)

        res = rec.run(db_path)
        assert res.action == "restored"

        # 1. Database swap: temp copy fsync -> os.replace(tmp, silvasonic.db) -> db_dir fsync.
        db_replace_idx = next(
            i
            for i, (op, detail) in enumerate(events)
            if op == "replace" and detail.endswith(f"->{db_path.name}")
        )
        assert any(
            op == "fsync" and f".{db_path.name}.recover." in detail
            for op, detail in events[:db_replace_idx]
        ), f"missing temp DB fsync before replace: {events}"
        assert any(
            op == "fsync" and detail == str(tmp_path) for op, detail in events[db_replace_idx + 1 :]
        ), f"missing directory fsync after DB replace: {events}"

        # 2. Journal write: temp fsync -> os.replace(..., migration-journal.json) -> dir fsync.
        j_replace_idx = next(
            i
            for i, (op, detail) in enumerate(events)
            if op == "replace" and detail.endswith(f"->{mig.journal_path(db_path)}")
        )
        assert any(
            op == "fsync" and f".{mig.JOURNAL_FILENAME}.tmp." in detail
            for op, detail in events[:j_replace_idx]
        ), f"missing journal temp fsync before replace: {events}"
        assert any(
            op == "fsync" and detail == str(tmp_path) for op, detail in events[j_replace_idx + 1 :]
        ), f"missing directory fsync after journal replace: {events}"

    @pytest.mark.parametrize("wal", [True, False])
    def test_l6_v_less_or_equal_h_succeeds_under_held_write_lock(
        self, tmp_path: Path, wal: bool
    ) -> None:
        """Review L6: V <= H reads without taking a write lock and exits 0 even if locked."""
        db_path = tmp_path / "silvasonic.db"
        conn = connect(db_path)
        try:
            if wal:
                conn.execute("PRAGMA journal_mode = WAL").fetchall()
            migrate(conn)
            conn.execute("BEGIN IMMEDIATE")
            code = rec.main(["--database", str(db_path), "--lock-timeout", "0.1"])
            conn.execute("ROLLBACK")
        finally:
            conn.close()
        assert code == rec.EXIT_OK
        assert schema_version(db_path) == V

    def test_l6_v_less_or_equal_h_succeeds_for_symlink_database_path(self, tmp_path: Path) -> None:
        """Review L6: symlink database at V <= H exits 0 (matching migrate.py), refuses at V > H."""
        real_db = tmp_path / "real.db"
        _make_db_at(real_db)
        link_db = tmp_path / "silvasonic.db"
        link_db.symlink_to(real_db)

        assert rec.main(["--database", str(link_db)]) == rec.EXIT_OK
        assert schema_version(real_db) == V

        # Once V > H, symlink database is still refused (EXIT_FOREIGN).
        conn = connect(real_db)
        try:
            conn.execute(f"PRAGMA user_version = {V + 1}")
        finally:
            conn.close()
        assert rec.main(["--database", str(link_db)]) == rec.EXIT_FOREIGN

    def _kill_recover_rename_fallback_in_child(self, db_path: Path, crash_stage: str) -> None:
        """Run ``recover.run`` with ``os.link`` raising ``EPERM`` and hard-kill via ``os._exit``."""
        script = (
            "import errno, os\n"
            "from pathlib import Path\n"
            "from silvasonic.core.database import recover\n"
            "def no_link(*_a, **_kw):\n"
            "    raise OSError(errno.EPERM, 'hard links unsupported')\n"
            "recover.os.link = no_link\n"
            f"target_stage = {crash_stage!r}\n"
            "def hook(stage: str) -> None:\n"
            "    if stage == target_stage:\n"
            "        os._exit(137)\n"
            f"recover.run(Path({str(db_path)!r}), fault_hook=hook)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 137, (
            f"expected child os._exit(137) at {crash_stage}, got {proc.returncode}: "
            f"{proc.stdout}\n{proc.stderr}"
        )

    def test_r2_m1_kill_in_rename_fallback_completes_restore_from_pending_marker(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M1: crash after os.rename fallback must finish restore, never no_database."""
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)
        conn = connect(db_path)
        try:
            conn.execute("INSERT INTO modules (id, enabled, updated_at) VALUES ('precious', 1, 42)")
        finally:
            conn.close()
        mig.run(db_path, available=next_release(REBUILD_MODULES))
        assert schema_version(db_path) == V + 1

        self._kill_recover_rename_fallback_in_child(db_path, "recover.after_link_set_aside")
        # Under os.rename fallback, database is temporarily absent while pending marker exists.
        assert not db_path.exists()
        assert rec._pending_restore_path(db_path).is_file()

        # Re-run must complete the restore from the pending marker (NEVER report no_database!).
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_OK
        assert db_path.is_file()
        assert schema_version(db_path) == V

        check_conn = connect(db_path)
        try:
            ids = {str(r[0]) for r in check_conn.execute("SELECT id FROM modules").fetchall()}
        finally:
            check_conn.close()
        assert "precious" in ids

        doc = _read_journal(db_path)
        restore_entries = [e for e in doc["entries"] if e["kind"] == "restore"]
        assert len(restore_entries) == 1
        assert restore_entries[0]["spends_seq"] == 1
        assert (tmp_path / restore_entries[0]["set_aside"]).is_file()
        assert not rec._pending_restore_path(db_path).exists()
        assert list(tmp_path.glob(f".{db_path.name}.recover.*")) == []

    def test_r2_m1_kill_in_rename_fallback_refuses_when_backup_missing_never_no_database(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review 2 M1: if backup vanished after rename-fallback kill, refuse (never exit 0)."""
        db_path = tmp_path / "silvasonic.db"
        res = _migrate_to_v_plus_1(db_path)
        assert res.backup is not None

        self._kill_recover_rename_fallback_in_child(db_path, "recover.after_link_set_aside")
        assert not db_path.exists()
        res.backup.unlink()

        capsys.readouterr()
        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_BACKUP_INVALID
        assert not db_path.exists()
        assert rec._pending_restore_path(db_path).is_file()
        [line] = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert line["exit_code"] == rec.EXIT_BACKUP_INVALID
        assert line["resolution"].strip()

    def test_r2_l2_v_less_or_equal_h_with_pending_marker_and_corrupt_journal_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review 2 L2: V <= H stays exit 0 even when pending marker meets corrupt journal."""
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)

        self._kill_recover_in_child(db_path, "recover.after_replace_db")
        assert schema_version(db_path) == V
        assert rec._pending_restore_path(db_path).is_file()

        # Corrupt the journal before the next boot.
        mig.journal_path(db_path).write_text("{corrupt json", encoding="utf-8")
        capsys.readouterr()

        code = rec.main(["--database", str(db_path)])
        assert code == rec.EXIT_OK
        assert schema_version(db_path) == V
        # Pending marker is kept on disk so a later run after journal repair can still finalize it.
        assert rec._pending_restore_path(db_path).is_file()
        events = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert any(
            e["event"] == "recover.pending_finalize_failed" and e["level"] == "warning"
            for e in events
        ), events

    def test_r3_l1_kill_after_move_sidecars_reuses_set_aside_preserving_wal_through_prune(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L1: kill between sidecar move and replace keeps WAL with named set-aside."""
        db_path = tmp_path / "silvasonic.db"
        _make_db_at(db_path)
        conn = connect(db_path)
        try:
            conn.execute("INSERT INTO modules (id, enabled, updated_at) VALUES ('initial', 1, 1)")
        finally:
            conn.close()
        mig.run(db_path, available=next_release(REBUILD_MODULES))
        assert schema_version(db_path) == V + 1

        # Hold a read transaction in a child process so _acquire_write_lock_and_reread cannot
        # checkpoint the WAL-only row into the main file, then SIGKILL the child at the crash
        # point (simulating a power cut with an open reader and a live WAL).
        holder_script = (
            "import sqlite3, sys, time\n"
            f"r = sqlite3.connect({str(db_path)!r}, isolation_level=None)\n"
            "r.execute('BEGIN')\n"
            "r.execute('SELECT count(*) FROM modules').fetchall()\n"
            f"w = sqlite3.connect({str(db_path)!r}, isolation_level=None)\n"
            "w.execute('PRAGMA wal_autocheckpoint = 0')\n"
            "w.execute('BEGIN IMMEDIATE')\n"
            'w.execute("INSERT INTO modules (id, enabled, updated_at) '
            "VALUES ('wal-only', 1, 2)\")\n"
            "w.execute('COMMIT')\n"
            "w.close()\n"
            "sys.stdout.write('READY\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            ready_line = holder.stdout.readline().strip()
            assert ready_line == "READY", (
                ready_line,
                holder.stderr.read() if holder.stderr else "",
            )

            wal_path = db_path.with_name(db_path.name + "-wal")
            assert wal_path.is_file() and wal_path.stat().st_size > 0

            def _kill_after_sidecars(stage: str) -> None:
                if stage == "recover.after_move_sidecars":
                    raise _InjectedCrashError(stage)

            with pytest.raises(_InjectedCrashError):
                rec.run(db_path, fault_hook=_kill_after_sidecars)
        finally:
            holder.kill()
            holder.wait(timeout=10)

        # Re-run after the kill must reuse the pending marker's set-aside name so the WAL stays
        # paired with the file recorded in the journal's ``restore`` entry.
        res = rec.run(db_path)
        assert res.action == "restored"
        assert res.set_aside is not None
        assert schema_version(db_path) == V

        doc = _read_journal(db_path)
        restore_entries = [e for e in doc["entries"] if e["kind"] == "restore"]
        assert len(restore_entries) == 1
        named_sa = tmp_path / restore_entries[0]["set_aside"]
        assert named_sa == res.set_aside

        # Verify the WAL-only row is readable from the named set-aside both before and after prune.
        for phase in ("before_prune", "after_prune"):
            sa_conn = sqlite3.connect(named_sa, isolation_level=None)
            try:
                ids = {str(r[0]) for r in sa_conn.execute("SELECT id FROM modules").fetchall()}
            finally:
                sa_conn.close()
            assert "initial" in ids and "wal-only" in ids, (phase, ids)
            if phase == "before_prune":
                prune_res = mig.prune_set_aside(db_path)
                assert prune_res.kept == named_sa
                assert named_sa.is_file()

    def test_recover_preserves_original_group_and_mode_before_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recover preserves st_gid (when permitted) and file mode on the restored database."""
        db_path = tmp_path / "silvasonic.db"
        _migrate_to_v_plus_1(db_path)
        os.chmod(db_path, 0o660)

        target_gid = os.getegid() + 77
        events: list[tuple[str, Any]] = []
        orig_lstat = os.lstat
        orig_fchmod = os.fchmod
        orig_replace = os.replace

        class _FakeStat:
            def __init__(self, st: os.stat_result, gid: int) -> None:
                self._st = st
                self.st_gid = gid

            def __getattr__(self, name: str) -> Any:
                return getattr(self._st, name)

        def _spy_lstat(path: Any, *, dir_fd: int | None = None) -> Any:
            st = orig_lstat(path, dir_fd=dir_fd)
            if path == db_path.name and dir_fd is not None:
                return _FakeStat(st, target_gid)
            return st

        def _spy_fchown(_fd: int, uid: int, gid: int) -> None:
            events.append(("fchown", (uid, gid)))

        def _spy_fchmod(fd: int, mode: int) -> None:
            events.append(("fchmod", mode))
            orig_fchmod(fd, mode)

        def _spy_replace(src: Any, dst: Any, **kwargs: Any) -> None:
            events.append(("replace", (str(src), str(dst))))
            orig_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "lstat", _spy_lstat)
            mp.setattr(os, "fchown", _spy_fchown)
            mp.setattr(os, "fchmod", _spy_fchmod)
            mp.setattr(os, "replace", _spy_replace)
            res = rec.run(db_path)

        assert res.action == "restored"
        assert (db_path.stat().st_mode & 0o777) == 0o660
        assert ("fchown", (-1, target_gid)) in events, events
        assert ("fchmod", 0o660) in events, events
        fchown_idx = events.index(("fchown", (-1, target_gid)))
        fchmod_idx = events.index(("fchmod", 0o660))
        replace_idx = next(
            i for i, e in enumerate(events) if e[0] == "replace" and e[1][1] == db_path.name
        )
        assert fchown_idx < fchmod_idx < replace_idx, events

        # PermissionError from fchown (unprivileged user not in orig_gid) must not abort recovery.
        db_perm = tmp_path / "perm" / "silvasonic.db"
        db_perm.parent.mkdir()
        _migrate_to_v_plus_1(db_perm)
        os.chmod(db_perm, 0o640)

        def _eperm_lstat(path: Any, *, dir_fd: int | None = None) -> Any:
            st = orig_lstat(path, dir_fd=dir_fd)
            if path == db_perm.name and dir_fd is not None:
                return _FakeStat(st, target_gid)
            return st

        def _eperm_fchown(_fd: int, _uid: int, _gid: int) -> None:
            raise PermissionError("not a member of target group")

        with monkeypatch.context() as mp:
            mp.setattr(os, "lstat", _eperm_lstat)
            mp.setattr(os, "fchown", _eperm_fchown)
            res_perm = rec.run(db_perm)
        assert res_perm.action == "restored"
        assert (db_perm.stat().st_mode & 0o777) == 0o640
