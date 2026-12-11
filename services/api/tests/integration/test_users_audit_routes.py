"""Integration tests for ``/api/v1/users*`` CRUD and ``GET /api/v1/audit-log`` (ADR-0034).

Exercises all six user-governance and audit-log endpoints on a real schema-5
SQLite station database with separate read-only and writable engines, an
injected deterministic clock (no wall-clock sleeps or bounds), and both HTTP
and HTTPS transport schemes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import sqlite3
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing
from fastapi import FastAPI
from silvasonic.api.app import create_app
from silvasonic.api.auth.audit import record_audit
from silvasonic.api.auth.crypto import hash_password, hash_token
from silvasonic.api.auth.middleware import (
    CSRF_HEADER,
    HTTP_SESSION_COOKIE_NAME,
    HTTPS_SESSION_COOKIE_NAME,
)
from silvasonic.api.auth.policy import Principal
from silvasonic.api.auth.sessions import create_session
from silvasonic.api.auth.setup import active_admin_count
from silvasonic.api.auth.throttle import issue_trusted_device
from silvasonic.api.auth.tokens import create_personal_token, issue_fleet_agent_token
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import (
    ApiToken,
    AuditLog,
    AuthSession,
    TrustedDevice,
)
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.ids import uuid7
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from ._factories import StaticStatus, Station, detection, microphone, recording, species

PREFIX = "/api/v1"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}
UNKNOWN_ID = "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"


class _FakeClock:
    """Deterministic paired monotonic + UTC clock."""

    def __init__(self, *, start_mono: float = 1000.0, start_utc: datetime | None = None) -> None:
        self._mono = start_mono
        self._utc = (start_utc or datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)).replace(
            microsecond=0
        )

    def monotonic(self) -> float:
        return self._mono

    def utc(self) -> datetime:
        return self._utc

    def advance(self, *, seconds: float = 0.0, minutes: float = 0.0) -> None:
        total_s = seconds + minutes * 60.0
        self._mono += total_s
        self._utc += timedelta(seconds=total_s)


@dataclass
class _Env:
    db_path: Path
    reader: AsyncEngine
    writer: AsyncEngine
    writers: async_sessionmaker[AsyncSession]
    app: FastAPI
    clock: _FakeClock


def _make_password(tag: str = "pass") -> str:
    """Build a fresh policy-compliant test password at runtime (never hardcoded)."""
    return f"{tag}-{secrets.token_hex(12)}"


def _csrf(origin: str | None = None, **extra: str) -> dict[str, str]:
    headers = {CSRF_HEADER: "1", **extra}
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _parse_set_cookies(response: httpx.Response) -> dict[str, dict[str, str]]:
    parsed: dict[str, dict[str, str]] = {}
    for raw in response.headers.get_list("set-cookie"):
        jar: SimpleCookie = SimpleCookie()
        jar.load(raw)
        for name, morsel in jar.items():
            attrs: dict[str, str] = {"value": morsel.value}
            for key in ("path", "domain", "max-age", "expires", "samesite", "httponly", "secure"):
                val = morsel[key]
                if val != "":
                    attrs[key] = str(val)
            attrs["raw"] = raw
            parsed[name] = attrs
    return parsed


@contextlib.asynccontextmanager
async def _env(
    tmp_path: Path,
    *,
    clock: _FakeClock | None = None,
    writes_enabled: bool = False,
) -> AsyncGenerator[_Env]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"station-{secrets.token_hex(4)}.db"
    writer = create_station_engine(db_path)
    async with writer.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    reader = create_station_engine(db_path, read_only=True)
    writers = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
    active_clock = clock or _FakeClock()
    settings = ApiSettings(API_STORAGE_PATH=tmp_path, API_WRITES_ENABLED=writes_enabled)
    app = create_app(
        settings,
        engine=reader,
        writer=writer if writes_enabled else None,
        auth_writer=writer,
        status_source=StaticStatus(beats=[]),
        monotonic=active_clock.monotonic,
    )
    app.state.monotonic_clock = active_clock.monotonic
    app.state.utc_clock = active_clock.utc
    try:
        yield _Env(
            db_path=db_path,
            reader=reader,
            writer=writer,
            writers=writers,
            app=app,
            clock=active_clock,
        )
    finally:
        await reader.dispose()
        await writer.dispose()


async def _add_user(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    role: str = "admin",
    active: bool = True,
    password: str | None = None,
    display_name: str | None = None,
    language: str | None = None,
    created_at: datetime | None = None,
    user_id: uuid.UUID | None = None,
) -> tuple[User, str]:
    raw_password = password or _make_password(username)
    pw_hash = await hash_password(raw_password)
    ts = created_at or datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    user = User(
        id=user_id or uuid7(),
        username=username,
        password_hash=pw_hash,
        role=role,
        active=active,
        display_name=display_name,
        language=language,
        totp_enabled=False,
        created_at=ts,
        updated_at=ts,
    )
    async with write(writers) as db:
        db.add(user)
    return user, raw_password


async def _session_headers(
    writers: async_sessionmaker[AsyncSession],
    user: User,
    *,
    now: datetime,
    https: bool = False,
) -> tuple[uuid.UUID, dict[str, str], dict[str, str]]:
    """Create a session for *user* and return ``(session_id, read_headers, write_headers)``."""
    async with write(writers) as db:
        sess, raw = create_session(db, user, now=now)
    cookie_name = HTTPS_SESSION_COOKIE_NAME if https else HTTP_SESSION_COOKIE_NAME
    read_headers = {"Cookie": f"{cookie_name}={raw}"}
    write_headers = _csrf(**read_headers)
    return sess.id, read_headers, write_headers


def _explain(db_path: Path, sql: str, params: Sequence[object] = ()) -> str:
    with closing(sqlite3.connect(db_path)) as con:
        return "\n".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql, params))


@pytest.mark.integration
class TestUsersAndAuditGuards:
    """Authentication, role, CSRF, and session_required guards on /users* and /audit-log."""

    async def test_unauthenticated_and_csrf_rejected_on_all_six_routes(
        self, tmp_path: Path
    ) -> None:
        """Anonymous requests get 401; unsafe non-Bearer requests without CSRF get 403."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            _, read_h, _ = await _session_headers(env.writers, admin, now=env.clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for path in (
                    f"{PREFIX}/users",
                    f"{PREFIX}/users/{admin.id}",
                    f"{PREFIX}/audit-log",
                ):
                    r = await client.get(path)
                    assert (r.status_code, r.json()["code"]) == (401, "unauthenticated"), path

                # Unsafe without CSRF header -> 403 csrf_rejected (both anonymous & with cookie).
                for hdrs in ({}, read_h):
                    r_post = await client.post(
                        f"{PREFIX}/users",
                        json={
                            "username": "u1",
                            "password": _make_password("u1"),
                            "role": "viewer",
                        },
                        headers=hdrs,
                    )
                    assert (r_post.status_code, r_post.json()["code"]) == (403, "csrf_rejected")

                    r_patch = await client.patch(
                        f"{PREFIX}/users/{admin.id}",
                        json={"display_name": "X"},
                        headers={**MERGE_PATCH, **hdrs},
                    )
                    assert (r_patch.status_code, r_patch.json()["code"]) == (403, "csrf_rejected")

                    r_del = await client.delete(f"{PREFIX}/users/{admin.id}", headers=hdrs)
                    assert (r_del.status_code, r_del.json()["code"]) == (403, "csrf_rejected")

                # Unsafe with CSRF header but no cookie -> 401 unauthenticated.
                r_post_unauth = await client.post(
                    f"{PREFIX}/users",
                    json={"username": "u1", "password": _make_password("u1"), "role": "viewer"},
                    headers=_csrf(),
                )
                assert (r_post_unauth.status_code, r_post_unauth.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

    async def test_viewer_and_operator_refused_403_on_users_and_audit_log(
        self, tmp_path: Path
    ) -> None:
        """Viewer, operator, and station-token callers get 403 on all /users* and /audit-log."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            operator, _ = await _add_user(env.writers, username="operator", role="operator")
            viewer, _ = await _add_user(env.writers, username="viewer", role="viewer")

            _, op_read, op_write = await _session_headers(
                env.writers, operator, now=env.clock.utc()
            )
            _, view_read, view_write = await _session_headers(
                env.writers, viewer, now=env.clock.utc()
            )
            async with write(env.writers) as db:
                _, op_tok = create_personal_token(db, operator, name="op-tok", role="operator")
                _, view_tok = create_personal_token(db, viewer, name="v-tok", role="viewer")
            station_tok = await issue_fleet_agent_token(
                env.writers, tmp_path / "fleet.token", now=env.clock.utc()
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for hdrs in (
                    op_read,
                    view_read,
                    {"Authorization": f"Bearer {op_tok}"},
                    {"Authorization": f"Bearer {view_tok}"},
                    {"Authorization": f"Bearer {station_tok}"},
                ):
                    for path in (
                        f"{PREFIX}/users",
                        f"{PREFIX}/users/{admin.id}",
                        f"{PREFIX}/audit-log",
                    ):
                        r = await client.get(path, headers=hdrs)
                        assert (r.status_code, r.json()["code"]) == (403, "forbidden"), (
                            path,
                            hdrs,
                        )

                for hdrs in (op_write, view_write):
                    r_post = await client.post(
                        f"{PREFIX}/users",
                        json={
                            "username": "nope",
                            "password": _make_password("nope"),
                            "role": "viewer",
                        },
                        headers=hdrs,
                    )
                    assert (r_post.status_code, r_post.json()["code"]) == (403, "forbidden")

                    r_patch = await client.patch(
                        f"{PREFIX}/users/{viewer.id}",
                        json={"display_name": "Nope"},
                        headers={**MERGE_PATCH, **hdrs},
                    )
                    assert (r_patch.status_code, r_patch.json()["code"]) == (403, "forbidden")

                    r_del = await client.delete(f"{PREFIX}/users/{viewer.id}", headers=hdrs)
                    assert (r_del.status_code, r_del.json()["code"]) == (403, "forbidden")

    async def test_admin_bearer_tokens_allowed_on_reads_and_refused_session_required_on_writes(
        self, tmp_path: Path
    ) -> None:
        """Admin Bearer tokens read /users and /audit-log; writes return 403 session_required."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            target, _ = await _add_user(env.writers, username="target", role="viewer")
            async with write(env.writers) as db:
                _, full_tok = create_personal_token(db, admin, name="adm-full", role="admin")
                _, ro_tok = create_personal_token(
                    db, admin, name="adm-ro", role="admin", scopes=["read"]
                )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for token in (full_tok, ro_tok):
                    bearer = {"Authorization": f"Bearer {token}"}
                    for path in (
                        f"{PREFIX}/users",
                        f"{PREFIX}/users/{target.id}",
                        f"{PREFIX}/audit-log",
                    ):
                        r = await client.get(path, headers=bearer)
                        assert r.status_code == 200, (path, r.text)

                    r_post = await client.post(
                        f"{PREFIX}/users",
                        json={
                            "username": "tok-created",
                            "password": _make_password("tok"),
                            "role": "viewer",
                        },
                        headers=bearer,
                    )
                    assert (r_post.status_code, r_post.json()["code"]) == (403, "session_required")

                    r_patch = await client.patch(
                        f"{PREFIX}/users/{target.id}",
                        json={"display_name": "Changed"},
                        headers={**MERGE_PATCH, **bearer},
                    )
                    assert (r_patch.status_code, r_patch.json()["code"]) == (
                        403,
                        "session_required",
                    )

                    r_del = await client.delete(f"{PREFIX}/users/{target.id}", headers=bearer)
                    assert (r_del.status_code, r_del.json()["code"]) == (403, "session_required")


@pytest.mark.integration
class TestUsersReadAndCreateRoutes:
    """``GET /users``, ``POST /users``, and ``GET /users/{user_id}``."""

    async def test_list_users_ordered_created_at_asc_id_asc_with_cursor_and_no_password_hash(
        self, tmp_path: Path
    ) -> None:
        """GET /users paginates in created_at ASC, id ASC order and never exposes password_hash."""
        async with _env(tmp_path) as env:
            t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
            u_a, _ = await _add_user(
                env.writers,
                username="alpha",
                role="admin",
                created_at=t0,
                user_id=uuid.UUID("0193f1c2-0000-7000-8000-000000000001"),
            )
            # Same created_at as u_c -> tie-broken by id ASC.
            u_b, _ = await _add_user(
                env.writers,
                username="bravo",
                role="operator",
                created_at=t0 + timedelta(seconds=10),
                user_id=uuid.UUID("0193f1c2-0000-7000-8000-000000000002"),
            )
            u_c, _ = await _add_user(
                env.writers,
                username="charlie",
                role="viewer",
                created_at=t0 + timedelta(seconds=10),
                user_id=uuid.UUID("0193f1c2-0000-7000-8000-000000000003"),
            )
            u_d, _ = await _add_user(
                env.writers,
                username="delta",
                role="viewer",
                created_at=t0 + timedelta(seconds=20),
                user_id=uuid.UUID("0193f1c2-0000-7000-8000-000000000004"),
            )
            u_e, _ = await _add_user(
                env.writers,
                username="echo",
                role="operator",
                created_at=t0 + timedelta(seconds=30),
                user_id=uuid.UUID("0193f1c2-0000-7000-8000-000000000005"),
            )
            expected_ids = [str(u.id) for u in (u_a, u_b, u_c, u_d, u_e)]
            _, admin_read, _ = await _session_headers(env.writers, u_a, now=env.clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                collected: list[dict[str, Any]] = []
                cursor: str | None = None
                pages = 0
                while True:
                    params: dict[str, Any] = {"limit": 2}
                    if cursor is not None:
                        params["cursor"] = cursor
                    r = await client.get(f"{PREFIX}/users", params=params, headers=admin_read)
                    assert r.status_code == 200
                    body = r.json()
                    collected.extend(body["items"])
                    pages += 1
                    cursor = body["next_cursor"]
                    if cursor is None:
                        break

                assert pages == 3
                assert [item["id"] for item in collected] == expected_ids
                for item in collected:
                    assert "password_hash" not in item
                    assert "password" not in item

                # Invalid cursor and limit bounds -> 422.
                r_bad_cur = await client.get(
                    f"{PREFIX}/users", params={"cursor": "not-a-valid-cursor"}, headers=admin_read
                )
                assert (r_bad_cur.status_code, r_bad_cur.json()["code"]) == (
                    422,
                    "validation_failed",
                )
                r_lim0 = await client.get(
                    f"{PREFIX}/users", params={"limit": 0}, headers=admin_read
                )
                assert r_lim0.status_code == 422
                r_lim501 = await client.get(
                    f"{PREFIX}/users", params={"limit": 501}, headers=admin_read
                )
                assert r_lim501.status_code == 422

    async def test_create_and_get_user_hashing_audit_redaction_and_conflicts(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """POST /users creates accounts off-loop, logs redacted audit, maps duplicates to 409."""
        async with _env(tmp_path, writes_enabled=False) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            _, admin_read, admin_write = await _session_headers(
                env.writers, admin, now=env.clock.utc()
            )
            alice_pw = _make_password("alice")

            with (
                caplog.at_level(logging.DEBUG),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    r_create = await client.post(
                        f"{PREFIX}/users",
                        json={
                            "username": "  alice  ",
                            "password": alice_pw,
                            "display_name": "Alice Field",
                            "role": "operator",
                            "language": "de",
                        },
                        headers=admin_write,
                    )
                    assert r_create.status_code == 201
                    created = r_create.json()
                    assert created["username"] == "alice"
                    assert created["display_name"] == "Alice Field"
                    assert created["role"] == "operator"
                    assert created["active"] is True
                    assert created["language"] == "de"
                    assert created["totp_enabled"] is False
                    assert created["last_login_at"] is None
                    assert "password_hash" not in created
                    assert "password" not in created

                    # GET /users/{user_id} returns the created user; unknown -> 404.
                    r_get = await client.get(f"{PREFIX}/users/{created['id']}", headers=admin_read)
                    assert r_get.status_code == 200
                    assert r_get.json() == created

                    r_404 = await client.get(f"{PREFIX}/users/{UNKNOWN_ID}", headers=admin_read)
                    assert (r_404.status_code, r_404.json()["code"]) == (404, "not_found")

                    # Duplicate username (including whitespace-padded) -> 409 conflict.
                    r_dup = await client.post(
                        f"{PREFIX}/users",
                        json={
                            "username": "alice",
                            "password": _make_password("dup"),
                            "role": "viewer",
                        },
                        headers=admin_write,
                    )
                    assert (r_dup.status_code, r_dup.json()["code"]) == (409, "conflict")

                    # Invalid role, blank username, weak password, null language -> 422.
                    for bad_body in (
                        {"username": "u", "password": _make_password("p"), "role": "public"},
                        {"username": "   ", "password": _make_password("p"), "role": "viewer"},
                        {"username": "weak-u", "password": "z" * 16, "role": "viewer"},
                        {
                            "username": "null-lang",
                            "password": _make_password("p"),
                            "role": "viewer",
                            "language": None,
                        },
                    ):
                        r_422 = await client.post(
                            f"{PREFIX}/users", json=bad_body, headers=admin_write
                        )
                        assert (r_422.status_code, r_422.json()["code"]) == (
                            422,
                            "validation_failed",
                        ), bad_body

                    # Newly created user can sign in with their password.
                    r_login = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": alice_pw},
                        headers=_csrf(),
                    )
                    assert r_login.status_code == 200
                    assert r_login.json()["user"]["username"] == "alice"

            # Verify user.created audit row and zero secret leaks.
            async with env.writers() as db:
                audit_rows = (
                    (await db.execute(select(AuditLog).where(AuditLog.action == "user.created")))
                    .scalars()
                    .all()
                )
            assert len(audit_rows) == 1
            entry = audit_rows[0]
            assert entry.actor_type == "user"
            assert entry.actor_id == str(admin.id)
            assert entry.actor_name == "admin"
            assert entry.target_type == "user"
            assert entry.target_id == created["id"]
            assert entry.outcome == "success"
            assert entry.changes is not None
            assert entry.changes["username"] == "alice"
            assert entry.changes["role"] == "operator"
            assert "password" not in entry.changes
            assert "password_hash" not in entry.changes

            assert alice_pw not in caplog.text
            assert alice_pw not in r_create.text
            for ev in captured_logs:
                assert alice_pw not in repr(ev)

            assert isinstance(env.reader.pool, QueuePool)
            assert isinstance(env.writer.pool, QueuePool)
            assert env.reader.pool.checkedout() == 0
            assert env.writer.pool.checkedout() == 0


@pytest.mark.integration
class TestUsersPatchRoute:
    """``PATCH /users/{user_id}`` merge-patch, last-admin guard, demotion, deactivation, reset."""

    async def test_patch_merge_patch_fields_and_validation(self, tmp_path: Path) -> None:
        """PATCH /users/{id} updates display_name/language/role and rejects null non-nullables."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            target, _ = await _add_user(
                env.writers,
                username="bob",
                role="viewer",
                display_name="Bob Initial",
                language="en",
            )
            _, _, admin_write = await _session_headers(env.writers, admin, now=env.clock.utc())
            patch_headers = {**MERGE_PATCH, **admin_write}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_upd = await client.patch(
                    f"{PREFIX}/users/{target.id}",
                    json={"display_name": "Bob Updated", "language": "de", "role": "operator"},
                    headers=patch_headers,
                )
                assert r_upd.status_code == 200
                body = r_upd.json()
                assert body["display_name"] == "Bob Updated"
                assert body["language"] == "de"
                assert body["role"] == "operator"

                # Merge-patch null clears nullable fields display_name and language.
                r_clear = await client.patch(
                    f"{PREFIX}/users/{target.id}",
                    json={"display_name": None, "language": None},
                    headers=patch_headers,
                )
                assert r_clear.status_code == 200
                assert r_clear.json()["display_name"] is None
                assert r_clear.json()["language"] is None

                # Empty object and null on non-nullable fields -> 422.
                for bad_patch in (
                    {},
                    {"role": None},
                    {"active": None},
                    {"password": None},
                    {"language": "   "},
                ):
                    r_422 = await client.patch(
                        f"{PREFIX}/users/{target.id}", json=bad_patch, headers=patch_headers
                    )
                    assert (r_422.status_code, r_422.json()["code"]) == (
                        422,
                        "validation_failed",
                    ), bad_patch

                # Unknown user -> 404.
                r_404 = await client.patch(
                    f"{PREFIX}/users/{UNKNOWN_ID}",
                    json={"display_name": "Ghost"},
                    headers=patch_headers,
                )
                assert (r_404.status_code, r_404.json()["code"]) == (404, "not_found")

    async def test_patch_last_admin_guard_uses_usable_predicate_and_serializes_concurrent_calls(
        self, tmp_path: Path
    ) -> None:
        """Last active admin cannot be demoted or deactivated, even concurrently or with legacy."""
        async with _env(tmp_path) as env:
            admin_a, _ = await _add_user(env.writers, username="admin-a", role="admin")
            # Inactive admin and legacy non-Argon2id admin do NOT count as usable admins.
            inactive_admin, _ = await _add_user(
                env.writers, username="admin-inactive", role="admin", active=False
            )
            async with write(env.writers) as db:
                db.add(
                    User(
                        username="admin-legacy",
                        password_hash="$2b$12$nonargon2legacyhashplaceholdervalue",
                        role="admin",
                        active=True,
                    )
                )

            _, _, write_a = await _session_headers(env.writers, admin_a, now=env.clock.utc())
            patch_a = {**MERGE_PATCH, **write_a}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_demote = await client.patch(
                    f"{PREFIX}/users/{admin_a.id}",
                    json={"role": "operator"},
                    headers=patch_a,
                )
                assert (r_demote.status_code, r_demote.json()["code"]) == (409, "conflict")

                r_deact = await client.patch(
                    f"{PREFIX}/users/{admin_a.id}",
                    json={"active": False},
                    headers=patch_a,
                )
                assert (r_deact.status_code, r_deact.json()["code"]) == (409, "conflict")

                # Demoting an already-inactive admin is allowed because admin_a stays active.
                r_inact = await client.patch(
                    f"{PREFIX}/users/{inactive_admin.id}",
                    json={"role": "viewer"},
                    headers=patch_a,
                )
                assert r_inact.status_code == 200
                assert r_inact.json()["role"] == "viewer"

                # Add a second usable admin, then fire two concurrent demotions on A and B:
                # SQLite BEGIN IMMEDIATE serializes them so exactly one wins and one gets 409.
                admin_b, _ = await _add_user(env.writers, username="admin-b", role="admin")
                _, _, write_b = await _session_headers(env.writers, admin_b, now=env.clock.utc())
                patch_b = {**MERGE_PATCH, **write_b}

                res_1, res_2 = await asyncio.gather(
                    client.patch(
                        f"{PREFIX}/users/{admin_a.id}",
                        json={"role": "operator"},
                        headers=patch_a,
                    ),
                    client.patch(
                        f"{PREFIX}/users/{admin_b.id}",
                        json={"active": False},
                        headers=patch_b,
                    ),
                )
                assert sorted([res_1.status_code, res_2.status_code]) == [200, 409]
                conflict_resp = res_1 if res_1.status_code == 409 else res_2
                assert conflict_resp.json()["code"] == "conflict"

            async with env.writers() as db:
                assert await active_admin_count(db) == 1

    async def test_patch_two_admins_concurrently_cross_deactivating_leaves_one_admin(
        self, tmp_path: Path
    ) -> None:
        """L5: Two admins concurrently deactivating each other resolve [200, 401] with 1 admin."""
        async with _env(tmp_path) as env:
            admin_a, _ = await _add_user(env.writers, username="admin-a", role="admin")
            admin_b, _ = await _add_user(env.writers, username="admin-b", role="admin")
            _, _, write_a = await _session_headers(env.writers, admin_a, now=env.clock.utc())
            _, _, write_b = await _session_headers(env.writers, admin_b, now=env.clock.utc())
            patch_a = {**MERGE_PATCH, **write_a}
            patch_b = {**MERGE_PATCH, **write_b}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r1, r2 = await asyncio.gather(
                    client.patch(
                        f"{PREFIX}/users/{admin_b.id}",
                        json={"active": False},
                        headers=patch_a,
                    ),
                    client.patch(
                        f"{PREFIX}/users/{admin_a.id}",
                        json={"active": False},
                        headers=patch_b,
                    ),
                )
            assert sorted([r1.status_code, r2.status_code]) == [200, 401]
            denied = r1 if r1.status_code == 401 else r2
            assert denied.json()["code"] == "unauthenticated"

            async with env.writers() as db:
                assert await active_admin_count(db) == 1

    async def test_patch_demotion_drops_effective_role_immediately_and_publishes_revocation(
        self, tmp_path: Path
    ) -> None:
        """Demoting an admin drops their role immediately, updates updated_at, and audits diff."""
        async with _env(tmp_path) as env:
            admin_a, _ = await _add_user(env.writers, username="admin-a", role="admin")
            admin_b, _ = await _add_user(env.writers, username="admin-b", role="admin")
            before_updated_at = admin_b.updated_at
            _, _, write_a = await _session_headers(env.writers, admin_a, now=env.clock.utc())
            _, read_b, _ = await _session_headers(env.writers, admin_b, now=env.clock.utc())
            async with write(env.writers) as db:
                _, tok_b = create_personal_token(db, admin_b, name="b-adm", role="admin")
            bearer_b = {"Authorization": f"Bearer {tok_b}"}

            b_principal = Principal(
                kind="session", role="admin", owner_type="user", user_id=admin_b.id
            )
            async with (
                env.app.state.revocation_bus.subscribe(b_principal) as queue,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client,
            ):
                # Before demotion: admin_b reads /users with both session and Bearer token.
                assert (await client.get(f"{PREFIX}/users", headers=read_b)).status_code == 200
                assert (await client.get(f"{PREFIX}/users", headers=bearer_b)).status_code == 200

                env.clock.advance(seconds=45)
                demote_at = env.clock.utc()
                r_demote = await client.patch(
                    f"{PREFIX}/users/{admin_b.id}",
                    json={"role": "operator"},
                    headers={**MERGE_PATCH, **write_a},
                )
                assert r_demote.status_code == 200
                assert r_demote.json()["role"] == "operator"

                ev = queue.get_nowait()
                assert ev.user_id == admin_b.id

                # Immediately after demotion: session & token stay authenticated (200 on viewer
                # routes) while admin routes immediately return 403 forbidden.
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=read_b)
                ).status_code == 200
                assert (
                    await client.get(f"{PREFIX}/auth/tokens", headers=bearer_b)
                ).status_code == 200
                for path in (f"{PREFIX}/users", f"{PREFIX}/audit-log"):
                    r_s = await client.get(path, headers=read_b)
                    assert (r_s.status_code, r_s.json()["code"]) == (403, "forbidden")
                    r_t = await client.get(path, headers=bearer_b)
                    assert (r_t.status_code, r_t.json()["code"]) == (403, "forbidden")

            async with env.writers() as db:
                reloaded_b = await db.get(User, admin_b.id)
                update_audits = (
                    (await db.execute(select(AuditLog).where(AuditLog.action == "user.updated")))
                    .scalars()
                    .all()
                )
            assert reloaded_b is not None
            assert reloaded_b.updated_at == demote_at
            assert reloaded_b.updated_at > before_updated_at
            assert len(update_audits) == 1
            row = update_audits[0]
            assert row.actor_type == "user"
            assert row.actor_id == str(admin_a.id)
            assert row.actor_name == "admin-a"
            assert row.target_type == "user"
            assert row.target_id == str(admin_b.id)
            assert row.outcome == "success"
            assert row.changes == {
                "username": "admin-b",
                "fields": {"role": {"old": "admin", "new": "operator"}},
            }

    async def test_patch_deactivation_revokes_sessions_tokens_trusted_devices_and_bus(
        self, tmp_path: Path
    ) -> None:
        """Deactivating an account revokes sessions, personal tokens, and trusted devices."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            target, target_pw = await _add_user(env.writers, username="op-user", role="operator")
            _, _, admin_write = await _session_headers(env.writers, admin, now=env.clock.utc())
            target_sess_id, target_read, _ = await _session_headers(
                env.writers, target, now=env.clock.utc()
            )
            async with write(env.writers) as db:
                tok_row, raw_tok = create_personal_token(db, target, name="op-cli", role="operator")
                dev_row, _ = await issue_trusted_device(db, target.id, now=env.clock.utc())

            target_principal = Principal(
                kind="token",
                role="operator",
                owner_type="user",
                user_id=target.id,
                token_id=tok_row.id,
            )
            async with (
                env.app.state.revocation_bus.subscribe(target_principal) as queue,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client,
            ):
                env.clock.advance(seconds=30)
                r_deact = await client.patch(
                    f"{PREFIX}/users/{target.id}",
                    json={"active": False},
                    headers={**MERGE_PATCH, **admin_write},
                )
                assert r_deact.status_code == 200
                assert r_deact.json()["active"] is False

                ev = queue.get_nowait()
                assert ev.user_id == target.id

                # Session row must be deleted immediately, not merely masked by active=False.
                async with env.writers() as db:
                    assert await db.get(AuthSession, target_sess_id) is None
                    deact_audits = (
                        (
                            await db.execute(
                                select(AuditLog).where(AuditLog.action == "user.updated")
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(deact_audits) == 1
                assert deact_audits[0].changes == {
                    "username": "op-user",
                    "fields": {"active": {"old": True, "new": False}},
                    "sessions_revoked": 1,
                    "tokens_revoked": 1,
                    "trusted_devices_revoked": 1,
                }

                # Session cookie, Bearer token, and login all fail with 401.
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=target_read)
                ).status_code == 401
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {raw_tok}"},
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "op-user", "password": target_pw},
                        headers=_csrf(),
                    )
                ).status_code == 401

                # Re-activating allows fresh login while the pre-deactivation session cookie
                # and personal token both stay dead (401).
                r_react = await client.patch(
                    f"{PREFIX}/users/{target.id}",
                    json={"active": True},
                    headers={**MERGE_PATCH, **admin_write},
                )
                assert r_react.status_code == 200
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=target_read)
                ).status_code == 401
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {raw_tok}"},
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "op-user", "password": target_pw},
                        headers=_csrf(),
                    )
                ).status_code == 200

            async with env.writers() as db:
                reloaded_tok = await db.get(ApiToken, tok_row.id)
                reloaded_dev = await db.get(TrustedDevice, dev_row.token_hash)
            assert reloaded_tok is not None and reloaded_tok.revoked_at is not None
            assert reloaded_dev is None

    async def test_patch_password_reset_revokes_sessions_tokens_trusted_devices_and_bus(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Admin password reset revokes all sessions, personal tokens, and trusted devices."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            target, old_pw = await _add_user(env.writers, username="reset-me", role="operator")
            new_pw = _make_password("reset-new")
            _, _, admin_write = await _session_headers(env.writers, admin, now=env.clock.utc())
            _, target_read, _ = await _session_headers(env.writers, target, now=env.clock.utc())
            async with write(env.writers) as db:
                tok_row, raw_tok = create_personal_token(
                    db, target, name="reset-tok", role="operator"
                )
                dev_row, raw_dev = await issue_trusted_device(db, target.id, now=env.clock.utc())

            target_principal = Principal(
                kind="token",
                role="operator",
                owner_type="user",
                user_id=target.id,
                token_id=tok_row.id,
            )
            with (
                caplog.at_level(logging.DEBUG),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with (
                    env.app.state.revocation_bus.subscribe(target_principal) as queue,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                    ) as client,
                ):
                    # Weak password fails 422 without revoking existing credentials.
                    r_weak = await client.patch(
                        f"{PREFIX}/users/{target.id}",
                        json={"password": "z" * 16},
                        headers={**MERGE_PATCH, **admin_write},
                    )
                    assert (r_weak.status_code, r_weak.json()["code"]) == (
                        422,
                        "validation_failed",
                    )
                    assert (
                        await client.get(
                            f"{PREFIX}/auth/tokens",
                            headers={"Authorization": f"Bearer {raw_tok}"},
                        )
                    ).status_code == 200

                    # Valid reset revokes everything in one transaction and notifies bus.
                    r_reset = await client.patch(
                        f"{PREFIX}/users/{target.id}",
                        json={"password": new_pw},
                        headers={**MERGE_PATCH, **admin_write},
                    )
                    assert r_reset.status_code == 200
                    assert "password_hash" not in r_reset.json()

                    ev = queue.get_nowait()
                    assert ev.user_id == target.id

                    assert (
                        await client.get(f"{PREFIX}/auth/session", headers=target_read)
                    ).status_code == 401
                    assert (
                        await client.get(
                            f"{PREFIX}/auth/tokens",
                            headers={"Authorization": f"Bearer {raw_tok}"},
                        )
                    ).status_code == 401
                    assert (
                        await client.post(
                            f"{PREFIX}/auth/login",
                            json={"username": "reset-me", "password": old_pw},
                            headers=_csrf(),
                        )
                    ).status_code == 401
                    assert (
                        await client.post(
                            f"{PREFIX}/auth/login",
                            json={"username": "reset-me", "password": new_pw},
                            headers=_csrf(),
                        )
                    ).status_code == 200

            async with env.writers() as db:
                reloaded_tok = await db.get(ApiToken, tok_row.id)
                reloaded_dev = await db.get(TrustedDevice, hash_token(raw_dev))
                reset_audits = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == "user.password_reset")
                        )
                    )
                    .scalars()
                    .all()
                )
            assert reloaded_tok is not None and reloaded_tok.revoked_at is not None
            assert reloaded_dev is None and dev_row.token_hash == hash_token(raw_dev)
            assert len(reset_audits) == 1
            assert reset_audits[0].changes is not None
            assert reset_audits[0].changes["sessions_revoked"] == 1
            assert reset_audits[0].changes["tokens_revoked"] == 1
            assert reset_audits[0].changes["trusted_devices_revoked"] == 1

            for secret in (old_pw, new_pw):
                assert secret not in caplog.text
                assert secret not in r_reset.text
                for event_dict in captured_logs:
                    assert secret not in repr(event_dict)

    async def test_patch_combined_password_and_fields_is_atomic(self, tmp_path: Path) -> None:
        """Combined password + field PATCH succeeds atomically and rolls back whole on 409/422."""
        async with _env(tmp_path) as env:
            admin, admin_pw = await _add_user(env.writers, username="sole-admin", role="admin")
            _, admin_read, admin_write = await _session_headers(
                env.writers, admin, now=env.clock.utc()
            )
            async with write(env.writers) as db:
                _, admin_tok = create_personal_token(db, admin, name="adm-t", role="admin")
            patch_h = {**MERGE_PATCH, **admin_write}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                # Last admin + password + active=False -> 409 conflict, nothing changed or revoked.
                r_409 = await client.patch(
                    f"{PREFIX}/users/{admin.id}",
                    json={"password": _make_password("never-applied"), "active": False},
                    headers=patch_h,
                )
                assert (r_409.status_code, r_409.json()["code"]) == (409, "conflict")

                # Last admin + password + role=operator -> 409 conflict, nothing changed or revoked.
                never_demote_pw = _make_password("never-demote")
                r_409_demote = await client.patch(
                    f"{PREFIX}/users/{admin.id}",
                    json={"password": never_demote_pw, "role": "operator"},
                    headers=patch_h,
                )
                assert (r_409_demote.status_code, r_409_demote.json()["code"]) == (
                    409,
                    "conflict",
                )
                assert (await client.get(f"{PREFIX}/users/{admin.id}", headers=admin_read)).json()[
                    "role"
                ] == "admin"
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=admin_read)
                ).status_code == 200
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {admin_tok}"},
                    )
                ).status_code == 200
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "sole-admin", "password": admin_pw},
                        headers=_csrf(),
                    )
                ).status_code == 200
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "sole-admin", "password": never_demote_pw},
                        headers=_csrf(),
                    )
                ).status_code == 401

                # Combined weak password + role change on another user -> 422, role untouched.
                other, _ = await _add_user(env.writers, username="combo-u", role="viewer")
                r_422 = await client.patch(
                    f"{PREFIX}/users/{other.id}",
                    json={"password": "z" * 16, "role": "operator"},
                    headers=patch_h,
                )
                assert (r_422.status_code, r_422.json()["code"]) == (422, "validation_failed")
                r_check = await client.get(f"{PREFIX}/users/{other.id}", headers=admin_read)
                assert r_check.json()["role"] == "viewer"

                # Combined valid password + role + display_name -> 200, all applied atomically.
                combo_pw = _make_password("combo-ok")
                r_ok = await client.patch(
                    f"{PREFIX}/users/{other.id}",
                    json={"password": combo_pw, "role": "operator", "display_name": "Combo Op"},
                    headers=patch_h,
                )
                assert r_ok.status_code == 200
                assert r_ok.json()["role"] == "operator"
                assert r_ok.json()["display_name"] == "Combo Op"
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "combo-u", "password": combo_pw},
                        headers=_csrf(),
                    )
                ).status_code == 200

            async with env.writers() as db:
                combo_audits = (
                    (await db.execute(select(AuditLog).where(AuditLog.target_id == str(other.id))))
                    .scalars()
                    .all()
                )
            by_action = {row.action: row for row in combo_audits}
            assert set(by_action) == {"user.password_reset", "user.updated"}
            assert by_action["user.updated"].actor_id == str(admin.id)
            assert by_action["user.updated"].actor_name == "sole-admin"
            assert by_action["user.updated"].changes == {
                "username": "combo-u",
                "fields": {
                    "display_name": {"old": None, "new": "Combo Op"},
                    "role": {"old": "viewer", "new": "operator"},
                },
            }
            for row in combo_audits:
                assert combo_pw not in repr(row.changes)

    @pytest.mark.parametrize(
        "operation",
        ["post-create", "patch-fields", "patch-password-reset", "delete-user"],
    )
    @pytest.mark.parametrize(
        ("tamper", "expected_status", "expected_code"),
        [
            pytest.param("revoke-session", 401, "unauthenticated", id="session-revoked"),
            pytest.param("demote-caller", 403, "forbidden", id="caller-demoted"),
        ],
    )
    async def test_in_transaction_reverify_rejects_revoked_or_demoted_caller(
        self,
        tmp_path: Path,
        operation: str,
        tamper: str,
        expected_status: int,
        expected_code: str,
    ) -> None:
        """L2: Revoking or demoting the caller before BEGIN IMMEDIATE aborts all user writes."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="caller-admin", role="admin")
            await _add_user(env.writers, username="backup-admin", role="admin")
            target, target_pw = await _add_user(env.writers, username="victim", role="viewer")
            admin_sess_id, _, admin_write = await _session_headers(
                env.writers, admin, now=env.clock.utc()
            )
            target_sess_id, _, _ = await _session_headers(env.writers, target, now=env.clock.utc())

            fired: list[bool] = []

            def _tamper_before_begin_immediate(
                _conn: Any,
                _cursor: Any,
                statement: str,
                _parameters: Any,
                _context: Any,
                _executemany: bool,
            ) -> None:
                if fired or statement.strip().upper() != "BEGIN IMMEDIATE":
                    return
                fired.append(True)
                with closing(sqlite3.connect(env.db_path)) as raw_con:
                    if tamper == "revoke-session":
                        raw_con.execute(
                            "DELETE FROM sessions WHERE id = ?",
                            (admin_sess_id.hex,),
                        )
                    else:
                        raw_con.execute(
                            "UPDATE users SET role = 'viewer' WHERE id = ?",
                            (admin.id.hex,),
                        )
                    raw_con.commit()

            event.listen(
                env.writer.sync_engine,
                "before_cursor_execute",
                _tamper_before_begin_immediate,
            )
            attempted_new_pw = _make_password("aborted-reset")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    if operation == "post-create":
                        resp = await client.post(
                            f"{PREFIX}/users",
                            json={
                                "username": "aborted-user",
                                "password": _make_password("aborted-create"),
                                "role": "viewer",
                            },
                            headers=admin_write,
                        )
                    elif operation == "patch-fields":
                        resp = await client.patch(
                            f"{PREFIX}/users/{target.id}",
                            json={"role": "operator"},
                            headers={**MERGE_PATCH, **admin_write},
                        )
                    elif operation == "patch-password-reset":
                        resp = await client.patch(
                            f"{PREFIX}/users/{target.id}",
                            json={"password": attempted_new_pw},
                            headers={**MERGE_PATCH, **admin_write},
                        )
                    else:
                        resp = await client.delete(
                            f"{PREFIX}/users/{target.id}",
                            headers=admin_write,
                        )
            finally:
                event.remove(
                    env.writer.sync_engine,
                    "before_cursor_execute",
                    _tamper_before_begin_immediate,
                )

            assert fired == [True]
            assert (resp.status_code, resp.json()["code"]) == (expected_status, expected_code)

            async with env.writers() as db:
                if operation == "post-create":
                    created = (
                        await db.execute(select(User).where(User.username == "aborted-user"))
                    ).scalar_one_or_none()
                    assert created is None
                elif operation == "patch-fields":
                    reloaded = await db.get(User, target.id)
                    assert reloaded is not None and reloaded.role == "viewer"
                elif operation == "patch-password-reset":
                    assert await db.get(AuthSession, target_sess_id) is not None
                    reloaded = await db.get(User, target.id)
                    assert reloaded is not None and reloaded.password_hash == target.password_hash
                else:
                    assert await db.get(User, target.id) is not None
                    assert await db.get(AuthSession, target_sess_id) is not None

            if operation == "patch-password-reset":
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    assert (
                        await client.post(
                            f"{PREFIX}/auth/login",
                            json={"username": "victim", "password": target_pw},
                            headers=_csrf(),
                        )
                    ).status_code == 200
                    assert (
                        await client.post(
                            f"{PREFIX}/auth/login",
                            json={"username": "victim", "password": attempted_new_pw},
                            headers=_csrf(),
                        )
                    ).status_code == 401


@pytest.mark.integration
class TestUsersDeleteRoute:
    """``DELETE /users/{user_id}`` reviewer protection (Q-7 #6), last-admin guard, deletion."""

    async def test_delete_reviewer_refused_409_user_has_reviews_then_deactivate_keeps_review(
        self, tmp_path: Path
    ) -> None:
        """Deleting a user who reviewed detections returns 409 user_has_reviews with no changes."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            reviewer, _ = await _add_user(env.writers, username="reviewer", role="operator")
            _, _, admin_write = await _session_headers(env.writers, admin, now=env.clock.utc())
            rev_sess_id, rev_read, _ = await _session_headers(
                env.writers, reviewer, now=env.clock.utc()
            )
            async with write(env.writers) as db:
                rev_tok_row, rev_raw_tok = create_personal_token(
                    db, reviewer, name="rev-tok", role="operator"
                )
                rev_dev_row, _ = await issue_trusted_device(db, reviewer.id, now=env.clock.utc())

            station = Station(env.writer)
            mic = microphone()
            sp = species("Turdus merula", {"en": "Eurasian Blackbird"})
            rec = recording(mic)
            det = detection(
                rec,
                sp,
                review_state="confirmed",
                reviewed_at=env.clock.utc(),
                reviewed_by=reviewer.id,
            )
            await station.add(mic, sp)
            await station.add(rec)
            await station.detect(det)

            rev_principal = Principal(
                kind="session",
                role="operator",
                owner_type="user",
                user_id=reviewer.id,
                session_id=rev_sess_id,
            )
            async with (
                env.app.state.revocation_bus.subscribe(rev_principal) as queue,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client,
            ):
                r_del = await client.delete(f"{PREFIX}/users/{reviewer.id}", headers=admin_write)
                assert (r_del.status_code, r_del.json()["code"]) == (409, "user_has_reviews")

                # Nothing changed: user active, detection still names reviewer, credentials alive.
                assert queue.empty()
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=rev_read)
                ).status_code == 200
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {rev_raw_tok}"},
                    )
                ).status_code == 200

                async with env.writers() as db:
                    u_row = await db.get(User, reviewer.id)
                    d_row = await db.get(Detection, det.id)
                    dev_still = await db.get(TrustedDevice, rev_dev_row.token_hash)
                    del_audits = (
                        (
                            await db.execute(
                                select(AuditLog).where(AuditLog.action == "user.deleted")
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert u_row is not None and u_row.active is True
                assert d_row is not None and d_row.reviewed_by == reviewer.id
                assert dev_still is not None
                assert del_audits == []

                # Deactivating instead revokes session, token, and device while keeping reviewed_by.
                r_deact = await client.patch(
                    f"{PREFIX}/users/{reviewer.id}",
                    json={"active": False},
                    headers={**MERGE_PATCH, **admin_write},
                )
                assert r_deact.status_code == 200
                assert r_deact.json()["active"] is False

                ev = queue.get_nowait()
                assert ev.user_id == reviewer.id

                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=rev_read)
                ).status_code == 401
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {rev_raw_tok}"},
                    )
                ).status_code == 401

            async with env.writers() as db:
                d_after = await db.get(Detection, det.id)
                sess_after = await db.get(AuthSession, rev_sess_id)
                tok_after = await db.get(ApiToken, rev_tok_row.id)
                dev_after = await db.get(TrustedDevice, rev_dev_row.token_hash)
            assert d_after is not None and d_after.reviewed_by == reviewer.id
            assert sess_after is None
            assert tok_after is not None and tok_after.revoked_at is not None
            assert dev_after is None

    async def test_delete_user_without_reviews_returns_204_and_revokes_all(
        self, tmp_path: Path
    ) -> None:
        """Deleting an account without reviews returns 204, deletes user, audits, and notifies."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            doomed, _ = await _add_user(env.writers, username="doomed", role="viewer")
            _, admin_read, admin_write = await _session_headers(
                env.writers, admin, now=env.clock.utc()
            )
            doomed_sess_id, doomed_read, _ = await _session_headers(
                env.writers, doomed, now=env.clock.utc()
            )
            async with write(env.writers) as db:
                tok_row, doomed_tok = create_personal_token(
                    db, doomed, name="doomed-tok", role="viewer"
                )
                dev_row, _ = await issue_trusted_device(db, doomed.id, now=env.clock.utc())

            doomed_principal = Principal(
                kind="session",
                role="viewer",
                owner_type="user",
                user_id=doomed.id,
                session_id=doomed_sess_id,
            )
            async with (
                env.app.state.revocation_bus.subscribe(doomed_principal) as queue,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client,
            ):
                r_del = await client.delete(f"{PREFIX}/users/{doomed.id}", headers=admin_write)
                assert r_del.status_code == 204
                assert r_del.content == b""

                ev = queue.get_nowait()
                assert ev.user_id == doomed.id

                assert (
                    await client.get(f"{PREFIX}/users/{doomed.id}", headers=admin_read)
                ).status_code == 404
                assert (
                    await client.get(f"{PREFIX}/auth/session", headers=doomed_read)
                ).status_code == 401
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {doomed_tok}"},
                    )
                ).status_code == 401

                # Deleting unknown user -> 404.
                r_404 = await client.delete(f"{PREFIX}/users/{UNKNOWN_ID}", headers=admin_write)
                assert (r_404.status_code, r_404.json()["code"]) == (404, "not_found")

            async with env.writers() as db:
                assert await db.get(User, doomed.id) is None
                assert await db.get(AuthSession, doomed_sess_id) is None
                assert await db.get(ApiToken, tok_row.id) is None
                assert await db.get(TrustedDevice, dev_row.token_hash) is None
                (audit_row,) = (
                    (await db.execute(select(AuditLog).where(AuditLog.action == "user.deleted")))
                    .scalars()
                    .all()
                )
            assert audit_row.target_type == "user"
            assert audit_row.target_id == str(doomed.id)
            assert audit_row.changes is not None
            assert audit_row.changes["username"] == "doomed"
            assert audit_row.changes["sessions_revoked"] == 1
            assert audit_row.changes["tokens_revoked"] == 1
            assert audit_row.changes["trusted_devices_revoked"] == 1

    async def test_delete_last_admin_refused_and_concurrent_deletes_serialized(
        self, tmp_path: Path
    ) -> None:
        """Deleting the last active admin returns 409 conflict, including under concurrency."""
        async with _env(tmp_path) as env:
            admin_a, _ = await _add_user(env.writers, username="admin-a", role="admin")
            # Non-usable admins must not allow deleting the last usable admin.
            await _add_user(env.writers, username="admin-off", role="admin", active=False)
            async with write(env.writers) as db:
                db.add(
                    User(
                        username="admin-legacy",
                        password_hash="$2b$12$nonargon2legacyhashplaceholdervalue",
                        role="admin",
                        active=True,
                    )
                )
            _, _, write_a = await _session_headers(env.writers, admin_a, now=env.clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_last = await client.delete(f"{PREFIX}/users/{admin_a.id}", headers=write_a)
                assert (r_last.status_code, r_last.json()["code"]) == (409, "conflict")

                admin_b, _ = await _add_user(env.writers, username="admin-b", role="admin")
                _, _, write_b = await _session_headers(env.writers, admin_b, now=env.clock.utc())

                r1, r2 = await asyncio.gather(
                    client.delete(f"{PREFIX}/users/{admin_a.id}", headers=write_a),
                    client.delete(f"{PREFIX}/users/{admin_b.id}", headers=write_b),
                )
                assert sorted([r1.status_code, r2.status_code]) == [204, 409]
                conflict_resp = r1 if r1.status_code == 409 else r2
                assert conflict_resp.json()["code"] == "conflict"

            async with env.writers() as db:
                assert await active_admin_count(db) == 1

    async def test_delete_two_admins_concurrently_cross_targeting_leaves_one_admin(
        self, tmp_path: Path
    ) -> None:
        """L5: Two admins concurrently deleting each other resolve [204, 401] with 1 admin left."""
        async with _env(tmp_path) as env:
            admin_a, _ = await _add_user(env.writers, username="admin-a", role="admin")
            admin_b, _ = await _add_user(env.writers, username="admin-b", role="admin")
            _, _, write_a = await _session_headers(env.writers, admin_a, now=env.clock.utc())
            _, _, write_b = await _session_headers(env.writers, admin_b, now=env.clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r1, r2 = await asyncio.gather(
                    client.delete(f"{PREFIX}/users/{admin_b.id}", headers=write_a),
                    client.delete(f"{PREFIX}/users/{admin_a.id}", headers=write_b),
                )
            assert sorted([r1.status_code, r2.status_code]) == [204, 401]
            denied = r1 if r1.status_code == 401 else r2
            assert denied.json()["code"] == "unauthenticated"

            async with env.writers() as db:
                assert await active_admin_count(db) == 1

    @pytest.mark.parametrize(
        ("scheme", "expected_cookie", "expect_secure"),
        [
            pytest.param("http", HTTP_SESSION_COOKIE_NAME, False, id="plain-http"),
            pytest.param("https", HTTPS_SESSION_COOKIE_NAME, True, id="https"),
        ],
    )
    async def test_self_delete_clears_scheme_matched_cookie(
        self,
        tmp_path: Path,
        scheme: str,
        expected_cookie: str,
        expect_secure: bool,
    ) -> None:
        """Self-deletion clears the scheme-appropriate session cookie on HTTP and HTTPS."""
        is_https = scheme == "https"
        async with _env(tmp_path) as env:
            await _add_user(env.writers, username="keep-admin", role="admin")
            leaving, _ = await _add_user(env.writers, username="leaving-admin", role="admin")
            _, _, write_h = await _session_headers(
                env.writers, leaving, now=env.clock.utc(), https=is_https
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app),
                base_url=f"{scheme}://station.local",
            ) as client:
                resp = await client.delete(
                    f"{PREFIX}/users/{leaving.id}",
                    headers={**write_h, "Origin": f"{scheme}://station.local"},
                )
            assert resp.status_code == 204
            cookies = _parse_set_cookies(resp)
            assert expected_cookie in cookies
            assert cookies[expected_cookie]["max-age"] == "0"
            assert ("secure" in cookies[expected_cookie]) is expect_secure


@pytest.mark.integration
class TestAuditLogRoute:
    """``GET /audit-log`` ordering, filtering, pagination, and EXPLAIN QUERY PLAN checks."""

    async def test_audit_log_ordering_filters_and_cursor_pagination(self, tmp_path: Path) -> None:
        """GET /audit-log returns newest-first pages with actor_id, action, from, and to filters."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            _, admin_read, _ = await _session_headers(env.writers, admin, now=env.clock.utc())

            actor_1 = str(admin.id)
            actor_2 = str(uuid7())
            t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)

            e1_id = uuid.UUID("0193f1c2-0000-7000-8000-000000000011")
            e2_id = uuid.UUID("0193f1c2-0000-7000-8000-000000000012")
            e3_id = uuid.UUID("0193f1c2-0000-7000-8000-000000000013")
            e4_id = uuid.UUID("0193f1c2-0000-7000-8000-000000000014")
            e5_id = uuid.UUID("0193f1c2-0000-7000-8000-000000000015")

            async with write(env.writers) as db:
                db.add_all(
                    [
                        AuditLog(
                            id=e1_id,
                            occurred_at=t0,
                            actor_type="user",
                            actor_id=actor_1,
                            actor_name="admin",
                            action="user.created",
                            target_type="user",
                            target_id=actor_2,
                            outcome="success",
                            client_ip="10.0.0.1",
                            request_id="req-1",
                            changes={"username": "bob"},
                        ),
                        # e2 and e3 share occurred_at -> ordered id DESC (e3 before e2).
                        AuditLog(
                            id=e2_id,
                            occurred_at=t0 + timedelta(seconds=10),
                            actor_type="user",
                            actor_id=actor_1,
                            actor_name="admin",
                            action="user.updated",
                            target_type="user",
                            target_id=actor_2,
                            outcome="success",
                        ),
                        AuditLog(
                            id=e3_id,
                            occurred_at=t0 + timedelta(seconds=10),
                            actor_type="user",
                            actor_id=actor_2,
                            actor_name="bob",
                            action="auth.login_succeeded",
                            outcome="success",
                        ),
                        AuditLog(
                            id=e4_id,
                            occurred_at=t0 + timedelta(seconds=20),
                            actor_type="system",
                            actor_id=None,
                            actor_name="bob",
                            action="auth.login_failed",
                            outcome="failed",
                            changes={"reason": "invalid_credentials"},
                        ),
                        AuditLog(
                            id=e5_id,
                            occurred_at=t0 + timedelta(seconds=30),
                            actor_type="token",
                            actor_id=actor_2,
                            actor_name="cli-tok",
                            action="settings.updated",
                            target_type="settings",
                            target_id="storage",
                            outcome="success",
                        ),
                    ]
                )

            expected_all = [str(x) for x in (e5_id, e4_id, e3_id, e2_id, e1_id)]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                # Full cursor walk, limit=2.
                collected: list[dict[str, Any]] = []
                cursor: str | None = None
                while True:
                    params: dict[str, Any] = {"limit": 2}
                    if cursor is not None:
                        params["cursor"] = cursor
                    r = await client.get(f"{PREFIX}/audit-log", params=params, headers=admin_read)
                    assert r.status_code == 200
                    body = r.json()
                    collected.extend(body["items"])
                    cursor = body["next_cursor"]
                    if cursor is None:
                        break
                assert [item["id"] for item in collected] == expected_all

                # Check target serialization (present vs null) and actor fields.
                by_id = {item["id"]: item for item in collected}
                assert by_id[str(e1_id)]["target"] == {"type": "user", "id": actor_2}
                assert by_id[str(e1_id)]["actor"] == {
                    "type": "user",
                    "id": actor_1,
                    "name": "admin",
                }
                assert by_id[str(e1_id)]["client_ip"] == "10.0.0.1"
                assert by_id[str(e1_id)]["request_id"] == "req-1"
                assert by_id[str(e3_id)]["target"] is None

                # actor_id filter.
                r_actor = await client.get(
                    f"{PREFIX}/audit-log", params={"actor_id": actor_1}, headers=admin_read
                )
                assert [i["id"] for i in r_actor.json()["items"]] == [str(e2_id), str(e1_id)]

                # action exact match vs trailing-dot prefix match.
                r_exact = await client.get(
                    f"{PREFIX}/audit-log",
                    params={"action": "auth.login_succeeded"},
                    headers=admin_read,
                )
                assert [i["id"] for i in r_exact.json()["items"]] == [str(e3_id)]

                r_no_partial = await client.get(
                    f"{PREFIX}/audit-log",
                    params={"action": "auth.login"},
                    headers=admin_read,
                )
                assert r_no_partial.json()["items"] == []

                r_prefix = await client.get(
                    f"{PREFIX}/audit-log", params={"action": "user."}, headers=admin_read
                )
                assert [i["id"] for i in r_prefix.json()["items"]] == [str(e2_id), str(e1_id)]

                r_auth_prefix = await client.get(
                    f"{PREFIX}/audit-log", params={"action": "auth."}, headers=admin_read
                )
                assert [i["id"] for i in r_auth_prefix.json()["items"]] == [
                    str(e4_id),
                    str(e3_id),
                ]

                # from (inclusive) and to (exclusive) window.
                r_window = await client.get(
                    f"{PREFIX}/audit-log",
                    params={
                        "from": (t0 + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
                        "to": (t0 + timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
                    },
                    headers=admin_read,
                )
                assert [i["id"] for i in r_window.json()["items"]] == [
                    str(e4_id),
                    str(e3_id),
                    str(e2_id),
                ]

                # Invalid range (to <= from) and invalid cursor -> 422.
                r_bad_range = await client.get(
                    f"{PREFIX}/audit-log",
                    params={
                        "from": (t0 + timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
                        "to": (t0 + timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
                    },
                    headers=admin_read,
                )
                assert (r_bad_range.status_code, r_bad_range.json()["code"]) == (
                    422,
                    "validation_failed",
                )

                r_bad_cur = await client.get(
                    f"{PREFIX}/audit-log", params={"cursor": "bad-cursor"}, headers=admin_read
                )
                assert (r_bad_cur.status_code, r_bad_cur.json()["code"]) == (
                    422,
                    "validation_failed",
                )

    async def test_audit_log_explain_query_plans_use_audit_indexes(self, tmp_path: Path) -> None:
        """Default, actor_id, from-to, exact action, and cursor queries all hit audit indexes."""
        async with _env(tmp_path) as env:
            admin, _ = await _add_user(env.writers, username="admin", role="admin")
            _, admin_read, _ = await _session_headers(env.writers, admin, now=env.clock.utc())
            t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
            async with write(env.writers) as db:
                for idx in range(5):
                    record_audit(
                        db,
                        actor_type="user",
                        actor_id=str(admin.id),
                        actor_name="admin",
                        action="user.updated",
                        outcome="success",
                        occurred_at=t0 + timedelta(seconds=idx),
                    )

            captured: list[tuple[str, list[object]]] = []

            def _capture(
                _conn: Any,
                _cursor: Any,
                statement: str,
                parameters: Any,
                _context: Any,
                _executemany: bool,
            ) -> None:
                if "FROM audit_log" in statement:
                    params = list(parameters) if isinstance(parameters, (list, tuple)) else []
                    captured.append((statement, params))

            event.listen(env.reader.sync_engine, "before_cursor_execute", _capture)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    t_from = (t0 + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
                    t_to = (t0 + timedelta(seconds=4)).isoformat().replace("+00:00", "Z")

                    cases: list[tuple[str, dict[str, Any], str]] = [
                        ("default", {"limit": 2}, "ix_audit_log_occurred_at"),
                        ("from-to", {"from": t_from, "to": t_to}, "ix_audit_log_occurred_at"),
                        ("actor_id", {"actor_id": str(admin.id)}, "ix_audit_log_actor_id"),
                        (
                            "actor_id+from-to",
                            {"actor_id": str(admin.id), "from": t_from, "to": t_to},
                            "ix_audit_log_actor_id",
                        ),
                        ("exact-action", {"action": "user.updated"}, "ix_audit_log_action"),
                    ]

                    first_cursor: str | None = None
                    for label, params, expected_index in cases:
                        captured.clear()
                        r = await client.get(
                            f"{PREFIX}/audit-log", params=params, headers=admin_read
                        )
                        assert r.status_code == 200, label
                        if label == "default":
                            first_cursor = r.json()["next_cursor"]
                        assert len(captured) == 1, (label, captured)
                        sql, sql_params = captured[0]
                        plan = _explain(env.db_path, sql, sql_params)
                        assert expected_index in plan, (
                            f"{label}: expected {expected_index}:\n{plan}"
                        )
                        assert "TEMP B-TREE" not in plan, (
                            f"{label}: unexpected TEMP B-TREE:\n{plan}"
                        )
                        assert "SCAN audit_log\n" not in (plan + "\n")

                    assert first_cursor is not None
                    captured.clear()
                    r_page2 = await client.get(
                        f"{PREFIX}/audit-log",
                        params={"limit": 2, "cursor": first_cursor},
                        headers=admin_read,
                    )
                    assert r_page2.status_code == 200
                    assert len(captured) == 1
                    sql2, sql2_params = captured[0]
                    plan2 = _explain(env.db_path, sql2, sql2_params)
                    assert "SEARCH audit_log USING INDEX ix_audit_log_occurred_at" in plan2, plan2
                    assert "TEMP B-TREE" not in plan2, plan2

                    # Trailing-dot action prefix uses ix_audit_log_action range SEARCH (never a
                    # full table scan). Because ix_audit_log_action is (action, occurred_at DESC,
                    # id DESC), ordering across multiple matching actions uses a TEMP B-TREE.
                    captured.clear()
                    r_prefix = await client.get(
                        f"{PREFIX}/audit-log",
                        params={"action": "user."},
                        headers=admin_read,
                    )
                    assert r_prefix.status_code == 200
                    assert len(captured) == 1
                    sql_prefix, sql_prefix_params = captured[0]
                    plan_prefix = _explain(env.db_path, sql_prefix, sql_prefix_params)
                    assert "SEARCH audit_log USING INDEX ix_audit_log_action" in plan_prefix, (
                        plan_prefix
                    )
                    assert "SCAN audit_log\n" not in (plan_prefix + "\n")
            finally:
                event.remove(env.reader.sync_engine, "before_cursor_execute", _capture)
