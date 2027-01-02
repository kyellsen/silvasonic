"""Response shapes of the Station API, ``/api/v1`` (ADR-0032).

The contract is ``docs/api/openapi.yaml``.  Each model here carries the name
of the schema it implements there, and every field has the contract's name
(ADR-0033), so a response serialises straight into the contract's JSON.

Only the shapes the ``api`` service serves are defined, and of those only the
fields the station can answer today: an optional field the contract allows
to be absent is left out rather than filled with a guess.  The list of what
is missing is in ``services/api/README.md``.

Timestamps are aware datetimes and serialise as RFC 3339 in UTC (``…Z``).
A field the contract marks as an open enum is a plain ``str``: the station
may report a value the draft does not list yet, and a client must tolerate it.

A field the contract makes optional but not nullable (an ``integer`` that may
be absent) is declared with :func:`omitted`: ``None`` here means "not known",
and the field is left out of the JSON instead of being sent as ``null``.
"""

from __future__ import annotations

import datetime as dt
import unicodedata
import uuid
from functools import cache
from typing import Annotated, Any, ClassVar, Literal
from zoneinfo import available_timezones

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError
from silvasonic.core.schemas.alerts import Severity
from silvasonic.core.schemas.environment import (
    Aggregation,
    FetchOutcome,
    ObservationQuality,
    SourceKind,
)
from silvasonic.core.schemas.microphones import MicrophoneProfile as ProfileConfig
from silvasonic.core.schemas.species import SpeciesRecordType

#: ``info.version`` of the contract these shapes implement.
API_VERSION = "1.0.0-draft.1"

# --- Enums the contract keeps closed ---------------------------------------

ConnectionState = Literal["connected", "disconnected"]
EnrollmentState = Literal["pending", "enrolled", "ignored"]
ReviewState = Literal["unreviewed", "confirmed", "rejected"]
RetentionLevel = Literal["normal", "warning", "critical", "emergency"]
ActivityState = Literal["recording", "starting", "stopped", "failed", "unknown"]
AnalysisStateValue = Literal["pending", "done", "failed", "skipped"]
StationState = Literal["ok", "degraded", "error"]
ComponentState = Literal["running", "idle", "starting", "stopped", "failed", "unknown"]
SyncState = Literal[
    "disabled", "unconfigured", "idle", "uploading", "waiting_for_window", "failing"
]
SyncTargetState = Literal["off", "no_target", "set"]
AlertState = Literal["active", "acknowledged", "resolved"]
#: Open enum: ``unknown`` while the services' heartbeats cannot be read.
ModuleState = Literal["disabled", "starting", "running", "idle", "failed", "unavailable", "unknown"]
Role = Literal["viewer", "operator", "admin"]
TokenScope = Literal["read"]
AuditActorType = Literal["user", "token", "system", "fleet"]
AuditOutcome = Literal["success", "denied", "failed"]
EnvironmentSourceKind = SourceKind
EnvironmentAggregation = Aggregation
EnvironmentQuality = ObservationQuality
EnvironmentFetchOutcome = FetchOutcome


def _is_none(value: object) -> bool:
    return value is None


def omitted() -> Any:
    """A field that is left out of the JSON while it is ``None``."""
    return Field(default=None, exclude_if=_is_none)


# --- Lists and errors ---------------------------------------------------------


class Page[T](BaseModel):
    """One page of a list: ``{items, next_cursor}``; ``null`` cursor ends it."""

    items: list[T]
    next_cursor: str | None


class ProblemFieldError(BaseModel):
    """One invalid field of a request (``Problem.errors[]``)."""

    pointer: str = Field(description="JSON Pointer into the body, or the parameter name")
    code: str
    detail: str | None = None


class Problem(BaseModel):
    """An RFC 9457 problem document with a stable ``code``."""

    type: str
    title: str
    status: int
    code: str
    detail: str | None = None
    instance: str | None = None
    request_id: str | None = None
    errors: list[ProblemFieldError] | None = None
    analyzer: str | None = None
    model_ids: list[str] | None = None


