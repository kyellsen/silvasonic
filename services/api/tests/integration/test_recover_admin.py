"""Integration tests for station-local admin recovery CLI on real SQLite files (R4, B1-F2)."""

from __future__ import annotations

import errno
import io
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog.testing
from silvasonic.api import recover_admin
from silvasonic.api.auth.crypto import hash_password, verify_password
from silvasonic.api.auth.sessions import create_session, verify_session
from silvasonic.api.auth.setup import (
    claim_station,
    create_setup_code_file,
    normalize_setup_code,
)
from silvasonic.api.auth.throttle import (
    acquire_login_throttle,
    acquire_setup_throttle,
    issue_trusted_device,
    verify_trusted_device,
)
from silvasonic.api.auth.tokens import (
    create_personal_token,
    issue_fleet_agent_token,
    verify_api_token,
)
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.system import User
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate, migrations
from silvasonic.core.database.session import BUSY_TIMEOUT_MS, create_station_engine
from sqlalchemy import update
from sqlalchemy.engine.base import RootTransaction
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
async def db_pair(
    tmp_path: Path,
) -> AsyncIterator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """A fresh station SQLite file at schema v4 and writable async session factory."""
    db_path = tmp_path / "station.db"
    engine = create_station_engine(db_path)
    writers = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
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
class TestRecoverAdminIssueSetupCode:
    """Recovery mode 1: issue a fresh setup code when no active admin exists (S-4, R4)."""

    async def test_issues_setup_code_prints_writes_audit_and_allows_claim(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Works with no active admin (even if a viewer or inactive admin exists)."""
        db_path, _, writers = db_pair
        await _add_user(
            writers, username="viewer1", password="fake-viewer-pass-1234", role="viewer"
        )
        await _add_user(
            writers, username="inactive-adm", password="fake-old-admin-1234", active=False
        )
        code_path = tmp_path / "auth" / "setup.code"

        with structlog.testing.capture_logs() as captured:
            rc = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "issue-setup-code",
                    "--setup-code-path",
                    str(code_path),
                ]
            )

        assert rc == recover_admin.EXIT_OK
        out = capsys.readouterr().out
        assert code_path.is_file()
        assert stat.S_IMODE(code_path.stat().st_mode) == 0o600
        code = code_path.read_text(encoding="utf-8").strip()
        assert code in out
        assert str(code_path) in out

        # Setup code must never appear in structlog or in audit_log.
        for event in captured:
            assert code not in repr(event)
            assert normalize_setup_code(code) not in repr(event)

        con = sqlite3.connect(db_path)
        try:
            rows = con.execute(
                "SELECT actor_type, actor_name, action, outcome, changes "
                "FROM audit_log WHERE action = 'auth.recovery_setup_code_issued'"
            ).fetchall()
        finally:
            con.close()

        assert len(rows) == 1
        actor_type, actor_name, action, outcome, changes_raw = rows[0]
        assert (actor_type, actor_name, action, outcome) == (
            "system",
            "recover_admin",
            "auth.recovery_setup_code_issued",
            "success",
        )
        assert code not in (changes_raw or "")
        assert normalize_setup_code(code) not in (changes_raw or "")

        # Refuses overwriting existing code file unless --replace is explicit.
        rc_exists = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ]
        )
        assert rc_exists == recover_admin.EXIT_FAILED
        assert code_path.read_text(encoding="utf-8").strip() == code

        # Explicit --replace rotates the code file atomically with mode 0600.
        rc_replace = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
                "--replace",
            ]
        )
        assert rc_replace == recover_admin.EXIT_OK
        new_code = code_path.read_text(encoding="utf-8").strip()
        assert new_code != code
        assert stat.S_IMODE(code_path.stat().st_mode) == 0o600

        # The issued code successfully claims the station.
        claimed = await claim_station(
            writers,
            setup_code=new_code,
            setup_code_path=code_path,
            username="recovered-admin",
            password="fake-recovered-pass-1234",
            now=T0,
        )
        assert claimed.user.role == "admin"

    async def test_issue_setup_code_ignores_invalid_unrelated_trusted_proxies_env(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A typo in SILVASONIC_API_TRUSTED_PROXIES must not crash recover_admin (L-4)."""
        db_path, _, _ = db_pair
        code_path = tmp_path / "recovery-bad-proxy.code"
        monkeypatch.setenv("SILVASONIC_API_SETUP_CODE_PATH", str(code_path))
        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "bad")

        rc = recover_admin.main(["--database", str(db_path), "issue-setup-code"])
        assert rc == recover_admin.EXIT_OK
        out = capsys.readouterr().out
        assert code_path.is_file()
        assert code_path.read_text(encoding="utf-8").strip() in out

    async def test_refuses_to_issue_setup_code_when_active_admin_exists(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Mode 1 refuses when an active administrator already exists."""
        db_path, _, writers = db_pair
        await _add_user(writers, username="alice", password="fake-alice-pass-1234", role="admin")
        code_path = tmp_path / "setup.code"

        rc = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ]
        )
        assert rc == recover_admin.EXIT_FAILED
        assert not code_path.exists()
        assert "active administrator" in capsys.readouterr().err.lower()

    async def test_issue_setup_code_subprocess_stdout_has_no_structlog_line(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Real subprocess invocation keeps structlog lines off stdout (F1)."""
        db_path, _, _ = db_pair
        code_path = tmp_path / "sub_recover.code"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "silvasonic.api.recover_admin",
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        assert proc.returncode == recover_admin.EXIT_OK, proc.stderr
        stored = code_path.read_text(encoding="utf-8").strip()
        assert "auth.setup_code_created" not in proc.stdout
        assert proc.stdout.splitlines()[-1].strip() == stored
        assert stored not in proc.stderr

    async def test_issue_setup_code_allows_recovery_when_only_legacy_non_argon2id_admin_exists(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """An active admin without an $argon2id$ hash cannot sign in, so recovery proceeds (L-2)."""
        db_path, _, writers = db_pair
        async with write(writers) as db:
            db.add(
                User(
                    username="legacy-admin",
                    password_hash="$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                    role="admin",
                    active=True,
                    created_at=T0,
                    updated_at=T0,
                )
            )
        code_path = tmp_path / "legacy_recovery.code"
        rc = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ]
        )
        assert rc == recover_admin.EXIT_OK
        assert code_path.is_file()

    async def test_issue_setup_code_clears_setup_throttle_rows_in_same_tx(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Issuing a recovery setup code clears __setup__ throttle rows atomically (L-3 / M8)."""
        db_path, _, writers = db_pair
        # Saturate the setup per-IP throttle (20 attempts) AND record an unrelated login throttle.
        for _ in range(20):
            await acquire_setup_throttle(writers, client_ip="192.0.2.50", now=T0)
        with pytest.raises(ApiError) as blocked_exc:
            await acquire_setup_throttle(writers, client_ip="192.0.2.50", now=T0)
        assert blocked_exc.value.status == 429

        await acquire_login_throttle(
            writers, username="unrelated-user", client_ip="192.0.2.99", now=T0
        )

        # If the recovery transaction fails (audit trigger abort), setup throttle rows stay intact.
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_setup_audit BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'injected setup audit failure'); END"
            )
            con.commit()
        finally:
            con.close()

        code_path = tmp_path / "cleared.code"
        try:
            rc_fail = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "issue-setup-code",
                    "--setup-code-path",
                    str(code_path),
                ]
            )
        finally:
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER IF EXISTS fail_setup_audit")
                con.commit()
            finally:
                con.close()
        assert rc_fail == recover_admin.EXIT_FAILED
        with pytest.raises(ApiError) as still_blocked:
            await acquire_setup_throttle(writers, client_ip="192.0.2.50", now=T0)
        assert still_blocked.value.status == 429

        # Clean run clears all __setup__ rows while keeping login account/ip rows intact.
        rc_ok = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ]
        )
        assert rc_ok == recover_admin.EXIT_OK

        # Owner can claim immediately from the previously throttled IP.
        await acquire_setup_throttle(writers, client_ip="192.0.2.50", now=T0)

        con = sqlite3.connect(db_path)
        try:
            scopes = {row[0] for row in con.execute("SELECT scope FROM auth_throttle").fetchall()}
        finally:
            con.close()
        assert {"account", "ip"} <= scopes


@pytest.mark.integration
class TestRecoverAdminResetPassword:
    """Recovery mode 2: reset a named admin's password and revoke sessions + tokens (S-4, R4)."""

    async def test_resets_password_revokes_sessions_and_tokens_and_writes_audit(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Resets admin password, revokes all their sessions/tokens, keeps others + fleet token."""
        db_path, _, writers = db_pair
        admin = await _add_user(writers, username="alice", password="old-alice-pass-1234")
        other = await _add_user(
            writers, username="bob", password="old-bob-pass-1234", role="operator"
        )
        fleet_secret = await issue_fleet_agent_token(writers, tmp_path / "fleet.token")

        async with write(writers) as db:
            _, alice_s1 = create_session(db, admin, now=T0)
            _, alice_s2 = create_session(db, admin, now=T0)
            _, alice_t1 = create_personal_token(db, admin, name="cli", role="admin", now=T0)
            _, alice_t2 = create_personal_token(
                db, admin, name="ro", role="admin", scopes=["read"], now=T0
            )
            _, bob_s = create_session(db, other, now=T0)
            _, bob_t = create_personal_token(db, other, name="bob-cli", role="operator", now=T0)

        new_password = "new-recovered-admin-pass-2026"
        monkeypatch.setattr("sys.stdin", io.StringIO(new_password + "\n"))

        rc = recover_admin.main(
            [
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "alice",
                "--password-stdin",
            ]
        )
        assert rc == recover_admin.EXIT_OK
        out = capsys.readouterr().out
        assert "alice" in out
        assert "2 session" in out
        assert "2 personal token" in out
        assert new_password not in out

        async with writers() as db:
            refreshed = await db.get(User, admin.id)
            assert refreshed is not None
            assert await verify_password(refreshed.password_hash, new_password) is True
            assert await verify_password(refreshed.password_hash, "old-alice-pass-1234") is False

            # Alice's sessions and personal tokens are ALL revoked.
            for raw_s in (alice_s1, alice_s2):
                with pytest.raises(ApiError):
                    await verify_session(db, raw_s, now=T0)
            for raw_t in (alice_t1, alice_t2):
                with pytest.raises(ApiError):
                    await verify_api_token(db, raw_t, now=T0)

            # Bob's credentials and station fleet token are untouched.
            assert (await verify_session(db, bob_s, now=T0)).username == "bob"
            assert (await verify_api_token(db, bob_t, now=T0)).username == "bob"
            assert (await verify_api_token(db, fleet_secret, now=T0)).owner_type == "station"

        # Audit row records recovery without leaking password or hash.
        con = sqlite3.connect(db_path)
        try:
            rows = con.execute(
                "SELECT actor_type, actor_name, action, target_type, target_id, outcome, changes "
                "FROM audit_log WHERE action = 'auth.recovery_password_reset'"
            ).fetchall()
        finally:
            con.close()

        assert len(rows) == 1
        actor_type, actor_name, action, target_type, target_id, outcome, changes_raw = rows[0]
        assert (actor_type, actor_name, action, target_type, target_id, outcome) == (
            "system",
            "recover_admin",
            "auth.recovery_password_reset",
            "user",
            str(admin.id),
            "success",
        )
        changes = json.loads(changes_raw)
        assert changes == {
            "username": "alice",
            "sessions_revoked": 2,
            "tokens_revoked": 2,
            "trusted_devices_revoked": 0,
        }
        assert new_password not in changes_raw

    async def test_reset_password_revokes_trusted_devices_atomically(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """reset-password deletes the admin's trusted_devices in the same tx (R2.7)."""
        db_path, _, writers = db_pair
        admin = await _add_user(writers, username="alice", password=f"pw-{secrets.token_hex(12)}")
        other = await _add_user(
            writers, username="bob", password=f"pw-{secrets.token_hex(12)}", role="operator"
        )

        async with write(writers) as db:
            _, alice_dev1 = await issue_trusted_device(db, admin.id, now=T0)
            _, alice_dev2 = await issue_trusted_device(db, admin.id, now=T0)
            _, bob_dev = await issue_trusted_device(db, other.id, now=T0)

        # Verify rollback atomicity when a trigger aborts DELETE ON trusted_devices.
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_td_delete BEFORE DELETE ON trusted_devices "
                "BEGIN SELECT RAISE(ABORT, 'injected trusted_devices failure'); END"
            )
            con.commit()
        finally:
            con.close()

        new_password = f"pw-{secrets.token_hex(12)}"
        monkeypatch.setattr("sys.stdin", io.StringIO(new_password + "\n"))
        try:
            rc_fail = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "alice",
                    "--password-stdin",
                ]
            )
        finally:
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER IF EXISTS fail_td_delete")
                con.commit()
            finally:
                con.close()
        assert rc_fail == recover_admin.EXIT_FAILED

        async with writers() as db:
            assert await verify_trusted_device(db, alice_dev1, admin.id, now=T0) is not None
            assert await verify_trusted_device(db, alice_dev2, admin.id, now=T0) is not None

        # Clean run revokes Alice's trusted devices and leaves Bob's untouched.
        monkeypatch.setattr("sys.stdin", io.StringIO(new_password + "\n"))
        rc_ok = recover_admin.main(
            [
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "alice",
                "--password-stdin",
            ]
        )
        assert rc_ok == recover_admin.EXIT_OK

        async with writers() as db:
            assert await verify_trusted_device(db, alice_dev1, admin.id, now=T0) is None
            assert await verify_trusted_device(db, alice_dev2, admin.id, now=T0) is None
            assert await verify_trusted_device(db, bob_dev, other.id, now=T0) is not None

    async def test_lone_surrogate_inputs_exit_usage_without_traceback(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Lone UTF-16 surrogates and invalid UTF-8 bytes exit with code 2 cleanly (R1.1)."""
        db_path, _, writers = db_pair
        original_pw = f"pw-{secrets.token_hex(12)}"
        admin = await _add_user(writers, username="alice", password=original_pw)

        # 1. Lone surrogate in password via stdin -> EXIT_USAGE (2), no traceback.
        bad_pw = f"pw-{secrets.token_hex(8)}-\ud800-tail"
        monkeypatch.setattr("sys.stdin", io.StringIO(bad_pw + "\n"))
        rc_pw = recover_admin.main(
            [
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "alice",
                "--password-stdin",
            ]
        )
        err_pw = capsys.readouterr().err
        assert rc_pw == recover_admin.EXIT_USAGE
        assert "Traceback" not in err_pw
        assert err_pw.strip() != ""

        # 2. Lone surrogate in --username -> EXIT_USAGE (2), no traceback.
        monkeypatch.setattr("sys.stdin", io.StringIO(f"pw-{secrets.token_hex(12)}\n"))
        rc_user = recover_admin.main(
            [
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "alice\udc80",
                "--password-stdin",
            ]
        )
        err_user = capsys.readouterr().err
        assert rc_user == recover_admin.EXIT_USAGE
        assert "Traceback" not in err_user

        # 3. Subprocess with raw non-UTF-8 bytes on stdin -> exit 2, no traceback.
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "silvasonic.api.recover_admin",
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "alice",
                "--password-stdin",
            ],
            input=secrets.token_hex(8).encode("ascii") + b"\x80\xff" + b"\n",
            capture_output=True,
            env=dict(os.environ),
            check=False,
        )
        assert proc.returncode == recover_admin.EXIT_USAGE
        assert b"Traceback" not in proc.stderr

        # Password hash was untouched across all rejected attempts.
        async with writers() as db:
            refreshed = await db.get(User, admin.id)
            assert refreshed is not None
            assert await verify_password(refreshed.password_hash, original_pw) is True

    async def test_refuses_non_admin_unknown_user_and_weak_password(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Mode 2 refuses unknown users, non-admins, inactive admins and weak passwords."""
        db_path, _, writers = db_pair
        await _add_user(writers, username="alice", password="fake-alice-pass-1234", role="admin")
        await _add_user(writers, username="op", password="fake-op-pass-1234", role="operator")
        await _add_user(
            writers, username="disabled", password="fake-disabled-pass-1234", active=False
        )

        # Non-admin refused.
        monkeypatch.setattr("sys.stdin", io.StringIO("valid-new-passphrase-2026\n"))
        assert (
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "op",
                    "--password-stdin",
                ]
            )
            == recover_admin.EXIT_FAILED
        )

        # Unknown user refused.
        monkeypatch.setattr("sys.stdin", io.StringIO("valid-new-passphrase-2026\n"))
        assert (
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "nobody",
                    "--password-stdin",
                ]
            )
            == recover_admin.EXIT_FAILED
        )

        # Weak password refused.
        monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
        assert (
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "alice",
                    "--password-stdin",
                ]
            )
            == recover_admin.EXIT_FAILED
        )

        # Inactive admin refused unless --reactivate is explicit.
        monkeypatch.setattr("sys.stdin", io.StringIO("valid-new-passphrase-2026\n"))
        assert (
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "disabled",
                    "--password-stdin",
                ]
            )
            == recover_admin.EXIT_FAILED
        )

        monkeypatch.setattr("sys.stdin", io.StringIO("valid-new-passphrase-2026\n"))
        assert (
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "disabled",
                    "--password-stdin",
                    "--reactivate",
                ]
            )
            == recover_admin.EXIT_OK
        )

    @pytest.mark.parametrize(
        ("step_name", "trigger_sql", "expected_msg"),
        [
            (
                "sessions_delete",
                "CREATE TRIGGER fail_reset BEFORE DELETE ON sessions "
                "BEGIN SELECT RAISE(ABORT, 'injected sessions failure'); END",
                "injected sessions failure",
            ),
            (
                "tokens_update",
                "CREATE TRIGGER fail_reset BEFORE UPDATE ON api_tokens "
                "BEGIN SELECT RAISE(ABORT, 'injected tokens failure'); END",
                "injected tokens failure",
            ),
            (
                "audit_insert",
                "CREATE TRIGGER fail_reset BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END",
                "injected audit failure",
            ),
        ],
    )
    async def test_reset_password_rolls_back_all_writes_on_failure_at_each_step(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        step_name: str,
        trigger_sql: str,
        expected_msg: str,
    ) -> None:
        """All four reset-password writes share one BEGIN IMMEDIATE transaction (M-1)."""
        db_path, _, writers = db_pair
        old_password = "old-alice-pass-1234"
        new_password = "new-recovered-admin-pass-2026"
        admin = await _add_user(writers, username="alice", password=old_password)
        original_hash = admin.password_hash

        async with write(writers) as db:
            _, alice_session = create_session(db, admin, now=T0)
            _, alice_token = create_personal_token(db, admin, name="cli", role="admin", now=T0)

        con = sqlite3.connect(db_path)
        try:
            con.execute(trigger_sql)
            con.commit()
        finally:
            con.close()

        tx_events: list[str] = []
        real_open = recover_admin._open_for_recovery

        def _tracing_open(database: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
            conn = real_open(database, lock_timeout_s=lock_timeout_s)

            def _trace(sql: str) -> None:
                upper = sql.strip().upper()
                if upper in {"BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"}:
                    tx_events.append(upper)

            conn.set_trace_callback(_trace)
            return conn

        monkeypatch.setattr(recover_admin, "_open_for_recovery", _tracing_open)
        monkeypatch.setattr("sys.stdin", io.StringIO(new_password + "\n"))

        try:
            rc = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "reset-password",
                    "--username",
                    "alice",
                    "--password-stdin",
                ]
            )
        finally:
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER IF EXISTS fail_reset")
                con.commit()
            finally:
                con.close()

        assert rc == recover_admin.EXIT_FAILED, step_name
        assert expected_msg in capsys.readouterr().err

        async with writers() as db:
            refreshed = await db.get(User, admin.id)
            assert refreshed is not None
            assert refreshed.password_hash == original_hash
            assert await verify_password(refreshed.password_hash, old_password) is True
            assert await verify_password(refreshed.password_hash, new_password) is False
            assert (await verify_session(db, alice_session, now=T0)).username == "alice"
            assert (await verify_api_token(db, alice_token, now=T0)).username == "alice"

        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
            assert (
                con.execute("SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NULL").fetchone()[
                    0
                ]
                == 1
            )
        finally:
            con.close()

        assert tx_events.count("BEGIN IMMEDIATE") == 1, tx_events
        assert tx_events.count("COMMIT") == 0, tx_events


