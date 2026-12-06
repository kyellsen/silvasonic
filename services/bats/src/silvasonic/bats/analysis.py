"""Analyse one recording: spectrogram, activity trigger, model, passes.

Plain functions without database or event loop, so the worker runs them in a
thread and the tests run them directly. The worker runs the analysis in
short steps (:func:`analysis_steps`), so that it can tell its liveness
watchdog between two of them that it is still working.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from silvasonic.analysis import errors
from silvasonic.analysis.errors import AudioUnreadableError
from silvasonic.bats.model import Classifier
from silvasonic.bats.passes import BatPass, merge_windows
from silvasonic.bats.spectrogram import (
    GROUP_SAMPLES,
    SAMPLE_RATE,
    FloatArray,
    MelStream,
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


class UnsupportedSampleRateError(errors.UnsupportedSampleRateError):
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
    #: Level of the strongest window in decibels above the background: the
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


def _last[T](steps: Iterator[T | None]) -> T:
    """Run the steps; return what the last one yields."""
    for result in steps:
        if result is not None:
            return result
    raise RuntimeError("the steps ended without a result")


def _open(path: Path) -> sf.SoundFile:
    """Open a recording for reading.

    Raises:
        AudioUnreadableError: If libsndfile cannot open it: 0 bytes, no
            header, no audio, or no file at all.
    """
    try:
        return sf.SoundFile(str(path))
    except sf.LibsndfileError as e:
        raise AudioUnreadableError(str(e)) from e


def _read_steps(path: Path) -> Iterator[Spectrogram | None]:
    """Read a recording into its spectrogram, one block per step.

    Every step yields ``None``, the last the spectrogram. The file is closed
    before that.

    Raises:
        UnsupportedSampleRateError: In the first step, if the file is at
            another sample rate.
        AudioUnreadableError: In the first step, if the file holds no
            readable audio.
    """
    finite = True
    stream = MelStream()
    with _open(path) as audio:
        if audio.samplerate != SAMPLE_RATE:
            raise UnsupportedSampleRateError(
                f"{path.name} is at {audio.samplerate} Hz, the model expects {SAMPLE_RATE} Hz"
            )
        for block in audio.blocks(GROUP_SAMPLES, dtype="float32", always_2d=True):
            # The type stubs do not tie the array's type to ``dtype``; no copy is made
            mono = _mono(np.asarray(block, dtype=np.float32))
            finite = finite and bool(np.isfinite(mono).all())
            stream.add(mono)
            yield None
    yield Spectrogram(mel=stream.finish(), n_samples=stream.n_samples, samples_finite=finite)


def read_spectrogram(path: Path) -> Spectrogram:
    """Read a 384 kHz recording block by block into its spectrogram.

    The samples are never held whole, only one block of about a second and
    the spectrogram, which takes 0.26 MB per second of audio: a 60 s
    recording needs about 15 MB, where the whole file in float32 took 92 MB,
    and the padded copy the spectrogram was computed from as much again.

    Raises:
        UnsupportedSampleRateError: If the file is at another sample rate.
    """
    return _last(_read_steps(path))


def read_mono(path: Path) -> FloatArray:
    """Read a 384 kHz recording as mono float32.

    Raises:
        UnsupportedSampleRateError: If the file is at another sample rate.
        AudioUnreadableError: If the file holds no readable audio.
    """
    with _open(path) as audio:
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
    return _last(_spectrogram_steps(spectrogram, model, settings))


def _spectrogram_steps(
    spectrogram: Spectrogram, model: Classifier, settings: BatsSettings
) -> Iterator[RecordingAnalysis | None]:
    """Analyse a spectrogram: the trigger in one step, then one per batch of windows.

    Every step yields ``None``, the last the result; see :func:`analyse_spectrogram`.
    """
    mel = spectrogram.mel
    if not np.isfinite(mel).all():
        source = "the arithmetic" if spectrogram.samples_finite else "the recording's samples"
        raise NonFiniteValuesError(f"the spectrogram is not finite; the cause is {source}")
    starts = window_starts(len(mel))
    levels = window_levels(frame_levels(mel, settings.trigger_min_frequency_hz), starts)
    active = active_windows(levels, settings.trigger_threshold_db)
    analysed = [start for start, is_active in zip(starts, active, strict=True) if is_active]

    chunks: list[FloatArray] = []
    for i in range(0, len(analysed), CHUNK_WINDOWS):
        yield None
        segments = np.stack([segment(mel, start) for start in analysed[i : i + CHUNK_WINDOWS]])
        chunks.append(model.probabilities(segments))

    passes: list[BatPass] = []
    if analysed:
        probabilities = np.concatenate(chunks)
        if not np.isfinite(probabilities).all():
            raise NonFiniteValuesError("the model output is not finite")
        passes = merge_windows(analysed, probabilities, settings.min_confidence, len(mel))

    yield RecordingAnalysis(
        passes=passes,
        duration_s=spectrogram.n_samples / SAMPLE_RATE,
        n_frames=len(mel),
        windows=len(starts),
        windows_active=len(analysed),
        activity_db=max(levels),
        trigger_min_frequency_hz=settings.trigger_min_frequency_hz,
    )


def analysis_steps(
    path: Path, model: Classifier, settings: BatsSettings
) -> Iterator[RecordingAnalysis | None]:
    """Analyse a recording in short steps; the result is that of :func:`analyse_file`.

    A step reads and transforms one block of about a second, runs the
    trigger, or sends one batch of ``CHUNK_WINDOWS`` windows to the model,
    and yields ``None``; the last step yields the result. However long the
    recording, no step takes long.

    Raises:
        UnsupportedSampleRateError: In the first step, if the file is at
            another sample rate.
        NonFiniteValuesError: If the spectrogram or the model output holds
            NaN or infinity.
    """
    for spectrogram in _read_steps(path):
        if spectrogram is None:
            yield None
        else:
            yield from _spectrogram_steps(spectrogram, model, settings)


def analyse_file(path: Path, model: Classifier, settings: BatsSettings) -> RecordingAnalysis:
    """Read a recording block by block and analyse it; see :func:`analyse_spectrogram`."""
    return _last(analysis_steps(path, model, settings))
