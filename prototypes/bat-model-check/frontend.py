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

#: Defaults of the worker's settings ``trigger_threshold_db`` and
#: ``trigger_min_frequency_hz`` (``silvasonic.core.schemas.bats.BatsSettings``).
TRIGGER_THRESHOLD_DB = 23.0
TRIGGER_MIN_FREQUENCY_HZ = 15000.0
#: The plain floor of a mel bin is this quantile of its power over the
#: recording: calls are short, so a low quantile is the background, a steady
#: tone included, and a bat calling more than half of the time (horseshoe
#: bats) does not become its own floor.
TRIGGER_FLOOR_QUANTILE = 0.25
#: The quietest frames of a bin, the gaps a call leaves: this quantile.
TRIGGER_GAP_QUANTILE = 0.02
#: Decibels the plain floor may lie above the gaps: a constant-frequency call
#: filling nine tenths of the time is not its own floor.
TRIGGER_GAP_RISE_DB = 12.0
#: Frames the power is averaged over before the quantile is taken (40 ms): a
#: train of electronic pulses becomes its own floor, as a carrier does.
TRIGGER_FLOOR_BLOCK_FRAMES = 20
#: Decibels the averaged floor may lie above the plain floor outside a bin
#: that repeats like a pulse train: a crowd of bats does not become its floor.
TRIGGER_AVERAGED_RISE_DB = 8.0
#: Lags (frames of 2 ms) checked for repetition: periods of 4 to 20 ms.
TRIGGER_PERIOD_FRAMES = (2, 10)
#: Autocorrelation peak from which a bin counts as a pulse train.
TRIGGER_PERIODICITY_MIN = 0.5
#: Frames (16 ms) a cell must stay above the plain floor for that excess to
#: count: a horseshoe bat's constant-frequency call is not swallowed by the
#: averaged floor it raises itself.
TRIGGER_SUSTAINED_FRAMES = 8
#: A frame's level is the excess over the background that at least this many
#: of its cells reach.
TRIGGER_MIN_BINS = 2
#: A window's level is the level that at least this many of its frames reach.
TRIGGER_MIN_FRAMES = 2
#: Level of a frame without any power, in place of minus infinity.
TRIGGER_LEVEL_FLOOR_DB = -120.0
#: A frame whose bins all hold less power than this is digital silence and
#: no part of any floor.
TRIGGER_SILENT_POWER = 1e-20


def band_start(min_frequency_hz: float, min_bins: int = TRIGGER_MIN_BINS) -> int:
    """First mel bin whose centre is at or above ``min_frequency_hz``."""
    centres = mel_frequencies(N_MELS + 2)[1:-1]
    first = int(np.searchsorted(centres, min_frequency_hz, side="left"))
    return min(first, N_MELS - min_bins)


def noise_floor(mel: np.ndarray, quantile: float = TRIGGER_FLOOR_QUANTILE) -> np.ndarray:
    """Each mel bin's power at ``quantile`` over time (the lower quartile by default)."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(quantile * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def plain_floor(mel: np.ndarray) -> np.ndarray:
    """Each mel bin's lower quartile, at most ``TRIGGER_GAP_RISE_DB`` above its gaps."""
    rise = np.float32(10.0 ** (TRIGGER_GAP_RISE_DB / 10.0))
    bound = noise_floor(mel, TRIGGER_GAP_QUANTILE) * rise
    return np.minimum(noise_floor(mel), bound)


def averaged_floor(
    mel: np.ndarray,
    quantile: float = TRIGGER_FLOOR_QUANTILE,
    block: int = TRIGGER_FLOOR_BLOCK_FRAMES,
) -> np.ndarray:
    """Each mel bin's floor: the low quantile of its power averaged over ``block`` frames."""
    block = min(block, len(mel))
    floor = np.empty(mel.shape[1], dtype=np.float32)
    for b in range(mel.shape[1]):
        sums = np.cumsum(mel[:, b], dtype=np.float64)
        sums[block:] = sums[block:] - sums[:-block]
        runs = sums[block - 1 :]
        k = int(quantile * (len(runs) - 1))
        floor[b] = np.partition(runs, k)[k] / block
    return floor


