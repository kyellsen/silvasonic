import uuid
from datetime import datetime
from typing import Any

from silvasonic.core.database.models.base import Base
from silvasonic.core.database.types import UTCDateTime
from silvasonic.core.ids import uuid7
from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column


class Detection(Base):
    """Stores analysis results from various analyzers (BirdNET, BatDetect, etc.)."""

    __tablename__ = "detections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)

    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    ended_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    recording_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("recordings.id"), nullable=False, index=True
    )

    analyzer: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    # Which model produced the result: name, version, weights and licence (ADR-0046)
    model_id: Mapped[str] = mapped_column(Text, ForeignKey("analysis_models.id"), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    # The label as the analyzer reported it; species_id is what it means
    label: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    species_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("species.id"), nullable=True, index=True
    )
    clip_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    # Review of the detection: unreviewed, confirmed, rejected
    review_state: Mapped[str] = mapped_column(
        Text, default="unreviewed", server_default=text("'unreviewed'"), nullable=False
    )
    corrected_species_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("species.id"), nullable=True
    )
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )


class DetectionRollup(Base):
    """Detections per hour, microphone, species, model, clock state and band (ADR-0037).

    The station's long-term statistics.  ``silvasonic.core.database.rollups``
    writes a row in the transaction that inserts the detections it counts;
    the row stays when those detections are deleted.  The model is part of
    the key, so counts of two models are told apart for good, and it names
    the label set the species comes from (ADR-0046).  Clock state and
    confidence band keep what the counts cannot regain once the detections
    are gone.
    """

    __tablename__ = "detection_rollups"
    __table_args__ = ({"sqlite_with_rowid": False},)

    # Start of the UTC hour that holds the detections' started_at
    hour_started_at: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    microphone_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("microphones.id"), primary_key=True
    )
    species_id: Mapped[str] = mapped_column(Text, ForeignKey("species.id"), primary_key=True)
    model_id: Mapped[str] = mapped_column(Text, ForeignKey("analysis_models.id"), primary_key=True)
    # The recording's clock state (``recordings.clock_synced``)
    clock_synced: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    # The tenth of the confidence, 0 to 9 (``rollups.confidence_band``)
    confidence_band: Mapped[int] = mapped_column(Integer, primary_key=True)

    detection_count: Mapped[int] = mapped_column(Integer, nullable=False)
