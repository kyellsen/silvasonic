"""Unit tests for pure network-helper wire protocol decoding and envelope checks.

End-to-end operation responses and error envelopes against a real D-Bus
NetworkManager 1.52 stand-in are verified through the live helper process in
``tests/integration/test_helper_blackbox.py``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
import structlog
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend
from silvasonic.network_helper.protocol import handle_raw_request
from silvasonic.network_helper.service import NetworkHelperService

GOLDEN_FILES = sorted(path.stem for path in network.MESSAGES_DIR.glob("*.json"))
FIXED_NOW = datetime(2026, 12, 6, 10, 15, 0, tzinfo=UTC)


def _line(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"


def _make_service() -> NetworkHelperService:
    return NetworkHelperService(
        InMemoryNetworkManagerBackend(),
        clock=lambda: FIXED_NOW,
    )


@pytest.mark.unit
class TestPureProtocolChecks:
    """Pure golden-request decoding, envelope validation, and password log masking."""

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
        for bad_v in (2, True, 1.0, "1", None):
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
