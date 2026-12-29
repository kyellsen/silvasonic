"""ORM models of the fleet database; ``migrations/`` is the schema they mirror."""

import uuid
from datetime import datetime
from typing import Any

from silvasonic.core.database.types import UTCDateTime
from silvasonic.core.ids import uuid7
from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Base class of the fleet server's models; apart from the station's."""


class Station(Base):
    """A station known to the fleet server, registered or reporting, with its last report."""

    __tablename__ = "stations"
    __table_args__ = (
        Index("stations_name", text("name COLLATE NOCASE"), "id"),
        Index(
            "stations_registered_name",
            "registered_name",
            unique=True,
            sqlite_where=text("registered_name IS NOT NULL"),
        ),
    )

    #: The station's own identifier (``Station.id`` of its API).
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    #: As the last report named the station, or ``registered_name`` until then.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: Server clock; ``None`` until the first report arrives.
    first_report_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_report_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: Station clock of the last report; ``None`` until the first report arrives.
    last_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: Arrival minus ``last_sent_at``, in seconds; ``None`` until the first report arrives.
    clock_offset_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: What the last report says: ``ok``, ``degraded`` or ``error``; ``None`` until first report.
    report_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The last report as the station sent it, unknown fields included; ``None`` until first report.
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: Lifecycle state: ``prepared``, ``delivered``, ``reporting`` or ``retired``.
    lifecycle: Mapped[str] = mapped_column(
        Text, default="reporting", server_default=text("'reporting'"), nullable=False
    )
    #: Operator group label (ADR-0057 §2.3, §2.7).
    group_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Server clock when registered via ``PUT /stations/{station_id}``.
    prepared_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: Name given at registration; kept beside ``name`` (last reported).
    registered_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Board serial tracking for duplicate identity detection (ADR-0057 §2.3).
    board_serial: Mapped[str | None] = mapped_column(Text, nullable=True)
    previous_board_serial: Mapped[str | None] = mapped_column(Text, nullable=True)
    board_serial_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    duplicate_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: Server clock when a ``delivered`` station sent its first report from the field.
    reporting_since: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class Token(Base):
    """A credential one station reports with; the secret is stored as a hash."""

    __tablename__ = "station_tokens"
    __table_args__ = (Index("station_tokens_station", "station_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    token_prefix: Mapped[str] = mapped_column(Text, nullable=False)
    #: The station whose first report bound the token.
    station_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("stations.id", ondelete="CASCADE"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    #: The last report this token delivered.
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class Sample(Base):
    """The numbers kept of one report; ``id`` is the report's own."""

    __tablename__ = "report_samples"
    __table_args__ = (
        Index("report_samples_station_received", "station_id", "received_at"),
        Index("report_samples_received", "received_at"),
    )

    station_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stations.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    clock_offset_s: Mapped[float] = mapped_column(Float, nullable=False)
    dropped_count: Mapped[int] = mapped_column(Integer, nullable=False)
    recording_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    clock_synced: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    uptime_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    days_until_cleanup: Mapped[float | None] = mapped_column(Float, nullable=True)
    upload_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    upload_pending_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    software_version: Mapped[str | None] = mapped_column(Text, nullable=True)


class DailyCount(Base):
    """Detections and species of one day, as the station counted them."""

    __tablename__ = "daily_counts"

    station_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stations.id", ondelete="CASCADE"), primary_key=True
    )
    #: Start of the day in the station's time zone.
    day_start: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    detection_count: Mapped[int] = mapped_column(Integer, nullable=False)
    species_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Whether per-category counts were reported for this day (distinguishes
    #: an empty list "nothing heard" from an unreported day).
    has_categories: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )


class DailyCategoryCount(Base):
    """Detections and distinct classes of one species category on one day."""

    __tablename__ = "daily_category_counts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["station_id", "day_start"],
            ["daily_counts.station_id", "daily_counts.day_start"],
            ondelete="CASCADE",
        ),
    )

    station_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    day_start: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    category: Mapped[str] = mapped_column(Text, primary_key=True)
    record_type: Mapped[str] = mapped_column(Text, nullable=False)
    detection_count: Mapped[int] = mapped_column(Integer, nullable=False)
    species_count: Mapped[int] = mapped_column(Integer, nullable=False)


class Alert(Base):
    """A condition the server found, from when it was raised to when it resolved."""

    __tablename__ = "alerts"
    __table_args__ = (
        # ``alerts_active`` (partial unique index on ``station_id, code, coalesce(subject_id, '')``
        # WHERE ``resolved_at IS NULL``, from ``0001_baseline.sql``) is enforced by SQLite and
        # intentionally omitted from the model (``NOT_IN_THE_MODELS`` in
        # ``tests/unit/test_gate_orm_ddl.py``).
        Index("alerts_raised", "raised_at", "id"),
        Index(
            "alerts_active_source",
            "station_id",
            "source_alert_id",
            unique=True,
            sqlite_where=text("resolved_at IS NULL AND source_alert_id IS NOT NULL"),
        ),
        Index(
            "alerts_resolved",
            "resolved_at",
            sqlite_where=text("resolved_at IS NOT NULL"),
        ),
        Index(
            "alerts_raise_notified",
            "raise_notified_at",
            "station_id",
            "code",
            sqlite_where=text("raise_notified_at IS NOT NULL"),
        ),
        Index(
            "alerts_pending_raise",
            "raised_at",
            "id",
            sqlite_where=text(
                "resolved_at IS NULL AND raise_notified_at IS NULL AND suppress_push = 0"
            ),
        ),
        Index(
            "alerts_pending_resolve",
            "raised_at",
            "id",
            sqlite_where=text(
                "resolved_at IS NOT NULL AND resolve_notified_at IS NULL "
                "AND push_held = 0 AND suppress_push = 0"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    station_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stations.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    #: What the alert is about; ``None`` for the station itself.
    subject_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Values for the message.
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    raised_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: When the message for the raise, and for the resolve, left; ``None`` until then.
    raise_notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    resolve_notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: The station's own ``Alert.id`` (UUIDv5) for a station-reported alert;
    #: ``None`` for alerts the fleet server judges itself.
    source_alert_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    #: Server time at which an active report-backed condition was first seen absent;
    #: ``None`` while present or unknown.
    absent_since: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    #: Whether the raise push was held by a rate budget; never pushed if resolved while held.
    push_held: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
    #: Whether push notifications are permanently suppressed (e.g. raised outside ``reporting``,
    #: or resolved on ``retired``), independent of the hourly rate budget.
    suppress_push: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
