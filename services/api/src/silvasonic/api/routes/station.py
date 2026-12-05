"""Station: ``GET /station`` and ``GET /station/status``."""

import platform
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import APIRouter, Response
from silvasonic.api.activity import activity_of, clock_synced, expected_to_record
from silvasonic.api.alerts import (
    ANALYSIS_STALL,
    ANALYSIS_WINDOW,
    AnalyzerOutcomes,
    OutcomeCache,
    StationFacts,
    alerts_of,
    conditions,
    counts,
)
from silvasonic.api.deps import AlertsSeen, Host, LiveStatus, Outcomes, Session, Settings
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.host import HostProbe
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.api.problems import ApiError
from silvasonic.api.routes.recordings import enabled_analyzers
from silvasonic.api.routes.storage import storage_usage
from silvasonic.api.routes.sync import failing_since, sync_status
from silvasonic.api.settings import ApiSettings
from silvasonic.api.station_status import (
    LOCATION_ANALYZERS,
    MicrophoneRow,
    analyzer_components,
    capture_components,
    controller_component,
    overall_state,
    processor_components,
)
from silvasonic.core import __version__
from silvasonic.core.database.models import Microphone, Module, Recording, SettingsSection
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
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
    entry = func.json_extract(Recording.analysis_state, f"$.{analyzer}", type_=String())
    state = func.json_extract(Recording.analysis_state, f"$.{analyzer}.state", type_=String())
    return or_(entry.is_(None), state == "running")


#: Recordings made this long before now are searched for finished analyses:
#: as long as the Upload Worker waits for a bat analysis before it decides
#: (ADR-0040), so failures while a backlog drains count too.  Five
#: microphones' day costs about 80 ms on the workstation; ``OutcomeCache``
#: reads it at most once a minute.
ANALYSIS_LOOKBACK = timedelta(hours=24)

#: The states an analyzer ends a recording with.
FINAL_STATES = ("done", "skipped", "failed")

#: ``julianday`` of the Unix epoch.
_UNIX_EPOCH_JD = 2440587.5


def _from_julianday(value: float) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=value - _UNIX_EPOCH_JD)


