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
from silvasonic.bats.trigger import active_windows, frame_levels, window_levels
from silvasonic.core.schemas.bats import BatsSettings

#: Windows whose segments are built and sent to the model at once. Memory
#: grows with the batch, speed hardly: one checkpoint peaked at 293 MB with
#: one window, 332 MB with four and 572 MB with nineteen, at 24, 22 and
#: 23 ms per window (model check, workstation, one thread).
CHUNK_WINDOWS = 4


class UnsupportedSampleRateError(ValueError):
    """The recording is not at the model's 384 kHz.

    The model's band reaches 150 kHz, which a rate below 300 kHz cannot hold;
    the worker does not resample, so any other rate is not analysed either.
    """


class NonFiniteValuesError(ValueError):
    """The spectrogram or the model output holds NaN or infinity.

    Nothing after it may run on such values. A NaN level never reaches the
    trigger's threshold, so the recording would be stored as silent, which is
    what ``sync.archive.release_silent`` reads; a NaN probability is not below
    the threshold, so it would count as a detection. The worker stores the
    recording as ``failed`` instead.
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
    #: Windows the activity trigger found active; these reached the model.
    windows_active: int
    #: Level of the strongest window in decibels above the noise floor: the
    #: highest threshold at which the trigger would still have fired.
    activity_db: float
    #: Lower edge of the band the trigger listened in.
    trigger_min_frequency_hz: float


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
        # The type stubs do not tie the array's type to ``dtype``; no copy is made
        samples = np.asarray(audio.read(dtype="float32", always_2d=True), dtype=np.float32)
    if samples.shape[1] == 1:
        return samples[:, 0]
    return samples.mean(axis=1)


def analyse_samples(
    samples: FloatArray, model: Classifier, settings: BatsSettings
) -> RecordingAnalysis:
    """Analyse 384 kHz mono audio.

    The activity trigger decides first which windows reach the model; without
    one, the model is not run at all.

    Args:
        samples: Mono audio at 384 kHz.
        model: The classifier.
        settings: The trigger's band and threshold, and the probability a
            species must reach in a window.

    Returns:
        The passes found and what the trigger made of the recording.

    Raises:
        NonFiniteValuesError: If the spectrogram or the model output holds
            NaN or infinity.
    """
    mel = mel_power(samples)
    if not np.isfinite(mel).all():
        source = "the recording's samples" if not np.isfinite(samples).all() else "the arithmetic"
        raise NonFiniteValuesError(f"the spectrogram is not finite; the cause is {source}")
    starts = window_starts(len(mel))
    levels = window_levels(frame_levels(mel, settings.trigger_min_frequency_hz), starts)
    active = active_windows(levels, settings.trigger_threshold_db)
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
        if not np.isfinite(probabilities).all():
            raise NonFiniteValuesError("the model output is not finite")
        passes = merge_windows(analysed, probabilities, settings.min_confidence, len(mel))

    return RecordingAnalysis(
        passes=passes,
        duration_s=len(samples) / SAMPLE_RATE,
        n_frames=len(mel),
        windows=len(starts),
        windows_active=len(analysed),
        activity_db=max(levels),
        trigger_min_frequency_hz=settings.trigger_min_frequency_hz,
    )


def analyse_file(path: Path, model: Classifier, settings: BatsSettings) -> RecordingAnalysis:
    """Read a recording and analyse it; see :func:`analyse_samples`."""
    return analyse_samples(read_mono(path), model, settings)
