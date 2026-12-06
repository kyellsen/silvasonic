"""Storage: ``GET /storage``.

``held_for_archive_bytes`` is what the archive still owes on disk: the raw
and processed bytes of recordings neither settled nor deleted, while an
archive target is set (``SyncStatus.target_state``), else 0.  The Janitor
leaves those files alone at the retention levels ``warning`` and
``critical``; only ``emergency`` deletes them regardless (ADR-0040).
"""

import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from fastapi import APIRouter
from silvasonic.api.deps import Session, Settings
from silvasonic.api.problems import ApiError
from silvasonic.api.routes.sync import target_state
from silvasonic.core.database.models import Recording, SettingsSection
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.disk import DiskUsage, used_percent, writable_bytes
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.settings import StorageSettings, valid_section
from sqlalchemy import Integer, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()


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
    level: str, writable: int, used: int, warning_percent: float, growth: float | None
) -> float | None:
    """Days until disk use reaches the warning threshold at the current growth.

    ``writable`` is the space the services can fill (:func:`writable_bytes`),
    the base the Janitor's thresholds are shares of.  ``None`` when the
    Janitor already cleans up or the growth is unknown or zero.
    """
    if level != "normal" or growth is None or growth <= 0:
        return None
    return max(writable * warning_percent / 100 - used, 0) / growth


async def disk_usage(path: Path) -> DiskUsage:
    """Measure the filesystem that holds ``path``.

    Raises:
        ApiError: 503 if it cannot be measured (the mount is missing).
    """
    try:
        return await asyncio.to_thread(shutil.disk_usage, path)
    except OSError as exc:
        raise ApiError(
            503, "storage_unavailable", "The recordings' filesystem cannot be measured."
        ) from exc


async def thresholds_of(session: AsyncSession) -> StorageSettings:
    """The retention thresholds of the ``storage`` settings section.

    Core's rule for every service (:func:`valid_section`): a stored value the
    model refuses costs that field alone, so ``GET /storage`` answers instead
    of failing.  The API runs on no earlier value, so a refused field takes
    its default, as the Processor does at its first start.
    """
    row = await session.get(SettingsSection, "storage")
    if row is None:
        return StorageSettings()
    thresholds, rejected = valid_section(StorageSettings, row.value, None)
    if rejected:
        # Field names only: a refused value may be anything the row holds.
        logger.warning(
            "api.storage_settings_invalid", fields=sorted({field.field for field in rejected})
        )
    return thresholds


def usage_of(usage: DiskUsage, thresholds: StorageSettings) -> v1.StorageUsage:
    """Disk use and the retention level it puts the Janitor at.

    ``used_percent`` is a share of the writable space, root's reserve left out
    (:func:`silvasonic.core.disk.used_percent`), the Janitor's own measure.
    """
    percent = used_percent(usage)
    return v1.StorageUsage(
        total_bytes=usage.total,
        used_bytes=usage.used,
        free_bytes=usage.free,
        used_percent=round(percent, 2),
        retention_level=retention_level(percent, thresholds),
    )


async def storage_usage(session: AsyncSession, path: Path) -> v1.StorageUsage:
    """Disk use of the recordings' filesystem with its retention level."""
    return usage_of(await disk_usage(path), await thresholds_of(session))


async def held_for_archive(session: AsyncSession) -> int:
    """Raw and processed bytes on disk the archive still owes; 0 without an archive."""
    if await target_state(session) != "set":
        return 0
    held = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(Recording.raw_size_bytes + Recording.processed_size_bytes), 0
                )
            ).where(Recording.uploaded_at.is_(None), Recording.deleted_at.is_(None))
        )
    ).scalar_one()
    return int(held)


@router.get("/storage", response_model=v1.Storage)
async def get_storage(session: Session, settings: Settings) -> v1.Storage:
    """Disk usage of the recordings' filesystem, retention level and forecast."""
    usage = await disk_usage(settings.API_STORAGE_PATH)
    thresholds = await thresholds_of(session)
    current = usage_of(usage, thresholds)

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

    growth = growth_per_day(
        int(recent[0]), from_epoch_us(recent[1]) if recent[1] is not None else None, now
    )
    return v1.Storage(
        **current.model_dump(),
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
            current.retention_level,
            writable_bytes(usage),
            usage.used,
            thresholds.warning_percent,
            growth,
        ),
        oldest_recording_at=from_epoch_us(on_disk[2]) if on_disk[2] is not None else None,
        held_for_archive_bytes=await held_for_archive(session),
    )
