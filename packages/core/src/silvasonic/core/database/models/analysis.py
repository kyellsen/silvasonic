from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.base import Base
from silvasonic.core.database.types import UTCDateTime
from sqlalchemy import JSON, Text, text
from sqlalchemy.orm import Mapped, mapped_column


class AnalysisModel(Base):
    """A model whose output decides what a detection says (ADR-0046).

    One row per set of weights.  ``id`` is built from name, version and the
    weights' SHA-256 (``silvasonic.core.schemas.analysis_models``), so it is
    the same on every station.  An analyzer registers its models through
    ``silvasonic.core.database.analysis_models.register_analysis_model``;
    a row is never changed afterwards.
    """

    __tablename__ = "analysis_models"

    id: Mapped[str] = mapped_column(Text, primary_key=True)

    # The module that runs the model, as in detections.analyzer
    analyzer: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    # SHA-256 of the weights file, 64 lower-case hex digits
    weights_sha256: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # SPDX identifier of the licence the weights are published under
    license: Mapped[str] = mapped_column(Text, nullable=False)
    # The list of classes the model reports (species.label_set)
    label_set: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Every file the results depend on: [{"role", "name", "sha256", "size_bytes"}]
    files: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, server_default=text("'[]'"), nullable=False
    )

    # When this station first ran the model
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )
