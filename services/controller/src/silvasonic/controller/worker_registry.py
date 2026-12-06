"""Registry of background system workers.

Defines the operational specifications (QoS, resource limits) for Tier 2 singleton containers
that perform backend analysis (e.g., BirdNET) according to ADR-0020 and ADR-0029.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class BackgroundWorker:
    """Definition for a singleton Tier 2 background worker."""

    name: str
    image: str
    memory_limit: str
    cpu_limit: float
    oom_score_adj: int
    needs_recorder_read_access: bool = False
    needs_own_workspace: bool = False
    #: Whether a new station starts with the worker's module switched on.
    enabled_by_default: bool = True


SYSTEM_WORKERS: list[BackgroundWorker] = [
    BackgroundWorker(
        name="birdnet",
        image="localhost/silvasonic_birdnet:latest",
        # Measured on the Pi 5 (2026-12-05): at most 180 MiB private with
        # BirdNET 2.4. BirdNET+ V3.0 BNL FP16 peaked at 479 MB on x86_64, only
        # about 1.12 times below this limit, short of ADR-0020's 1.5 margin:
        # measure it on the Pi before the image ships V3.0.  The 12K FP32
        # build (700 MB) does not fit and is not selectable.
        memory_limit="512m",
        cpu_limit=1.0,  # Native ai_edge_litert uses 1 thread optimally
        oom_score_adj=500,  # Expendable analysis worker (ADR-0020)
        needs_recorder_read_access=True,  # To read audio files from the indexer output
        needs_own_workspace=True,  # To store audio clips under workspace/birdnet/clips
    ),
    BackgroundWorker(
        name="bats",
        image="localhost/silvasonic_bats:latest",
        # Measured on the Pi 5 (2026-12-05, seven minutes under full load): at
        # most 358 MiB private, the page cache filling the rest of the limit,
        # nothing killed, nothing swapped (docs/hardware.md).
        memory_limit="512m",
        cpu_limit=1.0,  # One inference thread (BatsSettings.thread_count)
        oom_score_adj=500,  # Expendable analysis worker (ADR-0020)
        needs_recorder_read_access=True,  # Reads the 384 kHz Raw recordings
        needs_own_workspace=True,  # Clips under workspace/bats/clips
        # Off until the limits are measured, and because it serves only
        # stations with a 384 kHz microphone: the operator switches it on.
        enabled_by_default=False,
    ),
]
