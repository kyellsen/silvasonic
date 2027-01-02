"""Alert codes: what can be wrong, named once for the station and the fleet.

An alert carries a ``code`` and ``params``; the client owns the wording
(contract: ``Alert``).  Every service that raises or shows an alert takes
the code from :class:`AlertCode` and its severity from
:data:`ALERT_SEVERITY` — the Station API, which derives the conditions of
one station, and the fleet server, which watches the stations from outside
(ADR-0047).  The contract keeps ``code`` an open enum, so a client must
tolerate a code it does not know yet.

:func:`alert_id` names an alert by station, code and subject, so both sides
give the same condition the same id.
"""

import uuid
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

#: How urgent an alert is (contract: ``Severity``).
type Severity = Literal["info", "warning", "critical"]


class AlertCode(StrEnum):
    """The alert codes; the value is the contract's ``code``."""

    #: A microphone that should record does not (subject: the microphone).
    RECORDING_STALLED = "recording.stalled"
    #: Fewer microphones are present than the station expects (no subject).
    MICROPHONE_MISSING = "microphone.missing"
    #: The station no longer reports to the fleet server (fleet only, no subject).
    STATION_SILENT = "station.silent"
    #: Two boards report under the same station identity (fleet only, no subject).
    STATION_DUPLICATE = "station.duplicate"
    #: The storage reached the retention level ``warning``.
    STORAGE_WARNING = "storage.warning"
    #: The storage reached the retention level ``critical`` or ``emergency``.
    STORAGE_CRITICAL = "storage.critical"
    #: A Recorder reports that the station clock follows no time source.
    CLOCK_UNSYNCED = "clock.unsynced"
    #: BirdNET is switched on, but the station has no latitude or longitude.
    STATION_LOCATION_MISSING = "station.location_missing"
    #: Uploads fail, or the Upload Worker reports a problem.
    SYNC_FAILING = "sync.failing"
    #: The archive uses its budget faster than the pace of its period allows (ADR-0040).
    SYNC_BUDGET_AHEAD = "sync.budget_ahead"
    #: The archive's budget is used up, or its period has ended (ADR-0040).
    SYNC_BUDGET_EXHAUSTED = "sync.budget_exhausted"
    #: An analyzer fails on every recording it finishes (subject: the module).
    ANALYSIS_FAILING = "analysis.failing"
    #: A switched-on analyzer finishes nothing while recordings wait (subject: the module).
    ANALYSIS_STALLED = "analysis.stalled"
    #: A working analyzer does not keep up: recordings wait for it longer than half
    #: the archive's wait for an analysis (subject: the module).
    ANALYSIS_LAGGING = "analysis.lagging"


#: The severity of every code.
ALERT_SEVERITY: Mapping[AlertCode, Severity] = MappingProxyType(
    {
        AlertCode.RECORDING_STALLED: "critical",
        AlertCode.MICROPHONE_MISSING: "warning",
        AlertCode.STATION_SILENT: "critical",
        AlertCode.STATION_DUPLICATE: "critical",
        AlertCode.STORAGE_WARNING: "warning",
        AlertCode.STORAGE_CRITICAL: "critical",
        AlertCode.CLOCK_UNSYNCED: "warning",
        AlertCode.STATION_LOCATION_MISSING: "warning",
        AlertCode.SYNC_FAILING: "warning",
        AlertCode.SYNC_BUDGET_AHEAD: "warning",
        AlertCode.SYNC_BUDGET_EXHAUSTED: "warning",
        AlertCode.ANALYSIS_FAILING: "warning",
        AlertCode.ANALYSIS_STALLED: "warning",
        AlertCode.ANALYSIS_LAGGING: "warning",
    }
)

#: The namespace of alert ids (UUIDv5); never change it, or every id changes.
ALERT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "alerts.silvasonic")


def alert_id(
    station_id: uuid.UUID | None, code: str, subject: tuple[str, str] | None = None
) -> uuid.UUID:
    """The id of an alert: UUIDv5 of the station, the code and the subject.

    ``subject`` is the ``(type, id)`` of the resource the alert is about.  The
    id stays the same while the condition holds and when it returns.
    """
    about = f"{subject[0]}:{subject[1]}" if subject is not None else ""
    return uuid.uuid5(ALERT_NAMESPACE, f"{station_id or ''}/{code}/{about}")
