"""Table tests for the shared microphone judgement rule (F3).

Exhaustively covers every combination of:
``enabled`` (2) x ``enrollment_state`` (3) x ``connection_state`` (2) x ``recording_state`` (5)
= 60 cases.
"""

from __future__ import annotations

import itertools
from typing import Literal, get_args

import pytest
from silvasonic.core.schemas.api import ActivityState, ConnectionState, EnrollmentState
from silvasonic.core.schemas.microphone_judgement import (
    MICROPHONE_NOT_CONNECTED,
    MicrophoneJudgement,
    judge_microphone,
)

# Exhaustive 60-row truth table:
# (enabled, enrollment_state, connection_state, recording_state, expected, state, reason)
TRUTH_TABLE: list[
    tuple[
        bool,
        EnrollmentState,
        ConnectionState,
        ActivityState,
        bool,
        Literal["ok", "degraded", "error"],
        str | None,
    ]
] = [
    # --- enabled=False: never expected, never degrades or errors (30 cases) ---
    (False, "pending", "connected", "recording", False, "ok", None),
    (False, "pending", "connected", "starting", False, "ok", None),
    (False, "pending", "connected", "stopped", False, "ok", None),
    (False, "pending", "connected", "failed", False, "ok", None),
    (False, "pending", "connected", "unknown", False, "ok", None),
    (False, "pending", "disconnected", "recording", False, "ok", None),
    (False, "pending", "disconnected", "starting", False, "ok", None),
    (False, "pending", "disconnected", "stopped", False, "ok", None),
    (False, "pending", "disconnected", "failed", False, "ok", None),
    (False, "pending", "disconnected", "unknown", False, "ok", None),
    (False, "enrolled", "connected", "recording", False, "ok", None),
    (False, "enrolled", "connected", "starting", False, "ok", None),
    (False, "enrolled", "connected", "stopped", False, "ok", None),
    (False, "enrolled", "connected", "failed", False, "ok", None),
    (False, "enrolled", "connected", "unknown", False, "ok", None),
    (False, "enrolled", "disconnected", "recording", False, "ok", None),
    (False, "enrolled", "disconnected", "starting", False, "ok", None),
    (False, "enrolled", "disconnected", "stopped", False, "ok", None),
    (False, "enrolled", "disconnected", "failed", False, "ok", None),
    (False, "enrolled", "disconnected", "unknown", False, "ok", None),
    (False, "ignored", "connected", "recording", False, "ok", None),
    (False, "ignored", "connected", "starting", False, "ok", None),
    (False, "ignored", "connected", "stopped", False, "ok", None),
    (False, "ignored", "connected", "failed", False, "ok", None),
    (False, "ignored", "connected", "unknown", False, "ok", None),
    (False, "ignored", "disconnected", "recording", False, "ok", None),
    (False, "ignored", "disconnected", "starting", False, "ok", None),
    (False, "ignored", "disconnected", "stopped", False, "ok", None),
    (False, "ignored", "disconnected", "failed", False, "ok", None),
    (False, "ignored", "disconnected", "unknown", False, "ok", None),
    # --- enabled=True, enrollment_state="pending": never expected (10 cases) ---
    (True, "pending", "connected", "recording", False, "ok", None),
    (True, "pending", "connected", "starting", False, "ok", None),
    (True, "pending", "connected", "stopped", False, "ok", None),
    (True, "pending", "connected", "failed", False, "ok", None),
    (True, "pending", "connected", "unknown", False, "ok", None),
    (True, "pending", "disconnected", "recording", False, "ok", None),
    (True, "pending", "disconnected", "starting", False, "ok", None),
    (True, "pending", "disconnected", "stopped", False, "ok", None),
    (True, "pending", "disconnected", "failed", False, "ok", None),
    (True, "pending", "disconnected", "unknown", False, "ok", None),
    # --- enabled=True, enrollment_state="ignored": never expected (10 cases) ---
    (True, "ignored", "connected", "recording", False, "ok", None),
    (True, "ignored", "connected", "starting", False, "ok", None),
    (True, "ignored", "connected", "stopped", False, "ok", None),
    (True, "ignored", "connected", "failed", False, "ok", None),
    (True, "ignored", "connected", "unknown", False, "ok", None),
    (True, "ignored", "disconnected", "recording", False, "ok", None),
    (True, "ignored", "disconnected", "starting", False, "ok", None),
    (True, "ignored", "disconnected", "stopped", False, "ok", None),
    (True, "ignored", "disconnected", "failed", False, "ok", None),
    (True, "ignored", "disconnected", "unknown", False, "ok", None),
    # --- enabled=True, enrollment_state="enrolled", disconnected: degraded (5 cases) ---
    (True, "enrolled", "disconnected", "recording", False, "degraded", MICROPHONE_NOT_CONNECTED),
    (True, "enrolled", "disconnected", "starting", False, "degraded", MICROPHONE_NOT_CONNECTED),
    (True, "enrolled", "disconnected", "stopped", False, "degraded", MICROPHONE_NOT_CONNECTED),
    (True, "enrolled", "disconnected", "failed", False, "degraded", MICROPHONE_NOT_CONNECTED),
    (True, "enrolled", "disconnected", "unknown", False, "degraded", MICROPHONE_NOT_CONNECTED),
    # --- enabled=True, enrollment_state="enrolled", connected: expected (5 cases) ---
    (True, "enrolled", "connected", "recording", True, "ok", None),
    (True, "enrolled", "connected", "starting", True, "ok", None),
    (True, "enrolled", "connected", "stopped", True, "error", None),
    (True, "enrolled", "connected", "failed", True, "error", None),
    (True, "enrolled", "connected", "unknown", True, "ok", None),
]


@pytest.mark.unit
class TestMicrophoneJudgementTable:
    def test_table_covers_every_combination(self) -> None:
        all_combos = set(
            itertools.product(
                (False, True),
                get_args(EnrollmentState),
                get_args(ConnectionState),
                get_args(ActivityState),
            )
        )
        listed = {(e, enr, conn, rec) for e, enr, conn, rec, *_ in TRUTH_TABLE}
        assert len(TRUTH_TABLE) == len(all_combos) == 60
        assert listed == all_combos

    @pytest.mark.parametrize(
        (
            "enabled",
            "enrollment_state",
            "connection_state",
            "recording_state",
            "expected",
            "state",
            "reason",
        ),
        TRUTH_TABLE,
        ids=lambda v: str(v),
    )
    def test_combination(
        self,
        enabled: bool,
        enrollment_state: EnrollmentState,
        connection_state: ConnectionState,
        recording_state: ActivityState,
        expected: bool,
        state: Literal["ok", "degraded", "error"],
        reason: str | None,
    ) -> None:
        result = judge_microphone(
            enabled=enabled,
            enrollment_state=enrollment_state,
            connection_state=connection_state,
            recording_state=recording_state,
        )
        assert result == MicrophoneJudgement(expected=expected, state=state, reason=reason)
