"""Station: ``GET /station`` and ``GET /station/status``."""

import platform
import uuid
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import APIRouter, Response
from silvasonic.api.activity import activity_of, clock_synced, expected_to_record
from silvasonic.api.deps import Host, LiveStatus, Session, Settings
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.api.problems import ApiError
from silvasonic.api.routes.recordings import enabled_analyzers
from silvasonic.api.routes.storage import storage_usage
from silvasonic.api.routes.sync import sync_status
from silvasonic.api.station_status import (
    MicrophoneRow,
    analyzer_components,
    capture_components,
    controller_component,
    overall_state,
    processor_components,
)
from silvasonic.core import __version__
from silvasonic.core.database.models import Microphone, Recording, SettingsSection
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.settings import StationSettings
from sqlalchemy import ColumnElement, Integer, String, func, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Station"])
logger = structlog.get_logger()

#: The time zone of local days and hours while the station has none set.
FALLBACK_TIMEZONE = "UTC"

_DEVICE_TREE = Path("/proc/device-tree")


def _read_text(path: Path) -> str | None:
    try:
        text = path.read_bytes().rstrip(b"\x00").decode("ascii", errors="replace").strip()
    except OSError:
        return None
    return text or None


@cache
def read_hardware(device_tree: Path = _DEVICE_TREE) -> v1.StationHardware:
    """The computer's model and serial number as the device tree names them.

    A Raspberry Pi has them in ``/proc/device-tree``; elsewhere they are ``None``.
    """
    return v1.StationHardware(
        model=_read_text(device_tree / "model"),
        architecture=platform.machine() or None,
        serial_number=_read_text(device_tree / "serial-number"),
    )


def created_at(station_id: uuid.UUID, fallback: datetime) -> datetime:
    """When the station was set up: the time inside its UUIDv7.

    The Controller generates the station id once, on first boot (ADR-0033),
    so its timestamp is the moment of setup.  An id of another version has
    no time; then ``fallback`` is used.
    """
    if station_id.version != 7:
        return fallback
    milliseconds = int.from_bytes(station_id.bytes[:6], "big")
    return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)


def _not_set_up() -> ApiError:
    return ApiError(
        503,
        "station_not_initialized",
        "The station has no identity yet; the Controller creates it on its first start.",
        headers={"Retry-After": "5"},
    )


async def station_settings(session: AsyncSession) -> StationSettings:
    """The station's settings; the defaults before the Controller seeds them."""
    row = await session.get(SettingsSection, "station")
    return StationSettings.model_validate(row.value) if row is not None else StationSettings()


async def station_timezone(session: AsyncSession) -> str:
    """The IANA time zone of local days and hours: the station's, else UTC.

    A stored name the time zone database does not know is logged and
    replaced by UTC, so a request that names no time zone never fails on it.
    """
    name = (await station_settings(session)).timezone
    if name is None:
        return FALLBACK_TIMEZONE
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        logger.warning("api.station_timezone_unknown", timezone=name)
        return FALLBACK_TIMEZONE
    return name


@router.get("/station", response_model=v1.Station)
async def get_station(session: Session, response: Response) -> v1.Station:
    """Identity, location and software of the station, with its ``ETag``."""
    row = await session.get(SettingsSection, "station")
    if row is None:
        raise _not_set_up()
    settings = StationSettings.model_validate(row.value)
    if settings.id is None:
        raise _not_set_up()

    response.headers["ETag"] = f'"{row.revision}"'
    location = (
        v1.Location(latitude=settings.latitude, longitude=settings.longitude)
        if settings.latitude is not None and settings.longitude is not None
        else None
    )
    return v1.Station(
        id=settings.id,
        name=settings.name,
        location=location,
        timezone=settings.timezone,
        language=STATION_LANGUAGE,
        software=v1.StationSoftware(version=__version__, api_version=v1.API_VERSION),
        hardware=read_hardware(),
        created_at=created_at(settings.id, row.updated_at),
    )


_STARTED_US = type_coerce(Recording.started_at, Integer())


def _waiting_for(analyzer: str) -> ColumnElement[bool]:
    """A recording the analyzer has not finished: no entry yet, or only a claim."""
    entry = func.json_extract(Recording.analysis_state, f"$.{analyzer}", type_=String)
    state = func.json_extract(Recording.analysis_state, f"$.{analyzer}.state", type_=String)
    return or_(entry.is_(None), state == "running")


async def analysis_pending(session: AsyncSession, enabled: set[str]) -> int:
    """Recordings on disk that wait for at least one enabled analyzer."""
    if not enabled:
        return 0
    statement = (
        select(func.count())
        .select_from(Recording)
        .where(
            Recording.deleted_at.is_(None),
            or_(*(_waiting_for(analyzer) for analyzer in sorted(enabled))),
        )
    )
    return (await session.execute(statement)).scalar_one()


async def microphone_rows(session: AsyncSession) -> list[MicrophoneRow]:
    """Every microphone with the start of its newest segment."""
    last_segment = (
        select(func.max(_STARTED_US))
        .where(Recording.microphone_id == Microphone.id)
        .correlate(Microphone)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Microphone, last_segment).order_by(Microphone.first_seen_at, Microphone.id)
    )
    return [
        MicrophoneRow(microphone, from_epoch_us(int(last)) if last is not None else None)
        for microphone, last in rows
    ]


@router.get("/station/status", response_model=v1.StationStatus)
async def get_station_status(
    session: Session, settings: Settings, heartbeats: LiveStatus, host: Host
) -> v1.StationStatus:
    """Is everything running: recording, analysis, upload, storage and the computer."""
    now = datetime.now(UTC)
    storage = await storage_usage(session, settings.API_STORAGE_PATH)
    rows = await microphone_rows(session)
    enabled = await enabled_analyzers(session)
    sync = await sync_status(session, heartbeats)
    station = await station_settings(session)

    expected = [row for row in rows if expected_to_record(row.microphone)]
    recording_count = sum(
        activity_of(row.microphone, row.last_segment_at, heartbeats).state == "recording"
        for row in expected
    )
    last_segment_at = max(
        (row.last_segment_at for row in rows if row.last_segment_at is not None), default=None
    )
    components = [
        *capture_components(rows, heartbeats, now),
        *processor_components(heartbeats, sync.state, now),
        *analyzer_components(
            ANALYZER_MODULES,
            enabled,
            heartbeats,
            now,
            location_known=station.latitude is not None and station.longitude is not None,
        ),
        controller_component(heartbeats, now),
        v1.ComponentStatus(id="database", kind="database", state="running", updated_at=now),
        v1.ComponentStatus(id="api", kind="api", state="running", updated_at=now),
    ]
    synced = clock_synced(heartbeats)
    return v1.StationStatus(
        state=overall_state(
            heartbeats_available=heartbeats.available,
            recording_count=recording_count,
            expected_count=len(expected),
            components=components,
            retention_level=storage.retention_level,
            clock_synced=synced,
        ),
        time=now,
        clock=v1.ClockStatus(synced=synced),
        uptime_s=host.uptime_s(),
        resources=host.resources(),
        storage=storage,
        recording=v1.RecordingSummary(
            recording_count=recording_count,
            expected_count=len(expected),
            last_segment_at=last_segment_at,
        ),
        analysis=v1.AnalysisSummary(pending_count=await analysis_pending(session, enabled)),
        sync=v1.SyncSummary(state=sync.state, pending_count=sync.pending_count),
        alerts=v1.AlertCounts(critical_count=0, warning_count=0),
        components=components,
    )
