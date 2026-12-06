"""Unit tests for the network helper's messages and the ``/network`` bodies (ADR-0048).

The golden messages in ``silvasonic/core/schemas/network_messages/`` are the
contract between the Station API and the network helper: every one is read
here against the models, and the password never shows outside the one
serialisation that puts it on the socket.
"""

import json
import uuid
from typing import Any, cast, get_args

import pytest
from pydantic import SecretStr, ValidationError
from silvasonic.core.schemas import network

PASSWORD = "example-password"
HEX_PASSWORD = "0123456789abcdef" * 4
OPERATIONS: tuple[str, ...] = get_args(network.Operation)
GOLDEN = sorted(path.stem for path in network.MESSAGES_DIR.glob("*.json"))
#: The golden answer to a request the helper cannot read belongs to no operation.
UNREADABLE = "unreadable"


def requests() -> list[str]:
    return [name for name in GOLDEN if ".request" in name]


def answers() -> list[str]:
    return [name for name in GOLDEN if ".response" in name or ".error" in name]


def op_of(name: str) -> str:
    return name.split(".", 1)[0]


def answer_of(name: str) -> network.HelperResponse:
    """A golden answer, read as the client reads it: from JSON."""
    return network.HelperResponse.model_validate_json(json.dumps(network.golden_message(name)))


def golden_passwords() -> set[str]:
    found = set()
    for name in requests():
        password = network.golden_message(name)["args"].get("password")
        if password:
            found.add(password)
    return found


@pytest.mark.unit
class TestGoldenMessages:
    """Every operation has an example request, answer and refusal, and the models read them."""

    def test_every_operation_has_a_request_an_answer_and_a_refusal(self) -> None:
        """``<op>.request``, ``<op>.response`` and ``<op>.error`` exist for each ``op``."""
        for op in OPERATIONS:
            for kind in ("request", "response", "error"):
                assert f"{op}.{kind}" in GOLDEN, f"no golden {op}.{kind}"
        assert {op_of(name) for name in GOLDEN} == {*OPERATIONS, UNREADABLE}

    def test_null_cases_have_golden_requests(self) -> None:
        """``"password": null`` for an open network, on add and on update."""
        for name in ("add_network.request-open", "update_network.request-open"):
            assert network.golden_message(name)["args"]["password"] is None

    def test_fresh_station(self) -> None:
        """No country set is ``null``, as are a missing uplink, link and trial."""
        status = network.NetworkStatus.model_validate(
            network.golden_message("status.response-fresh")["result"]
        )
        assert status.wifi.country is None
        assert status.uplink is None and status.wifi.link is None and status.last_trial is None

    def test_unreadable_request_is_answered_with_a_null_id(self) -> None:
        """A request without a readable id still gets an answer, ``"id": null``."""
        answer = answer_of(f"{UNREADABLE}.error")
        assert answer.id is None and answer.error is not None
        assert answer.error.code == "invalid"
        assert json.loads(network.encode_response(answer))["id"] is None

    @pytest.mark.parametrize("name", requests())
    def test_request_round_trips_through_the_socket_encoding(self, name: str) -> None:
        """Decoded and encoded again, a golden request is the same JSON, password included."""
        golden = network.golden_message(name)
        line = json.dumps(golden).encode() + b"\n"
        request = network.decode_request(line)
        assert request.op == op_of(name)
        encoded = network.encode_request(request)
        assert encoded.endswith(b"\n") and encoded.count(b"\n") == 1
        assert json.loads(encoded) == golden
        assert len(encoded) <= network.MAX_MESSAGE_BYTES

    @pytest.mark.parametrize("name", answers())
    def test_answer_validates_and_echoes_its_request(self, name: str) -> None:
        """An answer is ``v: 1``, echoes its request's id and carries a result or an error."""
        op = op_of(name)
        answer = answer_of(name)
        assert answer.v == network.PROTOCOL_VERSION
        encoded = network.encode_response(answer)
        assert json.loads(encoded) == network.golden_message(name)
        assert len(encoded) <= network.MAX_MESSAGE_BYTES
        if op == UNREADABLE:
            return
        assert str(answer.id) == network.golden_message(f"{op}.request")["id"]
        operation = cast(network.Operation, op)
        if ".response" in name:
            assert answer.ok
            network.RESULTS[operation].model_validate(answer.result)
        else:
            assert not answer.ok and answer.error is not None
            allowed = network.REFUSALS[operation] | network.FAILURE_CODES
            assert answer.error.code in allowed

    @pytest.mark.parametrize("name", answers())
    def test_no_answer_carries_a_password(self, name: str) -> None:
        """No result, detail or field error repeats a password a request sent."""
        text = json.dumps(network.golden_message(name))
        for password in golden_passwords():
            assert password not in text

    def test_an_invalid_refusal_names_fields_not_values(self) -> None:
        """``invalid`` lists ``{field, code}``, nothing else."""
        answer = answer_of("add_network.error")
        assert answer.error is not None and answer.error.code == "invalid"
        assert answer.error.errors is not None
        for error in network.golden_message("add_network.error")["error"]["errors"]:
            assert set(error) == {"field", "code"}

    def test_wifi_link_stands_apart_from_the_uplink(self) -> None:
        """On Ethernet, the Wi-Fi network the station is in still shows, in ``wifi.link`` only."""
        status = network.NetworkStatus.model_validate(
            network.golden_message("status.response")["result"]
        )
        assert status.uplink is not None and status.uplink.type == "ethernet"
        assert status.wifi.link is not None and status.wifi.link.signal_percent is not None
        assert "ssid" not in status.uplink.model_dump()

    def test_trial_answers_are_running(self) -> None:
        """``connect`` and a password change answer at the start of the trial."""
        connect = network.WifiTrial.model_validate(
            network.golden_message("connect.response")["result"]
        )
        update = network.NetworkUpdated.model_validate(
            network.golden_message("update_network.response")["result"]
        )
        assert connect.outcome == "running" and connect.finished_at is None
        assert update.trial is not None and update.network is None
        assert update.trial.outcome == "running"
        assert update.trial.replaces_network_id is not None


