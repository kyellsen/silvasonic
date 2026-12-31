"""Privileged no-network Apply half of ``silvasonic-update`` (D1, D3, R2, R5, R6, R6a, R6b, R7, R9).

Runs as ``root`` with ``PrivateNetwork=yes``. Trusts nothing Fetch wrote:
re-verifies the raw signed channel envelope, bundle, and models from the spool
(rejecting symlinks, hard links, and tampered files via ``O_NOFOLLOW`` and
``st_nlink == 1`` into a root-owned ``0700`` staging area), maintains
``/data/update/client-state.json`` durably, writes
``/run/silvasonic-update/status.json`` (``0644``, atomic), and calls
``silvasonic-slot install`` / ``activate`` exclusively (D3).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silvasonic_slot.autoboot import other_slot
from silvasonic_slot.bundle import (
    BundleVerificationError,
    ModelSpec,
    compare_semver,
    parse_rfc3339_utc,
    verify_and_read_bundle,
)
from silvasonic_slot.provisioned import provisioned_mark_exists
from silvasonic_slot.state import read_state, utc_now_iso
from silvasonic_slot.switcher import SlotRefusalError, SlotSwitcher, _default_is_clock_synced

from .config import (
    DEFAULT_STATION_ID_PATH,
    DEFAULT_UPDATE_ENV_PATH,
    MIN_WINDOW_REMAINING_MINUTES,
    UpdateConfig,
    evaluate_window,
    load_update_config,
)
from .fetch import (
    MIN_FREE_BYTES_AFTER_DOWNLOAD,
    MIN_FREE_FRACTION_AFTER_DOWNLOAD,
    default_disk_usage,
)
from .judge import (
    MAX_CHANNEL_ENVELOPE_BYTES,
    StatusPhase,
    judge_channel,
)
from .state import (
    ClientState,
    FailedReleaseRecord,
    build_status_document,
    format_utc,
    read_client_state,
    read_status_file,
    sequence_key,
    write_client_state_durable,
    write_fetch_hint,
    write_status_file,
)

#: Uninterrupted non-recording duration required before ``--repair`` (24 h, R6a).
REPAIR_UNMET_DURATION = dt.timedelta(hours=24)

#: Uninterrupted healthy recording duration on old release to clear R6b failure (24 h, R6b).
REPAIR_CLEAR_HEALTHY_DURATION = dt.timedelta(hours=24)

#: Fixed numeric UID/GID of ``silvasonic`` owning ``/data/silvasonic/models`` (ADR-0044 §5.3).
SILVASONIC_MODEL_UID = 450
SILVASONIC_MODEL_GID = 450

_COPY_CHUNK_BYTES = 256 * 1024

#: Read flags for files other accounts may have placed: no symlink, and no wait for a FIFO's
#: writer (``O_NONBLOCK`` has no effect on a regular file).
_UNTRUSTED_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

#: Verification and install refusal codes inherent to the bundle or the bundle against this
#: station (C2). Only these codes are remembered in ``failed_install_bundles``; any other code
#: (a busy lock, a certificate not valid yet) is transient and retried on the next run.
PERMANENT_INSTALL_REFUSAL_CODES: frozenset[str] = frozenset(
    {
        "platform_mismatch",
        "bundle_older_than_running",
        "schema_head_below_db",
        "partition_too_small",
        "bundle_invalid_archive",
        "manifest_invalid",
        "contract_version_unsupported",
        "signature_missing",
        "signature_invalid",
        "certificate_expired",
        "certificate_untrusted",
        "image_size_mismatch",
        "image_hash_mismatch",
    }
)


class ApplyLockBusyError(RuntimeError):
    """Raised when another Apply or retry process already holds ``apply.lock``."""


class ApplySpoolError(RuntimeError):
    """Structured refusal raised when a spooled file fails security or integrity checks."""

    def __init__(self, reason: str, message: str) -> None:
        """Store machine-readable refusal reason and diagnostic message."""
        super().__init__(message)
        self.reason = reason


@dataclass
class ApplyEnvironment:
    """Injectable environment for :func:`run_apply` and :func:`run_retry`."""

    switcher: SlotSwitcher
    data_dir: Path = Path("/data")
    spool_dir: Path = Path("/data/update-spool")
    run_dir: Path = Path("/run/silvasonic-update")
    update_env_path: Path = DEFAULT_UPDATE_ENV_PATH
    station_id_path: Path = DEFAULT_STATION_ID_PATH
    keyring_path: Path = Path("/usr/share/silvasonic/slot-keyring.pem")
    platform: str = "rpi5-arm64"
    now_utc: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC)
    is_clock_synced: Callable[[], bool] = _default_is_clock_synced
    disk_usage: Callable[[Path], tuple[int, int]] = default_disk_usage
    model_owner_uid: int | None = SILVASONIC_MODEL_UID
    model_owner_gid: int | None = SILVASONIC_MODEL_GID

    @property
    def client_state_path(self) -> Path:
        """Authoritative persistent update-client state under root-owned ``/data/update/``."""
        return self.data_dir / "update" / "client-state.json"

    @property
    def staging_dir(self) -> Path:
        """Root-owned ``0700`` staging area where Apply copies and verifies spooled bundles."""
        return self.data_dir / "update" / "staging"

    @property
    def models_dir(self) -> Path:
        """Station models directory read by the switcher and analysis workers."""
        return self.data_dir / "silvasonic" / "models"

    @property
    def status_path(self) -> Path:
        """Runtime status file ``/run/silvasonic-update/status.json`` (R9)."""
        return self.run_dir / "status.json"

    @property
    def apply_lock_path(self) -> Path:
        """Exclusive non-blocking lock protecting staging and client state (C2)."""
        return self.run_dir / "apply.lock"


@contextlib.contextmanager
def acquire_apply_lock(lock_path: Path) -> Generator[None]:
    """Acquire non-blocking exclusive ``flock`` on ``lock_path`` (C2).

    Raises :class:`ApplyLockBusyError` immediately if another Apply or retry
    process holds the lock.
    """
    if not lock_path.parent.exists() and not lock_path.parent.is_symlink():
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(lock_path.parent, 0o755)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise ApplyLockBusyError(
                    f"another silvasonic-update run holds exclusive lock {lock_path}"
                ) from exc
            raise
        yield
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def is_apply_lock_held(lock_path: Path) -> bool:
    """Probe whether another process currently holds ``lock_path`` without blocking."""
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        raise
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            raise
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _log_entry_key(entry: dict[str, Any]) -> str:
    return "|".join(
        str(entry.get(k) or "")
        for k in ("timestamp", "result", "to_slot", "to_release", "trial_id")
    )


#: Max gap between timer ticks for uninterrupted 24 h tracking (C6: 6 h + 1 h jitter + 1 h Fetch
#: timeout + margin).
_MAX_CONTINUOUS_SAMPLE_GAP = dt.timedelta(hours=10)


def _cleanup_staging_dir(staging_dir: Path) -> None:
    """Remove leftover staged bundles or temp files left by a prior interrupted run (L1)."""
    if not staging_dir.is_dir() or staging_dir.is_symlink():
        return
    for entry in staging_dir.iterdir():
        with contextlib.suppress(OSError):
            if entry.is_file() or entry.is_symlink():
                entry.unlink()


def sync_audit_log_failures(state: ClientState, switcher: SlotSwitcher) -> bool:
    """Ingest new trial failures/confirmations from ``update-log.jsonl`` (R7, R6b, L7).

    Uses a monotonic entry-count cursor (``processed_log_count``) so logs growing past 500
    entries never re-ingest cleared failures or reset recording timers.
    Returns True if ``state`` was modified.
    """
    entries = switcher.log()
    seen = set(state.processed_log_keys)
    changed = False

    # Pre-index confirm_failed entries by trial_id so trial_fallback knows
    # whether a --repair trial failed ONLY because no Recorder recorded (R6b).
    no_rec_confirm_by_trial: dict[str, bool] = {}
    other_confirm_by_trial: dict[str, bool] = {}
    for entry in entries:
        if entry.get("result") != "confirm_failed":
            continue
        tid = entry.get("trial_id")
        if not isinstance(tid, str) or not tid:
            continue
        if (
            entry.get("repair") is True
            and entry.get("failed_check") == "check1_no_recorder_recording"
        ):
            no_rec_confirm_by_trial[tid] = True
        else:
            other_confirm_by_trial[tid] = True

    start_idx = state.processed_log_count if state.processed_log_count <= len(entries) else 0
    for entry in entries[start_idx:]:
        key = _log_entry_key(entry)
        if key in seen:
            continue
        seen.add(key)
        state.processed_log_keys.append(key)
        changed = True

        result = entry.get("result")
        to_release = entry.get("to_release")
        if not isinstance(to_release, str) or not to_release:
            continue
        trial_id = entry.get("trial_id") if isinstance(entry.get("trial_id"), str) else None
        is_repair = bool(entry.get("repair", False))
        reason = str(entry.get("reason") or result or "trial_failed")
        ts = str(entry.get("timestamp") or "")

        if result == "confirmed":
            if to_release in state.failed_releases:
                del state.failed_releases[to_release]
            # C3: an operator rollback (confirmed entry with to_release < from_release)
            # puts from_release on failed_releases so Apply will not re-arm it.
            from_release = entry.get("from_release")
            if isinstance(from_release, str) and from_release:
                with contextlib.suppress(ValueError):
                    if compare_semver(to_release, from_release) < 0:
                        state.failed_releases[from_release] = FailedReleaseRecord(
                            release=from_release,
                            reason="operator_rollback",
                            failed_at=ts,
                            result="confirmed",
                            trial_id=trial_id,
                            repair=False,
                            repair_no_recorder_only=False,
                        )
            state.failed_install_bundles.clear()
            state.recording_unmet_since = None
            state.recording_unmet_last_seen = None
            continue

        if result in (
            "confirm_failed",
            "trial_fallback",
            "trial_never_started",
            "deadline_timeout",
        ):
            is_repair_no_rec_only = False
            if result == "confirm_failed":
                is_repair_no_rec_only = (
                    is_repair and entry.get("failed_check") == "check1_no_recorder_recording"
                )
            elif result == "trial_fallback" and is_repair and trial_id is not None:
                is_repair_no_rec_only = no_rec_confirm_by_trial.get(
                    trial_id, False
                ) and not other_confirm_by_trial.get(trial_id, False)
            existing = state.failed_releases.get(to_release)
            # If we already saw confirm_failed for this exact trial_id, preserve its specific
            # repair_no_recorder_only verdict and reason when trial_fallback arrives next.
            if (
                existing is not None
                and trial_id is not None
                and existing.trial_id == trial_id
                and result == "trial_fallback"
            ):
                if existing.repair_no_recorder_only and not is_repair_no_rec_only:
                    existing.repair_no_recorder_only = False
                continue

            state.failed_releases[to_release] = FailedReleaseRecord(
                release=to_release,
                reason=reason,
                failed_at=ts,
                result=str(result),
                trial_id=trial_id,
                repair=is_repair,
                repair_no_recorder_only=is_repair_no_rec_only,
            )

    if state.processed_log_count != len(entries):
        state.processed_log_count = len(entries)
        changed = True
    return changed


def update_recording_timers(
    state: ClientState,
    switcher: SlotSwitcher,
    *,
    now_utc: dt.datetime,
    clock_synced: bool,
) -> tuple[bool, str, bool]:
    """Advance R6a/R6b 24 h recording timers via the switcher's own check (L6).

    Returns ``(recording_ok, recording_reason, repair_eligible)``.
    An unsynchronized clock NEVER advances or triggers either 24 h duration (R6a),
    and a gap larger than ``_MAX_CONTINUOUS_SAMPLE_GAP`` (e.g. station powered off)
    resets the uninterrupted streak (L6).
    """
    rec_ok, rec_reason = switcher.check_recording_health()
    now_iso = utc_now_iso(now_utc)

    if rec_ok:
        state.recording_unmet_since = None
        state.recording_unmet_last_seen = None
        if clock_synced:
            last_seen = (
                parse_rfc3339_utc(state.recording_met_last_seen)
                if state.recording_met_last_seen is not None
                else None
            )
            since = (
                parse_rfc3339_utc(state.recording_met_since)
                if state.recording_met_since is not None
                else None
            )
            if (
                since is None
                or now_utc < since
                or (last_seen is not None and now_utc - last_seen > _MAX_CONTINUOUS_SAMPLE_GAP)
            ):
                state.recording_met_since = now_iso
            elif now_utc - since >= REPAIR_CLEAR_HEALTHY_DURATION:
                # R6b: remove ONLY failures from --repair runs that failed solely
                # because no Recorder recorded; every other failure stays.
                to_remove = [
                    rel for rel, rec in state.failed_releases.items() if rec.repair_no_recorder_only
                ]
                for rel in to_remove:
                    del state.failed_releases[rel]
            state.recording_met_last_seen = now_iso
        return True, rec_reason, False

    # Recording check is unmet.
    state.recording_met_since = None
    state.recording_met_last_seen = None
    repair_eligible = False
    if clock_synced:
        last_seen = (
            parse_rfc3339_utc(state.recording_unmet_last_seen)
            if state.recording_unmet_last_seen is not None
            else None
        )
        since = (
            parse_rfc3339_utc(state.recording_unmet_since)
            if state.recording_unmet_since is not None
            else None
        )
        if (
            since is None
            or now_utc < since
            or (last_seen is not None and now_utc - last_seen > _MAX_CONTINUOUS_SAMPLE_GAP)
        ):
            state.recording_unmet_since = now_iso
        elif now_utc - since >= REPAIR_UNMET_DURATION:
            repair_eligible = True
        state.recording_unmet_last_seen = now_iso
    return False, rec_reason, repair_eligible


def _read_spool_regular_bytes(path: Path, *, max_bytes: int) -> bytes:
    """Open a spooled file with ``O_NOFOLLOW``, require ``st_nlink == 1``, and bound size."""
    try:
        fd = os.open(path, _UNTRUSTED_READ_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise ApplySpoolError("spool_missing", f"spooled file missing: {path}") from exc
        raise ApplySpoolError("spool_invalid", f"cannot safely open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ApplySpoolError("spool_invalid", f"spooled file is not regular: {path}")
        if st.st_nlink != 1:
            raise ApplySpoolError(
                "spool_invalid", f"refusing hard-linked spooled file (nlink={st.st_nlink}): {path}"
            )
        if st.st_size > max_bytes:
            raise ApplySpoolError(
                "envelope_too_large", f"spooled file {path} exceeds {max_bytes} bytes"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ApplySpoolError(
                "envelope_too_large", f"spooled file {path} grew beyond {max_bytes} bytes"
            )
        return data
    finally:
        if fd >= 0:
            os.close(fd)


def _open_or_create_dir_fd(
    parent_fd: int,
    name: str,
    *,
    mode: int,
    owner_uid: int | None,
    owner_gid: int | None,
) -> int:
    """Open or create subdirectory ``name`` relative to ``parent_fd`` without following symlinks.

    Existing directories keep their existing owner and mode. Only a directory created by this
    call receives ``fchmod``/``fchown`` on its verified descriptor (C1).
    """
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise ApplySpoolError("spool_invalid", f"unsafe directory component: {name!r}")

    open_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    for _attempt in range(2):
        try:
            return os.open(name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ApplySpoolError(
                    "model_path_conflict",
                    f"refusing symlink or non-directory component {name!r}",
                ) from exc
            if exc.errno != errno.ENOENT:
                raise ApplySpoolError(
                    "spool_invalid", f"cannot open directory component {name!r}: {exc}"
                ) from exc

        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ApplySpoolError(
                "spool_invalid", f"cannot create directory component {name!r}: {exc}"
            ) from exc

        try:
            fd = os.open(name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ApplySpoolError(
                    "model_path_conflict",
                    f"refusing symlink or non-directory component {name!r}",
                ) from exc
            raise ApplySpoolError(
                "spool_invalid", f"cannot reopen created directory {name!r}: {exc}"
            ) from exc
        try:
            os.fchmod(fd, mode)
            if owner_uid is not None and owner_gid is not None and os.geteuid() == 0:
                os.fchown(fd, owner_uid, owner_gid)
            with contextlib.suppress(OSError):
                os.fsync(parent_fd)
        except BaseException:
            os.close(fd)
            raise
        return fd

    raise ApplySpoolError(
        "model_path_conflict", f"concurrent modification while opening directory {name!r}"
    )


def _hash_fd_sha256(fd: int) -> tuple[str, int]:
    """Stream-hash an already-opened regular file descriptor without path lookups."""
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
    return digest.hexdigest(), total


def stage_verified_file_from_spool(
    spool_path: Path,
    dst_path: Path,
    *,
    expected_size: int | None,
    expected_sha256: str,
    mode: int,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
    mismatch_reason: str = "bundle_hash_mismatch",
    dst_dir_fd: int | None = None,
) -> None:
    """Copy ``spool_path`` into ``dst_path`` safely (no symlinks/hard links) and verify SHA-256.

    When ``dst_dir_fd`` is provided, temporary creation, atomic ``os.replace``, cleanup, and
    directory ``fsync`` all operate strictly relative to ``dst_dir_fd`` (C1).
    """
    try:
        in_fd = os.open(spool_path, _UNTRUSTED_READ_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise ApplySpoolError("spool_missing", f"spooled file missing: {spool_path}") from exc
        raise ApplySpoolError(
            "spool_invalid", f"cannot safely open spooled file {spool_path}: {exc}"
        ) from exc

    dst_name = dst_path.name
    tmp_name = f".{dst_name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = dst_path.with_name(tmp_name)
    if dst_dir_fd is None:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
    replaced = False
    try:
        st = os.fstat(in_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ApplySpoolError("spool_invalid", f"spooled file is not regular: {spool_path}")
        if st.st_nlink != 1:
            raise ApplySpoolError(
                "spool_invalid",
                f"refusing hard-linked spooled file (nlink={st.st_nlink}): {spool_path}",
            )
        if expected_size is not None and st.st_size != expected_size:
            raise ApplySpoolError(
                "bundle_size_mismatch",
                f"spooled file size {st.st_size} != signed {expected_size}",
            )

        out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        if dst_dir_fd is not None:
            out_fd = os.open(tmp_name, out_flags, mode, dir_fd=dst_dir_fd)
        else:
            out_fd = os.open(tmp_path, out_flags, mode)
        digest = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(in_fd, "rb") as in_fh, os.fdopen(out_fd, "wb") as out_fh:
                in_fd = -1
                out_fd = -1
                while True:
                    chunk = in_fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if expected_size is not None and total > expected_size:
                        raise ApplySpoolError(
                            "bundle_size_mismatch",
                            f"spooled file grew past signed size {expected_size}",
                        )
                    digest.update(chunk)
                    out_fh.write(chunk)
                out_fh.flush()
                os.fsync(out_fh.fileno())
                os.fchmod(out_fh.fileno(), mode)
                if owner_uid is not None and owner_gid is not None and os.geteuid() == 0:
                    os.fchown(out_fh.fileno(), owner_uid, owner_gid)
        finally:
            if out_fd >= 0:
                os.close(out_fd)

        if expected_size is not None and total != expected_size:
            raise ApplySpoolError(
                "bundle_size_mismatch",
                f"copied {total} bytes != signed {expected_size}",
            )
        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha256:
            raise ApplySpoolError(
                mismatch_reason,
                f"SHA-256 mismatch staging {spool_path.name}: got {actual_sha}, "
                f"expected {expected_sha256}",
            )
        if dst_dir_fd is not None:
            os.replace(tmp_name, dst_name, src_dir_fd=dst_dir_fd, dst_dir_fd=dst_dir_fd)
            replaced = True
            os.fsync(dst_dir_fd)
        else:
            os.replace(tmp_path, dst_path)
            replaced = True
            dir_fd = os.open(dst_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        if in_fd >= 0:
            os.close(in_fd)
        if not replaced:
            with contextlib.suppress(OSError):
                if dst_dir_fd is not None:
                    os.unlink(tmp_name, dir_fd=dst_dir_fd)
                else:
                    tmp_path.unlink(missing_ok=True)


def install_spooled_models(
    models: tuple[ModelSpec, ...],
    *,
    spool_dir: Path,
    models_dir: Path,
    owner_uid: int | None,
    owner_gid: int | None,
) -> int:
    """Verify and place missing bundle models into ``models_dir`` (R5, C1).

    Walks from ``models_dir.parent`` (``/data/silvasonic``) using ``O_DIRECTORY | O_NOFOLLOW``
    descriptors, creates missing directories with ``mkdirat``, and applies ``fchmod``/``fchown``
    only to directories created during this run. Refuses any symlink along the way with
    ``model_path_conflict``, never overwrites an existing file with another hash, and never
    removes models.
    """
    if not models:
        return 0

    try:
        base_fd = os.open(
            models_dir.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ApplySpoolError(
                "model_path_conflict",
                f"refusing symlink or non-directory base path: {models_dir.parent}",
            ) from exc
        raise ApplySpoolError(
            "spool_invalid", f"cannot open base models parent {models_dir.parent}: {exc}"
        ) from exc

    models_fd = -1
    try:
        models_fd = _open_or_create_dir_fd(
            base_fd,
            models_dir.name,
            mode=0o755,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
    finally:
        os.close(base_fd)

    installed = 0
    try:
        for model in models:
            rel_path = Path(model.path)
            if rel_path.is_absolute():
                raise ApplySpoolError(
                    "spool_invalid", f"absolute model path refused: {model.path!r}"
                )
            rel_parts = rel_path.parts
            if not rel_parts or any(p in ("", ".", "..") or "/" in p for p in rel_parts):
                raise ApplySpoolError(
                    "spool_invalid", f"model path escapes models_dir: {model.path!r}"
                )

            cur_fd = models_fd
            owned_fds: list[int] = []
            try:
                for part in rel_parts[:-1]:
                    nxt_fd = _open_or_create_dir_fd(
                        cur_fd,
                        part,
                        mode=0o755,
                        owner_uid=owner_uid,
                        owner_gid=owner_gid,
                    )
                    owned_fds.append(nxt_fd)
                    cur_fd = nxt_fd

                filename = rel_parts[-1]
                # Check existing destination relative to cur_fd without following symlinks.
                existing_fd = -1
                try:
                    existing_fd = os.open(filename, _UNTRUSTED_READ_FLAGS, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        existing_fd = -1
                    elif exc.errno == errno.ELOOP:
                        raise ApplySpoolError(
                            "model_path_conflict",
                            f"existing model target is a symlink: {model.path!r}",
                        ) from exc
                    else:
                        raise ApplySpoolError(
                            "model_path_conflict",
                            f"cannot safely inspect existing model {model.path!r}: {exc}",
                        ) from exc

                if existing_fd >= 0:
                    try:
                        st = os.fstat(existing_fd)
                        if not stat.S_ISREG(st.st_mode):
                            raise ApplySpoolError(
                                "model_path_conflict",
                                f"existing model target is not a regular file: {model.path!r}",
                            )
                        existing_sha, existing_size = _hash_fd_sha256(existing_fd)
                    finally:
                        os.close(existing_fd)
                    if existing_sha != model.sha256:
                        raise ApplySpoolError(
                            "model_path_conflict",
                            f"refusing to overwrite existing model {model.path!r} with different "
                            f"SHA-256 (existing={existing_sha}, wanted={model.sha256})",
                        )
                    if model.size_bytes is not None and existing_size != model.size_bytes:
                        raise ApplySpoolError(
                            "model_path_conflict",
                            f"existing model {model.path!r} size {existing_size} != expected "
                            f"{model.size_bytes}",
                        )
                    continue

                spool_model = spool_dir / "models" / model.sha256
                stage_verified_file_from_spool(
                    spool_model,
                    models_dir / model.path,
                    expected_size=model.size_bytes,
                    expected_sha256=model.sha256,
                    mode=0o644,
                    owner_uid=owner_uid,
                    owner_gid=owner_gid,
                    mismatch_reason="model_hash_mismatch",
                    dst_dir_fd=cur_fd,
                )
                installed += 1
            finally:
                for fd in reversed(owned_fds):
                    os.close(fd)
    finally:
        if models_fd >= 0:
            os.close(models_fd)

    return installed


def _read_fetch_diagnostics(spool_dir: Path) -> dict[str, Any]:
    """Read non-authoritative fetch status safely (``O_NOFOLLOW``, bounded 64 KiB, L9)."""
    p = spool_dir / "fetch-state.json"
    try:
        raw = _read_spool_regular_bytes(p, max_bytes=65536)
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (ApplySpoolError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _finalize_and_write_status(
    env: ApplyEnvironment,
    cfg: UpdateConfig,
    state: ClientState,
    *,
    running_release: str | None,
    offered_release: str | None,
    phase: StatusPhase,
    reason: str,
    percent: int | None,
    next_window: str | None,
    repair: bool = False,
) -> dict[str, Any]:
    state.offered_release = offered_release
    state.phase = phase
    state.reason = reason
    state.percent = percent
    state.repair = repair
    write_client_state_durable(env.client_state_path, state)
    write_fetch_hint(env.spool_dir, state)
    status_doc = build_status_document(
        mode=cfg.mode,
        channel=cfg.channel,
        group=cfg.group,
        running_release=running_release,
        offered_release=offered_release,
        phase=phase,
        reason=reason,
        percent=percent,
        last_check=state.last_check,
        last_success=state.last_success,
        next_window=next_window,
        repair=repair,
    )
    write_status_file(env.status_path, status_doc)
    return status_doc


def run_apply(env: ApplyEnvironment, *, now_override: bool = False) -> dict[str, Any]:
    """Execute the privileged no-network Apply half (D1, D3, R2, R5, R6, R6a, R6b, R7, R9)."""
    try:
        with acquire_apply_lock(env.apply_lock_path):
            return _run_apply_locked(env, now_override=now_override)
    except ApplyLockBusyError as exc:
        existing = read_status_file(env.status_path)
        return {
            "mode": existing.get("mode") if existing else None,
            "channel": existing.get("channel") if existing else None,
            "group": existing.get("group") if existing else None,
            "running_release": existing.get("running_release") if existing else None,
            "offered_release": existing.get("offered_release") if existing else None,
            "phase": existing.get("phase", "idle") if existing else "idle",
            "reason": "apply_lock_busy",
            "detail": str(exc),
        }


def _run_apply_locked(env: ApplyEnvironment, *, now_override: bool = False) -> dict[str, Any]:
    """Body of :func:`run_apply` executed while holding ``env.apply_lock_path``."""
    now = env.now_utc().astimezone(dt.UTC)
    now_iso = utc_now_iso(now)
    clock_synced = env.is_clock_synced()

    cfg = load_update_config(
        update_env_path=env.update_env_path,
        station_id_path=env.station_id_path,
        platform=env.platform,
    )
    state = read_client_state(env.client_state_path)
    # L1: remove any stale staged bundle or temp file left by a prior crash/OOM.
    _cleanup_staging_dir(env.staging_dir)

    # Read non-authoritative fetch diagnostic timestamps safely (L9: validate RFC 3339).
    fetch_diag = _read_fetch_diagnostics(env.spool_dir)
    raw_lc = fetch_diag.get("last_check")
    if isinstance(raw_lc, str) and parse_rfc3339_utc(raw_lc) is not None:
        state.last_check = raw_lc
    elif state.last_check is None:
        state.last_check = now_iso
    raw_ls = fetch_diag.get("last_success")
    if isinstance(raw_ls, str) and parse_rfc3339_utc(raw_ls) is not None:
        state.last_success = raw_ls

    # Always inspect switcher status & update-log.jsonl first (R7, R6b).
    slot_status = env.switcher.status()
    booted_slot = slot_status.get("booted_slot")
    raw_slots = slot_status.get("slots")
    slots_map: dict[str, Any] = raw_slots if isinstance(raw_slots, dict) else {}
    running_rec = slots_map.get(booted_slot) if isinstance(booted_slot, str) else None
    running_release: str | None = (
        running_rec.get("release")
        if isinstance(running_rec, dict) and isinstance(running_rec.get("release"), str)
        else None
    )
    if running_release is None:
        meta_rel, _ = env.switcher._running_metadata()
        running_release = meta_rel

    sync_audit_log_failures(state, env.switcher)
    rec_ok, _rec_reason, repair_eligible = update_recording_timers(
        state, env.switcher, now_utc=now, clock_synced=clock_synced
    )

    win_eval = evaluate_window(
        cfg.window_raw,
        cfg.timezone_raw,
        now,
        min_remaining_minutes=MIN_WINDOW_REMAINING_MINUTES,
    )
    next_win_iso = format_utc(win_eval.next_window_utc)

    if cfg.mode == "manual":
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=None,
            phase="disabled",
            reason="mode_manual",
            percent=None,
            next_window=next_win_iso,
        )

    # R6 slot guards: first-boot mark, pending trial, or unconfirmed running slot.
    if provisioned_mark_exists(env.data_dir / "update" / "provisioned.json"):
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="idle",
            reason="first_boot_pending",
            percent=None,
            next_window=next_win_iso,
        )

    is_trial = bool(slot_status.get("is_trial", False))
    ab_default = slot_status.get("autoboot_default_slot")
    confirmed_slot = slot_status.get("confirmed_slot")
    pending_trial = slot_status.get("pending_trial")
    if is_trial and ab_default != booted_slot:
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="trial",
            reason="slot_unconfirmed",
            percent=None,
            next_window=next_win_iso,
        )
    if pending_trial is not None:
        trial_repair = bool(isinstance(pending_trial, dict) and pending_trial.get("repair"))
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="trial",
            reason="repair_armed" if trial_repair else "trial_pending",
            percent=None,
            next_window=next_win_iso,
            repair=trial_repair,
        )
    running_status = running_rec.get("status") if isinstance(running_rec, dict) else None
    if confirmed_slot != booted_slot or ab_default != booted_slot or running_status != "confirmed":
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="idle",
            reason="slot_unconfirmed",
            percent=None,
            next_window=next_win_iso,
        )

    if not clock_synced:
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="idle",
            reason="clock_unsynchronized",
            percent=None,
            next_window=next_win_iso,
        )

    if not cfg.url_valid or cfg.url is None:
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=None,
            phase="idle",
            reason="url_invalid",
            percent=None,
            next_window=next_win_iso,
        )

    # Read and verify spooled channel envelope from scratch using Apply's own state (D1, R2).
    channel_file = env.spool_dir / "channel.json"
    try:
        raw_channel = _read_spool_regular_bytes(channel_file, max_bytes=MAX_CHANNEL_ENVELOPE_BYTES)
    except ApplySpoolError as exc:
        raw_diag_reason = fetch_diag.get("reason")
        diag_reason: str = (
            raw_diag_reason
            if isinstance(raw_diag_reason, str)
            and raw_diag_reason in ("network_unreachable", "fetch_failed", "backoff_waiting")
            else exc.reason
        )
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=state.offered_release,
            phase="idle",
            reason=diag_reason,
            percent=None,
            next_window=next_win_iso,
        )

    seq_k = sequence_key(cfg.url, cfg.platform, cfg.channel)
    highest_seq = state.sequences.get(seq_k)
    judge_res = judge_channel(
        raw_channel,
        keyring_path=env.keyring_path,
        expected_platform=cfg.platform,
        expected_channel=cfg.channel,
        running_release=running_release,
        station_id=cfg.station_id,
        station_group=cfg.group,
        highest_sequence=highest_seq,
        failed_releases=state.failed_releases.keys(),
        now_utc=now,
        clock_synced=True,
        work_dir=env.data_dir / "update",
    )

    offered_release = judge_res.payload.release if judge_res.payload is not None else None

    # R2: advance highest_sequence ONLY when signature AND the whole document were accepted!
    if judge_res.document_accepted and judge_res.payload is not None:
        if highest_seq is None or judge_res.payload.sequence > highest_seq:
            state.sequences[seq_k] = judge_res.payload.sequence
        state.last_success = now_iso

    if not judge_res.document_accepted or judge_res.action != "update" or judge_res.payload is None:
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=offered_release,
            phase=judge_res.phase,
            reason=judge_res.reason,
            percent=None,
            next_window=next_win_iso,
        )

    if cfg.mode == "notify":
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=offered_release,
            phase="idle",
            reason="notify_only",
            percent=None,
            next_window=next_win_iso,
        )

    payload = judge_res.payload
    assert isinstance(booted_slot, str) and booted_slot in ("a", "b")
    target_slot = other_slot("a" if booted_slot == "a" else "b")
    slot_state = read_state(env.data_dir / "update" / "state.json")
    target_rec = slot_state.slots[target_slot] if slot_state is not None else None
    already_installed = (
        target_rec is not None
        and target_rec.status == "written"
        and target_rec.release == payload.release
        and target_rec.bundle_sha256 == payload.bundle.sha256
    )

    # Determine whether this update requires --repair (R6a).
    use_repair = False
    if not rec_ok:
        if not repair_eligible:
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="installed_waiting_for_window" if already_installed else "idle",
                reason="recording_unmet_waiting",
                percent=None,
                next_window=next_win_iso,
            )
        # R6a: --repair is only used inside the window (or operator --now).
        if not now_override:
            if win_eval.invalid:
                return _finalize_and_write_status(
                    env,
                    cfg,
                    state,
                    running_release=running_release,
                    offered_release=offered_release,
                    phase="installed_waiting_for_window" if already_installed else "idle",
                    reason="window_invalid",
                    percent=None,
                    next_window=None,
                    repair=True,
                )
            if not win_eval.in_window:
                return _finalize_and_write_status(
                    env,
                    cfg,
                    state,
                    running_release=running_release,
                    offered_release=offered_release,
                    phase="installed_waiting_for_window" if already_installed else "idle",
                    reason="outside_window",
                    percent=None,
                    next_window=next_win_iso,
                    repair=True,
                )
        use_repair = True

    if not already_installed:
        # L8: avoid re-staging/re-installing the exact same (release, sha256) that already failed
        # deterministically (install_failed, model_path_conflict, bundle_invalid, mismatch).
        bundle_fail_key = f"{payload.release}|{payload.bundle.sha256}"
        prev_install_err = state.failed_install_bundles.get(bundle_fail_key)
        if prev_install_err is not None:
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="failed",
                reason=prev_install_err,
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )

        spool_bundle = env.spool_dir / "bundles" / f"{payload.bundle.sha256}.slot.tar"
        part_bundle = spool_bundle.with_name(spool_bundle.name + ".part")
        if not spool_bundle.exists() and not spool_bundle.is_symlink():
            if part_bundle.is_file() and not part_bundle.is_symlink():
                pct = (
                    int(part_bundle.stat().st_size * 100 // payload.bundle.size_bytes)
                    if payload.bundle.size_bytes > 0
                    else 0
                )
                return _finalize_and_write_status(
                    env,
                    cfg,
                    state,
                    running_release=running_release,
                    offered_release=offered_release,
                    phase="downloading",
                    reason="download_incomplete",
                    percent=min(99, pct),
                    next_window=next_win_iso,
                    repair=use_repair,
                )
            # Propagate fetch refusal (metered, insufficient space, oversized download).
            fetch_reason = fetch_diag.get("reason")
            reason_out = (
                fetch_reason
                if isinstance(fetch_reason, str)
                and fetch_reason
                in (
                    "metered_connection",
                    "insufficient_space",
                    "download_size_exceeded",
                    "bundle_hash_mismatch",
                    "model_download_failed",
                    "model_hash_mismatch",
                )
                else "spool_missing"
            )
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="idle",
                reason=reason_out,
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )

        # L1: verify data keeps the 3 GiB / 5 % free reserve BEFORE copying into staging.
        d_total, d_free = env.disk_usage(env.data_dir)
        reserve = max(
            MIN_FREE_BYTES_AFTER_DOWNLOAD, int(d_total * MIN_FREE_FRACTION_AFTER_DOWNLOAD)
        )
        if d_free - payload.bundle.size_bytes < reserve:
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="idle",
                reason="insufficient_space",
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )

        # Copy spooled bundle into root-owned 0700 staging dir while verifying O_NOFOLLOW,
        # st_nlink == 1, exact signed size, and SHA-256 (D1, R12 anti-swap).
        env.staging_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(env.staging_dir, 0o700)
        staged_bundle = env.staging_dir / f"{payload.bundle.sha256}.slot.tar"
        try:
            stage_verified_file_from_spool(
                spool_bundle,
                staged_bundle,
                expected_size=payload.bundle.size_bytes,
                expected_sha256=payload.bundle.sha256,
                mode=0o600,
                mismatch_reason="bundle_hash_mismatch",
            )
            manifest = verify_and_read_bundle(
                staged_bundle,
                keyring_path=env.keyring_path,
                now_utc=now,
                clock_synced=True,
                work_dir=env.staging_dir,
            )
            if (
                manifest.release != payload.release
                or manifest.platform != payload.platform
                or manifest.schema_head != payload.schema_head
            ):
                raise ApplySpoolError(
                    "bundle_channel_mismatch",
                    f"bundle manifest ({manifest.release}/{manifest.platform}/"
                    f"{manifest.schema_head}) does not match channel "
                    f"({payload.release}/{payload.platform}/{payload.schema_head})",
                )
            install_spooled_models(
                manifest.models,
                spool_dir=env.spool_dir,
                models_dir=env.models_dir,
                owner_uid=env.model_owner_uid,
                owner_gid=env.model_owner_gid,
            )
            env.switcher.install(staged_bundle, repair=use_repair)
        except ApplySpoolError as exc:
            if exc.reason in ("model_path_conflict", "bundle_channel_mismatch"):
                state.failed_install_bundles[bundle_fail_key] = exc.reason
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase=(
                    "failed"
                    if exc.reason in ("model_path_conflict", "bundle_channel_mismatch")
                    else "idle"
                ),
                reason=exc.reason,
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )
        except BundleVerificationError as exc:
            permanent = exc.code in PERMANENT_INSTALL_REFUSAL_CODES
            if permanent:
                state.failed_install_bundles[bundle_fail_key] = "bundle_invalid"
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="failed" if permanent else "idle",
                reason="bundle_invalid",
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )
        except SlotRefusalError as exc:
            if exc.code == "insufficient_space":
                reason_code = "insufficient_space"
                phase_out: StatusPhase = "idle"
            elif exc.code == "recorders_not_recording":
                reason_code = "recording_unmet_waiting"
                phase_out = "idle"
            elif exc.code in PERMANENT_INSTALL_REFUSAL_CODES:
                reason_code = "install_failed"
                phase_out = "failed"
                state.failed_install_bundles[bundle_fail_key] = reason_code
            else:
                reason_code = "install_failed"
                phase_out = "idle"
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase=phase_out,
                reason=reason_code,
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )
        finally:
            with contextlib.suppress(OSError):
                staged_bundle.unlink(missing_ok=True)

    # Bundle is installed in inactive slot; check update window before activating (R6, R9).
    if not now_override:
        if win_eval.invalid:
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="installed_waiting_for_window",
                reason="window_invalid",
                percent=None,
                next_window=None,
                repair=use_repair,
            )
        if not win_eval.in_window:
            return _finalize_and_write_status(
                env,
                cfg,
                state,
                running_release=running_release,
                offered_release=offered_release,
                phase="installed_waiting_for_window",
                reason="outside_window",
                percent=None,
                next_window=next_win_iso,
                repair=use_repair,
            )

    try:
        env.switcher.activate(repair=use_repair)
    except SlotRefusalError as exc:
        reason_code = (
            "recording_unmet_waiting"
            if exc.code == "recorders_not_recording"
            else "activate_failed"
        )
        return _finalize_and_write_status(
            env,
            cfg,
            state,
            running_release=running_release,
            offered_release=offered_release,
            phase="installed_waiting_for_window",
            reason=reason_code,
            percent=None,
            next_window=next_win_iso,
            repair=use_repair,
        )

    return _finalize_and_write_status(
        env,
        cfg,
        state,
        running_release=running_release,
        offered_release=offered_release,
        phase="trial",
        reason="repair_armed" if use_repair else "activated",
        percent=None,
        next_window=next_win_iso,
        repair=use_repair,
    )


def run_retry(env: ApplyEnvironment, *, release: str | None = None) -> dict[str, Any]:
    """Clear failed release record(s) so an operator can retry a failed release (R7, R9)."""
    with acquire_apply_lock(env.apply_lock_path):
        return _run_retry_locked(env, release=release)


def _run_retry_locked(env: ApplyEnvironment, *, release: str | None = None) -> dict[str, Any]:
    """Body of :func:`run_retry` executed while holding ``env.apply_lock_path``."""
    cfg = load_update_config(
        update_env_path=env.update_env_path,
        station_id_path=env.station_id_path,
        platform=env.platform,
    )
    state = read_client_state(env.client_state_path)
    # Ingest any pending log entries FIRST so they are marked processed and not re-added later.
    sync_audit_log_failures(state, env.switcher)

    if release is not None:
        cleared = [release] if state.failed_releases.pop(release, None) is not None else []
        for k in [k for k in state.failed_install_bundles if k.startswith(f"{release}|")]:
            del state.failed_install_bundles[k]
    else:
        cleared = sorted(state.failed_releases.keys())
        state.failed_releases.clear()
        state.failed_install_bundles.clear()

    if state.phase == "failed":
        state.phase = "idle"
        state.reason = "idle"
    write_client_state_durable(env.client_state_path, state)
    write_fetch_hint(env.spool_dir, state)

    now = env.now_utc().astimezone(dt.UTC)
    win_eval = evaluate_window(
        cfg.window_raw,
        cfg.timezone_raw,
        now,
        min_remaining_minutes=MIN_WINDOW_REMAINING_MINUTES,
    )
    slot_status = env.switcher.status()
    booted_slot = slot_status.get("booted_slot")
    raw_slots = slot_status.get("slots")
    slots_map: dict[str, Any] = raw_slots if isinstance(raw_slots, dict) else {}
    running_rec = slots_map.get(booted_slot) if isinstance(booted_slot, str) else None
    running_release = (
        running_rec.get("release")
        if isinstance(running_rec, dict) and isinstance(running_rec.get("release"), str)
        else None
    )
    status_doc = build_status_document(
        mode=cfg.mode,
        channel=cfg.channel,
        group=cfg.group,
        running_release=running_release,
        offered_release=state.offered_release,
        phase=state.phase,
        reason=state.reason,
        percent=state.percent,
        last_check=state.last_check,
        last_success=state.last_success,
        next_window=format_utc(win_eval.next_window_utc),
        repair=state.repair,
    )
    write_status_file(env.status_path, status_doc)
    return {"cleared": cleared, "status": status_doc}
