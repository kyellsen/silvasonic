"""Table tests for the shared microphone judgement rule (F3).

Exhaustively covers every combination of:
``enabled`` (2) x ``enrollment_state`` (3) x ``connection_state`` (2) x ``recording_state`` (5)
= 60 cases.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Literal, get_args

import pytest
from silvasonic.core.schemas.api import ActivityState, ConnectionState, EnrollmentState
from silvasonic.core.schemas.microphone_judgement import (
    MICROPHONE_MISSING,
    MICROPHONE_NOT_CONNECTED,
    MicrophoneJudgement,
    MissingMicrophonesJudgement,
    judge_microphone,
    judge_missing_microphones,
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


@dataclass(frozen=True)
class _Mic:
    enabled: bool = True
    enrollment_state: EnrollmentState = "enrolled"
    connection_state: ConnectionState = "connected"


MISSING_TABLE: list[
    tuple[
        str,
        tuple[_Mic, ...],
        int | None,
        int,
        int,
        int,
        Literal["ok", "degraded"],
        str | None,
    ]
] = [
    # --- New station without any known microphone ---
    ("new-station-unknown-expected", (), None, 1, 0, 1, "degraded", MICROPHONE_MISSING),
    ("new-station-expected-1", (), 1, 1, 0, 1, "degraded", MICROPHONE_MISSING),
    ("new-station-expected-2", (), 2, 2, 0, 2, "degraded", MICROPHONE_MISSING),
    ("new-station-expected-0", (), 0, 0, 0, 0, "ok", None),
    # --- One of two ---
    (
        "one-of-two-connected",
        (_Mic(True, "enrolled", "connected"),),
        2,
        2,
        1,
        1,
        "degraded",
        MICROPHONE_MISSING,
    ),
    (
        "two-of-two-connected",
        (_Mic(True, "enrolled", "connected"), _Mic(True, "enrolled", "connected")),
        2,
        2,
        2,
        0,
        "ok",
        None,
    ),
    # --- Known but unplugged (carries microphone_not_connected; never reported twice) ---
    (
        "known-unplugged-expected-1",
        (_Mic(True, "enrolled", "disconnected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "known-unplugged-unknown-expected",
        (_Mic(True, "enrolled", "disconnected"),),
        None,
        0,
        1,
        0,
        "ok",
        None,
    ),
    (
        "known-unplugged-one-of-two",
        (_Mic(True, "enrolled", "disconnected"),),
        2,
        2,
        1,
        1,
        "degraded",
        MICROPHONE_MISSING,
    ),
    # --- Connected but pending (or ignored) ---
    (
        "connected-pending-expected-1",
        (_Mic(True, "pending", "connected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "connected-pending-unknown-expected",
        (_Mic(True, "pending", "connected"),),
        None,
        0,
        1,
        0,
        "ok",
        None,
    ),
    (
        "connected-ignored-expected-1",
        (_Mic(True, "ignored", "connected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    # --- Replaced by another device ---
    (
        "replaced-old-ignored-disconnected-new-connected",
        (_Mic(True, "ignored", "disconnected"), _Mic(True, "enrolled", "connected")),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "replaced-old-pending-disconnected-new-pending-connected",
        (_Mic(True, "pending", "disconnected"), _Mic(True, "pending", "connected")),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "only-ignored-disconnected-expected-1",
        (_Mic(True, "ignored", "disconnected"),),
        1,
        1,
        0,
        1,
        "degraded",
        MICROPHONE_MISSING,
    ),
    (
        "only-ignored-disconnected-unknown-expected",
        (_Mic(True, "ignored", "disconnected"),),
        None,
        0,
        0,
        0,
        "ok",
        None,
    ),
    # --- Switched off on purpose (none of these is missing) ---
    (
        "switched-off-and-plugged-in",
        (_Mic(False, "enrolled", "connected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "switched-off-and-unplugged",
        (_Mic(False, "enrolled", "disconnected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "switched-off-pending-unplugged",
        (_Mic(False, "pending", "disconnected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "switched-off-ignored-unplugged",
        (_Mic(False, "ignored", "disconnected"),),
        1,
        1,
        1,
        0,
        "ok",
        None,
    ),
    (
        "old-switched-off-and-new-connected",
        (_Mic(False, "enrolled", "disconnected"), _Mic(True, "enrolled", "connected")),
        1,
        1,
        2,
        0,
        "ok",
        None,
    ),
    # --- Expectation of 0 never yields a missing microphone ---
    (
        "expected-0-with-ignored-disconnected",
        (_Mic(True, "ignored", "disconnected"),),
        0,
        0,
        0,
        0,
        "ok",
        None,
    ),
]


@pytest.mark.unit
class TestMissingMicrophonesJudgement:
    """Table tests for the shared missing-microphone judgement rule (mic2 R1)."""

    @pytest.mark.parametrize(
        ("case", "mics", "expected", "target", "accounted", "missing", "state", "reason"),
        MISSING_TABLE,
        ids=[row[0] for row in MISSING_TABLE],
    )
    def test_table(
        self,
        case: str,
        mics: tuple[_Mic, ...],
        expected: int | None,
        target: int,
        accounted: int,
        missing: int,
        state: Literal["ok", "degraded"],
        reason: str | None,
    ) -> None:
        del case
        result = judge_missing_microphones(mics, expected=expected)
        assert result == MissingMicrophonesJudgement(
            target=target,
            accounted=accounted,
            missing_count=missing,
            state=state,
            reason=reason,
        )

    def test_reported_missing_count_for_fleet_server(self) -> None:
        assert judge_missing_microphones(reported_missing=0) == MissingMicrophonesJudgement(
            target=None, accounted=0, missing_count=0, state="ok", reason=None
        )
        assert judge_missing_microphones(reported_missing=2) == MissingMicrophonesJudgement(
            target=None,
            accounted=0,
            missing_count=2,
            state="degraded",
            reason=MICROPHONE_MISSING,
        )
        assert judge_missing_microphones(reported_missing=-3) == MissingMicrophonesJudgement(
            target=None, accounted=0, missing_count=0, state="ok", reason=None
        )
        with pytest.raises(ValueError, match="either"):
            judge_missing_microphones(expected=1, reported_missing=1)