async def stall_facts(
    session: AsyncSession, analyzer: str, now: datetime
) -> tuple[datetime | None, datetime | None]:
    """The oldest recording waiting for ``analyzer`` past ``ANALYSIS_STALL``, and its last finish.

    Waiting recordings are looked for among those made in
    ``ANALYSIS_LOOKBACK``: while the Recorder runs, a dead worker leaves
    some there; a Recorder that stopped longer ago is ``recording.stalled``.
    A working worker finishes recordings where it pulls them: the oldest
    waiting one (``oldest_first``) or the newest (``newest_first``).  So the
    newest ``finished_at`` is on the recording just before the oldest
    waiting one — however old a backlog it drains — or on one after it.
    Nothing else is read when no recording waits.  A day of five
    microphones costs about 20 ms on the workstation.
    """
    oldest = (
        await session.execute(
            select(_STARTED_US)
            .where(
                Recording.deleted_at.is_(None),
                _waiting_for(analyzer),
                to_epoch_us(now - ANALYSIS_LOOKBACK) < _STARTED_US,
                to_epoch_us(now - ANALYSIS_STALL) >= _STARTED_US,
            )
            .order_by(_STARTED_US)
            .limit(1)
        )
    ).scalar_one_or_none()
    if oldest is None:
        return None, None
    state = func.json_extract(Recording.analysis_state, f"$.{analyzer}.state", type_=String())
    finished = func.julianday(
        func.json_extract(Recording.analysis_state, f"$.{analyzer}.finished_at", type_=String())
    )
    final = state.in_(FINAL_STATES)
    before = (
        await session.execute(
            select(finished)
            .where(final, oldest > _STARTED_US)
            .order_by(_STARTED_US.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    after = (
        await session.execute(select(func.max(finished)).where(final, oldest <= _STARTED_US))
    ).scalar_one()
    last = max((value for value in (before, after) if value is not None), default=None)
    return (
        from_epoch_us(int(oldest)),
        _from_julianday(float(last)) if last is not None else None,
    )


async def analysis_outcomes(
    session: AsyncSession, enabled: set[str], now: datetime
) -> list[AnalyzerOutcomes]:
    """How each switched-on analyzer's analyses ended in ``ANALYSIS_WINDOW``, and what waits."""
    since = (now - ANALYSIS_WINDOW).astimezone(UTC).isoformat()
    made_after = to_epoch_us(now - ANALYSIS_LOOKBACK)
    outcomes: list[AnalyzerOutcomes] = []
    for analyzer in sorted(enabled):
        entry = f"$.{analyzer}"
        state = func.json_extract(Recording.analysis_state, f"{entry}.state", type_=String())
        finished = func.json_extract(
            Recording.analysis_state, f"{entry}.finished_at", type_=String()
        )
        reason = func.json_extract(Recording.analysis_state, f"{entry}.reason", type_=String())
        rows = await session.execute(
            select(state, finished, reason).where(
                made_after < _STARTED_US,
                state.in_(("failed", "done")),
                func.julianday(finished) >= func.julianday(since),
            )
        )
        failed: list[tuple[datetime, str | None]] = []
        done_count = 0
        for row_state, row_finished, row_reason in rows:
            if row_state == "done":
                done_count += 1
            else:
                failed.append((datetime.fromisoformat(row_finished), row_reason))
        failed.sort(key=lambda item: item[0])
        oldest_waiting, last_finished = await stall_facts(session, analyzer, now)
        module = await session.get(Module, analyzer)
        outcomes.append(
            AnalyzerOutcomes(
                analyzer=analyzer,
                failed_count=len(failed),
                done_count=done_count,
                first_failed_at=failed[0][0] if failed else None,
                last_reason=failed[-1][1] if failed else None,
                oldest_waiting_at=oldest_waiting,
                last_finished_at=last_finished,
                enabled_at=module.updated_at if module is not None else None,
            )
        )
    return outcomes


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


@dataclass(frozen=True)
class StationReading:
    """What the live status and the alerts are judged from, read once per request."""

    station: StationSettings
    enabled: set[str]
    facts: StationFacts


async def read_station(
    session: AsyncSession,
    settings: ApiSettings,
    heartbeats: Heartbeats,
    cache: OutcomeCache,
    host: HostProbe,
) -> StationReading:
    """Read microphones, storage, upload state, analyzers and the station's settings."""
    now = datetime.now(UTC)
    sync = await sync_status(session, heartbeats)
    enabled = await enabled_analyzers(session)
    row = await session.get(SettingsSection, "station")
    station = StationSettings.model_validate(row.value) if row is not None else StationSettings()
    needing = LOCATION_ANALYZERS & enabled
    location_missing = bool(needing) and (station.latitude is None or station.longitude is None)
    changes = [row.updated_at] if row is not None else []
    if location_missing:
        for analyzer in sorted(needing):
            module = await session.get(Module, analyzer)
            changes += [module.updated_at] if module is not None else []
    facts = StationFacts(
        rows=await microphone_rows(session),
        heartbeats=heartbeats,
        storage=await storage_usage(session, settings.API_STORAGE_PATH),
        clock_synced=clock_synced(heartbeats),
        sync=sync,
        sync_failing_since=(
            await failing_since(session)
            if sync.target_state == "set" and sync.state == "failing"
            else None
        ),
        location_missing=location_missing,
        location_missing_since=max(changes) if location_missing and changes else None,
        analysis=await cache.get(enabled, now, lambda: analysis_outcomes(session, enabled, now)),
        booted_at=now - timedelta(seconds=uptime) if (uptime := host.uptime_s()) else None,
        read_at=now,
    )
    return StationReading(station=station, enabled=enabled, facts=facts)


@router.get("/station/status", response_model=v1.StationStatus)
async def get_station_status(
    session: Session,
    settings: Settings,
    heartbeats: LiveStatus,
    host: Host,
    seen: AlertsSeen,
    outcomes: Outcomes,
) -> v1.StationStatus:
    """Is everything running: recording, analysis, upload, storage and the computer."""
    now = datetime.now(UTC)
    reading = await read_station(session, settings, heartbeats, outcomes, host)
    facts, enabled, station = reading.facts, reading.enabled, reading.station
    storage, rows, sync, synced = facts.storage, facts.rows, facts.sync, facts.clock_synced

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
            location_known=not facts.location_missing,
        ),
        controller_component(heartbeats, now),
        v1.ComponentStatus(id="database", kind="database", state="running", updated_at=now),
        v1.ComponentStatus(id="api", kind="api", state="running", updated_at=now),
    ]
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
        alerts=counts(alerts_of(conditions(facts), station.id, seen, now)),
        components=components,
    )
