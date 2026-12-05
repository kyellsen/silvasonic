"""Integration tests: heartbeats survive a restart of Redis.

Redis runs without persistence and restarts with the stack, after an update
or an out-of-memory kill.  The services keep their client and do not
restart with it: their heartbeats must come back on the next interval,
through the connection pool of redis-py, without a reconnect of their own.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import pytest
from silvasonic.core.heartbeat import HeartbeatPublisher
from silvasonic.core.redis import get_redis_connection
from silvasonic.test_utils.containers import restart_redis, restartable_redis
from silvasonic.test_utils.helpers import build_redis_url

_INTERVAL_S = 0.2
_KEY = "silvasonic:status:restart-01"


class _Resources:
    """Fixed resource numbers, so the payload is known."""

    def collect(self) -> dict[str, Any]:
        return {"cpu_percent": 1.0, "memory_mb": 64.0}


async def _key_appears(redis: Any, key: str, timeout: float) -> bytes | str:
    """Wait for ``key`` and return its value."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            value = await redis.get(key)
        except Exception:  # Redis still on its way back
            value = None
        if value is not None:
            return value
        assert asyncio.get_running_loop().time() < deadline, f"{key} did not come back"
        await asyncio.sleep(0.1)


@pytest.mark.integration
class TestHeartbeatAcrossRedisRestart:
    """The publisher's own client recovers from a Redis restart."""

    async def test_heartbeats_resume_after_restart(self) -> None:
        """The key is gone with the restart and is written again by the running loop."""
        with restartable_redis() as container:
            redis = await get_redis_connection(build_redis_url(container))
            assert redis is not None
            publisher = HeartbeatPublisher(
                redis=redis,
                service_name="restart-test",
                instance_id="restart-01",
                interval=_INTERVAL_S,
            )
            task = publisher.start(_Resources())
            try:
                await _key_appears(redis, _KEY, timeout=10)

                await asyncio.to_thread(restart_redis, container)

                payload = json.loads(await _key_appears(redis, _KEY, timeout=15))
                assert payload["service"] == "restart-test"
                assert payload["meta"]["resources"]["memory_mb"] == 64.0
                assert not task.done(), "the heartbeat loop must outlive the outage"
            finally:
                await publisher.stop()
                await cast(Any, redis).aclose()
