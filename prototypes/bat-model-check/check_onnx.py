"""Compare the ONNX conversion with the original PyTorch checkpoints.

Usage::

    uv run python check_onnx.py --original-code DIR --pt-dir DIR --onnx-dir DIR \
        --out results/onnx.json WAV...

For each of the six checkpoints the original ``Net`` (PyTorch, weights from
``model_v0.21_r<i>.pt``) and the ONNX file (ONNX Runtime) get the same input:
the segments the original front end yields for the reference recordings, plus
random noise. Reported per checkpoint: the SHA-256 of both files, the largest
difference between the logits, and whether any decision (logit > 0, the
original's default threshold) or any top class differs.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import onnxruntime as ort
import torch
from model import LABELS, MEMBERS, logits, open_session
from original import load_data384, load_net, sha256


def torch_logits(net: object, segments: np.ndarray) -> np.ndarray:
    """Logits of the original network, one segment at a time as ``classify1_cpu`` does."""
    out = np.empty((len(segments), len(LABELS)), dtype=np.float32)
    with torch.no_grad():
        for i, seg in enumerate(segments):
            out[i] = net(torch.from_numpy(seg)[None, None]).numpy()  # type: ignore[operator]
    return out


def main() -> None:
    """Run the comparison and write the report."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--original-code", type=Path, required=True)
    parser.add_argument("--pt-dir", type=Path, required=True)
    parser.add_argument("--onnx-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("wavs", nargs="*", type=Path)
    args = parser.parse_args()

    data384 = load_data384(args.original_code)
    rng = np.random.default_rng(20261205)

    inputs: list[np.ndarray] = [
        np.clip(rng.standard_normal((8, 512, 128)), 0.0, 6.0).astype(np.float32)
    ]
    per_file = {"random": 8}
    for wav in args.wavs:
        with np.errstate(all="ignore"):
            segments = data384.wav2spectrograms(str(wav))
        segments = segments[~np.isnan(segments).any(axis=(1, 2))]
        per_file[wav.name] = len(segments)
        inputs.append(segments.astype(np.float32))
    segments = np.concatenate(inputs)

    torch.set_num_threads(4)
    rows = []
    for index, member in enumerate(MEMBERS, start=1):
        checkpoint = args.pt_dir / f"model_v0.21_r{index}.pt"
        onnx_path = args.onnx_dir / member
        net = load_net(args.original_code, checkpoint)
        reference = torch_logits(net, segments)
        converted = logits(open_session(onnx_path, threads=4), segments)
        diff = np.abs(reference - converted)
        rows.append(
            {
                "checkpoint": checkpoint.name,
                "checkpoint_sha256": sha256(checkpoint),
                "onnx": member,
                "onnx_sha256": sha256(onnx_path),
                "segments": len(segments),
                "max_abs_logit_diff": float(diff.max()),
                "mean_abs_logit_diff": float(diff.mean()),
                "logit_range": [float(reference.min()), float(reference.max())],
                "decisions_differ": int(((reference > 0) != (converted > 0)).sum()),
                "top_class_differs": int(
                    (reference.argmax(axis=1) != converted.argmax(axis=1)).sum()
                ),
                "smallest_abs_logit": float(np.abs(reference).min()),
            }
        )
        print(
            f"{member}: max |diff| {rows[-1]['max_abs_logit_diff']:.2e} over "
            f"{len(segments)} segments, decisions differ {rows[-1]['decisions_differ']}, "
            f"top class differs {rows[-1]['top_class_differs']}"
        )

    report = {
        "torch": torch.__version__,
        "onnxruntime": ort.__version__,
        "segments_per_file": per_file,
        "checkpoints": rows,
        "max_abs_logit_diff_overall": max(row["max_abs_logit_diff"] for row in rows),
        "decisions_differ_overall": sum(row["decisions_differ"] for row in rows),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