def create(**fields: Any) -> network.KnownWifiNetworkCreate:
    return network.KnownWifiNetworkCreate.model_validate({"ssid": "example-network", **fields})


def socket_requests() -> list[network.AnyRequest]:
    request_id = uuid.UUID(int=7)
    return [
        network.AddNetworkRequest(
            id=request_id,
            args=network.AddNetworkArgs(ssid="example-network", password=SecretStr(PASSWORD)),
        ),
        network.UpdateNetworkRequest(
            id=request_id,
            args=network.UpdateNetworkArgs(network_id="n", password=SecretStr(PASSWORD)),
        ),
    ]


@pytest.mark.unit
class TestPassword:
    """The password stays a secret everywhere but on the socket."""

    def test_bodies_never_show_it(self) -> None:
        """``repr``, ``str`` and every ``model_dump`` of the API bodies mask it."""
        bodies = [
            create(password=PASSWORD),
            network.KnownWifiNetworkUpdate.model_validate({"password": PASSWORD}),
        ]
        for body in bodies:
            for shown in (
                repr(body),
                str(body),
                str(body.model_dump()),
                json.dumps(body.model_dump(mode="json")),
                body.model_dump_json(),
            ):
                assert PASSWORD not in shown

    @pytest.mark.parametrize("request_", socket_requests(), ids=lambda r: r.op)
    def test_socket_models_show_it_only_when_encoded(self, request_: network.AnyRequest) -> None:
        """A socket request masks it until :func:`encode_request` writes the line."""
        for shown in (
            repr(request_),
            str(request_),
            str(request_.model_dump()),
            json.dumps(request_.model_dump(mode="json")),
            request_.model_dump_json(),
            repr(request_.args),
        ):
            assert PASSWORD not in shown
        assert json.loads(network.encode_request(request_))["args"]["password"] == PASSWORD

    def test_validation_errors_do_not_repeat_it(self) -> None:
        """An error in another field leaves the password out of the error's text."""
        with pytest.raises(ValidationError) as caught:
            network.KnownWifiNetworkCreate.model_validate({"password": PASSWORD, "priority": 5000})
        assert PASSWORD not in str(caught.value)
        for error in caught.value.errors():
            assert PASSWORD not in error["msg"]

    def test_decode_errors_do_not_repeat_it(self) -> None:
        """The helper's side: a refused request line does not show the password either."""
        line = json.dumps(
            {
                "v": 1,
                "id": str(uuid.UUID(int=1)),
                "op": "add_network",
                "args": {"ssid": "", "password": PASSWORD},
            }
        ).encode()
        with pytest.raises(ValidationError) as caught:
            network.decode_request(line)
        assert PASSWORD not in str(caught.value)

    @pytest.mark.parametrize(
        "password",
        ["12345678", "x" * 63, HEX_PASSWORD, HEX_PASSWORD.upper(), "with spaces ~!"],
    )
    def test_accepts_a_passphrase_or_64_hex_digits(self, password: str) -> None:
        """8 to 63 printable ASCII characters, or 64 hexadecimal digits."""
        body = create(password=password)
        assert body.password is not None

    @pytest.mark.parametrize(
        ("password", "error"),
        [
            ("1234567", "string_too_short"),
            ("x" * 65, "string_too_long"),
            ("g" * 64, "wifi_password"),
            ("passwört-mit-umlaut", "wifi_password"),
            ("tab\there!", "wifi_password"),
        ],
    )
    def test_refuses_what_wpa_does_not_take(self, password: str, error: str) -> None:
        """The refusal names the rule, never the value or its length."""
        with pytest.raises(ValidationError) as caught:
            create(password=password)
        (found,) = caught.value.errors()
        assert found["type"] == error
        assert found["loc"] == ("password",)
        assert password not in found["msg"]
        assert "ctx" not in found  # no actual length either
        assert password not in str(caught.value)


