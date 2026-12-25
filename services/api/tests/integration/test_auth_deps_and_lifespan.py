"""Integration tests for non-pinning auth deps, 403 audit bounds, and resilient API lifespan.

Covers:
- R2: non-pinning resolve_principal (streaming pool.checkedout() == 0 invariant),
  Bearer/cookie/Basic auth resolution across HTTP and HTTPS, CSRF enforcement
  (L-5), require_role (rank, session_required, scope A-9), rate-bounded 403
  denied audit rows counted under the M-6 refusal partition.
- R3: resilient lifespan on schema-3 and foreign databases, locked-DB startup
  with lazy background fleet-agent.token retry and error-log throttling (B1-F13,
  Addendum #8), opt-in API_FLEET_TOKEN_PATH, and offline-safe retention loop
  enforcing row caps even when clock_synchronized() returns False.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import structlog.testing
from fastapi import Depends, FastAPI
from fastapi.responses import StreamingResponse
from silvasonic.api.app import create_app
from silvasonic.api.auth.audit import AUDIT_ACTION_DENIED
from silvasonic.api.auth.crypto import hash_password, hash_token
from silvasonic.api.auth.deps import require_csrf, require_role, resolve_principal
from silvasonic.api.auth.middleware import (
    CSRF_HEADER,
    HTTP_SESSION_COOKIE_NAME,
    HTTPS_SESSION_COOKIE_NAME,
)
from silvasonic.api.auth.policy import Principal
from silvasonic.api.auth.retention import (
    AUDIT_LOG_REFUSAL_MAX_ROWS,
    THROTTLE_MAX_ROWS,
    prune_auth_row_caps,
    prune_auth_tables,
)
from silvasonic.api.auth.sessions import LAST_USED_TOUCH_INTERVAL, create_session
from silvasonic.api.auth.tokens import (
    create_personal_token,
    issue_fleet_agent_token,
    verify_api_token,
)
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import ApiToken, AuditLog, AuthSession
from silvasonic.core.database.models.system import User
from silvasonic.core.database.schema import migrate, migrations
from silvasonic.core.database.session import BUSY_TIMEOUT_MS, create_station_engine
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool
from starlette.types import Message

from ._factories import StaticStatus


class _FakeClock:
    """Deterministic injectable monotonic clock (Addendum #2)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _mock_service_context() -> MagicMock:
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=context)
    context.__aexit__ = AsyncMock(return_value=None)
    return context


