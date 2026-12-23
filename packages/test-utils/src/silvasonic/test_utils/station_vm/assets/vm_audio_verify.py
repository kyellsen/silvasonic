#!/usr/bin/env python3
"""Decode a recorded FLAC segment inside the VM and verify the known sine tone."""

from __future__ import annotations

import argparse
import io
import json
import math
import struct
import subprocess
import sys
import wave
from pathlib import Path

_PROBE_FREQS_HZ: tuple[float, ...] = (
    250.0,
    440.0,
    650.0,
    1000.0,
    1500.0,
    2200.0,
    3000.0,
    4000.0,
    5500.0,
    8000.0,
)


def _goertzel_power(samples: tuple[int, ...], sample_rate_hz: int, target_hz: float) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * target_hz / sample_rate_hz
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power) / (n * n)


def main(argv: list[str] | None = None) -> int:
    """Decode ``--flac`` via ``flac`` CLI to WAV and emit JSON verification details."""
    parser = argparse.ArgumentParser(description="Verify a known sine tone in a FLAC segment.")
    parser.add_argument("--flac", required=True, type=Path)
    parser.add_argument("--expected-sample-rate", type=int, default=None)
    parser.add_argument("--expected-freq-hz", type=float, default=4000.0)
    parser.add_argument("--min-rms", type=float, default=500.0)
    parser.add_argument("--min-snr-db", type=float, default=12.0)
    args = parser.parse_args(argv)

    proc = subprocess.run(
        ["flac", "-d", "-s", "-c", str(args.flac)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"flac decode failed (exit {proc.returncode}): "
                    f"{proc.stderr.decode('utf-8', 'replace').strip()}",
                }
            )
        )
        return 1

    try:
        with wave.open(io.BytesIO(proc.stdout), "rb") as wf:
            sample_rate_hz = wf.getframerate()
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError, OSError) as exc:
        print(json.dumps({"ok": False, "error": f"decoded WAV parse failed: {exc}"}))
        return 1

    if channels != 1 or sampwidth != 2:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"unexpected format: channels={channels}, sampwidth={sampwidth}",
                    "sample_rate_hz": sample_rate_hz,
                }
            )
        )
        return 1

    if args.expected_sample_rate is not None and sample_rate_hz != args.expected_sample_rate:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"sample rate mismatch: expected {args.expected_sample_rate}, "
                        f"got {sample_rate_hz}"
                    ),
                    "sample_rate_hz": sample_rate_hz,
                }
            )
        )
        return 1

    count = len(raw) // 2
    if count < sample_rate_hz // 4:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"too few samples decoded: {count}",
                    "sample_rate_hz": sample_rate_hz,
                }
            )
        )
        return 1

    # Analyze up to 0.5 s from the middle to skip any edge transient while staying fast at 384 kHz.
    window = min(count, max(sample_rate_hz // 2, 1))
    start = max(0, (count - window) // 2)
    samples = struct.unpack(f"<{window}h", raw[start * 2 : (start + window) * 2])

    rms = math.sqrt(sum(s * s for s in samples) / window)
    target_power = _goertzel_power(samples, sample_rate_hz, args.expected_freq_hz)
    probes = [
        f
        for f in _PROBE_FREQS_HZ
        if abs(f - args.expected_freq_hz) >= 150.0 and f < sample_rate_hz / 2.0
    ]
    noise_power = max(_goertzel_power(samples, sample_rate_hz, f) for f in probes)
    snr_db = 10.0 * math.log10((target_power + 1e-12) / (noise_power + 1e-12))
    ok = rms >= args.min_rms and snr_db >= args.min_snr_db
    print(
        json.dumps(
            {
                "ok": ok,
                "sample_rate_hz": sample_rate_hz,
                "samples_total": count,
                "duration_s": round(count / sample_rate_hz, 3),
                "rms": round(rms, 2),
                "snr_db": round(snr_db, 2),
                "expected_freq_hz": args.expected_freq_hz,
            }
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