@pytest.mark.unit
class TestBodies:
    """The API's bodies: merge patches and the limits of a network."""

    def test_open_network_has_no_password(self) -> None:
        """An absent or ``null`` password is an open network."""
        assert create().password is None
        assert create(password=None).password is None

    def test_name_is_at_most_32_bytes(self) -> None:
        """16 umlauts are 32 bytes; 17 are too many, though only 17 characters."""
        assert create(ssid="ä" * 16).ssid == "ä" * 16
        with pytest.raises(ValidationError):
            create(ssid="ä" * 17)

    @pytest.mark.parametrize("priority", [-1000, 1000])
    def test_priority_is_bounded(self, priority: int) -> None:
        """NetworkManager's priority, kept within ±999."""
        with pytest.raises(ValidationError):
            create(priority=priority)

    def test_unknown_field_is_refused(self) -> None:
        """A misspelt field changes nothing silently."""
        with pytest.raises(ValidationError):
            create(pasword=PASSWORD)

    @pytest.mark.parametrize(
        "model", [network.WifiUpdate, network.KnownWifiNetworkUpdate], ids=lambda m: m.__name__
    )
    def test_patch_names_at_least_one_field(self, model: type[network.BaseModel]) -> None:
        """An empty merge patch is refused (``minProperties: 1``)."""
        with pytest.raises(ValidationError):
            model.model_validate({})

    @pytest.mark.parametrize(
        ("model", "field"),
        [
            (network.WifiUpdate, "enabled"),
            (network.WifiUpdate, "country"),
            (network.KnownWifiNetworkUpdate, "hidden"),
            (network.KnownWifiNetworkUpdate, "priority"),
        ],
    )
    def test_patch_refuses_null_where_it_means_nothing(
        self, model: type[network.BaseModel], field: str
    ) -> None:
        """``null`` is a value only for ``password``; elsewhere it is refused, by field."""
        with pytest.raises(ValidationError) as caught:
            model.model_validate({field: None})
        (error,) = caught.value.errors()
        assert error["loc"] == (field,)

    def test_password_null_and_absent_differ(self) -> None:
        """``null`` makes the network open; absent keeps the password."""
        opened = network.KnownWifiNetworkUpdate.model_validate({"password": None})
        kept = network.KnownWifiNetworkUpdate.model_validate({"priority": 1})
        assert "password" in opened.model_fields_set
        assert "password" not in kept.model_fields_set

    def test_country_is_two_capitals(self) -> None:
        """ISO 3166-1 alpha-2, as NetworkManager and the kernel take it."""
        assert network.WifiUpdate.model_validate({"country": "DE"}).country == "DE"
        with pytest.raises(ValidationError):
            network.WifiUpdate.model_validate({"country": "de"})


