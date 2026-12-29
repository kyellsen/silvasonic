"""Unit tests for what becomes of a recording that is not analysed."""

from __future__ import annotations

import pytest
from silvasonic.analysis.errors import AudioUnreadableError, UnsupportedSampleRateError
from silvasonic.analysis.policy import Fault, classify, give_up, state_for
from silvasonic.core.database.pull import MAX_ATTEMPTS
from silvasonic.core.schemas.analysis import (
    REASON_ATTEMPTS_EXHAUSTED,
    REASON_ERROR,
    REASON_FILE_MISSING,
    REASON_SAMPLE_RATE_UNSUPPORTED,
)


class _At48KHzError(UnsupportedSampleRateError):
    """An analyzer's own subclass, as each worker names the rate it needs."""


@pytest.mark.unit
class TestGiveUp:
    """The attempt after the last one gives the recording up."""

    def test_the_last_attempt_still_analyses(self) -> None:
        assert not give_up(MAX_ATTEMPTS)

    def test_the_attempt_after_it_gives_up(self) -> None:
        assert give_up(MAX_ATTEMPTS + 1)

    def test_the_first_attempt_analyses(self) -> None:
        assert not give_up(1)


@pytest.mark.unit
class TestClassify:
    """What an error of the analysis says about the recording."""

    def test_another_sample_rate(self) -> None:
        assert (
            classify(_At48KHzError("48000 Hz"), file_exists=True) is Fault.SAMPLE_RATE_UNSUPPORTED
        )

    def test_another_sample_rate_wins_over_a_vanished_file(self) -> None:
        """The rate was read from the file, so the error says more than its absence now."""
        assert (
            classify(_At48KHzError("48000 Hz"), file_exists=False) is Fault.SAMPLE_RATE_UNSUPPORTED
        )

    def test_an_unreadable_file(self) -> None:
        assert classify(AudioUnreadableError("0 bytes"), file_exists=True) is Fault.FILE_UNREADABLE

    @pytest.mark.parametrize("error", [AudioUnreadableError("0 bytes"), RuntimeError("boom")])
    def test_a_file_gone_after_the_error_vanished(self, error: Exception) -> None:
        """Deleted while it was read (the Janitor's Panic level) is no analysis error."""
        assert classify(error, file_exists=False) is Fault.FILE_VANISHED

    def test_any_other_error(self) -> None:
        assert classify(RuntimeError("boom"), file_exists=True) is Fault.ANALYSIS_ERROR


@pytest.mark.unit
class TestStateFor:
    """The entry each fault ends a recording with; these are the states written before R2."""

    @pytest.mark.parametrize(
        ("fault", "state", "reason"),
        [
            (Fault.ATTEMPTS_EXHAUSTED, "failed", REASON_ATTEMPTS_EXHAUSTED),
            (Fault.FILE_MISSING, "failed", REASON_FILE_MISSING),
            (Fault.FILE_VANISHED, "failed", REASON_FILE_MISSING),
            (Fault.FILE_UNREADABLE, "failed", REASON_ERROR),
            (Fault.SAMPLE_RATE_UNSUPPORTED, "skipped", REASON_SAMPLE_RATE_UNSUPPORTED),
            (Fault.ANALYSIS_ERROR, "failed", REASON_ERROR),
        ],
    )
    def test_entry(self, fault: Fault, state: str, reason: str) -> None:
        entry = state_for(fault)
        assert (entry.state, entry.reason, entry.model) == (state, reason, None)

    def test_every_fault_has_an_entry(self) -> None:
        for fault in Fault:
            assert state_for(fault).state in ("failed", "skipped")

    def test_giving_up_names_the_model(self) -> None:
        """Another model may try the recording again (``pull.release_exhausted``)."""
        assert (
            state_for(Fault.ATTEMPTS_EXHAUSTED, model="birdnet-plus-3.0-12k").model
            == "birdnet-plus-3.0-12k"
        )

    @pytest.mark.parametrize("fault", [f for f in Fault if f is not Fault.ATTEMPTS_EXHAUSTED])
    def test_only_giving_up_names_the_model(self, fault: Fault) -> None:
        assert state_for(fault, model="birdnet-plus-3.0-12k").model is None
