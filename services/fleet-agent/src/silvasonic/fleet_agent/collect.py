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
    slowly and cost the API the most.  ``from`` is always ceiled to a whole
    UTC hour.  When rollups in the 7-day window contain more than one model
    of an analyzer (HTTP ``422`` on ``model_id``), the agent resolves the
    active model of each conflicting analyzer and combines it with the other
    analyzers' daily timelines.
*   **Station API authentication (ADR-0034 §5.2).**  When a token file is
    configured, the agent reads it safely, caches the Bearer token in memory,
    and on HTTP ``401`` re-reads the file once to pick up an atomic rotation.
"""

import contextlib
import errno
import os
import re
import stat
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from pydantic import TypeAdapter, ValidationError
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.core.schemas.species import SPECIES_CATEGORY_ORDER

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

#: Maximum bytes read from the station-owned API token file (ADR-0034 §5.2).
MAX_STATION_TOKEN_BYTES = 4096

#: Maximum characters of a 4xx response's ``detail`` written to the log.
MAX_ERROR_DETAIL_CHARS = 300

_MIXED_MODELS_PATTERN = re.compile(r"\bmodels of (\S+) \(([^)]+)\)")
_SLUG_SEPARATOR = re.compile(r"[^a-z0-9]+")
_CATEGORY_RANK: dict[str, int] = {
    category: index for index, category in enumerate(SPECIES_CATEGORY_ORDER)
}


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


def _ceil_utc_hour(moment: datetime) -> datetime:
    """Round ``moment`` up to the next whole UTC hour (unchanged if already on one)."""
    utc = moment.astimezone(UTC)
    floored = utc.replace(minute=0, second=0, microsecond=0)
    if utc == floored:
        return floored
    return floored + timedelta(hours=1)


def timeline_start(timezone: str, now: datetime) -> datetime:
    """Midnight :data:`TIMELINE_DAYS` days before today, ceiled to a whole UTC hour."""
    try:
        zone: Any = ZoneInfo(timezone)
    except ZoneInfoNotFoundError, ValueError:
        zone = UTC
    today = now.astimezone(zone).date()
    midnight = datetime.combine(today - timedelta(days=TIMELINE_DAYS), time(), tzinfo=zone)
    return _ceil_utc_hour(midnight)


def _analyzers_from_status(status: Any) -> set[str]:
    """Analyzer ids advertised by ``StationStatus.components`` (``kind == 'analysis'``)."""
    if not isinstance(status, dict):
        return set()
    components = status.get("components")
    if not isinstance(components, list):
        return set()
    return {
        str(component["id"])
        for component in components
        if isinstance(component, dict)
        and component.get("kind") == "analysis"
        and isinstance(component.get("id"), str)
        and component["id"]
    }


def _merge_timelines(timelines: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-analyzer ``DetectionTimeline`` documents into one timeline by bucket start."""
    primary = timelines[0]
    if len(timelines) == 1:
        return primary
    counts: dict[str, int] = {}
    species: dict[str, int] = {}
    order: dict[str, datetime] = {}
    categories_by_day: dict[str, dict[str, tuple[str, int, int]]] = {}
    missing_categories: set[str] = set()
    for doc in timelines:
        items = doc.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            start = item.get("start")
            det = item.get("detection_count")
            sp = item.get("species_count")
            if (
                not isinstance(start, str)
                or isinstance(det, bool)
                or not isinstance(det, int)
                or isinstance(sp, bool)
                or not isinstance(sp, int)
            ):
                continue
            try:
                parsed = datetime.fromisoformat(start)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                continue
            key = utc_text(parsed)
            order.setdefault(key, parsed.astimezone(UTC))
            counts[key] = counts.get(key, 0) + det
            species[key] = species.get(key, 0) + sp
            raw_cats = item.get("categories")
            if not isinstance(raw_cats, list):
                missing_categories.add(key)
                continue
            day_cats = categories_by_day.setdefault(key, {})
            for entry in raw_cats:
                if not isinstance(entry, dict):
                    missing_categories.add(key)
                    break
                cat = entry.get("category")
                record_type = entry.get("record_type")
                cat_det = entry.get("detection_count")
                cat_sp = entry.get("species_count")
                if (
                    not isinstance(cat, str)
                    or not cat
                    or record_type not in ("species", "sound_class")
                    or isinstance(cat_det, bool)
                    or not isinstance(cat_det, int)
                    or isinstance(cat_sp, bool)
                    or not isinstance(cat_sp, int)
                ):
                    missing_categories.add(key)
                    break
                prev = day_cats.get(cat)
                if prev is None:
                    day_cats[cat] = (record_type, cat_det, cat_sp)
                else:
                    day_cats[cat] = (prev[0], prev[1] + cat_det, prev[2] + cat_sp)

    merged_items: list[dict[str, Any]] = []
    for key in sorted(order, key=order.__getitem__):
        merged_item: dict[str, Any] = {
            "start": key,
            "detection_count": counts[key],
            "species_count": species[key],
        }
        if key not in missing_categories and key in categories_by_day:
            day_cats = categories_by_day[key]
            ordered = sorted(
                day_cats,
                key=lambda cat: (_CATEGORY_RANK.get(cat, len(_CATEGORY_RANK)), cat),
            )
            merged_item["categories"] = [
                {
                    "category": cat,
                    "record_type": day_cats[cat][0],
                    "detection_count": day_cats[cat][1],
                    "species_count": day_cats[cat][2],
                }
                for cat in ordered
            ]
        merged_items.append(merged_item)
    return {
        "bucket": primary.get("bucket"),
        "timezone": primary.get("timezone"),
        "items": merged_items,
    }


