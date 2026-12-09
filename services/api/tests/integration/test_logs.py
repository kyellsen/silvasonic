"""Integration tests: the live log routes against a real Redis.

The lines are published on the forwarder's channel by a plain Redis client,
in the shape the Controller's log forwarder publishes (its own integration
test covers that side).  A stream is driven as a raw ASGI call, so the test
decides when the client goes away; ``httpx``'s ASGI transport would wait for
the end of a response that never ends.  Every wait is for an event the test
caused, bounded by a deadline that only a failure reaches.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from redis.asyncio import Redis
from silvasonic.api.app import create_app
from silvasonic.api.auth import Principal, authenticate
from silvasonic.api.logs import HEARTBEAT_COMMENT, STREAM_OPENING, LogHub
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.logs import LOGS_CHANNEL
from silvasonic.test_utils.helpers import build_redis_url
from testcontainers.community.redis import RedisContainer

from .test_contract import CONTRACT_FILE, FORMATS, assert_conforms

#: Longest any awaited event may take before the test counts as failed.
DEADLINE_S = 10.0


def forwarded(
    message: str,
    *,
    service: str = "recorder",
    instance_id: str = "0869-0389-1",
    level: str = "info",
) -> str:
    """A line as the Controller's log forwarder publishes it."""
    return json.dumps(
        {
            "service": service,
            "instance_id": instance_id,
            "container_name": f"silvasonic-{service}",
            "level": level,
            "message": message,
            "timestamp": "2026-12-06T09:59:58.000000Z",
        }
    )


@dataclass
class OpenStream:
    """One ``GET /logs/stream`` in flight, with the client's side in the test's hand."""

    task: asyncio.Task[None]
    sent: asyncio.Queue[dict[str, Any]]
    gone: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> dict[str, Any]:
        """The response start message."""
        async with asyncio.timeout(DEADLINE_S):
            return await self.sent.get()

    async def chunk(self) -> bytes:
        """The next body chunk."""
        async with asyncio.timeout(DEADLINE_S):
            message = await self.sent.get()
        assert message["type"] == "http.response.body"
        return bytes(message.get("body", b""))

    async def finished(self) -> None:
        """Wait until the response is over."""
        async with asyncio.timeout(DEADLINE_S):
            await self.task


def open_stream(app: FastAPI, query: str = "") -> OpenStream:
    """Call the app for one stream; ``gone`` lets the client disconnect."""
    sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    gone = asyncio.Event()
    requested = False

    async def receive() -> dict[str, Any]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        await sent.put(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/logs/stream",
        "raw_path": b"/api/v1/logs/stream",
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"station")],
        "client": ("127.0.0.1", 50000),
        "server": ("station", 80),
    }
    task = asyncio.create_task(cast(Any, app)(scope, receive, send))
    return OpenStream(task=task, sent=sent, gone=gone)


def free_port() -> int:
    """A local port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    return yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))


def assert_log_line(contract: dict[str, Any], document: object) -> None:
    """``document`` is a ``LogLine`` of the contract."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "components": contract["components"],
        "$ref": "#/components/schemas/LogLine",
    }
    errors = list(Draft202012Validator(schema, format_checker=FORMATS).iter_errors(document))
    assert not errors, [error.message for error in errors]


@pytest.fixture
async def redis(redis_container: RedisContainer) -> AsyncIterator[Redis]:
    """A client of the test's own, to publish and to look at the server."""
    client = Redis.from_url(build_redis_url(redis_container))
    yield client
    await client.aclose()


async def subscribers(redis: Redis) -> int:
    """Subscribers of the logs channel now."""
    counts = await redis.pubsub_numsub(LOGS_CHANNEL)
    return int(counts[0][1])


@pytest.fixture
async def hub(redis_container: RedisContainer) -> AsyncIterator[LogHub]:
    """A started hub on the test Redis, with room for two streams."""
    log_hub = LogHub(build_redis_url(redis_container), max_streams=2, retry_delays_s=(0.0,))
    await log_hub.start()
    async with asyncio.timeout(DEADLINE_S):
        await log_hub.wait_available()
    yield log_hub
    await log_hub.stop()


@pytest.fixture
def app(hub: LogHub, tmp_path: Path) -> FastAPI:
    """The API with the hub, without a lifespan."""
    application = create_app(
        engine=create_station_engine(tmp_path / "unused.db", read_only=True), log_hub=hub
    )
    application.dependency_overrides[authenticate] = lambda: Principal(
        kind="token", role="operator", owner_type="user"
    )
    return application


