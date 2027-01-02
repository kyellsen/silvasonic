"""Fleet lifecycle commands: ``status``, ``deliver``, and ``retire`` (ADR-0057 §2.1, §2.7).

Standard library only (Python 3.12+). None of the three commands touches a
storage medium, starts a root child, or invokes ``sudo``. All ledger reads,
writes, claims, fleet HTTP calls, and secret/control-character sanitization
reuse the existing modules in ``deploy/provision/_provision/``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import shlex
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import batch, fleet_client, ledger, poll
from _provision.secrets import SecretRedactor, sanitize_terminal_text

ConfirmFn = Callable[[str], str]
ProgressFn = Callable[[str], None]

#: Exit codes documented in ``provision.py --help`` and ``docs/deployment/provisioning.md``.
EXIT_OK: int = 0
EXIT_ERROR: int = 1
EXIT_USAGE: int = 2
#: ``status``: one or more stations need attention (or torn ledger tail); ``deliver``: not all went.
EXIT_ATTENTION: int = 3
#: ``status``: the fleet server could not be asked (unreachable, auth refused, or unconfigured).
EXIT_SERVER_UNAVAILABLE: int = 4

#: Threshold after which an unseen written/replaced station points to the bootloader first (§2.6).
UNSEEN_BOOTLOADER_THRESHOLD: dt.timedelta = dt.timedelta(minutes=10)

#: Default first-boot follow timeout (30 minutes) and poll interval (R7a).
FOLLOW_TIMEOUT_S: float = 30.0 * 60.0
FOLLOW_POLL_INTERVAL_S: float = 5.0
FOLLOW_UNSEEN_WARN_S: float = UNSEEN_BOOTLOADER_THRESHOLD.total_seconds()

#: All lifecycle values accepted by ``GET /api/v1/stations?lifecycle=...``.
ALL_LIFECYCLES: tuple[str, ...] = ("prepared", "delivered", "reporting", "retired")

_COMPLETED_EVENT_KINDS: frozenset[str] = frozenset(
    {"written", "enrolled", "delivered", "replaced", "retired"}
)


class LifecycleError(RuntimeError):
    """Raised when a lifecycle command fails validation or is aborted."""


def format_utc_rfc3339(value: dt.datetime | str | None) -> str | None:
    """Format an aware timestamp or ISO string as UTC RFC 3339 with trailing ``Z``."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    parsed = parse_utc_timestamp(value)
    if parsed is None:
        return None
    return parsed.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc_timestamp(raw: str | None) -> dt.datetime | None:
    """Parse an RFC 3339 / ISO-8601 timestamp string into an aware UTC ``datetime``."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _is_seen_since_written(*, written_at: str | None, last_seen_at: str | None) -> bool:
    """Return True iff the server has a report at or after the medium's write/replace (M3)."""
    last_seen_dt = parse_utc_timestamp(last_seen_at)
    if last_seen_dt is None:
        return False
    written_dt = parse_utc_timestamp(written_at)
    return written_dt is None or last_seen_dt >= written_dt


def _clean_server_str(value: Any, *, redactor: SecretRedactor) -> str | None:
    if not isinstance(value, str):
        return None
    return sanitize_terminal_text(redactor.redact(value))


