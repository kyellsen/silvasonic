"""Pydantic schemas for the ``settings`` table sections (ADR-0023, ADR-0033).

Each schema corresponds to a row (``section``) in the ``settings`` table.
Defaults here MUST mirror ``config/defaults.yml``.

Order: cross-cutting (station, recording, auth) first, then by roadmap
milestone (storage v0.5, sync v0.6, birdnet v0.7).

Keys follow the naming rules of ADR-0033: a quantity carries its unit
(``_s``, ``_percent``, ``_bytes_per_s``), a boolean is an adjective.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from silvasonic.core.schemas.bats import BatsSettings

#: Wall-clock time ``HH:MM`` (24 h).
LOCAL_TIME_PATTERN = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class StationOnly:
    """Marks a settings field whose value never leaves the station.

    ``Annotated[<type>, STATION_ONLY]`` on a field keeps it out of every
    representation of the section the Station API serves (``GET /settings``):
    credentials, and whatever has a resource of its own, such as the upload
    target (``GET /sync`` shows it without its secret).  The field is stored,
    validated and dumped as any other.
    """


#: The one marker instance; see :class:`StationOnly`.
STATION_ONLY = StationOnly()


def station_only_fields(model: type[BaseModel]) -> frozenset[str]:
    """The fields of ``model`` marked :data:`STATION_ONLY`."""
    return frozenset(
        name
        for name, field in model.model_fields.items()
        if any(isinstance(meta, StationOnly) for meta in field.metadata)
    )


class TimeWindow(BaseModel):
    """A daily window; it may cross midnight (``start`` later than ``end``)."""

    start: str = Field(..., pattern=LOCAL_TIME_PATTERN)
    end: str = Field(..., pattern=LOCAL_TIME_PATTERN)


class StationSettings(BaseModel):
    """Identity of the station (section: ``station``).

    ``id`` is a UUIDv7 the Controller's seeder generates once on first boot
    and never overwrites.
    """

    id: uuid.UUID | None = None
    name: str = "Silvasonic MVP"
    #: Degrees north, WGS 84; bounds as ``Location`` in the Station API contract.
    latitude: float | None = Field(default=None, ge=-90, le=90)
    #: Degrees east, WGS 84.
    longitude: float | None = Field(default=None, ge=-180, le=180)
    #: IANA time zone name (e.g. ``Europe/Berlin``) for local days and hours;
    #: ``None`` until set.  Every stored time stays UTC.
    timezone: str | None = None


class RecordingSettings(BaseModel):
    """Recording behaviour (section: ``recording``).

    No service enforces ``max_microphones`` today: a limit that refused or
    stopped a Recorder would risk Data Capture Integrity.
    """

    auto_enrollment: bool = True
    #: 1 to 32, as in the Station API contract (``RecordingSettings``); the
    #: bound keeps a client from storing a number no station could reach.
    max_microphones: int = Field(default=5, ge=1, le=32)


class AuthDefaults(BaseModel):
    """Default admin credentials (section: ``auth``)."""

    default_username: str = "admin"
    default_password: str = "1234"


#: Bounds of a storage threshold an operator sets through the Station API
#: (``PATCH /settings/storage``), in percent of the writable space.  The
#: stored model keeps its own wider bounds (1 to 100): tests and
#: ``config/defaults.override.yml`` may set any rising thresholds.  Below
#: the floor, retention would delete recordings an operator meant to keep;
#: above the cap, Panic would start only when the Recorder can no longer
#: write (``used / (used + free)``, root's reserve left out).
API_STORAGE_THRESHOLD_BOUNDS: dict[str, tuple[float, float]] = {
    "warning_percent": (50.0, 93.0),
    "critical_percent": (60.0, 94.0),
    "emergency_percent": (70.0, 95.0),
}

#: The shortest detection horizon, in days, an operator sets through the
#: Station API; ``0`` and ``None`` (keep every detection) stay allowed.
API_DETECTION_MIN_AGE_DAYS = 30


class StorageSettings(BaseModel):
    """Storage retention and indexing (section: ``storage``, v0.5.0).

    The three ``*_percent`` thresholds are user settings; the remaining keys
    are operational tuning of the Processor that no user sets.

    A threshold is a percent of the disk, at least 1: a value below 1 is a
    fraction typed by mistake (``0.9`` for 90 %), which would hold the
    Janitor in Panic.  The thresholds must rise strictly from housekeeping
    (``warning``) over defensive (``critical``) to panic (``emergency``).
    """

    @model_validator(mode="after")
    def _check_threshold_order(self) -> StorageSettings:
        """Reject thresholds that do not rise strictly (warning < critical < emergency)."""
        if not self.warning_percent < self.critical_percent < self.emergency_percent:
            msg = (
                "storage thresholds must rise strictly: warning_percent "
                f"({self.warning_percent}) < critical_percent ({self.critical_percent}) "
                f"< emergency_percent ({self.emergency_percent})"
            )
            raise ValueError(msg)
        return self

    @field_validator("index_interval_s")
    @classmethod
    def _check_index_interval(cls, value: float) -> float:
        """Require a positive interval: the Indexer sleeps this long between cycles."""
        if not value > 0:
            msg = f"must be greater than 0, got {value}"
            raise ValueError(msg)
        return value

    warning_percent: float = Field(70.0, ge=1.0, le=100.0)
    critical_percent: float = Field(80.0, ge=1.0, le=100.0)
    emergency_percent: float = Field(90.0, ge=1.0, le=100.0)
    #: Seconds between the starts of two Janitor cycles; the Janitor has its own clock.
    cleanup_interval_s: int = Field(60, ge=1)
    #: Recordings per deletion batch, one short transaction; Housekeeping deletes
    #: one batch per cycle, Defensive and Panic as many as the disk needs.
    #: At least 1: SQLite reads a negative ``LIMIT`` as unlimited.
    cleanup_batch_files: int = Field(50, ge=1)
    index_interval_s: float = 2.0
    #: Detections older than this many days are deleted in batches, the
    #: rollups stay (ADR-0037).  0 means never delete: every detection is
    #: kept, as with ``None``.  A negative number of days is refused, and so
    #: is one past 36500 (a hundred years): a horizon is days, not a way to
    #: say "never", which 0 and ``None`` already say.
    detection_max_age_days: int | None = Field(None, ge=0, le=36500)
    #: Detections deleted per transaction of that retention, 1 to 1000.  A
    #: batch is one transaction and one ``IN (…)`` list: measured on a
    #: laptop, 5000 rows held the write lock for up to 1.6 s, and 1000 keeps
    #: one batch well below the Controller's patience on a Pi 5.
    detection_cleanup_batch_rows: int = Field(500, ge=1, le=1000)
    #: Seconds between two WAL checkpoints of the Janitor (ADR-0037).  0 means
    #: never: the Janitor does not checkpoint.  A negative interval is refused.
    wal_checkpoint_interval_s: int = Field(300, ge=0)


class ArchiveSettings(BaseModel):
    """What a station archives and its budget (ADR-0040).

    Part of the ``sync`` section.  Every stream of every microphone goes up;
    the budget only warns.
    """

    #: Hardware IDs of microphones whose raw ultrasonic files the bat worker
    #: judged silent (no trigger, no detection) stay out of the archive.
    release_silent: list[str] = Field(default_factory=list)
    #: Hours a raw ultrasonic file of such a microphone waits for the bat
    #: analysis; without a result by then it goes up.
    analysis_wait_h: float = Field(24.0, ge=0.0, le=24.0 * 14)
    #: Bytes the station expects to write to the target from ``budget_start``
    #: to ``budget_end``; ``None`` is no budget and no warning.
    #: At most 1 PB: a larger number is a typing error, and Python would
    #: carry it into arithmetic no budget needs.
    budget_bytes: int | None = Field(None, ge=1, le=10**15)
    #: First day of the budget period (UTC).
    budget_start: date | None = None
    #: Last day of the budget period (UTC), inclusive.
    budget_end: date | None = None

    @model_validator(mode="after")
    def _check_budget(self) -> ArchiveSettings:
        if self.budget_bytes is None:
            return self
        if self.budget_start is None or self.budget_end is None:
            msg = "a budget needs budget_start and budget_end"
            raise ValueError(msg)
        if self.budget_end < self.budget_start:
            msg = "budget_end must not lie before budget_start"
            raise ValueError(msg)
        return self


class SyncSettings(BaseModel):
    """Cloud Sync settings (section: ``sync``, v0.6.0).

    Whether the upload runs at all is the ``cloud_sync`` row of the
    ``modules`` table, not a key of this section.

    The ``remote_config`` dict is validated at runtime against the
    type-specific Pydantic schemas in ``silvasonic.core.schemas.cloud_sync``
    (e.g. ``WebDAVConfig``, ``S3Config``) via ``validate_rclone_config()``.

    Remote credentials are **not** seeded via ``defaults.yml``.  They are
    provisioned by the ``CloudSyncSeeder`` from ``SILVASONIC_CLOUD_REMOTE_*``
    environment variables, or configured via Web-UI (v0.9.0).  The module
    stays switched off until a valid remote is configured.

    Sensitive values in ``remote_config`` (user, pass) are Fernet-encrypted
    at rest (``enc:`` prefix).  Decryption uses ``SILVASONIC_ENCRYPTION_KEY``
    from ``.env`` via ``silvasonic.core.crypto.decrypt_value()``.
    """

    #: Seconds between upload batch checks; 0 or less would spin the worker.
    #: Only that floor is enforced: the Upload Worker drops a row that fails
    #: validation and stops uploading, so a slow but working value must pass.
    poll_interval_s: int = Field(30, ge=1)
    #: Upload bandwidth limit in bytes per second, at least 1024 (1 KiB/s,
    #: the smallest limit rclone's ``--bwlimit`` is given); ``None`` is
    #: unlimited.  0 is no "unlimited": it is refused like any value below
    #: 1024, which would otherwise crawl at 1 KiB/s unnoticed.  At most
    #: 10 GiB/s: a larger number gives rclone a limit it cannot parse.
    bandwidth_limit_bytes_per_s: int | None = Field(1_048_576, ge=1024, le=10 * 1024**3)
    #: Upload only within this daily window, ``HH:MM`` on the wall clock of
    #: ``station.timezone`` (UTC while none is set); ``None`` is always.
    window: TimeWindow | None = None
    #: What goes to the target, and within which budget (ADR-0040).
    archive: ArchiveSettings = ArchiveSettings()

    # --- Remote target (single-target KISS, v0.6.0) ---
    # Station-only: the target is its own resource (``GET /sync`` shows it
    # without its secret), and ``remote_config`` holds the credentials.
    remote_type: Annotated[str | None, STATION_ONLY] = None
    """Rclone backend type: ``"webdav"``, ``"s3"``, ``"sftp"``, ``"drive"``."""

    remote_name: Annotated[str, STATION_ONLY] = "silvasonic-remote"
    """Rclone remote name used in the generated ``rclone.conf``."""

    remote_config: Annotated[dict[str, Any], STATION_ONLY] = {}
    """Type-specific config passed to the rclone backend (url, user, pass, etc.)."""

    # --- Future implementation details (post-v1.0.0) ---
    # batch_burst_limit: int = 50


#: The values of the BirdNET worker's ``model`` setting: a model, each one's
#: files pinned in ``silvasonic.birdnet.models`` (ADR-0046), or ``auto``,
#: the best model the station's memory holds.  The Controller resolves the
#: value and sets the worker's memory limit to go with it
#: (``silvasonic.core.schemas.birdnet_models``).
BirdnetModelKey = Literal[
    "auto",
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
    "birdnet-2.4",
]


class BirdnetSettings(BaseModel):
    """BirdNET inference settings (section: ``birdnet``, v0.7.0).

    Lifecycle toggle (``enabled``) is in ``modules`` (ADR-0029).
    """

    #: Which model analyses.  A change recreates the worker with the limit
    #: that model needs; ``auto`` chooses by the station's memory.
    model: BirdnetModelKey = "birdnet-2.4"
    #: At least 0.01 (BirdNET's own floor): 0 accepts every analysis window.
    min_confidence: float = Field(0.65, ge=0.01, le=1.0)
    #: Audio kept before and after a detection's window in its clip; at most
    #: 10 s, so a clip stays under half a minute.
    clip_padding_s: float = Field(3.0, ge=0.0, le=10.0)
    #: Below the 3 s analysis window, or the window step would be 0 or less.
    overlap_s: float = Field(0.0, ge=0.0, lt=3.0)
    #: Slope on the model's logit; BirdNET-Analyzer's own range, 0.5 to 1.5.
    sensitivity: float = Field(1.0, ge=0.5, le=1.5)
    #: Inference threads of the model, read when a model loads. At most the
    #: reference station's four cores; above the worker's CPU limit
    #: (ADR-0020) more threads are only throttled.
    thread_count: int = Field(1, ge=1, le=4)
    processing_order: Literal["oldest_first", "newest_first"] = "oldest_first"


#: The model of each section a ``settings`` row can hold, in the order of
#: ``config/defaults.yml``.  ``auth`` is not among them: its values become a
#: ``users`` row.  A row holds every field of its model (ADR-0039 §2).
SETTINGS_SECTIONS: dict[str, type[BaseModel]] = {
    "station": StationSettings,
    "recording": RecordingSettings,
    "storage": StorageSettings,
    "sync": SyncSettings,
    "birdnet": BirdnetSettings,
    "bats": BatsSettings,
}


class RejectedField(NamedTuple):
    """A stored value the section's model rejects, with the model's reason."""

    #: Dotted path of the field; empty where the section as a whole is
    #: rejected (a rule across fields, or a row that is no mapping).
    field: str
    error: str


def valid_section[T: BaseModel](
    model: type[T], stored: Any, in_use: T | None
) -> tuple[T, list[RejectedField]]:
    """The stored section as its model, with every rejected field replaced.

    A stored value the model rejects must not stop a service, nor take the
    other stored values with it: a bound tightened by a release (say
    ``thread_count`` above the new maximum) costs that one field.  Each
    rejected field takes its value in use, or its default when there is
    none yet; the other stored values apply, and a field the row lacks
    takes its default.  Where the remaining
    values still do not form a valid section (a rule across fields), the
    whole section falls back the same way, and the rejected fields end
    with one whose ``field`` is empty.  The stored row is not touched; the
    caller logs the rejected fields, since only it knows its service.

    Args:
        model: The section's model.
        stored: The row's value as read from the ``settings`` table.
        in_use: The section the caller runs on now, ``None`` before the first load.

    Returns:
        The section to run on, and the rejected fields (empty when the row is valid).
    """
    try:
        return model.model_validate(stored), []
    except ValidationError as exc:
        errors = exc.errors()
    rejected = [
        RejectedField(".".join(str(part) for part in error["loc"]), error["msg"])
        for error in errors
    ]
    fallback = in_use if in_use is not None else model()
    fields = {str(error["loc"][0]) for error in errors if error["loc"]}
    if isinstance(stored, dict) and fields and all(error["loc"] for error in errors):
        in_use_values = fallback.model_dump()
        replaced = {key: in_use_values[key] for key in fields if key in in_use_values}
        kept = {key: value for key, value in stored.items() if key not in fields}
        try:
            return model.model_validate({**kept, **replaced}), rejected
        except ValidationError as exc:
            rule = "; ".join(error["msg"] for error in exc.errors())
            return fallback, [*rejected, RejectedField("", rule)]
    return fallback, rejected
