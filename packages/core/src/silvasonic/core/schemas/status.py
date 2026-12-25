"""The status a service reports about itself: its heartbeat (ADR-0019 §2.4, ADR-0041, ADR-0042).

One schema for every writer and reader, written atomically to
``<runtime>/<instance_id>/status.json`` (ADR-0041, fixed as the
``service-status`` contract in ADR-0042).
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, Field

#: Highest ``service-status`` contract major version supported by this release (ADR-0042, B-2).
SERVICE_STATUS_SUPPORTED_MAJOR: int = 1

#: Seconds between two heartbeats unless a service is told otherwise.
DEFAULT_HEARTBEAT_INTERVAL_S: float = 10.0

#: A status counts as gone once it has not changed for this many intervals.
HEARTBEAT_TTL_MULTIPLIER: int = 3

#: The shortest span after which a status counts as gone, in seconds.
HEARTBEAT_TTL_MIN_S: float = 30.0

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
    health: dict[str, Any] = Field(
        description=(
            "Service health object emitted by HealthMonitor.get_status(): 'status' "
            "('ok' or 'error'), 'live' (bool), and per-component entries under "
            "'components' ({'healthy': bool, 'details': str, 'required': bool})"
        ),
    )
    activity: str = Field(
        description=(
            "Current high-level activity label (e.g. 'recording', 'standby', 'stopped', 'running')"
        ),
    )
    meta: dict[str, Any] = Field(
        description=(
            "Open telemetry map; conventionally includes 'resources' and optional "
            "service-specific sections"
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
