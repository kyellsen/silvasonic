"""The activity trigger: which analysis windows hold ultrasonic energy at all.

Most ultrasonic recordings hold no bat. The trigger looks at the spectrogram
the model would get anyway and gives every analysis window a level: by how
many decibels the window rises above the background of each mel bin. A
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

**The background of a bin** is a low quantile of its power over the
recording, the plain floor (:func:`plain_floor`): calls are short, so the
lower quartile lies between them. Frames of digital silence, where the
stream held zeros, are no part of it (:func:`sounding`). Two kinds of sound
are there all the time and still not a bat, and only these two may become a
bin's background:

- *A steady tone* (a carrier) is its own plain floor.
- *A train of short pulses repeated faster than a bat calls*: switching
  power supplies, LED drivers and displays repeat pulses of a few
  milliseconds 50 to 250 times a second, 100 Hz from the mains. In a quiet
  room beside the first station such a train at 37 kHz made every window
  active, and the model named it *Pipistrellus kuhlii* (2026-12-05). The
  plain floor lies in the gaps of the train. Averaged over
  :data:`FLOOR_BLOCK_FRAMES` the train is as steady as a carrier
  (:func:`averaged_floor`).

Everything else that fills a bin must not become its background, and two
bounds keep it from doing so:

- *The averaged floor* lies at most :data:`AVERAGED_RISE_DB` above the plain
  floor. For noise it lies about 5 dB above it, for the room's electronics
  at most 7.3 dB; a crowd of bats calling 60 to 90 times a second raises it
  by their own level, 15 to 45 dB. Only in a bin whose power repeats with a
  period of 4 to 20 ms (:func:`periodicity`), a pulse train, may it rise
  further: there it is the train's level, however loud the train is.
- *The plain floor* lies at most :data:`GAP_RISE_DB` above the quietest
  :data:`GAP_QUANTILE` of the bin's frames. A horseshoe bat's
  constant-frequency call can fill nine tenths of the time, and its lower
  quartile then lies in the call; its gaps do not. A steady tone leaves no
  gaps and stays its own floor.

A cell's excess is its power over the bounded averaged floor, or over the
plain floor where it stays above that for :data:`SUSTAINED_FRAMES` (a long
call in a bin it fills, a horseshoe bat's), whichever is larger. In a bin
that is a pulse train the train is the background of such cells too: near
250 Hz the frames, 500 a second, sample a train at their Nyquist rate, and
for long stretches every frame holds part of a pulse, as during a call.

**What it cannot see**, stated so that nobody relies on it:

- Gaps shorter than about 4 ms: the spectrogram's frames (2 ms apart, 2.7 ms
  long) do not resolve them. A constant-frequency call that leaves only such
  gaps is its own floor.
- Calls repeated at a fixed rate of 50 to 250 a second through most of a
  recording are a pulse train to it. A bat does that only in a feeding
  buzz, which lasts less than a second; a buzz within a pass leaves the
  pass active.
- A long call in a bin that a pulse train fills counts only by how far it
  rises above the train.

**What it lets through**, for the model to reject as ``Background``:

- Pulse trains slower than 50 Hz: a bat calls at that rate. Ultrasonic
  distance and motion sensors ping 10 to 40 times a second.
- A pulse train that runs for less than about three quarters of a
  recording: it is not the background of a recording it is mostly absent
  from. A device switching on or off within a segment makes that segment
  active.

**The level is often an absolute one.** A floor below the model's log
offset :data:`~silvasonic.bats.spectrogram.LOG_FLOOR` (1e-6) is raised to
it, which is what the model can see after ``log10(power + 1e-6)``. In the 40
recordings of the first station's microphone in a quiet room, every bin
above about 52 kHz lies there, and the bins between 15 and 52 kHz lie above
it. Where a bin lies there, the level is the power over 1e-6: it follows the
microphone's gain, and a threshold raised by some decibels costs as many
decibels of absolute sensitivity. Where it lies above, a call filling most
of the time loses up to :data:`GAP_RISE_DB` to the plain floor's bound: a
constant-frequency call filling four fifths of the time at ten times the
amplitude of the noise reaches 22.8 dB, three times louder 32.3 dB. The
European bats that call
like that, horseshoe bats, call at 80 to 115 kHz, where the quiet room's
bins lie below the offset; how far wind and rain raise them outdoors is not
measured yet.

The threshold is a comparison at the very end. The level itself does not
depend on it, so the level stored with a recording tells what any other
threshold would have decided. The entry names the rule the level was
computed with (``TRIGGER_RULE`` in ``silvasonic.core.schemas.bats``, 3 for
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

#: The plain floor of a mel bin is this quantile of its power over the
#: recording. Calls are short, so a low quantile is the background, a steady
#: tone included; a quarter rather than the median, so that a horseshoe bat
#: calling more than half of the time does not become its own floor.
FLOOR_QUANTILE = 0.25
#: The quietest frames of a bin, the gaps a call leaves: this quantile of
#: its power over the recording's sounding frames (:func:`sounding`).
GAP_QUANTILE = 0.02
#: Decibels the plain floor may lie above the gaps (:data:`GAP_QUANTILE`).
#: A call filling most of the time lies its own level above its gaps; above
#: the model's log offset it loses this much to the bound, below it the
#: offset holds its floor. Noise has its lower quartile up to 12.6 dB above
#: its gaps in the narrowest bins (one FFT bin's power is exponential,
#: 11.5 dB in the limit), the 40 recordings of the quiet room up to 13.1 dB:
#: the bound lowers their floor by about a decibel at most. At 8 dB a
#: filling call would keep 4 dB more, but a pulse train near 230 Hz at full
#: scale would then make every window active.
GAP_RISE_DB = 12.0
#: Frames the power is averaged over for the averaged floor: 40 ms. A pulse
#: train with a period up to 20 ms (50 Hz) is steady at this scale. For
#: stationary noise the averaged floor lies near the mean power, about 5 dB
#: above the plain floor in the narrowest bins.
FLOOR_BLOCK_FRAMES = 20
#: Decibels the averaged floor may lie above the plain floor outside a
#: periodic bin. Noise reaches 5 dB, the 40 recordings of the quiet room
#: 7.3 dB; a crowd of bats raises it by their level, 15 dB and more. The
#: bound is a minimum, not a switch: beyond it a floor simply stops rising.
AVERAGED_RISE_DB = 8.0
#: Lags, in frames of 2 ms, at which a bin's power is checked for repetition:
#: periods of 4 to 20 ms, pulse trains of 50 to 250 Hz.
PERIOD_FRAMES = (2, 10)
#: A bin is periodic when the autocorrelation of its power envelope has a
#: peak at least this high at one of those lags. Pulse trains 20 dB above
#: the noise reach 0.5 to 1.0; bat references, crowds of bats and
#: constant-frequency calls with gaps of 5 ms and more stay below 0.4.
PERIODICITY_MIN = 0.5
#: Frames, 16 ms, a cell must stay above the plain floor of its bin for that
#: excess to count: longer than the electronic pulses seen (2 to 6 ms),
#: shorter than a horseshoe bat's constant-frequency call.
SUSTAINED_FRAMES = 8
#: A frame's level is the excess over the floor that at least this many of
#: its cells reach. The mel filters overlap, so a pure tone lights two bins;
#: a constant-frequency call is no more.
MIN_BINS = 2
#: A window's level is the level that at least this many of its frames reach.
MIN_FRAMES = 2
#: Level of a frame without any power, in place of minus infinity.
LEVEL_FLOOR_DB = -120.0
#: The same as a power ratio, the smallest excess a cell can have.
_RATIO_FLOOR = np.float32(10.0 ** (LEVEL_FLOOR_DB / 10.0))
#: A frame whose bins all hold less power than this is digital silence:
#: zeros, or a constant, where the stream had no samples. It is no part of
#: any background (:func:`sounding`). Noise at the least significant bit of
#: 16-bit audio gives every frame 3e-10 at least.
SILENT_POWER = 1e-20
#: Smallest power the envelope of :func:`periodicity` takes, so that a bin
#: of digital silence has a logarithm.
_ENVELOPE_FLOOR = SILENT_POWER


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


def _quantile(mel: FloatArray, quantile: float) -> FloatArray:
    """Return each mel bin's power at that quantile over time."""
    by_bin = np.ascontiguousarray(mel.T)
    k = int(quantile * (by_bin.shape[1] - 1))
    return np.partition(by_bin, k, axis=1)[:, k]