def _prompt_stderr(prompt: str) -> str:
    """Write interactive confirmation *prompt* to stderr so stdout stays pure (L7)."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if line == "":
        raise EOFError("EOF when reading confirmation response")
    return line.rstrip("\r\n")


@dataclass(frozen=True)
class _LedgerStationSummary:
    """Derived ledger facts for one station."""

    name: str
    host: str
    station_id: str | None
    written: bool
    written_at: str | None
    ledger_state: str
    token_status: str
    has_unfinished_write: bool
    has_unfinished_replace: bool
    has_open_revocation: bool
    has_delivered_event: bool
    is_retired: bool
    latest_completed: ledger.LedgerEvent | None
    last_event: ledger.LedgerEvent | None
    in_progress: bool = False
    in_progress_pid: int | None = None


def _summarize_ledger_station(
    name: str,
    host: str,
    events: Sequence[ledger.LedgerEvent],
    claim_rec: Mapping[str, Any],
    *,
    exclude_self_claim: bool = False,
) -> _LedgerStationSummary:
    live_claim = ledger.is_live_claim_entry(claim_rec, exclude_self=exclude_self_claim)
    raw_pid = claim_rec.get("pid") if live_claim else None
    live_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None

    if not events:
        if live_claim:
            claim_sid = (
                claim_rec.get("station_id")
                if isinstance(claim_rec.get("station_id"), str)
                else None
            )
            return _LedgerStationSummary(
                name=name,
                host=host,
                station_id=claim_sid,
                written=False,
                written_at=None,
                ledger_state="in_progress",
                token_status="none",
                has_unfinished_write=False,
                has_unfinished_replace=False,
                has_open_revocation=False,
                has_delivered_event=False,
                is_retired=False,
                latest_completed=None,
                last_event=None,
                in_progress=True,
                in_progress_pid=live_pid,
            )
        return _LedgerStationSummary(
            name=name,
            host=host,
            station_id=None,
            written=False,
            written_at=None,
            ledger_state="not_written",
            token_status="none",
            has_unfinished_write=False,
            has_unfinished_replace=False,
            has_open_revocation=False,
            has_delivered_event=False,
            is_retired=False,
            latest_completed=None,
            last_event=None,
        )

    last = events[-1]
    station_id = last.station_id
    completed_indices = [i for i, ev in enumerate(events) if ev.event in _COMPLETED_EVENT_KINDS]
    has_delivered = any(ev.event == "delivered" for ev in events)
    is_retired = last.event == "retired"

    if not completed_indices:
        if live_claim:
            return _LedgerStationSummary(
                name=name,
                host=last.host,
                station_id=station_id,
                written=False,
                written_at=None,
                ledger_state="in_progress",
                token_status="none",
                has_unfinished_write=False,
                has_unfinished_replace=False,
                has_open_revocation=False,
                has_delivered_event=False,
                is_retired=False,
                latest_completed=None,
                last_event=last,
                in_progress=True,
                in_progress_pid=live_pid,
            )
        non_refused_started = [
            ev
            for ev in events
            if ev.event == "started" and not ledger.is_started_event_refused(ev, claim_rec)
        ]
        if non_refused_started:
            return _LedgerStationSummary(
                name=name,
                host=last.host,
                station_id=station_id,
                written=False,
                written_at=None,
                ledger_state="interrupted_write",
                token_status="none",
                has_unfinished_write=True,
                has_unfinished_replace=False,
                has_open_revocation=False,
                has_delivered_event=False,
                is_retired=False,
                latest_completed=None,
                last_event=last,
            )
        # Only pre-write refused attempts exist: medium was never written.
        return _LedgerStationSummary(
            name=name,
            host=host,
            station_id=station_id,
            written=False,
            written_at=None,
            ledger_state="not_written",
            token_status="none",
            has_unfinished_write=False,
            has_unfinished_replace=False,
            has_open_revocation=False,
            has_delivered_event=False,
            is_retired=False,
            latest_completed=None,
            last_event=last,
        )

    last_completed_idx = completed_indices[-1]
    last_completed = events[last_completed_idx]
    tail_events = events[last_completed_idx + 1 :]
    tail_started = [ev for ev in tail_events if ev.event == "started"]
    has_unfinished_replace = (
        (not is_retired)
        and (not live_claim)
        and any(not ledger.is_started_event_refused(ev, claim_rec) for ev in tail_started)
    )

    # Current medium written timestamp: latest `written` or `replaced` event.
    written_at_raw: str | None = None
    for ev in reversed(events):
        if ev.event in {"written", "replaced"}:
            written_at_raw = ev.timestamp
            break
    if written_at_raw is None:
        written_at_raw = last_completed.timestamp
    written_at = format_utc_rfc3339(written_at_raw)

    # Effective token status on the medium.
    if is_retired:
        token_status = "revoked"
    else:
        raw_ts = last_completed.token_status
        if raw_ts is None:
            for ev in reversed(events[: last_completed_idx + 1]):
                if ev.token_status is not None:
                    raw_ts = ev.token_status
                    break
        if raw_ts == "minted":
            token_status = "on_medium"
        elif raw_ts == "pending":
            token_status = "pending"
        else:
            token_status = "none"

    # Open revocations: unrevoked older tokens or possible stray server token from the last
    # completed event or a refused (pre-write) replace attempt; non-refused interrupted replaces
    # are already routed to `replace` (which revokes stray tokens itself, Review 2 F2).
    pending_rev_ids = [
        tid for tid in last_completed.unrevoked_token_ids if tid != last_completed.token_id
    ]
    refused_tail_started = [
        ev for ev in tail_started if ledger.is_started_event_refused(ev, claim_rec)
    ]
    tail_has_stray = any(
        ev.token_may_exist_on_server or bool(ev.unrevoked_token_ids) for ev in refused_tail_started
    )
    has_open_revocation = (not is_retired) and (
        bool(pending_rev_ids) or last_completed.token_may_exist_on_server or tail_has_stray
    )

    return _LedgerStationSummary(
        name=name,
        host=last.host,
        station_id=station_id,
        written=True,
        written_at=written_at,
        ledger_state=last_completed.event,
        token_status=token_status,
        has_unfinished_write=False,
        has_unfinished_replace=has_unfinished_replace,
        has_open_revocation=has_open_revocation,
        has_delivered_event=has_delivered,
        is_retired=is_retired,
        latest_completed=last_completed,
        last_event=last,
        in_progress=live_claim,
        in_progress_pid=live_pid,
    )


def _extract_report_microphones(
    server_doc: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]] | None:
    """Return the reported ``microphones`` entries when present, else ``None``."""
    if server_doc is None or server_doc.get("last_report_at") is None:
        return None
    report = server_doc.get("report")
    if not isinstance(report, Mapping):
        return None
    raw_mics = report.get("microphones")
    if not isinstance(raw_mics, list):
        return None
    return [mic for mic in raw_mics if isinstance(mic, Mapping)]


def _count_accounted_microphones(raw_mics: Sequence[Mapping[str, Any]]) -> int:
    """Count microphones accounted for by the R1 rule (without importing ``silvasonic.core``).

    Accounted groups (mutually exclusive):
    - switched off on purpose (``enabled is False``), plugged in or not;
    - enabled and connected (any enrolment state);
    - enabled, enrolled, and disconnected (already carries ``microphone_not_connected``).
    """
    accounted = 0
    for mic in raw_mics:
        enabled = mic.get("enabled")
        connection = mic.get("connection_state")
        enrolment = mic.get("enrollment_state")
        if enabled is False or (
            enabled is True
            and (
                connection == "connected"
                or (enrolment == "enrolled" and connection == "disconnected")
            )
        ):
            accounted += 1
    return accounted


def _count_disconnected_enrolled_mics(server_doc: Mapping[str, Any] | None) -> int:
    """Count enabled, enrolled microphones reported as ``disconnected``."""
    raw_mics = _extract_report_microphones(server_doc)
    if raw_mics is None:
        return 0
    return sum(
        1
        for mic in raw_mics
        if mic.get("enabled") is True
        and mic.get("enrollment_state") == "enrolled"
        and mic.get("connection_state") == "disconnected"
    )


def _count_connected_not_enrolled_mics(raw_mics: Sequence[Mapping[str, Any]]) -> int:
    """Count enabled, connected microphones that are not enrolled (``pending`` or ``ignored``)."""
    return sum(
        1
        for mic in raw_mics
        if mic.get("enabled") is True
        and mic.get("connection_state") == "connected"
        and mic.get("enrollment_state") != "enrolled"
    )


def _count_connected_disabled_mics(raw_mics: Sequence[Mapping[str, Any]]) -> int:
    """Count connected microphones switched off on purpose (``enabled is False``)."""
    return sum(
        1
        for mic in raw_mics
        if mic.get("enabled") is False and mic.get("connection_state") == "connected"
    )


def _extract_missing_count(server_doc: Mapping[str, Any] | None) -> int | None:
    """Return ``report.status.recording.missing_count`` when reported, else ``None``."""
    if server_doc is None or server_doc.get("last_report_at") is None:
        return None
    report = server_doc.get("report")
    if not isinstance(report, Mapping):
        return None
    status = report.get("status")
    rec = status.get("recording") if isinstance(status, Mapping) else None
    if not isinstance(rec, Mapping):
        return None
    raw_missing = rec.get("missing_count")
    if isinstance(raw_missing, int) and not isinstance(raw_missing, bool) and raw_missing >= 0:
        return raw_missing
    return None


def _missing_microphone_total(
    *,
    missing_count: int,
    rec_count: int | None,
    exp_count: int | None,
    min_expected: int = 0,
) -> tuple[int, int]:
    """Return ``(recording_count, total_expected)`` for missing-microphone messages."""
    rec = rec_count if rec_count is not None else 0
    exp = exp_count if exp_count is not None else 0
    total = max(exp + missing_count, rec + missing_count, min_expected)
    return rec, total


def _format_missing_microphone_phrase(
    *,
    missing_count: int,
    rec_count: int | None,
    exp_count: int | None,
    min_expected: int = 0,
) -> str:
    """Render ``microphone missing (r of t)`` or ``N microphones missing (r of t)``."""
    rec, total = _missing_microphone_total(
        missing_count=missing_count,
        rec_count=rec_count,
        exp_count=exp_count,
        min_expected=min_expected,
    )
    if missing_count == 1:
        return f"microphone missing ({rec} of {total})"
    return f"{missing_count} microphones missing ({rec} of {total})"


@dataclass(frozen=True)
class _BenchMicGap:
    """Bench microphone diagnosis shared by ``status``, ``deliver``, and ``follow``."""

    kind: Literal["missing", "disconnected", "not_enrolled", "switched_off"]
    count: int
    phrase: str
    status_prefix: str
    follow_action: str
    in_missing_json: bool


def _join_english(parts: Sequence[str], *, conjunction: str = "and") -> str:
    """Join one or more English clauses with commas and ``conjunction``."""
    if len(parts) <= 1:
        return parts[0] if parts else ""
    if len(parts) == 2:
        return f"{parts[0]} {conjunction} {parts[1]}"
    return f"{', '.join(parts[:-1])} {conjunction} {parts[-1]}"


def _diagnose_bench_microphone_gap(
    server_doc: Mapping[str, Any] | None,
    *,
    missing_count: int | None,
    rec_count: int | None,
    exp_count: int | None,
    min_expected: int = 0,
) -> _BenchMicGap | None:
    """Classify missing, disconnected, or non-recording connected mics on a modern station.

    Returns ``None`` for legacy stations that omit ``missing_count`` so their
    historical wording stays unchanged (R6), and when the batch expects 0
    microphones with none enrolled. When multiple causes are present at once
    (e.g. one missing microphone alongside a pending, switched-off,
    disconnected, or failed one), all present causes and operator steps are
    named together.
    """
    if missing_count is None:
        return None
    if min_expected == 0 and (exp_count or 0) == 0:
        return None

    raw_mics = _extract_report_microphones(server_doc)
    accounted = max(
        _count_accounted_microphones(raw_mics) if raw_mics is not None else 0,
        rec_count or 0,
        exp_count or 0,
    )
    real_missing = missing_count if missing_count > 0 else max(0, min_expected - accounted)
    disconnected_count = _count_disconnected_enrolled_mics(server_doc)
    need_more_enrolled = (exp_count or 0) < min_expected or (exp_count or 0) == 0
    not_enrolled_count = (
        _count_connected_not_enrolled_mics(raw_mics)
        if raw_mics is not None and need_more_enrolled
        else 0
    )
    switched_off_count = (
        _count_connected_disabled_mics(raw_mics)
        if raw_mics is not None and need_more_enrolled
        else 0
    )
    stopped_count = (
        exp_count - rec_count
        if rec_count is not None and exp_count is not None and rec_count < exp_count
        else 0
    )

    if (
        real_missing == 0
        and disconnected_count == 0
        and not_enrolled_count == 0
        and switched_off_count == 0
    ):
        return None

    rec = rec_count if rec_count is not None else 0
    exp = exp_count or 0
    active_causes = sum(
        1
        for n in (
            real_missing,
            disconnected_count,
            not_enrolled_count,
            switched_off_count,
            stopped_count,
        )
        if n > 0
    )

    # Single-cause fast paths preserve the exact concise R6 operator wording.
    if active_causes == 1:
        if real_missing > 0:
            phrase = _format_missing_microphone_phrase(
                missing_count=real_missing,
                rec_count=rec_count,
                exp_count=exp_count,
                min_expected=min_expected,
            )
            noun = "microphone" if real_missing == 1 else "microphones"
            pronoun = "it" if real_missing == 1 else "them"
            return _BenchMicGap(
                kind="missing",
                count=real_missing,
                phrase=phrase,
                status_prefix=f"connect the {noun}, wait for the next report, then re-check with",
                follow_action=f"connect {pronoun} before delivery",
                in_missing_json=True,
            )
        if disconnected_count > 0:
            total = max(exp + disconnected_count, min_expected)
            phrase = (
                f"microphone not connected ({rec} of {total})"
                if disconnected_count == 1
                else f"{disconnected_count} microphones not connected ({rec} of {total})"
            )
            noun = "microphone" if disconnected_count == 1 else "microphones"
            pronoun = "it" if disconnected_count == 1 else "them"
            return _BenchMicGap(
                kind="disconnected",
                count=disconnected_count,
                phrase=phrase,
                status_prefix=f"reconnect the {noun}, wait for the next report, then re-check with",
                follow_action=f"reconnect {pronoun} before delivery",
                in_missing_json=True,
            )
        if not_enrolled_count > 0:
            total = max(exp + not_enrolled_count, min_expected)
            phrase = (
                f"microphone connected but not enrolled ({rec} of {total})"
                if not_enrolled_count == 1
                else (
                    f"{not_enrolled_count} microphones connected but not enrolled "
                    f"({rec} of {total})"
                )
            )
            noun = "microphone" if not_enrolled_count == 1 else "microphones"
            pronoun = "it" if not_enrolled_count == 1 else "them"
            return _BenchMicGap(
                kind="not_enrolled",
                count=not_enrolled_count,
                phrase=phrase,
                status_prefix=f"enrol the {noun}, wait for the next report, then re-check with",
                follow_action=f"enrol {pronoun} before delivery",
                in_missing_json=False,
            )
        total = max(exp + switched_off_count, min_expected)
        phrase = (
            f"microphone connected but switched off ({rec} of {total})"
            if switched_off_count == 1
            else f"{switched_off_count} microphones connected but switched off ({rec} of {total})"
        )
        noun = "microphone" if switched_off_count == 1 else "microphones"
        pronoun = "it" if switched_off_count == 1 else "them"
        return _BenchMicGap(
            kind="switched_off",
            count=switched_off_count,
            phrase=phrase,
            status_prefix=f"switch the {noun} on, wait for the next report, then re-check with",
            follow_action=f"switch {pronoun} on before delivery",
            in_missing_json=False,
        )

    # Multi-cause composition: name every present cause and required operator step.
    connected_inactive = not_enrolled_count + switched_off_count
    kind: Literal["missing", "disconnected", "not_enrolled", "switched_off"]
    phrase_parts: list[str] = []
    if real_missing > 0:
        kind = "missing"
        count = real_missing
        total = max(
            exp + real_missing + max(disconnected_count, connected_inactive),
            rec + real_missing,
            min_expected,
        )
        phrase_parts.append(
            _format_missing_microphone_phrase(
                missing_count=real_missing,
                rec_count=rec_count,
                exp_count=exp_count,
                min_expected=total,
            )
        )
        if disconnected_count > 0:
            phrase_parts.append(f"{disconnected_count} not connected")
        if not_enrolled_count > 0:
            phrase_parts.append(f"{not_enrolled_count} connected but not enrolled")
        if switched_off_count > 0:
            phrase_parts.append(f"{switched_off_count} connected but switched off")
    elif disconnected_count > 0:
        kind = "disconnected"
        count = disconnected_count
        total = max(exp + max(disconnected_count, connected_inactive), min_expected)
        phrase_parts.append(
            f"microphone not connected ({rec} of {total})"
            if disconnected_count == 1
            else f"{disconnected_count} microphones not connected ({rec} of {total})"
        )
        if not_enrolled_count > 0:
            phrase_parts.append(f"{not_enrolled_count} connected but not enrolled")
        if switched_off_count > 0:
            phrase_parts.append(f"{switched_off_count} connected but switched off")
    elif not_enrolled_count > 0:
        kind = "not_enrolled"
        count = not_enrolled_count
        total = max(exp + connected_inactive, min_expected)
        phrase_parts.append(
            f"microphone connected but not enrolled ({rec} of {total})"
            if not_enrolled_count == 1
            else (f"{not_enrolled_count} microphones connected but not enrolled ({rec} of {total})")
        )
        if switched_off_count > 0:
            phrase_parts.append(f"{switched_off_count} connected but switched off")
    else:
        kind = "switched_off"
        count = switched_off_count
        total = max(exp + switched_off_count, min_expected)
        phrase_parts.append(
            f"microphone connected but switched off ({rec} of {total})"
            if switched_off_count == 1
            else f"{switched_off_count} microphones connected but switched off ({rec} of {total})"
        )

    if stopped_count > 0:
        phrase_parts.append(f"{stopped_count} connected/enrolled not recording")

    is_replacement_choice = (
        real_missing == 0
        and disconnected_count > 0
        and connected_inactive > 0
        and stopped_count == 0
        and exp + connected_inactive >= min_expected
    )

    connect_action = (
        "connect the missing microphone"
        if real_missing == 1
        else f"connect the {real_missing} missing microphones"
    )
    reconnect_action = (
        "reconnect the disconnected microphone"
        if disconnected_count == 1
        else f"reconnect the {disconnected_count} disconnected microphones"
    )
    enrol_action = (
        "enrol the connected microphone"
        if not_enrolled_count == 1
        else f"enrol the {not_enrolled_count} connected microphones"
    )
    switch_adj = "switched-off" if not_enrolled_count > 0 else "connected"
    switch_action = (
        f"switch the {switch_adj} microphone on"
        if switched_off_count == 1
        else f"switch the {switched_off_count} {switch_adj} microphones on"
    )

    if is_replacement_choice:
        connected_actions: list[str] = []
        if not_enrolled_count > 0:
            connected_actions.append(enrol_action)
        if switched_off_count > 0:
            connected_actions.append(switch_action)
        action_text = f"{_join_english(connected_actions)} or {reconnect_action}"
    else:
        action_parts: list[str] = []
        if real_missing > 0:
            action_parts.append(connect_action)
        if disconnected_count > 0:
            action_parts.append(reconnect_action)
        if not_enrolled_count > 0:
            action_parts.append(enrol_action)
        if switched_off_count > 0:
            action_parts.append(switch_action)
        if stopped_count > 0:
            action_parts.append("check the recorder")
        action_text = _join_english(action_parts)

    return _BenchMicGap(
        kind=kind,
        count=count,
        phrase=_join_english(phrase_parts),
        status_prefix=f"{action_text}, wait for the next report, then re-check with",
        follow_action=f"{action_text} before delivery",
        in_missing_json=real_missing > 0 or (disconnected_count > 0 and not is_replacement_choice),
    )


def _format_accepted_follow_text(
    *,
    version: str | None,
    slot: str,
    gap: _BenchMicGap | None,
) -> str:
    """Render the terminal accepted follow status line (preserving legacy text when absent)."""
    ver_label = version or "unknown"
    if gap is not None:
        return f"accepted, {gap.phrase}; {gap.follow_action} (version {ver_label}, slot {slot})"
    return f"accepted (version {ver_label}, slot {slot})"


def _extract_recording_info(
    server_doc: Mapping[str, Any] | None, *, min_expected: int
) -> tuple[bool | None, int | None, int | None]:
    """Return ``(is_recording, recording_count, expected_count)`` from ``FleetStation``."""
    if server_doc is None or server_doc.get("last_report_at") is None:
        return None, None, None
    report = server_doc.get("report")
    if not isinstance(report, Mapping):
        return False, None, None
    status = report.get("status")
    rec = status.get("recording") if isinstance(status, Mapping) else None
    if not isinstance(rec, Mapping):
        return False, None, None
    raw_rec = rec.get("recording_count")
    raw_exp = rec.get("expected_count")
    rec_count = raw_rec if isinstance(raw_rec, int) and not isinstance(raw_rec, bool) else None
    exp_count = raw_exp if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) else None
    if rec_count is None or exp_count is None:
        return False, rec_count, exp_count

    missing_count = _extract_missing_count(server_doc)

    any_bad_mic = False
    raw_mics = report.get("microphones")
    if isinstance(raw_mics, list):
        for mic in raw_mics:
            if not isinstance(mic, Mapping):
                continue
            if (
                mic.get("enabled") is True
                and mic.get("enrollment_state") == "enrolled"
                and mic.get("connection_state") == "connected"
            ):
                mic_rec = mic.get("recording")
                if not isinstance(mic_rec, Mapping) or mic_rec.get("state") != "recording":
                    any_bad_mic = True
                    break

    target = max(exp_count, min_expected)
    if target == 0:
        is_rec = not any_bad_mic
    elif missing_count is not None and missing_count > 0:
        is_rec = False
    else:
        is_rec = rec_count >= target and rec_count > 0 and not any_bad_mic
    return is_rec, rec_count, exp_count


def _extract_version_and_slot(
    server_doc: Mapping[str, Any] | None, *, redactor: SecretRedactor
) -> tuple[str | None, str | None, bool | None]:
    """Extract ``(software.version, software.slot.booted, software.slot.accepted)``."""
    if server_doc is None or server_doc.get("last_report_at") is None:
        return None, None, None
    report = server_doc.get("report")
    if not isinstance(report, Mapping):
        return None, None, None
    station = report.get("station")
    if not isinstance(station, Mapping):
        return None, None, None
    software = station.get("software")
    if not isinstance(software, Mapping):
        return None, None, None
    version = _clean_server_str(software.get("version"), redactor=redactor)
    slot_raw = software.get("slot")
    if isinstance(slot_raw, Mapping):
        booted = slot_raw.get("booted")
        accepted = slot_raw.get("accepted")
        if booted in {"a", "b"} and isinstance(accepted, bool):
            return version, str(booted), accepted
    return version, None, None


@dataclass(frozen=True)
class StationStatusRow:
    """One station's combined ledger and fleet-server status (R1, R2, R5)."""

    name: str
    host: str
    station_id: str | None
    in_batch: bool
    written: bool
    written_at: str | None
    ledger_state: str
    token_status: str
    lifecycle: str | None
    last_seen_at: str | None
    recording: bool | None
    recording_count: int | None
    expected_count: int | None
    version: str | None
    slot: str | None
    slot_accepted: bool | None
    duplicate_alert_active: bool
    needs_attention: bool
    action: str | None
    silent: bool = False
    silent_since: str | None = None
    missing_count: int | None = None
    min_expected_mics: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys with UTC RFC 3339 timestamps."""
        return {
            "name": self.name,
            "host": self.host,
            "station_id": self.station_id,
            "in_batch": self.in_batch,
            "written": self.written,
            "written_at": self.written_at,
            "ledger_state": self.ledger_state,
            "token_status": self.token_status,
            "lifecycle": self.lifecycle,
            "last_seen_at": self.last_seen_at,
            "recording": self.recording,
            "recording_count": self.recording_count,
            "expected_count": self.expected_count,
            "missing_count": self.missing_count,
            "version": self.version,
            "slot": self.slot,
            "slot_accepted": self.slot_accepted,
            "silent": self.silent,
            "silent_since": self.silent_since,
            "duplicate_alert_active": self.duplicate_alert_active,
            "needs_attention": self.needs_attention,
            "action": self.action,
        }


@dataclass(frozen=True)
class BatchStatusReport:
    """Complete read-only status report for a batch against the fleet server (R1-R5)."""

    batch_id: str
    batch_path: Path
    checked_at: str
    server_queried: bool
    server_status: str
    server_error: str | None
    ledger_tail_warning: str | None
    stations: tuple[StationStatusRow, ...]
    extra_ledger_stations: tuple[StationStatusRow, ...]
    exit_code: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys (R5)."""
        return {
            "ok": self.exit_code == EXIT_OK,
            "exit_code": self.exit_code,
            "batch_id": self.batch_id,
            "checked_at": self.checked_at,
            "server_queried": self.server_queried,
            "server_status": self.server_status,
            "server_error": self.server_error,
            "ledger_tail_warning": self.ledger_tail_warning,
            "stations": [row.to_dict() for row in self.stations],
            "extra_ledger_stations": [row.to_dict() for row in self.extra_ledger_stations],
        }


@dataclass(frozen=True)
class _StationAction:
    """Single-source-of-truth remediation command shared by ``status`` and ``deliver`` (R3)."""

    kind: str
    command: Literal["write", "enrol", "replace", "deliver", "retire", "status"]
    reason: str
    prefix: str = "run"
    alt_command: Literal["write", "enrol", "replace", "deliver", "retire", "status"] | None = None
    alt_prefix: str = "or re-check with"
    separator: str = ":"

    def format_for_status(self, *, batch_arg: str, st_arg: str) -> str:
        """Render the full command line for ``provision.py status``."""
        cmd = _format_provision_command(self.command, batch_arg=batch_arg, st_arg=st_arg)
        alt = ""
        if self.alt_command is not None:
            alt_cmd = _format_provision_command(
                self.alt_command, batch_arg=batch_arg, st_arg=st_arg
            )
            alt = f" {self.alt_prefix} '{alt_cmd}'"
        return f"{self.reason}{self.separator} {self.prefix} '{cmd}'{alt}"

    def format_for_deliver(self) -> str:
        """Render the compact stay-behind reason for ``provision.py deliver``."""
        alt = (
            f" {self.alt_prefix} 'provision.py {self.alt_command}'"
            if self.alt_command is not None
            else ""
        )
        return f"{self.reason} ({self.prefix} 'provision.py {self.command}'{alt})"


