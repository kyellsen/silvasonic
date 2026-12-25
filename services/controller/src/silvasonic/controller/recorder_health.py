"""Read native Recorder health from ``<runtime>/<instance_id>/status.json`` (ADR-0041, ADR-0042).

The Controller observes Recorder status files to report Recorder health in its
own ``recorders`` health component and log transitions.  It never reads
Recorder heartbeats from Redis and never starts, stops, or restarts any
Recorder process or container in response to status.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from pydantic import ValidationError
from silvasonic.core.runtime_status import (
    STATUS_FILE,
    Freshness,
    StatusFile,
    _read_regular_file,
    status_dir_name,
)
from silvasonic.core.schemas.status import (
    DEFAULT_HEARTBEAT_INTERVAL_S,
    HEARTBEAT_TTL_MIN_S,
    HEARTBEAT_TTL_MULTIPLIER,
    SERVICE_STATUS_SUPPORTED_MAJOR,
    HeartbeatPayload,
    RecorderStatus,
    RecorderStatusReason,
    unsupported_status_contract_version,
)

log = structlog.get_logger()

RecorderHealthStatus = Literal[
    "recording",
    "standby",
    "config_rejected",
    "stopped",
    "stale",
    "missing",
    "malformed",
]


@dataclass(frozen=True)
class RecorderHealthObservation:
    """Classified health observation of one desired native Recorder."""

    instance_id: str
    status: RecorderHealthStatus
    healthy: bool
    reason: RecorderStatusReason | None = None
    detail: str | None = None
    recorder: RecorderStatus | None = None
    age_s: float | None = None


class RecorderHealthMonitor:
    """Reads and classifies ``<runtime>/<instance_id>/status.json`` for desired Recorders."""

    def __init__(
        self,
        runtime_path: Path | None,
        *,
        freshness: Freshness | None = None,
    ) -> None:
        """Observe status files beneath *runtime_path* using monotonic *freshness*."""
        self._runtime_path = runtime_path
        self._freshness = freshness or Freshness()
        self._last_state: dict[str, tuple[RecorderHealthStatus, RecorderStatusReason | None]] = {}

    def check(self, desired_ids: Iterable[str]) -> dict[str, RecorderHealthObservation]:
        """Inspect status files for *desired_ids* and log state transitions once."""
        ordered_ids = list(dict.fromkeys(desired_ids))
        if not ordered_ids:
            self._last_state.clear()
            self._freshness.ages([])
            return {}

        if self._runtime_path is None:
            observations = {
                inst_id: RecorderHealthObservation(
                    instance_id=inst_id,
                    status="missing",
                    healthy=False,
                    detail="SILVASONIC_RUNTIME_PATH unset",
                )
                for inst_id in ordered_ids
            }
            self._log_transitions(observations)
            return observations

        files: list[StatusFile] = []
        raw_by_id: dict[str, StatusFile] = {}
        unreadable_ids: dict[str, str] = {}

        try:
            rt_stat = os.stat(self._runtime_path)
        except FileNotFoundError:
            observations = {
                inst_id: RecorderHealthObservation(
                    instance_id=inst_id,
                    status="missing",
                    healthy=False,
                    detail="runtime directory missing",
                )
                for inst_id in ordered_ids
            }
            self._freshness.ages([])
            self._log_transitions(observations)
            return observations
        except OSError as exc:
            observations = {
                inst_id: RecorderHealthObservation(
                    instance_id=inst_id,
                    status="malformed",
                    healthy=False,
                    detail=f"runtime directory unreadable: {exc}",
                )
                for inst_id in ordered_ids
            }
            self._freshness.ages([])
            self._log_transitions(observations)
            return observations

        if not stat.S_ISDIR(rt_stat.st_mode):
            observations = {
                inst_id: RecorderHealthObservation(
                    instance_id=inst_id,
                    status="malformed",
                    healthy=False,
                    detail="runtime path is not a directory",
                )
                for inst_id in ordered_ids
            }
            self._freshness.ages([])
            self._log_transitions(observations)
            return observations

        for inst_id in ordered_ids:
            dir_name = status_dir_name(inst_id)
            if dir_name is None:
                unreadable_ids[inst_id] = "invalid instance_id"
                continue
            status_path = self._runtime_path / dir_name / STATUS_FILE
            read = _read_regular_file(status_path)
            if read is not None:
                sf = StatusFile(inst_id, *read)
                files.append(sf)
                raw_by_id[inst_id] = sf
                continue
            try:
                os.lstat(status_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                unreadable_ids[inst_id] = f"status path unreadable: {exc}"
            else:
                unreadable_ids[inst_id] = "status path is not a readable regular file"

        ages = self._freshness.ages(files)
        observations = {}

        for inst_id in ordered_ids:
            if inst_id in unreadable_ids:
                observations[inst_id] = RecorderHealthObservation(
                    instance_id=inst_id,
                    status="malformed",
                    healthy=False,
                    detail=unreadable_ids[inst_id],
                )
                continue

            sf = raw_by_id.get(inst_id)
            if sf is None:
                observations[inst_id] = RecorderHealthObservation(
                    instance_id=inst_id,
                    status="missing",
                    healthy=False,
                )
                continue

            observations[inst_id] = self._classify(inst_id, sf.document, ages[inst_id])

        self._log_transitions(observations)
        return observations

    def _classify(
        self,
        instance_id: str,
        document: bytes,
        age_s: float,
    ) -> RecorderHealthObservation:
        """Validate one status document and classify its Recorder state."""
        unsupported = unsupported_status_contract_version(document)
        if unsupported is not None:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail=(
                    f"unsupported contract_version {unsupported} "
                    f"(supported: <= {SERVICE_STATUS_SUPPORTED_MAJOR})"
                ),
                age_s=age_s,
            )

        try:
            beat = HeartbeatPayload.model_validate_json(document)
        except (ValidationError, UnicodeDecodeError) as exc:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail=str(exc)[:200],
                age_s=age_s,
            )

        if beat.contract_version > SERVICE_STATUS_SUPPORTED_MAJOR:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail=(
                    f"unsupported contract_version {beat.contract_version} "
                    f"(supported: <= {SERVICE_STATUS_SUPPORTED_MAJOR})"
                ),
                age_s=age_s,
            )

        if beat.service != "recorder":
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail=f"unexpected service {beat.service!r}",
                age_s=age_s,
            )

        if beat.instance_id != instance_id:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail=f"instance_id mismatch ({beat.instance_id!r})",
                age_s=age_s,
            )

        rec = beat.recorder
        if rec is None:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="malformed",
                healthy=False,
                detail="missing typed recorder status block",
                age_s=age_s,
            )

        # Contract B-5: a terminal 'stopped' status document never goes stale.
        if rec.state == "stopped":
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="stopped",
                healthy=False,
                reason=rec.reason,
                detail=rec.detail,
                recorder=rec,
                age_s=age_s,
            )

        interval_s = (
            beat.interval_s if beat.interval_s is not None else DEFAULT_HEARTBEAT_INTERVAL_S
        )
        ttl_s = max(interval_s * HEARTBEAT_TTL_MULTIPLIER, HEARTBEAT_TTL_MIN_S)
        if age_s > ttl_s:
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="stale",
                healthy=False,
                reason=rec.reason,
                detail=f"status unchanged for {age_s:.0f} s (limit {ttl_s:.0f} s)",
                recorder=rec,
                age_s=age_s,
            )

        if rec.state == "standby":
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="standby",
                healthy=False,
                reason=rec.reason,
                detail=rec.detail,
                recorder=rec,
                age_s=age_s,
            )

        if rec.reason == "config_rejected":
            return RecorderHealthObservation(
                instance_id=instance_id,
                status="config_rejected",
                healthy=False,
                reason="config_rejected",
                detail=rec.detail,
                recorder=rec,
                age_s=age_s,
            )

        return RecorderHealthObservation(
            instance_id=instance_id,
            status="recording",
            healthy=True,
            reason=rec.reason,
            detail=rec.detail,
            recorder=rec,
            age_s=age_s,
        )

    def _log_transitions(self, observations: Mapping[str, RecorderHealthObservation]) -> None:
        """Log each Recorder's status only when its state or reason changes."""
        current_keys = set(observations)
        for gone in set(self._last_state) - current_keys:
            del self._last_state[gone]

        for inst_id, obs in observations.items():
            state_key = (obs.status, obs.reason)
            previous = self._last_state.get(inst_id)
            if previous == state_key:
                continue
            self._last_state[inst_id] = state_key

            if obs.status == "missing":
                log.warning("reconciler.recorder_status_missing", instance_id=inst_id)
            elif obs.status == "malformed":
                log.warning(
                    "reconciler.recorder_status_malformed",
                    instance_id=inst_id,
                    detail=obs.detail,
                )
            elif obs.status == "stale":
                log.warning(
                    "reconciler.recorder_status_stale",
                    instance_id=inst_id,
                    age_s=round(obs.age_s or 0.0, 1),
                )
            elif obs.status == "stopped":
                log.warning(
                    "reconciler.recorder_status_stopped",
                    instance_id=inst_id,
                    reason=obs.reason,
                    detail=obs.detail,
                )
            elif obs.status == "config_rejected":
                log.warning(
                    "reconciler.recorder_config_rejected",
                    instance_id=inst_id,
                    detail=obs.detail,
                )
            elif obs.status == "standby":
                log.info(
                    "reconciler.recorder_status_standby",
                    instance_id=inst_id,
                    reason=obs.reason,
                    detail=obs.detail,
                )
            elif previous is not None:
                log.info("reconciler.recorder_status_recording", instance_id=inst_id)

    @staticmethod
    def summarize(
        observations: Mapping[str, RecorderHealthObservation],
        *,
        failed_config_ids: Iterable[str] = (),
        awaiting_workspace_ids: Iterable[str] = (),
        sync_failed_ids: Iterable[str] = (),
        sync_error: str | None = None,
        held_unknown_cards: Iterable[int] = (),
    ) -> tuple[bool, str]:
        """Format observations and config/sync faults for the ``recorders`` component."""
        awaiting_ws = sorted(set(awaiting_workspace_ids))
        failed_cfg = sorted(set(failed_config_ids) - set(awaiting_ws))
        failed_sync = sorted(set(sync_failed_ids))
        unknown_cards = sorted(set(held_unknown_cards))
        if (
            not observations
            and not awaiting_ws
            and not failed_cfg
            and not failed_sync
            and sync_error is None
            and not unknown_cards
        ):
            return True, "no desired recorders"

        recording = sum(1 for obs in observations.values() if obs.status == "recording")
        unhealthy = [obs for _, obs in sorted(observations.items()) if not obs.healthy]
        if (
            not unhealthy
            and not awaiting_ws
            and not failed_cfg
            and not failed_sync
            and sync_error is None
            and not unknown_cards
        ):
            return True, f"{recording} recording"

        parts: list[str] = []
        if recording:
            parts.append(f"{recording} recording")
        if unknown_cards:
            if len(unknown_cards) == 1:
                parts.append(f"changes held: unidentified card {unknown_cards[0]}")
            else:
                card_list = ", ".join(str(c) for c in unknown_cards)
                parts.append(f"changes held: unidentified cards {card_list}")
        if sync_error is not None:
            parts.append(f"config sync failed: {sync_error}")
        for inst_id in awaiting_ws:
            parts.append(f"{inst_id}: awaiting_workspace_name")
        for inst_id in failed_cfg:
            parts.append(f"{inst_id}: config_invalid")
        for inst_id in failed_sync:
            parts.append(f"{inst_id}: config_sync_failed")
        for obs in unhealthy:
            if obs.reason and obs.reason != obs.status:
                parts.append(f"{obs.instance_id}: {obs.status} ({obs.reason})")
            else:
                parts.append(f"{obs.instance_id}: {obs.status}")
        return False, "; ".join(parts)