@pytest.mark.integration
class TestRecoverAdminLockAndSchemaGuards:
    """Refuses cleanly when write lock is held or schema version does not match (S-4, R4)."""

    async def test_both_modes_refuse_when_database_write_lock_is_held(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A held BEGIN IMMEDIATE lock causes EXIT_LOCKED without mutating disk or DB."""
        db_path, _, writers = db_pair
        await _add_user(writers, username="alice", password="fake-alice-pass-1234", role="admin")
        code_path = tmp_path / "locked_setup.code"

        blocker = sqlite3.connect(db_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")

            rc_issue = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "--lock-timeout",
                    "0.15",
                    "issue-setup-code",
                    "--setup-code-path",
                    str(code_path),
                ]
            )
            assert rc_issue == recover_admin.EXIT_LOCKED
            assert not code_path.exists()
            assert "locked" in capsys.readouterr().err.lower()

            monkeypatch.setattr("sys.stdin", io.StringIO("valid-new-passphrase-2026\n"))
            rc_reset = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "--lock-timeout",
                    "0.15",
                    "reset-password",
                    "--username",
                    "alice",
                    "--password-stdin",
                ]
            )
            assert rc_reset == recover_admin.EXIT_LOCKED
            assert "locked" in capsys.readouterr().err.lower()
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

    def test_refuses_unmigrated_database(self, tmp_path: Path) -> None:
        """Never operates on an older schema version before database-migrate runs."""
        db_path = tmp_path / "old_v2.db"
        con = sqlite3.connect(db_path, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode = WAL").fetchall()
            migrate(con, migrations()[:2])
        finally:
            con.close()

        rc = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(tmp_path / "setup.code"),
            ]
        )
        assert rc == recover_admin.EXIT_FAILED
        assert not (tmp_path / "setup.code").exists()

    @pytest.mark.parametrize(
        ("label", "pragma_sql"),
        [
            ("user_version_ahead", f"PRAGMA user_version = {SCHEMA_VERSION + 1}"),
            ("user_version_behind_with_head_tables", f"PRAGMA user_version = {SCHEMA_VERSION - 1}"),
            ("foreign_application_id", "PRAGMA application_id = 123456789"),
        ],
    )
    async def test_both_modes_refuse_wrong_user_version_or_foreign_application_id(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        label: str,
        pragma_sql: str,
    ) -> None:
        """Both recovery modes refuse schema/identity mismatches even when head tables exist."""
        # 1. Mode 1 (issue-setup-code): full head schema with zero admins, then tamper PRAGMA.
        issue_db = tmp_path / f"{label}_issue.db"
        con = sqlite3.connect(issue_db, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode = WAL").fetchall()
            migrate(con)
            con.execute(pragma_sql)
        finally:
            con.close()

        code_path = tmp_path / f"{label}_setup.code"
        rc_issue = recover_admin.main(
            [
                "--database",
                str(issue_db),
                "issue-setup-code",
                "--setup-code-path",
                str(code_path),
            ]
        )
        assert rc_issue == recover_admin.EXIT_FAILED, label
        assert "Refused:" in capsys.readouterr().err
        assert not code_path.exists()
        assert list(tmp_path.glob(".setup-code.*")) == []
        con = sqlite3.connect(issue_db)
        try:
            assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
        finally:
            con.close()

        # 2. Mode 2 (reset-password): full head schema with admin/session/token, then tamper PRAGMA.
        reset_db = tmp_path / f"{label}_reset.db"
        engine = create_station_engine(reset_db)
        writers = async_sessionmaker(engine, expire_on_commit=False)
        try:
            admin = await _add_user(writers, username="alice", password="old-alice-pass-1234")
            orig_hash = admin.password_hash
            async with write(writers) as db:
                create_session(db, admin, now=T0)
                create_personal_token(db, admin, name="cli", role="admin", now=T0)
        finally:
            await engine.dispose()

        con = sqlite3.connect(reset_db, isolation_level=None)
        try:
            con.execute(pragma_sql)
        finally:
            con.close()

        monkeypatch.setattr("sys.stdin", io.StringIO("new-recovered-admin-pass-2026\n"))
        rc_reset = recover_admin.main(
            [
                "--database",
                str(reset_db),
                "reset-password",
                "--username",
                "alice",
                "--password-stdin",
            ]
        )
        assert rc_reset == recover_admin.EXIT_FAILED, label
        assert "Refused:" in capsys.readouterr().err
        con = sqlite3.connect(reset_db)
        try:
            stored_hash = con.execute(
                "SELECT password_hash FROM users WHERE username = 'alice'"
            ).fetchone()[0]
            assert stored_hash == orig_hash
            assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
            assert (
                con.execute("SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NULL").fetchone()[
                    0
                ]
                == 1
            )
            assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
        finally:
            con.close()

    @pytest.mark.parametrize("bad_timeout", ["nan", "inf", "-inf"])
    def test_non_finite_lock_timeout_exits_with_usage_error(
        self, tmp_path: Path, bad_timeout: str
    ) -> None:
        """Non-finite --lock-timeout values fail argparse with EXIT_USAGE (2), not crash (F7)."""
        db_path = tmp_path / "station.db"
        db_path.write_bytes(b"")
        with pytest.raises(SystemExit) as exc:
            recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "--lock-timeout",
                    bad_timeout,
                    "issue-setup-code",
                    "--setup-code-path",
                    str(tmp_path / "setup.code"),
                ]
            )
        assert exc.value.code == recover_admin.EXIT_USAGE

    async def test_replace_setup_code_keeps_existing_file_when_audit_commit_fails(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Replacing a code file must not overwrite it if audit insert/COMMIT fails (F7)."""
        db_path, _, _ = db_pair
        code_path = tmp_path / "existing.code"
        first = recover_admin.recover_issue_setup_code(db_path, code_path)
        original_content = code_path.read_text(encoding="utf-8")
        assert original_content.strip() == first.setup_code

        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TRIGGER fail_audit_insert BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END"
            )
            con.commit()
        finally:
            con.close()

        try:
            with pytest.raises(recover_admin.RecoveryError, match="injected audit failure"):
                recover_admin.recover_issue_setup_code(db_path, code_path, replace=True)
        finally:
            con = sqlite3.connect(db_path)
            try:
                con.execute("DROP TRIGGER fail_audit_insert")
                con.commit()
            finally:
                con.close()

        # Pre-existing file must be intact and no stray temp files left behind.
        assert code_path.read_text(encoding="utf-8") == original_content
        assert list(tmp_path.glob(".setup-code.*")) == []

    def test_corrupt_readonly_and_failing_dbs_return_exit_failed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Corrupt, read-only, or failing SQLite DBs return EXIT_FAILED cleanly (R2-F2)."""
        # 1. Corrupt / non-SQLite file.
        corrupt_db = tmp_path / "corrupt.db"
        corrupt_db.write_bytes(b"definitely not a sqlite database file")
        corrupt_code = tmp_path / "corrupt.code"
        rc_corrupt = recover_admin.main(
            [
                "--database",
                str(corrupt_db),
                "issue-setup-code",
                "--setup-code-path",
                str(corrupt_code),
            ]
        )
        assert rc_corrupt == recover_admin.EXIT_FAILED
        assert not corrupt_code.exists()
        assert "Refused:" in capsys.readouterr().err

        # 2. Read-only migrated DB (0444): neither mode crashes nor writes/logs setup.code.
        ro_db = tmp_path / "readonly.db"
        con = sqlite3.connect(ro_db, isolation_level=None)
        try:
            migrate(con)
        finally:
            con.close()

        if os.geteuid() != 0:
            ro_db.chmod(0o444)
            ro_code = tmp_path / "ro.code"
            try:
                with structlog.testing.capture_logs() as captured:
                    rc_ro_issue = recover_admin.main(
                        [
                            "--database",
                            str(ro_db),
                            "issue-setup-code",
                            "--setup-code-path",
                            str(ro_code),
                        ]
                    )
                assert rc_ro_issue == recover_admin.EXIT_FAILED
                assert not ro_code.exists()
                assert not any(e.get("event") == "auth.setup_code_created" for e in captured)
                assert "Refused:" in capsys.readouterr().err

                monkeypatch.setattr(sys, "stdin", io.StringIO("fake-new-admin-pass-2026\n"))
                rc_ro_reset = recover_admin.main(
                    [
                        "--database",
                        str(ro_db),
                        "reset-password",
                        "--username",
                        "admin",
                        "--password-stdin",
                    ]
                )
                assert rc_ro_reset == recover_admin.EXIT_FAILED
                assert "Refused:" in capsys.readouterr().err
            finally:
                ro_db.chmod(0o644)

        # 3. SQLite error during audit insert returns EXIT_FAILED cleanly and leaves no code file.
        con = sqlite3.connect(ro_db)
        try:
            con.execute(
                "CREATE TRIGGER fail_audit_main BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'injected main failure'); END"
            )
            con.commit()
        finally:
            con.close()

        trig_code = tmp_path / "trig.code"
        rc_trig = recover_admin.main(
            [
                "--database",
                str(ro_db),
                "issue-setup-code",
                "--setup-code-path",
                str(trig_code),
            ]
        )
        assert rc_trig == recover_admin.EXIT_FAILED
        assert not trig_code.exists()
        assert "injected main failure" in capsys.readouterr().err

    async def test_replace_failure_does_not_commit_success_audit_row(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If os.replace fails under --replace, audit_log must NOT commit outcome='success'."""
        db_path, _, _ = db_pair
        code_path = tmp_path / "bind_mounted.code"
        first = recover_admin.recover_issue_setup_code(db_path, code_path)
        original_content = code_path.read_text(encoding="utf-8")

        def _fail_replace(_src: object, _dst: object) -> None:
            raise OSError(errno.EBUSY, "Device or resource busy")

        monkeypatch.setattr(os, "replace", _fail_replace)
        with pytest.raises(recover_admin.RecoveryError, match="Failed to replace setup code"):
            recover_admin.recover_issue_setup_code(db_path, code_path, replace=True)

        assert code_path.read_text(encoding="utf-8") == original_content
        assert list(tmp_path.glob(".setup-code.*")) == []

        con = sqlite3.connect(db_path)
        try:
            rows = con.execute(
                "SELECT id, outcome, changes FROM audit_log "
                "WHERE action = 'auth.recovery_setup_code_issued'"
            ).fetchall()
        finally:
            con.close()
        assert len(rows) == 1
        assert rows[0][0] == first.audit_id

        # Directory target must also be refused before writing any audit row or temp file.
        target_dir = tmp_path / "dir_target"
        target_dir.mkdir()
        with pytest.raises(recover_admin.RecoveryError, match="directory"):
            recover_admin.recover_issue_setup_code(db_path, target_dir, replace=True)
        assert list(tmp_path.glob(".setup-code.*")) == []

    async def test_replace_atomically_replaces_dangling_symlink(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Dangling symlinks are refused without --replace and replaced cleanly with --replace."""
        db_path, _, _ = db_pair
        link_path = tmp_path / "dangling.code"
        link_path.symlink_to(tmp_path / "missing-target.code")
        assert link_path.is_symlink()
        assert not link_path.exists()

        with pytest.raises(recover_admin.RecoveryError, match="already exists"):
            recover_admin.recover_issue_setup_code(db_path, link_path, replace=False)
        assert link_path.is_symlink()

        issued = recover_admin.recover_issue_setup_code(db_path, link_path, replace=True)
        assert issued.replaced is True
        assert not link_path.is_symlink()
        assert link_path.is_file()
        assert stat.S_IMODE(link_path.stat().st_mode) == 0o600
        assert link_path.read_text(encoding="utf-8").strip() == issued.setup_code

    async def test_commit_failure_after_replace_restores_file_symlink_and_unlinks_unreadable(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If COMMIT fails after file placement, restore readable/symlink or unlink unreadable."""
        db_path, _, _ = db_pair

        def _fail_commit(_self: RootTransaction) -> None:
            raise sqlite3.OperationalError("simulated commit failure")

        monkeypatch.setattr(RootTransaction, "commit", _fail_commit)

        # 1. Readable regular file with custom mode is restored byte-for-byte with its mode.
        readable = tmp_path / "readable.code"
        readable.write_bytes(b"OLD-READABLE-CODE\n")
        readable.chmod(0o640)
        with pytest.raises(recover_admin.RecoveryError, match="simulated commit failure"):
            recover_admin.recover_issue_setup_code(db_path, readable, replace=True)
        assert readable.read_bytes() == b"OLD-READABLE-CODE\n"
        assert stat.S_IMODE(readable.stat().st_mode) == 0o640
        assert list(tmp_path.glob(".setup-code.*")) == []

        # 2. Existing symlink is restored with its original target.
        link = tmp_path / "symlink.code"
        link_target = tmp_path / "missing-original.code"
        link.symlink_to(link_target)
        with pytest.raises(recover_admin.RecoveryError, match="simulated commit failure"):
            recover_admin.recover_issue_setup_code(db_path, link, replace=True)
        assert link.is_symlink()
        assert os.readlink(link) == str(link_target)

        # 3. Unreadable (0000) file: COMMIT failure must NEVER leave a new unaudited code on disk.
        if os.geteuid() != 0:
            unreadable = tmp_path / "unreadable.code"
            unreadable.write_bytes(b"UNREADABLE-OLD\n")
            unreadable.chmod(0o000)
            try:
                with pytest.raises(recover_admin.RecoveryError, match="simulated commit failure"):
                    recover_admin.recover_issue_setup_code(db_path, unreadable, replace=True)
                assert not unreadable.exists()
            finally:
                if unreadable.exists():
                    unreadable.chmod(0o600)

        # 4. Create path (replace=False): COMMIT failure unlinks the newly placed file.
        created = tmp_path / "fresh.code"
        with pytest.raises(recover_admin.RecoveryError, match="simulated commit failure"):
            recover_admin.recover_issue_setup_code(db_path, created, replace=False)
        assert not created.exists()
        assert list(tmp_path.glob(".setup-code.*")) == []

        # No audit row may have committed across any of the failed attempts.
        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
        finally:
            con.close()

    async def test_issue_setup_code_does_not_fsync_under_write_lock_or_waste_code_generation(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Temp staging/fsync runs outside BEGIN IMMEDIATE and create generates one code only."""
        db_path, _, _ = db_pair
        code_path = tmp_path / "setup.code"

        in_write_tx = False
        fsync_under_write_lock: list[int] = []
        gen_calls = 0

        real_open = recover_admin._open_for_recovery
        real_fsync = os.fsync
        real_gen = recover_admin.generate_setup_code

        def _trace_sql(sql: str) -> None:
            nonlocal in_write_tx
            upper = sql.strip().upper()
            if upper == "BEGIN IMMEDIATE":
                in_write_tx = True
            elif upper in {"COMMIT", "ROLLBACK"}:
                in_write_tx = False

        def _tracing_open(database: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
            conn = real_open(database, lock_timeout_s=lock_timeout_s)
            conn.set_trace_callback(_trace_sql)
            return conn

        def _tracking_fsync(fd: int) -> None:
            if in_write_tx:
                fsync_under_write_lock.append(fd)
            real_fsync(fd)

        def _counting_gen() -> str:
            nonlocal gen_calls
            gen_calls += 1
            return real_gen()

        monkeypatch.setattr(recover_admin, "_open_for_recovery", _tracing_open)
        monkeypatch.setattr(os, "fsync", _tracking_fsync)
        monkeypatch.setattr(recover_admin, "generate_setup_code", _counting_gen)

        first = recover_admin.recover_issue_setup_code(db_path, code_path, replace=False)
        assert code_path.read_text(encoding="utf-8").strip() == first.setup_code
        assert stat.S_IMODE(code_path.stat().st_mode) == 0o600
        assert fsync_under_write_lock == []
        assert gen_calls == 1

        second = recover_admin.recover_issue_setup_code(db_path, code_path, replace=True)
        assert code_path.read_text(encoding="utf-8").strip() == second.setup_code
        assert stat.S_IMODE(code_path.stat().st_mode) == 0o600
        assert fsync_under_write_lock == []
        assert gen_calls == 2

    async def test_recovery_connection_matches_service_connection_pragmas(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Recovery and service connections set identical SQLite pragmas (L-3)."""
        db_path, engine, _ = db_pair
        pragma_names = ("journal_mode", "synchronous", "foreign_keys", "busy_timeout")

        async with engine.connect() as sa_conn:
            service_pragmas: dict[str, object] = {}
            for name in pragma_names:
                value = (await sa_conn.exec_driver_sql(f"PRAGMA {name}")).scalar_one()
                service_pragmas[name] = value.lower() if isinstance(value, str) else value

        rec_conn = recover_admin._open_for_recovery(db_path, lock_timeout_s=BUSY_TIMEOUT_MS / 1000)
        try:
            recovery_pragmas: dict[str, object] = {}
            for name in pragma_names:
                value = rec_conn.execute(f"PRAGMA {name}").fetchone()[0]
                recovery_pragmas[name] = value.lower() if isinstance(value, str) else value
        finally:
            rec_conn.close()

        assert recovery_pragmas == service_pragmas
        assert recovery_pragmas == {
            "journal_mode": "wal",
            "synchronous": 1,
            "foreign_keys": 1,
            "busy_timeout": BUSY_TIMEOUT_MS,
        }

        # Also switches a non-WAL migrated database to WAL mode on open.
        non_wal_db = tmp_path / "delete_mode.db"
        con = sqlite3.connect(non_wal_db, isolation_level=None)
        try:
            migrate(con)
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"
        finally:
            con.close()

        wal_conn = recover_admin._open_for_recovery(
            non_wal_db, lock_timeout_s=BUSY_TIMEOUT_MS / 1000
        )
        try:
            assert wal_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert wal_conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        finally:
            wal_conn.close()

    async def test_issue_setup_code_checks_db_lock_before_staging_or_creating_parent_dir(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Locked DB exits EXIT_LOCKED even with unwritable/missing parent dirs (L-4)."""
        db_path, _, _ = db_pair
        missing_parent = tmp_path / "must_not_exist_locked"
        nested_code = missing_parent / "sub" / "setup.code"

        blocker = sqlite3.connect(db_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")

            rc_missing = recover_admin.main(
                [
                    "--database",
                    str(db_path),
                    "--lock-timeout",
                    "0.15",
                    "issue-setup-code",
                    "--setup-code-path",
                    str(nested_code),
                ]
            )
            assert rc_missing == recover_admin.EXIT_LOCKED
            assert not missing_parent.exists()

            if os.geteuid() != 0:
                ro_dir = tmp_path / "readonly_parent"
                ro_dir.mkdir()
                ro_dir.chmod(0o555)
                try:
                    rc_ro_dir = recover_admin.main(
                        [
                            "--database",
                            str(db_path),
                            "--lock-timeout",
                            "0.15",
                            "issue-setup-code",
                            "--setup-code-path",
                            str(ro_dir / "setup.code"),
                        ]
                    )
                    assert rc_ro_dir == recover_admin.EXIT_LOCKED
                finally:
                    ro_dir.chmod(0o755)
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

    async def test_issue_setup_code_refused_preconditions_never_create_parent_dir(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """Active-admin and schema-version refusals happen before mkdir or staging (L-4)."""
        db_path, _, writers = db_pair
        await _add_user(writers, username="alice", password="fake-alice-pass-1234", role="admin")

        admin_parent = tmp_path / "must_not_exist_admin"
        rc_admin = recover_admin.main(
            [
                "--database",
                str(db_path),
                "issue-setup-code",
                "--setup-code-path",
                str(admin_parent / "nested" / "setup.code"),
            ]
        )
        assert rc_admin == recover_admin.EXIT_FAILED
        assert not admin_parent.exists()

        bad_schema_db = tmp_path / "future_schema.db"
        con = sqlite3.connect(bad_schema_db, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode = WAL").fetchall()
            migrate(con)
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        finally:
            con.close()

        schema_parent = tmp_path / "must_not_exist_schema"
        rc_schema = recover_admin.main(
            [
                "--database",
                str(bad_schema_db),
                "issue-setup-code",
                "--setup-code-path",
                str(schema_parent / "nested" / "setup.code"),
            ]
        )
        assert rc_schema == recover_admin.EXIT_FAILED
        assert not schema_parent.exists()

    async def test_issue_setup_code_refuses_fresh_unspent_code_swapped_before_commit(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Step 3 re-reads setup_code_path instead of trusting Step 1's spent hash."""
        db_path, _, writers = db_pair
        code_path = tmp_path / "setup.code"
        spent_code = create_setup_code_file(code_path)

        # Spend the setup code while keeping the file on disk (simulating a :ro mount).
        real_unlink = Path.unlink

        def _block_unlink(self: Path, missing_ok: bool = False) -> None:
            if self == code_path:
                raise OSError(errno.EBUSY, "Device or resource busy")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _block_unlink)
        try:
            await claim_station(
                writers,
                setup_code=spent_code,
                setup_code_path=code_path,
                username="first-owner",
                password="fake-first-owner-1234",
                now=T0,
            )
        finally:
            monkeypatch.setattr(Path, "unlink", real_unlink)

        # Deactivate the admin so setup is required again while the spent file stays on disk.
        async with write(writers) as db:
            await db.execute(update(User).values(active=False))

        # Between Step 1 (precondition probe) and Step 3 (commit), swap in a fresh unspent code.
        external_fresh_code = recover_admin.generate_setup_code()
        real_stage = recover_admin._stage_setup_code_file
        swapped = False

        def _stage_and_swap(path: Path, code: str) -> str:
            nonlocal swapped
            staged = real_stage(path, code)
            if not swapped:
                swapped = True
                tmp_ext = tmp_path / "external_fresh.code"
                tmp_ext.write_text(external_fresh_code + "\n", encoding="utf-8")
                os.replace(tmp_ext, code_path)
            return staged

        monkeypatch.setattr(recover_admin, "_stage_setup_code_file", _stage_and_swap)

        with pytest.raises(recover_admin.RecoveryError, match="already exists"):
            recover_admin.recover_issue_setup_code(db_path, code_path, replace=False)

        assert swapped is True
        assert code_path.read_text(encoding="utf-8").strip() == external_fresh_code
        assert list(tmp_path.glob(".setup-code.*")) == []

        con = sqlite3.connect(db_path)
        try:
            rows = con.execute(
                "SELECT id FROM audit_log WHERE action = 'auth.recovery_setup_code_issued'"
            ).fetchall()
        finally:
            con.close()
        assert rows == []
