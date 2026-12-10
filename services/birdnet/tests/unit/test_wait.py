"""Unit tests for the BirdNET interruptible wait helper."""

from __future__ import annotations

import asyncio
import time

import pytest
from silvasonic.birdnet.wait import wait_or_shutdown


@pytest.mark.unit
@pytest.mark.asyncio
class TestWaitOrShutdown:
    """``wait_or_shutdown`` ends immediately on shutdown and otherwise waits the full delay."""

    async def test_returns_at_once_when_already_set(self) -> None:
        event = asyncio.Event()
        event.set()
        started = time.monotonic()
        assert await wait_or_shutdown(event, 30.0) is True
        assert time.monotonic() - started < 0.1

    async def test_returns_at_once_when_shutdown_arrives_mid_wait(self) -> None:
        event = asyncio.Event()
        task = asyncio.create_task(wait_or_shutdown(event, 30.0))
        await asyncio.sleep(0.02)
        assert not task.done()
        started = time.monotonic()
        event.set()
        assert await asyncio.wait_for(task, timeout=0.5) is True
        assert time.monotonic() - started < 0.5

    async def test_waits_full_interval_without_shutdown(self) -> None:
        event = asyncio.Event()
        started = time.monotonic()
        assert await wait_or_shutdown(event, 0.15) is False
        assert time.monotonic() - started >= 0.14

    async def test_zero_delay_yields_and_reports_event_state(self) -> None:
        event = asyncio.Event()
        assert await wait_or_shutdown(event, 0.0) is False
        event.set()
        assert await wait_or_shutdown(event, 0.0) is True