async def get(app: FastAPI, path: str, **params: Any) -> httpx.Response:
    """One plain request."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
        return await client.get(path, params=params)


async def close(stream: OpenStream) -> None:
    """Let the client go away and wait for the response to end."""
    stream.gone.set()
    await stream.finished()


@pytest.mark.integration
class TestLogRoutesRedis:
    """Lines published on Redis reach the stream and the list."""

    async def test_published_lines_reach_stream_and_list(
        self, app: FastAPI, hub: LogHub, redis: Redis, contract: dict[str, Any]
    ) -> None:
        """A stream gets what its filter wants, as contract LogLines; the list keeps all."""
        stream = open_stream(app, "min_level=warning")
        start = await stream.start()
        assert start["status"] == 200
        headers = dict(start["headers"])
        assert headers[b"content-type"].startswith(b"text/event-stream")
        assert headers[b"cache-control"] == b"no-store"
        assert await stream.chunk() == STREAM_OPENING

        await redis.publish(LOGS_CHANNEL, forwarded("segment written"))
        await redis.publish(LOGS_CHANNEL, forwarded("disk full", level="error"))
        data = await stream.chunk()
        line = json.loads(data.removeprefix(b"data: "))
        assert_log_line(contract, line)
        assert (line["message"], line["level"], line["component_id"]) == (
            "disk full",
            "error",
            "recorder:0869-0389-1",
        )
        hub.beat()
        assert await stream.chunk() == HEARTBEAT_COMMENT

        response = await get(app, "/api/v1/logs")
        assert response.status_code == 200
        assert_conforms(contract, response)
        assert [item["message"] for item in response.json()["items"]] == [
            "disk full",
            "segment written",
        ]
        await close(stream)

    async def test_streams_share_the_one_subscription(
        self, app: FastAPI, hub: LogHub, redis: Redis
    ) -> None:
        """Open streams add no Redis connection: the channel keeps the hub's one subscriber.

        That the hub closes its subscription on stop is a unit test: redis-py
        closes without waiting, so the server's count would follow at a time
        no test can await.
        """
        with_hub = await subscribers(redis)
        assert with_hub >= 1
        streams = [open_stream(app), open_stream(app)]
        for stream in streams:
            assert (await stream.start())["status"] == 200
            await stream.chunk()
        assert hub.stream_count == 2
        assert await subscribers(redis) == with_hub
        for stream in streams:
            await close(stream)
        assert hub.stream_count == 0
        assert await subscribers(redis) == with_hub

    async def test_client_that_goes_away_frees_its_place(
        self, app: FastAPI, hub: LogHub, contract: dict[str, Any]
    ) -> None:
        """A disconnect ends the stream at once; the place is free for the next client."""
        first, second = open_stream(app), open_stream(app)
        for stream in (first, second):
            await stream.start()
            await stream.chunk()
        refused = await get(app, "/api/v1/logs/stream")
        assert refused.status_code == 429
        assert_conforms(contract, refused)

        await close(first)
        assert hub.stream_count == 1
        third = open_stream(app)
        assert (await third.start())["status"] == 200
        await close(second)
        await close(third)
        assert hub.stream_count == 0

    async def test_shutdown_ends_open_streams(self, app: FastAPI, hub: LogHub) -> None:
        """Ending the streams (SIGTERM) finishes every open response by itself."""
        stream = open_stream(app)
        await stream.start()
        await stream.chunk()
        hub.end_streams()
        assert await stream.chunk() == b""  # the last, empty body chunk
        await stream.finished()
        assert hub.stream_count == 0

    async def test_lost_subscription_ends_streams_and_comes_back(
        self, app: FastAPI, hub: LogHub, redis: Redis
    ) -> None:
        """Redis dropping the connection ends open streams; the hub subscribes again."""
        stream = open_stream(app)
        await stream.start()
        await stream.chunk()
        await redis.execute_command("CLIENT", "KILL", "TYPE", "pubsub")
        assert await stream.chunk() == b""
        await stream.finished()
        async with asyncio.timeout(DEADLINE_S):
            await hub.wait_available()
        again = open_stream(app)
        assert (await again.start())["status"] == 200
        await close(again)


@pytest.mark.integration
class TestLogRoutesRedisDown:
    """Without Redis the routes answer the contract's problem, at once."""

    async def test_unreachable_redis_is_503(self, tmp_path: Path, contract: dict[str, Any]) -> None:
        """Nothing listens at the address: 503 with Retry-After, no hang, no 500."""
        hub = LogHub(f"redis://127.0.0.1:{free_port()}/0", retry_delays_s=(30.0,))
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available(False)
            app = create_app(
                engine=create_station_engine(tmp_path / "unused.db", read_only=True),
                log_hub=hub,
            )
            app.dependency_overrides[authenticate] = lambda: Principal(
                kind="token", role="operator", owner_type="user"
            )
            for path in ("/api/v1/logs", "/api/v1/logs/stream"):
                async with asyncio.timeout(DEADLINE_S):
                    response = await get(app, path)
                assert response.status_code == 503, path
                assert response.json()["code"] == "log_source_unavailable"
                assert response.headers["retry-after"] == "5"
                assert_conforms(contract, response)
        finally:
            async with asyncio.timeout(DEADLINE_S):
                await hub.stop()
