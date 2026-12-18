#!/usr/bin/env python3
"""Shared post-switch Recorder verification for installer and cut-over tools.

Pure Python 3.11+ standard-library module shipped alongside
``deploy/native/install.py`` and ``deploy/native/migrate_station.py`` in every
Silvasonic release bundle.

Defines one contract for "this Recorder is healthy on the target release":

* The unit is ``active`` under systemd and its ``/proc/<MainPID>/exe`` lies
  inside ``releases/<expected_release>/`` (plus optional UID equality).
* ``status.json`` is freshly written after the switch, passes the
  ``service-status`` validator, and reports ``version == expected_release``.
* If the Recorder was in ``standby`` before the switch with a non-empty
  ``reason`` (for example ``device_missing`` or ``no_config``), it may either
  transition to ``recording`` (with a segment newer than the switch) or remain
  in ``standby`` with the **exact same** ``reason``.
* Otherwise (recorded before the switch, or pre-switch state unknown), it MUST
  report ``recorder.state == "recording"``, ``segments_promoted >= 1``, and a
  UTC ``last_segment_at`` timestamp at or after the switch
  (``>= math.floor(switch_wall_s)`` to accommodate whole-second RFC 3339
  timestamps).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: Default polling cadence when waiting for a restarted Recorder to settle.
DEFAULT_POLL_INTERVAL_S = 0.1
#: Recorder contract defaults used when deriving a per-Recorder check timeout floor (M1).
DEFAULT_SEGMENT_DURATION_S = 10.0
DEFAULT_HEARTBEAT_INTERVAL_S = 10.0
DEFAULT_TIMEOUT_MARGIN_S = 10.0
_MAX_RECORDER_CONFIG_BYTES = 64 * 1024


def _positive_finite_number(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return val if math.isfinite(val) and val > 0 else None


def effective_recorder_check_timeout_s(
    base_timeout_s: float,
    config_path: Path | None,
    *,
    margin_s: float = DEFAULT_TIMEOUT_MARGIN_S,
) -> float:
    """Derive a per-Recorder check timeout floor from ``config/recorder/<id>.json`` (M1).

    Because ``segments_promoted`` and ``last_segment_at`` advance only when one
    full segment rotates and ``status.json`` refreshes at most every
    ``heartbeat_interval_s``, a configured ``stream.segment_duration_s`` or
    ``heartbeat_interval_s`` requires waiting at least
    ``segment_duration_s + heartbeat_interval_s + margin_s``.  Returns
    ``base_timeout_s`` unchanged when ``config_path`` is missing, unreadable,
    not a regular non-symlink file, or declares neither field.
    """
    if config_path is None:
        return base_timeout_s
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(config_path, flags)
    except OSError:
        return base_timeout_s
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RECORDER_CONFIG_BYTES:
            return base_timeout_s
        raw = os.read(fd, _MAX_RECORDER_CONFIG_BYTES + 1)
        if len(raw) > _MAX_RECORDER_CONFIG_BYTES:
            return base_timeout_s
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return base_timeout_s
    finally:
        os.close(fd)

    if not isinstance(doc, dict):
        return base_timeout_s
    stream_obj = doc.get("stream")
    seg_s = (
        _positive_finite_number(stream_obj.get("segment_duration_s"))
        if isinstance(stream_obj, dict)
        else None
    )
    hb_s = _positive_finite_number(doc.get("heartbeat_interval_s"))
    if seg_s is None and hb_s is None:
        return base_timeout_s
    eff_seg = seg_s if seg_s is not None else DEFAULT_SEGMENT_DURATION_S
    eff_hb = hb_s if hb_s is not None else DEFAULT_HEARTBEAT_INTERVAL_S
    return max(base_timeout_s, eff_seg + eff_hb + margin_s)


@dataclasses.dataclass(frozen=True)
class PreSwitchRecorderState:
    """Recorder lifecycle state observed immediately before a release switch."""

    state: str | None = None
    reason: str | None = None


def capture_pre_switch_state(doc: dict[str, Any] | None) -> PreSwitchRecorderState:
    """Extract ``(state, reason)`` from a pre-switch ``status.json`` document."""
    if not isinstance(doc, dict):
        return PreSwitchRecorderState()
    rec = doc.get("recorder")
    if not isinstance(rec, dict):
        return PreSwitchRecorderState()
    raw_state = rec.get("state")
    raw_reason = rec.get("reason")
    return PreSwitchRecorderState(
        state=raw_state if isinstance(raw_state, str) else None,
        reason=raw_reason if isinstance(raw_reason, str) and raw_reason else None,
    )


def parse_iso_utc_epoch(raw: Any) -> float | None:
    """Parse an ISO-8601 / RFC 3339 timestamp with timezone into Unix epoch seconds."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def extract_recorder_recording_wall_s(doc: dict[str, Any], *, stopped_wall_s: float) -> float:
    """Return the Recorder's own wall-clock timestamp for its first new segment/recording."""
    ts_val = float(doc["timestamp"])
    rec = doc.get("recorder")
    if isinstance(rec, dict):
        seg_ts = parse_iso_utc_epoch(rec.get("last_segment_at"))
        if seg_ts is not None and seg_ts >= stopped_wall_s:
            return min(seg_ts, ts_val)
    return ts_val


