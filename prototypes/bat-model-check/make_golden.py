"""Write the bat worker's golden fixtures from the original code.

Usage::

    uv run python make_golden.py --original-code DIR --pt-dir DIR --onnx-dir DIR \
        --recording XC1195920.wav --out ../../services/bats/src/silvasonic/bats/golden

Cuts the first 1.1 s of a CC0 reference recording, sample for sample, into a
FLAC file and records what the original produces for it: the authors'
``data384.py`` (librosa) gives the segment, their ``Net`` with checkpoint r1
(PyTorch) gives the logits. The worker's tests compare their own result with
these numbers, so the expected values never come from the code under test.
Only ``trigger_levels_db`` is the worker's own result, kept as a regression
value: the original has no trigger.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import onnxruntime as ort
import soundfile as sf
import torch
from original import load_data384, load_net, sha256

EXCERPT_S = 1.1
#: Fixed cells of the segment recorded exactly: (frame, mel bin).
CELLS = [(f, b) for f in (0, 1, 63, 128, 255, 256, 384, 510, 511) for b in (0, 1, 31, 64, 100, 126, 127)]


def main() -> None:
    """Write the excerpt and the golden values."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--original-code", type=Path, required=True)
    parser.add_argument("--pt-dir", type=Path, required=True)
    parser.add_argument("--onnx-dir", type=Path, required=True)
    parser.add_argument("--recording", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    samples, rate = sf.read(str(args.recording), dtype="int16")
    assert rate == 384_000 and samples.ndim == 1
    excerpt = samples[: int(EXCERPT_S * rate)]
    audio = args.out / "pipistrellus_pipistrellus_xc1195920_1100ms.flac"
    args.out.mkdir(parents=True, exist_ok=True)
    sf.write(str(audio), excerpt, rate, subtype="PCM_16", format="FLAC")
    back, _ = sf.read(str(audio), dtype="int16")
    assert np.array_equal(back, excerpt), "FLAC must hold the samples unchanged"

    data384 = load_data384(args.original_code)
    with np.errstate(all="ignore"):
        segments = data384.wav2spectrograms(str(audio))
    assert len(segments) == 1, len(segments)
    segment = segments[0]

    net = load_net(args.original_code, args.pt_dir / "model_v0.21_r1.pt")
    with torch.no_grad():
        pt_logits = net(torch.from_numpy(segment)[None, None]).numpy()[0]  # type: ignore[operator]
    onnx = args.onnx_dir / "bsgbat_v0.21_r1.onnx"
    session = ort.InferenceSession(str(onnx), providers=["CPUExecutionProvider"])
    onnx_logits = session.run(None, {session.get_inputs()[0].name: segment[None, None]})[0][0]

    import frontend

    mel = frontend.mel_power(back.astype(np.float32) / 32768.0)
    starts = frontend.window_starts(len(mel))
    levels = frontend.window_levels(frontend.frame_levels(mel, frontend.TRIGGER_MIN_FREQUENCY_HZ), starts)

    golden = {
        "about": (__doc__ or "").strip().splitlines()[0],
        "audio": {
            "file": audio.name,
            "sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
            "source": "xeno-canto XC1195920, Philippe Grange, first 1.1 s; catalogue entry XENOCANTO/BAT_REFERENCES",
            "licence": "CC0-1.0",
            "species": "Pipistrellus pipistrellus",
        },
        "original": {
            "data384_sha256": sha256(args.original_code / "data384.py"),
            "supervised_sha256": sha256(args.original_code / "supervised.py"),
            "checkpoint": "model_v0.21_r1.pt",
            "checkpoint_sha256": sha256(args.pt_dir / "model_v0.21_r1.pt"),
            "onnx_sha256": sha256(onnx),
        },
        "segment_start_frame": 0,
        "segment_bin_mean": [round(float(v), 7) for v in segment.mean(axis=0)],
        "segment_frame_mean": [round(float(v), 7) for v in segment.mean(axis=1)],
        "segment_cells": [[f, b, round(float(segment[f, b]), 7)] for f, b in CELLS],
        "logits_r1_pytorch": [round(float(v), 5) for v in pt_logits],
        "logits_r1_onnx_on_original_segment": [round(float(v), 5) for v in onnx_logits],
        "trigger_window_starts": [int(s) for s in starts],
        "trigger_levels_db": [round(float(v), 3) for v in levels],
    }
    (args.out / "golden_bsgbat_r1.json").write_text(json.dumps(golden, indent=1) + "\n")
    print(audio, audio.stat().st_size, "bytes")
    print("max |pytorch - onnx|", float(np.abs(pt_logits - onnx_logits).max()))
    print("trigger levels", golden["trigger_levels_db"], "starts", golden["trigger_window_starts"])


if __name__ == "__main__":
    main()