# --- Meta ----------------------------------------------------------------------


class Info(BaseModel):
    """What this station speaks and whether it still needs setup (``Info``)."""

    api_version: str
    software_version: str
    setup_required: bool
    auth_methods: list[str]
    capabilities: list[str]
    writes_enabled: bool


class Health(BaseModel):
    """Liveness of the API itself (``Health``)."""

    status: Literal["ok"] = "ok"


# --- Station -------------------------------------------------------------------


class Location(BaseModel):
    """Where the station stands (``Location``)."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    elevation_m: float | None = None


class StationSlot(BaseModel):
    """Active A/B system slot (``StationSlot``)."""

    booted: Literal["a", "b"]
    accepted: bool


class StationSoftware(BaseModel):
    """Software the station runs (``Station.software``)."""

    version: str
    api_version: str
    slot: StationSlot | None = None


class StationHardware(BaseModel):
    """The computer the station runs on (``Station.hardware``)."""

    model: str | None = None
    architecture: str | None = None
    serial_number: str | None = None


@cache
def _timezones() -> frozenset[str]:
    return frozenset(available_timezones())


#: Characters a name refuses: control (``Cc``) and invisible format
#: characters (``Cf``: zero-width spaces, bidirectional overrides).
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})

#: A slug as the contract writes it (``Slug``).
SLUG_PATTERN = r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$"


def _tidied_name(value: object) -> object:
    """A name as stored: NFC, no white space at either end, no hidden character."""
    if not isinstance(value, str):
        return value
    value = unicodedata.normalize("NFC", value).strip()
    if any(unicodedata.category(character) in _HIDDEN_CATEGORIES for character in value):
        raise PydanticCustomError(
            "hidden_character", "A name holds no control or invisible characters"
        )
    return value


class LocationUpdate(BaseModel):
    """Where the station stands, as a client sets it (``LocationUpdate``).

    Strict: finite numbers only, no string or boolean read as one, and no
    key the contract does not name.  The elevation is not stored yet, so it
    is not among them.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class StationUpdate(BaseModel):
    """Rename the station or change its location, time zone or language.

    ``StationUpdate``, a merge patch: at least one field; ``location: null``
    removes the location and ``timezone: null`` the time zone, and no other
    field may be ``null``.  The name loses white space at either end and
    refuses control and invisible characters.  Whether the language is one
    the station speaks is the API's to judge.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    _nullable: ClassVar[frozenset[str]] = frozenset({"location", "timezone"})

    name: str | None = Field(default=None, min_length=1, max_length=100)
    location: LocationUpdate | None = None
    timezone: str | None = None
    language: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _no_stray_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None and info.field_name not in cls._nullable:
            raise PydanticCustomError("null_not_allowed", "This field cannot be null")
        return value

    @field_validator("name", mode="before")
    @classmethod
    def _tidy_name(cls, value: object) -> object:
        return _tidied_name(value)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is not None and value not in _timezones():
            raise PydanticCustomError(
                "unknown_timezone", "Not an IANA time zone this station knows"
            )
        return value

    @model_validator(mode="after")
    def _one_field(self) -> StationUpdate:
        if not self.model_fields_set:
            raise PydanticCustomError("missing", "Name at least one field to change")
        return self


class Station(BaseModel):
    """Identity, location and software of the station (``Station``)."""

    id: uuid.UUID
    name: str
    location: Location | None
    #: IANA name; ``None`` until set.
    timezone: str | None
    language: str
    software: StationSoftware
    hardware: StationHardware
    created_at: AwareDatetime


class StorageUsage(BaseModel):
    """Disk usage of the recordings' filesystem (``StorageUsage``)."""

    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_percent: float
    retention_level: RetentionLevel