def evaluate_recorder_status(
    doc: dict[str, Any],
    *,
    expected_release: str,
    switch_wall_s: float | None = None,
    before: PreSwitchRecorderState | None = None,
) -> tuple[bool, str, str | None]:
    """Evaluate one validated ``status.json`` against the shared recording contract.

    Returns ``(ok, reason, observed_state)``.
    """
    rec = doc.get("recorder")
    rec_state = rec.get("state") if isinstance(rec, dict) else None
    observed_state = rec_state if isinstance(rec_state, str) else None
    rec_reason = rec.get("reason") if isinstance(rec, dict) else None

    if doc.get("version") != expected_release:
        return (
            False,
            f"version_mismatch (got={doc.get('version')!r}, expected={expected_release!r})",
            observed_state,
        )

    if not isinstance(rec, dict):
        return False, "recorder_state=None (expected 'recording')", None

    if rec_state == "standby":
        if (
            before is not None
            and before.state == "standby"
            and before.reason is not None
            and rec_reason == before.reason
        ):
            return True, "ok", "standby"
        if before is not None and before.state == "standby":
            return (
                False,
                f"recorder_state='standby' (reason={rec_reason!r}, "
                f"expected standby reason={before.reason!r} or 'recording')",
                "standby",
            )
        return (
            False,
            f"recorder_state='standby' (reason={rec_reason!r}, expected 'recording')",
            "standby",
        )

    if rec_state != "recording":
        if rec_reason is not None:
            return (
                False,
                f"recorder_state={rec_state!r} (reason={rec_reason!r}, expected 'recording')",
                observed_state,
            )
        return (
            False,
            f"recorder_state={rec_state!r} (expected 'recording')",
            observed_state,
        )

    if switch_wall_s is not None:
        segs = rec.get("segments_promoted")
        if isinstance(segs, bool) or not isinstance(segs, int) or segs < 1:
            return (
                False,
                f"recorder_no_segment_after_switch (state='recording', segments_promoted={segs!r})",
                "recording",
            )
        seg_raw = rec.get("last_segment_at")
        seg_ts = parse_iso_utc_epoch(seg_raw)
        if seg_ts is None:
            return (
                False,
                f"recorder_missing_last_segment_at "
                f"(state='recording', last_segment_at={seg_raw!r})",
                "recording",
            )
        # Recorder formats last_segment_at at whole-second or sub-second UTC precision;
        # floor(switch_wall_s) allows a segment started within the same second as the
        # switch while rejecting any segment from before the switch.
        if seg_ts < math.floor(switch_wall_s):
            return (
                False,
                f"recorder_segment_older_than_switch "
                f"(state='recording', last_segment_at={seg_raw!r})",
                "recording",
            )

    return True, "ok", "recording"


