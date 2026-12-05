"""Dependencies the routes share: the read session and the settings."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from silvasonic.api.settings import ApiSettings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Prefix of every route of the contract (``servers[0].url``).
API_PREFIX = "/api/v1"


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Open a session on the read-only engine for one request.

    Its transaction is a snapshot (``BEGIN``, WAL): one request sees one
    state of the database, and no writer waits for it.
    """
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        yield session


def get_settings(request: Request) -> ApiSettings:
    """The settings the app was created with."""
    settings: ApiSettings = request.app.state.settings
    return settings


Session = Annotated[AsyncSession, Depends(get_session)]
Settings = Annotated[ApiSettings, Depends(get_settings)]


def recording_audio_url(recording_id: object, stream: str) -> str:
    """Where the audio of one stream of a recording is served."""
    return f"{API_PREFIX}/recordings/{recording_id}/audio?stream={stream}"


def detection_clip_url(detection_id: object) -> str:
    """Where the clip of a detection is served."""
    return f"{API_PREFIX}/detections/{detection_id}/clip"


def species_image_url(species_id: str) -> str:
    """Where the picture of a species is served."""
    return f"{API_PREFIX}/species/{species_id}/image"
