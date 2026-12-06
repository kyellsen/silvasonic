"""The host names the listener for reading and administration answers to.

A page that reaches the listener under its own name by DNS rebinding is
same-origin for the browser and passes the CSRF check; its ``Host`` header
still names it.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.fleet.app import FleetServer, admin_app, public_app
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token
from starlette.types import Message, Scope

from ._support import CONSOLE, PREFIX, Outbox, bearer, build_report


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FleetServer:
    """A server with the default host names: loopback only."""
    monkeypatch.delenv("SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES", raising=False)
    settings = FleetServerSettings(DB_PATH=tmp_path / "fleet.db")
    return FleetServer(settings, notifier=Outbox())


@pytest.fixture
async def running(server: FleetServer) -> AsyncIterator[FleetServer]:
    async with server.running():
        yield server


def _client(app: Any, base_url: str, **headers: str) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url=base_url, headers=headers)


@pytest.mark.integration
class TestTheAdminListener:
    @pytest.mark.parametrize(
        "base_url",
        ["http://localhost", "http://127.0.0.1:8001", "http://[::1]:8001", "http://LOCALHOST."],
    )
    async def test_it_answers_to_loopback_by_default(
        self, running: FleetServer, base_url: str
    ) -> None:
        async with _client(admin_app(running), base_url) as http:
            response = await http.get(PREFIX + "/stations")

        assert response.status_code == 200

    @pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
    async def test_a_foreign_name_is_refused_also_with_the_csrf_header(
        self, running: FleetServer, method: str
    ) -> None:
        """Reading too: a rebound page would read the station list."""
        async with _client(admin_app(running), "http://attacker.example:8001", **CONSOLE) as http:
            response = await http.request(method, PREFIX + "/station-tokens")

        assert response.status_code == 400
        assert response.headers["content-type"] == "application/problem+json"
        problem = response.json()
        assert problem["code"] == "invalid_host"
        assert problem["request_id"] == response.headers["x-request-id"]

    @pytest.mark.parametrize(
        "host",
        [
            "localhost.evil.example",
            "evil-localhost",
            "evil.localhost",
            "evil@localhost",
            "localhost@evil.example",
            "127.0.0.1.evil.example",
            "[::2]:8001",
        ],
    )
    async def test_a_name_that_only_contains_a_loopback_name_is_refused(
        self, running: FleetServer, host: str
    ) -> None:
        """The match is the whole name: no prefix, suffix or user part counts."""
        async with _client(admin_app(running), "http://localhost", Host=host) as http:
            response = await http.get(PREFIX + "/stations")

        assert response.status_code == 400

    async def test_x_forwarded_host_is_not_read(self, running: FleetServer) -> None:
        """Only the proxy's ``Host`` counts; a header the client writes does not."""
        headers = {"Host": "attacker.example", "X-Forwarded-Host": "localhost"}
        async with _client(admin_app(running), "http://localhost", **headers) as http:
            response = await http.get(PREFIX + "/stations")

        assert response.status_code == 400

    async def test_a_listed_name_is_answered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The proxy's name or the tailnet name, as the operator lists it."""
        monkeypatch.setenv(
            "SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES", "fleet.example.org, station-hub.tail0.ts.net"
        )
        server = FleetServer(FleetServerSettings(DB_PATH=tmp_path / "fleet.db"), notifier=Outbox())
        async with server.running():
            app = admin_app(server)
            async with _client(app, "https://fleet.example.org", **CONSOLE) as proxy:
                created = await proxy.post(PREFIX + "/station-tokens", json={"name": "Garten"})
            async with _client(app, "http://station-hub.tail0.ts.net:8001") as tailnet:
                listed = await tailnet.get(PREFIX + "/station-tokens")
            async with _client(app, "http://localhost") as loopback:
                refused = await loopback.get(PREFIX + "/station-tokens")

        assert created.status_code == 201
        assert listed.status_code == 200
        assert refused.status_code == 400, "a list replaces the defaults"

    async def test_a_request_without_a_host_is_refused(self, running: FleetServer) -> None:
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.0",
            "method": "GET",
            "scheme": "http",
            "path": PREFIX + "/stations",
            "raw_path": (PREFIX + "/stations").encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 8001),
        }
        await admin_app(running)(scope, receive, send)

        assert sent[0]["status"] == 400

    async def test_a_report_is_taken_under_any_name(
        self, running: FleetServer, example: dict[str, Any]
    ) -> None:
        """A station reports to the name it knows; its token is its proof."""
        async with running.write_sessions() as session:
            _, secret = await create_token(session, "Garten Nord", now=running.clock())
            await session.commit()
        async with _client(admin_app(running), "http://somewhere.example") as http:
            response = await http.post(
                PREFIX + "/reports",
                json=build_report(example, running.clock()),
                headers=bearer(secret),
            )

        assert response.status_code == 204


@pytest.mark.integration
class TestThePublicListener:
    async def test_it_answers_to_any_name(self, running: FleetServer) -> None:
        """Stations reach it under whatever name or address they were given."""
        async with _client(public_app(running), "http://attacker.example") as http:
            response = await http.get(PREFIX + "/health")

        assert response.status_code in (200, 503)
