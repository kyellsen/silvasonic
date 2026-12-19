"""Schema for the Recorder segment journal (ADR-0042, B-7).

One daily UTC JSON Lines file per microphone lives at
``<data_root>/recorder/<workspace_name>/journal/segments-YYYY-MM-DD.jsonl``
(not inside ``data/<stream>/``).  After every enabled stream of a segment is
promoted into ``data/<stream>/``, the Recorder appends one compact JSON line
conforming to :class:`SegmentJournalEntry`.  One journal line maps to exactly
one ``recordings`` row in SQLite.
"""

from __future__ import annotations

from pydantic import AwareDatetime, BaseModel, Field, PositiveInt, model_validator

from .analysis_models import SHA256_PATTERN

#: 8-character lowercase hexadecimal Recorder run ID (ADR-0011).
RUN_ID_PATTERN = r"^[0-9a-f]{8}$"

#: Canonical ADR-0011 segment name stem (without file extension):
#: ``YYYY-MM-DDTHH-MM-SSZ_<duration>s_<run_id>_<seq:08d>[_unsynced]``.
#: Uses ASCII ``[0-9]`` rather than ``\d`` for Python/Rust/ECMA-262 JSON Schema parity.
SEGMENT_NAME_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z"
    r"_[1-9][0-9]*s_[0-9a-f]{8}_[0-9]{8}(?:_unsynced)?$"
)

#: Promoted segment filename inside ``data/<stream>/`` (stem plus ``.flac`` or ``.wav``).
SEGMENT_FILENAME_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z"
    r"_[1-9][0-9]*s_[0-9a-f]{8}_[0-9]{8}(?:_unsynced)?\.(?:flac|wav)$"
)


class SegmentFileEntry(BaseModel):
    """Metadata for one promoted audio stream file belonging to a segment."""

    name: str = Field(
        min_length=1,
        max_length=255,
        pattern=SEGMENT_FILENAME_PATTERN,
        description="Promoted filename inside data/<stream>/ without directory prefix",
    )
    sample_rate_hz: PositiveInt = Field(
        description="Sample rate of this file in Hz (e.g. 48000, 384000)",
    )
    channels: PositiveInt = Field(
        description="Number of audio channels stored in this file",
    )
    frames: int = Field(
        ge=1,
        description="Exact number of audio sample frames stored in this file",
    )
    size_bytes: int = Field(
        ge=1,
        description=(
            "Exact size of the promoted file on disk in bytes (empty files are never promoted)"
        ),
    )
    sha256: str = Field(
        pattern=SHA256_PATTERN,
        description="SHA-256 digest (64 lowercase hex digits) of the promoted file bytes",
    )


class SegmentFiles(BaseModel):
    """Promoted audio files of a segment, keyed by stream name (ADR-0011, B-7).

    ``raw`` is always present (ADR-0011); ``processed`` is present whenever the
    microphone profile enables the 48 kHz processed stream.  Open for additive
    stream keys within major version 1 (B-2).
    """

    raw: SegmentFileEntry = Field(
        description="Metadata of the native-rate raw stream file under data/raw/",
    )
    processed: SegmentFileEntry | None = Field(
        default=None,
        description=(
            "Metadata of the 48 kHz processed stream file under data/processed/, when enabled"
        ),
    )


class ClockReanchor(BaseModel):
    """Measured wall-clock offset when NTP synchronises a run that began unsynced.

    Emitted once per run on the first synchronised :class:`SegmentJournalEntry`
    after one or more ``clock_synced: false`` segments.  Adding ``offset_s`` to
    the pre-sync ``started_at`` of every unsynced segment with
    ``sequence < at_sequence`` yields its corrected UTC start time.
    """

    run_id: str = Field(
        pattern=RUN_ID_PATTERN,
        description=(
            "8-character lowercase hex Recorder run identifier whose unsynced segments "
            "are re-anchored (matches the enclosing entry's run_id)"
        ),
    )
    at_sequence: int = Field(
        ge=1,
        description=(
            "Zero-based segment sequence within run_id at which the clock became "
            "synchronised (matches the enclosing entry's sequence; segments with "
            "sequence < at_sequence were recorded before synchronisation)"
        ),
    )
    offset_s: float = Field(
        allow_inf_nan=False,
        description=(
            "Signed wall-clock correction in seconds measured at re-anchor "
            "(reanchored_time - nominal_unsynced_time; positive when the unsynced "
            "clock was behind real UTC)"
        ),
    )


class SegmentJournalEntry(BaseModel):
    """One promoted audio segment recorded in ``journal/segments-YYYY-MM-DD.jsonl`` (B-7).

    Written once per segment after all enabled streams of that segment have been
    promoted into ``data/<stream>/``.  Corresponds 1:1 to a ``recordings`` row.
    """

    v: int = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the segment-journal line format (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    segment: str = Field(
        min_length=1,
        max_length=255,
        pattern=SEGMENT_NAME_PATTERN,
        description=(
            "Canonical ADR-0011 segment name stem shared by all streams of this segment "
            "(without .flac/.wav extension)"
        ),
    )
    run_id: str = Field(
        pattern=RUN_ID_PATTERN,
        description="8-character lowercase hex Recorder process run identifier matching segment",
    )
    sequence: int = Field(
        ge=0,
        description="Zero-based segment sequence counter within run_id matching segment",
    )
    started_at: AwareDatetime = Field(
        description="UTC RFC 3339 timestamp of the first audio sample frame in this segment",
    )
    clock_synced: bool = Field(
        description=(
            "Whether the host system clock was synchronised (adjtimex) at segment start; "
            "false corresponds to the _unsynced suffix in segment"
        ),
    )
    frames_lost_before: int = Field(
        ge=0,
        description=(
            "Whole audio frames lost at the capture sample rate between the previous segment "
            "in this run and this segment's start (0 when contiguous or at run start; never "
            "floating-point seconds)"
        ),
    )
    files: SegmentFiles = Field(
        description=(
            "Promoted audio files belonging to this segment, keyed by stream "
            "('raw', optional 'processed')"
        ),
    )
    clock_reanchor: ClockReanchor | None = Field(
        default=None,
        description=(
            "Optional clock re-anchor offset emitted once on the first synchronised "
            "entry of a run that began with an unsynchronised clock"
        ),
    )

    @model_validator(mode="after")
    def _validate_clock_reanchor(self) -> SegmentJournalEntry:
        if self.clock_reanchor is None:
            return self
        if not self.clock_synced:
            msg = "clock_reanchor is only valid on a synchronised entry (clock_synced=true)"
            raise ValueError(msg)
        if self.clock_reanchor.run_id != self.run_id:
            msg = (
                f"clock_reanchor.run_id ({self.clock_reanchor.run_id!r}) must match "
                f"entry run_id ({self.run_id!r})"
            )
            raise ValueError(msg)
        if self.clock_reanchor.at_sequence != self.sequence:
            msg = (
                f"clock_reanchor.at_sequence ({self.clock_reanchor.at_sequence}) must match "
                f"entry sequence ({self.sequence})"
            )
            raise ValueError(msg)
        return self
