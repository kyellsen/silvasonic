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
rain, a click) is the model's to reject as ``Background``; what it drops is
never seen by the model and, where a microphone releases silent files, not
archived, so it errs towards letting through.

What it does refuse is electronics. A steady carrier is its own floor. So
is a train of short pulses repeated faster than a bat calls: switching
power supplies, LED drivers and displays near a microphone emit pulses of 2
to 6 ms at 60 to 240 Hz, 100 Hz from the mains. In a quiet room beside the
first station such a train at 37 kHz made every window active, and the
model named it *Pipistrellus kuhlii* (2026-12-05). Between its pulses the
train leaves the band at the microphone's own noise, so a quantile of the
plain power lands in the gaps and every pulse rises 20 dB above it.
Averaged over :data:`FLOOR_BLOCK_FRAMES` the train is as steady as a
carrier, while a bat calling up to about 15 times a second leaves more than
a quarter of those blocks free; a feeding buzz is too short to raise the
floor of a whole recording. A horseshoe bat's constant-frequency call lasts
20 to 60 ms and fills half of the time: a cell that stays above the plain
floor for :data:`SUSTAINED_FRAMES` counts against that floor, so a long call
is not swallowed by an average it raises itself. That holds up to about
70 % of a recording's time. A constant-frequency call that fills more
leaves the plain quartile no gaps, so it sets the plain floor as well: calls
20 dB above the noise then rise about 12 dB above it.

The threshold is a comparison at the very end. The level itself does not
depend on it, so the level stored with a recording tells what any other
threshold would have decided. The entry names the rule the level was
computed with (``TRIGGER_RULE`` in ``silvasonic.core.schemas.bats``, 2 for
this one); a change to how the level is computed raises it.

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
#: Frames the power is averaged over before the quantile is taken: 40 ms.
#: A pulse train with a period up to about 20 ms (50 Hz) is steady at this
#: scale; a bat calling 15 times a second leaves more than a quarter of the
#: blocks without a call. For stationary noise the averaged floor lies near
#: the mean power, about 5 dB above the plain quartile in the narrowest bins.
FLOOR_BLOCK_FRAMES = 20
#: Frames, 16 ms, a cell must stay above the plain quartile of its bin for
#: that excess to count: longer than the electronic pulses seen (2 to 6 ms),
#: shorter than a horseshoe bat's constant-frequency call.
SUSTAINED_FRAMES = 8
#: A frame's level is the excess over the noise floor that at least this many
#: of its cells reach. The mel filters overlap, so a pure tone lights two
#: bins; a constant-frequency call is no more.
MIN_BINS = 2
#: A window's level is the level that at least this many of its frames reach.
MIN_FRAMES = 2
#: Level of a frame without any power, in place of minus infinity.
LEVEL_FLOOR_DB = -120.0
#: The same as a power ratio, the smallest excess a cell can have.
_RATIO_FLOOR = np.float32(10.0 ** (LEVEL_FLOOR_DB / 10.0))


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
    """Return each mel bin's plain noise floor: a low quantile of its power over time."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(FLOOR_QUANTILE * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def averaged_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's noise floor after averaging over ``FLOOR_BLOCK_FRAMES``.

    The low quantile of the bin's power averaged over every run of
    ``FLOOR_BLOCK_FRAMES`` frames (all frames, if there are fewer): a train
    of short pulses becomes its own floor, as a steady carrier does.
    """
    n_frames, n_bins = mel.shape
    block = min(FLOOR_BLOCK_FRAMES, n_frames)
    floor = np.empty(n_bins, dtype=np.float32)
    for b in range(n_bins):
        # Running sums in double precision, one bin at a time: memory stays
        # at one column, and the sums are the same on every machine.
        sums = np.cumsum(mel[:, b], dtype=np.float64)
        sums[block:] = sums[block:] - sums[:-block]
        runs = sums[block - 1 :]
        k = int(FLOOR_QUANTILE * (len(runs) - 1))
        floor[b] = np.partition(runs, k)[k] / block
    return floor


def _sustained(ratio: FloatArray, frames: int) -> FloatArray:
    """Per bin, the excess each cell keeps for ``frames`` frames in a row.

    A morphological opening along time: for every cell, the largest of the
    minima over the runs of ``frames`` frames that contain it. A pulse shorter
    than ``frames`` sinks to its surroundings; a call that lasts keeps its
    excess. Fewer frames than that: no cell is sustained.
    """
    n_frames = len(ratio)
    if n_frames < frames:
        return np.zeros_like(ratio)
    runs = n_frames - frames + 1
    minima = ratio[:runs].copy()
    for shift in range(1, frames):
        np.minimum(minima, ratio[shift : shift + runs], out=minima)
    kept = np.zeros_like(ratio)
    for shift in range(frames):
        np.maximum(kept[shift : shift + runs], minima, out=kept[shift : shift + runs])
    return kept


def frame_levels(mel: FloatArray, min_frequency_hz: float) -> FloatArray:
    """Return for each frame how far it rises above the noise floor.

    A cell's excess is its power over the bin's averaged floor
    (:func:`averaged_floor`), or over the plain floor (:func:`noise_floor`)
    where it stays above that for ``SUSTAINED_FRAMES``, whichever is larger.

    Args:
        mel: Mel power of the recording, shape ``(frames, mel bins)``.
        min_frequency_hz: Lower edge of the trigger's band; mel bins below it
            are not looked at.

    Returns:
        One level per frame in decibels: the excess that at least
        ``MIN_BINS`` cells of the frame reach.
    """
    band = mel[:, band_start(min_frequency_hz) :]
    if len(band) == 0:
        return np.empty(0, dtype=np.float32)
    sustained = _sustained(band / np.maximum(noise_floor(band), LOG_FLOOR), SUSTAINED_FRAMES)
    ratio = band / np.maximum(averaged_floor(band), LOG_FLOOR)
    np.maximum(ratio, sustained, out=ratio)
    del sustained
    k = ratio.shape[1] - MIN_BINS
    reached = np.partition(ratio, k, axis=1)[:, k]
    levels = 10.0 * np.log10(np.maximum(reached, _RATIO_FLOOR))
    # The floor is set, not computed: log10 is not correctly rounded in every
    # SIMD kernel, and numpy's AVX-512 one returns -120.00001 for it.
    levels[reached <= _RATIO_FLOOR] = LEVEL_FLOOR_DB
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