def _format_provision_command(
    command: Literal["write", "enrol", "replace", "deliver", "retire", "status"],
    *,
    batch_arg: str,
    st_arg: str,
) -> str:
    if command == "status":
        return f"provision.py status {batch_arg}"
    return f"provision.py {command} {batch_arg} --station {st_arg}"


def _decide_station_actions(
    *,
    summary: _LedgerStationSummary,
    in_batch: bool,
    server_queried: bool,
    server_doc: Mapping[str, Any] | None,
    lifecycle: str | None,
    last_seen_at: str | None,
    now_dt: dt.datetime,
    is_silent: bool = False,
    silent_since: str | None = None,
    recording: bool | None = None,
    rec_count: int | None = None,
    exp_count: int | None = None,
    missing_count: int | None = None,
    min_expected: int = 0,
    slot: str | None = None,
    slot_accepted: bool | None = None,
    duplicate_alert: Mapping[str, Any] | None = None,
    redactor: SecretRedactor | None = None,
) -> list[_StationAction]:
    """Decide every ``provision.py`` command for a station (shared by ``status`` and ``deliver``).

    Every state in which either ``status`` or ``deliver`` names a command is decided
    here so neither command can drift from the other (R3).
    """
    if summary.in_progress:
        pid_note = (
            f" (PID {summary.in_progress_pid})" if summary.in_progress_pid is not None else ""
        )
        label = "write in progress" if not summary.written else "operation in progress"
        return [
            _StationAction(
                kind="in_progress",
                command="status",
                reason=f"{label}{pid_note}",
                prefix="wait for it to finish and re-check with",
            )
        ]

    if summary.is_retired:
        if server_queried and lifecycle in {"prepared", "delivered", "reporting"}:
            return [
                _StationAction(
                    kind="ledger_retired_server_active",
                    command="retire",
                    reason=f"ledger says retired but server says {lifecycle}",
                )
            ]
        return []

    if server_queried and lifecycle == "retired":
        if summary.has_unfinished_write:
            reason = "server says retired while ledger has unfinished write"
            kind = "unfinished_write_server_retired"
        else:
            reason = f"server says retired but ledger says {summary.ledger_state}"
            kind = "server_retired_ledger_active"
        return [_StationAction(kind=kind, command="retire", reason=reason)]

    if summary.has_unfinished_write:
        if server_queried and (last_seen_at is not None or lifecycle in {"delivered", "reporting"}):
            return [
                _StationAction(
                    kind="unfinished_write_reported",
                    command="replace",
                    reason=(
                        f"station already reported on server ({lifecycle or 'seen'}) while "
                        "ledger has unfinished write"
                    ),
                )
            ]
        return [
            _StationAction(
                kind="unfinished_write",
                command="write",
                reason="unfinished or interrupted write",
            )
        ]

    if not summary.written:
        if in_batch:
            return [
                _StationAction(
                    kind="not_written",
                    command="write",
                    reason="not written yet",
                )
            ]
        return []

    actions: list[_StationAction] = []
    if summary.has_unfinished_replace:
        actions.append(
            _StationAction(
                kind="unfinished_replace",
                command="replace",
                reason="unfinished replacement",
            )
        )
    if summary.token_status == "pending":
        actions.append(
            _StationAction(
                kind="token_pending",
                command="enrol",
                reason="written without a fleet token (token pending)",
            )
        )
    if summary.has_open_revocation:
        actions.append(
            _StationAction(
                kind="open_revocation",
                command="enrol",
                reason="token revocation still open",
            )
        )

    if server_queried:
        unseen_since_write = not _is_seen_since_written(
            written_at=summary.written_at, last_seen_at=last_seen_at
        )
        # Only a station that `deliver` accepts is sent there; any other one gets the action
        # that has to come first.
        if (
            summary.has_delivered_event
            and lifecycle == "prepared"
            and not unseen_since_write
            and recording is True
        ):
            actions.append(
                _StationAction(
                    kind="ledger_delivered_server_prepared",
                    command="deliver",
                    reason="ledger says delivered but server says prepared",
                )
            )
        elif not summary.has_delivered_event and lifecycle in {"delivered", "reporting"}:
            actions.append(
                _StationAction(
                    kind="server_delivered_ledger_missing",
                    command="deliver",
                    reason=f"server says {lifecycle} but ledger has no delivered event",
                )
            )
        elif summary.token_status == "on_medium" and server_doc is None:
            actions.append(
                _StationAction(
                    kind="missing_on_server",
                    command="replace",
                    reason="not registered on the fleet server",
                )
            )
        elif summary.token_status == "none" and unseen_since_write:
            seen_note = (
                "never seen on the fleet server"
                if last_seen_at is None
                else "not seen since it was replaced"
            )
            actions.append(
                _StationAction(
                    kind="no_token_unseen",
                    command="enrol",
                    reason=f"written without a fleet token and {seen_note}",
                    prefix="set fleet_url and run",
                    alt_command="status",
                    alt_prefix="or re-check with",
                )
            )

        # Unseen / bootloader diagnostic (only when server was queried, R2 & R3).
        written_dt = parse_utc_timestamp(summary.written_at)
        if summary.token_status == "on_medium" and server_doc is not None and unseen_since_write:
            replaced_unseen = last_seen_at is not None
            if written_dt is not None and (now_dt - written_dt) > UNSEEN_BOOTLOADER_THRESHOLD:
                unseen_head = (
                    "replacement medium written more than 10 minutes ago and not seen "
                    "(never seen since replaced)"
                    if replaced_unseen
                    else "written more than 10 minutes ago and not seen "
                    "(never seen by the fleet server)"
                )
                actions.append(
                    _StationAction(
                        kind="unseen_bootloader",
                        command="status",
                        reason=(
                            f"{unseen_head}: check Raspberry Pi 5 bootloader date "
                            "(>= 2025-03-10, update bootloader first), then power, "
                            "network, and microphone"
                        ),
                        prefix="re-check with",
                        alt_command="replace",
                        alt_prefix="or re-image with",
                        separator=";",
                    )
                )
            else:
                fresh_head = (
                    "replacement medium not seen yet (never seen since replaced)"
                    if replaced_unseen
                    else "not seen yet (never seen by the fleet server)"
                )
                actions.append(
                    _StationAction(
                        kind="unseen_fresh",
                        command="status",
                        reason=fresh_head,
                        prefix="wait for first boot and re-check with",
                    )
                )

        # Silent reporting station (Review 3 L3: follow server state/silent_since only).
        if is_silent:
            since_label = silent_since or last_seen_at or "unknown"
            actions.append(
                _StationAction(
                    kind="silent",
                    command="status",
                    reason=f"station is silent (last seen {since_label})",
                    prefix="check power, network, and microphone, then re-check with",
                )
            )

        # Seen but not recording (R2 & R3; mic2 R6 distinguishes missing/disconnected mics).
        if last_seen_at is not None and recording is False:
            gap = _diagnose_bench_microphone_gap(
                server_doc,
                missing_count=missing_count,
                rec_count=rec_count,
                exp_count=exp_count,
                min_expected=min_expected,
            )
            if gap is not None:
                actions.append(
                    _StationAction(
                        kind="not_recording",
                        command="status",
                        reason=gap.phrase,
                        prefix=gap.status_prefix,
                    )
                )
            else:
                count_note = (
                    f"{rec_count}/{exp_count}"
                    if rec_count is not None and exp_count is not None
                    else "0"
                )
                actions.append(
                    _StationAction(
                        kind="not_recording",
                        command="status",
                        reason=f"seen but not recording ({count_note})",
                        prefix=(
                            "check microphone and recorder, wait for the next report, "
                            "then re-check with"
                        ),
                    )
                )

        # Unaccepted A/B slot (when reported by the station).
        if slot_accepted is False:
            actions.append(
                _StationAction(
                    kind="slot_unaccepted",
                    command="replace",
                    reason=f"slot {slot} is not accepted",
                    prefix="check first-boot acceptance or re-image with",
                )
            )

        # station.duplicate open alert (R2).
        if duplicate_alert is not None:
            params = duplicate_alert.get("params")
            serial_note = ""
            if isinstance(params, Mapping) and redactor is not None:
                cur_ser = _clean_server_str(params.get("board_serial"), redactor=redactor)
                prev_ser = _clean_server_str(params.get("previous_board_serial"), redactor=redactor)
                if cur_ser and prev_ser:
                    serial_note = f" ({prev_ser} vs {cur_ser})"
            actions.append(
                _StationAction(
                    kind="duplicate_alert",
                    command="replace",
                    reason=f"station.duplicate alert open{serial_note}",
                    prefix="power off the duplicate board and re-image it or run",
                )
            )

    return actions


def _build_station_status_row(
    *,
    summary: _LedgerStationSummary,
    in_batch: bool,
    min_expected_mics: int,
    batch_path: Path,
    server_queried: bool,
    server_doc: Mapping[str, Any] | None,
    duplicate_alert: Mapping[str, Any] | None,
    now_dt: dt.datetime,
    redactor: SecretRedactor,
) -> StationStatusRow:
    batch_arg = shlex.quote(str(batch_path))
    st_arg = shlex.quote(summary.name)

    if server_queried and server_doc is not None:
        lifecycle = _clean_server_str(server_doc.get("lifecycle"), redactor=redactor)
        last_seen_at = format_utc_rfc3339(
            server_doc.get("last_report_at")
            if isinstance(server_doc.get("last_report_at"), str)
            else None
        )
        server_state = _clean_server_str(server_doc.get("state"), redactor=redactor)
        raw_silent_since = format_utc_rfc3339(
            server_doc.get("silent_since")
            if isinstance(server_doc.get("silent_since"), str)
            else None
        )
        is_silent = (lifecycle == "reporting") and (
            server_state == "silent" or raw_silent_since is not None
        )
        silent_since = raw_silent_since if is_silent else None
        if is_silent:
            recording, rec_count, exp_count, missing_count = None, None, None, None
        else:
            recording, rec_count, exp_count = _extract_recording_info(
                server_doc, min_expected=min_expected_mics
            )
            missing_count = _extract_missing_count(server_doc)
        version, slot, slot_accepted = _extract_version_and_slot(server_doc, redactor=redactor)
    else:
        lifecycle = None
        last_seen_at = None
        is_silent = False
        silent_since = None
        recording, rec_count, exp_count, missing_count = None, None, None, None
        version, slot, slot_accepted = None, None, None

    duplicate_active = server_queried and duplicate_alert is not None
    shared_actions = _decide_station_actions(
        summary=summary,
        in_batch=in_batch,
        server_queried=server_queried,
        server_doc=server_doc,
        lifecycle=lifecycle,
        last_seen_at=last_seen_at,
        now_dt=now_dt,
        is_silent=is_silent,
        silent_since=silent_since,
        recording=recording,
        rec_count=rec_count,
        exp_count=exp_count,
        missing_count=missing_count,
        min_expected=min_expected_mics,
        slot=slot,
        slot_accepted=slot_accepted,
        duplicate_alert=duplicate_alert if duplicate_active else None,
        redactor=redactor,
    )
    action_parts: list[str] = [
        action.format_for_status(batch_arg=batch_arg, st_arg=st_arg) for action in shared_actions
    ]

    if action_parts:
        joined_actions = "; ".join(action_parts)
        if not in_batch:
            action_line = (
                f"removed from batch file (re-add {st_arg} to {batch_arg} before running "
                f"station commands): {joined_actions}"
            )
        else:
            action_line = joined_actions
    else:
        action_line = None
    needs_attention = action_line is not None
    return StationStatusRow(
        name=sanitize_terminal_text(summary.name),
        host=sanitize_terminal_text(summary.host),
        station_id=summary.station_id,
        in_batch=in_batch,
        written=summary.written,
        written_at=summary.written_at,
        ledger_state=summary.ledger_state,
        token_status=summary.token_status,
        lifecycle=lifecycle,
        last_seen_at=last_seen_at,
        recording=recording,
        recording_count=rec_count,
        expected_count=exp_count,
        version=version,
        slot=slot,
        slot_accepted=slot_accepted,
        duplicate_alert_active=duplicate_active,
        needs_attention=needs_attention,
        action=action_line,
        silent=is_silent,
        silent_since=silent_since,
        missing_count=missing_count,
        min_expected_mics=min_expected_mics,
    )