def periodicity(column: np.ndarray, floor: float) -> float:
    """How strongly one bin's power repeats with a period of 4 to 20 ms; -1 if not at all.

    The highest peak of the normalised autocorrelation of the log power,
    raised to the plain floor and less its moving mean over
    ``TRIGGER_FLOOR_BLOCK_FRAMES``, at a lag within ``TRIGGER_PERIOD_FRAMES``.
    """
    lo, hi = TRIGGER_PERIOD_FRAMES
    n = len(column)
    if n < 2 * (hi + 1):
        return -1.0
    envelope = np.log10(
        np.maximum(column, max(float(floor), TRIGGER_SILENT_POWER)), dtype=np.float64
    )
    sums = np.concatenate(([0.0], np.cumsum(envelope)))
    half = TRIGGER_FLOOR_BLOCK_FRAMES // 2
    starts = np.clip(np.arange(n) - half, 0, n)
    ends = np.clip(np.arange(n) + half + 1, 0, n)
    envelope -= (sums[ends] - sums[starts]) / (ends - starts)
    envelope -= envelope.mean()
    energy = float(np.dot(envelope, envelope))
    if energy <= 0.0:
        return -1.0
    acf = [1.0] + [float(np.dot(envelope[:-k], envelope[k:])) / energy for k in range(1, hi + 2)]
    peaks = [acf[k] for k in range(lo, hi + 1) if acf[k] >= acf[k - 1] and acf[k] >= acf[k + 1]]
    return max(peaks, default=-1.0)


def sounding(mel: np.ndarray) -> np.ndarray:
    """The frames that are not digital silence; all of them where none is."""
    heard = mel.max(axis=1, initial=0.0) >= TRIGGER_SILENT_POWER
    return mel[heard] if np.any(heard) else mel


def background(mel: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each mel bin's floor and its floor for sustained cells, raised to ``LOG_FLOOR``.

    Both come from the frames that are not digital silence. The floor is the
    averaged floor, at most ``TRIGGER_AVERAGED_RISE_DB`` above the plain
    floor unless the bin repeats like a pulse train. The floor for sustained
    cells is the plain floor, in a pulse train's bin the train's floor.
    """
    heard = sounding(mel)
    plain = plain_floor(heard)
    averaged = averaged_floor(heard)
    floor = np.minimum(averaged, plain * np.float32(10.0 ** (TRIGGER_AVERAGED_RISE_DB / 10.0)))
    held = plain.copy()
    for b in np.flatnonzero(floor < averaged):
        if periodicity(heard[:, b], float(plain[b])) >= TRIGGER_PERIODICITY_MIN:
            floor[b] = held[b] = averaged[b]
    return (
        np.maximum(floor, LOG_FLOOR).astype(np.float32),
        np.maximum(held, LOG_FLOOR).astype(np.float32),
    )


def sustained(ratio: np.ndarray, frames: int = TRIGGER_SUSTAINED_FRAMES) -> np.ndarray:
    """Per bin, the excess each cell keeps for ``frames`` frames in a row (an opening)."""
    if len(ratio) < frames:
        return np.zeros_like(ratio)
    runs = len(ratio) - frames + 1
    minima = ratio[:runs].copy()
    for shift in range(1, frames):
        np.minimum(minima, ratio[shift : shift + runs], out=minima)
    kept = np.zeros_like(ratio)
    for shift in range(frames):
        np.maximum(kept[shift : shift + runs], minima, out=kept[shift : shift + runs])
    return kept


def frame_levels(
    mel: np.ndarray,
    min_frequency_hz: float = TRIGGER_MIN_FREQUENCY_HZ,
    min_bins: int = TRIGGER_MIN_BINS,
) -> np.ndarray:
    """Per frame, the excess over the background in dB that ``min_bins`` cells reach.

    A cell's excess is its power over the bin's floor (:func:`background`),
    or over the floor for sustained cells where it stays above that for
    ``TRIGGER_SUSTAINED_FRAMES``, whichever is larger. Rule 3 of the worker
    (``TRIGGER_RULE``); ``tests/unit/test_bat_prototype_trigger.py`` holds
    the two to the same levels.
    """
    band = mel[:, band_start(min_frequency_hz, min_bins) :]
    if len(band) == 0:
        return np.empty(0, dtype=np.float32)
    floor, held = background(band)
    ratio = np.maximum(band / floor, sustained(band / held))
    k = ratio.shape[1] - min_bins
    reached = np.partition(ratio, k, axis=1)[:, k]
    level_floor = np.float32(10.0 ** (TRIGGER_LEVEL_FLOOR_DB / 10.0))
    levels = 10.0 * np.log10(np.maximum(reached, level_floor))
    levels[reached <= level_floor] = TRIGGER_LEVEL_FLOOR_DB
    return levels.astype(np.float32, copy=False)


def window_levels(
    levels: np.ndarray, starts: list[int], min_frames: int = TRIGGER_MIN_FRAMES
) -> list[float]:
    """Per window, the level that at least ``min_frames`` of its frames reach."""
    result: list[float] = []
    for start in starts:
        window = levels[start : start + WINDOW_FRAMES]
        if len(window) < min_frames:
            result.append(TRIGGER_LEVEL_FLOOR_DB)
            continue
        k = len(window) - min_frames
        result.append(float(np.partition(window, k)[k]))
    return result


def active_windows(levels: list[float], threshold_db: float = TRIGGER_THRESHOLD_DB) -> list[bool]:
    """Whether each window's level reaches the threshold."""
    return [level >= threshold_db for level in levels]
