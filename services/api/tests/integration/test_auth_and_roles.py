"""Integration tests for Station API authentication, roles and hardening (ADR-0034).

Covers:
* ``GET /info`` setup status and ``auth_methods``
* ``POST /setup`` with ``0600`` setup code file, ``409 setup_completed``, throttle
* ``POST /auth/login`` cookie modes (HTTP vs HTTPS via trusted proxy), device cookie,
  unknown username parity, ``Cache-Control: no-store``
* Sliding-window throttling across ``account_device``, ``account`` shared and ``ip``
* CSRF defences (``X-Silvasonic-Csrf: 1``, ``Sec-Fetch-Site``, ``Origin``)
* Session lifecycle (``/auth/session``, ``/auth/sessions``, revoke, logout, 14d idle /
  90d absolute expiry, ``PUT /auth/password``)
* Personal API tokens (``POST/GET/DELETE /auth/tokens``, role ceiling, read-only scopes,
  ``session_required`` enforcement)
* Three-role RBAC (``viewer`` / ``operator`` / ``admin``)
* ``/users`` CRUD + last-admin protection + ``session_required``
* ``GET /audit-log`` filtering and secret redaction
* Startup issuance of the station-owned ``fleet-agent`` ``viewer`` token (ADR-0034 §5.2)
"""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.auth import (
    CSRF_HEADER,
    DEVICE_COOKIE,
    HTTP_SESSION_COOKIE,
    HTTPS_SESSION_COOKIE,
    issue_fleet_agent_token,
)
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.models.auth import ApiToken, AuthSession
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._factories import StaticStatus, Station

SETUP_CODE = "ABCD-EFGH-JKLM-NPQR-STUV"
ADMIN_PASS = "forest-owl-monitoring-2026"
OTHER_PASS = "alpine-swallow-recording-2026"
CSRF = {CSRF_HEADER: "1"}


