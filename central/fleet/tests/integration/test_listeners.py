"""Two listeners: stations on the public one, reading and administration on loopback."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.core.schemas.fleet import MAX_REPORT_BYTES
from silvasonic.fleet import listeners as listeners_module
from silvasonic.fleet.app import FleetServer, public_app
from silvasonic.fleet.listeners import PUBLIC_MAX_HEADER_BYTES, Listeners
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.watch import Watch
from structlog.testing import capture_logs

from ._support import PREFIX, Contract, FakeClock, Fleet, Outbox, bearer, build_report

#: Every operation that reads or changes the fleet, as a request with its ids filled in.
#: ``{station}`` and ``{token}`` are replaced by ids that exist.
READ_AND_ADMINISTER = [
    ("GET", "/stations"),
    ("GET", "/stations/{station}"),
    ("PUT", "/stations/{station}"),
    ("PATCH", "/stations/{station}"),
    ("DELETE", "/stations/{station}"),
    ("GET", "/stations/{station}/stats/detections/timeline"),
    ("GET", "/stations/{station}/reports"),
    ("GET", "/alerts"),
    ("POST", "/alerts/0192f0a4-0000-7000-8000-000000000000/acknowledge"),
    ("GET", "/station-tokens"),
    ("POST", "/station-tokens"),
    ("DELETE", "/station-tokens/{token}"),
]


@pytest.fixture
async def public(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client on the public listener, over the same server as ``client``."""
    transport = httpx.ASGITransport(app=public_app(app.state.server))
    async with httpx.AsyncClient(transport=transport, base_url="http://fleet") as http:
        yield http


