"""The activity trigger: which analysis windows hold ultrasonic energy at all.

Most ultrasonic recordings hold no bat. The trigger is the first stage of the
analysis: it looks at the spectrogram the model would get anyway and lets
only windows with energy above the noise floor through to the model. A
recording without such a window is done without a single inference.

It is a cost saver, never a classifier. Whatever passes it and is no bat
(a bush-cricket, rain, a switching power supply) is the model's to reject as
``Background``; what it drops is never seen by the model, so it errs towards
letting through.

It runs here, in the worker, never in the Recorder (ADR-0046, Data Capture
Integrity).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import numpy.typing as npt
from silvasonic.bats.spectrogram import LOG_FLOOR, WINDOW_FRAMES, FloatArray

#: A time-frequency cell is hot when its power exceeds its mel bin's noise
#: floor by this much. For stationary noise in the narrowest mel bins (one
#: FFT bin, exponentially distributed power) the floor below is 0.29 times
#: the mean, so 16 dB is 11 times the mean: one cell in 90,000.
EXCESS_DB = 16.0
#: The noise floor of a mel bin is this quantile of its power over the
#: recording. Calls are short, so a low quantile is the background, a steady
#: tone included; a quarter rather than the median, so that a horseshoe bat
#: calling more than half of the time does not become its own noise floor.
FLOOR_QUANTILE = 0.25
#: A frame is active with at least this many hot cells.
MIN_BINS = 2
#: A window is active with at least this many active frames.
MIN_FRAMES = 2


def noise_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's noise floor: a low quantile of its power over time."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(FLOOR_QUANTILE * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def active_frames(mel: FloatArray) -> npt.NDArray[np.bool_]:
    """Tell for each frame whether it holds energy above the noise floor.

    Args:
        mel: Mel power of the recording, shape ``(frames, mel bins)``.

    Returns:
        One boolean per frame.
    """
    threshold = np.maximum(noise_floor(mel), LOG_FLOOR) * 10.0 ** (EXCESS_DB / 10.0)
    return (mel > threshold).sum(axis=1) >= MIN_BINS


def active_windows(active: npt.NDArray[np.bool_], starts: Sequence[int]) -> list[bool]:
    """Tell for each analysis window whether it holds enough active frames.

    Args:
        active: The result of :func:`active_frames`.
        starts: Start frame of each window.

    Returns:
        One boolean per window, in the order of ``starts``.
    """
    cumulative = np.concatenate([[0], np.cumsum(active)])
    n = len(active)
    return [
        int(cumulative[min(start + WINDOW_FRAMES, n)] - cumulative[start]) >= MIN_FRAMES
        for start in starts
    ]