class ClockStatus(BaseModel):
    """Whether the station clock follows a time source (``StationStatus.clock``)."""

    synced: bool | None


class StationResources(BaseModel):
    """What the station's computer uses right now (``StationStatus.resources``)."""

    cpu_percent: float
    cpu_count: int
    memory_total_bytes: int
    memory_used_bytes: int
    temperature_c: float | None


class RecordingSummary(BaseModel):
    """How many microphones record (``StationStatus.recording``)."""

    recording_count: int = Field(description="Microphones recording right now")
    expected_count: int = Field(description="Microphones connected, enrolled and enabled")
    missing_count: int | None = Field(
        default=None,
        ge=0,
        exclude_if=_is_none,
        description="Expected microphones not accounted for by any known microphone",
    )
    last_segment_at: AwareDatetime | None


class AnalysisSummary(BaseModel):
    """The analysis backlog (``StationStatus.analysis``)."""

    pending_count: int


class SyncSummary(BaseModel):
    """The upload in brief (``StationStatus.sync``)."""

    state: SyncState
    #: ``None`` unless an archive target is set (``SyncStatus.target_state``).
    pending_count: int | None


class AlertCounts(BaseModel):
    """Active alerts by severity (``StationStatus.alerts``)."""

    critical_count: int
    warning_count: int


class ComponentStatus(BaseModel):
    """One part of the station and what it does (``ComponentStatus``)."""

    id: str
    #: Open enum.
    kind: str
    state: ComponentState
    message: str | None = None
    microphone_id: uuid.UUID | None = None
    updated_at: AwareDatetime


class StationStatus(BaseModel):
    """Is everything running — one snapshot for the dashboard (``StationStatus``)."""

    state: StationState
    time: AwareDatetime
    clock: ClockStatus
    uptime_s: int
    resources: StationResources
    storage: StorageUsage
    recording: RecordingSummary
    analysis: AnalysisSummary
    sync: SyncSummary
    alerts: AlertCounts
    # A list of models that a station's report carries stops validating at its
    # first invalid item (fail_fast): a quarter MiB of invalid items made over
    # a million errors and held the fleet server for seconds (2026-12-06).  A
    # comment, not the docstring: that is the Station API's schema description.
    components: Annotated[list[ComponentStatus], Field(fail_fast=True)]


# --- Microphones ---------------------------------------------------------------


class CaptureConfig(BaseModel):
    """What the assigned profile makes the microphone record (``CaptureConfig``)."""

    sample_rate_hz: int
    channels: int
    sample_format: Literal["S16LE", "S24LE", "S32LE"]
    segment_duration_s: int
    raw_enabled: bool
    processed_enabled: bool
    gain_db: float


class RecordingActivity(BaseModel):
    """Whether and how a microphone records (``RecordingActivity``).

    The counters come from the Recorder's heartbeat and are left out while
    no Recorder reports for the microphone.
    """

    state: ActivityState
    last_segment_at: AwareDatetime | None = None
    segment_count: int | None = omitted()
    restart_count: int | None = omitted()
    restart_limit: int | None = omitted()
    failure_reason: str | None = None
    level_dbfs: float | None = None


class Microphone(BaseModel):
    """One microphone with its recording state (``Microphone``)."""

    id: uuid.UUID
    hardware_id: str
    name: str
    model: str
    serial_number: str | None
    connection_state: ConnectionState
    first_seen_at: AwareDatetime | None
    last_seen_at: AwareDatetime | None
    enrollment_state: EnrollmentState
    enabled: bool
    profile_slug: str | None
    capture: CaptureConfig | None
    recording: RecordingActivity
    hardware: dict[str, Any]


