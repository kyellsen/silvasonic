"""Integration tests for ``POST /setup`` and the 9 ``/auth/*`` HTTP routes (ADR-0034).

Exercises every route on a real schema-5 SQLite station database with separate
read-only and writable engines, an injected deterministic clock (no wall-clock
sleeps or bounds), and both plain HTTP and HTTPS transport schemes (direct and
behind a trusted proxy).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import sqlite3
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing
from argon2 import PasswordHasher, Type
from fastapi import FastAPI
from silvasonic.api.app import create_app
from silvasonic.api.auth.audit import (
    AUDIT_ACTION_DENIED,
    audit_refusal_clause,
    is_refusal_audit_action,
)
from silvasonic.api.auth.crypto import hash_password, hash_token, needs_rehash
from silvasonic.api.auth.deps import (
    DENIED_AUDIT_PER_ACTOR_LIMIT,
    OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS,
)
from silvasonic.api.auth.middleware import (
    CSRF_HEADER,
    DEVICE_COOKIE_NAME,
    HTTP_SESSION_COOKIE_NAME,
    HTTPS_SESSION_COOKIE_NAME,
)
from silvasonic.api.auth.policy import Principal
from silvasonic.api.auth.retention import prune_auth_row_caps
from silvasonic.api.auth.sessions import SESSION_IDLE_TTL, create_session
from silvasonic.api.auth.setup import create_setup_code_file, normalize_setup_code
from silvasonic.api.auth.throttle import (
    ACCOUNT_LIMIT,
    IP_LIMIT,
    SETUP_GLOBAL_LIMIT,
    SETUP_IP_LIMIT,
    THROTTLE_WINDOW,
    TRUSTED_DEVICE_MAX_FAILURES,
    TRUSTED_DEVICE_MAX_PER_USER,
    TRUSTED_DEVICE_TTL,
    issue_trusted_device,
)
from silvasonic.api.auth.tokens import create_personal_token, issue_fleet_agent_token
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import (
    ApiToken,
    AuditLog,
    AuthSession,
    AuthThrottle,
    TrustedDevice,
)
from silvasonic.core.database.models.system import SettingsSection, User
from silvasonic.core.database.session import BUSY_TIMEOUT_MS, create_station_engine
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool
from starlette.types import ASGIApp, Receive, Scope, Send

from ._factories import StaticStatus

PREFIX = "/api/v1"


class _FakeClock:
    """Deterministic paired monotonic + UTC clock (Addendum #2)."""

    def __init__(self, *, start_mono: float = 1000.0, start_utc: datetime | None = None) -> None:
        self._mono = start_mono
        self._utc = (start_utc or datetime.now(UTC)).replace(microsecond=0)

    def monotonic(self) -> float:
        return self._mono

    def utc(self) -> datetime:
        return self._utc

    def advance(self, *, seconds: float = 0.0, minutes: float = 0.0) -> None:
        total_s = seconds + minutes * 60.0
        self._mono += total_s
        self._utc += timedelta(seconds=total_s)


class _StripClientApp:
    """ASGI wrapper clearing ``scope['client']`` to simulate Unix-socket / no-IP peers."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = None
        await self._app(scope, receive, send)


@dataclass
class _AuthEnv:
    db_path: Path
    reader: AsyncEngine
    writer: AsyncEngine
    writers: async_sessionmaker[AsyncSession]
    app: FastAPI
    clock: _FakeClock
    setup_code_path: Path | None


def _make_password(tag: str = "pass") -> str:
    """Build a fresh policy-compliant test password at runtime (never hardcoded)."""
    return f"{tag}-{secrets.token_hex(12)}"


def _csrf(origin: str | None = None, **extra: str) -> dict[str, str]:
    headers = {CSRF_HEADER: "1", **extra}
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _parse_set_cookies(response: httpx.Response) -> dict[str, dict[str, str]]:
    """Parse every ``Set-Cookie`` header into ``{name: {value, path, samesite, ...}}``."""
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
async def _auth_env(
    tmp_path: Path,
    *,
    setup_code_path: Path | None = None,
    trusted_proxies: str = "",
    clock: _FakeClock | None = None,
) -> AsyncGenerator[_AuthEnv]:
    """Create a schema-5 SQLite station DB and FastAPI app wired with injected clocks."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"station-{secrets.token_hex(4)}.db"
    writer = create_station_engine(db_path)
    async with writer.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    reader = create_station_engine(db_path, read_only=True)
    writers = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
    active_clock = clock or _FakeClock()
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_SETUP_CODE_PATH=setup_code_path,
        API_TRUSTED_PROXIES=trusted_proxies,
    )
    app = create_app(
        settings,
        engine=reader,
        auth_writer=writer,
        status_source=StaticStatus(beats=[]),
        monotonic=active_clock.monotonic,
    )
    app.state.utc_clock = active_clock.utc
    app.state.monotonic_clock = active_clock.monotonic
    try:
        yield _AuthEnv(
            db_path=db_path,
            reader=reader,
            writer=writer,
            writers=writers,
            app=app,
            clock=active_clock,
            setup_code_path=setup_code_path,
        )
    finally:
        await reader.dispose()
        await writer.dispose()


async def _add_user(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    password: str | None = None,
    role: str = "viewer",
    active: bool = True,
    password_hash: str | None = None,
    now: datetime | None = None,
) -> tuple[User, str]:
    raw_password = password if password is not None else _make_password(username)
    digest = password_hash if password_hash is not None else await hash_password(raw_password)
    ts = now or datetime.now(UTC)
    user = User(
        username=username,
        password_hash=digest,
        role=role,
        active=active,
        created_at=ts,
        updated_at=ts,
    )
    async with write(writers) as db:
        db.add(user)
    return user, raw_password


async def _login_client(
    client: httpx.AsyncClient,
    *,
    username: str,
    password: str,
    headers: dict[str, str] | None = None,
) -> tuple[httpx.Response, str, str]:
    """Sign in via ``POST /auth/login`` and return ``(response, session_cookie, device_cookie)``."""
    req_headers = _csrf(**(headers or {}))
    resp = await client.post(
        f"{PREFIX}/auth/login",
        json={"username": username, "password": password},
        headers=req_headers,
    )
    assert resp.status_code == 200, resp.text
    cookies = _parse_set_cookies(resp)
    session_name = (
        HTTPS_SESSION_COOKIE_NAME
        if HTTPS_SESSION_COOKIE_NAME in cookies
        else HTTP_SESSION_COOKIE_NAME
    )
    return resp, cookies[session_name]["value"], cookies[DEVICE_COOKIE_NAME]["value"]


