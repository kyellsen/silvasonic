"""Modules: the station's optional features, wanted and actual (ADR-0029).

A module is a row of ``modules``: the Controller writes one for every
feature this station can run (each Tier-2 worker it knows, and
``cloud_sync``, which the Processor's Upload Worker runs), so every module
listed is ``available``.  ``enabled`` is the switch; ``state`` is what the
module does, read from the same components as ``GET /station/status``:

*   an analyzer from its worker's heartbeat (the component named after it);
*   ``cloud_sync`` from the Upload Worker's part of the Processor's heartbeat.

``disabled`` once a switched-off module has stopped, while one still
running after it was switched off shows what it does.  A switched-on
module without a heartbeat is ``starting`` for :data:`START_GRACE` after
it was switched, then ``failed`` (``no_heartbeat``).  ``unknown`` while the
heartbeats cannot be read.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from silvasonic.core.database.models import Module
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.status import ANALYSIS_META_KEY, AnalysisMeta, ServiceMeta

#: How long a switched-on module may send no heartbeat before it is ``failed``:
#: the Controller's reconciliation, the container's start and its first beat.
START_GRACE = timedelta(minutes=3)

#: The category of every module the contract names (``ModuleId``).
CATEGORIES: Mapping[str, str] = {
    "birdnet": "analysis",
    "bats": "analysis",
    "weather": "environment",
    "cloud_sync": "sync",
    "live_audio": "audio",
    "remote_access": "network",
}

#: Component states a switched-off module may still be in while it stops.
_STOPPING = frozenset({"running", "idle", "starting"})

#: A component state as a module state.
_STATES: Mapping[str, v1.ModuleState] = {
    "running": "running",
    "idle": "idle",
    "starting": "starting",
    "failed": "failed",
    "unknown": "unknown",
}


def category_of(module_id: str) -> str | None:
    """The module's category, or ``None`` for a module this API does not know."""
    if module_id in CATEGORIES:
        return CATEGORIES[module_id]
    return "analysis" if module_id in ANALYZER_MODULES else None


def module_state(
    module: Module, component: v1.ComponentStatus, no_heartbeat: str, now: datetime
) -> tuple[v1.ModuleState, str | None]:
    """The module's actual state and message, from its component (module docstring)."""
    state = component.state
    if not module.enabled:
        if state in _STOPPING:
            return _STATES[state], component.message
        return "unknown" if state == "unknown" else "disabled", None
    if state == "stopped":
        # Switched on, but the worker has not seen the switch yet.
        return "starting", None
    just_switched = now - module.updated_at < START_GRACE
    if state == "failed" and component.message == no_heartbeat and just_switched:
        return "starting", None
    return _STATES[state], component.message


def analyzer_activity(
    meta: ServiceMeta | Mapping[str, Any] | None, pending_count: int | None
) -> v1.ModuleActivity:
    """An analyzer's activity: its pending recordings, and its worker's counters.

    Reads the typed :class:`~silvasonic.core.schemas.status.AnalysisMeta` model
    from ``meta.analysis``; tolerates raw mappings in unit tests by validating
    through the model's fields defensively.
    """
    if isinstance(meta, ServiceMeta):
        counters = meta.analysis
        if counters is None:
            return v1.ModuleActivity(pending_count=pending_count)
        processed = counters.total_analyzed
        return v1.ModuleActivity(
            pending_count=pending_count,
            processed_count=processed,
            error_count=counters.total_errors,
            average_duration_ms=counters.avg_inference_ms if processed else None,
        )

    raw = meta.get(ANALYSIS_META_KEY) if isinstance(meta, Mapping) else None
    if not isinstance(raw, Mapping):
        return v1.ModuleActivity(pending_count=pending_count)

    field_names = list(AnalysisMeta.model_fields)
    # Field order in AnalysisMeta: backlog_pending, total_analyzed, total_detections,
    # total_errors, avg_inference_ms, ...
    processed_key = field_names[1]
    errors_key = field_names[3]
    avg_key = field_names[4]

    def count(key: str) -> int | None:
        value = raw.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return int(value)
        return None

    processed_raw = count(processed_key)
    average_raw = raw.get(avg_key)
    return v1.ModuleActivity(
        pending_count=pending_count,
        processed_count=processed_raw,
        error_count=count(errors_key),
        average_duration_ms=float(average_raw)
        if processed_raw
        and isinstance(average_raw, int | float)
        and not isinstance(average_raw, bool)
        else None,
    )
