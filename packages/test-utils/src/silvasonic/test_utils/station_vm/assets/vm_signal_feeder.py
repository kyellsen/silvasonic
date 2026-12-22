#!/usr/bin/env python3
"""Continuous sine-wave signal feeder for the virtual USB UAC2 gadget microphone.

Pipes a known 4000 Hz S16_LE 384 kHz mono sine wave into the gadget-side ALSA
playback card (``UAC2_Gadget``) via ``aplay`` so the real ``silvasonic-recorder``
capturing the host-side ``snd-usb-audio`` card records a verifiable non-silent
tone. Automatically reconnects when the USB gadget is unbound and re-bound
during hot-plug tests.
"""

from __future__ import annotations

import argparse
import contextlib
import math
import re
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

_UAC2_CARD_RE = re.compile(r"^\s*(?P<index>\d+)\s+\[[^\]]+\]\s*:\s*UAC2_Gadget\b")


def _resolve_gadget_playback_device(cards_path: Path = Path("/proc/asound/cards")) -> str | None:
    """Return ``hw:<index>,0`` for the UAC2 gadget ALSA card, or ``None`` if not bound."""
    try:
        text = cards_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        match = _UAC2_CARD_RE.match(line)
        if match is not None:
            return f"hw:{match.group('index')},0"
    return None


def _sine_chunk(
    *,
    freq_hz: float,
    sample_rate_hz: int,
    frames: int,
    amplitude: float,
) -> bytes:
    """Build one exact-period PCM S16_LE buffer so looping is phase-continuous."""
    cycles = max(1, round(freq_hz * frames / sample_rate_hz))
    actual_frames = max(1, round(cycles * sample_rate_hz / freq_hz))
    scale = amplitude * 32767.0
    samples = [
        round(scale * math.sin(2.0 * math.pi * cycles * i / actual_frames))
        for i in range(actual_frames)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def main(argv: list[str] | None = None) -> int:
    """Stream a continuous sine tone to the UAC2 gadget ALSA playback card until terminated."""
    parser = argparse.ArgumentParser(
        description="Feed a known sine tone to the virtual USB UAC2 gadget playback card."
    )
    parser.add_argument("--device", default="auto")
    parser.add_argument("--freq-hz", type=float, default=4000.0)
    parser.add_argument("--sample-rate", type=int, default=384000)
    parser.add_argument("--amplitude", type=float, default=0.1)
    args = parser.parse_args(argv)

    stop = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    chunk = _sine_chunk(
        freq_hz=args.freq_hz,
        sample_rate_hz=args.sample_rate,
        frames=args.sample_rate // 10,
        amplitude=args.amplitude,
    )

    while not stop:
        device = _resolve_gadget_playback_device() if args.device == "auto" else args.device
        if not device:
            time.sleep(0.25)
            continue

        proc = subprocess.Popen(
            [
                "aplay",
                "-q",
                "-D",
                device,
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-r",
                str(args.sample_rate),
                "-c",
                "1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc.stdin is not None
            while not stop and proc.poll() is None:
                proc.stdin.write(chunk)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
        if not stop:
            time.sleep(0.25)
    return 0


if __name__ == "__main__":
    sys.exit(main())
