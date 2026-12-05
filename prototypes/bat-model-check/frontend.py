"""BSG-BAT's input spectrogram and the activity trigger, with NumPy alone.

The original (``data384.py`` of BSG-BAT v0.21) builds the model input with
librosa::

    S = librosa.feature.melspectrogram(y=y, sr=384000, n_fft=1024, hop_length=768,
                                       n_mels=128, fmin=9000, fmax=150000).T
    segment = normalize(np.log10(S[start:start + 512] + 1e-6))

This module computes the same numbers without librosa (and so without numba):
a centred, zero-padded STFT with a periodic Hann window, a Slaney mel filter
bank with Slaney normalisation, and the original's per-segment normalisation.
``check_frontend.py`` compares it with the original.
"""

from __future__ import annotations

import numpy as np

SAMPLE_RATE = 384_000
N_FFT = 1024
HOP = 768
N_MELS = 128
F_MIN = 9_000.0
F_MAX = 150_000.0
#: Frames of one model window: 512 * 768 / 384000 = 1.024 s.
WINDOW_FRAMES = 512
#: Frames between two windows in the original: 250 * 768 / 384000 = 0.5 s.
STEP_FRAMES = 250
LOG_FLOOR = 1e-6
FRAME_S = HOP / SAMPLE_RATE

# Slaney's mel scale: linear below 1 kHz, logarithmic above.
_F_SP = 200.0 / 3.0
_MIN_LOG_HZ = 1000.0
_MIN_LOG_MEL = _MIN_LOG_HZ / _F_SP
_LOGSTEP = np.log(6.4) / 27.0


def hz_to_mel(hz: np.ndarray) -> np.ndarray:
    """Slaney mel value of a frequency in Hz (librosa's ``htk=False``)."""
    hz = np.asarray(hz, dtype=np.float64)
    mel = hz / _F_SP
    log = hz >= _MIN_LOG_HZ
    mel[log] = _MIN_LOG_MEL + np.log(hz[log] / _MIN_LOG_HZ) / _LOGSTEP
    return mel


def mel_to_hz(mel: np.ndarray) -> np.ndarray:
    """Inverse of :func:`hz_to_mel`."""
    mel = np.asarray(mel, dtype=np.float64)
    hz = _F_SP * mel
    log = mel >= _MIN_LOG_MEL
    hz[log] = _MIN_LOG_HZ * np.exp(_LOGSTEP * (mel[log] - _MIN_LOG_MEL))
    return hz


def mel_frequencies(n: int, f_min: float = F_MIN, f_max: float = F_MAX) -> np.ndarray:
    """``n`` frequencies evenly spaced on the mel scale from ``f_min`` to ``f_max``."""
    edges = hz_to_mel(np.array([f_min, f_max]))
    return mel_to_hz(np.linspace(edges[0], edges[1], n))