async def _init_db(
    db_path: Path,
    *,
    busy_timeout_ms: int | None = None,
) -> tuple[AsyncEngine, AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Create a schema-5 SQLite station DB and matching read-only + writable engines."""
    writer = create_station_engine(db_path)
    if busy_timeout_ms is not None:

        def _short_timeout(dbapi_conn: Any, _record: Any) -> None:
            cur = dbapi_conn.cursor()
            try:
                cur.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
            finally:
                cur.close()

        event.listen(writer.sync_engine, "connect", _short_timeout)

    async with writer.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    reader = create_station_engine(db_path, read_only=True)
    writers = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
    return reader, writer, writers


async def _add_user(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    role: str = "viewer",
    active: bool = True,
) -> User:
    pw_hash = await hash_password(f"pw-{secrets.token_hex(12)}")
    now = datetime.now(UTC)
    user = User(
        username=username,
        password_hash=pw_hash,
        role=role,
        active=active,
        created_at=now,
        updated_at=now,
    )
    async with write(writers) as db:
        db.add(user)
    return user


def _mount_test_routes(app: FastAPI) -> None:
    """Mount ephemeral test routes exercising auth deps without touching production routes."""

    @app.get("/api/v1/_test/viewer")
    async def viewer_get(
        principal: Principal = Depends(require_role("viewer")),
    ) -> dict[str, Any]:
        return {
            "kind": principal.kind,
            "role": principal.role,
            "username": principal.user.username if principal.user is not None else None,
        }

    @app.post("/api/v1/_test/operator")
    async def operator_post(
        principal: Principal = Depends(require_role("operator")),
    ) -> dict[str, str]:
        return {"role": principal.role}

    @app.post("/api/v1/_test/admin-session")
    async def admin_session_post(
        principal: Principal = Depends(require_role("admin", session_required=True)),
    ) -> dict[str, str]:
        return {"role": principal.role}

    @app.post("/api/v1/_test/scoped")
    async def scoped_post(
        principal: Principal = Depends(require_role("operator", scope="env.write")),
    ) -> dict[str, str]:
        return {"role": principal.role}

    @app.post("/api/v1/_test/csrf-only")
    async def csrf_only(_csrf: None = Depends(require_csrf)) -> dict[str, str]:
        return {"ok": "yes"}


@pytest.mark.integration
class TestNonPinningPrincipalAndStreaming:
    """resolve_principal closes its DB session before streaming begins (R2, Mutation #3)."""

    async def test_streaming_route_does_not_pin_reader_or_writer_pool(self, tmp_path: Path) -> None:
        """Reading 1 byte of a guarded stream and pausing holds 0 checked-out connections."""
        db_path = tmp_path / "stream.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            user = await _add_user(writers, username="stream-viewer", role="viewer")
            now = datetime.now(UTC)
            stale_touch_at = now - LAST_USED_TOUCH_INTERVAL - timedelta(minutes=1)
            async with write(writers) as db:
                session_row, raw_session = create_session(db, user, now=now)
                session_row.last_used_at = stale_touch_at
                token_row, raw_token = create_personal_token(
                    db, user, name="stream-tok", role="viewer", now=now
                )
                token_row.last_used_at = stale_touch_at

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            first_byte_sent = asyncio.Event()
            release_stream = asyncio.Event()

            @app.get("/api/v1/_test/stream")
            async def guarded_stream(
                principal: Principal = Depends(require_role("viewer")),
            ) -> StreamingResponse:
                assert principal.user is not None
                assert principal.user.username == "stream-viewer"

                async def body() -> AsyncIterator[bytes]:
                    yield b"A"
                    first_byte_sent.set()
                    await release_stream.wait()
                    yield b"BC"

                return StreamingResponse(body(), media_type="application/octet-stream")

            async def _exercise_stream(label: str, headers: dict[str, str]) -> None:
                first_byte_sent.clear()
                release_stream.clear()
                chunks: list[bytes] = []
                status_seen: list[int] = []

                scope: dict[str, Any] = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/v1/_test/stream",
                    "raw_path": b"/api/v1/_test/stream",
                    "query_string": b"",
                    "headers": [
                        (b"host", b"station.local"),
                        *((k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()),
                    ],
                    "client": ("198.51.100.5", 55555),
                    "server": ("station.local", 80),
                }

                disconnect_event = asyncio.Event()
                request_sent = False

                async def receive() -> dict[str, Any]:
                    nonlocal request_sent
                    if not request_sent:
                        request_sent = True
                        return {"type": "http.request", "body": b"", "more_body": False}
                    await disconnect_event.wait()
                    return {"type": "http.disconnect"}

                async def send(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        status_seen.append(int(message["status"]))
                    elif message["type"] == "http.response.body":
                        chunks.append(bytes(message.get("body", b"")))

                assert isinstance(reader.pool, QueuePool)
                assert isinstance(writer.pool, QueuePool)
                task = asyncio.create_task(app(scope, receive, send))
                try:
                    await asyncio.wait_for(first_byte_sent.wait(), timeout=5.0)
                    assert status_seen == [200], label
                    assert b"".join(chunks) == b"A", label
                    # CRITICAL INVARIANT: 0 pooled connections checked out while stream is paused!
                    assert reader.pool.checkedout() == 0, f"{label} pinned reader pool"
                    assert writer.pool.checkedout() == 0, f"{label} pinned auth_writer pool"
                finally:
                    release_stream.set()
                    await asyncio.wait_for(task, timeout=5.0)
                    disconnect_event.set()

                assert b"".join(chunks) == b"ABC", label

            # Use a raw ASGI stream receiver so we pause cleanly after the very first chunk!
            for label, headers in (
                ("session", {"cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"}),
                ("bearer", {"authorization": f"Bearer {raw_token}"}),
            ):
                await _exercise_stream(label, headers)

            # Opportunistic last_used_at touch also updated both rows cleanly.
            async with writers() as db:
                refreshed_session = await db.get(AuthSession, session_row.id)
                refreshed_token = await db.get(ApiToken, token_row.id)
                assert refreshed_session is not None
                assert refreshed_session.last_used_at > stale_touch_at
                assert refreshed_token is not None
                assert refreshed_token.last_used_at is not None
                assert refreshed_token.last_used_at > stale_touch_at
        finally:
            await reader.dispose()
            await writer.dispose()


@pytest.mark.integration
class TestAuthResolutionCsrfRolesAndAudit:
    """Bearer, cookie (HTTP/HTTPS), Basic ignored, CSRF (L-5), scopes (A-9), 403 audit (M-6)."""

    async def test_credentials_csrf_and_schemes_http_and_https(self, tmp_path: Path) -> None:
        """Tests L-5 CSRF, HTTP/HTTPS cookies, Basic ignored, and /info untouched."""
        db_path = tmp_path / "auth.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            user = await _add_user(writers, username="op-user", role="operator")
            async with write(writers) as db:
                _, raw_session = create_session(db, user)
                _, raw_token = create_personal_token(db, user, name="cli", role="operator")

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_TRUSTED_PROXIES="127.0.0.1"),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as http_client:
                # Existing GET /api/v1/info stays unauthenticated (setup_required=False).
                info = await http_client.get("/api/v1/info")
                assert info.status_code == 200
                assert info.json()["setup_required"] is False
                assert info.json()["auth_methods"] == []

                # GET with no credentials -> 401 unauthenticated.
                r_no_auth = await http_client.get("/api/v1/_test/viewer")
                assert (r_no_auth.status_code, r_no_auth.json()["code"]) == (401, "unauthenticated")

                # Authorization: Basic is ignored cleanly (falls through to session cookie or 401).
                r_basic_only = await http_client.get(
                    "/api/v1/_test/viewer",
                    headers={"Authorization": "Basic dXNlcjpwYXNz"},
                )
                assert (r_basic_only.status_code, r_basic_only.json()["code"]) == (
                    401,
                    "unauthenticated",
                )
                r_basic_with_cookie = await http_client.get(
                    "/api/v1/_test/viewer",
                    headers={
                        "Authorization": "Basic dXNlcjpwYXNz",
                        "Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}",
                    },
                )
                assert r_basic_with_cookie.status_code == 200
                assert r_basic_with_cookie.json()["kind"] == "session"

                # Invalid Bearer does NOT fall back to session cookie.
                r_bad_bearer = await http_client.get(
                    "/api/v1/_test/viewer",
                    headers={
                        "Authorization": "Bearer sst_invalid_token_value",
                        "Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}",
                    },
                )
                assert (r_bad_bearer.status_code, r_bad_bearer.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

                # L-5 CSRF test 1: unsafe + valid session cookie + no CSRF -> 403.
                r_cookie_no_csrf = await http_client.post(
                    "/api/v1/_test/operator",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                )
                assert (r_cookie_no_csrf.status_code, r_cookie_no_csrf.json()["code"]) == (
                    403,
                    "csrf_rejected",
                )

                # Unsafe + valid session cookie + CSRF header -> 200.
                r_cookie_csrf = await http_client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}",
                        CSRF_HEADER: "1",
                    },
                )
                assert r_cookie_csrf.status_code == 200

                # L-5 CSRF test 2: unsafe + Bearer token + NO CSRF header -> 200.
                r_bearer_no_csrf = await http_client.post(
                    "/api/v1/_test/operator",
                    headers={"Authorization": f"Bearer {raw_token}"},
                )
                assert r_bearer_no_csrf.status_code == 200

                # L-5 CSRF test 3: unsafe + NEITHER credential NOR CSRF header -> 403 csrf_rejected.
                r_anon_no_csrf = await http_client.post("/api/v1/_test/operator")
                assert (r_anon_no_csrf.status_code, r_anon_no_csrf.json()["code"]) == (
                    403,
                    "csrf_rejected",
                )

                # L-5 CSRF test 4: unsafe + NO credential + WITH CSRF header -> 401 unauthenticated.
                r_anon_with_csrf = await http_client.post(
                    "/api/v1/_test/operator",
                    headers={CSRF_HEADER: "1"},
                )
                assert (r_anon_with_csrf.status_code, r_anon_with_csrf.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

                # Standalone require_csrf dependency (used by a1h on /setup and /auth/login).
                r_csrf_dep_fail = await http_client.post("/api/v1/_test/csrf-only")
                assert (r_csrf_dep_fail.status_code, r_csrf_dep_fail.json()["code"]) == (
                    403,
                    "csrf_rejected",
                )
                r_csrf_dep_ok = await http_client.post(
                    "/api/v1/_test/csrf-only", headers={CSRF_HEADER: "1"}
                )
                assert r_csrf_dep_ok.status_code == 200

            # HTTPS scheme: __Host-Http- works, plain silvasonic_session NEVER shadows it!
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://station.local"
            ) as https_client:
                r_https_plain_only = await https_client.get(
                    "/api/v1/_test/viewer",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                )
                assert (r_https_plain_only.status_code, r_https_plain_only.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

                r_https_host_cookie = await https_client.get(
                    "/api/v1/_test/viewer",
                    headers={"Cookie": f"{HTTPS_SESSION_COOKIE_NAME}={raw_session}"},
                )
                assert r_https_host_cookie.status_code == 200

                r_https_post_ok = await https_client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Cookie": f"{HTTPS_SESSION_COOKIE_NAME}={raw_session}",
                        "Origin": "https://station.local",
                        CSRF_HEADER: "1",
                    },
                )
                assert r_https_post_ok.status_code == 200

                r_https_post_wrong_scheme = await https_client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Cookie": f"{HTTPS_SESSION_COOKIE_NAME}={raw_session}",
                        "Origin": "http://station.local",
                        CSRF_HEADER: "1",
                    },
                )
                assert (
                    r_https_post_wrong_scheme.status_code,
                    r_https_post_wrong_scheme.json()["code"],
                ) == (403, "csrf_rejected")
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_require_role_scope_and_session_required_and_403_audit_bounds(
        self, tmp_path: Path
    ) -> None:
        """Tests role rank, session_required, A-9 scope, and M-6 rate-bounded 403 audit."""
        db_path = tmp_path / "roles.db"
        reader, writer, writers = await _init_db(db_path)
        clock = _FakeClock()
        try:
            admin = await _add_user(writers, username="admin-u", role="admin")
            viewer_a = await _add_user(writers, username="viewer-a", role="viewer")
            viewer_b = await _add_user(writers, username="viewer-b", role="viewer")
            viewer_c = await _add_user(writers, username="viewer-c", role="viewer")
            operator_u = await _add_user(writers, username="op-u", role="operator")

            async with write(writers) as db:
                _, admin_session = create_session(db, admin)
                _, admin_token = create_personal_token(db, admin, name="adm-tok", role="admin")
                _, ro_token = create_personal_token(
                    db, admin, name="ro-tok", role="admin", scopes=["read"]
                )
                _, op_token = create_personal_token(db, operator_u, name="op-tok", role="operator")
                _, va_token = create_personal_token(db, viewer_a, name="va-tok", role="viewer")
                _, vb_token = create_personal_token(db, viewer_b, name="vb-tok", role="viewer")
                _, vc_token = create_personal_token(db, viewer_c, name="vc-tok", role="viewer")

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                monotonic=clock,
            )
            _mount_test_routes(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                # session_required refuses API token with 403 session_required and accepts session.
                r_tok_sess = await client.post(
                    "/api/v1/_test/admin-session",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert (r_tok_sess.status_code, r_tok_sess.json()["code"]) == (
                    403,
                    "session_required",
                )
                r_adm_sess = await client.post(
                    "/api/v1/_test/admin-session",
                    headers={
                        "Cookie": f"{HTTP_SESSION_COOKIE_NAME}={admin_session}",
                        CSRF_HEADER: "1",
                    },
                )
                assert r_adm_sess.status_code == 200

                # A-9 operation scope via HTTP: read-only token refused, full operator passes.
                r_ro_scoped = await client.post(
                    "/api/v1/_test/scoped",
                    headers={"Authorization": f"Bearer {ro_token}"},
                )
                assert (r_ro_scoped.status_code, r_ro_scoped.json()["code"]) == (403, "forbidden")

                r_full_scoped = await client.post(
                    "/api/v1/_test/scoped",
                    headers={"Authorization": f"Bearer {op_token}"},
                )
                assert r_full_scoped.status_code == 200

                # Scoped principal with invented scope via dependency override on resolve_principal.
                def _override_principal(principal: Principal) -> None:
                    app.dependency_overrides[resolve_principal] = lambda: principal

                try:
                    _override_principal(
                        Principal(
                            kind="token",
                            role="operator",
                            owner_type="user",
                            user_id=operator_u.id,
                            username=operator_u.username,
                            token_id=admin.id,
                            token_name="scoped-op",
                            scopes=("env.write",),
                        )
                    )
                    assert (await client.post("/api/v1/_test/scoped")).status_code == 200

                    _override_principal(
                        Principal(
                            kind="token",
                            role="operator",
                            owner_type="user",
                            user_id=operator_u.id,
                            username=operator_u.username,
                            token_id=admin.id,
                            token_name="scoped-wrong",
                            scopes=("other.scope",),
                        )
                    )
                    r_wrong_scope = await client.post("/api/v1/_test/scoped")
                    assert (r_wrong_scope.status_code, r_wrong_scope.json()["code"]) == (
                        403,
                        "forbidden",
                    )

                    _override_principal(
                        Principal(
                            kind="token",
                            role="viewer",
                            owner_type="user",
                            user_id=viewer_a.id,
                            username=viewer_a.username,
                            token_id=admin.id,
                            token_name="scoped-viewer",
                            scopes=("env.write",),
                        )
                    )
                    r_low_rank = await client.post("/api/v1/_test/scoped")
                    assert (r_low_rank.status_code, r_low_rank.json()["code"]) == (403, "forbidden")
                finally:
                    app.dependency_overrides.clear()

                # Reset clock past 60 s and clear prior rows to verify 10/min actor & 20/min caps.
                clock.advance(120.0)
                async with write(writers) as db:
                    for row in (await db.execute(select(AuditLog))).scalars().all():
                        await db.delete(row)

                # Seed 2 operational audit rows that must NEVER be evicted by refusal cap (M-6).
                async with write(writers) as db:
                    for idx in range(2):
                        db.add(
                            AuditLog(
                                occurred_at=datetime.now(UTC) - timedelta(days=10 - idx),
                                actor_type="user",
                                actor_name="owner",
                                action="user.created",
                                outcome="success",
                            )
                        )

                # Actor A triggers 15 403s within 1 minute -> per-actor cap writes exactly 10.
                for _ in range(15):
                    resp = await client.post(
                        "/api/v1/_test/operator",
                        headers={"Authorization": f"Bearer {va_token}"},
                    )
                    assert resp.status_code == 403

                async with writers() as db:
                    denied_after_a = (
                        (
                            await db.execute(
                                select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(denied_after_a) == 10
                assert all(r.outcome == "denied" for r in denied_after_a)

                # Actors B (10 attempts) and C (5 attempts) -> global cap holds total to 20/min.
                for tok, count in ((vb_token, 10), (vc_token, 5)):
                    for _ in range(count):
                        resp = await client.post(
                            "/api/v1/_test/operator",
                            headers={"Authorization": f"Bearer {tok}"},
                        )
                        assert resp.status_code == 403

                async with writers() as db:
                    denied_after_all = (
                        (
                            await db.execute(
                                select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(denied_after_all) == 20

                # After 61 s window advances, new denied rows are written again.
                clock.advance(61.0)
                for _ in range(5):
                    resp = await client.post(
                        "/api/v1/_test/operator",
                        headers={"Authorization": f"Bearer {va_token}"},
                    )
                    assert resp.status_code == 403

                async with writers() as db:
                    denied_total = (
                        (
                            await db.execute(
                                select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(denied_total) == 25

            # M-6 proof: 403 denied rows fall under refusal cap, never operational cap.
            prune_res = await prune_auth_row_caps(
                writers,
                audit_max_rows=5,
                audit_refusal_max_rows=3,
                batch_pause_s=0.0,
            )
            assert prune_res.audit_refusal_cap_deleted == 22
            assert prune_res.audit_cap_deleted == 0

            async with writers() as db:
                remaining_ops = (
                    (await db.execute(select(AuditLog).where(AuditLog.action == "user.created")))
                    .scalars()
                    .all()
                )
                remaining_denied = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(remaining_ops) == 2
            assert len(remaining_denied) == 3
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_opportunistic_last_used_touch_uses_short_busy_timeout_and_restores_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Opportunistic touches lower SQLite busy_timeout and restore 5000 ms (L-4)."""
        import silvasonic.api.auth.deps as deps_mod

        db_path = tmp_path / "touch_timeout.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            user = await _add_user(writers, username="reader-u", role="viewer")
            stale_at = datetime.now(UTC) - (LAST_USED_TOUCH_INTERVAL * 4)
            async with write(writers) as db:
                session_row, raw_session = create_session(db, user, now=stale_at)
                session_row.last_used_at = stale_at
                token_row, raw_token = create_personal_token(
                    db, user, name="tok-touch", role="viewer", now=stale_at
                )
                token_row.last_used_at = stale_at

            observed_timeouts: list[tuple[str, int]] = []
            orig_touch_session = deps_mod.touch_session_last_used
            orig_touch_token = deps_mod.touch_token_last_used

            async def spy_touch_session(
                db: AsyncSession, session_id: Any, *, now: datetime | None = None
            ) -> bool:
                timeout_ms = int((await db.execute(text("PRAGMA busy_timeout"))).scalar_one())
                observed_timeouts.append(("session", timeout_ms))
                return await orig_touch_session(db, session_id, now=now)

            async def spy_touch_token(
                db: AsyncSession, token_id: Any, *, now: datetime | None = None
            ) -> bool:
                timeout_ms = int((await db.execute(text("PRAGMA busy_timeout"))).scalar_one())
                observed_timeouts.append(("token", timeout_ms))
                return await orig_touch_token(db, token_id, now=now)

            monkeypatch.setattr(deps_mod, "touch_session_last_used", spy_touch_session)
            monkeypatch.setattr(deps_mod, "touch_token_last_used", spy_touch_token)

            def on_writer_exec(
                conn: Any,
                _cursor: Any,
                statement: str,
                _parameters: Any,
                _context: Any,
                _executemany: bool,
            ) -> None:
                if "INSERT INTO audit_log" in statement:
                    raw_cursor = conn.connection.cursor()
                    try:
                        raw_cursor.execute("PRAGMA busy_timeout")
                        row = raw_cursor.fetchone()
                        assert row is not None
                        observed_timeouts.append(("denied_audit", int(row[0])))
                    finally:
                        raw_cursor.close()

            event.listen(writer.sync_engine, "before_cursor_execute", on_writer_exec)
            try:
                app = create_app(
                    ApiSettings(API_STORAGE_PATH=tmp_path),
                    engine=reader,
                    auth_writer=writer,
                    status_source=StaticStatus(beats=[]),
                )
                _mount_test_routes(app)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://station.local"
                ) as client:
                    r_sess = await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                    )
                    r_tok = await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Authorization": f"Bearer {raw_token}"},
                    )
                    r_denied = await client.post(
                        "/api/v1/_test/operator",
                        headers={"Authorization": f"Bearer {raw_token}"},
                    )
            finally:
                event.remove(writer.sync_engine, "before_cursor_execute", on_writer_exec)

            assert r_sess.status_code == 200
            assert r_tok.status_code == 200
            assert r_denied.status_code == 403
            assert [label for label, _ in observed_timeouts] == [
                "session",
                "token",
                "denied_audit",
            ]
            assert all(0 < ms <= 250 for _, ms in observed_timeouts), (
                f"Expected short busy_timeout for opportunistic writes, got {observed_timeouts}"
            )

            # Regular writes on the pooled connection must still have the full default timeout.
            async with write(writers) as db:
                restored_ms = int((await db.execute(text("PRAGMA busy_timeout"))).scalar_one())
            assert restored_ms == BUSY_TIMEOUT_MS
            assert isinstance(writer.pool, QueuePool)
            assert writer.pool.checkedout() == 0
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_read_only_token_allowed_on_get_and_denied_on_unscoped_writes(
        self, tmp_path: Path
    ) -> None:
        """Read-only token passes GET and is refused 403 on unscoped POST/PATCH/DELETE (M-5, R8)."""
        db_path = tmp_path / "ro_token_writes.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            admin = await _add_user(writers, username="ro-admin", role="admin")
            async with write(writers) as db:
                _, ro_token = create_personal_token(
                    db, admin, name="ro-tok", role="admin", scopes=["read"]
                )
                _, rw_token = create_personal_token(
                    db, admin, name="rw-tok", role="operator", scopes=None
                )

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )

            @app.get("/api/v1/_test/unscoped-op")
            async def unscoped_get(
                principal: Principal = Depends(require_role("operator")),
            ) -> dict[str, str]:
                return {"role": principal.role}

            @app.post("/api/v1/_test/unscoped-op")
            async def unscoped_post(
                principal: Principal = Depends(require_role("operator")),
            ) -> dict[str, str]:
                return {"role": principal.role}

            @app.patch("/api/v1/_test/unscoped-op")
            async def unscoped_patch(
                principal: Principal = Depends(require_role("operator")),
            ) -> dict[str, str]:
                return {"role": principal.role}

            @app.delete("/api/v1/_test/unscoped-op")
            async def unscoped_delete(
                principal: Principal = Depends(require_role("operator")),
            ) -> dict[str, str]:
                return {"role": principal.role}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                r_get = await client.get(
                    "/api/v1/_test/unscoped-op",
                    headers={"Authorization": f"Bearer {ro_token}"},
                )
                assert r_get.status_code == 200

                for method in ("POST", "PATCH", "DELETE"):
                    r_ro = await client.request(
                        method,
                        "/api/v1/_test/unscoped-op",
                        headers={"Authorization": f"Bearer {ro_token}"},
                    )
                    assert (r_ro.status_code, r_ro.json()["code"]) == (403, "forbidden"), method

                    r_rw = await client.request(
                        method,
                        "/api/v1/_test/unscoped-op",
                        headers={"Authorization": f"Bearer {rw_token}"},
                    )
                    assert r_rw.status_code == 200, method
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_locked_db_skips_touch_and_denied_audit_without_turning_200_or_403_into_503(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under a SQLite write lock, touch/audit failures never turn 200 or 403 into 503 (L-5)."""
        import silvasonic.api.auth.deps as deps_mod

        monkeypatch.setattr(deps_mod, "OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS", 1)

        db_path = tmp_path / "locked_touch_audit.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            viewer = await _add_user(writers, username="locked-viewer", role="viewer")
            stale_at = datetime.now(UTC) - (LAST_USED_TOUCH_INTERVAL * 4)
            async with write(writers) as db:
                session_row, raw_session = create_session(db, viewer, now=stale_at)
                session_row.last_used_at = stale_at
                token_row, raw_token = create_personal_token(
                    db, viewer, name="locked-tok", role="viewer", now=stale_at
                )
                token_row.last_used_at = stale_at

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app)

            locker = sqlite3.connect(db_path, isolation_level=None)
            locker.execute("BEGIN IMMEDIATE")
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://station.local"
                ) as client:
                    r_sess = await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                    )
                    r_tok = await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Authorization": f"Bearer {raw_token}"},
                    )
                    r_403 = await client.post(
                        "/api/v1/_test/operator",
                        headers={"Authorization": f"Bearer {raw_token}"},
                    )
            finally:
                locker.execute("ROLLBACK")
                locker.close()

            assert r_sess.status_code == 200
            assert r_tok.status_code == 200
            assert (r_403.status_code, r_403.json()["code"]) == (403, "forbidden")
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_read_session_is_closed_before_opportunistic_touch_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Read pool connection is released before opportunistic last_used_at writes (L-5)."""
        import silvasonic.api.auth.deps as deps_mod

        db_path = tmp_path / "read_before_touch.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            user = await _add_user(writers, username="order-u", role="viewer")
            stale_at = datetime.now(UTC) - (LAST_USED_TOUCH_INTERVAL * 4)
            async with write(writers) as db:
                session_row, raw_session = create_session(db, user, now=stale_at)
                session_row.last_used_at = stale_at
                token_row, raw_token = create_personal_token(
                    db, user, name="order-tok", role="viewer", now=stale_at
                )
                token_row.last_used_at = stale_at

            checkedout_during_touch: list[tuple[str, int]] = []
            orig_touch_session = deps_mod.touch_session_last_used
            orig_touch_token = deps_mod.touch_token_last_used
            assert isinstance(reader.pool, QueuePool)
            reader_pool = reader.pool

            async def spy_session(
                db: AsyncSession, session_id: Any, *, now: datetime | None = None
            ) -> bool:
                checkedout_during_touch.append(("session", reader_pool.checkedout()))
                return await orig_touch_session(db, session_id, now=now)

            async def spy_token(
                db: AsyncSession, token_id: Any, *, now: datetime | None = None
            ) -> bool:
                checkedout_during_touch.append(("token", reader_pool.checkedout()))
                return await orig_touch_token(db, token_id, now=now)

            monkeypatch.setattr(deps_mod, "touch_session_last_used", spy_session)
            monkeypatch.setattr(deps_mod, "touch_token_last_used", spy_token)

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                assert (
                    await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        "/api/v1/_test/viewer",
                        headers={"Authorization": f"Bearer {raw_token}"},
                    )
                ).status_code == 200

            assert checkedout_during_touch == [("session", 0), ("token", 0)]
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_denied_audit_records_client_ip_and_request_id(self, tmp_path: Path) -> None:
        """403 denied audit row records trusted-proxy client_ip and request_id (L-5)."""
        db_path = tmp_path / "denied_ip.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            viewer = await _add_user(writers, username="ip-viewer", role="viewer")
            async with write(writers) as db:
                _, raw_token = create_personal_token(db, viewer, name="ip-tok", role="viewer")

            app_trusted = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_TRUSTED_PROXIES="127.0.0.1"),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app_trusted)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_trusted), base_url="http://station.local"
            ) as client:
                r1 = await client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Authorization": f"Bearer {raw_token}",
                        "X-Forwarded-For": "203.0.113.42",
                        "X-Request-Id": "req-trusted-403",
                    },
                )
            assert r1.status_code == 403

            app_direct = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_TRUSTED_PROXIES=""),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app_direct)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_direct), base_url="http://station.local"
            ) as client:
                r2 = await client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Authorization": f"Bearer {raw_token}",
                        "X-Forwarded-For": "198.51.100.99",
                        "X-Request-Id": "req-direct-403",
                    },
                )
            assert r2.status_code == 403

            async with writers() as db:
                rows = (
                    (
                        await db.execute(
                            select(AuditLog)
                            .where(AuditLog.action == AUDIT_ACTION_DENIED)
                            .order_by(AuditLog.occurred_at)
                        )
                    )
                    .scalars()
                    .all()
                )
            by_req = {row.request_id: row for row in rows}
            assert by_req["req-trusted-403"].client_ip == "203.0.113.42"
            assert by_req["req-direct-403"].client_ip == "127.0.0.1"
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_oversized_bearer_and_session_cookie_rejected_with_zero_db_queries(
        self, tmp_path: Path
    ) -> None:
        """Credentials over 512 chars fail 401 before touching SQLite (L-5)."""
        db_path = tmp_path / "oversized_cred.db"
        reader, writer, _ = await _init_db(db_path)
        query_count = 0

        def count_queries(*_args: Any, **_kwargs: Any) -> None:
            nonlocal query_count
            query_count += 1

        event.listen(reader.sync_engine, "before_cursor_execute", count_queries)
        try:
            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                r_bearer = await client.get(
                    "/api/v1/_test/viewer",
                    # Valid sst_ prefix so verify_api_token would query SQLite without length guard.
                    headers={"Authorization": f"Bearer sst_{'a' * 600}"},
                )
                r_cookie = await client.get(
                    "/api/v1/_test/viewer",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={'b' * 600}"},
                )

            assert (r_bearer.status_code, r_bearer.json()["code"]) == (401, "unauthenticated")
            assert (r_cookie.status_code, r_cookie.json()["code"]) == (401, "unauthenticated")
            assert query_count == 0
        finally:
            event.remove(reader.sync_engine, "before_cursor_execute", count_queries)
            await reader.dispose()
            await writer.dispose()

    async def test_denied_audit_target_id_is_bounded_for_long_request_paths(
        self, tmp_path: Path
    ) -> None:
        """Refusal audit target_id is capped so a long path cannot bloat SQLite (L-1)."""
        db_path = tmp_path / "bounded_target.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            viewer = await _add_user(writers, username="long-viewer", role="viewer")
            async with write(writers) as db:
                _, raw_token = create_personal_token(db, viewer, name="long-tok", role="viewer")

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )

            @app.post("/api/v1/_test/long/{tail:path}")
            async def long_path_route(
                tail: str,
                principal: Principal = Depends(require_role("operator")),
            ) -> dict[str, str]:
                return {"role": principal.role, "tail": tail}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                resp = await client.post(
                    f"/api/v1/_test/long/{'x' * 4096}",
                    headers={"Authorization": f"Bearer {raw_token}"},
                )

            assert (resp.status_code, resp.json()["code"]) == (403, "forbidden")
            async with writers() as db:
                rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(rows) == 1
            assert rows[0].target_id is not None
            assert len(rows[0].target_id) <= 256
            assert rows[0].target_id.startswith("POST /api/v1/_test/long/")
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_denied_audit_records_target_and_changes_for_role_scope_and_session_required(
        self, tmp_path: Path
    ) -> None:
        """403 refusals record target_type, target_id, and reason details for all paths (D4/D5)."""
        db_path = tmp_path / "denied_details.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            viewer = await _add_user(writers, username="det-viewer", role="viewer")
            admin = await _add_user(writers, username="det-admin", role="admin")
            async with write(writers) as db:
                _, viewer_token = create_personal_token(db, viewer, name="v-tok", role="viewer")
                _, ro_admin_token = create_personal_token(
                    db, admin, name="ro-adm", role="admin", scopes=["read"]
                )
                _, full_admin_token = create_personal_token(
                    db, admin, name="full-adm", role="admin", scopes=None
                )

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            _mount_test_routes(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                r_role = await client.post(
                    "/api/v1/_test/operator",
                    headers={
                        "Authorization": f"Bearer {viewer_token}",
                        "X-Request-Id": "req-role-403",
                    },
                )
                r_scope = await client.post(
                    "/api/v1/_test/scoped",
                    headers={
                        "Authorization": f"Bearer {ro_admin_token}",
                        "X-Request-Id": "req-scope-403",
                    },
                )
                r_session = await client.post(
                    "/api/v1/_test/admin-session",
                    headers={
                        "Authorization": f"Bearer {full_admin_token}",
                        "X-Request-Id": "req-sess-403",
                    },
                )

            assert (r_role.status_code, r_role.json()["code"]) == (403, "forbidden")
            assert (r_scope.status_code, r_scope.json()["code"]) == (403, "forbidden")
            assert (r_session.status_code, r_session.json()["code"]) == (403, "session_required")

            async with writers() as db:
                rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                        )
                    )
                    .scalars()
                    .all()
                )
            by_req = {row.request_id: row for row in rows}
            assert set(by_req) == {"req-role-403", "req-scope-403", "req-sess-403"}

            role_row = by_req["req-role-403"]
            assert role_row.target_type == "endpoint"
            assert role_row.target_id == "POST /api/v1/_test/operator"
            assert role_row.changes == {
                "required_role": "operator",
                "actual_role": "viewer",
                "reason": "forbidden",
            }

            scope_row = by_req["req-scope-403"]
            assert scope_row.target_type == "endpoint"
            assert scope_row.target_id == "POST /api/v1/_test/scoped"
            assert scope_row.changes == {
                "required_role": "operator",
                "actual_role": "admin",
                "reason": "forbidden",
                "required_scope": "env.write",
            }

            sess_row = by_req["req-sess-403"]
            assert sess_row.target_type == "endpoint"
            assert sess_row.target_id == "POST /api/v1/_test/admin-session"
            assert sess_row.changes == {
                "required_role": "admin",
                "actual_role": "admin",
                "reason": "session_required",
                "session_required": True,
            }
        finally:
            await reader.dispose()
            await writer.dispose()


@pytest.mark.integration
class TestResilientLifespan:
    """Schema-3/foreign DB survival, locked startup lazy retry, and offline-safe retention (R3)."""

    async def test_lifespan_survives_schema_3_and_foreign_databases(self, tmp_path: Path) -> None:
        """Lifespan starts cleanly and /healthy returns 200 on schema-3/foreign DBs (R3)."""
        # 1. Schema-3 database (migrations 1..3 applied).
        schema3_path = tmp_path / "schema3.db"
        con = sqlite3.connect(schema3_path, isolation_level=None)
        try:
            migrate(con, available=migrations()[:3])
        finally:
            con.close()

        token_path = tmp_path / "runtime" / "fleet-agent.token"
        reader = create_station_engine(schema3_path, read_only=True)
        writer = create_station_engine(schema3_path)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.01,),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://station.local"
                    ) as client:
                        resp = await client.get("/healthy")
                    assert resp.status_code == 200
                    assert not token_path.exists()
                    assert app.state.fleet_token_retry_task is not None

                    # Migrate to schema 5 while API runs -> retry issues token automatically!
                    con = sqlite3.connect(schema3_path, isolation_level=None)
                    try:
                        migrate(con)
                    finally:
                        con.close()

                    await asyncio.wait_for(app.state.fleet_token_retry_task, timeout=5.0)
                    assert token_path.is_file()
        finally:
            await reader.dispose()
            await writer.dispose()

        # 2. Foreign database (user_version=1, application_id=0 -> ForeignDatabaseError).
        foreign_path = tmp_path / "foreign.db"
        con = sqlite3.connect(foreign_path)
        try:
            con.execute("PRAGMA user_version = 1")
            con.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
            con.commit()
        finally:
            con.close()

        foreign_token = tmp_path / "runtime" / "foreign-fleet.token"
        f_reader = create_station_engine(foreign_path, read_only=True)
        f_writer = create_station_engine(foreign_path)
        try:
            app2 = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=foreign_token,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=f_reader,
                auth_writer=f_writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.05,),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app2.router.lifespan_context(app2):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app2), base_url="http://station.local"
                    ) as client:
                        resp = await client.get("/healthy")
                    assert resp.status_code == 200
                    assert not foreign_token.exists()
                    assert app2.state.fleet_token_retry_task is not None
        finally:
            await f_reader.dispose()
            await f_writer.dispose()

    async def test_locked_db_startup_defers_and_lazy_retry_writes_fleet_token(
        self, tmp_path: Path
    ) -> None:
        """Locked DB startup does not abort; releasing lock lets retry write token (Mutation #2)."""
        db_path = tmp_path / "locked.db"
        reader, writer, writers = await _init_db(db_path, busy_timeout_ms=50)
        token_path = tmp_path / "runtime" / "fleet-agent.token"

        # Acquire a real SQLite write lock before lifespan starts.
        locker = sqlite3.connect(db_path, isolation_level=None)
        try:
            locker.execute("BEGIN IMMEDIATE")
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.01,),
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://station.local"
                    ) as client:
                        resp = await client.get("/healthy")
                    assert resp.status_code == 200
                    assert not token_path.exists()
                    retry_task = app.state.fleet_token_retry_task
                    assert retry_task is not None and not retry_task.done()

                    # Release lock; retry writes the token without restarting the API.
                    locker.execute("COMMIT")
                    await asyncio.wait_for(retry_task, timeout=5.0)
                    assert token_path.is_file()
                    assert token_path.stat().st_mode & 0o777 == 0o600
                    raw_token = token_path.read_text(encoding="utf-8").strip()

            # Verify token works and neither token nor prefix appeared in any log (Addendum #8).
            async with writers() as db:
                principal = await verify_api_token(db, raw_token)
                assert principal.owner_type == "station"
                assert principal.role == "viewer"
                assert principal.scopes == ("read",)

            prefix = raw_token[:8]
            for entry in captured_logs:
                serialized = repr(entry)
                assert raw_token not in serialized
                assert prefix not in serialized
        finally:
            with sqlite3.connect(db_path):
                pass
            locker.close()
            await reader.dispose()
            await writer.dispose()

    async def test_healthy_startup_issues_fleet_token_immediately_without_logging_secret(
        self, tmp_path: Path
    ) -> None:
        """With API_FLEET_TOKEN_PATH set on a healthy DB, token writes at startup with no retry."""
        db_path = tmp_path / "healthy-fleet.db"
        reader, writer, writers = await _init_db(db_path)
        token_path = tmp_path / "runtime" / "fleet-agent.token"
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    assert app.state.fleet_token_retry_task is None
                    assert token_path.is_file()
                    assert token_path.stat().st_mode & 0o777 == 0o600
                    raw_token = token_path.read_text(encoding="utf-8").strip()

            async with writers() as db:
                principal = await verify_api_token(db, raw_token)
                assert principal.owner_type == "station"
                assert principal.role == "viewer"
                assert principal.scopes == ("read",)

            prefix = raw_token[:8]
            for entry in captured_logs:
                serialized = repr(entry)
                assert raw_token not in serialized
                assert prefix not in serialized
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_unset_fleet_token_path_issues_nothing_and_starts_no_retry(
        self, tmp_path: Path
    ) -> None:
        """Without API_FLEET_TOKEN_PATH, no fleet token row, file, or retry task is created."""
        db_path = tmp_path / "no-fleet.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=None,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    assert app.state.fleet_token_retry_task is None
            async with writers() as db:
                tokens = (await db.execute(select(ApiToken))).scalars().all()
            assert tokens == []
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_fleet_token_retry_logs_first_on_change_and_hourly(self, tmp_path: Path) -> None:
        """Failing retries log on first failure, error change, and hourly (Addendum #8)."""
        db_path = tmp_path / "log-throttle.db"
        reader, writer, _ = await _init_db(db_path)
        token_path = tmp_path / "fleet.token"
        clock = _FakeClock(start=100.0)
        attempt = 0

        async def flaky_issue(_writers: Any, _path: Path) -> str:
            nonlocal attempt
            attempt += 1
            if attempt in (1, 2, 3):
                raise OSError("disk full")
            if attempt == 4:
                raise OSError("permission denied")
            if attempt == 5:
                clock.advance(1800.0)  # 30 min: same error, must NOT log
                raise OSError("permission denied")
            if attempt == 6:
                clock.advance(1800.0)  # +30 min = 60 min: same error, MUST log again
                raise OSError("permission denied")
            return "sst_done"

        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.0,),
                monotonic=clock,
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                patch("silvasonic.api.app.issue_fleet_agent_token", side_effect=flaky_issue),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    retry_task = app.state.fleet_token_retry_task
                    assert retry_task is not None
                    await asyncio.wait_for(retry_task, timeout=5.0)

            failure_logs = [
                entry
                for entry in captured_logs
                if entry.get("event")
                in {"api.fleet_agent_token_deferred", "api.fleet_agent_token_retry_failed"}
            ]
            # Logged on attempt 1 (first), attempt 4 (changed error), and attempt 6 (+1h).
            assert len(failure_logs) == 3
            assert [e["error"] for e in failure_logs] == [
                "disk full",
                "permission denied",
                "permission denied",
            ]
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_fleet_token_retry_throttles_real_unwritable_dir_errors(
        self, tmp_path: Path
    ) -> None:
        """Real mkstemp PermissionError retries log once per hour despite temp names (M-1)."""
        if os.geteuid() == 0:
            pytest.skip("chmod 0500 does not block root writes")

        db_path = tmp_path / "unwritable-dir.db"
        reader, writer, _ = await _init_db(db_path)
        locked_dir = tmp_path / "readonly-runtime"
        locked_dir.mkdir(mode=0o700)
        token_path = locked_dir / "fleet-agent.token"
        clock = _FakeClock(start=500.0)
        attempts = 0
        reached_ten = asyncio.Event()
        reached_fifteen = asyncio.Event()

        async def real_issue_spy(writers_arg: Any, path_arg: Path) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 10:
                reached_ten.set()
            if attempts == 15:
                reached_fifteen.set()
            return await issue_fleet_agent_token(writers_arg, path_arg)

        locked_dir.chmod(0o500)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.0,),
                monotonic=clock,
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                patch("silvasonic.api.app.issue_fleet_agent_token", side_effect=real_issue_spy),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    await asyncio.wait_for(reached_ten.wait(), timeout=5.0)
                    failure_logs_before_hour = [
                        e
                        for e in captured_logs
                        if e.get("event")
                        in {"api.fleet_agent_token_deferred", "api.fleet_agent_token_retry_failed"}
                    ]
                    assert len(failure_logs_before_hour) == 1

                    # Advance 1 hour: exactly one more failure warning is allowed.
                    clock.advance(3600.0)
                    await asyncio.wait_for(reached_fifteen.wait(), timeout=5.0)
                    failure_logs_after_hour = [
                        e
                        for e in captured_logs
                        if e.get("event")
                        in {"api.fleet_agent_token_deferred", "api.fleet_agent_token_retry_failed"}
                    ]
                    assert len(failure_logs_after_hour) == 2
        finally:
            locked_dir.chmod(0o700)
            await reader.dispose()
            await writer.dispose()

    async def test_fleet_token_driver_io_error_never_logs_prefix_or_hash_and_throttles(
        self, tmp_path: Path
    ) -> None:
        """Driver OperationalError on INSERT api_tokens logs no prefix/hash and throttles (M-2)."""
        db_path = tmp_path / "io-error.db"
        reader, writer, writers = await _init_db(db_path)
        token_path = tmp_path / "runtime" / "fleet-agent.token"
        clock = _FakeClock(start=1000.0)
        insert_failures_left = 6

        def inject_io_error(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _ctx: Any,
            _execmany: bool,
        ) -> None:
            nonlocal insert_failures_left
            if "INSERT INTO api_tokens" in statement and insert_failures_left > 0:
                insert_failures_left -= 1
                raise sqlite3.OperationalError("disk I/O error")

        event.listen(writer.sync_engine, "before_cursor_execute", inject_io_error)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.0,),
                monotonic=clock,
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    retry_task = app.state.fleet_token_retry_task
                    assert retry_task is not None
                    await asyncio.wait_for(retry_task, timeout=5.0)

            assert token_path.is_file()
            raw_token = token_path.read_text(encoding="utf-8").strip()
            async with writers() as db:
                principal = await verify_api_token(db, raw_token)
                assert principal.owner_type == "station"

            failure_logs = [
                e
                for e in captured_logs
                if e.get("event")
                in {"api.fleet_agent_token_deferred", "api.fleet_agent_token_retry_failed"}
            ]
            # 6 identical driver errors within the same hour -> exactly 1 logged warning.
            assert len(failure_logs) == 1
            for entry in captured_logs:
                serialized = repr(entry)
                assert "sst_" not in serialized
                assert "INSERT INTO api_tokens" not in serialized
                assert not re.search(r"[0-9a-f]{64}", serialized)
        finally:
            event.remove(writer.sync_engine, "before_cursor_execute", inject_io_error)
            await reader.dispose()
            await writer.dispose()

    async def test_corrupt_database_does_not_abort_startup(self, tmp_path: Path) -> None:
        """A damaged database file never aborts startup even with API_FLEET_TOKEN_PATH set (M-3)."""
        corrupt_path = tmp_path / "corrupt.db"
        corrupt_path.write_bytes(b"not a valid sqlite database file\x00" * 64)
        token_path = tmp_path / "runtime" / "fleet-agent.token"

        reader = create_station_engine(corrupt_path, read_only=True)
        writer = create_station_engine(corrupt_path)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(0.01,),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://station.local"
                    ) as client:
                        resp = await client.get("/healthy")
                    assert resp.status_code == 200
                    assert not token_path.exists()
                    retry_task = app.state.fleet_token_retry_task
                    assert retry_task is not None and not retry_task.done()

                    # Replace the damaged file with a fresh valid schema-5 database: retry recovers.
                    replacement_path = tmp_path / "replacement.db"
                    rep_con = sqlite3.connect(replacement_path, isolation_level=None)
                    try:
                        migrate(rep_con)
                    finally:
                        rep_con.close()
                    os.replace(replacement_path, corrupt_path)

                    await asyncio.wait_for(retry_task, timeout=5.0)
                    assert token_path.is_file()
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_retention_loop_survives_database_error_and_unexpected_exception(
        self, tmp_path: Path
    ) -> None:
        """Retention loop outlives DatabaseError on corrupt DB and unexpected tick errors (M-3)."""
        corrupt_path = tmp_path / "corrupt-ret.db"
        corrupt_path.write_bytes(b"damaged sqlite disk image bytes\x00" * 64)
        c_reader = create_station_engine(corrupt_path, read_only=True)
        c_writer = create_station_engine(corrupt_path)
        try:
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_RETENTION_INTERVAL_S=0.01,
                ),
                engine=c_reader,
                auth_writer=c_writer,
                status_source=StaticStatus(beats=[]),
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with app.router.lifespan_context(app):
                    await asyncio.wait_for(app.state.retention_cycle_event.wait(), timeout=5.0)
                    # Wait for a second cycle too so we know the loop kept running.
                    app.state.retention_cycle_event.clear()
                    await asyncio.wait_for(app.state.retention_cycle_event.wait(), timeout=5.0)
                    assert app.state.retention_task is not None
                    assert not app.state.retention_task.done()
            assert any(e.get("event") == "api.auth_retention_failed" for e in captured_logs)
        finally:
            await c_reader.dispose()
            await c_writer.dispose()

        # Also prove recovery after an unexpected RuntimeError on tick 1 -> tick 2 prunes cleanly.
        db_path = tmp_path / "glitch-ret.db"
        reader, writer, writers = await _init_db(db_path)
        now = datetime.now(UTC)
        try:
            user = await _add_user(writers, username="glitch-admin", role="admin")
            async with write(writers) as db:
                db.add(
                    AuthSession(
                        token_hash=hash_token(secrets.token_hex(16)),
                        user_id=user.id,
                        created_at=now - timedelta(days=60),
                        last_used_at=now - timedelta(days=60),
                        expires_at=now - timedelta(days=30),
                    )
                )

            calls = 0

            async def flaky_prune(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("unexpected pool error")
                return await prune_auth_tables(*args, **kwargs)

            app2 = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_RETENTION_INTERVAL_S=0.01),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                clock_synchronized=lambda: True,
            )
            with (
                patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()),
                patch("silvasonic.api.app.prune_auth_tables", side_effect=flaky_prune),
            ):
                async with app2.router.lifespan_context(app2):
                    await asyncio.wait_for(app2.state.retention_cycle_event.wait(), timeout=5.0)
                    assert app2.state.retention_task is not None
                    assert not app2.state.retention_task.done()
                    app2.state.retention_cycle_event.clear()
                    await asyncio.wait_for(app2.state.retention_cycle_event.wait(), timeout=5.0)

            async with writers() as db:
                remaining = (await db.execute(select(AuthSession))).scalars().all()
            assert remaining == []
            assert calls >= 2
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_offline_retention_enforces_row_caps_and_skips_age_expiry(
        self, tmp_path: Path
    ) -> None:
        """Offline retention prunes row caps while skipping age expiry (R3, Mutation #5)."""
        db_path = tmp_path / "offline-retention.db"
        reader, writer, writers = await _init_db(db_path)
        now = datetime.now(UTC)
        try:
            user = await _add_user(writers, username="offline-admin", role="admin")
            async with write(writers) as db:
                db.add(
                    AuthSession(
                        token_hash=hash_token(secrets.token_hex(16)),
                        user_id=user.id,
                        created_at=now - timedelta(days=60),
                        last_used_at=now - timedelta(days=60),
                        expires_at=now - timedelta(days=30),
                    )
                )

            # Seed THROTTLE_MAX_ROWS + 5 throttle rows, AUDIT_LOG_REFUSAL_MAX_ROWS + 5 refusal rows,
            # and 1 old (>365d) operational audit row.
            recent_us = to_epoch_us(now - timedelta(minutes=20))
            old_us = to_epoch_us(now - timedelta(days=400))
            con = sqlite3.connect(db_path)
            try:
                con.executemany(
                    "INSERT INTO auth_throttle (key_hash, scope, updated_at) "
                    "VALUES (?, 'account', ?)",
                    ((f"{i:064x}", recent_us + i) for i in range(THROTTLE_MAX_ROWS + 5)),
                )
                con.execute(
                    "INSERT INTO audit_log "
                    "(id, occurred_at, actor_type, actor_name, action, outcome) "
                    "VALUES (?, ?, 'user', 'owner', 'user.created', 'success')",
                    (f"{0:032x}", old_us),
                )
                con.executemany(
                    "INSERT INTO audit_log (id, occurred_at, actor_type, action, outcome) "
                    "VALUES (?, ?, 'system', 'denied', 'denied')",
                    (
                        (f"{i + 1:032x}", recent_us + i)
                        for i in range(AUDIT_LOG_REFUSAL_MAX_ROWS + 5)
                    ),
                )
                con.commit()
            finally:
                con.close()

            clock_synced = False
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_RETENTION_INTERVAL_S=0.01,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                clock_synchronized=lambda: clock_synced,
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    await asyncio.wait_for(app.state.retention_cycle_event.wait(), timeout=5.0)

            # Offline check: row caps enforced, age cutoffs skipped!
            con = sqlite3.connect(db_path)
            try:
                assert (
                    con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0]
                    == THROTTLE_MAX_ROWS
                )
                assert (
                    con.execute(
                        "SELECT COUNT(*) FROM audit_log WHERE action = 'denied'"
                    ).fetchone()[0]
                    == AUDIT_LOG_REFUSAL_MAX_ROWS
                )
                assert (
                    con.execute(
                        "SELECT COUNT(*) FROM audit_log WHERE action = 'user.created'"
                    ).fetchone()[0]
                    == 1
                )
                assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
            finally:
                con.close()

            # Online check: age cutoffs now prune expired session & >365d audit row.
            clock_synced = True
            app_online = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_RETENTION_INTERVAL_S=0.01,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                clock_synchronized=lambda: clock_synced,
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app_online.router.lifespan_context(app_online):
                    await asyncio.wait_for(
                        app_online.state.retention_cycle_event.wait(), timeout=5.0
                    )

            con = sqlite3.connect(db_path)
            try:
                assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
                assert (
                    con.execute(
                        "SELECT COUNT(*) FROM audit_log WHERE action = 'user.created'"
                    ).fetchone()[0]
                    == 0
                )
            finally:
                con.close()
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_lifespan_warms_dummy_hash_and_cancels_background_tasks_on_shutdown(
        self, tmp_path: Path
    ) -> None:
        """Lifespan pre-warms Argon2 dummy hash on startup and cancels both tasks on exit (L-5)."""
        from silvasonic.api.auth.crypto import _dummy_hash

        db_path = tmp_path / "shutdown_tasks.db"
        reader, writer, _ = await _init_db(db_path)
        locked_dir = tmp_path / "unwritable"
        locked_dir.mkdir(mode=0o500)
        token_path = locked_dir / "fleet-agent.token"
        try:
            _dummy_hash.cache_clear()
            assert _dummy_hash.cache_info().currsize == 0

            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=3600.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
                fleet_token_retry_delays=(3600.0,),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    assert _dummy_hash.cache_info().currsize == 1
                    retention_task = app.state.retention_task
                    retry_task = app.state.fleet_token_retry_task
                    assert retention_task is not None and not retention_task.done()
                    assert retry_task is not None and not retry_task.done()

            assert retention_task.cancelled()
            assert retry_task.cancelled()
            assert app.state.retention_task is None
            assert app.state.fleet_token_retry_task is None
        finally:
            os.chmod(locked_dir, 0o700)
            await reader.dispose()
            await writer.dispose()

    async def test_default_clock_check_wired_into_create_app_prevents_age_pruning_when_unsynced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Omitting clock_synchronized uses adjtimex(2) and skips age pruning unsynced (L-5)."""
        import silvasonic.api.app as app_mod

        monkeypatch.setattr(app_mod, "_adjtimex", lambda: lambda _buf: -1)

        db_path = tmp_path / "default_clock.db"
        reader, writer, writers = await _init_db(db_path)
        now = datetime.now(UTC)
        try:
            user = await _add_user(writers, username="unsynced-admin", role="admin")
            async with write(writers) as db:
                db.add(
                    AuthSession(
                        token_hash=hash_token(secrets.token_hex(16)),
                        user_id=user.id,
                        created_at=now - timedelta(days=60),
                        last_used_at=now - timedelta(days=60),
                        expires_at=now - timedelta(days=30),
                    )
                )

            # Omit clock_synchronized so create_app wires its default clock_is_synchronized.
            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_RETENTION_INTERVAL_S=0.01),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    await asyncio.wait_for(app.state.retention_cycle_event.wait(), timeout=5.0)

            async with writers() as db:
                remaining = (await db.execute(select(AuthSession))).scalars().all()
            assert len(remaining) == 1
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_default_fleet_token_retry_backoff_caps_at_30_seconds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default fleet-token retry schedule backs off exponentially and caps at 30.0 s (L-5)."""
        import silvasonic.api.app as app_mod

        db_path = tmp_path / "default_backoff.db"
        reader, writer, _ = await _init_db(db_path)
        locked_dir = tmp_path / "backoff_locked"
        locked_dir.mkdir(mode=0o500)
        token_path = locked_dir / "fleet-agent.token"

        recorded_delays: list[float] = []
        real_sleep = asyncio.sleep
        hold_retention = asyncio.Event()

        async def fake_sleep(delay: float) -> None:
            if delay >= 9_000.0:
                await hold_retention.wait()
                return
            recorded_delays.append(delay)
            if len(recorded_delays) == 8:
                os.chmod(locked_dir, 0o700)
            await real_sleep(0)

        monkeypatch.setattr(app_mod.asyncio, "sleep", fake_sleep)
        try:
            # Omit fleet_token_retry_delays so create_app uses DEFAULT_FLEET_TOKEN_RETRY_DELAYS.
            app = create_app(
                ApiSettings(
                    API_STORAGE_PATH=tmp_path,
                    API_FLEET_TOKEN_PATH=token_path,
                    API_RETENTION_INTERVAL_S=9_999.0,
                ),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            with patch("silvasonic.api.app.ServiceContext", return_value=_mock_service_context()):
                async with app.router.lifespan_context(app):
                    retry_task = app.state.fleet_token_retry_task
                    assert retry_task is not None
                    await asyncio.wait_for(retry_task, timeout=5.0)

            assert recorded_delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
            assert token_path.exists()
        finally:
            os.chmod(locked_dir, 0o700)
            await reader.dispose()
            await writer.dispose()


@pytest.mark.integration
class TestResolvePrincipalClockInjection:
    """``resolve_principal`` honors ``app.state.utc_clock`` instead of wall-clock time."""

    async def test_session_verified_against_injected_utc_clock(self, tmp_path: Path) -> None:
        db_path = tmp_path / "clock.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            user = await _add_user(writers, username="clock-admin", role="admin")
            fixed_now = datetime(2020, 1, 1, 12, 0, 0, tzinfo=UTC)
            async with write(writers) as db:
                _, raw_session = create_session(db, user, now=fixed_now)

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            app.state.utc_clock = lambda: fixed_now

            @app.get("/api/v1/_test/clock-whoami")
            async def whoami(
                principal: Principal = Depends(require_role("admin")),
            ) -> dict[str, str]:
                assert principal.user is not None
                return {"username": principal.user.username}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://station.local",
            ) as client:
                r = await client.get(
                    "/api/v1/_test/clock-whoami",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                )
            assert r.status_code == 200, r.text
            assert r.json() == {"username": "clock-admin"}
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_denied_audit_row_uses_injected_utc_clock(self, tmp_path: Path) -> None:
        """L5: ``_record_denied_audit`` stamps ``occurred_at`` from ``app.state.utc_clock``."""
        db_path = tmp_path / "clock_denied.db"
        reader, writer, writers = await _init_db(db_path)
        try:
            viewer = await _add_user(writers, username="clock-viewer", role="viewer")
            fixed_now = datetime(2020, 1, 1, 12, 0, 0, tzinfo=UTC)
            async with write(writers) as db:
                _, raw_session = create_session(db, viewer, now=fixed_now)

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            app.state.utc_clock = lambda: fixed_now

            @app.get("/api/v1/_test/clock-admin-only")
            async def admin_only(
                _principal: Principal = Depends(require_role("admin")),
            ) -> dict[str, str]:
                return {"ok": "true"}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://station.local",
            ) as client:
                r = await client.get(
                    "/api/v1/_test/clock-admin-only",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_session}"},
                )
            assert r.status_code == 403, r.text

            async with app.state.sessions() as db:
                rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(rows) == 1
            assert rows[0].occurred_at == fixed_now
        finally:
            await reader.dispose()
            await writer.dispose()