def _error_detail(response: httpx.Response) -> str | None:
    """Extract RFC 9457 ``detail`` (and field details) from ``response``, capped to 300 chars."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    parts: list[str] = []
    top = body.get("detail")
    if isinstance(top, str) and top.strip():
        parts.append(top.strip())
    errors = body.get("errors")
    if isinstance(errors, list):
        field_details = [
            err["detail"].strip()
            for err in errors
            if isinstance(err, dict)
            and isinstance(err.get("detail"), str)
            and err["detail"].strip()
        ]
        if field_details:
            parts.append("; ".join(field_details))
    if not parts:
        return None
    return ": ".join(parts)[:MAX_ERROR_DETAIL_CHARS]


def _mixed_model_candidates(response: httpx.Response) -> tuple[str, list[str]] | None:
    """Return ``(analyzer, model_ids)`` from a Station API mixed-model ``422``, else ``None``.

    Reads the structured ``analyzer`` and ``model_ids`` fields of the RFC 9457
    problem document first.  Falls back to parsing the field error prose only
    for Station API releases predating those fields (removable in v0.11.0).
    """
    if response.status_code != 422:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None

    raw_analyzer = body.get("analyzer")
    raw_model_ids = body.get("model_ids")
    if isinstance(raw_analyzer, str) and raw_analyzer.strip() and isinstance(raw_model_ids, list):
        candidates = [
            item.strip() for item in raw_model_ids if isinstance(item, str) and item.strip()
        ]
        if len(candidates) >= 2:
            return raw_analyzer.strip(), candidates

    # Legacy prose fallback for Station API <= v0.9.6; removable in v0.11.0.
    errors = body.get("errors")
    if not isinstance(errors, list):
        return None
    for error in errors:
        if not isinstance(error, dict):
            continue
        if error.get("pointer") != "model_id" or error.get("code") != "not_supported":
            continue
        detail = error.get("detail")
        if not isinstance(detail, str):
            continue
        match = _MIXED_MODELS_PATTERN.search(detail)
        if match is None:
            continue
        analyzer = match.group(1)
        candidates = [item.strip() for item in match.group(2).split(",") if item.strip()]
        if len(candidates) >= 2:
            return analyzer, candidates
    return None


def _latest_rollup_hour(document: Any) -> tuple[datetime, int] | None:
    """Return ``(latest_start_utc, detection_count)`` from a timeline response, or ``None``."""
    if not isinstance(document, dict):
        return None
    items = document.get("items")
    if not isinstance(items, list):
        return None
    latest: tuple[datetime, int] | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_start = item.get("start")
        raw_count = item.get("detection_count")
        if (
            not isinstance(raw_start, str)
            or isinstance(raw_count, bool)
            or not isinstance(raw_count, int)
        ):
            continue
        try:
            start = datetime.fromisoformat(raw_start)
        except ValueError:
            continue
        if start.tzinfo is None:
            continue
        candidate = (start.astimezone(UTC), raw_count)
        if latest is None or candidate[0] > latest[0]:
            latest = candidate
    return latest


def _version_slug(version: str) -> str:
    """Lowercase hyphenated slug of ``version``, matching ``analysis_model_id``."""
    return _SLUG_SEPARATOR.sub("-", version.lower()).strip("-")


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


def _warn_token_unavailable(path: Path, reason: str) -> None:
    """Log why the station token file could not be used, never the token itself."""
    logger.warning("fleet_agent.station_token_unavailable", path=str(path), reason=reason)


def read_station_token(path: Path | None) -> str | None:
    """Read the station-owned API token from ``path``, or ``None`` if unavailable.

    Opens ``path`` with ``O_RDONLY | O_NONBLOCK | O_NOFOLLOW``, verifies that
    the descriptor is a regular file, reads at most :data:`MAX_STATION_TOKEN_BYTES`
    bytes, decodes UTF-8, and strips surrounding whitespace.  Missing,
    symlinked, non-regular, oversized, empty, or unreadable files return
    ``None`` and log a structured warning without ever logging token contents
    or prefixes.
    """
    if path is None:
        return None
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            _warn_token_unavailable(path, "not_regular_file")
            return None
        if info.st_size > MAX_STATION_TOKEN_BYTES:
            _warn_token_unavailable(path, "too_large")
            return None
        chunks: list[bytes] = []
        remaining = MAX_STATION_TOKEN_BYTES
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining == 0 and os.read(fd, 1):
            _warn_token_unavailable(path, "too_large")
            return None
    except FileNotFoundError:
        _warn_token_unavailable(path, "missing")
        return None
    except OSError as exc:
        reason = "symlink" if exc.errno == errno.ELOOP else exc.__class__.__name__
        _warn_token_unavailable(path, reason)
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    try:
        token = b"".join(chunks).decode("utf-8").strip()
    except UnicodeDecodeError:
        _warn_token_unavailable(path, "invalid_utf8")
        return None

    if not token:
        _warn_token_unavailable(path, "empty")
        return None
    if not token.isascii() or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token
    ):
        _warn_token_unavailable(path, "invalid_format")
        return None
    return token


class Collector:
    """Reads the Station API and remembers what a report needs across intervals."""

    def __init__(self, client: httpx.AsyncClient, token_path: Path | None = None) -> None:
        """Read through ``client``, whose ``base_url`` is the Station API.

        Args:
            client: HTTP client targeting the Station API.
            token_path: Optional path to the station-owned Bearer token file.
        """
        self._client = client
        self._token_path = token_path
        self._token: str | None = None
        self._token_loaded = False
        self._station: dict[str, Any] | None = None
        self._timeline: dict[str, Any] | None = None
        self._timeline_read_at: datetime | None = None
        self._timeline_models: dict[str, str] = {}
        self._failing: set[str] = set()
        self._logged_4xx: set[str] = set()

    def _current_token(self) -> str | None:
        if not self._token_loaded:
            self._token = read_station_token(self._token_path)
            self._token_loaded = True
        return self._token

    def _refresh_token(self) -> str | None:
        self._token = read_station_token(self._token_path)
        self._token_loaded = True
        return self._token

    @staticmethod
    def _auth_headers(token: str | None) -> dict[str, str] | None:
        if token is None:
            return None
        return {"Authorization": f"Bearer {token}"}

    async def _send(self, path: str, params: dict[str, str] | None = None) -> httpx.Response:
        """Send one GET to ``path``, refreshing the Bearer token once on HTTP ``401``."""
        response = await self._client.get(
            API_PREFIX + path,
            params=params,
            headers=self._auth_headers(self._current_token()),
        )
        if response.status_code == 401 and self._token_path is not None:
            refreshed = self._refresh_token()
            if refreshed is not None:
                response = await self._client.get(
                    API_PREFIX + path,
                    params=params,
                    headers=self._auth_headers(refreshed),
                )
        return response

    def _record_failure(self, path: str, response: httpx.Response | None = None) -> None:
        """Log read failures: once per cycle for 4xx (status + detail), once until recovery else."""
        if response is not None and 400 <= response.status_code < 500:
            if path not in self._logged_4xx:
                logger.warning(
                    "fleet_agent.read_failed",
                    path=path,
                    status=response.status_code,
                    detail=_error_detail(response),
                )
                self._logged_4xx.add(path)
            self._failing.add(path)
            return
        if path not in self._failing:
            # Logged once when it starts failing, not every minute.
            if response is not None:
                logger.warning("fleet_agent.read_failed", path=path, status=response.status_code)
            else:
                logger.warning("fleet_agent.read_failed", path=path)
            self._failing.add(path)

    def _record_recovery(self, path: str) -> None:
        if path in self._failing:
            logger.info("fleet_agent.read_recovered", path=path)
            self._failing.discard(path)

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        """The JSON document at ``path``, or ``None`` if it cannot be had."""
        try:
            response = await self._send(path, params)
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPStatusError as exc:
            self._record_failure(path, exc.response)
            return None
        except httpx.HTTPError, ValueError:
            self._record_failure(path)
            return None
        self._record_recovery(path)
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

    async def _latest_detection_version(self, analyzer: str) -> str | None:
        """Return ``model_version`` of the newest detection for ``analyzer``, or ``None``."""
        try:
            response = await self._send(
                "/detections", {"analyzer": analyzer, "limit": "1", "sort": "-started_at"}
            )
            if not response.is_success:
                return None
            body = response.json()
        except httpx.HTTPError, ValueError:
            return None
        if not isinstance(body, dict):
            return None
        items = body.get("items")
        if not isinstance(items, list) or not items:
            return None
        first = items[0]
        if not isinstance(first, dict):
            return None
        version = first.get("model_version")
        return version if isinstance(version, str) and version.strip() else None

    async def _resolve_active_model(
        self, analyzer: str, candidates: list[str], start_param: str
    ) -> str | None:
        """Pick the most recently producing model among ``candidates`` using hourly rollups."""
        scored: list[tuple[datetime, int, str]] = []
        for model_id in candidates:
            try:
                response = await self._send(
                    "/stats/detections/timeline",
                    {
                        "bucket": "hour",
                        "from": start_param,
                        "timezone": "UTC",
                        "model_id": model_id,
                    },
                )
                if not response.is_success:
                    continue
                latest = _latest_rollup_hour(response.json())
            except httpx.HTTPError, ValueError:
                continue
            if latest is not None:
                scored.append((latest[0], latest[1], model_id))
        if not scored:
            return None
        max_start = max(entry[0] for entry in scored)
        leaders = [entry for entry in scored if entry[0] == max_start]
        if len(leaders) == 1:
            return leaders[0][2]
        version = await self._latest_detection_version(analyzer)
        if version is not None:
            slug = _version_slug(version)
            if slug:
                matches = [entry[2] for entry in leaders if f"-{slug}-" in entry[2]]
                if len(matches) == 1:
                    return matches[0]
        return max(leaders, key=lambda entry: (entry[1], entry[2]))[2]

    async def _fetch_analyzer_timeline(
        self,
        analyzer: str,
        params: dict[str, str],
        start_param: str,
        *,
        mixed_candidates: list[str] | None = None,
        initial_response: httpx.Response | None = None,
    ) -> tuple[dict[str, Any], tuple[str, list[str]] | None] | None:
        """Read one analyzer's daily timeline, resolving its active model if mixed."""
        path = "/stats/detections/timeline"
        candidates = mixed_candidates
        response = initial_response

        if candidates is None:
            try:
                response = await self._send(path, {**params, "analyzer": analyzer})
            except httpx.HTTPError:
                self._record_failure(path)
                return None
            if response.status_code == 422 and (mixed := _mixed_model_candidates(response)):
                _, candidates = mixed

        chosen: tuple[str, list[str]] | None = None
        if candidates is not None:
            active = await self._resolve_active_model(analyzer, candidates, start_param)
            if active is None:
                self._record_failure(path, response)
                return None
            try:
                response = await self._send(path, {**params, "model_id": active})
            except httpx.HTTPError:
                self._record_failure(path)
                return None
            chosen = (active, candidates)

        assert response is not None
        try:
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPStatusError as exc:
            self._record_failure(path, exc.response)
            return None
        except ValueError:
            self._record_failure(path)
            return None
        if not isinstance(document, dict):
            self._record_failure(path)
            return None
        return document, chosen

    async def _fetch_timeline(self, start_param: str, analyzers: set[str]) -> Any:
        """Read the daily timeline, falling back per analyzer on mixed-model ``422``."""
        path = "/stats/detections/timeline"
        params = {"bucket": "day", "from": start_param, "include_categories": "true"}
        try:
            response = await self._send(path, params)
        except httpx.HTTPError:
            self._record_failure(path)
            return None

        if response.status_code == 422 and (mixed := _mixed_model_candidates(response)) is not None:
            conflicting, candidates = mixed
            primary = await self._fetch_analyzer_timeline(
                conflicting,
                params,
                start_param,
                mixed_candidates=candidates,
                initial_response=response,
            )
            if primary is None:
                return None
            primary_doc, primary_choice = primary
            docs: list[dict[str, Any]] = [primary_doc]
            selected: dict[str, tuple[str, list[str]]] = {}
            if primary_choice is not None:
                selected[conflicting] = primary_choice

            others = sorted((analyzers | set(ANALYZER_MODULES)) - {conflicting})
            for other in others:
                other_result = await self._fetch_analyzer_timeline(other, params, start_param)
                if other_result is None:
                    return None
                other_doc, other_choice = other_result
                docs.append(other_doc)
                if other_choice is not None:
                    selected[other] = other_choice

            new_models = {analyzer: choice[0] for analyzer, choice in selected.items()}
            for analyzer, (active, cand_list) in selected.items():
                if self._timeline_models.get(analyzer) != active:
                    logger.info(
                        "fleet_agent.timeline_model_selected",
                        analyzer=analyzer,
                        model_id=active,
                        candidates=cand_list,
                    )
            self._timeline_models = new_models
            self._record_recovery(path)
            return _merge_timelines(docs)

        try:
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPStatusError as exc:
            self._record_failure(path, exc.response)
            return None
        except ValueError:
            self._record_failure(path)
            return None
        self._timeline_models = {}
        self._record_recovery(path)
        return document

    async def _detection_timeline(self, timezone: str, now: datetime, analyzers: set[str]) -> Any:
        due = self._timeline_read_at is None or now - self._timeline_read_at >= TIMELINE_EVERY
        if due:
            start = timeline_start(timezone, now)
            document = _shaped(
                "detection_timeline", await self._fetch_timeline(utc_text(start), analyzers)
            )
            if document is not None:
                self._timeline, self._timeline_read_at = document, now
            else:
                # Read again next interval; until then nothing stale is sent.
                self._timeline, self._timeline_read_at = None, None
        return self._timeline

    async def collect(self, now: datetime) -> dict[str, Any] | None:
        """The parts of a report; ``None`` while no ``station`` document was ever read."""
        self._logged_4xx.clear()
        station = _shaped("station", await self._get("/station"))
        if station is not None:
            self._station = coarse(station)
        if self._station is None:
            return None
        status = _shaped("status", await self._get("/station/status"))
        return {
            "station": self._station,
            "status": status,
            "microphones": _shaped("microphones", await self._microphones()),
            "storage": _shaped("storage", await self._get("/storage")),
            "detection_timeline": await self._detection_timeline(
                str(self._station.get("timezone") or "UTC"),
                now,
                _analyzers_from_status(status),
            ),
            "alerts": _shaped("alerts", await self._alerts()),
        }
