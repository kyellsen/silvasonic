"""Shared fixtures for BirdNET unit tests."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager
from typing import NoReturn
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.core.service import SilvaService
from silvasonic.test_utils.loops import LOOP_BUDGET, LoopBudgetExceeded
from silvasonic.test_utils.loops import stop_soon as stop_soon
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def loop_wait() -> Iterator[Callable[..., AsyncMock]]:
    """Replace ``wait_or_shutdown`` in ``birdnet.service`` and end the loop after N waits."""
    with ExitStack() as stack:

        def install(service: SilvaService, shutdown_after: int = 1) -> AsyncMock:
            calls = 0

            async def wait(shutdown_event: asyncio.Event, _delay_s: float) -> bool:
                nonlocal calls
                calls += 1
                if calls >= shutdown_after:
                    service._shutdown_event.set()
                if calls > LOOP_BUDGET:
                    raise LoopBudgetExceeded(f"{calls} waits, the loop does not end")
                return shutdown_event.is_set()

            mock: AsyncMock = stack.enter_context(
                patch(
                    "silvasonic.birdnet.service.wait_or_shutdown",
                    new=AsyncMock(side_effect=wait),
                )
            )
            return mock

        yield install


@pytest.fixture(autouse=True)
def no_cgroup_limit(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """No ``memory.max`` unless a test writes one: the host's cgroup is not the worker's."""
    absent = tmp_path_factory.mktemp("cgroup") / "memory.max"
    with patch("silvasonic.birdnet.service.CGROUP_MEMORY_MAX", absent):
        yield


@pytest.fixture(autouse=True)
def model_registration() -> Iterator[AsyncMock]:
    """A unit test has no database: the worker's models are registered nowhere."""
    with patch("silvasonic.birdnet.service.register_models", new=AsyncMock()) as register:
        yield register


#: What a session does on a station whose database file is missing.
_STATEMENTS = (
    "connection",
    "delete",
    "execute",
    "flush",
    "get",
    "get_one",
    "merge",
    "refresh",
    "scalar",
    "scalars",
    "stream",
    "stream_scalars",
)


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A unit test has no database: a session nobody faked cannot reach one.

    The worker's loop opens sessions for more than a test scripts: the
    release of what another model gave up, the backlog count, the lead-in
    lookup, the config refresh.  With the real ``get_session`` each of them
    connected to the database the environment names.  Here the session
    opens, as the real one does without a connection, and every statement
    fails as on a station whose database file is missing; the worker
    carries on as it is built to.  A test that needs an answer patches
    ``silvasonic.birdnet.service.get_session`` itself, which wins inside
    its ``with`` block or ``monkeypatch`` scope.
    """

    def unavailable(*_: object, **__: object) -> NoReturn:
        cause = sqlite3.OperationalError("unable to open database file")
        raise OperationalError("connect", None, cause)

    @asynccontextmanager
    async def session_without_database() -> AsyncGenerator[AsyncMock]:
        session = AsyncMock(spec=AsyncSession)
        for statement in _STATEMENTS:
            getattr(session, statement).side_effect = unavailable
        yield session

    monkeypatch.setattr("silvasonic.birdnet.service.get_session", session_without_database)
    monkeypatch.setattr("silvasonic.core.database.session.get_session", session_without_database)


@pytest.fixture(autouse=True)
def pull_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Worker Pull statements open their sessions as the service module does.

    Claim, finish, backlog count and the release of what another model gave
    up run in ``silvasonic.core.database.pull``, reads and writes alike;
    a test fakes or fails the database by patching
    ``silvasonic.birdnet.service.get_session``, and the statements follow
    that patch, or ``no_database`` where there is none.
    """
    from silvasonic.birdnet import service

    monkeypatch.setattr("silvasonic.core.database.pull.get_session", lambda: service.get_session())
    monkeypatch.setattr(
        "silvasonic.core.database.pull.get_read_session", lambda: service.get_session()
    )
