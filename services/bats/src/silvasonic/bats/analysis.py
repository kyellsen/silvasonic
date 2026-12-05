"""Analyse one recording: spectrogram, activity trigger, model, passes.

Plain functions without database or event loop, so the worker runs them in a
thread and the tests run them directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from silvasonic.bats.model import Classifier
from silvasonic.bats.passes import BatPass, merge_windows
from silvasonic.bats.spectrogram import (
    SAMPLE_RATE,
    FloatArray,
    mel_power,
    segment,
    window_starts,
)
from silvasonic.bats.trigger import active_frames, active_windows

#: Windows whose segments are built and sent to the model at once.
CHUNK_WINDOWS = 32


class UnsupportedSampleRateError(ValueError):
    """The recording is not at the model's 384 kHz.

    The model's band reaches 150 kHz, which a rate below 300 kHz cannot hold;
    the worker does not resample, so any other rate is not analysed either.
    """


@dataclass(frozen=True)
class RecordingAnalysis:
    """What the analysis of one recording found."""

    passes: list[BatPass]
    duration_s: float
    #: Length of the spectrogram in frames.
    n_frames: int
    #: Analysis windows of the recording.
    windows: int
    #: Windows the activity trigger let through to the model.
    windows_analysed: int


def read_mono(path: Path) -> FloatArray:
    """Read a 384 kHz recording as mono float32.

    Raises:
        UnsupportedSampleRateError: If the file is at another sample rate.
    """
    with sf.SoundFile(str(path)) as audio:
        if audio.samplerate != SAMPLE_RATE:
            raise UnsupportedSampleRateError(
                f"{path.name} is at {audio.samplerate} Hz, the model expects {SAMPLE_RATE} Hz"
            )
        samples = audio.read(dtype="float32", always_2d=True)
    if samples.shape[1] == 1:
        return samples[:, 0]
    return samples.mean(axis=1)


def analyse_samples(
    samples: FloatArray, model: Classifier, min_confidence: float
) -> RecordingAnalysis:
    """Analyse 384 kHz mono audio.

    The activity trigger decides first which windows reach the model; without
    one, the model is not run at all.

    Args:
        samples: Mono audio at 384 kHz.
        model: The classifier.
        min_confidence: Probability a species must reach in a window.

    Returns:
        The passes found and how many windows the model saw.
    """
    mel = mel_power(samples)
    starts = window_starts(len(mel))
    active = active_windows(active_frames(mel), starts)
    analysed = [start for start, is_active in zip(starts, active, strict=True) if is_active]

    passes: list[BatPass] = []
    if analysed:
        probabilities = np.concatenate(
            [
                model.probabilities(
                    np.stack([segment(mel, start) for start in analysed[i : i + CHUNK_WINDOWS]])
                )
                for i in range(0, len(analysed), CHUNK_WINDOWS)
            ]
        )
        passes = merge_windows(analysed, probabilities, min_confidence, len(mel))

    return RecordingAnalysis(
        passes=passes,
        duration_s=len(samples) / SAMPLE_RATE,
        n_frames=len(mel),
        windows=len(starts),
        windows_analysed=len(analysed),
    )


def analyse_file(path: Path, model: Classifier, min_confidence: float) -> RecordingAnalysis:
    """Read a recording and analyse it; see :func:`analyse_samples`."""
    return analyse_samples(read_mono(path), model, min_confidence)
