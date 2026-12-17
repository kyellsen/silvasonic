"""Shared microphone status judgement for the Station API and the fleet server (ADR-0047 §2.6).

Both the station (``GET /station/status``) and the fleet server
(``FleetStationState``) evaluate each microphone with the same pure function so
they never disagree on whether a microphone is expected to record, degrades the
station, or puts it into ``error``:

*   Not enabled or not enrolled (``pending`` / ``ignored``): not expected,
    ``ok``, no reason.
*   Enabled, enrolled, **disconnected**: not expected (raises no critical
    ``recording.stalled`` alert), ``degraded`` with reason
    :data:`MICROPHONE_NOT_CONNECTED`.
*   Enabled, enrolled, **connected**: expected to record. ``stopped`` or
    ``failed`` is ``error``; ``recording``, ``starting`` and ``unknown`` are
    ``ok`` at the microphone level.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: Stable code naming an enabled, enrolled microphone that is not connected.
MICROPHONE_NOT_CONNECTED = "microphone_not_connected"

#: Recording states of a connected, expected microphone that mean it does not record.
_NOT_RECORDING = frozenset({"stopped", "failed"})

type MicrophoneState = Literal["ok", "degraded", "error"]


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
