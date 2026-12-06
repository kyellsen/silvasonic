"""The model's input: a log-mel spectrogram of 384 kHz audio, with NumPy alone.

BSG-BAT v0.21 was trained on spectrograms its ``data384.py`` builds with
librosa::

    S = librosa.feature.melspectrogram(y=y, sr=384000, n_fft=1024, hop_length=768,
                                       n_mels=128, fmin=9000, fmax=150000).T
    segment = normalize(np.log10(S[start:start + 512] + 1e-6))

This module computes the same numbers without librosa, and so without numba:
a centred, zero-padded STFT with a periodic Hann window, a Slaney mel filter
bank with Slaney normalisation, and the original's per-segment normalisation.
It was checked against the original on reference calls
(``docs/development/research/bsg_bat_check_2026_12.md``); the golden values in
``golden/`` keep it there, in the tests and in the worker's self-test.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import numpy.typing as npt

type FloatArray = npt.NDArray[np.float32]

#: The only sample rate the model's spectrogram is defined for.
SAMPLE_RATE = 384_000
N_FFT = 1024
HOP = 768
N_MELS = 128
F_MIN = 9_000.0
F_MAX = 150_000.0
#: Frames of one model window: 512 * 768 / 384000 = 1.024 s.
WINDOW_FRAMES = 512
#: Frames between two windows: 250 * 768 / 384000 = 0.5 s, as in the original.
STEP_FRAMES = 250
#: Added to the mel power before the logarithm, as in the original.
LOG_FLOOR = 1e-6
#: Seconds between two frames.
FRAME_S = HOP / SAMPLE_RATE

# Slaney's mel scale: linear below 1 kHz, logarithmic above.
_F_SP = 200.0 / 3.0
_MIN_LOG_HZ = 1000.0
_MIN_LOG_MEL = _MIN_LOG_HZ / _F_SP
_LOGSTEP = np.log(6.4) / 27.0


def hz_to_mel(hz: npt.ArrayLike) -> npt.NDArray[np.float64]:
    """Return the Slaney mel value of frequencies in Hz (librosa's ``htk=False``)."""
    hz = np.array(hz, dtype=np.float64, ndmin=1)
    mel = hz / _F_SP
    log = hz >= _MIN_LOG_HZ
    mel[log] = _MIN_LOG_MEL + np.log(hz[log] / _MIN_LOG_HZ) / _LOGSTEP
    return mel


def mel_to_hz(mel: npt.ArrayLike) -> npt.NDArray[np.float64]:
    """Return the frequencies in Hz of Slaney mel values."""
    mel = np.array(mel, dtype=np.float64, ndmin=1)
    hz = _F_SP * mel
    log = mel >= _MIN_LOG_MEL
    hz[log] = _MIN_LOG_HZ * np.exp(_LOGSTEP * (mel[log] - _MIN_LOG_MEL))
    return hz


def mel_frequencies(n: int) -> npt.NDArray[np.float64]:
    """Return ``n`` frequencies evenly spaced on the mel scale across the model's band."""
    low, high = hz_to_mel([F_MIN, F_MAX])
    return mel_to_hz(np.linspace(low, high, n))


def mel_filterbank() -> FloatArray:
    """Build the mel filter bank, shape ``(N_MELS, N_FFT // 2 + 1)``.

    Triangular filters between ``N_MELS + 2`` mel-spaced edges, each scaled to
    unit area (Slaney), as ``librosa.filters.mel`` builds them.
    """
    fft_freqs = np.fft.rfftfreq(N_FFT, 1.0 / SAMPLE_RATE)
    edges = mel_frequencies(N_MELS + 2)
    widths = np.diff(edges)
    ramps = np.subtract.outer(edges, fft_freqs)
    lower = -ramps[:-2] / widths[:-1, None]
    upper = ramps[2:] / widths[1:, None]
    weights = np.maximum(0.0, np.minimum(lower, upper))
    weights *= (2.0 / (edges[2:] - edges[:-2]))[:, None]
    return weights.astype(np.float32)


_WINDOW = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(N_FFT) / N_FFT)
_FILTERBANK = mel_filterbank()


def frame_count(n_samples: int) -> int:
    """Return how many frames the spectrogram of ``n_samples`` samples has."""
    return 1 + n_samples // HOP


#: Frames transformed at once; a group's samples are read at once as well.
GROUP_FRAMES = 512
#: Samples between the starts of two groups of frames: 1.024 s.
GROUP_SAMPLES = GROUP_FRAMES * HOP


def mel_power(samples: FloatArray) -> FloatArray:
    """Compute the mel power spectrogram of 384 kHz mono audio.

    Frame ``i`` is centred on sample ``i * HOP``; the signal is zero-padded by
    half a window at both ends (librosa's ``center=True``, ``pad_mode="constant"``).
    The FFT runs in double precision, as in librosa. See :func:`mel_power_stream`.

    Args:
        samples: Mono audio at ``SAMPLE_RATE``.

    Returns:
        Mel power, shape ``(frame_count(len(samples)), N_MELS)``.
    """
    mel, _ = mel_power_stream([np.asarray(samples, dtype=np.float32)])
    return mel


def mel_power_stream(blocks: Iterable[FloatArray]) -> tuple[FloatArray, int]:
    """Compute the mel power spectrogram of audio that arrives in blocks.

    See :class:`MelStream`, which this feeds one block after another.

    Args:
        blocks: Consecutive pieces of mono audio at ``SAMPLE_RATE``.

    Returns:
        Mel power, shape ``(frame_count(n), N_MELS)``, and the number ``n``
        of samples the blocks held.
    """
    stream = MelStream()
    for block in blocks:
        stream.add(block)
    return stream.finish(), stream.n_samples


class MelStream:
    """The mel power spectrogram of audio that is added block by block.

    Frames are transformed in groups of ``GROUP_FRAMES`` that start at frame
    0, whatever the sizes of the blocks, so the result is the same however
    the audio is cut. Only the unfinished group's samples are held, so the
    memory needed beside the result does not grow with the recording.
    """

    def __init__(self) -> None:
        """Start without samples: the signal is padded by half a window in front."""
        self._pending = np.zeros(N_FFT // 2, dtype=np.float32)
        self._parts: list[FloatArray] = []
        #: Samples added so far.
        self.n_samples = 0

    def add(self, block: FloatArray) -> None:
        """Add the next block of mono audio; transform every group it completes."""
        # Samples a full group of frames spans, counted in the padded signal
        group_span = (GROUP_FRAMES - 1) * HOP + N_FFT
        self.n_samples += len(block)
        pending = np.concatenate([self._pending, block])
        start = 0
        while len(pending) - start >= group_span:
            self._parts.append(_mel_frames(pending[start : start + group_span], GROUP_FRAMES))
            start += GROUP_SAMPLES
        self._pending = pending[start:]

    def finish(self) -> FloatArray:
        """Transform the last frames and return the spectrogram; call it once.

        Returns:
            Mel power, shape ``(frame_count(n_samples), N_MELS)``.
        """
        # The last frames, unless the last full group already holds them: then
        # fewer than N_FFT padded samples are left, and none of them is a frame.
        rest = frame_count(self.n_samples) - len(self._parts) * GROUP_FRAMES
        if rest > 0:
            tail = np.concatenate([self._pending, np.zeros(N_FFT // 2, np.float32)])
            self._parts.append(_mel_frames(tail, rest))
        return np.concatenate(self._parts)


def _mel_frames(padded: FloatArray, count: int) -> FloatArray:
    """Mel power of the first ``count`` frames of a piece of the padded signal."""
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP][:count]
    spectrum = np.fft.rfft(frames * _WINDOW, axis=1).astype(np.complex64)
    mel: FloatArray = (np.abs(spectrum) ** 2) @ _FILTERBANK.T
    return mel


def normalize(log_mel: FloatArray) -> FloatArray:
    """Apply the original's per-segment normalisation.

    Standardise over the whole segment, subtract each mel bin's median over
    time, clip to 0..6. A segment without any variation (digital silence)
    yields zeros where the original yields NaN.
    """
    std = np.std(log_mel)
    if not std > 0:
        return np.zeros_like(log_mel)
    standardised = (log_mel - np.mean(log_mel)) / std
    clipped = np.clip(standardised - np.median(standardised, axis=0), 0.0, 6.0)
    return clipped.astype(np.float32, copy=False)


def segment(mel: FloatArray, start: int) -> FloatArray:
    """Return the model input for the window that starts at frame ``start``.

    A recording shorter than one window is zero-padded at its end, as in the
    original.

    Args:
        mel: Mel power of the recording, from :func:`mel_power`.
        start: First frame of the window.

    Returns:
        The normalised log-mel segment, shape ``(WINDOW_FRAMES, N_MELS)``.
    """
    window = mel[start : start + WINDOW_FRAMES]
    if len(window) < WINDOW_FRAMES:
        padded = np.zeros((WINDOW_FRAMES, N_MELS), dtype=np.float32)
        padded[: len(window)] = window
        window = padded
    return normalize(np.log10(window + LOG_FLOOR))


def window_starts(n_frames: int, step: int = STEP_FRAMES) -> list[int]:
    """Return the start frames of the analysis windows of one recording.

    Windows advance by ``step`` frames. When the last regular window ends
    before the recording does, one more is aligned to the recording's end, so
    every frame is analysed at least once: a 10 s segment (5001 frames) gets
    windows at 0, 250, ..., 4250 and 4489. The original leaves up to ``step``
    frames at the end unanalysed. A recording shorter than one window gets a
    single window, which :func:`segment` zero-pads.

    Args:
        n_frames: Length of the recording's spectrogram in frames.
        step: Window advance in frames.

    Returns:
        Ascending window start frames.
    """
    if n_frames <= WINDOW_FRAMES:
        return [0]
    last = n_frames - WINDOW_FRAMES
    starts = list(range(0, last + 1, step))
    if starts[-1] != last:
        starts.append(last)
    return starts
