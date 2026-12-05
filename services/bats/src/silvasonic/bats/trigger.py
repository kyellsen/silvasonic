"""The activity trigger: which analysis windows hold ultrasonic energy at all.

Most ultrasonic recordings hold no bat. The trigger looks at the spectrogram
the model would get anyway and gives every analysis window a level: by how
many decibels the window rises above the recording's own noise floor. A
window whose level reaches the threshold is active.

Two things rest on it:

- **What the model sees.** Only active windows reach the model; a recording
  without one is done without a single inference.
- **What a station archives.** Whether the trigger fired is recorded with
  every recording, apart from what the model found in it. It is the input
  of the storage rule ``sync.archive.release_silent`` (ADR-0040, with the
  storage work): a microphone that opts in leaves out of the archive the Raw
  files that both the trigger and the model found silent. A file with
  ultrasonic activity goes up, so that a later model can analyse what
  today's misses. The Janitor does not read it.

It is never a classifier. Whatever passes it and is no bat (a bush-cricket,
rain, a switching power supply) is the model's to reject as ``Background``;
what it drops is never seen by the model and, where a microphone releases
silent files, not archived, so it errs towards letting through.

The threshold is a comparison at the very end. The level itself does not
depend on it, so the level stored with a recording tells what any other
threshold would have decided.

It runs here, in the worker, never in the Recorder (ADR-0046, Data Capture
Integrity).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from silvasonic.bats.spectrogram import (
    LOG_FLOOR,
    N_MELS,
    WINDOW_FRAMES,
    FloatArray,
    mel_frequencies,
)

#: The noise floor of a mel bin is this quantile of its power over the
#: recording. Calls are short, so a low quantile is the background, a steady
#: tone included; a quarter rather than the median, so that a horseshoe bat
#: calling more than half of the time does not become its own noise floor.
FLOOR_QUANTILE = 0.25
#: A frame's level is the excess over the noise floor that at least this many
#: of its cells reach. For stationary noise in the narrowest mel bins (one
#: FFT bin, exponentially distributed power) the floor is 0.29 times the
#: mean, so a single cell exceeds it by 16 dB once in 90,000 cells.
MIN_BINS = 2
#: A window's level is the level that at least this many of its frames reach.
MIN_FRAMES = 2
#: Level of a frame without any power, in place of minus infinity.
LEVEL_FLOOR_DB = -120.0


def band_start(min_frequency_hz: float) -> int:
    """Return the first mel bin the trigger listens in.

    Args:
        min_frequency_hz: Lower edge of the trigger's band.

    Returns:
        Index of the first mel bin whose centre is at or above that
        frequency, leaving at least ``MIN_BINS`` bins.
    """
    centres = mel_frequencies(N_MELS + 2)[1:-1]
    first = int(np.searchsorted(centres, min_frequency_hz, side="left"))
    return min(first, N_MELS - MIN_BINS)


def noise_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's noise floor: a low quantile of its power over time."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(FLOOR_QUANTILE * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def frame_levels(mel: FloatArray, min_frequency_hz: float) -> FloatArray:
    """Return for each frame how far it rises above the noise floor.

    Args:
        mel: Mel power of the recording, shape ``(frames, mel bins)``.
        min_frequency_hz: Lower edge of the trigger's band; mel bins below it
            are not looked at.

    Returns:
        One level per frame in decibels: the excess over its mel bin's noise
        floor that at least ``MIN_BINS`` cells of the frame reach.
    """
    band = mel[:, band_start(min_frequency_hz) :]
    if len(band) == 0:
        return np.empty(0, dtype=np.float32)
    ratio = band / np.maximum(noise_floor(band), LOG_FLOOR)
    k = ratio.shape[1] - MIN_BINS
    reached = np.partition(ratio, k, axis=1)[:, k]
    floor = np.float32(10.0 ** (LEVEL_FLOOR_DB / 10.0))
    levels = 10.0 * np.log10(np.maximum(reached, floor))
    # The floor is set, not computed: log10 is not correctly rounded in every
    # SIMD kernel, and numpy's AVX-512 one returns -120.00001 for it.
    levels[reached <= floor] = LEVEL_FLOOR_DB
    return levels.astype(np.float32, copy=False)


def window_levels(levels: FloatArray, starts: Sequence[int]) -> list[float]:
    """Return the level of each analysis window.

    Args:
        levels: The result of :func:`frame_levels`.
        starts: Start frame of each window.

    Returns:
        One level per window, in the order of ``starts``: the level that at
        least ``MIN_FRAMES`` of its frames reach.
    """
    result: list[float] = []
    for start in starts:
        window = levels[start : start + WINDOW_FRAMES]
        if len(window) < MIN_FRAMES:
            result.append(LEVEL_FLOOR_DB)
            continue
        k = len(window) - MIN_FRAMES
        result.append(float(np.partition(window, k)[k]))
    return result


def active_windows(levels: Sequence[float], threshold_db: float) -> list[bool]:
    """Tell for each window whether its level reaches the threshold."""
    return [level >= threshold_db for level in levels]
