"""Apprise for real: a message leaves over HTTP to a server of the test."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from silvasonic.fleet.messages import Message
from silvasonic.fleet.notify import AppriseNotifier, NotifyError

RAISED = Message(title="Garten Nord is silent", body="No report since 07:30.", urgent=True)


class _Receiver(ThreadingHTTPServer):
    """An HTTP server that keeps the JSON bodies posted to it."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.received: list[dict[str, Any]] = []

    @property
    def port(self) -> int:
        return int(self.server_address[1])


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        assert isinstance(self.server, _Receiver)
        self.server.received.append(json.loads(self.rfile.read(length)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output free of access lines."""


@pytest.fixture
def receiver() -> Iterator[_Receiver]:
    server = _Receiver()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.mark.integration
class TestAppriseDelivers:
    async def test_a_message_arrives_at_a_configured_channel(self, receiver: _Receiver) -> None:
        notifier = AppriseNotifier([f"json://127.0.0.1:{receiver.port}/alerts"])

        await notifier.send(RAISED)

        [posted] = receiver.received
        assert (posted["title"], posted["message"]) == (RAISED.title, RAISED.body)
        assert posted["type"] == "failure"

    async def test_a_channel_that_is_down_is_an_error_and_a_second_one_saves_the_message(
        self, receiver: _Receiver
    ) -> None:
        closed = _Receiver()
        port_nobody_listens_on = closed.port
        closed.server_close()
        down = f"json://127.0.0.1:{port_nobody_listens_on}/alerts"
        up = f"json://127.0.0.1:{receiver.port}/alerts"

        with pytest.raises(NotifyError):
            await AppriseNotifier([down]).send(RAISED)
        await AppriseNotifier([down, up]).send(RAISED)

        assert len(receiver.received) == 1
