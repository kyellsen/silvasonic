"""Unit tests for the network helper wire protocol against all 32 golden fixtures."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from ipaddress import IPv4Address
from typing import Any

import pytest
import structlog
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend, TrialResult
from silvasonic.network_helper.protocol import handle_raw_request
from silvasonic.network_helper.service import NetworkHelperService

GOLDEN_FILES = sorted(path.stem for path in network.MESSAGES_DIR.glob("*.json"))
FIXED_NOW = datetime(2026, 12, 6, 10, 15, 0, tzinfo=UTC)


def _line(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"


def _make_service(
    backend: InMemoryNetworkManagerBackend | None = None,
) -> NetworkHelperService:
    return NetworkHelperService(
        backend or InMemoryNetworkManagerBackend(),
        clock=lambda: FIXED_NOW,
    )


@pytest.mark.unit
class TestGoldenFixtures:
    """Verify request decoding, response encoding, and error envelopes against all 32 fixtures."""

    def test_all_golden_files_present(self) -> None:
        assert len(GOLDEN_FILES) == 32

    @pytest.mark.parametrize(
        "name",
        [f for f in GOLDEN_FILES if ".request" in f],
    )
    def test_every_golden_request_decodes(self, name: str) -> None:
        golden = network.golden_message(name)
        req = network.decode_request(_line(golden))
        assert str(req.id) == golden["id"]
        assert req.op == golden["op"]

    async def test_status_golden_response_and_fresh(self) -> None:
        # Fresh station
        fresh_backend = InMemoryNetworkManagerBackend(
            wifi_enabled=True,
            country=None,
            access_point_open=True,
            ethernet_up=False,
        )
        service = _make_service(fresh_backend)
        req = network.golden_message("status.request")
        resp, op = await handle_raw_request(_line(req), service)
        assert op == "status"
        assert json.loads(network.encode_response(resp)) == network.golden_message(
            "status.response-fresh"
        )

        # Active Ethernet + Wi-Fi link + completed trial
        backend = InMemoryNetworkManagerBackend(
            wifi_enabled=True,
            country="DE",
            access_point_open=False,
            ethernet_up=True,
            ethernet_ipv4=IPv4Address("192.0.2.40"),
            ethernet_connected_at=datetime(2026, 12, 6, 7, 30, 0, tzinfo=UTC),
            wifi_signal_percent=72,
            wifi_band="5ghz",
            wifi_link_rate_bits_per_s=433_000_000,
        )
        pid = backend.seed_wifi_profile(
            profile_id="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            priority=10,
            active=True,
        )
        service2 = _make_service(backend)
        service2._last_trial = network.WifiTrial(
            network_id=pid,
            replaces_network_id=None,
            ssid="example-network",
            outcome="connected",
            reason=None,
            started_at=datetime(2026, 12, 6, 7, 59, 40, tzinfo=UTC),
            finished_at=datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC),
        )
        resp2, _ = await handle_raw_request(_line(req), service2)
        assert json.loads(network.encode_response(resp2)) == network.golden_message(
            "status.response"
        )

    async def test_status_and_list_networks_golden_unavailable_error(self) -> None:
        backend = InMemoryNetworkManagerBackend(unavailable=True)
        service = _make_service(backend)
        for op_name in ("status", "list_networks"):
            req = network.golden_message(f"{op_name}.request")
            resp, op = await handle_raw_request(_line(req), service)
            assert op == op_name
            assert json.loads(network.encode_response(resp)) == network.golden_message(
                f"{op_name}.error"
            )

    async def test_update_wifi_golden_response_and_last_uplink_error(self) -> None:
        # Allowed when Ethernet is up
        backend = InMemoryNetworkManagerBackend(wifi_enabled=True, country="DE", ethernet_up=True)
        service = _make_service(backend)
        req = network.golden_message("update_wifi.request")
        resp, op = await handle_raw_request(_line(req), service)
        assert op == "update_wifi"
        assert json.loads(network.encode_response(resp)) == network.golden_message(
            "update_wifi.response"
        )

        # Refused with last_uplink when Wi-Fi is the only uplink
        wifi_only = InMemoryNetworkManagerBackend(
            wifi_enabled=True, country="DE", ethernet_up=False
        )
        wifi_only.seed_wifi_profile(
            ssid="example-network", password="example-password", active=True
        )
        service_only = _make_service(wifi_only)
        resp_err, _ = await handle_raw_request(_line(req), service_only)
        assert json.loads(network.encode_response(resp_err)) == network.golden_message(
            "update_wifi.error"
        )

    async def test_scan_golden_response_and_error(self) -> None:
        backend = InMemoryNetworkManagerBackend()
        backend.seed_wifi_profile(ssid="example-network", password="example-password")
        backend.visible_networks = [
            network.VisibleWifiNetwork(
                ssid="example-network",
                signal_percent=72,
                band="5ghz",
                security="personal",
                known=False,
            ),
            network.VisibleWifiNetwork(
                ssid="example-guest",
                signal_percent=40,
                band="2.4ghz",
                security="open",
                known=False,
            ),
        ]
        service = _make_service(backend)
        req = network.golden_message("scan.request")
        resp, op = await handle_raw_request(_line(req), service)
        assert op == "scan"
        assert json.loads(network.encode_response(resp)) == network.golden_message("scan.response")

        backend.fail_scan = True
        resp_err, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp_err)) == network.golden_message("scan.error")

    async def test_list_networks_golden_response(self) -> None:
        backend = InMemoryNetworkManagerBackend()
        backend.seed_wifi_profile(
            profile_id="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            priority=10,
            active=True,
        )
        backend.seed_wifi_profile(
            profile_id="2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
            ssid="example-guest",
            password=None,
            priority=0,
            active=False,
        )
        # Non-Wi-Fi profiles must not appear
        backend.seed_non_wifi_profile(profile_id="eth0", connection_type="802-3-ethernet")
        service = _make_service(backend)
        req = network.golden_message("list_networks.request")
        resp, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp)) == network.golden_message(
            "list_networks.response"
        )

    async def test_add_network_golden_responses_and_validation_error(self) -> None:
        service = _make_service()
        # Protected network
        req = network.golden_message("add_network.request")
        resp, _ = await handle_raw_request(_line(req), service)
        decoded = json.loads(network.encode_response(resp))
        expected = network.golden_message("add_network.response")
        assert decoded["ok"] is True
        assert decoded["id"] == expected["id"]
        assert {k: v for k, v in decoded["result"].items() if k != "id"} == {
            k: v for k, v in expected["result"].items() if k != "id"
        }

        # Open network
        req_open = network.golden_message("add_network.request-open")
        resp_open, _ = await handle_raw_request(_line(req_open), service)
        decoded_open = json.loads(network.encode_response(resp_open))
        expected_open = network.golden_message("add_network.response-open")
        assert {k: v for k, v in decoded_open["result"].items() if k != "id"} == {
            k: v for k, v in expected_open["result"].items() if k != "id"
        }

        # Short password -> invalid with field=password, code=too_short
        bad_req = {
            **req,
            "args": {**req["args"], "password": "abc123"},
        }
        resp_err, _ = await handle_raw_request(_line(bad_req), service)
        decoded_err = json.loads(network.encode_response(resp_err))
        golden_err = network.golden_message("add_network.error")
        assert decoded_err["ok"] is False
        assert decoded_err["id"] == golden_err["id"]
        assert decoded_err["error"]["code"] == golden_err["error"]["code"]
        assert decoded_err["error"]["errors"] == golden_err["error"]["errors"]
        assert "abc123" not in json.dumps(decoded_err)

    async def test_update_network_golden_responses_and_trial_running_error(self) -> None:
        backend = InMemoryNetworkManagerBackend(trial_delay_s=0.2)
        backend.seed_wifi_profile(
            profile_id="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            priority=10,
            active=True,
        )
        backend.seed_wifi_profile(
            profile_id="5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d",
            ssid="example-garden",
            password="old-password",
            priority=5,
            active=False,
        )
        service = _make_service(backend)

        # Priority update on active network -> in-place network response
        req_prio = network.golden_message("update_network.request-priority")
        resp_prio, _ = await handle_raw_request(_line(req_prio), service)
        assert json.loads(network.encode_response(resp_prio)) == network.golden_message(
            "update_network.response-priority"
        )

        # Make inactive network open -> in-place network response
        req_open = network.golden_message("update_network.request-open")
        resp_open, _ = await handle_raw_request(_line(req_open), service)
        assert json.loads(network.encode_response(resp_open)) == network.golden_message(
            "update_network.response-open"
        )

        # Password update on active network -> starts trial with replaces_network_id
        req_pw = network.golden_message("update_network.request")
        resp_pw, _ = await handle_raw_request(_line(req_pw), service)
        decoded_pw = json.loads(network.encode_response(resp_pw))
        expected_pw = network.golden_message("update_network.response")
        assert set(decoded_pw["result"].keys()) == {"trial"}
        assert (
            decoded_pw["result"]["trial"]["replaces_network_id"]
            == (expected_pw["result"]["trial"]["replaces_network_id"])
        )
        assert decoded_pw["result"]["trial"]["outcome"] == "running"
        assert decoded_pw["result"]["trial"]["ssid"] == "example-network"
        assert "another-password" not in json.dumps(decoded_pw)

        # While trial runs, another update_network is refused with trial_running
        resp_busy, _ = await handle_raw_request(_line(req_prio), service)
        assert json.loads(network.encode_response(resp_busy)) == network.golden_message(
            "update_network.error"
        )

        await service.wait_for_trial_completion()

    async def test_remove_network_golden_response_and_error(self) -> None:
        backend = InMemoryNetworkManagerBackend(ethernet_up=False)
        backend.seed_wifi_profile(
            profile_id="7d3c9a0e-5b1f-4c2a-9e8d-1f2a3b4c5d6e",
            ssid="example-network",
            password="example-password",
            active=True,
        )
        service = _make_service(backend)
        req = network.golden_message("remove_network.request")

        # Refused without confirm when Wi-Fi is only uplink
        resp_err, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp_err)) == network.golden_message(
            "remove_network.error"
        )

        # Allowed when Ethernet is up
        backend.ethernet_up = True
        resp_ok, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp_ok)) == network.golden_message(
            "remove_network.response"
        )

    async def test_connect_golden_response_and_error(self) -> None:
        backend = InMemoryNetworkManagerBackend(next_trial_result=TrialResult(connected=True))
        service = _make_service(backend)
        req = network.golden_message("connect.request")

        # Unknown profile -> not_found
        resp_err, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp_err)) == network.golden_message(
            "connect.error"
        )

        # Seed profile -> returns running trial
        backend.seed_wifi_profile(
            profile_id="2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
            ssid="example-guest",
            password=None,
        )
        resp_ok, _ = await handle_raw_request(_line(req), service)
        assert json.loads(network.encode_response(resp_ok)) == network.golden_message(
            "connect.response"
        )
        await service.wait_for_trial_completion()

    async def test_unreadable_and_envelope_errors(self) -> None:
        service = _make_service()
        golden_unreadable = network.golden_message("unreadable.error")

        for raw_line in (
            b"not-json\n",
            b"[1, 2, 3]\n",
            b'{"v": 1, "op": "status", "args": {}}\n',
            b'{"v": 1, "id": "not-a-uuid", "op": "status", "args": {}}\n',
        ):
            resp, op = await handle_raw_request(raw_line, service)
            assert op is None
            assert json.loads(network.encode_response(resp)) == golden_unreadable

        req_id = str(uuid.uuid4())
        for bad_v in (2, True, "1", None):
            resp_v, _ = await handle_raw_request(
                _line({"v": bad_v, "id": req_id, "op": "status", "args": {}}),
                service,
            )
            assert resp_v.ok is False and resp_v.error is not None
            assert resp_v.error.code == "unsupported_version"
            assert str(resp_v.id) == req_id

        resp_op, _ = await handle_raw_request(
            _line({"v": 1, "id": req_id, "op": "reboot_host", "args": {}}),
            service,
        )
        assert resp_op.ok is False and resp_op.error is not None
        assert resp_op.error.code == "unsupported_operation"
        assert str(resp_op.id) == req_id

    async def test_zero_password_leak_in_logs_and_errors(self) -> None:
        secret = "super-secret-household-pw-99"
        service = _make_service()
        req = {
            "v": 1,
            "id": str(uuid.uuid4()),
            "op": "add_network",
            "args": {"ssid": "", "password": secret, "priority": 5000},
        }
        with structlog.testing.capture_logs() as logs:
            resp, _ = await handle_raw_request(_line(req), service)
        encoded = network.encode_response(resp).decode("utf-8")
        assert secret not in encoded
        assert secret not in json.dumps(logs)
