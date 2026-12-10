"""Integration tests for sessions, tokens and password credentials on real SQLite (R6).

Covers B1-F8 (single-transaction revocation of sessions AND personal tokens on
password change/reset), B1-F11 (30-day absolute / 14-day idle session lifetimes),
B1-F12 (personal read-only token scopes checked by the shared route guard), and
hash-only storage of session and token secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import secrets
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.api.auth import tokens as auth_tokens
from silvasonic.api.auth.credentials import change_user_password, reset_user_password
from silvasonic.api.auth.crypto import hash_password, hash_token, verify_password
from silvasonic.api.auth.policy import Principal, authorize_principal
from silvasonic.api.auth.sessions import (
    LAST_USED_TOUCH_INTERVAL,
    SESSION_ABSOLUTE_TTL,
    SESSION_IDLE_TTL,
    create_session,
    revoke_session,
    touch_session_last_used,
    verify_session,
)
from silvasonic.api.auth.throttle import issue_trusted_device, verify_trusted_device
from silvasonic.api.auth.tokens import (
    create_personal_token,
    issue_fleet_agent_token,
    revoke_api_token,
    touch_token_last_used,
    verify_api_token,
)
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import ApiToken, AuditLog
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import event, select
from sqlalchemy.exc import DatabaseError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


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


async def _add_user(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    password: str,
    role: str = "admin",
    active: bool = True,
) -> User:
    pw_hash = await hash_password(password)
    user = User(
        username=username,
        password_hash=pw_hash,
        role=role,
        active=active,
        created_at=T0,
        updated_at=T0,
    )
    async with write(writers) as db:
        db.add(user)
    return user


@pytest.mark.integration
class TestSessionLifetimesAndStorage:
    """30-day absolute / 14-day idle session lifetimes and hash-only storage (B1-F11, R6)."""

    async def test_session_idle_and_absolute_lifetime_boundaries(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """One second before each limit succeeds; at and one second after each limit fails."""
        assert timedelta(days=14) == SESSION_IDLE_TTL
        assert timedelta(days=30) == SESSION_ABSOLUTE_TTL

        _, _, writers = db_pair
        user = await _add_user(writers, username="alice", password="fake-session-pass-1234")

        async with write(writers) as db:
            idle_row, idle_raw = create_session(db, user, now=T0)
            abs_row, abs_raw = create_session(db, user, now=T0)

        # Idle boundary: T0 + 14d - 1s valid; T0 + 14d and T0 + 14d + 1s expired.
        async with writers() as db:
            principal = await verify_session(
                db, idle_raw, now=T0 + timedelta(days=14) - timedelta(seconds=1)
            )
            assert principal.session_id == idle_row.id
            assert principal.role == "admin"

            for expired_at in (
                T0 + timedelta(days=14),
                T0 + timedelta(days=14) + timedelta(seconds=1),
            ):
                with pytest.raises(ApiError) as exc:
                    await verify_session(db, idle_raw, now=expired_at)
                assert exc.value.status == 401
                assert exc.value.code == "unauthenticated"

        # Keep abs_row active across days 10, 20, 29 so only the 30-day absolute cap fires.
        for day in (10, 20, 29):
            async with write(writers) as db:
                touched = await touch_session_last_used(
                    db, abs_row.id, now=T0 + timedelta(days=day)
                )
                assert touched is True

        async with writers() as db:
            principal = await verify_session(
                db, abs_raw, now=T0 + timedelta(days=30) - timedelta(seconds=1)
            )
            assert principal.session_id == abs_row.id

            for expired_at in (
                T0 + timedelta(days=30),
                T0 + timedelta(days=30) + timedelta(seconds=1),
            ):
                with pytest.raises(ApiError) as exc:
                    await verify_session(db, abs_raw, now=expired_at)
                assert exc.value.status == 401
                assert exc.value.code == "unauthenticated"

    async def test_session_touch_interval_revocation_and_deactivation(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """last_used_at refreshes after 5 min; revocation and deactivation apply immediately."""
        _, _, writers = db_pair
        user = await _add_user(writers, username="bob", password="fake-session-pass-5678")

        async with write(writers) as db:
            row_a, raw_a = create_session(db, user, now=T0)
            _, raw_b = create_session(db, user, now=T0)

        async with write(writers) as db:
            assert (
                await touch_session_last_used(
                    db, row_a.id, now=T0 + LAST_USED_TOUCH_INTERVAL - timedelta(seconds=1)
                )
                is False
            )
            assert await touch_session_last_used(db, row_a.id, now=T0 + LAST_USED_TOUCH_INTERVAL)

        async with write(writers) as db:
            assert await revoke_session(db, row_a.id) is True
            assert await revoke_session(db, row_a.id) is False

        async with writers() as db:
            with pytest.raises(ApiError) as exc:
                await verify_session(db, raw_a, now=T0 + timedelta(minutes=6))
            assert exc.value.status == 401

        # Deactivating the user invalidates remaining sessions immediately.
        async with write(writers) as db:
            db_user = await db.get(User, user.id)
            assert db_user is not None
            db_user.active = False

        async with writers() as db:
            with pytest.raises(ApiError) as exc:
                await verify_session(db, raw_b, now=T0 + timedelta(minutes=6))
            assert exc.value.status == 401

    async def test_touch_session_does_not_revive_expired_session(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """touch_session_last_used refuses to extend idle-expired or absolute-expired rows (F5)."""
        _, _, writers = db_pair
        user = await _add_user(writers, username="idle-bob", password="fake-session-pass-5678")

        async with write(writers) as db:
            idle_row, idle_raw = create_session(db, user, now=T0)
            abs_row, abs_raw = create_session(db, user, now=T0)

        after_idle = T0 + timedelta(days=14, hours=1)
        async with write(writers) as db:
            assert await touch_session_last_used(db, idle_row.id, now=after_idle) is False

        async with writers() as db:
            with pytest.raises(ApiError) as exc:
                await verify_session(db, idle_raw, now=after_idle + timedelta(minutes=1))
            assert exc.value.status == 401

        after_abs = T0 + timedelta(days=30, hours=1)
        async with write(writers) as db:
            assert await touch_session_last_used(db, abs_row.id, now=after_abs) is False

        async with writers() as db:
            with pytest.raises(ApiError) as exc:
                await verify_session(db, abs_raw, now=after_abs + timedelta(minutes=1))
            assert exc.value.status == 401

    async def test_raw_session_and_token_secrets_never_stored_in_sqlite(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Reading raw SQLite rows directly finds only SHA-256 hashes, never raw secrets (R6)."""
        db_path, _, writers = db_pair
        user = await _add_user(writers, username="carol", password="fake-storage-pass-9999")

        async with write(writers) as db:
            _, raw_session = create_session(db, user, now=T0)
            _, raw_token = create_personal_token(
                db, user, name="script", role="operator", scopes=["read"], now=T0
            )

        con = sqlite3.connect(db_path)
        try:
            session_rows = con.execute("SELECT * FROM sessions").fetchall()
            token_rows = con.execute("SELECT * FROM api_tokens").fetchall()
        finally:
            con.close()

        assert len(session_rows) == 1
        assert len(token_rows) == 1
        for row in session_rows:
            for col in row:
                assert raw_session not in str(col)
        assert hash_token(raw_session) in session_rows[0]

        for row in token_rows:
            for col in row:
                assert raw_token not in str(col)
        assert hash_token(raw_token) in token_rows[0]


