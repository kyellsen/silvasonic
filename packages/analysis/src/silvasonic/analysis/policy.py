"""What becomes of a claimed recording that is not analysed, decided in one place.

A worker that claims a recording ends the claim one of three ways: it stores
a result, it gives the claim back (an orderly stop, ``pull.release``), or the
recording ends without a result. This module decides the third case for
every analyzer:

- **Giving up** (:func:`give_up`): a recording on which workers died or
  stopped :data:`~silvasonic.core.database.pull.MAX_ATTEMPTS` times is not
  claimed once more.
- **The fault** (:func:`classify`): what an error raised while the recording
  was analysed says about the recording.
- **Its entry** (:func:`state_for`): the ``analysis_state`` entry a fault
  ends the recording with.

A rule about a missing or unreadable file, or about when to give up,
changes here and nowhere else; the loop (:mod:`silvasonic.analysis.worker`)
only asks.
"""

from __future__ import annotations

from enum import StrEnum

from silvasonic.analysis.errors import AudioUnreadableError, UnsupportedSampleRateError
from silvasonic.core.database.pull import MAX_ATTEMPTS
from silvasonic.core.schemas.analysis import (
    REASON_ATTEMPTS_EXHAUSTED,
    REASON_ERROR,
    REASON_FILE_MISSING,
    REASON_SAMPLE_RATE_UNSUPPORTED,
    AnalysisState,
)


class Fault(StrEnum):
    """Why a claimed recording ends without a result."""

    #: Workers died or stopped on it ``MAX_ATTEMPTS`` times.
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"
    #: No file at the path its row names, before it was read.
    FILE_MISSING = "file_missing"
    #: The file was there and is gone after the analysis failed: deleted while
    #: it was read (the Janitor's Panic level).
    FILE_VANISHED = "file_vanished"
    #: The file is there but holds no readable audio (``AudioUnreadableError``).
    FILE_UNREADABLE = "file_unreadable"
    #: The audio is at a rate the model cannot analyse.
    SAMPLE_RATE_UNSUPPORTED = "sample_rate_unsupported"
    #: Any other error of the analysis; its text is in the log.
    ANALYSIS_ERROR = "analysis_error"


def give_up(attempt: int) -> bool:
    """Return whether a claim's *attempt* is past the last one to analyse.

    The attempt after ``MAX_ATTEMPTS`` gives the recording up instead of
    analysing it once more; the last attempt itself still analyses.
    """
    return attempt > MAX_ATTEMPTS


def classify(error: Exception, *, file_exists: bool) -> Fault:
    """Return the fault an error raised while analysing a recording names.

    Args:
        error: What the analysis raised. Errors of the database or of a lost
            claim are the loop's and never reach this function.
        file_exists: Whether the recording's file is still there after the
            error.
    """
    if isinstance(error, UnsupportedSampleRateError):
        return Fault.SAMPLE_RATE_UNSUPPORTED
    if not file_exists:
        return Fault.FILE_VANISHED
    if isinstance(error, AudioUnreadableError):
        return Fault.FILE_UNREADABLE
    return Fault.ANALYSIS_ERROR


def state_for(fault: Fault, *, model: str | None = None) -> AnalysisState:
    """Return the ``analysis_state`` entry a recording ends with on *fault*.

    An unreadable file ends as an analysis error, as before the faults were
    named: final, with ``REASON_ERROR``. A file that vanished while it was
    read counts as missing.

    Args:
        fault: Why the recording ends without a result.
        model: The model that gives up, stored on ``ATTEMPTS_EXHAUSTED`` so
            that another model may try again (``pull.release_exhausted``).
    """
    match fault:
        case Fault.ATTEMPTS_EXHAUSTED:
            return AnalysisState.failed(REASON_ATTEMPTS_EXHAUSTED, model=model)
        case Fault.FILE_MISSING | Fault.FILE_VANISHED:
            return AnalysisState.failed(REASON_FILE_MISSING)
        case Fault.SAMPLE_RATE_UNSUPPORTED:
            return AnalysisState.skipped(REASON_SAMPLE_RATE_UNSUPPORTED)
        case Fault.FILE_UNREADABLE | Fault.ANALYSIS_ERROR:
            return AnalysisState.failed(REASON_ERROR)
