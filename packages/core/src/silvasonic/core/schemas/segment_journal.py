"""Schema for the Recorder segment journal (ADR-0042).

Each promoted audio segment appends one single-line JSON entry conforming to
:class:`SegmentJournalEntry` to a daily JSON Lines file beside the stream
(``<data_root>/recorder/<workspace_name>/data/<stream>/segments-YYYY-MM-DD.jsonl``).
The Processor Indexer ingests these lines directly instead of opening and
probing every promoted audio file header.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, PositiveInt

from .analysis_models import SHA256_PATTERN

#: One of the two audio streams written by the Recorder (ADR-0011).
SegmentStream = Literal["raw", "processed"]

#: Container format of a promoted audio segment file.
SegmentFormat = Literal["wav", "flac"]

#: 8-character lowercase hex run ID (matching ADR-0011 filenames) or lowercase UUID.
RUN_ID_PATTERN = (
    r"^(?:[0-9a-f]{8}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)

#: Plain segment filename inside ``data/<stream>/`` (no directory prefix).
SEGMENT_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:wav|flac)$"


class SegmentJournalEntry(BaseModel):
    """One promoted audio segment recorded in the segment journal."""

    name: str = Field(
        min_length=1,
        max_length=255,
        pattern=SEGMENT_NAME_PATTERN,
        description="Promoted filename inside data/<stream>/ without directory prefix",
    )
    stream: SegmentStream = Field(
        description="Logical stream this file belongs to ('raw' or 'processed')",
    )
    started_at: AwareDatetime = Field(
        description="UTC RFC 3339 timestamp of the first audio sample frame in this segment",
    )
    sample_rate_hz: PositiveInt = Field(
        description="Sample rate of this file in Hz (e.g. 48000, 384000)",
    )
    channels: PositiveInt = Field(
        description="Number of audio channels stored in this file",
    )
    frames: int = Field(
        ge=1,
        description="Exact number of audio sample frames stored in this segment",
    )
    duration_s: float = Field(
        gt=0.0,
        allow_inf_nan=False,
        description="Exact duration in seconds (frames / sample_rate_hz)",
    )
    size_bytes: int = Field(
        ge=1,
        description="Size of the promoted file on disk in bytes",
    )
    sha256: str = Field(
        pattern=SHA256_PATTERN,
        description="SHA-256 digest (64 lowercase hex digits) of the promoted file bytes",
    )
    gap_before_s: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description=(
            "Elapsed gap in seconds between the end of the preceding segment in the "
            "same run_id and this segment's start: 0.0 when contiguous, > 0.0 when "
            "audio was lost, null for the first segment of a recorder run"
        ),
    )
    run_id: str = Field(
        pattern=RUN_ID_PATTERN,
        description="Recorder process run identifier (8 lowercase hex digits or lowercase UUID)",
    )
    clock_synced: bool = Field(
        default=True,
        description="Whether the host system clock was synchronised (adjtimex) at segment start",
    )
    sequence: int | None = Field(
        default=None,
        ge=0,
        description="Zero-based segment sequence counter within run_id",
    )
    format: SegmentFormat | None = Field(
        default=None,
        description="Audio container format ('wav' or 'flac'); matches filename extension",
    )
