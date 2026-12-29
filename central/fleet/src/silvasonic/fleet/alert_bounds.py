"""Bounds on station-supplied alerts at report intake (ADR-0047 §2.6, review F4).

A station's report carries its own ``alerts`` list, whose ``code`` and
``params`` are open in the shared contract so a newer station can report
conditions an older server does not know.  Without bounds at the fleet
server's door, a buggy or compromised station token could store arbitrary
text in ``stations.report`` and ``alerts`` on every report.

An alert item that breaks any bound below is dropped at intake; the rest of
the report (including valid alerts) is accepted.  Drops are counted per
station and logged at most once an hour per station.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Sequence
from typing import Any

import structlog
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import StationReport

logger = structlog.get_logger()

#: Maximum characters of an alert ``code``.
MAX_ALERT_CODE_CHARS = 64

#: Pattern every alert code follows: dot-separated lower-case ASCII segments
#: (e.g. ``storage.critical``, ``station.location_missing``).
ALERT_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")

#: Maximum keys in an alert's ``params`` mapping.
MAX_ALERT_PARAM_KEYS = 16

#: Maximum characters of any key in ``params``.
MAX_ALERT_PARAM_KEY_CHARS = 64

#: Maximum characters of any string value in ``params``.
MAX_ALERT_PARAM_STR_CHARS = 256

#: Maximum byte length of compact ASCII-escaped JSON ``params`` (2 KiB), matching SQLite storage.
MAX_ALERT_PARAMS_BYTES = 2048

#: Maximum characters of ``subject.type`` and ``subject.id`` when present.
MAX_ALERT_SUBJECT_TYPE_CHARS = 64
MAX_ALERT_SUBJECT_ID_CHARS = 128

#: Minimum monotonic seconds between drop warning logs for one station.
DROP_LOG_INTERVAL_S = 3600.0


def _is_valid_utf8(value: str) -> bool:
    """Return whether ``value`` encodes as UTF-8 (rejects lone UTF-16 surrogates)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def alert_bound_violation(alert: v1.Alert) -> str | None:
    """Return why ``alert`` breaks the intake bounds, or ``None`` if it passes."""
    if len(alert.code) > MAX_ALERT_CODE_CHARS:
        return "code_length"
    if ALERT_CODE_PATTERN.fullmatch(alert.code) is None:
        return "code_pattern"
    if alert.subject is not None:
        if (
            len(alert.subject.type) > MAX_ALERT_SUBJECT_TYPE_CHARS
            or len(alert.subject.id) > MAX_ALERT_SUBJECT_ID_CHARS
        ):
            return "subject_length"
        if not _is_valid_utf8(alert.subject.type) or not _is_valid_utf8(alert.subject.id):
            return "subject_encoding"
    params = alert.params
    if len(params) > MAX_ALERT_PARAM_KEYS:
        return "params_key_count"
    for key, value in params.items():
        if not isinstance(key, str) or len(key) > MAX_ALERT_PARAM_KEY_CHARS:
            return "params_key_length"
        if not _is_valid_utf8(key):
            return "params_encoding"
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            continue
        if isinstance(value, float):
            if not math.isfinite(value):
                return "params_value_type"
            continue
        if isinstance(value, str):
            if len(value) > MAX_ALERT_PARAM_STR_CHARS:
                return "params_value_length"
            if not _is_valid_utf8(value):
                return "params_encoding"
            continue
        return "params_value_type"
    encoded = json.dumps(params, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_ALERT_PARAMS_BYTES:
        return "params_size"
    return None


def filter_report_alerts(
    report: StationReport, document: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Drop alert items that violate intake bounds from ``document``.

    Returns the (possibly shallow-copied) document with only valid alerts
    kept, together with one violation reason per dropped alert item.
    """
    if report.alerts is None:
        return document, []
    raw_alerts = document.get("alerts")
    if not isinstance(raw_alerts, list):
        return document, []
    kept: list[Any] = []
    reasons: list[str] = []
    for item, raw in zip(report.alerts, raw_alerts, strict=True):
        violation = alert_bound_violation(item)
        if violation is not None:
            reasons.append(violation)
        else:
            kept.append(raw)
    if not reasons:
        return document, []
    return {**document, "alerts": kept}, reasons


class AlertDropTracker:
    """Counts dropped intake items per station and logs at most once an hour per station."""

    def __init__(self, *, event_name: str = "fleet.station_alerts_dropped") -> None:
        """Start with empty per-station drop counters."""
        self._event_name = event_name
        self._counts: dict[uuid.UUID, int] = {}
        self._last_logged_at: dict[uuid.UUID, float] = {}

    def count(self, station_id: uuid.UUID) -> int:
        """Total items dropped for ``station_id`` since the server started."""
        return self._counts.get(station_id, 0)

    def record(
        self, station_id: uuid.UUID, reasons: Sequence[str], *, monotonic_now: float
    ) -> bool:
        """Count ``reasons`` as dropped for ``station_id``; return whether a warning was logged."""
        if not reasons:
            return False
        total = self._counts.get(station_id, 0) + len(reasons)
        self._counts[station_id] = total
        last = self._last_logged_at.get(station_id)
        if last is not None and monotonic_now - last < DROP_LOG_INTERVAL_S:
            return False
        self._last_logged_at[station_id] = monotonic_now
        logger.warning(
            self._event_name,
            station_id=str(station_id),
            dropped=len(reasons),
            total_dropped=total,
            reasons=sorted(set(reasons)),
        )
        return True

    def forget(self, station_id: uuid.UUID) -> None:
        """Drop per-station counters when a station is deleted."""
        self._counts.pop(station_id, None)
        self._last_logged_at.pop(station_id, None)
