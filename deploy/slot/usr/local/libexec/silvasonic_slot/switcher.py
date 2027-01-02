"""A/B slot switcher orchestrating steps 1-10 of ADR-0044 §5.4 and §5.5.

Provides ``status``, ``install``, ``activate``, ``rollback``, ``log``,
``guard``, ``confirm``, and ``deadline`` with one unified kill hook across
every write of steps 2 to 10 (R3).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .autoboot import AutobootState, SlotId, other_slot
from .boot import (
    SLOT_BOOT_PARTLABEL,
    SLOT_ROOT_PARTLABEL,
    BootBackend,
    BootBackendError,
    CommandRunner,
)
from .bundle import (
    BundleVerificationError,
    compare_semver,
    hash_file_sha256,
    hash_partition_prefix,
    parse_rfc3339_utc,
    stream_decompress_member_to_device,
    verify_and_read_bundle,
    verify_bundle_images,
)
from .confirm import (
    DEFAULT_CONFIRM_TIMEOUT_S,
    DEFAULT_RECORDING_TIMEOUT_S,
    ConfirmationEnvironment,
    ConfirmationOutcome,
    DatabaseReadError,
    compute_recording_timeout_s,
    evaluate_missing_microphones_d2,
    is_unplugged_standby_status,
    load_recorder_check,
    run_confirmation,
)
from .guard import GuardInput, PendingTrialStatus, decide_guard
from .provisioned import (
    RETRYABLE_FIRST_BOOT_FAILURES,
    HardwareCheckError,
    ProvisionedMark,
    ProvisionedMarkError,
    ProvisionedState,
    format_first_boot_status_line,
    provisioned_mark_exists,
    read_hardware_check_file,
    read_provisioned_mark,
    remove_provisioned_mark_durable,
    sanitize_single_line,
    write_provisioned_mark_durable,
)
from .state import (
    KillHook,
    PendingFinalize,
    PendingInstallLog,
    PendingTrial,
    SlotRecord,
    SlotState,
    append_audit_log,
    read_audit_log,
    read_state,
    utc_now_iso,
    write_state_durable,
)
from .status_file import write_slot_status
from .units import validate_slot_root_units
from .usb_audio import station_ever_knew_microphone

#: Free-space factor matching ``silvasonic.core.database.migrate.SPACE_FACTOR`` (ADR-0039 §3).
MIGRATION_SPACE_FACTOR = 3

#: Analysis workers' cgroup IOWeight (1/20 of capture's IOWeight=1000, ADR-0056 §2.8, F6).
WORKER_IO_WEIGHT = 50

#: Bounded lock wait timeout (seconds) for guard and confirm (Review 5 G2).
DEFAULT_LOCK_WAIT_TIMEOUT_S = 30.0

#: Hard timeout (seconds) for the hardware bench child process (150 s + 90 s net + 30 s margin, R3).
DEFAULT_HARDWARE_BENCH_TIMEOUT_S = 270.0

#: Units stopped synchronously before removing hardware-check.json and running the bench.
_MIC_VERIFY_STOP_UNITS: tuple[str, ...] = (
    "silvasonic-hardware-mic-verify.timer",
    "silvasonic-hardware-mic-verify.service",
)

#: Per-unit timeout (seconds) when stopping the delayed microphone check before the bench.
_MIC_VERIFY_STOP_TIMEOUT_S = 30.0

HardwareBenchRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]

#: Complete ordered registry of every write kill-hook point across steps 2 to 10 (R3).
ALL_WRITE_KILL_POINTS: tuple[str, ...] = (
    "step2.before_state_writing",
    "step2.after_state_writing",
    "step3.after_boot_write",
    "step3.after_boot_verify",
    "step3.after_root_write",
    "step3.after_root_verify",
    "step4.after_machine_id_write",
    "step4.after_root_unmount",
    "step5.before_state_written",
    "step5.after_state_written",
    "step5.after_install_log_append_before_state",
    "step5.after_install_log_append",
    "step6.before_state_armed",
    "step6.after_state_armed",
    "step8.before_trial_started_state",
    "step8.after_trial_started_state",
    "step9.before_autoboot_commit",
    "step9.after_autoboot_commit",
    "step10.before_state_confirmed",
    "step10.after_state_confirmed",
    "step10.after_log_append_before_state",
    "step10.after_log_append",
    "step10.after_prune_set_aside",
)

#: Ordered registry of guard recovery and finalization write kill-hook points (Review 4 F9 / G3).
GUARD_WRITE_KILL_POINTS: tuple[str, ...] = (
    "guard.after_recovery_log_before_state",
    "guard.after_recovery_state",
    "guard.install_log.after_append_before_state",
    "guard.install_log.after_append",
    "guard.commit.before_state_confirmed",
    "guard.commit.after_state_confirmed",
    "guard.finalize.after_log_append_before_state",
    "guard.finalize.after_log_append",
    "guard.finalize.after_prune_set_aside",
)

#: Ordered registry of first-boot mark write/remove kill-hook points (ADR-0057 ND5).
FIRST_BOOT_WRITE_KILL_POINTS: tuple[str, ...] = (
    "first_boot.before_mark_slot_a_passed",
    "first_boot.after_mark_slot_a_passed",
    "first_boot.before_mark_trial_armed",
    "first_boot.after_mark_trial_armed",
    "first_boot.after_failed_log_before_mark",
    "first_boot.before_mark_failed",
    "first_boot.after_mark_failed",
    "step10.before_provisioned_remove",
    "step10.after_provisioned_remove",
    "guard.before_mark_trial_unconfirmed",
    "guard.after_mark_trial_unconfirmed",
    "guard.finalize.before_provisioned_remove",
    "guard.finalize.after_provisioned_remove",
)


class _SlotLockTimeoutError(RuntimeError):
    """Internal exception raised when bounded wait on ``slot.lock`` expires (G2)."""


class SlotRefusalError(RuntimeError):
    """Structured precondition or policy refusal raised BEFORE any write."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        """Store machine-readable refusal code and diagnostic metadata."""
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = details or {}


class SwitcherKilledError(RuntimeError):
    """Test-only exception raised by ``kill_hook`` to simulate a power cut at one write."""

    def __init__(self, point: str) -> None:
        """Record the exact write point where the simulated power cut occurred."""
        super().__init__(f"simulated power cut at {point}")
        self.point = point


@dataclass
class SwitcherConfig:
    """Paths, platform metadata, and host adapters for :class:`SlotSwitcher`."""

    platform: str = "rpi5-arm64"
    data_dir: Path = Path("/data")
    identity_dir: Path = Path("/etc/silvasonic")
    run_dir: Path = Path("/run/silvasonic-slot")
    keyring_path: Path = Path("/usr/share/silvasonic/slot-keyring.pem")
    partition_paths: dict[str, Path] | None = None
    slot_root_provider: Callable[[SlotId], Path] | None = None
    is_partition_mounted: Callable[[str], bool] | None = None
    free_space_bytes: Callable[[Path], int] | None = None
    is_clock_synced: Callable[[], bool] | None = None
    now_utc: Callable[[], dt.datetime] | None = None
    systemd_io_runner: CommandRunner | None = None
    slot_bin_path: Path = Path("/usr/local/sbin/silvasonic-slot")
    hardware_bin_path: Path = Path("/usr/local/sbin/silvasonic-hardware")
    hardware_bench_timeout_s: float = DEFAULT_HARDWARE_BENCH_TIMEOUT_S
    hardware_bench_runner: HardwareBenchRunner | None = None
    use_systemd_run_for_bench: bool = False
    running_slot_metadata: Callable[[], tuple[str | None, str | None]] | None = None
    running_slot_schema_head: Callable[[], int | None] | None = None
    notice_sink: Callable[[str], None] | None = None
    recording_timeout_s: float = DEFAULT_RECORDING_TIMEOUT_S
    confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S
    lock_wait_timeout_s: float = DEFAULT_LOCK_WAIT_TIMEOUT_S

    @property
    def lock_path(self) -> Path:
        """Path to ``/run/silvasonic-slot/slot.lock`` (G2)."""
        return self.run_dir / "slot.lock"

    @property
    def state_path(self) -> Path:
        """Path to ``data/update/state.json``."""
        return self.data_dir / "update" / "state.json"

    @property
    def provisioned_path(self) -> Path:
        """Path to ``data/update/provisioned.json`` (ADR-0057 §2.6)."""
        return self.data_dir / "update" / "provisioned.json"

    @property
    def hardware_check_path(self) -> Path:
        """Path to ``data/update/hardware-check.json`` (ADR-0057 §2.6, hw1)."""
        return self.data_dir / "update" / "hardware-check.json"

    @property
    def log_path(self) -> Path:
        """Path to ``data/update/update-log.jsonl``."""
        return self.data_dir / "update" / "update-log.jsonl"

    @property
    def machine_id_path(self) -> Path:
        """Path to ``data/host/machine-id``."""
        return self.data_dir / "host" / "machine-id"

    @property
    def models_dir(self) -> Path:
        """Path to ``data/silvasonic/models``."""
        return self.data_dir / "silvasonic" / "models"

    @property
    def db_path(self) -> Path:
        """Path to ``data/silvasonic/database/silvasonic.db``."""
        return self.data_dir / "silvasonic" / "database" / "silvasonic.db"

    @property
    def confirm_marker_path(self) -> Path:
        """Path to ``/run/silvasonic-slot/confirmed``."""
        return self.run_dir / "confirmed"

    @property
    def status_path(self) -> Path:
        """Path to ``/run/silvasonic-slot/status.json`` (ADR-0057 §2.6)."""
        return self.run_dir / "status.json"


def _default_partition_path(label: str) -> Path:
    return Path("/dev/disk/by-partlabel") / label


def _default_is_partition_mounted(label: str) -> bool:
    dev = _default_partition_path(label)
    try:
        resolved = os.path.realpath(dev)
        mounts = Path("/proc/mounts").read_text(encoding="utf-8")
    except OSError:
        return False
    for line in mounts.splitlines():
        parts = line.split()
        if parts and (parts[0] == str(dev) or os.path.realpath(parts[0]) == resolved):
            return True
    return False


def _default_free_space_bytes(path: Path) -> int:
    target = path if path.exists() else path.parent
    usage = shutil.disk_usage(target)
    return int(usage.free)


def _default_is_clock_synced() -> bool:
    try:
        proc = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    if proc.returncode == 0:
        return proc.stdout.strip().lower() == "yes"
    return False


def _default_running_slot_schema_head() -> int | None:
    """Resolve the running slot's expected SQLite schema head from its own release (F4).

    Prefers an explicit ``schema_head`` in ``manifest.json``, then the running
    release's own migration files (``silvasonic.core.database.schema.migrations()``),
    falling back to ``min_schema_version`` (which ``scripts/build_release.py`` sets
    to the exact migration count) only when the venv is unavailable.
    """
    current = Path("/opt/silvasonic/current")
    manifest_doc: dict[str, Any] | None = None
    manifest_path = current / "manifest.json"
    if manifest_path.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                manifest_doc = parsed
                val = parsed.get("schema_head")
                if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                    return val
    venv_py = current / "venv" / "bin" / "python"
    if venv_py.is_file():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = subprocess.run(
                [
                    str(venv_py),
                    "-I",
                    "-B",
                    "-c",
                    (
                        "from silvasonic.core.database.schema import migrations; "
                        "print(max((m.version for m in migrations()), default=0))"
                    ),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15.0,
            )
            if proc.returncode == 0:
                raw = proc.stdout.strip()
                if raw.isdigit() and int(raw) >= 1:
                    return int(raw)
    if manifest_doc is not None:
        val = manifest_doc.get("min_schema_version")
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            return val
    return None


def _default_running_slot_metadata() -> tuple[str | None, str | None]:
    """Read running slot's ``(release, built_at)`` from ``/opt/silvasonic/current`` (F7)."""
    current = Path("/opt/silvasonic/current")
    release: str | None = None
    built_at: str | None = None
    release_env = current / "release.env"
    if release_env.is_file():
        with contextlib.suppress(OSError):
            for raw in release_env.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line.startswith("SILVASONIC_RELEASE_VERSION="):
                    val = line.split("=", 1)[1].strip().strip("'\"")
                    if val:
                        release = val
    manifest_path = current / "manifest.json"
    if manifest_path.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                raw_built = doc.get("built_at")
                if isinstance(raw_built, str) and raw_built:
                    built_at = raw_built
                if release is None:
                    ver = doc.get("version")
                    commit = doc.get("commit")
                    if isinstance(ver, str) and isinstance(commit, str) and len(commit) >= 8:
                        release = f"{ver}+{commit[:8]}"
    return release, built_at


