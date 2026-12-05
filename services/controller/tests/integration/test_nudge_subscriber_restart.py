"""Integration test: the nudge subscription survives a restart of Redis.

A Pub/Sub subscription lives on one connection; a Redis restart ends it and
forgets the subscription.  The NudgeSubscriber must notice, subscribe again
and pass on the next ``reconcile`` (ADR-0017).  Until then the
reconciliation timer covers for it, so a few seconds of delay are fine.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from redis.asyncio import Redis
from silvasonic.controller.nudge_subscriber import NUDGE_CHANNEL, NudgeSubscriber
from silvasonic.core.constants import RECONNECT_DELAY_S
from silvasonic.test_utils.containers import restart_redis, restartable_redis
from silvasonic.test_utils.helpers import build_redis_url


async def _nudge_until(reconciler: MagicMock, url: str, calls: int, timeout: float) -> None:
    """Publish ``reconcile`` until the reconciler has been triggered ``calls`` times."""
    deadline = asyncio.get_running_loop().time() + timeout
    publisher = Redis.from_url(url, decode_responses=True)
    try:
        while reconciler.trigger.call_count < calls:
            assert asyncio.get_running_loop().time() < deadline, (
                f"triggered {reconciler.trigger.call_count} times, expected {calls}"
            )
            with contextlib.suppress(Exception):  # Redis still on its way back
                await publisher.publish(NUDGE_CHANNEL, "reconcile")
            await asyncio.sleep(0.3)
    finally:
        await cast(Any, publisher).aclose()


@pytest.mark.integration
class TestNudgeSubscriberAcrossRedisRestart:
    """The subscriber subscribes again after Redis comes back."""

    async def test_receives_nudges_after_restart(self) -> None:
        """One nudge before the restart, one after it."""
        with restartable_redis() as container:
            url = build_redis_url(container)
            reconciler = MagicMock()
            task = asyncio.create_task(NudgeSubscriber(reconciler, redis_url=url).run())
            try:
                await _nudge_until(reconciler, url, calls=1, timeout=10)

                await asyncio.to_thread(restart_redis, container)
                before = reconciler.trigger.call_count

                await _nudge_until(
                    reconciler, url, calls=before + 1, timeout=RECONNECT_DELAY_S + 15
                )
                assert not task.done(), "the subscriber must outlive the outage"
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
