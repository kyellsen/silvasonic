"""Shapes of the Fleet API, stage 1 (ADR-0047, proposed).

The contract is ``docs/api/fleet-openapi.yaml``.  Each model carries the name
of the schema it implements there, and every field the contract's name
(ADR-0033).

A station's report is an envelope around documents the Station API serves,
so the station shapes come from :mod:`silvasonic.core.schemas.api` and are
not defined a second time.  The ``fleet-agent`` on the station builds a
:class:`StationReport`; the fleet server (``services/fleet``) validates one
and answers with the remaining models.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, Field

from . import api as v1
from .alerts import Severity

#: ``info.version`` of the contract these shapes implement.
FLEET_API_VERSION = "1.0.0-draft.1"

#: Current major version of the fleet report protocol (ADR-0042, ADR-0047).
#: The fleet server accepts the current version and the previous version (N and N-1).
FLEET_PROTOCOL_VERSION = 1


def supported_fleet_protocol_versions(
    current: int = FLEET_PROTOCOL_VERSION,
) -> frozenset[int]:
    """Major ``protocol_version`` values accepted by a fleet server at version ``current``.

    Per ADR-0042 / ``fleet-report`` contract, the server accepts both ``N`` and
    ``N - 1`` (where positive) so stations and servers upgrade independently.
    """
    return frozenset(version for version in (current, current - 1) if version >= 1)


#: What every station token starts with; ``sst_`` is a station's own API
#: token (ADR-0034), ``sft_`` lets a station report to a fleet server.
STATION_TOKEN_PREFIX = "sft_"

#: Decimals of latitude and longitude that leave the station (ADR-0047 §2.5).
LOCATION_DECIMALS = 2

#: Days of ``detection_timeline`` in a report: today and the seven before.
TIMELINE_DAYS = 8

#: Pattern of an operator station group label (ADR-0057 §2.3, §2.7).
STATION_GROUP_PATTERN = r"^[a-z0-9-]{1,40}$"

#: Lifecycle states of a station on the fleet server (ADR-0057 §2.7).
StationLifecycle = Literal["prepared", "delivered", "reporting", "retired"]

#: Lifecycle states settable through ``PATCH /stations/{station_id}``.
StationLifecycleTarget = Literal["delivered", "retired"]

# --- What a station sends ------------------------------------------------------


class StationReport(BaseModel):
    """The station's own documents at one moment (``StationReport``).

    A part the station could not produce is ``None``.  ``station`` is always
    there: the reporter remembers the last one it read.
    """

    protocol_version: int = Field(
        default=FLEET_PROTOCOL_VERSION,
        ge=1,
        description=(
            "Fleet report protocol major version. Optional for stations predating "
            "this field (treated as 1). The fleet server accepts the current and "
            "the previous protocol version."
        ),
    )
    id: uuid.UUID = Field(description="UUIDv7 chosen by the station; makes delivery idempotent")
    sent_at: AwareDatetime
    station: v1.Station
    status: v1.StationStatus | None
    #: Stops at the first invalid microphone, like the station's own lists
    #: (``v1.StationStatus``): the errors of one item, not of every item.
    microphones: Annotated[list[v1.Microphone], Field(fail_fast=True)] | None
    storage: v1.Storage | None
    detection_timeline: v1.DetectionTimeline | None
    #: Stops at the first invalid alert, like ``microphones``.  Optional so
    #: stations predating Phase 6b stay valid (``None``).
    alerts: Annotated[list[v1.Alert], Field(fail_fast=True)] | None = None
    dropped_count: int = Field(ge=0)


# The bounds of a report, which the fleet server holds every station to
# (review of 2026-12-06).  A station within them is always taken.

#: Largest body of a report, in bytes.
MAX_REPORT_BYTES = 256 * 1024

#: Years a time in a report may lie in: from the first, up to and not
#: including the second.  Near year 1 or 9999 a time leaves the calendar
#: when it is moved to another zone; a station whose clock was never set
#: reports 1970.
REPORT_YEARS = (1970, 2200)

#: Levels a report may be nested; a report has about six.  SQLite refuses a
#: JSON document deeper than 1000 levels.
MAX_REPORT_DEPTH = 64

#: Microphones the server judges of one report: the first that should
#: record.  A station lists every microphone it has seen, so a report may
#: hold more; it is taken, and the rest are not judged.
JUDGED_MICROPHONES = 32


# --- What the fleet server makes of it -----------------------------------------


class AlertCounts(BaseModel):
    """Active alerts by severity (``AlertCounts``)."""

    critical_count: int
    warning_count: int


class FleetStationHead(BaseModel):
    """What the server itself says about a station: ``FleetStation`` without ``report``.

    No schema of the contract.  The server keeps a report as it received it
    and serves it as stored, fields it does not know included, so these are
    the fields it builds when it answers.
    """

    id: uuid.UUID
    name: str
    #: Open enum (``FleetStationState``): ``ok``, ``degraded``, ``error``, ``silent``, ``pending``.
    state: str
    #: Open enum; server-side reasons when ``state`` is ``degraded``, empty otherwise.
    degraded_reasons: list[str] = Field(default_factory=list)
    first_report_at: AwareDatetime | None
    last_report_at: AwareDatetime | None
    silent_since: AwareDatetime | None
    clock_offset_s: float | None
    alerts: AlertCounts
    lifecycle: StationLifecycle = "reporting"
    group: str | None = None
    prepared_at: AwareDatetime | None = None
    registered_name: str | None = None
    previous_board_serial: str | None = None
    board_serial_changed_at: AwareDatetime | None = None


class FleetStation(FleetStationHead):
    """One station with its last report (``FleetStation``)."""

    report: StationReport | None


class StationRegister(BaseModel):
    """Request to register an expected station before its first report (``StationRegister``)."""

    name: str = Field(min_length=1, max_length=100)
    group: str = Field(default="default", pattern=STATION_GROUP_PATTERN)


class StationLifecycleUpdate(BaseModel):
    """Request to advance a station's lifecycle (``StationLifecycleUpdate``)."""

    lifecycle: StationLifecycleTarget


