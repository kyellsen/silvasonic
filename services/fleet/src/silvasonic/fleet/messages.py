"""The words of an alarm: one message when an alert is raised, one when it ends.

A message is built from an alert's row and its station's name alone, so a
message that could not be sent is the same message an hour later.  The
texts are a catalogue in English and German; the operator picks one with
``SILVASONIC_FLEET_SERVER_LANGUAGE``.

Unlike the texts of the web interface, which the client owns and resolves
from codes, these leave the server as finished sentences: a push message
and an e-mail have no client that could look a code up.

The time zone and the times in a message come from what a station
reported, so a message never fails on them: a zone the server cannot load
is UTC, and a time that lies outside the calendar in that zone is an
unknown time.  Should building a message fail all the same, the alert
leaves with the plain sentence every code has, its times in UTC: an alarm
with fewer words is better than one that never leaves.

The names of a station and a microphone are the station's own words; a
message shows them as :func:`~silvasonic.fleet.names.short_name` makes
them.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from silvasonic.core.schemas.alerts import AlertCode
from silvasonic.fleet.alerting import NOT_EXPECTED, RECORDING
from silvasonic.fleet.names import short_name

logger = structlog.get_logger()

type Language = Literal["en", "de"]

_SILENT = AlertCode.STATION_SILENT.value
_STALLED = AlertCode.RECORDING_STALLED.value
_DUPLICATE = AlertCode.STATION_DUPLICATE.value

_EN: Mapping[str, str] = {
    "time": "%Y-%m-%d %H:%M %Z",
    "unknown_time": "an unknown time",
    "unknown_duration": "an unknown time",
    "microphone": "a microphone",
    "silent.raised.title": "{station} is silent",
    "silent.raised.body": ("No report since {last_report}. The station or its connection is down."),
    "silent.resolved.title": "{station} reports again",
    "silent.resolved.body": "It was silent for {duration}, since {last_report}.",
    "silent.kept_running": "The station kept running; {dropped} reports did not arrive.",
    "silent.kept_running_one": "The station kept running; 1 report did not arrive.",
    "silent.kept_running_none": "The station kept running.",
    "silent.restarted": "The station restarted {uptime} ago.",
    "stalled.raised.title": "{station}: {microphone} records nothing",
    "stalled.raised.body": "No segment since {last_segment}.",
    "stalled.raised.never.body": "It has not recorded a segment yet.",
    "stalled.recording.title": "{station}: {microphone} records again",
    "stalled.recording.body": "It recorded nothing for {duration}, since {last_segment}.",
    "stalled.recording.never.body": "It recorded nothing for {duration}.",
    "stalled.not_expected.title": "{station}: {microphone} is no longer meant to record",
    "stalled.not_expected.body": (
        "It was switched off, removed or is no longer enrolled. "
        "It had recorded nothing since {last_segment}."
    ),
    "stalled.not_expected.never.body": (
        "It was switched off, removed or is no longer enrolled. It had not recorded a segment."
    ),
    "duplicate.raised.title": "{station} has a duplicate identity",
    "duplicate.raised.body": "Reports alternate between board serials {serial_a} and {serial_b}.",
    "duplicate.resolved.title": "{station} no longer has a duplicate identity",
    "duplicate.resolved.body": (
        "Only one board has reported since {last_flip}. The overlap lasted {duration}."
    ),
    "other.raised.title": "{station}: {code}",
    "other.raised.body": "Raised at {raised}.",
    "other.resolved.title": "{station}: {code} is over",
    "other.resolved.body": "Raised at {raised}, over at {resolved}.",
}

# German on purpose: these are the sentences a German-speaking operator
# receives as a push message or an e-mail (SILVASONIC_FLEET_SERVER_LANGUAGE=de).
_DE: Mapping[str, str] = {
    "time": "%d.%m.%Y %H:%M %Z",
    "unknown_time": "unbekannter Zeit",
    "unknown_duration": "unbekannte Zeit",
    "microphone": "ein Mikrofon",
    "silent.raised.title": "{station} meldet sich nicht",
    "silent.raised.body": (
        "Kein Bericht seit {last_report}. Die Station oder ihre Verbindung ist ausgefallen."
    ),
    "silent.resolved.title": "{station} meldet sich wieder",
    "silent.resolved.body": "Sie war {duration} still, seit {last_report}.",
    "silent.kept_running": "Die Station lief weiter; {dropped} Berichte kamen nicht an.",
    "silent.kept_running_one": "Die Station lief weiter; 1 Bericht kam nicht an.",
    "silent.kept_running_none": "Die Station lief weiter.",
    "silent.restarted": "Die Station ist vor {uptime} neu gestartet.",
    "stalled.raised.title": "{station}: {microphone} nimmt nicht auf",
    "stalled.raised.body": "Kein Segment seit {last_segment}.",
    "stalled.raised.never.body": "Es hat noch kein Segment aufgenommen.",
    "stalled.recording.title": "{station}: {microphone} nimmt wieder auf",
    "stalled.recording.body": "Es hat {duration} nichts aufgenommen, seit {last_segment}.",
    "stalled.recording.never.body": "Es hat {duration} nichts aufgenommen.",
    "stalled.not_expected.title": "{station}: {microphone} soll nicht mehr aufnehmen",
    "stalled.not_expected.body": (
        "Es wurde abgeschaltet, entfernt oder ist nicht mehr angemeldet. "
        "Seit {last_segment} hatte es nichts aufgenommen."
    ),
    "stalled.not_expected.never.body": (
        "Es wurde abgeschaltet, entfernt oder ist nicht mehr angemeldet. "
        "Es hatte noch kein Segment aufgenommen."
    ),
    "duplicate.raised.title": "{station} hat eine doppelte Identität",
    "duplicate.raised.body": (
        "Berichte wechseln zwischen den Seriennummern {serial_a} und {serial_b}."
    ),
    "duplicate.resolved.title": "{station} hat keine doppelte Identität mehr",
    "duplicate.resolved.body": (
        "Seit {last_flip} meldet sich nur noch ein Board. Die Überschneidung dauerte {duration}."
    ),
    "other.raised.title": "{station}: {code}",
    "other.raised.body": "Ausgelöst um {raised}.",
    "other.resolved.title": "{station}: {code} ist vorbei",
    "other.resolved.body": "Ausgelöst um {raised}, vorbei um {resolved}.",
}

CATALOGUE: Mapping[str, Mapping[str, str]] = {"en": _EN, "de": _DE}


@dataclass(frozen=True)
class Message:
    """What leaves through a channel."""

    title: str
    body: str
    #: ``True`` for a raised alert, ``False`` for the news that it is over.
    urgent: bool


@dataclass(frozen=True)
class Notice:
    """What a message says: an alert, and the station it concerns."""

    station_name: str
    #: The station's IANA time zone; times in the message are in it.
    timezone: str
    code: str
    params: Mapping[str, Any]
    raised_at: datetime
    resolved_at: datetime | None


def span(seconds: float) -> str:
    """A duration as a person reads it: ``40 min``, ``3 h 10 min``, ``2 d 4 h``.

    ``d``, ``h`` and ``min`` are the unit symbols in both languages.
    """
    minutes = max(0, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def kept_running(uptime_s: Any, duration_s: Any) -> bool | None:
    """Whether a station ran through its silence; ``None`` when the report does not tell.

    A station that has been up for longer than it was silent did not
    restart: its connection was down, not the station.
    """
    numbers = (int, float)
    if not isinstance(uptime_s, numbers) or not isinstance(duration_s, numbers):
        return None
    if isinstance(uptime_s, bool) or isinstance(duration_s, bool):
        return None
    return uptime_s >= duration_s


class _Words:
    """The catalogue of one language, with the formats of times and durations."""

    def __init__(self, language: Language, timezone: str) -> None:
        self.texts = CATALOGUE[language]
        try:
            self.zone: ZoneInfo | Any = ZoneInfo(timezone)
        except ZoneInfoNotFoundError, ValueError, OSError:
            # OSError: a name too long for a file name (ZoneInfo reads a file).
            self.zone = UTC

    def time(self, value: Any) -> str:
        """A time in the station's zone; accepts a datetime or a stored RFC 3339 text."""
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                value = None
        if not isinstance(value, datetime):
            return self.texts["unknown_time"]
        try:
            return value.astimezone(self.zone).strftime(self.texts["time"])
        except OverflowError, ValueError:
            # A time near year 1 or 9999 that leaves the calendar in this zone.
            return self.texts["unknown_time"]

    def duration(self, seconds: Any) -> str:
        if isinstance(seconds, bool) or not isinstance(seconds, int | float):
            return self.texts["unknown_duration"]
        return span(seconds)

    def text(self, key: str, **values: Any) -> str:
        return self.texts[key].format(**values)


