"""Run one BirdNET model over FLAC/WAV files inside the worker's image: the probe of a measurement.

``scripts/measure_birdnet_models.py`` starts it in a one-off container of
``localhost/silvasonic_birdnet`` with this file mounted, beside the running
station and with no database: the results go to a JSON file, the station's
database is never touched.  It loads the model as the worker does (pinned
files, label table, range model), analyses every file in 3 s windows at the
model's rate, keeps each window's classes at 0.25 or more that the range
model allows at the station's place and in the recording's week, and
reports its own peak memory.

Usage (in the container):
    python /probe/birdnet_model_probe.py MODEL_KEY /audio /out/MODEL_KEY.json --lat 54.3 --lon 10.1
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from silvasonic.birdnet.engine import allowed_classes, load_engine, load_range_model, resample
from silvasonic.birdnet.labels import read_label_table
from silvasonic.birdnet.models import PINNED, verify_files
from silvasonic.birdnet.service import MODEL_DIR, birdnet_week

#: Detections below this are not kept; the evaluation counts at 0.25 and 0.5.
KEEP = 0.25
AUDIO_SUFFIXES = frozenset({".flac", ".wav"})
STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_")


def find_audio_files(audio_dir: Path) -> list[Path]:
    """Return all supported audio segment files (``.flac``, ``.wav``) sorted by path."""
    return sorted(
        path
        for path in audio_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in AUDIO_SUFFIXES
    )


def recorded_at(path: Path) -> datetime:
    """When a segment began, from its name; its mtime where the name has no stamp."""
    match = STAMP_RE.match(path.name)
    if match:
        return datetime.strptime(match[1], "%Y-%m-%dT%H-%M-%SZ").replace(tzinfo=UTC)
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def window_starts(n_samples: int, window: int) -> list[int]:
    """Starts of 3 s windows without overlap, the last aligned to the end, as the worker does."""
    if n_samples <= window:
        return [0]
    starts = list(range(0, n_samples - window + 1, window))
    if starts[-1] + window < n_samples:
        starts.append(n_samples - window)
    return starts


def vm_hwm_mib() -> float:
    """The process's peak resident memory."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) / 1024
    return 0.0


def main() -> int:
    """Analyse the files and write the result."""
    parser = argparse.ArgumentParser(description="Run one BirdNET model over FLAC or WAV files.")
    parser.add_argument("model", choices=sorted(PINNED))
    parser.add_argument("audio", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--lon", type=float, required=True)
    parser.add_argument("--threads", type=int, default=1)
    args = parser.parse_args()

    model = PINNED[args.model]
    started = time.monotonic()
    verify_files(model, MODEL_DIR)
    table = read_label_table(model, MODEL_DIR)
    engine = load_engine(model, MODEL_DIR, args.threads)
    load_s = time.monotonic() - started
    load_hwm = vm_hwm_mib()

    files = find_audio_files(args.audio)
    masks: dict[int, np.ndarray] = {}
    detections: list[dict[str, Any]] = []
    audio_s = analysis_s = 0.0
    windows = 0
    for path in files:
        audio, rate = sf.read(path, dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)
        audio_s += len(audio) / rate
        week = birdnet_week(recorded_at(path))
        if week not in masks:
            geo = load_range_model(model, MODEL_DIR)
            masks[week] = allowed_classes(
                geo.probabilities(args.lat, args.lon, week), table.geo_index
            )
            del geo
        t0 = time.monotonic()
        heard = resample(audio, rate, engine.sample_rate_hz)
        for start in window_starts(len(heard), engine.window_samples):
            window = heard[start : start + engine.window_samples]
            if len(window) < engine.window_samples:
                window = np.pad(window, (0, engine.window_samples - len(window)))
            scores = engine.scores(window, 1.0)
            windows += 1
            for index in np.flatnonzero((scores >= KEEP) & masks[week]):
                label = table.labels[index]
                detections.append(
                    {
                        "file": str(path.relative_to(args.audio)),
                        "offset_s": round(start / engine.sample_rate_hz, 2),
                        "scientific_name": label.scientific_name,
                        "common_name_de": label.common_names.get("de", ""),
                        "confidence": round(float(scores[index]), 4),
                    }
                )
        analysis_s += time.monotonic() - t0

    result = {
        "model": args.model,
        "classes": len(table.labels),
        "files": len(files),
        "windows": windows,
        "audio_s": round(audio_s, 1),
        "analysis_s": round(analysis_s, 1),
        "load_s": round(load_s, 1),
        "vm_hwm_after_load_mib": round(load_hwm, 1),
        "vm_hwm_mib": round(vm_hwm_mib(), 1),
        "detections": detections,
    }
    args.out.write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
