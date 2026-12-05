"""Analyse one recording: spectrogram, activity trigger, model, passes.

Plain functions without database or event loop, so the worker runs them in a
thread and the tests run them directly.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from silvasonic.bats.model import Classifier
from silvasonic.bats.passes import BatPass, merge_windows
from silvasonic.bats.spectrogram import (
    GROUP_SAMPLES,
    SAMPLE_RATE,
    FloatArray,
    mel_power,
    mel_power_stream,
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


@dataclass(frozen=True)
class Spectrogram:
    """The mel power of a recording, and what is known of its samples."""

    mel: FloatArray
    n_samples: int
    #: Every sample was a finite number.
    samples_finite: bool


def _mono(block: FloatArray) -> FloatArray:
    """Mix the channels of a block of shape ``(n, channels)`` down to one."""
    if block.shape[1] == 1:
        return block[:, 0]
    return block.mean(axis=1)


def read_spectrogram(path: Path) -> Spectrogram:
    """Read a 384 kHz recording block by block into its spectrogram.

    The samples are never held whole, only one block of about a second and
    the spectrogram, which takes 0.26 MB per second of audio: a 60 s
    recording needs about 15 MB, where the whole file in float32 took 92 MB,
    and the padded copy the spectrogram was computed from as much again.

    Raises:
        UnsupportedSampleRateError: If the file is at another sample rate.
    """
    finite = True
    with sf.SoundFile(str(path)) as audio:
        if audio.samplerate != SAMPLE_RATE:
            raise UnsupportedSampleRateError(
                f"{path.name} is at {audio.samplerate} Hz, the model expects {SAMPLE_RATE} Hz"
            )

        def blocks() -> Iterator[FloatArray]:
            nonlocal finite
            for block in audio.blocks(GROUP_SAMPLES, dtype="float32", always_2d=True):
                # The type stubs do not tie the array's type to ``dtype``; no copy is made
                mono = _mono(np.asarray(block, dtype=np.float32))
                finite = finite and bool(np.isfinite(mono).all())
                yield mono

        mel, n_samples = mel_power_stream(blocks())
    return Spectrogram(mel=mel, n_samples=n_samples, samples_finite=finite)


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
    return _mono(samples)


def analyse_samples(
    samples: FloatArray, model: Classifier, settings: BatsSettings
) -> RecordingAnalysis:
    """Analyse 384 kHz mono audio held in memory; see :func:`analyse_spectrogram`."""
    spectrogram = Spectrogram(
        mel=mel_power(samples),
        n_samples=len(samples),
        samples_finite=bool(np.isfinite(samples).all()),
    )
    return analyse_spectrogram(spectrogram, model, settings)


def analyse_spectrogram(
    spectrogram: Spectrogram, model: Classifier, settings: BatsSettings
) -> RecordingAnalysis:
    """Analyse the spectrogram of a 384 kHz recording.

    The activity trigger decides first which windows reach the model; without
    one, the model is not run at all.

    Args:
        spectrogram: The recording's mel power.
        model: The classifier.
        settings: The trigger's band and threshold, and the probability a
            species must reach in a window.

    Returns:
        The passes found and what the trigger made of the recording.

    Raises:
        NonFiniteValuesError: If the spectrogram or the model output holds
            NaN or infinity.
    """
    mel = spectrogram.mel
    if not np.isfinite(mel).all():
        source = "the arithmetic" if spectrogram.samples_finite else "the recording's samples"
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
        duration_s=spectrogram.n_samples / SAMPLE_RATE,
        n_frames=len(mel),
        windows=len(starts),
        windows_active=len(analysed),
        activity_db=max(levels),
        trigger_min_frequency_hz=settings.trigger_min_frequency_hz,
    )


def analyse_file(path: Path, model: Classifier, settings: BatsSettings) -> RecordingAnalysis:
    """Read a recording block by block and analyse it; see :func:`analyse_spectrogram`."""
    return analyse_spectrogram(read_spectrogram(path), model, settings)
