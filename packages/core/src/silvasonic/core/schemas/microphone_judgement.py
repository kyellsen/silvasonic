"""Shared microphone status judgement for the Station API and the fleet server (ADR-0047 §2.6).

Both the station (``GET /station/status``) and the fleet server
(``FleetStationState``) evaluate microphones with the same pure functions so
they never disagree on whether a microphone is expected to record, degrades the
station, or puts it into ``error``:

Per-microphone rule (:func:`judge_microphone`):

*   Not enabled or not enrolled (``pending`` / ``ignored``): not expected,
    ``ok``, no reason.
*   Enabled, enrolled, **disconnected**: not expected (raises no critical
    ``recording.stalled`` alert), ``degraded`` with reason
    :data:`MICROPHONE_NOT_CONNECTED`.
*   Enabled, enrolled, **connected**: expected to record. ``stopped`` or
    ``failed`` is ``error``; ``recording``, ``starting`` and ``unknown`` are
    ``ok`` at the microphone level.

Missing-microphone rule (:func:`judge_missing_microphones`):

*   ``missing = max(0, target - accounted)``.
*   ``accounted`` counts every known microphone that is connected (whatever its
    enrolment), enabled and enrolled while disconnected (already reported as
    :data:`MICROPHONE_NOT_CONNECTED`), or intentionally switched off
    (``enabled=False``, connected or not).
*   ``target`` is the known hardware expectation (never below 0); when unknown,
    ``1`` if the station knows no microphone at all and ``0`` otherwise.
*   When ``missing > 0``, the station is ``degraded`` with reason
    :data:`MICROPHONE_MISSING` (never ``error``).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Protocol

#: Stable code naming an enabled, enrolled microphone that is not connected.
MICROPHONE_NOT_CONNECTED = "microphone_not_connected"

#: Stable code naming a station that has fewer microphones than expected.
MICROPHONE_MISSING = "microphone_missing"

#: Recording states of a connected, expected microphone that mean it does not record.
_NOT_RECORDING = frozenset({"stopped", "failed"})

type MicrophoneState = Literal["ok", "degraded", "error"]


class MicrophoneLike(Protocol):
    """Minimum attributes of a known microphone needed to count missing ones."""

    @property
    def enabled(self) -> bool:
        """Whether capture is enabled for this microphone."""
        ...

    @property
    def enrollment_state(self) -> str:
        """Enrolment state (``pending``, ``enrolled`` or ``ignored``)."""
        ...

    @property
    def connection_state(self) -> str:
        """Connection state (``connected`` or ``disconnected``)."""
        ...


@dataclass(frozen=True)
class MicrophoneJudgement:
    """Judgement of one microphone's contribution to station status."""

    #: Whether the microphone is counted in ``recording.expected_count`` and
    #: checked for ``recording.stalled``.
    expected: bool
    #: ``ok``, ``degraded`` or ``error``.
    state: MicrophoneState
    #: Stable machine-readable reason when ``state`` is degraded (e.g.
    #: :data:`MICROPHONE_NOT_CONNECTED`), ``None`` otherwise.
    reason: str | None = None


@dataclass(frozen=True)
class MissingMicrophonesJudgement:
    """Judgement of whether expected microphones are missing from a station."""

    #: Target number of microphones evaluated against ``accounted``, or ``None``
    #: when judged from a station-reported ``missing_count``.
    target: int | None
    #: Known microphones counted toward ``target``.
    accounted: int
    #: Missing microphones (``max(0, target - accounted)``).
    missing_count: int
    #: ``degraded`` when ``missing_count > 0``, ``ok`` otherwise.
    state: Literal["ok", "degraded"]
    #: :data:`MICROPHONE_MISSING` when ``state`` is ``degraded``, ``None`` otherwise.
    reason: str | None = None


def judge_microphone(
    *,
    enabled: bool,
    enrollment_state: str,
    connection_state: str,
    recording_state: str,
) -> MicrophoneJudgement:
    """Judge one microphone from its configuration, connection and recording state."""
    if not enabled or enrollment_state != "enrolled":
        return MicrophoneJudgement(expected=False, state="ok", reason=None)
    if connection_state != "connected":
        return MicrophoneJudgement(
            expected=False,
            state="degraded",
            reason=MICROPHONE_NOT_CONNECTED,
        )
    if recording_state in _NOT_RECORDING:
        return MicrophoneJudgement(expected=True, state="error", reason=None)
    return MicrophoneJudgement(expected=True, state="ok", reason=None)


def judge_missing_microphones(
    microphones: Iterable[MicrophoneLike] = (),
    *,
    expected: int | None = None,
    reported_missing: int | None = None,
) -> MissingMicrophonesJudgement:
    """Judge whether expected microphones are missing from a station.

    The Station API calls this with the station's known ``microphones`` and
    the hardware expectation ``expected`` (``None`` when unknown).  The fleet
    server calls it with ``reported_missing`` from the station's report so both
    sides share the exact state and reason code.
    """
    if reported_missing is not None:
        if expected is not None:
            msg = "Pass either expected or reported_missing, not both."
            raise ValueError(msg)
        missing = max(0, reported_missing)
        return MissingMicrophonesJudgement(
            target=None,
            accounted=0,
            missing_count=missing,
            state="degraded" if missing > 0 else "ok",
            reason=MICROPHONE_MISSING if missing > 0 else None,
        )

    known = list(microphones)
    accounted = sum(
        mic.connection_state == "connected" or not mic.enabled or mic.enrollment_state == "enrolled"
        for mic in known
    )
    target = max(0, expected) if expected is not None else (1 if not known else 0)
    missing = max(0, target - accounted)
    return MissingMicrophonesJudgement(
        target=target,
        accounted=accounted,
        missing_count=missing,
        state="degraded" if missing > 0 else "ok",
        reason=MICROPHONE_MISSING if missing > 0 else None,
    )