class MicrophoneUpdate(BaseModel):
    """Rename a microphone, switch it, enrol it or assign its profile (``MicrophoneUpdate``).

    A merge patch: at least one field; only ``profile_slug`` may be ``null``.
    Strict, as ``StationUpdate``: no string or number read as a boolean, no
    key the contract does not name, and the name tidied the same way.
    Whether the profile exists, and whether the microphone may take it, is
    the API's to judge against what is stored.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    _nullable: ClassVar[frozenset[str]] = frozenset({"profile_slug"})

    name: str | None = Field(default=None, min_length=1, max_length=100)
    enabled: bool | None = None
    enrollment_state: EnrollmentState | None = None
    profile_slug: str | None = Field(default=None, max_length=100, pattern=SLUG_PATTERN)

    @field_validator("*", mode="before")
    @classmethod
    def _no_stray_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None and info.field_name not in cls._nullable:
            raise PydanticCustomError("null_not_allowed", "This field cannot be null")
        return value

    @field_validator("name", mode="before")
    @classmethod
    def _tidy_name(cls, value: object) -> object:
        return _tidied_name(value)

    @model_validator(mode="after")
    def _one_field(self) -> MicrophoneUpdate:
        if not self.model_fields_set:
            raise PydanticCustomError("missing", "Name at least one field to change")
        return self


class MicrophoneProfile(ProfileConfig):
    """A capture profile as the station holds it (``MicrophoneProfile``).

    Every field of the profile model the Recorder runs on, so a field added
    there is served without a change here, plus what only the station knows.
    """

    #: The format version of the profile file: the Recorder's concern, not a
    #: client's, so it stays off the wire.
    schema_version: str = Field(default="2.0", exclude=True)
    #: Shipped with the software; read-only.
    built_in: bool
    #: A microphone names this profile.
    in_use: bool


# --- Recordings ----------------------------------------------------------------


class RecordingFile(BaseModel):
    """One stream of a recording (``RecordingFile``)."""

    available: bool
    size_bytes: int
    sample_rate_hz: int
    audio_url: str | None


class AnalysisState(BaseModel):
    """What one analyzer did with a recording (``AnalysisState``)."""

    state: AnalysisStateValue
    reason: str | None = None
    finished_at: AwareDatetime | None = None
    detection_count: int | None = None
    #: The analyzer's activity trigger fired; ``None`` without a trigger or a result.
    activity: bool | None = None
    #: The model that gave up (its ``model`` setting key), on ``failed`` with
    #: ``attempts_exhausted`` only; ``None`` otherwise and for older entries.
    model: str | None = None


class Recording(BaseModel):
    """One recorded segment (``Recording``)."""

    id: uuid.UUID
    microphone_id: uuid.UUID
    started_at: AwareDatetime
    duration_s: float
    clock_synced: bool
    sample_rate_hz: int
    channels: int
    raw: RecordingFile
    processed: RecordingFile | None
    analysis: dict[str, AnalysisState]
    detection_count: int
    uploaded_at: AwareDatetime | None
    deleted_at: AwareDatetime | None
    #: Open enum: ``retention``, ``manual``, and ``missing`` from reconciliation.
    deletion_reason: str | None


# --- Detections and species ----------------------------------------------------


class DetectionReview(BaseModel):
    """Review of a detection (``DetectionReview``)."""

    model_config = ConfigDict(extra="forbid")

    state: ReviewState
    corrected_species_id: str | None = Field(
        default=None, strict=True, max_length=100, pattern=SLUG_PATTERN
    )
    note: str | None = Field(default=None, strict=True, max_length=1000)
    reviewed_at: AwareDatetime | None = None
    reviewed_by: uuid.UUID | None = None


class DetectionUpdate(BaseModel):
    """Confirm, reject or correct a detection (``DetectionUpdate``, a merge patch)."""

    model_config = ConfigDict(extra="forbid")

    review: DetectionReview


class Detection(BaseModel):
    """One classification result (``Detection``)."""

    id: uuid.UUID
    recording_id: uuid.UUID
    microphone_id: uuid.UUID
    #: Open enum (``Analyzer``).
    analyzer: str
    species_id: str
    scientific_name: str
    common_name: str = Field(description="In the requested language")
    started_at: AwareDatetime
    ended_at: AwareDatetime
    offset_s: float
    confidence: float
    clock_synced: bool
    clip_url: str | None
    model_version: str | None
    details: dict[str, Any]
    review: DetectionReview


class SpeciesStats(BaseModel):
    """Detection statistics of a species over a window (``SpeciesStats``)."""

    detection_count: int
    first_detected_at: AwareDatetime | None
    last_detected_at: AwareDatetime | None
    max_confidence: float | None
    first_ever_detected_at: AwareDatetime | None


class Species(BaseModel):
    """Portrait of one species (``Species``)."""

    id: str
    scientific_name: str
    common_name: str = Field(description="In the requested language")
    common_names: dict[str, str]
    #: Open enum (``SpeciesCategory``).
    category: str
    analyzers: list[str]
    description: str | None
    descriptions: dict[str, str]
    description_attribution: str | None
    image_url: str | None
    image_attribution: str | None
    reference_url: str | None
    conservation_status: str | None
    watched: bool
    stats: SpeciesStats | None


# --- Statistics ----------------------------------------------------------------


class StatsSummary(BaseModel):
    """Headline numbers for a time window (``StatsSummary``)."""

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)

    from_: AwareDatetime | None = Field(alias="from")
    to: AwareDatetime | None
    recording_count: int
    recorded_duration_s: float
    detection_count: int
    species_count: int
    new_species_count: int


class CategoryStats(BaseModel):
    """Detection and distinct-class figures for one species category (``CategoryStats``)."""

    #: Open enum (``SpeciesCategory``).
    category: str
    record_type: SpeciesRecordType
    detection_count: int
    species_count: int
    #: Open enum (``CategoryValidation``).
    validation: str


class CategoryStatsList(BaseModel):
    """Figures per species category with detections in a window (``CategoryStatsList``)."""

    items: list[CategoryStats]


class TimelineCategoryCount(BaseModel):
    """Detections and classes of one category in a timeline bucket (``TimelineCategoryCount``)."""

    #: Open enum (``SpeciesCategory``).
    category: str
    record_type: SpeciesRecordType
    detection_count: int
    species_count: int


class TimelineBucket(BaseModel):
    """Detections and species in one time bucket (``DetectionTimeline.items[]``)."""

    start: AwareDatetime
    detection_count: int
    species_count: int
    #: Per-category counts in ``SPECIES_CATEGORY_ORDER``; omitted when not
    #: counted per group, ``[]`` when counted and nothing was heard.
    categories: Annotated[list[TimelineCategoryCount], Field(fail_fast=True)] | None = omitted()


class DetectionTimeline(BaseModel):
    """Detections and species per time bucket (``DetectionTimeline``)."""

    bucket: str
    timezone: str
    # Stops at the first invalid item, like StationStatus.components.
    items: Annotated[list[TimelineBucket], Field(fail_fast=True)]


class HeatmapCell(BaseModel):
    """Detections in one hour of one local date (``DetectionHeatmap.items[]``)."""

    date: str = Field(description="Local date, ISO 8601 (YYYY-MM-DD)")
    hour: int = Field(ge=0, le=23)
    detection_count: int


class DetectionHeatmap(BaseModel):
    """Detections by hour of day and date (``DetectionHeatmap``)."""

    timezone: str
    items: list[HeatmapCell]


class ConfidenceBand(BaseModel):
    """Detections in one tenth of confidence (``DetectionConfidence.items[]``).

    ``confidence_to`` is exclusive, but the last band holds 1.0 as well.
    """

    confidence_from: float = Field(ge=0, le=1)
    confidence_to: float = Field(ge=0, le=1)
    detection_count: int


class DetectionConfidence(BaseModel):
    """Detections per tenth of confidence, the ten bands lowest first (``DetectionConfidence``)."""

    items: list[ConfidenceBand]


class CoverageBucket(BaseModel):
    """What one microphone recorded in one bucket (``RecordingCoverage.items[]``).

    ``expected_s`` counts the time the microphone was enrolled and switched on,
    whether the station ran or not, so a station that was off is a gap.  It
    begins no earlier than enrollment and ends at unenrollment or switch-off,
    as far as the database records them (``getRecordingCoverage`` says how far).
    """

    start: AwareDatetime
    microphone_id: uuid.UUID
    recorded_s: float
    expected_s: float
    gap_count: int


class RecordingCoverage(BaseModel):
    """How much of each period was recorded, per microphone (``RecordingCoverage``)."""

    bucket: str
    timezone: str
    items: list[CoverageBucket]


# --- Storage -------------------------------------------------------------------


class StorageThresholds(BaseModel):
    """Disk use at which retention starts each level (``Storage.thresholds``)."""

    warning_percent: float
    critical_percent: float
    emergency_percent: float


class StorageBreakdown(BaseModel):
    """What the recordings on disk take (``Storage.breakdown``)."""

    recordings_raw_bytes: int
    recordings_processed_bytes: int
    #: The analyzers' clips on the same filesystem; left out where the station
    #: cannot see their workspaces (``silvasonic.api.clips``).
    clips_bytes: int | None = omitted()
    #: Everything else the filesystem holds; left out with ``clips_bytes``.
    other_bytes: int | None = omitted()


class Storage(StorageUsage):
    """Disk usage, retention level and forecast (``Storage``)."""

    thresholds: StorageThresholds
    breakdown: StorageBreakdown
    growth_bytes_per_day: float | None
    days_until_cleanup: float | None
    oldest_recording_at: AwareDatetime | None
    #: Raw and processed bytes on disk the archive still owes; 0 without an archive.
    #: The Station API always sets it.  The default is for the fleet server: a
    #: station whose API predates the field reports without it, and none of
    #: those has an archive switched on.
    held_for_archive_bytes: int = 0


# --- Sync ----------------------------------------------------------------------


class SyncTarget(BaseModel):
    """The configured remote target, without its secret (``SyncTarget``)."""

    #: Open enum: ``webdav``, ``s3``, ``sftp``, ``drive``, and whatever rclone backend is set.
    type: str
    url: str | None
    path: str | None
    username: str | None
    has_secret: bool
    options: dict[str, str]


class SyncError(BaseModel):
    """The last failed upload (``SyncStatus.last_error``)."""

    time: AwareDatetime
    message: str


class SyncArchive(BaseModel):
    """The archive's budget (``SyncStatus.archive``, ADR-0040 §2.4)."""

    #: Open enum: ``none``, ``not_started``, ``running``, ``ahead_of_pace``,
    #: ``exhausted``, ``ended`` (``silvasonic.core.archive.BudgetPhase``).
    phase: str
    budget_bytes: int | None
    used_bytes: int
    allowance_bytes: int | None
    budget_start: dt.date | None
    budget_end: dt.date | None
    exhausted_on: dt.date | None