@pytest.mark.integration
class TestSetupRoute:
    """``POST /api/v1/setup`` claiming, cookies (HTTP/HTTPS), CSRF, throttle and audit cap (R1)."""

    @pytest.mark.parametrize(
        ("base_url", "trusted_proxies", "extra_headers", "expect_https"),
        [
            pytest.param("http://station.local", "", {}, False, id="direct-http"),
            pytest.param("https://station.local", "", {}, True, id="direct-https"),
            pytest.param(
                "http://station.local",
                "127.0.0.1",
                {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.12"},
                True,
                id="trusted-proxy-https",
            ),
            pytest.param(
                "http://station.local",
                "127.0.0.1",
                {"X-Forwarded-Proto": "http", "X-Forwarded-For": "198.51.100.12"},
                False,
                id="trusted-proxy-http",
            ),
            pytest.param(
                "http://station.local",
                "",
                {"X-Forwarded-Proto": "https"},
                False,
                id="untrusted-spoofed-https-ignored",
            ),
        ],
    )
    async def test_setup_claim_succeeds_across_schemes_and_never_leaks_secrets(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        base_url: str,
        trusted_proxies: str,
        extra_headers: dict[str, str],
        expect_https: bool,
    ) -> None:
        """Valid setup claims station, sets cookies per scheme, deletes code, never logs secrets."""
        code_path = tmp_path / "setup.code"
        setup_code = create_setup_code_file(code_path)
        admin_password = _make_password("setup")
        expected_origin = f"{'https' if expect_https else 'http'}://station.local"
        expected_ip = "198.51.100.12" if trusted_proxies else "127.0.0.1"
        setup_ua = "SilvasonicSetupTest/1.0"

        async with _auth_env(
            tmp_path,
            setup_code_path=code_path,
            trusted_proxies=trusted_proxies,
        ) as env:
            with (
                caplog.at_level(logging.DEBUG),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app),
                    base_url=base_url,
                ) as client:
                    resp = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": setup_code,
                            "admin": {"username": "owner", "password": admin_password},
                            "station": {"name": "Forest Clearing"},
                        },
                        headers=_csrf(
                            expected_origin,
                            **{"User-Agent": setup_ua, **extra_headers},
                        ),
                    )

                    assert resp.status_code == 201, resp.text
                    assert resp.headers.get("cache-control") == "no-store"
                    assert resp.headers.get("pragma") == "no-cache"
                    body = resp.json()
                    assert body["current"] is True
                    assert body["auth_method"] == "password"
                    assert body["user"]["username"] == "owner"
                    assert body["user"]["role"] == "admin"
                    assert body["user"]["active"] is True
                    assert body["client"] == {"user_agent": setup_ua, "ip": expected_ip}

                    cookies = _parse_set_cookies(resp)
                    expected_cookie = (
                        HTTPS_SESSION_COOKIE_NAME if expect_https else HTTP_SESSION_COOKIE_NAME
                    )
                    other_cookie = (
                        HTTP_SESSION_COOKIE_NAME if expect_https else HTTPS_SESSION_COOKIE_NAME
                    )
                    assert expected_cookie in cookies
                    assert other_cookie not in cookies
                    assert DEVICE_COOKIE_NAME in cookies

                    sess_attrs = cookies[expected_cookie]
                    dev_attrs = cookies[DEVICE_COOKIE_NAME]
                    for attrs in (sess_attrs, dev_attrs):
                        assert attrs.get("httponly") == "True"
                        assert attrs.get("path") == "/"
                        assert attrs.get("samesite", "").lower() == "strict"
                        if expect_https:
                            assert attrs.get("secure") == "True"
                        else:
                            assert "secure" not in attrs

                    raw_session = sess_attrs["value"]
                    raw_device = dev_attrs["value"]

                    # Returned session cookie authenticates GET /auth/session immediately.
                    me = await client.get(
                        f"{PREFIX}/auth/session",
                        headers={
                            "Cookie": f"{expected_cookie}={raw_session}",
                            **extra_headers,
                        },
                    )
                    assert me.status_code == 200, me.text
                    assert me.json()["id"] == body["id"]

                    # Second POST /setup fails with 409 setup_completed.
                    again = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": setup_code,
                            "admin": {"username": "second", "password": _make_password("second")},
                            "station": {"name": "Second"},
                        },
                        headers=_csrf(expected_origin, **extra_headers),
                    )
                    assert (again.status_code, again.json()["code"]) == (409, "setup_completed")

            assert not code_path.exists()

            # Check DB state: station saved, trusted device hash-only, no raw secrets anywhere.
            async with env.writers() as db:
                station_row = await db.get(SettingsSection, "station")
                assert station_row is not None
                assert station_row.value["name"] == "Forest Clearing"
                device_row = await db.get(TrustedDevice, hash_token(raw_device))
                assert device_row is not None
                assert str(device_row.user_id) == body["user"]["id"]
                assert device_row.failed_attempts == 0
                sess_row = await db.get(AuthSession, uuid.UUID(body["id"]))
                assert sess_row is not None
                assert sess_row.user_agent == setup_ua
                assert sess_row.client_ip == expected_ip

            for secret in (
                setup_code,
                normalize_setup_code(setup_code),
                admin_password,
                raw_session,
                raw_device,
            ):
                assert secret not in caplog.text
                assert secret not in resp.text
                for event in captured_logs:
                    assert secret not in repr(event)

            con = sqlite3.connect(env.db_path)
            try:
                for table in ("users", "sessions", "trusted_devices", "audit_log"):
                    dump = repr(con.execute(f"SELECT * FROM {table}").fetchall())
                    for secret in (setup_code, admin_password, raw_session, raw_device):
                        assert secret not in dump
            finally:
                con.close()

            assert isinstance(env.reader.pool, QueuePool)
            assert isinstance(env.writer.pool, QueuePool)
            assert env.reader.pool.checkedout() == 0
            assert env.writer.pool.checkedout() == 0

    async def test_setup_csrf_rejected_before_throttle_and_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing CSRF header or bad Origin returns 403 before throttle/hash (L-5)."""
        import silvasonic.api.auth.setup as auth_setup

        code_path = tmp_path / "setup.code"
        setup_code = create_setup_code_file(code_path)
        hash_calls = 0

        async def _forbid_hash(pw: str) -> str:
            nonlocal hash_calls
            hash_calls += 1
            return await hash_password(pw)

        monkeypatch.setattr(auth_setup, "hash_password", _forbid_hash)
        payload = {
            "setup_code": setup_code,
            "admin": {"username": "owner", "password": _make_password("csrf")},
            "station": {"name": "Site"},
        }

        async with _auth_env(tmp_path, setup_code_path=code_path) as env:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as http_client:
                for headers in (
                    {},
                    {CSRF_HEADER: "0"},
                    {CSRF_HEADER: "1", "Origin": "http://evil.example"},
                    {CSRF_HEADER: "1", "Origin": "https://station.local"},
                    {CSRF_HEADER: "1", "Sec-Fetch-Site": "cross-site"},
                ):
                    resp = await http_client.post(f"{PREFIX}/setup", json=payload, headers=headers)
                    assert (resp.status_code, resp.json()["code"]) == (403, "csrf_rejected")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="https://station.local"
            ) as https_client:
                resp_wrong_scheme = await https_client.post(
                    f"{PREFIX}/setup",
                    json=payload,
                    headers={CSRF_HEADER: "1", "Origin": "http://station.local"},
                )
                assert (resp_wrong_scheme.status_code, resp_wrong_scheme.json()["code"]) == (
                    403,
                    "csrf_rejected",
                )

            assert hash_calls == 0
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []
                assert (await db.execute(select(AuditLog))).scalars().all() == []

    async def test_setup_unavailable_and_validation_errors(self, tmp_path: Path) -> None:
        """Missing setup code file -> 503 setup_code_unavailable; weak password -> 422."""
        missing_path = tmp_path / "missing.code"
        async with (
            _auth_env(tmp_path, setup_code_path=missing_path) as env,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client,
        ):
            r_503 = await client.post(
                f"{PREFIX}/setup",
                json={
                    "setup_code": "AAAA-BBBB-CCCC-DDDD-EEEE",
                    "admin": {"username": "owner", "password": _make_password("s503")},
                    "station": {"name": "Site"},
                },
                headers=_csrf(),
            )
            assert (r_503.status_code, r_503.json()["code"]) == (503, "setup_code_unavailable")

            # Unjudged 503 rolled back its throttle slot.
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []

            # Provision file; weak password returns 422 without claiming station.
            real_code = create_setup_code_file(missing_path)
            r_weak = await client.post(
                f"{PREFIX}/setup",
                json={
                    "setup_code": real_code,
                    "admin": {"username": "owner", "password": "password1234"},
                    "station": {"name": "Site"},
                },
                headers=_csrf(),
            )
            assert (r_weak.status_code, r_weak.json()["code"]) == (422, "validation_failed")
            assert missing_path.exists()

    async def test_setup_throttle_ip_global_and_failed_audit_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Setup throttles 20/IP & 30 global before claim and caps failed audit at 20/min."""
        import silvasonic.api.routes.setup as setup_route

        code_path = tmp_path / "setup.code"
        real_code = create_setup_code_file(code_path)
        claim_calls = 0
        orig_claim = setup_route.claim_station

        async def _spy_claim(*args: Any, **kwargs: Any) -> Any:
            nonlocal claim_calls
            claim_calls += 1
            return await orig_claim(*args, **kwargs)

        monkeypatch.setattr(setup_route, "claim_station", _spy_claim)

        clock = _FakeClock()
        async with _auth_env(
            tmp_path,
            setup_code_path=code_path,
            trusted_proxies="127.0.0.1",
            clock=clock,
        ) as env:
            bad_payload = {
                "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                "admin": {"username": "owner", "password": _make_password("wrong")},
                "station": {"name": "Site"},
            }
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    # 20 wrong codes from IP A -> all 401, even with a random device cookie.
                    for _ in range(SETUP_IP_LIMIT):
                        resp = await client.post(
                            f"{PREFIX}/setup",
                            json=bad_payload,
                            headers=_csrf(
                                **{
                                    "X-Forwarded-For": "198.51.100.10",
                                    "Cookie": f"{DEVICE_COOKIE_NAME}=forged-cookie-value",
                                }
                            ),
                        )
                        assert (resp.status_code, resp.json()["code"]) == (
                            401,
                            "invalid_credentials",
                        )

                    # 21st attempt from IP A -> 429 rate_limited BEFORE claim_station().
                    r_ip_429 = await client.post(
                        f"{PREFIX}/setup",
                        json=bad_payload,
                        headers=_csrf(**{"X-Forwarded-For": "198.51.100.10"}),
                    )
                    assert (r_ip_429.status_code, r_ip_429.json()["code"]) == (429, "rate_limited")
                    assert int(r_ip_429.headers["retry-after"]) >= 1

                    # 10 more attempts from IP B reach global cap (30); 31st from IP C -> 429.
                    for _ in range(SETUP_GLOBAL_LIMIT - SETUP_IP_LIMIT):
                        resp = await client.post(
                            f"{PREFIX}/setup",
                            json=bad_payload,
                            headers=_csrf(**{"X-Forwarded-For": "198.51.100.20"}),
                        )
                        assert resp.status_code == 401

                    r_global_429 = await client.post(
                        f"{PREFIX}/setup",
                        json=bad_payload,
                        headers=_csrf(**{"X-Forwarded-For": "198.51.100.30"}),
                    )
                    assert (r_global_429.status_code, r_global_429.json()["code"]) == (
                        429,
                        "rate_limited",
                    )

                    # claim_station was NEVER called on any wrong or throttled code!
                    assert claim_calls == 0

                    # Global failed-auth audit cap held rows to 20 with exactly ONE warning!
                    async with env.writers() as db:
                        failed_audits = (await db.execute(select(AuditLog))).scalars().all()
                    assert len(failed_audits) == 20
                    assert all(r.action == "auth.setup_failed" for r in failed_audits)
                    cap_warnings = [
                        e
                        for e in captured_logs
                        if e.get("event") == "auth.failed_audit_rate_limited"
                    ]
                    assert len(cap_warnings) == 1

                    # L3: advancing 61 s reopens the failed-auth audit cap while the 15-min IP
                    # throttle is still active -> 429 records auth.setup_failed (rate_limited).
                    clock.advance(seconds=61.0)
                    r_rl_audit = await client.post(
                        f"{PREFIX}/setup",
                        json=bad_payload,
                        headers=_csrf(**{"X-Forwarded-For": "198.51.100.10"}),
                    )
                    assert (r_rl_audit.status_code, r_rl_audit.json()["code"]) == (
                        429,
                        "rate_limited",
                    )
                    async with env.writers() as db:
                        rl_audits = [
                            row
                            for row in (
                                await db.execute(
                                    select(AuditLog).where(AuditLog.action == "auth.setup_failed")
                                )
                            ).scalars()
                            if row.changes == {"reason": "rate_limited"}
                        ]
                    assert len(rl_audits) == 1
                    assert rl_audits[0].outcome == "failed"

                    # Advance injected clock past 15-min throttle window -> valid claim succeeds
                    # and clears setup throttle rows.
                    clock.advance(minutes=15, seconds=1)
                    r_ok = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": real_code,
                            "admin": {"username": "owner", "password": _make_password("ok")},
                            "station": {"name": "Site"},
                        },
                        headers=_csrf(**{"X-Forwarded-For": "198.51.100.10"}),
                    )
                    assert r_ok.status_code == 201, r_ok.text
                    assert claim_calls == 1

                    async with env.writers() as db:
                        setup_throttles = (
                            (
                                await db.execute(
                                    select(AuthThrottle).where(AuthThrottle.scope == "setup")
                                )
                            )
                            .scalars()
                            .all()
                        )
                    assert setup_throttles == []

    async def test_setup_returns_201_with_session_cookie_when_post_claim_device_write_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: once claim_station commits, a busy post-claim write still returns 201 + session."""
        import silvasonic.api.routes.setup as setup_route
        from silvasonic.apikit.problems import ApiError

        async def _busy_device(*_args: Any, **_kwargs: Any) -> Any:
            raise ApiError(
                503,
                "database_busy",
                "The station database stayed locked; try again.",
                headers={"Retry-After": "5"},
            )

        monkeypatch.setattr(setup_route, "issue_trusted_device", _busy_device)
        code_path = tmp_path / "setup.code"
        real_code = create_setup_code_file(code_path)

        async with _auth_env(tmp_path, setup_code_path=code_path) as env:
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    resp = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": real_code,
                            "admin": {"username": "owner", "password": _make_password("l1")},
                            "station": {"name": "Resilient Station"},
                        },
                        headers=_csrf(),
                    )
                    assert resp.status_code == 201, resp.text
                    cookies = _parse_set_cookies(resp)
                    assert HTTP_SESSION_COOKIE_NAME in cookies
                    assert DEVICE_COOKIE_NAME not in cookies

                    sess_tok = cookies[HTTP_SESSION_COOKIE_NAME]["value"]
                    r_me = await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"},
                    )
                    assert r_me.status_code == 200
                    assert r_me.json()["id"] == resp.json()["id"]

            assert any(
                entry.get("event") == "auth.setup_post_claim_write_failed"
                for entry in captured_logs
            )

    async def test_setup_on_claimed_station_always_returns_409_without_throttling(
        self, tmp_path: Path
    ) -> None:
        """L5: repeated POST /setup on an already-claimed station stays 409, never 429."""
        code_path = tmp_path / "setup.code"
        real_code = create_setup_code_file(code_path)
        clock = _FakeClock()

        async with _auth_env(tmp_path, setup_code_path=code_path, clock=clock) as env:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_claim = await client.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": real_code,
                        "admin": {"username": "owner", "password": _make_password("l5")},
                        "station": {"name": "Claimed Station"},
                    },
                    headers=_csrf(),
                )
                assert r_claim.status_code == 201

                for attempt in range(SETUP_IP_LIMIT + 5):
                    r_again = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": real_code,
                            "admin": {"username": "other", "password": _make_password("l5b")},
                            "station": {"name": "Other"},
                        },
                        headers=_csrf(),
                    )
                    assert (r_again.status_code, r_again.json()["code"]) == (
                        409,
                        "setup_completed",
                    ), f"attempt {attempt + 1} returned {r_again.status_code}: {r_again.text}"

            async with env.writers() as db:
                assert (
                    await db.execute(select(AuthThrottle).where(AuthThrottle.scope == "setup"))
                ).scalars().all() == []
                assert (
                    await db.execute(select(AuditLog).where(AuditLog.action == "auth.setup_failed"))
                ).scalars().all() == []

    async def test_setup_rolls_back_throttle_slot_when_claim_station_returns_503(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: 503 auth_busy from claim_station rolls back the unjudged setup throttle slot."""
        import silvasonic.api.routes.setup as setup_route
        from silvasonic.apikit.problems import ApiError

        async def _busy_claim(*_args: Any, **_kwargs: Any) -> Any:
            raise ApiError(503, "auth_busy", "Busy", headers={"Retry-After": "2"})

        monkeypatch.setattr(setup_route, "claim_station", _busy_claim)
        code_path = tmp_path / "setup.code"
        real_code = create_setup_code_file(code_path)

        async with _auth_env(tmp_path, setup_code_path=code_path) as env:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                resp = await client.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": real_code,
                        "admin": {"username": "owner", "password": _make_password("busy")},
                        "station": {"name": "Busy Station"},
                    },
                    headers=_csrf(),
                )
            assert (resp.status_code, resp.json()["code"]) == (503, "auth_busy")
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []

    async def test_setup_claimed_and_unavailable_perform_zero_writer_commits(
        self, tmp_path: Path
    ) -> None:
        """M2: repeated 409 (claimed) and 503 (no code file) POST /setup perform 0 DB commits."""
        # Case A: already-claimed station -> 25 x 409, zero writer commits.
        code_path = tmp_path / "claimed" / "setup.code"
        real_code = create_setup_code_file(code_path)
        async with _auth_env(tmp_path / "claimed", setup_code_path=code_path) as env:
            writer_commits = 0

            def _count_commit(_conn: Any) -> None:
                nonlocal writer_commits
                writer_commits += 1

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_claim = await client.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": real_code,
                        "admin": {"username": "owner", "password": _make_password("m2a")},
                        "station": {"name": "Claimed"},
                    },
                    headers=_csrf(),
                )
                assert r_claim.status_code == 201

                event.listen(env.writer.sync_engine, "commit", _count_commit)
                try:
                    for _ in range(SETUP_IP_LIMIT + 5):
                        r_409 = await client.post(
                            f"{PREFIX}/setup",
                            json={
                                "setup_code": real_code,
                                "admin": {"username": "other", "password": _make_password("m2b")},
                                "station": {"name": "Other"},
                            },
                            headers=_csrf(),
                        )
                        assert (r_409.status_code, r_409.json()["code"]) == (
                            409,
                            "setup_completed",
                        )
                finally:
                    event.remove(env.writer.sync_engine, "commit", _count_commit)
            assert writer_commits == 0

        # Case B: unclaimed station without a setup code file -> 25 x 503, zero writer commits.
        missing_path = tmp_path / "unavail" / "missing.code"
        async with _auth_env(tmp_path / "unavail", setup_code_path=missing_path) as env:
            writer_commits = 0

            def _count_unavail_commit(_conn: Any) -> None:
                nonlocal writer_commits
                writer_commits += 1

            event.listen(env.writer.sync_engine, "commit", _count_unavail_commit)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    for _ in range(SETUP_IP_LIMIT + 5):
                        r_503 = await client.post(
                            f"{PREFIX}/setup",
                            json={
                                "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                                "admin": {"username": "owner", "password": _make_password("m2c")},
                                "station": {"name": "NoCode"},
                            },
                            headers=_csrf(),
                        )
                        assert (r_503.status_code, r_503.json()["code"]) == (
                            503,
                            "setup_code_unavailable",
                        )
            finally:
                event.remove(env.writer.sync_engine, "commit", _count_unavail_commit)
            assert writer_commits == 0