@pytest.mark.integration
class TestApiTokensAndScopes:
    """Personal and station API tokens: expiry boundaries, scopes, demotion, revocation (R6)."""

    async def test_token_expiry_boundaries_scopes_and_demotion(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
    ) -> None:
        """Token expiry boundaries hold to the second; scopes and role ceilings enforce."""
        _, _, writers = db_pair
        admin = await _add_user(writers, username="dana", password="fake-token-pass-1111")
        operator = await _add_user(
            writers, username="erin", password="fake-token-pass-2222", role="operator"
        )
        expires = T0 + timedelta(days=7)

        async with write(writers) as db:
            # Role ceiling prevents operator from minting admin token.
            with pytest.raises(ApiError) as exc:
                create_personal_token(db, operator, name="too-high", role="admin", now=T0)
            assert exc.value.status == 403

            ro_row, ro_raw = create_personal_token(
                db,
                admin,
                name="ro-admin",
                role="admin",
                scopes=["read"],
                expires_at=expires,
                now=T0,
            )
            full_row, full_raw = create_personal_token(
                db,
                admin,
                name="full-admin",
                role="admin",
                scopes=None,
                now=T0,
            )

        async with writers() as db:
            # 1 second before expiry -> valid, read-only enforced by authorize_principal.
            p_ro = await verify_api_token(db, ro_raw, now=expires - timedelta(seconds=1))
            assert p_ro.role == "admin"
            assert p_ro.scopes == ("read",)
            assert authorize_principal(p_ro, "admin", method="GET") is p_ro
            with pytest.raises(ApiError) as ro_write_exc:
                authorize_principal(p_ro, "viewer", method="POST")
            assert ro_write_exc.value.status == 403

            # At and 1 second after expiry -> 401.
            for expired_at in (expires, expires + timedelta(seconds=1)):
                with pytest.raises(ApiError) as exp_exc:
                    await verify_api_token(db, ro_raw, now=expired_at)
                assert exp_exc.value.status == 401

            # Full-role token allows writes up to its role.
            p_full = await verify_api_token(db, full_raw, now=T0 + timedelta(days=1))
            assert p_full.scopes is None
            assert authorize_principal(p_full, "admin", method="PATCH") is p_full

        # Demoting owner immediately lowers effective token role to viewer.
        async with write(writers) as db:
            db_admin = await db.get(User, admin.id)
            assert db_admin is not None
            db_admin.role = "viewer"

        async with writers() as db:
            p_demoted = await verify_api_token(db, full_raw, now=T0 + timedelta(days=1))
            assert p_demoted.role == "viewer"
            with pytest.raises(ApiError) as demoted_exc:
                authorize_principal(p_demoted, "operator", method="GET")
            assert demoted_exc.value.status == 403

        # Revoking personal token works; station token cannot be revoked through user API.
        async with write(writers) as db:
            assert await revoke_api_token(db, full_row.id, now=T0) is True
            assert await revoke_api_token(db, full_row.id, now=T0) is False
        async with writers() as db:
            with pytest.raises(ApiError) as rev_exc:
                await verify_api_token(db, full_raw, now=T0)
            assert rev_exc.value.status == 401

        fleet_path = tmp_path / "runtime" / "api" / "fleet-agent.token"
        first_fleet = await issue_fleet_agent_token(writers, fleet_path)
        assert fleet_path.stat().st_mode & 0o777 == 0o600
        assert fleet_path.read_text(encoding="utf-8").strip() == first_fleet

        async with writers() as db:
            p_fleet = await verify_api_token(db, first_fleet, now=T0)
            assert p_fleet.owner_type == "station"
            assert p_fleet.role == "viewer"
            assert p_fleet.scopes == ("read",)
            assert p_fleet.token_id is not None

        async with write(writers) as db:
            assert p_fleet.token_id is not None
            with pytest.raises(ApiError) as station_exc:
                await revoke_api_token(db, p_fleet.token_id, now=T0)
            assert station_exc.value.status == 403

        # Re-issuing replaces the previous fleet token atomically.
        second_fleet = await issue_fleet_agent_token(writers, fleet_path)
        assert second_fleet != first_fleet
        async with writers() as db:
            with pytest.raises(ApiError):
                await verify_api_token(db, first_fleet, now=T0)
            assert (await verify_api_token(db, second_fleet, now=T0)).owner_type == "station"
        assert ro_row.id != full_row.id

    async def test_issue_fleet_token_preserves_old_token_when_dir_unwritable(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """An unwritable runtime dir must not destroy the previously working fleet token (F3)."""
        _, _, writers = db_pair
        token_dir = tmp_path / "runtime" / "api"
        token_path = token_dir / "fleet-agent.token"
        first_token = await issue_fleet_agent_token(writers, token_path, now=T0)

        if os.geteuid() == 0:
            pytest.skip("chmod 0555 does not block root writes")

        token_dir.chmod(0o555)
        try:
            with pytest.raises(OSError):
                await issue_fleet_agent_token(writers, token_path, now=T0)
        finally:
            token_dir.chmod(0o700)

        # Previous token must still be valid in SQLite and untouched on disk.
        assert token_path.read_text(encoding="utf-8").strip() == first_token
        async with writers() as db:
            principal = await verify_api_token(db, first_token, now=T0)
            assert principal.owner_type == "station"
            assert principal.role == "viewer"

    @pytest.mark.parametrize("bad_role", ["public", "superuser", ""])
    async def test_create_personal_token_rejects_non_assignable_role_with_422(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        bad_role: str,
    ) -> None:
        """Non-assignable roles such as 'public' raise 422 before hitting SQLite CHECK (F6)."""
        _, _, writers = db_pair
        admin = await _add_user(writers, username="role-adm", password="fake-role-pass-1234")

        async with write(writers) as db:
            with pytest.raises(ApiError) as exc:
                create_personal_token(db, admin, name="bad", role=bad_role, now=T0)
            assert exc.value.status == 422
            assert exc.value.code == "validation_failed"

    async def test_touch_token_last_used_refuses_revoked_and_expired_tokens(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
    ) -> None:
        """touch_token_last_used() must not stamp revoked or expired tokens (R2-F4)."""
        _, _, writers = db_pair
        user = await _add_user(writers, username="touch-tok", password="fake-touch-pass-1234")

        async with write(writers) as db:
            revoked_row, _ = create_personal_token(db, user, name="rev", role="viewer", now=T0)
            expired_row, _ = create_personal_token(
                db, user, name="exp", role="viewer", expires_at=T0 + timedelta(hours=1), now=T0
            )
            await db.flush()
            assert await revoke_api_token(db, revoked_row.id, now=T0 + timedelta(minutes=10))

        after_both = T0 + timedelta(hours=2)
        async with write(writers) as db:
            assert await touch_token_last_used(db, revoked_row.id, now=after_both) is False
            assert await touch_token_last_used(db, expired_row.id, now=after_both) is False

        async with writers() as db:
            rev_db = await db.get(ApiToken, revoked_row.id)
            exp_db = await db.get(ApiToken, expired_row.id)
            assert rev_db is not None and rev_db.last_used_at is None
            assert exp_db is not None and exp_db.last_used_at is None

    async def test_issue_fleet_token_preserves_old_token_when_replace_fails(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If os.replace fails (e.g. EBUSY), SQLite rolls back and keeps the prior token (R2-F8)."""
        _, _, writers = db_pair
        token_dir = tmp_path / "runtime" / "api"
        token_path = token_dir / "fleet-agent.token"
        first_token = await issue_fleet_agent_token(writers, token_path, now=T0)

        def _fail_replace(_src: object, _dst: object) -> None:
            raise OSError(errno.EBUSY, "Device or resource busy")

        monkeypatch.setattr(os, "replace", _fail_replace)
        with pytest.raises(OSError, match="Device or resource busy"):
            await issue_fleet_agent_token(writers, token_path, now=T0)

        assert token_path.read_text(encoding="utf-8").strip() == first_token
        assert list(token_dir.glob(".token.*")) == []
        async with writers() as db:
            principal = await verify_api_token(db, first_token, now=T0)
            assert principal.owner_type == "station"
            assert principal.role == "viewer"

    async def test_concurrent_issue_fleet_token_keeps_disk_and_sqlite_matching(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Concurrent issue_fleet_agent_token calls never leave stale secret on disk (R2-F8)."""
        _, _, writers = db_pair
        token_path = tmp_path / "runtime" / "api" / "fleet-agent.token"

        real_write = auth_tokens.write
        first_exited = asyncio.Event()
        second_finished = asyncio.Event()
        calls = 0

        @contextlib.asynccontextmanager
        async def _staggered_write(
            factory: async_sessionmaker[AsyncSession],
        ) -> AsyncGenerator[AsyncSession]:
            nonlocal calls
            calls += 1
            call_num = calls
            async with real_write(factory) as db:
                yield db
            if call_num == 1:
                first_exited.set()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(second_finished.wait(), timeout=0.2)
            else:
                second_finished.set()

        monkeypatch.setattr(auth_tokens, "write", _staggered_write)

        async def _second() -> str:
            await first_exited.wait()
            return await issue_fleet_agent_token(writers, token_path, now=T0)

        tok_a, tok_b = await asyncio.gather(
            issue_fleet_agent_token(writers, token_path, now=T0),
            _second(),
        )
        assert tok_a != tok_b

        # Whatever token sits on disk MUST verify against SQLite!
        on_disk = token_path.read_text(encoding="utf-8").strip()
        async with writers() as db:
            principal = await verify_api_token(db, on_disk, now=T0)
            assert principal.owner_type == "station"
            assert principal.role == "viewer"

    async def test_create_personal_token_enforces_name_max_length_and_active_owner(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
    ) -> None:
        """create_personal_token refuses names > 100 chars and inactive owners (Review F5)."""
        _, _, writers = db_pair
        active_user = await _add_user(
            writers,
            username="tok_active",
            password="fake-token-owner-pass-2026",
            role="operator",
            active=True,
        )
        inactive_user = await _add_user(
            writers,
            username="tok_inactive",
            password="fake-token-owner-pass-2026",
            role="operator",
            active=False,
        )

        async with write(writers) as db:
            # Exact 100-char boundary passes.
            row, _ = create_personal_token(db, active_user, name="x" * 100, role="viewer", now=T0)
            assert len(row.name) == 100

            # 101-char name is refused with 422 validation_failed (/name, too_long).
            with pytest.raises(ApiError) as long_exc:
                create_personal_token(db, active_user, name="x" * 101, role="viewer", now=T0)
            assert long_exc.value.status == 422
            assert long_exc.value.code == "validation_failed"
            assert long_exc.value.errors
            assert (long_exc.value.errors[0].pointer, long_exc.value.errors[0].code) == (
                "/name",
                "too_long",
            )

            # Inactive owner is refused with 403 forbidden.
            with pytest.raises(ApiError) as inactive_exc:
                create_personal_token(db, inactive_user, name="valid-name", role="viewer", now=T0)
            assert inactive_exc.value.status == 403
            assert inactive_exc.value.code == "forbidden"

    async def test_create_personal_token_rejects_naive_expires_at_with_422(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """A timezone-naive expires_at raises ApiError(422) on /expires_at, never TypeError."""
        _, _, writers = db_pair
        admin = await _add_user(writers, username="alice", password="fake-password-123456")

        async with write(writers) as db:
            with pytest.raises(ApiError) as naive_exc:
                create_personal_token(
                    db,
                    admin,
                    name="naive-expiry",
                    role="viewer",
                    expires_at=datetime(2027, 1, 1, 0, 0, 0),
                    now=T0,
                )
            assert naive_exc.value.status == 422
            assert naive_exc.value.code == "validation_failed"
            assert naive_exc.value.errors is not None
            assert naive_exc.value.errors[0].pointer == "/expires_at"

            row, raw = create_personal_token(
                db,
                admin,
                name="aware-expiry",
                role="viewer",
                expires_at=T0 + timedelta(days=1),
                now=T0,
            )
            assert row.expires_at == T0 + timedelta(days=1)
            assert raw.startswith("sst_")


@pytest.mark.integration
class TestPasswordChangeAndResetAtomicity:
    """Password change/reset revokes sessions AND personal tokens in one tx (B1-F8, R6)."""

    async def test_change_password_revokes_sessions_and_personal_tokens_in_one_tx(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
    ) -> None:
        """Self-service password change uses exactly one BEGIN IMMEDIATE and revokes tokens."""
        _, engine, writers = db_pair
        user = await _add_user(writers, username="frank", password="old-fake-password-1234")
        fleet_secret = await issue_fleet_agent_token(writers, tmp_path / "fleet.token")

        async with write(writers) as db:
            s_keep, raw_keep = create_session(db, user, now=T0)
            _, raw_other = create_session(db, user, now=T0)
            _, raw_tok_full = create_personal_token(db, user, name="cli", role="admin", now=T0)
            _, raw_tok_ro = create_personal_token(
                db, user, name="dash", role="admin", scopes=["read"], now=T0
            )

        begin_immediate_count = 0

        def count_writes(
            _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _execmany: bool
        ) -> None:
            nonlocal begin_immediate_count
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_immediate_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", count_writes)
        try:
            revoked_sessions, revoked_tokens = await change_user_password(
                writers,
                user_id=user.id,
                current_password="old-fake-password-1234",
                new_password="new-fake-password-5678",
                keep_session_id=s_keep.id,
                client_ip="192.0.2.5",
                request_id="req-change-1",
                now=T0 + timedelta(minutes=5),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count_writes)

        # Fails if password update and session/token revocation ran in two transactions.
        assert begin_immediate_count == 1
        assert revoked_sessions == 1
        assert revoked_tokens == 2

        async with writers() as db:
            refreshed = await db.get(User, user.id)
            assert refreshed is not None
            assert await verify_password(refreshed.password_hash, "new-fake-password-5678") is True
            assert await verify_password(refreshed.password_hash, "old-fake-password-1234") is False

            # Current session kept; other session and ALL personal tokens revoked.
            assert (await verify_session(db, raw_keep, now=T0 + timedelta(minutes=6))).user_id == (
                user.id
            )
            with pytest.raises(ApiError):
                await verify_session(db, raw_other, now=T0 + timedelta(minutes=6))
            for raw_tok in (raw_tok_full, raw_tok_ro):
                with pytest.raises(ApiError):
                    await verify_api_token(db, raw_tok, now=T0 + timedelta(minutes=6))

            # Station-owned fleet-agent token is untouched.
            assert (
                await verify_api_token(db, fleet_secret, now=T0 + timedelta(minutes=6))
            ).owner_type == "station"

            audits = (
                (
                    await db.execute(
                        select(AuditLog).where(AuditLog.action == "auth.password_changed")
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 1
            assert audits[0].outcome == "success"

    async def test_change_password_rolls_back_whole_when_token_revocation_fails(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Aborting mid-transaction on api_tokens rolls back the password update too (R6)."""
        db_path, _, writers = db_pair
        user = await _add_user(writers, username="grace", password="old-atomic-pass-1234")
        old_hash = user.password_hash

        async with write(writers) as db:
            _, raw_other = create_session(db, user, now=T0)
            _, raw_tok = create_personal_token(db, user, name="script", role="admin", now=T0)

        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_token_revoke BEFORE UPDATE ON api_tokens "
                "BEGIN SELECT RAISE(ABORT, 'injected token revocation failure'); END"
            )
            con.commit()
        finally:
            con.close()

        with pytest.raises(DatabaseError, match="injected token revocation failure"):
            await change_user_password(
                writers,
                user_id=user.id,
                current_password="old-atomic-pass-1234",
                new_password="new-atomic-pass-5678",
                now=T0 + timedelta(minutes=5),
            )

        con = sqlite3.connect(db_path)
        try:
            con.execute("DROP TRIGGER fail_token_revoke")
            con.commit()
        finally:
            con.close()

        # If password update had been a separate transaction, password_hash would have changed!
        async with writers() as db:
            refreshed = await db.get(User, user.id)
            assert refreshed is not None
            assert refreshed.password_hash == old_hash
            assert (await verify_session(db, raw_other, now=T0 + timedelta(minutes=6))).user_id == (
                user.id
            )
            assert (await verify_api_token(db, raw_tok, now=T0 + timedelta(minutes=6))).user_id == (
                user.id
            )

    async def test_reset_password_revokes_all_sessions_and_tokens_atomically(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
    ) -> None:
        """Admin password reset revokes every session and personal token in one tx (B1-F8)."""
        db_path, engine, writers = db_pair
        admin = await _add_user(writers, username="admin1", password="fake-admin-pass-1234")
        target = await _add_user(
            writers, username="heidi", password="old-target-pass-1234", role="operator"
        )
        fleet_secret = await issue_fleet_agent_token(writers, tmp_path / "fleet.token")

        async with write(writers) as db:
            _, raw_s1 = create_session(db, target, now=T0)
            _, raw_s2 = create_session(db, target, now=T0)
            _, raw_tok = create_personal_token(db, target, name="sync", role="operator", now=T0)

        actor = Principal(
            kind="session",
            role="admin",
            owner_type="user",
            user_id=admin.id,
            username=admin.username,
            session_id=None,
        )

        # First prove rollback atomicity via SQLite trigger on api_tokens.
        old_target_hash = target.password_hash
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_reset_token BEFORE UPDATE ON api_tokens "
                "BEGIN SELECT RAISE(ABORT, 'injected reset failure'); END"
            )
            con.commit()
        finally:
            con.close()

        with pytest.raises(DatabaseError, match="injected reset failure"):
            await reset_user_password(
                writers,
                user_id=target.id,
                new_password="new-target-pass-5678",
                actor=actor,
                now=T0 + timedelta(minutes=5),
            )

        con = sqlite3.connect(db_path)
        try:
            con.execute("DROP TRIGGER fail_reset_token")
            con.commit()
        finally:
            con.close()

        async with writers() as db:
            refreshed = await db.get(User, target.id)
            assert refreshed is not None
            assert refreshed.password_hash == old_target_hash

        # Now run cleanly and assert exactly ONE BEGIN IMMEDIATE transaction.
        begin_immediate_count = 0

        def count_writes(
            _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _execmany: bool
        ) -> None:
            nonlocal begin_immediate_count
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_immediate_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", count_writes)
        try:
            revoked_sessions, revoked_tokens = await reset_user_password(
                writers,
                user_id=target.id,
                new_password="new-target-pass-5678",
                actor=actor,
                client_ip="192.0.2.9",
                request_id="req-reset-1",
                now=T0 + timedelta(minutes=10),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count_writes)

        assert begin_immediate_count == 1
        assert revoked_sessions == 2
        assert revoked_tokens == 1

        async with writers() as db:
            refreshed = await db.get(User, target.id)
            assert refreshed is not None
            assert await verify_password(refreshed.password_hash, "new-target-pass-5678") is True
            for raw_s in (raw_s1, raw_s2):
                with pytest.raises(ApiError):
                    await verify_session(db, raw_s, now=T0 + timedelta(minutes=11))
            with pytest.raises(ApiError):
                await verify_api_token(db, raw_tok, now=T0 + timedelta(minutes=11))
            assert (
                await verify_api_token(db, fleet_secret, now=T0 + timedelta(minutes=11))
            ).owner_type == "station"
            audits = (
                (await db.execute(select(AuditLog).where(AuditLog.action == "user.password_reset")))
                .scalars()
                .all()
            )
            assert len(audits) == 1
            assert audits[0].target_id == str(target.id)

    async def test_reset_password_refuses_non_admin_or_token_actor(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """reset_user_password enforces admin interactive-session authorization itself (F4)."""
        _, _, writers = db_pair
        target = await _add_user(writers, username="target-adm", password="old-target-pass-1234")
        old_hash = target.password_hash

        viewer_session = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=target.id,
            username="viewer1",
        )
        admin_token = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=target.id,
            username="target-adm",
            token_name="script",
            scopes=None,
        )
        admin_ro_token = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=target.id,
            username="target-adm",
            token_name="ro-script",
            scopes=("read",),
        )

        with pytest.raises(ApiError) as viewer_exc:
            await reset_user_password(
                writers,
                user_id=target.id,
                new_password="unauthorized-reset-pass-1234",
                actor=viewer_session,
                now=T0,
            )
        assert viewer_exc.value.status == 403
        assert viewer_exc.value.code == "forbidden"

        for tok_actor in (admin_token, admin_ro_token):
            with pytest.raises(ApiError) as tok_exc:
                await reset_user_password(
                    writers,
                    user_id=target.id,
                    new_password="unauthorized-reset-pass-1234",
                    actor=tok_actor,
                    now=T0,
                )
            assert tok_exc.value.status == 403
            assert tok_exc.value.code == "session_required"

        async with writers() as db:
            refreshed = await db.get(User, target.id)
            assert refreshed is not None
            assert refreshed.password_hash == old_hash

    async def test_change_and_reset_password_revoke_trusted_devices_in_same_tx(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Both password change and admin reset delete the user's trusted_devices atomically."""
        db_path, engine, writers = db_pair
        admin_pw = f"pw-{secrets.token_hex(12)}"
        target_pw1 = f"pw-{secrets.token_hex(12)}"
        target_pw2 = f"pw-{secrets.token_hex(12)}"
        target_pw3 = f"pw-{secrets.token_hex(12)}"
        admin = await _add_user(writers, username="adm-td", password=admin_pw, role="admin")
        target = await _add_user(writers, username="usr-td", password=target_pw1, role="operator")

        async with write(writers) as db:
            _, admin_dev = await issue_trusted_device(db, admin.id, now=T0)
            _, target_dev1 = await issue_trusted_device(db, target.id, now=T0)
            _, target_dev2 = await issue_trusted_device(db, target.id, now=T0)

        # 1. Trigger abort on trusted_devices rolls back change_user_password completely.
        old_hash = target.password_hash
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_td_change BEFORE DELETE ON trusted_devices "
                "BEGIN SELECT RAISE(ABORT, 'injected td change failure'); END"
            )
            con.commit()
        finally:
            con.close()

        try:
            with pytest.raises(DatabaseError, match="injected td change failure"):
                await change_user_password(
                    writers,
                    user_id=target.id,
                    current_password=target_pw1,
                    new_password=target_pw2,
                    now=T0 + timedelta(minutes=1),
                )
        finally:
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER IF EXISTS fail_td_change")
                con.commit()
            finally:
                con.close()

        async with writers() as db:
            refreshed = await db.get(User, target.id)
            assert refreshed is not None
            assert refreshed.password_hash == old_hash
            assert await verify_trusted_device(db, target_dev1, target.id, now=T0) is not None

        # 2. Clean change_user_password revokes target's devices in 1 BEGIN IMMEDIATE tx.
        begin_count = 0

        def _count_tx(
            _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _execmany: bool
        ) -> None:
            nonlocal begin_count
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", _count_tx)
        try:
            await change_user_password(
                writers,
                user_id=target.id,
                current_password=target_pw1,
                new_password=target_pw2,
                now=T0 + timedelta(minutes=2),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_tx)

        assert begin_count == 1
        async with writers() as db:
            assert await verify_trusted_device(db, target_dev1, target.id, now=T0) is None
            assert await verify_trusted_device(db, target_dev2, target.id, now=T0) is None
            assert await verify_trusted_device(db, admin_dev, admin.id, now=T0) is not None

            # Issue another device for target, then verify reset_user_password revokes it too.
            _, target_dev3 = await issue_trusted_device(db, target.id, now=T0)
            await db.commit()

        actor = Principal(
            kind="session",
            role="admin",
            owner_type="user",
            user_id=admin.id,
            username=admin.username,
            session_id=None,
        )
        begin_count = 0
        event.listen(engine.sync_engine, "before_cursor_execute", _count_tx)
        try:
            await reset_user_password(
                writers,
                user_id=target.id,
                new_password=target_pw3,
                actor=actor,
                now=T0 + timedelta(minutes=3),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_tx)

        assert begin_count == 1
        async with writers() as db:
            assert await verify_trusted_device(db, target_dev3, target.id, now=T0) is None
            assert await verify_trusted_device(db, admin_dev, admin.id, now=T0) is not None