def _has_unclaimed_started(
    events: Sequence[ledger.LedgerEvent], claims: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Return True if any station has a non-refused ``started`` tail without a live claim (L2)."""
    by_name: dict[str, list[ledger.LedgerEvent]] = {}
    for ev in events:
        by_name.setdefault(ev.name, []).append(ev)
    for name, st_events in by_name.items():
        claim_rec = claims.get(name, {})
        if ledger.is_live_claim_entry(claim_rec, exclude_self=False):
            continue
        completed_indices = [
            i for i, ev in enumerate(st_events) if ev.event in _COMPLETED_EVENT_KINDS
        ]
        tail = st_events if not completed_indices else st_events[completed_indices[-1] + 1 :]
        if any(
            ev.event == "started" and not ledger.is_started_event_refused(ev, claim_rec)
            for ev in tail
        ):
            return True
    return False


def inspect_batch_status(
    batch_path: Path,
    *,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    now: dt.datetime | None = None,
    redactor: SecretRedactor | None = None,
) -> BatchStatusReport:
    """Read-only comparison of ``<batch>`` and its ledger against the fleet server (R1-R5)."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    now_dt = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    checked_at = format_utc_rfc3339(now_dt)
    assert checked_at is not None

    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise LifecycleError(f"invalid batch file: {formatted}")

    # R4 & Review 3 L2: read claims BEFORE the ledger, and re-read once if any station shows
    # a non-refused `started` tail without a live claim (avoids false `interrupted_write` when
    # a concurrent writer finishes or starts between the two lock-free reads).
    lp = ledger.ledger_path_for_batch(batch_path)
    claims = ledger.read_claims_readonly(lp)
    events, tail_warning = ledger.read_ledger_lenient_tail(lp)
    if _has_unclaimed_started(events, claims):
        claims = ledger.read_claims_readonly(lp)
        events, tail_warning = ledger.read_ledger_lenient_tail(lp)
    for ev in events:
        if ev.batch_id != spec.batch_id:
            raise ledger.LedgerError(
                f"ledger {lp.name} belongs to batch {ev.batch_id!r}, not {spec.batch_id!r}"
            )

    events_by_name: dict[str, list[ledger.LedgerEvent]] = {}
    ledger_order: list[str] = []
    for ev in events:
        if ev.name not in events_by_name:
            ledger_order.append(ev.name)
            events_by_name[ev.name] = []
        events_by_name[ev.name].append(ev)

    # Query fleet server (strictly GET only; R3 handles unreachable or auth refusal cleanly).
    server_queried = False
    server_status = "unconfigured"
    server_error: str | None = None
    server_by_id: dict[str, dict[str, Any]] = {}
    duplicate_by_id: dict[str, dict[str, Any]] = {}

    try:
        resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    except fleet_client.FleetError as exc:
        resolved_admin_url = None
        server_status = "error"
        server_error = sanitize_terminal_text(active_redactor.redact(str(exc)))

    if resolved_admin_url is None:
        if server_error is None:
            server_error = (
                "fleet administration URL is not configured "
                "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
            )
    else:
        client = fleet_client.FleetAdminClient(
            resolved_admin_url,
            redactor=active_redactor,
            transport=fleet_transport,
        )
        try:
            station_docs = client.list_stations(lifecycles=ALL_LIFECYCLES)
            alert_docs = client.list_active_alerts()
            for sdoc in station_docs:
                sid = sdoc.get("id")
                if isinstance(sid, str):
                    server_by_id[sid] = sdoc
            for adoc in alert_docs:
                if adoc.get("code") == "station.duplicate":
                    sid = adoc.get("station_id")
                    if isinstance(sid, str) and sid not in duplicate_by_id:
                        duplicate_by_id[sid] = adoc
            server_queried = True
            server_status = "ok"
        except fleet_client.FleetAuthError as exc:
            server_queried = False
            server_status = "auth_refused"
            server_error = sanitize_terminal_text(active_redactor.redact(str(exc)))
        except fleet_client.FleetUnavailableError as exc:
            server_queried = False
            server_status = "unreachable"
            server_error = sanitize_terminal_text(active_redactor.redact(str(exc)))
        except fleet_client.FleetError as exc:
            server_queried = False
            server_status = "error"
            server_error = sanitize_terminal_text(active_redactor.redact(str(exc)))

    # Batch stations in exact batch file order (R1).
    batch_names: set[str] = set()
    station_rows: list[StationStatusRow] = []
    for st in spec.stations:
        batch_names.add(st.name)
        st_events = events_by_name.get(st.name, [])
        summary = _summarize_ledger_station(st.name, st.host, st_events, claims.get(st.name, {}))
        sdoc = server_by_id.get(summary.station_id) if summary.station_id is not None else None
        dup = duplicate_by_id.get(summary.station_id) if summary.station_id is not None else None
        station_rows.append(
            _build_station_status_row(
                summary=summary,
                in_batch=True,
                min_expected_mics=st.microphones_expected,
                batch_path=batch_path,
                server_queried=server_queried,
                server_doc=sdoc,
                duplicate_alert=dup,
                now_dt=now_dt,
                redactor=active_redactor,
            )
        )

    # Extra stations known to ledger but no longer listed in batch file (R1).
    extra_rows: list[StationStatusRow] = []
    for name in ledger_order:
        if name in batch_names:
            continue
        st_events = events_by_name[name]
        summary = _summarize_ledger_station(
            name, st_events[-1].host, st_events, claims.get(name, {})
        )
        sdoc = server_by_id.get(summary.station_id) if summary.station_id is not None else None
        dup = duplicate_by_id.get(summary.station_id) if summary.station_id is not None else None
        extra_rows.append(
            _build_station_status_row(
                summary=summary,
                in_batch=False,
                min_expected_mics=0,
                batch_path=batch_path,
                server_queried=server_queried,
                server_doc=sdoc,
                duplicate_alert=dup,
                now_dt=now_dt,
                redactor=active_redactor,
            )
        )

    if not server_queried:
        exit_code = EXIT_SERVER_UNAVAILABLE
    elif (
        tail_warning is not None
        or any(r.needs_attention for r in station_rows)
        or any(r.needs_attention for r in extra_rows)
    ):
        exit_code = EXIT_ATTENTION
    else:
        exit_code = EXIT_OK

    return BatchStatusReport(
        batch_id=spec.batch_id,
        batch_path=batch_path,
        checked_at=checked_at,
        server_queried=server_queried,
        server_status=server_status,
        server_error=server_error,
        ledger_tail_warning=tail_warning,
        stations=tuple(station_rows),
        extra_ledger_stations=tuple(extra_rows),
        exit_code=exit_code,
    )


def _format_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return lines


def _format_status_cells(row: StationStatusRow, *, server_queried: bool) -> tuple[str, ...]:
    if row.written and row.written_at:
        written_cell = row.written_at
    elif row.ledger_state == "in_progress":
        written_cell = "in progress"
    elif row.ledger_state == "interrupted_write":
        written_cell = "interrupted"
    else:
        written_cell = "not written"

    token_map = {
        "on_medium": "on medium",
        "pending": "pending",
        "revoked": "revoked",
        "none": "-",
    }
    token_cell = token_map.get(row.token_status, row.token_status)

    if not server_queried:
        lifecycle_cell = "unavailable"
        last_seen_cell = "unavailable"
        records_cell = "unavailable"
        version_cell = "unavailable"
        slot_cell = "unavailable"
    else:
        lifecycle_cell = row.lifecycle or "-"
        last_seen_cell = row.last_seen_at if row.last_seen_at is not None else "never"
        if row.silent:
            records_cell = "unknown"
        elif row.recording is True:
            if row.recording_count is not None and row.expected_count is not None:
                records_cell = f"yes ({row.recording_count}/{row.expected_count})"
            else:
                records_cell = "yes"
        elif row.recording is False:
            if row.missing_count is not None and row.missing_count > 0:
                rec, total = _missing_microphone_total(
                    missing_count=row.missing_count,
                    rec_count=row.recording_count,
                    exp_count=row.expected_count,
                    min_expected=row.min_expected_mics,
                )
                records_cell = f"no, missing ({rec}/{total})"
            elif row.recording_count is not None and row.expected_count is not None:
                records_cell = f"no ({row.recording_count}/{row.expected_count})"
            else:
                records_cell = "no"
        else:
            records_cell = "-"
        version_cell = row.version or "-"
        if row.slot is not None and row.slot_accepted is not None:
            acc = "accepted" if row.slot_accepted else "unaccepted"
            slot_cell = f"{row.slot} ({acc})"
        else:
            slot_cell = "-"

    return (
        row.name,
        written_cell,
        token_cell,
        lifecycle_cell,
        last_seen_cell,
        records_cell,
        version_cell,
        slot_cell,
    )


def format_status_report(report: BatchStatusReport) -> str:
    """Render a human-readable table and single-line action list (R1, R2, R3)."""
    lines: list[str] = [f"Batch {report.batch_id} (checked {report.checked_at})"]
    if not report.server_queried:
        lines.append(
            f"Fleet server unavailable ({report.server_status}): {report.server_error or 'error'}"
        )
    if report.ledger_tail_warning is not None:
        lines.append(f"Warning: {report.ledger_tail_warning}")

    headers = (
        "STATION",
        "WRITTEN",
        "TOKEN",
        "LIFECYCLE",
        "LAST SEEN",
        "RECORDS",
        "VERSION",
        "SLOT",
    )
    rows = [_format_status_cells(r, server_queried=report.server_queried) for r in report.stations]
    lines.extend(_format_table(headers, rows))

    if report.extra_ledger_stations:
        lines.append("")
        lines.append("Stations in ledger no longer in batch:")
        extra_cells = [
            _format_status_cells(r, server_queried=report.server_queried)
            for r in report.extra_ledger_stations
        ]
        lines.extend(_format_table(headers, extra_cells))

    actions = [r for r in (*report.stations, *report.extra_ledger_stations) if r.action is not None]
    if actions:
        lines.append("")
        lines.append("Action needed:")
        for row in actions:
            assert row.action is not None
            lines.append(f"  {row.name}: {row.action}")

    return "\n".join(lines)


DeliverOutcomeStatus = Literal[
    "delivered",
    "healed_ledger",
    "already_delivered",
    "stayed_behind",
    "recently_reported",
    "failed",
]

#: Exact operator guidance when the server refuses delivery within 5 minutes of a report (R8).
RECENTLY_REPORTED_MESSAGE: str = "still switched on: switch it off, wait five minutes"


@dataclass(frozen=True)
class DeliverStationOutcome:
    """Per-station result of ``provision.py deliver`` (R6-R9)."""

    name: str
    station_id: str | None
    status: DeliverOutcomeStatus
    reason: str | None
    server_lifecycle: str | None
    ledger_appended: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys."""
        return {
            "name": self.name,
            "station_id": self.station_id,
            "status": self.status,
            "reason": self.reason,
            "server_lifecycle": self.server_lifecycle,
            "ledger_appended": self.ledger_appended,
        }


@dataclass(frozen=True)
class BatchDeliverResult:
    """Aggregate result of ``provision.py deliver`` (R6-R9)."""

    batch_id: str
    delivered_at: str
    outcomes: tuple[DeliverStationOutcome, ...]
    exit_code: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys with UTC RFC 3339 timestamp."""
        return {
            "ok": self.exit_code == EXIT_OK,
            "exit_code": self.exit_code,
            "batch_id": self.batch_id,
            "delivered_at": self.delivered_at,
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


_DELIVER_NON_BLOCKING_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "ledger_delivered_server_prepared",
        "server_delivered_ledger_missing",
        "unseen_bootloader",
        "unseen_fresh",
        "not_recording",
        "silent",
        "slot_unaccepted",
        "duplicate_alert",
    }
)


def _classify_station_for_deliver(
    *,
    st_spec: batch.StationSpec,
    summary: _LedgerStationSummary,
    server_doc: Mapping[str, Any] | None,
    single_station_mode: bool,
    unseen: bool,
    now_dt: dt.datetime,
    redactor: SecretRedactor,
) -> tuple[str, str | None, str | None]:
    """Return ``(plan_kind, reason, server_lifecycle)`` for one station in ``deliver``.

    ``plan_kind`` is one of ``"deliver"``, ``"heal"``, ``"already"``, ``"stay"``, or
    raises :class:`LifecycleError` for an explicitly named retired station (R11).
    Uses :func:`_decide_station_actions` so every command named by ``deliver`` matches
    ``status``; diagnostics that do not block delivery (``silent``, ``slot_unaccepted``,
    ``duplicate_alert``) are left to ``status`` without changing eligibility (R3).
    """
    server_lifecycle = (
        _clean_server_str(server_doc.get("lifecycle"), redactor=redactor)
        if server_doc is not None
        else None
    )
    last_report_raw = server_doc.get("last_report_at") if server_doc is not None else None
    last_report_at = last_report_raw if isinstance(last_report_raw, str) else None
    recording, rec_count, exp_count = _extract_recording_info(
        server_doc, min_expected=st_spec.microphones_expected
    )
    missing_count = _extract_missing_count(server_doc)

    shared_actions = _decide_station_actions(
        summary=summary,
        in_batch=True,
        server_queried=True,
        server_doc=server_doc,
        lifecycle=server_lifecycle,
        last_seen_at=last_report_at,
        now_dt=now_dt,
        recording=recording,
        rec_count=rec_count,
        exp_count=exp_count,
        missing_count=missing_count,
        min_expected=st_spec.microphones_expected,
        redactor=redactor,
    )
    actions_by_kind = {action.kind: action for action in shared_actions}

    if summary.in_progress:
        return "stay", shared_actions[0].format_for_deliver(), server_lifecycle

    if summary.is_retired or server_lifecycle == "retired":
        if single_station_mode:
            raise LifecycleError(f"station {st_spec.name!r} is retired and cannot be delivered")
        if shared_actions:
            return "stay", shared_actions[0].format_for_deliver(), server_lifecycle
        return "stay", "retired", server_lifecycle

    blocking_actions = [
        action for action in shared_actions if action.kind not in _DELIVER_NON_BLOCKING_ACTION_KINDS
    ]
    if blocking_actions:
        return "stay", blocking_actions[0].format_for_deliver(), server_lifecycle

    if server_lifecycle in {"delivered", "reporting"}:
        if summary.has_delivered_event:
            return "already", f"already {server_lifecycle}", server_lifecycle
        return "heal", f"already {server_lifecycle} on server; healing ledger", server_lifecycle

    if server_lifecycle != "prepared":
        return "stay", f"unexpected server lifecycle {server_lifecycle!r}", server_lifecycle

    if not _is_seen_since_written(written_at=summary.written_at, last_seen_at=last_report_at):
        if single_station_mode and unseen:
            if last_report_at is None:
                return "deliver", "never seen (--unseen override)", server_lifecycle
            return (
                "deliver",
                "replacement medium not seen since replaced (--unseen override)",
                server_lifecycle,
            )
        unseen_action = actions_by_kind.get("unseen_bootloader") or actions_by_kind["unseen_fresh"]
        return "stay", unseen_action.format_for_deliver(), server_lifecycle

    if recording is not True:
        unseen_note = (
            " (--unseen only applies to stations that have never reported or whose "
            "replacement medium has not been seen)"
            if single_station_mode and unseen
            else ""
        )
        not_rec_action = actions_by_kind["not_recording"]
        return "stay", f"{not_rec_action.format_for_deliver()}{unseen_note}", server_lifecycle

    return "deliver", None, server_lifecycle


def _format_unseen_warning(station_name: str, *, replaced_medium: bool) -> str:
    """Single-source-of-truth warning for ``deliver --unseen`` (R2)."""
    if replaced_medium:
        return (
            f"Warning: replacement medium for {station_name!r} has not been seen by the "
            "fleet server since it was replaced; its first alarm comes only after its "
            "first report from the field."
        )
    return (
        f"Warning: {station_name!r} has never been seen by the fleet server; "
        "its first alarm comes only after its first report from the field."
    )


def _build_deliver_confirmation_prompt(
    *,
    batch_id: str,
    to_deliver: Sequence[tuple[batch.StationSpec, _LedgerStationSummary, str | None]],
    to_heal: Sequence[tuple[batch.StationSpec, _LedgerStationSummary, str | None]],
    already: Sequence[tuple[batch.StationSpec, str | None]],
    staying: Sequence[tuple[batch.StationSpec, str]],
    unseen_override: tuple[str, bool] | None,
) -> str:
    lines: list[str] = [f"Delivery plan for batch {batch_id}:"]
    if to_deliver:
        lines.append("  Will deliver (prepared -> delivered):")
        for st, summary, note in to_deliver:
            extra = f" [{note}]" if note else ""
            lines.append(f"    + {st.name} ({summary.station_id}){extra}")
    if to_heal:
        lines.append("  Will heal ledger (already delivered/reporting on server):")
        for st, summary, note in to_heal:
            extra = f" [{note}]" if note else ""
            lines.append(f"    ~ {st.name} ({summary.station_id}){extra}")
    if already:
        lines.append("  Already delivered:")
        for st, note in already:
            lines.append(f"    = {st.name} ({note or 'delivered'})")
    if staying:
        lines.append("  Staying behind:")
        for st, reason in staying:
            lines.append(f"    - {st.name}: {reason}")
    if unseen_override is not None:
        unseen_name, replaced_medium = unseen_override
        lines.append("")
        lines.append(_format_unseen_warning(unseen_name, replaced_medium=replaced_medium))
    lines.append("")
    lines.append("Proceed? [y/N]: ")
    return "\n".join(lines)


