"""Storage: ``GET /storage``."""

import asyncio
import shutil
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter
from silvasonic.api.deps import Session, Settings
from silvasonic.api.problems import ApiError
from silvasonic.core.database.models import Recording, SettingsSection
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.settings import StorageSettings
from sqlalchemy import Integer, func, select, type_coerce

router = APIRouter(tags=["Storage"])

#: The growth rate is the average over this many days, or over the station's
#: life if it is younger.
GROWTH_WINDOW = timedelta(days=7)

_STARTED_US = type_coerce(Recording.started_at, Integer())


def retention_level(used_percent: float, thresholds: StorageSettings) -> v1.RetentionLevel:
    """The level the Janitor works at for this disk use (same rule as its modes)."""
    if used_percent >= thresholds.emergency_percent:
        return "emergency"
    if used_percent >= thresholds.critical_percent:
        return "critical"
    if used_percent >= thresholds.warning_percent:
        return "warning"
    return "normal"


def growth_per_day(written_bytes: int, first: datetime | None, now: datetime) -> float | None:
    """Average bytes recorded per day since ``first`` (at most ``GROWTH_WINDOW`` ago).

    ``None`` without recordings in the window.  A station younger than a day
    is averaged over one day, so a first hour does not extrapolate wildly.
    """
    if first is None:
        return None
    span = max(now - first, timedelta(days=1))
    return written_bytes / (span / timedelta(days=1))


def days_until_cleanup(
    level: str, total: int, used: int, warning_percent: float, growth: float | None
) -> float | None:
    """Days until disk use reaches the warning threshold at the current growth.

    ``None`` when the Janitor already cleans up or the growth is unknown or zero.
    """
    if level != "normal" or growth is None or growth <= 0:
        return None
    return max(total * warning_percent / 100 - used, 0) / growth


@router.get("/storage", response_model=v1.Storage)
async def get_storage(session: Session, settings: Settings) -> v1.Storage:
    """Disk usage of the recordings' filesystem, retention level and forecast."""
    try:
        usage = await asyncio.to_thread(shutil.disk_usage, settings.API_STORAGE_PATH)
    except OSError as exc:
        raise ApiError(
            503, "storage_unavailable", "The recordings' filesystem cannot be measured."
        ) from exc

    row = await session.get(SettingsSection, "storage")
    thresholds = StorageSettings.model_validate(row.value) if row is not None else StorageSettings()

    on_disk = (
        await session.execute(
            select(
                func.coalesce(func.sum(Recording.raw_size_bytes), 0),
                func.coalesce(func.sum(Recording.processed_size_bytes), 0),
                func.min(_STARTED_US),
            ).where(Recording.deleted_at.is_(None))
        )
    ).one()
    now = datetime.now(UTC)
    recent = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(Recording.raw_size_bytes + Recording.processed_size_bytes), 0
                ),
                func.min(_STARTED_US),
            ).where(Recording.started_at >= now - GROWTH_WINDOW)
        )
    ).one()

    used_percent = usage.used / usage.total * 100 if usage.total else 0.0
    level = retention_level(used_percent, thresholds)
    growth = growth_per_day(
        int(recent[0]), from_epoch_us(recent[1]) if recent[1] is not None else None, now
    )
    return v1.Storage(
        total_bytes=usage.total,
        used_bytes=usage.used,
        free_bytes=usage.free,
        used_percent=round(used_percent, 2),
        retention_level=level,
        thresholds=v1.StorageThresholds(
            warning_percent=thresholds.warning_percent,
            critical_percent=thresholds.critical_percent,
            emergency_percent=thresholds.emergency_percent,
        ),
        breakdown=v1.StorageBreakdown(
            recordings_raw_bytes=int(on_disk[0]), recordings_processed_bytes=int(on_disk[1])
        ),
        growth_bytes_per_day=growth,
        days_until_cleanup=days_until_cleanup(
            level, usage.total, usage.used, thresholds.warning_percent, growth
        ),
        oldest_recording_at=from_epoch_us(on_disk[2]) if on_disk[2] is not None else None,
    )