def _partition_size_bytes(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


def build_slot_write_systemd_run_cmd(
    *,
    slot_bin: Path,
    bundle_path: Path,
    member_name: str,
    target_path: Path,
    expected_size: int,
    expected_sha256: str,
) -> list[str]:
    """Build a transient ``systemd-run`` command executing Step 3 at workers' ``IOWeight=50``."""
    unit_name = f"silvasonic-slot-write-{os.getpid()}-{secrets.token_hex(3)}.service"
    return [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--service-type=oneshot",
        f"--unit={unit_name}",
        f"--description=Silvasonic A/B slot image write ({member_name})",
        "-p",
        f"IOWeight={WORKER_IO_WEIGHT}",
        "-p",
        "CPUQuota=50%",
        "-p",
        "OOMScoreAdjust=300",
        "--",
        str(slot_bin),
        "stream-image",
        "--bundle",
        os.path.abspath(bundle_path),
        "--member",
        member_name,
        "--target",
        os.path.abspath(target_path),
        "--size",
        str(expected_size),
        "--sha256",
        expected_sha256,
    ]


def build_hardware_bench_systemd_run_cmd(
    *,
    hardware_bin: Path,
    data_dir: Path,
    expected_from: Path,
    output_path: Path,
) -> list[str]:
    """Build a transient ``systemd-run`` command running the hardware bench at lowest weights."""
    unit_name = f"silvasonic-hardware-bench-{os.getpid()}-{secrets.token_hex(3)}.service"
    return [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--service-type=oneshot",
        f"--unit={unit_name}",
        "--description=Silvasonic hardware bench check",
        "-p",
        "MemoryHigh=384M",
        "-p",
        "MemoryMax=512M",
        "-p",
        "CPUWeight=1",
        "-p",
        "CPUQuota=400%",
        "-p",
        "IOWeight=1",
        "-p",
        "OOMScoreAdjust=500",
        "-p",
        "TimeoutStartSec=270",
        "--",
        str(hardware_bin),
        "--data-dir",
        os.path.abspath(data_dir),
        "bench",
        "--no-systemd-run",
        "--expected-from",
        os.path.abspath(expected_from),
        "--output",
        os.path.abspath(output_path),
    ]


def _run_hardware_bench_child(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    """Run ``silvasonic-hardware bench`` as a child process with a hard timeout (R3)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.communicate(timeout=2.0)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


class SlotSwitcher:
    """Stateful A/B slot switcher implementing ADR-0044 §5.4 and §5.5."""

    def __init__(
        self,
        *,
        boot_backend: BootBackend,
        config: SwitcherConfig,
        confirm_env: ConfirmationEnvironment,
        kill_hook: KillHook | None = None,
    ) -> None:
        """Bind boot backend, station config, confirmation probes, and optional kill hook."""
        self._boot = boot_backend
        self._cfg = config
        self._env = confirm_env
        self._kill_hook = kill_hook

    def _hit_kill_hook(self, point: str) -> None:
        if self._kill_hook is not None:
            self._kill_hook(point)

    def _now_utc(self) -> dt.datetime:
        if self._cfg.now_utc is not None:
            return self._cfg.now_utc().astimezone(dt.UTC)
        return dt.datetime.now(dt.UTC)

    def _is_clock_synced(self) -> bool:
        if self._cfg.is_clock_synced is not None:
            return self._cfg.is_clock_synced()
        return _default_is_clock_synced()

    def _part_path(self, label: str) -> Path:
        if self._cfg.partition_paths is not None and label in self._cfg.partition_paths:
            return self._cfg.partition_paths[label]
        return _default_partition_path(label)

    def _is_part_mounted(self, label: str) -> bool:
        if self._cfg.is_partition_mounted is not None:
            return self._cfg.is_partition_mounted(label)
        return _default_is_partition_mounted(label)

    def _free_space(self, path: Path) -> int:
        if self._cfg.free_space_bytes is not None:
            return self._cfg.free_space_bytes(path)
        return _default_free_space_bytes(path)

    @contextlib.contextmanager
    def _acquire_lock(self, *, wait_timeout_s: float | None) -> Generator[None]:
        """Acquire exclusive ``flock`` on ``slot.lock`` under ``run_dir`` before reading state.

        When ``wait_timeout_s`` is ``None`` (operator commands ``install``, ``activate``,
        ``rollback``), refuses immediately with ``slot_lock_busy``. When set (``guard``
        and ``confirm``), polls up to ``wait_timeout_s`` and raises
        :class:`_SlotLockTimeoutError` so a held operator lock cannot strand a trial.
        """
        lock_file = self._cfg.lock_path
        if not lock_file.parent.exists() and not lock_file.parent.is_symlink():
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(lock_file.parent, 0o755)
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        acquired = False
        try:
            if wait_timeout_s is None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        raise SlotRefusalError(
                            "slot_lock_busy",
                            f"another silvasonic-slot command holds exclusive lock {lock_file}",
                        ) from exc
                    raise
            else:
                deadline = time.monotonic() + max(0.0, wait_timeout_s)
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise _SlotLockTimeoutError(
                                f"timed out after {wait_timeout_s:g}s waiting for exclusive lock "
                                f"{lock_file}"
                            ) from exc
                        time.sleep(min(0.02, remaining))
            yield
        finally:
            if acquired:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @contextlib.contextmanager
    def _mount_slot_root(self, slot: SlotId, *, writable: bool) -> Generator[Path]:
        if self._cfg.slot_root_provider is not None:
            yield self._cfg.slot_root_provider(slot)
            return
        label = SLOT_ROOT_PARTLABEL[slot]
        dev = self._part_path(label)
        mnt = self._cfg.run_dir / f"mnt-{label}"
        mnt.mkdir(parents=True, exist_ok=True)
        opts = "rw" if writable else "ro"
        proc = subprocess.run(
            ["mount", "-t", "ext4", "-o", opts, str(dev), str(mnt)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise SlotRefusalError(
                "slot_mount_failed",
                f"failed to mount {label} ({opts}): {proc.stderr.strip()}",
            )
        try:
            yield mnt
        finally:
            subprocess.run(["umount", str(mnt)], capture_output=True, check=False)

    def _running_metadata(self) -> tuple[str | None, str | None]:
        if self._cfg.running_slot_metadata is not None:
            return self._cfg.running_slot_metadata()
        return _default_running_slot_metadata()

    def _running_schema_head(self) -> int | None:
        if self._cfg.running_slot_schema_head is not None:
            return self._cfg.running_slot_schema_head()
        return _default_running_slot_schema_head()

    def _emit_notice(self, message: str) -> None:
        if self._cfg.notice_sink is not None:
            self._cfg.notice_sink(message)
        else:
            print(f"notice: {message}", file=sys.stderr, flush=True)

    def _mark_confirmed_absent(self) -> bool:
        """Return True only when ``/data`` is mounted and ``provisioned.json`` is absent."""
        try:
            if not self._env.is_data_mounted():
                return False
            os.lstat(self._cfg.provisioned_path)
            return False
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _is_trial_committed_this_boot(self, slot: SlotId) -> bool:
        """Return True if ``confirm`` already committed ``slot`` during this boot."""
        marker = self._cfg.confirm_marker_path
        try:
            st = os.lstat(marker)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return False
            return marker.read_text(encoding="utf-8").strip() == slot
        except (OSError, UnicodeDecodeError):
            return False

    def _compute_slot_accepted(self, booted: Any) -> bool:
        """True iff the mark is confirmed absent and this boot is not an uncommitted trial."""
        if not self._mark_confirmed_absent():
            return False
        return not (booted.is_trial and not self._is_trial_committed_this_boot(booted.slot))

    def _write_slot_status_safe(self, booted: Any) -> None:
        """Compute ``accepted`` and write ``status.json`` best-effort; never fail the caller."""
        try:
            accepted = self._compute_slot_accepted(booted)
            write_slot_status(self._cfg.status_path, slot=booted.slot, accepted=accepted)
        except Exception as exc:
            with contextlib.suppress(OSError):
                self._emit_notice(
                    f"failed to write slot status file {self._cfg.status_path}: {exc}"
                )

    def _read_db_version_strict(self) -> int | None:
        """Read database schema version fail-closed (F8): corrupt/foreign DB refuses."""
        try:
            return self._env.read_db_schema_version()
        except (DatabaseReadError, sqlite3.Error, OSError) as exc:
            raise SlotRefusalError("database_unreadable", str(exc)) from exc

    def _clock_floor_utc(
        self,
        state: SlotState,
        running_slot: SlotId,
        *,
        extra_built_at: str | None = None,
    ) -> dt.datetime | None:
        candidates: list[dt.datetime] = []
        running = state.slots[running_slot]
        for raw_ts in (running.built_at, extra_built_at, state.last_updated_at):
            if raw_ts:
                ts = parse_rfc3339_utc(raw_ts)
                if ts is not None:
                    candidates.append(ts)
        return max(candidates) if candidates else None

    def _require_confirmed_running_slot(self) -> tuple[SlotId, SlotState]:
        booted = self._boot.booted_slot()
        ab_default = self._boot.default_slot()
        # The device tree calls this boot a trial until the next one, also after the commit;
        # whether it was committed says autoboot.txt (ADR-0044 §5.4: a valid file is the truth).
        if booted.is_trial and ab_default != booted.slot:
            raise SlotRefusalError(
                "in_unconfirmed_trial",
                f"refusing operation while running in unconfirmed trial slot {booted.slot!r}",
            )
        if not self._env.is_data_mounted():
            raise SlotRefusalError("data_not_mounted", "/data is not mounted")
        state = read_state(self._cfg.state_path)
        if state is None:
            raise SlotRefusalError(
                "state_missing", f"slot state missing or corrupt at {self._cfg.state_path}"
            )
        if state.confirmed_slot != booted.slot:
            raise SlotRefusalError(
                "not_confirmed_slot",
                f"booted slot {booted.slot!r} does not match confirmed slot "
                f"{state.confirmed_slot!r}",
            )
        if ab_default != booted.slot:
            raise SlotRefusalError(
                "autoboot_mismatch",
                f"autoboot.txt [all] is {ab_default!r}, expected running slot {booted.slot!r}",
            )
        return booted.slot, state

    def _never_knew_mic_and_none_present(self) -> tuple[bool, str]:
        """Return True iff the station never knew a mic and D2 sees 0 audio devices (mic1 R7)."""
        knew, knew_reason = station_ever_knew_microphone(
            self._cfg.data_dir,
            list_recorder_instances=self._env.list_recorder_instances,
        )
        if knew:
            return False, knew_reason
        if self._env.probe_usb_audio is None:
            return False, "USB sysfs probe unavailable"
        usb_probe = self._env.probe_usb_audio()
        if not usb_probe.readable or usb_probe.audio_device_count is None:
            return False, f"USB sysfs unreadable: {usb_probe.reason}"
        if usb_probe.audio_device_count != 0:
            return False, f"{usb_probe.audio_device_count} USB audio device(s) present"
        if self._env.count_alsa_capture_cards is None:
            return False, "ALSA capture probe unavailable"
        alsa_count, alsa_reason = self._env.count_alsa_capture_cards()
        if alsa_count is None:
            return False, f"ALSA capture devices unreadable: {alsa_reason}"
        if alsa_count != 0:
            return False, f"{alsa_count} ALSA capture card(s) present"
        return True, "station never knew a microphone and no audio device is present"

    def _check_recorders_for_step1(self, expected_release: str) -> dict[str, dict[str, Any]]:
        """Verify Recorders are healthy and recording using ``recorder_check.py``."""
        rc = load_recorder_check()
        instances = self._env.list_recorder_instances()
        if not instances:
            ok_empty, _reason = self._never_knew_mic_and_none_present()
            if ok_empty:
                return {}
            raise SlotRefusalError(
                "recorders_not_recording",
                "no Recorder instance found; refusing update without active recording",
            )
        snapshot: dict[str, dict[str, Any]] = {}
        recording_count = 0
        for inst in instances:
            unit = f"silvasonic-recorder@{inst}.service"
            if not self._env.is_unit_active(unit):
                raise SlotRefusalError(
                    "recorders_not_recording", f"Recorder unit {unit} is not active"
                )
            pid = self._env.unit_main_pid(unit)
            exe = self._env.read_proc_exe(pid)
            if not self._env.exe_in_release(exe, expected_release):
                raise SlotRefusalError(
                    "recorders_not_recording",
                    f"Recorder {inst} executable {exe!r} is outside running release "
                    f"{expected_release!r}",
                )
            doc, _st, err = self._env.read_and_validate_status(
                self._env.recorder_status_path(inst), inst
            )
            if doc is None:
                raise SlotRefusalError(
                    "recorders_not_recording", f"Recorder {inst} status invalid: {err}"
                )
            pre = rc.capture_pre_switch_state(doc)
            if pre.state == "recording":
                ok, reason, _obs = rc.evaluate_recorder_status(
                    doc, expected_release=expected_release, switch_wall_s=None, before=None
                )
                if not ok:
                    raise SlotRefusalError(
                        "recorders_not_recording", f"Recorder {inst} unhealthy: {reason}"
                    )
                recording_count += 1
                snapshot[inst] = {"state": "recording", "reason": None}
            elif pre.state == "standby" and pre.reason:
                snapshot[inst] = {"state": "standby", "reason": pre.reason}
            else:
                raise SlotRefusalError(
                    "recorders_not_recording",
                    f"Recorder {inst} is not recording "
                    f"(state={pre.state!r}, reason={pre.reason!r})",
                )
        if recording_count < 1:
            raise SlotRefusalError(
                "recorders_not_recording",
                "zero Recorders are currently recording; refusing update",
            )
        return snapshot

    def check_recording_health(self) -> tuple[bool, str]:
        """Run the switcher's own recording check without mutating state (up2 R6a).

        Returns ``(True, "ok")`` when every switched-on Recorder is healthy and at
        least one is recording on the running release; otherwise ``(False, reason)``.
        """
        meta_release, _ = self._running_metadata()
        state = read_state(self._cfg.state_path) if self._env.is_data_mounted() else None
        running_release: str | None = None
        if state is not None:
            try:
                booted = self._boot.booted_slot()
                running_release = state.slots[booted.slot].release or meta_release
            except BootBackendError:
                running_release = meta_release
        else:
            running_release = meta_release
        if not running_release:
            return False, "running_release_unknown"
        try:
            self._check_recorders_for_step1(running_release)
        except SlotRefusalError as exc:
            return False, str(exc)
        return True, "ok"

    def _capture_recorders_for_repair_trial(
        self, expected_release: str | None
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Snapshot healthy Recorders for a ``--repair`` trial without refusing 0 recording.

        Returns ``(snapshot, switched_on_before)`` where ``failed`` Recorder units
        count as switched on (matching ``confirm.py``).
        """
        rc = load_recorder_check()
        snapshot: dict[str, dict[str, Any]] = {}
        switched_on_before = False
        for inst in self._env.list_recorder_instances():
            unit = f"silvasonic-recorder@{inst}.service"
            is_active = self._env.is_unit_active(unit)
            is_failed = self._env.unit_status(unit)[0] == "failed"
            if not is_active and not is_failed:
                continue
            switched_on_before = True
            if not is_active:
                continue
            doc, _st, _err = self._env.read_and_validate_status(
                self._env.recorder_status_path(inst), inst
            )
            pre = rc.capture_pre_switch_state(doc)
            if pre.state == "recording" and doc is not None:
                if expected_release is not None:
                    pid = self._env.unit_main_pid(unit)
                    exe = self._env.read_proc_exe(pid)
                    if not self._env.exe_in_release(exe, expected_release):
                        continue
                    ok, _reason, _obs = rc.evaluate_recorder_status(
                        doc, expected_release=expected_release, switch_wall_s=None, before=None
                    )
                    if not ok:
                        continue
                snapshot[inst] = {"state": "recording", "reason": None}
            elif pre.state == "standby" and pre.reason:
                snapshot[inst] = {"state": "standby", "reason": pre.reason}
        return snapshot, switched_on_before

    def _capture_recorders_for_trial(
        self, expected_release: str | None
    ) -> dict[str, dict[str, Any]]:
        """Snapshot recording / standby-with-reason Recorders at activation time (Review 4 F8).

        Stopped Recorders are omitted so the trial does not demand them. If at least
        one microphone unit is switched on (active) and zero Recorders are recording,
        refuses with ``recorders_not_recording`` just as ``install`` does.
        When no unit is loaded, refuses unless the station never knew a microphone and
        D2 sees zero audio devices (R7). Rollback with zero loaded units is handled in
        ``_arm_trial`` so returning to a known-good slot is never blocked (D3).
        """
        rc = load_recorder_check()
        instances = self._env.list_recorder_instances()
        if not instances:
            ok_empty, reason = self._never_knew_mic_and_none_present()
            if not ok_empty:
                raise SlotRefusalError(
                    "recorders_not_recording",
                    f"no Recorder instance found ({reason}); refusing activation",
                )
            return {}
        snapshot: dict[str, dict[str, Any]] = {}
        switched_on_count = 0
        recording_count = 0
        for inst in instances:
            unit = f"silvasonic-recorder@{inst}.service"
            if not self._env.is_unit_active(unit):
                continue
            switched_on_count += 1
            doc, _st, _err = self._env.read_and_validate_status(
                self._env.recorder_status_path(inst), inst
            )
            pre = rc.capture_pre_switch_state(doc)
            if pre.state == "recording" and doc is not None:
                if expected_release is not None:
                    pid = self._env.unit_main_pid(unit)
                    exe = self._env.read_proc_exe(pid)
                    if not self._env.exe_in_release(exe, expected_release):
                        continue
                    ok, _reason, _obs = rc.evaluate_recorder_status(
                        doc, expected_release=expected_release, switch_wall_s=None, before=None
                    )
                    if not ok:
                        continue
                recording_count += 1
                snapshot[inst] = {"state": "recording", "reason": None}
            elif pre.state == "standby" and pre.reason:
                snapshot[inst] = {"state": "standby", "reason": pre.reason}
        if switched_on_count > 0 and recording_count < 1:
            raise SlotRefusalError(
                "recorders_not_recording",
                "zero Recorders are currently recording while a microphone is switched on; "
                "refusing activation",
            )
        return snapshot

    def _capture_recorders_for_first_boot_arming(
        self,
        expected_release: str | None,
        *,
        expected_count: int,
    ) -> tuple[dict[str, dict[str, Any]], int]:
        """Judge expected microphones afresh before arming slot B (mic1 R2).

        Returns ``(snapshot, missing_count)``. Every expected microphone that is
        not missing under D2 must be recording. If a microphone was plugged in
        between Check 1 and arming, waits up to Check 1's time limit until its
        Recorder records and includes it in the snapshot; if it does not record
        by then, refuses with ``recorders_not_recording``.
        """
        rc = load_recorder_check()
        now_monotonic = self._env.monotonic if self._env.monotonic is not None else time.monotonic
        start_m = now_monotonic()
        while True:
            instances = sorted(self._env.list_recorder_instances())
            eff_timeout = compute_recording_timeout_s(
                self._cfg.recording_timeout_s,
                [self._env.recorder_config_path(inst) for inst in instances],
            )
            snapshot: dict[str, dict[str, Any]] = {}
            recording_instances: list[str] = []
            defects: dict[str, str] = {}
            for inst in instances:
                unit = f"silvasonic-recorder@{inst}.service"
                if not self._env.is_unit_active(unit):
                    st_name, st_result = self._env.unit_status(unit)
                    if not (st_name == "inactive" and st_result in ("success", "")):
                        defects[inst] = f"unit_{st_name}"
                    continue
                if expected_release is not None:
                    pid = self._env.unit_main_pid(unit)
                    exe = self._env.read_proc_exe(pid)
                    if not self._env.exe_in_release(exe, expected_release):
                        defects[inst] = f"exe_outside_release (pid={pid}, exe={exe!r})"
                        continue
                doc, _st, err = self._env.read_and_validate_status(
                    self._env.recorder_status_path(inst), inst
                )
                if doc is None:
                    defects[inst] = err or "status_invalid"
                    continue
                pre = rc.capture_pre_switch_state(doc)
                if pre.state == "recording":
                    if expected_release is not None:
                        ok, rec_reason, _obs = rc.evaluate_recorder_status(
                            doc,
                            expected_release=expected_release,
                            switch_wall_s=None,
                            before=None,
                        )
                        if not ok:
                            defects[inst] = rec_reason
                            continue
                    recording_instances.append(inst)
                    snapshot[inst] = {"state": "recording", "reason": None}
                elif is_unplugged_standby_status(rc, doc, expected_release=expected_release):
                    # Active Recorder in standby(device_missing|no_config) stays out of defects
                    # and out of the trial snapshot; D2 USB/ALSA counts still fail any present
                    # non-recording device.
                    continue
                else:
                    defects[inst] = f"state={pre.state!r}"

            if len(recording_instances) >= expected_count:
                return snapshot, 0

            is_missing, missing_cnt, d2_detail = evaluate_missing_microphones_d2(
                env=self._env,
                expected_count=expected_count,
                recording_instances=recording_instances,
                defects=defects,
            )
            if is_missing:
                return snapshot, missing_cnt

            if now_monotonic() >= start_m + eff_timeout:
                raise SlotRefusalError(
                    "recorders_not_recording",
                    f"only {len(recording_instances)} of {expected_count} expected "
                    f"Recorders are recording ({d2_detail}); refusing activation",
                )
            self._env.poll_sleep()

    def _check_models_on_data(self, models: tuple[Any, ...]) -> None:
        models_root = self._cfg.models_dir.resolve()
        for model in models:
            target = (models_root / model.path).resolve()
            if not target.is_relative_to(models_root):
                raise SlotRefusalError(
                    "model_missing", f"model path escapes models directory: {model.path!r}"
                )
            raw_target = self._cfg.models_dir / model.path
            try:
                st = os.lstat(raw_target)
            except OSError as exc:
                raise SlotRefusalError(
                    "model_missing", f"required model {model.id!r} missing at {raw_target}: {exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise SlotRefusalError(
                    "model_missing", f"required model {model.id!r} is not a regular file"
                )
            if model.size_bytes is not None and st.st_size != model.size_bytes:
                raise SlotRefusalError(
                    "model_hash_mismatch",
                    f"model {model.id!r} size {st.st_size} != expected {model.size_bytes}",
                )
            actual = hash_file_sha256(raw_target)
            if actual != model.sha256:
                raise SlotRefusalError(
                    "model_hash_mismatch",
                    f"model {model.id!r} SHA-256 mismatch: got {actual}, expected {model.sha256}",
                )

    def _check_migration_backup_space(self) -> None:
        db = self._cfg.db_path
        if not db.is_file():
            return
        db_size = db.stat().st_size
        wal = db.with_name(db.name + "-wal")
        wal_size = wal.stat().st_size if wal.is_file() else 0
        needed = MIGRATION_SPACE_FACTOR * (db_size + wal_size)
        avail = self._free_space(db.parent)
        if avail < needed:
            raise SlotRefusalError(
                "insufficient_space",
                f"not enough free space for migration backup: need {needed} bytes, "
                f"available {avail} bytes",
            )

    def _require_no_provisioned_mark(self, *, op: str) -> None:
        if self._env.is_data_mounted() and provisioned_mark_exists(self._cfg.provisioned_path):
            raise SlotRefusalError(
                "provisioning_incomplete",
                f"refusing {op} while {self._cfg.provisioned_path} exists: "
                "complete first-boot acceptance first",
            )

    def _stop_mic_verify_before_bench(self) -> None:
        """Stop the delayed microphone timer and service so they cannot race the bench."""
        stop_unit = self._env.stop_unit
        if stop_unit is None:
            return

        def _stop_one(unit_name: str) -> bool:
            try:
                ok, detail = stop_unit(unit_name, _MIC_VERIFY_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                ok, detail = False, f"timed out after {_MIC_VERIFY_STOP_TIMEOUT_S:g} s"
            except OSError as exc:
                ok, detail = False, str(exc)
            if not ok:
                clean = sanitize_single_line(detail) or "stop failed"
                self._emit_notice(f"could not stop {unit_name} before hardware bench: {clean}")
            return ok

        timer_unit, service_unit = _MIC_VERIFY_STOP_UNITS
        timer_ok = _stop_one(timer_unit)
        _stop_one(service_unit)
        if timer_ok:
            # Stop the timer once more in case the stopping service restarted it on unplug reset.
            _stop_one(timer_unit)

    def _run_hardware_bench(self) -> ConfirmationOutcome:
        """Execute the active hardware bench check as a bounded child process (R3, D3)."""
        self._stop_mic_verify_before_bench()
        out_path = self._cfg.hardware_check_path
        # Remove any stale prior result so a crash or timeout can never pass on old data.
        with contextlib.suppress(OSError):
            if not out_path.is_symlink():
                out_path.unlink(missing_ok=True)

        if self._cfg.use_systemd_run_for_bench:
            cmd = build_hardware_bench_systemd_run_cmd(
                hardware_bin=self._cfg.hardware_bin_path,
                data_dir=self._cfg.data_dir,
                expected_from=self._cfg.provisioned_path,
                output_path=out_path,
            )
        else:
            cmd = [
                str(self._cfg.hardware_bin_path),
                "--data-dir",
                str(self._cfg.data_dir),
                "bench",
                "--no-systemd-run",
                "--expected-from",
                str(self._cfg.provisioned_path),
                "--output",
                str(out_path),
            ]
        timeout_s = max(0.05, float(self._cfg.hardware_bench_timeout_s))
        runner = (
            self._cfg.hardware_bench_runner
            if self._cfg.hardware_bench_runner is not None
            else _run_hardware_bench_child
        )
        try:
            proc = runner(cmd, timeout_s)
        except subprocess.TimeoutExpired:
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench timed out after {timeout_s:g} s",
                failed_check="hardware_check",
            )
        except OSError as exc:
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench failed to execute: {exc}",
                failed_check="hardware_check",
            )

        try:
            doc = read_hardware_check_file(out_path)
        except HardwareCheckError as exc:
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench produced unreadable result: {exc}",
                failed_check="hardware_check",
            )

        if doc is None:
            detail = sanitize_single_line(proc.stderr or proc.stdout) or f"exit {proc.returncode}"
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench produced no result file ({detail})",
                failed_check="hardware_check",
            )

        raw_checks = doc.get("checks")
        if not isinstance(raw_checks, list) or len(raw_checks) == 0:
            return ConfirmationOutcome(
                ok=False,
                reason="hardware bench reported no check results",
                failed_check="hardware_check",
            )

        valid_check_statuses = ("ok", "warn", "fail", "skipped")
        for item in raw_checks:
            if not isinstance(item, dict) or item.get("status") not in valid_check_statuses:
                bad_status = item.get("status") if isinstance(item, dict) else type(item).__name__
                return ConfirmationOutcome(
                    ok=False,
                    reason=f"hardware bench reported unknown check status ({bad_status!r})",
                    failed_check="hardware_check",
                )

        failed_items = [item for item in raw_checks if item.get("status") == "fail"]
        if failed_items:
            first_name = sanitize_single_line(str(failed_items[0].get("name") or "")) or "check"
            parts: list[str] = []
            for item in failed_items:
                nm = sanitize_single_line(str(item.get("name") or "check")) or "check"
                sm = sanitize_single_line(str(item.get("summary") or "failed")) or "failed"
                rem = sanitize_single_line(
                    item.get("remedy") if isinstance(item.get("remedy"), str) else None
                )
                parts.append(f"{nm}: {sm}; {rem}" if rem else f"{nm}: {sm}")
            return ConfirmationOutcome(
                ok=False,
                reason=" | ".join(parts),
                failed_check=f"hardware_{first_name}",
            )

        overall = doc.get("overall")
        if overall not in ("ok", "warn"):
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench reported overall={overall!r} without a named failing check",
                failed_check="hardware_check",
            )

        if proc.returncode != 0:
            detail = sanitize_single_line(proc.stderr or proc.stdout) or f"exit {proc.returncode}"
            return ConfirmationOutcome(
                ok=False,
                reason=f"hardware bench exited abnormally (rc={proc.returncode}): {detail}",
                failed_check="hardware_check",
            )

        return ConfirmationOutcome(ok=True, reason="ok")

    def _run_first_boot_acceptance_on_slot(
        self, *, slot: SlotId, state: SlotState, mark: ProvisionedMark
    ) -> ConfirmationOutcome:
        slot_rec = state.slots[slot]
        meta_release, _meta_built_at = self._running_metadata()
        expected_release = slot_rec.release or meta_release or ""
        if not expected_release:
            return ConfirmationOutcome(
                ok=False,
                reason=f"cannot determine running release for slot {slot!r}",
                failed_check="running_release_unknown",
            )
        expected_schema = slot_rec.schema_head or self._running_schema_head()
        boot_wall_s = (
            max(0.0, self._now_utc().timestamp() - 5.0) if self._is_clock_synced() else 0.0
        )
        outcome = run_confirmation(
            env=self._env,
            expected_release=expected_release,
            expected_schema_head=expected_schema,
            boot_wall_s=boot_wall_s,
            pre_switch_recorders={},
            recorders_known=False,
            recording_timeout_s=self._cfg.recording_timeout_s,
            confirm_timeout_s=self._cfg.confirm_timeout_s,
            expected_recording_count=mark.microphones_expected,
        )
        if not outcome.ok:
            return outcome
        return self._run_hardware_bench()

    def _record_first_boot_failure(
        self,
        *,
        slot: SlotId,
        release: str | None,
        mark: ProvisionedMark | None,
        failed_check: str,
        reason: str,
        target_state: ProvisionedState = "failed",
    ) -> None:
        now_iso = utc_now_iso(self._now_utc())
        clean_check = sanitize_single_line(failed_check) or "first_boot_failed"
        clean_reason = sanitize_single_line(reason) or clean_check
        log_reason = (
            clean_reason
            if clean_reason.startswith(f"{clean_check}:")
            else f"{clean_check}: {clean_reason}"
        )
        with contextlib.suppress(OSError):
            append_audit_log(
                self._cfg.log_path,
                timestamp=now_iso,
                from_slot=slot,
                to_slot=slot,
                from_release=release,
                to_release=release,
                bundle_name=None,
                bundle_sha256=None,
                result="first_boot_failed",
                reason=log_reason,
            )
        self._hit_kill_hook("first_boot.after_failed_log_before_mark")
        if mark is not None:
            mark.state = target_state
            mark.failed_check = clean_check
            mark.failure_reason = clean_reason
            mark.failed_at = now_iso
            mark.updated_at = now_iso
            write_provisioned_mark_durable(
                self._cfg.provisioned_path,
                mark,
                kill_hook=self._kill_hook,
                before_point="first_boot.before_mark_failed",
                after_point="first_boot.after_mark_failed",
            )

    def _build_microphone_status(
        self,
        *,
        mark: ProvisionedMark | None,
        hw_doc: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Build the structured microphone status for ``silvasonic-slot status`` (mic1 R10)."""
        expected: int | None = None
        if mark is not None:
            expected = mark.microphones_expected
        elif isinstance(hw_doc, dict):
            hw_exp = hw_doc.get("expected")
            if isinstance(hw_exp, dict):
                raw_exp = hw_exp.get("microphones_expected")
                if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) and raw_exp >= 0:
                    expected = raw_exp
        if expected is None or expected == 0:
            return None

        mic_check: dict[str, Any] | None = None
        if isinstance(hw_doc, dict) and isinstance(hw_doc.get("checks"), list):
            for item in hw_doc["checks"]:
                if isinstance(item, dict) and item.get("name") == "microphone":
                    mic_check = item

        verified = False
        if mic_check is not None:
            st = mic_check.get("status")
            details = mic_check.get("details") if isinstance(mic_check.get("details"), dict) else {}
            if st == "ok" or (st == "warn" and details.get("code") != "microphone_missing"):
                verified = True

        present: int | None = None
        if self._env.probe_usb_audio is not None:
            usb_probe = self._env.probe_usb_audio()
            if usb_probe.readable and usb_probe.audio_device_count is not None:
                present = usb_probe.audio_device_count
        if present is None and mic_check is not None:
            details = mic_check.get("details") if isinstance(mic_check.get("details"), dict) else {}
            if mic_check.get("status") == "warn" and details.get("code") == "microphone_missing":
                raw_found = details.get("found_count")
                if (
                    isinstance(raw_found, int)
                    and not isinstance(raw_found, bool)
                    and raw_found >= 0
                ):
                    present = raw_found

        missing: int | None = max(0, expected - present) if present is not None else None
        state_str = (
            "missing"
            if (missing is not None and missing > 0)
            else ("ok" if verified else "unverified")
        )
        info: dict[str, Any] = {
            "state": state_str,
            "expected": expected,
            "present": present,
            "missing": missing,
            "verified": verified,
        }
        if state_str == "missing":
            info["remedy"] = "connect it, recording starts by itself"
        elif (
            state_str == "unverified"
            and present is not None
            and present >= expected
            and mic_check is not None
            and mic_check.get("status") == "warn"
            and isinstance(mic_check.get("details"), dict)
            and mic_check["details"].get("code") == "microphone_missing"
        ):
            info["remedy"] = "wait for first segment or check driver/profile"
        return info

    def status(self) -> dict[str, Any]:
        """Return structured status of both slots, autoboot.txt, and pending trial."""
        booted = self._boot.booted_slot()
        ab_state = self._boot.inspect_autoboot()
        ab_default = self._boot.default_slot()
        data_mounted = self._env.is_data_mounted()
        state = read_state(self._cfg.state_path) if data_mounted else None
        out: dict[str, Any] = {
            "booted_slot": booted.slot,
            "boot_partition": booted.partition,
            "is_trial": booted.is_trial,
            "autoboot_state": ab_state,
            "autoboot_default_slot": ab_default,
            "confirmed_slot": state.confirmed_slot if state is not None else None,
            "slots": state.to_dict()["slots"] if state is not None else None,
            "pending_trial": state.to_dict()["pending_trial"] if state is not None else None,
        }
        mark: ProvisionedMark | None = None
        if data_mounted and provisioned_mark_exists(self._cfg.provisioned_path):
            can_activate = (
                not booted.is_trial
                and state is not None
                and state.confirmed_slot == booted.slot
                and ab_default == booted.slot
                and state.slots[other_slot(booted.slot)].status == "written"
            )
            try:
                mark = read_provisioned_mark(self._cfg.provisioned_path)
            except ProvisionedMarkError as exc:
                out["first_boot"] = format_first_boot_status_line(
                    None, error=str(exc), can_activate=False, in_trial=booted.is_trial
                )
                out["provisioned"] = {"valid": False, "error": str(exc)}
            else:
                if mark is not None:
                    out["first_boot"] = format_first_boot_status_line(
                        mark, can_activate=can_activate, in_trial=booted.is_trial
                    )
                    out["provisioned"] = mark.to_dict()
        hw_doc: dict[str, Any] | None = None
        if data_mounted and provisioned_mark_exists(self._cfg.hardware_check_path):
            try:
                hw_doc = read_hardware_check_file(self._cfg.hardware_check_path)
            except HardwareCheckError as exc:
                out["hardware_check"] = {"valid": False, "error": str(exc)}
            else:
                if hw_doc is not None:
                    out["hardware_check"] = hw_doc
        mic_status = self._build_microphone_status(mark=mark, hw_doc=hw_doc)
        if mic_status is not None:
            out["microphone"] = mic_status
        return out

    def log(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Read entries from ``data/update/update-log.jsonl``."""
        return read_audit_log(self._cfg.log_path, limit=limit)

    def _write_slot_image(
        self,
        *,
        bundle_path: Path,
        member_name: str,
        target_path: Path,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        if self._cfg.systemd_io_runner is not None:
            cmd = build_slot_write_systemd_run_cmd(
                slot_bin=self._cfg.slot_bin_path,
                bundle_path=bundle_path,
                member_name=member_name,
                target_path=target_path,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
            )
            proc = self._cfg.systemd_io_runner(cmd)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise BundleVerificationError(
                    "image_write_failed",
                    f"transient IOWeight={WORKER_IO_WEIGHT} write failed for {member_name}: "
                    f"{detail}",
                )
            return
        stream_decompress_member_to_device(
            bundle_path,
            member_name,
            target_path,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
        )

    def _has_installed_log_entry(
        self, *, timestamp: str, to_slot: SlotId, bundle_sha256: str | None
    ) -> bool:
        """Return True iff ``update-log.jsonl`` already holds this installed outcome (G3)."""
        for entry in read_audit_log(self._cfg.log_path):
            if (
                entry.get("result") == "installed"
                and entry.get("to_slot") == to_slot
                and entry.get("timestamp") == timestamp
                and entry.get("bundle_sha256") == bundle_sha256
            ):
                return True
        return False

    def _finalize_step5_install_log(
        self, state: SlotState, *, now_iso: str, by_guard: bool
    ) -> None:
        """Complete Step 5 ``installed`` audit log entry idempotently and clear pending flag."""
        pend = state.pending_install_log
        if pend is None:
            return
        ts = pend.timestamp or now_iso
        if not self._has_installed_log_entry(
            timestamp=ts, to_slot=pend.to_slot, bundle_sha256=pend.bundle_sha256
        ):
            reason = (
                f"slot {pend.to_slot} written and verified (not armed, repair)"
                if pend.repair
                else f"slot {pend.to_slot} written and verified (not armed)"
            )
            append_audit_log(
                self._cfg.log_path,
                timestamp=ts,
                from_slot=pend.from_slot,
                to_slot=pend.to_slot,
                from_release=pend.from_release,
                to_release=pend.to_release,
                bundle_name=pend.bundle_name,
                bundle_sha256=pend.bundle_sha256,
                result="installed",
                reason=reason,
                repair=pend.repair,
            )
        before_pt = (
            "guard.install_log.after_append_before_state"
            if by_guard
            else "step5.after_install_log_append_before_state"
        )
        after_pt = (
            "guard.install_log.after_append" if by_guard else "step5.after_install_log_append"
        )
        self._hit_kill_hook(before_pt)
        state.pending_install_log = None
        state.last_updated_at = now_iso
        write_state_durable(self._cfg.state_path, state)
        self._hit_kill_hook(after_pt)

    def _has_confirmed_log_entry(
        self, *, timestamp: str, to_slot: SlotId, bundle_sha256: str | None
    ) -> bool:
        """Return True iff ``update-log.jsonl`` already holds this confirmed outcome (F6)."""
        for entry in read_audit_log(self._cfg.log_path):
            if (
                entry.get("result") == "confirmed"
                and entry.get("to_slot") == to_slot
                and entry.get("timestamp") == timestamp
                and entry.get("bundle_sha256") == bundle_sha256
            ):
                return True
        return False

    def _has_recovery_log_entry(self, *, result: str, trial_id: str) -> bool:
        """Return True iff ``update-log.jsonl`` already logged this guard recovery (F9)."""
        for entry in read_audit_log(self._cfg.log_path):
            if entry.get("result") == result and entry.get("trial_id") == trial_id:
                return True
        return False

    def _finalize_step10(self, state: SlotState, *, now_iso: str, by_guard: bool) -> None:
        """Complete Step 10 log append (idempotently) and set-aside pruning durably (F6/F9)."""
        fin = state.pending_finalize
        if fin is None:
            return
        prefix = "guard.finalize" if by_guard else "step10"
        ts = fin.timestamp or now_iso
        if not fin.log_written:
            if not self._has_confirmed_log_entry(
                timestamp=ts, to_slot=fin.to_slot, bundle_sha256=fin.bundle_sha256
            ):
                reason = (
                    "trial acceptance passed and committed (finalized by guard)"
                    if by_guard
                    else "trial acceptance passed and committed"
                )
                if fin.reason_note:
                    reason = f"{reason} ({fin.reason_note})"
                elif fin.repair:
                    reason = f"{reason} (repair)"
                append_audit_log(
                    self._cfg.log_path,
                    timestamp=ts,
                    from_slot=fin.from_slot,
                    to_slot=fin.to_slot,
                    from_release=fin.from_release,
                    to_release=fin.to_release,
                    bundle_name=fin.bundle_name,
                    bundle_sha256=fin.bundle_sha256,
                    result="confirmed",
                    reason=reason,
                    repair=fin.repair,
                )
            self._hit_kill_hook(f"{prefix}.after_log_append_before_state")
            fin.log_written = True
            state.last_updated_at = now_iso
            write_state_durable(self._cfg.state_path, state)
            self._hit_kill_hook(f"{prefix}.after_log_append")
        if not fin.pruned:
            try:
                self._env.prune_set_aside()
            except Exception as exc:
                # Review 4 F6: a failed prune is logged and does NOT abort confirmation.
                with contextlib.suppress(OSError):
                    append_audit_log(
                        self._cfg.log_path,
                        timestamp=utc_now_iso(self._now_utc()),
                        from_slot=fin.from_slot,
                        to_slot=fin.to_slot,
                        from_release=fin.from_release,
                        to_release=fin.to_release,
                        bundle_name=fin.bundle_name,
                        bundle_sha256=fin.bundle_sha256,
                        result="prune_set_aside_failed",
                        reason=str(exc),
                    )
            fin.pruned = True
        if provisioned_mark_exists(self._cfg.provisioned_path):
            remove_provisioned_mark_durable(
                self._cfg.provisioned_path,
                kill_hook=self._kill_hook,
                before_point=f"{prefix}.before_provisioned_remove",
                after_point=f"{prefix}.after_provisioned_remove",
            )
        state.pending_finalize = None
        state.last_updated_at = now_iso
        write_state_durable(self._cfg.state_path, state)
        self._hit_kill_hook(f"{prefix}.after_prune_set_aside")

    def install(
        self, bundle_path: Path, *, allow_downgrade: bool = False, repair: bool = False
    ) -> dict[str, Any]:
        """Execute steps 1 to 5 of ADR-0044 §5.4: check, mark writing, stream, machine-id, mark."""
        # Absolutize without following a trailing symlink so Step 1 still rejects symlink bundles
        # while transient systemd-run units (cwd="/") always receive an absolute path (F2).
        bundle_path = Path(os.path.abspath(bundle_path))

        with self._acquire_lock(wait_timeout_s=None):
            return self._install_locked(bundle_path, allow_downgrade=allow_downgrade, repair=repair)

    def _install_locked(
        self, bundle_path: Path, *, allow_downgrade: bool, repair: bool = False
    ) -> dict[str, Any]:
        # --- STEP 1: All checks before ANY write ---
        running_slot, state = self._require_confirmed_running_slot()
        self._require_no_provisioned_mark(op="install")
        target_slot = other_slot(running_slot)
        running_rec = state.slots[running_slot]

        topo_ok, topo_reason = self._env.check_topology()
        if not topo_ok:
            raise SlotRefusalError(
                "topology_conflict", f"partition topology invalid: {topo_reason}"
            )

        meta_release, meta_built_at = self._running_metadata()
        running_release = running_rec.release or meta_release

        clock_floor = self._clock_floor_utc(state, running_slot, extra_built_at=meta_built_at)
        try:
            manifest = verify_and_read_bundle(
                bundle_path,
                keyring_path=self._cfg.keyring_path,
                now_utc=self._now_utc(),
                clock_floor_utc=clock_floor,
                clock_synced=self._is_clock_synced(),
                work_dir=self._cfg.run_dir,
            )
        except BundleVerificationError as exc:
            raise SlotRefusalError(exc.code, str(exc), details=exc.details) from exc

        if manifest.platform != self._cfg.platform:
            raise SlotRefusalError(
                "platform_mismatch",
                f"bundle platform {manifest.platform!r} does not match station platform "
                f"{self._cfg.platform!r}",
            )

        # F7: refuse fail-closed when running slot release cannot be determined; never skip checks.
        if running_release is None:
            raise SlotRefusalError(
                "running_release_unknown",
                f"cannot determine running release for slot {running_slot!r}; "
                "refusing install rather than skipping downgrade and Recorder checks",
            )

        if not allow_downgrade and compare_semver(manifest.release, running_release) < 0:
            raise SlotRefusalError(
                "bundle_older_than_running",
                f"bundle release {manifest.release!r} is older than running release "
                f"{running_release!r} (pass --allow-downgrade to override)",
            )

        db_ver = self._read_db_version_strict()
        if db_ver is not None and manifest.schema_head < db_ver:
            raise SlotRefusalError(
                "schema_head_below_db",
                f"bundle schema_head {manifest.schema_head} is below database version {db_ver}",
            )

        self._check_models_on_data(manifest.models)
        self._check_migration_backup_space()
        if not repair:
            self._check_recorders_for_step1(running_release)

        boot_label = SLOT_BOOT_PARTLABEL[target_slot]
        root_label = SLOT_ROOT_PARTLABEL[target_slot]
        if self._is_part_mounted(boot_label) or self._is_part_mounted(root_label):
            raise SlotRefusalError(
                "other_slot_mounted",
                f"inactive slot {target_slot!r} partition is currently mounted",
            )

        boot_dev = self._part_path(boot_label)
        root_dev = self._part_path(root_label)
        for label, dev, needed in (
            (boot_label, boot_dev, manifest.boot_size_bytes),
            (root_label, root_dev, manifest.root_size_bytes),
        ):
            if not dev.exists():
                raise SlotRefusalError("partition_missing", f"partition {label} not found at {dev}")
            part_sz = _partition_size_bytes(dev)
            if part_sz < needed:
                raise SlotRefusalError(
                    "partition_too_small",
                    f"partition {label} size {part_sz} < required image size {needed}",
                )

        if not self._cfg.machine_id_path.is_file():
            raise SlotRefusalError(
                "machine_id_missing",
                f"host machine-id missing at {self._cfg.machine_id_path}",
            )
        machine_id_bytes = self._cfg.machine_id_path.read_bytes()

        # Verify both compressed images against the signed manifest before writing anything (F4).
        try:
            verify_bundle_images(bundle_path, manifest)
        except BundleVerificationError as exc:
            raise SlotRefusalError(exc.code, str(exc), details=exc.details) from exc

        # An install that was cut off after step 5 in this same boot still owes its log entry.
        if state.pending_install_log is not None:
            self._finalize_step5_install_log(
                state, now_iso=utc_now_iso(self._now_utc()), by_guard=True
            )

        # --- STEP 2: State: other slot is "writing" ---
        state.slots[target_slot] = SlotRecord(
            slot=target_slot,
            status="writing",
            kind="image",
            confirmed_once=False,
            release=manifest.release,
            platform=manifest.platform,
            schema_head=manifest.schema_head,
            built_at=manifest.built_at,
            bundle_name=manifest.bundle_name,
            bundle_sha256=manifest.bundle_sha256,
        )
        state.last_updated_at = utc_now_iso(self._now_utc())
        write_state_durable(
            self._cfg.state_path,
            state,
            kill_hook=self._kill_hook,
            before_point="step2.before_state_writing",
            after_point="step2.after_state_writing",
        )

        # --- STEP 3: Stream both images at workers' IOWeight, sync, read back & verify SHA-256 ---
        try:
            self._write_slot_image(
                bundle_path=bundle_path,
                member_name="boot.img.zst",
                target_path=boot_dev,
                expected_size=manifest.boot_size_bytes,
                expected_sha256=manifest.boot_sha256,
            )
            self._hit_kill_hook("step3.after_boot_write")
            if hash_partition_prefix(boot_dev, manifest.boot_size_bytes) != manifest.boot_sha256:
                raise BundleVerificationError("image_hash_mismatch", "boot partition verify failed")
            self._hit_kill_hook("step3.after_boot_verify")

            self._write_slot_image(
                bundle_path=bundle_path,
                member_name="root.img.zst",
                target_path=root_dev,
                expected_size=manifest.root_size_bytes,
                expected_sha256=manifest.root_sha256,
            )
            self._hit_kill_hook("step3.after_root_write")
            if hash_partition_prefix(root_dev, manifest.root_size_bytes) != manifest.root_sha256:
                raise BundleVerificationError("image_hash_mismatch", "root partition verify failed")
            self._hit_kill_hook("step3.after_root_verify")
        except BundleVerificationError as exc:
            with contextlib.suppress(OSError):
                append_audit_log(
                    self._cfg.log_path,
                    timestamp=utc_now_iso(self._now_utc()),
                    from_slot=running_slot,
                    to_slot=target_slot,
                    from_release=running_release,
                    to_release=manifest.release,
                    bundle_name=manifest.bundle_name,
                    bundle_sha256=manifest.bundle_sha256,
                    result="install_failed",
                    reason=str(exc),
                )
            raise SlotRefusalError(exc.code, str(exc), details=exc.details) from exc

        # --- STEP 4: Write /etc/machine-id atomically into new root and unmount ---
        with self._mount_slot_root(target_slot, writable=True) as slot_root:
            mid_dst = slot_root / "etc" / "machine-id"
            mid_dst.parent.mkdir(parents=True, exist_ok=True)
            mid_tmp = mid_dst.with_name(f".machine-id.tmp.{os.getpid()}")
            fd = os.open(
                mid_tmp,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o644,
            )
            try:
                os.write(fd, machine_id_bytes)
                os.fsync(fd)
                os.fchmod(fd, 0o444)
            finally:
                os.close(fd)
            os.replace(mid_tmp, mid_dst)
            dir_fd = os.open(mid_dst.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            self._hit_kill_hook("step4.after_machine_id_write")
        self._hit_kill_hook("step4.after_root_unmount")

        # --- STEP 5: State: "written" with image identifier + durable installed log (G3) ---
        now_step5 = utc_now_iso(self._now_utc())
        state.slots[target_slot] = SlotRecord(
            slot=target_slot,
            status="written",
            kind="image",
            confirmed_once=False,
            release=manifest.release,
            platform=manifest.platform,
            schema_head=manifest.schema_head,
            built_at=manifest.built_at,
            boot_size_bytes=manifest.boot_size_bytes,
            boot_sha256=manifest.boot_sha256,
            root_size_bytes=manifest.root_size_bytes,
            root_sha256=manifest.root_sha256,
            bundle_name=manifest.bundle_name,
            bundle_sha256=manifest.bundle_sha256,
        )
        state.pending_install_log = PendingInstallLog(
            from_slot=running_slot,
            to_slot=target_slot,
            from_release=running_release,
            to_release=manifest.release,
            bundle_name=manifest.bundle_name,
            bundle_sha256=manifest.bundle_sha256,
            timestamp=now_step5,
            repair=repair,
        )
        state.last_updated_at = now_step5
        write_state_durable(
            self._cfg.state_path,
            state,
            kill_hook=self._kill_hook,
            before_point="step5.before_state_written",
            after_point="step5.after_state_written",
        )
        self._finalize_step5_install_log(state, now_iso=now_step5, by_guard=False)

        res: dict[str, Any] = {
            "target_slot": target_slot,
            "release": manifest.release,
            "schema_head": manifest.schema_head,
            "bundle_name": manifest.bundle_name,
            "bundle_sha256": manifest.bundle_sha256,
        }
        if repair:
            res["repair"] = True
        return res

    def _arm_trial(
        self,
        *,
        running_slot: SlotId,
        target_slot: SlotId,
        state: SlotState,
        trial_kind: Literal["update", "rollback"],
        provisioned_mark: ProvisionedMark | None = None,
        repair: bool = False,
    ) -> dict[str, Any]:
        target_rec = state.slots[target_slot]
        running_rec = state.slots[running_slot]
        boot_label = SLOT_BOOT_PARTLABEL[target_slot]
        root_label = SLOT_ROOT_PARTLABEL[target_slot]
        if self._is_part_mounted(boot_label) or self._is_part_mounted(root_label):
            raise SlotRefusalError(
                "other_slot_mounted",
                f"target slot {target_slot!r} partition is currently mounted",
            )

        # Validate all six switcher units and outer DefaultDependencies=no in target root (R5).
        with self._mount_slot_root(target_slot, writable=False) as slot_root:
            unit_issues = validate_slot_root_units(slot_root)
        if unit_issues:
            raise SlotRefusalError(
                "target_units_invalid",
                f"refusing to arm slot {target_slot!r}: {'; '.join(unit_issues)}",
                details={"issues": unit_issues},
            )

        # Step 6: hash the target boot partition once more before arming (fail-closed, F8)!
        if target_rec.boot_size_bytes is None or target_rec.boot_sha256 is None:
            raise SlotRefusalError(
                "boot_hash_missing",
                f"refusing to arm slot {target_slot!r}: no recorded boot partition hash to verify",
            )
        boot_dev = self._part_path(boot_label)
        try:
            actual_sha = hash_partition_prefix(boot_dev, target_rec.boot_size_bytes)
        except OSError as exc:
            raise SlotRefusalError(
                "boot_partition_read_error",
                f"cannot read target boot partition {boot_label} at {boot_dev}: {exc}",
            ) from exc
        if actual_sha != target_rec.boot_sha256:
            raise SlotRefusalError(
                "boot_partition_hash_mismatch",
                f"target boot partition {boot_label} hash changed before arming "
                f"(got {actual_sha}, expected {target_rec.boot_sha256})",
            )

        # Notice if this update raises schema_head (ADR-0044 §5.4, F14c: say it BEFORE arming).
        notices: list[str] = []
        db_ver = self._read_db_version_strict()
        if (
            trial_kind == "update"
            and target_rec.schema_head is not None
            and db_ver is not None
            and target_rec.schema_head > db_ver
        ):
            notices.append(
                f"update raises schema_head from {db_ver} to {target_rec.schema_head}: "
                "once confirmed, command-line rollback to the previous slot is refused until AB6"
            )

        meta_release, _meta_built_at = self._running_metadata()
        running_release = running_rec.release or meta_release
        repair_switched_on_before = False
        missing_microphones = 0
        if repair and provisioned_mark is None:
            recorders, repair_switched_on_before = self._capture_recorders_for_repair_trial(
                running_release
            )
        elif provisioned_mark is not None and provisioned_mark.microphones_expected > 0:
            recorders, missing_microphones = self._capture_recorders_for_first_boot_arming(
                running_release, expected_count=provisioned_mark.microphones_expected
            )
        elif (
            (provisioned_mark is not None and provisioned_mark.microphones_expected == 0)
            or trial_kind == "rollback"
        ) and not self._env.list_recorder_instances():
            recorders = {}
        else:
            recorders = self._capture_recorders_for_trial(running_release)
        now = self._now_utc()
        now_iso = utc_now_iso(now)
        if state.pending_install_log is not None:
            self._finalize_step5_install_log(state, now_iso=now_iso, by_guard=True)
        trial_id = secrets.token_hex(8)
        state.pending_trial = PendingTrial(
            kind=trial_kind,
            from_slot=running_slot,
            to_slot=target_slot,
            from_release=running_rec.release,
            to_release=target_rec.release,
            bundle_name=target_rec.bundle_name,
            bundle_sha256=target_rec.bundle_sha256,
            status="armed",
            armed_at=now_iso,
            started_at=None,
            boot_wall_s=now.timestamp(),
            recorders=recorders,
            recorders_known=True,
            trial_id=trial_id,
            repair=repair and provisioned_mark is None,
            repair_switched_on_before=repair_switched_on_before,
            missing_microphones=missing_microphones,
        )
        state.last_updated_at = now_iso
        write_state_durable(
            self._cfg.state_path,
            state,
            kill_hook=self._kill_hook,
            before_point="step6.before_state_armed",
            after_point="step6.after_state_armed",
        )

        if provisioned_mark is not None:
            provisioned_mark.state = "trial_armed"
            provisioned_mark.trial_armed_at = now_iso
            provisioned_mark.trial_id = trial_id
            provisioned_mark.failed_check = None
            provisioned_mark.failure_reason = None
            provisioned_mark.failed_at = None
            provisioned_mark.updated_at = now_iso
            write_provisioned_mark_durable(
                self._cfg.provisioned_path,
                provisioned_mark,
                kill_hook=self._kill_hook,
                before_point="first_boot.before_mark_trial_armed",
                after_point="first_boot.after_mark_trial_armed",
            )

        if provisioned_mark is not None and missing_microphones > 0:
            connected = max(0, provisioned_mark.microphones_expected - missing_microphones)
            notices.append(
                f"first-boot acceptance continued without {missing_microphones} missing "
                f"microphone(s) ({connected} of {provisioned_mark.microphones_expected} connected)"
            )

        for note in notices:
            self._emit_notice(note)

        try:
            self._boot.arm(target_slot)
        except BootBackendError as exc:
            raise SlotRefusalError("boot_arm_failed", str(exc)) from exc

        out: dict[str, Any] = {
            "kind": trial_kind,
            "from_slot": running_slot,
            "target_slot": target_slot,
            "release": target_rec.release,
            "notices": notices,
        }
        if missing_microphones > 0:
            out["missing_microphones"] = missing_microphones
            out["note"] = (
                f"first-boot acceptance continued without {missing_microphones} "
                "missing microphone(s)"
            )
        if repair and provisioned_mark is None:
            out["repair"] = True
        return out

    def activate(self, *, repair: bool = False) -> dict[str, Any]:
        """Execute step 6: validate target root, re-hash boot, record trial, arm tryboot."""
        with self._acquire_lock(wait_timeout_s=None):
            running_slot, state = self._require_confirmed_running_slot()
            target_slot = other_slot(running_slot)
            target_rec = state.slots[target_slot]
            if target_rec.status != "written":
                raise SlotRefusalError(
                    "slot_not_written",
                    f"refusing to activate slot {target_slot!r}: status is {target_rec.status!r}, "
                    "expected 'written'",
                )
            mark: ProvisionedMark | None = None
            if provisioned_mark_exists(self._cfg.provisioned_path):
                try:
                    mark = read_provisioned_mark(self._cfg.provisioned_path)
                except ProvisionedMarkError as exc:
                    raise SlotRefusalError("provisioned_mark_invalid", str(exc)) from exc
                if mark is not None and mark.state in ("pending", "failed"):
                    outcome = self._run_first_boot_acceptance_on_slot(
                        slot=running_slot, state=state, mark=mark
                    )
                    if not outcome.ok:
                        meta_release, _ = self._running_metadata()
                        self._record_first_boot_failure(
                            slot=running_slot,
                            release=state.slots[running_slot].release or meta_release,
                            mark=mark,
                            failed_check=outcome.failed_check or "first_boot_failed",
                            reason=outcome.reason,
                        )
                        raise SlotRefusalError(
                            "first_boot_acceptance_failed",
                            f"{outcome.failed_check}: {outcome.reason}",
                        )
                    now_iso = utc_now_iso(self._now_utc())
                    mark.state = "slot_a_passed"
                    mark.slot_a_passed_at = mark.slot_a_passed_at or now_iso
                    mark.failed_check = None
                    mark.failure_reason = None
                    mark.failed_at = None
                    mark.updated_at = now_iso
                    write_provisioned_mark_durable(
                        self._cfg.provisioned_path,
                        mark,
                        kill_hook=self._kill_hook,
                        before_point="first_boot.before_mark_slot_a_passed",
                        after_point="first_boot.after_mark_slot_a_passed",
                    )
            try:
                return self._arm_trial(
                    running_slot=running_slot,
                    target_slot=target_slot,
                    state=state,
                    trial_kind="update",
                    provisioned_mark=mark,
                    repair=repair,
                )
            except SlotRefusalError as exc:
                if mark is not None:
                    meta_release, _ = self._running_metadata()
                    target_state: ProvisionedState = (
                        "trial_unconfirmed" if exc.code == "boot_arm_failed" else "failed"
                    )
                    self._record_first_boot_failure(
                        slot=running_slot,
                        release=state.slots[running_slot].release or meta_release,
                        mark=mark,
                        failed_check=exc.code,
                        reason=str(exc),
                        target_state=target_state,
                    )
                raise
            except OSError as exc:
                if mark is not None:
                    meta_release, _ = self._running_metadata()
                    with contextlib.suppress(OSError):
                        self._record_first_boot_failure(
                            slot=running_slot,
                            release=state.slots[running_slot].release or meta_release,
                            mark=mark,
                            failed_check="arm_io_error",
                            reason=str(exc),
                        )
                raise

    def first_boot(self) -> dict[str, Any]:
        """Run first-boot acceptance on slot A and arm slot B once (ADR-0057 §2.6)."""
        booted = self._boot.booted_slot()
        if booted.is_trial:
            self._write_slot_status_safe(booted)
            return {"result": "not_a_plain_boot", "slot": booted.slot}
        try:
            with self._acquire_lock(wait_timeout_s=self._cfg.lock_wait_timeout_s):
                res = self._first_boot_locked(booted)
        except _SlotLockTimeoutError as exc:
            res = {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "slot_lock_timeout",
                "reason": str(exc),
            }
        self._write_slot_status_safe(booted)
        return res

    def _first_boot_locked(self, booted: Any) -> dict[str, Any]:
        if not self._env.is_data_mounted():
            return {"result": "data_not_mounted", "slot": booted.slot}
        if not provisioned_mark_exists(self._cfg.provisioned_path):
            return {"result": "no_provisioned_mark", "slot": booted.slot}

        meta_release, _ = self._running_metadata()
        try:
            mark = read_provisioned_mark(self._cfg.provisioned_path)
        except ProvisionedMarkError as exc:
            self._record_first_boot_failure(
                slot=booted.slot,
                release=meta_release,
                mark=None,
                failed_check="provisioned_mark",
                reason=str(exc),
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "provisioned_mark",
                "reason": str(exc),
            }
        if mark is None:
            return {"result": "no_provisioned_mark", "slot": booted.slot}

        if mark.state == "trial_unconfirmed" or (
            mark.state == "failed" and mark.failed_check not in RETRYABLE_FIRST_BOOT_FAILURES
        ):
            return {
                "result": "already_stopped",
                "mark_state": mark.state,
                "slot": booted.slot,
                "failed_check": mark.failed_check,
                "reason": mark.failure_reason,
            }

        state = read_state(self._cfg.state_path)
        running_release = (
            state.slots[booted.slot].release if state is not None else None
        ) or meta_release

        if mark.state == "trial_armed":
            # Defensive: plain boot while mark still says trial_armed; never re-arm automatically.
            reason = "first-boot trial was previously armed and did not confirm"
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check="trial_unconfirmed",
                reason=reason,
                target_state="trial_unconfirmed",
            )
            return {
                "result": "already_stopped",
                "mark_state": "trial_unconfirmed",
                "slot": booted.slot,
                "failed_check": "trial_unconfirmed",
                "reason": reason,
            }

        ab_default = self._boot.default_slot()
        if state is None or state.confirmed_slot != booted.slot or ab_default != booted.slot:
            reason = (
                f"booted slot {booted.slot!r} is not the confirmed default "
                f"(state={state.confirmed_slot if state else None!r}, autoboot={ab_default!r})"
            )
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check="slot_state",
                reason=reason,
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "slot_state",
                "reason": reason,
            }

        outcome = self._run_first_boot_acceptance_on_slot(slot=booted.slot, state=state, mark=mark)
        if not outcome.ok:
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check=outcome.failed_check or "first_boot_failed",
                reason=outcome.reason,
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": outcome.failed_check,
                "reason": outcome.reason,
            }

        now_iso = utc_now_iso(self._now_utc())
        mark.state = "slot_a_passed"
        mark.slot_a_passed_at = mark.slot_a_passed_at or now_iso
        mark.failed_check = None
        mark.failure_reason = None
        mark.failed_at = None
        mark.updated_at = now_iso
        write_provisioned_mark_durable(
            self._cfg.provisioned_path,
            mark,
            kill_hook=self._kill_hook,
            before_point="first_boot.before_mark_slot_a_passed",
            after_point="first_boot.after_mark_slot_a_passed",
        )

        target_slot = other_slot(booted.slot)
        target_rec = state.slots[target_slot]
        if target_rec.status != "written":
            reason = (
                f"refusing to arm slot {target_slot!r}: status is {target_rec.status!r}, "
                "expected 'written'"
            )
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check="slot_not_written",
                reason=reason,
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "slot_not_written",
                "reason": reason,
            }

        try:
            arm_res = self._arm_trial(
                running_slot=booted.slot,
                target_slot=target_slot,
                state=state,
                trial_kind="update",
                provisioned_mark=mark,
            )
        except SlotRefusalError as exc:
            target_state: ProvisionedState = (
                "trial_unconfirmed" if exc.code == "boot_arm_failed" else "failed"
            )
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check=exc.code,
                reason=str(exc),
                target_state=target_state,
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": exc.code,
                "reason": str(exc),
            }
        except OSError as exc:
            self._record_first_boot_failure(
                slot=booted.slot,
                release=running_release,
                mark=mark,
                failed_check="arm_io_error",
                reason=str(exc),
            )
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "arm_io_error",
                "reason": str(exc),
            }

        return {"result": "trial_armed", **arm_res}

    def rollback(self) -> dict[str, Any]:
        """Arm a trial of the other slot if previously confirmed, same schema head, not legacy."""
        with self._acquire_lock(wait_timeout_s=None):
            running_slot, state = self._require_confirmed_running_slot()
            self._require_no_provisioned_mark(op="rollback")
            target_slot = other_slot(running_slot)
            target_rec = state.slots[target_slot]

            if target_rec.kind == "legacy":
                raise SlotRefusalError(
                    "rollback_legacy_slot",
                    f"refusing rollback to slot {target_slot!r}: it holds today's legacy system, "
                    "which cannot confirm a trial — use the conversion tool to return to it",
                )
            if not target_rec.confirmed_once or target_rec.status != "confirmed":
                raise SlotRefusalError(
                    "rollback_target_unconfirmed",
                    f"refusing rollback to slot {target_slot!r}: slot has never been confirmed "
                    f"(status={target_rec.status!r})",
                )

            db_ver = self._read_db_version_strict()
            if db_ver is not None and (
                target_rec.schema_head is None or target_rec.schema_head < db_ver
            ):
                raise SlotRefusalError(
                    "rollback_schema_head_below_db",
                    f"refusing rollback to slot {target_slot!r}: its schema_head "
                    f"({target_rec.schema_head!r}) is below database version {db_ver} "
                    "(rollback across a schema change waits for AB6)",
                )

            return self._arm_trial(
                running_slot=running_slot,
                target_slot=target_slot,
                state=state,
                trial_kind="rollback",
            )

    def guard(self) -> dict[str, Any]:
        """Execute boot guard (step 8 & fallback/repair reconciliation via pure decision table)."""
        booted = self._boot.booted_slot()
        try:
            with self._acquire_lock(wait_timeout_s=self._cfg.lock_wait_timeout_s):
                return self._guard_locked(booted)
        except _SlotLockTimeoutError as exc:
            self._write_slot_status_safe(booted)
            if booted.is_trial:
                self._boot.reboot_plain(force=False)
            return {
                "action": "slot_lock_timeout",
                "booted_slot": booted.slot,
                "is_trial": booted.is_trial,
                "repair_autoboot": None,
                "reboot": booted.is_trial,
                "reason": str(exc),
            }
        except SwitcherKilledError:
            raise
        except Exception:
            self._write_slot_status_safe(booted)
            raise

    def _guard_locked(self, booted: Any) -> dict[str, Any]:
        data_mounted = self._env.is_data_mounted()
        ab_state = self._boot.inspect_autoboot()
        state = read_state(self._cfg.state_path) if data_mounted else None
        topo_ok, _topo_reason = self._env.check_topology() if data_mounted else (True, "no_data")

        pending_status: PendingTrialStatus = "none"
        pending_target: SlotId | None = None
        if state is not None and state.pending_trial is not None:
            pending_status = state.pending_trial.status
            pending_target = state.pending_trial.to_slot

        decision = decide_guard(
            GuardInput(
                booted_slot=booted.slot,
                is_trial=booted.is_trial,
                data_mounted=data_mounted,
                autoboot_state=ab_state,
                state_confirmed_slot=state.confirmed_slot if state is not None else None,
                pending_trial_status=pending_status,
                pending_trial_target=pending_target,
                repair_possible=True,
                topology_ok=topo_ok,
            )
        )

        # Repair missing/garbage autoboot.txt if requested, then read it back past the page cache
        # (F5) so a silently read-only medium never causes a reboot loop. If repair or read-back
        # fails, re-evaluate with repair_possible=False so we log it and do NOT reboot.
        if decision.repair_autoboot is not None:
            expected_state: AutobootState = (
                "valid_a" if decision.repair_autoboot == "a" else "valid_b"
            )
            readback_mismatch: AutobootState | None = None
            repair_ok = False
            try:
                self._boot.repair_autoboot(decision.repair_autoboot)
                verified_state = self._boot.inspect_autoboot_uncached()
                if verified_state == expected_state:
                    repair_ok = True
                else:
                    readback_mismatch = verified_state
            except BootBackendError:
                repair_ok = False
            if not repair_ok:
                decision = decide_guard(
                    GuardInput(
                        booted_slot=booted.slot,
                        is_trial=booted.is_trial,
                        data_mounted=data_mounted,
                        autoboot_state=ab_state,
                        state_confirmed_slot=state.confirmed_slot if state is not None else None,
                        pending_trial_status=pending_status,
                        pending_trial_target=pending_target,
                        repair_possible=False,
                        topology_ok=topo_ok,
                    )
                )
                if readback_mismatch is not None:
                    decision = replace(
                        decision,
                        reason=(
                            f"repaired autoboot.txt did not persist on uncached read-back "
                            f"(read {readback_mismatch!r}, expected {expected_state!r}); "
                            f"staying on booted slot {booted.slot} without reboot"
                        ),
                    )

        now = self._now_utc()
        now_iso = utc_now_iso(now)
        meta_release, meta_built_at = self._running_metadata()
        meta_schema_head = self._running_schema_head()

        if decision.update_state and data_mounted:
            if state is None:
                if booted.is_trial:
                    # F10 / R4: NEVER name an unpassed trial slot as confirmed_slot.
                    file_default: SlotId | None = (
                        "a" if ab_state == "valid_a" else ("b" if ab_state == "valid_b" else None)
                    )
                    inferred_confirmed: SlotId = (
                        file_default
                        if file_default is not None and file_default != booted.slot
                        else other_slot(booted.slot)
                    )
                else:
                    inferred_confirmed = decision.new_confirmed_slot or booted.slot
                slots_init: dict[SlotId, SlotRecord] = {
                    "a": SlotRecord(slot="a"),
                    "b": SlotRecord(slot="b"),
                }
                slots_init[inferred_confirmed].status = "confirmed"
                slots_init[inferred_confirmed].confirmed_once = True
                if booted.is_trial:
                    slots_init[booted.slot].status = "written"
                    slots_init[booted.slot].confirmed_once = False
                if meta_release is not None:
                    slots_init[booted.slot].release = meta_release
                if meta_built_at is not None:
                    slots_init[booted.slot].built_at = meta_built_at
                if meta_schema_head is not None:
                    slots_init[booted.slot].schema_head = meta_schema_head
                state = SlotState(
                    confirmed_slot=inferred_confirmed,
                    slots=slots_init,
                    pending_trial=None,
                    last_updated_at=now_iso,
                )
            else:
                if state.slots[booted.slot].release is None and meta_release is not None:
                    state.slots[booted.slot].release = meta_release
                if state.slots[booted.slot].built_at is None and meta_built_at is not None:
                    state.slots[booted.slot].built_at = meta_built_at
                if state.slots[booted.slot].schema_head is None and meta_schema_head is not None:
                    state.slots[booted.slot].schema_head = meta_schema_head
            old_pending = state.pending_trial

            if decision.mark_trial_started:
                if state.pending_trial is not None and state.pending_trial.to_slot == booted.slot:
                    state.pending_trial.status = "started"
                    state.pending_trial.started_at = now_iso
                    state.pending_trial.confirm_refused_reason = decision.confirm_refused_reason
                else:
                    state.pending_trial = PendingTrial(
                        kind="update",
                        from_slot=state.confirmed_slot,
                        to_slot=booted.slot,
                        from_release=state.slots[state.confirmed_slot].release,
                        to_release=state.slots[booted.slot].release,
                        bundle_name=state.slots[booted.slot].bundle_name,
                        bundle_sha256=state.slots[booted.slot].bundle_sha256,
                        status="started",
                        armed_at=now_iso,
                        started_at=now_iso,
                        boot_wall_s=now.timestamp(),
                        recorders={},
                        recorders_known=False,
                        confirm_refused_reason=decision.confirm_refused_reason,
                        trial_id=secrets.token_hex(8),
                    )
                state.last_updated_at = now_iso
                write_state_durable(
                    self._cfg.state_path,
                    state,
                    kill_hook=self._kill_hook,
                    before_point="step8.before_trial_started_state",
                    after_point="step8.after_trial_started_state",
                )
            else:
                prev_confirmed = state.confirmed_slot
                log_from_slot = old_pending.from_slot if old_pending is not None else prev_confirmed
                log_to_slot = old_pending.to_slot if old_pending is not None else booted.slot
                log_from_release = (
                    old_pending.from_release
                    if old_pending is not None
                    else state.slots[prev_confirmed].release
                )
                log_to_release = (
                    old_pending.to_release
                    if old_pending is not None
                    else state.slots[booted.slot].release
                )
                log_bundle_name = old_pending.bundle_name if old_pending is not None else None
                log_bundle_sha = old_pending.bundle_sha256 if old_pending is not None else None
                log_trial_id = (
                    (old_pending.trial_id or old_pending.armed_at)
                    if old_pending is not None
                    else None
                )

                if decision.action == "commit_completed_by_guard":
                    # Use pending_finalize so a kill mid-guard still completes log+prune (F6/F9).
                    state.confirmed_slot = booted.slot
                    rec = state.slots[booted.slot]
                    rec.status = "confirmed"
                    rec.confirmed_once = True
                    state.pending_trial = None
                    guard_reason_note = (
                        f"accepted without {old_pending.missing_microphones} missing microphone(s)"
                        if old_pending is not None and old_pending.missing_microphones > 0
                        else None
                    )
                    state.pending_finalize = PendingFinalize(
                        from_slot=log_from_slot,
                        to_slot=log_to_slot,
                        from_release=log_from_release,
                        to_release=log_to_release,
                        bundle_name=log_bundle_name,
                        bundle_sha256=log_bundle_sha,
                        timestamp=now_iso,
                        log_written=False,
                        pruned=False,
                        reason_note=guard_reason_note,
                        repair=old_pending.repair if old_pending is not None else False,
                    )
                    state.last_updated_at = now_iso
                    write_state_durable(
                        self._cfg.state_path,
                        state,
                        kill_hook=self._kill_hook,
                        before_point="guard.commit.before_state_confirmed",
                        after_point="guard.commit.after_state_confirmed",
                    )
                    self._finalize_step10(state, now_iso=now_iso, by_guard=True)
                else:
                    # Append recovery audit log idempotently by trial_id BEFORE clearing state (F9).
                    if decision.action in (
                        "trial_never_started",
                        "trial_fallback",
                        "state_followed_autoboot",
                    ):
                        already_logged = log_trial_id is not None and self._has_recovery_log_entry(
                            result=decision.action, trial_id=log_trial_id
                        )
                        if not already_logged:
                            append_audit_log(
                                self._cfg.log_path,
                                timestamp=now_iso,
                                from_slot=log_from_slot,
                                to_slot=log_to_slot,
                                from_release=log_from_release,
                                to_release=log_to_release,
                                bundle_name=log_bundle_name,
                                bundle_sha256=log_bundle_sha,
                                result=decision.action,
                                reason=decision.reason,
                                trial_id=log_trial_id,
                                repair=old_pending.repair if old_pending is not None else False,
                            )
                        self._hit_kill_hook("guard.after_recovery_log_before_state")
                    if decision.action in (
                        "trial_never_started",
                        "trial_fallback",
                    ) and provisioned_mark_exists(self._cfg.provisioned_path):
                        with contextlib.suppress(ProvisionedMarkError):
                            fb_mark = read_provisioned_mark(self._cfg.provisioned_path)
                            if fb_mark is not None:
                                fb_mark.state = "trial_unconfirmed"
                                fb_mark.failed_check = decision.action
                                fb_mark.failure_reason = decision.reason
                                fb_mark.failed_at = now_iso
                                fb_mark.trial_id = log_trial_id
                                fb_mark.updated_at = now_iso
                                write_provisioned_mark_durable(
                                    self._cfg.provisioned_path,
                                    fb_mark,
                                    kill_hook=self._kill_hook,
                                    before_point="guard.before_mark_trial_unconfirmed",
                                    after_point="guard.after_mark_trial_unconfirmed",
                                )
                    if decision.new_confirmed_slot is not None:
                        state.confirmed_slot = decision.new_confirmed_slot
                        rec = state.slots[decision.new_confirmed_slot]
                        rec.status = "confirmed"
                        rec.confirmed_once = True
                    if decision.clear_pending_trial:
                        state.pending_trial = None
                    state.last_updated_at = now_iso
                    write_state_durable(
                        self._cfg.state_path,
                        state,
                        kill_hook=self._kill_hook,
                        after_point="guard.after_recovery_state",
                    )

        if (
            decision.prune_set_aside
            and decision.action != "commit_completed_by_guard"
            and data_mounted
        ):
            self._env.prune_set_aside()

        if (
            decision.action
            in (
                "autoboot_mismatch_no_change",
                "autoboot_repaired",
                "autoboot_repaired_partition_walk_reboot",
                "autoboot_repair_failed",
            )
            and data_mounted
        ):
            append_audit_log(
                self._cfg.log_path,
                timestamp=now_iso,
                from_slot=state.confirmed_slot if state is not None else None,
                to_slot=booted.slot,
                from_release=None,
                to_release=state.slots[booted.slot].release if state is not None else None,
                bundle_name=None,
                bundle_sha256=None,
                result=decision.action,
                reason=decision.reason,
            )

        # G3: recover any pending Step 5 'installed' audit log entry after a power cut.
        if (
            data_mounted
            and state is not None
            and state.pending_install_log is not None
            and not decision.reboot
        ):
            self._finalize_step5_install_log(state, now_iso=now_iso, by_guard=True)

        # F13 / F6: complete any interrupted Step 10 log append / set-aside pruning idempotently.
        action_out = decision.action
        if (
            data_mounted
            and not booted.is_trial
            and state is not None
            and state.confirmed_slot == booted.slot
            and state.pending_finalize is not None
            and decision.action == "steady"
        ):
            self._finalize_step10(state, now_iso=now_iso, by_guard=True)
            action_out = "step10_finalized_by_guard"

        self._write_slot_status_safe(booted)

        if decision.reboot:
            self._boot.reboot_plain(force=False)

        return {
            "action": action_out,
            "booted_slot": booted.slot,
            "is_trial": booted.is_trial,
            "repair_autoboot": decision.repair_autoboot,
            "reboot": decision.reboot,
            "reason": decision.reason,
        }

    def _write_confirm_marker(self, slot: SlotId) -> None:
        marker = self._cfg.confirm_marker_path
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_name(f".{marker.name}.tmp.{os.getpid()}")
        tmp.write_text(f"{slot}\n", encoding="utf-8")
        os.replace(tmp, marker)

    def confirm(self) -> dict[str, Any]:
        """Execute trial acceptance (Check 1 + Check 2) and steps 9-10, or reboot on failure."""
        booted = self._boot.booted_slot()
        if not booted.is_trial:
            return {"result": "not_a_trial", "slot": booted.slot}

        try:
            with self._acquire_lock(wait_timeout_s=self._cfg.lock_wait_timeout_s):
                return self._confirm_locked(booted)
        except _SlotLockTimeoutError as exc:
            if self._env.is_data_mounted():
                with contextlib.suppress(OSError):
                    append_audit_log(
                        self._cfg.log_path,
                        timestamp=utc_now_iso(self._now_utc()),
                        from_slot=None,
                        to_slot=booted.slot,
                        from_release=None,
                        to_release=None,
                        bundle_name=None,
                        bundle_sha256=None,
                        result="confirm_failed",
                        reason=str(exc),
                    )
            self._boot.reboot_plain(force=False)
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": "slot_lock_timeout",
                "reason": str(exc),
            }

    def _confirm_locked(self, booted: Any) -> dict[str, Any]:
        data_mounted = self._env.is_data_mounted()
        state = read_state(self._cfg.state_path) if data_mounted else None
        slot_rec = state.slots[booted.slot] if state is not None else None
        pending = state.pending_trial if state is not None else None

        expected_release = (
            (pending.to_release if pending is not None and pending.to_release else None)
            or (slot_rec.release if slot_rec is not None and slot_rec.release else None)
            or ""
        )
        expected_schema = (
            slot_rec.schema_head if slot_rec is not None else None
        ) or self._running_schema_head()
        boot_wall_s = pending.boot_wall_s if pending is not None else time.time() - 5.0
        if (
            data_mounted
            and provisioned_mark_exists(self._cfg.provisioned_path)
            and not self._is_clock_synced()
            and self._now_utc().timestamp() < boot_wall_s
        ):
            boot_wall_s = 0.0
        pre_recorders = pending.recorders if pending is not None else {}
        recorders_known = pending.recorders_known if pending is not None else False
        refused_reason = pending.confirm_refused_reason if pending is not None else None
        is_repair = pending.repair if pending is not None else False
        repair_switched_on_before = (
            pending.repair_switched_on_before if pending is not None else False
        )

        outcome = run_confirmation(
            env=self._env,
            expected_release=expected_release,
            expected_schema_head=expected_schema,
            boot_wall_s=boot_wall_s,
            pre_switch_recorders=pre_recorders,
            recorders_known=recorders_known,
            confirm_refused_reason=refused_reason,
            recording_timeout_s=self._cfg.recording_timeout_s,
            confirm_timeout_s=self._cfg.confirm_timeout_s,
            repair=is_repair,
            repair_switched_on_before=repair_switched_on_before,
        )

        if not outcome.ok:
            if data_mounted:
                with contextlib.suppress(OSError):
                    append_audit_log(
                        self._cfg.log_path,
                        timestamp=utc_now_iso(self._now_utc()),
                        from_slot=pending.from_slot if pending is not None else None,
                        to_slot=booted.slot,
                        from_release=pending.from_release if pending is not None else None,
                        to_release=expected_release or None,
                        bundle_name=pending.bundle_name if pending is not None else None,
                        bundle_sha256=pending.bundle_sha256 if pending is not None else None,
                        result="confirm_failed",
                        reason=outcome.reason,
                        trial_id=(
                            (pending.trial_id or pending.armed_at) if pending is not None else None
                        ),
                        repair=is_repair,
                        failed_check=outcome.failed_check,
                    )
            self._boot.reboot_plain(force=False)
            return {
                "result": "failed",
                "slot": booted.slot,
                "failed_check": outcome.failed_check,
                "reason": outcome.reason,
            }

        # --- STEP 9: Commit autoboot.txt in place ---
        self._hit_kill_hook("step9.before_autoboot_commit")
        self._boot.commit(booted.slot)
        self._hit_kill_hook("step9.after_autoboot_commit")

        # --- STEP 10: State confirmed, audit log, prune older set-aside databases, mark /run ---
        now_iso = utc_now_iso(self._now_utc())
        if state is None:
            state = SlotState(
                confirmed_slot=booted.slot,
                slots={"a": SlotRecord(slot="a"), "b": SlotRecord(slot="b")},
                pending_trial=None,
                last_updated_at=now_iso,
            )
        prev_slot = pending.from_slot if pending is not None else state.confirmed_slot
        prev_release = (
            pending.from_release if pending is not None else state.slots[prev_slot].release
        )
        bundle_name = (
            pending.bundle_name if pending is not None else state.slots[booted.slot].bundle_name
        )
        bundle_sha = (
            pending.bundle_sha256 if pending is not None else state.slots[booted.slot].bundle_sha256
        )

        state.confirmed_slot = booted.slot
        state.slots[booted.slot].status = "confirmed"
        state.slots[booted.slot].confirmed_once = True
        state.pending_trial = None
        reason_note = outcome.check1_note
        if pending is not None and pending.missing_microphones > 0:
            missing_note = f"accepted without {pending.missing_microphones} missing microphone(s)"
            reason_note = f"{missing_note}; {reason_note}" if reason_note else missing_note

        state.pending_finalize = PendingFinalize(
            from_slot=prev_slot,
            to_slot=booted.slot,
            from_release=prev_release,
            to_release=state.slots[booted.slot].release,
            bundle_name=bundle_name,
            bundle_sha256=bundle_sha,
            timestamp=now_iso,
            log_written=False,
            pruned=False,
            reason_note=reason_note,
            repair=is_repair,
        )
        state.last_updated_at = now_iso

        write_state_durable(
            self._cfg.state_path,
            state,
            kill_hook=self._kill_hook,
            before_point="step10.before_state_confirmed",
            after_point="step10.after_state_confirmed",
        )

        # The slot is committed: the marker comes before the prune, which may take a minute and
        # during which the deadline timer must not reboot the station.
        self._write_confirm_marker(booted.slot)
        self._write_slot_status_safe(booted)
        self._finalize_step10(state, now_iso=now_iso, by_guard=False)
        self._write_slot_status_safe(booted)
        return {
            "result": "confirmed",
            "slot": booted.slot,
            "release": state.slots[booted.slot].release,
        }

    def deadline(self, *, mode: Literal["normal", "force"]) -> dict[str, Any]:
        """Handle deadline timer (normal -> plain reboot) or outer timer (force -> forced)."""
        booted = self._boot.booted_slot()
        if not booted.is_trial:
            return {"rebooted": False, "reason": "not_a_trial", "slot": booted.slot}
        if self._cfg.confirm_marker_path.is_file():
            return {"rebooted": False, "reason": "already_confirmed", "slot": booted.slot}

        force = mode == "force"
        if not force and self._env.is_data_mounted():
            with contextlib.suppress(OSError):
                append_audit_log(
                    self._cfg.log_path,
                    timestamp=utc_now_iso(self._now_utc()),
                    from_slot=None,
                    to_slot=booted.slot,
                    from_release=None,
                    to_release=None,
                    bundle_name=None,
                    bundle_sha256=None,
                    result="deadline_timeout",
                    reason=f"trial slot {booted.slot} did not confirm before {mode} deadline",
                )
        self._boot.reboot_plain(force=force)
        return {"rebooted": True, "mode": mode, "slot": booted.slot}
