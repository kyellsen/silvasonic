"""A fake network helper: a Unix socket that answers with the golden messages (ADR-0048).

It speaks the helper's interface (``silvasonic.core.schemas.network``): one
request line per connection, one answer line, then close.  By default each
operation answers with its golden ``<op>.response``, the request's ``id``
echoed.  A test sets another answer per operation with :func:`golden`,
:func:`raw`, :func:`silent` or :func:`hang_up`, and reads what arrived in
:attr:`FakeNetworkHelper.received`: the requests as they crossed the socket,
password in plain text.

A request the core models refuse is answered ``invalid``, as the real helper
does, and kept in :attr:`FakeNetworkHelper.refused`.
"""

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from silvasonic.core.schemas import network

#: What the fake answers to one request: a line, or ``None`` to close without one.
type Answer = Callable[[dict[str, Any]], Awaitable[bytes | None]]


def _line(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"


def golden(name: str, *, delay_s: float = 0.0, **changes: Any) -> Answer:
    """Answer with the golden message ``name``, the request's ``id`` echoed.

    ``changes`` replace top-level fields of the message (``v=2``, ``id=...``).
    """

    async def answer(request: dict[str, Any]) -> bytes:
        if delay_s:
            await asyncio.sleep(delay_s)
        message = {**network.golden_message(name), "id": request.get("id")}
        return _line({**message, **changes})

    return answer


def refusal(code: str, errors: list[dict[str, str]] | None = None) -> Answer:
    """Refuse with ``code`` (and ``errors`` for ``invalid``), the request's ``id`` echoed."""

    async def answer(request: dict[str, Any]) -> bytes:
        error: dict[str, Any] = {"code": code, "detail": f"refused: {code}"}
        if errors is not None:
            error["errors"] = errors
        return _line({"v": 1, "id": request.get("id"), "ok": False, "error": error})

    return answer


def raw(line: bytes) -> Answer:
    """Answer with exactly ``line``."""

    async def answer(_request: dict[str, Any]) -> bytes:
        return line

    return answer


def silent() -> Answer:
    """Never answer: the client's timeout ends the exchange."""

    async def answer(_request: dict[str, Any]) -> bytes:
        await asyncio.sleep(3600)  # cancelled when the fake stops
        return b""

    return answer


def hang_up() -> Answer:
    """Close the connection without an answer."""

    async def answer(_request: dict[str, Any]) -> None:
        return None

    return answer


@dataclass
class FakeNetworkHelper:
    """A running fake helper and what reached it."""

    path: Path
    answers: dict[str, Answer] = field(default_factory=dict)
    received: list[dict[str, Any]] = field(default_factory=list)
    refused: list[bytes] = field(default_factory=list)
    connections: set[asyncio.Task[Any]] = field(default_factory=set)

    def ops(self) -> list[str]:
        """The operations asked for, in order."""
        return [str(request.get("op")) for request in self.received]

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one connection: one request, one answer."""
        task = asyncio.current_task()
        if task is not None:
            self.connections.add(task)
        try:
            line = await reader.readuntil(b"\n")
            request: dict[str, Any] = json.loads(line)
            self.received.append(request)
            try:
                network.decode_request(line)
            except ValidationError:
                self.refused.append(line)
                answer: Answer = refusal("invalid", [])
            else:
                op = str(request["op"])
                answer = self.answers.get(op, golden(f"{op}.response"))
            reply = await answer(request)
            if reply is not None:
                writer.write(reply)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass  # the client gave up first
        finally:
            writer.close()
            if task is not None:
                self.connections.discard(task)


def short_socket_dir() -> Path:
    """A directory whose socket path stays within the 107 bytes ``AF_UNIX`` allows."""
    return Path(tempfile.mkdtemp(prefix="nh-"))


@asynccontextmanager
async def fake_network_helper() -> AsyncGenerator[FakeNetworkHelper]:
    """Serve a fake helper on a fresh socket for the length of the block."""
    directory = short_socket_dir()
    fake = FakeNetworkHelper(directory / "network-helper.sock")
    server = await asyncio.start_unix_server(
        fake.handle, path=fake.path, limit=network.MAX_MESSAGE_BYTES
    )
    try:
        yield fake
    finally:
        server.close()
        for task in list(fake.connections):
            task.cancel()
        await asyncio.gather(*fake.connections, return_exceptions=True)
        await server.wait_closed()
        shutil.rmtree(directory, ignore_errors=True)
