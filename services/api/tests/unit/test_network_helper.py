"""Unit tests: the API's client of the network helper (``silvasonic.api.network_helper``).

The client talks to a fake helper on a Unix socket that answers with the
golden messages of ``silvasonic.core.schemas.network``.  Every way the
helper can fail to answer is ``503 network_unavailable``, never a ``500``;
a refusal is the problem the contract names; the password crosses the
socket once, in plain text, and nowhere else.
"""

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
import structlog
from pydantic import SecretStr
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.api.problems import ApiError
from silvasonic.core.schemas import network
from silvasonic.test_utils.network_helper import (
    FakeNetworkHelper,
    fake_network_helper,
    golden,
    hang_up,
    raw,
    refusal,
    short_socket_dir,
    silent,
)

PASSWORD = "example-password"


@pytest.fixture
async def fake() -> AsyncIterator[FakeNetworkHelper]:
    """A fake helper on its own socket."""
    async with fake_network_helper() as helper:
        yield helper


@pytest.fixture
def client(fake: FakeNetworkHelper) -> NetworkHelper:
    """The API's client of the fake, with short timeouts."""
    return NetworkHelper(fake.path, timeout_s=0.5, scan_timeout_s=1.5)


def without_id(message: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in message.items() if key != "id"}


def golden_result(name: str) -> dict[str, Any]:
    result: dict[str, Any] = network.golden_message(name)["result"]
    return result


async def refused(call: Any) -> ApiError:
    with pytest.raises(ApiError) as caught:
        await call
    return caught.value


def add_args() -> network.AddNetworkArgs:
    """The arguments of the golden ``add_network`` request."""
    return network.AddNetworkArgs.model_validate(
        network.golden_message("add_network.request")["args"]
    )


