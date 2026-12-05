"""Contracts of the bat analysis worker (ADR-0046, milestone v0.15.0).

The worker's section of the ``settings`` table and the ``details`` field of
the detections it writes.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

#: SHA-256 as lowercase hex.
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class BatsSettings(BaseModel):
    """Bat analysis settings (section: ``bats``, v0.15.0).

    Lifecycle toggle (``enabled``) is in ``modules`` (ADR-0029).
    """

    #: Probability a species must reach in a window to be reported. The
    #: model's own default is 0.5 (a logit above 0).
    min_confidence: float = Field(0.5, ge=0.01, le=0.99)
    #: Audio kept before and after a detection in its clip.
    clip_padding_s: float = Field(0.25, ge=0.0, le=5.0)
    thread_count: int = Field(1, ge=1)
    processing_order: Literal["oldest_first", "newest_first"] = "oldest_first"


class BatsDetectionDetails(BaseModel):
    """Data contract for the ``details`` field of a bat detection.

    The four ``model_*`` keys are the provenance ADR-0046 asks for with every
    result. They live here until ``detections`` has columns for them.
    """

    model_name: str = Field(..., min_length=1)
    model_version: str = Field(..., min_length=1)
    model_sha256: str = Field(..., pattern=SHA256_PATTERN)
    #: SPDX identifier of the licence the weights are under.
    model_licence: str = Field(..., min_length=1)
    min_confidence: float
    #: Analysis windows merged into this detection.
    window_count: int = Field(..., ge=1)
    #: Mean of those windows' probabilities; ``confidence`` is their maximum.
    mean_confidence: float
