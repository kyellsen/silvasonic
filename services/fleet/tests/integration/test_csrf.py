"""The CSRF check of the listener for reading and administration (ADR-0034).

``client`` sends the Console's header; these tests use clients without it.
"""

import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.fleet import models
from silvasonic.fleet.__main__ import build_parser, run_token_command
from silvasonic.fleet.app import public_app
from silvasonic.fleet.settings import FleetServerSettings
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import CONSOLE, PREFIX, Contract, FakeClock, Fleet, bearer, build_report

#: Every operation of the admin listener that changes something.  ``{station}``
#: and ``{token}`` are replaced by ids that exist; the alert id is any.
WRITES = [
    ("PUT", "/stations/{station}", {"name": "Bench One", "group": "north"}),
    ("PATCH", "/stations/{station}", {"lifecycle": "retired"}),
    ("DELETE", "/stations/{station}", None),
    ("POST", "/alerts/0192f0a4-0000-7000-8000-000000000000/acknowledge", None),
    ("POST", "/station-tokens", {"name": "Garten Süd"}),
    ("DELETE", "/station-tokens/{token}", None),
]


def _client(app: FastAPI, **headers: str) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://fleet", headers=headers)


@pytest.fixture
async def browser(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """A client on the admin listener that sends the proxy's login and no CSRF header."""
    async with _client(app, Authorization="Basic b3BlcmF0b3I6c2VjcmV0=") as http:
        yield http


@pytest.fixture
async def public(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """A client on the public listener, over the same server, without the header."""
    async with _client(public_app(app.state.server)) as http:
        yield http


async def _counts(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    """Stations and tokens in the database."""
    async with sessions() as session:
        stations = await session.scalar(select(func.count()).select_from(models.Station))
        tokens = await session.scalar(select(func.count()).select_from(models.Token))
    return stations or 0, tokens or 0


@pytest.mark.integration
class TestTheAdminListener:
    @pytest.mark.parametrize(("method", "path", "body"), WRITES)
    async def test_a_write_without_the_header_is_refused_and_changes_nothing(
        self,
        browser: httpx.AsyncClient,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: async_sessionmaker[AsyncSession],
        contract: Contract,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        station = await fleet.add("Garten Nord")
        tokens = (await client.get(PREFIX + "/station-tokens")).json()["items"]
        url = PREFIX + path.format(station=station.id, token=tokens[0]["id"])
        before = await _counts(sessions)

        response = await browser.request(method, url, json=body)

        assert response.status_code == 403
        assert response.headers["content-type"] == "application/problem+json"
        problem = response.json()
        assert problem["code"] == "csrf_rejected"
        assert problem["request_id"] == response.headers["x-request-id"]
        contract.assert_conforms(response)
        assert await _counts(sessions) == before

    async def test_the_reserved_acknowledge_without_a_body_is_refused_before_it_is_reserved(
        self, browser: httpx.AsyncClient, client: httpx.AsyncClient
    ) -> None:
        """The check comes before routing: the planned operation answers 404 only with it."""
        url = PREFIX + "/alerts/0192f0a4-0000-7000-8000-000000000000/acknowledge"

        refused = await browser.post(url)
        reserved = await client.post(url)

        assert refused.status_code == 403
        assert refused.json()["code"] == "csrf_rejected"
        assert reserved.status_code == 404
        assert reserved.json()["code"] == "module_unavailable"

    @pytest.mark.parametrize("value", ["0", "true", "", "1 "])
    async def test_only_the_value_one_counts(self, app: FastAPI, value: str) -> None:
        async with _client(app, **{"X-Silvasonic-Csrf": value}) as http:
            response = await http.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == 403

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    async def test_a_method_that_changes_nothing_needs_no_header(
        self, browser: httpx.AsyncClient, method: str
    ) -> None:
        response = await browser.request(method, PREFIX + "/stations")

        assert response.status_code != 403

    async def test_a_report_with_its_token_needs_no_header(
        self, browser: httpx.AsyncClient, secret: str, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        """A station token is no credential a browser sends by itself (contract: Authentication)."""
        response = await browser.post(
            PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 204

    @pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
    async def test_only_a_post_of_a_report_is_exempt(
        self, browser: httpx.AsyncClient, method: str
    ) -> None:
        """A route added later on the path with another method is not exempt by accident."""
        response = await browser.request(method, PREFIX + "/reports")

        assert response.status_code == 403

    @pytest.mark.parametrize("path", ["/reports/", "/Reports"])
    async def test_the_exemption_is_the_exact_path(
        self, browser: httpx.AsyncClient, path: str
    ) -> None:
        response = await browser.post(PREFIX + path)

        assert response.status_code == 403

    async def test_an_unknown_path_is_refused_as_well(self, browser: httpx.AsyncClient) -> None:
        """The check knows no routes, so a route added later is covered by it."""
        response = await browser.post(PREFIX + "/nowhere")

        assert response.status_code == 403


@pytest.mark.integration
class TestTheOrigin:
    """With the header, the browser must still say the request is the Console's own."""

    @pytest.mark.parametrize("site", ["cross-site", "same-site", "CROSS-SITE"])
    async def test_a_request_from_another_site_is_refused(self, app: FastAPI, site: str) -> None:
        async with _client(app, **CONSOLE, **{"Sec-Fetch-Site": site}) as http:
            response = await http.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == 403
        assert response.json()["code"] == "csrf_rejected"

    @pytest.mark.parametrize("site", ["same-origin", "none"])
    async def test_the_own_origin_and_the_user_pass(self, app: FastAPI, site: str) -> None:
        async with _client(app, **CONSOLE, **{"Sec-Fetch-Site": site}) as http:
            response = await http.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == 201

    @pytest.mark.parametrize(
        ("origin", "status"),
        [
            ("http://fleet", 201),
            ("http://attacker.example", 403),
            ("null", 403),
            ("http://fleet:8001", 403),
        ],
    )
    async def test_without_sec_fetch_site_the_origin_decides(
        self, app: FastAPI, origin: str, status: int
    ) -> None:
        """An older browser sends ``Origin`` alone; it must name the host asked."""
        async with _client(app, **CONSOLE, Origin=origin) as http:
            response = await http.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == status

    async def test_sec_fetch_site_outranks_the_origin(self, app: FastAPI) -> None:
        headers = {**CONSOLE, "Sec-Fetch-Site": "cross-site", "Origin": "http://fleet"}
        async with _client(app, **headers) as http:
            response = await http.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == 403

    async def test_a_report_from_another_site_is_taken(
        self, app: FastAPI, secret: str, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        """The station's token is its proof; the origin headers are a browser's."""
        async with _client(app, **{"Sec-Fetch-Site": "cross-site"}) as http:
            response = await http.post(
                PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(secret)
            )

        assert response.status_code == 204


@pytest.mark.integration
class TestWhatTheCheckLeavesAlone:
    async def test_the_public_listener_takes_a_report_without_the_header(
        self, public: httpx.AsyncClient, secret: str, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        response = await public.post(
            PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 204

    async def test_the_public_listener_answers_an_admin_write_with_404_not_403(
        self, public: httpx.AsyncClient
    ) -> None:
        """It has no CSRF check: the operation does not exist there at all."""
        response = await public.post(PREFIX + "/station-tokens", json={"name": "Garten Süd"})

        assert response.status_code == 404
        assert response.json()["code"] == "not_found"

    async def test_the_token_command_needs_no_header(
        self,
        settings: FleetServerSettings,
        public: httpx.AsyncClient,
        clock: FakeClock,
        example: dict[str, Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``podman exec … token create`` opens the database, not the admin listener."""
        arguments = build_parser().parse_args(["token", "create", "--name", "Garten Nord"])
        assert await run_token_command(arguments, settings) == 0
        found = re.search(r"^token:\s+(\S+)$", capsys.readouterr().out, flags=re.MULTILINE)
        assert found, "the command printed no token"

        response = await public.post(
            PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(found.group(1))
        )

        assert response.status_code == 204