@pytest.mark.unit
class TestSocketArguments:
    """What the client writes: unset optionals are absent, ``null`` stays ``null``."""

    def encoded_args(self, request: network.AnyRequest) -> dict[str, Any]:
        args: dict[str, Any] = json.loads(network.encode_request(request))["args"]
        return args

    def test_unset_fields_are_absent(self) -> None:
        """Only what the client set goes on the socket, plus what is always sent."""
        request = network.UpdateNetworkRequest(
            id=uuid.UUID(int=1), args=network.UpdateNetworkArgs(network_id="n", priority=3)
        )
        assert self.encoded_args(request) == {"network_id": "n", "priority": 3}

    def test_null_password_is_sent_as_null(self) -> None:
        """``null`` asks the helper to make the network open."""
        request = network.UpdateNetworkRequest(
            id=uuid.UUID(int=1), args=network.UpdateNetworkArgs(network_id="n", password=None)
        )
        assert self.encoded_args(request) == {"network_id": "n", "password": None}

    def test_confirm_is_always_sent(self) -> None:
        """The helper decides about the last uplink; it always learns ``confirm``."""
        wifi = network.UpdateWifiRequest(
            id=uuid.UUID(int=1), args=network.UpdateWifiArgs(enabled=False)
        )
        remove = network.RemoveNetworkRequest(
            id=uuid.UUID(int=1), args=network.RemoveNetworkArgs(network_id="n")
        )
        assert self.encoded_args(wifi) == {"enabled": False, "confirm": False}
        assert self.encoded_args(remove) == {"network_id": "n", "confirm": False}

    def test_unknown_operation_or_argument_is_refused(self) -> None:
        """The helper refuses what it does not understand rather than dropping it."""
        base = {"v": 1, "id": str(uuid.UUID(int=1))}
        for message in (
            {**base, "op": "reboot", "args": {}},
            {**base, "op": "connect", "args": {"network_id": "n", "force": True}},
            {**base, "v": 2, "op": "status", "args": {}},
        ):
            with pytest.raises(ValidationError):
                network.decode_request(json.dumps(message).encode())

    @pytest.mark.parametrize(
        "message",
        [
            {"v": True, "op": "status", "args": {}},
            {"v": 1.0, "op": "status", "args": {}},
            {"op": "remove_network", "args": {"network_id": "n", "confirm": "yes"}},
            {"op": "remove_network", "args": {"network_id": "n", "confirm": 1}},
            {"op": "update_network", "args": {"network_id": "n", "priority": 1.0}},
            {"op": "update_network", "args": {"network_id": "n", "hidden": "false"}},
            {"op": "status", "args": {}, "id": uuid.UUID(int=1).hex},
        ],
        ids=[
            "v-true",
            "v-float",
            "confirm-yes",
            "confirm-one",
            "priority-float",
            "hidden-string",
            "id-without-hyphens",
        ],
    )
    def test_types_are_strict(self, message: dict[str, Any]) -> None:
        """No coercion: ``confirm`` is ``true`` or nothing, ``v`` the integer 1."""
        line = json.dumps({"v": 1, "id": str(uuid.UUID(int=1)), **message}).encode()
        with pytest.raises(ValidationError):
            network.decode_request(line)

    @pytest.mark.parametrize(
        "args",
        [
            {"op": "update_wifi", "args": {"enabled": None, "confirm": False}},
            {"op": "update_wifi", "args": {"country": None, "confirm": False}},
            {"op": "update_wifi", "args": {"confirm": True}},
            {"op": "update_network", "args": {"network_id": "n", "hidden": None}},
            {"op": "update_network", "args": {"network_id": "n", "priority": None}},
            {"op": "update_network", "args": {"network_id": "n"}},
            {"op": "add_network", "args": {"ssid": "x", "hidden": None}},
        ],
        ids=[
            "enabled-null",
            "country-null",
            "wifi-no-change",
            "hidden-null",
            "priority-null",
            "network-no-change",
            "add-hidden-null",
        ],
    )
    def test_null_only_where_it_means_something(self, args: dict[str, Any]) -> None:
        """The HTTP bodies' guards hold on the socket too; only ``password`` may be ``null``."""
        line = json.dumps({"v": 1, "id": str(uuid.UUID(int=1)), **args}).encode()
        with pytest.raises(ValidationError):
            network.decode_request(line)

    def test_every_operation_lists_its_refusals(self) -> None:
        """``last_uplink`` only where ``confirm`` exists; ``not_found`` only with a profile id."""
        assert set(network.REFUSALS) == set(OPERATIONS)
        for op, codes in network.REFUSALS.items():
            assert ("last_uplink" in codes) == (op in {"update_wifi", "remove_network"})
            has_profile = op in {"update_network", "remove_network", "connect"}
            assert ("not_found" in codes) == has_profile
        assert network.ERROR_CODES >= network.FAILURE_CODES


