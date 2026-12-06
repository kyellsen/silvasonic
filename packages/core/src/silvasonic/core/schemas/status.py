"""The status a service reports about itself: its heartbeat (ADR-0019 §2.4).

One schema for every writer and reader, whether the heartbeat travels as a
Redis key or as the file ``<runtime>/<instance_id>/status.json`` of ADR-0041.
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


class HeartbeatPayload(BaseModel):
    """Heartbeat JSON payload schema (ADR-0019 §2.4, ADR-0012).

    All heartbeats use this schema.  Service-specific fields are added
    via the ``meta`` dict (e.g. ``meta.db_level``, ``meta.host_resources``).
    """

    service: str
    instance_id: str
    timestamp: float
    health: dict[str, Any]
    activity: str
    meta: dict[str, Any]
    #: Seconds until the next heartbeat; ``None`` from a writer older than
    #: the field, which a reader takes as :data:`DEFAULT_HEARTBEAT_INTERVAL_S`.
    interval_s: float | None = Field(default=None, gt=0)

    @property
    def stale_after_s(self) -> float:
        """Seconds without a change after which this status counts as gone."""
        interval = self.interval_s or DEFAULT_HEARTBEAT_INTERVAL_S
        return max(HEARTBEAT_TTL_MIN_S, interval * HEARTBEAT_TTL_MULTIPLIER)