def deliver_batch(
    batch_path: Path,
    *,
    station_name: str | None = None,
    unseen: bool = False,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    confirm_fn: ConfirmFn | None = None,
    progress_fn: ProgressFn | None = None,
    now: dt.datetime | None = None,
    redactor: SecretRedactor | None = None,
    _after_server_patch_hook: Callable[[str], None] | None = None,
) -> BatchDeliverResult:
    """Mark eligible ``prepared`` stations as ``delivered`` on server then ledger (R6-R9, R14)."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    emit = progress_fn if progress_fn is not None else (lambda msg: print(msg, file=sys.stderr))
    ask = confirm_fn if confirm_fn is not None else _prompt_stderr
    now_dt = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    delivered_at = format_utc_rfc3339(now_dt)
    assert delivered_at is not None

    if unseen and station_name is None:
        raise LifecycleError("--unseen requires --station <name>")

    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise LifecycleError(f"invalid batch file: {formatted}")

    resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    if resolved_admin_url is None:
        raise fleet_client.FleetError(
            "fleet administration listener URL is required for deliver "
            "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
        )

    if station_name is not None:
        selected = [st for st in spec.stations if st.name == station_name]
        if not selected:
            raise LifecycleError(
                f"station {station_name!r} is not listed in batch {spec.batch_id!r}"
            )
    else:
        selected = list(spec.stations)

    lp = ledger.ledger_path_for_batch(batch_path)
    events = ledger.read_ledger(lp)
    for ev in events:
        if ev.batch_id != spec.batch_id:
            raise ledger.LedgerError(
                f"ledger {lp.name} belongs to batch {ev.batch_id!r}, not {spec.batch_id!r}"
            )
    claims_snapshot = ledger.read_claims_readonly(lp)
    events_by_name: dict[str, list[ledger.LedgerEvent]] = {}
    for ev in events:
        events_by_name.setdefault(ev.name, []).append(ev)

    client = fleet_client.FleetAdminClient(
        resolved_admin_url,
        redactor=active_redactor,
        transport=fleet_transport,
    )
    station_docs = client.list_stations(lifecycles=ALL_LIFECYCLES)
    server_by_id: dict[str, dict[str, Any]] = {}
    for sdoc in station_docs:
        sid = sdoc.get("id")
        if isinstance(sid, str):
            server_by_id[sid] = sdoc

    single_mode = station_name is not None
    to_deliver: list[tuple[batch.StationSpec, _LedgerStationSummary, str | None]] = []
    to_heal: list[tuple[batch.StationSpec, _LedgerStationSummary, str | None]] = []
    already: list[tuple[batch.StationSpec, str | None]] = []
    staying: list[tuple[batch.StationSpec, str]] = []
    in_progress_names: list[str] = []
    summaries_by_name: dict[str, _LedgerStationSummary] = {}
    lifecycles_by_name: dict[str, str | None] = {}
    unseen_override: tuple[str, bool] | None = None

    for st in selected:
        summary = _summarize_ledger_station(
            st.name,
            st.host,
            events_by_name.get(st.name, []),
            claims_snapshot.get(st.name, {}),
            exclude_self_claim=True,
        )
        summaries_by_name[st.name] = summary
        sdoc = server_by_id.get(summary.station_id) if summary.station_id is not None else None
        if summary.in_progress:
            in_progress_names.append(st.name)
        kind, reason, srv_lc = _classify_station_for_deliver(
            st_spec=st,
            summary=summary,
            server_doc=sdoc,
            single_station_mode=single_mode,
            unseen=unseen,
            now_dt=now_dt,
            redactor=active_redactor,
        )
        lifecycles_by_name[st.name] = srv_lc
        if kind == "deliver":
            last_rep = (
                sdoc.get("last_report_at")
                if sdoc is not None and isinstance(sdoc.get("last_report_at"), str)
                else None
            )
            if (
                single_mode
                and unseen
                and not _is_seen_since_written(written_at=summary.written_at, last_seen_at=last_rep)
            ):
                unseen_override = (st.name, last_rep is not None)
            to_deliver.append((st, summary, reason))
        elif kind == "heal":
            to_heal.append((st, summary, reason))
        elif kind == "already":
            already.append((st, srv_lc))
        else:
            staying.append((st, reason or "not eligible"))

    # R14, M4 & Review 2 F3:
    # - In --station mode (or when every station in the batch is claimed by another live process),
    #   refuse with LedgerError so concurrent work on the target station is never silently skipped.
    # - In a multi-station batch where some stations are free and another is in progress, leave the
    #   in-progress station behind in the plan (exit 3) and deliver the free ones.
    # - Claim ONLY stations that will actually be modified (preserving pre-started station_id).
    if in_progress_names and (single_mode or len(in_progress_names) == len(selected)):
        ledger.assert_no_live_claims(lp, batch_id=spec.batch_id, station_names=in_progress_names)
    claim_targets = [st.name for st, _, _ in to_deliver] + [st.name for st, _, _ in to_heal]
    if single_mode and station_name is not None and station_name not in claim_targets:
        ledger.assert_no_live_claims(lp, batch_id=spec.batch_id, station_names=(station_name,))
    claim_sids = {name: summaries_by_name[name].station_id for name in claim_targets}
    claimed = ledger.reserve_stations_for_deliver(
        lp,
        batch_id=spec.batch_id,
        station_names=claim_targets,
        station_ids=claim_sids,
    )

    try:
        # M2: re-read the ledger WHILE HOLDING THE CLAIMS and re-classify every claimed
        # station so a concurrent `replace` or `retire` finishing during `list_stations` can
        # never leave `deliver` acting on a stale medium/token or appending after `retired`.
        if claimed:
            fresh_events = ledger.read_ledger(lp)
            fresh_claims = ledger.read_claims_readonly(lp)
            fresh_by_name: dict[str, list[ledger.LedgerEvent]] = {}
            for ev in fresh_events:
                fresh_by_name.setdefault(ev.name, []).append(ev)

            claimed_set = set(claimed)
            verified_to_deliver: list[
                tuple[batch.StationSpec, _LedgerStationSummary, str | None]
            ] = []
            verified_to_heal: list[tuple[batch.StationSpec, _LedgerStationSummary, str | None]] = []
            unseen_override = None

            for st in selected:
                if st.name not in claimed_set:
                    continue
                prior_summary = summaries_by_name[st.name]
                fresh_summary = _summarize_ledger_station(
                    st.name,
                    st.host,
                    fresh_by_name.get(st.name, []),
                    fresh_claims.get(st.name, {}),
                    exclude_self_claim=True,
                )
                ledger_changed = fresh_summary != prior_summary
                summaries_by_name[st.name] = fresh_summary
                if ledger_changed and fresh_summary.station_id is not None:
                    sdoc = client.get_station(fresh_summary.station_id)
                else:
                    sdoc = (
                        server_by_id.get(fresh_summary.station_id)
                        if fresh_summary.station_id is not None
                        else None
                    )
                kind, reason, srv_lc = _classify_station_for_deliver(
                    st_spec=st,
                    summary=fresh_summary,
                    server_doc=sdoc,
                    single_station_mode=single_mode,
                    unseen=unseen,
                    now_dt=now_dt,
                    redactor=active_redactor,
                )
                lifecycles_by_name[st.name] = srv_lc
                if kind == "deliver":
                    last_rep = (
                        sdoc.get("last_report_at")
                        if sdoc is not None and isinstance(sdoc.get("last_report_at"), str)
                        else None
                    )
                    if (
                        single_mode
                        and unseen
                        and not _is_seen_since_written(
                            written_at=fresh_summary.written_at, last_seen_at=last_rep
                        )
                    ):
                        unseen_override = (st.name, last_rep is not None)
                    verified_to_deliver.append((st, fresh_summary, reason))
                elif kind == "heal":
                    verified_to_heal.append((st, fresh_summary, reason))
                elif kind == "already":
                    already.append((st, srv_lc))
                else:
                    staying.append((st, reason or "not eligible"))

            to_deliver = verified_to_deliver
            to_heal = verified_to_heal

        outcomes_by_name: dict[str, DeliverStationOutcome] = {}
        for st, srv_lc in already:
            outcomes_by_name[st.name] = DeliverStationOutcome(
                name=st.name,
                station_id=summaries_by_name[st.name].station_id,
                status="already_delivered",
                reason=f"already {srv_lc or 'delivered'}",
                server_lifecycle=srv_lc,
                ledger_appended=False,
            )
        for st, reason in staying:
            outcomes_by_name[st.name] = DeliverStationOutcome(
                name=st.name,
                station_id=summaries_by_name[st.name].station_id,
                status="stayed_behind",
                reason=reason,
                server_lifecycle=lifecycles_by_name.get(st.name),
                ledger_appended=False,
            )

        if to_deliver or to_heal:
            prompt = _build_deliver_confirmation_prompt(
                batch_id=spec.batch_id,
                to_deliver=to_deliver,
                to_heal=to_heal,
                already=already,
                staying=staying,
                unseen_override=unseen_override,
            )
            answer = ask(prompt).strip().lower()
            if answer not in {"y", "yes"}:
                raise LifecycleError("delivery cancelled by operator")

            for st, summary, _note in to_deliver:
                assert summary.station_id is not None
                anchor = summary.latest_completed
                server_lc_after: str | None = None
                try:
                    updated = client.update_station_lifecycle(
                        summary.station_id, lifecycle="delivered"
                    )
                    server_lc_after = _clean_server_str(
                        updated.get("lifecycle"), redactor=active_redactor
                    )
                except fleet_client.FleetConflictError as exc:
                    if exc.code == "station_recently_reported":
                        emit(f"{st.name}: {RECENTLY_REPORTED_MESSAGE}")
                        outcomes_by_name[st.name] = DeliverStationOutcome(
                            name=st.name,
                            station_id=summary.station_id,
                            status="recently_reported",
                            reason=RECENTLY_REPORTED_MESSAGE,
                            server_lifecycle="prepared",
                            ledger_appended=False,
                        )
                        continue
                    if exc.code == "invalid_transition":
                        # Check whether another actor delivered it concurrently.
                        try:
                            latest_doc = client.get_station(summary.station_id)
                        except fleet_client.FleetError as lookup_exc:
                            reason_text = sanitize_terminal_text(
                                active_redactor.redact(str(lookup_exc))
                            )
                            emit(f"{st.name}: {reason_text}")
                            outcomes_by_name[st.name] = DeliverStationOutcome(
                                name=st.name,
                                station_id=summary.station_id,
                                status="failed",
                                reason=reason_text,
                                server_lifecycle=lifecycles_by_name.get(st.name),
                                ledger_appended=False,
                            )
                            continue
                        latest_lc = (
                            _clean_server_str(latest_doc.get("lifecycle"), redactor=active_redactor)
                            if latest_doc is not None
                            else None
                        )
                        if latest_lc in {"delivered", "reporting"}:
                            _ev, appended = ledger.record_delivered(
                                lp,
                                batch_id=spec.batch_id,
                                station_id=summary.station_id,
                                name=st.name,
                                host=summary.host,
                                bundle_release=anchor.bundle_release if anchor else None,
                                bundle_sha256=anchor.bundle_sha256 if anchor else None,
                                medium=anchor.medium if anchor else None,
                                token_id=anchor.token_id if anchor else None,
                                token_prefix=anchor.token_prefix if anchor else None,
                                token_status=anchor.token_status if anchor else "minted",
                                ssh_host_key_fingerprints=(
                                    anchor.ssh_host_key_fingerprints if anchor else None
                                ),
                                timestamp=delivered_at,
                                redactor=active_redactor,
                            )
                            outcomes_by_name[st.name] = DeliverStationOutcome(
                                name=st.name,
                                station_id=summary.station_id,
                                status="healed_ledger" if appended else "already_delivered",
                                reason=f"already {latest_lc} on server",
                                server_lifecycle=latest_lc,
                                ledger_appended=appended,
                            )
                            continue
                    reason_text = sanitize_terminal_text(active_redactor.redact(str(exc)))
                    emit(f"{st.name}: {reason_text}")
                    outcomes_by_name[st.name] = DeliverStationOutcome(
                        name=st.name,
                        station_id=summary.station_id,
                        status="failed",
                        reason=reason_text,
                        server_lifecycle=lifecycles_by_name.get(st.name),
                        ledger_appended=False,
                    )
                    continue
                except fleet_client.FleetError as exc:
                    reason_text = sanitize_terminal_text(active_redactor.redact(str(exc)))
                    emit(f"{st.name}: {reason_text}")
                    outcomes_by_name[st.name] = DeliverStationOutcome(
                        name=st.name,
                        station_id=summary.station_id,
                        status="failed",
                        reason=reason_text,
                        server_lifecycle=lifecycles_by_name.get(st.name),
                        ledger_appended=False,
                    )
                    continue

                if _after_server_patch_hook is not None:
                    _after_server_patch_hook(st.name)

                _ev, appended = ledger.record_delivered(
                    lp,
                    batch_id=spec.batch_id,
                    station_id=summary.station_id,
                    name=st.name,
                    host=summary.host,
                    bundle_release=anchor.bundle_release if anchor else None,
                    bundle_sha256=anchor.bundle_sha256 if anchor else None,
                    medium=anchor.medium if anchor else None,
                    token_id=anchor.token_id if anchor else None,
                    token_prefix=anchor.token_prefix if anchor else None,
                    token_status=anchor.token_status if anchor else "minted",
                    ssh_host_key_fingerprints=(
                        anchor.ssh_host_key_fingerprints if anchor else None
                    ),
                    timestamp=delivered_at,
                    redactor=active_redactor,
                )
                outcomes_by_name[st.name] = DeliverStationOutcome(
                    name=st.name,
                    station_id=summary.station_id,
                    status="delivered",
                    reason=None,
                    server_lifecycle=server_lc_after or "delivered",
                    ledger_appended=appended,
                )

            for st, summary, _note in to_heal:
                assert summary.station_id is not None
                anchor = summary.latest_completed
                _ev, appended = ledger.record_delivered(
                    lp,
                    batch_id=spec.batch_id,
                    station_id=summary.station_id,
                    name=st.name,
                    host=summary.host,
                    bundle_release=anchor.bundle_release if anchor else None,
                    bundle_sha256=anchor.bundle_sha256 if anchor else None,
                    medium=anchor.medium if anchor else None,
                    token_id=anchor.token_id if anchor else None,
                    token_prefix=anchor.token_prefix if anchor else None,
                    token_status=anchor.token_status if anchor else "minted",
                    ssh_host_key_fingerprints=(
                        anchor.ssh_host_key_fingerprints if anchor else None
                    ),
                    timestamp=delivered_at,
                    redactor=active_redactor,
                )
                srv_lc = lifecycles_by_name.get(st.name)
                outcomes_by_name[st.name] = DeliverStationOutcome(
                    name=st.name,
                    station_id=summary.station_id,
                    status="healed_ledger" if appended else "already_delivered",
                    reason=f"healed ledger (server already {srv_lc or 'delivered'})",
                    server_lifecycle=srv_lc,
                    ledger_appended=appended,
                )

        ordered_outcomes = tuple(outcomes_by_name[st.name] for st in selected)
        has_non_retired_stay = any(
            o.status == "stayed_behind" and o.reason != "retired" for o in ordered_outcomes
        )
        has_recent = any(o.status == "recently_reported" for o in ordered_outcomes)
        has_failed = any(o.status == "failed" for o in ordered_outcomes)
        any_succeeded = any(
            o.status in {"delivered", "healed_ledger", "already_delivered"}
            for o in ordered_outcomes
        )

        if has_failed and not any_succeeded and not has_recent and not has_non_retired_stay:
            exit_code = EXIT_ERROR
        elif has_recent or has_non_retired_stay or has_failed:
            exit_code = EXIT_ATTENTION
        else:
            exit_code = EXIT_OK

        return BatchDeliverResult(
            batch_id=spec.batch_id,
            delivered_at=delivered_at,
            outcomes=ordered_outcomes,
            exit_code=exit_code,
        )
    finally:
        ledger.release_stations_reservations(lp, claimed)


def format_deliver_result(result: BatchDeliverResult) -> str:
    """Render a human-readable summary of ``provision.py deliver`` (R6-R9)."""
    lines: list[str] = [f"Delivery summary for batch {result.batch_id} ({result.delivered_at}):"]
    for o in result.outcomes:
        detail = f": {o.reason}" if o.reason else ""
        lines.append(f"  {o.name} [{o.status}]{detail}")
    return "\n".join(lines)


def _format_retire_404_token_warning(state: Literal["minted", "may_exist"]) -> str:
    """Single-source-of-truth warning for ``retire`` 404 when ledger knows a token (R6, L4)."""
    if state == "may_exist":
        subject = "the ledger records that a token may exist on the server for this station"
    else:
        subject = "the ledger records a minted token for this station"
    return (
        f"Warning: {subject}, but this server does not know it (HTTP 404). "
        "Check the fleet administration server address "
        "(SILVASONIC_FLEET_ADMIN_URL / --fleet-admin-url) if this is not expected."
    )


@dataclass(frozen=True)
class RetireStationResult:
    """Result of ``provision.py retire <batch> --station <name>`` (R10-R13)."""

    batch_id: str
    station_id: str
    name: str
    host: str
    retired_at: str
    server_existed: bool
    server_retired: bool
    ledger_appended: bool
    already_retired: bool
    previous_lifecycle: str | None
    last_seen_at: str | None
    server_queried: bool = True
    ledger_recorded_token: bool = False
    ledger_token_state: Literal["minted", "may_exist"] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys with UTC RFC 3339 timestamps."""
        return {
            "ok": True,
            "batch_id": self.batch_id,
            "station_id": self.station_id,
            "name": self.name,
            "host": self.host,
            "retired_at": self.retired_at,
            "server_queried": self.server_queried,
            "server_existed": self.server_existed,
            "server_retired": self.server_retired,
            "ledger_appended": self.ledger_appended,
            "already_retired": self.already_retired,
            "previous_lifecycle": self.previous_lifecycle,
            "last_seen_at": self.last_seen_at,
            "ledger_recorded_token": self.ledger_recorded_token,
            "ledger_token_state": self.ledger_token_state,
        }


