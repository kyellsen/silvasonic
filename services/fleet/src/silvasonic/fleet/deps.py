"""Dependencies the routes share: sessions, settings and the clock."""

from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Annotated

from fastapi import Depends, Request
from silvasonic.fleet.settings import FleetServerSettings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Prefix of every route of the contract (``servers[0].url``).
API_PREFIX = "/api/v1"

#: Returns the server's time; tests hand in one they can set.
type Clock = Callable[[], datetime]


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """A session that reads one snapshot of the database and takes no lock."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        yield session


async def get_write_session(request: Request) -> AsyncIterator[AsyncSession]:
    """A session whose transaction holds the write lock; the route commits it.

    The lock is taken with the first statement, so a route does everything
    that waits on the client, such as reading the body, before that.
    """
    sessions: async_sessionmaker[AsyncSession] = request.app.state.write_sessions
    async with sessions() as session:
        yield session


def get_settings(request: Request) -> FleetServerSettings:
    """The settings the app was created with."""
    settings: FleetServerSettings = request.app.state.settings
    return settings


def get_now(request: Request) -> datetime:
    """The server's clock, read once per request."""
    clock: Clock = request.app.state.clock
    return clock()


def get_started_at(request: Request) -> datetime:
    """When this server started; silence is not judged from before that."""
    started_at: datetime = request.app.state.started_at
    return started_at


Session = Annotated[AsyncSession, Depends(get_session)]
WriteSession = Annotated[AsyncSession, Depends(get_write_session)]
Settings = Annotated[FleetServerSettings, Depends(get_settings)]
Now = Annotated[datetime, Depends(get_now)]
StartedAt = Annotated[datetime, Depends(get_started_at)]
