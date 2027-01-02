"""Station: ``GET /station``, ``PATCH /station`` and ``GET /station/status``.

``PATCH /station`` is a write (``silvasonic.api.writes``): a merge patch of the
``station`` settings section, conditional on the ``ETag`` of ``GET /station``
(the row's ``revision``, which a database trigger raises on every update).
The analyzers watch that revision (ADR-0031): BirdNET reads the new location
before it claims its next recording and drops its species masks, so a change
takes effect without a restart.  Each changed field logs one ``api.write``
line.
"""

import contextlib
import json
import os
import platform
import stat
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Header, Response
from silvasonic.api.activity import activity_of, clock_synced
from silvasonic.api.alerts import (
    ANALYSIS_STALL,
    ANALYSIS_WINDOW,
    AnalysisReading,
    AnalyzerOutcomes,
    OutcomeCache,
    StationFacts,
    alerts_of,
    analysis_lag,
    conditions,
    counts,
)
from silvasonic.api.deps import AlertsSeen, Host, LiveStatus, Outcomes, Session, Settings
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.host import HostProbe
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.api.routes.recordings import enabled_analyzers
from silvasonic.api.routes.storage import storage_usage
from silvasonic.api.routes.sync import (
    CONFIG_INVALID_REASON,
    failing_since,
    sync_failing_reason,
    sync_settings,
    sync_status,
)
from silvasonic.api.settings import ApiSettings
from silvasonic.api.station_settings import (
    apply_station_update,
    settings_of,
    validate_station_update,
)
from silvasonic.api.station_status import (
    LOCATION_ANALYZERS,
    MicrophoneRow,
    analyzer_components,
    capture_components,
    controller_component,
    overall_state,
    processor_components,
)
from silvasonic.api.writes import Writers, audit, precondition_required, require_match, write
from silvasonic.apikit.problems import ApiError
from silvasonic.core import __version__
from silvasonic.core.database.models import Microphone, Module, Recording, SettingsSection
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.microphone_judgement import (
    judge_microphone,
    judge_missing_microphones,
)
from silvasonic.core.schemas.settings import StationSettings
from sqlalchemy import ColumnElement, Integer, String, and_, case, func, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Station"])
logger = structlog.get_logger()

_DEVICE_TREE = Path("/proc/device-tree")
_SLOT_STATUS_SCHEMA_VERSION = 1
_SLOT_STATUS_MAX_BYTES = 4096
_HARDWARE_STATUS_SCHEMA_VERSION = 1
_HARDWARE_STATUS_MAX_BYTES = 65_536


def _read_text(path: Path) -> str | None:
    try:
        text = path.read_bytes().rstrip(b"\x00").decode("ascii", errors="replace").strip()
    except OSError:
        return None
    return text or None


def read_slot_status(path: Path) -> v1.StationSlot | None:
    """Read ``/run/silvasonic-slot/status.json`` uncached, returning ``None`` if absent or invalid.

    Refuses symlinks, non-regular files, oversized files, malformed JSON,
    unsupported ``schema_version`` values, and unexpected field types so a bad
    or missing status file never fails ``GET /station``.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _SLOT_STATUS_MAX_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = _SLOT_STATUS_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    raw = b"".join(chunks)
    if len(raw) > _SLOT_STATUS_MAX_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    if not isinstance(doc, dict):
        return None

    version = doc.get("schema_version")
    if isinstance(version, bool) or version != _SLOT_STATUS_SCHEMA_VERSION:
        return None
    slot = doc.get("slot")
    booted: Literal["a", "b"]
    if slot == "a":
        booted = "a"
    elif slot == "b":
        booted = "b"
    else:
        return None
    accepted = doc.get("accepted")
    if not isinstance(accepted, bool):
        return None
    return v1.StationSlot(booted=booted, accepted=accepted)


def read_expected_microphones(path: Path) -> int | None:
    """Read ``microphones.expected`` from ``/run/silvasonic-hardware/status.json`` uncached.

    Refuses symlinks, non-regular files, oversized files, malformed JSON,
    unsupported ``schema_version`` values, missing ``microphones`` object, and
    wrong field types, returning ``None`` (unknown expectation) without raising.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _HARDWARE_STATUS_MAX_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = _HARDWARE_STATUS_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    raw = b"".join(chunks)
    if len(raw) > _HARDWARE_STATUS_MAX_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError, RecursionError:
        return None
    if not isinstance(doc, dict):
        return None

    version = doc.get("schema_version")
    if isinstance(version, bool) or version != _HARDWARE_STATUS_SCHEMA_VERSION:
        return None
    microphones = doc.get("microphones")
    if not isinstance(microphones, dict):
        return None
    expected = microphones.get("expected")
    if expected is None:
        return None
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        return None
    return expected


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


def _etag(row: SettingsSection) -> str:
    return f'"{row.revision}"'