@pytest.mark.integration
class TestLoginLogoutAndSessionRoutes:
    """``POST /auth/login``, ``/logout``, ``GET /auth/session(s)``, ``DELETE /sessions/{id}``."""

    async def test_login_csrf_rejected_before_throttle_and_argon2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing CSRF header or bad Origin returns 403 before throttle or Argon2id (L-5)."""
        import silvasonic.api.routes.auth as auth_route

        argon2_calls = 0

        async def _forbid_verify(*args: Any, **kwargs: Any) -> bool:
            nonlocal argon2_calls
            argon2_calls += 1
            return False

        monkeypatch.setattr(auth_route, "verify_password", _forbid_verify)
        monkeypatch.setattr(auth_route, "verify_dummy_password", _forbid_verify)

        async with _auth_env(tmp_path) as env:
            _, pw = await _add_user(env.writers, username="alice", role="viewer")
            payload = {"username": "alice", "password": pw}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as http_client:
                for headers in (
                    {},
                    {CSRF_HEADER: "wrong"},
                    {CSRF_HEADER: "1", "Origin": "http://attacker.example"},
                    {CSRF_HEADER: "1", "Origin": "https://station.local"},
                    {CSRF_HEADER: "1", "Sec-Fetch-Site": "cross-site"},
                ):
                    resp = await http_client.post(
                        f"{PREFIX}/auth/login", json=payload, headers=headers
                    )
                    assert (resp.status_code, resp.json()["code"]) == (403, "csrf_rejected")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="https://station.local"
            ) as https_client:
                resp = await https_client.post(
                    f"{PREFIX}/auth/login",
                    json=payload,
                    headers={CSRF_HEADER: "1", "Origin": "http://station.local"},
                )
                assert (resp.status_code, resp.json()["code"]) == (403, "csrf_rejected")

            assert argon2_calls == 0
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []
                assert (await db.execute(select(AuditLog))).scalars().all() == []

    @pytest.mark.parametrize(
        ("base_url", "trusted_proxies", "extra_headers", "expect_https"),
        [
            pytest.param("http://station.local", "", {}, False, id="direct-http"),
            pytest.param("https://station.local", "", {}, True, id="direct-https"),
            pytest.param(
                "http://station.local",
                "127.0.0.1",
                {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.33"},
                True,
                id="trusted-proxy-https",
            ),
            pytest.param(
                "http://station.local",
                "",
                {"X-Forwarded-Proto": "https"},
                False,
                id="untrusted-spoofed-https",
            ),
        ],
    )
    async def test_login_session_fixation_and_logout_over_http_and_https(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        base_url: str,
        trusted_proxies: str,
        extra_headers: dict[str, str],
        expect_https: bool,
    ) -> None:
        """Login mints fresh session + device cookies, updates last_login_at, logout clears."""
        cookie_name = HTTPS_SESSION_COOKIE_NAME if expect_https else HTTP_SESSION_COOKIE_NAME
        expected_origin = f"{'https' if expect_https else 'http'}://station.local"
        expected_ip = "198.51.100.33" if trusted_proxies else "127.0.0.1"
        login_ua = "SilvasonicLoginTest/1.0"
        clock = _FakeClock()

        async with _auth_env(tmp_path, trusted_proxies=trusted_proxies, clock=clock) as env:
            user, pw = await _add_user(
                env.writers, username="alice", role="operator", now=clock.utc()
            )
            async with write(env.writers) as db:
                old_row, old_raw_session = create_session(db, user, now=clock.utc())

            with (
                caplog.at_level(logging.DEBUG),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url=base_url
                ) as client:
                    # Pre-existing session cookie sent -> login issues a fresh ID (no fixation).
                    login_resp = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": pw},
                        headers=_csrf(
                            expected_origin,
                            Cookie=f"{cookie_name}={old_raw_session}",
                            **{"User-Agent": login_ua, **extra_headers},
                        ),
                    )
                    assert login_resp.status_code == 200, login_resp.text
                    assert login_resp.headers.get("cache-control") == "no-store"
                    assert login_resp.headers.get("pragma") == "no-cache"

                    session_body = login_resp.json()
                    assert session_body["id"] != str(old_row.id)
                    assert session_body["current"] is True
                    assert session_body["user"]["username"] == "alice"
                    assert session_body["user"]["role"] == "operator"
                    assert session_body["user"]["last_login_at"] is not None
                    assert session_body["client"] == {"user_agent": login_ua, "ip": expected_ip}

                    async with env.writers() as db:
                        stored_sess = await db.get(AuthSession, uuid.UUID(session_body["id"]))
                        assert stored_sess is not None
                        assert stored_sess.user_agent == login_ua
                        assert stored_sess.client_ip == expected_ip

                    cookies = _parse_set_cookies(login_resp)
                    assert cookie_name in cookies
                    assert DEVICE_COOKIE_NAME in cookies
                    new_raw_session = cookies[cookie_name]["value"]
                    new_raw_device = cookies[DEVICE_COOKIE_NAME]["value"]
                    assert new_raw_session != old_raw_session

                    for attrs in (cookies[cookie_name], cookies[DEVICE_COOKIE_NAME]):
                        assert attrs.get("httponly") == "True"
                        assert attrs.get("path") == "/"
                        assert attrs.get("samesite", "").lower() == "strict"
                        if expect_https:
                            assert attrs.get("secure") == "True"
                        else:
                            assert "secure" not in attrs

                    # GET /auth/session verifies current session and effective expiry (14d idle).
                    me = await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{cookie_name}={new_raw_session}", **extra_headers},
                    )
                    assert me.status_code == 200, me.text
                    assert me.json()["id"] == session_body["id"]
                    assert me.json()["current"] is True
                    created = datetime.fromisoformat(me.json()["created_at"])
                    expires = datetime.fromisoformat(me.json()["expires_at"])
                    assert expires == created + SESSION_IDLE_TTL

                    # Subscribe to revocation_bus before logout.
                    session_uuid = uuid.UUID(session_body["id"])
                    sub_principal = Principal(
                        kind="session",
                        role="operator",
                        owner_type="user",
                        user_id=user.id,
                        username=user.username,
                        session_id=session_uuid,
                    )
                    async with env.app.state.revocation_bus.subscribe(sub_principal) as queue:
                        logout_resp = await client.post(
                            f"{PREFIX}/auth/logout",
                            headers=_csrf(
                                expected_origin,
                                Cookie=f"{cookie_name}={new_raw_session}",
                                **extra_headers,
                            ),
                        )
                        assert logout_resp.status_code == 204
                        assert logout_resp.content == b""
                        assert logout_resp.headers.get("cache-control") == "no-store"

                        logout_cookies = _parse_set_cookies(logout_resp)
                        assert cookie_name in logout_cookies
                        assert logout_cookies[cookie_name].get("max-age") == "0"
                        if expect_https:
                            assert logout_cookies[cookie_name].get("secure") == "True"
                        else:
                            assert "secure" not in logout_cookies[cookie_name]

                        event = queue.get_nowait()
                        assert event.session_id == session_uuid

                    # Logged-out session is immediately rejected.
                    after_logout = await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{cookie_name}={new_raw_session}", **extra_headers},
                    )
                    assert (after_logout.status_code, after_logout.json()["code"]) == (
                        401,
                        "unauthenticated",
                    )

            for secret in (pw, new_raw_session, new_raw_device):
                assert secret not in caplog.text
                for entry in captured_logs:
                    assert secret not in repr(entry)

            async with env.writers() as db:
                actions = [r.action for r in (await db.execute(select(AuditLog))).scalars().all()]
                assert "auth.login_succeeded" in actions
                assert "auth.logout" in actions

    async def test_login_no_account_enumeration_and_dummy_argon2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unknown, inactive, and wrong-password logins return identical 401 and equalize timing."""
        import silvasonic.api.routes.auth as auth_route

        dummy_calls = 0
        orig_dummy = auth_route.verify_dummy_password

        async def _spy_dummy(password: str) -> None:
            nonlocal dummy_calls
            dummy_calls += 1
            await orig_dummy(password)

        monkeypatch.setattr(auth_route, "verify_dummy_password", _spy_dummy)

        async with _auth_env(tmp_path) as env:
            _, _active_pw = await _add_user(env.writers, username="active-u", role="viewer")
            _, inactive_pw = await _add_user(
                env.writers, username="inactive-u", role="viewer", active=False
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_unknown = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "no-such-user", "password": _make_password("unk")},
                    headers=_csrf(),
                )
                r_inactive_right = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "inactive-u", "password": inactive_pw},
                    headers=_csrf(),
                )
                r_inactive_wrong = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "inactive-u", "password": _make_password("inact")},
                    headers=_csrf(),
                )
                r_active_wrong = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "active-u", "password": _make_password("wrong")},
                    headers=_csrf(),
                )

            assert dummy_calls == 3

            def _normalized_body(resp: httpx.Response) -> dict[str, Any]:
                data: dict[str, Any] = resp.json()
                data.pop("request_id", None)
                return data

            bodies = [
                _normalized_body(r)
                for r in (r_unknown, r_inactive_right, r_inactive_wrong, r_active_wrong)
            ]
            for resp in (r_unknown, r_inactive_right, r_inactive_wrong, r_active_wrong):
                assert resp.status_code == 401
                assert resp.json()["code"] == "invalid_credentials"
            assert bodies[0] == bodies[1] == bodies[2] == bodies[3]

    async def test_login_rereads_user_under_write_lock_and_rehashes_weak_argon2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Concurrent deactivation/password change mid-Argon2 fails closed; weak hash rehashes."""
        import silvasonic.api.routes.auth as auth_route

        orig_verify = auth_route.verify_password

        async with _auth_env(tmp_path) as env:
            # 1. Deactivated during Argon2id -> 401, 0 sessions.
            victim_a, pw_a = await _add_user(env.writers, username="race-deact", role="viewer")

            async def _verify_and_deactivate(stored_hash: str, candidate: str) -> bool:
                ok = await orig_verify(stored_hash, candidate)
                async with write(env.writers) as db:
                    row = await db.get(User, victim_a.id)
                    assert row is not None
                    row.active = False
                return ok

            monkeypatch.setattr(auth_route, "verify_password", _verify_and_deactivate)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_deact = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "race-deact", "password": pw_a},
                    headers=_csrf(),
                )
            assert (r_deact.status_code, r_deact.json()["code"]) == (401, "invalid_credentials")
            async with env.writers() as db:
                assert (
                    await db.execute(select(AuthSession).where(AuthSession.user_id == victim_a.id))
                ).scalars().all() == []

            # 2. Password changed during Argon2id -> 401, 0 sessions.
            victim_b, pw_b = await _add_user(env.writers, username="race-pwchg", role="viewer")
            other_hash = await hash_password(_make_password("rotated"))

            async def _verify_and_change_hash(stored_hash: str, candidate: str) -> bool:
                ok = await orig_verify(stored_hash, candidate)
                async with write(env.writers) as db:
                    row = await db.get(User, victim_b.id)
                    assert row is not None
                    row.password_hash = other_hash
                return ok

            monkeypatch.setattr(auth_route, "verify_password", _verify_and_change_hash)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_chg = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "race-pwchg", "password": pw_b},
                    headers=_csrf(),
                )
            assert (r_chg.status_code, r_chg.json()["code"]) == (401, "invalid_credentials")
            async with env.writers() as db:
                assert (
                    await db.execute(select(AuthSession).where(AuthSession.user_id == victim_b.id))
                ).scalars().all() == []

            # 3. Weak Argon2id parameters trigger opportunistic rehash on login.
            monkeypatch.setattr(auth_route, "verify_password", orig_verify)
            weak_pw = _make_password("rehash")
            weak_hasher = PasswordHasher(
                time_cost=1, memory_cost=16_384, parallelism=1, type=Type.ID
            )
            weak_hash = weak_hasher.hash(weak_pw)
            assert needs_rehash(weak_hash) is True
            rehash_user, _ = await _add_user(
                env.writers,
                username="rehash-u",
                password=weak_pw,
                password_hash=weak_hash,
                role="viewer",
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_ok = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "rehash-u", "password": weak_pw},
                    headers=_csrf(),
                )
            assert r_ok.status_code == 200, r_ok.text
            async with env.writers() as db:
                refreshed = await db.get(User, rehash_user.id)
                assert refreshed is not None
                assert refreshed.password_hash != weak_hash
                assert needs_rehash(refreshed.password_hash) is False

            # 4. Opportunistic rehash hitting 503 auth_busy still succeeds (200), keeping weak hash.
            from silvasonic.apikit.problems import ApiError

            async def _busy_hash(_password: str) -> str:
                raise ApiError(503, "auth_busy", "Busy", headers={"Retry-After": "2"})

            weak_pw_2 = _make_password("rehash-busy")
            weak_hash_2 = weak_hasher.hash(weak_pw_2)
            busy_rehash_user, _ = await _add_user(
                env.writers,
                username="rehash-busy-u",
                password=weak_pw_2,
                password_hash=weak_hash_2,
                role="viewer",
            )
            monkeypatch.setattr(auth_route, "hash_password", _busy_hash)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_busy_ok = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "rehash-busy-u", "password": weak_pw_2},
                    headers=_csrf(),
                )
            assert r_busy_ok.status_code == 200, r_busy_ok.text
            async with env.writers() as db:
                kept = await db.get(User, busy_rehash_user.id)
                assert kept is not None
                assert kept.password_hash == weak_hash_2

    async def test_login_parallel_signins_during_rehash_succeed_while_real_change_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: concurrent logins hitting a weak Argon2 hash both succeed; real change stays 401."""
        import silvasonic.api.routes.auth as auth_route

        orig_verify = auth_route.verify_password
        weak_hasher = PasswordHasher(time_cost=1, memory_cost=16_384, parallelism=1, type=Type.ID)

        # Case A: two concurrent logins with right password during Argon2id rehash -> both 200.
        async with _auth_env(tmp_path / "parallel-rehash") as env:
            pw = _make_password("par-rehash")
            weak_hash = weak_hasher.hash(pw)
            assert needs_rehash(weak_hash) is True
            user, _ = await _add_user(
                env.writers,
                username="par-rehash-u",
                password=pw,
                password_hash=weak_hash,
                role="viewer",
            )

            seen_weak = 0
            both_verified = asyncio.Event()

            async def _sync_verify(stored_hash: str, candidate: str) -> bool:
                nonlocal seen_weak
                ok = await orig_verify(stored_hash, candidate)
                if stored_hash == weak_hash:
                    seen_weak += 1
                    if seen_weak == 2:
                        both_verified.set()
                    await both_verified.wait()
                return ok

            monkeypatch.setattr(auth_route, "verify_password", _sync_verify)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r1, r2 = await asyncio.gather(
                    client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "par-rehash-u", "password": pw},
                        headers=_csrf(),
                    ),
                    client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "par-rehash-u", "password": pw},
                        headers=_csrf(),
                    ),
                )

            assert sorted([r1.status_code, r2.status_code]) == [200, 200], (r1.text, r2.text)
            async with env.writers() as db:
                refreshed = await db.get(User, user.id)
                assert refreshed is not None
                assert refreshed.password_hash != weak_hash
                assert needs_rehash(refreshed.password_hash) is False
                sessions_rows = (
                    (await db.execute(select(AuthSession).where(AuthSession.user_id == user.id)))
                    .scalars()
                    .all()
                )
                failed_rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == "auth.login_failed")
                        )
                    )
                    .scalars()
                    .all()
                )
                throttle_rows = (await db.execute(select(AuthThrottle))).scalars().all()
            assert len(sessions_rows) == 2
            assert failed_rows == []
            assert throttle_rows == []

        # Case B: weak hash + concurrent REAL password change to a different password -> 401!
        async with _auth_env(tmp_path / "weak-real-change") as env:
            pw_old = _make_password("weak-old")
            weak_hash_b = weak_hasher.hash(pw_old)
            different_hash = await hash_password(_make_password("weak-new-other"))
            victim, _ = await _add_user(
                env.writers,
                username="weak-change-u",
                password=pw_old,
                password_hash=weak_hash_b,
                role="viewer",
            )

            swapped = False

            async def _verify_and_change_real_pw(stored_hash: str, candidate: str) -> bool:
                nonlocal swapped
                ok = await orig_verify(stored_hash, candidate)
                if not swapped:
                    swapped = True
                    async with write(env.writers) as db:
                        row = await db.get(User, victim.id)
                        assert row is not None
                        row.password_hash = different_hash
                return ok

            monkeypatch.setattr(auth_route, "verify_password", _verify_and_change_real_pw)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_refused = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "weak-change-u", "password": pw_old},
                    headers=_csrf(),
                )
            assert (r_refused.status_code, r_refused.json()["code"]) == (401, "invalid_credentials")
            async with env.writers() as db:
                assert (
                    await db.execute(select(AuthSession).where(AuthSession.user_id == victim.id))
                ).scalars().all() == []

        # Case C (L3): second verify_password (re-verify after rehash) hits 503 -> rolls back slot.
        from silvasonic.apikit.problems import ApiError

        async with _auth_env(tmp_path / "reverify-503") as env:
            pw_c = _make_password("reverify-503")
            weak_hash_c = weak_hasher.hash(pw_c)
            upgraded_hash_c = await hash_password(pw_c)
            user_c, _ = await _add_user(
                env.writers,
                username="reverify-503-u",
                password=pw_c,
                password_hash=weak_hash_c,
                role="viewer",
            )

            verify_call = 0

            async def _verify_upgrade_then_503(stored_hash: str, candidate: str) -> bool:
                nonlocal verify_call
                verify_call += 1
                if verify_call == 1:
                    ok = await orig_verify(stored_hash, candidate)
                    async with write(env.writers) as db:
                        row = await db.get(User, user_c.id)
                        assert row is not None
                        row.password_hash = upgraded_hash_c
                    return ok
                raise ApiError(503, "auth_busy", "Busy", headers={"Retry-After": "2"})

            monkeypatch.setattr(auth_route, "verify_password", _verify_upgrade_then_503)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_503 = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "reverify-503-u", "password": pw_c},
                    headers=_csrf(),
                )
            assert (r_503.status_code, r_503.json()["code"]) == (503, "auth_busy")
            assert verify_call == 2
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []

    async def test_login_trusted_device_9_failures_keep_trust_10th_revokes_success_resets(
        self, tmp_path: Path
    ) -> None:
        """Trusted device skips account & IP buckets; 9 keep, 10th revokes, success resets."""
        clock = _FakeClock()
        shared_ip = "10.89.0.1"

        async with _auth_env(tmp_path, trusted_proxies="127.0.0.1", clock=clock) as env:
            _, alice_pw = await _add_user(
                env.writers, username="alice", role="admin", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                # 1. Owner signs in once to obtain a server-verified trusted device cookie.
                _, _, device_cookie = await _login_client(
                    client,
                    username="alice",
                    password=alice_pw,
                    headers={"X-Forwarded-For": shared_ip},
                )
                client.cookies.clear()

                # 2. Untrusted attackers saturate alice's account bucket (10) AND shared_ip (20).
                for _ in range(ACCOUNT_LIMIT):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": _make_password("bad")},
                        headers=_csrf(**{"X-Forwarded-For": shared_ip}),
                    )
                    assert r.status_code == 401
                for i in range(IP_LIMIT - ACCOUNT_LIMIT):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": f"decoy-{i}", "password": _make_password("bad")},
                        headers=_csrf(**{"X-Forwarded-For": shared_ip}),
                    )
                    assert r.status_code == 401

                # Confirm untrusted alice AND forged device cookie are both 429 on shared_ip.
                for cookie_hdr in ({}, {"Cookie": f"{DEVICE_COOKIE_NAME}=forged-cookie-value"}):
                    r_429 = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": alice_pw},
                        headers=_csrf(**{"X-Forwarded-For": shared_ip, **cookie_hdr}),
                    )
                    assert (r_429.status_code, r_429.json()["code"]) == (429, "rate_limited")

                # 3. Owner's trusted device: 8 failures keep trust -> success resets counter to 0!
                for expected_count in range(1, 9):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": _make_password("typo")},
                        headers=_csrf(
                            **{
                                "X-Forwarded-For": shared_ip,
                                "Cookie": f"{DEVICE_COOKIE_NAME}={device_cookie}",
                            }
                        ),
                    )
                    assert (r.status_code, r.json()["code"]) == (401, "invalid_credentials")
                    async with env.writers() as db:
                        row = await db.get(TrustedDevice, hash_token(device_cookie))
                        assert row is not None
                        assert row.failed_attempts == expected_count

                r_recover = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_cookie}",
                        }
                    ),
                )
                assert r_recover.status_code == 200
                rotated_cookie = _parse_set_cookies(r_recover)[DEVICE_COOKIE_NAME]["value"]
                assert rotated_cookie != device_cookie
                async with env.writers() as db:
                    assert await db.get(TrustedDevice, hash_token(device_cookie)) is None
                    row = await db.get(TrustedDevice, hash_token(rotated_cookie))
                    assert row is not None
                    assert row.failed_attempts == 0
                device_cookie = rotated_cookie

                # 4. Nine consecutive failures keep trust; the 10th ends trust!
                for expected_count in range(1, TRUSTED_DEVICE_MAX_FAILURES):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": _make_password("miss")},
                        headers=_csrf(
                            **{
                                "X-Forwarded-For": shared_ip,
                                "Cookie": f"{DEVICE_COOKIE_NAME}={device_cookie}",
                            }
                        ),
                    )
                    assert r.status_code == 401
                    async with env.writers() as db:
                        row = await db.get(TrustedDevice, hash_token(device_cookie))
                        assert row is not None
                        assert row.failed_attempts == expected_count

                r_tenth = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": _make_password("tenth")},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_cookie}",
                        }
                    ),
                )
                assert r_tenth.status_code == 401
                async with env.writers() as db:
                    assert await db.get(TrustedDevice, hash_token(device_cookie)) is None

                # 5. Next attempt with revoked device cookie falls back to ordinary buckets -> 429!
                r_after = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_cookie}",
                        }
                    ),
                )
                assert (r_after.status_code, r_after.json()["code"]) == (429, "rate_limited")

    async def test_login_trusted_device_rotates_cookie_and_invalidates_stolen_copy(
        self, tmp_path: Path
    ) -> None:
        """M2: trusted sign-in rotates the device cookie in place, invalidating any stolen copy."""
        clock = _FakeClock()
        shared_ip = "10.89.0.2"

        async with _auth_env(tmp_path, trusted_proxies="127.0.0.1", clock=clock) as env:
            alice, alice_pw = await _add_user(
                env.writers, username="alice", role="admin", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                # 1. First sign-in mints device_1.
                _, _, device_1 = await _login_client(
                    client,
                    username="alice",
                    password=alice_pw,
                    headers={"X-Forwarded-For": shared_ip},
                )
                client.cookies.clear()

                # Advance 30 days and sign in again with device_1 -> must rotate to device_2.
                clock.advance(seconds=30 * 86_400)
                r_second = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_1}",
                        }
                    ),
                )
                assert r_second.status_code == 200
                second_cookies = _parse_set_cookies(r_second)
                device_2 = second_cookies[DEVICE_COOKIE_NAME]["value"]
                assert device_2 != device_1
                client.cookies.clear()

                async with env.writers() as db:
                    rows = (
                        (
                            await db.execute(
                                select(TrustedDevice).where(TrustedDevice.user_id == alice.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(rows) == 1
                assert rows[0].token_hash == hash_token(device_2)
                assert rows[0].failed_attempts == 0
                assert rows[0].expires_at == clock.utc() + TRUSTED_DEVICE_TTL

                # 2. Saturate untrusted buckets; stolen device_1 is rejected with 429 immediately.
                for _ in range(ACCOUNT_LIMIT):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": _make_password("bad")},
                        headers=_csrf(**{"X-Forwarded-For": shared_ip}),
                    )
                    assert r.status_code == 401
                for i in range(IP_LIMIT - ACCOUNT_LIMIT):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": f"decoy-{i}", "password": _make_password("bad")},
                        headers=_csrf(**{"X-Forwarded-For": shared_ip}),
                    )
                    assert r.status_code == 401

                r_stolen = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": _make_password("guess")},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_1}",
                        }
                    ),
                )
                assert (r_stolen.status_code, r_stolen.json()["code"]) == (429, "rate_limited")

                # 3. 9 wrong attempts + 10th correct on device_2 succeeds and rotates to device_3.
                for _ in range(TRUSTED_DEVICE_MAX_FAILURES - 1):
                    r_bad = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": _make_password("typo")},
                        headers=_csrf(
                            **{
                                "X-Forwarded-For": shared_ip,
                                "Cookie": f"{DEVICE_COOKIE_NAME}={device_2}",
                            }
                        ),
                    )
                    assert r_bad.status_code == 401

                r_tenth_ok = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_2}",
                        }
                    ),
                )
                assert r_tenth_ok.status_code == 200
                device_3 = _parse_set_cookies(r_tenth_ok)[DEVICE_COOKIE_NAME]["value"]
                assert device_3 != device_2
                client.cookies.clear()

                async with env.writers() as db:
                    rows = (
                        (
                            await db.execute(
                                select(TrustedDevice).where(TrustedDevice.user_id == alice.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert len(rows) == 1
                assert rows[0].token_hash == hash_token(device_3)
                assert rows[0].failed_attempts == 0

                # 4. At the 32-device cap, rotating the oldest device does not evict any other row.
                other_hashes: list[str] = []
                async with write(env.writers) as db:
                    for offset in range(1, TRUSTED_DEVICE_MAX_PER_USER):
                        row, _ = await issue_trusted_device(
                            db,
                            alice.id,
                            now=clock.utc() + timedelta(seconds=offset),
                        )
                        other_hashes.append(row.token_hash)

                clock.advance(seconds=TRUSTED_DEVICE_MAX_PER_USER + 5)
                r_cap = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(
                        **{
                            "X-Forwarded-For": shared_ip,
                            "Cookie": f"{DEVICE_COOKIE_NAME}={device_3}",
                        }
                    ),
                )
                assert r_cap.status_code == 200
                device_4 = _parse_set_cookies(r_cap)[DEVICE_COOKIE_NAME]["value"]
                assert device_4 != device_3

                async with env.writers() as db:
                    remaining_hashes = {
                        r.token_hash
                        for r in (
                            await db.execute(
                                select(TrustedDevice).where(TrustedDevice.user_id == alice.id)
                            )
                        )
                        .scalars()
                        .all()
                    }
                assert len(remaining_hashes) == TRUSTED_DEVICE_MAX_PER_USER
                assert hash_token(device_3) not in remaining_hashes
                assert hash_token(device_4) in remaining_hashes
                assert set(other_hashes) < remaining_hashes

    async def test_login_throttle_blocks_before_argon2_and_reopens_on_injected_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """11th failed untrusted login returns 429 BEFORE Argon2id; advancing 15 min reopens it."""
        import silvasonic.api.routes.auth as auth_route

        verify_calls = 0
        orig_verify = auth_route.verify_password

        async def _spy_verify(stored: str, candidate: str) -> bool:
            nonlocal verify_calls
            verify_calls += 1
            return await orig_verify(stored, candidate)

        monkeypatch.setattr(auth_route, "verify_password", _spy_verify)
        clock = _FakeClock()

        async with _auth_env(tmp_path, clock=clock) as env:
            _, pw = await _add_user(env.writers, username="bob", role="viewer", now=clock.utc())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for _ in range(ACCOUNT_LIMIT):
                    r = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "bob", "password": _make_password("bad")},
                        headers=_csrf(),
                    )
                    assert r.status_code == 401
                assert verify_calls == ACCOUNT_LIMIT

                r_429 = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "bob", "password": pw},
                    headers=_csrf(),
                )
                assert (r_429.status_code, r_429.json()["code"]) == (429, "rate_limited")
                assert int(r_429.headers["retry-after"]) >= 1
                assert verify_calls == ACCOUNT_LIMIT

                # Advance injected clock past 15-minute throttle window -> login succeeds!
                clock.advance(seconds=THROTTLE_WINDOW.total_seconds() + 1.0)
                r_ok = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "bob", "password": pw},
                    headers=_csrf(),
                )
                assert r_ok.status_code == 200

    async def test_login_200_rotating_usernames_bounds_audit_log_and_throttle_rows(
        self, tmp_path: Path
    ) -> None:
        """200 failed logins with 200 distinct usernames keep <= 25 audit & <= 64 throttle rows."""
        # Case A: No-IP peer (63-account + 1-overflow bucket -> 73 x 401 + 127 x 429).
        clock_a = _FakeClock()
        async with _auth_env(tmp_path / "no-ip", clock=clock_a) as env:
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=_StripClientApp(env.app)),
                    base_url="http://station.local",
                ) as client:
                    statuses: list[int] = []
                    for idx in range(200):
                        resp = await client.post(
                            f"{PREFIX}/auth/login",
                            json={
                                "username": f"rotating-user-{idx:03d}",
                                "password": _make_password("rot"),
                            },
                            headers=_csrf(),
                        )
                        assert resp.status_code in (401, 429)
                        statuses.append(resp.status_code)

            assert statuses.count(401) == 73
            assert statuses.count(429) == 127

            async with env.writers() as db:
                audit_rows = (await db.execute(select(AuditLog))).scalars().all()
                throttle_rows = (await db.execute(select(AuthThrottle))).scalars().all()

            assert len(audit_rows) <= 25
            assert len(audit_rows) == 20
            assert len(throttle_rows) <= 64
            assert all(row.action == "auth.login_failed" for row in audit_rows)
            assert all(row.actor_name is None or len(row.actor_name) <= 64 for row in audit_rows)

            cap_warnings = [
                e for e in captured_logs if e.get("event") == "auth.failed_audit_rate_limited"
            ]
            assert len(cap_warnings) == 1

            # Advancing injected clock by 61 s reopens the per-minute failed-auth audit cap.
            clock_a.advance(seconds=61.0)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_StripClientApp(env.app)),
                base_url="http://station.local",
            ) as client:
                r_after = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "after-window-user", "password": _make_password("after")},
                    headers=_csrf(),
                )
                assert r_after.status_code in (401, 429)
            async with env.writers() as db:
                after_count = len((await db.execute(select(AuditLog))).scalars().all())
            assert after_count == 21

        # Case B: Single-IP peer (20 x 401 + 180 x 429) also bounded <= 25 audit & <= 64 throttle.
        clock_b = _FakeClock()
        async with _auth_env(tmp_path / "single-ip", clock=clock_b) as env:
            statuses_b: list[int] = []
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for idx in range(200):
                    resp = await client.post(
                        f"{PREFIX}/auth/login",
                        json={
                            "username": f"ip-rot-{idx:03d}",
                            "password": _make_password("rot"),
                        },
                        headers=_csrf(),
                    )
                    assert resp.status_code in (401, 429)
                    statuses_b.append(resp.status_code)

            assert statuses_b.count(401) == IP_LIMIT
            assert statuses_b.count(429) == 200 - IP_LIMIT

            async with env.writers() as db:
                audit_rows = (await db.execute(select(AuditLog))).scalars().all()
                throttle_rows = (await db.execute(select(AuthThrottle))).scalars().all()
            assert len(audit_rows) <= 25
            assert len(audit_rows) == 20
            assert len(throttle_rows) <= 64

    async def test_session_only_routes_reject_bearer_tokens_with_403_session_required(
        self, tmp_path: Path
    ) -> None:
        """Bearer tokens are refused with 403 session_required on all 4 session-only auth routes."""
        async with _auth_env(tmp_path) as env:
            admin, pw = await _add_user(env.writers, username="admin", role="admin")
            async with write(env.writers) as db:
                _, raw_token = create_personal_token(db, admin, name="adm-cli", role="admin")
            bearer = {"Authorization": f"Bearer {raw_token}"}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for method, path, body in (
                    ("GET", f"{PREFIX}/auth/session", None),
                    ("POST", f"{PREFIX}/auth/logout", None),
                    (
                        "PUT",
                        f"{PREFIX}/auth/password",
                        {"current_password": pw, "new_password": _make_password("new")},
                    ),
                    (
                        "POST",
                        f"{PREFIX}/auth/tokens",
                        {"name": "nested", "role": "viewer"},
                    ),
                ):
                    resp = await client.request(method, path, json=body, headers=bearer)
                    assert (resp.status_code, resp.json()["code"]) == (403, "session_required"), (
                        method,
                        path,
                    )

    async def test_sessions_list_and_revoke_ownership_admin_station_and_bus(
        self, tmp_path: Path
    ) -> None:
        """GET/DELETE /auth/sessions enforces ownership, admin override, station list, and bus."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            admin, admin_pw = await _add_user(
                env.writers, username="admin", role="admin", now=clock.utc()
            )
            alice, alice_pw = await _add_user(
                env.writers, username="alice", role="viewer", now=clock.utc()
            )
            bob, bob_pw = await _add_user(
                env.writers, username="bob", role="viewer", now=clock.utc()
            )
            fleet_token = await issue_fleet_agent_token(
                env.writers, tmp_path / "fleet-agent.token", now=clock.utc()
            )

            async with write(env.writers) as db:
                # Seed an expired session for alice that must not appear in active list.
                expired_ts = clock.utc() - timedelta(days=40)
                create_session(db, alice, now=expired_ts)
                _, alice_token = create_personal_token(
                    db, alice, name="alice-cli", role="viewer", now=clock.utc()
                )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_a1, alice_s1_tok, _ = await _login_client(
                    client, username="alice", password=alice_pw
                )
                alice_s1_id = r_a1.json()["id"]
                client.cookies.clear()

                r_a2, alice_s2_tok, _ = await _login_client(
                    client, username="alice", password=alice_pw
                )
                alice_s2_id = r_a2.json()["id"]
                client.cookies.clear()

                r_bob, bob_s_tok, _ = await _login_client(client, username="bob", password=bob_pw)
                bob_s_id = r_bob.json()["id"]
                client.cookies.clear()

                _, admin_s_tok, _ = await _login_client(client, username="admin", password=admin_pw)
                client.cookies.clear()

                # Alice sees her 2 active sessions (expired omitted), s1 marked current.
                list_a = await client.get(
                    f"{PREFIX}/auth/sessions",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={alice_s1_tok}"},
                )
                assert list_a.status_code == 200
                items_a = list_a.json()["items"]
                assert {item["id"] for item in items_a} == {alice_s1_id, alice_s2_id}
                assert {item["id"]: item["current"] for item in items_a} == {
                    alice_s1_id: True,
                    alice_s2_id: False,
                }
                assert list_a.json()["next_cursor"] is None

                # Personal token sees user's sessions with current=False on all.
                list_tok = await client.get(
                    f"{PREFIX}/auth/sessions",
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                assert list_tok.status_code == 200
                assert all(item["current"] is False for item in list_tok.json()["items"])

                # Station token gets items=[].
                list_station = await client.get(
                    f"{PREFIX}/auth/sessions",
                    headers={"Authorization": f"Bearer {fleet_token}"},
                )
                assert list_station.status_code == 200
                assert list_station.json() == {"items": [], "next_cursor": None}

                # Non-admin Alice targeting Bob's session -> 404 not_found; Bob's session intact!
                r_cross = await client.delete(
                    f"{PREFIX}/auth/sessions/{bob_s_id}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={alice_s1_tok}"),
                )
                assert (r_cross.status_code, r_cross.json()["code"]) == (404, "not_found")
                bob_check = await client.get(
                    f"{PREFIX}/auth/session",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={bob_s_tok}"},
                )
                assert bob_check.status_code == 200

                # Alice revokes her own other session s2 -> 204 + bus notified + s2 invalid.
                s2_principal = Principal(
                    kind="session",
                    role="viewer",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=uuid.UUID(alice_s2_id),
                )
                async with env.app.state.revocation_bus.subscribe(s2_principal) as q_s2:
                    r_del_own = await client.delete(
                        f"{PREFIX}/auth/sessions/{alice_s2_id}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={alice_s1_tok}"),
                    )
                    assert r_del_own.status_code == 204
                    assert q_s2.get_nowait().session_id == uuid.UUID(alice_s2_id)

                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={alice_s2_tok}"},
                    )
                ).status_code == 401

                # Admin revokes Bob's session -> 204 + bus notified + Bob invalid.
                bob_principal = Principal(
                    kind="session",
                    role="viewer",
                    owner_type="user",
                    user_id=bob.id,
                    username=bob.username,
                    session_id=uuid.UUID(bob_s_id),
                )
                async with env.app.state.revocation_bus.subscribe(bob_principal) as q_bob:
                    r_admin_del = await client.delete(
                        f"{PREFIX}/auth/sessions/{bob_s_id}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_s_tok}"),
                    )
                    assert r_admin_del.status_code == 204
                    assert q_bob.get_nowait().session_id == uuid.UUID(bob_s_id)

                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={bob_s_tok}"},
                    )
                ).status_code == 401

                # Unknown session UUID -> 404.
                r_missing = await client.delete(
                    f"{PREFIX}/auth/sessions/{uuid.uuid4()}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_s_tok}"),
                )
                assert (r_missing.status_code, r_missing.json()["code"]) == (404, "not_found")
                assert admin.id != alice.id

            async with env.writers() as db:
                revoked_audits = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == "auth.session_revoked")
                        )
                    )
                    .scalars()
                    .all()
                )
            by_target = {row.target_id: row for row in revoked_audits}
            assert set(by_target) == {alice_s2_id, bob_s_id}
            assert by_target[alice_s2_id].actor_id == str(alice.id)
            assert by_target[alice_s2_id].outcome == "success"
            assert by_target[bob_s_id].actor_id == str(admin.id)
            assert by_target[bob_s_id].changes == {"target_user_id": str(bob.id)}

    @pytest.mark.parametrize(
        ("base_url", "expect_https"),
        [
            pytest.param("http://station.local", False, id="http"),
            pytest.param("https://station.local", True, id="https"),
        ],
    )
    async def test_delete_own_current_session_clears_scheme_matched_cookie(
        self, tmp_path: Path, base_url: str, expect_https: bool
    ) -> None:
        """DELETE /auth/sessions/{current_id} clears the scheme-matched session cookie."""
        cookie_name = HTTPS_SESSION_COOKIE_NAME if expect_https else HTTP_SESSION_COOKIE_NAME
        async with _auth_env(tmp_path) as env:
            _, pw = await _add_user(env.writers, username="self-rev", role="viewer")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url=base_url
            ) as client:
                r_login, sess_tok, _ = await _login_client(client, username="self-rev", password=pw)
                sess_id = r_login.json()["id"]
                client.cookies.clear()

                r_del = await client.delete(
                    f"{PREFIX}/auth/sessions/{sess_id}",
                    headers=_csrf(Cookie=f"{cookie_name}={sess_tok}"),
                )
                assert r_del.status_code == 204
                cleared = _parse_set_cookies(r_del)
                assert cookie_name in cleared
                assert cleared[cookie_name].get("max-age") == "0"
                if expect_https:
                    assert cleared[cookie_name].get("secure") == "True"
                else:
                    assert "secure" not in cleared[cookie_name]

    async def test_login_503_auth_busy_rolls_back_unjudged_throttle_lease(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """503 auth_busy during Argon2id rolls back the unjudged throttle slot."""
        import silvasonic.api.routes.auth as auth_route
        from silvasonic.apikit.problems import ApiError

        async def _busy_verify(_stored: str, _candidate: str) -> bool:
            raise ApiError(503, "auth_busy", "Busy", headers={"Retry-After": "2"})

        monkeypatch.setattr(auth_route, "verify_password", _busy_verify)

        async with _auth_env(tmp_path) as env:
            _, pw = await _add_user(env.writers, username="busy-u", role="viewer")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_busy = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "busy-u", "password": pw},
                    headers=_csrf(),
                )
            assert (r_busy.status_code, r_busy.json()["code"]) == (503, "auth_busy")
            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []

    async def test_login_503_on_final_write_rolls_back_throttle_lease_and_preserves_device(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: 503 database_busy on final sign-in write rolls back lease and preserves device."""
        import silvasonic.api.routes.auth as auth_route
        from silvasonic.apikit.problems import ApiError

        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            _, pw = await _add_user(env.writers, username="alice", role="viewer", now=clock.utc())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, _, device_cookie = await _login_client(client, username="alice", password=pw)
                client.cookies.clear()

                @contextlib.asynccontextmanager
                async def _busy_write(
                    _factory: async_sessionmaker[AsyncSession],
                ) -> AsyncGenerator[AsyncSession]:
                    raise ApiError(
                        503,
                        "database_busy",
                        "The station database stayed locked; try again.",
                        headers={"Retry-After": "5"},
                    )
                    yield  # pragma: no cover

                monkeypatch.setattr(auth_route, "write", _busy_write)

                # Ten right passwords hitting 503 database_busy must not delete the trusted device.
                for _ in range(TRUSTED_DEVICE_MAX_FAILURES):
                    r_503 = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": pw},
                        headers=_csrf(Cookie=f"{DEVICE_COOKIE_NAME}={device_cookie}"),
                    )
                    assert (r_503.status_code, r_503.json()["code"]) == (503, "database_busy")

                async with env.writers() as db:
                    dev_row = await db.get(TrustedDevice, hash_token(device_cookie))
                    assert dev_row is not None
                    assert dev_row.failed_attempts == 0

                # Untrusted right passwords hitting 503 must not consume account/ip buckets.
                for _ in range(2):
                    r_untrusted = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": pw},
                        headers=_csrf(),
                    )
                    assert (r_untrusted.status_code, r_untrusted.json()["code"]) == (
                        503,
                        "database_busy",
                    )

                async with env.writers() as db:
                    assert (await db.execute(select(AuthThrottle))).scalars().all() == []

                # Best-effort rollback: if rollback itself raises 503, still answer 503 + log warn.
                async def _busy_rollback(*_args: Any, **_kwargs: Any) -> None:
                    raise ApiError(503, "database_busy", "Still locked")

                monkeypatch.setattr(auth_route, "rollback_unjudged_throttle_lease", _busy_rollback)
                with structlog.testing.capture_logs() as captured_logs:
                    r_both_busy = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": pw},
                        headers=_csrf(),
                    )
                assert (r_both_busy.status_code, r_both_busy.json()["code"]) == (
                    503,
                    "database_busy",
                )
                assert any(
                    entry.get("event") == "auth.login_lease_rollback_failed"
                    for entry in captured_logs
                )


