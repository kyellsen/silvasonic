"""Unit tests for Station API auth HTTP middleware, cookies, proxies, CSRF & RevocationBus.

Covers R1 (64 KiB body limit across /api/v1 for declared and chunked bodies,
Cache-Control: no-store + Pragma: no-cache on /setup and /auth/*, trusted-proxy
IP/HTTPS/Host resolution, ADR-0034 §5.3 scheme-aware cookies, CSRF validation)
and R2 (in-process RevocationBus).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import Depends, FastAPI, Request, Response
from silvasonic.api.app import create_app
from silvasonic.api.auth.middleware import (
    BODY_LIMIT_OVERRIDES,
    CSRF_HEADER,
    DEFAULT_BODY_MAX_BYTES,
    DEVICE_COOKIE_MAX_AGE_S,
    DEVICE_COOKIE_NAME,
    HTTP_SESSION_COOKIE_NAME,
    HTTPS_SESSION_COOKIE_NAME,
    AuthHttpMiddleware,
    body_limit_for,
    clear_device_cookie,
    clear_session_cookie,
    client_ip_from_request,
    effective_host_from_request,
    extract_bearer_token,
    is_auth_no_store_path,
    is_https_request,
    is_trusted_proxy,
    read_device_cookie,
    read_session_cookie,
    session_cookie_name,
    set_device_cookie,
    set_session_cookie,
    verify_csrf,
)
from silvasonic.api.auth.policy import Principal
from silvasonic.api.auth.revocation import RevocationBus, RevocationEvent
from silvasonic.api.settings import ApiSettings
from silvasonic.apikit.problems import ApiError, register_problem_handlers
from silvasonic.apikit.request_id import RequestIdMiddleware
from silvasonic.core.database.session import create_station_engine
from starlette.requests import ClientDisconnect
from starlette.types import Message

CONTRACT_PATH = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
HTTP_METHODS = frozenset({"get", "put", "post", "delete", "patch", "head", "options"})


def _make_request(
    *,
    method: str = "POST",
    path: str = "/api/v1/station",
    scheme: str = "http",
    client: tuple[str, int] | None = ("198.51.100.10", 54321),
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    trusted_proxies: str = "",
) -> Request:
    """Build a minimal Starlette Request backed by ApiSettings."""
    app = FastAPI()
    app.state.settings = ApiSettings(API_TRUSTED_PROXIES=trusted_proxies)
    raw_headers: list[tuple[bytes, bytes]] = []
    if isinstance(headers, dict):
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()
        ]
    elif headers is not None:
        raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers]
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
        "server": ("station.local", 443 if scheme == "https" else 80),
        "app": app,
    }
    return Request(scope)


def _mini_app(
    *,
    max_body_bytes: int = DEFAULT_BODY_MAX_BYTES,
    dependency_calls: list[str] | None = None,
) -> FastAPI:
    """Minimal FastAPI app wired with AuthHttpMiddleware inside RequestIdMiddleware."""
    app = FastAPI()
    app.state.settings = ApiSettings(API_AUTH_BODY_MAX_BYTES=max_body_bytes)
    calls = dependency_calls if dependency_calls is not None else []

    def track_dep() -> None:
        calls.append("called")

    @app.post("/api/v1/setup")
    async def setup_route(request: Request, _dep: None = Depends(track_dep)) -> dict[str, int]:
        body = await request.body()
        return {"size": len(body)}

    @app.post("/api/v1/auth/login")
    async def login_route(request: Request, _dep: None = Depends(track_dep)) -> dict[str, int]:
        body = await request.body()
        return {"size": len(body)}

    @app.get("/api/v1/auth/ok")
    async def auth_ok() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/auth/client-error")
    async def auth_client_error() -> None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    @app.get("/api/v1/auth/server-error")
    async def auth_server_error() -> None:
        raise RuntimeError("boom")

    @app.get("/api/v1/auth/service-unavailable")
    async def auth_service_unavailable() -> None:
        raise ApiError(503, "auth_busy", "Busy.")

    @app.patch("/api/v1/station")
    async def patch_station(request: Request, _dep: None = Depends(track_dep)) -> dict[str, int]:
        body = await request.body()
        return {"size": len(body)}

    @app.get("/api/v1/info")
    async def info_route() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/healthy")
    async def outside_prefix(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"size": len(body)}

    # Starlette LIFO: AuthHttpMiddleware added before RequestIdMiddleware.
    app.add_middleware(AuthHttpMiddleware, default_body_max_bytes=max_body_bytes)
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)
    return app


@pytest.mark.unit
class TestBodySizeLimitMiddleware:
    """64 KiB default body limit across /api/v1 for declared and chunked bodies (R1, M-5)."""

    async def test_declared_content_length_rejected_before_dependencies(self) -> None:
        """Oversized Content-Length on /setup, /auth/* and PATCH /station returns 413."""
        dep_calls: list[str] = []
        app = _mini_app(dependency_calls=dep_calls)
        oversized = b"x" * (DEFAULT_BODY_MAX_BYTES + 1)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://station.local"
        ) as client:
            for method, path in (
                ("POST", "/api/v1/setup"),
                ("POST", "/api/v1/auth/login"),
                ("PATCH", "/api/v1/station"),
            ):
                resp = await client.request(
                    method,
                    path,
                    content=oversized,
                    headers={"Content-Type": "application/json", "X-Request-Id": "req-413-decl"},
                )
                assert resp.status_code == 413, (method, path)
                assert resp.headers["content-type"].startswith("application/problem+json")
                assert resp.headers["x-request-id"] == "req-413-decl"
                body = resp.json()
                assert body["status"] == 413
                assert body["code"] == "payload_too_large"
                assert body["request_id"] == "req-413-decl"
                if is_auth_no_store_path(path):
                    assert resp.headers.get("cache-control") == "no-store"
                    assert resp.headers.get("pragma") == "no-cache"

        assert dep_calls == []

    async def test_chunked_oversized_patch_station_stops_reading_at_cap(
        self, tmp_path: Path
    ) -> None:
        """Anonymous chunked PATCH /api/v1/station returns 413 without reading past cap (M-5)."""
        reader = create_station_engine(tmp_path / "unused.db", read_only=True)
        try:
            app = create_app(ApiSettings(API_WRITES_ENABLED=False), engine=reader)
            chunks_yielded = 0
            bytes_yielded = 0
            chunk_size = 4_096

            async def streaming_body() -> AsyncIterator[bytes]:
                nonlocal chunks_yielded, bytes_yielded
                for _ in range(40):  # 160 KiB total if fully drained
                    chunks_yielded += 1
                    bytes_yielded += chunk_size
                    yield b"a" * chunk_size

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                resp = await client.patch(
                    "/api/v1/station",
                    content=streaming_body(),
                    headers={"Content-Type": "application/merge-patch+json"},
                )
        finally:
            await reader.dispose()

        assert resp.status_code == 413
        assert resp.headers["content-type"].startswith("application/problem+json")
        assert resp.headers.get("x-request-id")
        payload = resp.json()
        assert payload["code"] == "payload_too_large"
        assert payload["request_id"] == resp.headers["x-request-id"]
        # 16 chunks (64 KiB) fit inside the cap; chunk 17 trips the cap and stops.
        assert chunks_yielded <= 17
        assert bytes_yielded <= DEFAULT_BODY_MAX_BYTES + chunk_size

    async def test_chunked_body_limit_runs_before_route_dependencies(self) -> None:
        """Chunked oversized body never reaches route dependencies."""
        dep_calls: list[str] = []
        app = _mini_app(max_body_bytes=1024, dependency_calls=dep_calls)
        chunks_yielded = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            for _ in range(20):
                chunks_yielded += 1
                yield b"z" * 256

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://station.local"
        ) as client:
            resp = await client.post("/api/v1/auth/login", content=chunks())

        assert resp.status_code == 413
        assert resp.json()["code"] == "payload_too_large"
        assert resp.headers.get("x-request-id")
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("pragma") == "no-cache"
        assert dep_calls == []
        # 4 chunks = 1024 bytes fit; 5th chunk trips cap and halts iteration.
        assert chunks_yielded == 5

    async def test_exact_limit_boundary_accepted_both_declared_and_chunked(self) -> None:
        """Body of exact cap (65,536 bytes) passes; 65,537 bytes returns 413."""
        dep_calls: list[str] = []
        app = _mini_app(max_body_bytes=2048, dependency_calls=dep_calls)

        async def exact_chunks() -> AsyncIterator[bytes]:
            yield b"a" * 1024
            yield b"b" * 1024

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://station.local"
        ) as client:
            r_decl = await client.post("/api/v1/auth/login", content=b"x" * 2048)
            r_chunked = await client.post("/api/v1/auth/login", content=exact_chunks())
            r_over = await client.post("/api/v1/auth/login", content=b"x" * 2049)

        assert r_decl.status_code == 200
        assert r_decl.json() == {"size": 2048}
        assert r_chunked.status_code == 200
        assert r_chunked.json() == {"size": 2048}
        assert r_over.status_code == 413
        assert len(dep_calls) == 2

    async def test_paths_outside_api_prefix_are_not_capped(self) -> None:
        """Routes outside /api/v1 are untouched by the /api/v1 body limit."""
        app = _mini_app(max_body_bytes=1024)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://station.local"
        ) as client:
            resp = await client.post("/healthy", content=b"x" * 2048)
        assert resp.status_code == 200
        assert resp.json() == {"size": 2048}

    def test_body_limit_overrides_table_matches_openapi_contract(self) -> None:
        """Every BODY_LIMIT_OVERRIDES entry exists in openapi.yaml with requestBody (M-5)."""
        contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
        paths = contract["paths"]

        # Today no Station API operation accepts a binary or large body, so the table is empty.
        assert BODY_LIMIT_OVERRIDES == {}

        for (method, template), cap in BODY_LIMIT_OVERRIDES.items():
            assert template in paths, f"Override path {template!r} missing from openapi.yaml"
            item = paths[template]
            verb = method.lower()
            assert verb in HTTP_METHODS and verb in item, (
                f"Override operation {method} {template} missing from openapi.yaml"
            )
            op = item[verb]
            assert "requestBody" in op, (
                f"Override operation {method} {template} declares no requestBody in openapi.yaml"
            )
            assert cap > DEFAULT_BODY_MAX_BYTES

        # Verify parameterized override matching works when an entry is provided.
        synthetic = {("POST", "/recordings/{recording_id}/upload"): 512_000}
        assert (
            body_limit_for(
                "POST",
                "/api/v1/recordings/0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f/upload",
                default_max_bytes=DEFAULT_BODY_MAX_BYTES,
                overrides=synthetic,
            )
            == 512_000
        )
        assert (
            body_limit_for(
                "PATCH",
                "/api/v1/station",
                default_max_bytes=DEFAULT_BODY_MAX_BYTES,
                overrides=synthetic,
            )
            == DEFAULT_BODY_MAX_BYTES
        )

    @pytest.mark.parametrize(
        "messages",
        [
            pytest.param(
                [
                    {"type": "http.request", "body": b"half", "more_body": True},
                    {"type": "http.disconnect"},
                ],
                id="partial-body-then-disconnect",
            ),
            pytest.param(
                [
                    {"type": "http.disconnect"},
                ],
                id="immediate-disconnect-before-body",
            ),
        ],
    )
    async def test_truncated_body_on_client_disconnect_raises_client_disconnect(
        self, messages: list[Message]
    ) -> None:
        """Disconnect before more_body=False raises ClientDisconnect, never a complete body."""
        app = FastAPI()
        seen_bodies: list[bytes] = []

        @app.post("/api/v1/auth/login")
        async def login_route(request: Request) -> dict[str, int]:
            body = await request.body()
            seen_bodies.append(body)
            return {"size": len(body)}

        app.add_middleware(AuthHttpMiddleware, default_body_max_bytes=DEFAULT_BODY_MAX_BYTES)
        app.add_middleware(RequestIdMiddleware)
        register_problem_handlers(app)

        incoming = iter(messages)

        async def receive() -> Message:
            return next(incoming, {"type": "http.disconnect"})

        async def send(_message: Message) -> None:
            return None

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/auth/login",
            "raw_path": b"/api/v1/auth/login",
            "query_string": b"",
            "headers": [
                (b"host", b"station.local"),
                (b"content-length", b"1000"),
            ],
            "client": ("127.0.0.1", 55000),
            "server": ("station.local", 80),
        }

        with pytest.raises(ClientDisconnect):
            await app(scope, receive, send)
        assert seen_bodies == []

    async def test_create_app_forwards_api_auth_body_max_bytes_setting(
        self, tmp_path: Path
    ) -> None:
        """create_app passes API_AUTH_BODY_MAX_BYTES to AuthHttpMiddleware (L-5)."""
        reader = create_station_engine(tmp_path / "cap.db", read_only=True)
        try:
            app = create_app(
                ApiSettings(API_WRITES_ENABLED=False, API_AUTH_BODY_MAX_BYTES=2048),
                engine=reader,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as client:
                r_over = await client.patch(
                    "/api/v1/station",
                    content=b"x" * 2049,
                    headers={"Content-Type": "application/merge-patch+json"},
                )
                r_exact = await client.patch(
                    "/api/v1/station",
                    content=b"x" * 2048,
                    headers={"Content-Type": "application/merge-patch+json"},
                )
        finally:
            await reader.dispose()

        assert (r_over.status_code, r_over.json()["code"]) == (413, "payload_too_large")
        # Exact 2048-byte payload passes the body cap and reaches the route (403 writes_disabled).
        assert r_exact.status_code != 413

    async def test_declared_oversized_content_length_never_calls_receive(self) -> None:
        """Declared Content-Length above limit answers 413 without reading from receive() (L-5)."""
        app = _mini_app(max_body_bytes=1024)
        sent: list[Message] = []

        async def forbidden_receive() -> Message:
            raise AssertionError("receive() must not be called when Content-Length exceeds cap")

        async def send(message: Message) -> None:
            sent.append(message)

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/auth/login",
            "raw_path": b"/api/v1/auth/login",
            "query_string": b"",
            "headers": [
                (b"host", b"station.local"),
                (b"content-length", b"2048"),
                (b"x-request-id", b"req-no-read-413"),
            ],
            "client": ("127.0.0.1", 55001),
            "server": ("station.local", 80),
        }

        await app(scope, forbidden_receive, send)
        start = next(msg for msg in sent if msg["type"] == "http.response.start")
        assert start["status"] == 413
        body = b"".join(msg.get("body", b"") for msg in sent if msg["type"] == "http.response.body")
        assert b'"payload_too_large"' in body
        assert b'"req-no-read-413"' in body

    async def test_get_with_oversized_body_rejected_before_dependencies_and_in_guarded_receive(
        self,
    ) -> None:
        """GET with body pre-reads before deps (D7); guarded_receive catches stray GET bodies."""
        dep_calls: list[str] = []
        app = FastAPI()

        def track_dep() -> None:
            dep_calls.append("called")

        @app.get("/api/v1/auth/read-body")
        async def get_read_body(
            request: Request,
            _dep: None = Depends(track_dep),
        ) -> dict[str, int]:
            return {"size": len(await request.body())}

        app.add_middleware(AuthHttpMiddleware, default_body_max_bytes=1024)
        app.add_middleware(RequestIdMiddleware)
        register_problem_handlers(app)

        # D7: GET with Transfer-Encoding: chunked and oversized chunks -> 413 BEFORE track_dep.
        async def chunked_get_over() -> AsyncIterator[bytes]:
            for _ in range(10):
                yield b"g" * 256

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://station.local"
        ) as client:
            r_chunked = await client.request(
                "GET",
                "/api/v1/auth/read-body",
                content=chunked_get_over(),
            )
        assert (r_chunked.status_code, r_chunked.json()["code"]) == (413, "payload_too_large")
        assert dep_calls == []

        # D7 (Content-Length > 0): GET with non-zero Content-Length within cap whose body overflows.
        sent_cl: list[Message] = []
        cl_chunks = iter(
            [
                {"type": "http.request", "body": b"a" * 600, "more_body": True},
                {"type": "http.request", "body": b"b" * 600, "more_body": False},
            ]
        )

        async def cl_receive() -> Message:
            return next(cl_chunks, {"type": "http.disconnect"})

        async def cl_send(message: Message) -> None:
            sent_cl.append(message)

        cl_scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/auth/read-body",
            "raw_path": b"/api/v1/auth/read-body",
            "query_string": b"",
            "headers": [(b"host", b"station.local"), (b"content-length", b"500")],
            "client": ("127.0.0.1", 55002),
            "server": ("station.local", 80),
        }
        await app(cl_scope, cl_receive, cl_send)
        start_cl = next(msg for msg in sent_cl if msg["type"] == "http.response.start")
        assert start_cl["status"] == 413
        assert dep_calls == []

        # C37: Raw ASGI GET with NO Content-Length and NO Transfer-Encoding delivering > cap bytes.
        sent_raw: list[Message] = []
        raw_chunks = iter(
            [
                {"type": "http.request", "body": b"c" * 700, "more_body": True},
                {"type": "http.request", "body": b"d" * 700, "more_body": False},
            ]
        )

        async def raw_receive() -> Message:
            return next(raw_chunks, {"type": "http.disconnect"})

        async def raw_send(message: Message) -> None:
            sent_raw.append(message)

        raw_scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/auth/read-body",
            "raw_path": b"/api/v1/auth/read-body",
            "query_string": b"",
            "headers": [(b"host", b"station.local")],
            "client": ("127.0.0.1", 55003),
            "server": ("station.local", 80),
        }
        await app(raw_scope, raw_receive, raw_send)
        start_raw = next(msg for msg in sent_raw if msg["type"] == "http.response.start")
        assert start_raw["status"] == 413
        raw_body = b"".join(
            msg.get("body", b"") for msg in sent_raw if msg["type"] == "http.response.body"
        )
        assert b'"payload_too_large"' in raw_body


@pytest.mark.unit
class TestNoStoreHeaders:
    """Cache-Control: no-store and Pragma: no-cache on /setup and /auth/* only (R1, M-5)."""

    async def test_no_store_applied_on_2xx_4xx_5xx_auth_and_setup_only(self) -> None:
        """Every 2xx, 4xx and 5xx on /setup and /auth/* gets no-store + no-cache; /info does not."""
        app = _mini_app(max_body_bytes=1024)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://station.local",
        ) as client:
            r200 = await client.get("/api/v1/auth/ok")
            r200_setup = await client.post("/api/v1/setup", content=b"{}")
            r401 = await client.get("/api/v1/auth/client-error")
            r404 = await client.get("/api/v1/auth/nonexistent")
            r413 = await client.post("/api/v1/auth/login", content=b"x" * 2048)
            r503 = await client.get("/api/v1/auth/service-unavailable")
            r500 = await client.get("/api/v1/auth/server-error")
            r_info = await client.get("/api/v1/info")

        for resp, expected_status in (
            (r200, 200),
            (r200_setup, 200),
            (r401, 401),
            (r404, 404),
            (r413, 413),
            (r503, 503),
            (r500, 500),
        ):
            assert resp.status_code == expected_status
            assert resp.headers.get("cache-control") == "no-store", resp.url
            assert resp.headers.get("pragma") == "no-cache", resp.url
            assert resp.headers.get("x-request-id"), resp.url

        assert r_info.status_code == 200
        assert "cache-control" not in r_info.headers
        assert "pragma" not in r_info.headers


@pytest.mark.unit
class TestTrustedProxyAndSchemeDetection:
    """Trusted-proxy XFF, HTTPS and Host resolution (R1, M-4, 2026-12-11)."""

    def test_empty_trusted_proxies_ignores_all_forwarded_headers(self) -> None:
        """With empty API_TRUSTED_PROXIES, all forwarded headers are ignored."""
        req = _make_request(
            scheme="http",
            client=("198.51.100.42", 12345),
            headers={
                "Host": "station.local",
                "X-Forwarded-For": "203.0.113.9",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "spoofed.example",
            },
            trusted_proxies="",
        )
        assert is_trusted_proxy(req) is False
        assert client_ip_from_request(req) == "198.51.100.42"
        assert is_https_request(req) is False
        assert effective_host_from_request(req) == "station.local"

    def test_untrusted_peer_ignores_forwarded_headers_even_when_proxies_configured(self) -> None:
        """A direct peer outside API_TRUSTED_PROXIES cannot spoof forwarded headers."""
        req = _make_request(
            scheme="http",
            client=("198.51.100.42", 12345),
            headers={
                "Host": "station.local",
                "X-Forwarded-For": "203.0.113.9",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "spoofed.example",
            },
            trusted_proxies="127.0.0.1,10.0.0.0/8",
        )
        assert is_trusted_proxy(req) is False
        assert client_ip_from_request(req) == "198.51.100.42"
        assert is_https_request(req) is False
        assert effective_host_from_request(req) == "station.local"

    def test_direct_https_without_trusted_proxy_stays_https(self) -> None:
        """Direct scheme=https stays HTTPS without trusted proxies; forged proto is ignored."""
        req = _make_request(
            scheme="https",
            client=("198.51.100.42", 12345),
            headers={"Host": "station.local", "X-Forwarded-Proto": "http"},
            trusted_proxies="",
        )
        assert is_https_request(req) is True

    def test_trusted_proxy_reads_rightmost_untrusted_xff_and_proto_and_host(self) -> None:
        """Trusted proxy resolves rightmost untrusted XFF hop, proto, and Host."""
        req = _make_request(
            scheme="http",
            client=("10.0.0.2", 44321),
            headers={
                "Host": "api:8000",
                "X-Forwarded-For": "1.2.3.4, 198.51.100.7, 10.0.0.1",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "station.example.org",
            },
            trusted_proxies="127.0.0.1,10.0.0.0/8",
        )
        assert is_trusted_proxy(req) is True
        assert client_ip_from_request(req) == "198.51.100.7"
        assert is_https_request(req) is True
        assert effective_host_from_request(req) == "station.example.org"

    def test_trusted_proxy_rightmost_proto_blocks_attacker_prepended_https(self) -> None:
        """Client-prepended 'https, http' behind an HTTP trusted proxy resolves to HTTP."""
        req = _make_request(
            scheme="http",
            client=("127.0.0.1", 50000),
            headers={"Host": "station.local", "X-Forwarded-Proto": "https, http"},
            trusted_proxies="127.0.0.1",
        )
        assert is_https_request(req) is False

    def test_ipv4_mapped_ipv6_and_ipv6_trusted_proxy_matching(self) -> None:
        """Dual-stack ::ffff:127.0.0.1 matches 127.0.0.1 and native IPv6 CIDRs match."""
        mapped_req = _make_request(
            scheme="http",
            client=("::ffff:127.0.0.1", 50000),
            headers={"X-Forwarded-For": "198.51.100.25", "X-Forwarded-Proto": "https"},
            trusted_proxies="127.0.0.1",
        )
        assert is_trusted_proxy(mapped_req) is True
        assert client_ip_from_request(mapped_req) == "198.51.100.25"
        assert is_https_request(mapped_req) is True

        v6_req = _make_request(
            scheme="http",
            client=("fd7a:115c:a1e0::1", 50000),
            headers={"X-Forwarded-For": "2001:db8::5"},
            trusted_proxies="fd7a:115c:a1e0::/48",
        )
        assert is_trusted_proxy(v6_req) is True
        assert client_ip_from_request(v6_req) == "2001:db8::5"

    def test_trusted_proxy_with_all_trusted_or_malformed_xff(self) -> None:
        """All-trusted XFF returns leftmost hop; malformed rightmost XFF falls back to peer IP."""
        all_trusted = _make_request(
            client=("10.0.0.2", 50000),
            headers={"X-Forwarded-For": "10.0.0.5, 10.0.0.1"},
            trusted_proxies="10.0.0.0/8",
        )
        assert client_ip_from_request(all_trusted) == "10.0.0.5"

        malformed = _make_request(
            client=("10.0.0.2", 50000),
            headers={"X-Forwarded-For": "198.51.100.1, not-an-ip"},
            trusted_proxies="10.0.0.0/8",
        )
        assert client_ip_from_request(malformed) == "10.0.0.2"

    @pytest.mark.parametrize(
        ("method", "path", "expected_target"),
        [
            ("GET", "/api/v1/info/", "/api/v1/info"),
            ("PATCH", "/api/v1/station/", "/api/v1/station"),
        ],
    )
    @pytest.mark.parametrize("forwarded_proto", ["http", "https"])
    async def test_trailing_slash_redirects_honor_trusted_forwarded_proto_for_both_schemes(
        self,
        tmp_path: Path,
        method: str,
        path: str,
        expected_target: str,
        forwarded_proto: str,
    ) -> None:
        """Trailing-slash redirects use the trusted proxy scheme for HTTP and HTTPS (M-1, B2)."""
        reader = create_station_engine(tmp_path / "redir.db", read_only=True)
        try:
            trusted_app = create_app(
                ApiSettings(API_WRITES_ENABLED=False, API_TRUSTED_PROXIES="127.0.0.1"),
                engine=reader,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=trusted_app),
                base_url="http://station.example",
                follow_redirects=False,
            ) as client:
                resp = await client.request(
                    method,
                    path,
                    headers={"X-Forwarded-Proto": forwarded_proto},
                )
            assert resp.status_code == 307
            assert resp.headers["location"] == (
                f"{forwarded_proto}://station.example{expected_target}"
            )

            # Untrusted peer must NEVER upgrade redirect scheme via spoofed X-Forwarded-Proto.
            untrusted_app = create_app(
                ApiSettings(API_WRITES_ENABLED=False, API_TRUSTED_PROXIES=""),
                engine=reader,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=untrusted_app),
                base_url="http://station.example",
                follow_redirects=False,
            ) as client:
                resp_untrusted = await client.request(
                    method,
                    path,
                    headers={"X-Forwarded-Proto": forwarded_proto},
                )
            assert resp_untrusted.status_code == 307
            assert resp_untrusted.headers["location"] == (
                f"http://station.example{expected_target}"
            )
        finally:
            await reader.dispose()


@pytest.mark.unit
class TestCookieHelpers:
    """Scheme-aware session and device cookies for BOTH HTTP and HTTPS (ADR-0034 §5.3)."""

    def test_session_cookie_https_vs_http_attributes(self) -> None:
        """HTTPS sets __Host-Http- + Secure; plain HTTP sets plain name without Secure."""
        assert session_cookie_name(True) == HTTPS_SESSION_COOKIE_NAME
        assert session_cookie_name(False) == HTTP_SESSION_COOKIE_NAME

        resp_https = Response()
        set_session_cookie(resp_https, "opaque-session-value", is_https=True)
        hdr_https = resp_https.headers["set-cookie"]
        assert hdr_https.startswith(f"{HTTPS_SESSION_COOKIE_NAME}=opaque-session-value")
        lower_https = hdr_https.lower()
        assert "secure" in lower_https
        assert "httponly" in lower_https
        assert "samesite=strict" in lower_https
        assert "path=/" in lower_https
        assert "max-age=2592000" in lower_https
        assert "domain=" not in lower_https

        resp_http = Response()
        set_session_cookie(resp_http, "opaque-session-value", is_https=False)
        hdr_http = resp_http.headers["set-cookie"]
        assert hdr_http.startswith(f"{HTTP_SESSION_COOKIE_NAME}=opaque-session-value")
        lower_http = hdr_http.lower()
        assert "secure" not in lower_http
        assert "httponly" in lower_http
        assert "samesite=strict" in lower_http
        assert "path=/" in lower_http
        assert "max-age=2592000" in lower_http
        assert "domain=" not in lower_http

    def test_clear_session_cookie_both_schemes(self) -> None:
        """clear_session_cookie clears the scheme-matching cookie with matching Secure flag."""
        resp_https = Response()
        clear_session_cookie(resp_https, is_https=True)
        hdr_https = resp_https.headers["set-cookie"].lower()
        assert hdr_https.startswith(f"{HTTPS_SESSION_COOKIE_NAME.lower()}=")
        assert "max-age=0" in hdr_https
        assert "secure" in hdr_https
        assert "httponly" in hdr_https
        assert "samesite=strict" in hdr_https

        resp_http = Response()
        clear_session_cookie(resp_http, is_https=False)
        hdr_http = resp_http.headers["set-cookie"].lower()
        assert hdr_http.startswith(f"{HTTP_SESSION_COOKIE_NAME}=")
        assert "max-age=0" in hdr_http
        assert "secure" not in hdr_http
        assert "httponly" in hdr_http
        assert "samesite=strict" in hdr_http

    def test_read_session_cookie_never_lets_plain_shadow_host_cookie_on_https(self) -> None:
        """On HTTPS, plain silvasonic_session is ignored even when __Host-Http- is absent."""
        https_plain_only = _make_request(
            scheme="https",
            headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}=plain-val"},
        )
        assert read_session_cookie(https_plain_only) is None

        https_both = _make_request(
            scheme="https",
            headers={
                "Cookie": (
                    f"{HTTP_SESSION_COOKIE_NAME}=plain-val; {HTTPS_SESSION_COOKIE_NAME}=host-val"
                )
            },
        )
        assert read_session_cookie(https_both) == "host-val"

        https_via_trusted_proxy = _make_request(
            scheme="http",
            client=("127.0.0.1", 12345),
            trusted_proxies="127.0.0.1",
            headers={
                "X-Forwarded-Proto": "https",
                "Cookie": f"{HTTP_SESSION_COOKIE_NAME}=plain-val",
            },
        )
        assert read_session_cookie(https_via_trusted_proxy) is None

        http_plain = _make_request(
            scheme="http",
            headers={"Cookie": f"{HTTP_SESSION_COOKIE_NAME}=plain-val"},
        )
        assert read_session_cookie(http_plain) == "plain-val"

        http_forged_proto = _make_request(
            scheme="http",
            client=("198.51.100.9", 12345),
            trusted_proxies="127.0.0.1",
            headers={
                "X-Forwarded-Proto": "https",
                "Cookie": f"{HTTP_SESSION_COOKIE_NAME}=plain-val",
            },
        )
        assert read_session_cookie(http_forged_proto) == "plain-val"

    def test_device_cookie_helpers_both_schemes(self) -> None:
        """silvasonic_device uses Max-Age=31536000, HttpOnly, SameSite=Strict and scheme Secure."""
        assert DEVICE_COOKIE_MAX_AGE_S == 31_536_000

        resp_https = Response()
        set_device_cookie(resp_https, "dev-id-1", is_https=True)
        hdr_https = resp_https.headers["set-cookie"]
        assert hdr_https.startswith(f"{DEVICE_COOKIE_NAME}=dev-id-1")
        assert "secure" in hdr_https.lower()
        assert "httponly" in hdr_https.lower()
        assert "samesite=strict" in hdr_https.lower()
        assert "path=/" in hdr_https.lower()
        assert "max-age=31536000" in hdr_https.lower()

        resp_http = Response()
        set_device_cookie(resp_http, "dev-id-1", is_https=False)
        hdr_http = resp_http.headers["set-cookie"]
        assert hdr_http.startswith(f"{DEVICE_COOKIE_NAME}=dev-id-1")
        assert "secure" not in hdr_http.lower()
        assert "httponly" in hdr_http.lower()
        assert "samesite=strict" in hdr_http.lower()
        assert "max-age=31536000" in hdr_http.lower()

        req = _make_request(headers={"Cookie": f"{DEVICE_COOKIE_NAME}=dev-id-1"})
        assert read_device_cookie(req) == "dev-id-1"

        clear_https = Response()
        clear_device_cookie(clear_https, is_https=True)
        clear_https_hdr = clear_https.headers["set-cookie"].lower()
        assert "max-age=0" in clear_https_hdr
        assert "secure" in clear_https_hdr
        assert "httponly" in clear_https_hdr
        assert "samesite=strict" in clear_https_hdr

        clear_http = Response()
        clear_device_cookie(clear_http, is_https=False)
        clear_http_hdr = clear_http.headers["set-cookie"].lower()
        assert "max-age=0" in clear_http_hdr
        assert "secure" not in clear_http_hdr
        assert "httponly" in clear_http_hdr
        assert "samesite=strict" in clear_http_hdr


@pytest.mark.unit
class TestCsrfValidator:
    """CSRF rules on unsafe methods without Bearer token across HTTP and HTTPS (R1, L-5)."""

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_safe_methods_bypass_csrf(self, method: str) -> None:
        """Safe methods pass without X-Silvasonic-Csrf."""
        verify_csrf(_make_request(method=method, headers={"Host": "station.local"}))

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_unsafe_methods_require_csrf_header_even_without_cookie(self, method: str) -> None:
        """Unsafe non-Bearer requests fail with 403 csrf_rejected without the header (L-5)."""
        req = _make_request(method=method, headers={"Host": "station.local"})
        with pytest.raises(ApiError) as exc:
            verify_csrf(req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    @pytest.mark.parametrize("bad_value", ["", "0", "true", "2"])
    def test_wrong_csrf_header_value_rejected(self, bad_value: str) -> None:
        """X-Silvasonic-Csrf must be exactly '1'."""
        req = _make_request(
            method="POST",
            headers={"Host": "station.local", CSRF_HEADER: bad_value},
        )
        with pytest.raises(ApiError) as exc:
            verify_csrf(req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    def test_bearer_token_bypasses_csrf_but_basic_auth_does_not(self) -> None:
        """Bearer auth skips CSRF; Basic auth is ignored and still requires CSRF."""
        bearer_req = _make_request(
            method="DELETE",
            headers={
                "Host": "station.local",
                "Authorization": "Bearer sst_opaque",
                "Origin": "https://other.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert extract_bearer_token(bearer_req) == "sst_opaque"
        verify_csrf(bearer_req)

        basic_req = _make_request(
            method="POST",
            headers={
                "Host": "station.local",
                "Authorization": "Basic dXNlcjpwYXNz",
            },
        )
        assert extract_bearer_token(basic_req) is None
        with pytest.raises(ApiError) as exc:
            verify_csrf(basic_req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    @pytest.mark.parametrize("site", ["same-origin", "none", "SAME-ORIGIN"])
    def test_allowed_sec_fetch_site_passes(self, site: str) -> None:
        """Sec-Fetch-Site same-origin or none passes with X-Silvasonic-Csrf: 1."""
        req = _make_request(
            method="POST",
            headers={"Host": "station.local", CSRF_HEADER: "1", "Sec-Fetch-Site": site},
        )
        verify_csrf(req)

    @pytest.mark.parametrize("site", ["cross-site", "same-site", "unknown"])
    def test_disallowed_sec_fetch_site_rejected(self, site: str) -> None:
        """Cross-site and same-site Sec-Fetch-Site values are rejected."""
        req = _make_request(
            method="POST",
            headers={"Host": "station.local", CSRF_HEADER: "1", "Sec-Fetch-Site": site},
        )
        with pytest.raises(ApiError) as exc:
            verify_csrf(req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    @pytest.mark.parametrize(
        ("scheme", "host", "origin"),
        [
            ("http", "station.local", "http://station.local"),
            ("http", "station.local", "http://station.local:80"),
            ("http", "station.local:8080", "http://station.local:8080"),
            ("https", "station.local", "https://station.local"),
            ("https", "station.local", "https://station.local:443"),
            ("https", "station.local:8443", "https://station.local:8443"),
            ("http", "[::1]:8000", "http://[::1]:8000"),
            ("https", "[::1]:8443", "https://[::1]:8443"),
        ],
    )
    def test_origin_matching_host_and_scheme_passes(
        self, scheme: str, host: str, origin: str
    ) -> None:
        """Matching Origin passes for both HTTP and HTTPS including default and custom ports."""
        req = _make_request(
            method="PATCH",
            scheme=scheme,
            headers={
                "Host": host,
                "Origin": origin,
                "Sec-Fetch-Site": "same-origin",
                CSRF_HEADER: "1",
            },
        )
        verify_csrf(req)

    @pytest.mark.parametrize(
        ("scheme", "host", "origin"),
        [
            ("http", "station.local", "http://evil.example"),
            ("http", "station.local:8080", "http://station.local:9090"),
            ("http", "station.local", "https://station.local"),
            ("https", "station.local", "http://station.local"),
            ("https", "station.local", "null"),
            ("http", "station.local", "http://station.local/extra"),
        ],
    )
    def test_mismatched_origin_rejected_even_with_same_origin_fetch_site(
        self, scheme: str, host: str, origin: str
    ) -> None:
        """Host, port, scheme or null Origin mismatch is rejected with 403 csrf_rejected."""
        req = _make_request(
            method="POST",
            scheme=scheme,
            headers={
                "Host": host,
                "Origin": origin,
                "Sec-Fetch-Site": "same-origin",
                CSRF_HEADER: "1",
            },
        )
        with pytest.raises(ApiError) as exc:
            verify_csrf(req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    def test_origin_checks_trusted_forwarded_host_and_proto_only(self) -> None:
        """Trusted proxy forwarded host/proto matches Origin; untrusted headers are ignored."""
        trusted_req = _make_request(
            method="POST",
            scheme="http",
            client=("127.0.0.1", 55555),
            trusted_proxies="127.0.0.1",
            headers={
                "Host": "api:8000",
                "X-Forwarded-Host": "station.example.org",
                "X-Forwarded-Proto": "https",
                "Origin": "https://station.example.org",
                CSRF_HEADER: "1",
            },
        )
        verify_csrf(trusted_req)

        untrusted_req = _make_request(
            method="POST",
            scheme="http",
            client=("198.51.100.9", 55555),
            trusted_proxies="127.0.0.1",
            headers={
                "Host": "station.local",
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Proto": "https",
                "Origin": "https://evil.example",
                CSRF_HEADER: "1",
            },
        )
        with pytest.raises(ApiError) as exc:
            verify_csrf(untrusted_req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"

    @pytest.mark.parametrize(
        ("host", "origin"),
        [
            ("station.local", "http://["),
            ("station.local", "http://[::1"),
            ("station.local", "http://bad[host"),
            ("station.local", "http://station.local:999999"),
            ("[", "http://station.local"),
            ("[::1", "http://station.local"),
        ],
    )
    def test_malformed_origin_or_host_returns_403_csrf_rejected_never_500(
        self, host: str, origin: str
    ) -> None:
        """Malformed Origin or Host headers raise 403 csrf_rejected, never ValueError/500 (L-1)."""
        req = _make_request(
            method="POST",
            scheme="http",
            headers={
                "Host": host,
                "Origin": origin,
                CSRF_HEADER: "1",
            },
        )
        with pytest.raises(ApiError) as exc:
            verify_csrf(req)
        assert exc.value.status == 403
        assert exc.value.code == "csrf_rejected"


@pytest.mark.unit
class TestRevocationBus:
    """In-process RevocationBus subscribe/publish and principal matching (R2)."""

    async def test_publish_delivers_to_subscribers_and_cleans_up_on_exit(self) -> None:
        """Subscribers receive published events, match principals, and unsubscribe on exit."""
        bus = RevocationBus()
        user_id = uuid.UUID(int=10)
        session_id = uuid.UUID(int=20)
        token_id = uuid.UUID(int=30)

        assert bus.subscriber_count == 0
        async with bus.subscribe() as q1, bus.subscribe() as q2:
            assert bus.subscriber_count == 2
            bus.publish(user_id=user_id)
            bus.publish(session_id=session_id)
            bus.publish(token_id=token_id)

            e1_a = await asyncio.wait_for(q1.get(), timeout=1.0)
            e1_b = await asyncio.wait_for(q1.get(), timeout=1.0)
            e1_c = await asyncio.wait_for(q1.get(), timeout=1.0)
            e2_a = await asyncio.wait_for(q2.get(), timeout=1.0)

        assert bus.subscriber_count == 0
        assert e1_a == RevocationEvent(user_id=user_id)
        assert e2_a == e1_a
        assert e1_b == RevocationEvent(session_id=session_id)
        assert e1_c == RevocationEvent(token_id=token_id)

        session_principal = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=user_id,
            username="alice",
            session_id=session_id,
        )
        token_principal = Principal(
            kind="token",
            role="viewer",
            owner_type="user",
            user_id=user_id,
            username="alice",
            token_id=token_id,
            token_name="cli",
        )
        other_principal = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=uuid.UUID(int=99),
            username="other",
            session_id=uuid.UUID(int=98),
        )
        assert e1_a.matches(session_principal) is True
        assert e1_a.matches(token_principal) is True
        assert e1_a.matches(other_principal) is False
        assert e1_b.matches(session_principal) is True
        assert e1_b.matches(token_principal) is False
        assert e1_c.matches(token_principal) is True
        assert e1_c.matches(session_principal) is False

    async def test_publish_with_no_identifiers_raises_and_overflow_fails_closed_then_recovers(
        self,
    ) -> None:
        """Empty publish raises; unfiltered overflow emits fail-closed sentinel until drained."""
        bus = RevocationBus(max_queue_size=2)
        with pytest.raises(ValueError):
            bus.publish()

        u1, u2, u3, u4 = (
            uuid.UUID(int=1),
            uuid.UUID(int=2),
            uuid.UUID(int=3),
            uuid.UUID(int=4),
        )
        async with bus.subscribe() as queue:
            bus.publish(user_id=u1)
            bus.publish(user_id=u2)
            bus.publish(user_id=u3)
            # Overflow collapses backlog into one sticky fail-closed sentinel.
            assert queue.qsize() == 1
            sentinel = queue.get_nowait()
            assert sentinel == RevocationEvent(overflow=True)
            # Once drained, normal event delivery resumes.
            bus.publish(user_id=u4)
            assert queue.get_nowait() == RevocationEvent(user_id=u4)

    async def test_paused_unfiltered_subscriber_does_not_lose_own_revocation_on_overflow(
        self,
    ) -> None:
        """A paused unfiltered subscriber fails closed instead of losing its revocation (L-3)."""
        bus = RevocationBus(max_queue_size=4)
        victim_id = uuid.UUID(int=101)
        victim = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=victim_id,
            username="victim",
            session_id=uuid.UUID(int=102),
        )
        async with bus.subscribe() as queue:
            bus.publish(user_id=victim_id)
            for idx in range(20):
                bus.publish(user_id=uuid.UUID(int=1_000 + idx))

            drained: list[RevocationEvent] = []
            while not queue.empty():
                drained.append(queue.get_nowait())

        assert any(event.matches(victim) for event in drained)

    async def test_per_principal_subscription_retains_own_revocation_past_other_traffic(
        self,
    ) -> None:
        """Per-principal subscription ignores unrelated revocations and keeps its own (L-3)."""
        bus = RevocationBus(max_queue_size=2)
        target_user = uuid.UUID(int=201)
        target_session = uuid.UUID(int=202)
        target = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=target_user,
            username="target",
            session_id=target_session,
        )
        bystander = Principal(
            kind="session",
            role="viewer",
            owner_type="user",
            user_id=uuid.UUID(int=301),
            username="bystander",
            session_id=uuid.UUID(int=302),
        )

        async with (
            bus.subscribe(principal=target) as target_q,
            bus.subscribe(principal=bystander) as bystander_q,
        ):
            bus.publish(session_id=target_session)
            for idx in range(20):
                bus.publish(user_id=uuid.UUID(int=2_000 + idx))

            assert bystander_q.empty()
            event = target_q.get_nowait()
            assert event == RevocationEvent(session_id=target_session)
            assert event.matches(target) is True
