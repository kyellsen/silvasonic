"""Local trial confirmation using ``deploy/native/recorder_check.py`` (ADR-0044 §5.5, R6).

Enforces the two time limits starting after ``local-fs.target``:

1. **Recording again** within 120 s (or ``segment_duration_s + heartbeat_interval_s + 60 s``
   from each Recorder's configuration via
   ``recorder_check.effective_recorder_check_timeout_s``): every Recorder that
   recorded before the reboot records again on this slot's release, and every
   Recorder that stood by with a reason keeps that reason (or transitions to
   recording).
2. **Everything else** within 600 s: ``/data`` and ``/etc/silvasonic`` mounted
   from the same medium as ``/`` without duplicate partition labels;
   ``silvasonic-database-recover.service`` and ``silvasonic-database-migrate.service``
   succeeded; SQLite database at the slot's schema head; ``silvasonic.target``
   active with no failed release unit; kernel cgroup v2 ``memory`` controller
   enabled; ``GET /api/v1/health`` healthy on loopback; Gateway responding.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Base Check 1 recording continuity timeout (seconds, ADR-0044 §5.5).
DEFAULT_RECORDING_TIMEOUT_S = 120.0

#: Extra margin added above ``segment_duration_s + heartbeat_interval_s`` (ADR-0044 §5.5).
RECORDING_CONFIG_MARGIN_S = 60.0

#: Base Check 2 station health timeout (seconds, ADR-0044 §5.5).
DEFAULT_CONFIRM_TIMEOUT_S = 600.0

#: Station SQLite ``PRAGMA application_id`` (``"SILV"``).
STATION_APPLICATION_ID = 0x53494C56

_RECORDER_CHECK_CACHE: Any | None = None


def load_recorder_check(explicit_path: Path | None = None) -> Any:
    """Load the shared ``deploy/native/recorder_check.py`` module without duplicating it."""
    global _RECORDER_CHECK_CACHE
    if explicit_path is None and _RECORDER_CHECK_CACHE is not None:
        return _RECORDER_CHECK_CACHE

    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(explicit_path)
    env_override = os.environ.get("SILVASONIC_RECORDER_CHECK_PATH")
    if env_override:
        candidates.append(Path(env_override))
    candidates.append(Path("/opt/silvasonic/current/deploy/native/recorder_check.py"))
    # Repository layout fallback: walk ancestors safely (works at any install depth, F2).
    for ancestor in Path(__file__).resolve().parents:
        repo_candidate = ancestor / "deploy" / "native" / "recorder_check.py"
        if repo_candidate.is_file():
            candidates.append(repo_candidate)
            break

    chosen: Path | None = None
    for cand in candidates:
        if cand.is_file():
            chosen = cand
            break
    if chosen is None:
        raise FileNotFoundError(
            f"cannot locate deploy/native/recorder_check.py (checked: {candidates})"
        )

    spec = importlib.util.spec_from_file_location("_silvasonic_recorder_check", chosen)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module spec from {chosen}")
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    if explicit_path is None:
        _RECORDER_CHECK_CACHE = module
    return module


def compute_recording_timeout_s(
    base_timeout_s: float,
    config_paths: Iterable[Path],
    *,
    margin_s: float = RECORDING_CONFIG_MARGIN_S,
) -> float:
    """Compute Check 1 timeout from base 120 s and Recorder configs via ``recorder_check.py``."""
    rc = load_recorder_check()
    effective = float(base_timeout_s)
    for cfg in config_paths:
        val = float(rc.effective_recorder_check_timeout_s(base_timeout_s, cfg, margin_s=margin_s))
        if val > effective:
            effective = val
    return effective


@dataclass
class ConfirmationEnvironment:
    """Injectable host probes for Check 1, Check 2, and step 10 set-aside pruning."""

    is_data_mounted: Callable[[], bool]
    is_identity_mounted: Callable[[], bool]
    check_topology: Callable[[], tuple[bool, str]]
    unit_status: Callable[[str], tuple[str, str]]
    failed_release_units: Callable[[], list[str]]
    read_db_schema_version: Callable[[], int | None]
    has_cgroup_memory_controller: Callable[[], bool]
    check_api_health: Callable[[], tuple[bool, str]]
    check_gateway_health: Callable[[], tuple[bool, str]]
    list_recorder_instances: Callable[[], list[str]]
    is_unit_active: Callable[[str], bool]
    unit_main_pid: Callable[[str], int]
    read_proc_exe: Callable[[int], str | None]
    exe_in_release: Callable[[str | None, str], bool]
    read_and_validate_status: Callable[
        [Path, str], tuple[dict[str, Any] | None, os.stat_result | None, str | None]
    ]
    recorder_status_path: Callable[[str], Path]
    recorder_config_path: Callable[[str], Path]
    prune_set_aside: Callable[[], None]
    poll_sleep: Callable[[], None] = lambda: time.sleep(0.5)


@dataclass(frozen=True)
class ConfirmationOutcome:
    """Result of running Check 1 and Check 2 on a trial boot."""

    ok: bool
    reason: str
    failed_check: str | None = None


def _systemctl_show(unit: str, props: list[str]) -> dict[str, str]:
    cmd = ["systemctl", "show", unit, *(f"--property={p}" for p in props)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    out: dict[str, str] = {}
    if proc.returncode != 0:
        return out
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _http_probe(url: str, *, accepted_codes: tuple[int, ...]) -> tuple[bool, str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            code = int(resp.status)
            if code in accepted_codes:
                return True, f"http_{code}"
            return False, f"unexpected_http_{code}"
    except urllib.error.HTTPError as exc:
        if exc.code in accepted_codes:
            return True, f"http_{exc.code}"
        return False, f"http_error_{exc.code}"
    except OSError as exc:
        return False, f"http_unreachable: {exc}"


class DatabaseReadError(RuntimeError):
    """Raised when an existing SQLite database cannot be read or is foreign (F8)."""


def read_station_db_schema_version(db_path: Path) -> int | None:
    """Return ``PRAGMA user_version`` of ``db_path``, ``None`` if absent, or raise on error.

    Fail-closed (F8): a missing file returns ``None``, while an existing file
    that is corrupt, unreadable, or lacks ``STATION_APPLICATION_ID`` raises
    :class:`DatabaseReadError`.
    """
    if not db_path.exists() and not db_path.is_symlink():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            app_id_row = conn.execute("PRAGMA application_id").fetchone()
            app_id = app_id_row[0] if app_id_row is not None else None
            if app_id != STATION_APPLICATION_ID:
                raise DatabaseReadError(
                    f"foreign database at {db_path}: application_id={app_id!r}, "
                    f"expected {STATION_APPLICATION_ID:#x}"
                )
            ver_row = conn.execute("PRAGMA user_version").fetchone()
            if ver_row is None or not isinstance(ver_row[0], int):
                raise DatabaseReadError(f"cannot read PRAGMA user_version from {db_path}")
            return int(ver_row[0])
        finally:
            conn.close()
    except DatabaseReadError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise DatabaseReadError(f"cannot read station database at {db_path}: {exc}") from exc


def build_default_confirmation_environment(
    *,
    data_dir: Path = Path("/data"),
    identity_dir: Path = Path("/etc/silvasonic"),
    runtime_dir: Path = Path("/run/silvasonic"),
    api_health_url: str = "http://127.0.0.1:8000/api/v1/health",
    gateway_url: str = "http://127.0.0.1:80/",
) -> ConfirmationEnvironment:
    """Create a real-Linux :class:`ConfirmationEnvironment` for Raspberry Pi 5 stations."""
    data_root = data_dir / "silvasonic"
    db_path = data_root / "database" / "silvasonic.db"

    def _is_mount(path: Path) -> bool:
        try:
            return os.path.ismount(path)
        except OSError:
            return False

    def _check_topology() -> tuple[bool, str]:
        from .boot import ALL_PARTITION_LABELS

        by_partlabel = Path("/dev/disk/by-partlabel")
        # Check for duplicate labels via blkid if available.
        proc = subprocess.run(
            ["blkid", "-o", "export"], capture_output=True, text=True, check=False
        )
        if proc.returncode == 0:
            label_counts: dict[str, int] = {}
            for line in proc.stdout.splitlines():
                if line.startswith("PARTLABEL="):
                    lbl = line.split("=", 1)[1].strip()
                    if lbl in ALL_PARTITION_LABELS:
                        label_counts[lbl] = label_counts.get(lbl, 0) + 1
            dups = [k for k, v in label_counts.items() if v > 1]
            if dups:
                return False, f"duplicate partition labels detected: {', '.join(sorted(dups))}"

        if not _is_mount(data_dir):
            return False, "data partition not mounted"
        # Compare parent block devices of / and /data via findmnt + lsblk when available.
        src_root = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "/"], capture_output=True, text=True, check=False
        ).stdout.strip()
        src_data = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", str(data_dir)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if src_root and src_data:
            pk_root = subprocess.run(
                ["lsblk", "-no", "PKNAME", src_root], capture_output=True, text=True, check=False
            ).stdout.strip()
            pk_data = subprocess.run(
                ["lsblk", "-no", "PKNAME", src_data], capture_output=True, text=True, check=False
            ).stdout.strip()
            if pk_root and pk_data and pk_root != pk_data:
                return False, f"root ({pk_root}) and data ({pk_data}) lie on different media"
        _ = by_partlabel
        return True, "ok"

    def _unit_status(unit: str) -> tuple[str, str]:
        props = _systemctl_show(unit, ["ActiveState", "Result"])
        return props.get("ActiveState", "unknown"), props.get("Result", "unknown")

    def _failed_release_units() -> list[str]:
        proc = subprocess.run(
            ["systemctl", "list-units", "--state=failed", "--no-legend", "--plain", "silvasonic-*"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return []
        failed: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if parts and not parts[0].startswith("silvasonic-slot-"):
                failed.append(parts[0])
        return failed

    def _read_db_schema_version() -> int | None:
        return read_station_db_schema_version(db_path)

    def _has_cgroup_memory() -> bool:
        ctrl = Path("/sys/fs/cgroup/cgroup.controllers")
        try:
            return "memory" in ctrl.read_text(encoding="utf-8").split()
        except OSError:
            return False

    def _list_recorders() -> list[str]:
        proc = subprocess.run(
            [
                "systemctl",
                "list-units",
                "--all",
                "--no-legend",
                "--plain",
                "silvasonic-recorder@*.service",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        instances: set[str] = set()
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split()
                if parts and parts[0].startswith("silvasonic-recorder@"):
                    inst = parts[0].removeprefix("silvasonic-recorder@").removesuffix(".service")
                    if inst:
                        instances.add(inst)
        return sorted(instances)

    def _is_unit_active(unit: str) -> bool:
        return _unit_status(unit)[0] == "active"

    def _unit_main_pid(unit: str) -> int:
        raw = _systemctl_show(unit, ["MainPID"]).get("MainPID", "0")
        return int(raw) if raw.isdigit() else 0

    def _read_proc_exe(pid: int) -> str | None:
        if pid <= 0:
            return None
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            return None

    def _exe_in_release(exe: str | None, expected_release: str) -> bool:
        if not exe:
            return False
        return f"/releases/{expected_release}/" in exe or "/opt/silvasonic/current/" in exe

    def _read_and_validate_status(
        status_path: Path, expected_instance_id: str
    ) -> tuple[dict[str, Any] | None, os.stat_result | None, str | None]:
        try:
            st = os.lstat(status_path)
            doc = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, None, f"status_unreadable: {exc}"
        if not isinstance(doc, dict):
            return None, st, "status_not_object"
        if doc.get("instance_id") != expected_instance_id:
            return None, st, "instance_id_mismatch"
        if not isinstance(doc.get("timestamp"), (int, float)):
            return None, st, "missing_timestamp"
        return doc, st, None

    def _prune_set_aside() -> None:
        venv_py = Path("/opt/silvasonic/current/venv/bin/python")
        if venv_py.is_file() and db_path.is_file():
            subprocess.run(
                [
                    str(venv_py),
                    "-m",
                    "silvasonic.core.database.migrate",
                    "--prune-set-aside",
                    "--database",
                    str(db_path),
                ],
                capture_output=True,
                check=False,
            )

    return ConfirmationEnvironment(
        is_data_mounted=lambda: _is_mount(data_dir),
        is_identity_mounted=lambda: _is_mount(identity_dir),
        check_topology=_check_topology,
        unit_status=_unit_status,
        failed_release_units=_failed_release_units,
        read_db_schema_version=_read_db_schema_version,
        has_cgroup_memory_controller=_has_cgroup_memory,
        check_api_health=lambda: _http_probe(api_health_url, accepted_codes=(200,)),
        check_gateway_health=lambda: _http_probe(
            gateway_url, accepted_codes=(200, 204, 301, 302, 304, 401)
        ),
        list_recorder_instances=_list_recorders,
        is_unit_active=_is_unit_active,
        unit_main_pid=_unit_main_pid,
        read_proc_exe=_read_proc_exe,
        exe_in_release=_exe_in_release,
        read_and_validate_status=_read_and_validate_status,
        recorder_status_path=lambda inst: runtime_dir / inst / "status.json",
        recorder_config_path=lambda inst: data_root / "config" / "recorder" / f"{inst}.json",
        prune_set_aside=_prune_set_aside,
    )


def run_confirmation(
    *,
    env: ConfirmationEnvironment,
    expected_release: str,
    expected_schema_head: int | None,
    boot_wall_s: float,
    pre_switch_recorders: dict[str, dict[str, Any]],
    confirm_refused_reason: str | None = None,
    recording_timeout_s: float = DEFAULT_RECORDING_TIMEOUT_S,
    confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
) -> ConfirmationOutcome:
    """Run Check 1 (recording again) and Check 2 (station health) for a trial boot."""
    # Both time limits count from the same start moment after local-fs.target (ADR §5.5, F14b).
    start_monotonic = time.monotonic()

    # Immediate fail-fast checks that cannot recover by waiting.
    if not env.is_data_mounted():
        return ConfirmationOutcome(
            ok=False, reason="data partition is not mounted", failed_check="data_mount"
        )
    if confirm_refused_reason is not None:
        return ConfirmationOutcome(
            ok=False,
            reason=f"guard refused confirmation: {confirm_refused_reason}",
            failed_check="guard_refusal",
        )
    if not env.is_identity_mounted():
        return ConfirmationOutcome(
            ok=False, reason="identity directory is not mounted", failed_check="identity_mount"
        )
    topo_ok, topo_reason = env.check_topology()
    if not topo_ok:
        return ConfirmationOutcome(
            ok=False, reason=f"partition topology invalid: {topo_reason}", failed_check="topology"
        )

    # Check 1: Recording again within 120 s (or Recorder wait + 60 s) via recorder_check.py (F14a).
    rc = load_recorder_check()
    instances = sorted(pre_switch_recorders.keys()) or env.list_recorder_instances()
    for inst in instances:
        before_raw = pre_switch_recorders.get(inst)
        before_state = (
            rc.PreSwitchRecorderState(
                state=before_raw.get("state"),
                reason=before_raw.get("reason"),
            )
            if isinstance(before_raw, dict)
            else None
        )
        cfg_path = env.recorder_config_path(inst)
        eff_timeout = compute_recording_timeout_s(recording_timeout_s, [cfg_path])
        ok, rec_reason, _rec_ts, _obs = rc.verify_recorder_after_switch(
            unit=f"silvasonic-recorder@{inst}.service",
            instance_id=inst,
            status_path=env.recorder_status_path(inst),
            expected_release=expected_release,
            before_mtime_ns=0,
            switch_wall_s=boot_wall_s,
            timeout_s=eff_timeout,
            is_unit_active=env.is_unit_active,
            unit_main_pid=env.unit_main_pid,
            read_proc_exe=env.read_proc_exe,
            exe_in_release=env.exe_in_release,
            read_and_validate_status=env.read_and_validate_status,
            before_state=before_state,
            poll_sleep=env.poll_sleep,
        )
        if not ok:
            return ConfirmationOutcome(
                ok=False,
                reason=f"recorder {inst} check 1 failed: {rec_reason}",
                failed_check="check1_recorder",
            )

    # Check 2: Everything else within confirm_timeout_s counted from start_monotonic (F14b).
    deadline = start_monotonic + confirm_timeout_s
    last_reason = "confirmation_timeout"
    last_check = "check2_timeout"

    while True:
        if not env.is_data_mounted():
            return ConfirmationOutcome(
                ok=False, reason="data partition unmounted", failed_check="data_mount"
            )
        if not env.is_identity_mounted():
            return ConfirmationOutcome(
                ok=False, reason="identity directory unmounted", failed_check="identity_mount"
            )
        topo_ok, topo_reason = env.check_topology()
        if not topo_ok:
            return ConfirmationOutcome(
                ok=False, reason=f"topology check failed: {topo_reason}", failed_check="topology"
            )

        rec_active, rec_res = env.unit_status("silvasonic-database-recover.service")
        if rec_active == "failed" or rec_res not in ("success", ""):
            return ConfirmationOutcome(
                ok=False,
                reason=f"silvasonic-database-recover.service failed ({rec_active}/{rec_res})",
                failed_check="recover_unit",
            )
        mig_active, mig_res = env.unit_status("silvasonic-database-migrate.service")
        if mig_active == "failed" or mig_res not in ("success", ""):
            return ConfirmationOutcome(
                ok=False,
                reason=f"silvasonic-database-migrate.service failed ({mig_active}/{mig_res})",
                failed_check="migrate_unit",
            )

        failed_units = env.failed_release_units()
        if failed_units:
            return ConfirmationOutcome(
                ok=False,
                reason=f"release units failed: {', '.join(failed_units)}",
                failed_check="release_units",
            )

        if not env.has_cgroup_memory_controller():
            return ConfirmationOutcome(
                ok=False,
                reason="kernel cgroup v2 memory controller missing (ADR-0020)",
                failed_check="cgroup_memory",
            )

        if rec_active != "active":
            last_reason, last_check = f"recover unit state={rec_active}", "recover_unit"
        elif mig_active != "active":
            last_reason, last_check = f"migrate unit state={mig_active}", "migrate_unit"
        else:
            try:
                db_ver = env.read_db_schema_version()
            except DatabaseReadError as exc:
                return ConfirmationOutcome(
                    ok=False, reason=str(exc), failed_check="database_unreadable"
                )
            if expected_schema_head is not None and db_ver != expected_schema_head:
                last_reason = (
                    f"database schema version {db_ver!r} != image head {expected_schema_head}"
                )
                last_check = "schema_version"
            else:
                tgt_active, _tgt_res = env.unit_status("silvasonic.target")
                if tgt_active != "active":
                    last_reason = f"silvasonic.target is {tgt_active}"
                    last_check = "silvasonic_target"
                else:
                    api_ok, api_reason = env.check_api_health()
                    if not api_ok:
                        last_reason, last_check = f"api health: {api_reason}", "api_health"
                    else:
                        gw_ok, gw_reason = env.check_gateway_health()
                        if not gw_ok:
                            last_reason, last_check = f"gateway: {gw_reason}", "gateway_health"
                        else:
                            return ConfirmationOutcome(ok=True, reason="ok")

        if time.monotonic() >= deadline:
            return ConfirmationOutcome(ok=False, reason=last_reason, failed_check=last_check)
        env.poll_sleep()
