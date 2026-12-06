"""The Console's static build on the listener for reading and administration.

A stand-in build in a temporary directory, shaped as adapter-static writes
it: ``index.html`` and hashed files under ``_app/immutable/``.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.fleet.app import FleetServer, admin_app, public_app
from silvasonic.fleet.console import IMMUTABLE, MUTABLE
from silvasonic.fleet.settings import FleetServerSettings
from starlette.types import Message, Scope

from ._support import CONSOLE, HOST, PREFIX, Outbox

INDEX = b"<!doctype html><title>Console</title>"
SCRIPT = b"export const start = 1;"
SCRIPT_PATH = "/_app/immutable/entry/start.Bx1d2f3a.js"


@pytest.fixture
def build(tmp_path: Path) -> Path:
    """A build of the app, as adapter-static writes it."""
    directory = tmp_path / "console"
    (directory / "_app" / "immutable" / "entry").mkdir(parents=True)
    (directory / "index.html").write_bytes(INDEX)
    (directory / SCRIPT_PATH.lstrip("/")).write_bytes(SCRIPT)
    (directory / "_app" / "version.json").write_text('{"version":"1"}')
    (directory / "favicon.svg").write_text("<svg/>")
    return directory


@pytest.fixture
def server(settings: FleetServerSettings, build: Path) -> FleetServer:
    """A server whose settings name the build."""
    return FleetServer(settings.model_copy(update={"CONSOLE_DIR": build}), notifier=Outbox())


async def _raw_get(app: FastAPI, path: str) -> tuple[int, dict[str, str]]:
    """``GET path`` as it arrives, unnormalised: httpx would fold ``//`` and ``..``."""
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", HOST.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8001),
    }
    await app(scope, receive, send)
    start = sent[0]
    headers = {key.decode().lower(): value.decode() for key, value in start["headers"]}
    return start["status"], headers


def _client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://fleet", headers=CONSOLE)


@pytest.fixture
async def admin(server: FleetServer) -> AsyncIterator[httpx.AsyncClient]:
    """The admin listener with the build, its server running."""
    async with server.running(), _client(admin_app(server)) as http:
        yield http


@pytest.fixture
async def public(server: FleetServer) -> AsyncIterator[httpx.AsyncClient]:
    """The public listener over the same server and build, its server running."""
    async with server.running(), _client(public_app(server)) as http:
        yield http


@pytest.mark.integration
class TestTheAdminListenerServesTheBuild:
    @pytest.mark.parametrize("path", ["/", "/stations", "/stations/0192f0a4-0000/alerts"])
    async def test_a_page_address_gets_the_index_and_is_asked_for_again(
        self, admin: httpx.AsyncClient, path: str
    ) -> None:
        response = await admin.get(path)

        assert response.status_code == 200
        assert response.content == INDEX
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == MUTABLE

    @pytest.mark.parametrize("path", ["/", "/stations", SCRIPT_PATH, "/favicon.svg"])
    async def test_every_file_forbids_sniffing_and_framing(
        self, admin: httpx.AsyncClient, path: str
    ) -> None:
        """A page of the Console inside a foreign frame would turn a decoy click into its own."""
        response = await admin.get(path)

        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"

    async def test_a_hashed_file_is_kept_for_a_year(self, admin: httpx.AsyncClient) -> None:
        response = await admin.get(SCRIPT_PATH)

        assert response.status_code == 200
        assert response.content == SCRIPT
        assert response.headers["cache-control"] == IMMUTABLE

    @pytest.mark.parametrize("path", ["/favicon.svg", "/_app/version.json", "/index.html"])
    async def test_a_file_without_a_hash_is_asked_for_again(
        self, admin: httpx.AsyncClient, path: str
    ) -> None:
        response = await admin.get(path)

        assert response.status_code == 200
        assert response.headers["cache-control"] == MUTABLE

    async def test_a_missing_build_file_is_a_404_not_the_index(
        self, admin: httpx.AsyncClient
    ) -> None:
        """The index in its place would be run as a script."""
        response = await admin.get("/_app/immutable/entry/gone.0000.js")

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"

    async def test_head_answers_like_get(self, admin: httpx.AsyncClient) -> None:
        response = await admin.head("/stations")

        assert response.status_code == 200
        assert response.content == b""


