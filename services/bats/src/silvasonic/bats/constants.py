"""Pure-Python constants shared by the bat worker without importing NumPy or soundfile."""

from __future__ import annotations

#: The only sample rate BSG-BAT's spectrogram is defined for (384 kHz).
SAMPLE_RATE = 384_000

#: Directory of the clips inside the worker's workspace; ``clip_path`` starts with it.
CLIPS_DIR = "clips"
