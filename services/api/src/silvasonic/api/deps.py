"""Dependencies the routes share: the read session, the settings, the live status, the logs."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request, Response
from silvasonic.api.alerts import FirstSeen, OutcomeCache
from silvasonic.api.events import EventHub
from silvasonic.api.heartbeats import Heartbeats, StatusSource
from silvasonic.api.host import HostProbe
from silvasonic.api.logs import LogHub
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.api.settings import ApiSettings
from silvasonic.api.spectrogram import SpectrogramRenderer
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


async def get_heartbeats(request: Request) -> Heartbeats:
    """The services' current heartbeats, read once per request."""
    source: StatusSource = request.app.state.status_source
    return await source.read()


def get_host(request: Request) -> HostProbe:
    """The probe of the station's computer."""
    host: HostProbe = request.app.state.host
    return host


def get_first_seen(request: Request) -> FirstSeen:
    """When this API process first saw each active alert."""
    first_seen: FirstSeen = request.app.state.first_seen
    return first_seen


def get_outcome_cache(request: Request) -> OutcomeCache:
    """The analyzers' outcomes, shared by the status and the alerts."""
    cache: OutcomeCache = request.app.state.outcomes
    return cache


def get_renderer(request: Request) -> SpectrogramRenderer:
    """The spectrogram renderer: one rendering at a time for the whole API."""
    renderer: SpectrogramRenderer = request.app.state.renderer
    return renderer


def get_log_hub(request: Request) -> LogHub:
    """The API's one subscription to the live log lines."""
    hub: LogHub = request.app.state.log_hub
    return hub


def get_event_hub(request: Request) -> EventHub:
    """The API's in-memory station event feed and SSE hub."""
    hub: EventHub = request.app.state.event_hub
    return hub


def get_network_helper(request: Request) -> NetworkHelper:
    """The client of the network helper's socket."""
    helper: NetworkHelper = request.app.state.network_helper
    return helper


def vary_on_language(response: Response) -> None:
    """Mark a response whose content depends on ``Accept-Language``."""
    response.headers.add_vary_header("Accept-Language")


#: Route dependency of every operation that chooses names by language.
VARY_ON_LANGUAGE = Depends(vary_on_language)

Session = Annotated[AsyncSession, Depends(get_session)]
#: The read session of a route that streams a file: closed when the route
#: returns, before the first byte is sent.  A request-scoped session would
#: hold its snapshot and pooled connection until the last byte; a paused
#: ``<audio>`` player then pins both, and enough of them exhaust the pool
#: and keep the WAL from being reset.
MediaSession = Annotated[AsyncSession, Depends(get_session, scope="function")]
Settings = Annotated[ApiSettings, Depends(get_settings)]
LiveStatus = Annotated[Heartbeats, Depends(get_heartbeats)]
Host = Annotated[HostProbe, Depends(get_host)]
Renderer = Annotated[SpectrogramRenderer, Depends(get_renderer)]
AlertsSeen = Annotated[FirstSeen, Depends(get_first_seen)]
Outcomes = Annotated[OutcomeCache, Depends(get_outcome_cache)]
LogLines = Annotated[LogHub, Depends(get_log_hub)]
EventFeed = Annotated[EventHub, Depends(get_event_hub)]
Helper = Annotated[NetworkHelper, Depends(get_network_helper)]


def recording_audio_url(recording_id: object, stream: str) -> str:
    """Where the audio of one stream of a recording is served."""
    return f"{API_PREFIX}/recordings/{recording_id}/audio?stream={stream}"


def detection_clip_url(detection_id: object) -> str:
    """Where the clip of a detection is served."""
    return f"{API_PREFIX}/detections/{detection_id}/clip"


def species_image_url(species_id: str) -> str:
    """Where the picture of a species is served."""
    return f"{API_PREFIX}/species/{species_id}/image"