class ReportSample(BaseModel):
    """The numbers the server keeps of one past report (``ReportSample``)."""

    received_at: AwareDatetime
    sent_at: AwareDatetime
    #: Open enum (``FleetStationState``).
    state: str
    clock_offset_s: float | None
    dropped_count: int
    recording_count: int | None = None
    expected_count: int | None = None
    clock_synced: bool | None = None
    uptime_s: int | None = None
    used_percent: float | None = None
    days_until_cleanup: float | None = None
    #: Open enum (the station contract's ``SyncStatus.state``).
    upload_state: str | None = None
    upload_pending_count: int | None = None
    software_version: str | None = None


# --- Alerts --------------------------------------------------------------------


class FleetAlert(BaseModel):
    """A condition the fleet server found (``FleetAlert``).

    The station contract's ``Alert`` with the station it concerns.  Stage 1
    raises ``station.silent``, ``recording.stalled`` and ``station.duplicate``.
    """

    id: uuid.UUID
    station_id: uuid.UUID
    #: Open enum.
    code: str
    severity: Severity
    state: v1.AlertState
    subject: v1.ResourceRef | None = None
    params: dict[str, Any]
    raised_at: AwareDatetime
    acknowledged_at: AwareDatetime | None = None
    acknowledged_by: uuid.UUID | None = None
    resolved_at: AwareDatetime | None = None


# --- Station tokens ------------------------------------------------------------


class StationToken(BaseModel):
    """A credential one station reports with, without its secret (``StationToken``)."""

    id: uuid.UUID
    name: str
    token_prefix: str
    station_id: uuid.UUID | None
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None


class StationTokenCreate(BaseModel):
    """Request for a new station token (``StationTokenCreate``).

    Without ``station_id`` the token may only bring a station the server has
    not seen; with it, the token is bound to that known station at once (a
    rotation: a new token for a station, the old one revoked afterwards).
    """

    name: str = Field(min_length=1, max_length=100)
    station_id: uuid.UUID | None = None


class StationTokenCreated(StationToken):
    """A new station token with its secret, shown once (``StationTokenCreated``)."""

    token: str
