"""The status a service reports about itself: its heartbeat (ADR-0019 §2.4, ADR-0041, ADR-0042).

One schema for every writer and reader, written atomically to
``<runtime>/<instance_id>/status.json`` (ADR-0041, fixed as the
``service-status`` contract in ADR-0042).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    WrapValidator,
)
from pydantic.json_schema import GetJsonSchemaHandler, JsonSchemaValue
from pydantic_core import CoreSchema

#: Highest ``service-status`` contract major version supported by this release (ADR-0042, B-2).
SERVICE_STATUS_SUPPORTED_MAJOR: int = 1

#: Key inside ``HeartbeatPayload.meta`` holding :class:`AnalysisMeta`.
ANALYSIS_META_KEY: str = "analysis"

#: Release that may remove the legacy ``details`` state-word compatibility layer (R2).
LEGACY_DETAILS_REMOVE_IN: str = "v0.11.0"

#: Legacy ``details`` strings kept alongside typed ``ComponentHealth.state`` until
#: :data:`LEGACY_DETAILS_REMOVE_IN` so ``v0.9.6`` readers classify staggered restarts
#: accurately (R2).
LEGACY_DETAIL_DISABLED: str = "state: disabled"
LEGACY_DETAIL_OUTSIDE_WINDOW: str = "state: outside_window"

#: Seconds between two heartbeats unless a service is told otherwise.
DEFAULT_HEARTBEAT_INTERVAL_S: float = 10.0

#: A status counts as gone once it has not changed for this many intervals.
HEARTBEAT_TTL_MULTIPLIER: int = 3

#: The shortest span after which a status counts as gone, in seconds.
HEARTBEAT_TTL_MIN_S: float = 30.0


class HealthComponent(StrEnum):
    """Closed vocabulary of health component names reported in ``service-status``."""

    INIT = "init"
    MAIN = "main"
    SERVICE = "service"
    DATABASE = "database"
    DATABASE_SCHEMA = "database_schema"
    RECORDER = "recorder"
    DISK_SPACE = "disk_space"
    CONTROLLER = "controller"
    RECONCILER = "reconciler"
    RECORDERS = "recorders"
    DEVICE_SCAN = "device_scan"
    WORKER_MARKERS = "worker_markers"
    STATUS_FILES = "status_files"
    PROCESSOR = "processor"
    INDEXER = "indexer"
    JANITOR = "janitor"
    UPLOAD_WORKER = "upload_worker"
    BIRDNET = "birdnet"
    BATS = "bats"
    FLEET = "fleet"


class ComponentHealthState(StrEnum):
    """Closed lifecycle state reported per component in ``health.components``."""

    RUNNING = "running"
    IDLE = "idle"
    STARTING = "starting"
    STOPPED = "stopped"
    FAILED = "failed"


def _coerce_open_component_state(value: Any) -> Any:
    """Accept known ``ComponentHealthState`` values and read unknown non-empty strings as absent.

    Within major version 1 (B-2), a newer minor release may add a state word.
    Writers use the closed :class:`ComponentHealthState` enum; readers coerce an
    unknown non-empty string to ``None`` rather than dropping the status file,
    while still rejecting empty strings and non-string types.
    """
    if value is None or isinstance(value, ComponentHealthState):
        return value
    if isinstance(value, str):
        if not value:
            raise ValueError("ComponentHealth.state must not be an empty string")
        try:
            return ComponentHealthState(value)
        except ValueError:
            return None
    return value


class _OpenComponentStateSchema:
    """Export ``ComponentHealth.state`` as open-on-read referencing ``ComponentHealthState``."""

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        json_schema = handler(core_schema)
        any_of = json_schema.get("anyOf")
        if isinstance(any_of, list):
            any_of.insert(1, {"minLength": 1, "type": "string"})
        return json_schema


OpenComponentHealthState = Annotated[
    ComponentHealthState | None,
    BeforeValidator(_coerce_open_component_state),
    _OpenComponentStateSchema,
]


def _validate_open_components(
    value: Any,
    handler: Any,
) -> dict[HealthComponent | str, ComponentHealth]:
    """Validate ``health.components`` while tolerating unknown non-empty v1.x component keys."""
    if not isinstance(value, Mapping):
        result: dict[HealthComponent | str, ComponentHealth] = handler(value)
        return result
    validated: dict[HealthComponent | str, ComponentHealth] = {}
    for raw_key, raw_entry in value.items():
        if not isinstance(raw_key, str) or not raw_key:
            raise ValueError("health.components keys must be non-empty strings")
        try:
            key: HealthComponent | str = HealthComponent(raw_key)
        except ValueError:
            key = raw_key
        entry = (
            raw_entry
            if isinstance(raw_entry, ComponentHealth)
            else ComponentHealth.model_validate(raw_entry)
        )
        validated[key] = entry
    return validated


class _OpenHealthComponentsSchema:
    """Export ``ServiceHealth.components`` as open-on-read referencing ``$defs.HealthComponent``."""

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        from pydantic_core import core_schema as cs

        json_schema = handler(core_schema)
        hc_schema = TypeAdapter(HealthComponent).core_schema
        ref = hc_schema.get("ref")
        if isinstance(ref, str):
            enum_ref = handler(
                cs.definitions_schema(cs.definition_reference_schema(ref), [hc_schema])
            )
        else:
            enum_ref = handler(hc_schema)
        json_schema["propertyNames"] = {"anyOf": [enum_ref, {"minLength": 1, "type": "string"}]}
        return json_schema


class ComponentHealth(BaseModel):
    """Health entry for one named component inside ``health.components``."""

    healthy: bool = Field(description="Whether this component is currently healthy")
    details: str = Field(
        default="",
        description=(
            "Human-readable detail text for operators and logs; readers use 'state' "
            "for lifecycle classification (service-status >= 1.1.0)"
        ),
    )
    required: bool = Field(
        default=True,
        description="Whether an unhealthy component causes overall health.status to be 'error'",
    )
    state: OpenComponentHealthState = Field(
        default=None,
        description=(
            "Typed component lifecycle state (added in service-status 1.1.0); "
            "omitted, null, or an unknown non-empty string from a newer v1 minor "
            "release is read as absent"
        ),
    )

    def __getitem__(self, key: str) -> Any:
        """Return a field value by name for dict-style compatibility."""
        if key in type(self).model_fields:
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        """Return whether *key* is a declared field name."""
        return isinstance(key, str) and key in type(self).model_fields

    def get(self, key: str, default: Any = None) -> Any:
        """Return a field value by name, or *default* when absent."""
        if key in type(self).model_fields:
            return getattr(self, key)
        return default


class ServiceHealth(BaseModel):
    """Typed ``health`` object emitted by ``HealthMonitor.get_status()``."""

    model_config = ConfigDict(extra="allow")

    status: Literal["ok", "error"] = Field(
        default="ok",
        description=(
            "Aggregated service health: 'ok' when all required components are healthy and live"
        ),
    )
    live: bool | None = Field(
        default=None,
        description="Whether the service's liveness watchdog is fresh",
    )
    components: Annotated[
        dict[HealthComponent | str, ComponentHealth],
        WrapValidator(_validate_open_components),
        _OpenHealthComponentsSchema,
    ] = Field(
        default_factory=dict,
        description=(
            "Per-component health entries keyed by HealthComponent (open-on-read for "
            "non-empty string keys from newer v1 minor releases)"
        ),
    )

    def __getitem__(self, key: str) -> Any:
        """Return a field or extra value by key for dict-style compatibility."""
        if key in type(self).model_fields:
            return getattr(self, key)
        if self.model_extra and key in self.model_extra:
            return self.model_extra[key]
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        """Return whether *key* is a declared field or extra key."""
        if not isinstance(key, str):
            return False
        if key in type(self).model_fields:
            return True
        return bool(self.model_extra and key in self.model_extra)

    def get(self, key: str, default: Any = None) -> Any:
        """Return a field or extra value by key, or *default* when absent."""
        if key in type(self).model_fields:
            return getattr(self, key)
        if self.model_extra and key in self.model_extra:
            return self.model_extra[key]
        return default


class AnalysisMeta(BaseModel):
    """Typed operational counters reported under ``meta.analysis`` by analysis workers."""

    backlog_pending: int = Field(
        default=0,
        ge=0,
        description="Number of recordings currently awaiting analysis by this worker",
    )
    total_analyzed: int = Field(
        default=0,
        ge=0,
        description="Total recordings analysed since this worker process started",
    )
    total_detections: int = Field(
        default=0,
        ge=0,
        description="Total detections emitted since this worker process started",
    )
    total_errors: int = Field(
        default=0,
        ge=0,
        description="Total analysis errors since this worker process started",
    )
    avg_inference_ms: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Mean inference duration per analysed recording in milliseconds",
    )
    total_silent: int | None = Field(
        default=None,
        ge=0,
        description="Optional count of recordings judged silent by an ultrasonic trigger",
    )
    total_skipped: int | None = Field(
        default=None,
        ge=0,
        description="Optional count of recordings skipped by this worker",
    )
    windows_total: int | None = Field(
        default=None,
        ge=0,
        description="Optional total spectrogram windows evaluated by this worker",
    )
    windows_active: int | None = Field(
        default=None,
        ge=0,
        description="Optional spectrogram windows exceeding the activity trigger",
    )

    def __getitem__(self, key: str) -> Any:
        """Return a counter value by field name for dict-style compatibility."""
        if key in type(self).model_fields:
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        """Return whether *key* is a declared counter field name."""
        return isinstance(key, str) and key in type(self).model_fields

    def get(self, key: str, default: Any = None) -> Any:
        """Return a counter value by field name, or *default* when absent."""
        if key in type(self).model_fields:
            return getattr(self, key)
        return default

    @classmethod
    def extract_activity_counters(
        cls, raw: Mapping[str, Any]
    ) -> tuple[int | None, int | None, float | None]:
        """Extract ``(total_analyzed, total_errors, avg_inference_ms)`` from a raw mapping.

        Tolerates partial or mistyped entries in untyped mappings (such as legacy
        payloads or unit tests) without depending on field ordering.
        """

        def _int_or_none(value: Any) -> int | None:
            if isinstance(value, int | float) and not isinstance(value, bool):
                return int(value)
            return None

        processed = _int_or_none(raw.get("total_analyzed"))
        errors = _int_or_none(raw.get("total_errors"))
        avg_raw = raw.get("avg_inference_ms")
        avg = (
            float(avg_raw)
            if processed and isinstance(avg_raw, int | float) and not isinstance(avg_raw, bool)
            else None
        )
        return processed, errors, avg


class ServiceMeta(BaseModel):
    """Open telemetry map under ``meta`` with typed ``analysis`` counters."""

    model_config = ConfigDict(extra="allow")

    analysis: AnalysisMeta | None = Field(
        default=None,
        description="Typed operational counters reported by analysis workers (BirdNET, bats)",
    )

    def __getitem__(self, key: str) -> Any:
        """Return a populated field or extra key for dict-style compatibility."""
        if key in type(self).model_fields:
            value = getattr(self, key)
            if value is not None:
                return value
            raise KeyError(key)
        if self.model_extra and key in self.model_extra:
            return self.model_extra[key]
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        """Return whether *key* is a populated field or extra key."""
        if not isinstance(key, str):
            return False
        if key in type(self).model_fields:
            return getattr(self, key) is not None
        return bool(self.model_extra and key in self.model_extra)

    def get(self, key: str, default: Any = None) -> Any:
        """Return a populated field or extra value, or *default* when absent."""
        if key in type(self).model_fields:
            value = getattr(self, key)
            return default if value is None else value
        if self.model_extra and key in self.model_extra:
            return self.model_extra[key]
        return default


#: Lifecycle state reported by the native Recorder (ADR-0042, B-5).
RecorderState = Literal["standby", "recording", "stopped"]

#: Closed vocabulary of standby, config-rejection, and stop reasons (ADR-0042, B-5).
RecorderStatusReason = Literal[
    "no_config",
    "config_rejected",
    "device_missing",
    "device_busy",
    "capture_failed",
    "stall",
    "config_changed",
    "signal",
    "crashed",
]


class RecorderStatus(BaseModel):
    """Typed status payload emitted by the native Recorder (ADR-0042, B-5).

    Open for additive fields within major version 1 (unknown keys ignored by
    readers).  Contains no ``watchdog_*`` keys and no ``oom_score_adj``.
    Keys read by the Station API (``segments_promoted``, ``clock_synchronized``)
    keep their existing names.
    """

    state: RecorderState = Field(
        description=(
            "Recorder lifecycle state: 'standby' (waiting for valid config or device), "
            "'recording' (capturing audio), or 'stopped' (orderly exit or ExecStopPost; "
            "a 'stopped' document does not go stale)"
        ),
    )
    reason: RecorderStatusReason | None = Field(
        default=None,
        description=(
            "Closed-vocabulary reason explaining 'standby' or 'stopped' states, or "
            "'config_rejected' when a running Recorder refuses a modified config file "
            "while continuing to record (B-3)"
        ),
    )
    detail: str | None = Field(
        default=None,
        description="Optional human-readable detail complementing 'reason'",
    )
    start_count: int = Field(
        ge=1,
        description=(
            "Starts of this Recorder instance since host boot, counted in a file inside "
            "its runtime directory (maps to Station API restart_count = start_count - 1)"
        ),
    )
    frames_dropped: int = Field(
        ge=0,
        description="Total capture frames dropped since this Recorder process started",
    )
    segments_promoted: int = Field(
        ge=0,
        description="Total segments promoted since this Recorder process started",
    )
    config_revision: int | None = Field(
        default=None,
        ge=1,
        description="Active recorder-config revision currently applied, or null in standby",
    )
    profile_slug: str | None = Field(
        default=None,
        description="Active microphone profile slug echoed from recorder-config for correlation",
    )
    clock_synchronized: bool | None = Field(
        default=None,
        description=("Whether the host kernel clock is synchronised (adjtimex); null when unknown"),
    )
    last_segment_at: AwareDatetime | None = Field(
        default=None,
        description="Optional UTC timestamp of the last promoted segment start",
    )
    level_dbfs: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Optional recent audio input level in dBFS",
    )


class HeartbeatPayload(BaseModel):
    """Heartbeat JSON payload schema (ADR-0019 §2.4, ADR-0041, ADR-0042).

    All services write this schema to ``/run/silvasonic/<instance_id>/status.json``.
    The native Recorder populates the typed ``recorder`` block (:class:`RecorderStatus`);
    other service-specific telemetry (and legacy Python Recorder fields during the
    Stage 1 transition) live inside ``meta``.
    """

    contract_version: int = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the service-status contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    service: str = Field(
        description="Canonical service name (e.g. 'recorder', 'controller', 'processor', 'api')",
    )
    instance_id: str = Field(
        description=(
            "Unique service instance identifier; status file writers require a safe "
            "/run/silvasonic/ subdirectory name (silvasonic.core.runtime_status.status_dir_name)"
        ),
    )
    timestamp: float = Field(
        allow_inf_nan=False,
        description="Unix epoch timestamp in seconds when this status document was written",
    )
    health: ServiceHealth = Field(
        description=(
            "Service health object emitted by HealthMonitor.get_status(): 'status' "
            "('ok' or 'error'), 'live' (bool), and per-component entries under "
            "'components' ({'healthy': bool, 'details': str, 'required': bool, 'state'?: enum})"
        ),
    )
    activity: str = Field(
        description=(
            "Current high-level activity label (e.g. 'recording', 'standby', 'stopped', 'running')"
        ),
    )
    meta: ServiceMeta = Field(
        description=(
            "Open telemetry map; conventionally includes 'resources', typed 'analysis' "
            "counters for analysis workers, and optional service-specific sections"
        ),
    )
    #: Seconds until the next heartbeat; ``None`` from a writer older than
    #: the field, which a reader takes as :data:`DEFAULT_HEARTBEAT_INTERVAL_S`.
    interval_s: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Expected seconds until the next status update; omitted or null defaults to 10.0 s"
        ),
    )
    version: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Optional release identifier ('<version>+<short_sha>' compiled in from "
            "SILVASONIC_RELEASE_VERSION in release builds, or '<crate>-dev' otherwise; "
            "reported identically by --version and status.json, B-5, B-5a)"
        ),
    )
    recorder: RecorderStatus | None = Field(
        default=None,
        description="Typed Recorder status emitted by native Recorder instances (B-5)",
    )

    @property
    def stale_after_s(self) -> float:
        """Seconds without a change after which this status counts as gone."""
        interval = self.interval_s or DEFAULT_HEARTBEAT_INTERVAL_S
        return max(HEARTBEAT_TTL_MIN_S, interval * HEARTBEAT_TTL_MULTIPLIER)


def unsupported_status_contract_version(
    document: str | bytes,
    *,
    max_major: int = SERVICE_STATUS_SUPPORTED_MAJOR,
) -> int | None:
    """Return the document's ``contract_version`` if it exceeds ``max_major``, else ``None``.

    Inspects raw JSON before full Pydantic validation so a status document from a
    future major version with breaking fields is still recognised and refused for
    its version (ADR-0042, B-2).
    """
    try:
        parsed = json.loads(document)
    except ValueError, TypeError:
        return None
    if not isinstance(parsed, dict):
        return None
    version = parsed.get("contract_version")
    if isinstance(version, int) and not isinstance(version, bool) and version > max_major:
        return version
    return None