@pytest.mark.integration
class TestTheApiStaysTheApi:
    @pytest.mark.parametrize("path", [PREFIX + "/nowhere", PREFIX + "/nowhere/deeper", "/api"])
    async def test_an_unknown_api_path_is_a_problem_document(
        self, admin: httpx.AsyncClient, path: str
    ) -> None:
        response = await admin.get(path)

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "not_found"

    @pytest.mark.parametrize(
        "path",
        [
            "//api/v1/stations",
            "//api/v1/nowhere",
            "/API/v1/stations",
            "/a/../api/v1/nowhere",
            "/Healthy/x",
            # A ".." above the root; Uvicorn decodes /%2e%2e/api/... to this.
            "/../api/v1/stations",
            "/a/../../api/v1/stations",
        ],
    )
    async def test_an_api_path_however_written_is_no_page(
        self, server: FleetServer, path: str
    ) -> None:
        """A script that joins its base URL badly gets a 404, not the Console's page."""
        async with server.running():
            status, headers = await _raw_get(admin_app(server), path)

        assert status == 404
        assert headers["content-type"] == "application/problem+json"

    async def test_a_wrong_method_on_a_route_stays_405(self, admin: httpx.AsyncClient) -> None:
        """A catch-all mount would take the path before the route's 405."""
        response = await admin.put(PREFIX + "/stations")

        assert response.status_code == 405
        assert response.headers["content-type"] == "application/problem+json"

    async def test_the_api_answers_beside_the_build(self, admin: httpx.AsyncClient) -> None:
        response = await admin.get(PREFIX + "/stations")

        assert response.status_code == 200
        assert response.json()["items"] == []

    async def test_healthy_is_the_probe_not_the_index(self, admin: httpx.AsyncClient) -> None:
        healthy = await admin.get("/healthy")
        posted = await admin.post("/healthy")

        assert healthy.json()["status"] == "ok"
        assert posted.status_code == 405

    async def test_a_page_write_is_no_file(self, admin: httpx.AsyncClient) -> None:
        response = await admin.post("/stations")

        assert response.status_code == 405


@pytest.mark.integration
class TestTheHostCheckCoversTheBuild:
    @pytest.mark.parametrize("path", ["/", "/stations", SCRIPT_PATH, "/healthy"])
    async def test_a_foreign_name_gets_no_file_and_no_probe(
        self, server: FleetServer, path: str
    ) -> None:
        """A rebound page could read the Console and its files otherwise."""
        transport = httpx.ASGITransport(app=admin_app(server))
        async with (
            server.running(),
            httpx.AsyncClient(transport=transport, base_url="http://attacker.example") as http,
        ):
            response = await http.get(path)

        assert response.status_code == 400
        assert response.json()["code"] == "invalid_host"


@pytest.mark.integration
class TestThePublicListenerServesNoBuild:
    @pytest.mark.parametrize("path", ["/", "/stations", "/index.html", SCRIPT_PATH])
    async def test_nothing_of_the_build_is_there(
        self, public: httpx.AsyncClient, path: str
    ) -> None:
        response = await public.get(path)

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        assert INDEX not in response.content


@pytest.mark.integration
class TestWithoutABuild:
    async def test_the_admin_listener_serves_the_api_alone(
        self, settings: FleetServerSettings, tmp_path: Path
    ) -> None:
        """Tests and a workstation run without a build; the image carries one."""
        server = FleetServer(
            settings.model_copy(update={"CONSOLE_DIR": tmp_path / "absent"}), notifier=Outbox()
        )
        async with server.running(), _client(admin_app(server)) as http:
            page = await http.get("/stations")
            api = await http.get(PREFIX + "/stations")

        assert page.status_code == 404
        assert api.status_code == 200
