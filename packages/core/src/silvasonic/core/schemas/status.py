"""The status a service reports about itself: its heartbeat (ADR-0019 §2.4, ADR-0041, ADR-0042).

One schema for every writer and reader, written atomically to
``<runtime>/<instance_id>/status.json`` (ADR-0041, fixed as the
``service-status`` contract in ADR-0042).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

#: Seconds between two heartbeats unless a service is told otherwise.
DEFAULT_HEARTBEAT_INTERVAL_S: float = 10.0

#: A status counts as gone once it has not changed for this many intervals.
HEARTBEAT_TTL_MULTIPLIER: int = 3

#: The shortest span after which a status counts as gone, in seconds.
HEARTBEAT_TTL_MIN_S: float = 30.0

#: Safe directory/instance name matching ``silvasonic.core.runtime_status.status_dir_name``.
STATUS_INSTANCE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"


class HeartbeatPayload(BaseModel):
    """Heartbeat JSON payload schema (ADR-0019 §2.4, ADR-0041, ADR-0042).

    All services write this schema to ``/run/silvasonic/<instance_id>/status.json``.
    Service-specific fields live inside ``meta`` (e.g. ``meta.resources``,
    ``meta.host_resources``, ``meta.recording``).
    """

    service: str = Field(
        min_length=1,
        description="Canonical service name (e.g. 'recorder', 'controller', 'processor', 'api')",
    )
    instance_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=STATUS_INSTANCE_ID_PATTERN,
        description="Unique service instance identifier; matches its /run/silvasonic/ subdirectory",
    )
    timestamp: float = Field(
        ge=0.0,
        allow_inf_nan=False,
        description="Unix epoch timestamp in seconds when this status document was written",
    )
    health: dict[str, Any] = Field(
        description=(
            "Service health object, conventionally containing 'status' "
            "('ok', 'degraded', or 'error') and per-component entries under 'components'"
        ),
    )
    activity: str = Field(
        min_length=1,
        description="Current high-level activity label (e.g. 'recording', 'running', 'idle')",
    )
    meta: dict[str, Any] = Field(
        description=(
            "Open telemetry map; conventionally includes 'resources' and optional "
            "service-specific sections such as 'host_resources' or 'recording'"
        ),
    )
    #: Seconds until the next heartbeat; ``None`` from a writer older than
    #: the field, which a reader takes as :data:`DEFAULT_HEARTBEAT_INTERVAL_S`.
    interval_s: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description=(
            "Expected seconds until the next status update; omitted or null defaults to 10.0 s"
        ),
    )

    @property
    def stale_after_s(self) -> float:
        """Seconds without a change after which this status counts as gone."""
        interval = self.interval_s or DEFAULT_HEARTBEAT_INTERVAL_S
        return max(HEARTBEAT_TTL_MIN_S, interval * HEARTBEAT_TTL_MULTIPLIER)