def _build_retire_confirmation_prompt(
    *,
    name: str,
    station_id: str,
    lifecycle_label: str,
    last_seen_label: str,
    warning: str | None = None,
) -> str:
    lines = [
        "Retire station (FINAL — cannot be undone):",
        f"  Name:       {name}",
        f"  Identifier: {station_id}",
        f"  Lifecycle:  {lifecycle_label}",
        f"  Last seen:  {last_seen_label}",
        "",
        "This revokes all fleet tokens for the station permanently.",
        "What retire does NOT do:",
        "  - The medium keeps its Wi-Fi key and recordings (wipe or destroy it separately).",
        "  - The station name stays taken until the station is deleted at the server.",
    ]
    if warning is not None:
        lines.append("")
        lines.append(warning)
    lines.append("")
    lines.append(f"Type the station name '{name}' to retire it: ")
    return "\n".join(lines)


def retire_station(
    batch_path: Path,
    *,
    station_name: str,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    confirm_fn: ConfirmFn | None = None,
    progress_fn: ProgressFn | None = None,
    now: dt.datetime | None = None,
    redactor: SecretRedactor | None = None,
    _after_server_patch_hook: Callable[[str], None] | None = None,
) -> RetireStationResult:
    """Permanently retire one station on the fleet server first, then in the ledger (R10-R14)."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    emit = progress_fn if progress_fn is not None else (lambda msg: print(msg, file=sys.stderr))
    ask = confirm_fn if confirm_fn is not None else _prompt_stderr
    now_dt = now.astimezone(dt.UTC) if now is not None else dt.datetime.now(dt.UTC)
    retired_at = format_utc_rfc3339(now_dt)
    assert retired_at is not None

    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise LifecycleError(f"invalid batch file: {formatted}")

    resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    if resolved_admin_url is None and spec.fleet_url is not None:
        raise fleet_client.FleetError(
            "fleet administration listener URL is required for retire "
            "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
        )

    lp = ledger.ledger_path_for_batch(batch_path)
    candidates = [(st.name, st.host) for st in spec.stations]
    reservation = ledger.reserve_station_for_retire(
        lp,
        batch_id=spec.batch_id,
        candidates=candidates,
        station_name=station_name,
    )
    retired_recorded = False
    try:
        ledger_token_state: Literal["minted", "may_exist"] | None
        if reservation.prior_token_ids or reservation.last_token_status == "minted":
            ledger_token_state = "minted"
        elif reservation.prior_token_may_exist_on_server:
            ledger_token_state = "may_exist"
        else:
            ledger_token_state = None
        ledger_has_token = ledger_token_state is not None
        # L5: refuse retiring ledger-only when the ledger records a minted or possible server token.
        if resolved_admin_url is None and ledger_has_token:
            raise fleet_client.FleetError(
                "fleet administration listener URL is required for retire because the ledger "
                "records a fleet token for this station "
                "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
            )

        client: fleet_client.FleetAdminClient | None = None
        server_doc: dict[str, Any] | None = None
        server_queried = resolved_admin_url is not None
        if resolved_admin_url is not None:
            client = fleet_client.FleetAdminClient(
                resolved_admin_url,
                redactor=active_redactor,
                transport=fleet_transport,
            )
            # R12: an unreachable server or auth refusal raises here and writes nothing.
            server_doc = client.get_station(reservation.station_id)
            if server_doc is None:
                # Review 2 F1: confirm we reached the administration stations API before trusting
                # HTTP 404 (the public listener answers 404 to every /stations path).
                client.verify_admin_stations_api()

        server_existed = server_doc is not None
        server_lifecycle = (
            _clean_server_str(server_doc.get("lifecycle"), redactor=active_redactor)
            if server_doc is not None
            else None
        )
        last_seen_at = (
            format_utc_rfc3339(
                server_doc.get("last_report_at")
                if isinstance(server_doc.get("last_report_at"), str)
                else None
            )
            if server_doc is not None
            else None
        )

        # Already retired on both server (or absent) and ledger -> idempotent no-op.
        ledger_already_retired = reservation.last_completed_event == "retired"
        if ledger_already_retired and (not server_existed or server_lifecycle == "retired"):
            return RetireStationResult(
                batch_id=spec.batch_id,
                station_id=reservation.station_id,
                name=reservation.name,
                host=reservation.host,
                retired_at=retired_at,
                server_existed=server_existed,
                server_retired=server_existed,
                ledger_appended=False,
                already_retired=True,
                previous_lifecycle=server_lifecycle,
                last_seen_at=last_seen_at,
                server_queried=server_queried,
                ledger_recorded_token=ledger_has_token,
                ledger_token_state=ledger_token_state,
            )

        if not server_queried:
            lifecycle_label = "no fleet server configured (not asked)"
        elif not server_existed:
            lifecycle_label = "not registered on server"
        elif server_lifecycle == "retired":
            lifecycle_label = "retired (on server; ledger update pending)"
        else:
            lifecycle_label = server_lifecycle or "unknown"
        last_seen_label = last_seen_at if last_seen_at is not None else "never"

        prompt = _build_retire_confirmation_prompt(
            name=sanitize_terminal_text(reservation.name),
            station_id=reservation.station_id,
            lifecycle_label=lifecycle_label,
            last_seen_label=last_seen_label,
            warning=(
                _format_retire_404_token_warning(ledger_token_state)
                if server_queried and not server_existed and ledger_token_state is not None
                else None
            ),
        )
        answer = ask(prompt).rstrip("\r\n")
        if answer != reservation.name:
            raise LifecycleError(
                f"station name mismatch; {reservation.name!r} was not retired (nothing changed)"
            )

        # R11: server first, then ledger.
        server_retired = False
        if server_existed:
            if server_lifecycle == "retired":
                server_retired = True
            else:
                assert client is not None
                try:
                    client.update_station_lifecycle(reservation.station_id, lifecycle="retired")
                    server_retired = True
                except fleet_client.FleetConflictError as exc:
                    if exc.code == "station_retired":
                        server_retired = True
                    else:
                        raise
                except fleet_client.FleetNotFoundError:
                    server_existed = False
                    server_retired = False

        if _after_server_patch_hook is not None:
            _after_server_patch_hook(reservation.name)

        _ev, appended = ledger.record_retired(
            lp,
            batch_id=spec.batch_id,
            station_id=reservation.station_id,
            name=reservation.name,
            host=reservation.host,
            bundle_release=reservation.prior_bundle_release,
            bundle_sha256=reservation.prior_bundle_sha256,
            medium=reservation.previous_medium,
            ssh_host_key_fingerprints=reservation.prior_ssh_host_key_fingerprints,
            timestamp=retired_at,
            redactor=active_redactor,
        )
        retired_recorded = True
        if not server_queried:
            emit(
                f"Notice: no fleet server configured (server was not asked) for station "
                f"{reservation.name!r} ({reservation.station_id}); recorded in ledger only."
            )
        elif not server_existed and not ledger_has_token:
            emit(
                f"Notice: station {reservation.name!r} ({reservation.station_id}) was not "
                "registered on the fleet server; nothing changed at the server."
            )
        return RetireStationResult(
            batch_id=spec.batch_id,
            station_id=reservation.station_id,
            name=reservation.name,
            host=reservation.host,
            retired_at=retired_at,
            server_existed=server_existed,
            server_retired=server_retired,
            ledger_appended=appended,
            already_retired=False,
            previous_lifecycle=server_lifecycle,
            last_seen_at=last_seen_at,
            server_queried=server_queried,
            ledger_recorded_token=ledger_has_token,
            ledger_token_state=ledger_token_state,
        )
    finally:
        if not retired_recorded:
            ledger.release_station_reservation(lp, reservation.name)


def format_retire_result(result: RetireStationResult) -> str:
    """Render a human-readable summary of ``provision.py retire`` including R12 & R13 caveats."""
    lines: list[str] = []
    if result.already_retired:
        lines.append(
            f"Station {result.name} ({result.station_id}) is already retired (nothing changed)."
        )
    elif result.server_existed:
        lines.append(
            f"Retired: {result.name} ({result.station_id}) — server set to retired "
            "(all fleet tokens revoked) and recorded in ledger."
        )
    elif not result.server_queried:
        lines.append(
            f"Retired: {result.name} ({result.station_id}) — recorded in ledger only "
            "(no fleet server configured; server was not asked)."
        )
    elif result.ledger_token_state is not None or result.ledger_recorded_token:
        lines.append(
            f"Retired: {result.name} ({result.station_id}) — recorded in ledger "
            "(station was not found on this fleet server)."
        )
        lines.append(_format_retire_404_token_warning(result.ledger_token_state or "minted"))
    else:
        lines.append(
            f"Retired: {result.name} ({result.station_id}) — recorded in ledger "
            "(station was not registered on the fleet server; nothing was at the server)."
        )
    lines.append(
        "Note: retire does not wipe the medium — the medium keeps its Wi-Fi key and recordings."
    )
    lines.append("Note: the station name stays taken until the station is deleted at the server.")
    return "\n".join(lines)


# ── First-boot following (usb1, R7a) ─────────────────────────────────────────

FollowOutcome = Literal[
    "accepted", "partial", "timeout", "interrupted", "no_fleet", "auth_refused", "error"
]


@dataclass(frozen=True)
class FollowResult:
    """Outcome of following a station's first boot via the fleet administration API (R7a)."""

    station_name: str
    station_id: str
    host: str
    outcome: FollowOutcome
    last_state: str
    version: str | None
    slot: str | None
    slot_accepted: bool | None
    recording: bool | None
    elapsed_seconds: float
    lines: tuple[str, ...]
    missing_count: int | None = None
    microphone_issue: str | None = None
    microphone_in_missing_list: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys."""
        return {
            "station_name": self.station_name,
            "station_id": self.station_id,
            "host": self.host,
            "outcome": self.outcome,
            "last_state": self.last_state,
            "version": self.version,
            "slot": self.slot,
            "slot_accepted": self.slot_accepted,
            "recording": self.recording,
            "missing_count": self.missing_count,
            "elapsed_seconds": round(self.elapsed_seconds, 4),
            "lines": list(self.lines),
        }


def _station_own_page_hint(host: str) -> str:
    clean_host = sanitize_terminal_text(host)
    return f"http://{clean_host}.local/ (or http://<station-ip>/ once on the network)"


def follow_station_first_boot(
    *,
    station_name: str,
    station_id: str,
    host: str,
    written_at: str | None,
    fleet_url: str | None,
    fleet_admin_url: str | None = None,
    token_status: str | None = "minted",
    min_expected_mics: int = 1,
    batch_path: Path | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    progress_fn: ProgressFn | None = None,
    redactor: SecretRedactor | None = None,
    timeout_s: float = FOLLOW_TIMEOUT_S,
    poll_interval_s: float | None = None,
    unseen_warn_s: float = FOLLOW_UNSEEN_WARN_S,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    install_sigint_handler: bool = True,
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> FollowResult:
    """Follow one station's first boot using ``status``'s fleet client until accepted (R7a).

    Emits strictly one line per state change (registered, first seen, recording,
    version/slot acceptance) until the station reports ``slot.accepted == True``,
    *timeout_s* (30 minutes) has elapsed, or the operator presses Ctrl-C.

    The SIGINT handler only sets a flag and never raises (Rule 4).
    """
    active_redactor = redactor if redactor is not None else SecretRedactor()
    clean_name = sanitize_terminal_text(station_name)
    emitted: list[str] = []

    def _emit(line: str) -> None:
        safe = sanitize_terminal_text(active_redactor.redact(line))
        emitted.append(safe)
        if progress_fn is not None:
            progress_fn(safe)

    def _no_fleet(reason: str) -> FollowResult:
        _emit(
            f"Cannot follow first boot for {clean_name}: {reason}. "
            f"Check the station's own page at {_station_own_page_hint(host)}."
        )
        return FollowResult(
            station_name=clean_name,
            station_id=station_id,
            host=sanitize_terminal_text(host),
            outcome="no_fleet",
            last_state="no_fleet",
            version=None,
            slot=None,
            slot_accepted=None,
            recording=None,
            elapsed_seconds=0.0,
            lines=tuple(emitted),
        )

    if fleet_url is None:
        return _no_fleet("batch does not configure fleet_url")
    if token_status == "pending":
        return _no_fleet("medium was written without a fleet token (token: pending)")
    try:
        resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    except fleet_client.FleetError as exc:
        return _no_fleet(str(exc))
    if resolved_admin_url is None:
        return _no_fleet(
            "fleet administration URL is not configured "
            "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
        )

    client = fleet_client.FleetAdminClient(
        resolved_admin_url,
        redactor=active_redactor,
        transport=fleet_transport,
    )

    stop_flag = [False]

    def _on_sigint(_signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    def _should_stop() -> bool:
        return stop_flag[0] or (stop_check is not None and stop_check())

    prev_sigint: Any = None
    installed_handler = False
    if install_sigint_handler and threading.current_thread() is threading.main_thread():
        with contextlib.suppress(OSError, ValueError):
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
            installed_handler = True

    effective_poll_s = FOLLOW_POLL_INTERVAL_S if poll_interval_s is None else poll_interval_s
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=timeout_s,
        max_polls=max_polls,
        stop_check=_should_stop,
    )
    start = budget.start
    deadline = budget.deadline if budget.deadline is not None else start + max(0.0, timeout_s)
    last_state = "waiting"
    last_conn_issue: str | None = None
    ever_queried_server = False
    emitted_registered = False
    emitted_seen = False
    emitted_unseen_10m = False
    last_recording_key: tuple[bool | None, int | None, int | None, str | None] | None = None
    last_slot_key: tuple[str | None, str | None, bool | None] | None = None

    cur_version: str | None = None
    cur_slot: str | None = None
    cur_slot_accepted: bool | None = None
    cur_recording: bool | None = None
    cur_missing_count: int | None = None
    cur_mic_issue: str | None = None

    pickup_hint = (
        f"provision.py status {shlex.quote(str(batch_path))} --follow {shlex.quote(clean_name)}"
        if batch_path is not None
        else f"provision.py status <batch> --follow {shlex.quote(clean_name)}"
    )

    try:
        while True:
            if _should_stop():
                _emit(
                    f"{clean_name}: stopped following (last state: {last_state}). "
                    f"Pick up later with '{pickup_hint}'."
                )
                return FollowResult(
                    station_name=clean_name,
                    station_id=station_id,
                    host=sanitize_terminal_text(host),
                    outcome="interrupted",
                    last_state=last_state,
                    version=cur_version,
                    slot=cur_slot,
                    slot_accepted=cur_slot_accepted,
                    recording=cur_recording,
                    missing_count=cur_missing_count,
                    elapsed_seconds=max(0.0, monotonic() - start),
                    lines=tuple(emitted),
                )

            try:
                sdoc = client.get_station(station_id)
                ever_queried_server = True
                last_conn_issue = None
            except fleet_client.FleetAuthError as exc:
                issue = f"fleet server refused login ({exc})"
                if last_conn_issue != issue:
                    _emit(f"{clean_name}: {issue}")
                    last_conn_issue = issue
                return FollowResult(
                    station_name=clean_name,
                    station_id=station_id,
                    host=sanitize_terminal_text(host),
                    outcome="auth_refused",
                    last_state="auth_refused",
                    version=cur_version,
                    slot=cur_slot,
                    slot_accepted=cur_slot_accepted,
                    recording=cur_recording,
                    missing_count=cur_missing_count,
                    elapsed_seconds=max(0.0, monotonic() - start),
                    lines=tuple(emitted),
                )
            except (fleet_client.FleetUnavailableError, fleet_client.FleetError) as exc:
                issue = f"fleet server unavailable ({exc})"
                if not ever_queried_server:
                    last_state = "server_unavailable"
                if last_conn_issue != issue:
                    _emit(f"{clean_name}: {issue}; retrying...")
                    last_conn_issue = issue
                sdoc = None

            if sdoc is not None:
                lc = _clean_server_str(sdoc.get("lifecycle"), redactor=active_redactor)
                last_seen_at = format_utc_rfc3339(
                    sdoc.get("last_report_at")
                    if isinstance(sdoc.get("last_report_at"), str)
                    else None
                )
                seen = _is_seen_since_written(written_at=written_at, last_seen_at=last_seen_at)

                if not seen:
                    if not emitted_registered:
                        last_state = f"registered ({lc or 'prepared'})"
                        _emit(
                            f"{clean_name}: registered (lifecycle={lc or 'prepared'}, "
                            "waiting for first report)"
                        )
                        emitted_registered = True
                else:
                    if not emitted_seen:
                        last_state = f"seen ({last_seen_at})"
                        _emit(
                            f"{clean_name}: first seen ({last_seen_at}, "
                            f"lifecycle={lc or 'unknown'})"
                        )
                        emitted_seen = True

                    rec, rec_count, exp_count = _extract_recording_info(
                        sdoc, min_expected=min_expected_mics
                    )
                    missing_count = _extract_missing_count(sdoc)
                    gap = (
                        _diagnose_bench_microphone_gap(
                            sdoc,
                            missing_count=missing_count,
                            rec_count=rec_count,
                            exp_count=exp_count,
                            min_expected=min_expected_mics,
                        )
                        if rec is False
                        else None
                    )
                    cur_recording = rec
                    cur_missing_count = missing_count
                    cur_mic_issue = gap.phrase if gap is not None else None
                    rec_key = (rec, rec_count, exp_count, cur_mic_issue)
                    if rec is not None and rec_key != last_recording_key:
                        counts = (
                            f" ({rec_count}/{exp_count})"
                            if rec_count is not None and exp_count is not None
                            else ""
                        )
                        if rec:
                            last_state = f"recording{counts}"
                            _emit(f"{clean_name}: recording{counts}")
                        elif gap is not None:
                            last_state = gap.phrase
                            _emit(f"{clean_name}: {gap.phrase}")
                        else:
                            last_state = f"not recording{counts}"
                            _emit(f"{clean_name}: not recording{counts}")
                        last_recording_key = rec_key

                    ver, sl, sl_acc = _extract_version_and_slot(sdoc, redactor=active_redactor)
                    cur_version, cur_slot, cur_slot_accepted = ver, sl, sl_acc
                    slot_key = (ver, sl, sl_acc)
                    if (ver is not None or sl is not None) and slot_key != last_slot_key:
                        last_slot_key = slot_key
                        if sl is not None and sl_acc is True:
                            accepted_text = _format_accepted_follow_text(
                                version=ver,
                                slot=sl,
                                gap=gap,
                            )
                            last_state = accepted_text
                            _emit(f"{clean_name}: {accepted_text}")
                            return FollowResult(
                                station_name=clean_name,
                                station_id=station_id,
                                host=sanitize_terminal_text(host),
                                outcome="accepted",
                                last_state=last_state,
                                version=cur_version,
                                slot=cur_slot,
                                slot_accepted=cur_slot_accepted,
                                recording=cur_recording,
                                missing_count=cur_missing_count,
                                microphone_issue=cur_mic_issue,
                                microphone_in_missing_list=(
                                    gap.in_missing_json if gap is not None else False
                                ),
                                elapsed_seconds=max(0.0, monotonic() - start),
                                lines=tuple(emitted),
                            )
                        if sl is not None and sl_acc is False:
                            last_state = f"version {ver or 'unknown'}, slot {sl} (not yet accepted)"
                            _emit(
                                f"{clean_name}: version {ver or 'unknown'}, "
                                f"slot {sl} (not yet accepted)"
                            )
                        elif ver is not None:
                            last_state = f"version {ver} (slot acceptance not reported by server)"
                            _emit(
                                f"{clean_name}: version {ver} "
                                "(slot acceptance not reported by server)"
                            )

            # L2: never claim the station was "not seen" unless the fleet server actually answered.
            if (
                ever_queried_server
                and not emitted_seen
                and not emitted_unseen_10m
                and (monotonic() - start) >= unseen_warn_s
            ):
                _emit(
                    f"{clean_name}: not seen after 10 minutes — check Raspberry Pi 5 "
                    "bootloader date (>= 2025-03-10), power, network, and microphone"
                )
                emitted_unseen_10m = True

            if _should_stop():
                _emit(
                    f"{clean_name}: stopped following (last state: {last_state}). "
                    f"Pick up later with '{pickup_hint}'."
                )
                return FollowResult(
                    station_name=clean_name,
                    station_id=station_id,
                    host=sanitize_terminal_text(host),
                    outcome="interrupted",
                    last_state=last_state,
                    version=cur_version,
                    slot=cur_slot,
                    slot_accepted=cur_slot_accepted,
                    recording=cur_recording,
                    missing_count=cur_missing_count,
                    elapsed_seconds=max(0.0, monotonic() - start),
                    lines=tuple(emitted),
                )

            now_t = monotonic()
            if budget.expired():
                _emit(
                    f"{clean_name}: follow timed out after {round(timeout_s / 60)} minutes "
                    f"(last state: {last_state}). Pick up later with '{pickup_hint}'."
                )
                return FollowResult(
                    station_name=clean_name,
                    station_id=station_id,
                    host=sanitize_terminal_text(host),
                    outcome="timeout",
                    last_state=last_state,
                    version=cur_version,
                    slot=cur_slot,
                    slot_accepted=cur_slot_accepted,
                    recording=cur_recording,
                    missing_count=cur_missing_count,
                    elapsed_seconds=max(0.0, now_t - start),
                    lines=tuple(emitted),
                )

            budget.record_poll("follow_station_first_boot")
            step_s = min(effective_poll_s, max(0.0, deadline - now_t))
            if sleep_fn is time.sleep:
                # Sleep in short slices so a SIGINT flag stops promptly without raising.
                def _sliced_sleep(total_s: float) -> None:
                    wake_at = monotonic() + total_s
                    slice_stagnant = 0
                    while not _should_stop() and monotonic() < wake_at:
                        t_b = monotonic()
                        sleep_fn(min(0.25, max(0.0, wake_at - t_b)))
                        if monotonic() <= t_b:
                            slice_stagnant += 1
                            if slice_stagnant >= 16:
                                break
                        else:
                            slice_stagnant = 0

                budget.sleep_and_track(_sliced_sleep, step_s)
            else:
                budget.sleep_and_track(sleep_fn, step_s)
    finally:
        if installed_handler and prev_sigint is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, prev_sigint)


def follow_batch_station(
    batch_path: Path,
    *,
    station_name: str,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    progress_fn: ProgressFn | None = None,
    redactor: SecretRedactor | None = None,
    timeout_s: float = FOLLOW_TIMEOUT_S,
    poll_interval_s: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    install_sigint_handler: bool = True,
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> FollowResult:
    """Resolve *station_name* from *batch_path* and its ledger, then follow its first boot (R7a)."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise LifecycleError(f"invalid batch file: {formatted}")

    matched = [st for st in spec.stations if st.name == station_name]
    if not matched:
        raise LifecycleError(f"station {station_name!r} is not listed in batch {spec.batch_id!r}")
    st_spec = matched[0]

    lp = ledger.ledger_path_for_batch(batch_path)
    claims = ledger.read_claims_readonly(lp)
    events, _tail_warning = ledger.read_ledger_lenient_tail(lp)
    for ev in events:
        if ev.batch_id != spec.batch_id:
            raise ledger.LedgerError(
                f"ledger {lp.name} belongs to batch {ev.batch_id!r}, not {spec.batch_id!r}"
            )
    st_events = [ev for ev in events if ev.name == st_spec.name]
    summary = _summarize_ledger_station(
        st_spec.name, st_spec.host, st_events, claims.get(st_spec.name, {})
    )
    if summary.station_id is None:
        raise LifecycleError(
            f"station {st_spec.name!r} has not been written yet in ledger {lp.name}"
        )

    return follow_station_first_boot(
        station_name=st_spec.name,
        station_id=summary.station_id,
        host=st_spec.host,
        written_at=summary.written_at,
        fleet_url=spec.fleet_url,
        fleet_admin_url=fleet_admin_url,
        token_status=summary.token_status,
        min_expected_mics=st_spec.microphones_expected,
        batch_path=batch_path,
        fleet_transport=fleet_transport,
        progress_fn=progress_fn,
        redactor=active_redactor,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        monotonic=monotonic,
        sleep_fn=sleep_fn,
        install_sigint_handler=install_sigint_handler,
        stop_check=stop_check,
        max_polls=max_polls,
    )