@pytest.mark.unit
class TestAnswers:
    """The envelope of an answer."""

    def test_ok_answer_needs_a_result_and_a_refusal_an_error(self) -> None:
        """``ok`` and its counterpart field go together."""
        base = {"v": 1, "id": str(uuid.UUID(int=1))}
        for message in ({**base, "ok": True}, {**base, "ok": False}):
            with pytest.raises(ValidationError):
                network.HelperResponse.model_validate_json(json.dumps(message))

    @pytest.mark.parametrize(
        "changes",
        [{"v": True}, {"v": 1.0}, {"ok": "true"}, {"id": uuid.UUID(int=1).hex}],
        ids=["v-true", "v-float", "ok-string", "id-without-hyphens"],
    )
    def test_answer_types_are_strict(self, changes: dict[str, Any]) -> None:
        """An answer is refused rather than coerced."""
        message = {"v": 1, "id": str(uuid.UUID(int=1)), "ok": True, "result": {}, **changes}
        with pytest.raises(ValidationError):
            network.HelperResponse.model_validate_json(json.dumps(message))

    def test_radio_without_enabled_is_refused(self) -> None:
        """A missing ``enabled`` is not "radio on"."""
        with pytest.raises(ValidationError):
            network.WifiRadio.model_validate(
                {"country": "DE", "access_point_open": False, "link": None}
            )

    def test_another_version_still_parses(self) -> None:
        """A client must tell ``v: 2`` from a garbled line, so ``v`` is any integer."""
        answer = network.HelperResponse.model_validate_json(
            json.dumps({"v": 2, "id": str(uuid.UUID(int=1)), "ok": True, "result": {}})
        )
        assert answer.v == 2

    def test_unknown_fields_of_an_answer_are_ignored(self) -> None:
        """Additive changes within ``v: 1`` do not break an older client."""
        radio = network.WifiRadio.model_validate(
            {
                "enabled": True,
                "country": None,
                "access_point_open": False,
                "link": None,
                "band_steering": True,
            }
        )
        assert radio.country is None

    def test_update_answers_network_or_trial(self) -> None:
        """Exactly one of both."""
        with pytest.raises(ValidationError):
            network.NetworkUpdated.model_validate({})