def noise_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's lower quartile of power over time (``FLOOR_QUANTILE``)."""
    return _quantile(mel, FLOOR_QUANTILE)


def plain_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's plain floor.

    Its lower quartile (:func:`noise_floor`), but at most ``GAP_RISE_DB``
    above its quietest frames (``GAP_QUANTILE``): a call that fills most of
    the time but leaves gaps is not its own floor.
    """
    bound = _quantile(mel, GAP_QUANTILE) * np.float32(10.0 ** (GAP_RISE_DB / 10.0))
    return np.minimum(noise_floor(mel), bound)


def averaged_floor(mel: FloatArray) -> FloatArray:
    """Return each mel bin's floor after averaging over ``FLOOR_BLOCK_FRAMES``.

    The lower quartile of the bin's power averaged over every run of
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


def periodicity(column: FloatArray, floor: float) -> float:
    """Return how strongly a bin's power repeats with a period of 4 to 20 ms.

    The envelope is the logarithm of the power, raised to the bin's plain
    floor so that the noise in the gaps does not count, minus its mean over
    the ``FLOOR_BLOCK_FRAMES + 1`` frames centred on each (42 ms). The
    result is the highest peak of the
    envelope's normalised autocorrelation at a lag within ``PERIOD_FRAMES``;
    -1 where there is none.

    Args:
        column: Power of one mel bin over time.
        floor: The bin's plain floor.

    Returns:
        A value up to 1; a strict pulse train comes close to 1.
    """
    lo, hi = PERIOD_FRAMES
    n = len(column)
    if n < 2 * (hi + 1):
        return -1.0
    envelope = np.log10(np.maximum(column, max(float(floor), _ENVELOPE_FLOOR)), dtype=np.float64)
    sums = np.concatenate(([0.0], np.cumsum(envelope)))
    half = FLOOR_BLOCK_FRAMES // 2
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