@pytest.mark.unit
class TestOperations:
    """Each operation sends its golden request and reads its golden answer."""

    async def test_status(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """``status`` reads the uplink, the radio and the last trial."""
        status = await client.status()
        assert status.model_dump(mode="json") == golden_result("status.response")
        assert [without_id(r) for r in fake.received] == [
            without_id(network.golden_message("status.request"))
        ]

    async def test_update_wifi_passes_confirm_through(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """``confirm`` reaches the helper as the client gave it, ``false`` included."""
        radio = await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        assert radio.model_dump(mode="json") == golden_result("update_wifi.response")
        await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=True))
        sent = [without_id(r) for r in fake.received]
        assert sent[0] == without_id(network.golden_message("update_wifi.request"))
        assert sent[1]["args"] == {"enabled": False, "confirm": True}

    async def test_scan_and_list(self, client: NetworkHelper) -> None:
        """Both lists come back as the helper sent them."""
        scan = await client.scan()
        known = await client.list_networks()
        assert scan.model_dump(mode="json") == golden_result("scan.response")
        assert known.model_dump(mode="json") == golden_result("list_networks.response")

    async def test_add_network_sends_the_password_once_in_plain_text(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """The socket line is the golden request; the answer has no password."""
        stored = await client.add_network(add_args())
        assert stored.model_dump(mode="json") == golden_result("add_network.response")
        (request,) = fake.received
        assert without_id(request) == without_id(network.golden_message("add_network.request"))
        assert request["args"]["password"] == PASSWORD
        assert PASSWORD not in stored.model_dump_json()

    async def test_update_network_answers_a_trial_or_the_network(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """A new password starts a trial; a new priority changes the network."""
        trial = await client.update_network(
            network.UpdateNetworkArgs.model_validate(
                network.golden_message("update_network.request")["args"]
            )
        )
        assert trial.trial is not None and trial.trial.outcome == "running"
        fake.answers["update_network"] = golden("update_network.response-priority")
        changed = await client.update_network(
            network.UpdateNetworkArgs.model_validate(
                network.golden_message("update_network.request-priority")["args"]
            )
        )
        assert changed.network is not None and changed.network.priority == 20
        assert [without_id(r) for r in fake.received] == [
            without_id(network.golden_message("update_network.request")),
            without_id(network.golden_message("update_network.request-priority")),
        ]

    async def test_remove_and_connect(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """``remove_network`` carries ``confirm``; ``connect`` answers the running trial."""
        await client.remove_network(
            network.RemoveNetworkArgs.model_validate(
                network.golden_message("remove_network.request")["args"]
            )
        )
        connect = network.golden_message("connect.request")["args"]["network_id"]
        trial = await client.connect(connect)
        assert trial.outcome == "running"
        assert [without_id(r) for r in fake.received] == [
            without_id(network.golden_message("remove_network.request")),
            without_id(network.golden_message("connect.request")),
        ]

    async def test_every_request_has_its_own_id(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """A UUID per request, so that API and helper logs match up."""
        await client.status()
        await client.status()
        assert fake.received[0]["id"] != fake.received[1]["id"]
        assert fake.refused == []


@pytest.mark.unit
class TestTrialsDoNotWait:
    """The client returns at the start of a trial and asks nothing more."""

    async def test_connect_returns_the_running_trial_at_once(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """One request, one answer: no ``status`` afterwards to wait for the outcome."""
        started = time.monotonic()
        trial = await client.connect("n")
        assert trial.outcome == "running" and trial.finished_at is None
        assert time.monotonic() - started < 2.0  # generous: CI under load
        assert fake.ops() == ["connect"]

    async def test_password_change_returns_the_running_trial_at_once(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """The same for a new password of the active network."""
        updated = await client.update_network(
            network.UpdateNetworkArgs(network_id="n", password=SecretStr(PASSWORD))
        )
        assert updated.trial is not None and updated.trial.outcome == "running"
        assert fake.ops() == ["update_network"]


@pytest.mark.unit
class TestRefusals:
    """The helper's refusals become the contract's problems, with the API's own words."""

    async def test_last_uplink(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """409 ``last_uplink``: the helper decided, the API passes it on."""
        fake.answers["remove_network"] = golden("remove_network.error")
        error = await refused(client.remove_network(network.RemoveNetworkArgs(network_id="n")))
        assert (error.status, error.code) == (409, "last_uplink")
        assert error.detail is not None and "confirm=true" in error.detail

    async def test_trial_running(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """409 ``conflict`` while a trial runs."""
        fake.answers["update_network"] = golden("update_network.error")
        args = network.UpdateNetworkArgs(network_id="n", priority=1)
        error = await refused(client.update_network(args))
        assert (error.status, error.code) == (409, "conflict")

    async def test_not_found(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """404 ``not_found`` for a profile the helper does not know."""
        fake.answers["connect"] = golden("connect.error")
        error = await refused(client.connect("gone"))
        assert (error.status, error.code) == (404, "not_found")

    async def test_invalid_names_fields_only(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """422 with a pointer per field and the helper's code; no value, no helper text."""
        fake.answers["add_network"] = golden("add_network.error")
        error = await refused(client.add_network(add_args()))
        assert (error.status, error.code) == (422, "validation_failed")
        assert [(e.pointer, e.code, e.detail) for e in error.errors] == [
            ("/password", "too_short", None)
        ]
        assert PASSWORD not in str(error.detail) + repr(error.errors)

    async def test_invalid_path_field_and_unknown_code(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """``network_id`` is a path parameter; a code the contract lacks is ``invalid``."""
        fake.answers["connect"] = refusal(
            "invalid", [{"field": "network_id", "code": "not_a_wifi_profile"}]
        )
        error = await refused(client.connect("eth0"))
        assert [(e.pointer, e.code) for e in error.errors] == [("network_id", "invalid")]

    async def test_helper_detail_is_not_passed_on(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """The problem's text is the API's; the helper's ``detail`` stays out."""
        fake.answers["update_wifi"] = golden("update_wifi.error")
        error = await refused(client.update_wifi(network.UpdateWifiArgs(enabled=False)))
        assert error.detail != network.golden_message("update_wifi.error")["error"]["detail"]


@pytest.mark.unit
class TestUnavailable:
    """Whatever keeps the API from a readable answer is 503 ``network_unavailable``."""

    async def assert_unavailable(self, client: NetworkHelper, op: str = "status") -> None:
        calls = {
            "status": client.status,
            "scan": client.scan,
            "connect": lambda: client.connect("n"),
        }
        error = await refused(calls[op]())
        assert (error.status, error.code) == (503, "network_unavailable")

    async def test_no_socket(self) -> None:
        """No helper installed: no file at the path."""
        client = NetworkHelper(short_socket_dir() / "missing.sock")
        await self.assert_unavailable(client)

    async def test_nobody_listens(self) -> None:
        """A file at the path, but no server behind it."""
        path = short_socket_dir() / "stale.sock"
        path.write_text("")
        await self.assert_unavailable(NetworkHelper(path))

    async def test_timeout(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """The helper takes the call but never answers."""
        fake.answers["status"] = silent()
        started = time.monotonic()
        await self.assert_unavailable(client)
        assert time.monotonic() - started < 3.0  # the 0.5 s timeout, with room for load

    async def test_scan_waits_longer(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """A scan may take longer than other calls (20 s against 10 s on the station)."""
        fake.answers["scan"] = golden("scan.response", delay_s=0.8)
        fake.answers["status"] = golden("status.response", delay_s=0.8)
        assert (await client.scan()).items
        await self.assert_unavailable(client, "status")

    async def test_hang_up(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """The helper closes without an answer."""
        fake.answers["status"] = hang_up()
        await self.assert_unavailable(client)

    @pytest.mark.parametrize(
        "line",
        [
            b"not json\n",
            b"[]\n",
            b'{"v": 1}\n',
            b'{"v": 1, "id": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e01", "ok": true}\n',
        ],
        ids=["not-json", "not-an-object", "no-envelope", "ok-without-result"],
    )
    async def test_garbled_answer(
        self, client: NetworkHelper, fake: FakeNetworkHelper, line: bytes
    ) -> None:
        """An answer that is not the envelope."""
        fake.answers["status"] = raw(line)
        await self.assert_unavailable(client)

    async def test_answer_without_newline(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """An answer cut off before its end."""
        fake.answers["status"] = raw(json.dumps(network.golden_message("status.response")).encode())
        await self.assert_unavailable(client)

    async def test_oversized_answer(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """An answer beyond 64 KiB is not read to its end."""
        fake.answers["status"] = raw(b'{"pad": "' + b"x" * network.MAX_MESSAGE_BYTES + b'"}\n')
        await self.assert_unavailable(client)

    async def test_other_version(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """An answer of interface version 2."""
        fake.answers["status"] = golden("status.response", v=2)
        await self.assert_unavailable(client)

    async def test_foreign_id(self, client: NetworkHelper, fake: FakeNetworkHelper) -> None:
        """An answer to another request."""
        fake.answers["status"] = golden(
            "status.response", id="0193f1c2-0000-7000-8000-000000000000"
        )
        await self.assert_unavailable(client)

    async def test_answer_of_another_operation(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """A result that does not fit the operation asked."""
        fake.answers["status"] = golden("scan.response")
        await self.assert_unavailable(client)

    @pytest.mark.parametrize(
        "code",
        [
            "networkmanager_unavailable",
            "unsupported_version",
            "unsupported_operation",
            "internal",
            "no_such_code",
        ],
    )
    async def test_helper_side_failures(
        self, client: NetworkHelper, fake: FakeNetworkHelper, code: str
    ) -> None:
        """The helper's own failures, an unknown op or version, and codes it may add later."""
        fake.answers["connect"] = refusal(code)
        await self.assert_unavailable(client, "connect")


@pytest.mark.unit
class TestLogs:
    """The client logs the operation, the request id and the outcome, never the arguments."""

    async def test_no_password_in_the_log(
        self, client: NetworkHelper, fake: FakeNetworkHelper
    ) -> None:
        """Neither on success nor on a refusal does a log line carry the password."""
        with structlog.testing.capture_logs() as logs:
            await client.add_network(add_args())
            fake.answers["add_network"] = golden("add_network.error")
            await refused(client.add_network(add_args()))
            fake.answers["add_network"] = raw(b"garbled\n")
            await refused(client.add_network(add_args()))
        assert logs
        assert PASSWORD not in repr(logs)
        assert all(entry["op"] == "add_network" for entry in logs)
        assert [entry.get("outcome") for entry in logs][:2] == ["ok", "invalid"]
        assert {entry["helper_request_id"] for entry in logs} == {
            request["id"] for request in fake.received
        }
