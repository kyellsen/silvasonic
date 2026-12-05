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
        memory_limit="512m",
        cpu_limit=1.0,  # Native ai_edge_litert uses 1 thread optimally
        oom_score_adj=500,  # Expendable analysis worker (ADR-0020)
        needs_recorder_read_access=True,  # To read audio files from the indexer output
        needs_own_workspace=True,  # To store audio clips under workspace/birdnet/clips
    ),
    BackgroundWorker(
        name="bats",
        image="localhost/silvasonic_bats:latest",
        # ESTIMATE until measured on the reference station (ADR-0020). On the
        # workstation the worker's whole path peaked at about 370 MB with one
        # checkpoint and four windows per inference (bat model check, 2026-12).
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
