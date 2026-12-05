"""Compare the NumPy spectrogram with the original's, segment by segment.

Usage::

    uv run python check_frontend.py --original-code DIR --out results/frontend.json WAV...

For each file the original ``wav2spectrograms`` (librosa) yields its segments;
the NumPy front end computes the same windows from the same samples. Files
that are not at 384 kHz are resampled by librosa for both sides, as the
original does, so the comparison is of the spectrogram alone. Three synthetic
signals (noise, noise with sweeps, digital silence with one click) are always
added.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import frontend
import librosa
import numpy as np
import soundfile as sf
from original import load_data384


def synthetic(tmp: Path) -> list[Path]:
    """Three synthetic 384 kHz recordings of a few seconds."""
    rng = np.random.default_rng(20261205)
    sr = frontend.SAMPLE_RATE
    n = 3 * sr + 1234
    noise = (0.01 * rng.standard_normal(n)).astype(np.float32)

    sweeps = noise.copy()
    t = np.arange(int(0.004 * sr)) / sr
    for k in range(20):
        f0, f1 = 80_000.0, 35_000.0
        phase = 2 * np.pi * (f0 * t + (f1 - f0) * t**2 / (2 * t[-1]))
        start = int((0.1 + 0.14 * k) * sr)
        sweeps[start : start + len(t)] += (0.3 * np.hanning(len(t)) * np.sin(phase)).astype(
            np.float32
        )

    click = np.zeros(n, dtype=np.float32)
    click[sr] = 0.5

    paths = []
    for name, data in (("noise", noise), ("sweeps", sweeps), ("click", click)):
        path = tmp / f"synthetic_{name}.wav"
        sf.write(path, data, sr, subtype="PCM_16")
        paths.append(path)
    return paths


def compare(path: Path, data384: object) -> dict[str, object]:
    """Differences between the two front ends for one file."""
    with np.errstate(all="ignore"):
        reference = data384.wav2spectrograms(str(path))  # type: ignore[attr-defined]
    samples, _ = librosa.load(str(path), sr=frontend.SAMPLE_RATE, mono=True, res_type="kaiser_fast")
    mel = frontend.mel_power(samples)

    info = sf.info(str(path))
    if info.samplerate == frontend.SAMPLE_RATE and info.channels == 1:
        direct, _ = sf.read(str(path), dtype="float32")
        same_samples = bool(np.array_equal(direct, samples))
    else:
        same_samples = None

    reference_mel = librosa.feature.melspectrogram(
        y=samples,
        sr=frontend.SAMPLE_RATE,
        n_fft=frontend.N_FFT,
        hop_length=frontend.HOP,
        n_mels=frontend.N_MELS,
        fmin=frontend.F_MIN,
        fmax=frontend.F_MAX,
    ).T
    scale = float(np.max(reference_mel)) or 1.0
    mel_diff = float(np.max(np.abs(mel - reference_mel)) / scale)

    starts = frontend.original_window_starts(len(mel))
    assert len(starts) == len(reference), (len(starts), len(reference))
    worst = 0.0
    mean = 0.0
    nan_segments = 0
    for start, ref in zip(starts, reference, strict=True):
        if np.isnan(ref).any():
            nan_segments += 1
            continue
        diff = np.abs(frontend.segment(mel, start) - ref)
        worst = max(worst, float(diff.max()))
        mean += float(diff.mean())
    compared = len(starts) - nan_segments
    return {
        "file": path.name,
        "sample_rate_hz": info.samplerate,
        "duration_s": round(info.frames / info.samplerate, 3),
        "frames": len(mel),
        "segments": len(starts),
        "segments_nan_in_original": nan_segments,
        "soundfile_equals_librosa_samples": same_samples,
        "mel_power_max_abs_diff_rel_to_peak": mel_diff,
        "segment_max_abs_diff": worst,
        "segment_mean_abs_diff": mean / compared if compared else None,
    }


def main() -> None:
    """Run the comparison and write the report."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--original-code", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("wavs", nargs="*", type=Path)
    args = parser.parse_args()

    data384 = load_data384(args.original_code)

    # The mel edge frequencies the original publishes, to one decimal
    published = np.loadtxt(args.original_code / "mel128_freq9k_150k.txt")
    mel_table_diff = float(np.max(np.abs(frontend.mel_frequencies(128) - published)))
    filterbank_diff = float(
        np.max(
            np.abs(
                frontend.mel_filterbank()
                - librosa.filters.mel(
                    sr=frontend.SAMPLE_RATE,
                    n_fft=frontend.N_FFT,
                    n_mels=frontend.N_MELS,
                    fmin=frontend.F_MIN,
                    fmax=frontend.F_MAX,
                )
            )
        )
    )

    with tempfile.TemporaryDirectory() as tmp:
        files = [*synthetic(Path(tmp)), *args.wavs]
        rows = [compare(path, data384) for path in files]

    report = {
        "librosa": librosa.__version__,
        "numpy": np.__version__,
        "mel_table_max_abs_diff_hz": mel_table_diff,
        "filterbank_max_abs_diff": filterbank_diff,
        "files": rows,
        "segment_max_abs_diff_overall": max(row["segment_max_abs_diff"] for row in rows),  # type: ignore[type-var]
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "files"}, indent=2))
    for row in rows:
        print(
            f"{row['file']}: {row['segments']} segments, max |diff| "
            f"{row['segment_max_abs_diff']:.2e}, mel {row['mel_power_max_abs_diff_rel_to_peak']:.2e}"
        )


if __name__ == "__main__":
    main()