@pytest.mark.integration
class TestPasswordAndTokenRoutes:
    """``PUT /auth/password``, ``GET/POST /auth/tokens``, ``DELETE /auth/tokens/{id}`` (R3)."""

    async def test_password_change_revokes_other_sessions_tokens_devices_and_publishes_bus(
        self, tmp_path: Path
    ) -> None:
        """PUT /auth/password keeps current session, revokes others/tokens/devices, notifies bus."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            alice, old_pw = await _add_user(
                env.writers, username="alice", role="operator", now=clock.utc()
            )
            bob, bob_pw = await _add_user(
                env.writers, username="bob", role="viewer", now=clock.utc()
            )
            fleet_token = await issue_fleet_agent_token(
                env.writers, tmp_path / "fleet.token", now=clock.utc()
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_s1, s1_tok, dev_cookie = await _login_client(
                    client, username="alice", password=old_pw
                )
                s1_id = uuid.UUID(r_s1.json()["id"])
                client.cookies.clear()

                r_s2, s2_tok, _ = await _login_client(client, username="alice", password=old_pw)
                s2_id = uuid.UUID(r_s2.json()["id"])
                client.cookies.clear()

                r_bob, bob_tok, _ = await _login_client(client, username="bob", password=bob_pw)
                bob_s_id = uuid.UUID(r_bob.json()["id"])
                client.cookies.clear()

                # Create 2 personal tokens (full and read-only) for Alice.
                r_t1 = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "script-full", "role": "operator"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                )
                assert r_t1.status_code == 201
                t1_id = uuid.UUID(r_t1.json()["id"])
                t1_secret = r_t1.json()["token"]

                r_t2 = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "script-ro", "role": "operator", "scopes": ["read"]},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                )
                assert r_t2.status_code == 201
                t2_secret = r_t2.json()["token"]

                p_s1 = Principal(
                    kind="session",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=s1_id,
                )
                p_s2 = Principal(
                    kind="session",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=s2_id,
                )
                p_t1 = Principal(
                    kind="token",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    token_id=t1_id,
                    token_name="script-full",
                )
                p_bob = Principal(
                    kind="session",
                    role="viewer",
                    owner_type="user",
                    user_id=bob.id,
                    username=bob.username,
                    session_id=bob_s_id,
                )

                new_pw = _make_password("changed")
                bus = env.app.state.revocation_bus
                async with (
                    bus.subscribe(p_s1) as q_s1,
                    bus.subscribe(p_s2) as q_s2,
                    bus.subscribe(p_t1) as q_t1,
                    bus.subscribe(p_bob) as q_bob,
                ):
                    r_chg = await client.put(
                        f"{PREFIX}/auth/password",
                        json={"current_password": old_pw, "new_password": new_pw},
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                    )
                    assert r_chg.status_code == 204
                    assert r_chg.content == b""

                    # Current session and Bob are NOT notified; other session & personal token ARE.
                    assert q_s1.empty()
                    assert q_bob.empty()
                    assert q_s2.get_nowait().session_id == s2_id
                    assert q_t1.get_nowait().token_id == t1_id

                # Current session still valid; other session and BOTH personal tokens are 401!
                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"},
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={s2_tok}"},
                    )
                ).status_code == 401
                for revoked_tok in (t1_secret, t2_secret):
                    assert (
                        await client.get(
                            f"{PREFIX}/auth/sessions",
                            headers={"Authorization": f"Bearer {revoked_tok}"},
                        )
                    ).status_code == 401

                # Station fleet-agent token and Bob's session remain valid.
                assert (
                    await client.get(
                        f"{PREFIX}/auth/sessions",
                        headers={"Authorization": f"Bearer {fleet_token}"},
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={bob_tok}"},
                    )
                ).status_code == 200

                # Trusted devices of Alice were revoked.
                async with env.writers() as db:
                    assert await db.get(TrustedDevice, hash_token(dev_cookie)) is None

                # Old password fails login, new password succeeds.
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": old_pw},
                        headers=_csrf(),
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "alice", "password": new_pw},
                        headers=_csrf(),
                    )
                ).status_code == 200

    async def test_password_change_publishes_revocations_and_returns_204_when_lease_release_busy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: once password change commits, a 503 lease release still publishes and returns 204."""
        import silvasonic.api.routes.auth as auth_route
        from silvasonic.apikit.problems import ApiError

        async def _busy_release(*_args: Any, **_kwargs: Any) -> None:
            raise ApiError(
                503,
                "database_busy",
                "The station database stayed locked; try again.",
                headers={"Retry-After": "5"},
            )

        monkeypatch.setattr(auth_route, "release_throttle_lease", _busy_release)
        clock = _FakeClock()

        async with _auth_env(tmp_path, clock=clock) as env:
            alice, old_pw = await _add_user(
                env.writers, username="alice", role="operator", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_s1, s1_tok, _ = await _login_client(client, username="alice", password=old_pw)
                s1_id = uuid.UUID(r_s1.json()["id"])
                client.cookies.clear()

                r_s2, _, _ = await _login_client(client, username="alice", password=old_pw)
                s2_id = uuid.UUID(r_s2.json()["id"])
                client.cookies.clear()

                r_tok = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "m1-tok", "role": "operator"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                )
                assert r_tok.status_code == 201
                t1_id = uuid.UUID(r_tok.json()["id"])

                p_s1 = Principal(
                    kind="session",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=s1_id,
                )
                p_s2 = Principal(
                    kind="session",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=s2_id,
                )
                p_t1 = Principal(
                    kind="token",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    token_id=t1_id,
                    token_name="m1-tok",
                )

                new_pw = _make_password("m1-changed")
                bus = env.app.state.revocation_bus
                with structlog.testing.capture_logs() as captured_logs:
                    async with (
                        bus.subscribe(p_s1) as q_s1,
                        bus.subscribe(p_s2) as q_s2,
                        bus.subscribe(p_t1) as q_t1,
                    ):
                        r_chg = await client.put(
                            f"{PREFIX}/auth/password",
                            json={"current_password": old_pw, "new_password": new_pw},
                            headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                        )
                        assert r_chg.status_code == 204
                        assert r_chg.content == b""
                        assert q_s1.empty()
                        assert q_s2.get_nowait().session_id == s2_id
                        assert q_t1.get_nowait().token_id == t1_id

                assert any(
                    entry.get("event") == "auth.password_change_lease_release_failed"
                    for entry in captured_logs
                )

    async def test_password_change_notifies_session_swapped_during_argon2_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: a session swap (S2 ends, S3 starts) during Argon2 still notifies S3 on the bus."""
        import silvasonic.api.auth.credentials as creds_mod

        orig_hash = creds_mod.hash_password
        clock = _FakeClock()

        async with _auth_env(tmp_path, clock=clock) as env:
            alice, old_pw = await _add_user(
                env.writers, username="alice", role="operator", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_s1, s1_tok, _ = await _login_client(client, username="alice", password=old_pw)
                s1_id = uuid.UUID(r_s1.json()["id"])
                client.cookies.clear()

                r_s2, _, _ = await _login_client(client, username="alice", password=old_pw)
                s2_id = uuid.UUID(r_s2.json()["id"])
                client.cookies.clear()

                s3_holder: list[uuid.UUID] = []
                t3_holder: list[uuid.UUID] = []
                q_s3_holder: list[Any] = []
                q_t3_holder: list[Any] = []
                bus = env.app.state.revocation_bus

                async def _hash_with_session_swap(password: str) -> str:
                    digest = await orig_hash(password)
                    async with write(env.writers) as db:
                        old_sess = await db.get(AuthSession, s2_id)
                        assert old_sess is not None
                        await db.delete(old_sess)
                        s3_row, _ = create_session(db, alice, now=clock.utc())
                        t3_row, _ = create_personal_token(
                            db, alice, name="concurrent-tok", role="operator", now=clock.utc()
                        )
                        s3_id = s3_row.id
                        t3_id = t3_row.id
                    s3_holder.append(s3_id)
                    t3_holder.append(t3_id)
                    p_s3 = Principal(
                        kind="session",
                        role="operator",
                        owner_type="user",
                        user_id=alice.id,
                        username=alice.username,
                        session_id=s3_id,
                    )
                    p_t3 = Principal(
                        kind="token",
                        role="operator",
                        owner_type="user",
                        user_id=alice.id,
                        username=alice.username,
                        token_id=t3_id,
                        token_name="concurrent-tok",
                    )
                    sub_ctx = bus.subscribe(p_s3)
                    q_s3 = await sub_ctx.__aenter__()
                    q_s3_holder.append((sub_ctx, q_s3))
                    tok_ctx = bus.subscribe(p_t3)
                    q_t3 = await tok_ctx.__aenter__()
                    q_t3_holder.append((tok_ctx, q_t3))
                    return digest

                monkeypatch.setattr(creds_mod, "hash_password", _hash_with_session_swap)

                p_s1 = Principal(
                    kind="session",
                    role="operator",
                    owner_type="user",
                    user_id=alice.id,
                    username=alice.username,
                    session_id=s1_id,
                )
                try:
                    async with bus.subscribe(p_s1) as q_s1:
                        r_chg = await client.put(
                            f"{PREFIX}/auth/password",
                            json={
                                "current_password": old_pw,
                                "new_password": _make_password("l2-swap"),
                            },
                            headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                        )
                        assert r_chg.status_code == 204
                        assert len(s3_holder) == 1
                        assert len(t3_holder) == 1
                        s3_id = s3_holder[0]
                        t3_id = t3_holder[0]
                        _, q_s3 = q_s3_holder[0]
                        _, q_t3 = q_t3_holder[0]
                        assert q_s1.empty()
                        assert not q_s3.empty(), "Swapped session S3 never received revocation"
                        assert q_s3.get_nowait().session_id == s3_id
                        assert not q_t3.empty(), "Concurrent token T3 never received revocation"
                        assert q_t3.get_nowait().token_id == t3_id
                finally:
                    for sub_ctx, _ in (*q_s3_holder, *q_t3_holder):
                        await sub_ctx.__aexit__(None, None, None)

    async def test_password_change_wrong_current_password_counts_in_account_bucket_l8(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Wrong current password counts in account bucket, hits 429, writes _failed audit (L-8)."""
        import silvasonic.api.auth.credentials as creds_mod

        clock = _FakeClock()
        verify_calls = 0
        orig_verify = creds_mod.verify_password

        async def _spy_verify(stored: str, candidate: str) -> bool:
            nonlocal verify_calls
            verify_calls += 1
            return await orig_verify(stored, candidate)

        monkeypatch.setattr(creds_mod, "verify_password", _spy_verify)

        async with _auth_env(tmp_path, clock=clock) as env:
            _, alice_pw = await _add_user(
                env.writers, username="alice", role="viewer", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, sess_tok, dev_cookie = await _login_client(
                    client, username="alice", password=alice_pw
                )
                client.cookies.clear()
                auth_cookie = (
                    f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}; {DEVICE_COOKIE_NAME}={dev_cookie}"
                )

                # 10 wrong current passwords count in account bucket even with trusted device.
                for _ in range(ACCOUNT_LIMIT):
                    r = await client.put(
                        f"{PREFIX}/auth/password",
                        json={
                            "current_password": _make_password("wrong-cur"),
                            "new_password": _make_password("next"),
                        },
                        headers=_csrf(Cookie=auth_cookie),
                    )
                    assert (r.status_code, r.json()["code"]) == (401, "invalid_credentials")
                assert verify_calls == ACCOUNT_LIMIT

                # 11th attempt (even with correct password!) -> 429 BEFORE Argon2id!
                r_429 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": _make_password("next")},
                    headers=_csrf(Cookie=auth_cookie),
                )
                assert (r_429.status_code, r_429.json()["code"]) == (429, "rate_limited")
                assert int(r_429.headers["retry-after"]) >= 1
                assert verify_calls == ACCOUNT_LIMIT

                # Untrusted login for alice shares the same account bucket -> also 429!
                r_login_429 = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "alice", "password": alice_pw},
                    headers=_csrf(),
                )
                assert (r_login_429.status_code, r_login_429.json()["code"]) == (
                    429,
                    "rate_limited",
                )

                # Refusal rows end in _failed and match the shared refusal classifier.
                async with env.writers() as db:
                    pw_failures = (
                        (
                            await db.execute(
                                select(AuditLog).where(
                                    AuditLog.action == "auth.password_change_failed"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    acct_throttle = await db.get(AuthThrottle, hash_token("account:alice"))
                assert len(pw_failures) >= ACCOUNT_LIMIT
                assert all(r.action.endswith("_failed") for r in pw_failures)
                assert all(is_refusal_audit_action(r.action) for r in pw_failures)
                assert acct_throttle is not None
                assert len(acct_throttle.failure_timestamps) == ACCOUNT_LIMIT

                # Advance clock past 15 min -> weak new password gives 422 without consuming
                # a failure slot, then valid change succeeds (204).
                clock.advance(seconds=THROTTLE_WINDOW.total_seconds() + 1.0)
                r_422 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": "password1234"},
                    headers=_csrf(Cookie=auth_cookie),
                )
                assert (r_422.status_code, r_422.json()["code"]) == (422, "validation_failed")

                r_ok = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": _make_password("final")},
                    headers=_csrf(Cookie=auth_cookie),
                )
                assert r_ok.status_code == 204

    async def test_password_change_throttle_slot_release_and_rollback_on_422_and_503(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: PUT /auth/password rolls back throttle on 422/503 and releases on 204 success."""
        import silvasonic.api.auth.credentials as creds_mod
        from silvasonic.apikit.problems import ApiError

        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            _, alice_pw = await _add_user(
                env.writers, username="alice", role="viewer", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, sess_tok, _ = await _login_client(client, username="alice", password=alice_pw)
                client.cookies.clear()
                cookie_hdr = f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"

                # 1. Policy-rejected new password (422) rolls back the throttle slot.
                r_422 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": "password1234"},
                    headers=_csrf(Cookie=cookie_hdr),
                )
                assert (r_422.status_code, r_422.json()["code"]) == (422, "validation_failed")
                async with env.writers() as db:
                    assert (await db.execute(select(AuthThrottle))).scalars().all() == []

                # 2. 503 auth_busy during Argon2id rolls back the throttle slot.
                orig_verify = creds_mod.verify_password

                async def _busy_verify(_stored: str, _candidate: str) -> bool:
                    raise ApiError(503, "auth_busy", "Busy", headers={"Retry-After": "2"})

                monkeypatch.setattr(creds_mod, "verify_password", _busy_verify)
                r_503 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": _make_password("next")},
                    headers=_csrf(Cookie=cookie_hdr),
                )
                assert (r_503.status_code, r_503.json()["code"]) == (503, "auth_busy")
                async with env.writers() as db:
                    assert (await db.execute(select(AuthThrottle))).scalars().all() == []

                # 3. Valid password change (204) releases the throttle slot cleanly.
                monkeypatch.setattr(creds_mod, "verify_password", orig_verify)
                r_204 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": alice_pw, "new_password": _make_password("done")},
                    headers=_csrf(Cookie=cookie_hdr),
                )
                assert r_204.status_code == 204
                async with env.writers() as db:
                    assert (await db.execute(select(AuthThrottle))).scalars().all() == []

    async def test_tokens_create_list_scopes_owner_id_and_revoke(self, tmp_path: Path) -> None:
        """Tokens enforce role ceiling, B1-F12 scopes, owner_id, and 403/404 revocation rules."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            admin, admin_pw = await _add_user(
                env.writers, username="admin", role="admin", now=clock.utc()
            )
            operator, op_pw = await _add_user(
                env.writers, username="operator", role="operator", now=clock.utc()
            )
            fleet_secret = await issue_fleet_agent_token(
                env.writers, tmp_path / "fleet.token", now=clock.utc()
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, admin_sess, _ = await _login_client(client, username="admin", password=admin_pw)
                client.cookies.clear()
                _, op_sess, _ = await _login_client(client, username="operator", password=op_pw)
                client.cookies.clear()

                # Role ceiling: operator cannot mint admin token.
                r_ceil = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "too-high", "role": "admin"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"),
                )
                assert (r_ceil.status_code, r_ceil.json()["code"]) == (403, "forbidden")

                # Invalid scopes & past expiry -> 422.
                for bad_body in (
                    {"name": "empty-scopes", "role": "viewer", "scopes": []},
                    {"name": "bad-scope", "role": "viewer", "scopes": ["write"]},
                    {
                        "name": "past-exp",
                        "role": "viewer",
                        "expires_at": (clock.utc() - timedelta(hours=1)).isoformat(),
                    },
                ):
                    r_422 = await client.post(
                        f"{PREFIX}/auth/tokens",
                        json=bad_body,
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"),
                    )
                    assert (r_422.status_code, r_422.json()["code"]) == (422, "validation_failed")

                # Operator creates full token and read-only token (B1-F12); owner_id == operator.id.
                future_exp = (clock.utc() + timedelta(days=7)).isoformat()
                r_op_full = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "op-full", "role": "operator", "expires_at": future_exp},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"),
                )
                assert r_op_full.status_code == 201, r_op_full.text
                op_full_data = r_op_full.json()
                assert op_full_data["owner_id"] == str(operator.id)
                assert op_full_data["scopes"] is None
                assert op_full_data["token"].startswith("sst_")
                assert op_full_data["token_prefix"] == op_full_data["token"][:8]

                r_op_ro = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "op-ro", "role": "operator", "scopes": ["read"]},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"),
                )
                assert r_op_ro.status_code == 201, r_op_ro.text
                op_ro_data = r_op_ro.json()
                assert op_ro_data["owner_id"] == str(operator.id)
                assert op_ro_data["scopes"] == ["read"]

                # Admin creates a personal token; owner_id == admin.id.
                r_adm_tok = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "adm-tok", "role": "admin"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"),
                )
                assert r_adm_tok.status_code == 201
                adm_tok_data = r_adm_tok.json()
                assert adm_tok_data["owner_id"] == str(admin.id)

                # B1-F12: read-only token reads (200) but is refused on DELETE (403 forbidden)!
                r_ro_get = await client.get(
                    f"{PREFIX}/auth/tokens",
                    headers={"Authorization": f"Bearer {op_ro_data['token']}"},
                )
                assert r_ro_get.status_code == 200
                r_ro_del = await client.delete(
                    f"{PREFIX}/auth/tokens/{op_full_data['id']}",
                    headers={"Authorization": f"Bearer {op_ro_data['token']}"},
                )
                assert (r_ro_del.status_code, r_ro_del.json()["code"]) == (403, "forbidden")

                # GET /auth/tokens (owner=me): operator sees only own tokens with owner_id.
                list_me = await client.get(
                    f"{PREFIX}/auth/tokens",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"},
                )
                assert list_me.status_code == 200
                me_items = list_me.json()["items"]
                assert {t["id"] for t in me_items} == {op_full_data["id"], op_ro_data["id"]}
                assert all(t["owner_id"] == str(operator.id) for t in me_items)

                # GET /auth/tokens?owner=all: non-admin refused 403; admin sees personal + station!
                list_all_op = await client.get(
                    f"{PREFIX}/auth/tokens",
                    params={"owner": "all"},
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"},
                )
                assert (list_all_op.status_code, list_all_op.json()["code"]) == (403, "forbidden")

                list_all_adm = await client.get(
                    f"{PREFIX}/auth/tokens",
                    params={"owner": "all"},
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"},
                )
                assert list_all_adm.status_code == 200
                all_items = list_all_adm.json()["items"]
                station_items = [t for t in all_items if t["owner_id"] is None]
                assert len(station_items) == 1
                station_tok = station_items[0]
                assert station_tok["name"] == "fleet-agent"
                assert station_tok["role"] == "viewer"
                assert station_tok["scopes"] == ["read"]
                assert {t["id"] for t in all_items} == {
                    op_full_data["id"],
                    op_ro_data["id"],
                    adm_tok_data["id"],
                    station_tok["id"],
                }

                # Station token calling GET /auth/tokens (me) -> empty; (all) -> 403.
                r_st_me = await client.get(
                    f"{PREFIX}/auth/tokens",
                    headers={"Authorization": f"Bearer {fleet_secret}"},
                )
                assert r_st_me.status_code == 200
                assert r_st_me.json() == {"items": [], "next_cursor": None}
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        params={"owner": "all"},
                        headers={"Authorization": f"Bearer {fleet_secret}"},
                    )
                ).status_code == 403

                # DELETE /auth/tokens/{id}: non-admin targeting admin's token -> 404 (not revoked).
                r_cross = await client.delete(
                    f"{PREFIX}/auth/tokens/{adm_tok_data['id']}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"),
                )
                assert (r_cross.status_code, r_cross.json()["code"]) == (404, "not_found")
                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {adm_tok_data['token']}"},
                    )
                ).status_code == 200

                # Station token CANNOT be revoked — even by admin (403 forbidden)!
                for sess_cookie in (admin_sess, op_sess):
                    r_st_del = await client.delete(
                        f"{PREFIX}/auth/tokens/{station_tok['id']}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_cookie}"),
                    )
                    assert (r_st_del.status_code, r_st_del.json()["code"]) == (403, "forbidden")
                assert (
                    await client.get(
                        f"{PREFIX}/auth/sessions",
                        headers={"Authorization": f"Bearer {fleet_secret}"},
                    )
                ).status_code == 200

                # Full personal token revokes own read-only token -> 204 + bus notified + 401 after.
                ro_principal = Principal(
                    kind="token",
                    role="operator",
                    owner_type="user",
                    user_id=operator.id,
                    username=operator.username,
                    token_id=uuid.UUID(op_ro_data["id"]),
                    token_name="op-ro",
                )
                async with env.app.state.revocation_bus.subscribe(ro_principal) as q_ro:
                    r_del_ro = await client.delete(
                        f"{PREFIX}/auth/tokens/{op_ro_data['id']}",
                        headers={"Authorization": f"Bearer {op_full_data['token']}"},
                    )
                    assert r_del_ro.status_code == 204
                    assert q_ro.get_nowait().token_id == uuid.UUID(op_ro_data["id"])

                assert (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        headers={"Authorization": f"Bearer {op_ro_data['token']}"},
                    )
                ).status_code == 401

                # Admin revokes operator's remaining token -> 204, unlisted, 404 on repeat.
                r_adm_del = await client.delete(
                    f"{PREFIX}/auth/tokens/{op_full_data['id']}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"),
                )
                assert r_adm_del.status_code == 204
                r_repeat = await client.delete(
                    f"{PREFIX}/auth/tokens/{op_full_data['id']}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"),
                )
                assert (r_repeat.status_code, r_repeat.json()["code"]) == (404, "not_found")

                after_me = await client.get(
                    f"{PREFIX}/auth/tokens",
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={op_sess}"},
                )
                assert after_me.json()["items"] == []

                # L3: revoked tokens are also excluded from GET /auth/tokens?owner=all.
                after_all = await client.get(
                    f"{PREFIX}/auth/tokens",
                    params={"owner": "all"},
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"},
                )
                assert after_all.status_code == 200
                assert {t["id"] for t in after_all.json()["items"]} == {
                    adm_tok_data["id"],
                    station_tok["id"],
                }

            # L3: assert exact audit rows for token create, revoke, and station-token 403 denial.
            async with env.writers() as db:
                audits = (await db.execute(select(AuditLog))).scalars().all()
            created_targets = {r.target_id: r for r in audits if r.action == "auth.token_created"}
            assert set(created_targets) == {
                op_full_data["id"],
                op_ro_data["id"],
                adm_tok_data["id"],
            }
            ro_changes = created_targets[op_ro_data["id"]].changes
            assert ro_changes is not None
            assert ro_changes["scopes"] == ["read"]
            assert all(r.outcome == "success" for r in created_targets.values())

            revoked_targets = {r.target_id: r for r in audits if r.action == "auth.token_revoked"}
            assert set(revoked_targets) == {op_ro_data["id"], op_full_data["id"]}
            assert revoked_targets[op_full_data["id"]].actor_id == str(admin.id)
            assert all(r.outcome == "success" for r in revoked_targets.values())

            station_delete_target = f"DELETE {PREFIX}/auth/tokens/{station_tok['id']}"
            station_denials = [
                r
                for r in audits
                if r.action == AUDIT_ACTION_DENIED and r.target_id == station_delete_target
            ]
            assert len(station_denials) == 2
            assert all(
                r.outcome == "denied"
                and r.changes == {"reason": "forbidden", "target_owner_type": "station"}
                for r in station_denials
            )

            # L3: role-ceiling 403 on POST /auth/tokens also records a denied audit row.
            ceiling_denials = [
                r
                for r in audits
                if r.action == AUDIT_ACTION_DENIED and r.target_id == f"POST {PREFIX}/auth/tokens"
            ]
            assert len(ceiling_denials) == 1
            assert ceiling_denials[0].actor_id == str(operator.id)
            assert ceiling_denials[0].outcome == "denied"
            assert ceiling_denials[0].changes == {
                "reason": "forbidden",
                "requested_role": "admin",
                "actual_role": "operator",
            }

    async def test_token_create_reverifies_session_and_user_under_write_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """POST /auth/tokens re-verifies session, active user, and live role under write lock."""
        import silvasonic.api.routes.auth as auth_route

        orig_write = auth_route.write

        async with _auth_env(tmp_path) as env:
            admin, admin_pw = await _add_user(env.writers, username="admin", role="admin")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_s1, s1_tok, _ = await _login_client(client, username="admin", password=admin_pw)
                s1_id = uuid.UUID(r_s1.json()["id"])
                client.cookies.clear()

                # Case A: Session revoked after resolve_principal, before write lock -> 401.
                @contextlib.asynccontextmanager
                async def _revoke_before_write(
                    factory: async_sessionmaker[AsyncSession],
                ) -> AsyncGenerator[AsyncSession]:
                    async with orig_write(factory) as pre_db:
                        row = await pre_db.get(AuthSession, s1_id)
                        if row is not None:
                            await pre_db.delete(row)
                    async with orig_write(factory) as db:
                        yield db

                monkeypatch.setattr(auth_route, "write", _revoke_before_write)
                r_revoked = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "race-revoked", "role": "viewer"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s1_tok}"),
                )
                assert (r_revoked.status_code, r_revoked.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

                # Case B: User demoted to viewer before write lock while minting admin token -> 403.
                monkeypatch.setattr(auth_route, "write", orig_write)
                _, s2_tok, _ = await _login_client(client, username="admin", password=admin_pw)
                client.cookies.clear()

                @contextlib.asynccontextmanager
                async def _demote_before_write(
                    factory: async_sessionmaker[AsyncSession],
                ) -> AsyncGenerator[AsyncSession]:
                    async with orig_write(factory) as pre_db:
                        u = await pre_db.get(User, admin.id)
                        assert u is not None
                        u.role = "viewer"
                    async with orig_write(factory) as db:
                        yield db

                monkeypatch.setattr(auth_route, "write", _demote_before_write)
                r_demoted = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "race-demoted", "role": "admin"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s2_tok}"),
                )
                assert (r_demoted.status_code, r_demoted.json()["code"]) == (403, "forbidden")

                # Case C (L3): Session expires after resolve_principal, before write lock -> 401.
                monkeypatch.setattr(auth_route, "write", orig_write)
                r_s3, s3_tok, _ = await _login_client(client, username="admin", password=admin_pw)
                s3_id = uuid.UUID(r_s3.json()["id"])
                client.cookies.clear()

                @contextlib.asynccontextmanager
                async def _expire_before_write(
                    factory: async_sessionmaker[AsyncSession],
                ) -> AsyncGenerator[AsyncSession]:
                    async with orig_write(factory) as pre_db:
                        row = await pre_db.get(AuthSession, s3_id)
                        assert row is not None
                        row.expires_at = env.clock.utc() - timedelta(seconds=1)
                    async with orig_write(factory) as db:
                        yield db

                monkeypatch.setattr(auth_route, "write", _expire_before_write)
                r_expired = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "race-expired", "role": "viewer"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s3_tok}"),
                )
                assert (r_expired.status_code, r_expired.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

                # Case D (L3): User deactivated after resolve_principal, before write lock -> 401.
                monkeypatch.setattr(auth_route, "write", orig_write)
                _, s4_tok, _ = await _login_client(client, username="admin", password=admin_pw)
                client.cookies.clear()

                @contextlib.asynccontextmanager
                async def _deactivate_before_write(
                    factory: async_sessionmaker[AsyncSession],
                ) -> AsyncGenerator[AsyncSession]:
                    async with orig_write(factory) as pre_db:
                        u = await pre_db.get(User, admin.id)
                        assert u is not None
                        u.active = False
                    async with orig_write(factory) as db:
                        yield db

                monkeypatch.setattr(auth_route, "write", _deactivate_before_write)
                r_inactive = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "race-inactive", "role": "viewer"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={s4_tok}"),
                )
                assert (r_inactive.status_code, r_inactive.json()["code"]) == (
                    401,
                    "unauthenticated",
                )

            async with env.writers() as db:
                assert (await db.execute(select(ApiToken))).scalars().all() == []

    async def test_token_create_rejects_utc_overflow_expiry_and_keeps_token_list_healthy(
        self, tmp_path: Path
    ) -> None:
        """M1: expires_at overflowing UTC year 1..9999 returns 422 and never breaks token reads."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            _, admin_pw = await _add_user(
                env.writers, username="admin", role="admin", now=clock.utc()
            )
            _, viewer_pw = await _add_user(
                env.writers, username="viewer", role="viewer", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, admin_sess, _ = await _login_client(client, username="admin", password=admin_pw)
                client.cookies.clear()
                _, viewer_sess, _ = await _login_client(
                    client, username="viewer", password=viewer_pw
                )
                client.cookies.clear()

                for bad_expiry in (
                    "9999-12-31T23:59:59-23:00",
                    "0001-01-01T00:00:00+23:00",
                ):
                    r_bad = await client.post(
                        f"{PREFIX}/auth/tokens",
                        json={
                            "name": "overflow-tok",
                            "role": "viewer",
                            "expires_at": bad_expiry,
                        },
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={viewer_sess}"),
                    )
                    assert r_bad.status_code == 422, (bad_expiry, r_bad.text)
                    assert r_bad.json()["code"] == "validation_failed"
                    assert any(
                        err.get("pointer") == "/expires_at" for err in r_bad.json()["errors"]
                    )

                # Valid max-year UTC expiry round-trips cleanly through list and revoke.
                r_max = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={
                        "name": "max-utc-tok",
                        "role": "viewer",
                        "expires_at": "9999-12-31T23:59:59Z",
                    },
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={viewer_sess}"),
                )
                assert r_max.status_code == 201, r_max.text
                max_id = r_max.json()["id"]

                r_all = await client.get(
                    f"{PREFIX}/auth/tokens",
                    params={"owner": "all"},
                    headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"},
                )
                assert r_all.status_code == 200, r_all.text
                assert [t["id"] for t in r_all.json()["items"]] == [max_id]

                r_del = await client.delete(
                    f"{PREFIX}/auth/tokens/{max_id}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={admin_sess}"),
                )
                assert r_del.status_code == 204

    async def test_route_denied_audit_uses_short_busy_timeout_and_restores_default(
        self, tmp_path: Path
    ) -> None:
        """L6: route-level 403 denied audit uses 50 ms busy_timeout and restores 5000 ms."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            _, viewer_pw = await _add_user(
                env.writers, username="viewer-u", role="viewer", now=clock.utc()
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                _, sess_tok, _ = await _login_client(
                    client, username="viewer-u", password=viewer_pw
                )
                client.cookies.clear()

                observed_timeouts: list[int] = []

                def _on_exec(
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
                            observed_timeouts.append(int(row[0]))
                        finally:
                            raw_cursor.close()

                event.listen(env.writer.sync_engine, "before_cursor_execute", _on_exec)
                try:
                    resp = await client.get(
                        f"{PREFIX}/auth/tokens",
                        params={"owner": "all"},
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"},
                    )
                finally:
                    event.remove(env.writer.sync_engine, "before_cursor_execute", _on_exec)

                assert (resp.status_code, resp.json()["code"]) == (403, "forbidden")
                assert observed_timeouts == [OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS]

            async with write(env.writers) as db:
                restored = int((await db.execute(text("PRAGMA busy_timeout"))).scalar_one())
            assert restored == BUSY_TIMEOUT_MS


@pytest.mark.integration
class TestRefusalAuditVocabularyAndInfoUnchanged:
    """M-6 refusal action predicate coverage (Addendum #6) and unguarded /info invariant."""

    async def test_all_route_refusal_actions_match_m6_predicate_and_prune_partition(
        self, tmp_path: Path
    ) -> None:
        """Every refusal action written by setup/auth routes matches M-6 predicate and SQL cap."""
        from silvasonic.api.routes.auth import (
            AUTH_OPERATIONAL_AUDIT_ACTIONS,
            AUTH_REFUSAL_AUDIT_ACTIONS,
        )
        from silvasonic.api.routes.setup import (
            SETUP_OPERATIONAL_AUDIT_ACTIONS,
            SETUP_REFUSAL_AUDIT_ACTIONS,
        )

        refusal_actions = AUTH_REFUSAL_AUDIT_ACTIONS | SETUP_REFUSAL_AUDIT_ACTIONS
        operational_actions = AUTH_OPERATIONAL_AUDIT_ACTIONS | SETUP_OPERATIONAL_AUDIT_ACTIONS
        assert refusal_actions
        assert operational_actions
        assert refusal_actions.isdisjoint(operational_actions)

        for action in refusal_actions:
            assert is_refusal_audit_action(action), f"Refusal action {action!r} not classified!"
        for action in operational_actions:
            assert not is_refusal_audit_action(action), (
                f"Operational action {action!r} misclassified as refusal!"
            )

        code_path = tmp_path / "setup.code"
        setup_code = create_setup_code_file(code_path)
        clock = _FakeClock()

        async with _auth_env(tmp_path, setup_code_path=code_path, clock=clock) as env:
            admin_pw = _make_password("m6-adm")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                # 1. Existing /api/v1/info stays unauthenticated with setup_required=False.
                r_info = await client.get(f"{PREFIX}/info")
                assert r_info.status_code == 200
                assert r_info.json()["setup_required"] is False
                assert r_info.json()["auth_methods"] == []

                # 2. Trigger setup refusal, then setup completion.
                assert (
                    await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                            "admin": {"username": "owner", "password": admin_pw},
                            "station": {"name": "M6 Station"},
                        },
                        headers=_csrf(),
                    )
                ).status_code == 401

                r_claim = await client.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": setup_code,
                        "admin": {"username": "owner", "password": admin_pw},
                        "station": {"name": "M6 Station"},
                    },
                    headers=_csrf(),
                )
                assert r_claim.status_code == 201
                client.cookies.clear()

                # 3. Trigger login/password refusals, 403 denials, and operational auth events.
                assert (
                    await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "owner", "password": _make_password("wrong")},
                        headers=_csrf(),
                    )
                ).status_code == 401

                r_login, sess_tok, _ = await _login_client(
                    client, username="owner", password=admin_pw
                )
                client.cookies.clear()
                _, sess2_tok, _ = await _login_client(client, username="owner", password=admin_pw)
                s2_id = (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={sess2_tok}"},
                    )
                ).json()["id"]
                client.cookies.clear()

                r_tok = await client.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "m6-tok", "role": "admin"},
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                )
                assert r_tok.status_code == 201
                tok_id = r_tok.json()["id"]
                tok_secret = r_tok.json()["token"]

                # Bearer token on session-only route -> 403 denied row.
                assert (
                    await client.get(
                        f"{PREFIX}/auth/session",
                        headers={"Authorization": f"Bearer {tok_secret}"},
                    )
                ).status_code == 403

                # Station token delete refusal -> 403 denied row.
                await issue_fleet_agent_token(
                    env.writers, tmp_path / "fleet.token", now=clock.utc()
                )
                all_toks = (
                    await client.get(
                        f"{PREFIX}/auth/tokens",
                        params={"owner": "all"},
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"},
                    )
                ).json()["items"]
                station_id = next(t["id"] for t in all_toks if t["owner_id"] is None)
                assert (
                    await client.delete(
                        f"{PREFIX}/auth/tokens/{station_id}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 403

                # Wrong current password -> auth.password_change_failed row.
                assert (
                    await client.put(
                        f"{PREFIX}/auth/password",
                        json={
                            "current_password": _make_password("wrong-cur"),
                            "new_password": _make_password("new-pw"),
                        },
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 401

                # Operational revoke, password change, logout.
                assert (
                    await client.delete(
                        f"{PREFIX}/auth/tokens/{tok_id}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 204
                assert (
                    await client.delete(
                        f"{PREFIX}/auth/sessions/{s2_id}",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 204
                assert (
                    await client.put(
                        f"{PREFIX}/auth/password",
                        json={
                            "current_password": admin_pw,
                            "new_password": _make_password("rotated"),
                        },
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 204
                assert (
                    await client.post(
                        f"{PREFIX}/auth/logout",
                        headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={sess_tok}"),
                    )
                ).status_code == 204
                assert r_login.status_code == 200

            async with env.writers() as db:
                all_rows = (await db.execute(select(AuditLog))).scalars().all()
                sql_refusal_ids = {
                    r.id
                    for r in (
                        await db.execute(select(AuditLog).where(audit_refusal_clause()))
                    ).scalars()
                }

            declared_all = refusal_actions | operational_actions
            observed_actions = {r.action for r in all_rows}
            expected_exercised = declared_all - {"setup.failed"}
            assert observed_actions == expected_exercised, (
                f"Expected exact audit actions {sorted(expected_exercised)}, "
                f"observed {sorted(observed_actions)}"
            )
            denied_targets = {r.target_id for r in all_rows if r.action == AUDIT_ACTION_DENIED}
            assert f"GET {PREFIX}/auth/session" in denied_targets
            assert f"DELETE {PREFIX}/auth/tokens/{station_id}" in denied_targets

            for row in all_rows:
                if row.outcome in ("failed", "denied"):
                    assert is_refusal_audit_action(row.action), row.action
                    assert row.id in sql_refusal_ids, row.action
                else:
                    assert not is_refusal_audit_action(row.action), row.action
                    assert row.id not in sql_refusal_ids, row.action

            # M-6 partition proof: tight refusal cap prunes refusals while keeping operational rows.
            op_count_before = sum(1 for r in all_rows if r.outcome == "success")
            refusal_count_before = sum(1 for r in all_rows if r.outcome in ("failed", "denied"))
            assert refusal_count_before >= 4

            prune_res = await prune_auth_row_caps(
                env.writers,
                audit_max_rows=100,
                audit_refusal_max_rows=2,
                batch_pause_s=0.0,
            )
            assert prune_res.audit_cap_deleted == 0
            assert prune_res.audit_refusal_cap_deleted == refusal_count_before - 2

            async with env.writers() as db:
                remaining = (await db.execute(select(AuditLog))).scalars().all()
            assert sum(1 for r in remaining if r.outcome == "success") == op_count_before
            assert sum(1 for r in remaining if r.outcome in ("failed", "denied")) == 2


@pytest.mark.integration
class TestSetup422AndAuditWarningRateLimit:
    """Red-first regression tests for a1h review findings L1 and L3."""

    async def test_setup_right_code_with_422_returns_throttle_slot_while_wrong_code_counts(
        self, tmp_path: Path
    ) -> None:
        """L1: POST /setup with the right code and a 422 body leaves auth_throttle empty."""
        code_path = tmp_path / "setup.code"
        setup_code = create_setup_code_file(code_path)
        username = "station-owner"
        # 16 repeated chars: passes Pydantic min_length=12 and hits policy 422 in claim_station.
        policy_refused_pw = "z" * 16

        async with (
            _auth_env(tmp_path / "right-code", setup_code_path=code_path) as env,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client,
        ):
            r_422 = await client.post(
                f"{PREFIX}/setup",
                json={
                    "setup_code": setup_code,
                    "admin": {"username": username, "password": policy_refused_pw},
                    "station": {"name": "Site"},
                },
                headers=_csrf(),
            )
            assert (r_422.status_code, r_422.json()["code"]) == (422, "validation_failed")

            async with env.writers() as db:
                assert (await db.execute(select(AuthThrottle))).scalars().all() == []

            # Repeated 422s with the right code never exhaust the 20/IP setup throttle.
            for _ in range(SETUP_IP_LIMIT):
                r_again = await client.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": setup_code,
                        "admin": {"username": username, "password": policy_refused_pw},
                        "station": {"name": "Site"},
                    },
                    headers=_csrf(),
                )
                assert r_again.status_code == 422

            r_ok = await client.post(
                f"{PREFIX}/setup",
                json={
                    "setup_code": setup_code,
                    "admin": {"username": username, "password": _make_password("strong")},
                    "station": {"name": "Site"},
                },
                headers=_csrf(),
            )
            assert r_ok.status_code == 201

        # Wrong setup code with the same body still returns 401 and consumes a throttle slot.
        code_path_2 = tmp_path / "setup-wrong.code"
        create_setup_code_file(code_path_2)
        async with (
            _auth_env(tmp_path / "wrong-code", setup_code_path=code_path_2) as env2,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env2.app), base_url="http://station.local"
            ) as client2,
        ):
            r_401 = await client2.post(
                f"{PREFIX}/setup",
                json={
                    "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                    "admin": {"username": username, "password": policy_refused_pw},
                    "station": {"name": "Site"},
                },
                headers=_csrf(),
            )
            assert (r_401.status_code, r_401.json()["code"]) == (401, "invalid_credentials")
            async with env2.writers() as db:
                rows = (await db.execute(select(AuthThrottle))).scalars().all()
            assert len(rows) > 0

    async def test_saturated_failed_audit_cap_warns_once_per_window_after_slow_fill(
        self, tmp_path: Path
    ) -> None:
        """L3: 20 failed logins 2.9 s apart then a 60 s flood emit exactly one cap warning."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    # Slow fill: 20 events 2.9 s apart (t = 0.0 .. 55.1 s) occupy all 20 slots.
                    for idx in range(20):
                        resp = await client.post(
                            f"{PREFIX}/auth/login",
                            json={
                                "username": f"slow-fill-{idx:02d}",
                                "password": _make_password("slow"),
                            },
                            headers=_csrf(),
                        )
                        assert resp.status_code == 401
                        if idx < 19:
                            clock.advance(seconds=2.9)

                    # Flood across a 60 s window (t = 58.0 .. 117.5 s): slots free one by one,
                    # yet the warning must fire once for the window, not once per freed slot.
                    clock.advance(seconds=2.9)
                    for step in range(120):
                        resp = await client.post(
                            f"{PREFIX}/auth/login",
                            json={
                                "username": f"flood-{step:03d}",
                                "password": _make_password("flood"),
                            },
                            headers=_csrf(),
                        )
                        assert resp.status_code == 429
                        if step < 119:
                            clock.advance(seconds=0.5)

                    warnings_in_window = [
                        e
                        for e in captured_logs
                        if e.get("event") == "auth.failed_audit_rate_limited"
                    ]
                    assert len(warnings_in_window) == 1

                    # Advancing past 60 s from the first warning re-arms the warning for the next
                    # saturated window.
                    clock.advance(seconds=1.0)
                    for step in range(3):
                        resp = await client.post(
                            f"{PREFIX}/auth/login",
                            json={
                                "username": f"next-win-{step}",
                                "password": _make_password("next"),
                            },
                            headers=_csrf(),
                        )
                        assert resp.status_code == 429

                    warnings_after = [
                        e
                        for e in captured_logs
                        if e.get("event") == "auth.failed_audit_rate_limited"
                    ]
                    assert len(warnings_after) == 2


@pytest.mark.integration
class TestAuthRouteHardeningCoverage:
    """Regression coverage closing a1h review L2 mutant gaps without altering behaviour."""

    async def test_refusal_paths_never_log_or_echo_setup_code_or_password(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """L2 (mutants 52, 53): setup and login refusals never leak secrets in logs or DB."""
        code_path = tmp_path / "setup.code"
        real_code = create_setup_code_file(code_path)
        wrong_code = f"BAD9-{secrets.token_hex(2).upper()}-9999-8888-7777"
        attempted_setup_pw = _make_password("setup-refuse")
        attempted_login_pw = _make_password("login-refuse")

        async with _auth_env(tmp_path, setup_code_path=code_path) as env:
            await _add_user(env.writers, username="alice", role="viewer")
            # Remove the user first so setup stays unclaimed for the setup-refusal check,
            # then test login refusal against an active user in a second sub-check.
            async with write(env.writers) as db:
                for row in (await db.execute(select(User))).scalars().all():
                    await db.delete(row)

            with (
                caplog.at_level(logging.DEBUG),
                structlog.testing.capture_logs() as captured_logs,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    r_setup_401 = await client.post(
                        f"{PREFIX}/setup",
                        json={
                            "setup_code": wrong_code,
                            "admin": {"username": "owner", "password": attempted_setup_pw},
                            "station": {"name": "Site"},
                        },
                        headers=_csrf(),
                    )
                    assert r_setup_401.status_code == 401

                    r_login_401 = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "unknown-refusal", "password": attempted_login_pw},
                        headers=_csrf(),
                    )
                    assert r_login_401.status_code == 401

            secrets_to_hide = (
                real_code,
                normalize_setup_code(real_code),
                wrong_code,
                normalize_setup_code(wrong_code),
                attempted_setup_pw,
                attempted_login_pw,
            )
            for secret in secrets_to_hide:
                assert secret not in caplog.text
                assert secret not in r_setup_401.text
                assert secret not in r_login_401.text
                for event_dict in captured_logs:
                    assert secret not in repr(event_dict)

            con = sqlite3.connect(env.db_path)
            try:
                audit_dump = repr(con.execute("SELECT * FROM audit_log").fetchall())
                for secret in secrets_to_hide:
                    assert secret not in audit_dump
            finally:
                con.close()

    async def test_failed_auth_audit_cap_is_shared_between_setup_and_login(
        self, tmp_path: Path
    ) -> None:
        """L2 (mutant 15): POST /setup and POST /auth/login share one 20/min failed-audit cap."""
        code_path = tmp_path / "setup.code"
        create_setup_code_file(code_path)
        clock = _FakeClock()

        async with _auth_env(tmp_path, setup_code_path=code_path, clock=clock) as env:
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    for _ in range(15):
                        r_setup = await client.post(
                            f"{PREFIX}/setup",
                            json={
                                "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                                "admin": {"username": "owner", "password": _make_password("s")},
                                "station": {"name": "Site"},
                            },
                            headers=_csrf(),
                        )
                        assert r_setup.status_code == 401

                    for idx in range(10):
                        r_login = await client.post(
                            f"{PREFIX}/auth/login",
                            json={
                                "username": f"shared-cap-{idx}",
                                "password": _make_password("l"),
                            },
                            headers=_csrf(),
                        )
                        assert r_login.status_code in (401, 429)

            async with env.writers() as db:
                rows = (await db.execute(select(AuditLog))).scalars().all()
            assert len(rows) == 20
            assert sum(1 for r in rows if r.action == "auth.setup_failed") == 15
            assert sum(1 for r in rows if r.action == "auth.login_failed") == 5
            cap_warnings = [
                e for e in captured_logs if e.get("event") == "auth.failed_audit_rate_limited"
            ]
            assert len(cap_warnings) == 1

    async def test_operator_cannot_revoke_another_users_session(self, tmp_path: Path) -> None:
        """L2 (mutant 21): operator is non-admin and receives 404 for another user's session."""
        async with _auth_env(tmp_path) as env:
            op_user, _ = await _add_user(env.writers, username="op-u", role="operator")
            viewer_user, _ = await _add_user(env.writers, username="view-u", role="viewer")
            async with write(env.writers) as db:
                _, op_raw = create_session(db, op_user, now=env.clock.utc())
                viewer_sess, _ = create_session(db, viewer_user, now=env.clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                resp = await client.delete(
                    f"{PREFIX}/auth/sessions/{viewer_sess.id}",
                    headers=_csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={op_raw}"),
                )
            assert (resp.status_code, resp.json()["code"]) == (404, "not_found")
            async with env.writers() as db:
                assert await db.get(AuthSession, viewer_sess.id) is not None

    async def test_password_change_rate_limited_writes_refusal_audit_row(
        self, tmp_path: Path
    ) -> None:
        """L2 (mutant 12): 429 on PUT /auth/password writes an auth.password_change_failed row."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            user, _ = await _add_user(env.writers, username="pw-rl-user", role="viewer")
            async with write(env.writers) as db:
                _, raw_sess = create_session(db, user, now=clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                headers = _csrf(Cookie=f"{HTTP_SESSION_COOKIE_NAME}={raw_sess}")
                for _ in range(ACCOUNT_LIMIT):
                    r_401 = await client.put(
                        f"{PREFIX}/auth/password",
                        json={
                            "current_password": _make_password("bad"),
                            "new_password": _make_password("new"),
                        },
                        headers=headers,
                    )
                    assert r_401.status_code == 401
                r_429 = await client.put(
                    f"{PREFIX}/auth/password",
                    json={
                        "current_password": _make_password("bad"),
                        "new_password": _make_password("new"),
                    },
                    headers=headers,
                )
                assert (r_429.status_code, r_429.json()["code"]) == (429, "rate_limited")

            async with env.writers() as db:
                rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == "auth.password_change_failed")
                        )
                    )
                    .scalars()
                    .all()
                )
            reasons = [r.changes.get("reason") for r in rows if r.changes is not None]
            assert "rate_limited" in reasons

    async def test_record_failed_auth_audit_truncates_actor_name_to_64(
        self, tmp_path: Path
    ) -> None:
        """L2 (mutant 10): record_failed_auth_audit truncates actor_name past 64 characters."""
        from silvasonic.api.routes.auth import MAX_ACTOR_NAME_LENGTH, record_failed_auth_audit
        from starlette.requests import Request

        long_name = "a" * 100
        async with _auth_env(tmp_path) as env:
            scope: Scope = {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": f"{PREFIX}/auth/login",
                "raw_path": f"{PREFIX}/auth/login".encode(),
                "query_string": b"",
                "headers": [],
                "app": env.app,
            }
            req = Request(scope)
            ok = await record_failed_auth_audit(
                req,
                actor_type="system",
                actor_id=None,
                actor_name=long_name,
                action="auth.login_failed",
                now=env.clock.utc(),
            )
            assert ok is True
            async with env.writers() as db:
                (row,) = (await db.execute(select(AuditLog))).scalars().all()
            assert row.actor_name == long_name[:MAX_ACTOR_NAME_LENGTH]
            assert len(row.actor_name) == 64

    async def test_failed_audit_write_error_does_not_turn_401_into_503(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2 (mutant 23): a failed audit write keeps 401 invalid_credentials instead of 503."""
        import silvasonic.api.routes.auth as auth_routes
        from silvasonic.apikit.problems import ApiError

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise ApiError(503, "database_busy", "Database is locked.")

        monkeypatch.setattr(auth_routes, "record_audit", _boom)

        async with _auth_env(tmp_path) as env:
            with structlog.testing.capture_logs() as captured_logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
                ) as client:
                    resp = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "nobody", "password": _make_password("bad")},
                        headers=_csrf(),
                    )
            assert (resp.status_code, resp.json()["code"]) == (401, "invalid_credentials")
            assert any(e.get("event") == "auth.failed_audit_write_failed" for e in captured_logs)

    async def test_inactive_users_trusted_device_gets_no_throttle_exemption(
        self, tmp_path: Path
    ) -> None:
        """L2 (mutant 18): an inactive user's trusted device cookie does not exempt from 429."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            user, pw = await _add_user(env.writers, username="deact-dev", role="viewer")
            async with write(env.writers) as db:
                device_row, raw_device = await issue_trusted_device(db, user.id, now=clock.utc())
                db_user = await db.get(User, user.id)
                assert db_user is not None
                db_user.active = False

            # Strip IP so only the account bucket (limit 10) vs device exemption is exercised.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_StripClientApp(env.app)),
                base_url="http://station.local",
            ) as client:
                headers = _csrf(Cookie=f"{DEVICE_COOKIE_NAME}={raw_device}")
                for _ in range(ACCOUNT_LIMIT):
                    r_401 = await client.post(
                        f"{PREFIX}/auth/login",
                        json={"username": "deact-dev", "password": pw},
                        headers=headers,
                    )
                    assert r_401.status_code == 401
                r_429 = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "deact-dev", "password": pw},
                    headers=headers,
                )
                assert (r_429.status_code, r_429.json()["code"]) == (429, "rate_limited")

            # Device row was never used as an exemption (failed_attempts untouched).
            async with env.writers() as db:
                reloaded = await db.get(TrustedDevice, device_row.token_hash)
            assert reloaded is not None
            assert reloaded.failed_attempts == 0

    async def test_route_level_denied_audit_is_rate_bounded(self, tmp_path: Path) -> None:
        """L2 (mutant 26): route-level 403 denied rows obey DeniedAuditLimiter per-actor cap."""
        clock = _FakeClock()
        async with _auth_env(tmp_path, clock=clock) as env:
            viewer, _ = await _add_user(env.writers, username="v-denied", role="viewer")
            async with write(env.writers) as db:
                _, raw_sess = create_session(db, viewer, now=clock.utc())

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                for _ in range(DENIED_AUDIT_PER_ACTOR_LIMIT + 5):
                    resp = await client.get(
                        f"{PREFIX}/auth/tokens",
                        params={"owner": "all"},
                        headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={raw_sess}"},
                    )
                    assert (resp.status_code, resp.json()["code"]) == (403, "forbidden")

            async with env.writers() as db:
                denied_rows = (
                    (
                        await db.execute(
                            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_DENIED)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(denied_rows) == DENIED_AUDIT_PER_ACTOR_LIMIT

    async def test_login_truncates_oversized_user_agent(self, tmp_path: Path) -> None:
        """L2 (mutant 11): User-Agent stored on AuthSession is capped at MAX_USER_AGENT_LENGTH."""
        from silvasonic.api.routes.auth import MAX_USER_AGENT_LENGTH

        raw_ua = "SilvasonicAgent/" + ("x" * 1000)
        async with _auth_env(tmp_path) as env:
            _, pw = await _add_user(env.writers, username="ua-user", role="viewer")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                resp = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "ua-user", "password": pw},
                    headers=_csrf(**{"User-Agent": raw_ua}),
                )
            assert resp.status_code == 200
            sess_id = uuid.UUID(resp.json()["id"])
            async with env.writers() as db:
                row = await db.get(AuthSession, sess_id)
            assert row is not None
            assert row.user_agent == raw_ua[:MAX_USER_AGENT_LENGTH]
            assert len(row.user_agent) == MAX_USER_AGENT_LENGTH

    async def test_login_legacy_hash_runs_dummy_verify_and_strips_username(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2 (mutants 24, 25): legacy non-Argon2id hash runs dummy verify; username is stripped."""
        import silvasonic.api.routes.auth as auth_routes
        from silvasonic.api.auth.crypto import verify_dummy_password as real_dummy

        dummy_calls = 0

        async def _spy_dummy(password: str) -> None:
            nonlocal dummy_calls
            dummy_calls += 1
            await real_dummy(password)

        monkeypatch.setattr(auth_routes, "verify_dummy_password", _spy_dummy)

        async with _auth_env(tmp_path) as env:
            async with write(env.writers) as db:
                db.add(
                    User(
                        username="legacy-u",
                        password_hash="$2b$12$nonargon2legacyhashplaceholdervalue",
                        role="viewer",
                        active=True,
                    )
                )
            _, valid_pw = await _add_user(env.writers, username="trimmed-u", role="viewer")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://station.local"
            ) as client:
                r_legacy = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "legacy-u", "password": _make_password("leg")},
                    headers=_csrf(),
                )
                assert (r_legacy.status_code, r_legacy.json()["code"]) == (
                    401,
                    "invalid_credentials",
                )
                assert dummy_calls == 1

                r_trimmed = await client.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "  trimmed-u  ", "password": valid_pw},
                    headers=_csrf(),
                )
                assert r_trimmed.status_code == 200
                assert r_trimmed.json()["user"]["username"] == "trimmed-u"