def _silent(notice: Notice, words: _Words) -> tuple[str, str]:
    params = notice.params
    values = {
        "station": notice.station_name,
        "last_report": words.time(params.get("last_report_at")),
    }
    if notice.resolved_at is None:
        return words.text("silent.raised.title", **values), words.text(
            "silent.raised.body", **values
        )
    duration_s, uptime_s = params.get("duration_s"), params.get("uptime_s")
    body = words.text("silent.resolved.body", duration=words.duration(duration_s), **values)
    ran = kept_running(uptime_s, duration_s)
    if ran is True:
        dropped = params.get("dropped_count")
        dropped = dropped if isinstance(dropped, int) and not isinstance(dropped, bool) else 0
        key = {0: "silent.kept_running_none", 1: "silent.kept_running_one"}.get(
            dropped, "silent.kept_running"
        )
        body += " " + words.text(key, dropped=dropped)
    elif ran is False:
        body += " " + words.text("silent.restarted", uptime=words.duration(uptime_s))
    return words.text("silent.resolved.title", **values), body


def _stalled(notice: Notice, words: _Words) -> tuple[str, str]:
    params = notice.params
    has_segment_time = params.get("last_segment_at") is not None
    values = {
        "station": notice.station_name,
        "microphone": params.get("microphone_name") or words.text("microphone"),
        "last_segment": words.time(params.get("last_segment_at")),
        "duration": words.duration(params.get("duration_s")),
    }
    if notice.resolved_at is None:
        kind = "raised"
    elif params.get("resolution") == NOT_EXPECTED:
        kind = NOT_EXPECTED
    else:
        kind = RECORDING
    body_key = f"stalled.{kind}.body" if has_segment_time else f"stalled.{kind}.never.body"
    return (
        words.text(f"stalled.{kind}.title", **values),
        words.text(body_key, **values),
    )