def _identity(row: SettingsSection | None) -> StationSettings:
    """The stored identity, or ``station_not_initialized`` before the Controller made it."""
    if row is None:
        raise _not_set_up()
    settings = settings_of(row.value)
    if settings.id is None:
        raise _not_set_up()
    return settings


def _location(settings: StationSettings) -> v1.Location | None:
    if settings.latitude is None or settings.longitude is None:
        return None
    # The station keeps no elevation yet (the contract's ``LocationUpdate``).
    return v1.Location(latitude=settings.latitude, longitude=settings.longitude)


@router.get("/station", response_model=v1.Station)
async def get_station(session: Session, settings: Settings, response: Response) -> v1.Station:
    """Identity, location and software of the station, with its ``ETag``."""
    row = await session.get(SettingsSection, "station")
    settings_row = _identity(row)
    assert row is not None and settings_row.id is not None  # _identity refused both
    response.headers["ETag"] = _etag(row)
    location = _location(settings_row)
    return v1.Station(
        id=settings_row.id,
        name=settings_row.name,
        location=location,
        timezone=settings_row.timezone,
        language=STATION_LANGUAGE,
        software=v1.StationSoftware(
            version=__version__,
            api_version=v1.API_VERSION,
            slot=read_slot_status(settings.SLOT_STATUS_PATH),
        ),
        hardware=read_hardware(settings.SLOT_DT_ROOT),
        created_at=created_at(settings_row.id, row.updated_at),
    )


