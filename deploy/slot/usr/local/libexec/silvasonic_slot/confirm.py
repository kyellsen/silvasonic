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

import grp
import importlib.util
import json
import os
import pwd
import secrets
import sqlite3
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .usb_audio import (
    UsbAudioProbe,
    count_alsa_capture_cards,
    probe_usb_audio,
)

#: Base Check 1 recording continuity timeout (seconds, ADR-0044 §5.5).
DEFAULT_RECORDING_TIMEOUT_S = 120.0

#: Extra margin added above ``segment_duration_s + heartbeat_interval_s`` (ADR-0044 §5.5).
RECORDING_CONFIG_MARGIN_S = 60.0

#: Base Check 2 station health timeout (seconds, ADR-0044 §5.5).
DEFAULT_CONFIRM_TIMEOUT_S = 600.0

#: Default timeout (seconds) for stopping a systemd unit synchronously.
DEFAULT_UNIT_STOP_TIMEOUT_S = 30.0

#: Station SQLite ``PRAGMA application_id`` (``"SVSN"``, matches ``core.database.schema``).
STATION_APPLICATION_ID = 0x5356534E

#: Hardening and QoS directives mirrored from ``silvasonic-database-migrate.service`` (F6).
_TRANSIENT_MIGRATE_PROPERTY_KEYS: tuple[str, ...] = (
    "MemoryHigh",
    "MemoryMax",
    "CPUQuota",
    "IOWeight",
    "OOMScoreAdjust",
    "Nice",
    "NoNewPrivileges",
    "PrivateTmp",
    "ProtectSystem",
    "ProtectHome",
    "ProtectKernelTunables",
    "ProtectKernelModules",
    "ProtectKernelLogs",
    "ProtectControlGroups",
    "ProtectClock",
    "LockPersonality",
    "RestrictSUIDSGID",
    "RestrictRealtime",
    "RestrictNamespaces",
    "CapabilityBoundingSet",
    "AmbientCapabilities",
    "DevicePolicy",
    "MemoryDenyWriteExecute",
    "PrivateNetwork",
    "IPAddressDeny",
    "RestrictAddressFamilies",
    "InaccessiblePaths",
)

#: Default timeout (seconds) for transient set-aside database pruning.
_DB_PRUNE_TIMEOUT_S = 60.0
_DB_PRUNE_TIMEOUT_START_S = 65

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
    monotonic: Callable[[], float] | None = None
    probe_usb_audio: Callable[[], UsbAudioProbe] | None = None
    count_alsa_capture_cards: Callable[[], tuple[int | None, str]] | None = None
    stop_unit: Callable[[str, float], tuple[bool, str]] | None = None


@dataclass(frozen=True)
class ConfirmationOutcome:
    """Result of running Check 1 and Check 2 on a trial boot."""

    ok: bool
    reason: str
    failed_check: str | None = None
    check1_note: str | None = None
    missing_microphones: int = 0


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