def _duplicate(notice: Notice, words: _Words) -> tuple[str, str]:
    params = notice.params
    serials = sorted(
        [
            short_name(str(params.get("board_serial") or "unknown")),
            short_name(str(params.get("previous_board_serial") or "unknown")),
        ]
    )
    values = {
        "station": notice.station_name,
        "serial_a": serials[0],
        "serial_b": serials[1],
        "last_flip": words.time(params.get("duplicate_seen_at")),
        "duration": words.duration(params.get("duration_s")),
    }
    kind = "raised" if notice.resolved_at is None else "resolved"
    return (
        words.text(f"duplicate.{kind}.title", **values),
        words.text(f"duplicate.{kind}.body", **values),
    )


def _other(notice: Notice, words: _Words) -> tuple[str, str]:
    kind = "raised" if notice.resolved_at is None else "resolved"
    values = {
        "station": notice.station_name,
        "code": short_name(notice.code),
        "raised": words.time(notice.raised_at),
        "resolved": words.time(notice.resolved_at),
    }
    return words.text(f"other.{kind}.title", **values), words.text(f"other.{kind}.body", **values)


def message_for(notice: Notice, *, language: Language, public_url: str | None = None) -> Message:
    """The message for an alert: that it was raised, or, once resolved, that it is over.

    Args:
        notice: The alert and its station.
        language: The catalogue to take the sentences from.
        public_url: The address of the Console; it closes the message when given.
    """
    params = dict(notice.params)
    if isinstance(params.get("microphone_name"), str):
        params["microphone_name"] = short_name(params["microphone_name"])
    notice = replace(notice, station_name=short_name(notice.station_name), params=params)
    build = {_SILENT: _silent, _STALLED: _stalled, _DUPLICATE: _duplicate}.get(notice.code, _other)
    try:
        title, body = build(notice, _Words(language, notice.timezone))
    except Exception as exc:
        logger.warning("fleet.message_plain", code=notice.code, error=type(exc).__name__)
        title, body = _other(notice, _Words(language, "UTC"))
    if public_url:
        body += "\n" + public_url
    return Message(title=title, body=body, urgent=notice.resolved_at is None)
