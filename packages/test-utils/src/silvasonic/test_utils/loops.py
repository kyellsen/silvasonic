"""Fixtures for tests that run a service's loop: the loop always ends.

A bare ``patch("asyncio.sleep")`` neither yields nor ends anything. A change
that keeps ``run()`` from returning makes such a test spin, and the calls its
mocks record and the logs it captures grow until something kills it: on
2026-12-05 one such run grew to 36 GB and was killed by the kernel. The
helpers here give every loop a way out and a hard budget.

Re-export the fixtures in a ``conftest.py``::

    from silvasonic.test_utils.loops import loop_sleep as loop_sleep
    from silvasonic.test_utils.loops import stop_soon as stop_soon
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.core.service import SilvaService

#: Calls a loop may make of a budgeted mock before the test fails.
LOOP_BUDGET = 100

_EXHAUSTED = object()


class LoopBudgetExceeded(BaseException):
    """A service loop went on after its test's budget: it does not end.

    A ``BaseException``, so that no ``except Exception`` of the loop swallows it.
    """


def budgeted(side_effect: Any = None, budget: int = LOOP_BUDGET) -> Any:
    """Wrap a mock's side effect so that call ``budget + 1`` raises :class:`LoopBudgetExceeded`.

    For a mock a loop calls on every round, ``_claim_next_recording`` say:
    should the loop lose its sleep, the test fails at once instead of
    spinning until pytest-timeout. ``side_effect`` is what the mock does
    within the budget: ``None`` or a value to return, an exception, a list
    of results (one more call raises), or a callable. A ``return_value``
    set on the mock is not used: the mock returns what this returns.

    The wrapper is a coroutine function, so it belongs on an ``AsyncMock``
    only; on a ``MagicMock`` each call would return an unawaited coroutine.
    """
    results = iter(side_effect) if isinstance(side_effect, list) else None
    calls = 0

    async def effect(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > budget:
            raise LoopBudgetExceeded(f"{calls} calls, the loop does not end")
        if results is not None:
            outcome = next(results, _EXHAUSTED)
            if outcome is _EXHAUSTED:
                raise LoopBudgetExceeded(f"call {calls}: the listed results ran out")
        elif callable(side_effect) and not isinstance(side_effect, type):
            outcome = side_effect(*args, **kwargs)
            if asyncio.iscoroutine(outcome):
                outcome = await outcome
            return outcome
        else:
            outcome = side_effect
        if isinstance(outcome, BaseException) or (
            isinstance(outcome, type) and issubclass(outcome, BaseException)
        ):
            raise outcome
        return outcome

    return effect


@pytest.fixture
def loop_sleep() -> Iterator[Callable[..., AsyncMock]]:
    """Replace ``asyncio.sleep`` for a test that runs a service's loop, and end the loop.

    ``loop_sleep(service, shutdown_after=1)`` patches ``asyncio.sleep`` with a
    mock that returns at once and sets the service's shutdown event on its
    ``shutdown_after``-th call; it returns the mock, whose calls tell which
    intervals the loop waited. Past ``LOOP_BUDGET`` calls it raises
    :class:`LoopBudgetExceeded`. A loop that stops sleeping is caught by
    :func:`budgeted` on a mock it calls every round.
    """
    with ExitStack() as stack:

        def install(service: SilvaService, shutdown_after: int = 1) -> AsyncMock:
            calls = 0

            async def sleep(_delay: float, *_args: object) -> None:
                nonlocal calls
                calls += 1
                if calls >= shutdown_after:
                    service._shutdown_event.set()
                if calls > LOOP_BUDGET:
                    raise LoopBudgetExceeded(f"{calls} sleeps, the loop does not end")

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
