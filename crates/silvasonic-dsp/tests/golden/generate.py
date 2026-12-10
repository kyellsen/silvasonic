"""Generate deterministic golden test values from the Python reference implementation.

Synthetic signals are constructed from closed-form formulas and a 64-bit LCG PRNG
so that Rust integration tests reconstruct the exact same float32 inputs without
committing large audio fixtures. The committed Pipistrellus reference FLAC is
included alongside the synthetic cases.

Run from the repository root::

    PYTHONDONTWRITEBYTECODE=1 \
        PYTHONPATH=$PWD/services/bats/src:$PWD/packages/core/src \
        python crates/silvasonic-dsp/tests/golden/generate.py
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from silvasonic.bats.spectrogram import (
    N_MELS,
    SAMPLE_RATE,
    WINDOW_FRAMES,
    FloatArray,
    mel_filterbank,
    mel_frequencies,
    mel_power,
    segment,
    window_starts,
)
from silvasonic.bats.trigger import (
    active_windows,
    averaged_floor,
    background,
    band_start,
    frame_levels,
    noise_floor,
    periodicity,
    plain_floor,
    window_levels,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
GOLDEN_FLAC = (
    REPO_ROOT
    / "services"
    / "bats"
    / "src"
    / "silvasonic"
    / "bats"
    / "golden"
    / "pipistrellus_pipistrellus_xc1195920_1100ms.flac"
)
OUTPUT_PATH = Path(__file__).resolve().parent / "cases.json"

DEFAULT_MIN_FREQUENCY_HZ = 15_000.0
DEFAULT_THRESHOLD_DB = 23.0

_LCG_MULT = 6364136223846793005
_LCG_INC = 1442695040888963407
_LCG_MASK = (1 << 64) - 1
_INV_2P31 = 1.0 / (1 << 31)


def lcg_noise(n_samples: int, seed: int, level: float) -> FloatArray:
    """Return uniform white noise in ``[-level, level)`` from a 64-bit LCG."""
    out = np.empty(n_samples, dtype=np.float32)
    state = seed & _LCG_MASK
    for i in range(n_samples):
        state = (state * _LCG_MULT + _LCG_INC) & _LCG_MASK
        u = (state >> 32) * _INV_2P31 - 1.0
        out[i] = np.float32(u * level)
    return out


def _hann(length: int) -> np.ndarray:
    """Return a symmetric Hann window in float64 (matching ``np.hanning``)."""
    idx = np.arange(length, dtype=np.float64)
    return 0.5 - 0.5 * np.cos(2.0 * math.pi * idx / float(length - 1))


def build_digital_silence() -> FloatArray:
    """1.5 s of exact digital silence."""
    return np.zeros(576_000, dtype=np.float32)


def build_zero_stretches_in_noise() -> FloatArray:
    """2.0 s of white noise with four 12 ms zero stretches (2.4% dropout)."""
    samples = lcg_noise(768_000, seed=2, level=0.017)
    for start in (76_800, 268_800, 460_800, 652_800):
        samples[start : start + 4_608] = np.float32(0.0)
    return samples


def build_white_noise() -> FloatArray:
    """2.0 s of stationary white noise."""
    return lcg_noise(768_000, seed=3, level=0.017)


def build_steady_40khz_carrier() -> FloatArray:
    """2.0 s of white noise plus a steady 40 kHz sine carrier."""
    samples = lcg_noise(768_000, seed=4, level=0.017)
    t = np.arange(len(samples), dtype=np.float64) / float(SAMPLE_RATE)
    samples += (0.1 * np.sin(2.0 * math.pi * 40_000.0 * t)).astype(np.float32)
    return samples


def build_pulse_train_100hz_37khz() -> FloatArray:
    """2.0 s of white noise plus a 100 Hz train of 4 ms Hann-windowed 37 kHz pulses."""
    samples = lcg_noise(768_000, seed=5, level=0.017)
    pulse_len = 1_536  # 4 ms
    t = np.arange(pulse_len, dtype=np.float64) / float(SAMPLE_RATE)
    pulse = (0.1 * np.sin(2.0 * math.pi * 37_000.0 * t) * _hann(pulse_len)).astype(np.float32)
    period = 3_840  # 10 ms (100 Hz)
    for start in range(0, len(samples) - pulse_len + 1, period):
        samples[start : start + pulse_len] += pulse
    return samples


def build_downward_sweeps_80_to_35khz() -> FloatArray:
    """3.5 s of low noise with ten 5 ms downward sweeps (80 to 35 kHz) at 10 per second."""
    samples = lcg_noise(1_344_000, seed=6, level=0.0008)
    pulse_len = 1_920  # 5 ms
    t = np.arange(pulse_len, dtype=np.float64) / float(SAMPLE_RATE)
    duration = pulse_len / float(SAMPLE_RATE)
    f0 = 80_000.0
    f1 = 35_000.0
    phase = 2.0 * math.pi * (f0 * t + 0.5 * (f1 - f0) / duration * t * t)
    sweep = (0.05 * np.sin(phase) * _hann(pulse_len)).astype(np.float32)
    first_start = 422_400  # 1.1 s
    period = 38_400  # 0.1 s (10 Hz)
    for k in range(10):
        start = first_start + k * period
        samples[start : start + pulse_len] += sweep
    return samples


def build_cf_call_80khz_90pct() -> FloatArray:
    """2.0 s of low noise plus an 80 kHz constant-frequency call filling 90% of the time."""
    samples = lcg_noise(768_000, seed=7, level=0.0008)
    idx = np.arange(len(samples), dtype=np.int64)
    t = idx.astype(np.float64) / float(SAMPLE_RATE)
    calling = (idx % 19_200) < 17_280  # 45 ms call in 50 ms period
    tone = (0.02 * np.sin(2.0 * math.pi * 80_000.0 * t)).astype(np.float32)
    samples[calling] += tone[calling]
    return samples


def build_burst_12khz_below_edge() -> FloatArray:
    """2.0 s of white noise plus three 10 ms bursts at 12 kHz (below the 15 kHz edge)."""
    samples = lcg_noise(768_000, seed=8, level=0.017)
    burst_len = 3_840  # 10 ms
    for start in (307_200, 345_600, 384_000):  # 0.8 s, 0.9 s, 1.0 s
        idx = np.arange(start, start + burst_len, dtype=np.float64)
        t = idx / float(SAMPLE_RATE)
        samples[start : start + burst_len] += (0.08 * np.sin(2.0 * math.pi * 12_000.0 * t)).astype(
            np.float32
        )
    return samples


def build_shorter_than_one_frame() -> FloatArray:
    """500 samples (< N_FFT and < HOP) of noise plus a 40 kHz tone."""
    samples = lcg_noise(500, seed=9, level=0.01)
    t = np.arange(len(samples), dtype=np.float64) / float(SAMPLE_RATE)
    samples += (0.05 * np.sin(2.0 * math.pi * 40_000.0 * t)).astype(np.float32)
    return samples


def _round_float(val: float, digits: int = 7) -> float:
    """Round a float deterministically, normalising negative zero."""
    rounded = round(float(val), digits)
    return 0.0 if rounded == 0.0 else rounded


def _sample_input_checks(samples: FloatArray) -> list[list[Any]]:
    """Select up to 8 deterministic sample indices for exact input verification."""
    n = len(samples)
    if n == 0:
        return []
    indices = sorted(
        {
            0,
            min(1, n - 1),
            min(7, n - 1),
            n // 4,
            n // 2,
            (3 * n) // 4,
            max(0, n - 2),
            n - 1,
        }
    )
    return [[idx, float(samples[idx])] for idx in indices]


def _sample_mel_cells(mel: FloatArray) -> list[list[Any]]:
    """Select deterministic grid cells plus top peak cells from a mel spectrogram."""
    n_frames, n_bins = mel.shape
    coords: set[tuple[int, int]] = set()
    frame_picks = sorted({0, n_frames // 4, n_frames // 2, (3 * n_frames) // 4, n_frames - 1})
    bin_picks = [0, 1, 15, 31, 63, 75, 100, 126, 127]
    for f in frame_picks:
        for b in bin_picks:
            coords.add((f, b))
    # Include the 12 strongest cells so peaks are always verified directly.
    flat = mel.ravel()
    top_k = min(12, flat.size)
    if top_k > 0:
        top_idx = np.argpartition(flat, flat.size - top_k)[flat.size - top_k :]
        for flat_i in sorted(int(x) for x in top_idx):
            coords.add((flat_i // n_bins, flat_i % n_bins))
    return [[f, b, float(mel[f, b])] for f, b in sorted(coords)]


def _sample_segment_cells(seg: FloatArray) -> list[list[Any]]:
    """Select deterministic cells from a normalised model segment."""
    frame_picks = [0, 1, 63, 128, 255, 256, 384, 510, WINDOW_FRAMES - 1]
    bin_picks = [0, 31, 64, 100, N_MELS - 1]
    return [
        [f, b, _round_float(float(seg[f, b]), 7)]
        for f in frame_picks
        for b in bin_picks
        if f < seg.shape[0] and b < seg.shape[1]
    ]


def _evaluate_case(
    name: str,
    samples: FloatArray,
    min_frequencies_hz: list[float],
) -> dict[str, Any]:
    """Run spectrogram and trigger on one signal and return its compact golden record."""
    mel = mel_power(samples)
    starts = window_starts(len(mel))
    seg = segment(mel, 0)

    trigger_records: list[dict[str, Any]] = []
    for min_hz in min_frequencies_hz:
        start_bin = band_start(min_hz)
        band = mel[:, start_bin:]
        floor, held = background(band)
        f_levels = frame_levels(mel, min_hz)
        w_levels = window_levels(f_levels, starts)
        active = active_windows(w_levels, DEFAULT_THRESHOLD_DB)
        trigger_records.append(
            {
                "min_frequency_hz": min_hz,
                "threshold_db": DEFAULT_THRESHOLD_DB,
                "band_start": start_bin,
                "background_floor": [float(v) for v in floor],
                "background_held": [float(v) for v in held],
                "frame_levels_db": [_round_float(float(v), 5) for v in f_levels],
                "window_levels_db": [_round_float(float(v), 6) for v in w_levels],
                "active_windows": active,
            }
        )

    peak_bin = int(np.argmax(mel.mean(axis=0)))
    peak_plain = float(plain_floor(mel)[peak_bin])
    peak_periodicity = periodicity(mel[:, peak_bin], peak_plain)
    mel_noise_floor = noise_floor(mel)
    mel_plain_floor = plain_floor(mel)
    mel_averaged_floor = averaged_floor(mel)

    return {
        "name": name,
        "n_samples": len(samples),
        "n_frames": int(mel.shape[0]),
        "input_checks": _sample_input_checks(samples),
        "mel_cells": _sample_mel_cells(mel),
        "window_starts": starts,
        "segment_start": 0,
        "segment_bin_mean": [_round_float(float(v), 7) for v in seg.mean(axis=0)],
        "segment_cells": _sample_segment_cells(seg),
        "peak_bin_periodicity": {
            "bin": peak_bin,
            "plain_floor": peak_plain,
            "periodicity": _round_float(peak_periodicity, 7),
        },
        "noise_floor_sample": [float(mel_noise_floor[b]) for b in (0, 31, 63, 95, 127)],
        "plain_floor_sample": [float(mel_plain_floor[b]) for b in (0, 31, 63, 95, 127)],
        "averaged_floor_sample": [float(mel_averaged_floor[b]) for b in (0, 31, 63, 95, 127)],
        "triggers": trigger_records,
    }


def _filterbank_checks() -> dict[str, Any]:
    """Return compact golden checks for the Slaney mel scale and filterbank."""
    fb = mel_filterbank()
    row_sums = [float(v) for v in fb.sum(axis=1)]
    sampled: list[list[Any]] = []
    for m in (0, 1, 15, 40, 75, 100, 126, 127):
        nz = np.flatnonzero(fb[m] > 0.0)
        for j in sorted({0, int(nz[0]), int(nz[len(nz) // 2]), int(nz[-1]), fb.shape[1] - 1}):
            sampled.append([m, j, float(fb[m, j])])
    return {
        "mel_frequencies_128": [float(v) for v in mel_frequencies(N_MELS)],
        "mel_edges_130": [float(v) for v in mel_frequencies(N_MELS + 2)],
        "row_sums": row_sums,
        "sampled_weights": sampled,
    }


def _read_flac_mono(path: Path) -> FloatArray:
    """Read a mono or multi-channel audio file at ``SAMPLE_RATE`` as float32."""
    with sf.SoundFile(str(path)) as audio:
        if audio.samplerate != SAMPLE_RATE:
            msg = f"{path.name} is at {audio.samplerate} Hz, expected {SAMPLE_RATE} Hz"
            raise ValueError(msg)
        data = np.asarray(audio.read(dtype="float32", always_2d=True), dtype=np.float32)
    return data[:, 0] if data.shape[1] == 1 else data.mean(axis=1)


def _format_json(obj: Any, indent: int = 0) -> str:
    """Format JSON deterministically with compact primitive lists."""
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        items = [f"{pad}  {json.dumps(k)}: {_format_json(v, indent + 2)}" for k, v in obj.items()]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(obj, list):
        if not obj:
            return "[]"
        if all(not isinstance(x, (dict, list)) for x in obj):
            return "[" + ", ".join(json.dumps(x) for x in obj) + "]"
        if all(
            isinstance(x, list) and all(not isinstance(y, (dict, list)) for y in x) for x in obj
        ):
            rows = [f"{pad}  [" + ", ".join(json.dumps(y) for y in row) + "]" for row in obj]
            return "[\n" + ",\n".join(rows) + f"\n{pad}]"
        items = [f"{pad}  {_format_json(x, indent + 2)}" for x in obj]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(obj)


def main() -> None:
    """Build all golden cases and write ``cases.json`` deterministically."""
    specs: list[tuple[str, FloatArray, list[float]]] = [
        ("digital_silence", build_digital_silence(), [DEFAULT_MIN_FREQUENCY_HZ]),
        ("zero_stretches_in_noise", build_zero_stretches_in_noise(), [DEFAULT_MIN_FREQUENCY_HZ]),
        ("white_noise", build_white_noise(), [DEFAULT_MIN_FREQUENCY_HZ]),
        ("steady_40khz_carrier", build_steady_40khz_carrier(), [DEFAULT_MIN_FREQUENCY_HZ]),
        ("pulse_train_100hz_37khz", build_pulse_train_100hz_37khz(), [DEFAULT_MIN_FREQUENCY_HZ]),
        (
            "downward_sweeps_80_to_35khz",
            build_downward_sweeps_80_to_35khz(),
            [DEFAULT_MIN_FREQUENCY_HZ],
        ),
        ("cf_call_80khz_90pct", build_cf_call_80khz_90pct(), [DEFAULT_MIN_FREQUENCY_HZ]),
        (
            "burst_12khz_below_edge",
            build_burst_12khz_below_edge(),
            [DEFAULT_MIN_FREQUENCY_HZ, 9_000.0],
        ),
        ("shorter_than_one_frame", build_shorter_than_one_frame(), [DEFAULT_MIN_FREQUENCY_HZ]),
        (
            "reference_pipistrellus_xc1195920",
            _read_flac_mono(GOLDEN_FLAC),
            [DEFAULT_MIN_FREQUENCY_HZ],
        ),
    ]

    payload = {
        "schema_version": 1,
        "sample_rate": SAMPLE_RATE,
        "filterbank": _filterbank_checks(),
        "cases": [_evaluate_case(name, samples, freqs) for name, samples, freqs in specs],
    }

    OUTPUT_PATH.write_text(_format_json(payload) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