def _systemctl_stop(unit: str, timeout_s: float = DEFAULT_UNIT_STOP_TIMEOUT_S) -> tuple[bool, str]:
    """Stop ``unit`` synchronously via ``systemctl stop`` within ``timeout_s`` seconds."""
    try:
        proc = subprocess.run(
            ["systemctl", "stop", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout_s:g} s"
    except OSError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        return False, detail
    return True, "ok"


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


def _parse_service_directives(unit_text: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    in_service = False
    for raw in unit_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
            continue
        if in_service and "=" in line:
            k, v = line.split("=", 1)
            directives.setdefault(k.strip(), []).append(v.strip())
    return directives


def _resolve_db_owner(db_path: Path) -> tuple[str, str]:
    """Resolve the non-root ``(user, group)`` owning ``db_path`` (F6, matches ``install.py``)."""
    try:
        st = os.lstat(db_path)
    except OSError as exc:
        raise RuntimeError(f"cannot stat database file {db_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"refusing symlink or non-regular database file: {db_path}")
    if st.st_uid == 0:
        raise RuntimeError(
            f"database file {db_path} is owned by root (uid 0); refusing to prune as root"
        )
    try:
        user_name = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user_name = "silvasonic"
    if user_name == "root":
        raise RuntimeError(f"database file {db_path} resolves to user 'root'; refusing")
    try:
        group_name = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group_name = "silvasonic"
    return user_name, group_name


def build_set_aside_prune_cmd(
    *,
    release_dir: Path,
    data_root: Path,
    db_path: Path,
    timeout_start_s: int = _DB_PRUNE_TIMEOUT_START_S,
) -> list[str]:
    """Build a ``systemd-run`` command to prune set-aside DBs as DB owner with ``-I -B`` (F6)."""
    venv_python = release_dir / "venv" / "bin" / "python"
    if not venv_python.is_file():
        raise RuntimeError(f"release venv python missing at {venv_python}")
    user_name, group_name = _resolve_db_owner(db_path)

    unit_file = (
        release_dir
        / "deploy"
        / "native"
        / "stage2"
        / "systemd"
        / "silvasonic-database-migrate.service"
    )
    directives: dict[str, list[str]] = {}
    if unit_file.is_file() and not unit_file.is_symlink():
        directives = _parse_service_directives(unit_file.read_text(encoding="utf-8"))

    prop_args: list[str] = [
        "-p",
        f"User={user_name}",
        "-p",
        f"Group={group_name}",
    ]
    db_dir_str = str(db_path.parent)
    protect_home_override = (
        "read-only" if db_dir_str.startswith(("/home/", "/var/home/", "/root/")) else "yes"
    )
    for key in _TRANSIENT_MIGRATE_PROPERTY_KEYS:
        if key == "ProtectHome":
            val = (
                protect_home_override
                if protect_home_override != "yes"
                else directives.get("ProtectHome", ["yes"])[-1]
            )
            prop_args.extend(["-p", f"ProtectHome={val}"])
        elif key in directives:
            for val in directives[key]:
                prop_args.extend(["-p", f"{key}={val}"])
    if "NoNewPrivileges" not in directives:
        prop_args.extend(["-p", "NoNewPrivileges=yes"])
    if "PrivateTmp" not in directives:
        prop_args.extend(["-p", "PrivateTmp=yes"])
    if "ProtectSystem" not in directives:
        prop_args.extend(["-p", "ProtectSystem=strict"])
    if "PrivateNetwork" not in directives:
        prop_args.extend(["-p", "PrivateNetwork=yes"])
    if "IOWeight" not in directives:
        prop_args.extend(["-p", "IOWeight=50"])
    if "OOMScoreAdjust" not in directives:
        prop_args.extend(["-p", "OOMScoreAdjust=300"])

    prop_args.extend(
        [
            "-p",
            f"ReadWritePaths={db_path.parent}",
            "-p",
            "SyslogIdentifier=silvasonic-database-migrate",
            "-p",
            f"TimeoutStartSec={max(int(timeout_start_s), 1)}s",
        ]
    )

    env_args = [
        "-E",
        "PYTHONUNBUFFERED=1",
        "-E",
        "PYTHONDONTWRITEBYTECODE=1",
        "-E",
        f"SILVASONIC_DATA_ROOT={data_root}",
        "-E",
        "SILVASONIC_DEVELOPMENT_MODE=false",
    ]

    unit_name = f"silvasonic-database-prune-set-aside-{os.getpid()}-{secrets.token_hex(3)}.service"
    return [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--service-type=oneshot",
        f"--unit={unit_name}",
        "--description=Silvasonic Set-Aside Database Pruning",
        *prop_args,
        *env_args,
        "--",
        str(venv_python),
        "-I",
        "-B",
        "-m",
        "silvasonic.core.database.migrate",
        "--prune-set-aside",
        "--database",
        str(db_path),
    ]


def build_default_confirmation_environment(
    *,
    data_dir: Path = Path("/data"),
    identity_dir: Path = Path("/etc/silvasonic"),
    runtime_dir: Path = Path("/run/silvasonic"),
    release_dir: Path = Path("/opt/silvasonic/current"),
    sys_root: Path = Path("/sys"),
    proc_root: Path = Path("/proc"),
    api_health_url: str = "http://127.0.0.1:8000/api/v1/health",
    gateway_url: str = "http://127.0.0.1:80/",
    prune_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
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
        # Check for duplicate labels via blkid if available, naming both media (L8).
        proc = subprocess.run(
            ["blkid", "-o", "export"], capture_output=True, text=True, check=False
        )
        if proc.returncode == 0:
            label_devs: dict[str, list[str]] = {}
            cur_dev: str | None = None
            cur_lbl: str | None = None
            for raw_line in [*proc.stdout.splitlines(), ""]:
                line = raw_line.strip()
                if not line:
                    if cur_lbl in ALL_PARTITION_LABELS:
                        label_devs.setdefault(cur_lbl, []).append(cur_dev or "unknown")
                    cur_dev = None
                    cur_lbl = None
                elif line.startswith("DEVNAME="):
                    cur_dev = line.split("=", 1)[1].strip()
                elif line.startswith("PARTLABEL="):
                    cur_lbl = line.split("=", 1)[1].strip()
            dups = sorted(k for k, devs in label_devs.items() if len(devs) > 1)
            if dups:
                dup_media: set[str] = set()
                for lbl in dups:
                    for dev in label_devs[lbl]:
                        if not dev or dev == "unknown":
                            continue
                        pk = subprocess.run(
                            ["lsblk", "-no", "PKNAME", dev],
                            capture_output=True,
                            text=True,
                            check=False,
                        ).stdout.strip()
                        dup_media.add(pk or dev.removeprefix("/dev/"))
                if dup_media:
                    return (
                        False,
                        f"duplicate partition labels detected ({', '.join(dups)}) "
                        f"on {', '.join(sorted(dup_media))}",
                    )
                return False, f"duplicate partition labels detected: {', '.join(dups)}"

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
            if parts and not parts[0].startswith(("silvasonic-slot-", "silvasonic-hardware-")):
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
        venv_py = release_dir / "venv" / "bin" / "python"
        if not db_path.is_file():
            return
        if not venv_py.is_file():
            raise RuntimeError(f"release venv python missing at {venv_py}")
        cmd = build_set_aside_prune_cmd(
            release_dir=release_dir,
            data_root=data_root,
            db_path=db_path,
        )
        try:
            if prune_runner is not None:
                proc = prune_runner(cmd)
            else:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_DB_PRUNE_TIMEOUT_S,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"set-aside prune execution error: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
            raise RuntimeError(f"set-aside prune failed (rc={proc.returncode}): {detail}")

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
        probe_usb_audio=lambda: probe_usb_audio(sys_root),
        count_alsa_capture_cards=lambda: count_alsa_capture_cards(
            proc_root=proc_root, sys_root=sys_root
        ),
        stop_unit=_systemctl_stop,
    )


def _switched_on_recorders(env: ConfirmationEnvironment) -> list[str]:
    """Return Recorder instances whose unit is switched on (active or failed)."""
    return sorted(
        inst
        for inst in env.list_recorder_instances()
        if env.is_unit_active(f"silvasonic-recorder@{inst}.service")
        or env.unit_status(f"silvasonic-recorder@{inst}.service")[0] == "failed"
    )


def _wait_for_at_least_one_recording(
    *,
    env: ConfirmationEnvironment,
    rc: Any,
    expected_release: str,
    boot_wall_s: float,
    start_monotonic: float,
    recording_timeout_s: float,
) -> tuple[bool, list[str], str]:
    """Wait up to Check 1's timeout for at least one Recorder to record on ``expected_release``."""
    while True:
        instances = sorted(env.list_recorder_instances())
        eff_timeout = compute_recording_timeout_s(
            recording_timeout_s,
            [env.recorder_config_path(inst) for inst in instances],
        )
        recording_instances: list[str] = []
        non_recording: dict[str, str] = {}
        for inst in instances:
            unit = f"silvasonic-recorder@{inst}.service"
            if not env.is_unit_active(unit):
                st_name = env.unit_status(unit)[0]
                non_recording[inst] = f"unit_{st_name}"
                continue
            pid = env.unit_main_pid(unit)
            exe = env.read_proc_exe(pid)
            if not env.exe_in_release(exe, expected_release):
                non_recording[inst] = f"exe_outside_release (pid={pid}, exe={exe!r})"
                continue
            doc, st, err = env.read_and_validate_status(env.recorder_status_path(inst), inst)
            if doc is None or st is None:
                non_recording[inst] = err or "status_invalid"
                continue
            ts_val = float(doc["timestamp"])
            if not (ts_val >= boot_wall_s - 2.0 or st.st_mtime >= boot_wall_s - 2.0):
                non_recording[inst] = "status_stale"
                continue
            ok, rec_reason, _obs = rc.evaluate_recorder_status(
                doc,
                expected_release=expected_release,
                switch_wall_s=boot_wall_s,
                before=None,
            )
            if ok:
                recording_instances.append(inst)
            else:
                non_recording[inst] = rec_reason

        if recording_instances:
            return True, recording_instances, "ok"

        now_m = env.monotonic() if env.monotonic is not None else time.monotonic()
        if now_m >= start_monotonic + eff_timeout:
            if non_recording:
                detail = "; ".join(
                    f"{inst}={reason}" for inst, reason in sorted(non_recording.items())
                )
            else:
                detail = "no recorder instances"
            return False, [], detail
        env.poll_sleep()


#: Recorder standby reasons indicating an unplugged microphone (ADR-0042 §2, lifecycle.rs).
UNPLUGGED_STANDBY_REASONS: frozenset[str] = frozenset({"device_missing", "no_config"})


def is_unplugged_standby_status(
    rc: Any,
    doc: dict[str, Any],
    *,
    expected_release: str | None,
) -> bool:
    """Return True iff ``doc`` is a healthy in-release Recorder in unplugged standby."""
    if expected_release is not None and doc.get("version") != expected_release:
        return False
    pre = rc.capture_pre_switch_state(doc)
    return bool(pre.state == "standby" and pre.reason in UNPLUGGED_STANDBY_REASONS)


def evaluate_missing_microphones_d2(
    *,
    env: ConfirmationEnvironment,
    expected_count: int,
    recording_instances: list[str],
    defects: dict[str, str],
) -> tuple[bool, int, str]:
    """Judge whether fewer recording Recorders than expected is narrow D2 *missing*.

    Returns ``(is_missing_only, missing_count, detail)``.
    """
    if defects:
        detail = "; ".join(f"{inst}={reason}" for inst, reason in sorted(defects.items()))
        return False, 0, detail

    if env.probe_usb_audio is None:
        return False, 0, "USB sysfs probe unavailable"
    usb_probe = env.probe_usb_audio()
    if not usb_probe.readable or usb_probe.audio_device_count is None:
        return False, 0, f"USB sysfs unreadable: {usb_probe.reason}"

    if env.count_alsa_capture_cards is None:
        return False, 0, "ALSA capture probe unavailable"
    alsa_count, alsa_reason = env.count_alsa_capture_cards()
    if alsa_count is None:
        return False, 0, f"ALSA capture devices unreadable: {alsa_reason}"

    usb_count = usb_probe.audio_device_count
    if usb_count > alsa_count:
        return (
            False,
            0,
            f"{usb_count} USB audio device(s) present but only {alsa_count} ALSA capture card(s)",
        )
    present_audio = max(usb_count, alsa_count)
    if len(recording_instances) < present_audio:
        return (
            False,
            0,
            f"only {len(recording_instances)} of {present_audio} present audio device(s) recording",
        )
    if usb_count >= expected_count:
        return False, 0, f"{usb_count} USB audio device(s) present for {expected_count} expected"

    missing = expected_count - len(recording_instances)
    return (
        True,
        missing,
        f"{missing} microphone(s) missing ({len(recording_instances)}/{expected_count})",
    )


def run_confirmation(
    *,
    env: ConfirmationEnvironment,
    expected_release: str,
    expected_schema_head: int | None,
    boot_wall_s: float,
    pre_switch_recorders: dict[str, dict[str, Any]],
    recorders_known: bool | None = None,
    confirm_refused_reason: str | None = None,
    recording_timeout_s: float = DEFAULT_RECORDING_TIMEOUT_S,
    confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
    expected_recording_count: int | None = None,
    repair: bool = False,
    repair_switched_on_before: bool = False,
) -> ConfirmationOutcome:
    """Run Check 1 (recording again or expected count) and Check 2 (station health)."""
    # Both time limits count from the same start moment after local-fs.target (ADR §5.5, F14b).
    now_monotonic = env.monotonic if env.monotonic is not None else time.monotonic
    start_monotonic = now_monotonic()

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

    # Check 1: Recording again (trial boot) or expected recording count (first boot, ADR-0057 §2.6)
    # within 120 s (or Recorder wait + 60 s), counted from start_monotonic (ADR §5.5, F14a).
    rc = load_recorder_check()
    check1_note: str | None = None
    missing_microphones = 0
    defer_repair_recorder_check = False
    if expected_recording_count is not None:
        if expected_recording_count == 0:
            check1_note = "microphones_expected=0; Check 1 skipped"
        else:
            baseline_usb_count: int | None = None
            if env.probe_usb_audio is not None:
                init_usb = env.probe_usb_audio()
                if init_usb.readable and init_usb.audio_device_count is not None:
                    baseline_usb_count = init_usb.audio_device_count
            late_arrival_deadline: float | None = None
            while True:
                instances = sorted(env.list_recorder_instances())
                eff_timeout = compute_recording_timeout_s(
                    recording_timeout_s,
                    [env.recorder_config_path(inst) for inst in instances],
                )
                recording_instances: list[str] = []
                defects: dict[str, str] = {}
                inactive_instances: dict[str, str] = {}
                unplugged_standby: dict[str, str] = {}
                for inst in instances:
                    unit = f"silvasonic-recorder@{inst}.service"
                    if not env.is_unit_active(unit):
                        st_name, st_result = env.unit_status(unit)
                        if st_name == "inactive" and st_result in ("success", ""):
                            inactive_instances[inst] = "unit_inactive"
                        else:
                            defects[inst] = f"unit_{st_name}"
                        continue
                    pid = env.unit_main_pid(unit)
                    exe = env.read_proc_exe(pid)
                    if not env.exe_in_release(exe, expected_release):
                        defects[inst] = f"exe_outside_release (pid={pid}, exe={exe!r})"
                        continue
                    doc, st, err = env.read_and_validate_status(
                        env.recorder_status_path(inst), inst
                    )
                    if doc is None or st is None:
                        defects[inst] = err or "status_invalid"
                        continue
                    ts_val = float(doc["timestamp"])
                    if not (ts_val >= boot_wall_s - 2.0 or st.st_mtime >= boot_wall_s - 2.0):
                        defects[inst] = "status_stale"
                        continue
                    ok, rec_reason, _obs = rc.evaluate_recorder_status(
                        doc,
                        expected_release=expected_release,
                        switch_wall_s=boot_wall_s,
                        before=None,
                    )
                    if ok:
                        recording_instances.append(inst)
                    elif is_unplugged_standby_status(rc, doc, expected_release=expected_release):
                        unplugged_standby[inst] = rec_reason
                    else:
                        defects[inst] = rec_reason

                if len(recording_instances) >= expected_recording_count:
                    check1_note = (
                        f"first-boot: {len(recording_instances)}/{expected_recording_count} "
                        f"Recorders recording ({', '.join(recording_instances)})"
                    )
                    break

                now_m = now_monotonic()
                eff_deadline = (
                    late_arrival_deadline
                    if late_arrival_deadline is not None
                    else start_monotonic + eff_timeout
                )
                if now_m >= eff_deadline:
                    # If a USB audio device arrived during Check 1, grant one bounded grace window
                    # (at most eff_timeout from arrival, capped at 2 * eff_timeout) so plugging in
                    # during the last seconds of Check 1 does not fail immediately.
                    if (
                        late_arrival_deadline is None
                        and baseline_usb_count is not None
                        and env.probe_usb_audio is not None
                    ):
                        cur_usb = env.probe_usb_audio()
                        if (
                            cur_usb.readable
                            and cur_usb.audio_device_count is not None
                            and cur_usb.audio_device_count > baseline_usb_count
                        ):
                            late_arrival_deadline = min(
                                start_monotonic + 2.0 * eff_timeout,
                                now_m + eff_timeout,
                            )
                            baseline_usb_count = cur_usb.audio_device_count
                            env.poll_sleep()
                            continue
                    is_missing, missing_cnt, d2_detail = evaluate_missing_microphones_d2(
                        env=env,
                        expected_count=expected_recording_count,
                        recording_instances=recording_instances,
                        defects=defects,
                    )
                    if is_missing:
                        missing_microphones = missing_cnt
                        rec_list = ", ".join(recording_instances) if recording_instances else "none"
                        check1_note = (
                            f"first-boot: {len(recording_instances)}/{expected_recording_count} "
                            f"Recorders recording ({rec_list}); {missing_cnt} microphone(s) missing"
                        )
                        break
                    detail = d2_detail
                    if not defects and unplugged_standby:
                        standby_detail = "; ".join(
                            f"{inst}={reason}" for inst, reason in sorted(unplugged_standby.items())
                        )
                        if detail == "USB sysfs probe unavailable":
                            detail = standby_detail
                        else:
                            detail = f"{detail}; {standby_detail}"
                    elif not defects and not instances and detail == "USB sysfs probe unavailable":
                        detail = "no recorder instances"
                    return ConfirmationOutcome(
                        ok=False,
                        reason=(
                            f"first-boot check 1 failed: expected {expected_recording_count} "
                            f"recording Recorder(s), found {len(recording_instances)} ({detail})"
                        ),
                        failed_check="check1_recorder",
                    )
                env.poll_sleep()
    else:
        known = recorders_known if recorders_known is not None else bool(pre_switch_recorders)
        if known:
            instances = sorted(pre_switch_recorders.keys())
            if not instances:
                check1_note = "no Recorders were recording before switch; Check 1 skipped"
        else:
            # Not known (guard rebuilt state or older state.json): demand every configured
            # Recorder whose unit is switched on (active or failed).
            switched_on = {
                inst
                for inst in env.list_recorder_instances()
                if env.is_unit_active(f"silvasonic-recorder@{inst}.service")
                or env.unit_status(f"silvasonic-recorder@{inst}.service")[0] == "failed"
            }
            instances = sorted(set(pre_switch_recorders.keys()) | switched_on)
        ordered_instances = sorted(
            (
                (
                    compute_recording_timeout_s(
                        recording_timeout_s, [env.recorder_config_path(inst)]
                    ),
                    inst,
                )
                for inst in instances
            ),
            key=lambda item: (item[0], item[1]),
        )
        for eff_timeout, inst in ordered_instances:
            before_raw = pre_switch_recorders.get(inst)
            before_state = (
                rc.PreSwitchRecorderState(
                    state=before_raw.get("state"),
                    reason=before_raw.get("reason"),
                )
                if isinstance(before_raw, dict)
                else None
            )
            remaining_s = max(0.0, start_monotonic + eff_timeout - now_monotonic())
            ok, rec_reason, _rec_ts, _obs = rc.verify_recorder_after_switch(
                unit=f"silvasonic-recorder@{inst}.service",
                instance_id=inst,
                status_path=env.recorder_status_path(inst),
                expected_release=expected_release,
                before_mtime_ns=0,
                switch_wall_s=boot_wall_s,
                timeout_s=remaining_s,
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

        if repair:
            had_recording_before = any(
                isinstance(v, dict) and v.get("state") == "recording"
                for v in pre_switch_recorders.values()
            )
            if had_recording_before:
                check1_note = "repair: healthy pre-switch Recorder(s) confirmed recording"
            elif repair_switched_on_before or _switched_on_recorders(env):
                any_ok, rec_insts, detail = _wait_for_at_least_one_recording(
                    env=env,
                    rc=rc,
                    expected_release=expected_release,
                    boot_wall_s=boot_wall_s,
                    start_monotonic=start_monotonic,
                    recording_timeout_s=recording_timeout_s,
                )
                if not any_ok:
                    return ConfirmationOutcome(
                        ok=False,
                        reason=f"repair check 1 failed: no Recorder is recording ({detail})",
                        failed_check="check1_no_recorder_recording",
                    )
                check1_note = f"repair: recording active ({', '.join(rec_insts)})"
            else:
                # No instance before and none visible yet; re-check once silvasonic.target is up.
                defer_repair_recorder_check = True
                check1_note = "repair: no Recorder instances before or after; Check 2 decided"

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
        if repair:
            # In a repair trial, only exempt Recorder units absent from the pre-switch
            # recording snapshot (e.g. a second microphone already dead before the switch).
            # Any Recorder that recorded before the switch MUST still fail Check 2 if it
            # enters failed (M1).
            pre_switch_units = {
                f"silvasonic-recorder@{inst}.service" for inst in pre_switch_recorders
            }
            failed_units = [
                u
                for u in failed_units
                if not u.startswith("silvasonic-recorder@") or u in pre_switch_units
            ]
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
            if expected_schema_head is None:
                return ConfirmationOutcome(
                    ok=False,
                    reason=(
                        "expected schema_head for trial slot is unknown; "
                        "refusing to commit without schema check"
                    ),
                    failed_check="schema_version",
                )
            if db_ver != expected_schema_head:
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
                            if defer_repair_recorder_check and _switched_on_recorders(env):
                                any_ok, rec_insts, detail = _wait_for_at_least_one_recording(
                                    env=env,
                                    rc=rc,
                                    expected_release=expected_release,
                                    boot_wall_s=boot_wall_s,
                                    start_monotonic=start_monotonic,
                                    recording_timeout_s=recording_timeout_s,
                                )
                                if not any_ok:
                                    return ConfirmationOutcome(
                                        ok=False,
                                        reason=(
                                            "repair check 1 failed: no Recorder is recording "
                                            f"({detail})"
                                        ),
                                        failed_check="check1_no_recorder_recording",
                                    )
                                check1_note = f"repair: recording active ({', '.join(rec_insts)})"
                            return ConfirmationOutcome(
                                ok=True,
                                reason="ok",
                                check1_note=check1_note,
                                missing_microphones=missing_microphones,
                            )

        if now_monotonic() >= deadline:
            return ConfirmationOutcome(ok=False, reason=last_reason, failed_check=last_check)
        env.poll_sleep()
