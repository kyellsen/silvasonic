"""Shared fixtures for BirdNET unit tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.core.service import SilvaService

#: Calls of the loop's ``asyncio.sleep`` a test may make before it fails.
SLEEP_BUDGET = 100


class SleepBudgetExceeded(BaseException):
    """A worker loop went on sleeping after its shutdown event was set.

    A ``BaseException``, so that no ``except Exception`` of the loop swallows it.
    """


@pytest.fixture(autouse=True)
def model_registration() -> Iterator[AsyncMock]:
    """A unit test has no database: the worker's models are registered nowhere."""
    with patch("silvasonic.birdnet.service.register_models", new=AsyncMock()) as register:
        yield register


@pytest.fixture(autouse=True)
def pull_session() -> Iterator[None]:
    """The Worker Pull statements open their sessions as the service module does.

    Claim, finish and backlog count run in ``silvasonic.core.database.pull``;
    a test fakes or fails the database by patching
    ``silvasonic.birdnet.service.get_session``, and the statements follow
    that patch, or the real function where there is none.
    """
    from silvasonic.birdnet import service

    with patch("silvasonic.core.database.pull.get_session", new=lambda: service.get_session()):
        yield


@pytest.fixture
def loop_sleep() -> Iterator[Callable[..., AsyncMock]]:
    """Replace ``asyncio.sleep`` for a test that runs the worker's loop, and end the loop.

    ``loop_sleep(service, shutdown_after=1)`` patches ``asyncio.sleep`` with a
    mock that returns at once and sets the service's shutdown event on its
    ``shutdown_after``-th call; it returns the mock, whose calls tell which
    intervals the loop waited.  Past ``SLEEP_BUDGET`` calls it raises
    :class:`SleepBudgetExceeded`.

    A bare ``patch("asyncio.sleep")`` neither yields nor ends anything: a
    change that keeps ``run()`` from returning makes such a test spin, and
    its recorded calls and captured logs grow until something kills it.
    """
    with ExitStack() as stack:

        def install(service: SilvaService, shutdown_after: int = 1) -> AsyncMock:
            calls = 0

            async def sleep(_delay: float, *_args: object) -> None:
                nonlocal calls
                calls += 1
                if calls >= shutdown_after:
                    service._shutdown_event.set()
                if calls > SLEEP_BUDGET:
                    raise SleepBudgetExceeded(f"{calls} sleeps, the loop does not end")

            mock: AsyncMock = stack.enter_context(
                patch.object(asyncio, "sleep", new=AsyncMock(side_effect=sleep))
            )
            return mock

        yield install


@pytest.fixture
def stop_soon() -> Callable[[SilvaService], None]:
    """Set a service's shutdown event 50 ms from now, for a ``run()`` that holds.

    A worker that cannot work holds (``SilvaService.hold_unhealthy``) instead
    of returning: its ``run()`` ends only on the shutdown signal.
    """

    def schedule(service: SilvaService) -> None:
        asyncio.get_running_loop().call_later(0.05, service._shutdown_event.set)

    return schedule