@pytest.mark.integration
class TestThePublicListener:
    @pytest.mark.parametrize(("method", "path"), READ_AND_ADMINISTER)
    async def test_reading_and_administration_do_not_exist_there(
        self,
        public: httpx.AsyncClient,
        client: httpx.AsyncClient,
        fleet: Fleet,
        method: str,
        path: str,
    ) -> None:
        """Even for a station and a token that exist, and with a body that is valid."""
        station = await fleet.add("Garten Nord")
        tokens = (await client.get(PREFIX + "/station-tokens")).json()["items"]
        url = PREFIX + path.format(station=station.id, token=tokens[0]["id"])
        body: dict[str, Any] | None = None
        if method == "POST":
            body = {"name": "Garten Süd"}
        elif method == "PUT":
            body = {"name": "Garten Süd", "group": "north"}
        elif method == "PATCH":
            body = {"lifecycle": "retired"}

        response = await public.request(method, url, json=body)

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "not_found"
        assert (await client.get(PREFIX + "/stations")).json()["items"] != []

    async def test_the_container_probe_is_not_there_either(self, public: httpx.AsyncClient) -> None:
        assert (await public.get("/healthy")).status_code == 404

    async def test_info_and_health_answer_there(
        self, public: httpx.AsyncClient, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        for path in ("/info", "/health"):
            response = await public.get(PREFIX + path)
            assert response.status_code == 200
            contract.assert_conforms(response)

        pub_info = (await public.get(PREFIX + "/info")).json()
        adm_info = (await client.get(PREFIX + "/info")).json()
        assert pub_info["software_version"] == ""
        assert pub_info["writes_enabled"] is False
        assert adm_info["software_version"] != ""
        assert adm_info["writes_enabled"] is True

    async def test_public_health_strips_internal_failure_details(
        self,
        public: httpx.AsyncClient,
        client: httpx.AsyncClient,
        watch: Watch,
        contract: Contract,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(watch, "stalled", lambda: True)
        pub = await public.get(PREFIX + "/health")
        adm = await client.get(PREFIX + "/health")
        assert pub.status_code == 503
        assert adm.status_code == 503
        contract.assert_conforms(pub)
        contract.assert_conforms(adm)
        assert pub.json()["code"] == "service_unavailable"
        assert adm.json()["code"] == "watch_stalled"

        monkeypatch.setattr(watch, "stalled", lambda: False)
        monkeypatch.setattr(watch, "undelivered", lambda: True)
        pub_u = await public.get(PREFIX + "/health")
        adm_u = await client.get(PREFIX + "/health")
        assert pub_u.status_code == 503
        assert adm_u.status_code == 503
        contract.assert_conforms(pub_u)
        contract.assert_conforms(adm_u)
        assert pub_u.json()["code"] == "service_unavailable"
        assert adm_u.json()["code"] == "messages_undelivered"

    async def test_a_report_delivered_there_is_read_on_the_admin_listener(
        self,
        public: httpx.AsyncClient,
        client: httpx.AsyncClient,
        watch: Watch,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        outbox: Outbox,
    ) -> None:
        """One server behind both: one database, one watch."""
        report = build_report(example, clock())

        response = await public.post(PREFIX + "/reports", json=report, headers=bearer(secret))

        assert response.status_code == 204
        [station] = (await client.get(PREFIX + "/stations")).json()["items"]
        assert station["id"] == report["station"]["id"]
        clock.advance(minutes=15)
        await watch.run_once()
        assert [message.title for message in outbox.take()] == ["Garten Nord is silent"]


def _settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **values: Any
) -> FleetServerSettings:
    for name in ("HOST", "PORT", "ADMIN_HOST", "ADMIN_PORT", "ADMIN_HOSTNAMES", "CONSOLE_DIR"):
        monkeypatch.delenv(f"SILVASONIC_FLEET_SERVER_{name}", raising=False)
    # Port 0: the system picks a free port for each listener.
    defaults: dict[str, Any] = {"DB_PATH": tmp_path / "fleet.db", "PORT": 0, "ADMIN_PORT": 0}
    return FleetServerSettings(**(defaults | values))


async def _raw(host: str, port: int, request: bytes) -> tuple[int, bytes]:
    """Send ``request`` as it is, over a socket; the status and the first bytes of the answer."""
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(request)
        await writer.drain()
        answer = await asyncio.wait_for(reader.read(65536), 10)
    finally:
        writer.close()
        await writer.wait_closed()
    return int(answer.split(b" ", 2)[1]), answer


async def _started(listeners: Listeners) -> asyncio.Task[None]:
    task = asyncio.create_task(listeners.serve())
    async with asyncio.timeout(10):
        while not listeners.started:
            assert not task.done(), "the listeners ended before they started"
            await asyncio.sleep(0.01)
    return task


@pytest.mark.integration
class TestTwoSockets:
    """The process as it runs: two ports, one event loop."""

    async def test_the_admin_listener_binds_to_loopback_unless_told_otherwise(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)
        try:
            admin_host, admin_port = Listeners.address(listeners.admin)
            public_host, public_port = Listeners.address(listeners.public)

            assert admin_host == "127.0.0.1"
            async with httpx.AsyncClient(trust_env=False) as http:
                on_public = await http.get(f"http://{public_host}:{public_port}{PREFIX}/stations")
                on_admin = await http.get(f"http://{admin_host}:{admin_port}{PREFIX}/stations")
                health = await http.get(f"http://{public_host}:{public_port}{PREFIX}/health")
            assert on_public.status_code == 404
            assert on_admin.status_code == 200
            assert on_admin.json()["items"] == []
            assert health.status_code == 200
        finally:
            listeners.stop()
            await task

    async def test_the_admin_listener_refuses_a_foreign_name_and_a_raw_api_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Over the parser the listener runs, not only through ASGITransport."""
        build = tmp_path / "console"
        build.mkdir()
        (build / "index.html").write_text("<!doctype html><title>Console</title>")
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1", CONSOLE_DIR=build)
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)
        try:
            host, port = Listeners.address(listeners.admin)
            page = await _raw(host, port, b"GET /stations HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            foreign = await _raw(
                host, port, b"GET /stations HTTP/1.1\r\nHost: attacker.example:8001\r\n\r\n"
            )
            dots = await _raw(
                host, port, b"GET /%2e%2e/api/v1/stations HTTP/1.1\r\nHost: localhost\r\n\r\n"
            )
        finally:
            listeners.stop()
            await task

        assert page[0] == 200
        assert b"text/html" in page[1]
        assert foreign[0] == 400
        assert b"invalid_host" in foreign[1]
        assert dots[0] == 404
        assert b"application/problem+json" in dots[1]

    async def test_the_public_listener_holds_a_bounded_number_of_connections(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Slow clients cannot pile up until the container runs out of memory (review P1)."""
        monkeypatch.setattr(listeners_module, "PUBLIC_CONCURRENCY", 2)
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)
        held: list[asyncio.StreamWriter] = []
        try:
            host, port = Listeners.address(listeners.public)
            admin_host, admin_port = Listeners.address(listeners.admin)
            for _ in range(2):
                _, writer = await asyncio.open_connection(host, port)
                # Headers that never end: a client that sends slowly.
                writer.write(b"POST /api/v1/reports HTTP/1.1\r\nHost: fleet\r\n")
                await writer.drain()
                held.append(writer)
            await asyncio.sleep(0.1)
            async with httpx.AsyncClient(trust_env=False) as http:
                refused = await http.get(f"http://{host}:{port}{PREFIX}/health")
                admin = await http.get(f"http://{admin_host}:{admin_port}{PREFIX}/stations")
                for writer in held:
                    writer.close()
                    await writer.wait_closed()
                held.clear()
                await asyncio.sleep(0.1)
                served = await http.get(f"http://{host}:{port}{PREFIX}/health")
        finally:
            for writer in held:
                writer.close()
            listeners.stop()
            await task

        assert refused.status_code == 503
        assert admin.status_code == 200, "the admin listener has no such limit"
        assert served.status_code == 200

    async def test_an_endless_header_is_cut_off_without_a_proxy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """h11 bounds the headers; httptools filled the memory (review of 2026-12-06, S1)."""
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)
        try:
            host, port = Listeners.address(listeners.public)
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(b"GET /api/v1/health HTTP/1.1\r\nHost: fleet\r\nX-Pad: ")
            # Four times the bound, and no end of the headers: httptools
            # would wait for more, holding all of it.
            writer.write(b"x" * (4 * PUBLIC_MAX_HEADER_BYTES))
            answer = b""
            # The server answers 400 and closes; the close may arrive as a
            # reset, the answer unread.
            with contextlib.suppress(ConnectionError):
                await writer.drain()
                answer = await asyncio.wait_for(reader.read(), 5)
            closed = reader.at_eof() or writer.is_closing() or answer == b""
            writer.close()
        finally:
            listeners.stop()
            await task

        assert listeners.public.config.http == "h11"
        assert answer == b"" or answer.startswith(b"HTTP/1.1 400"), answer[:80]
        assert closed

    async def test_a_refused_upload_does_not_keep_its_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A client without a token cannot go on feeding a body after its 401 (review B1, S1)."""
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)
        try:
            host, port = Listeners.address(listeners.public)
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(
                b"POST /api/v1/reports HTTP/1.1\r\nHost: fleet\r\n"
                b"Authorization: Bearer sft_unknown\r\nContent-Length: 100000\r\n\r\n{"
            )
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(), 5)
            writer.close()
        finally:
            listeners.stop()
            await task

        assert answer.startswith(b"HTTP/1.1 401")
        assert b"connection: close" in answer.lower()

    async def test_when_one_listener_ends_the_other_ends_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Half a server, answering stations and unreadable, is not left running."""
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        listeners = Listeners(FleetServer(settings, notifier=Outbox()))
        task = await _started(listeners)

        listeners.admin.should_exit = True
        async with asyncio.timeout(10):
            await task

        assert listeners.public.should_exit

    async def test_an_admin_listener_on_every_address_is_logged_at_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Allowed, for a machine whose firewall decides, but never silently."""
        settings = _settings(tmp_path, monkeypatch, ADMIN_HOST="0.0.0.0")
        server = FleetServer(settings, notifier=Outbox())

        with capture_logs() as logs:
            async with server.running():
                pass

        assert "fleet.admin_on_every_address" in [entry["event"] for entry in logs]

    async def test_public_listener_enforces_exact_256kib_body_limit_with_valid_token(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """F6: over real TCP on the public listener, MAX_REPORT_BYTES+1 is refused 413."""
        settings = _settings(tmp_path, monkeypatch, HOST="127.0.0.1")
        clock = FakeClock()
        listeners = Listeners(FleetServer(settings, clock=clock, notifier=Outbox()))
        task = await _started(listeners)
        try:
            public_host, public_port = Listeners.address(listeners.public)
            admin_host, admin_port = Listeners.address(listeners.admin)
            public_url = f"http://{public_host}:{public_port}{PREFIX}/reports"
            admin_base = f"http://{admin_host}:{admin_port}{PREFIX}"

            async with httpx.AsyncClient(trust_env=False) as http:
                created_over = await http.post(
                    f"{admin_base}/station-tokens",
                    json={"name": "limit-over"},
                    headers={"X-Silvasonic-Csrf": "1"},
                )
                assert created_over.status_code == 201
                token_over = created_over.json()["token"]

                created_ok = await http.post(
                    f"{admin_base}/station-tokens",
                    json={"name": "limit-exact"},
                    headers={"X-Silvasonic-Csrf": "1"},
                )
                assert created_ok.status_code == 201
                token_ok = created_ok.json()["token"]

                # Exact MAX_REPORT_BYTES + 1 bytes -> 413 payload_too_large.
                over_report = build_report(example, clock())
                over_report["station"]["padding"] = ""
                overhead = len(json.dumps(over_report).encode())
                over_report["station"]["padding"] = "x" * (MAX_REPORT_BYTES - overhead + 1)
                over_body = json.dumps(over_report).encode()
                assert len(over_body) == MAX_REPORT_BYTES + 1

                with capture_logs() as logs:
                    refused = await http.post(
                        public_url,
                        content=over_body,
                        headers={
                            **bearer(token_over),
                            "Content-Type": "application/json",
                        },
                    )
                assert refused.status_code == 413
                assert refused.headers["content-type"] == "application/problem+json"
                assert refused.json()["code"] == "payload_too_large"
                assert refused.headers.get("connection", "").lower() == "close"
                contract.assert_conforms(refused)
                refusal_logs = [e for e in logs if e.get("event") == "fleet.report_refused"]
                assert len(refusal_logs) == 1
                assert refusal_logs[0]["status"] == 413

                # Exact MAX_REPORT_BYTES bytes -> 204 accepted.
                exact_report = build_report(example, clock())
                exact_report["station"]["padding"] = ""
                exact_overhead = len(json.dumps(exact_report).encode())
                exact_report["station"]["padding"] = "x" * (MAX_REPORT_BYTES - exact_overhead)
                exact_body = json.dumps(exact_report).encode()
                assert len(exact_body) == MAX_REPORT_BYTES

                accepted = await http.post(
                    public_url,
                    content=exact_body,
                    headers={
                        **bearer(token_ok),
                        "Content-Type": "application/json",
                    },
                )
                assert accepted.status_code == 204
                stations = (await http.get(f"{admin_base}/stations")).json()["items"]
                assert [s["id"] for s in stations] == [exact_report["station"]["id"]]
        finally:
            listeners.stop()
            await task