@dataclass(frozen=True)
class BatchFollowResult:
    """Aggregate result of following first boots of a whole batch (mass1 R0)."""

    batch_id: str
    outcome: FollowOutcome
    stations: tuple[FollowResult, ...]
    elapsed_seconds: float
    lines: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to stable JSON keys."""
        return {
            "batch_id": self.batch_id,
            "outcome": self.outcome,
            "stations": [s.to_dict() for s in self.stations],
            "microphone_missing": [
                s.station_name
                for s in self.stations
                if s.microphone_in_missing_list
                or (s.recording is False and s.missing_count is not None and s.missing_count > 0)
            ],
            "elapsed_seconds": round(self.elapsed_seconds, 4),
            "lines": list(self.lines),
        }


def follow_batch_first_boots(
    batch_path: Path,
    *,
    station_names: Sequence[str] | None = None,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    progress_fn: ProgressFn | None = None,
    redactor: SecretRedactor | None = None,
    timeout_s: float = FOLLOW_TIMEOUT_S,
    poll_interval_s: float | None = None,
    unseen_warn_s: float = FOLLOW_UNSEEN_WARN_S,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    install_sigint_handler: bool = True,
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> BatchFollowResult:
    """Follow the first boots of all written stations in *batch_path* via ``status``'s client (R0).

    Uses the exact same fleet client, recording/slot extraction, 10-minute
    unseen bootloader diagnostic, 30-minute timeout, and flag-only SIGINT
    handler as :func:`follow_station_first_boot`.
    """
    active_redactor = redactor if redactor is not None else SecretRedactor()
    emitted: list[str] = []

    def _emit(line: str) -> None:
        safe = sanitize_terminal_text(active_redactor.redact(line))
        emitted.append(safe)
        if progress_fn is not None:
            progress_fn(safe)

    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise LifecycleError(f"invalid batch file: {formatted}")

    lp = ledger.ledger_path_for_batch(batch_path)
    claims = ledger.read_claims_readonly(lp)
    events, _tail_warning = ledger.read_ledger_lenient_tail(lp)
    for ev in events:
        if ev.batch_id != spec.batch_id:
            raise ledger.LedgerError(
                f"ledger {lp.name} belongs to batch {ev.batch_id!r}, not {spec.batch_id!r}"
            )
    events_by_name: dict[str, list[ledger.LedgerEvent]] = {}
    for ev in events:
        events_by_name.setdefault(ev.name, []).append(ev)

    filter_set = set(station_names) if station_names is not None else None
    targets: list[tuple[batch.StationSpec, _LedgerStationSummary]] = []
    for st in spec.stations:
        if filter_set is not None and st.name not in filter_set:
            continue
        summary = _summarize_ledger_station(
            st.name, st.host, events_by_name.get(st.name, []), claims.get(st.name, {})
        )
        if summary.written and not summary.is_retired and summary.station_id is not None:
            targets.append((st, summary))

    if not targets:
        _emit(f"Batch {spec.batch_id}: no written stations to follow.")
        return BatchFollowResult(
            batch_id=spec.batch_id,
            outcome="accepted",
            stations=(),
            elapsed_seconds=0.0,
            lines=tuple(emitted),
        )

    def _no_fleet_all(reason: str) -> BatchFollowResult:
        results: list[FollowResult] = []
        for st, summary in targets:
            assert summary.station_id is not None
            msg = (
                f"Cannot follow first boot for {sanitize_terminal_text(st.name)}: {reason}. "
                f"Check the station's own page at {_station_own_page_hint(st.host)}."
            )
            _emit(msg)
            results.append(
                FollowResult(
                    station_name=sanitize_terminal_text(st.name),
                    station_id=summary.station_id,
                    host=sanitize_terminal_text(st.host),
                    outcome="no_fleet",
                    last_state="no_fleet",
                    version=None,
                    slot=None,
                    slot_accepted=None,
                    recording=None,
                    elapsed_seconds=0.0,
                    lines=(msg,),
                )
            )
        return BatchFollowResult(
            batch_id=spec.batch_id,
            outcome="no_fleet",
            stations=tuple(results),
            elapsed_seconds=0.0,
            lines=tuple(emitted),
        )

    if spec.fleet_url is None:
        return _no_fleet_all("batch does not configure fleet_url")
    try:
        resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    except fleet_client.FleetError as exc:
        return _no_fleet_all(str(exc))
    if resolved_admin_url is None:
        return _no_fleet_all(
            "fleet administration URL is not configured "
            "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
        )

    client = fleet_client.FleetAdminClient(
        resolved_admin_url,
        redactor=active_redactor,
        transport=fleet_transport,
    )

    stop_flag = [False]

    def _on_sigint(_signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    def _should_stop() -> bool:
        return stop_flag[0] or (stop_check is not None and stop_check())

    prev_sigint: Any = None
    installed_handler = False
    if install_sigint_handler and threading.current_thread() is threading.main_thread():
        with contextlib.suppress(OSError, ValueError):
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
            installed_handler = True

    @dataclass
    class _Track:
        st: batch.StationSpec
        summary: _LedgerStationSummary
        clean_name: str
        station_id: str
        done: bool = False
        outcome: FollowOutcome = "timeout"
        last_state: str = "waiting"
        emitted_registered: bool = False
        emitted_seen: bool = False
        emitted_unseen_10m: bool = False
        last_recording_key: tuple[bool | None, int | None, int | None, str | None] | None = None
        last_slot_key: tuple[str | None, str | None, bool | None] | None = None
        version: str | None = None
        slot: str | None = None
        slot_accepted: bool | None = None
        recording: bool | None = None
        missing_count: int | None = None
        mic_gap: _BenchMicGap | None = None
        lines: list[str] | None = None

    tracks: list[_Track] = []
    for st, summary in targets:
        assert summary.station_id is not None
        tr = _Track(
            st=st,
            summary=summary,
            clean_name=sanitize_terminal_text(st.name),
            station_id=summary.station_id,
            lines=[],
        )
        if summary.token_status == "pending":
            msg = (
                f"Cannot follow first boot for {tr.clean_name}: medium was written without a "
                f"fleet token (token: pending). Check {_station_own_page_hint(st.host)}."
            )
            _emit(msg)
            assert tr.lines is not None
            tr.lines.append(msg)
            tr.done = True
            tr.outcome = "no_fleet"
            tr.last_state = "no_fleet"
        tracks.append(tr)

    if all(tr.done for tr in tracks):
        return BatchFollowResult(
            batch_id=spec.batch_id,
            outcome="no_fleet",
            stations=tuple(
                FollowResult(
                    station_name=tr.clean_name,
                    station_id=tr.station_id,
                    host=sanitize_terminal_text(tr.st.host),
                    outcome=tr.outcome,
                    last_state=tr.last_state,
                    version=None,
                    slot=None,
                    slot_accepted=None,
                    recording=None,
                    elapsed_seconds=0.0,
                    lines=tuple(tr.lines or ()),
                )
                for tr in tracks
            ),
            elapsed_seconds=0.0,
            lines=tuple(emitted),
        )

    effective_poll_s = FOLLOW_POLL_INTERVAL_S if poll_interval_s is None else poll_interval_s
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=timeout_s,
        max_polls=max_polls,
        stop_check=_should_stop,
    )
    start = budget.start
    deadline = budget.deadline if budget.deadline is not None else start + max(0.0, timeout_s)
    ever_queried_server = False
    last_conn_issue: str | None = None
    pickup_hint = f"provision.py status {shlex.quote(str(batch_path))} --follow"

    def _track_emit(tr: _Track, line: str) -> None:
        safe = sanitize_terminal_text(active_redactor.redact(line))
        assert tr.lines is not None
        tr.lines.append(safe)
        _emit(safe)

    def _finish(overall: FollowOutcome) -> BatchFollowResult:
        elapsed = max(0.0, monotonic() - start)
        missing_tracks = [
            tr
            for tr in tracks
            if (tr.mic_gap is not None and tr.mic_gap.in_missing_json)
            or (tr.recording is False and tr.missing_count is not None and tr.missing_count > 0)
        ]
        if missing_tracks:
            names = ", ".join(tr.clean_name for tr in missing_tracks)
            noun = "station" if len(missing_tracks) == 1 else "stations"
            kinds = {
                tr.mic_gap.kind if tr.mic_gap is not None else "missing" for tr in missing_tracks
            }
            if kinds == {"disconnected"}:
                summary_head = "microphone not connected"
                summary_action = "reconnect before delivery"
            elif kinds == {"missing"}:
                summary_head = "microphone missing"
                summary_action = "connect before delivery"
            else:
                summary_head = "microphone missing or not connected"
                summary_action = "connect before delivery"
            _emit(
                f"Batch {spec.batch_id}: {summary_head} on {len(missing_tracks)} "
                f"{noun} ({names}); {summary_action}."
            )
        not_enrolled_tracks = [
            tr for tr in tracks if tr.mic_gap is not None and tr.mic_gap.kind == "not_enrolled"
        ]
        if not_enrolled_tracks:
            names = ", ".join(tr.clean_name for tr in not_enrolled_tracks)
            noun = "station" if len(not_enrolled_tracks) == 1 else "stations"
            _emit(
                f"Batch {spec.batch_id}: microphone connected but not enrolled on "
                f"{len(not_enrolled_tracks)} {noun} ({names}); enrol before delivery."
            )
        switched_off_tracks = [
            tr for tr in tracks if tr.mic_gap is not None and tr.mic_gap.kind == "switched_off"
        ]
        if switched_off_tracks:
            names = ", ".join(tr.clean_name for tr in switched_off_tracks)
            noun = "station" if len(switched_off_tracks) == 1 else "stations"
            _emit(
                f"Batch {spec.batch_id}: microphone connected but switched off on "
                f"{len(switched_off_tracks)} {noun} ({names}); switch on before delivery."
            )
        st_results: list[FollowResult] = []
        for tr in tracks:
            st_outcome = tr.outcome if tr.done else overall
            st_results.append(
                FollowResult(
                    station_name=tr.clean_name,
                    station_id=tr.station_id,
                    host=sanitize_terminal_text(tr.st.host),
                    outcome=st_outcome,
                    last_state=tr.last_state,
                    version=tr.version,
                    slot=tr.slot,
                    slot_accepted=tr.slot_accepted,
                    recording=tr.recording,
                    missing_count=tr.missing_count,
                    microphone_issue=tr.mic_gap.phrase if tr.mic_gap is not None else None,
                    microphone_in_missing_list=(
                        tr.mic_gap.in_missing_json if tr.mic_gap is not None else False
                    ),
                    elapsed_seconds=elapsed,
                    lines=tuple(tr.lines or ()),
                )
            )
        return BatchFollowResult(
            batch_id=spec.batch_id,
            outcome=overall,
            stations=tuple(st_results),
            elapsed_seconds=elapsed,
            lines=tuple(emitted),
        )

    try:
        while True:
            if _should_stop():
                _emit(f"Batch {spec.batch_id}: stopped following. Pick up with '{pickup_hint}'.")
                return _finish("interrupted")

            server_by_id: dict[str, dict[str, Any]] | None = None
            try:
                station_docs = client.list_stations(lifecycles=ALL_LIFECYCLES)
                ever_queried_server = True
                last_conn_issue = None
                server_by_id = {
                    str(sdoc["id"]): sdoc
                    for sdoc in station_docs
                    if isinstance(sdoc.get("id"), str)
                }
            except fleet_client.FleetAuthError as exc:
                issue = f"fleet server refused login ({exc})"
                if last_conn_issue != issue:
                    _emit(f"Batch {spec.batch_id}: {issue}")
                    last_conn_issue = issue
                for tr in tracks:
                    if not tr.done:
                        tr.last_state = "auth_refused"
                return _finish("auth_refused")
            except (fleet_client.FleetUnavailableError, fleet_client.FleetError) as exc:
                issue = f"fleet server unavailable ({exc})"
                if not ever_queried_server:
                    for tr in tracks:
                        if not tr.done:
                            tr.last_state = "server_unavailable"
                if last_conn_issue != issue:
                    _emit(f"Batch {spec.batch_id}: {issue}; retrying...")
                    last_conn_issue = issue

            if server_by_id is not None:
                for tr in tracks:
                    if tr.done:
                        continue
                    sdoc = server_by_id.get(tr.station_id)
                    if sdoc is None:
                        continue
                    lc = _clean_server_str(sdoc.get("lifecycle"), redactor=active_redactor)
                    last_seen_at = format_utc_rfc3339(
                        sdoc.get("last_report_at")
                        if isinstance(sdoc.get("last_report_at"), str)
                        else None
                    )
                    seen = _is_seen_since_written(
                        written_at=tr.summary.written_at, last_seen_at=last_seen_at
                    )
                    if not seen:
                        if not tr.emitted_registered:
                            tr.last_state = f"registered ({lc or 'prepared'})"
                            _track_emit(
                                tr,
                                f"{tr.clean_name}: registered (lifecycle={lc or 'prepared'}, "
                                "waiting for first report)",
                            )
                            tr.emitted_registered = True
                    else:
                        if not tr.emitted_seen:
                            tr.last_state = f"seen ({last_seen_at})"
                            _track_emit(
                                tr,
                                f"{tr.clean_name}: first seen ({last_seen_at}, "
                                f"lifecycle={lc or 'unknown'})",
                            )
                            tr.emitted_seen = True
                        rec, rec_count, exp_count = _extract_recording_info(
                            sdoc, min_expected=tr.st.microphones_expected
                        )
                        missing_count = _extract_missing_count(sdoc)
                        gap = (
                            _diagnose_bench_microphone_gap(
                                sdoc,
                                missing_count=missing_count,
                                rec_count=rec_count,
                                exp_count=exp_count,
                                min_expected=tr.st.microphones_expected,
                            )
                            if rec is False
                            else None
                        )
                        tr.recording = rec
                        tr.missing_count = missing_count
                        tr.mic_gap = gap
                        gap_phrase = gap.phrase if gap is not None else None
                        rec_key = (rec, rec_count, exp_count, gap_phrase)
                        if rec is not None and rec_key != tr.last_recording_key:
                            counts = (
                                f" ({rec_count}/{exp_count})"
                                if rec_count is not None and exp_count is not None
                                else ""
                            )
                            if rec:
                                tr.last_state = f"recording{counts}"
                                _track_emit(tr, f"{tr.clean_name}: recording{counts}")
                            elif gap is not None:
                                tr.last_state = gap.phrase
                                _track_emit(tr, f"{tr.clean_name}: {gap.phrase}")
                            else:
                                tr.last_state = f"not recording{counts}"
                                _track_emit(tr, f"{tr.clean_name}: not recording{counts}")
                            tr.last_recording_key = rec_key

                        ver, sl, sl_acc = _extract_version_and_slot(sdoc, redactor=active_redactor)
                        tr.version, tr.slot, tr.slot_accepted = ver, sl, sl_acc
                        slot_key = (ver, sl, sl_acc)
                        if (ver is not None or sl is not None) and slot_key != tr.last_slot_key:
                            tr.last_slot_key = slot_key
                            if sl is not None and sl_acc is True:
                                accepted_text = _format_accepted_follow_text(
                                    version=ver,
                                    slot=sl,
                                    gap=gap,
                                )
                                tr.last_state = accepted_text
                                _track_emit(tr, f"{tr.clean_name}: {accepted_text}")
                                tr.done = True
                                tr.outcome = "accepted"
                            elif sl is not None and sl_acc is False:
                                tr.last_state = (
                                    f"version {ver or 'unknown'}, slot {sl} (not yet accepted)"
                                )
                                _track_emit(
                                    tr,
                                    f"{tr.clean_name}: version {ver or 'unknown'}, "
                                    f"slot {sl} (not yet accepted)",
                                )
                            elif ver is not None:
                                tr.last_state = (
                                    f"version {ver} (slot acceptance not reported by server)"
                                )
                                _track_emit(
                                    tr,
                                    f"{tr.clean_name}: version {ver} "
                                    "(slot acceptance not reported by server)",
                                )

            if all(tr.done for tr in tracks):
                if all(tr.outcome == "accepted" for tr in tracks):
                    return _finish("accepted")
                unfollowed = [tr.clean_name for tr in tracks if tr.outcome != "accepted"]
                _emit(
                    f"Batch {spec.batch_id}: followed station(s) accepted, but "
                    f"{len(unfollowed)} station(s) were not followed ({', '.join(unfollowed)})."
                )
                return _finish("partial")

            if ever_queried_server and (monotonic() - start) >= unseen_warn_s:
                for tr in tracks:
                    if not tr.done and not tr.emitted_seen and not tr.emitted_unseen_10m:
                        _track_emit(
                            tr,
                            f"{tr.clean_name}: not seen after 10 minutes — check Raspberry Pi 5 "
                            "bootloader date (>= 2025-03-10), power, network, and microphone",
                        )
                        tr.emitted_unseen_10m = True

            if _should_stop():
                _emit(f"Batch {spec.batch_id}: stopped following. Pick up with '{pickup_hint}'.")
                return _finish("interrupted")

            now_t = monotonic()
            if budget.expired():
                pending_names = [tr.clean_name for tr in tracks if not tr.done]
                _emit(
                    f"Batch {spec.batch_id}: follow timed out after {round(timeout_s / 60)} "
                    f"minutes (pending: {', '.join(pending_names)}). Pick up with '{pickup_hint}'."
                )
                return _finish("timeout")

            budget.record_poll("follow_batch_first_boots")
            step_s = min(effective_poll_s, max(0.0, deadline - now_t))
            if sleep_fn is time.sleep:

                def _sliced_sleep_batch(total_s: float) -> None:
                    wake_at = monotonic() + total_s
                    slice_stagnant = 0
                    while not _should_stop() and monotonic() < wake_at:
                        t_b = monotonic()
                        sleep_fn(min(0.25, max(0.0, wake_at - t_b)))
                        if monotonic() <= t_b:
                            slice_stagnant += 1
                            if slice_stagnant >= 16:
                                break
                        else:
                            slice_stagnant = 0

                budget.sleep_and_track(_sliced_sleep_batch, step_s)
            else:
                budget.sleep_and_track(sleep_fn, step_s)
    finally:
        if installed_handler and prev_sigint is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, prev_sigint)
