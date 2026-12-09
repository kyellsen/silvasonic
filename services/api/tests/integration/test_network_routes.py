"""Integration tests: the ``/network`` routes against a fake network helper (ADR-0048).

The API runs on a station database as in the container and reaches a fake
helper through its socket path; the fake answers with the golden messages
of ``silvasonic.core.schemas.network``.  Every answer is checked against the
contract.  The API's own checks (writes off, an invalid body) come before
the helper; the helper decides about the last uplink; a trial is answered
as it starts; and the password shows in no answer and no log line.
"""

import time
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api.app import create_app
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas import network
from silvasonic.test_utils.network_helper import (
    FakeNetworkHelper,
    fake_network_helper,
    golden,
    refusal,
    short_socket_dir,
)

from ._factories import StaticStatus, Station
from .test_contract import CONTRACT_FILE, assert_conforms

NETWORK = "/api/v1/network"
NETWORKS = f"{NETWORK}/wifi/networks"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}
PASSWORD = "example-password"
NETWORK_ID = network.golden_message("remove_network.request")["args"]["network_id"]

#: Every operation of the tag, as a request: (method, path, body).
OPERATIONS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", NETWORK, None),
    ("PATCH", f"{NETWORK}/wifi", {"enabled": False}),
    ("GET", f"{NETWORK}/wifi/scan", None),
    ("GET", NETWORKS, None),
    ("POST", NETWORKS, {"ssid": "example-network", "password": PASSWORD}),
    ("PATCH", f"{NETWORKS}/{NETWORK_ID}", {"priority": 20}),
    ("DELETE", f"{NETWORKS}/{NETWORK_ID}", None),
    ("POST", f"{NETWORKS}/{NETWORK_ID}/connect", None),
]
WRITES = [operation for operation in OPERATIONS if operation[0] != "GET"]


def _ids(operation: tuple[str, str, Any]) -> str:
    return f"{operation[0]} {operation[1].removeprefix(NETWORK) or '/'}"


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@asynccontextmanager
async def _api(
    socket: Path, tmp_path: Path, workspace: Path, status: StaticStatus, *, writes: bool
) -> AsyncGenerator[httpx.AsyncClient]:
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    writer = create_station_engine(tmp_path / "silvasonic.db")
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
        API_WRITES_ENABLED=writes,
        NETWORK_HELPER_SOCKET=socket,
    )
    app = create_app(settings, engine=reader, status_source=status, writer=writer)
    assert app.state.network_helper.path == socket
    # Short timeouts: the station's 10 s and 20 s would only slow the tests.
    app.state.network_helper = NetworkHelper(socket, timeout_s=0.5, scan_timeout_s=1.0)
    headers = await Station(writer).bearer_headers("admin")
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://station", headers=headers
        ) as http:
            yield http
    finally:
        await reader.dispose()
        await writer.dispose()


@pytest.fixture
async def fake() -> AsyncIterator[FakeNetworkHelper]:
    """A fake network helper on its own socket."""
    async with fake_network_helper() as helper:
        yield helper


