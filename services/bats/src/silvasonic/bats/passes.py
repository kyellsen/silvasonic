"""From analysis windows to detections: one detection per bat pass.

The model scores windows of 1.024 s that advance by 0.5 s, so a bat that
calls for three seconds is above the threshold in about six overlapping
windows. Stored one by one they would count the same animal six times in the
hourly statistics. Windows of one species that overlap or touch are therefore
merged into one detection, a *pass*: it starts with its first window, ends
with its last, and carries the highest probability among them.

A pass never crosses a recording: the next segment starts its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from silvasonic.bats.model import BACKGROUND
from silvasonic.bats.spectrogram import WINDOW_FRAMES, FloatArray


@dataclass(frozen=True)
class BatPass:
    """Consecutive windows in which one species was above the threshold."""

    #: Index of the species in the model's labels.
    label_index: int
    #: First frame of the first window.
    start_frame: int
    #: Frame after the last window, at most the recording's length.
    end_frame: int
    #: Highest probability among the windows.
    confidence: float
    #: Mean probability of the windows.
    mean_confidence: float
    #: Windows merged into the pass.
    window_count: int
    #: First frame of the window with the highest probability; the clip is
    #: cut around this window, not around the whole pass.
    peak_frame: int


def merge_windows(
    starts: Sequence[int],
    probabilities: FloatArray,
    threshold: float,
    n_frames: int,
) -> list[BatPass]:
    """Merge the windows above the threshold into passes, per species.

    Args:
        starts: Start frame of each analysed window, ascending. Windows the
            activity trigger dropped are simply absent.
        probabilities: Per-class probabilities of those windows, shape
            ``(len(starts), classes)``.
        threshold: Probability a species must reach in a window.
        n_frames: Length of the recording in frames; a pass ends there at the
            latest.

    Returns:
        The passes, ordered by start frame, then by label index. The
        ``Background`` class never forms a pass.
    """
    passes: list[BatPass] = []
    for label_index in range(probabilities.shape[1]):
        if label_index == BACKGROUND:
            continue
        run: list[tuple[int, float]] = []
        for start, probability in zip(starts, probabilities[:, label_index], strict=True):
            if probability < threshold:
                continue
            if run and start > run[-1][0] + WINDOW_FRAMES:
                passes.append(_close(label_index, run, n_frames))
                run = []
            run.append((start, float(probability)))
        if run:
            passes.append(_close(label_index, run, n_frames))
    passes.sort(key=lambda p: (p.start_frame, p.label_index))
    return passes


def _close(label_index: int, run: list[tuple[int, float]], n_frames: int) -> BatPass:
    """Build the pass of one run of windows."""
    scores = np.array([probability for _, probability in run])
    return BatPass(
        label_index=label_index,
        start_frame=run[0][0],
        end_frame=min(run[-1][0] + WINDOW_FRAMES, n_frames),
        confidence=float(scores.max()),
        mean_confidence=float(scores.mean()),
        window_count=len(run),
        # The first of equal maxima
        peak_frame=run[int(scores.argmax())][0],
    )
