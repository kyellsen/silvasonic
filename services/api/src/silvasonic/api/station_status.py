"""The parts of ``GET /station/status`` that are judgement, not lookup.

*   **Components** come from the heartbeats.  A Recorder is
    ``capture:<microphone_id>``; the Processor's Indexer, Janitor and Upload
    Worker are ``indexing``, ``retention`` and ``sync``; the Controller is
    ``controller``; an analyzer is named after its module.  A component that
    is expected but has no heartbeat is ``failed`` (``no_heartbeat``); one
    that is switched off is ``stopped``; while the heartbeats cannot be read
    every one of them is ``unknown``.  When fewer microphones are accounted
    for than expected (``missing_count > 0``), ``capture:missing`` is added
    as ``stopped`` with message ``microphone_missing``.  The database and
    the API itself are ``running``: the answer was read through them.
*   **Missing location.**  BirdNET narrows its species by place and season;
    without the station's latitude and longitude it considers every species
    it knows.  While it is switched on, its component then says
    ``no_location`` — state unchanged, overall state unchanged — unless it
    has a failure of its own to report.
*   **The overall state** follows the contract's ``ok`` — every expected
    (connected, enrolled, enabled) microphone records and no degraded
    condition holds — and shares its per-microphone and missing-microphone
    judgements with the fleet server
    (:func:`~silvasonic.core.schemas.microphone_judgement.judge_microphone`,
    :func:`~silvasonic.core.schemas.microphone_judgement.judge_missing_microphones`).
    It is ``error`` when heartbeats are available and any connected, enrolled,
    enabled microphone is ``stopped`` or ``failed`` (or, when no per-microphone
    judgements are passed, when microphones are expected and none records).
    It is ``degraded`` for an enabled, enrolled microphone that is disconnected
    (``microphone_not_connected``), a missing microphone
    (``microphone_missing``), a connected expected microphone still in
    ``starting`` or ``unknown``, a station with no microphone to record with,
    an unreadable status, a failed component, a storage level of ``critical``
    or worse, or an unsynchronised clock.

The alert counts come from ``silvasonic.api.alerts``, as ``GET /alerts`` does.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from silvasonic.api.activity import RECORDER_SERVICE, activity_of, recorder_beat
from silvasonic.api.heartbeats import (
    Heartbeats,
    components_of,
    first_problem,
    healthy,
    reported_at,
)
from silvasonic.core.database.models import Microphone
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.microphone_judgement import (
    MICROPHONE_MISSING,
    MicrophoneJudgement,
    MissingMicrophonesJudgement,
    judge_microphone,
)
from silvasonic.core.schemas.status import (
    LEGACY_DETAIL_DISABLED,
    LEGACY_DETAIL_OUTSIDE_WINDOW,
    ComponentHealth,
    ComponentHealthState,
    HealthComponent,
)
from silvasonic.core.schemas.status import (
    LEGACY_DETAILS_REMOVE_IN as LEGACY_DETAILS_REMOVE_IN,
)

#: ``message`` of an expected component without a heartbeat.
NO_HEARTBEAT = "no_heartbeat"

#: ``message`` of an analyzer that needs the station's location and lacks it.
NO_LOCATION = "no_location"

#: Analyzers that narrow their species by the station's location.
LOCATION_ANALYZERS = frozenset({"birdnet"})

#: Legacy health details (<= v0.9.6, removable in :data:`LEGACY_DETAILS_REMOVE_IN`)
#: that mean a sub-system waits for work.
_LEGACY_IDLE_DETAILS = frozenset({"idle", "polling", LEGACY_DETAIL_OUTSIDE_WINDOW})

#: Legacy health details (<= v0.9.6, removable in :data:`LEGACY_DETAILS_REMOVE_IN`)
#: that mean a sub-system is switched off.
_LEGACY_STOPPED_DETAILS = frozenset({LEGACY_DETAIL_DISABLED})

#: Typed ``ComponentHealthState`` mapped to the Station API's ``ComponentState``.
_TYPED_STATES: Mapping[ComponentHealthState, v1.ComponentState] = {
    ComponentHealthState.RUNNING: "running",
    ComponentHealthState.IDLE: "idle",
    ComponentHealthState.STARTING: "starting",
    ComponentHealthState.STOPPED: "stopped",
    ComponentHealthState.FAILED: "failed",
}

#: The Processor's sub-systems: health component -> (component id, kind).
PROCESSOR_PARTS: Mapping[HealthComponent, tuple[str, str]] = {
    HealthComponent.INDEXER: ("indexing", "indexing"),
    HealthComponent.JANITOR: ("retention", "retention"),
}

#: An activity state as a component state.
_ACTIVITY_TO_COMPONENT: Mapping[str, v1.ComponentState] = {
    "recording": "running",
    "starting": "starting",
    "stopped": "stopped",
    "failed": "failed",
    "unknown": "unknown",
}


@dataclass(frozen=True)
class MicrophoneRow:
    """A microphone with the start of its newest segment."""

    microphone: Microphone
    last_segment_at: datetime | None


def part_state(component: ComponentHealth | Mapping[str, Any]) -> v1.ComponentState:
    """The state of one health component of a heartbeat.

    Reads the typed ``state`` enumeration first (service-status >= 1.1.0).
    Falls back to legacy ``details`` text for status files written by releases
    <= v0.9.6 (removable in :data:`LEGACY_DETAILS_REMOVE_IN`).
    """
    if isinstance(component, ComponentHealth):
        if not component.healthy:
            return "failed"
        if component.state is not None:
            return _TYPED_STATES[component.state]
        details = component.details
    else:
        if component.get("healthy") is False:
            return "failed"
        raw_state = component.get("state")
        if isinstance(raw_state, ComponentHealthState):
            return _TYPED_STATES[raw_state]
        if isinstance(raw_state, str):
            try:
                return _TYPED_STATES[ComponentHealthState(raw_state)]
            except ValueError:
                pass
        details = str(component.get("details") or "")

    # Legacy fallback for status files without ``state`` (<= v0.9.6);
    # removable in LEGACY_DETAILS_REMOVE_IN.
    if details in _LEGACY_IDLE_DETAILS:
        return "idle"
    if details in _LEGACY_STOPPED_DETAILS:
        return "stopped"
    return "running"


def _message(component: ComponentHealth | Mapping[str, Any]) -> str | None:
    if isinstance(component, ComponentHealth):
        return component.details or None
    details = component.get("details")
    return str(details) if details else None


def missing(
    component_id: str,
    kind: str,
    heartbeats: Heartbeats,
    now: datetime,
    *,
    expected: bool = True,
) -> v1.ComponentStatus:
    """A component that sends no heartbeat."""
    if not heartbeats.available:
        state: v1.ComponentState = "unknown"
        message = None
    elif expected:
        state, message = "failed", NO_HEARTBEAT
    else:
        state, message = "stopped", None
    return v1.ComponentStatus(
        id=component_id, kind=kind, state=state, message=message, updated_at=now
    )


def service_component(
    component_id: str,
    kind: str,
    beat: HeartbeatPayload,
    main: HealthComponent | None = None,
) -> v1.ComponentStatus:
    """A whole service as one component; ``main`` names its health component, if any."""
    part = components_of(beat).get(main) if main else None
    if not healthy(beat):
        state: v1.ComponentState = "failed"
        message = first_problem(beat)
    elif part is not None:
        state, message = part_state(part), _message(part)
    else:
        state, message = "running", None
    return v1.ComponentStatus(
        id=component_id, kind=kind, state=state, message=message, updated_at=reported_at(beat)
    )


def capture_components(
    rows: Sequence[MicrophoneRow],
    heartbeats: Heartbeats,
    now: datetime,
    *,
    missing_count: int = 0,
) -> list[v1.ComponentStatus]:
    """One ``capture`` component per expected, disconnected-enrolled, reporting, or missing mic."""
    result: list[v1.ComponentStatus] = []
    known: set[str] = set()
    for row in rows:
        microphone = row.microphone
        known.add(microphone.hardware_id)
        beat = recorder_beat(heartbeats, microphone)
        activity = activity_of(microphone, row.last_segment_at, heartbeats)
        judgement = judge_microphone(
            enabled=microphone.enabled,
            enrollment_state=microphone.enrollment_state,
            connection_state=microphone.connection_state,
            recording_state=activity.state,
        )
        if not judgement.expected and judgement.state == "ok" and beat is None:
            continue
        result.append(
            v1.ComponentStatus(
                id=f"capture:{microphone.id}",
                kind="capture",
                state=_ACTIVITY_TO_COMPONENT[activity.state],
                message=activity.failure_reason or judgement.reason,
                microphone_id=microphone.id,
                updated_at=reported_at(beat) if beat is not None else now,
            )
        )
    # A Recorder for a device the database does not know (yet).
    for beat in heartbeats.of_service(RECORDER_SERVICE):
        if beat.instance_id not in known:
            if beat.recorder is not None and beat.recorder.state == "stopped":
                result.append(
                    v1.ComponentStatus(
                        id=f"capture:{beat.instance_id}",
                        kind="capture",
                        state="stopped",
                        message=beat.recorder.reason,
                        updated_at=reported_at(beat),
                    )
                )
            else:
                result.append(service_component(f"capture:{beat.instance_id}", "capture", beat))
    if missing_count > 0:
        result.append(
            v1.ComponentStatus(
                id="capture:missing",
                kind="capture",
                state="stopped",
                message=MICROPHONE_MISSING,
                updated_at=now,
            )
        )
    return result


def processor_components(
    heartbeats: Heartbeats, sync_state: v1.SyncState, now: datetime
) -> list[v1.ComponentStatus]:
    """``indexing``, ``retention`` and ``sync`` from the Processor's heartbeat."""
    beats = heartbeats.of_service("processor")
    beat = beats[0] if beats else None
    result: list[v1.ComponentStatus] = []
    parts = components_of(beat) if beat is not None else {}
    for name, (component_id, kind) in PROCESSOR_PARTS.items():
        part = parts.get(name)
        if beat is None or part is None:
            result.append(missing(component_id, kind, heartbeats, now))
            continue
        result.append(
            v1.ComponentStatus(
                id=component_id,
                kind=kind,
                state=part_state(part),
                message=_message(part),
                updated_at=reported_at(beat),
            )
        )

    worker = parts.get(HealthComponent.UPLOAD_WORKER)
    if sync_state == "disabled":
        result.append(v1.ComponentStatus(id="sync", kind="sync", state="stopped", updated_at=now))
    elif beat is not None and worker is not None:
        result.append(
            v1.ComponentStatus(
                id="sync",
                kind="sync",
                state=part_state(worker),
                message=_message(worker),
                updated_at=reported_at(beat),
            )
        )
    elif beat is not None:
        result.append(v1.ComponentStatus(id="sync", kind="sync", state="starting", updated_at=now))
    else:
        result.append(missing("sync", "sync", heartbeats, now))
    return result