def mel_filterbank() -> np.ndarray:
    """The mel filter bank, shape ``(N_MELS, N_FFT // 2 + 1)``, float32.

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
    """Frames a centred STFT yields for ``n_samples`` samples."""
    return 1 + n_samples // HOP


def mel_power(samples: np.ndarray, block_frames: int = 512) -> np.ndarray:
    """Mel power spectrogram of 384 kHz mono audio, shape ``(frames, N_MELS)``, float32.

    Frame ``i`` is centred on sample ``i * HOP``; the signal is zero-padded by
    half a window at both ends (librosa's ``center=True``, ``pad_mode="constant"``).
    The FFT runs in double precision on blocks of ``block_frames`` frames, so
    the memory used does not grow with the recording's length.
    """
    samples = np.asarray(samples, dtype=np.float32)
    pad = N_FFT // 2
    padded = np.concatenate(
        [np.zeros(pad, dtype=np.float32), samples, np.zeros(pad, dtype=np.float32)]
    )
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP]
    out = np.empty((len(frames), N_MELS), dtype=np.float32)
    for start in range(0, len(frames), block_frames):
        block = frames[start : start + block_frames]
        spectrum = np.fft.rfft(block * _WINDOW, axis=1).astype(np.complex64)
        power = np.abs(spectrum) ** 2
        out[start : start + len(block)] = power @ _FILTERBANK.T
    return out


def normalize(log_mel: np.ndarray) -> np.ndarray:
    """The original's per-segment normalisation.

    Standardise over the whole segment, subtract each mel bin's median over
    time, clip to 0..6. A segment without any variation (digital silence)
    yields zeros instead of the original's NaN.
    """
    std = np.std(log_mel)
    if not std > 0:
        return np.zeros_like(log_mel)
    x = (log_mel - np.mean(log_mel)) / std
    return np.clip(x - np.median(x, axis=0), 0.0, 6.0)


def segment(mel: np.ndarray, start: int) -> np.ndarray:
    """The model input for the window that starts at frame ``start``.

    A recording shorter than one window is zero-padded at its end, as in the
    original.
    """
    window = mel[start : start + WINDOW_FRAMES]
    if len(window) < WINDOW_FRAMES:
        padded = np.zeros((WINDOW_FRAMES, N_MELS), dtype=np.float32)
        padded[: len(window)] = window
        window = padded
    return normalize(np.log10(window + LOG_FLOOR)).astype(np.float32)


def window_starts(n_frames: int, step: int = STEP_FRAMES) -> list[int]:
    """Start frames of the analysis windows, covering every frame at least once.

    Windows advance by ``step``; when the last regular window ends before the
    recording does, one more is aligned to the recording's end. The original
    leaves up to ``step`` frames at the end unanalysed (its tail branch is
    never reached).
    """
    if n_frames <= WINDOW_FRAMES:
        return [0]
    last = n_frames - WINDOW_FRAMES
    starts = list(range(0, last + 1, step))
    if starts[-1] != last:
        starts.append(last)
    return starts


def original_window_starts(n_frames: int) -> list[int]:
    """The window starts ``wav2spectrograms`` of the original uses."""
    n = int(max(np.ceil((n_frames - WINDOW_FRAMES) / STEP_FRAMES), 1))
    return [i * STEP_FRAMES for i in range(n)]


# --- Activity trigger -------------------------------------------------------

#: A time-frequency cell is hot when its power exceeds its mel bin's noise
#: floor by this much.
TRIGGER_EXCESS_DB = 16.0
#: The noise floor of a mel bin is this quantile of its power over the
#: recording: calls are short, so a low quantile is the background, a steady
#: tone included, and a bat calling more than half of the time (horseshoe
#: bats) does not become its own floor.
TRIGGER_FLOOR_QUANTILE = 0.25
#: A frame is active with at least this many hot cells.
TRIGGER_MIN_BINS = 2
#: A window is active with at least this many active frames.
TRIGGER_MIN_FRAMES = 2


def noise_floor(mel: np.ndarray, quantile: float = TRIGGER_FLOOR_QUANTILE) -> np.ndarray:
    """Each mel bin's noise floor: a low quantile of its power over time."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(quantile * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def active_frames(
    mel: np.ndarray,
    excess_db: float = TRIGGER_EXCESS_DB,
    min_bins: int = TRIGGER_MIN_BINS,
    quantile: float = TRIGGER_FLOOR_QUANTILE,
) -> np.ndarray:
    """Boolean per frame: does it hold ultrasonic energy above the noise floor."""
    threshold = np.maximum(noise_floor(mel, quantile), LOG_FLOOR) * 10.0 ** (excess_db / 10.0)
    return (mel > threshold).sum(axis=1) >= min_bins


def active_windows(
    active: np.ndarray, starts: list[int], min_frames: int = TRIGGER_MIN_FRAMES
) -> list[bool]:
    """Whether each window holds at least ``min_frames`` active frames."""
    cumulative = np.concatenate([[0], np.cumsum(active)])
    n = len(active)
    return [
        int(cumulative[min(start + WINDOW_FRAMES, n)] - cumulative[start]) >= min_frames
        for start in starts
    ]
