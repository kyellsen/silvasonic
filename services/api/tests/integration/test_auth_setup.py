"""Integration tests for setup status, setup code verification and atomic claim (R2, R3, B1-F1).

Also tests the full v0.9.2 upgrade -> setup_required -> claim_station flow on a
real SQLite database file with recordings (S-3, B1-F2).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import secrets
import sqlite3
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog.testing
from silvasonic.api import recover_admin
from silvasonic.api.auth import setup as auth_setup
from silvasonic.api.auth.crypto import hash_password, verify_password
from silvasonic.api.auth.sessions import verify_session
from silvasonic.api.auth.setup import (
    SetupCodeState,
    active_admin_count,
    claim_station,
    create_setup_code_file,
    get_setup_status,
    inspect_setup_code_file,
    is_setup_required,
    normalize_setup_code,
    verify_setup_code,
)
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database import migrate as migration_step
from silvasonic.core.database.models.auth import AuditLog, AuthSession, SpentSetupCode
from silvasonic.core.database.models.system import SettingsSection, User
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate, migrations
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas import api as v1
from sqlalchemy import event as sa_event
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
CORE_V2_FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "packages"
    / "core"
    / "tests"
    / "fixtures"
    / "database"
    / "v0002.sql"
)


@pytest.fixture
async def db_pair(
    tmp_path: Path,
) -> AsyncIterator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """A fresh station SQLite file and writable async engine + session factory."""
    db_path = tmp_path / "station.db"
    engine = create_station_engine(db_path)
    writers = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield db_path, engine, writers
    finally:
        await engine.dispose()


@pytest.mark.integration
class TestSetupStateAndVerification:
    """Missing/unreadable setup code is a visible, specific state, never a silent wrong code."""

    async def test_setup_status_reports_missing_not_configured_unreadable_and_ready(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
    ) -> None:
        """Each missing/unreadable failure mode yields its specific state and logs explicitly."""
        _, _, writers = db_pair
        missing_path = tmp_path / "missing.code"
        empty_path = tmp_path / "empty.code"
        empty_path.write_text("   \n", encoding="utf-8")
        dir_path = tmp_path / "dir_as_code"
        dir_path.mkdir()

        async with writers() as db:
            assert await is_setup_required(db) is True

            with structlog.testing.capture_logs() as logs_unconf:
                status_unconf = await get_setup_status(db, None)
            assert status_unconf.setup_required is True
            assert status_unconf.code_state is SetupCodeState.NOT_CONFIGURED
            assert any(e.get("event") == "auth.setup_code_unavailable" for e in logs_unconf)

            with structlog.testing.capture_logs() as logs_missing:
                status_missing = await get_setup_status(db, missing_path)
            assert status_missing.setup_required is True
            assert status_missing.code_state is SetupCodeState.MISSING
            assert any(
                e.get("event") == "auth.setup_code_unavailable" and e.get("reason") == "missing"
                for e in logs_missing
            )

            status_empty = await get_setup_status(db, empty_path)
            assert status_empty.setup_required is True
            assert status_empty.code_state is SetupCodeState.UNREADABLE

            status_dir = await get_setup_status(db, dir_path)
            assert status_dir.setup_required is True
            assert status_dir.code_state is SetupCodeState.UNREADABLE

            # Claiming while code file is missing fails with 503 setup_code_unavailable, NOT 401!
            with pytest.raises(ApiError) as missing_exc:
                await claim_station(
                    writers,
                    setup_code="AAAA-BBBB-CCCC-DDDD-EEEE",
                    setup_code_path=missing_path,
                    username="admin",
                    password="fake-setup-password-1234",
                    now=T0,
                )
            assert missing_exc.value.status == 503
            assert missing_exc.value.code == "setup_code_unavailable"

            # Provision the file -> READY.
            code = create_setup_code_file(missing_path)
            status_ready = await get_setup_status(db, missing_path)
            assert status_ready.setup_required is True
            assert status_ready.code_state is SetupCodeState.READY

            # Constant-time comparison accepts normalized form and rejects wrong code.
            assert await verify_setup_code(db, code, missing_path) is True
            assert await verify_setup_code(db, code.lower().replace("-", ""), missing_path) is True
            assert await verify_setup_code(db, "WRONG-CODE-0000-0000", missing_path) is False

            # Even on unreadable mode (if not running as root), state is UNREADABLE.
            if os.geteuid() != 0:
                unreadable = tmp_path / "no_read.code"
                create_setup_code_file(unreadable)
                unreadable.chmod(0o000)
                try:
                    status_perm = await get_setup_status(db, unreadable)
                    assert status_perm.code_state is SetupCodeState.UNREADABLE
                finally:
                    unreadable.chmod(0o600)

    async def test_setup_required_depends_on_active_admin_not_any_user_row(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Viewers or inactive admins do NOT close setup (S-2, B1-F2)."""
        _, _, writers = db_pair
        pw_hash = await hash_password("fake-non-admin-pass-1234")
        async with write(writers) as db:
            db.add(User(username="viewer1", password_hash=pw_hash, role="viewer", active=True))
            db.add(User(username="dead-admin", password_hash=pw_hash, role="admin", active=False))

        async with writers() as db:
            assert await is_setup_required(db) is True

        async with write(writers) as db:
            db.add(User(username="live-admin", password_hash=pw_hash, role="admin", active=True))

        async with writers() as db:
            assert await is_setup_required(db) is False

    async def test_empty_env_setup_code_path_reports_not_configured(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Empty SILVASONIC_API_SETUP_CODE_PATH reports NOT_CONFIGURED, not UNREADABLE (R2-F1)."""
        _, _, writers = db_pair
        monkeypatch.setenv("SILVASONIC_API_SETUP_CODE_PATH", "")
        configured_path = ApiSettings().API_SETUP_CODE_PATH
        async with writers() as db:
            status = await get_setup_status(db, configured_path)
        assert status.setup_required is True
        assert status.code_state is SetupCodeState.NOT_CONFIGURED

    async def test_verify_setup_code_raises_503_and_logs_when_file_unavailable(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """verify_setup_code() must never silently return False for missing/unreadable files."""
        _, _, writers = db_pair
        missing_path = tmp_path / "missing.code"
        empty_path = tmp_path / "empty.code"
        empty_path.write_text("  \n", encoding="utf-8")
        provided = "AAAA-BBBB-CCCC-DDDD-EEEE"

        cases: list[tuple[Path | None, str]] = [
            (None, "not_configured"),
            (missing_path, "missing"),
            (empty_path, "unreadable"),
        ]
        async with writers() as db:
            for path, expected_reason in cases:
                with (
                    structlog.testing.capture_logs() as captured,
                    pytest.raises(ApiError) as exc,
                ):
                    await verify_setup_code(db, provided, path)
                assert exc.value.status == 503
                assert exc.value.code == "setup_code_unavailable"
                assert any(
                    e.get("event") == "auth.setup_code_unavailable"
                    and e.get("reason") == expected_reason
                    for e in captured
                )
                for event in captured:
                    assert provided not in repr(event)


@pytest.mark.integration
class TestStationClaimAndRace:
    """Atomic station claim, code deletion, no-log guarantee and real SQLite race (R2, R3)."""

    async def test_claim_creates_admin_session_audit_deletes_code_and_never_logs_code(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Valid claim creates first admin, deletes code file, blocks second claim, never logs."""
        _, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)
        wrong_code = "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ"

        with (
            caplog.at_level(logging.DEBUG),
            structlog.testing.capture_logs() as captured,
        ):
            # Wrong code gives 401 invalid_credentials and does NOT delete the file.
            with pytest.raises(ApiError) as bad_exc:
                await claim_station(
                    writers,
                    setup_code=wrong_code,
                    setup_code_path=code_path,
                    username="admin",
                    password="fake-claim-password-1234",
                    now=T0,
                )
            assert bad_exc.value.status == 401
            assert bad_exc.value.code == "invalid_credentials"
            assert code_path.exists()

            # Valid code claims the station atomically.
            claimed = await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="admin",
                password="fake-claim-password-1234",
                station_update=v1.StationUpdate(name="Meadow North"),
                user_agent="TestClient/1.0",
                client_ip="192.0.2.20",
                request_id="req-setup-1",
                now=T0,
            )

        # Code file is deleted upon claim.
        assert not code_path.exists()
        assert claimed.user.username == "admin"
        assert claimed.user.role == "admin"
        assert claimed.user.active is True
        assert await verify_password(claimed.user.password_hash, "fake-claim-password-1234")

        # Neither the real code nor the attempted wrong code ever appeared in logs or audit rows.
        for secret in (code, normalize_setup_code(code), wrong_code):
            for event in captured:
                assert secret not in repr(event)
            assert secret not in caplog.text

        async with writers() as db:
            assert await is_setup_required(db) is False
            status_after = await get_setup_status(db, code_path)
            assert status_after.setup_required is False
            assert status_after.code_state is SetupCodeState.NOT_NEEDED

            # Returned session token verifies cleanly.
            principal = await verify_session(db, claimed.raw_session_token, now=T0)
            assert principal.user_id == claimed.user.id
            assert principal.role == "admin"

            # Station settings update applied in same transaction.
            station_row = await db.get(SettingsSection, "station")
            assert station_row is not None
            assert station_row.value["name"] == "Meadow North"

            # Audit log records failed + completed setup without leaking any code.
            audits = (await db.execute(select(AuditLog))).scalars().all()
            actions = {a.action for a in audits}
            assert {"setup.failed", "setup.completed"} <= actions
            for row in audits:
                assert code not in repr(row.changes)
                assert wrong_code not in repr(row.changes)

        # Second claim MUST fail with 409 setup_completed even if a fresh code file is created.
        second_code = create_setup_code_file(code_path)
        with pytest.raises(ApiError) as second_exc:
            await claim_station(
                writers,
                setup_code=second_code,
                setup_code_path=code_path,
                username="intruder",
                password="fake-intruder-pass-1234",
                now=T0,
            )
        assert second_exc.value.status == 409
        assert second_exc.value.code == "setup_completed"

    @pytest.mark.parametrize(
        "err_no",
        [errno.EBUSY, errno.EROFS, errno.EACCES, errno.EPERM],
        ids=["EBUSY-bind-mount", "EROFS", "EACCES", "EPERM"],
    )
    async def test_claim_survives_post_commit_unlink_oserror_including_ebusy(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        err_no: int,
    ) -> None:
        """Linux single-file bind mounts fail unlink with EBUSY; claim must still succeed (F2)."""
        _, _, writers = db_pair
        code_path = tmp_path / "bind_mounted_setup.code"
        code = create_setup_code_file(code_path)

        real_unlink = Path.unlink

        def failing_unlink(self: Path, missing_ok: bool = False) -> None:
            if self == code_path:
                raise OSError(err_no, os.strerror(err_no), str(self))
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", failing_unlink)

        with structlog.testing.capture_logs() as captured:
            claimed = await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="admin",
                password="fake-bindmount-pass-1234",
                now=T0,
            )

        assert claimed.user.role == "admin"
        assert any(
            e.get("event") == "auth.setup_code_delete_failed" and e.get("errno") == err_no
            for e in captured
        )
        for event in captured:
            assert code not in repr(event)
            assert normalize_setup_code(code) not in repr(event)

        async with writers() as db:
            assert await is_setup_required(db) is False
            principal = await verify_session(db, claimed.raw_session_token, now=T0)
            assert principal.user_id == claimed.user.id

        with pytest.raises(ApiError) as retry_exc:
            await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="second-admin",
                password="fake-second-pass-1234",
                now=T0,
            )
        assert retry_exc.value.status == 409
        assert retry_exc.value.code == "setup_completed"

    async def test_two_concurrent_claims_on_two_connections_leave_exactly_one_admin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two concurrent claims on two connections to one SQLite file leave 1 admin (R3)."""
        db_path = tmp_path / "race.db"
        engine_a = create_station_engine(db_path)
        engine_b = create_station_engine(db_path)
        writers_a = async_sessionmaker(engine_a, expire_on_commit=False)
        writers_b = async_sessionmaker(engine_b, expire_on_commit=False)

        # Ensure schema is created before both connections race.
        async with engine_a.connect() as conn:
            await conn.exec_driver_sql("SELECT 1")

        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)

        # Synchronize both connections right after password hashing so both hit
        # SQLite's BEGIN IMMEDIATE lock simultaneously on the same file.
        barrier = asyncio.Barrier(2)
        real_hash = auth_setup.hash_password

        async def synchronized_hash(password: str) -> str:
            digest = await real_hash(password)
            await barrier.wait()
            return digest

        monkeypatch.setattr(auth_setup, "hash_password", synchronized_hash)

        try:
            outcomes = await asyncio.gather(
                claim_station(
                    writers_a,
                    setup_code=code,
                    setup_code_path=code_path,
                    username="admin-a",
                    password="fake-race-password-1111",
                    now=T0,
                ),
                claim_station(
                    writers_b,
                    setup_code=code,
                    setup_code_path=code_path,
                    username="admin-b",
                    password="fake-race-password-2222",
                    now=T0,
                ),
                return_exceptions=True,
            )
        finally:
            await engine_a.dispose()
            await engine_b.dispose()

        successes = [o for o in outcomes if isinstance(o, auth_setup.ClaimResult)]
        failures = [o for o in outcomes if isinstance(o, ApiError)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert failures[0].status == 409
        assert failures[0].code == "setup_completed"
        assert not code_path.exists()

        con = sqlite3.connect(db_path)
        try:
            admins = con.execute(
                "SELECT username, role, active FROM users WHERE role = 'admin' AND active = 1"
            ).fetchall()
            completed = con.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action = 'setup.completed'"
            ).fetchone()[0]
        finally:
            con.close()

        assert len(admins) == 1
        assert completed == 1

    async def test_upgraded_v092_station_with_recordings_is_claimable(self, tmp_path: Path) -> None:
        """Real v0.9.2 DB with recordings + bcrypt admin upgrades to setup_required and claims."""
        db_path = tmp_path / "v092_upgrade.db"
        con = sqlite3.connect(db_path, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode = WAL").fetchall()
            migrate(con, migrations()[:2])
            con.execute("PRAGMA foreign_keys = ON")
            con.executescript(CORE_V2_FIXTURE.read_text(encoding="utf-8"))
            con.execute("UPDATE detections SET reviewed_by = NULL")
            # No service ever wrote weather_observations, so a real station holds no
            # row there; migration 0006 refuses a table that does (ADR-0053).
            con.execute("DELETE FROM weather_observations")
            con.execute("DELETE FROM users")
            con.execute(
                "INSERT INTO users (id, username, password_hash, active, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1764547200000008, 1764547200000009)",
                (
                    "019ad5c0000070008000000000000099",
                    "admin",
                    "$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                ),
            )
            recordings_before = con.execute("SELECT id, raw_path FROM recordings").fetchall()
        finally:
            con.close()

        assert len(recordings_before) >= 2

        # Migrate v0.9.2 (v2) -> head.
        result = migration_step.run(db_path, lock_timeout_s=5)
        assert (result.before, result.after) == (2, SCHEMA_VERSION)

        engine = create_station_engine(db_path)
        writers = async_sessionmaker(engine, expire_on_commit=False)
        try:
            code_path = tmp_path / "setup.code"
            async with writers() as db:
                before_code = await get_setup_status(db, code_path)
                assert before_code.setup_required is True
                assert before_code.code_state is SetupCodeState.MISSING

            code = create_setup_code_file(code_path)
            claimed = await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="owner",
                password="fake-upgraded-owner-pass-2026",
                now=T0,
            )
            assert claimed.user.role == "admin"
            assert not code_path.exists()

            async with writers() as db:
                assert await is_setup_required(db) is False
                principal = await verify_session(db, claimed.raw_session_token, now=T0)
                assert principal.username == "owner"
        finally:
            await engine.dispose()

        con = sqlite3.connect(db_path)
        try:
            recordings_after = con.execute("SELECT id, raw_path FROM recordings").fetchall()
        finally:
            con.close()
        assert recordings_after == recordings_before

    async def test_claim_rejects_rotated_setup_code_after_hashing_and_preserves_new_code(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rotating setup.code while claim_station hashes must reject the old code (R2-F9)."""
        db_path, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        old_code = create_setup_code_file(code_path)
        rotated_code: list[str] = []

        real_hash = auth_setup.hash_password

        async def _hash_and_rotate(password: str) -> str:
            digest = await real_hash(password)
            # Operator rotates leaked code while the attacker's Argon2id hash runs.
            rotated = recover_admin.recover_issue_setup_code(
                db_path, code_path, replace=True, now=T0
            )
            rotated_code.append(rotated.setup_code)
            return digest

        monkeypatch.setattr(auth_setup, "hash_password", _hash_and_rotate)

        with pytest.raises(ApiError) as exc:
            await claim_station(
                writers,
                setup_code=old_code,
                setup_code_path=code_path,
                username="attacker",
                password="fake-attacker-pass-2026",
                now=T0,
            )
        assert exc.value.status == 401
        assert exc.value.code == "invalid_credentials"

        assert len(rotated_code) == 1
        assert code_path.is_file()
        assert code_path.read_text(encoding="utf-8").strip() == rotated_code[0]

        async with writers() as db:
            assert await is_setup_required(db) is True
            failed_rows = (
                (await db.execute(select(AuditLog).where(AuditLog.action == "setup.failed")))
                .scalars()
                .all()
            )
            assert len(failed_rows) == 1

        # Restore real hash_password and verify the rotated code still works for the owner.
        monkeypatch.setattr(auth_setup, "hash_password", real_hash)
        claimed = await claim_station(
            writers,
            setup_code=rotated_code[0],
            setup_code_path=code_path,
            username="owner",
            password="fake-owner-passphrase-2026",
            now=T0,
        )
        assert claimed.user.username == "owner"
        assert not code_path.exists()

    async def test_spent_setup_code_is_refused_after_admin_loss_until_recovery(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A spent code stays refused (state='spent', 503) if the last admin is lost (C-1)."""
        db_path, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)

        # Claim succeeds while unlink fails with EBUSY (Linux :ro single-file bind mount).
        real_unlink = Path.unlink

        def _fail_unlink(self: Path, missing_ok: bool = False) -> None:
            if self == code_path:
                raise OSError(errno.EBUSY, "Device or resource busy")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _fail_unlink)
        first = await claim_station(
            writers,
            setup_code=code,
            setup_code_path=code_path,
            username="owner",
            password="fake-owner-pass-1234",
            now=T0,
        )
        assert first.user.username == "owner"
        assert code_path.exists()
        monkeypatch.setattr(Path, "unlink", real_unlink)

        # Later the only active administrator is deactivated.
        async with write(writers) as db:
            await db.execute(update(User).values(active=False))

        # All three functions must refuse the spent code file with state='spent' / 503,
        # regardless of what candidate code the caller sends.
        async with writers() as db:
            with structlog.testing.capture_logs() as status_logs:
                status = await get_setup_status(db, code_path)
            assert status.setup_required is True
            assert status.code_state == "spent"
            assert any(
                e.get("event") == "auth.setup_code_unavailable" and e.get("reason") == "spent"
                for e in status_logs
            )

            for candidate in (code, "WRONG-CODE-0000-0000"):
                with pytest.raises(ApiError) as verify_exc:
                    await verify_setup_code(db, candidate, code_path)
                assert verify_exc.value.status == 503
                assert verify_exc.value.code == "setup_code_unavailable"

        for candidate in (code, "WRONG-CODE-0000-0000"):
            with pytest.raises(ApiError) as claim_exc:
                await claim_station(
                    writers,
                    setup_code=candidate,
                    setup_code_path=code_path,
                    username="intruder",
                    password="fake-intruder-pass-1234",
                    now=T0,
                )
            assert claim_exc.value.status == 503
            assert claim_exc.value.code == "setup_code_unavailable"

        # Station-local recovery replaces the spent file without requiring --replace.
        recovered = recover_admin.recover_issue_setup_code(db_path, code_path, now=T0)
        assert recovered.setup_code != code
        assert recovered.replaced is True

        async with writers() as db:
            after_recovery = await get_setup_status(db, code_path)
            assert after_recovery.setup_required is True
            assert after_recovery.code_state is SetupCodeState.READY

        reclaimed = await claim_station(
            writers,
            setup_code=recovered.setup_code,
            setup_code_path=code_path,
            username="new-owner",
            password="fake-recovered-pass-1234",
            now=T0,
        )
        assert reclaimed.user.username == "new-owner"
        assert reclaimed.user.role == "admin"

    async def test_rolled_back_claim_does_not_spend_setup_code(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """A claim that aborts mid-BEGIN IMMEDIATE rolls back everything and does not spend code."""
        db_path, engine, writers = db_pair
        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)

        # Ensure schema exists on disk before installing the SQLite abort trigger.
        async with writers() as db:
            assert await is_setup_required(db) is True

        begin_immediates = 0

        def _count_begin(
            _conn: object,
            _cursor: object,
            statement: str,
            _parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            nonlocal begin_immediates
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                begin_immediates += 1

        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER abort_setup_audit BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'injected mid-tx failure'); END"
            )
            con.commit()
        finally:
            con.close()

        sa_event.listen(engine.sync_engine, "before_cursor_execute", _count_begin)
        try:
            # Trigger aborts inside BEGIN IMMEDIATE after User, AuthSession, SettingsSection
            # and SpentSetupCode have been staged in the same transaction.
            with pytest.raises(IntegrityError, match="injected mid-tx failure"):
                await claim_station(
                    writers,
                    setup_code=code,
                    setup_code_path=code_path,
                    username="owner",
                    password="fake-rollback-pass-1234",
                    station_update=v1.StationUpdate(name="Will Roll Back"),
                    now=T0,
                )
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", _count_begin)
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER IF EXISTS abort_setup_audit")
                con.commit()
            finally:
                con.close()

        assert begin_immediates == 1
        assert code_path.is_file()
        async with writers() as db:
            assert (await db.execute(select(User))).scalars().all() == []
            assert (await db.execute(select(AuthSession))).scalars().all() == []
            assert (await db.execute(select(SpentSetupCode))).scalars().all() == []
            assert (await db.execute(select(AuditLog))).scalars().all() == []
            assert await db.get(SettingsSection, "station") is None
            status = await get_setup_status(db, code_path)
            assert status.setup_required is True
            assert status.code_state is SetupCodeState.READY

        # Same code must still claim cleanly once the transaction can commit.
        claimed = await claim_station(
            writers,
            setup_code=code,
            setup_code_path=code_path,
            username="owner",
            password="fake-rollback-pass-1234",
            station_update=v1.StationUpdate(name="Committed Station"),
            now=T0,
        )
        assert claimed.user.username == "owner"

    async def test_claim_rechecks_spent_code_under_write_lock_after_hashing(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If code becomes spent while claim_station hashes, BEGIN IMMEDIATE rejects it (C-1)."""
        _, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)

        real_hash = auth_setup.hash_password
        real_unlink = Path.unlink
        intercepted = False

        async def _hash_while_code_gets_spent_and_admin_deactivated(password: str) -> str:
            nonlocal intercepted
            digest = await real_hash(password)
            if not intercepted:
                intercepted = True

                def _fail_unlink(self: Path, missing_ok: bool = False) -> None:
                    if self == code_path:
                        raise OSError(errno.EBUSY, "Device or resource busy")
                    real_unlink(self, missing_ok=missing_ok)

                monkeypatch.setattr(Path, "unlink", _fail_unlink)
                try:
                    await claim_station(
                        writers,
                        setup_code=code,
                        setup_code_path=code_path,
                        username="first-owner",
                        password="fake-first-owner-1234",
                        now=T0,
                    )
                finally:
                    monkeypatch.setattr(Path, "unlink", real_unlink)
                async with write(writers) as db:
                    await db.execute(update(User).values(active=False))
            return digest

        monkeypatch.setattr(
            auth_setup, "hash_password", _hash_while_code_gets_spent_and_admin_deactivated
        )

        with pytest.raises(ApiError) as exc:
            await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="late-intruder",
                password="fake-late-intruder-1234",
                now=T0,
            )
        assert exc.value.status == 503
        assert exc.value.code == "setup_code_unavailable"

        async with writers() as db:
            assert await is_setup_required(db) is True

    async def test_overlong_setup_code_candidate_is_refused_without_normalizing(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Candidates > 64 chars are rejected before calling normalize_setup_code (C-3)."""
        _, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        create_setup_code_file(code_path)

        real_normalize = auth_setup.normalize_setup_code

        def _guard_normalize(raw: str) -> str:
            if len(raw) > 64:
                raise AssertionError("normalize_setup_code must not be called for > 64 chars")
            return real_normalize(raw)

        monkeypatch.setattr(auth_setup, "normalize_setup_code", _guard_normalize)
        overlong = "A" * 65

        async with writers() as db:
            assert await verify_setup_code(db, overlong, code_path) is False

        with pytest.raises(ApiError) as exc:
            await claim_station(
                writers,
                setup_code=overlong,
                setup_code_path=code_path,
                username="owner",
                password="fake-overlong-pass-1234",
                now=T0,
            )
        assert exc.value.status == 401
        assert exc.value.code == "invalid_credentials"

    async def test_503_and_setup_status_never_leak_path_or_exception_class(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Client-facing 503/status details carry fixed sentences + state only; path/exc log."""
        _, _, writers = db_pair
        secret_dir_name = "private_station_mount_xyz"
        mount_dir = tmp_path / secret_dir_name
        mount_dir.mkdir()
        missing_path = mount_dir / "missing_secret_file.code"
        dir_as_file = mount_dir / "unreadable_dir_secret.code"
        dir_as_file.mkdir()

        cases: list[tuple[Path | None, str, str | None]] = [
            (missing_path, "missing", "FileNotFoundError"),
            (dir_as_file, "unreadable", "IsADirectoryError"),
            (None, "not_configured", None),
        ]
        for path, expected_state, expected_error in cases:
            async with writers() as db:
                with structlog.testing.capture_logs() as status_logs:
                    status = await get_setup_status(db, path)
            assert status.code_state == expected_state
            assert status.detail is not None
            assert secret_dir_name not in status.detail
            assert str(tmp_path) not in status.detail
            assert "SILVASONIC_API_SETUP_CODE_PATH" not in status.detail
            if path is not None:
                assert path.name not in status.detail
            for exc_name in (
                "IsADirectoryError",
                "PermissionError",
                "OSError",
                "FileNotFoundError",
            ):
                assert exc_name not in status.detail
            assert expected_state in status.detail

            with (
                structlog.testing.capture_logs() as claim_logs,
                pytest.raises(ApiError) as claim_exc,
            ):
                await claim_station(
                    writers,
                    setup_code="AAAA-BBBB-CCCC-DDDD-EEEE",
                    setup_code_path=path,
                    username="owner",
                    password="fake-detail-pass-1234",
                    now=T0,
                )
            assert claim_exc.value.status == 503
            assert claim_exc.value.code == "setup_code_unavailable"
            assert claim_exc.value.detail == status.detail

            # Server logs MUST still carry the path and exception class for operators.
            for captured in (status_logs, claim_logs):
                matching = [e for e in captured if e.get("event") == "auth.setup_code_unavailable"]
                assert matching
                assert matching[0].get("reason") == expected_state
                assert matching[0].get("path") == (str(path) if path is not None else None)
                if expected_error is not None:
                    assert matching[0].get("error") == expected_error

    @pytest.mark.parametrize(
        ("station_payload", "expected_pointer", "expected_code"),
        [
            (v1.StationUpdate(language="de"), "/station/language", "not_allowed"),
            ({"language": "de"}, "/station/language", "not_allowed"),
            ({"name": ""}, "/station/name", "too_short"),
            ({"name": "Garten\nNord"}, "/station/name", "invalid_format"),
            ({"timezone": "Mars/Olympus"}, "/station/timezone", "unknown_timezone"),
            (
                {"location": {"latitude": 91, "longitude": 0}},
                "/station/location/latitude",
                "out_of_range",
            ),
            (
                {"location": {"latitude": 0, "longitude": 0, "elevation_m": 312}},
                "/station/location/elevation_m",
                "invalid",
            ),
            ({"altitude": 3}, "/station/altitude", "invalid"),
            ({}, "/station", "required"),
        ],
        ids=[
            "model-language",
            "dict-language",
            "empty-name",
            "newline-name",
            "unknown-zone",
            "latitude-range",
            "elevation-not-writable",
            "unknown-field",
            "empty-patch",
        ],
    )
    async def test_claim_refuses_invalid_station_update_same_as_patch_and_creates_no_admin(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        station_payload: v1.StationUpdate | dict[str, object],
        expected_pointer: str,
        expected_code: str,
    ) -> None:
        """Any station patch refused by PATCH /station fails claim identically with no admin."""
        _, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        code = create_setup_code_file(code_path)

        with pytest.raises(ApiError) as exc:
            await claim_station(
                writers,
                setup_code=code,
                setup_code_path=code_path,
                username="owner",
                password="fake-station-reject-pass-1234",
                station_update=station_payload,
                now=T0,
            )

        assert exc.value.status == 422
        assert exc.value.code == "validation_failed"
        assert exc.value.errors
        assert (exc.value.errors[0].pointer, exc.value.errors[0].code) == (
            expected_pointer,
            expected_code,
        )

        # No administrator, session, spent code, audit row or settings section may exist.
        async with writers() as db:
            assert (await db.execute(select(User))).scalars().all() == []
            assert (await db.execute(select(AuthSession))).scalars().all() == []
            assert (await db.execute(select(SpentSetupCode))).scalars().all() == []
            assert (await db.execute(select(AuditLog))).scalars().all() == []
            assert await db.get(SettingsSection, "station") is None
        assert code_path.is_file()

    async def test_fifo_and_symlink_setup_code_paths_fail_non_blocking_as_unreadable(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """A FIFO or symlink setup code path is rejected without blocking as UNREADABLE (L-1)."""
        db_path, _, writers = db_pair
        fifo = tmp_path / "fifo.code"
        os.mkfifo(fifo)

        real_file = tmp_path / "real.code"
        real_code = create_setup_code_file(real_file)
        symlink = tmp_path / "symlink.code"
        symlink.symlink_to(real_file)

        # 1. FIFO must never block get_setup_status, claim_station or recover_admin.
        outcome: dict[str, object] = {}
        stop = threading.Event()

        def _probe_fifo() -> None:
            async def _run() -> None:
                engine = create_station_engine(db_path)
                local_writers = async_sessionmaker(engine, expire_on_commit=False)
                try:
                    async with local_writers() as local_db:
                        outcome["status"] = await get_setup_status(local_db, fifo)
                    if stop.is_set():
                        return
                    try:
                        await claim_station(
                            local_writers,
                            setup_code=real_code,
                            setup_code_path=fifo,
                            username="owner",
                            password="fake-fifo-pass-1234",
                            now=T0,
                        )
                    except ApiError as exc:
                        outcome["claim_error"] = (exc.status, exc.code)
                    outcome["recover_hash"] = recover_admin._read_setup_code_hash(fifo)
                finally:
                    await engine.dispose()

            asyncio.run(_run())

        worker = threading.Thread(target=_probe_fifo, daemon=True)
        worker.start()
        worker.join(timeout=0.5)
        blocked = worker.is_alive()
        if blocked:
            stop.set()
            # Unblock a stuck blocking open(fifo, "r") so the test exits cleanly on red runs.
            with contextlib.suppress(OSError):
                unblock_fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.close(unblock_fd)
            worker.join(timeout=2.0)

        assert not blocked, "Reading a FIFO setup code path blocked instead of failing fast"
        fifo_status = outcome["status"]
        assert isinstance(fifo_status, auth_setup.SetupStatus)
        assert fifo_status.setup_required is True
        assert fifo_status.code_state is SetupCodeState.UNREADABLE
        assert outcome["claim_error"] == (503, "setup_code_unavailable")
        assert outcome["recover_hash"] is None

        # 2. Symlink to a valid setup code file is refused as UNREADABLE (O_NOFOLLOW).
        async with writers() as db:
            sym_status = await get_setup_status(db, symlink)
        assert sym_status.setup_required is True
        assert sym_status.code_state is SetupCodeState.UNREADABLE
        with pytest.raises(ApiError) as sym_exc:
            await claim_station(
                writers,
                setup_code=real_code,
                setup_code_path=symlink,
                username="owner",
                password="fake-symlink-pass-1234",
                now=T0,
            )
        assert sym_exc.value.status == 503
        assert sym_exc.value.code == "setup_code_unavailable"
        assert recover_admin._read_setup_code_hash(symlink) is None

        # 3. Writer-open FIFO holding a valid setup code MUST still fail S_ISREG (R1.3 / M1).
        open_fifo = tmp_path / "writer_open.code"
        os.mkfifo(open_fifo)
        writer_fd = os.open(open_fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer_fd, f"{real_code}\n".encode())

            assert inspect_setup_code_file(open_fifo) == (
                SetupCodeState.UNREADABLE,
                None,
                "not_a_regular_file",
            )
            with structlog.testing.capture_logs() as fifo_logs:
                async with writers() as db:
                    open_status = await get_setup_status(db, open_fifo)
            assert open_status.setup_required is True
            assert open_status.code_state is SetupCodeState.UNREADABLE
            assert any(
                e.get("event") == "auth.setup_code_unavailable"
                and e.get("error") == "not_a_regular_file"
                for e in fifo_logs
            )

            with pytest.raises(ApiError) as open_fifo_exc:
                await claim_station(
                    writers,
                    setup_code=real_code,
                    setup_code_path=open_fifo,
                    username="owner",
                    password=f"pw-{secrets.token_hex(12)}",
                    now=T0,
                )
            assert open_fifo_exc.value.status == 503
            assert open_fifo_exc.value.code == "setup_code_unavailable"
            assert recover_admin._read_setup_code_hash(open_fifo) is None
        finally:
            os.close(writer_fd)

        # 4. Character device (/dev/null) is also rejected by S_ISREG.
        assert inspect_setup_code_file(Path("/dev/null"))[2] == "not_a_regular_file"

    async def test_legacy_non_argon2id_admin_does_not_close_setup(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """An active admin without an $argon2id$ hash cannot sign in and keeps setup open (L-2)."""
        _, _, writers = db_pair
        async with write(writers) as db:
            db.add(
                User(
                    username="legacy-bcrypt-admin",
                    password_hash="$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                    role="admin",
                    active=True,
                )
            )
            db.add(
                User(
                    username="legacy-argon2i-admin",
                    password_hash="$argon2i$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
                    role="admin",
                    active=True,
                )
            )

        code_path = tmp_path / "setup.code"
        create_setup_code_file(code_path)

        async with writers() as db:
            assert await active_admin_count(db) == 0
            assert await is_setup_required(db) is True
            status = await get_setup_status(db, code_path)
        assert status.setup_required is True
        assert status.code_state is SetupCodeState.READY