def sounding(mel: FloatArray) -> FloatArray:
    """Return the frames that are not digital silence (``SILENT_POWER``).

    All of them where none is: a recording of zeros has nothing else.
    """
    heard = mel.max(axis=1, initial=0.0) >= SILENT_POWER
    return mel[heard] if np.any(heard) else mel


def background(mel: FloatArray) -> tuple[FloatArray, FloatArray]:
    """Return each mel bin's floor and its floor for sustained cells, raised to ``LOG_FLOOR``.

    Both come from the frames that are not digital silence (:func:`sounding`).
    The floor is the averaged floor, at most ``AVERAGED_RISE_DB`` above the
    plain floor unless the bin's power repeats like a pulse train
    (:func:`periodicity` reaches ``PERIODICITY_MIN``). Whether it does is only
    asked where the bound would lower the floor.

    The floor for sustained cells is the plain floor, but in a bin that is a
    pulse train the train's own floor: near 250 Hz a train is sampled at the
    frames' Nyquist rate, and for long stretches every frame holds part of a
    pulse, as a long call would.
    """
    heard = sounding(mel)
    plain = plain_floor(heard)
    averaged = averaged_floor(heard)
    floor = np.minimum(averaged, plain * np.float32(10.0 ** (AVERAGED_RISE_DB / 10.0)))
    held = plain.copy()
    for b in np.flatnonzero(floor < averaged):
        if periodicity(heard[:, b], float(plain[b])) >= PERIODICITY_MIN:
            floor[b] = held[b] = averaged[b]
    return (
        np.maximum(floor, LOG_FLOOR).astype(np.float32),
        np.maximum(held, LOG_FLOOR).astype(np.float32),
    )


def frame_levels(mel: FloatArray, min_frequency_hz: float) -> FloatArray:
    """Return for each frame how far it rises above the background.

    A cell's excess is its power over the bin's floor (:func:`background`),
    or over the plain floor where it stays above that for
    ``SUSTAINED_FRAMES``, whichever is larger.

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
    floor, held = background(band)
    sustained = _sustained(band / held, SUSTAINED_FRAMES)
    ratio = band / floor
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