class SyncStatus(BaseModel):
    """Upload state, queue and target (``SyncStatus``)."""

    enabled: bool
    configured: bool
    target_state: SyncTargetState
    state: SyncState
    #: ``None`` unless ``target_state`` is ``set``: without an archive nothing waits.
    pending_count: int | None
    pending_bytes: int | None
    last_success_at: AwareDatetime | None
    last_connection_error_at: AwareDatetime | None
    last_error: SyncError | None
    target: SyncTarget | None
    archive: SyncArchive


class Upload(BaseModel):
    """One upload attempt (``Upload``)."""

    id: uuid.UUID
    recording_id: uuid.UUID
    attempted_at: AwareDatetime
    remote_path: str | None
    size_bytes: int
    success: bool
    error_message: str | None


# --- Events and alerts ----------------------------------------------------------


class ModuleActivity(BaseModel):
    """What a module is doing (``Module.activity``); fields depend on the module."""

    model_config = ConfigDict(extra="allow")

    pending_count: int | None = None
    processed_count: int | None = None
    error_count: int | None = None
    average_duration_ms: float | None = None
    last_activity_at: AwareDatetime | None = None
    model_version: str | None = None


class ModuleUpdate(BaseModel):
    """The switch of a module (``ModuleUpdate``, a merge patch)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class Module(BaseModel):
    """An optional feature, whether it is wanted and what it does (``Module``)."""

    #: Open enum (``ModuleId``).
    id: str
    #: Open enum: ``analysis``, ``sync``, ``environment``, ``audio``, ``network``.
    category: str
    available: bool
    enabled: bool
    state: ModuleState
    message: str | None = None
    activity: ModuleActivity
    updated_at: AwareDatetime


class ResourceRef(BaseModel):
    """The resource an alert or event is about (``ResourceRef``)."""

    #: Open enum, e.g. ``microphone``.
    type: str
    id: str


class Alert(BaseModel):
    """A condition that needs attention (``Alert``)."""

    id: uuid.UUID
    #: Open enum; the station's codes are ``AlertCode`` (``schemas.alerts``).
    code: str
    severity: Severity
    state: AlertState
    subject: ResourceRef | None
    params: dict[str, Any]
    raised_at: AwareDatetime
    acknowledged_at: AwareDatetime | None
    acknowledged_by: uuid.UUID | None
    resolved_at: AwareDatetime | None


# --- Logs ----------------------------------------------------------------------

#: The contract's ``LogLevel``, lowest first.
LogLevel = Literal["debug", "info", "warning", "error", "critical"]


class LogLine(BaseModel):
    """One log line of a component (``LogLine``)."""

    time: AwareDatetime
    component_id: str
    level: LogLevel
    message: str
    fields: dict[str, Any] = Field(default_factory=dict)


# --- Setup, auth, users and audit log (ADR-0034) -------------------------------


class SetupAdmin(BaseModel):
    """Initial administrator account created by ``POST /setup`` (``SetupRequest.admin``)."""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=12, max_length=256)


class SetupRequest(BaseModel):
    """Claim a fresh station and create its first administrator (``SetupRequest``)."""

    setup_code: str = Field(min_length=1, max_length=64)
    admin: SetupAdmin
    station: StationUpdate


class LoginRequest(BaseModel):
    """Start a session with username and password (``LoginRequest``)."""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(max_length=256)
    totp_code: str | None = Field(default=None, max_length=64, exclude_if=_is_none)


class User(BaseModel):
    """One local station account (``User``)."""

    id: uuid.UUID
    username: str
    display_name: str | None = None
    role: Role
    active: bool
    language: str | None = None
    totp_enabled: bool = False
    created_at: AwareDatetime
    last_login_at: AwareDatetime | None = None


class UserCreate(BaseModel):
    """Create a local station account (``UserCreate``)."""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=12, max_length=256)
    display_name: str | None = None
    role: Role
    language: str | None = omitted()


class UserUpdate(BaseModel):
    """Update role, state, language or reset the password of an account (``UserUpdate``)."""

    display_name: str | None = None
    role: Role | None = omitted()
    active: bool | None = omitted()
    language: str | None = None
    password: str | None = Field(default=None, min_length=12, max_length=256, exclude_if=_is_none)


class SessionClient(BaseModel):
    """Client metadata of a server-side session (``Session.client``)."""

    user_agent: str | None = None
    ip: str | None = None


class Session(BaseModel):
    """Server-side browser session (``Session``)."""

    id: uuid.UUID
    user: User
    #: Open enum: ``password``, ``totp``, ``passkey``, ``oidc``.
    auth_method: str
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None = None
    expires_at: AwareDatetime
    current: bool
    client: SessionClient = Field(default_factory=SessionClient)


class PasswordChange(BaseModel):
    """Change the signed-in user's password (``PasswordChange``)."""

    current_password: str = Field(max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class ApiToken(BaseModel):
    """Metadata of a revocable API token without its secret (``ApiToken``)."""

    id: uuid.UUID
    name: str
    role: Role
    token_prefix: str
    owner_id: uuid.UUID | None
    #: ``None`` means full permissions of ``role``; ``["read"]`` restricts to read-only (B1-F12).
    scopes: list[TokenScope] | None = None
    created_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    last_used_at: AwareDatetime | None = None


class ApiTokenCreate(BaseModel):
    """Create a personal API token (``ApiTokenCreate``)."""

    name: str = Field(min_length=1, max_length=100)
    role: Role
    #: ``None`` grants the full permissions of ``role``; ``["read"]`` restricts to read-only.
    scopes: list[TokenScope] | None = Field(default=None, min_length=1)
    expires_at: AwareDatetime | None = None


class ApiTokenCreated(ApiToken):
    """Created API token including the one-time secret (``ApiTokenCreated``)."""

    token: str


class AuditActor(BaseModel):
    """Actor of an audit log entry (``AuditEntry.actor``)."""

    type: AuditActorType
    id: str | None = None
    name: str | None = None


class AuditEntry(BaseModel):
    """One entry of the station audit log (``AuditEntry``)."""

    id: uuid.UUID
    time: AwareDatetime
    actor: AuditActor
    action: str
    target: ResourceRef | None = None
    outcome: AuditOutcome
    client_ip: str | None = None
    request_id: str | None = None
    changes: dict[str, Any] | None = None


# --- Environment (ADR-0053, planned) -------------------------------------------


class EnvironmentSource(BaseModel):
    """One environmental source with its distance and attribution (``EnvironmentSource``)."""

    id: uuid.UUID
    kind: EnvironmentSourceKind
    provider: str
    provider_id: str
    name: str
    location: Location | None = None
    distance_m: float | None = Field(ge=0)
    attribution: str | None
    last_observed_at: AwareDatetime | None = None
    last_fetched_at: AwareDatetime | None = None


class EnvironmentCurrentValue(BaseModel):
    """Newest reading of one quantity with source and age (``EnvironmentCurrentValue``)."""

    quantity: str
    labels: dict[str, str]
    unit: str
    value: float
    observed_at: AwareDatetime
    age_s: float = Field(ge=0)
    quality: EnvironmentQuality
    aggregation: EnvironmentAggregation
    interval_s: int | None = Field(default=None, ge=1)
    height_m: float | None = None
    source_id: uuid.UUID
    source_kind: EnvironmentSourceKind


class EnvironmentCurrent(BaseModel):
    """Current conditions at the station and its sources (``EnvironmentCurrent``)."""

    time: AwareDatetime
    items: list[EnvironmentCurrentValue]
    sources: list[EnvironmentSource]


class EnvironmentObservationPoint(BaseModel):
    """One observation in a time series (``EnvironmentObservationPoint``)."""

    observed_at: AwareDatetime
    value: float
    quality: EnvironmentQuality


class EnvironmentSeries(BaseModel):
    """One environmental quantity over time from one source (``EnvironmentSeries``)."""

    id: uuid.UUID
    source_id: uuid.UUID
    quantity: str
    labels: dict[str, str]
    unit: str
    aggregation: EnvironmentAggregation
    interval_s: int | None = Field(default=None, ge=1)
    height_m: float | None = None
    items: list[EnvironmentObservationPoint]


class EnvironmentObservations(BaseModel):
    """Environmental observations over time for charts (``EnvironmentObservations``)."""

    bucket: str
    timezone: str
    sources: list[EnvironmentSource]
    series: list[EnvironmentSeries]
