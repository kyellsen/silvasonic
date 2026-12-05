"""Station: ``GET /station``."""

import platform
import uuid
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from fastapi import APIRouter, Response
from silvasonic.api.deps import Session
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.api.problems import ApiError
from silvasonic.core import __version__
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.settings import StationSettings

router = APIRouter(tags=["Station"])

#: The station keeps every time in UTC; it has no time zone setting yet.
STATION_TIMEZONE = "UTC"

_DEVICE_TREE = Path("/proc/device-tree")


def _read_text(path: Path) -> str | None:
    try:
        text = path.read_bytes().rstrip(b"\x00").decode("ascii", errors="replace").strip()
    except OSError:
        return None
    return text or None


@cache
def read_hardware(device_tree: Path = _DEVICE_TREE) -> v1.StationHardware:
    """The computer's model and serial number as the device tree names them.

    A Raspberry Pi has them in ``/proc/device-tree``; elsewhere they are ``None``.
    """
    return v1.StationHardware(
        model=_read_text(device_tree / "model"),
        architecture=platform.machine() or None,
        serial_number=_read_text(device_tree / "serial-number"),
    )


def created_at(station_id: uuid.UUID, fallback: datetime) -> datetime:
    """When the station was set up: the time inside its UUIDv7.

    The Controller generates the station id once, on first boot (ADR-0033),
    so its timestamp is the moment of setup.  An id of another version has
    no time; then ``fallback`` is used.
    """
    if station_id.version != 7:
        return fallback
    milliseconds = int.from_bytes(station_id.bytes[:6], "big")
    return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)


def _not_set_up() -> ApiError:
    return ApiError(
        503,
        "station_not_initialized",
        "The station has no identity yet; the Controller creates it on its first start.",
        headers={"Retry-After": "5"},
    )


@router.get("/station", response_model=v1.Station)
async def get_station(session: Session, response: Response) -> v1.Station:
    """Identity, location and software of the station, with its ``ETag``."""
    row = await session.get(SettingsSection, "station")
    if row is None:
        raise _not_set_up()
    settings = StationSettings.model_validate(row.value)
    if settings.id is None:
        raise _not_set_up()

    response.headers["ETag"] = f'"{row.revision}"'
    location = (
        v1.Location(latitude=settings.latitude, longitude=settings.longitude)
        if settings.latitude is not None and settings.longitude is not None
        else None
    )
    return v1.Station(
        id=settings.id,
        name=settings.name,
        location=location,
        timezone=STATION_TIMEZONE,
        language=STATION_LANGUAGE,
        software=v1.StationSoftware(version=__version__, api_version=v1.API_VERSION),
        hardware=read_hardware(),
        created_at=created_at(settings.id, row.updated_at),
    )
