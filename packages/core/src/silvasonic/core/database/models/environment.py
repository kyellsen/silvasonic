"""Long-form environmental observation ORM models (ADR-0053)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.base import Base
from silvasonic.core.database.types import UTCDateTime
from silvasonic.core.ids import uuid7
from sqlalchemy import JSON, Float, ForeignKey, Integer, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column


class EnvironmentSource(Base):
    """One origin of environmental values: sensor, provider_station or model_grid (ADR-0053)."""

    __tablename__ = "environment_sources"
    __table_args__ = (UniqueConstraint("provider", "provider_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    provider_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    elevation_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    distance_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    attribution: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )


class EnvironmentSeries(Base):
    """One environmental quantity as delivered by one source (ADR-0053)."""

    __tablename__ = "environment_series"
    __table_args__ = (
        UniqueConstraint("source_id", "quantity", "aggregation", "interval_s", "height_m"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("environment_sources.id", ondelete="CASCADE"), nullable=False
    )
    quantity: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str] = mapped_column(Text, nullable=False)
    aggregation: Mapped[str] = mapped_column(Text, nullable=False)
    interval_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )


class EnvironmentFetch(Base):
    """Provenance record of one fetch from a provider or weather model (ADR-0053)."""

    __tablename__ = "environment_fetches"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("environment_sources.id", ondelete="CASCADE"), nullable=False
    )
    window_from_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    window_to_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )
    adapter: Mapped[str] = mapped_column(Text, nullable=False)
    adapter_version: Mapped[str] = mapped_column(Text, nullable=False)
    library: Mapped[str] = mapped_column(Text, nullable=False)
    library_version: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class EnvironmentObservation(Base):
    """One environmental observation belonging to an EnvironmentSeries (ADR-0053)."""

    __tablename__ = "environment_observations"
    __table_args__ = ({"sqlite_with_rowid": False},)

    series_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("environment_series.id", ondelete="CASCADE"), primary_key=True
    )
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    quality: Mapped[str] = mapped_column(Text, default="unchecked", nullable=False)
    fetch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("environment_fetches.id", ondelete="SET NULL"), nullable=True
    )
