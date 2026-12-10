"""Errors an analyzer raises to say why a recording was not analysed.

The loop (:mod:`silvasonic.analysis.worker`) does not store them as they are:
:func:`silvasonic.analysis.policy.classify` names the fault, and
:func:`silvasonic.analysis.policy.state_for` decides the entry it gets.
"""

from __future__ import annotations


class UnsupportedSampleRateError(ValueError):
    """The audio is not at a sample rate the analyzer's model can analyse.

    An analyzer subclasses it to say which rate it needs.
    """


class AudioUnreadableError(Exception):
    """The file is there but holds no audio the analyzer can read.

    A file of 0 bytes, one without a header, one that is not audio at all:
    what a power cut leaves of a segment that was being written.
    """
