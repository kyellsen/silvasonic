"""Single pure channel-judgement function shared by Fetch and Apply (D2, R2, R3, D6).

Decodes and CMS-verifies the signed ``update-channel`` envelope against the
slot's keyring using ``silvasonic_slot.bundle``, enforces ``kind``,
``contract_version``, ``platform``, ``channel``, ``sequence`` upper bound and
anti-replay, ``expires_at``, SemVer progression, deterministic wave membership
(ADR-0044 §6 D5), ``paused``, and the station's failure list.

Returns one reason from a closed set (:data:`VALID_REASONS`).
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from silvasonic_slot.bundle import (
    BundleVerificationError,
    _verify_cms_signature,
    compare_semver,
    parse_rfc3339_utc,
)

#: Highest ``update-channel`` contract major version supported.
SUPPORTED_CHANNEL_CONTRACT_VERSION = 1

#: Required ``kind`` inside every signed ``update-channel`` payload (ADR-0044 §6 D3).
UPDATE_CHANNEL_KIND = "silvasonic-update-channel"

#: Maximum byte size accepted for a channel envelope (R1: 64 KiB).
MAX_CHANNEL_ENVELOPE_BYTES = 64 * 1024

#: Highest allowed ``sequence`` per the ``update-channel`` contract (2**53 - 1, R2).
MAX_CHANNEL_SEQUENCE = 9_007_199_254_740_991

StatusPhase = Literal[
    "idle",
    "waiting_for_wave",
    "downloading",
    "installed_waiting_for_window",
    "trial",
    "failed",
    "disabled",
]

#: Closed set of status phases emitted in ``/run/silvasonic-update/status.json`` (R9).
VALID_PHASES: frozenset[str] = frozenset(
    {
        "idle",
        "waiting_for_wave",
        "downloading",
        "installed_waiting_for_window",
        "trial",
        "failed",
        "disabled",
    }
)

#: Closed set of machine-readable reasons across judge, fetch, and apply (R2, R9).
VALID_REASONS: frozenset[str] = frozenset(
    {
        "idle",
        "update_available",
        "mode_manual",
        "url_invalid",
        "station_id_missing",
        "running_release_unknown",
        "clock_unsynchronized",
        "network_unreachable",
        "fetch_failed",
        "backoff_waiting",
        "envelope_too_large",
        "envelope_invalid",
        "signature_missing",
        "signature_invalid",
        "certificate_expired",
        "certificate_not_yet_valid",
        "certificate_untrusted",
        "keyring_missing",
        "openssl_missing",
        "contract_version_unsupported",
        "wrong_kind",
        "platform_mismatch",
        "channel_mismatch",
        "sequence_out_of_range",
        "sequence_replay",
        "channel_expired",
        "up_to_date",
        "channel_paused",
        "not_in_wave",
        "release_failed_previously",
        "metered_connection",
        "insufficient_space",
        "download_incomplete",
        "download_size_exceeded",
        "bundle_hash_mismatch",
        "bundle_size_mismatch",
        "bundle_channel_mismatch",
        "bundle_invalid",
        "model_download_failed",
        "model_hash_mismatch",
        "model_path_conflict",
        "spool_invalid",
        "spool_missing",
        "notify_only",
        "first_boot_pending",
        "trial_pending",
        "slot_unconfirmed",
        "window_invalid",
        "outside_window",
        "recording_unmet_waiting",
        "installed",
        "activated",
        "repair_armed",
        "install_failed",
        "activate_failed",
        "apply_lock_busy",
        "operator_rollback",
    }
)

_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_BUILD_ID = r"[0-9A-Za-z-]+"
_SEMVER_RE = re.compile(
    rf"\A(?P<major>{_SEMVER_NUMERIC})\.(?P<minor>{_SEMVER_NUMERIC})\.(?P<patch>{_SEMVER_NUMERIC})"
    rf"(?:-(?P<pre>{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*))?"
    rf"(?:\+(?P<build>{_SEMVER_BUILD_ID}(?:\.{_SEMVER_BUILD_ID})*))?\Z"
)
_PLATFORM_RE = re.compile(r"\A[a-z0-9]+(?:[-_][a-z0-9]+)+\Z")
_CHANNEL_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_GROUP_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_NOTE_LANG_RE = re.compile(r"\A[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
_REL_PATH_RE = re.compile(rf"\A{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*\Z")


@dataclass(frozen=True)
class ParsedChannelBundle:
    """Validated ``bundle`` object inside an ``update-channel`` payload."""

    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ParsedChannelRollout:
    """Validated ``rollout`` object inside an ``update-channel`` payload."""

    groups: tuple[str, ...]
    percent: int
    paused: bool


@dataclass(frozen=True)
class ParsedChannelPayload:
    """Validated signed ``update-channel`` payload."""

    contract_version: int
    kind: str
    platform: str
    channel: str
    sequence: int
    published_at: dt.datetime
    expires_at: dt.datetime
    release: str
    schema_head: int
    bundle: ParsedChannelBundle
    rollout: ParsedChannelRollout
    notes: dict[str, str] | None


@dataclass(frozen=True)
class JudgeResult:
    """Outcome of :func:`judge_channel`, shared verbatim between Fetch and Apply (R2)."""

    action: Literal["update", "no_update"]
    document_accepted: bool
    reason: str
    phase: StatusPhase
    payload: ParsedChannelPayload | None = None
    detail: str = ""


def rollout_bucket(station_id: str | UUID, release: str) -> int:
    r"""Compute deterministic wave bucket ``0..99`` per ADR-0044 §6 D5.

    Formula: ``uint64_be(SHA-256(UTF-8("<canonical_uuid>\n<release>"))[0:8]) % 100``.
    """
    if isinstance(station_id, UUID):
        canonical = str(station_id)
    elif isinstance(station_id, str):
        canonical = str(UUID(station_id))
    else:
        raise TypeError(f"station_id must be UUID or str, got {type(station_id).__name__}")
    if not isinstance(release, str) or not release or "\n" in release or "\r" in release:
        raise ValueError(f"invalid release string: {release!r}")
    digest = hashlib.sha256(f"{canonical}\n{release}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def station_in_wave(
    station_id: str | UUID,
    release: str,
    rollout: ParsedChannelRollout,
    *,
    station_group: str | None = None,
) -> bool:
    """Evaluate ADR-0044 §6 D5 wave membership locally."""
    if rollout.paused:
        return False
    if station_group is not None and station_group in rollout.groups:
        return True
    return rollout_bucket(station_id, release) < rollout.percent


def _refuse(reason: str, detail: str, *, phase: StatusPhase = "idle") -> JudgeResult:
    assert reason in VALID_REASONS, f"unknown reason: {reason!r}"
    return JudgeResult(
        action="no_update",
        document_accepted=False,
        reason=reason,
        phase=phase,
        payload=None,
        detail=detail,
    )


def judge_channel(
    raw_bytes: bytes,
    *,
    keyring_path: Path,
    expected_platform: str,
    expected_channel: str,
    running_release: str | None,
    station_id: str | None,
    station_group: str | None,
    highest_sequence: int | None,
    failed_releases: Collection[str],
    now_utc: dt.datetime,
    clock_synced: bool,
    clock_floor_utc: dt.datetime | None = None,
    work_dir: Path | None = None,
) -> JudgeResult:
    """Verify and judge one signed ``update-channel`` envelope (R2).

    ``document_accepted`` is ``True`` ONLY when the envelope, CMS signature,
    every contract field, ``sequence`` bounds/anti-replay, and ``expires_at``
    all pass. A refused file NEVER advances ``highest_sequence`` (R2).
    """
    if not clock_synced:
        return _refuse("clock_unsynchronized", "system clock is not synchronized")

    if len(raw_bytes) > MAX_CHANNEL_ENVELOPE_BYTES:
        return _refuse(
            "envelope_too_large",
            f"channel envelope size {len(raw_bytes)} exceeds {MAX_CHANNEL_ENVELOPE_BYTES} bytes",
        )

    try:
        env = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _refuse("envelope_invalid", f"channel envelope is not valid UTF-8 JSON: {exc}")
    if not isinstance(env, dict):
        return _refuse("envelope_invalid", "channel envelope must be a JSON object")

    raw_payload = env.get("payload")
    raw_sig = env.get("signature")
    if not isinstance(raw_payload, str) or not raw_payload:
        return _refuse("envelope_invalid", "channel envelope missing base64 payload")
    if not isinstance(raw_sig, str) or not raw_sig:
        return _refuse("signature_missing", "channel envelope missing base64 signature")

    try:
        payload_bytes = base64.b64decode(raw_payload, validate=True)
        sig_bytes = base64.b64decode(raw_sig, validate=True)
    except (binascii.Error, ValueError) as exc:
        return _refuse("envelope_invalid", f"invalid base64 in channel envelope: {exc}")

    effective_now = now_utc.astimezone(dt.UTC)
    try:
        _verify_cms_signature(
            payload_bytes,
            sig_bytes,
            keyring_path=keyring_path,
            work_parent=work_dir,
            now_utc=effective_now,
            clock_floor_utc=clock_floor_utc,
            clock_synced=True,
        )
    except BundleVerificationError as exc:
        code = exc.code if exc.code in VALID_REASONS else "signature_invalid"
        return _refuse(code, str(exc))

    try:
        doc = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _refuse("envelope_invalid", f"signed channel payload is not valid UTF-8 JSON: {exc}")
    if not isinstance(doc, dict):
        return _refuse("envelope_invalid", "signed channel payload must be a JSON object")

    raw_cv = doc.get("contract_version", 1)
    if isinstance(raw_cv, bool) or not isinstance(raw_cv, int) or raw_cv < 1:
        return _refuse("envelope_invalid", f"invalid contract_version: {raw_cv!r}")
    if raw_cv > SUPPORTED_CHANNEL_CONTRACT_VERSION:
        return _refuse(
            "contract_version_unsupported",
            f"unsupported update-channel contract_version {raw_cv}",
        )

    kind = doc.get("kind")
    if kind != UPDATE_CHANNEL_KIND:
        return _refuse(
            "wrong_kind",
            f"unexpected channel kind {kind!r} (expected {UPDATE_CHANNEL_KIND!r})",
        )

    platform = doc.get("platform")
    if (
        not isinstance(platform, str)
        or not (3 <= len(platform) <= 64)
        or _PLATFORM_RE.fullmatch(platform) is None
    ):
        return _refuse("envelope_invalid", f"invalid platform: {platform!r}")
    if platform != expected_platform:
        return _refuse(
            "platform_mismatch",
            f"channel platform {platform!r} != station platform {expected_platform!r}",
        )

    channel = doc.get("channel")
    if not isinstance(channel, str) or _CHANNEL_RE.fullmatch(channel) is None:
        return _refuse("envelope_invalid", f"invalid channel name: {channel!r}")
    if channel != expected_channel:
        return _refuse(
            "channel_mismatch",
            f"channel {channel!r} != configured channel {expected_channel!r}",
        )

    sequence = doc.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        return _refuse("envelope_invalid", f"invalid sequence type: {sequence!r}")
    if sequence < 1 or sequence > MAX_CHANNEL_SEQUENCE:
        return _refuse(
            "sequence_out_of_range",
            f"sequence {sequence} outside 1..{MAX_CHANNEL_SEQUENCE}",
        )

    published_at = parse_rfc3339_utc(doc.get("published_at", ""))
    expires_at = parse_rfc3339_utc(doc.get("expires_at", ""))
    if published_at is None or expires_at is None:
        return _refuse("envelope_invalid", "invalid published_at or expires_at timestamp")
    if expires_at <= published_at:
        return _refuse("envelope_invalid", "expires_at must be strictly after published_at")

    release = doc.get("release")
    if not isinstance(release, str) or _SEMVER_RE.fullmatch(release) is None:
        return _refuse("envelope_invalid", f"invalid release SemVer: {release!r}")

    schema_head = doc.get("schema_head")
    if isinstance(schema_head, bool) or not isinstance(schema_head, int) or schema_head < 1:
        return _refuse("envelope_invalid", f"invalid schema_head: {schema_head!r}")

    raw_bundle = doc.get("bundle")
    if not isinstance(raw_bundle, dict):
        return _refuse("envelope_invalid", "channel payload missing bundle object")
    b_path = raw_bundle.get("path")
    b_size = raw_bundle.get("size_bytes")
    b_sha = raw_bundle.get("sha256")
    if (
        not isinstance(b_path, str)
        or not (1 <= len(b_path) <= 512)
        or _REL_PATH_RE.fullmatch(b_path) is None
    ):
        return _refuse("envelope_invalid", f"invalid bundle.path: {b_path!r}")
    if isinstance(b_size, bool) or not isinstance(b_size, int) or b_size < 1:
        return _refuse("envelope_invalid", f"invalid bundle.size_bytes: {b_size!r}")
    if not isinstance(b_sha, str) or _SHA256_RE.fullmatch(b_sha) is None:
        return _refuse("envelope_invalid", f"invalid bundle.sha256: {b_sha!r}")

    raw_rollout = doc.get("rollout")
    if not isinstance(raw_rollout, dict):
        return _refuse("envelope_invalid", "channel payload missing rollout object")
    raw_groups = raw_rollout.get("groups", [])
    if not isinstance(raw_groups, list):
        return _refuse("envelope_invalid", "rollout.groups must be a list")
    groups: list[str] = []
    seen_groups: set[str] = set()
    for g in raw_groups:
        if not isinstance(g, str) or _GROUP_RE.fullmatch(g) is None:
            return _refuse("envelope_invalid", f"invalid rollout group: {g!r}")
        if g in seen_groups:
            return _refuse("envelope_invalid", f"duplicate rollout group: {g!r}")
        seen_groups.add(g)
        groups.append(g)

    percent = raw_rollout.get("percent")
    if isinstance(percent, bool) or not isinstance(percent, int) or not (0 <= percent <= 100):
        return _refuse("envelope_invalid", f"invalid rollout.percent: {percent!r}")
    paused = raw_rollout.get("paused", False)
    if not isinstance(paused, bool):
        return _refuse("envelope_invalid", f"invalid rollout.paused: {paused!r}")

    raw_notes = doc.get("notes")
    notes: dict[str, str] | None = None
    if raw_notes is not None:
        if not isinstance(raw_notes, dict):
            return _refuse("envelope_invalid", "notes must be an object or null")
        notes = {}
        for lang, text in raw_notes.items():
            if not isinstance(lang, str) or _NOTE_LANG_RE.fullmatch(lang) is None:
                return _refuse("envelope_invalid", f"invalid notes language tag: {lang!r}")
            if not isinstance(text, str) or not (1 <= len(text) <= 500):
                return _refuse("envelope_invalid", f"invalid note text for {lang!r}")
            notes[lang] = text

    # Anti-replay: sequence must not be lower than the highest previously accepted.
    if highest_sequence is not None and sequence < highest_sequence:
        return _refuse(
            "sequence_replay",
            f"channel sequence {sequence} < highest seen {highest_sequence}",
        )

    # Expiry check: an expired channel is refused and never advances highest_sequence.
    if effective_now >= expires_at:
        return _refuse(
            "channel_expired",
            f"channel expired at {expires_at.isoformat(timespec='seconds').replace('+00:00', 'Z')}",
        )

    parsed = ParsedChannelPayload(
        contract_version=raw_cv,
        kind=kind,
        platform=platform,
        channel=channel,
        sequence=sequence,
        published_at=published_at,
        expires_at=expires_at,
        release=release,
        schema_head=schema_head,
        bundle=ParsedChannelBundle(path=b_path, size_bytes=b_size, sha256=b_sha),
        rollout=ParsedChannelRollout(groups=tuple(groups), percent=percent, paused=paused),
        notes=notes,
    )

    # Signature and whole document are accepted from here on.
    if not running_release:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="running_release_unknown",
            phase="idle",
            payload=parsed,
            detail="cannot determine running release",
        )

    try:
        cmp_val = compare_semver(parsed.release, running_release)
    except ValueError as exc:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="running_release_unknown",
            phase="idle",
            payload=parsed,
            detail=f"cannot compare running release {running_release!r}: {exc}",
        )

    if cmp_val <= 0:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="up_to_date",
            phase="idle",
            payload=parsed,
            detail=f"offered {parsed.release} <= running {running_release}",
        )

    if parsed.rollout.paused:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="channel_paused",
            phase="idle",
            payload=parsed,
            detail="channel rollout is paused",
        )

    if not station_id:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="station_id_missing",
            phase="idle",
            payload=parsed,
            detail="station-id missing; cannot compute wave bucket",
        )
    try:
        in_wave = station_in_wave(
            station_id,
            parsed.release,
            parsed.rollout,
            station_group=station_group,
        )
    except ValueError as exc:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="station_id_missing",
            phase="idle",
            payload=parsed,
            detail=f"invalid station-id: {exc}",
        )

    if not in_wave:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="not_in_wave",
            phase="waiting_for_wave",
            payload=parsed,
            detail=f"station not in wave (percent={parsed.rollout.percent})",
        )

    if parsed.release in failed_releases:
        return JudgeResult(
            action="no_update",
            document_accepted=True,
            reason="release_failed_previously",
            phase="failed",
            payload=parsed,
            detail=f"release {parsed.release} previously failed on this station",
        )

    return JudgeResult(
        action="update",
        document_accepted=True,
        reason="update_available",
        phase="idle",
        payload=parsed,
        detail=f"update {parsed.release} available (seq={parsed.sequence})",
    )