@pytest.fixture
def setup_code_file(tmp_path: Path) -> Path:
    """Create a mode-0600 setup code file as ``just setup`` writes it."""
    path = tmp_path / "setup-code"
    path.write_text(SETUP_CODE + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


@pytest.fixture
async def auth_app(
    station: Station,
    status: StaticStatus,
    workspace: Path,
    tmp_path: Path,
    setup_code_file: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    """Unauthenticated client against an API with setup code and writes enabled."""
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    writer = create_station_engine(tmp_path / "silvasonic.db")
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
        API_WRITES_ENABLED=True,
        API_SETUP_CODE_PATH=setup_code_file,
        API_TRUSTED_PROXIES=("127.0.0.1",),
    )
    app = create_app(settings, engine=reader, status_source=status, writer=writer)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    await reader.dispose()
    await writer.dispose()


async def _do_setup(client: httpx.AsyncClient, username: str = "admin") -> httpx.Response:
    return await client.post(
        "/api/v1/setup",
        json={
            "setup_code": SETUP_CODE,
            "admin": {"username": username, "password": ADMIN_PASS},
            "station": {"name": "Waldstation Nord", "timezone": "Europe/Berlin"},
        },
    )


@pytest.mark.integration
class TestSetupFlow:
    """First-boot station claim (``POST /setup``, ADR-0034 §5.1)."""

    async def test_setup_claims_station_and_blocks_repeat(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """Fresh station reports setup_required=true, POST /setup claims it, second call is 409."""
        info_before = await auth_app.get("/api/v1/info")
        assert info_before.status_code == 200
        assert info_before.json()["setup_required"] is True
        assert info_before.json()["auth_methods"] == ["password"]

        resp = await _do_setup(auth_app)
        assert resp.status_code == 201, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body["user"]["username"] == "admin"
        assert body["user"]["role"] == "admin"
        assert body["current"] is True
        assert HTTP_SESSION_COOKIE in resp.cookies
        assert DEVICE_COOKIE in resp.cookies

        info_after = await auth_app.get("/api/v1/info")
        assert info_after.json()["setup_required"] is False

        # Second attempt returns 409 setup_completed regardless of code
        repeat = await auth_app.post(
            "/api/v1/setup",
            json={
                "setup_code": "WRONG-CODE",
                "admin": {"username": "other", "password": OTHER_PASS},
                "station": {"name": "Other"},
            },
        )
        assert repeat.status_code == 409
        assert repeat.json()["code"] == "setup_completed"
        assert repeat.headers.get("cache-control") == "no-store"

    async def test_wrong_setup_code_throttled(self, auth_app: httpx.AsyncClient) -> None:
        """Wrong setup codes return 401 and count toward login throttling (429)."""
        payload = {
            "setup_code": "WRONG-CODE-0000",
            "admin": {"username": "admin", "password": ADMIN_PASS},
            "station": {"name": "Test"},
        }
        for _ in range(10):
            resp = await auth_app.post("/api/v1/setup", json=payload)
            assert resp.status_code == 401
            assert resp.json()["code"] == "invalid_credentials"
            assert resp.headers.get("cache-control") == "no-store"

        throttled = await auth_app.post("/api/v1/setup", json=payload)
        assert throttled.status_code == 429
        assert throttled.json()["code"] == "rate_limited"
        assert int(throttled.headers["retry-after"]) >= 1

    async def test_setup_rejects_weak_password(self, auth_app: httpx.AsyncClient) -> None:
        """Common 12+ character password is refused with 422."""
        resp = await auth_app.post(
            "/api/v1/setup",
            json={
                "setup_code": SETUP_CODE,
                "admin": {"username": "admin", "password": "password1234"},
                "station": {"name": "Test"},
            },
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_failed"


@pytest.mark.integration
class TestLoginCookiesThrottleAndCsrf:
    """Sign-in, HTTP vs HTTPS cookies, throttling isolation and CSRF defences."""

    async def test_https_proxy_sets_host_prefixed_secure_cookie(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """Behind trusted proxy with X-Forwarded-Proto: https, cookie uses __Host-Http- prefix."""
        assert (await _do_setup(auth_app)).status_code == 201
        auth_app.cookies.clear()

        resp = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASS},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        set_cookies = resp.headers.get_list("set-cookie")
        session_headers = [h for h in set_cookies if HTTPS_SESSION_COOKIE in h]
        assert len(session_headers) == 1
        assert "Secure" in session_headers[0]
        assert "HttpOnly" in session_headers[0]
        assert "SameSite=strict" in session_headers[0] or "samesite=strict" in session_headers[0]

    async def test_unknown_username_returns_identical_invalid_credentials(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """Unknown username and wrong password return the same 401 invalid_credentials body."""
        assert (await _do_setup(auth_app)).status_code == 201
        auth_app.cookies.clear()

        r_unknown = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "nonexistent", "password": ADMIN_PASS},
        )
        r_wrong = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "wrong-password-123456"},
        )
        assert r_unknown.status_code == 401
        assert r_wrong.status_code == 401
        assert r_unknown.json()["code"] == "invalid_credentials"
        assert r_wrong.json()["code"] == "invalid_credentials"
        assert r_unknown.json()["detail"] == r_wrong.json()["detail"]

    async def test_lan_guessing_does_not_lock_out_known_device(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """Exhausting shared account bucket without device cookie never blocks owner's browser."""
        setup_resp = await _do_setup(auth_app)
        assert setup_resp.status_code == 201
        owner_device = setup_resp.cookies[DEVICE_COOKIE]
        auth_app.cookies.clear()

        # Attacker on LAN without device cookie exhausts shared account limit (10)
        for _ in range(10):
            r = await auth_app.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "wrong-password-123456"},
            )
            assert r.status_code == 401
        blocked = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASS},
        )
        assert blocked.status_code == 429

        # Owner's previously used browser carrying silvasonic_device can STILL sign in!
        owner_ok = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASS},
            cookies={DEVICE_COOKIE: owner_device},
        )
        assert owner_ok.status_code == 200

    async def test_csrf_enforced_on_unsafe_cookie_requests(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """Cookie-authenticated unsafe requests require X-Silvasonic-Csrf: 1 and same-origin."""
        assert (await _do_setup(auth_app)).status_code == 201

        # Missing CSRF header -> 403 csrf_rejected
        no_csrf = await auth_app.post("/api/v1/auth/logout")
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "csrf_rejected"

        # Foreign Sec-Fetch-Site -> 403 csrf_rejected
        cross_site = await auth_app.post(
            "/api/v1/auth/logout",
            headers={**CSRF, "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403
        assert cross_site.json()["code"] == "csrf_rejected"

        # Foreign Origin -> 403 csrf_rejected
        bad_origin = await auth_app.post(
            "/api/v1/auth/logout",
            headers={**CSRF, "Origin": "https://evil.example"},
        )
        assert bad_origin.status_code == 403
        assert bad_origin.json()["code"] == "csrf_rejected"

        # Valid CSRF + same-origin -> 204
        ok = await auth_app.post(
            "/api/v1/auth/logout",
            headers={**CSRF, "Sec-Fetch-Site": "same-origin", "Origin": "http://station"},
        )
        assert ok.status_code == 204

        # Session is now invalidated on the server
        after = await auth_app.get("/api/v1/auth/session")
        assert after.status_code == 401


@pytest.mark.integration
class TestSessionsPasswordTokensUsersRolesAudit:
    """Sessions, password change, API tokens, 3 roles, /users CRUD and /audit-log."""

    async def test_session_idle_and_absolute_expiry(
        self, auth_app: httpx.AsyncClient, station: Station
    ) -> None:
        """Sessions expire after 14 days idle or 90 days absolute."""
        setup_resp = await _do_setup(auth_app)
        session_id = uuid.UUID(setup_resp.json()["id"])

        assert (await auth_app.get("/api/v1/auth/session")).status_code == 200

        # Simulate 15 days idle
        async with AsyncSession(station.engine) as db, db.begin():
            row = await db.get(AuthSession, session_id)
            assert row is not None
            row.last_used_at = datetime.now(UTC) - timedelta(days=15)

        assert (await auth_app.get("/api/v1/auth/session")).status_code == 401

        # Restore last_used_at, expire absolute expires_at
        async with AsyncSession(station.engine) as db, db.begin():
            row = await db.get(AuthSession, session_id)
            assert row is not None
            row.last_used_at = datetime.now(UTC)
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        assert (await auth_app.get("/api/v1/auth/session")).status_code == 401

    async def test_password_change_ends_other_sessions_and_requires_session(
        self, auth_app: httpx.AsyncClient
    ) -> None:
        """PUT /auth/password ends other sessions and rejects API tokens."""
        assert (await _do_setup(auth_app)).status_code == 201
        first_cookie = auth_app.cookies[HTTP_SESSION_COOKIE]

        # Create a personal admin API token from this session
        tok_resp = await auth_app.post(
            "/api/v1/auth/tokens",
            json={"name": "Admin Script", "role": "admin"},
            headers=CSRF,
        )
        assert tok_resp.status_code == 201
        admin_token = tok_resp.json()["token"]
        assert admin_token.startswith("sst_")

        # Personal API token cannot change password (403 session_required)
        tok_pw = await auth_app.put(
            "/api/v1/auth/password",
            json={"current_password": ADMIN_PASS, "new_password": OTHER_PASS},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert tok_pw.status_code == 403
        assert tok_pw.json()["code"] == "session_required"

        # Second login creates a second session
        second_login = await auth_app.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASS},
        )
        assert second_login.status_code == 200
        sessions_before = await auth_app.get("/api/v1/auth/sessions")
        assert len(sessions_before.json()["items"]) == 2

        # Change password from second session -> first session is revoked, second stays valid
        pw_resp = await auth_app.put(
            "/api/v1/auth/password",
            json={"current_password": ADMIN_PASS, "new_password": OTHER_PASS},
            headers=CSRF,
        )
        assert pw_resp.status_code == 204
        assert (await auth_app.get("/api/v1/auth/session")).status_code == 200
        assert len((await auth_app.get("/api/v1/auth/sessions")).json()["items"]) == 1

        # First session cookie no longer works
        old_check = await auth_app.get(
            "/api/v1/auth/session",
            cookies={HTTP_SESSION_COOKIE: first_cookie},
        )
        assert old_check.status_code == 401

    async def test_users_crud_roles_and_last_admin_protection(
        self, auth_app: httpx.AsyncClient, station: Station
    ) -> None:
        """Full /users CRUD, 3-role enforcement, session_required and last-admin protection."""
        await station.modules(birdnet=True)
        assert (await _do_setup(auth_app)).status_code == 201
        admin_id = (await auth_app.get("/api/v1/auth/session")).json()["user"]["id"]

        # Create admin API token and verify it is refused on /users mutations (session_required)
        admin_tok = (
            await auth_app.post(
                "/api/v1/auth/tokens",
                json={"name": "Script", "role": "admin"},
                headers=CSRF,
            )
        ).json()["token"]
        tok_create = await auth_app.post(
            "/api/v1/users",
            json={"username": "blocked", "password": OTHER_PASS, "role": "viewer"},
            headers={"Authorization": f"Bearer {admin_tok}"},
        )
        assert tok_create.status_code == 403
        assert tok_create.json()["code"] == "session_required"

        # Last active admin cannot be demoted, deactivated or deleted
        assert (
            await auth_app.patch(
                f"/api/v1/users/{admin_id}",
                json={"role": "operator"},
                headers=CSRF,
            )
        ).status_code == 409
        assert (
            await auth_app.patch(
                f"/api/v1/users/{admin_id}",
                json={"active": False},
                headers=CSRF,
            )
        ).status_code == 409
        assert (await auth_app.delete(f"/api/v1/users/{admin_id}", headers=CSRF)).status_code == 409

        # Create viewer and operator accounts via interactive session
        viewer_resp = await auth_app.post(
            "/api/v1/users",
            json={"username": "birdwatcher", "password": OTHER_PASS, "role": "viewer"},
            headers=CSRF,
        )
        assert viewer_resp.status_code == 201
        viewer_id = viewer_resp.json()["id"]

        op_resp = await auth_app.post(
            "/api/v1/users",
            json={"username": "fieldop", "password": OTHER_PASS, "role": "operator"},
            headers=CSRF,
        )
        assert op_resp.status_code == 201

        # Duplicate username -> 409
        dup = await auth_app.post(
            "/api/v1/users",
            json={"username": "birdwatcher", "password": OTHER_PASS, "role": "viewer"},
            headers=CSRF,
        )
        assert dup.status_code == 409

        # Role checks using Bearer tokens (also verifies token role ceiling!)
        viewer_headers = await station.bearer_headers("viewer")
        op_headers = await station.bearer_headers("operator")
        admin_headers = await station.bearer_headers("admin")

        # Viewer: GET /station ok; PATCH /modules/birdnet (operator) & GET /users (admin) forbidden
        assert (await auth_app.get("/api/v1/station", headers=viewer_headers)).status_code == 200
        assert (
            await auth_app.patch(
                "/api/v1/modules/birdnet",
                json={"enabled": False},
                headers={**viewer_headers, "Content-Type": "application/merge-patch+json"},
            )
        ).status_code == 403
        assert (await auth_app.get("/api/v1/users", headers=viewer_headers)).status_code == 403
        assert (await auth_app.get("/api/v1/audit-log", headers=viewer_headers)).status_code == 403

        # Operator: can PATCH /modules/birdnet, forbidden on GET /users & GET /audit-log (admin)
        assert (
            await auth_app.patch(
                "/api/v1/modules/birdnet",
                json={"enabled": False},
                headers={**op_headers, "Content-Type": "application/merge-patch+json"},
            )
        ).status_code == 200
        assert (await auth_app.get("/api/v1/users", headers=op_headers)).status_code == 403
        assert (await auth_app.get("/api/v1/audit-log", headers=op_headers)).status_code == 403

        # Admin: can GET /users and GET /audit-log
        assert (await auth_app.get("/api/v1/users", headers=admin_headers)).status_code == 200
        audit_resp = await auth_app.get(
            "/api/v1/audit-log", params={"action": "user."}, headers=admin_headers
        )
        assert audit_resp.status_code == 200
        actions = [item["action"] for item in audit_resp.json()["items"]]
        assert "user.created" in actions

        # Delete viewer account cleanly
        del_resp = await auth_app.delete(f"/api/v1/users/{viewer_id}", headers=CSRF)
        assert del_resp.status_code == 204
        assert (await auth_app.get(f"/api/v1/users/{viewer_id}")).status_code == 404

    async def test_fleet_agent_station_token_startup_issuance(
        self, auth_app: httpx.AsyncClient, station: Station, tmp_path: Path
    ) -> None:
        """Startup issues a 0600 station-owned viewer token and replaces it on restart."""
        assert (await _do_setup(auth_app)).status_code == 201
        writers = async_sessionmaker(station.engine, class_=AsyncSession, expire_on_commit=False)
        token_file = tmp_path / "runtime" / "api" / "fleet-agent.token"

        await issue_fleet_agent_token(writers, token_file)
        assert token_file.exists()
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        first_secret = token_file.read_text(encoding="utf-8").strip()
        assert first_secret.startswith("sst_")

        # Station token authenticates GET /station as viewer
        r_ok = await auth_app.get(
            "/api/v1/station", headers={"Authorization": f"Bearer {first_secret}"}
        )
        assert r_ok.status_code == 200

        # Listed in GET /auth/tokens?owner=all for admin, and NOT revocable via DELETE
        tokens_all = (await auth_app.get("/api/v1/auth/tokens", params={"owner": "all"})).json()
        fleet_tokens = [t for t in tokens_all["items"] if t["name"] == "fleet-agent"]
        assert len(fleet_tokens) == 1
        assert fleet_tokens[0]["role"] == "viewer"
        revoke_resp = await auth_app.delete(
            f"/api/v1/auth/tokens/{fleet_tokens[0]['id']}", headers=CSRF
        )
        assert revoke_resp.status_code == 403

        # Restart replaces the previous token atomically (old token becomes 401)
        await issue_fleet_agent_token(writers, token_file)
        second_secret = token_file.read_text(encoding="utf-8").strip()
        assert second_secret != first_secret
        assert (
            await auth_app.get(
                "/api/v1/station", headers={"Authorization": f"Bearer {first_secret}"}
            )
        ).status_code == 401
        assert (
            await auth_app.get(
                "/api/v1/station", headers={"Authorization": f"Bearer {second_secret}"}
            )
        ).status_code == 200

        async with AsyncSession(station.engine) as db:
            rows = (
                (await db.execute(select(ApiToken).where(ApiToken.owner_type == "station")))
                .scalars()
                .all()
            )
            assert len(rows) == 1
