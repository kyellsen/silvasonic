"""A report from the Station API (ADR-0047 §2.1).

The agent is a client of ``/api/v1`` like any other.  It reads the station,
its status, the microphones, the storage and the detections per day, and
puts the documents into the report as the API served them, so a field the
API gains reaches the fleet without a change here.

*   **A part that cannot be read is ``null``.**  A refused request, a broken
    connection or a document that does not have the shape of the contract:
    the report goes out without that part.
*   **The station is remembered.**  A report always carries an identity: the
    last ``station`` document that could be read.
*   **The location is coarse.**  Latitude and longitude leave rounded to two
    decimals and without the elevation; the exact position stays here.
*   **The days are read every 15 minutes,** not every minute: they change
    slowly and cost the API the most.
"""

from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from pydantic import TypeAdapter, ValidationError
from silvasonic.core.schemas.fleet import StationReport

logger = structlog.get_logger()

#: Prefix of the Station API's routes.
API_PREFIX = "/api/v1"

#: Decimals latitude and longitude keep when they leave the station.
LOCATION_DECIMALS = 2

#: How long a read daily timeline is reused.
TIMELINE_EVERY = timedelta(minutes=15)

#: Days before today the timeline covers; the counts repeat in eight reports a day apart.
TIMELINE_DAYS = 7

#: Pages of microphones followed at most; a station has a handful.
MAX_PAGES = 10


#: The parts of a report the agent reads, each with the shape the contract gives it.
def _adapter(part: str) -> TypeAdapter[Any]:
    annotation = StationReport.model_fields[part].annotation
    if annotation is None:
        raise TypeError(f"StationReport.{part} has no annotation")
    return TypeAdapter(annotation)


_SHAPES: dict[str, TypeAdapter[Any]] = {
    name: _adapter(name)
    for name in ("station", "status", "microphones", "storage", "detection_timeline", "alerts")
}


def utc_text(value: datetime) -> str:
    """RFC 3339 in UTC with ``Z``, as the contract writes a time."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def coarse(station: dict[str, Any]) -> dict[str, Any]:
    """The ``station`` document with its location rounded and without elevation."""
    location = station.get("location")
    if not isinstance(location, dict):
        return station
    rounded = dict(location)
    for axis in ("latitude", "longitude"):
        if isinstance(rounded.get(axis), int | float):
            rounded[axis] = round(float(rounded[axis]), LOCATION_DECIMALS)
    rounded["elevation_m"] = None
    return {**station, "location": rounded}


def timeline_start(timezone: str, now: datetime) -> datetime:
    """Midnight :data:`TIMELINE_DAYS` days before today, in the station's zone, as UTC."""
    try:
        zone: Any = ZoneInfo(timezone)
    except ZoneInfoNotFoundError, ValueError:
        zone = UTC
    today = now.astimezone(zone).date()
    midnight = datetime.combine(today - timedelta(days=TIMELINE_DAYS), time(), tzinfo=zone)
    return midnight.astimezone(UTC)


def _shaped(part: str, document: Any) -> Any:
    """``document`` if it has the contract's shape for ``part``, else ``None``."""
    if document is None:
        return None
    try:
        _SHAPES[part].validate_python(document)
    except ValidationError as exc:
        logger.warning("fleet_agent.part_unreadable", part=part, errors=exc.error_count())
        return None
    return document


class Collector:
    """Reads the Station API and remembers what a report needs across intervals."""

    def __init__(self, client: httpx.AsyncClient, *, token_file: Path | None = None) -> None:
        """Read through ``client``, whose ``base_url`` is the Station API."""
        self._client = client
        self._token_file = token_file
        self._token: str | None = None
        self._station: dict[str, Any] | None = None
        self._timeline: dict[str, Any] | None = None
        self._timeline_read_at: datetime | None = None
        self._failing: set[str] = set()

    def _reload_token(self) -> str | None:
        """Read the station-owned viewer token from ``token_file`` (ADR-0034 §5.2)."""
        if self._token_file is None:
            return None
        try:
            raw = self._token_file.read_text(encoding="utf-8").strip()
        except OSError:
            self._token = None
            return None
        self._token = raw or None
        return self._token

    def _auth_headers(self) -> dict[str, str]:
        if self._token_file is None:
            return {}
        token = self._token if self._token is not None else self._reload_token()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        """The JSON document at ``path``, or ``None`` if it cannot be had."""
        try:
            response = await self._client.get(
                API_PREFIX + path, params=params, headers=self._auth_headers()
            )
            if response.status_code == 401 and self._token_file is not None:
                refreshed = self._reload_token()
                if refreshed:
                    response = await self._client.get(
                        API_PREFIX + path,
                        params=params,
                        headers={"Authorization": f"Bearer {refreshed}"},
                    )
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPError, ValueError:
            if path not in self._failing:
                # Logged once when it starts failing, not every minute.
                logger.warning("fleet_agent.read_failed", path=path)
                self._failing.add(path)
            return None
        if path in self._failing:
            logger.info("fleet_agent.read_recovered", path=path)
            self._failing.discard(path)
        return document

    async def _paged(self, path: str) -> list[Any] | None:
        items: list[Any] = []
        params: dict[str, str] | None = None
        for _ in range(MAX_PAGES):
            page = await self._get(path, params)
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                return None
            items.extend(page["items"])
            if not page.get("next_cursor"):
                return items
            params = {"cursor": str(page["next_cursor"])}
        return items

    async def _microphones(self) -> list[Any] | None:
        return await self._paged("/microphones")

    async def _alerts(self) -> list[Any] | None:
        return await self._paged("/alerts")

    async def _detection_timeline(self, timezone: str, now: datetime) -> Any:
        due = self._timeline_read_at is None or now - self._timeline_read_at >= TIMELINE_EVERY
        if due:
            start = timeline_start(timezone, now)
            document = _shaped(
                "detection_timeline",
                await self._get(
                    "/stats/detections/timeline", {"bucket": "day", "from": utc_text(start)}
                ),
            )
            if document is not None:
                self._timeline, self._timeline_read_at = document, now
            else:
                # Read again next interval; until then nothing stale is sent.
                self._timeline, self._timeline_read_at = None, None
        return self._timeline

    async def collect(self, now: datetime) -> dict[str, Any] | None:
        """The parts of a report; ``None`` while no ``station`` document was ever read."""
        station = _shaped("station", await self._get("/station"))
        if station is not None:
            self._station = coarse(station)
        if self._station is None:
            return None
        return {
            "station": self._station,
            "status": _shaped("status", await self._get("/station/status")),
            "microphones": _shaped("microphones", await self._microphones()),
            "storage": _shaped("storage", await self._get("/storage")),
            "detection_timeline": await self._detection_timeline(
                str(self._station.get("timezone") or "UTC"), now
            ),
            "alerts": _shaped("alerts", await self._alerts()),
        }
