"""Score each checkpoint and the ensemble on reference recordings of known species.

Usage::

    uv run python evaluate.py --onnx-dir DIR --refs refs.json --refs-dir DIR \
        --out /var/tmp/silvasonic-bat-model-check/evaluation.json \
        --summary results/evaluation_summary.json

``refs.json`` lists the recordings: ``{"file": ..., "species": ...}`` with the
scientific name, or ``null`` for a recording without bats. A species the model
does not know is scored as such: whatever the model reports for it is wrong.

A recording counts as a detection of a species when at least one window's
probability for it reaches the threshold (0.5, the original's default). The
ensemble is the mean of the six checkpoints' logits. The activity trigger is
scored beside the model: a window it would drop although a checkpoint detects
a species there is a loss.

The trigger's two settings are measured here, not guessed. Every window has a
level (decibels above the background of each mel bin); the report holds the
level of each recording's strongest window and of its weakest window with a
species, and counts for a row of thresholds and band edges how many windows
would trigger and how many windows with a species would be dropped.

``--out`` gets the whole report, with every recording's values; it stays
outside the repository. ``--summary`` gets the report without them: the
totals of the trigger and of each checkpoint.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import frontend
import librosa
import numpy as np
import soundfile as sf
from model import BACKGROUND, LABELS, MEMBERS, logits, open_session, sigmoid

THRESHOLD = 0.5
#: Trigger thresholds to compare, in dB above the background.
TRIGGER_THRESHOLDS_DB = (10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 22.0, 25.0, 30.0)
#: Lower band edges of the trigger to compare. WURB-2026 starts at 17 kHz.
TRIGGER_BAND_EDGES_HZ = (9_000.0, 12_000.0, 15_000.0, 17_000.0, 20_000.0)


def load(path: Path) -> tuple[np.ndarray, int]:
    """Mono float32 at 384 kHz; resampled as the original does when needed."""
    info = sf.info(str(path))
    if info.samplerate == frontend.SAMPLE_RATE:
        samples, _ = sf.read(str(path), dtype="float32", always_2d=True)
        return samples.mean(axis=1), info.samplerate
    samples, _ = librosa.load(
        str(path), sr=frontend.SAMPLE_RATE, mono=True, res_type="kaiser_fast"
    )
    return samples, info.samplerate


def summarise(probabilities: np.ndarray, species: str | None) -> dict[str, object]:
    """What one configuration reports for one recording."""
    peak = probabilities.max(axis=0)
    peak[BACKGROUND] = 0.0
    detected = sorted(LABELS[i] for i in np.flatnonzero(peak >= THRESHOLD))
    top = LABELS[int(peak.argmax())]
    known = species in LABELS
    return {
        "detected": detected,
        "top": top,
        "top_probability": round(float(peak.max()), 4),
        "expected_probability": round(float(peak[LABELS.index(species)]), 4) if known else None,
        "expected_detected": (species in detected) if known else None,
        "top_is_expected": bool(top == species and peak.max() >= THRESHOLD) if known else None,
        "other_species": [name for name in detected if name != species],
        "positive_windows": int((probabilities[:, :BACKGROUND] >= THRESHOLD).any(axis=1).sum()),
    }


def main() -> None:
    """Run the evaluation and write the report."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--onnx-dir", type=Path, required=True)
    parser.add_argument("--refs", type=Path, required=True)
    parser.add_argument("--refs-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()

    refs = json.loads(args.refs.read_text())
    sessions = [open_session(args.onnx_dir / member, args.threads) for member in MEMBERS]
    configurations = [*(m.removesuffix(".onnx").split("_")[-1] for m in MEMBERS), "ensemble"]

    rows = []
    for ref in refs:
        path = args.refs_dir / ref["file"]
        samples, rate = load(path)
        mel = frontend.mel_power(samples)
        starts = frontend.window_starts(len(mel))
        segments = np.stack([frontend.segment(mel, start) for start in starts])
        levels_by_edge = {
            edge: np.array(frontend.window_levels(frontend.frame_levels(mel, edge), starts))
            for edge in TRIGGER_BAND_EDGES_HZ
        }
        levels = levels_by_edge[frontend.TRIGGER_MIN_FREQUENCY_HZ]
        triggered = levels >= frontend.TRIGGER_THRESHOLD_DB

        member_logits = np.stack([logits(session, segments) for session in sessions])
        by_configuration = {
            name: sigmoid(member_logits[i]) for i, name in enumerate(configurations[:-1])
        }
        by_configuration["ensemble"] = sigmoid(member_logits.mean(axis=0))

        positive_anywhere = np.zeros(len(starts), dtype=bool)
        for probabilities in by_configuration.values():
            positive_anywhere |= (probabilities[:, :BACKGROUND] >= THRESHOLD).any(axis=1)

        rows.append(
            {
                "file": ref["file"],
                "species": ref["species"],
                "in_model": ref["species"] in LABELS,
                "sample_rate_hz": rate,
                "duration_s": round(len(samples) / frontend.SAMPLE_RATE, 2),
                "windows": len(starts),
                "windows_triggered": int(triggered.sum()),
                "positive_windows_dropped_by_trigger": int((positive_anywhere & ~triggered).sum()),
                "activity_db": round(float(levels.max()), 1),
                "weakest_positive_window_db": (
                    round(float(levels[positive_anywhere].min()), 1)
                    if positive_anywhere.any()
                    else None
                ),
                "positive_windows": int(positive_anywhere.sum()),
                "trigger_sweep": [
                    {
                        "min_frequency_hz": edge,
                        "threshold_db": threshold,
                        "windows_triggered": int((edge_levels >= threshold).sum()),
                        "positive_windows_dropped": int(
                            (positive_anywhere & (edge_levels < threshold)).sum()
                        ),
                    }
                    for edge, edge_levels in levels_by_edge.items()
                    for threshold in TRIGGER_THRESHOLDS_DB
                ],
                "results": {
                    name: summarise(probabilities, ref["species"])
                    for name, probabilities in by_configuration.items()
                },
            }
        )
        ensemble = rows[-1]["results"]["ensemble"]
        print(
            f"{ref['file']}: expected {ref['species']}, ensemble top {ensemble['top']} "
            f"({ensemble['top_probability']}), detected {ensemble['detected']}, "
            f"windows {int(triggered.sum())}/{len(starts)} triggered"
        )

    summary = {}
    for name in configurations:
        known = [row["results"][name] for row in rows if row["in_model"]]
        unknown = [row["results"][name] for row in rows if row["species"] and not row["in_model"]]
        empty = [row["results"][name] for row in rows if row["species"] is None]
        summary[name] = {
            "known_recordings": len(known),
            "expected_detected": sum(bool(r["expected_detected"]) for r in known),
            "top_is_expected": sum(bool(r["top_is_expected"]) for r in known),
            "known_with_other_species": sum(bool(r["other_species"]) for r in known),
            "unknown_recordings": len(unknown),
            "unknown_reported_as_a_species": sum(bool(r["detected"]) for r in unknown),
            "empty_recordings": len(empty),
            "empty_with_a_detection": sum(bool(r["detected"]) for r in empty),
        }
        print(name, summary[name])

    report = {
        "threshold": THRESHOLD,
        "trigger": {
            "threshold_db": frontend.TRIGGER_THRESHOLD_DB,
            "min_frequency_hz": frontend.TRIGGER_MIN_FREQUENCY_HZ,
            "min_bins": frontend.TRIGGER_MIN_BINS,
            "min_frames": frontend.TRIGGER_MIN_FRAMES,
            "windows": sum(row["windows"] for row in rows),
            "windows_triggered": sum(row["windows_triggered"] for row in rows),
            "positive_windows": sum(row["positive_windows"] for row in rows),
            "positive_windows_dropped": sum(
                row["positive_windows_dropped_by_trigger"] for row in rows
            ),
            "sweep": [
                {
                    "min_frequency_hz": edge,
                    "threshold_db": threshold,
                    "windows_triggered": sum(
                        cell["windows_triggered"]
                        for row in rows
                        for cell in row["trigger_sweep"]
                        if (cell["min_frequency_hz"], cell["threshold_db"]) == (edge, threshold)
                    ),
                    "positive_windows_dropped": sum(
                        cell["positive_windows_dropped"]
                        for row in rows
                        for cell in row["trigger_sweep"]
                        if (cell["min_frequency_hz"], cell["threshold_db"]) == (edge, threshold)
                    ),
                }
                for edge in TRIGGER_BAND_EDGES_HZ
                for threshold in TRIGGER_THRESHOLDS_DB
            ],
        },
        "summary": summary,
        "recordings": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    if args.summary:
        totals = {key: value for key, value in report.items() if key != "recordings"}
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(json.dumps(totals, indent=2) + "\n")


if __name__ == "__main__":
    main()