def analyzer_components(
    analyzers: Iterable[str],
    enabled: Iterable[str],
    heartbeats: Heartbeats,
    now: datetime,
    *,
    location_known: bool = True,
) -> list[v1.ComponentStatus]:
    """One ``analysis`` component per analyzer module the station has."""
    switched_on = set(enabled)
    result: list[v1.ComponentStatus] = []
    for analyzer in sorted(analyzers):
        beats = heartbeats.of_service(analyzer)
        if beats:
            try:
                main_component: HealthComponent | None = HealthComponent(analyzer)
            except ValueError:
                main_component = None
            component = service_component(analyzer, "analysis", beats[0], main=main_component)
        else:
            expected = analyzer in switched_on
            component = missing(analyzer, "analysis", heartbeats, now, expected=expected)
        if (
            not location_known
            and analyzer in LOCATION_ANALYZERS
            and analyzer in switched_on
            and component.state != "failed"
        ):
            component = component.model_copy(update={"message": NO_LOCATION})
        result.append(component)
    return result


def controller_component(heartbeats: Heartbeats, now: datetime) -> v1.ComponentStatus:
    """The Controller, which starts and supervises the Recorders."""
    beats = heartbeats.of_service("controller")
    if not beats:
        return missing("controller", "orchestration", heartbeats, now)
    return service_component(
        "controller",
        "orchestration",
        beats[0],
        main=HealthComponent.CONTROLLER,
    )


def overall_state(
    *,
    heartbeats_available: bool,
    recording_count: int,
    expected_count: int,
    components: Sequence[v1.ComponentStatus],
    retention_level: v1.RetentionLevel,
    clock_synced: bool | None,
    microphone_judgements: Sequence[MicrophoneJudgement] = (),
    missing_judgement: MissingMicrophonesJudgement | None = None,
) -> v1.StationState:
    """``ok``, ``degraded`` or ``error`` (see the module docstring)."""
    if heartbeats_available:
        if any(judgement.state == "error" for judgement in microphone_judgements):
            return "error"
        if not microphone_judgements and expected_count > 0 and recording_count == 0:
            return "error"
    if (
        not heartbeats_available
        or expected_count == 0
        or recording_count < expected_count
        or any(judgement.state == "degraded" for judgement in microphone_judgements)
        or (missing_judgement is not None and missing_judgement.state == "degraded")
        or any(component.state == "failed" for component in components)
        or retention_level in ("critical", "emergency")
        or clock_synced is False
    ):
        return "degraded"
    return "ok"