def verify_recorder_after_switch(
    *,
    unit: str,
    instance_id: str,
    status_path: Path,
    expected_release: str,
    before_mtime_ns: int,
    switch_wall_s: float,
    timeout_s: float,
    is_unit_active: Callable[[str], bool],
    unit_main_pid: Callable[[str], int],
    read_proc_exe: Callable[[int], str | None],
    exe_in_release: Callable[[str | None, str], bool],
    read_and_validate_status: Callable[
        [Path, str], tuple[dict[str, Any] | None, os.stat_result | None, str | None]
    ],
    before_state: PreSwitchRecorderState | None = None,
    stopped_wall_s: float | None = None,
    read_proc_uid: Callable[[int], int | None] | None = None,
    expected_uid: int | None = None,
    stale_reason: str = "status_not_updated_after_restart",
    poll_sleep: Callable[[], None] | None = None,
) -> tuple[bool, str, float | None, str | None]:
    """Wait up to ``timeout_s`` for ``unit`` to prove healthy recording on ``expected_release``.

    Returns ``(ok, reason, recording_wall_s, observed_state)``.
    """
    deadline = time.monotonic() + timeout_s
    last_reason = "status_not_updated"
    last_state: str | None = None
    effective_stopped = switch_wall_s if stopped_wall_s is None else stopped_wall_s

    while True:
        if not is_unit_active(unit):
            last_reason = "unit_not_active"
            last_state = None
        else:
            pid = unit_main_pid(unit)
            exe = read_proc_exe(pid)
            actual_uid = (
                read_proc_uid(pid)
                if (expected_uid is not None and read_proc_uid is not None)
                else None
            )
            if not exe_in_release(exe, expected_release):
                last_reason = f"exe_outside_release (pid={pid}, exe={exe!r})"
                last_state = None
            elif expected_uid is not None and actual_uid != expected_uid:
                last_reason = (
                    f"uid_mismatch (pid={pid}, expected={expected_uid}, got={actual_uid!r})"
                )
                last_state = None
            else:
                doc, st, err = read_and_validate_status(status_path, instance_id)
                if doc is None or st is None:
                    last_reason = err or "status_invalid"
                    last_state = None
                else:
                    ts_val = float(doc["timestamp"])
                    written_after = (
                        st.st_mtime_ns > before_mtime_ns
                        if before_mtime_ns > 0
                        else ts_val >= switch_wall_s - 2.0 or st.st_mtime >= switch_wall_s - 2.0
                    )
                    if not written_after:
                        last_reason = stale_reason
                        rec_obj = doc.get("recorder")
                        raw_st = rec_obj.get("state") if isinstance(rec_obj, dict) else None
                        last_state = raw_st if isinstance(raw_st, str) else None
                    else:
                        ok, reason, obs_state = evaluate_recorder_status(
                            doc,
                            expected_release=expected_release,
                            switch_wall_s=switch_wall_s,
                            before=before_state,
                        )
                        last_state = obs_state
                        if ok:
                            rec_ts = extract_recorder_recording_wall_s(
                                doc, stopped_wall_s=effective_stopped
                            )
                            return True, "ok", rec_ts, obs_state
                        last_reason = reason

        if time.monotonic() >= deadline:
            return False, last_reason, None, last_state
        if poll_sleep is not None:
            poll_sleep()
        else:
            time.sleep(DEFAULT_POLL_INTERVAL_S)


def check_recorder_running(
    *,
    unit: str,
    instance_id: str,
    status_path: Path,
    expected_release: str,
    is_unit_active: Callable[[str], bool],
    unit_main_pid: Callable[[str], int],
    read_proc_exe: Callable[[int], str | None],
    exe_in_release: Callable[[str | None, str], bool],
    read_and_validate_status: Callable[
        [Path, str], tuple[dict[str, Any] | None, os.stat_result | None, str | None]
    ],
    read_proc_uid: Callable[[int], int | None] | None = None,
    expected_uid: int | None = None,
) -> tuple[bool, str]:
    """Single-shot check that ``unit`` runs ``expected_release`` and reports ``recording``."""
    if not is_unit_active(unit):
        return False, "unit_not_active"
    pid = unit_main_pid(unit)
    exe = read_proc_exe(pid)
    if not exe_in_release(exe, expected_release):
        return False, f"exe_outside_release (pid={pid}, exe={exe!r})"
    if expected_uid is not None and read_proc_uid is not None:
        actual_uid = read_proc_uid(pid)
        if actual_uid != expected_uid:
            return (
                False,
                f"uid_mismatch (pid={pid}, expected={expected_uid}, got={actual_uid!r})",
            )
    doc, _st, err = read_and_validate_status(status_path, instance_id)
    if doc is None:
        return False, err or "status_invalid"
    ok, reason, _obs_state = evaluate_recorder_status(
        doc,
        expected_release=expected_release,
        switch_wall_s=None,
        before=None,
    )
    return ok, reason