@router.patch("/station", response_model=v1.Station)
async def update_station(
    update: v1.StationUpdate,
    writers: Writers,
    session: Session,
    settings: Settings,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> v1.Station:
    """Rename the station or change its location or time zone."""
    if if_match is None or not if_match.strip():
        raise precondition_required()
    checked = validate_station_update(update)
    now = datetime.now(UTC)
    async with write(writers) as writer:
        row = await writer.get(SettingsSection, "station")
        stored = _identity(row)
        assert row is not None  # _identity refused a missing row
        require_match(if_match, _etag(row))
        stored, changes = await apply_station_update(
            writer, checked, row=row, stored=stored, validated=True
        )
    old = stored.model_dump()
    for field, value in sorted(changes.items()):
        audit("station", str(stored.id), field, old[field], value, now)
    # The read session has not read yet: its snapshot holds the change.
    return await get_station(session, settings, response)


_STARTED_US = type_coerce(Recording.started_at, Integer())


def _waiting_for(analyzer: str) -> ColumnElement[bool]:
    """A recording the analyzer has not finished: no entry yet, or only a claim.

    One JSON read per recording: no entry has no ``state`` either.
    """
    state = func.json_extract(Recording.analysis_state, f"$.{analyzer}.state", type_=String())
    return func.coalesce(state, "running") == "running"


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


async def waiting(
    session: AsyncSession,
    switched_on: Mapping[str, datetime | None],
    now: datetime,
    lag: timedelta,
) -> tuple[int, dict[str, tuple[int, datetime | None, int]]]:
    """Recordings on disk waiting for a switched-on analyzer, in one pass.

    ``switched_on`` maps each switched-on analyzer to when it was switched on,
    if known.  Returns the count waiting for at least one of them, and per
    analyzer how many wait for it, the oldest recording made since its
    switching on that has waited longer than ``lag``, and how many
    have.  A month of five
    microphones' 10-s segments takes about 1 s on the workstation for two
    analyzers — what the waiting count alone took on every status request
    before; ``OutcomeCache`` reads it once a minute.
    """
    if not switched_on:
        return 0, {}
    analyzers = sorted(switched_on)
    lagging_before = to_epoch_us(now - lag)
    columns: list[Any] = [func.count(case((or_(*map(_waiting_for, analyzers)), 1)))]
    for analyzer in analyzers:
        lagging = and_(_waiting_for(analyzer), lagging_before >= _STARTED_US)
        if (since := switched_on[analyzer]) is not None:
            lagging = and_(lagging, to_epoch_us(since) <= _STARTED_US)
        columns += [
            func.count(case((_waiting_for(analyzer), 1))),
            func.min(case((lagging, _STARTED_US))),
            func.count(case((lagging, 1))),
        ]
    row = (await session.execute(select(*columns).where(Recording.deleted_at.is_(None)))).one()
    per_analyzer = {}
    for n, analyzer in enumerate(analyzers):
        pending, oldest, lagging_count = row[1 + 3 * n : 4 + 3 * n]
        per_analyzer[analyzer] = (
            int(pending),
            from_epoch_us(int(oldest)) if oldest is not None else None,
            int(lagging_count),
        )
    return int(row[0]), per_analyzer


async def analysis_reading(
    session: AsyncSession, enabled: set[str], now: datetime, lag: timedelta
) -> AnalysisReading:
    """How each switched-on analyzer's analyses ended in ``ANALYSIS_WINDOW``, and what waits.

    An analyzer was switched on at its module's ``updated_at``: whoever writes
    the row stamps it (a database trigger on every change of ``enabled`` is
    planned), and a later change that left it on only moves the start
    forward, hiding an older backlog — never raising one.
    """
    since = (now - ANALYSIS_WINDOW).astimezone(UTC).isoformat()
    made_after = to_epoch_us(now - ANALYSIS_LOOKBACK)
    switched_on: dict[str, datetime | None] = {}
    for analyzer in sorted(enabled):
        module = await session.get(Module, analyzer)
        switched_on[analyzer] = module.updated_at if module is not None else None
    pending_count, lagging = await waiting(session, switched_on, now, lag)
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
        _, oldest_lagging, lagging_count = lagging[analyzer]
        outcomes.append(
            AnalyzerOutcomes(
                analyzer=analyzer,
                failed_count=len(failed),
                done_count=done_count,
                first_failed_at=failed[0][0] if failed else None,
                last_reason=failed[-1][1] if failed else None,
                oldest_waiting_at=oldest_waiting,
                last_finished_at=last_finished,
                enabled_at=switched_on[analyzer],
                oldest_lagging_at=oldest_lagging,
                lagging_count=lagging_count,
            )
        )
    return AnalysisReading(
        outcomes=outcomes,
        pending_count=pending_count,
        pending_by_analyzer={analyzer: values[0] for analyzer, values in lagging.items()},
    )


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
    #: The analyzers' reading, as cached (``OutcomeCache``).
    analysis: AnalysisReading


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
    station = settings_of(row.value) if row is not None else StationSettings()
    needing = LOCATION_ANALYZERS & enabled
    location_missing = bool(needing) and (station.latitude is None or station.longitude is None)
    changes = [row.updated_at] if row is not None else []
    if location_missing:
        for analyzer in sorted(needing):
            module = await session.get(Module, analyzer)
            changes += [module.updated_at] if module is not None else []
    lag = analysis_lag((await sync_settings(session)).archive)
    analysis = await cache.get(
        enabled, now, lambda: analysis_reading(session, enabled, now, lag), lag
    )
    failing = sync.state == "failing"
    reason = await sync_failing_reason(session, heartbeats) if failing else None
    # A refused section has no start the station knows; an old failed upload is none.
    since = await failing_since(session) if failing and reason != CONFIG_INVALID_REASON else None
    facts = StationFacts(
        rows=await microphone_rows(session),
        heartbeats=heartbeats,
        storage=await storage_usage(session, settings.API_STORAGE_PATH),
        clock_synced=clock_synced(heartbeats),
        sync=sync,
        sync_failing_since=since,
        sync_failing_reason=reason,
        location_missing=location_missing,
        location_missing_since=max(changes) if location_missing and changes else None,
        analysis=analysis.outcomes,
        booted_at=now - timedelta(seconds=uptime)
        if (uptime := host.uptime_s()) is not None
        else None,
        read_at=now,
        analysis_lag=lag,
        expected_microphones=read_expected_microphones(settings.HARDWARE_STATUS_PATH),
    )
    return StationReading(station=station, enabled=enabled, facts=facts, analysis=analysis)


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

    activities = [
        (row, activity_of(row.microphone, row.last_segment_at, heartbeats)) for row in rows
    ]
    judgements = [
        judge_microphone(
            enabled=row.microphone.enabled,
            enrollment_state=row.microphone.enrollment_state,
            connection_state=row.microphone.connection_state,
            recording_state=activity.state,
        )
        for row, activity in activities
    ]
    missing_judgement = judge_missing_microphones(
        (row.microphone for row in rows), expected=facts.expected_microphones
    )
    expected_count = sum(judgement.expected for judgement in judgements)
    recording_count = sum(
        judgement.expected and activity.state == "recording"
        for (_, activity), judgement in zip(activities, judgements, strict=True)
    )
    last_segment_at = max(
        (row.last_segment_at for row in rows if row.last_segment_at is not None), default=None
    )
    components = [
        *capture_components(rows, heartbeats, now, missing_count=missing_judgement.missing_count),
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
            expected_count=expected_count,
            components=components,
            retention_level=storage.retention_level,
            clock_synced=synced,
            microphone_judgements=judgements,
            missing_judgement=missing_judgement,
        ),
        time=now,
        clock=v1.ClockStatus(synced=synced),
        uptime_s=uptime if (uptime := host.uptime_s()) is not None else 0,
        resources=host.resources(),
        storage=storage,
        recording=v1.RecordingSummary(
            recording_count=recording_count,
            expected_count=expected_count,
            missing_count=missing_judgement.missing_count,
            last_segment_at=last_segment_at,
        ),
        analysis=v1.AnalysisSummary(pending_count=reading.analysis.pending_count),
        sync=v1.SyncSummary(state=sync.state, pending_count=sync.pending_count),
        alerts=counts(alerts_of(conditions(facts), station.id, seen, now)),
        components=components,
    )