@pytest.fixture
async def api(
    station: Station, fake: FakeNetworkHelper, tmp_path: Path, workspace: Path, status: StaticStatus
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes on, talking to the fake helper."""
    async with _api(fake.path, tmp_path, workspace, status, writes=True) as http:
        yield http


@pytest.fixture
async def read_only_api(
    station: Station, fake: FakeNetworkHelper, tmp_path: Path, workspace: Path, status: StaticStatus
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes off (the default), talking to the fake helper."""
    async with _api(fake.path, tmp_path, workspace, status, writes=False) as http:
        yield http


async def _send(
    http: httpx.AsyncClient, method: str, path: str, body: dict[str, Any] | None = None, **kw: Any
) -> httpx.Response:
    headers = MERGE_PATCH if method == "PATCH" else {}
    return await http.request(method, path, json=body, headers=headers, **kw)


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == code


def _result(name: str) -> dict[str, Any]:
    result: dict[str, Any] = network.golden_message(name)["result"]
    return result


def _args(fake: FakeNetworkHelper) -> list[dict[str, Any]]:
    return [request["args"] for request in fake.received]


@pytest.mark.integration
class TestReads:
    """``GET /network``, the scan and the known networks."""

    async def test_status(self, read_only_api: httpx.AsyncClient, contract: dict[str, Any]) -> None:
        """The helper's status, as the contract has it; reads need no writes."""
        response = await read_only_api.get(NETWORK)
        assert response.status_code == 200
        assert_conforms(contract, response)
        assert response.json() == _result("status.response")

    async def test_scan_and_known_networks_are_pages(
        self, read_only_api: httpx.AsyncClient, contract: dict[str, Any]
    ) -> None:
        """Both lists come as one page."""
        for path, name in ((f"{NETWORK}/wifi/scan", "scan"), (NETWORKS, "list_networks")):
            response = await read_only_api.get(path)
            assert response.status_code == 200
            assert_conforms(contract, response)
            assert response.json() == {**_result(f"{name}.response"), "next_cursor": None}


@pytest.mark.integration
class TestWithoutHelper:
    """No helper: every operation answers 503 ``network_unavailable``, never 500."""

    @pytest.mark.parametrize("operation", OPERATIONS, ids=_ids)
    async def test_every_operation(
        self,
        station: Station,
        tmp_path: Path,
        workspace: Path,
        status: StaticStatus,
        contract: dict[str, Any],
        operation: tuple[str, str, dict[str, Any] | None],
    ) -> None:
        """No socket at the path, as on a development machine."""
        socket = short_socket_dir() / "network-helper.sock"
        async with _api(socket, tmp_path, workspace, status, writes=True) as http:
            response = await _send(http, *operation)
        _assert_problem(response, 503, "network_unavailable")
        assert_conforms(contract, response)

    async def test_default_path_is_the_hosts_socket(self) -> None:
        """Unset, the API looks where the helper puts its socket."""
        assert Path("/run/silvasonic/network-helper.sock") == ApiSettings().NETWORK_HELPER_SOCKET


@pytest.mark.integration
class TestWritesOff:
    """With writes off, a write is 403 before the helper or the body is looked at."""

    @pytest.mark.parametrize("operation", WRITES, ids=_ids)
    async def test_write_is_refused_without_asking_the_helper(
        self,
        read_only_api: httpx.AsyncClient,
        fake: FakeNetworkHelper,
        contract: dict[str, Any],
        operation: tuple[str, str, dict[str, Any] | None],
    ) -> None:
        """403 ``writes_disabled``; the helper heard nothing."""
        response = await _send(read_only_api, *operation)
        _assert_problem(response, 403, "writes_disabled")
        assert_conforms(contract, response)
        assert fake.received == []

    async def test_a_body_that_parses_is_403_even_when_invalid(
        self, read_only_api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """The switch comes before validation: a too-short password does not get a 422."""
        response = await read_only_api.post(NETWORKS, json={"ssid": "x", "password": "short"})
        _assert_problem(response, 403, "writes_disabled")
        assert fake.received == []

    async def test_a_body_that_is_not_json_is_422(
        self, read_only_api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """FastAPI reads the body before the dependencies: broken JSON is refused first."""
        response = await read_only_api.post(
            NETWORKS, content=b'{"ssid":', headers={"Content-Type": "application/json"}
        )
        _assert_problem(response, 422, "validation_failed")
        assert fake.received == []


@pytest.mark.integration
class TestWifiRadio:
    """``PATCH /network/wifi``: ``confirm`` goes to the helper, which decides."""

    async def test_switch_off(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """The answer is the radio after the change; ``confirm`` defaults to false."""
        response = await _send(api, "PATCH", f"{NETWORK}/wifi", {"enabled": False})
        assert response.status_code == 200
        assert_conforms(contract, response)
        assert response.json() == _result("update_wifi.response")
        assert _args(fake) == [network.golden_message("update_wifi.request")["args"]]

    async def test_confirm_passes_through(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """``?confirm=true`` reaches the helper; the API does not judge the uplink itself."""
        await _send(api, "PATCH", f"{NETWORK}/wifi", {"country": "DE"}, params={"confirm": True})
        assert _args(fake) == [{"country": "DE", "confirm": True}]

    async def test_last_uplink(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """409 ``last_uplink`` when the helper refuses."""
        fake.answers["update_wifi"] = golden("update_wifi.error")
        response = await _send(api, "PATCH", f"{NETWORK}/wifi", {"enabled": False})
        _assert_problem(response, 409, "last_uplink")
        assert_conforms(contract, response)

    @pytest.mark.parametrize(
        "body", [{}, {"enabled": None}, {"country": "de"}], ids=["empty", "null", "lowercase"]
    )
    async def test_invalid_body_does_not_reach_the_helper(
        self,
        api: httpx.AsyncClient,
        fake: FakeNetworkHelper,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """422 from the API's own validation."""
        response = await _send(api, "PATCH", f"{NETWORK}/wifi", body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert fake.received == []


@pytest.mark.integration
class TestAddNetwork:
    """``POST /network/wifi/networks``."""

    async def test_add(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """201 with the stored network; the helper got the golden request, password and all."""
        body = network.golden_message("add_network.request")["args"]
        with structlog.testing.capture_logs() as logs:
            response = await api.post(NETWORKS, json=body)
        assert response.status_code == 201
        assert_conforms(contract, response)
        assert response.json() == _result("add_network.response")
        assert _args(fake) == [body]
        assert PASSWORD not in response.text
        assert PASSWORD not in repr(logs)

    async def test_open_network(self, api: httpx.AsyncClient, fake: FakeNetworkHelper) -> None:
        """No password: the defaults and an explicit ``null`` reach the helper."""
        await api.post(NETWORKS, json={"ssid": "example-guest"})
        assert _args(fake) == [
            {"ssid": "example-guest", "password": None, "hidden": False, "priority": 0}
        ]

    async def test_refused_while_a_trial_runs(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """409 ``conflict``: a profile added during a trial would go with its rollback."""
        fake.answers["add_network"] = refusal("trial_running")
        response = await api.post(NETWORKS, json={"ssid": "example-guest"})
        _assert_problem(response, 409, "conflict")
        assert_conforms(contract, response)

    async def test_helper_refuses_as_invalid(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """The helper's ``invalid`` is a 422 naming the field, never its value."""
        fake.answers["add_network"] = golden("add_network.error")
        with structlog.testing.capture_logs() as logs:
            response = await api.post(NETWORKS, json={"ssid": "x", "password": PASSWORD})
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert response.json()["errors"] == [{"pointer": "/password", "code": "too_short"}]
        assert PASSWORD not in response.text
        assert PASSWORD not in repr(logs)


@pytest.mark.integration
class TestPasswordNeverAnswered:
    """A 422 of the API's own validation repeats neither the password nor logs it."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("POST", NETWORKS, {"ssid": "example-network", "password": "Qx7-pw!"}),
            ("POST", NETWORKS, {"password": PASSWORD}),
            ("POST", NETWORKS, {"ssid": "example-network", "password": PASSWORD, "priority": 5000}),
            ("POST", NETWORKS, {"ssid": "x" * 33, "password": PASSWORD}),
            ("PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": "Qx7-pw!"}),
            ("PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": PASSWORD, "priority": "high"}),
            ("PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": PASSWORD, "hidden": None}),
            ("PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": PASSWORD, "pasword": PASSWORD}),
        ],
        ids=[
            "post-too-short",
            "post-no-ssid",
            "post-bad-priority",
            "post-long-ssid",
            "patch-too-short",
            "patch-bad-priority",
            "patch-null-hidden",
            "patch-unknown-field",
        ],
    )
    async def test_invalid_body(
        self,
        api: httpx.AsyncClient,
        fake: FakeNetworkHelper,
        contract: dict[str, Any],
        method: str,
        path: str,
        body: dict[str, Any],
    ) -> None:
        """422 ``validation_failed``; neither the answer nor a log line holds the password."""
        password = body["password"]
        with structlog.testing.capture_logs() as logs:
            response = await _send(api, method, path, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert response.json()["errors"]
        assert password not in response.text
        assert password not in repr(logs)
        assert fake.received == []


@pytest.mark.integration
class TestUpdateNetwork:
    """``PATCH /network/wifi/networks/{network_id}``."""

    async def test_priority_answers_the_network(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """200 with the changed network; only the field sent reaches the helper."""
        fake.answers["update_network"] = golden("update_network.response-priority")
        response = await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"priority": 20})
        assert response.status_code == 200
        assert_conforms(contract, response)
        assert response.json() == _result("update_network.response-priority")["network"]
        assert _args(fake) == [network.golden_message("update_network.request-priority")["args"]]

    async def test_new_password_answers_the_running_trial(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """202 with the trial as it starts, naming the profile it replaces."""
        body = {"password": "another-password"}
        response = await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", body)
        assert response.status_code == 202
        assert_conforms(contract, response)
        trial = response.json()
        assert trial == _result("update_network.response")["trial"]
        assert trial["outcome"] == "running" and trial["replaces_network_id"] == NETWORK_ID
        assert "another-password" not in response.text
        assert fake.ops() == ["update_network"]

    async def test_null_password_opens_the_network(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """``null`` is sent as ``null``; an absent password is not sent at all."""
        fake.answers["update_network"] = golden("update_network.response-priority")
        await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": None})
        await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"hidden": True})
        assert _args(fake) == [
            {"network_id": NETWORK_ID, "password": None},
            {"network_id": NETWORK_ID, "hidden": True},
        ]

    async def test_trial_running(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """409 ``conflict`` while another trial runs."""
        fake.answers["update_network"] = golden("update_network.error")
        response = await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"priority": 1})
        _assert_problem(response, 409, "conflict")
        assert_conforms(contract, response)


@pytest.mark.integration
class TestDeleteNetwork:
    """``DELETE /network/wifi/networks/{network_id}``."""

    async def test_delete(self, api: httpx.AsyncClient, fake: FakeNetworkHelper) -> None:
        """204 without a body; ``confirm`` false by default."""
        response = await api.delete(f"{NETWORKS}/{NETWORK_ID}")
        assert response.status_code == 204
        assert response.content == b""
        assert _args(fake) == [network.golden_message("remove_network.request")["args"]]

    async def test_last_uplink_then_confirmed(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """The helper refuses without ``confirm``; with it the API asks again as told."""
        fake.answers["remove_network"] = golden("remove_network.error")
        response = await api.delete(f"{NETWORKS}/{NETWORK_ID}")
        _assert_problem(response, 409, "last_uplink")
        assert_conforms(contract, response)
        fake.answers["remove_network"] = golden("remove_network.response")
        response = await api.delete(f"{NETWORKS}/{NETWORK_ID}", params={"confirm": "true"})
        assert response.status_code == 204
        assert [args["confirm"] for args in _args(fake)] == [False, True]

    async def test_not_found(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """404 for a profile the helper does not know."""
        fake.answers["remove_network"] = refusal("not_found")
        response = await api.delete(f"{NETWORKS}/gone")
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)


@pytest.mark.integration
class TestConnect:
    """``POST /network/wifi/networks/{network_id}/connect``: answered as the trial starts."""

    async def test_answers_the_running_trial_without_waiting(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """202 at once, one request to the helper, no polling of ``status``."""
        network_id = network.golden_message("connect.request")["args"]["network_id"]
        started = time.monotonic()
        response = await api.post(f"{NETWORKS}/{network_id}/connect")
        assert time.monotonic() - started < 2.0  # generous: CI under load
        assert response.status_code == 202
        assert_conforms(contract, response)
        assert response.json()["outcome"] == "running"
        assert response.json()["finished_at"] is None
        assert fake.ops() == ["connect"]

    async def test_outcome_comes_through_status(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """The outcome is ``last_trial`` of a later ``GET /network``."""
        await api.post(f"{NETWORKS}/{NETWORK_ID}/connect")
        status = (await api.get(NETWORK)).json()
        assert status["last_trial"]["outcome"] == "connected"
        assert fake.ops() == ["connect", "status"]

    async def test_not_found(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper, contract: dict[str, Any]
    ) -> None:
        """404 for a profile the helper does not know."""
        fake.answers["connect"] = golden("connect.error")
        response = await api.post(f"{NETWORKS}/gone/connect")
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)


def _writes(logs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in entry.items() if key not in {"at", "log_level", "event"}}
        for entry in logs
        if entry.get("event") == "api.write"
    ]


@pytest.mark.integration
class TestAudit:
    """Every accepted change logs one ``api.write`` line, without the password (ADR-0048 §2.3)."""

    async def test_radio(self, api: httpx.AsyncClient) -> None:
        """The changed fields, their new values and ``confirm``."""
        with structlog.testing.capture_logs() as logs:
            await _send(
                api, "PATCH", f"{NETWORK}/wifi", {"enabled": False}, params={"confirm": True}
            )
        assert _writes(logs) == [
            {
                "resource": "wifi",
                "op": "update_wifi",
                "id": "radio",
                "fields": ["enabled"],
                "confirm": True,
                "enabled": False,
            }
        ]

    async def test_add(self, api: httpx.AsyncClient) -> None:
        """The new network's id and name, ``password: set``, never the password."""
        body = network.golden_message("add_network.request")["args"]
        with structlog.testing.capture_logs() as logs:
            await api.post(NETWORKS, json=body)
        assert _writes(logs) == [
            {
                "resource": "wifi_network",
                "op": "add_network",
                "id": _result("add_network.response")["id"],
                "fields": ["hidden", "password", "priority", "ssid"],
                "ssid": "example-network",
                "password": "set",
            }
        ]
        assert PASSWORD not in repr(logs)

    async def test_new_password_names_the_trial_profile(self, api: httpx.AsyncClient) -> None:
        """A password change: ``password: set`` and the profile being tried."""
        with structlog.testing.capture_logs() as logs:
            await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": "another-password"})
        (line,) = _writes(logs)
        assert line["password"] == "set" and line["fields"] == ["password"]
        assert line["trial_network_id"] == _result("update_network.response")["trial"]["network_id"]
        assert "another-password" not in repr(logs)

    async def test_password_removed(self, api: httpx.AsyncClient, fake: FakeNetworkHelper) -> None:
        """Making a network open is ``password: removed``."""
        fake.answers["update_network"] = golden("update_network.response-open")
        with structlog.testing.capture_logs() as logs:
            await _send(api, "PATCH", f"{NETWORKS}/{NETWORK_ID}", {"password": None})
        (line,) = _writes(logs)
        assert line["password"] == "removed"

    async def test_remove_with_confirm(self, api: httpx.AsyncClient) -> None:
        """Which network went, and that it was confirmed."""
        with structlog.testing.capture_logs() as logs:
            await api.delete(f"{NETWORKS}/{NETWORK_ID}", params={"confirm": "true"})
        assert _writes(logs) == [
            {
                "resource": "wifi_network",
                "op": "remove_network",
                "id": NETWORK_ID,
                "fields": [],
                "confirm": True,
            }
        ]

    async def test_connect(self, api: httpx.AsyncClient) -> None:
        """Which network is being tried."""
        with structlog.testing.capture_logs() as logs:
            await api.post(f"{NETWORKS}/{NETWORK_ID}/connect")
        assert _writes(logs) == [
            {"resource": "wifi_network", "op": "connect", "id": NETWORK_ID, "fields": []}
        ]

    async def test_refused_change_logs_no_write(
        self, api: httpx.AsyncClient, fake: FakeNetworkHelper
    ) -> None:
        """Nothing changed, nothing in the audit."""
        fake.answers["remove_network"] = golden("remove_network.error")
        with structlog.testing.capture_logs() as logs:
            await api.delete(f"{NETWORKS}/{NETWORK_ID}")
        assert _writes(logs) == []


@pytest.mark.integration
class TestHelperMisbehaves:
    """An answer the API cannot trust is 503, never 500."""

    @pytest.mark.parametrize(
        "changes",
        [{"v": 2}, {"id": "0193f1c2-0000-7000-8000-000000000000"}],
        ids=["other-version", "foreign-id"],
    )
    async def test_envelope(
        self,
        api: httpx.AsyncClient,
        fake: FakeNetworkHelper,
        contract: dict[str, Any],
        changes: dict[str, Any],
    ) -> None:
        """Another interface version, or an answer to another request."""
        fake.answers["status"] = golden("status.response", **changes)
        response = await api.get(NETWORK)
        _assert_problem(response, 503, "network_unavailable")
        assert_conforms(contract, response)

    @pytest.mark.parametrize("code", ["unsupported_operation", "unsupported_version", "internal"])
    async def test_helper_failure(
        self,
        api: httpx.AsyncClient,
        fake: FakeNetworkHelper,
        contract: dict[str, Any],
        code: str,
    ) -> None:
        """An op or a version the helper does not know, or its own failure."""
        fake.answers["connect"] = refusal(code)
        response = await api.post(f"{NETWORKS}/{NETWORK_ID}/connect")
        _assert_problem(response, 503, "network_unavailable")
        assert_conforms(contract, response)
