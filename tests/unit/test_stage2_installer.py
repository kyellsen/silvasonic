"""Unit tests for Stage 2 ``deploy/native/install.py`` (WP-s11b, R2 & R3).

Runs completely unprivileged and offline against temporary ``--root`` trees,
synthetic Stage 1 / Stage 2 release tarballs built from repo host files and
fixture trees (no dependency on ``scripts/build_release.py``), and fake
``systemctl``, ``udevadm``, ``systemd-tmpfiles``, ``runuser``, and ``caddy``
executables on ``PATH``.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import fcntl
import hashlib
import importlib
import importlib.util
import io
import json
import os
import platform
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
import tracemalloc
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.schema import STATION_APPLICATION_ID
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_NATIVE_DIR = _ROOT / "deploy" / "native"
_INSTALL_SCRIPT = _NATIVE_DIR / "install.py"

# A fake migration that commits first and then hangs: the timeout must leave a busy machine
# enough time to reach the commit, and the hang must outlast the timeout.
_COMMIT_THEN_HANG_TIMEOUT_S = 6.0
_COMMIT_THEN_HANG_SLEEP_S = 60.0

_ARCH_MAP: dict[str, tuple[str, str]] = {
    "aarch64": ("arm64", "aarch64"),
    "arm64": ("arm64", "aarch64"),
    "x86_64": ("amd64", "x86_64"),
    "amd64": ("amd64", "x86_64"),
}

_STAGE2_SERVICE_UNITS: tuple[str, ...] = (
    "silvasonic-database-recover.service",
    "silvasonic-database-migrate.service",
    "silvasonic-controller.service",
    "silvasonic-processor.service",
    "silvasonic-api.service",
    "silvasonic-birdnet.service",
    "silvasonic-bats.service",
    "silvasonic-fleet-agent.service",
    "silvasonic-network-helper.service",
)


# A test here runs the real installer several times: 14 s alone, over 30 s beside a full suite.
pytestmark = pytest.mark.timeout(120)


def _host_arch_pair() -> tuple[str, str]:
    machine = platform.machine().lower()
    return _ARCH_MAP[machine]


def _compress_zstd(raw: bytes) -> bytes:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        out: bytes = stdlib_zstd.compress(raw)
        return out
    zstd_bin = shutil.which("zstd")
    assert zstd_bin is not None, "zstd required on Python <3.14"
    proc = subprocess.run([zstd_bin, "-q", "-c"], input=raw, capture_output=True, check=True)
    return proc.stdout


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_unit_text(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    current: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            continue
        if current is not None and "=" in line:
            key, val = line.split("=", 1)
            sections[current][key.strip()].append(val.strip())
    return sections


def _service_env(unit: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in unit["Service"].get("Environment", []):
        key, val = entry.split("=", 1)
        env[key] = val
    return env


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        h.update(f"D:{rel_dir}\n".encode())
        for name in dirnames:
            p = Path(dirpath) / name
            if p.is_symlink():
                h.update(f"SL:{(Path(rel_dir) / name).as_posix()}->{os.readlink(p)}\n".encode())
        for name in filenames:
            p = Path(dirpath) / name
            rel = (Path(rel_dir) / name).as_posix()
            if p.is_symlink():
                h.update(f"SL:{rel}->{os.readlink(p)}\n".encode())
            else:
                h.update(f"F:{rel}:".encode())
                h.update(hashlib.sha256(p.read_bytes()).digest())
                h.update(b"\n")
    return h.hexdigest()


def _make_fake_recorder_bytes(
    reported_version: str,
    *,
    exit_code: int = 0,
    stderr_msg: str = "",
) -> bytes:
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        f"    if {exit_code} != 0:\n"
        f"        sys.stderr.write({stderr_msg!r} + '\\n')\n"
        f"        sys.exit({exit_code})\n"
        f"    sys.stdout.write('silvasonic-recorder {reported_version}\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    return script.encode("utf-8")


def _make_fake_network_helper_bytes(
    reported_version: str,
    *,
    exit_code: int = 0,
    stderr_msg: str = "",
) -> bytes:
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        f"    if {exit_code} != 0:\n"
        f"        sys.stderr.write({stderr_msg!r} + '\\n')\n"
        f"        sys.exit({exit_code})\n"
        f"    sys.stdout.write('silvasonic-network-helper {reported_version}\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    return script.encode("utf-8")


def _make_fake_venv_python_bytes(
    *,
    fail_import: bool = False,
    import_stderr: str = "ModuleNotFoundError: No module named 'silvasonic.bats'",
    real_site_packages: bool = True,
) -> bytes:
    """Create a fake ``venv/bin/python`` executable that delegates to host Python.

    When ``real_site_packages=True``, adds the release's own ``venv/site-packages``
    to ``sys.path`` so importing the bundled pure-Python stub modules exercises
    real CPython ``-B`` / bytecode behavior.
    """
    if fail_import:
        return (
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.stderr.write({import_stderr!r} + '\\n')\n"
            "sys.exit(1)\n"
        ).encode()

    site_hook = (
        "site_dir = str(Path(__file__).resolve().parent.parent / 'site-packages')\n"
        "if '-c' in args:\n"
        "    c_idx = args.index('-c')\n"
        "    if c_idx + 1 < len(args):\n"
        "        prefix = f'import sys; sys.path.append({site_dir!r})\\n'\n"
        "        args[c_idx + 1] = prefix + args[c_idx + 1]\n"
        if real_site_packages
        else ""
    )
    return (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = list(sys.argv[1:])\n"
        f"{site_hook}"
        f"proc = subprocess.run([{sys.executable!r}, *args], env=dict(os.environ), check=False)\n"
        "sys.exit(proc.returncode)\n"
    ).encode()


def _classify_fixture_kind(rel_path: str) -> str:
    if rel_path.startswith("bin/"):
        return "binary"
    if rel_path.startswith(("venv/", "python/")):
        return "python_env"
    if rel_path.startswith("web/"):
        return "web_bundle"
    if rel_path.startswith(("deploy/native/systemd/", "deploy/native/stage2/systemd/")):
        return "systemd_unit"
    if rel_path.startswith("deploy/native/udev/"):
        return "udev_rule"
    if rel_path.startswith("deploy/native/tmpfiles/"):
        return "tmpfiles_conf"
    if rel_path.startswith(
        (
            "share/config/",
            "deploy/native/sysusers/",
            "deploy/native/stage2/caddy/",
            "deploy/native/stage2/journald/",
            "release.env",
        )
    ):
        return "config"
    if rel_path.startswith("share/openapi"):
        return "contract"
    return "other"


def _build_stage2_tarball(
    tmp_path: Path,
    *,
    version: str = "0.13.0",
    commit: str = "1111111111111111111111111111111111111111",
    stage: int = 2,
    min_schema_version: int | None = 5,
    models: list[dict[str, Any]] | None = None,
    reported_version: str | None = None,
    recorder_exit_code: int = 0,
    venv_fail_import: bool = False,
    venv_python_bytes: bytes | None = None,
    extra_files: dict[str, tuple[bytes, bool]] | None = None,
    exclude_paths: set[str] | None = None,
    web_marker: str = "v1",
    caddyfile_extra: str = "",
    journald_extra: str = "",
    validate_manifest: bool = True,
) -> tuple[Path, str]:
    """Pack a Stage 1 or Stage 2 release tarball directly from fixture trees and repo host files."""
    arch_token, target_arch = _host_arch_pair()
    release_id = f"{version}+{commit[:8]}"
    excluded = exclude_paths or set()

    entries: dict[str, tuple[bytes, bool]] = {
        "bin/silvasonic-recorder": (
            _make_fake_recorder_bytes(
                release_id if reported_version is None else reported_version,
                exit_code=recorder_exit_code,
            ),
            True,
        ),
        "deploy/native/install.py": (b"#!/usr/bin/env python3\n", True),
        "deploy/native/accept_recorder.py": (b"#!/usr/bin/env python3\n", True),
    }

    # Always ship real Stage 1 host files from the repository.
    for subdir in ("systemd", "udev", "tmpfiles", "sysusers"):
        src_dir = _NATIVE_DIR / subdir
        for src in sorted(src_dir.iterdir()):
            if src.is_file():
                rel = f"deploy/native/{subdir}/{src.name}"
                entries[rel] = (src.read_bytes(), False)

    if stage == 2:
        entries["bin/silvasonic-network-helper"] = (
            _make_fake_network_helper_bytes(
                release_id if reported_version is None else reported_version,
            ),
            True,
        )
        # Real Stage 2 units, Caddyfile, caddy drop-in, and journald drop-in.
        for src in sorted((_NATIVE_DIR / "stage2" / "systemd").iterdir()):
            if src.is_file():
                rel = f"deploy/native/stage2/systemd/{src.name}"
                entries[rel] = (src.read_bytes(), False)

        caddyfile_bytes = (_NATIVE_DIR / "stage2" / "caddy" / "Caddyfile").read_bytes()
        if caddyfile_extra:
            caddyfile_bytes += f"\n# {caddyfile_extra}\n".encode()
        entries["deploy/native/stage2/caddy/Caddyfile"] = (caddyfile_bytes, False)
        entries["deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf"] = (
            (_NATIVE_DIR / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf").read_bytes(),
            False,
        )
        journald_bytes = (_NATIVE_DIR / "stage2" / "journald" / "50-silvasonic.conf").read_bytes()
        if journald_extra:
            journald_bytes += f"\n# {journald_extra}\n".encode()
        entries["deploy/native/stage2/journald/50-silvasonic.conf"] = (journald_bytes, False)

        # Fake bundled python/ and venv/ with real pure-Python stub modules to prove -B (B4).
        entries["python/bin/python3"] = (b"#!/bin/sh\nexit 0\n", True)
        entries["venv/pyvenv.cfg"] = (
            f"home = /opt/silvasonic/releases/{release_id}/python/bin\n".encode(),
            False,
        )
        entries["venv/bin/python"] = (
            venv_python_bytes
            if venv_python_bytes is not None
            else _make_fake_venv_python_bytes(fail_import=venv_fail_import),
            True,
        )
        entries["venv/site-packages/silvasonic/__init__.py"] = (b"", False)
        for pkg in ("core", "api", "controller", "processor", "birdnet", "bats"):
            entries[f"venv/site-packages/silvasonic/{pkg}/__init__.py"] = (
                f'"""Stub {pkg} module for release {release_id}."""\n'.encode(),
                False,
            )

        entries["web/index.html"] = (f"<html><body>{web_marker}</body></html>\n".encode(), False)
        entries["share/openapi.yaml"] = (b"openapi: 3.1.0\n", False)
        entries["share/config/defaults.yml"] = (b"station: {}\n", False)
        entries["release.env"] = (f"SILVASONIC_RELEASE_VERSION={release_id}\n".encode(), False)

    for rel, payload in (extra_files or {}).items():
        entries[rel] = payload
    for rel in excluded:
        entries.pop(rel, None)

    artifacts: list[dict[str, Any]] = []
    tar_payloads: list[tuple[str, bytes, int]] = []
    for rel in sorted(entries):
        data, executable = entries[rel]
        artifacts.append(
            {
                "path": rel,
                "kind": _classify_fixture_kind(rel),
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "executable": executable,
            }
        )
        tar_payloads.append((rel, data, 0o755 if executable else 0o644))

    manifest: dict[str, Any] = {
        "contract_version": 1,
        "version": version,
        "commit": commit,
        "built_at": "2026-12-12T15:00:00Z",
        "target_arch": target_arch,
        "target_os": "debian-13",
        "contracts": {
            "recorder-config": "1.0.0",
            "release-manifest": "1.1.0",
            "segment-journal": "1.0.0",
            "service-status": "1.0.0",
        },
        "artifacts": artifacts,
    }
    if stage == 2 and min_schema_version is not None:
        manifest["min_schema_version"] = min_schema_version
    if models is not None:
        manifest["models"] = models

    if validate_manifest:
        # Prove every valid fixture manifest conforms to contracts/release-manifest v1.1.0.
        ReleaseManifest.model_validate(manifest)

    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    tar_payloads.append(("manifest.json", manifest_bytes, 0o644))
    tar_payloads.sort(key=lambda item: item[0])

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel, data, mode in tar_payloads:
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            tf.addfile(info, io.BytesIO(data))

    out_dir = tmp_path / "tarballs"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"silvasonic-{release_id}-linux-{arch_token}.tar.zst"
    tarball_path = out_dir / name
    # Allow multiple distinct builds with the same release_id in different subdirs if needed.
    if tarball_path.exists():
        tarball_path = out_dir / f"{len(list(out_dir.iterdir()))}-{name}"
    tarball_path.write_bytes(_compress_zstd(tar_buf.getvalue()))
    return tarball_path, release_id


def _write_meminfo(root: Path, total_mib: int) -> Path:
    proc_dir = root / "proc"
    proc_dir.mkdir(parents=True, exist_ok=True)
    meminfo = proc_dir / "meminfo"
    meminfo.write_text(
        f"MemTotal:       {total_mib * 1024:8d} kB\n"
        "MemFree:          512000 kB\n"
        "MemAvailable:    1024000 kB\n",
        encoding="utf-8",
    )
    return meminfo


def _install_fake_tools(
    tmp_path: Path,
    *,
    root: Path,
    runtime_rel: str = "run/silvasonic",
    active_units: list[str] | None = None,
    fail_check_units: dict[str, str] | None = None,
    caddy_version_output: str | None = "v2.8.4 h1:synthetic",
    caddy_exit_code: int = 0,
    fail_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
    fail_once_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
) -> tuple[Path, Path, Path]:
    """Install fake host CLI binaries into a private directory."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "tool-calls.jsonl"
    state_file = tmp_path / "systemctl-state.json"

    units_state: dict[str, dict[str, Any]] = {}
    pid_counter = 6000
    for unit in active_units or []:
        pid_counter += 1
        units_state[unit] = {"active": True, "pid": pid_counter}
    state_file.write_text(
        json.dumps(
            {
                "units": units_state,
                "next_pid": pid_counter + 1,
                "fail_modes": fail_check_units or {},
                "fail_cmds": fail_systemctl_cmd or {},
                "fail_once_cmds": fail_once_systemctl_cmd or {},
                "root": str(root),
                "runtime_rel": runtime_rel,
            }
        ),
        encoding="utf-8",
    )

    def _write_exec(name: str, body: str) -> None:
        p = bin_dir / name
        p.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    _write_exec(
        "systemctl",
        f"""
import json, sys, time
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(state_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemctl", "args": args}}) + "\\n")

state = json.loads(state_file.read_text(encoding="utf-8"))
cmd_key = " ".join(args)
if cmd_key in state.get("fail_once_cmds", {{}}):
    rc, msg = state["fail_once_cmds"].pop(cmd_key)
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.stderr.write(msg + "\\n")
    sys.exit(rc)
if cmd_key in state["fail_cmds"]:
    rc, msg = state["fail_cmds"][cmd_key]
    sys.stderr.write(msg + "\\n")
    sys.exit(rc)

root = Path(state["root"])
runtime_dir = root / state["runtime_rel"]
units = state["units"]

if args and args[0] == "list-units":
    wanted_states = None
    for a in args[1:]:
        if a.startswith("--state="):
            wanted_states = set(a.split("=", 1)[1].split(","))
    for name in sorted(units):
        if not name.startswith("silvasonic-recorder@"):
            continue
        u_state = units[name].get("state")
        if u_state is None:
            u_state = "active" if units[name].get("active") else "inactive"
        if wanted_states is None or u_state in wanted_states:
            sub = "auto-restart" if u_state == "activating" else "running"
            print(f"{{name}} loaded {{u_state}} {{sub}} Silvasonic Recorder")
    sys.exit(0)

if args and args[0] == "is-active":
    unit = args[-1]
    seq_map = state.get("unit_is_active_sequence", {{}})
    seq_key = None
    if unit in seq_map and seq_map[unit]:
        seq_key = unit
    else:
        for k in seq_map:
            if unit.startswith(k) and seq_map[k]:
                seq_key = k
                break
    if seq_key is not None:
        st_val = seq_map[seq_key].pop(0) if len(seq_map[seq_key]) > 1 else seq_map[seq_key][0]
        state_file.write_text(json.dumps(state), encoding="utf-8")
        print(st_val)
        sys.exit(0 if st_val == "active" else 3)
    if unit in units and units[unit].get("state"):
        st_val = str(units[unit]["state"])
        print(st_val)
        sys.exit(0 if st_val == "active" else 3)
    if unit in units and units[unit].get("active"):
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)

if args and args[0] == "show":
    unit = args[-1]
    pid = units.get(unit, {{}}).get("pid", 0)
    print(str(pid) if ("-p" in args and "MainPID" in args) else f"MainPID={{pid}}")
    sys.exit(0)

if args and args[0] == "restart":
    unit = args[-1]
    if unit.startswith("silvasonic-recorder@"):
        current_link = root / "opt" / "silvasonic" / "current"
        release_dir = current_link.resolve()
        release_id = release_dir.name
        instance_id = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")

        pid = state["next_pid"]
        state["next_pid"] = pid + 1
        units.setdefault(unit, {{}})["active"] = True
        units[unit]["pid"] = pid
        fail_mode = state["fail_modes"].pop(unit, None)
        state_file.write_text(json.dumps(state), encoding="utf-8")

        proc_dir = root / "proc" / str(pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        exe_link = proc_dir / "exe"
        if exe_link.exists() or exe_link.is_symlink():
            exe_link.unlink()
        if fail_mode == "wrong_exe":
            exe_link.symlink_to("/usr/local/bin/other-binary")
        else:
            exe_link.symlink_to(release_dir / "bin" / "silvasonic-recorder")

        if fail_mode != "stale_status":
            import datetime as _dt

            status_dir = runtime_dir / instance_id
            status_dir.mkdir(parents=True, exist_ok=True)
            status_file = status_dir / "status.json"
            time.sleep(0.02)
            now_ts = time.time()
            reported = "0.0.0+wrongver" if fail_mode == "wrong_version" else release_id
            if isinstance(fail_mode, str) and fail_mode.startswith("standby:"):
                sb_reason = fail_mode.split(":", 1)[1]
                rec_payload = {{
                    "state": "standby",
                    "reason": sb_reason,
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 0,
                }}
                act_label = "standby"
            elif fail_mode == "no_segment":
                rec_payload = {{
                    "state": "recording",
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 0,
                }}
                act_label = "recording"
            elif fail_mode == "stale_segment":
                old_dt = _dt.datetime.fromtimestamp(now_ts - 60.0, tz=_dt.UTC)
                rec_payload = {{
                    "state": "recording",
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 1,
                    "last_segment_at": old_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                }}
                act_label = "recording"
            elif isinstance(fail_mode, str) and fail_mode.startswith("delayed_segment:"):
                delay_s = float(fail_mode.split(":", 1)[1])
                rec_payload = {{
                    "state": "recording",
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 0,
                }}
                act_label = "recording"
                import subprocess as _sp

                _upd_code = (
                    "import datetime, json, sys, time; from pathlib import Path; "
                    "time.sleep(float(sys.argv[1])); p = Path(sys.argv[2]); "
                    "doc = json.loads(p.read_text(encoding='utf-8')); "
                    "now = time.time(); doc['timestamp'] = now; "
                    "doc['recorder']['segments_promoted'] = 1; "
                    "doc['recorder']['last_segment_at'] = "
                    "datetime.datetime.fromtimestamp(now, tz=datetime.UTC)"
                    ".strftime('%Y-%m-%dT%H:%M:%S.%fZ'); "
                    "tmp = p.with_suffix('.tmp'); "
                    "tmp.write_text(json.dumps(doc), encoding='utf-8'); "
                    "tmp.replace(p)"
                )
                status_file.write_text(
                    json.dumps({{
                        "contract_version": 1,
                        "service": "recorder",
                        "instance_id": instance_id,
                        "timestamp": now_ts,
                        "health": {{"status": "ok", "live": True, "components": {{}}}},
                        "activity": act_label,
                        "meta": {{}},
                        "interval_s": 10.0,
                        "version": reported,
                        "recorder": rec_payload,
                    }}),
                    encoding="utf-8",
                )
                _sp.Popen(
                    [sys.executable, "-c", _upd_code, str(delay_s), str(status_file)],
                    stdin=_sp.DEVNULL,
                    stdout=_sp.DEVNULL,
                    stderr=_sp.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                )
                sys.exit(0)
            else:
                seg_dt = _dt.datetime.fromtimestamp(now_ts, tz=_dt.UTC)
                rec_payload = {{
                    "state": "recording",
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 1,
                    "last_segment_at": seg_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                }}
                act_label = "recording"
            status_file.write_text(
                json.dumps({{
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": instance_id,
                    "timestamp": now_ts,
                    "health": {{"status": "ok", "live": True, "components": {{}}}},
                    "activity": act_label,
                    "meta": {{}},
                    "interval_s": 10.0,
                    "version": reported,
                    "recorder": rec_payload,
                }}),
                encoding="utf-8",
            )
    else:
        if unit == "silvasonic-database-recover.service":
            current_link = root / "opt" / "silvasonic" / "current"
            if current_link.exists():
                cur_dir = current_link.resolve()
                venv_py = cur_dir / "venv" / "bin" / "python"
                env_file = root / "etc" / "silvasonic" / "station.env"
                data_root_val = "/var/lib/silvasonic"
                if env_file.is_file():
                    for ln in env_file.read_text(encoding="utf-8").splitlines():
                        if ln.startswith("SILVASONIC_DATA_ROOT="):
                            data_root_val = ln.split("=", 1)[1].strip()
                db_file = root / data_root_val.lstrip("/") / "database" / "silvasonic.db"
                if (
                    db_file.is_file()
                    and venv_py.is_file()
                    and b"silvasonic.core.database.recover" in venv_py.read_bytes()
                ):
                    import os as _os
                    import subprocess as _sp

                    rec_env = dict(_os.environ)
                    for _drop in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
                        rec_env.pop(_drop, None)
                    rec_env["SILVASONIC_RELEASE_VERSION"] = cur_dir.name
                    proc = _sp.run(
                        [
                            str(venv_py),
                            "-I",
                            "-B",
                            "-m",
                            "silvasonic.core.database.recover",
                            "--database",
                            str(db_file),
                        ],
                        env=rec_env,
                        check=False,
                    )
                    if proc.returncode != 0:
                        units.setdefault(unit, {{}})["active"] = False
                        units[unit]["state"] = "failed"
                        state_file.write_text(json.dumps(state), encoding="utf-8")
                        sys.exit(proc.returncode)
        units.setdefault(unit, {{}})["active"] = True
        units[unit].pop("state", None)
        if unit == "silvasonic.target":
            for svc in (
                "silvasonic-controller.service",
                "silvasonic-processor.service",
                "silvasonic-api.service",
                "silvasonic-birdnet.service",
                "silvasonic-bats.service",
            ):
                units.setdefault(svc, {{}})["active"] = True
                units[svc].pop("state", None)
            post_states = state.pop("post_target_unit_states", None)
            if isinstance(post_states, dict):
                for s_unit, s_val in post_states.items():
                    units.setdefault(s_unit, {{}})["state"] = s_val
                    units[s_unit]["active"] = s_val == "active"
        state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args and args[0] == "start":
    unit = args[-1]
    units.setdefault(unit, {{}})["active"] = True
    units[unit].pop("state", None)
    if unit == "silvasonic.target":
        for svc in (
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
        ):
            units.setdefault(svc, {{}})["active"] = True
            units[svc].pop("state", None)
        post_states = state.pop("post_target_unit_states", None)
        if isinstance(post_states, dict):
            for s_unit, s_val in post_states.items():
                units.setdefault(s_unit, {{}})["state"] = s_val
                units[s_unit]["active"] = s_val == "active"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args and args[0] == "stop":
    fail_stop_pfxs = state.get("fail_stop_prefixes", [])
    for unit in args[1:]:
        if any(unit.startswith(pfx) for pfx in fail_stop_pfxs):
            sys.stderr.write(f"Failed to stop {{unit}}: unit refused to stop\\n")
            sys.exit(1)
        if unit in units:
            units[unit]["active"] = False
            units[unit].pop("state", None)
        if unit == "silvasonic.target":
            for svc in (
                "silvasonic-controller.service",
                "silvasonic-processor.service",
                "silvasonic-api.service",
                "silvasonic-birdnet.service",
                "silvasonic-bats.service",
            ):
                if svc in units:
                    units[svc]["active"] = False
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

sys.exit(0)
""",
    )

    for simple_tool in ("udevadm", "systemd-sysusers"):
        _write_exec(
            simple_tool,
            f"""
import json, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": {simple_tool!r}, "args": sys.argv[1:]}}) + "\\n")
sys.exit(0)
""",
        )

    _write_exec(
        "systemd-tmpfiles",
        f"""
import json, os, sys
from pathlib import Path

root = Path({str(root)!r})
log_file = Path({str(log_file)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemd-tmpfiles", "args": sys.argv[1:]}}) + "\\n")
for arg in sys.argv[1:]:
    if arg.startswith("-"):
        continue
    conf = Path(arg)
    if not conf.is_file():
        continue
    for raw in conf.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if parts[0] == "d" and len(parts) >= 5:
            target = root / parts[1].lstrip("/")
            existed = target.exists()
            target.mkdir(parents=True, exist_ok=True)
            mode_str = parts[2]
            if mode_str.startswith(":"):
                if not existed:
                    os.chmod(target, int(mode_str[1:], 8))
            elif mode_str != "-":
                os.chmod(target, int(mode_str, 8))
sys.exit(0)
""",
    )

    _write_exec(
        "runuser",
        f"""
import json, subprocess, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "runuser", "args": args}}) + "\\n")
if "--" not in args:
    sys.exit(2)
cmd = args[args.index("--") + 1 :]
proc = subprocess.run(cmd, check=False)
sys.exit(proc.returncode)
""",
    )

    _write_exec(
        "systemd-run",
        f"""
import json, os, subprocess, sys, time
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(state_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemd-run", "args": args}}) + "\\n")
state = json.loads(state_file.read_text(encoding="utf-8"))
unit_arg = None
for a in args:
    if a.startswith("--unit="):
        unit_arg = a.split("=", 1)[1]
        break
for key, sleep_s in list(state.get("sleep_systemd_run", {{}}).items()):
    if any(key in a for a in args):
        if unit_arg:
            state["units"].setdefault(unit_arg, {{}})["active"] = True
            state_file.write_text(json.dumps(state), encoding="utf-8")
        time.sleep(float(sleep_s))
        sys.exit(0)
for key, val in list(state.get("fail_systemd_run", {{}}).items()):
    if any(key in a for a in args):
        rc, msg = val
        sys.stderr.write(msg + "\\n")
        sys.exit(rc)
if "--" not in args:
    sys.exit(2)
sep = args.index("--")
opts = args[:sep]
cmd = args[sep + 1 :]
child_env = dict(os.environ)
i = 0
while i < len(opts):
    tok = opts[i]
    if tok in ("-E", "--setenv") and i + 1 < len(opts):
        kv = opts[i + 1]
        if "=" in kv:
            k, v = kv.split("=", 1)
            child_env[k] = v
        i += 2
        continue
    if tok.startswith("--setenv="):
        kv = tok.split("=", 1)[1]
        if "=" in kv:
            k, v = kv.split("=", 1)
            child_env[k] = v
    elif tok in ("-p", "--property") and i + 1 < len(opts):
        prop = opts[i + 1]
        if prop.startswith("Environment=") and "=" in prop[len("Environment=") :]:
            k, v = prop[len("Environment=") :].split("=", 1)
            child_env[k] = v
        i += 2
        continue
    i += 1
proc = subprocess.run(cmd, env=child_env, check=False)
if state.get("post_exec_unlink_backups"):
    data_root_val = child_env.get("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
    db_dir = Path(state["root"]) / data_root_val.lstrip("/") / "database"
    for bp in db_dir.glob("silvasonic.db.pre-migration-*"):
        bp.unlink()
for key, sleep_s in list(state.get("post_exec_sleep_systemd_run", {{}}).items()):
    if any(key in a for a in args):
        if unit_arg:
            state["units"].setdefault(unit_arg, {{}})["active"] = True
            state_file.write_text(json.dumps(state), encoding="utf-8")
        time.sleep(float(sleep_s))
        break
sys.exit(proc.returncode)
""",
    )

    if caddy_version_output is not None:
        caddy_body = f"""#!{sys.executable}
import json, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "caddy", "args": sys.argv[1:]}}) + "\\n")
if {caddy_exit_code} != 0:
    sys.stderr.write({caddy_version_output!r} + "\\n")
    sys.exit({caddy_exit_code})
sys.stdout.write({caddy_version_output!r} + "\\n")
sys.exit(0)
"""
        root_caddy = root / "usr" / "bin" / "caddy"
        root_caddy.parent.mkdir(parents=True, exist_ok=True)
        root_caddy.write_text(caddy_body, encoding="utf-8")
        root_caddy.chmod(root_caddy.stat().st_mode | stat.S_IEXEC)

    return bin_dir, log_file, state_file


def _run_installer_raw(
    bin_dir: Path,
    argv: list[str],
    *,
    isolated_path: bool = False,
    script: Path = _INSTALL_SCRIPT,
) -> subprocess.CompletedProcess[str]:
    path_val = (
        str(bin_dir) if isolated_path else f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    )
    env = {**os.environ, "PATH": path_val}
    return subprocess.run(
        [sys.executable, str(script), *argv],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _run_installer(
    bin_dir: Path,
    argv: list[str],
    *,
    isolated_path: bool = False,
    script: Path = _INSTALL_SCRIPT,
) -> tuple[int, dict[str, Any]]:
    proc = _run_installer_raw(bin_dir, argv, isolated_path=isolated_path, script=script)
    raw = proc.stdout.strip()
    assert raw, f"expected JSON on stdout, got stderr={proc.stderr!r}"
    return proc.returncode, json.loads(raw)


def _read_calls(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


def _setup_station_root(
    tmp_path: Path,
    *,
    data_root: str = "/var/lib/silvasonic",
    mem_mib: int = 4096,
    with_gateway_env: bool = True,
) -> tuple[Path, Path]:
    root = tmp_path / "root"
    root.mkdir()
    data_dir = root / data_root.lstrip("/")
    (data_dir / "recorder").mkdir(parents=True)
    (data_dir / "recorder" / "sample.flac").write_bytes(b"precious-audio")
    _write_meminfo(root, mem_mib)
    if with_gateway_env:
        gw_env = root / "etc" / "silvasonic" / "gateway.env"
        gw_env.parent.mkdir(parents=True, exist_ok=True)
        gw_env.write_text(
            "SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$fakefixturehash\n",
            encoding="utf-8",
        )
        gw_env.chmod(0o600)
    return root, data_dir


def _init_station_env(
    bin_dir: Path,
    root: Path,
    *,
    data_root: str = "/var/lib/silvasonic",
    runtime_path: str = "/run/silvasonic",
) -> None:
    code, out = _run_installer(
        bin_dir,
        [
            "--root",
            str(root),
            "init-env",
            "--data-root",
            data_root,
            "--runtime-path",
            runtime_path,
        ],
    )
    assert code == 0, out


@pytest.mark.unit
class TestStage2DetectionAndPreflightRefusals:
    """D-A stage detection, B1 Stage 1 isolation, and B2 pre-flight refusals."""

    def test_stage_detection_follows_rule_da_strictly(self) -> None:
        inst = _load_module("silvasonic_install_da", _INSTALL_SCRIPT)
        stage1_manifest = {
            "artifacts": [
                {"path": "bin/silvasonic-recorder", "kind": "binary"},
                {
                    "path": "deploy/native/systemd/silvasonic-recorder@.service",
                    "kind": "systemd_unit",
                },
            ]
        }
        stage2_manifest = {
            "artifacts": [
                {"path": "bin/silvasonic-recorder", "kind": "binary"},
                {"path": "venv/bin/python", "kind": "python_env"},
            ]
        }
        assert inst.is_stage2_manifest(stage1_manifest) is False
        assert inst.is_stage2_manifest(stage2_manifest) is True

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("v2.6.2", (2, 6, 2)),
            ("v2.8.0", (2, 8, 0)),
            ("2.10.0 h1:abc123def456==", (2, 10, 0)),
            ("v2.8.4 h1:q3pe0wpBj1OcHFZ3n=\n", (2, 8, 4)),
        ],
    )
    def test_parse_caddy_version_valid_inputs(
        self, raw: str, expected: tuple[int, int, int]
    ) -> None:
        inst = _load_module("silvasonic_install_caddy_ok", _INSTALL_SCRIPT)
        assert inst.parse_caddy_version(raw) == expected

    @pytest.mark.parametrize(
        "garbage",
        ["", "   ", "caddy: command not found", "v2", "v2.x.0", "not-a-version h1:abc"],
    )
    def test_parse_caddy_version_rejects_garbage(self, garbage: str) -> None:
        inst = _load_module("silvasonic_install_caddy_bad", _INSTALL_SCRIPT)
        with pytest.raises(ValueError):
            inst.parse_caddy_version(garbage)

    @pytest.mark.parametrize(
        ("label", "caddy_out"),
        [
            ("missing_caddy", None),
            ("caddy_2_6_1", "v2.6.1 h1:old"),
            ("caddy_garbage", "not-a-version"),
        ],
    )
    def test_stage2_refuses_missing_old_or_garbage_caddy_before_any_change(
        self, tmp_path: Path, label: str, caddy_out: str | None
    ) -> None:
        _ = label
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, caddy_version_output=caddy_out)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        before = _tree_digest(root)

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb)],
            isolated_path=(caddy_out is None),
        )
        assert code == 3, out
        assert out["ok"] is False
        assert "caddy" in out["error"].lower()
        assert _tree_digest(root) == before

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2.6.2", (2, 6, 2)),
            ("v2.6.2-13+deb13u1", (2, 6, 2)),
            ("2.6.2+dfsg1-1 h1:debian", (2, 6, 2)),
            ("v2.7.6 h1:abc", (2, 7, 6)),
            ("v2.8.0", (2, 8, 0)),
            ("v2.10.2 h1:current==", (2, 10, 2)),
            ("v2.6.1", (2, 6, 1)),
        ],
    )
    def test_c1_parse_caddy_version_covers_floor_debian_suffix_and_current(
        self, raw: str, expected: tuple[int, int, int]
    ) -> None:
        """C1: parse 2.6.1, 2.6.2, 2.7.6, 2.8.0, current, and Debian-suffixed outputs."""
        inst = _load_module("silvasonic_install_c1_parse", _INSTALL_SCRIPT)
        assert inst.parse_caddy_version(raw) == expected

    def test_r2_l4_parse_caddy_version_accepts_debian_tilde_revision_refuses_prerelease_tilde(
        self,
    ) -> None:
        """Review 2 L4: Debian revision tilde (2.6.2-1~bpo12+1) parses; 2.6.2~rc1 stays refused."""
        inst = _load_module("silvasonic_install_r2_l4", _INSTALL_SCRIPT)
        assert inst.parse_caddy_version("2.6.2-1~bpo12+1") == (2, 6, 2)
        assert inst.parse_caddy_version("2.6.2+dfsg1-1~deb12u1 h1:abc") == (2, 6, 2)
        for prerelease in ("2.6.2~rc1", "v2.6.2~beta.1"):
            with pytest.raises(ValueError):
                inst.parse_caddy_version(prerelease)

    @pytest.mark.parametrize(
        ("version_out", "expected_directive"),
        [
            ("v2.6.2 h1:debian", "basicauth"),
            ("2.6.2-13+deb13u1", "basicauth"),
            ("2.6.2+dfsg1-1 h1:debian", "basicauth"),
            ("v2.7.6 h1:mid", "basicauth"),
            ("v2.8.0 h1:new", "basic_auth"),
            ("v2.10.2 h1:current", "basic_auth"),
        ],
    )
    def test_c1_stage2_renders_caddy_auth_directive_by_version(
        self, tmp_path: Path, version_out: str, expected_directive: str
    ) -> None:
        """C1: Caddy 2.6.2..2.7.x gets basicauth; Caddy >= 2.8.0 gets basic_auth."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, caddy_version_output=None)
        caddy_bin = root / "usr" / "bin" / "caddy"
        caddy_bin.parent.mkdir(parents=True, exist_ok=True)
        caddy_bin.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write({version_out!r} + '\\n')\n",
            encoding="utf-8",
        )
        caddy_bin.chmod(0o755)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb)],
            isolated_path=True,
        )
        assert code == 0, out
        rendered = (root / "etc" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        active_lines = [
            ln.strip()
            for ln in rendered.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        other_directive = "basic_auth" if expected_directive == "basicauth" else "basicauth"
        assert any(ln.startswith(f"{expected_directive} ") for ln in active_lines), active_lines
        assert not any(ln.startswith(f"{other_directive} ") for ln in active_lines), active_lines

    def test_c1_refuses_caddy_2_6_1_quoting_found_and_minimum_and_garbage_first_line(
        self, tmp_path: Path
    ) -> None:
        """C1: < 2.6.2 refuses naming found & minimum; garbage refuses quoting first line only."""
        c_old = tmp_path / "old_261"
        c_old.mkdir()
        root_old, _ = _setup_station_root(c_old)
        bin_old, _, _ = _install_fake_tools(c_old, root=root_old, caddy_version_output=None)
        caddy_old = root_old / "usr" / "bin" / "caddy"
        caddy_old.parent.mkdir(parents=True, exist_ok=True)
        caddy_old.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.6.1 h1:tooold\\n')\n",
            encoding="utf-8",
        )
        caddy_old.chmod(0o755)
        _init_station_env(bin_old, root_old)
        tb_old, _ = _build_stage2_tarball(c_old, stage=2)
        before_old = _tree_digest(root_old)

        rc_old, out_old = _run_installer(
            bin_old,
            ["--root", str(root_old), "install", "--skip-models", str(tb_old)],
            isolated_path=True,
        )
        assert rc_old == 3, out_old
        assert "2.6.1" in out_old["error"] and "2.6.2" in out_old["error"], out_old
        assert _tree_digest(root_old) == before_old

        c_bad = tmp_path / "garbage_multiline"
        c_bad.mkdir()
        root_bad, _ = _setup_station_root(c_bad)
        bin_bad, _, _ = _install_fake_tools(c_bad, root=root_bad, caddy_version_output=None)
        caddy_bad = root_bad / "usr" / "bin" / "caddy"
        caddy_bad.parent.mkdir(parents=True, exist_ok=True)
        caddy_bad.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stdout.write('unparsable-first-line-token\\nsecond-line-extra-detail\\n')\n",
            encoding="utf-8",
        )
        caddy_bad.chmod(0o755)
        _init_station_env(bin_bad, root_bad)
        tb_bad, _ = _build_stage2_tarball(c_bad, stage=2)
        before_bad = _tree_digest(root_bad)

        rc_bad, out_bad = _run_installer(
            bin_bad,
            ["--root", str(root_bad), "install", "--skip-models", str(tb_bad)],
            isolated_path=True,
        )
        assert rc_bad == 3, out_bad
        assert "unparsable-first-line-token" in out_bad["error"], out_bad
        assert "second-line-extra-detail" not in out_bad["error"], out_bad
        assert _tree_digest(root_bad) == before_bad

    def test_c2_probed_caddy_binary_matches_dropin_execstart_and_ignores_path_decoy(
        self, tmp_path: Path
    ) -> None:
        """C2 (L2): probe uses the exact binary named by caddy drop-in ExecStart=, never PATH."""
        inst = _load_module("silvasonic_install_c2", _INSTALL_SCRIPT)
        dropin_text = (
            _NATIVE_DIR / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf"
        ).read_text(encoding="utf-8")
        dropin_exec_lines = [
            ln.split("=", 1)[1].strip()
            for ln in dropin_text.splitlines()
            if ln.strip().startswith("ExecStart=") and ln.split("=", 1)[1].strip()
        ]
        assert dropin_exec_lines, "shipped caddy drop-in must declare a non-empty ExecStart="
        expected_binary = dropin_exec_lines[-1].split()[0]
        assert inst._caddy_binary_from_dropin(dropin_text) == expected_binary

        # Case 1: newer caddy (2.10.2) on PATH must NOT mask an older 2.6.1 at /usr/bin/caddy.
        c1 = tmp_path / "path_decoy"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin1, _, _ = _install_fake_tools(
            c1, root=root1, caddy_version_output="v2.10.2 h1:pathdecoy"
        )
        # Put a newer decoy directly on PATH (bin1/caddy) and old 2.6.1 at <root>/usr/bin/caddy.
        decoy = bin1 / "caddy"
        decoy.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.10.2 h1:pathdecoy\\n')\n",
            encoding="utf-8",
        )
        decoy.chmod(0o755)
        real_target = root1 / expected_binary.lstrip("/")
        real_target.parent.mkdir(parents=True, exist_ok=True)
        real_target.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.6.1 h1:oldreal\\n')\n",
            encoding="utf-8",
        )
        real_target.chmod(0o755)
        _init_station_env(bin1, root1)
        tb1, _ = _build_stage2_tarball(c1, stage=2)
        rc1, out1 = _run_installer(
            bin1, ["--root", str(root1), "install", "--skip-models", str(tb1)]
        )
        assert rc1 == 3, out1
        assert "2.6.1" in out1["error"], out1

        # Case 2: if the drop-in ExecStart= points to /usr/local/bin/caddy, probing /usr/bin/caddy
        # alone must fail because the probe follows the drop-in's binary path.
        c2 = tmp_path / "custom_dropin_bin"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        bin2, _, _ = _install_fake_tools(c2, root=root2, caddy_version_output=None)
        usr_bin_caddy = root2 / "usr" / "bin" / "caddy"
        usr_bin_caddy.parent.mkdir(parents=True, exist_ok=True)
        usr_bin_caddy.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.10.2 h1:wrongpath\\n')\n",
            encoding="utf-8",
        )
        usr_bin_caddy.chmod(0o755)
        _init_station_env(bin2, root2)
        custom_dropin = dropin_text.replace(
            f"ExecStart={expected_binary} ",
            "ExecStart=/usr/local/bin/caddy ",
        ).encode("utf-8")
        dropin_rel = "deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf"
        tb2, _ = _build_stage2_tarball(
            c2,
            stage=2,
            extra_files={dropin_rel: (custom_dropin, False)},
        )
        rc2, out2 = _run_installer(
            bin2,
            ["--root", str(root2), "install", "--skip-models", str(tb2)],
            isolated_path=True,
        )
        assert rc2 == 3, out2
        assert "/usr/local/bin/caddy" in out2["error"], out2

        # Once /usr/local/bin/caddy exists under root, the same tarball installs and renders.
        local_caddy = root2 / "usr" / "local" / "bin" / "caddy"
        local_caddy.parent.mkdir(parents=True, exist_ok=True)
        local_caddy.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.6.2 h1:localbin\\n')\n",
            encoding="utf-8",
        )
        local_caddy.chmod(0o755)
        rc2_ok, out2_ok = _run_installer(
            bin2,
            ["--root", str(root2), "install", "--skip-models", str(tb2)],
            isolated_path=True,
        )
        assert rc2_ok == 0, out2_ok
        caddy_text = (root2 / "etc" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        assert "basicauth /* {" in caddy_text

    def test_r2_l3_caddy_probe_honors_effective_dropin_merge_order_including_host_dropins(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L3: probe follows effective systemd drop-in merge order by filename."""
        # Case 1: /etc/systemd/system/caddy.service.d/zz-local.conf overrides silvasonic.conf.
        c1 = tmp_path / "etc_override"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin1, _, _ = _install_fake_tools(c1, root=root1, caddy_version_output="v2.10.2 h1:distro")
        opt_x = root1 / "opt" / "x" / "caddy"
        opt_x.parent.mkdir(parents=True, exist_ok=True)
        opt_x.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.6.1 h1:oldlocal\\n')\n",
            encoding="utf-8",
        )
        opt_x.chmod(0o755)
        zz_etc = root1 / "etc" / "systemd" / "system" / "caddy.service.d" / "zz-local.conf"
        zz_etc.parent.mkdir(parents=True, exist_ok=True)
        zz_etc.write_text(
            "[Service]\nExecStart=\nExecStart=/opt/x/caddy run --config /etc/caddy/Caddyfile\n",
            encoding="utf-8",
        )
        _init_station_env(bin1, root1)
        tb1, _ = _build_stage2_tarball(c1, stage=2)
        before1 = _tree_digest(root1)

        rc1, out1 = _run_installer(
            bin1, ["--root", str(root1), "install", "--skip-models", str(tb1)]
        )
        assert rc1 == 3, out1
        assert "/opt/x/caddy" in out1["error"] and "2.6.1" in out1["error"], out1
        assert _tree_digest(root1) == before1

        # Case 2: /run/systemd/system/caddy.service.d/zz-runtime.conf sorts after silvasonic.conf
        # and selects a 2.6.2 binary -> installer renders basicauth (not basic_auth).
        c2 = tmp_path / "run_override"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        bin2, _, _ = _install_fake_tools(c2, root=root2, caddy_version_output="v2.10.2 h1:distro")
        opt_y = root2 / "opt" / "y" / "caddy"
        opt_y.parent.mkdir(parents=True, exist_ok=True)
        opt_y.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('v2.6.2 h1:runbin\\n')\n",
            encoding="utf-8",
        )
        opt_y.chmod(0o755)
        zz_run = root2 / "run" / "systemd" / "system" / "caddy.service.d" / "zz-runtime.conf"
        zz_run.parent.mkdir(parents=True, exist_ok=True)
        zz_run.write_text(
            "[Service]\nExecStart=\nExecStart=/opt/y/caddy run --config /etc/caddy/Caddyfile\n",
            encoding="utf-8",
        )
        # Also place 00-before.conf sorting BEFORE silvasonic.conf -> must NOT win over silvasonic.
        early_etc = root2 / "etc" / "systemd" / "system" / "caddy.service.d" / "00-before.conf"
        early_etc.parent.mkdir(parents=True, exist_ok=True)
        early_etc.write_text(
            "[Service]\nExecStart=\nExecStart=/opt/missing/caddy run\n",
            encoding="utf-8",
        )
        _init_station_env(bin2, root2)
        tb2, _ = _build_stage2_tarball(c2, stage=2)

        rc2, out2 = _run_installer(
            bin2, ["--root", str(root2), "install", "--skip-models", str(tb2)]
        )
        assert rc2 == 0, out2
        caddy_text2 = (root2 / "etc" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        assert "basicauth /* {" in caddy_text2

        # Case 3: 00-before.conf alone (without zz-runtime.conf) is overridden by silvasonic.conf.
        zz_run.unlink()
        rc3, out3 = _run_installer(
            bin2, ["--root", str(root2), "install", "--skip-models", str(tb2)]
        )
        assert rc3 == 0, out3
        caddy_text3 = (root2 / "etc" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        assert "basic_auth /* {" in caddy_text3

    def test_stage1_install_never_checks_caddy_or_touches_stage2_files(
        self, tmp_path: Path
    ) -> None:
        """B1: Stage 1 release succeeds even with no caddy binary and writes zero Stage 2 files."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, caddy_version_output=None)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=1)

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", str(tb)],
            isolated_path=True,
        )
        assert code == 0, out
        assert not (root / "etc" / "caddy" / "Caddyfile").exists()
        assert not (root / "etc" / "systemd" / "system" / "silvasonic.target").exists()
        assert not (root / "etc" / "systemd" / "journald.conf.d" / "50-silvasonic.conf").exists()
        assert not (root / "etc" / "silvasonic" / "credentials" / "encryption-key").exists()
        calls = _read_calls(log_file)
        assert not any(c["tool"] == "caddy" for c in calls)
        assert not any(c["tool"] == "systemctl" and "silvasonic.target" in c["args"] for c in calls)

    @pytest.mark.parametrize("running_svc", ["api", "controller"])
    def test_stage2_refuses_running_container_api_or_controller_before_any_change(
        self, tmp_path: Path, running_svc: str
    ) -> None:
        """B2: fresh non-systemd api/controller status aborts unless --containers-stopped."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # Simulate a live container service writing status.json while systemd unit is inactive.
        st_dir = root / "run" / "silvasonic" / running_svc
        st_dir.mkdir(parents=True)
        (st_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": running_svc,
                    "instance_id": running_svc,
                    "timestamp": time.time(),
                    "interval_s": 10.0,
                    "health": {"status": "ok", "live": True, "components": {}},
                }
            ),
            encoding="utf-8",
        )
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        before = _tree_digest(root)

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb)],
        )
        assert code == 3, out
        assert out["ok"] is False
        assert running_svc in out["error"].lower()
        assert _tree_digest(root) == before

    def test_l3_b2_containers_stopped_allows_residual_status_json_after_recent_stop(
        self, tmp_path: Path
    ) -> None:
        """L3/B2: --containers-stopped overrides residual status.json left after podman stop."""
        root, data_dir = _setup_station_root(tmp_path)
        _create_station_sqlite_db(data_dir / "database" / "silvasonic.db", schema_version=1)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # heartbeat.py leaves status.json on disk when a container is stopped.
        st_dir = root / "run" / "silvasonic" / "api"
        st_dir.mkdir(parents=True)
        (st_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "api",
                    "instance_id": "api",
                    "timestamp": time.time() - 20,
                    "interval_s": 10.0,
                    "health": {"status": "ok", "live": True, "components": {}},
                }
            ),
            encoding="utf-8",
        )
        tb, _ = _build_stage2_tarball(tmp_path, stage=2, min_schema_version=None)

        # Without --containers-stopped: still refused (exit 3).
        code_no_flag, _ = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code_no_flag == 3

        # With --containers-stopped: proceeds immediately without waiting 60 s.
        code_ok, out_ok = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--containers-stopped", str(tb)],
        )
        assert code_ok == 0, out_ok
        assert out_ok["ok"] is True

    def test_stage1_to_stage2_upgrade_requires_containers_stopped_flag(
        self, tmp_path: Path
    ) -> None:
        """B2: transitioning from Stage 1 to Stage 2 refuses unless --containers-stopped is set."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        s1_tb, s1_id = _build_stage2_tarball(tmp_path, stage=1, version="0.13.0", commit="a" * 40)
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(s1_tb)])[0] == 0

        s2_tb, s2_id = _build_stage2_tarball(tmp_path, stage=2, version="0.13.1", commit="b" * 40)
        before = _tree_digest(root)

        # Without --containers-stopped -> refused (exit 3), zero changes.
        code_refused, out_refused = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(s2_tb)]
        )
        assert code_refused == 3, out_refused
        assert out_refused["ok"] is False
        assert "--containers-stopped" in out_refused["error"]
        assert (root / "opt" / "silvasonic" / "current").resolve().name == s1_id
        assert _tree_digest(root) == before

        # With --containers-stopped -> succeeds!
        code_ok, out_ok = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--skip-models",
                "--containers-stopped",
                str(s2_tb),
            ],
        )
        assert code_ok == 0, out_ok
        assert (root / "opt" / "silvasonic" / "current").resolve().name == s2_id

    def test_rv2_l4_stage2_upgrade_allows_crash_looping_native_api_with_fresh_status(
        self, tmp_path: Path
    ) -> None:
        """RV2 L4: Stage 2 -> 2 upgrade succeeds when native API crash-loops with fresh status."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(tmp_path, version="0.13.0", commit="1" * 40, stage=2)
        code1, out1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--containers-stopped", str(tb_v1)],
        )
        assert code1 == 0, out1

        # Simulate crash-looping native silvasonic-api.service: unit dropped out of active state
        # (activating/failed during Restart= backoff) while its fresh status.json is on disk.
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["units"]["silvasonic-api.service"]["active"] = False
        state_file.write_text(json.dumps(st), encoding="utf-8")
        st_dir = root / "run" / "silvasonic" / "api"
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "status.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "api",
                    "instance_id": "api",
                    "timestamp": time.time(),
                    "interval_s": 10.0,
                    "health": {"status": "ok", "live": True, "components": {}},
                }
            ),
            encoding="utf-8",
        )

        tb_v2, rel_v2 = _build_stage2_tarball(tmp_path, version="0.14.0", commit="2" * 40, stage=2)
        code2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert code2 == 0, out2
        assert out2["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

    def test_rv3_m1_stage1_install_over_stage2_current_refuses_cleanly_preserving_b1(
        self, tmp_path: Path
    ) -> None:
        """RV3 M1 / B1: Stage 1 install over an active Stage 2 station refuses with exit 3."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="s2")
        rec = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec])
        _init_station_env(bin_dir, root)

        tb2, rel2 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code2, out2 = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--containers-stopped",
                "--check-timeout",
                "3",
                str(tb2),
            ],
        )
        assert code2 == 0, out2
        st_before = json.loads(state_file.read_text(encoding="utf-8"))
        assert st_before["units"]["silvasonic.target"]["active"] is True

        tb1, _ = _build_stage2_tarball(tmp_path, version="0.13.1", commit="3" * 40, stage=1)

        # Case A: Live Stage 1 install over active Stage 2 current refuses cleanly (exit 3).
        digest_before = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")
        code_live, out_live = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb1)]
        )
        assert code_live == 3, out_live
        assert out_live["ok"] is False
        assert rel2 in out_live["error"]
        assert "rollback" in out_live["error"].lower()
        assert _tree_digest(root) == digest_before
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel2
        assert (root / "etc" / "systemd" / "system" / "silvasonic.target").is_file()
        assert (root / "etc" / "systemd" / "system" / "silvasonic-api.service").is_file()
        assert (root / "etc" / "caddy" / "Caddyfile").is_file()
        assert _read_db_summary(db_path)[0] == 2
        st_after = json.loads(state_file.read_text(encoding="utf-8"))
        assert st_after["units"]["silvasonic.target"]["active"] is True
        assert st_after["units"]["silvasonic-api.service"]["active"] is True
        systemctl_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert not systemctl_calls, (
            f"Stage 1 refusal must not touch systemd/Caddy: {systemctl_calls}"
        )

        # Case B: --dry-run refuses with exit 3 too and makes zero systemctl calls.
        digest_before_dry = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")
        code_dry, out_dry = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", str(tb1)]
        )
        assert code_dry == 3, out_dry
        assert out_dry["ok"] is False
        assert _tree_digest(root) == digest_before_dry
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        # Case C: Even when run/silvasonic-install.lock is absent, refusal happens before
        # creating the installer's real lock file (L2).
        lock_file = root / "run" / "silvasonic-install.lock"
        assert lock_file.is_file(), "Stage 2 install must have created run/silvasonic-install.lock"
        lock_file.unlink()
        digest_nolock = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")
        code_nolock, out_nolock = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb1)]
        )
        assert code_nolock == 3, out_nolock
        assert not lock_file.exists(), (
            "refusal must happen before creating run/silvasonic-install.lock"
        )
        assert _tree_digest(root) == digest_nolock
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

    def test_rev2_l1_stage1_over_stage2_refusal_message_and_uninstall_unblocks_stage1(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L1: refusal matches D5 (no DB restore claim) and uninstall unblocks Stage 1."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_s2_v1, rel_s2_v1 = _build_stage2_tarball(
            tmp_path, version="0.13.0", commit="1" * 40, stage=2
        )
        assert (
            _run_installer(
                bin_dir,
                ["--root", str(root), "install", "--skip-models", str(tb_s2_v1)],
            )[0]
            == 0
        )
        tb_s2_v2, rel_s2_v2 = _build_stage2_tarball(
            tmp_path, version="0.14.0", commit="2" * 40, stage=2
        )
        assert (
            _run_installer(
                bin_dir,
                ["--root", str(root), "install", "--skip-models", str(tb_s2_v2)],
            )[0]
            == 0
        )
        tb_s1, rel_s1 = _build_stage2_tarball(tmp_path, version="0.15.0", commit="3" * 40, stage=1)

        # Case A: Active Stage 2 refusal must not promise a database restore on Stage 1 rollback.
        code_ref, out_ref = _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1)])
        assert code_ref == 3, out_ref
        err_lower = out_ref["error"].lower()
        assert "with database restore" not in err_lower, out_ref
        assert "uninstall" in err_lower, out_ref

        # Case B: --dry-run uninstall leaves current/previous untouched.
        digest_before_dry = _tree_digest(root)
        code_ud, out_ud = _run_installer(bin_dir, ["--root", str(root), "--dry-run", "uninstall"])
        assert code_ud == 0, out_ud
        assert _tree_digest(root) == digest_before_dry

        # Case C: Live uninstall removes Stage 2 active links while keeping release directories,
        # and a subsequent Stage 1 install succeeds cleanly with no stale Stage 2 previous link.
        code_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code_un == 0, out_un
        assert out_un["releases_kept"] is True
        assert (root / "opt" / "silvasonic" / "releases" / rel_s2_v1).is_dir()
        assert (root / "opt" / "silvasonic" / "releases" / rel_s2_v2).is_dir()
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert not (root / "opt" / "silvasonic" / "current").is_symlink()
        assert not (root / "opt" / "silvasonic" / "previous").exists()
        assert not (root / "opt" / "silvasonic" / "previous").is_symlink()

        code_s1, out_s1 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1)])
        assert code_s1 == 0, out_s1
        assert out_s1["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_s1
        assert not (root / "opt" / "silvasonic" / "previous").exists()
        assert not (root / "opt" / "silvasonic" / "previous").is_symlink()


@pytest.mark.unit
class TestStage2InstallHostFilesDropinsAndBoundary:
    """R2(a, b, d, e, f, g, h), B3, B4, and B5."""

    def test_fresh_stage2_install_verifies_recorder_and_venv_with_dash_b_before_switch(
        self, tmp_path: Path
    ) -> None:
        """R2(a) & B4: verifies --version and venv imports with -B; zero .pyc written."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # Failing venv import leaves current and /etc untouched.
        bad_tb, _ = _build_stage2_tarball(
            tmp_path / "bad", stage=2, commit="c" * 40, venv_fail_import=True
        )
        etc_before = _tree_digest(root / "etc")
        code_bad, out_bad = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(bad_tb)]
        )
        assert code_bad == 4, out_bad
        assert out_bad["ok"] is False
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root / "etc") == etc_before

        # Valid Stage 2 install runs venv import check with -B and writes zero .pyc files.
        log_file.write_text("", encoding="utf-8")
        good_tb, rel_id = _build_stage2_tarball(tmp_path / "good", stage=2, commit="d" * 40)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(good_tb)]
        )
        assert code == 0, out
        assert out["ok"] is True
        assert out["release_id"] == rel_id
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_id

        calls = _read_calls(log_file)
        venv_calls = [
            c
            for c in calls
            if c["tool"] == "runuser" and any("venv/bin/python" in a for a in c["args"])
        ]
        assert venv_calls, calls
        assert "-B" in venv_calls[0]["args"], f"B4: missing -B in {venv_calls[0]}"
        assert any("silvasonic.core" in a and "silvasonic.bats" in a for a in venv_calls[0]["args"])

        rel_dir = root / "opt" / "silvasonic" / "releases" / rel_id
        pyc_files = list(rel_dir.rglob("*.pyc"))
        pycache_dirs = [p for p in rel_dir.rglob("__pycache__") if p.is_dir()]
        assert not pyc_files, f"B4: installer wrote .pyc into release dir: {pyc_files}"
        assert not pycache_dirs, f"B4: installer created __pycache__ in release dir: {pycache_dirs}"

    def test_c4_f5_l3_stage2_refuses_wrong_or_failing_recorder_version_before_flip(
        self, tmp_path: Path
    ) -> None:
        """C4 F5 / L3: wrong or failing Recorder --version in Stage 2 bundle refused before flip."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A: Fresh Stage 2 install refuses mismatched --version (reported_version) before flip.
        ca = tmp_path / "fresh_mismatch"
        ca.mkdir()
        root_a, _ = _setup_station_root(ca)
        bin_a, log_a, _ = _install_fake_tools(ca, root=root_a)
        _init_station_env(bin_a, root_a)
        etc_a_before = _tree_digest(root_a / "etc")
        log_a.write_text("", encoding="utf-8")

        tb_wrong_ver, _ = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="a" * 40,
            stage=2,
            reported_version="0.99.9+deadbeef",
        )
        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_wrong_ver)]
        )
        assert code_a == 4, out_a
        assert out_a["ok"] is False
        assert not (root_a / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root_a / "etc") == etc_a_before
        assert not [c for c in _read_calls(log_a) if c["tool"] == "systemctl"]

        # Case B: Stage 2 upgrade refuses non-zero Recorder --version exit (recorder_exit_code=2)
        # before switching current, touching /etc, migrating DB, or calling systemctl.
        cb = tmp_path / "upgrade_exit_fail"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="l3-v1")
        bin_b, log_b, _ = _install_fake_tools(cb, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)

        tb_v1, rel_v1 = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="b" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        etc_b_before = _tree_digest(root_b / "etc")
        log_b.write_text("", encoding="utf-8")
        tb_bad_rc, _ = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="c" * 40,
            stage=2,
            min_schema_version=2,
            recorder_exit_code=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_b, out_b = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--skip-models", str(tb_bad_rc)]
        )
        assert code_b == 4, out_b
        assert out_b["ok"] is False
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root_b / "etc") == etc_b_before
        assert _read_db_summary(db_b)[0] == 1
        assert not [c for c in _read_calls(log_b) if c["tool"] == "systemctl"]

    def test_nhc3_refuses_stage2_bundle_missing_network_helper_when_unit_starts_it(
        self, tmp_path: Path
    ) -> None:
        """R4: refuse Stage 2 bundle without bin/silvasonic-network-helper when unit starts it."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        etc_before = _tree_digest(root / "etc")
        log_file.write_text("", encoding="utf-8")

        rust_unit = (
            (_NATIVE_DIR / "stage2" / "systemd" / "silvasonic-network-helper.service")
            .read_text(encoding="utf-8")
            .replace(
                "ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.network_helper",
                "ExecStart=/opt/silvasonic/current/bin/silvasonic-network-helper",
            )
            .encode("utf-8")
        )
        tb, _ = _build_stage2_tarball(
            tmp_path / "missing-nh",
            stage=2,
            commit="a" * 40,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    rust_unit,
                    False,
                )
            },
            exclude_paths={"bin/silvasonic-network-helper"},
        )
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 4, out
        assert out["ok"] is False
        assert "bin/silvasonic-network-helper" in out["error"]
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root / "etc") == etc_before
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

    def test_nhc3_accepts_older_stage2_bundle_without_network_helper_binary(
        self, tmp_path: Path
    ) -> None:
        """R4: older Stage 2 bundle whose unit starts Python installs without the Rust binary."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        python_unit = (
            (_NATIVE_DIR / "stage2" / "systemd" / "silvasonic-network-helper.service")
            .read_text(encoding="utf-8")
            .replace(
                "ExecStart=/opt/silvasonic/current/bin/silvasonic-network-helper",
                "ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.network_helper",
            )
            .encode("utf-8")
        )
        tb, rel_id = _build_stage2_tarball(
            tmp_path / "old-python-nh",
            stage=2,
            commit="b" * 40,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    python_unit,
                    False,
                )
            },
            exclude_paths={"bin/silvasonic-network-helper"},
        )
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        assert out["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_id

    def test_nhc3_refuses_network_helper_wrong_release_id_or_nonzero_version_exit(
        self, tmp_path: Path
    ) -> None:
        """R4: after unpacking, --version of bin/silvasonic-network-helper must match release id."""
        rust_unit = (
            (_NATIVE_DIR / "stage2" / "systemd" / "silvasonic-network-helper.service")
            .read_text(encoding="utf-8")
            .replace(
                "ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.network_helper",
                "ExecStart=/opt/silvasonic/current/bin/silvasonic-network-helper",
            )
            .encode("utf-8")
        )

        # Case A: wrong release id reported by bin/silvasonic-network-helper --version.
        ca = tmp_path / "wrong-id"
        ca.mkdir()
        root_a, _ = _setup_station_root(ca)
        bin_a, log_a, _ = _install_fake_tools(ca, root=root_a)
        _init_station_env(bin_a, root_a)
        etc_a_before = _tree_digest(root_a / "etc")
        log_a.write_text("", encoding="utf-8")

        tb_wrong, _ = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="c" * 40,
            stage=2,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    rust_unit,
                    False,
                ),
                "bin/silvasonic-network-helper": (
                    _make_fake_network_helper_bytes("0.99.9+deadbeef"),
                    True,
                ),
            },
        )
        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_wrong)]
        )
        assert code_a == 4, out_a
        assert out_a["ok"] is False
        assert not (root_a / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root_a / "etc") == etc_a_before
        assert not [c for c in _read_calls(log_a) if c["tool"] == "systemctl"]

        # Case B: non-zero exit from bin/silvasonic-network-helper --version.
        cb = tmp_path / "nonzero"
        cb.mkdir()
        root_b, _ = _setup_station_root(cb)
        bin_b, log_b, _ = _install_fake_tools(cb, root=root_b)
        _init_station_env(bin_b, root_b)
        etc_b_before = _tree_digest(root_b / "etc")
        log_b.write_text("", encoding="utf-8")

        tb_fail, _ = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="d" * 40,
            stage=2,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    rust_unit,
                    False,
                ),
                "bin/silvasonic-network-helper": (
                    _make_fake_network_helper_bytes("0.14.0+dddddddd", exit_code=2),
                    True,
                ),
            },
        )
        code_b, out_b = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--skip-models", str(tb_fail)]
        )
        assert code_b == 4, out_b
        assert out_b["ok"] is False
        assert not (root_b / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root_b / "etc") == etc_b_before
        assert not [c for c in _read_calls(log_b) if c["tool"] == "systemctl"]

        # Case C: matching release id succeeds and invokes runuser on helper --version.
        cc = tmp_path / "matching"
        cc.mkdir()
        root_c, _ = _setup_station_root(cc)
        bin_c, log_c, _ = _install_fake_tools(cc, root=root_c)
        _init_station_env(bin_c, root_c)
        log_c.write_text("", encoding="utf-8")

        rel_c = "0.14.0+eeeeeeee"
        tb_ok, _ = _build_stage2_tarball(
            cc,
            version="0.14.0",
            commit="e" * 40,
            stage=2,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    rust_unit,
                    False,
                ),
                "bin/silvasonic-network-helper": (
                    _make_fake_network_helper_bytes(rel_c),
                    True,
                ),
            },
        )
        code_c, out_c = _run_installer(
            bin_c, ["--root", str(root_c), "install", "--skip-models", str(tb_ok)]
        )
        assert code_c == 0, out_c
        assert out_c["ok"] is True
        assert (root_c / "opt" / "silvasonic" / "current").resolve().name == rel_c
        nh_calls = [
            c
            for c in _read_calls(log_c)
            if c["tool"] == "runuser"
            and any("bin/silvasonic-network-helper" in a for a in c["args"])
            and "--version" in c["args"]
        ]
        assert nh_calls, _read_calls(log_c)

    def test_rv1_l1_b4_venv_import_check_prevents_pyc_without_env_var(self, tmp_path: Path) -> None:
        """RV1 L1/B4: -B alone prevents .pyc creation even when PYTHONDONTWRITEBYTECODE is unset."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        # Strip PYTHONDONTWRITEBYTECODE inside fake runuser so only -B can prevent .pyc writes.
        runuser_path = bin_dir / "runuser"
        runuser_path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"log_file = Path({str(log_file)!r})\n"
            "args = sys.argv[1:]\n"
            "with log_file.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'runuser', 'args': args}) + '\\n')\n"
            "if '--' not in args:\n"
            "    sys.exit(2)\n"
            "cmd = args[args.index('--') + 1 :]\n"
            "env = dict(os.environ)\n"
            "env.pop('PYTHONDONTWRITEBYTECODE', None)\n"
            "proc = subprocess.run(cmd, env=env, check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        runuser_path.chmod(0o755)
        _init_station_env(bin_dir, root)

        tb, rel_id = _build_stage2_tarball(tmp_path / "tb", stage=2, commit="e" * 40)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        venv_calls = [
            c["args"]
            for c in _read_calls(log_file)
            if c["tool"] == "runuser" and any("venv/bin/python" in a for a in c["args"])
        ]
        assert venv_calls and "-B" in venv_calls[0], venv_calls

        rel_dir = root / "opt" / "silvasonic" / "releases" / rel_id
        assert list(rel_dir.rglob("*.pyc")) == []
        assert [p for p in rel_dir.rglob("__pycache__") if p.is_dir()] == []

        # Control check: running the same venv python WITHOUT -B and WITHOUT the env var DOES
        # create .pyc files in rel_dir, proving the assertion above catches a missing -B.
        env_no_b = dict(os.environ)
        env_no_b.pop("PYTHONDONTWRITEBYTECODE", None)
        ctrl = subprocess.run(
            [str(rel_dir / "venv" / "bin" / "python"), "-I", "-c", "import silvasonic.core"],
            env=env_no_b,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ctrl.returncode == 0, ctrl.stderr
        assert list(rel_dir.rglob("*.pyc")), "control without -B must produce .pyc bytecode"

    @pytest.mark.parametrize(
        ("data_root", "expect_protect_home", "expect_rw_rewrite"),
        [
            ("/var/lib/silvasonic", "yes", False),
            ("/var/lib/custom-station", "yes", True),
            ("/home/station_alpha/silvasonic-data", "read-only", True),
        ],
    )
    def test_b3_stage2_units_user_group_data_root_dropins_and_dir_creation(
        self,
        tmp_path: Path,
        data_root: str,
        expect_protect_home: str,
        expect_rw_rewrite: bool,
    ) -> None:
        """B3: 16 user/group positions, /var/lib & /home/<user> drop-ins, preserve existing dirs."""
        root, data_dir = _setup_station_root(tmp_path, data_root=data_root)
        # Pre-create one subdir with a distinct custom mode (0750) to prove B3 never alters it.
        existing_db_dir = data_dir / "database"
        existing_db_dir.mkdir(mode=0o750)
        os.chmod(existing_db_dir, 0o750)

        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root, data_root=data_root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out

        # All data directories named by non-root units are created; existing dir mode untouched.
        for subdir in (
            "database",
            "config",
            "controller",
            "recorder",
            "processor",
            "birdnet",
            "bats",
        ):
            d = data_dir / subdir
            assert d.is_dir(), f"B3: missing data subdir {d}"
        assert (existing_db_dir.stat().st_mode & 0o777) == 0o750

        # Resolve expected owner (the test user running pytest).
        import grp
        import pwd

        st = data_dir.stat()
        exp_user = pwd.getpwuid(st.st_uid).pw_name
        exp_group = grp.getgrgid(st.st_gid).gr_name

        # Verify effective unit + drop-in for every Stage 2 service unit.
        for unit_name in _STAGE2_SERVICE_UNITS:
            unit_path = root / "etc" / "systemd" / "system" / unit_name
            dropin_path = (
                root
                / "etc"
                / "systemd"
                / "system"
                / f"{unit_name}.d"
                / "10-silvasonic-station.conf"
            )
            assert unit_path.is_file(), f"missing {unit_path}"
            assert dropin_path.is_file(), f"missing {dropin_path}"

            effective = _parse_unit_text(unit_path.read_text(encoding="utf-8"))
            parsed_dropin = _parse_unit_text(dropin_path.read_text(encoding="utf-8"))
            for section, directives in parsed_dropin.items():
                for key, vals in directives.items():
                    effective[section][key].extend(vals)

            svc = effective["Service"]
            if unit_name == "silvasonic-network-helper.service":
                assert svc["User"][-1] == "root"
                assert svc["Group"][-1] == "root"
                env = _service_env(effective)
                assert env["SILVASONIC_NETWORK_HELPER_SOCKET_GROUP"] == exp_group
                assert env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] == exp_user
                assert svc["ProtectHome"][-1] == expect_protect_home
                if expect_rw_rewrite:
                    assert env["SILVASONIC_NETWORK_HELPER_STATE_PATH"] == (
                        f"{data_root}/network-helper/last_trial.json"
                    )
                    rw_lines = parsed_dropin["Service"].get("ReadWritePaths", [])
                    assert "" in rw_lines, f"{unit_name}: drop-in must reset ReadWritePaths="
                    final_rw = rw_lines[-1].split()
                    assert f"{data_root}/network-helper" in final_rw
                    assert "/run/silvasonic-network-helper" in final_rw
                    assert not any(p.startswith("/var/lib/silvasonic/") for p in final_rw)
                    assert (data_dir / "network-helper").is_dir()
                    assert ((data_dir / "network-helper").stat().st_mode & 0o777) == 0o700
            else:
                assert svc["User"][-1] == exp_user
                assert svc["Group"][-1] == exp_group
                if unit_name != "silvasonic-fleet-agent.service":
                    assert svc["ProtectHome"][-1] == expect_protect_home
                    if expect_rw_rewrite:
                        rw_lines = parsed_dropin["Service"].get("ReadWritePaths", [])
                        assert "" in rw_lines, f"{unit_name}: drop-in must reset ReadWritePaths="
                        final_rw = rw_lines[-1].split()
                        assert any(p.startswith(data_root + "/") for p in final_rw), (
                            f"{unit_name}: expected path under {data_root}, got {final_rw}"
                        )
                        assert not any(p.startswith("/var/lib/silvasonic/") for p in final_rw)

    @pytest.mark.parametrize(
        "data_root",
        ["/mnt/nvme/silvasonic", "/home/station/silvasonic-data"],
    )
    def test_deviating_data_root_rewrites_inaccessible_data_paths_with_leading_dash(
        self, data_root: str
    ) -> None:
        """Review 2 M1: deviating data root hides DB/data subdirs via 10-silvasonic-station."""
        inst = _load_module("silvasonic_install_m1_inacc", _INSTALL_SCRIPT)
        owner = inst.OwnerInfo(uid=2042, gid=2042, user="station_alpha", group="station_alpha_grp")
        env = inst.StationEnv(data_root=data_root, runtime_path="/run/silvasonic")

        source_files: dict[str, bytes] = {}
        for subdir in ("systemd", "udev", "tmpfiles", "sysusers"):
            for src in sorted((_NATIVE_DIR / subdir).iterdir()):
                if src.is_file():
                    source_files[f"deploy/native/{subdir}/{src.name}"] = src.read_bytes()
        for subdir in ("systemd", "journald"):
            for src in sorted((_NATIVE_DIR / "stage2" / subdir).iterdir()):
                if src.is_file():
                    source_files[f"deploy/native/stage2/{subdir}/{src.name}"] = src.read_bytes()
        caddy_dropin = _NATIVE_DIR / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf"
        source_files["deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf"] = (
            caddy_dropin.read_bytes()
        )

        desired = inst._desired_host_files_from_mapping(source_files, env, owner, stage2=True)

        expected_hidden: dict[str, set[str]] = {
            "silvasonic-recorder@.service": {f"-{data_root}/database"},
            "silvasonic-fleet-agent.service": {
                f"-{data_root}/database",
                f"-{data_root}/recorder",
                f"-{data_root}/birdnet",
                f"-{data_root}/bats",
                f"-{data_root}/config",
            },
            "silvasonic-network-helper.service": {f"-{data_root}/database"},
            "silvasonic-memory-class.service": {f"-{data_root}/database"},
            "caddy.service": {f"-{data_root}/database"},
        }
        for unit_name, want_tokens in expected_hidden.items():
            dropin_rel = f"etc/systemd/system/{unit_name}.d/10-silvasonic-station.conf"
            assert dropin_rel in desired, f"missing deviating drop-in {dropin_rel}"
            parsed = _parse_unit_text(desired[dropin_rel].decode("utf-8"))
            raw_lines = parsed["Service"].get("InaccessiblePaths", [])
            assert "" not in raw_lines, f"{dropin_rel} must not reset base InaccessiblePaths="
            tokens = {tok for line in raw_lines for tok in line.split()}
            assert tokens == want_tokens, (
                f"{dropin_rel} InaccessiblePaths mismatch: got={sorted(tokens)} "
                f"vs expected={sorted(want_tokens)}"
            )
            assert all(tok.startswith("-/") for tok in tokens)

        # Direct _render_dropin() call for Recorder also hides the deviating database with '-'.
        rec_dropin = inst._render_dropin(env, owner)
        assert rec_dropin is not None
        rec_parsed = _parse_unit_text(rec_dropin.decode("utf-8"))
        rec_tokens = {
            tok
            for line in rec_parsed["Service"].get("InaccessiblePaths", [])
            for tok in line.split()
        }
        assert rec_tokens == {f"-{data_root}/database"}

        # User-only deviation with default /var/lib/silvasonic adds no extra InaccessiblePaths=.
        default_env = inst.StationEnv(
            data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic"
        )
        user_only_desired = inst._desired_host_files_from_mapping(
            source_files, default_env, owner, stage2=True
        )
        assert (
            "etc/systemd/system/silvasonic-memory-class.service.d/10-silvasonic-station.conf"
            not in user_only_desired
        )
        assert (
            "etc/systemd/system/caddy.service.d/10-silvasonic-station.conf" not in user_only_desired
        )
        for unit_name in (
            "silvasonic-recorder@.service",
            "silvasonic-fleet-agent.service",
            "silvasonic-network-helper.service",
        ):
            dropin_rel = f"etc/systemd/system/{unit_name}.d/10-silvasonic-station.conf"
            parsed = _parse_unit_text(user_only_desired[dropin_rel].decode("utf-8"))
            assert "InaccessiblePaths" not in parsed["Service"]

    def test_m1_network_helper_dir_created_root_0700_never_via_station_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1/ADR-0042 §2.4 & ADR-0056 §2.6: custom data-root network-helper/ is root:root 0700."""
        inst = _load_module("silvasonic_install_m1", _INSTALL_SCRIPT)
        data_root = "/home/station_alpha/silvasonic-data"
        root, data_dir = _setup_station_root(tmp_path, data_root=data_root)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        owner = inst.resolve_data_root_owner(root, data_root)
        env = inst.StationEnv(data_root=data_root, runtime_path="/run/silvasonic")

        helper_unit = (
            _NATIVE_DIR / "stage2" / "systemd" / "silvasonic-network-helper.service"
        ).read_bytes()

        # Run apply_host_files with spied _ensure_data_root_dir_as_owner:
        # network-helper MUST NOT use _ensure_data_root_dir_as_owner and MUST be declared
        # root:root 0700 in rendered tmpfiles.d/silvasonic.conf.
        owner_calls: list[list[str]] = []
        real_owner_mkdir = inst._ensure_data_root_dir_as_owner

        def _spy_owner_mkdir(
            base: Path, rel_parts: list[str], own: Any, *, mode: int = 0o755
        ) -> None:
            owner_calls.append(list(rel_parts))
            if "network-helper" in rel_parts:
                raise AssertionError("network-helper must never be created as station user")
            real_owner_mkdir(base, rel_parts, own, mode=mode)

        source_files: dict[str, bytes] = {
            "deploy/native/stage2/systemd/silvasonic-network-helper.service": helper_unit,
        }
        for subdir in ("systemd", "udev", "tmpfiles", "sysusers"):
            for src in sorted((_NATIVE_DIR / subdir).iterdir()):
                if src.is_file():
                    source_files[f"deploy/native/{subdir}/{src.name}"] = src.read_bytes()

        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
            mp.setattr(inst, "_ensure_data_root_dir_as_owner", _spy_owner_mkdir)
            inst.apply_host_files(
                root,
                env,
                owner,
                release_id_override="0.14.0+11111111",
                source_files=source_files,
                stage2=True,
            )

        nh_dir = data_dir / "network-helper"
        assert nh_dir.is_dir()
        assert (nh_dir.stat().st_mode & 0o777) == 0o700
        assert ["network-helper"] not in owner_calls
        tmpfiles_lines = [
            ln.strip()
            for ln in (root / "etc" / "tmpfiles.d" / "silvasonic.conf")
            .read_text(encoding="utf-8")
            .splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert f"d {data_root}/network-helper :0700 :root :root -" in tmpfiles_lines

    def test_stale_stage1_recorder_dropin_removed_and_station_dropin_rewritten(
        self, tmp_path: Path
    ) -> None:
        """R2(d): stale Stage 1 /home/.../silvasonic-data/recorder drop-in is cleaned up."""
        root, _ = _setup_station_root(tmp_path, data_root="/var/lib/silvasonic")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root, data_root="/var/lib/silvasonic")

        rec_dropin_dir = root / "etc" / "systemd" / "system" / "silvasonic-recorder@.service.d"
        rec_dropin_dir.mkdir(parents=True)
        stale_extra = rec_dropin_dir / "override.conf"
        stale_extra.write_text(
            "[Service]\n"
            "ProtectHome=read-only\n"
            "ReadWritePaths=\n"
            "ReadWritePaths=/run/silvasonic /home/silvasonic/silvasonic-data/recorder\n",
            encoding="utf-8",
        )
        stale_managed = rec_dropin_dir / "10-silvasonic-station.conf"
        stale_managed.write_text(
            "[Service]\n"
            "ProtectHome=read-only\n"
            "ReadWritePaths=\n"
            "ReadWritePaths=/run/silvasonic /home/silvasonic/silvasonic-data/recorder\n",
            encoding="utf-8",
        )
        # Unrelated non-home drop-in (e.g. operator custom Nice tweak) must NOT be deleted.
        custom_dropin = rec_dropin_dir / "99-custom.conf"
        custom_dropin.write_text("[Service]\nLogLevelMax=info\n", encoding="utf-8")

        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out

        assert not stale_extra.exists(), "stale Stage 1 home-path drop-in was not removed"
        assert custom_dropin.is_file(), "unrelated drop-in must be preserved"
        rewritten = stale_managed.read_text(encoding="utf-8")
        assert "/home/silvasonic/silvasonic-data/recorder" not in rewritten
        assert "ProtectHome=yes" in rewritten
        assert "/var/lib/silvasonic/recorder" in rewritten

    def test_stage2_host_files_journald_restart_and_encryption_key_provisioning(
        self, tmp_path: Path
    ) -> None:
        """R2(e) & B5: Caddyfile, drop-ins, units, journald, and 0600 44-char encryption-key."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        proc1 = _run_installer_raw(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert proc1.returncode == 0, proc1.stdout + proc1.stderr
        out1 = json.loads(proc1.stdout)
        assert out1["ok"] is True

        # All Stage 2 host files installed.
        assert (root / "etc" / "caddy" / "Caddyfile").is_file()
        assert (
            root / "etc" / "systemd" / "system" / "caddy.service.d" / "silvasonic.conf"
        ).is_file()
        assert (root / "etc" / "systemd" / "journald.conf.d" / "50-silvasonic.conf").is_file()
        assert (root / "etc" / "systemd" / "system" / "silvasonic.target").is_file()
        for unit_name in _STAGE2_SERVICE_UNITS:
            assert (root / "etc" / "systemd" / "system" / unit_name).is_file()

        # Encryption key: 0700 dir, 0600 file, valid 44-char URL-safe base64 32-byte key.
        cred_dir = root / "etc" / "silvasonic" / "credentials"
        key_path = cred_dir / "encryption-key"
        assert (cred_dir.stat().st_mode & 0o777) == 0o700
        assert key_path.is_file()
        assert (key_path.stat().st_mode & 0o777) == 0o600
        raw_key = key_path.read_text(encoding="ascii").strip()
        assert len(raw_key) == 44
        assert len(base64.urlsafe_b64decode(raw_key.encode("ascii"))) == 32

        # B5: generated secret NEVER appears in stdout or stderr; JSON names the path.
        assert raw_key not in proc1.stdout
        assert raw_key not in proc1.stderr
        assert out1.get("encryption_key_path") == str(key_path)

        # Journald restarted because 50-silvasonic.conf changed; Stage 2 services restarted.
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "systemd-journald"] in sys_calls
        assert ["restart", "silvasonic-database-migrate.service"] in sys_calls
        assert ["restart", "silvasonic.target"] in sys_calls
        assert ["restart", "caddy.service"] in sys_calls

        # Re-installing or upgrading NEVER overwrites the existing encryption-key.
        tb2, _ = _build_stage2_tarball(tmp_path / "v2", stage=2, version="0.13.1", commit="2" * 40)
        code2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb2)]
        )
        assert code2 == 0, out2
        assert key_path.read_text(encoding="ascii").strip() == raw_key

    def test_c4_l4_existing_credentials_dir_tightened_to_0700_without_overwriting_key(
        self, tmp_path: Path
    ) -> None:
        """C4 (L4): pre-existing 0755 credentials dir with a key is tightened to 0700."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        cred_dir = root / "etc" / "silvasonic" / "credentials"
        cred_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cred_dir, 0o755)
        existing_key = base64.urlsafe_b64encode(b"A" * 32).decode("ascii")
        key_path = cred_dir / "encryption-key"
        key_path.write_text(existing_key, encoding="ascii")
        os.chmod(key_path, 0o600)
        fleet_token = cred_dir / "fleet-token"
        fleet_token.write_text("sft_preexisting_token_001\n", encoding="ascii")
        os.chmod(fleet_token, 0o600)

        # Dry run must NOT chmod the directory.
        rc_dry, out_dry = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(tb)]
        )
        assert rc_dry == 0, out_dry
        assert (cred_dir.stat().st_mode & 0o777) == 0o755

        # Live install tightens credentials dir to 0700 while preserving existing key & token.
        rc, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert rc == 0, out
        assert (cred_dir.stat().st_mode & 0o777) == 0o700
        assert key_path.read_text(encoding="ascii") == existing_key
        assert fleet_token.read_text(encoding="ascii") == "sft_preexisting_token_001\n"

    def test_no_start_target_suppresses_all_stage2_service_starts_and_restarts(
        self, tmp_path: Path
    ) -> None:
        """R2(f): --no-start-target emits zero start/restart for target, caddy, or migrate."""
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        _init_station_env(bin_dir, root)
        tb, rel_id = _build_stage2_tarball(tmp_path, stage=2)
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(tb)],
        )
        assert code == 0, out
        assert out["ok"] is True
        assert out["release_id"] == rel_id
        assert out["restarted_units"] == []

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["daemon-reload"] in sys_calls
        for forbidden_unit in (
            "silvasonic.target",
            "caddy.service",
            "silvasonic-database-migrate.service",
            units[0],
        ):
            assert not any(
                args and args[0] in ("start", "restart") and forbidden_unit in args
                for args in sys_calls
            ), f"unexpected start/restart of {forbidden_unit} under --no-start-target: {sys_calls}"

    def test_c3_f2_d2_interrupted_stage2_start_converges_on_rerun(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Chief F2/D2: kill between apply_host_files and restart -> rerun runs full restart."""
        inst = _load_module("silvasonic_install_c3_d2a", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, rel_id = _build_stage2_tarball(tmp_path, stage=2)

        def _simulate_kill(*args: Any, **kwargs: Any) -> Any:
            raise SystemExit(137)

        monkeypatch.setattr(inst, "_restart_stage2_services", _simulate_kill)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        with pytest.raises(SystemExit) as exc_info:
            inst.main(["--root", str(root), "install", "--skip-models", str(tb)])
        assert exc_info.value.code == 137

        state_file = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        state_before = json.loads(state_file.read_text(encoding="utf-8"))
        assert state_before.get("stage2_start_pending") is True, state_before

        # Plain re-run of the same current release converges services and clears marker.
        log_file.write_text("", encoding="utf-8")
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        assert out["release_id"] == rel_id
        assert out["changed"] is True, out
        started = out.get("started_stage2_units", [])
        assert "silvasonic-database-migrate.service" in started, out
        assert "silvasonic.target" in started, out
        assert "caddy.service" in started, out

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["enable", "silvasonic.target"] in sys_calls, sys_calls
        assert ["restart", "silvasonic-database-migrate.service"] in sys_calls, sys_calls
        assert ["restart", "silvasonic.target"] in sys_calls, sys_calls
        assert ["restart", "caddy.service"] in sys_calls, sys_calls

        state_after = json.loads(state_file.read_text(encoding="utf-8"))
        assert state_after.get("stage2_start_pending") is False, state_after

    def test_c3_f2_d2_d3_no_start_target_keeps_marker_and_plain_rerun_starts(
        self, tmp_path: Path
    ) -> None:
        """Chief F2/D2/D3: --no-start-target neither enables nor starts and keeps marker set."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        log_file.write_text("", encoding="utf-8")

        c1, out1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(tb)],
        )
        assert c1 == 0, out1
        calls1 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["enable", "silvasonic.target"] not in calls1, calls1
        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        assert (
            json.loads(state_path.read_text(encoding="utf-8")).get("stage2_start_pending") is True
        )

        # Re-run with --no-start-target still starts/enables nothing and keeps marker set.
        log_file.write_text("", encoding="utf-8")
        c2, out2 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(tb)],
        )
        assert c2 == 0, out2
        calls2 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert not any(
            a and a[0] in ("enable", "start", "restart") and "silvasonic.target" in a
            for a in calls2
        ), calls2
        assert (
            json.loads(state_path.read_text(encoding="utf-8")).get("stage2_start_pending") is True
        )

        # Plain re-run without --no-start-target enables, starts services, and clears marker.
        log_file.write_text("", encoding="utf-8")
        c3, out3 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert c3 == 0, out3
        assert out3["changed"] is True, out3
        assert "silvasonic.target" in out3.get("started_stage2_units", []), out3
        calls3 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["enable", "silvasonic.target"] in calls3, calls3
        assert ["restart", "silvasonic-database-migrate.service"] in calls3, calls3
        assert ["restart", "silvasonic.target"] in calls3, calls3
        assert ["restart", "caddy.service"] in calls3, calls3
        assert (
            json.loads(state_path.read_text(encoding="utf-8")).get("stage2_start_pending") is False
        )

    def test_install_after_no_start_target_restarts_caddy_with_the_managed_caddyfile(
        self, tmp_path: Path
    ) -> None:
        """Found in the station box: Caddy kept its old configuration, without our login."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb1, _ = _build_stage2_tarball(tmp_path, stage=2, version="0.13.0", commit="1" * 40)
        tb2, _ = _build_stage2_tarball(tmp_path, stage=2, version="0.13.0", commit="2" * 40)
        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(tb1)],
        )
        assert code == 0, out
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(tb2)]
        )
        assert code == 0, out
        assert "run systemctl restart caddy.service" in out["actions"], out
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb2)]
        )
        assert code == 0, out
        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "caddy.service"] in calls, calls

        # With nothing pending and the same web bundle, Caddy is left alone.
        log_file.write_text("", encoding="utf-8")
        code, out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert code == 0, out
        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic.target"] in calls, calls
        assert ["restart", "caddy.service"] not in calls, calls

    def test_repeated_rollback_clears_marker_and_completes_an_interrupted_one(
        self, tmp_path: Path
    ) -> None:
        """Found in the station box: the marker stayed set, and acceptance failed for good."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        for commit in ("1" * 40, "2" * 40):
            tb, _ = _build_stage2_tarball(tmp_path, stage=2, version="0.13.0", commit=commit)
            code, out = _run_installer(
                bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
            )
            assert code == 0, out
        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"

        def rollback() -> tuple[dict[str, Any], list[list[str]], Any]:
            log_file.write_text("", encoding="utf-8")
            code, out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
            assert code == 0, out
            calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
            pending = json.loads(state_path.read_text(encoding="utf-8"))["stage2_start_pending"]
            return out, calls, pending

        out, _, pending = rollback()
        assert out["changed"] is True and pending is False, out

        out, calls, pending = rollback()
        assert out["changed"] is False, out
        assert pending is False
        assert not [c for c in calls if c[0] in ("restart", "start")], calls

        # Killed after the switch and before the restart: the next rollback finishes the job.
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stage2_start_pending"] = True
        state_path.write_text(json.dumps(state), encoding="utf-8")
        out, calls, pending = rollback()
        assert out["changed"] is True, out
        assert pending is False
        assert ["restart", "silvasonic.target"] in calls, calls
        assert ["restart", "caddy.service"] in calls, calls

    def test_start_limits_are_reset_before_stage2_services_restart(self, tmp_path: Path) -> None:
        """Found in the station box: the third switch in ten minutes hit StartLimitBurst=."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        for commit in ("1" * 40, "2" * 40):
            tb, _ = _build_stage2_tarball(tmp_path, stage=2, version="0.13.0", commit=commit)
            log_file.write_text("", encoding="utf-8")
            code, out = _run_installer(
                bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
            )
            assert code == 0, out
        install_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        log_file.write_text("", encoding="utf-8")
        code, out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert code == 0, out
        rollback_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        for calls in (install_calls, rollback_calls):
            resets = [i for i, c in enumerate(calls) if c[0] == "reset-failed"]
            assert len(resets) == 1, calls
            assert {
                "silvasonic-bats.service",
                "silvasonic-birdnet.service",
                "silvasonic.target",
            } <= set(calls[resets[0]]), calls
            assert not any("silvasonic-recorder@" in arg for arg in calls[resets[0]]), calls
            assert resets[0] < min(
                i
                for i, c in enumerate(calls)
                if c[0] == "restart" and c[-1].startswith("silvasonic")
            ), calls

    def test_a_refused_start_limit_reset_never_fails_a_run(self, tmp_path: Path) -> None:
        """The reset exits 1 for a unit systemd has not loaded yet."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, sys_state = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        args = ["--root", str(root), "install", "--skip-models", str(tb)]
        code, out = _run_installer(bin_dir, args)
        assert code == 0, out
        reset = next(
            c["args"] for c in _read_calls(log_file) if "reset-failed" in c.get("args", [])
        )

        # The path that only starts a stopped target resets the counters as well.
        units = [unit for unit in reset if unit != "caddy.service"]
        state = json.loads(sys_state.read_text(encoding="utf-8"))
        state["units"]["silvasonic.target"]["active"] = False
        state["fail_cmds"] = {" ".join(units): [1, "Unit not loaded."]}
        sys_state.write_text(json.dumps(state), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")
        code, out = _run_installer(bin_dir, args)
        assert code == 0, out
        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert calls.index(units) < calls.index(["start", "silvasonic.target"]), calls

    def test_c3_f2_d2_clear_marker_with_inactive_target_starts_and_enables_target(
        self, tmp_path: Path
    ) -> None:
        """Chief F2/D2/D3: clear marker + inactive target -> rerun enables & starts target."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, sys_state = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)])[0]
            == 0
        )
        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        assert (
            json.loads(state_path.read_text(encoding="utf-8")).get("stage2_start_pending") is False
        )

        # Simulate silvasonic.target stopped while marker is clear.
        st = json.loads(sys_state.read_text(encoding="utf-8"))
        st["units"]["silvasonic.target"]["active"] = False
        sys_state.write_text(json.dumps(st), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        c2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert c2 == 0, out2
        assert out2["changed"] is True, out2
        assert out2.get("started_stage2_units") == ["silvasonic.target"], out2
        calls2 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["enable", "silvasonic.target"] in calls2, calls2
        assert ["start", "silvasonic.target"] in calls2, calls2

        # Third run with target now active and marker clear reports changed=False.
        log_file.write_text("", encoding="utf-8")
        c3, out3 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert c3 == 0, out3
        assert out3["changed"] is False, out3

    def test_c3_d3_stage2_enables_disables_target_and_stage1_keeps_exact_state_keys(
        self, tmp_path: Path
    ) -> None:
        """Chief D2/D3: Stage 1 never writes stage2_start_pending or calls enable/disable."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_s1a, _ = _build_stage2_tarball(tmp_path, version="0.12.0", commit="1" * 40, stage=1)
        tb_s1b, _ = _build_stage2_tarball(tmp_path, version="0.12.1", commit="2" * 40, stage=1)
        tb_s2, _ = _build_stage2_tarball(tmp_path, version="0.14.0", commit="3" * 40, stage=2)

        log_file.write_text("", encoding="utf-8")
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1a)])[0] == 0
        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        s1_state = json.loads(state_path.read_text(encoding="utf-8"))
        assert list(s1_state.keys()) == ["release", "files", "reloads_pending"], s1_state
        calls_s1 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert not any(a and a[0] in ("enable", "disable") for a in calls_s1), calls_s1

        # Stage 1 -> Stage 1 upgrade + rollback: still never enable/disable or write marker.
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1b)])[0] == 0
        log_file.write_text("", encoding="utf-8")
        assert _run_installer(bin_dir, ["--root", str(root), "rollback"])[0] == 0
        calls_rb1 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert not any(a and a[0] in ("enable", "disable") for a in calls_rb1), calls_rb1
        assert list(json.loads(state_path.read_text(encoding="utf-8")).keys()) == [
            "release",
            "files",
            "reloads_pending",
        ]

        # Stage 1 -> Stage 2 enables silvasonic.target; rollback to Stage 1 disables it.
        log_file.write_text("", encoding="utf-8")
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_s2),
                ],
            )[0]
            == 0
        )
        calls_s2 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["enable", "silvasonic.target"] in calls_s2, calls_s2

        log_file.write_text("", encoding="utf-8")
        assert _run_installer(bin_dir, ["--root", str(root), "rollback"])[0] == 0
        calls_rb2 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["disable", "silvasonic.target"] in calls_rb2, calls_rb2
        assert "stage2_start_pending" not in json.loads(state_path.read_text(encoding="utf-8"))

    def test_stage2_dry_run_leaves_tree_hash_completely_unchanged(self, tmp_path: Path) -> None:
        """R2(g): --dry-run on Stage 2 install writes zero bytes under --root."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        before = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        assert out["ok"] is True
        assert out["dry_run"] is True
        assert out["actions"]
        assert _tree_digest(root) == before
        calls = _read_calls(log_file)
        assert not any(
            c["tool"] in ("udevadm", "systemd-tmpfiles")
            or (
                c["tool"] == "systemctl"
                and c["args"]
                and c["args"][0] in ("daemon-reload", "restart", "start", "stop")
            )
            for c in calls
        )

    def test_outermost_json_boundary_and_b5_secret_redaction(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R2(h) & B5: unhandled exceptions emit one JSON object; gateway.env markers redacted."""
        inst = _load_module("silvasonic_install_b5", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        marker_hash = "$2a$14$MarkerGatewaySecretHashValue0123456789ABCDEFabcdef"
        marker_user = "marker_gateway_secret_user_99"
        gw_env = root / "etc" / "silvasonic" / "gateway.env"
        gw_env.write_text(
            f"SILVASONIC_GATEWAY_USER={marker_user}\n"
            f"SILVASONIC_GATEWAY_PASSWORD_HASH={marker_hash}\n",
            encoding="utf-8",
        )
        gw_env.chmod(0o600)

        # 1. Failing external tool (InstallerError) whose stderr contains gateway.env marker.
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        fail_bin, _, _ = _install_fake_tools(
            tmp_path / "fail-step",
            root=root,
            fail_systemctl_cmd={
                "restart caddy.service": (
                    1,
                    f"caddy config error: SILVASONIC_GATEWAY_USER={marker_user} hash={marker_hash}",
                )
            },
        )
        proc = _run_installer_raw(
            fail_bin, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert proc.returncode != 0
        payload1 = json.loads(proc.stdout)
        assert payload1["ok"] is False
        assert marker_hash not in proc.stdout
        assert marker_hash not in proc.stderr
        assert marker_user not in proc.stdout
        assert marker_user not in proc.stderr

        # 2. Injected unhandled exception inside main() with marker in error text.
        def _crash(args: Any) -> dict[str, Any]:
            steps = getattr(args, "_completed_steps", None)
            if isinstance(steps, list):
                steps.append("step-before-crash")
            raise RuntimeError(
                f"unexpected boom with SILVASONIC_GATEWAY_USER={marker_user} and {marker_hash}"
            )

        monkeypatch.setattr(inst, "cmd_status", _crash)
        rc = inst.main(["--root", str(root), "status"])
        captured = capsys.readouterr()

        assert rc == inst.EXIT_ERROR
        payload2 = json.loads(captured.out)
        assert payload2["ok"] is False
        assert payload2["error_type"] == "RuntimeError"
        assert payload2["completed_steps"] == ["step-before-crash"]
        assert "traceback" in payload2 and isinstance(payload2["traceback"], str)
        assert "Traceback" in payload2["traceback"]
        assert "Traceback" not in captured.err
        assert marker_hash not in captured.out
        assert marker_hash not in captured.err
        assert marker_user not in captured.out
        assert marker_user not in captured.err

    def test_l2_b5_redaction_keeps_non_secret_paths_and_identifiers_intact(
        self, tmp_path: Path
    ) -> None:
        """L2/B5: non-secret env values like 'silvasonic' or data paths must not mangle JSON."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        (root / "etc" / "silvasonic" / "gateway.env").write_text(
            "SILVASONIC_GATEWAY_USER=silvasonic\n"
            "SILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdef\n",
            encoding="utf-8",
        )
        (root / "etc" / "silvasonic" / "fleet.env").write_text(
            "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
            "SILVASONIC_FLEET_TOKEN=sft_secret_fleet_token_999\n",
            encoding="utf-8",
        )
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        key_path = root / "etc" / "silvasonic" / "credentials" / "encryption-key"
        assert out["encryption_key_path"] == str(key_path), out["encryption_key_path"]
        assert "<REDACTED>" not in out["encryption_key_path"]
        assert all("<REDACTED>" not in a for a in out["actions"]), out["actions"]

        # Verbatim env line and actual secrets are still scrubbed if leaked in an error.
        inst = _load_module("silvasonic_install_l2", _INSTALL_SCRIPT)
        scrubbed = inst._redact_secrets(
            "leaked SILVASONIC_GATEWAY_USER=silvasonic and sft_secret_fleet_token_999",
            root=root,
        )
        assert "SILVASONIC_GATEWAY_USER=silvasonic" not in scrubbed
        assert "sft_secret_fleet_token_999" not in scrubbed

    def test_r2_f4_non_secret_env_value_never_mangles_stage1_or_stage2_json(
        self, tmp_path: Path
    ) -> None:
        """R2 F4/F2: non-secret env values like STATION_LABEL=recorder never mangle JSON."""
        root, _ = _setup_station_root(tmp_path)
        rec = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec])
        _init_station_env(bin_dir, root)
        (root / "etc" / "silvasonic" / "fleet.env").write_text(
            "SILVASONIC_FLEET_STATION_LABEL=recorder\n"
            "SILVASONIC_FLEET_TOKEN=sft_secret_f4_token_999\n",
            encoding="utf-8",
        )
        tb, rel = _build_stage2_tarball(tmp_path, stage=1)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb)]
        )
        assert code == 0, out
        assert out["release_id"] == rel
        assert out["restarted_units"] == [rec], out["restarted_units"]
        assert all("<REDACTED>" not in a for a in out["actions"]), out["actions"]

        # Full env line and secret-key token MUST still be scrubbed if leaked in an error.
        inst = _load_module("silvasonic_install_r2_f4", _INSTALL_SCRIPT)
        scrubbed = inst._redact_secrets(
            "leaked SILVASONIC_FLEET_STATION_LABEL=recorder and sft_secret_f4_token_999",
            root=root,
        )
        assert "SILVASONIC_FLEET_STATION_LABEL=recorder" not in scrubbed
        assert "sft_secret_f4_token_999" not in scrubbed

    def test_l5_streaming_tarball_verify_and_unpack_avoids_holding_full_bundle_in_ram(
        self, tmp_path: Path
    ) -> None:
        """L5: Stage 2 tarball verification and unpack stream in O(1) RAM without full buffering."""
        inst = _load_module("silvasonic_install_l5", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)

        blob_size = 16 * 1024 * 1024  # 16 MiB compressible runtime blob (~1 KiB zstd)
        large_blob = b"\x00" * blob_size
        large_sha = hashlib.sha256(large_blob).hexdigest()
        tb, rel_id = _build_stage2_tarball(
            tmp_path,
            stage=2,
            extra_files={"venv/lib/large_runtime.bin": (large_blob, False)},
        )
        del large_blob  # Release test copy before measuring installer peak RAM.

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            manifest, host_files, got_id = inst._read_and_verify_tarball(tb)
            _, peak_verify = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert got_id == rel_id
        # Verification must stream members and NEVER retain large non-host artifacts in RAM.
        assert "venv/lib/large_runtime.bin" not in host_files
        assert "manifest.json" in host_files
        assert peak_verify < 8 * 1024 * 1024, (
            f"verify buffered too much RAM: {peak_verify} bytes for a {blob_size}-byte member"
        )

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            rel_dir = inst._unpack_release(root, rel_id, manifest, host_files, tarball_path=tb)
            _, peak_unpack = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak_unpack < 8 * 1024 * 1024, (
            f"unpack buffered too much RAM: {peak_unpack} bytes for a {blob_size}-byte member"
        )
        unpacked = rel_dir / "venv" / "lib" / "large_runtime.bin"
        assert unpacked.is_file()
        assert unpacked.stat().st_size == blob_size
        actual_sha = hashlib.sha256()
        with unpacked.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                actual_sha.update(chunk)
        assert actual_sha.hexdigest() == large_sha

    def test_rv1_l2_cli_usage_error_emits_single_json_with_exit_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """RV1 L2: CLI usage errors return exit code 2 with one valid JSON object on stdout."""
        inst = _load_module("silvasonic_install_rv1_l2", _INSTALL_SCRIPT)
        capsys.readouterr()
        rc = inst.main(["install"])
        captured = capsys.readouterr()
        assert rc == inst.EXIT_USAGE == 2
        payload = json.loads(captured.out.strip())
        assert payload["ok"] is False
        assert payload["exit_code"] == 2
        assert "tarball" in payload["error"].lower()

        # Subprocess invocation with unknown option also prints one JSON object on stdout.
        proc_bad = subprocess.run(
            [sys.executable, str(_INSTALL_SCRIPT), "--root", str(tmp_path), "--bogus-flag"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode == 2
        bad_payload = json.loads(proc_bad.stdout.strip())
        assert bad_payload["ok"] is False
        assert bad_payload["exit_code"] == 2

        # --help continues to print human-readable help and exit 0.
        proc_help = subprocess.run(
            [sys.executable, str(_INSTALL_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_help.returncode == 0
        assert "exit codes" in proc_help.stdout.lower()

    def test_rv2_l1_non_secret_gateway_env_user_does_not_mangle_actions_while_hash_redacted(
        self, tmp_path: Path
    ) -> None:
        """RV2 L1: non-secret gateway.env user never mangles paths; hash & env line scrubbed."""
        pw_hash = "$2a$14$Rv2GatewaySecretHashValue0123456789ABCDEFabcdef123"

        # Case A: SILVASONIC_GATEWAY_USER=silva must NOT mangle /opt/silvasonic/... in actions.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root_a, _ = _setup_station_root(ca)
        bin_a, _, _ = _install_fake_tools(ca, root=root_a)
        _init_station_env(bin_a, root_a)
        (root_a / "etc" / "silvasonic" / "gateway.env").write_text(
            f"SILVASONIC_GATEWAY_USER=silva\nSILVASONIC_GATEWAY_PASSWORD_HASH={pw_hash}\n",
            encoding="utf-8",
        )
        tb_a, _ = _build_stage2_tarball(ca, stage=2)
        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_a)]
        )
        assert code_a == 0, out_a
        mangled = [a for a in out_a["actions"] if "<REDACTED>" in a]
        assert not mangled, f"non-secret gateway user mangled actions: {mangled[:5]}"
        assert pw_hash not in json.dumps(out_a)

        # Case B: SILVASONIC_GATEWAY_USER=data must NOT mangle 'database' in errors, while
        # verbatim env line SILVASONIC_GATEWAY_USER=data and password hash ARE still scrubbed.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, _ = _setup_station_root(cb)
        bin_b, _, _ = _install_fake_tools(
            cb,
            root=root_b,
            fail_systemctl_cmd={
                "restart caddy.service": (
                    1,
                    "caddy failed near /var/lib/silvasonic/database/silvasonic.db "
                    f"with SILVASONIC_GATEWAY_USER=data hash={pw_hash}",
                )
            },
        )
        _init_station_env(bin_b, root_b)
        (root_b / "etc" / "silvasonic" / "gateway.env").write_text(
            f"SILVASONIC_GATEWAY_USER=data\nSILVASONIC_GATEWAY_PASSWORD_HASH={pw_hash}\n",
            encoding="utf-8",
        )
        tb_b, _ = _build_stage2_tarball(cb, stage=2)
        proc_b = _run_installer_raw(
            bin_b, ["--root", str(root_b), "install", "--skip-models", str(tb_b)]
        )
        assert proc_b.returncode != 0
        out_b = json.loads(proc_b.stdout)
        assert "/var/lib/silvasonic/database/silvasonic.db" in out_b["error"], out_b["error"]
        assert pw_hash not in proc_b.stdout and pw_hash not in proc_b.stderr
        assert "SILVASONIC_GATEWAY_USER=data" not in proc_b.stdout
        assert "SILVASONIC_GATEWAY_USER=data" not in proc_b.stderr

    def test_rv3_l1_json_boundary_covers_result_serialization_and_broken_pipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """RV3 L1 / S11-2: outermost JSON boundary covers result redaction, dumps, and stdout."""
        inst = _load_module("silvasonic_install_rv3_l1", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        secret_hash = "$2a$14$Rv3BoundarySecretHash0123456789ABCDEFabcdef12345"
        (root / "etc" / "silvasonic").mkdir(parents=True, exist_ok=True)
        (root / "etc" / "silvasonic" / "gateway.env").write_text(
            f"SILVASONIC_GATEWAY_PASSWORD_HASH={secret_hash}\n", encoding="utf-8"
        )

        # Case A: Non-JSON-serializable value in a command's success result.
        with monkeypatch.context() as mp:
            mp.setattr(inst, "cmd_status", lambda _args: {"ok": True, "bad": object()})
            capsys.readouterr()
            rc_a = inst.main(["--root", str(root), "status"])
            cap_a = capsys.readouterr()
        assert rc_a == inst.EXIT_ERROR
        out_a = json.loads(cap_a.out)
        assert out_a["ok"] is False
        assert out_a["exit_code"] == inst.EXIT_ERROR
        assert out_a["command"] == "status"
        assert out_a["error_type"] == "TypeError"
        assert "traceback" in out_a
        assert "TypeError" in cap_a.err

        # Case B: Non-JSON-serializable value inside InstallerError.extra.
        def _raise_bad_extra(_args: Any) -> dict[str, Any]:
            raise inst.InstallerError(
                inst.EXIT_PRECONDITION, "bad extra payload", extra={"bad": object()}
            )

        with monkeypatch.context() as mp:
            mp.setattr(inst, "cmd_status", _raise_bad_extra)
            capsys.readouterr()
            rc_b = inst.main(["--root", str(root), "status"])
            cap_b = capsys.readouterr()
        assert rc_b == inst.EXIT_ERROR
        out_b = json.loads(cap_b.out)
        assert out_b["ok"] is False
        assert out_b["error_type"] == "TypeError"

        # Case C: Exception raised during _redact_json still produces redacted JSON and stderr.
        def _boom_redact(_obj: Any, *, root: Path | None = None) -> Any:
            raise RuntimeError(f"redaction failed near {secret_hash}")

        with monkeypatch.context() as mp:
            mp.setattr(inst, "cmd_status", lambda _args: {"ok": True})
            mp.setattr(inst, "_redact_json", _boom_redact)
            capsys.readouterr()
            rc_c = inst.main(["--root", str(root), "status"])
            cap_c = capsys.readouterr()
        assert rc_c == inst.EXIT_ERROR
        out_c = json.loads(cap_c.out)
        assert out_c["ok"] is False
        assert out_c["error_type"] == "RuntimeError"
        assert secret_hash not in cap_c.out
        assert secret_hash not in cap_c.err

        # Case D: BrokenPipeError on stdout is caught without leaking a raw Python traceback.
        def _broken_write(_text: str) -> int:
            raise BrokenPipeError("broken stdout pipe")

        with monkeypatch.context() as mp:
            mp.setattr(inst, "cmd_status", lambda _args: {"ok": True})
            capsys.readouterr()
            mp.setattr(sys.stdout, "write", _broken_write)
            rc_d = inst.main(["--root", str(root), "status"])
        cap_d = capsys.readouterr()
        assert rc_d == inst.EXIT_ERROR
        assert "BrokenPipeError" in cap_d.err


def _make_zip_file(dest: Path, members: dict[str, bytes]) -> tuple[Path, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return dest, hashlib.sha256(dest.read_bytes()).hexdigest()


@pytest.mark.unit
class TestStage2ModelStaging:
    """R2(c): stdlib exact-path ML model verification and atomic staging."""

    def test_stages_direct_onnx_null_size_label_and_exact_path_whl_and_zip_from_cache(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        cache_dir = tmp_path / "models-cache"
        cache_dir.mkdir()

        # 1. Direct .onnx asset with explicit size_bytes.
        onnx_bytes = b"ONNX-FAKE-WEIGHTS-V3" * 64
        (cache_dir / "birdnet").mkdir(parents=True)
        (cache_dir / "birdnet" / "BirdNET_V3.onnx").write_bytes(onnx_bytes)

        # 2. Direct label file with size_bytes=None (SHA-256 only).
        label_bytes = b"Turdus merula_Amsel\nErithacus rubecula_Rotkehlchen\n"
        (cache_dir / "BirdNET_Labels_de.txt").write_bytes(label_bytes)

        # 3. Wheel (.whl) archive with two members verified via exact path.
        v24_weights = b"TFLITE-V24-WEIGHTS" * 32
        v24_labels = b"Turdus merula_Eurasian Blackbird\n"
        whl_path, whl_sha = _make_zip_file(
            cache_dir / "birdnetlib-0.18.1-py3-none-any.whl",
            {
                "birdnetlib/models/analyzer/V24_Model.tflite": v24_weights,
                "birdnetlib/models/analyzer/V24_Labels.txt": v24_labels,
            },
        )
        _ = whl_path
        whl_url = "https://example.invalid/wheels/birdnetlib-0.18.1-py3-none-any.whl"

        # 4. Zenodo-style .zip archive with a decoy file sharing the same basename.
        geo_bytes = b"GEO-ONNX-EXACT-MEMBER" * 16
        decoy_bytes = b"DECOY-WRONG-DIRECTORY" * 16
        zip_path, zip_sha = _make_zip_file(
            cache_dir / "archives" / "BirdNET_Geomodel.zip",
            {
                "other/Geo.onnx": decoy_bytes,
                "BirdNET_Geomodel/Geo.onnx": geo_bytes,
            },
        )
        _ = zip_path
        zenodo_url = "https://example.invalid/records/12345/files/BirdNET_Geomodel.zip/content"

        models = [
            {
                "id": "birdnet-v3-onnx",
                "path": "birdnet/BirdNET_V3.onnx",
                "source_url": "https://example.invalid/models/BirdNET_V3.onnx",
                "size_bytes": len(onnx_bytes),
                "sha256": hashlib.sha256(onnx_bytes).hexdigest(),
                "license": "CC-BY-NC-SA-4.0",
            },
            {
                "id": "birdnet-labels-de",
                "path": "birdnet/BirdNET_Labels_de.txt",
                "source_url": "https://example.invalid/labels/BirdNET_Labels_de.txt",
                "size_bytes": None,
                "sha256": hashlib.sha256(label_bytes).hexdigest(),
                "license": "MIT",
            },
            {
                "id": "birdnet-v24-weights",
                "path": "birdnet/V24_Model.tflite",
                "source_url": whl_url,
                "size_bytes": len(v24_weights),
                "sha256": hashlib.sha256(v24_weights).hexdigest(),
                "license": "MIT",
                "archive_url": whl_url,
                "archive_sha256": whl_sha,
                "archive_member": "birdnetlib/models/analyzer/V24_Model.tflite",
            },
            {
                "id": "birdnet-v24-labels",
                "path": "birdnet/V24_Labels.txt",
                "source_url": whl_url,
                "size_bytes": None,
                "sha256": hashlib.sha256(v24_labels).hexdigest(),
                "license": "MIT",
                "archive_url": whl_url,
                "archive_sha256": whl_sha,
                "archive_member": "birdnetlib/models/analyzer/V24_Labels.txt",
            },
            {
                "id": "birdnet-v3-geo",
                "path": "birdnet/Geo.onnx",
                "source_url": zenodo_url,
                "size_bytes": len(geo_bytes),
                "sha256": hashlib.sha256(geo_bytes).hexdigest(),
                "license": "CC-BY-NC-SA-4.0",
                "archive_url": zenodo_url,
                "archive_sha256": zip_sha,
                "archive_member": "BirdNET_Geomodel/Geo.onnx",
            },
        ]

        tb, rel_id = _build_stage2_tarball(tmp_path, stage=2, models=models)
        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--models-cache", str(cache_dir), str(tb)],
        )
        assert code == 0, out
        assert out["ok"] is True
        assert out["release_id"] == rel_id
        assert out["models"]["fetched"] == 5
        assert out["models"]["skipped"] == 0

        models_dir = data_dir / "models"
        expected_map = {
            "birdnet/BirdNET_V3.onnx": onnx_bytes,
            "birdnet/BirdNET_Labels_de.txt": label_bytes,
            "birdnet/V24_Model.tflite": v24_weights,
            "birdnet/V24_Labels.txt": v24_labels,
            "birdnet/Geo.onnx": geo_bytes,
        }
        for rel, expected in expected_map.items():
            fp = models_dir / rel
            assert fp.is_file(), f"missing staged model {fp}"
            assert fp.read_bytes() == expected
            assert (fp.stat().st_mode & 0o777) == 0o644

        # Second install WITHOUT --models-cache skips all 5 valid files offline (idempotent).
        code2, out2 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])
        assert code2 == 0, out2
        assert out2["already_current"] is True
        assert out2["changed"] is False
        assert out2["models"]["fetched"] == 0
        assert out2["models"]["skipped"] == 5

    def test_refuses_wrong_exact_archive_member_path_even_when_basename_matches(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        cache_dir = tmp_path / "cache"
        member_bytes = b"MODEL-DATA"
        _, whl_sha = _make_zip_file(
            cache_dir / "pkg.whl",
            {"wrong/prefix/Model.tflite": member_bytes},
        )
        whl_url = "https://example.invalid/wheels/pkg.whl"
        models = [
            {
                "id": "m1",
                "path": "birdnet/Model.tflite",
                "source_url": whl_url,
                "size_bytes": len(member_bytes),
                "sha256": hashlib.sha256(member_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": whl_url,
                "archive_sha256": whl_sha,
                "archive_member": "expected/prefix/Model.tflite",
            }
        ]
        tb, _ = _build_stage2_tarball(tmp_path, stage=2, models=models)
        etc_before = _tree_digest(root / "etc")

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--models-cache", str(cache_dir), str(tb)],
        )
        assert code == 4, out
        assert out["ok"] is False
        assert "member" in out["error"].lower()
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root / "etc") == etc_before
        assert not (data_dir / "models" / "birdnet" / "Model.tflite").exists()

    @pytest.mark.parametrize(
        ("bad_path", "bad_member"),
        [
            ("birdnet/ok.tflite", "../escape.tflite"),
            ("birdnet/ok.tflite", "/abs/path.tflite"),
            ("birdnet/ok.tflite", "a/../../escape.tflite"),
            ("../escape.onnx", None),
            ("/etc/evil.onnx", None),
        ],
    )
    def test_refuses_path_traversal_in_model_path_or_archive_member(
        self, tmp_path: Path, bad_path: str, bad_member: str | None
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        entry: dict[str, Any] = {
            "id": "evil-model",
            "path": bad_path,
            "source_url": "https://example.invalid/models/pkg.zip",
            "size_bytes": 10,
            "sha256": "a" * 64,
            "license": "MIT",
        }
        if bad_member is not None:
            entry["archive_url"] = "https://example.invalid/models/pkg.zip"
            entry["archive_member"] = bad_member

        tb, _ = _build_stage2_tarball(tmp_path, stage=2, models=[entry], validate_manifest=False)
        before = _tree_digest(root)

        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])
        assert code == 4, out
        assert out["ok"] is False
        assert _tree_digest(root) == before

    @pytest.mark.parametrize(
        "tamper_mode",
        [
            "tampered_archive_sha256",
            "tampered_member_sha256",
            "tampered_direct_size",
            "tampered_direct_sha256",
        ],
    )
    def test_refuses_tampered_archive_member_or_direct_model(
        self, tmp_path: Path, tamper_mode: str
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        good_bytes = b"VERIFIED-WEIGHTS-BYTES"
        tampered_bytes = b"TAMPERED-WEIGHTS-BYTES"
        assert len(good_bytes) == len(tampered_bytes)

        if tamper_mode == "tampered_archive_sha256":
            _, real_sha = _make_zip_file(cache_dir / "arc.zip", {"dir/w.bin": good_bytes})
            bad_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]
            models = [
                {
                    "id": "m",
                    "path": "bats/w.bin",
                    "source_url": "https://example.invalid/arc.zip",
                    "size_bytes": len(good_bytes),
                    "sha256": hashlib.sha256(good_bytes).hexdigest(),
                    "license": "MIT",
                    "archive_url": "https://example.invalid/arc.zip",
                    "archive_sha256": bad_sha,
                    "archive_member": "dir/w.bin",
                }
            ]
        elif tamper_mode == "tampered_member_sha256":
            _, real_sha = _make_zip_file(cache_dir / "arc.zip", {"dir/w.bin": tampered_bytes})
            models = [
                {
                    "id": "m",
                    "path": "bats/w.bin",
                    "source_url": "https://example.invalid/arc.zip",
                    "size_bytes": len(good_bytes),
                    "sha256": hashlib.sha256(good_bytes).hexdigest(),
                    "license": "MIT",
                    "archive_url": "https://example.invalid/arc.zip",
                    "archive_sha256": real_sha,
                    "archive_member": "dir/w.bin",
                }
            ]
        elif tamper_mode == "tampered_direct_size":
            (cache_dir / "w.onnx").write_bytes(good_bytes + b"extra")
            models = [
                {
                    "id": "m",
                    "path": "bats/w.onnx",
                    "source_url": "https://example.invalid/w.onnx",
                    "size_bytes": len(good_bytes),
                    "sha256": hashlib.sha256(good_bytes).hexdigest(),
                    "license": "MIT",
                }
            ]
        else:
            (cache_dir / "w.onnx").write_bytes(tampered_bytes)
            models = [
                {
                    "id": "m",
                    "path": "bats/w.onnx",
                    "source_url": "https://example.invalid/w.onnx",
                    "size_bytes": len(good_bytes),
                    "sha256": hashlib.sha256(good_bytes).hexdigest(),
                    "license": "MIT",
                }
            ]

        tb, _ = _build_stage2_tarball(tmp_path, stage=2, models=models)
        etc_before = _tree_digest(root / "etc")

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--models-cache", str(cache_dir), str(tb)],
        )
        assert code == 4, out
        assert out["ok"] is False
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root / "etc") == etc_before
        models_dir = data_dir / "models"
        if models_dir.exists():
            leftovers = [p for p in models_dir.rglob("*") if p.is_file()]
            assert leftovers == [], f"partial/tampered model files left behind: {leftovers}"

    def test_archive_downloaded_once_and_direct_vs_archive_decided_strictly_by_archive_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_module("silvasonic_install_models_once", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        owner = inst.resolve_data_root_owner(root, "/var/lib/silvasonic")
        env = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")

        # Direct asset whose source_url happens to end with .zip (archive_url is None -> direct!).
        direct_zip_bytes = b"RAW-DIRECT-FILE-NOT-EXTRACTED"
        # Archive asset whose archive_url has NO .zip extension (archive_url is set -> archive!).
        m1_bytes = b"ARCHIVE-MEMBER-1"
        m2_bytes = b"ARCHIVE-MEMBER-2"
        arc_path, arc_sha = _make_zip_file(
            tmp_path / "server-archive",
            {"sub/a.bin": m1_bytes, "sub/b.bin": m2_bytes},
        )
        arc_bytes = arc_path.read_bytes()

        downloads: list[str] = []

        def _fake_urlopen(req: Any, timeout: float = 120.0) -> io.BytesIO:
            _ = timeout
            url = req.full_url if hasattr(req, "full_url") else str(req)
            downloads.append(url)
            if url == "https://example.invalid/direct/blob.zip":
                return io.BytesIO(direct_zip_bytes)
            if url == "https://example.invalid/download/bundle":
                return io.BytesIO(arc_bytes)
            raise AssertionError(f"unexpected URL {url}")

        monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

        models = [
            {
                "id": "direct-zip-named",
                "path": "bats/blob.zip",
                "source_url": "https://example.invalid/direct/blob.zip",
                "size_bytes": len(direct_zip_bytes),
                "sha256": hashlib.sha256(direct_zip_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": None,
            },
            {
                "id": "arc-m1",
                "path": "birdnet/a.bin",
                "source_url": "https://example.invalid/download/bundle",
                "size_bytes": len(m1_bytes),
                "sha256": hashlib.sha256(m1_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": "https://example.invalid/download/bundle",
                "archive_sha256": arc_sha,
                "archive_member": "sub/a.bin",
            },
            {
                "id": "arc-m2",
                "path": "birdnet/b.bin",
                "source_url": "https://example.invalid/download/bundle",
                "size_bytes": len(m2_bytes),
                "sha256": hashlib.sha256(m2_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": "https://example.invalid/download/bundle",
                "archive_sha256": arc_sha,
                "archive_member": "sub/b.bin",
            },
        ]

        res = inst._stage_models(
            root,
            env,
            owner,
            models,
            models_cache=None,
            dry_run=False,
            actions=[],
        )
        assert res["fetched"] == 3
        assert downloads == [
            "https://example.invalid/direct/blob.zip",
            "https://example.invalid/download/bundle",
        ], f"expected archive downloaded exactly once, got {downloads}"
        assert (data_dir / "models" / "bats" / "blob.zip").read_bytes() == direct_zip_bytes
        assert (data_dir / "models" / "birdnet" / "a.bin").read_bytes() == m1_bytes
        assert (data_dir / "models" / "birdnet" / "b.bin").read_bytes() == m2_bytes

    def test_skip_models_and_dry_run_model_planning(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        models = [
            {
                "id": "unreachable",
                "path": "bats/m.onnx",
                "source_url": "https://example.invalid/unreachable/m.onnx",
                "size_bytes": 4,
                "sha256": hashlib.sha256(b"abcd").hexdigest(),
                "license": "MIT",
            }
        ]
        tb, _ = _build_stage2_tarball(tmp_path, stage=2, models=models)

        # Dry-run with models writes zero bytes and touches zero network.
        before = _tree_digest(root)
        code_dry, out_dry = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", str(tb)]
        )
        assert code_dry == 0, out_dry
        assert _tree_digest(root) == before
        assert any("bats/m.onnx" in a for a in out_dry["actions"])

        # --skip-models installs cleanly without fetching unreachable model.
        code_skip, out_skip = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code_skip == 0, out_skip
        assert out_skip["ok"] is True
        assert out_skip["models"]["skipped_all"] is True

    def test_c3_f5_fifo_at_model_path_refused_immediately_without_blocking(
        self, tmp_path: Path
    ) -> None:
        """Chief F5: FIFO at a model target path is refused immediately with O_NONBLOCK."""
        import signal as sig_mod

        inst = _load_module("silvasonic_install_c3_f5", _INSTALL_SCRIPT)
        _root, data_dir = _setup_station_root(tmp_path)
        fifo_path = data_dir / "models" / "bats" / "model.onnx"
        fifo_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo_path)

        asset = inst._ModelAsset(
            id="bats-fifo",
            path="bats/model.onnx",
            source_url="https://example.invalid/bats/model.onnx",
            size_bytes=4,
            sha256=hashlib.sha256(b"abcd").hexdigest(),
            license="MIT",
            archive_url=None,
            archive_sha256=None,
            archive_member=None,
        )

        def _alarm_handler(_signum: int, _frame: Any) -> None:
            raise TimeoutError("blocked opening FIFO at model path (missing O_NONBLOCK)")

        prev_handler = sig_mod.signal(sig_mod.SIGALRM, _alarm_handler)
        sig_mod.alarm(2)
        try:
            with pytest.raises(inst.InstallerError) as exc_info:
                inst._check_existing_model(data_dir, asset)
        finally:
            sig_mod.alarm(0)
            sig_mod.signal(sig_mod.SIGALRM, prev_handler)

        assert exc_info.value.code == inst.EXIT_VERIFICATION
        assert "not a regular file" in str(exc_info.value).lower()

    def test_c3_f6_model_sources_bounded_declared_size_stream_cap_and_models_staging_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Chief F6: Content-Length/file_size refused upfront, stream capped at size+1, no /tmp."""
        inst = _load_module("silvasonic_install_c3_f6", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        env = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")
        owner = inst.resolve_data_root_owner(root, env.data_root)

        # A) HTTP Content-Length larger than manifest size_bytes -> refused before reading a byte.
        read_called = {"count": 0}

        class _TooLargeResp:
            def __init__(self) -> None:
                self.headers = {"Content-Length": "99999"}
                self._sent = False

            def read(self, n: int = -1) -> bytes:
                read_called["count"] += 1
                if self._sent:
                    return b""
                self._sent = True
                return b"X" * min(n if n > 0 else 1024, 1024)

            def __enter__(self) -> _TooLargeResp:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        monkeypatch.setattr(inst.urllib.request, "urlopen", lambda req, timeout=0: _TooLargeResp())
        model_a = [
            {
                "id": "too-large-hdr",
                "path": "bats/small.onnx",
                "source_url": "https://example.invalid/small.onnx",
                "size_bytes": 16,
                "sha256": hashlib.sha256(b"0" * 16).hexdigest(),
                "license": "MIT",
            }
        ]
        with pytest.raises(inst.InstallerError) as exc_a:
            inst._stage_models(
                root, env, owner, model_a, models_cache=None, dry_run=False, actions=[]
            )
        assert exc_a.value.code == inst.EXIT_VERIFICATION
        assert read_called["count"] == 0, "read() was called despite oversized Content-Length"

        # B) HTTP stream omitting Content-Length -> stops at size_bytes + 1 bytes.
        bytes_read = {"total": 0}

        class _EndlessResp:
            def __init__(self) -> None:
                self.headers: dict[str, str] = {}

            def read(self, n: int = -1) -> bytes:
                if bytes_read["total"] >= 1024 * 1024:
                    return b""
                chunk_len = min(n if n > 0 else 65536, 65536)
                bytes_read["total"] += chunk_len
                return b"Z" * chunk_len

            def __enter__(self) -> _EndlessResp:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        monkeypatch.setattr(inst.urllib.request, "urlopen", lambda req, timeout=0: _EndlessResp())
        with pytest.raises(inst.InstallerError) as exc_b:
            inst._stage_models(
                root, env, owner, model_a, models_cache=None, dry_run=False, actions=[]
            )
        assert exc_b.value.code == inst.EXIT_VERIFICATION
        assert bytes_read["total"] <= 17, (
            f"stream did not stop at size_bytes+1 (17); read {bytes_read['total']} bytes"
        )

        # C) Zip archive member with declared file_size > size_bytes refused before writing.
        big_arc_path, big_arc_sha = _make_zip_file(
            tmp_path / "cache" / "big.zip", {"pkg/m.onnx": b"M" * 500}
        )
        install_called = {"count": 0}
        orig_install = inst._install_verified_model_file

        def _spy_install(*args: Any, **kwargs: Any) -> Any:
            install_called["count"] += 1
            return orig_install(*args, **kwargs)

        monkeypatch.setattr(inst, "_install_verified_model_file", _spy_install)
        model_c = [
            {
                "id": "zip-too-big",
                "path": "birdnet/m.onnx",
                "source_url": "https://example.invalid/dl/big.zip",
                "size_bytes": 16,
                "sha256": hashlib.sha256(b"0" * 16).hexdigest(),
                "license": "MIT",
                "archive_url": "https://example.invalid/dl/big.zip",
                "archive_sha256": big_arc_sha,
                "archive_member": "pkg/m.onnx",
            }
        ]
        with pytest.raises(inst.InstallerError) as exc_c:
            inst._stage_models(
                root,
                env,
                owner,
                model_c,
                models_cache=big_arc_path.parent,
                dry_run=False,
                actions=[],
            )
        assert exc_c.value.code == inst.EXIT_VERIFICATION
        assert install_called["count"] == 0, "oversized zip member reached temp-file writer"

        # D) HTTPS archive download is staged below <data_root>/models/, NOT in /tmp.
        monkeypatch.setattr(inst, "_install_verified_model_file", orig_install)
        good_member = b"GOOD-ARCHIVED-MODEL"
        good_arc_path, good_arc_sha = _make_zip_file(
            tmp_path / "remote" / "good.zip", {"pkg/good.onnx": good_member}
        )
        good_arc_bytes = good_arc_path.read_bytes()

        class _ArcResp:
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)
                self.headers = {"Content-Length": str(len(data))}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> _ArcResp:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        staged_paths: list[Path] = []
        orig_dl = inst._download_https_to_file

        def _spy_dl(url: str, out_fh: Any, **kwargs: Any) -> tuple[int, str]:
            staged_paths.append(Path(out_fh.name).resolve())
            return orig_dl(url, out_fh, **kwargs)

        monkeypatch.setattr(
            inst.urllib.request, "urlopen", lambda req, timeout=0: _ArcResp(good_arc_bytes)
        )
        monkeypatch.setattr(inst, "_download_https_to_file", _spy_dl)
        model_d = [
            {
                "id": "remote-arc",
                "path": "birdnet/good.onnx",
                "source_url": "https://example.invalid/dl/good.zip",
                "size_bytes": len(good_member),
                "sha256": hashlib.sha256(good_member).hexdigest(),
                "license": "MIT",
                "archive_url": "https://example.invalid/dl/good.zip",
                "archive_sha256": good_arc_sha,
                "archive_member": "pkg/good.onnx",
            }
        ]
        res = inst._stage_models(
            root, env, owner, model_d, models_cache=None, dry_run=False, actions=[]
        )
        assert res["fetched"] == 1
        assert staged_paths, "expected archive download"
        models_dir_resolved = (data_dir / "models").resolve()
        assert models_dir_resolved in staged_paths[0].parents, (
            f"archive staged outside <data_root>/models/: {staged_paths[0]}"
        )
        # Temporary archive staging directory is cleaned up after _stage_models completes.
        assert not staged_paths[0].exists()

    def test_c3_f7_existing_model_with_different_hash_is_set_aside_never_overwritten(
        self, tmp_path: Path
    ) -> None:
        """Chief F7/B6: model at manifest path with different hash is set aside under dated name."""
        inst = _load_module("silvasonic_install_c3_f7", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        env = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")
        owner = inst.resolve_data_root_owner(root, env.data_root)

        old_bytes = b"OLD-MODEL-BYTES-MUST-SURVIVE"
        new_bytes = b"NEW-VERIFIED-MODEL-WEIGHTS-V2"
        target = data_dir / "models" / "bats" / "model.onnx"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old_bytes)

        cache_dir = tmp_path / "cache"
        (cache_dir / "bats").mkdir(parents=True)
        (cache_dir / "bats" / "model.onnx").write_bytes(new_bytes)

        models = [
            {
                "id": "bats-v2",
                "path": "bats/model.onnx",
                "source_url": "https://example.invalid/bats/model.onnx",
                "size_bytes": len(new_bytes),
                "sha256": hashlib.sha256(new_bytes).hexdigest(),
                "license": "MIT",
            }
        ]
        actions: list[str] = []
        res = inst._stage_models(
            root, env, owner, models, models_cache=cache_dir, dry_run=False, actions=actions
        )
        assert res["fetched"] == 1
        assert target.read_bytes() == new_bytes
        set_asides = sorted(target.parent.glob("model.onnx.replaced-*"))
        assert len(set_asides) == 1, f"expected dated set-aside beside model, got {set_asides}"
        assert set_asides[0].read_bytes() == old_bytes

    def test_rv1_h1_archive_staging_stays_root_owned_0700_and_refuses_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RV1 H1: archive staging never chowns dir to station user and refuses symlink swaps."""
        inst = _load_module("silvasonic_install_rv1_h1", _INSTALL_SCRIPT)
        archive_url = "https://example.invalid/files/birdnet.zip"
        member_bytes = b"VERIFIED-ARCHIVE-MODEL-H1"
        arc_path, arc_sha = _make_zip_file(
            tmp_path / "src" / "birdnet.zip", {"pkg/model.tflite": member_bytes}
        )
        arc_bytes = arc_path.read_bytes()

        class _ArcResp(io.BytesIO):
            def __init__(self, payload: bytes) -> None:
                super().__init__(payload)
                self.headers: dict[str, str] = {"Content-Length": str(len(payload))}

        asset = {
            "id": "birdnet-h1",
            "path": "birdnet/model.tflite",
            "source_url": archive_url,
            "sha256": hashlib.sha256(member_bytes).hexdigest(),
            "license": "CC-BY-NC-SA-4.0",
            "size_bytes": len(member_bytes),
            "archive_url": archive_url,
            "archive_sha256": arc_sha,
            "archive_member": "pkg/model.tflite",
        }

        # Subcase A: Under root (geteuid() == 0), staging dir is NEVER chowned to station user,
        # predictable symlink attacks fail, and archive file uses O_CREAT|O_EXCL|O_NOFOLLOW 0600.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        (data_a / "models").mkdir(parents=True, exist_ok=True)
        bin_a, _, _ = _install_fake_tools(ca, root=root_a)
        monkeypatch.setenv("PATH", f"{bin_a}{os.pathsep}{os.environ.get('PATH', '')}")

        victim = ca / "victim-root-file.conf"
        victim.write_text("ORIGINAL ROOT-OWNED CONTENT\n", encoding="utf-8")
        env_a = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")
        owner_a = inst.OwnerInfo(uid=os.getuid(), gid=os.getgid(), user="station", group="station")

        orig_open = os.open
        chowned_staging: list[str] = []
        dl_opens: list[tuple[int, int, int | None]] = []

        def _spy_chown(path: Any, uid: int, gid: int, **kw: Any) -> None:
            p = Path(str(path))
            if p.name.startswith(".staging-archives-"):
                chowned_staging.append(str(p))
                pred = f".dl-{hashlib.sha256(archive_url.encode()).hexdigest()[:16]}.zip"
                (p / pred).symlink_to(victim)

        def _spy_fchown(fd: int, uid: int, gid: int) -> None:
            return None

        def _spy_open(path: Any, flags: int, mode: int = 0o777, **kw: Any) -> int:
            if isinstance(path, (str, os.PathLike)) and str(path).startswith(".dl-"):
                dl_opens.append((flags, mode, kw.get("dir_fd")))
            return orig_open(path, flags, mode, **kw)

        monkeypatch.setattr(inst.os, "geteuid", lambda: 0)
        monkeypatch.setattr(inst.os, "chown", _spy_chown)
        monkeypatch.setattr(inst.os, "fchown", _spy_fchown)
        monkeypatch.setattr(inst.os, "open", _spy_open)
        monkeypatch.setattr(inst.urllib.request, "urlopen", lambda *a, **k: _ArcResp(arc_bytes))

        res_a = inst._stage_models(
            root_a, env_a, owner_a, [asset], models_cache=None, dry_run=False, actions=[]
        )
        assert res_a["fetched"] == 1
        assert not chowned_staging, (
            f"staging dir must never be chowned to station: {chowned_staging}"
        )
        assert victim.read_text(encoding="utf-8") == "ORIGINAL ROOT-OWNED CONTENT\n"
        assert dl_opens, "archive file must be created via os.open(..., dir_fd=...)"
        required_flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for flags, mode, dir_fd in dl_opens:
            assert (flags & required_flags) == required_flags, oct(flags)
            assert mode == 0o600, oct(mode)
            assert dir_fd is not None
        assert (data_a / "models" / "birdnet" / "model.tflite").read_bytes() == member_bytes
        assert not list((data_a / "models").glob(".staging-archives-*"))

        # Subcase B: Station user swaps .staging-archives-* for a symlink right after mkdir.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        (data_b / "models").mkdir(parents=True, exist_ok=True)
        bin_b, _, _ = _install_fake_tools(cb, root=root_b)
        monkeypatch.setenv("PATH", f"{bin_b}{os.pathsep}{os.environ.get('PATH', '')}")
        victim_dir_b = cb / "victim-dir-b"
        victim_dir_b.mkdir()

        orig_mkdir = os.mkdir

        def _swap_staging_mkdir(path: Any, mode: int = 0o777, **kw: Any) -> None:
            orig_mkdir(path, mode, **kw)
            name = Path(str(path)).name
            if name.startswith(".staging-archives-"):
                target_in_models = data_b / "models" / name
                target_in_models.rmdir()
                target_in_models.symlink_to(victim_dir_b)

        monkeypatch.setattr(inst.os, "open", orig_open)
        monkeypatch.setattr(inst.os, "mkdir", _swap_staging_mkdir)
        with pytest.raises(inst.InstallerError) as exc_b:
            inst._stage_models(
                root_b, env_a, owner_a, [asset], models_cache=None, dry_run=False, actions=[]
            )
        assert exc_b.value.code == inst.EXIT_VERIFICATION
        assert list(victim_dir_b.iterdir()) == []

        # Subcase C: Station user replaces <data_root>/models with a symlink to victim_dir.
        monkeypatch.setattr(inst.os, "mkdir", orig_mkdir)
        cc = tmp_path / "case_c"
        cc.mkdir()
        root_c, data_c = _setup_station_root(cc)
        bin_c, _, _ = _install_fake_tools(cc, root=root_c)
        monkeypatch.setenv("PATH", f"{bin_c}{os.pathsep}{os.environ.get('PATH', '')}")
        victim_dir_c = cc / "victim-dir-c"
        victim_dir_c.mkdir()
        (data_c / "models").symlink_to(victim_dir_c)
        with pytest.raises(inst.InstallerError):
            inst._stage_models(
                root_c, env_a, owner_a, [asset], models_cache=None, dry_run=False, actions=[]
            )
        assert list(victim_dir_c.iterdir()) == []

    def test_rv1_l5_model_set_aside_link_uses_nofollow_and_refuses_swapped_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RV1 L5: set-aside os.link uses follow_symlinks=False and never links a symlink target."""
        inst = _load_module("silvasonic_install_rv1_l5", _INSTALL_SCRIPT)

        # Subcase A: normal regular file uses os.link(..., follow_symlinks=False).
        dir_a = tmp_path / "normal"
        dir_a.mkdir()
        (dir_a / "model.onnx").write_bytes(b"OLD-MODEL")
        orig_link = os.link
        seen_follow: list[Any] = []

        def _spy_link(*args: Any, **kwargs: Any) -> None:
            seen_follow.append(kwargs.get("follow_symlinks"))
            orig_link(*args, **kwargs)

        monkeypatch.setattr(inst.os, "link", _spy_link)
        fd_a = os.open(dir_a, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            name_a, via_link = inst._set_aside_existing_model_in_dir(
                fd_a, dir_a, "model.onnx", "bats/model.onnx"
            )
        finally:
            os.close(fd_a)
        assert name_a is not None and via_link is True
        assert seen_follow == [False], f"os.link must pass follow_symlinks=False, got {seen_follow}"

        # Subcase B: symlink swapped in right after lstat must NOT hard-link the victim target.
        monkeypatch.setattr(inst.os, "link", orig_link)
        dir_b = tmp_path / "race"
        dir_b.mkdir()
        victim = tmp_path / "root-secret.conf"
        victim.write_bytes(b"ROOT-SECRET-DATA")
        assert victim.stat().st_nlink == 1
        target_b = dir_b / "model.onnx"
        target_b.write_bytes(b"OLD-MODEL")

        orig_lstat = os.lstat
        swapped = {"done": False}

        def _race_lstat(path: Any, **kwargs: Any) -> os.stat_result:
            st = orig_lstat(path, **kwargs)
            if not swapped["done"] and str(path) == "model.onnx":
                swapped["done"] = True
                target_b.unlink()
                target_b.symlink_to(victim)
            return st

        monkeypatch.setattr(inst.os, "lstat", _race_lstat)
        fd_b = os.open(dir_b, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            with pytest.raises(inst.InstallerError) as exc_b:
                inst._set_aside_existing_model_in_dir(fd_b, dir_b, "model.onnx", "bats/model.onnx")
        finally:
            os.close(fd_b)
        assert exc_b.value.code == inst.EXIT_VERIFICATION
        assert victim.stat().st_nlink == 1, "root victim file was hard-linked into models/!"
        assert list(dir_b.glob("model.onnx.replaced-*")) == []

    def test_offline_models_stages_from_cache_and_refuses_missing_without_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R1: --offline-models stages verified cache assets and refuses missing assets."""
        root, data_dir = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        cache_dir = tmp_path / "models-cache"
        (cache_dir / "birdnet").mkdir(parents=True)
        direct_bytes = b"OFFLINE-DIRECT-WEIGHTS" * 16
        (cache_dir / "birdnet" / "direct.onnx").write_bytes(direct_bytes)

        member_bytes = b"OFFLINE-ZIP-MEMBER" * 16
        whl_path, whl_sha = _make_zip_file(
            cache_dir / "pkg-1.0.whl",
            {"pkg/model.tflite": member_bytes},
        )
        _ = whl_path
        whl_url = "https://example.invalid/wheels/pkg-1.0.whl"
        models = [
            {
                "id": "direct-model",
                "path": "birdnet/direct.onnx",
                "source_url": "https://example.invalid/models/direct.onnx",
                "size_bytes": len(direct_bytes),
                "sha256": hashlib.sha256(direct_bytes).hexdigest(),
                "license": "MIT",
            },
            {
                "id": "archive-model",
                "path": "birdnet/model.tflite",
                "source_url": whl_url,
                "size_bytes": len(member_bytes),
                "sha256": hashlib.sha256(member_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": whl_url,
                "archive_sha256": whl_sha,
                "archive_member": "pkg/model.tflite",
            },
        ]
        tb, rel_id = _build_stage2_tarball(tmp_path, stage=2, models=models)

        # 1. Missing direct asset with --offline-models fails with EXIT_VERIFICATION (4).
        empty_cache = tmp_path / "empty-cache"
        empty_cache.mkdir()
        code_miss, out_miss = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--offline-models",
                "--models-cache",
                str(empty_cache),
                "--no-start-target",
                str(tb),
            ],
        )
        assert code_miss == 4, out_miss
        assert out_miss["ok"] is False
        assert "offline" in out_miss["error"].lower()

        # 2. Dry-run with --offline-models and missing asset also refuses with exit 4.
        code_dry_miss, out_dry_miss = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "--dry-run",
                "install",
                "--offline-models",
                "--models-cache",
                str(empty_cache),
                "--no-start-target",
                str(tb),
            ],
        )
        assert code_dry_miss == 4, out_dry_miss
        assert "offline" in out_dry_miss["error"].lower()

        # 3. Missing archive asset with --offline-models fails with exit 4, zero network calls.
        inst = _load_module("silvasonic_install_offline_r1", _INSTALL_SCRIPT)
        monkeypatch.setattr(
            inst.urllib.request,
            "urlopen",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected network call")),
        )
        partial_cache = tmp_path / "partial-cache"
        (partial_cache / "birdnet").mkdir(parents=True)
        (partial_cache / "birdnet" / "direct.onnx").write_bytes(direct_bytes)
        env_obj = inst.read_station_env(root)
        owner_obj = inst.resolve_data_root_owner(root, env_obj.data_root)
        with pytest.raises(inst.InstallerError) as exc_arch:
            inst._stage_models(
                root,
                env_obj,
                owner_obj,
                models,
                models_cache=partial_cache,
                dry_run=False,
                actions=[],
                offline_models=True,
            )
        assert exc_arch.value.code == inst.EXIT_VERIFICATION
        assert "offline" in str(exc_arch.value).lower()

        # 4. Complete cache with --offline-models succeeds and stages both models offline.
        shutil.rmtree(data_dir / "models")
        code_ok, out_ok = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--offline-models",
                "--models-cache",
                str(cache_dir),
                "--no-start-target",
                str(tb),
            ],
        )
        assert code_ok == 0, out_ok
        assert out_ok["ok"] is True
        assert out_ok["release_id"] == rel_id
        assert out_ok["models"]["fetched"] == 2
        assert out_ok["models"]["offline"] is True
        assert (data_dir / "models" / "birdnet" / "direct.onnx").read_bytes() == direct_bytes
        assert (data_dir / "models" / "birdnet" / "model.tflite").read_bytes() == member_bytes


def _create_station_sqlite_db(
    db_path: Path,
    *,
    schema_version: int = 1,
    station_name: str = "station-alpha",
    leave_uncheckpointed_wal: bool = False,
) -> None:
    """Create a genuine WAL-mode SQLite station DB with ``STATION_APPLICATION_ID``."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
        conn.execute("CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute("INSERT INTO stations (id, name) VALUES (1, ?)", (station_name,))
        if schema_version >= 2:
            conn.execute("CREATE TABLE v2_notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            conn.execute("INSERT INTO v2_notes (id, body) VALUES (1, 'from-v2')")
        conn.execute(f"PRAGMA user_version = {schema_version}")
        if not leave_uncheckpointed_wal:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    os.chmod(db_path, 0o644)


def _make_migrating_venv_python_bytes(
    *,
    target_schema_version: int,
    fail_migrate: bool = False,
    corrupt_backup_stdout: bool = False,
    corrupt_journal: bool = False,
    legacy_no_prune: bool = False,
) -> bytes:
    """Build a fake ``venv/bin/python`` that runs real ``silvasonic.core.database.migrate``."""
    core_src = str(_ROOT / "packages" / "core" / "src")
    prune_patch = (
        "        db_migrate.prune_backups = lambda *_a, **_kw: ()\n" if legacy_no_prune else ""
    )
    corrupt_j_block = (
        "        if '--database' in args:\n"
        "            _dbp = Path(args[args.index('--database') + 1])\n"
        "            _jp = _dbp.with_name('migration-journal.json')\n"
        "            if _jp.exists():\n"
        "                _jp.unlink()\n"
        if corrupt_journal
        else ""
    )
    run_block = (
        f"{prune_patch}"
        "        import contextlib, io\n"
        "        buf = io.StringIO()\n"
        "        with contextlib.redirect_stdout(buf):\n"
        "            rc = db_migrate.main(args[m_idx + 2 :], available=steps)\n"
        f"{corrupt_j_block}"
        "        sys.stdout.write('{unparsable backup line\\n')\n"
        "        sys.exit(rc)\n"
        if corrupt_backup_stdout
        else (
            f"{prune_patch}"
            "        rc = db_migrate.main(args[m_idx + 2 :], available=steps)\n"
            f"{corrupt_j_block}"
            "        sys.exit(rc)\n"
        )
    )
    script = (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if '-m' in args:\n"
        "    m_idx = args.index('-m')\n"
        "    if m_idx + 1 < len(args) and args[m_idx + 1] == 'silvasonic.core.database.migrate':\n"
        f"        sys.path.insert(0, {core_src!r})\n"
        "        from silvasonic.core.database import migrate as db_migrate\n"
        "        from silvasonic.core.database.schema import Migration\n"
        "        steps = [\n"
        "            Migration(\n"
        "                1, 'init',\n"
        "                'CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL);',\n"
        "            ),\n"
        "        ]\n"
        f"        if {target_schema_version} >= 2:\n"
        f"            if {fail_migrate!r}:\n"
        "                steps.append(\n"
        "                    Migration(2, 'broken', 'INSERT INTO nonexistent_table VALUES (1);')\n"
        "                )\n"
        "            else:\n"
        "                steps.append(\n"
        "                    Migration(\n"
        "                        2,\n"
        "                        'add_v2_notes',\n"
        '                        "CREATE TABLE v2_notes "\n'
        '                        "(id INTEGER PRIMARY KEY, body TEXT NOT NULL);\\n"\n'
        "                        \"INSERT INTO v2_notes (id, body) VALUES (1, 'from-v2');\\n\",\n"
        "                    )\n"
        "                )\n"
        f"        if {target_schema_version} >= 3:\n"
        "            steps.append(\n"
        "                Migration(\n"
        "                    3,\n"
        "                    'add_v3_flags',\n"
        "                    'CREATE TABLE v3_flags '\n"
        "                    '(id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);',\n"
        "                )\n"
        "            )\n"
        f"{run_block}"
        "    elif (\n"
        "        m_idx + 1 < len(args)\n"
        "        and args[m_idx + 1] == 'silvasonic.core.database.recover'\n"
        "    ):\n"
        f"        sys.path.insert(0, {core_src!r})\n"
        "        from silvasonic.core.database import recover as db_recover\n"
        "        from silvasonic.core.database.schema import Migration\n"
        "        steps = [\n"
        "            Migration(\n"
        "                1, 'init',\n"
        "                'CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL);',\n"
        "            ),\n"
        "        ]\n"
        f"        if {target_schema_version} >= 2:\n"
        "            steps.append(\n"
        "                Migration(\n"
        "                    2,\n"
        "                    'add_v2_notes',\n"
        '                    "CREATE TABLE v2_notes "\n'
        '                    "(id INTEGER PRIMARY KEY, body TEXT NOT NULL);\\n",\n'
        "                )\n"
        "            )\n"
        f"        if {target_schema_version} >= 3:\n"
        "            steps.append(\n"
        "                Migration(\n"
        "                    3,\n"
        "                    'add_v3_flags',\n"
        "                    'CREATE TABLE v3_flags '\n"
        "                    '(id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);',\n"
        "                )\n"
        "            )\n"
        "        rc = db_recover.main(args[m_idx + 2 :], available=steps)\n"
        "        sys.exit(rc)\n"
        "site_dir = str(Path(__file__).resolve().parent.parent / 'site-packages')\n"
        "if '-c' in args:\n"
        "    c_idx = args.index('-c')\n"
        "    if c_idx + 1 < len(args):\n"
        "        prefix = f'import sys; sys.path.append({site_dir!r})\\n'\n"
        "        args[c_idx + 1] = prefix + args[c_idx + 1]\n"
        f"proc = subprocess.run([{sys.executable!r}, *args], env=dict(os.environ), check=False)\n"
        "sys.exit(proc.returncode)\n"
    )
    return script.encode("utf-8")


def _read_db_summary(db_path: Path) -> tuple[int, list[str], list[tuple[Any, ...]]]:
    conn = sqlite3.connect(db_path)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = sorted(
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        )
        rows = list(conn.execute("SELECT id, name FROM stations ORDER BY id"))
        return version, tables, rows
    finally:
        conn.close()


def _snapshot_data_files(data_dir: Path) -> set[str]:
    """Return sorted relative paths of files under ``data_dir``, excluding transient WAL/SHM."""
    result: set[str] = set()
    for p in data_dir.rglob("*"):
        if p.is_file() or p.is_symlink():
            rel = p.relative_to(data_dir).as_posix()
            if rel in ("database/silvasonic.db-wal", "database/silvasonic.db-shm"):
                continue
            result.add(rel)
    return result


@pytest.mark.unit
class TestStage2DatabaseMigrationAndBackupPruning:
    """R3(a, b, c): owner-user SQLite reads, unprivileged pre-switch migration, 3-backup pruning."""

    def test_r3a_sqlite_reads_and_migration_run_via_runuser_never_as_root_in_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Static guard: install.py must NEVER import sqlite3 at module level.
        tree = ast.parse(_INSTALL_SCRIPT.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "sqlite3", (
                        "install.py must never import sqlite3 in-process"
                    )
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "sqlite3", "install.py must never import sqlite3 in-process"

        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="alpha")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # In-process simulated-root test: forbid sqlite3.connect and prove PRAGMA user_version
        # still succeeds via runuser -u <db_owner>.
        inst = _load_module("silvasonic_install_r3a", _INSTALL_SCRIPT)
        owner = inst.resolve_data_root_owner(root, "/var/lib/silvasonic")
        db_owner = inst._resolve_db_owner(db_path, owner)

        def _forbid_sqlite_connect(*args: object, **kwargs: object) -> Any:
            raise AssertionError(f"install.py opened SQLite directly in-process: {args} {kwargs}")

        with monkeypatch.context() as mp:
            mp.setattr(os, "geteuid", lambda: 0)
            mp.setattr(sqlite3, "connect", _forbid_sqlite_connect)
            mp.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

            version = inst._read_sqlite_user_version(db_path, db_owner)
            assert version == 1
        ru_calls_before = [c["args"] for c in _read_calls(log_file) if c["tool"] == "runuser"]
        assert any(
            len(a) >= 4 and a[0] == "-u" and a[1] == db_owner.user and "-B" in a
            for a in ru_calls_before
        ), ru_calls_before

        # Full CLI upgrade from v1 DB to v2 schema via real migrate.py under runuser.
        log_file.write_text("", encoding="utf-8")
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--containers-stopped", str(tb_v2)],
        )
        assert code == 0, out
        assert out["ok"] is True
        assert out["release_id"] == rel_v2

        # Verify DB really migrated v1 -> v2 and a dated pre-migration VACUUM INTO backup exists.
        ver_after, tables_after, rows_after = _read_db_summary(db_path)
        assert ver_after == 2
        assert "v2_notes" in tables_after
        assert rows_after == [(1, "alpha")]
        backups = sorted(db_path.parent.glob("silvasonic.db.pre-migration-*"))
        assert len(backups) == 1
        assert _read_db_summary(backups[0])[0] == 1

        # Verify PRAGMA user_version reads ran via runuser -u <db_owner> with -B and
        # pre-switch migration ran via transient systemd-run as User=<db_owner> (ADR-0056 P2 R1).
        calls = _read_calls(log_file)
        ru_calls = [c["args"] for c in calls if c["tool"] == "runuser"]
        sr_calls = [c["args"] for c in calls if c["tool"] == "systemd-run"]
        migrate_calls = [
            a
            for a in sr_calls
            if f"User={db_owner.user}" in a
            and "silvasonic.core.database.migrate" in a
            and "--prune-set-aside" not in a
            and "-B" in a
        ]
        assert len(migrate_calls) == 1, sr_calls
        pragma_calls = [
            a
            for a in ru_calls
            if a[:2] == ["-u", db_owner.user] and any("user_version" in str(arg) for arg in a)
        ]
        assert len(pragma_calls) >= 2, ru_calls

        # B4 check: zero .pyc files anywhere in the unpacked release dir.
        rel_dir = root / "opt" / "silvasonic" / "releases" / rel_v2
        assert list(rel_dir.rglob("*.pyc")) == []

    def test_r3a_refuses_root_owned_database_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_module("silvasonic_install_r3a_rootdb", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1)
        owner = inst.resolve_data_root_owner(root, "/var/lib/silvasonic")

        real_lstat = os.lstat

        def _fake_lstat(path: Any, *, dir_fd: int | None = None) -> os.stat_result:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) == db_path:
                fields = list(st)
                fields[4] = 0  # st_uid = 0 (root)
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        with pytest.raises(inst.InstallerError) as exc_info:
            inst._resolve_db_owner(db_path, owner)
        assert exc_info.value.code == inst.EXIT_PRECONDITION
        assert "root" in str(exc_info.value).lower()

    def test_r3b_migration_failure_aborts_before_switching_current_or_touching_units(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="intact-v1")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        code1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
        )
        assert code1 == 0, out1

        etc_before = _tree_digest(root / "etc")
        log_file.write_text("", encoding="utf-8")

        # Upgrade to v2 whose migration fails (exit 1).
        tb_v2_bad, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            caddyfile_extra="v2-only-change",
            venv_python_bytes=_make_migrating_venv_python_bytes(
                target_schema_version=2, fail_migrate=True
            ),
        )
        code2, out2 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb_v2_bad)])
        assert code2 != 0, out2
        assert out2["ok"] is False
        assert "migration" in out2["error"].lower()

        # current symlink, /etc, running services, and DB are completely untouched!
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root / "etc") == etc_before
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert not any(a and a[0] in ("restart", "start", "stop") for a in sys_calls), sys_calls
        ver, tables, rows = _read_db_summary(db_path)
        assert ver == 1
        assert "v2_notes" not in tables
        assert rows == [(1, "intact-v1")]

    def test_r3c_prunes_old_pre_migration_backups_keeping_newest_three_and_reports_paths(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="prune-test")

        # Pre-seed 4 older dated pre-migration backups so the migration creates a 5th.
        old_stamps = [
            "20260101T000000Z",
            "20260102T000000Z",
            "20260103T000000Z",
            "20260104T000000Z",
        ]
        old_paths: list[Path] = []
        for idx, stamp in enumerate(old_stamps):
            bp = db_path.with_name(f"silvasonic.db.pre-migration-{stamp}")
            shutil.copy2(db_path, bp)
            ts = 1_700_000_000 + idx * 100
            os.utime(bp, (ts, ts))
            old_paths.append(bp)

        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            # ADR-0056 P2 (R2): migrate.py itself prunes older pre-migration backups in
            # journal order and install.py surfaces its reported removals in pruned_backups.
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )

        # --dry-run must NEVER prune backups or modify the tree.
        before_dry = _tree_digest(root)
        code_dry, out_dry = _run_installer(
            bin_dir,
            ["--root", str(root), "--dry-run", "install", "--containers-stopped", str(tb_v2)],
        )
        assert code_dry == 0, out_dry
        assert out_dry["pruned_backups"] == []
        assert _tree_digest(root) == before_dry
        assert all(p.is_file() for p in old_paths)

        # Real install writes the 5th backup, keeps newest 3, deletes oldest 2, and reports them.
        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--containers-stopped", str(tb_v2)],
        )
        assert code == 0, out
        assert out["ok"] is True

        expected_pruned = [str(old_paths[0]), str(old_paths[1])]
        assert sorted(out["pruned_backups"]) == sorted(expected_pruned)
        assert not old_paths[0].exists()
        assert not old_paths[1].exists()
        assert old_paths[2].is_file()
        assert old_paths[3].is_file()

        remaining = sorted(db_path.parent.glob("silvasonic.db.pre-migration-*"))
        assert len(remaining) == 3, remaining

    def test_rv2_l3_pre_switch_migration_timeout_has_headroom_and_names_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """RV2 L3: migration timeout exceeds 600s lock wait; timeout error names migration."""
        inst = _load_module("silvasonic_install_rv2_l3", _INSTALL_SCRIPT)
        assert getattr(inst, "_DB_MIGRATE_TIMEOUT_S", 0.0) > 600.0, (
            "_DB_MIGRATE_TIMEOUT_S must exceed migrate.py's 600s DEFAULT_LOCK_TIMEOUT_S"
        )

        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="rv2-l3-stable")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        etc_before = _tree_digest(root / "etc")

        # Fake venv python that passes -c import check but hangs on -m migrate.
        hanging_venv = (
            f"#!{sys.executable}\n"
            "import os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "args = list(sys.argv[1:])\n"
            "if '-m' in args and 'silvasonic.core.database.migrate' in args:\n"
            "    time.sleep(30)\n"
            "    sys.exit(0)\n"
            "site_dir = str(Path(__file__).resolve().parent.parent / 'site-packages')\n"
            "if '-c' in args:\n"
            "    c_idx = args.index('-c')\n"
            "    if c_idx + 1 < len(args):\n"
            "        prefix = f'import sys; sys.path.append({site_dir!r})\\n'\n"
            "        args[c_idx + 1] = prefix + args[c_idx + 1]\n"
            f"proc = subprocess.run([{sys.executable!r}, *args], check=False)\n"
            "sys.exit(proc.returncode)\n"
        ).encode()

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=hanging_venv,
        )

        monkeypatch.setattr(inst, "_DB_MIGRATE_TIMEOUT_S", 0.5)
        capsys.readouterr()
        rc = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)])
        out = json.loads(capsys.readouterr().out.strip())
        assert rc == inst.EXIT_ERROR, out
        assert out["ok"] is False
        assert "migration" in out["error"].lower(), out["error"]
        assert "timed out" in out["error"].lower(), out["error"]
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root / "etc") == etc_before
        ver, _, rows = _read_db_summary(db_path)
        assert ver == 1
        assert rows == [(1, "rv2-l3-stable")]


@pytest.mark.unit
class TestStage2RollbackAndDataMonotonicity:
    """R3(d, e) & B6: non-destructive DB rollback, 2nd Recorder untouched, monotonic data root."""

    def test_r3de_failed_first_recorder_auto_rollback_restores_db_keeps_second_recorder(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="pre-upgrade-v1")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        rec2 = "silvasonic-recorder@0869-0389-00000002.service"
        bin_dir, log_file, state_file = _install_fake_tools(
            tmp_path, root=root, active_units=[rec1, rec2]
        )
        _init_station_env(bin_dir, root)

        # Install Stage 2 v1 (schema v1) cleanly with both Recorders running v1.
        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            stage=2,
            min_schema_version=1,
            caddyfile_extra="v1-caddy",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        code1, out1 = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--containers-stopped",
                "--check-timeout",
                "3",
                str(tb_v1),
            ],
        )
        assert code1 == 0, out1
        etc_v1 = _tree_digest(root / "etc")

        # Configure rec1 to fail its post-restart release check on the v2 upgrade.
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec1] = "wrong_version"
        state_file.write_text(json.dumps(st), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            caddyfile_extra="v2-caddy",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code2, out2 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--check-timeout", "0.5", str(tb_v2)],
        )
        assert code2 == 5, out2
        assert out2["ok"] is False
        assert out2["rolled_back"] is True
        assert out2["failed_unit"] == rec1

        # 1. current and /etc reverted to v1.
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root / "etc") == etc_v1

        # 2. Restored DB equals pre-upgrade v1 state with mode 0644.
        ver, tables, rows = _read_db_summary(db_path)
        assert ver == 1
        assert "v2_notes" not in tables
        assert rows == [(1, "pre-upgrade-v1")]
        assert (db_path.stat().st_mode & 0o777) == 0o644

        # 3. Upgraded v2 DB was set aside under a dated .rollback-* name (NEVER deleted!).
        set_aside = sorted(
            p
            for p in db_path.parent.glob("silvasonic.db.rollback-*")
            if not p.name.endswith(("-wal", "-shm"))
        )
        assert len(set_aside) == 1, list(db_path.parent.iterdir())
        sa_ver, sa_tables, _ = _read_db_summary(set_aside[0])
        assert sa_ver == 2
        assert "v2_notes" in sa_tables

        # 4. Original pre-migration VACUUM INTO backup is still kept (copied, not moved).
        pre_mig = sorted(db_path.parent.glob("silvasonic.db.pre-migration-*"))
        assert len(pre_mig) == 1

        # 5. silvasonic.target was stopped during DB rollback and restarted after;
        #    rec1 restarted twice (forward + rollback); rec2 NEVER touched!
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert ["restart", "silvasonic.target"] in sys_calls[stop_idx + 1 :], sys_calls
        assert sys_calls.count(["restart", rec1]) == 2
        assert ["restart", rec2] not in sys_calls

    def test_l4_s11_3_pruned_backups_reported_in_json_when_install_later_rolls_back(
        self, tmp_path: Path
    ) -> None:
        """L4/S11-3: pruned_backups is included in JSON error output if install later rolls back."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="l4-prune-rb")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb1, _ = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb1),
                ],
            )[0]
            == 0
        )

        old_paths: list[Path] = []
        for idx, stamp in enumerate(
            ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z", "20260104T000000Z")
        ):
            bp = db_path.with_name(f"silvasonic.db.pre-migration-{stamp}")
            shutil.copy2(db_path, bp)
            ts = 1_700_000_000 + idx * 100
            os.utime(bp, (ts, ts))
            old_paths.append(bp)

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec1] = "wrong_version"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        tb2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            # ADR-0056 P2 (R2): migrate.py prunes backups and install.py preserves its
            # reported pruned_backups list in JSON even when the install later rolls back.
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "0.5", str(tb2)]
        )
        assert code2 == 5, out2
        assert out2["ok"] is False
        assert out2["rolled_back"] is True
        assert "pruned_backups" in out2, sorted(out2)
        assert sorted(out2["pruned_backups"]) == sorted([str(old_paths[0]), str(old_paths[1])])

    def test_r3_explicit_rollback_after_schema_upgrade_restores_db_non_destructively(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="before-v2")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
            )[0]
            == 0
        )

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb_v2)])[0] == 0
        assert _read_db_summary(db_path)[0] == 2

        # Leave live WAL/SHM sidecars beside the upgraded DB (simulating active v2 writes)
        # to prove rollback moves -wal and -shm aside rather than replaying v2 WAL over v1!
        wal_conn = sqlite3.connect(db_path, isolation_level=None)
        wal_conn.execute("PRAGMA wal_autocheckpoint = 0")
        wal_conn.execute("INSERT INTO v2_notes (id, body) VALUES (2, 'uncheckpointed-wal')")
        wal_file = db_path.with_name(db_path.name + "-wal")
        shm_file = db_path.with_name(db_path.name + "-shm")
        assert wal_file.is_file()
        wal_bytes_before = wal_file.read_bytes()
        # Keep sidecar copies if closing checkpoints them; recreate live WAL on disk.
        wal_conn.close()
        if not wal_file.exists():
            wal_file.write_bytes(wal_bytes_before)
        if not shm_file.exists():
            shm_file.write_bytes(b"SHM-SIDECAR-BYTES")

        log_file.write_text("", encoding="utf-8")
        rb_code, rb_out = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--restore-database"]
        )
        assert rb_code == 0, rb_out
        assert rb_out["ok"] is True
        assert rb_out["current"] == rel_v1
        assert rb_out["database_rollback"]["performed"] is True

        # Restored DB is clean v1 with mode 0644 and no leftover v2 -wal/-shm.
        ver, tables, rows = _read_db_summary(db_path)
        assert ver == 1
        assert "v2_notes" not in tables
        assert rows == [(1, "before-v2")]
        assert (db_path.stat().st_mode & 0o777) == 0o644

        # Set-aside v2 DB preserves every v2 write (including the uncheckpointed WAL row),
        # and no leftover v2 -wal/-shm sidecars remain on the restored v1 DB.
        set_aside = Path(rb_out["database_rollback"]["set_aside_path"])
        assert set_aside.is_file()
        assert not db_path.with_name(db_path.name + "-wal").exists()
        assert not db_path.with_name(db_path.name + "-shm").exists()
        sa_conn = sqlite3.connect(set_aside)
        try:
            sa_notes = list(sa_conn.execute("SELECT id, body FROM v2_notes ORDER BY id"))
        finally:
            sa_conn.close()
        assert (2, "uncheckpointed-wal") in sa_notes, sa_notes

        # silvasonic.target stopped before restore, then recover -> migrate -> target ran.
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert ["restart", "silvasonic-database-recover.service"] in sys_calls[stop_idx + 1 :]
        assert ["restart", "silvasonic-database-migrate.service"] in sys_calls[stop_idx + 1 :]
        assert ["restart", "silvasonic.target"] in sys_calls[stop_idx + 1 :]

    def test_r2_f1_failed_stage2_restart_rollback_restarts_previous_stage2_services(
        self, tmp_path: Path
    ) -> None:
        """R2 F1: automatic rollback after failed Stage 2 restart brings v1 services back up."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r2-f1")
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            web_marker="web-v1",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        code1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
        )
        assert code1 == 0, out1

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            web_marker="web-v2",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["fail_once_cmds"] = {"restart silvasonic-database-migrate.service": (1, "v2 boom")}
        state_file.write_text(json.dumps(state), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        code2, out2 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb_v2)])
        assert code2 != 0, out2
        assert out2["rolled_back"] is True, out2
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _read_db_summary(db_path)[0] == 1

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        after_stop = sys_calls[stop_idx + 1 :]
        assert ["restart", "silvasonic-database-migrate.service"] in after_stop, sys_calls
        assert ["restart", "silvasonic.target"] in after_stop, sys_calls
        assert ["restart", "caddy.service"] in after_stop, sys_calls

    def test_r2_f1_fresh_stage2_install_failure_stops_started_target_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        """R2 F1: fresh Stage 2 install failure stops silvasonic.target before removing units."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(
            tmp_path,
            root=root,
            fail_systemctl_cmd={"restart caddy.service": (1, "caddy boom")},
        )
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code != 0, out
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic.target"] in sys_calls, sys_calls
        start_idx = sys_calls.index(["restart", "silvasonic.target"])
        assert ["stop", "silvasonic.target"] in sys_calls[start_idx + 1 :], sys_calls
        assert not (root / "opt" / "silvasonic" / "current").exists()
        assert not (root / "etc" / "systemd" / "system" / "silvasonic.target").exists()

    def test_r2_f5_oserror_after_current_switch_rolls_back_symlink_etc_and_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """R2 F5: OSError during post-switch apply_host_files rolls back current, /etc, and DB."""
        inst = _load_module("silvasonic_install_r2_f5", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r2-f5")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
            )[0]
            == 0
        )
        etc_v1 = _tree_digest(root / "etc")

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            caddyfile_extra="# v2 change triggers host write\n",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )

        orig_write = inst._atomic_write_bytes
        tripped = {"done": False}

        def _fail_once_on_caddyfile(dest: Path, *args: Any, **kwargs: Any) -> None:
            if not tripped["done"] and dest == root / "etc" / "caddy" / "Caddyfile":
                tripped["done"] = True
                raise OSError(28, "No space left on device")
            orig_write(dest, *args, **kwargs)

        monkeypatch.setattr(inst, "_atomic_write_bytes", _fail_once_on_caddyfile)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        log_file.write_text("", encoding="utf-8")

        rc = inst.main(["--root", str(root), "install", str(tb_v2)])
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert rc == inst.EXIT_ERROR
        assert payload["ok"] is False
        assert payload["rolled_back"] is True, payload
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root / "etc") == etc_v1
        assert _read_db_summary(db_path)[0] == 1
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert ["restart", "silvasonic.target"] in sys_calls[stop_idx + 1 :], sys_calls

    def test_d1_rollback_without_usable_backup_flips_code_and_stops_stage2(
        self, tmp_path: Path
    ) -> None:
        """L2 + D1: missing backup refuses restore in preflight; --keep-database flips code."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r2-f2")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--check-timeout",
                    "3",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        etc_v1 = _tree_digest(root / "etc")

        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            caddyfile_extra="# v2 host file\n",
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_v2)]
            )[0]
            == 0
        )

        for bp in db_path.parent.glob("silvasonic.db.pre-migration-*"):
            bp.unlink()
        log_file.write_text("", encoding="utf-8")

        # L2: preflight refuses --restore-database before the first systemctl call.
        rb_code, rb_out = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--check-timeout", "3"],
        )
        assert rb_code == 3, rb_out
        assert rb_out["ok"] is False
        assert rb_out.get("reason") == "backup_missing", rb_out
        assert "--keep-database" in rb_out["error"], rb_out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert _read_db_summary(db_path)[0] == 2
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        # Following the named way out (--keep-database) flips code + Recorder and stops Stage 2.
        keep_code, keep_out = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--keep-database", "--check-timeout", "3"],
        )
        assert keep_code == 0, keep_out
        assert keep_out["database_restored"] is False
        assert keep_out["stage2_services_started"] is False
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root / "etc") == etc_v1
        assert _read_db_summary(db_path)[0] == 2
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", rec1] in sys_calls, sys_calls
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert not any(
            a[:1] in (["restart"], ["start"]) and "silvasonic.target" in a
            for a in sys_calls[stop_idx + 1 :]
        ), sys_calls

    def test_d1_f6_rollback_missing_recorded_backup_flips_code_never_restores_ancient_db(
        self, tmp_path: Path
    ) -> None:
        """L2 + D1 + F6: missing backup refuses restore in preflight; ancient DB never restored."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="current-v1")
        # Seed an ancient unrecorded v1 backup from weeks ago.
        ancient_bp = db_path.with_name("silvasonic.db.pre-migration-20250101T000000Z")
        _create_station_sqlite_db(ancient_bp, schema_version=1, station_name="ancient-weeks-old")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--check-timeout",
                    "3",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_v2)]
            )[0]
            == 0
        )

        # Remove ONLY the journal-recorded pre-migration backup while leaving the ancient one.
        journal = json.loads(
            (db_path.parent / "migration-journal.json").read_text(encoding="utf-8")
        )
        mig_entries = [e for e in journal["entries"] if e["kind"] == "migration"]
        assert mig_entries
        recorded_bp = db_path.parent / mig_entries[-1]["backup"]
        assert recorded_bp.is_file() and recorded_bp != ancient_bp
        recorded_bp.unlink()
        assert ancient_bp.is_file()

        log_file.write_text("", encoding="utf-8")
        rb_code, rb_out = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--check-timeout", "3"],
        )
        assert rb_code == 3, rb_out
        assert rb_out["ok"] is False
        assert rb_out.get("reason") == "backup_missing", rb_out
        assert "--keep-database" in rb_out["error"], rb_out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        ver, _, rows = _read_db_summary(db_path)
        assert ver == 2
        assert rows == [(1, "current-v1")]
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        # Following --keep-database rolls back code + Recorder and never restores the ancient DB.
        keep_code, keep_out = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--keep-database", "--check-timeout", "3"],
        )
        assert keep_code == 0, keep_out
        assert keep_out["database_restored"] is False
        assert keep_out["stage2_services_started"] is False
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        ver2, _, rows2 = _read_db_summary(db_path)
        assert ver2 == 2
        assert rows2 == [(1, "current-v1")]
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", rec1] in sys_calls, sys_calls
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert not any(
            a[:1] in (["restart"], ["start"]) and "silvasonic.target" in a
            for a in sys_calls[stop_idx + 1 :]
        ), sys_calls

    def test_c3_f1_auto_rollback_runs_recorder_despite_unparsable_migrate_backup_and_exits_5(
        self, tmp_path: Path
    ) -> None:
        """Chief F1/D1: unparsable migrate stdout + Recorder@1 failure rolls back code/Recorder."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="c3-f1a")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        rec2 = "silvasonic-recorder@0869-0389-00000002.service"
        bin_dir, log_file, state_file = _install_fake_tools(
            tmp_path, root=root, active_units=[rec1, rec2]
        )
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--check-timeout",
                    "3",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(
                target_schema_version=2, corrupt_backup_stdout=True, corrupt_journal=True
            ),
        )
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"] = {rec1: "wrong_version"}
        state_file.write_text(json.dumps(st), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "1", str(tb_v2)]
        )
        assert code == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True, out
        assert out["database_restored"] is False, out
        assert out["database_rollback_error"], out
        assert out["stage2_services_started"] is False, out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert sys_calls.count(["restart", rec1]) == 2, sys_calls
        assert ["restart", rec2] not in sys_calls, sys_calls
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert not any(
            a[:1] in (["restart"], ["start"])
            and any(u in a for u in ("silvasonic.target", "silvasonic-database-migrate.service"))
            for a in sys_calls[stop_idx + 1 :]
        ), sys_calls

    def test_c3_f1_auto_rollback_runs_recorder_despite_unreadable_user_version_and_exits_5(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Chief F1/D1: unreadable DB user_version during auto-rollback still restarts Recorder."""
        inst = _load_module("silvasonic_install_c3_f1b", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="c3-f1b")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, state_file = _install_fake_tools(
            tmp_path, root=root, active_units=[rec1]
        )
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--check-timeout",
                    "3",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"] = {rec1: "wrong_version"}
        state_file.write_text(json.dumps(st), encoding="utf-8")

        orig_read_ver = inst._read_sqlite_user_version
        calls = {"count": 0}

        def _fail_on_third_read(path: Path, db_owner: Any) -> int:
            calls["count"] += 1
            # 1=pre-migration, 2=post-migration, 3+=rollback read fails!
            if calls["count"] >= 3:
                raise inst.InstallerError(
                    inst.EXIT_ERROR, "simulated unreadable PRAGMA user_version"
                )
            return orig_read_ver(path, db_owner)

        monkeypatch.setattr(inst, "_read_sqlite_user_version", _fail_on_third_read)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        log_file.write_text("", encoding="utf-8")

        rc = inst.main(["--root", str(root), "install", "--check-timeout", "1", str(tb_v2)])
        payload = json.loads(capsys.readouterr().out)
        assert rc == inst.EXIT_ROLLBACK, payload
        assert payload["ok"] is False
        assert payload["rolled_back"] is True, payload
        assert payload["database_restored"] is False, payload
        assert "unreadable PRAGMA user_version" in payload["database_rollback_error"]
        assert payload["stage2_services_started"] is False, payload
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert sys_calls.count(["restart", rec1]) == 2, sys_calls
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls

    def test_c3_f1_post_switch_error_rollback_keeps_stage2_stopped_and_exits_5_on_db_fail(
        self, tmp_path: Path
    ) -> None:
        """Chief F1/D1: post-switch install error with failed DB restore exits 5 & keeps stopped."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="c3-f1c")
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
            )[0]
            == 0
        )

        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(
                target_schema_version=2, corrupt_backup_stdout=True, corrupt_journal=True
            ),
        )
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_once_cmds"] = {"restart silvasonic-database-migrate.service": (1, "v2 start fail")}
        state_file.write_text(json.dumps(st), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(tb_v2)])
        assert code == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True, out
        assert out["database_restored"] is False, out
        assert out["database_rollback_error"], out
        assert out["stage2_services_started"] is False, out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        stop_idx = sys_calls.index(["stop", "silvasonic.target"])
        assert not any(
            a[:1] in (["restart"], ["start"]) and "silvasonic.target" in a
            for a in sys_calls[stop_idx + 1 :]
        ), sys_calls

    def test_c3_f3_migration_record_written_before_prune_and_failed_prune_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Chief F3: migration record saved before prune; prune error warns without abort."""
        inst = _load_module("silvasonic_install_c3_f3a", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="c3-f3a")
        for stamp in (
            "20260101T000001Z",
            "20260102T000001Z",
            "20260103T000001Z",
            "20260104T000001Z",
        ):
            db_path.with_name(f"silvasonic.db.pre-migration-{stamp}").write_bytes(b"old")

        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb_v1, _ = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_v1)]
            )[0]
            == 0
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )

        saw_journal_at_prune = {"exists": False}

        def _failing_set_aside_prune(
            _rel_dir: Path,
            _rel_id: str,
            _env: Any,
            _db_path: Path,
            _owner: Any,
            *,
            actions: list[str],
            warnings: list[str],
        ) -> list[str]:
            journal_path = db_path.parent / "migration-journal.json"
            saw_journal_at_prune["exists"] = journal_path.is_file()
            warn = "set-aside database pruning failed: simulated prune unlink EACCES"
            warnings.append(warn)
            actions.append(f"warning: {warn}")
            return []

        monkeypatch.setattr(inst, "_run_set_aside_prune", _failing_set_aside_prune)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

        rc = inst.main(["--root", str(root), "install", str(tb_v2)])
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, payload
        assert payload["ok"] is True
        assert payload["release_id"] == rel_v2
        assert saw_journal_at_prune["exists"] is True, (
            "migration-journal.json not written before prune"
        )
        assert payload.get("warnings"), payload
        assert any("prune" in w.lower() for w in payload["warnings"]), payload["warnings"]

    def test_c3_f3_post_version_below_min_schema_restores_db_via_d1(self, tmp_path: Path) -> None:
        """Chief F3/D1: post_version < min_schema restores migrated DB instead of stranding v1."""
        # Case A: valid backup exists -> DB restored back to v1, v1 services restarted.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, data1 = _setup_station_root(c1)
        db1 = data1 / "database" / "silvasonic.db"
        _create_station_sqlite_db(db1, schema_version=1, station_name="c3-f3b")
        bin1, log1, _ = _install_fake_tools(c1, root=root1)
        _init_station_env(bin1, root1)
        tb1_v1, rel1_v1 = _build_stage2_tarball(
            c1,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin1, ["--root", str(root1), "install", "--containers-stopped", str(tb1_v1)]
            )[0]
            == 0
        )
        tb1_v2, _ = _build_stage2_tarball(
            c1,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=3,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        log1.write_text("", encoding="utf-8")
        code1, out1 = _run_installer(bin1, ["--root", str(root1), "install", str(tb1_v2)])
        assert code1 == 5, out1
        assert (root1 / "opt" / "silvasonic" / "current").resolve().name == rel1_v1
        assert _read_db_summary(db1)[0] == 1, "DB left at v2 while v1 code stayed active"
        assert out1["database_restored"] is True, out1
        assert out1["stage2_services_started"] is True, out1
        resets = [c["args"] for c in _read_calls(log1) if "reset-failed" in c.get("args", [])]
        assert len(resets) == 1 and "silvasonic-bats.service" in resets[0], resets

        # Case B: unparsable backup stdout -> DB cannot restore -> target stopped, exit 5.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, data2 = _setup_station_root(c2)
        db2 = data2 / "database" / "silvasonic.db"
        _create_station_sqlite_db(db2, schema_version=1, station_name="c3-f3c")
        bin2, log2, _ = _install_fake_tools(c2, root=root2)
        _init_station_env(bin2, root2)
        tb2_v1, rel2_v1 = _build_stage2_tarball(
            c2,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin2, ["--root", str(root2), "install", "--containers-stopped", str(tb2_v1)]
            )[0]
            == 0
        )
        tb2_v2, _ = _build_stage2_tarball(
            c2,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=3,
            venv_python_bytes=_make_migrating_venv_python_bytes(
                target_schema_version=2, corrupt_backup_stdout=True, corrupt_journal=True
            ),
        )
        log2.write_text("", encoding="utf-8")
        code2, out2 = _run_installer(bin2, ["--root", str(root2), "install", str(tb2_v2)])
        assert code2 == 5, out2
        assert (root2 / "opt" / "silvasonic" / "current").resolve().name == rel2_v1
        assert out2["rolled_back"] is True, out2
        assert out2["database_restored"] is False, out2
        assert out2["database_rollback_error"], out2
        assert out2["stage2_services_started"] is False, out2

        # Case C: no migration bumped schema (post == pre == 1 < min 3) -> plain EXIT_ERROR (1).
        c3 = tmp_path / "case3"
        c3.mkdir()
        root3, data3 = _setup_station_root(c3)
        db3 = data3 / "database" / "silvasonic.db"
        _create_station_sqlite_db(db3, schema_version=1, station_name="c3-f3d")
        bin3, _, _ = _install_fake_tools(c3, root=root3)
        _init_station_env(bin3, root3)
        tb3_v1, rel3_v1 = _build_stage2_tarball(
            c3,
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin3, ["--root", str(root3), "install", "--containers-stopped", str(tb3_v1)]
            )[0]
            == 0
        )
        tb3_v2, _ = _build_stage2_tarball(
            c3,
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=3,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        code3, out3 = _run_installer(bin3, ["--root", str(root3), "install", str(tb3_v2)])
        assert code3 == 1, out3
        assert (root3 / "opt" / "silvasonic" / "current").resolve().name == rel3_v1
        assert "database_restored" not in out3, out3
        calls2 = [c["args"] for c in _read_calls(log2) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in calls2, calls2

    def test_c3_f4_fresh_install_failure_reports_rolled_back_and_never_swallows_db_error(
        self, tmp_path: Path
    ) -> None:
        """Chief F4: fresh-install cleanup sets rolled_back=True and surfaces DB restore failure."""
        # Case A: fresh Stage 2 install fails on caddy restart -> clean cleanup -> rolled_back=True.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin1, _, _ = _install_fake_tools(
            c1, root=root1, fail_systemctl_cmd={"restart caddy.service": (1, "caddy boom")}
        )
        _init_station_env(bin1, root1)
        tb1, _ = _build_stage2_tarball(c1, stage=2)
        code1, out1 = _run_installer(
            bin1, ["--root", str(root1), "install", "--skip-models", str(tb1)]
        )
        assert code1 != 0, out1
        assert out1["rolled_back"] is True, out1

        # Case B: fresh Stage 2 install over existing DB with unparsable backup surfaces DB error.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, data2 = _setup_station_root(c2)
        db2 = data2 / "database" / "silvasonic.db"
        _create_station_sqlite_db(db2, schema_version=1, station_name="c3-f4")
        bin2, _, _ = _install_fake_tools(
            c2, root=root2, fail_systemctl_cmd={"restart caddy.service": (1, "caddy boom")}
        )
        _init_station_env(bin2, root2)
        tb2, _ = _build_stage2_tarball(
            c2,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(
                target_schema_version=2, corrupt_backup_stdout=True, corrupt_journal=True
            ),
        )
        code2, out2 = _run_installer(
            bin2,
            [
                "--root",
                str(root2),
                "install",
                "--skip-models",
                "--containers-stopped",
                str(tb2),
            ],
        )
        assert code2 == 5, out2
        assert out2["rolled_back"] is True, out2
        assert out2["database_restored"] is False, out2
        assert out2["database_rollback_error"], out2
        assert out2["stage2_services_started"] is False, out2

    def test_b6_data_root_files_only_grow_across_install_auto_rollback_and_explicit_rollback(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)

        # Populate realistic station data across every data-root category.
        immutable_files = {
            "recordings/2026-12-12/mic0/seg001.flac": b"FLAC-AUDIO-BYTES-DO-NOT-DELETE",
            "recorder/journal/seg001.json": b'{"segment":"seg001"}\n',
            "models/birdnet/pinned.onnx": b"MODEL-WEIGHTS-DO-NOT-DELETE",
            "config/station.yml": b"station:\n  name: forest-1\n",
        }
        for rel, content in immutable_files.items():
            fp = data_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(content)

        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="monotonic")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )

        # Step 1: initial Stage 2 install.
        files_0 = _snapshot_data_files(data_dir)
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        files_1 = _snapshot_data_files(data_dir)
        assert files_0 <= files_1

        # Step 2: failed v2 upgrade -> automatic rollback (adds backup + .rollback-* set-aside).
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec1] = "wrong_version"
        state_file.write_text(json.dumps(st), encoding="utf-8")
        code_fail, out_fail = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "0.5", str(tb_v2)]
        )
        assert code_fail == 5, out_fail
        files_2 = _snapshot_data_files(data_dir)
        assert files_1 <= files_2, f"files vanished on failed install rollback: {files_1 - files_2}"

        # Step 3: add 3 older backups so clean v2 triggers backup pruning (now done by migrate.py).
        for idx, stamp in enumerate(["20260101T000000Z", "20260102T000000Z", "20260103T000000Z"]):
            bp = db_path.with_name(f"silvasonic.db.pre-migration-{stamp}")
            shutil.copy2(db_path, bp)
            ts = 1_700_000_000 + idx * 60
            os.utime(bp, (ts, ts))
        files_before_v2 = _snapshot_data_files(data_dir)
        code_v2, out_v2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_v2)]
        )
        assert code_v2 == 0, out_v2
        expected_pruned = {
            "database/silvasonic.db.pre-migration-20260101T000000Z",
            "database/silvasonic.db.pre-migration-20260102T000000Z",
        }
        files_3 = _snapshot_data_files(data_dir)
        assert (files_before_v2 - files_3) == expected_pruned
        assert len(list(db_path.parent.glob("silvasonic.db.pre-migration-*"))) == 3

        # Step 4: explicit rollback back to v1 -> set of files only grows!
        code_rb, out_rb = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--check-timeout", "3"],
        )
        assert code_rb == 0, out_rb
        files_4 = _snapshot_data_files(data_dir)
        assert files_3 <= files_4, f"files vanished on explicit rollback: {files_3 - files_4}"

        # Every recording, journal, model, and config file remained byte-for-byte untouched!
        for rel, expected in immutable_files.items():
            assert (data_dir / rel).read_bytes() == expected

    def test_rv2_m1_rollback_recorder_failure_still_restores_db_and_exits_5(
        self, tmp_path: Path
    ) -> None:
        """RV2 M1: Recorder failure during rollback still restores DB, restarts Stage 2, exits 5."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        def _make_fail_mode_persistent(bin_dir: Path) -> None:
            sc = bin_dir / "systemctl"
            text = sc.read_text(encoding="utf-8")
            old = 'fail_mode = state["fail_modes"].pop(unit, None)'
            assert old in text
            sc.write_text(text.replace(old, 'fail_mode = state["fail_modes"].get(unit)'))

        # Case A: automatic rollback on install when Recorder fails on BOTH v2 and v1 rollback.
        ca = tmp_path / "auto"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="rv2-m1-auto")
        bin_a, log_a, state_a = _install_fake_tools(ca, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)

        tb_a1, rel_a1 = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )

        _make_fail_mode_persistent(bin_a)
        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_modes"][rec1] = "wrong_exe"
        state_a.write_text(json.dumps(st_a), encoding="utf-8")
        log_a.write_text("", encoding="utf-8")

        tb_a2, rel_a2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--check-timeout", "0.5", str(tb_a2)]
        )
        assert code_a == 5, out_a
        assert out_a["ok"] is False
        assert out_a["release_id"] == rel_a2
        assert out_a["failed_unit"] == rec1
        assert out_a["rolled_back"] is True
        assert out_a["database_restored"] is True
        assert out_a["stage2_services_started"] is True
        assert out_a["rollback"]["rollback_failed_unit"] == rec1
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_a1
        ver_a, _, rows_a = _read_db_summary(db_a)
        assert ver_a == 1, f"DB stayed migrated at v{ver_a}: {out_a}"
        assert rows_a == [(1, "rv2-m1-auto")]
        main_set_asides_a = [
            p
            for p in db_a.parent.glob("silvasonic.db.rollback-*")
            if not p.name.endswith(("-wal", "-shm"))
        ]
        assert len(main_set_asides_a) == 1
        calls_a = [c["args"] for c in _read_calls(log_a) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in calls_a, calls_a

        # Case B: explicit rollback whose Recorder check fails still restores DB and exits 5.
        cb = tmp_path / "explicit"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="rv2-m1-explicit")
        bin_b, log_b, state_b = _install_fake_tools(cb, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)

        tb_b1, rel_b1 = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_b1),
                ],
            )[0]
            == 0
        )
        tb_b2, _ = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--check-timeout", "3", str(tb_b2)]
            )[0]
            == 0
        )
        assert _read_db_summary(db_b)[0] == 2

        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_modes"][rec1] = "wrong_exe"
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        log_b.write_text("", encoding="utf-8")

        code_b, out_b = _run_installer(
            bin_b,
            ["--root", str(root_b), "rollback", "--restore-database", "--check-timeout", "0.5"],
        )
        assert code_b == 5, out_b
        assert out_b["ok"] is False
        assert out_b["rolled_back"] is True
        assert out_b["failed_unit"] == rec1
        assert out_b["database_restored"] is True
        assert out_b["stage2_services_started"] is True
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b1
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 1, f"explicit rollback left DB at v{ver_b}: {out_b}"
        assert rows_b == [(1, "rv2-m1-explicit")]
        main_set_asides_b = [
            p
            for p in db_b.parent.glob("silvasonic.db.rollback-*")
            if not p.name.endswith(("-wal", "-shm"))
        ]
        assert len(main_set_asides_b) == 1
        calls_b = [c["args"] for c in _read_calls(log_b) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in calls_b, calls_b

    def test_c4_f1_d4_d4a_stage2_rerun_with_unhealthy_recorder_never_rolls_back_or_reverts_db(
        self, tmp_path: Path
    ) -> None:
        """C4 F1 / D4 & D4a: Stage 2 re-run never rolls back or reverts DB from stale record."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A: Upgrade v1 -> v2 succeeds (marks record completed), row written later,
        # re-run of v2 sees an unhealthy Recorder -> reports failure, rolled_back=False,
        # exit 1, current/etc/DB/row untouched, zero .rollback-* set-aside files.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root, data_dir = _setup_station_root(ca)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="before-upgrade")
        bin_dir, log_file, state_file = _install_fake_tools(ca, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        tb_v2, rel_v2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_up, out_up = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_v2)]
        )
        assert code_up == 0, out_up

        # Weeks later, new station data is written into the live v2 database.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO stations (id, name) VALUES (2, 'written-after-upgrade')")
            conn.commit()
        finally:
            conn.close()

        # Simulate rec1 drifting unhealthy / mismatched so re-run attempts restart & fails check.
        st = json.loads(state_file.read_text(encoding="utf-8"))
        rec_pid = st["units"][rec1]["pid"]
        stale_exe = root / "proc" / str(rec_pid) / "exe"
        stale_exe.unlink()
        stale_exe.symlink_to(
            root
            / "opt"
            / "silvasonic"
            / "releases"
            / "0.13.0+11111111"
            / "bin"
            / "silvasonic-recorder"
        )
        st["fail_modes"][rec1] = "wrong_version"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        etc_before = _tree_digest(root / "etc")
        log_file.write_text("", encoding="utf-8")
        code_re, out_re = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "0.5", str(tb_v2)]
        )
        assert code_re == 1, out_re
        assert out_re["ok"] is False
        assert out_re["failed_unit"] == rec1
        assert out_re["rolled_back"] is False
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert _tree_digest(root / "etc") == etc_before
        ver, _, rows = _read_db_summary(db_path)
        assert ver == 2, f"re-run reverted DB schema to v{ver}!"
        assert (2, "written-after-upgrade") in rows, f"post-upgrade row lost: {rows}"
        assert not list(db_path.parent.glob("silvasonic.db.rollback-*"))
        # Completed upgrade cleared switch-in-progress.json; no legacy last-migration.json exists.
        assert not (root / "opt" / "silvasonic" / "last-migration.json").exists()
        assert not (
            root / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()
        journal_doc = json.loads(
            (db_path.parent / "migration-journal.json").read_text(encoding="utf-8")
        )
        assert any(
            e.get("kind") == "migration" and e.get("state") == "applied"
            for e in journal_doc["entries"]
        ), journal_doc

        # Case B: Failed D2 start on a Stage 2 re-run also reports failed_unit + rolled_back=False,
        # exit 1, and leaves current, host files, and DB untouched.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="case-b-init")
        bin_b, _, state_b = _install_fake_tools(cb, root=root_b)
        _init_station_env(bin_b, root_b)

        tb_b1, _ = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--containers-stopped", str(tb_b1)]
            )[0]
            == 0
        )
        tb_b2, rel_b2 = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--no-start-target", str(tb_b2)]
            )[0]
            == 0
        )
        conn_b = sqlite3.connect(db_b)
        try:
            conn_b.execute("INSERT INTO stations (id, name) VALUES (2, 'row-before-d2-fail')")
            conn_b.commit()
        finally:
            conn_b.close()

        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_cmds"] = {"restart silvasonic.target": (1, "target start boom")}
        state_b.write_text(json.dumps(st_b), encoding="utf-8")

        code_b, out_b = _run_installer(bin_b, ["--root", str(root_b), "install", str(tb_b2)])
        assert code_b == 1, out_b
        assert out_b["ok"] is False
        assert out_b["failed_unit"] == "silvasonic.target"
        assert out_b["rolled_back"] is False
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b2
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2
        assert (2, "row-before-d2-fail") in rows_b
        assert not list(db_b.parent.glob("silvasonic.db.rollback-*"))

    def test_c4_f1_d4_failing_fresh_upgrade_uses_only_current_run_migration_not_stale_record(
        self, tmp_path: Path
    ) -> None:
        """C4 F1 / D4: automatic rollback uses only this process's migration, never disk records."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A: Completed record from v1->v2 sits on disk; v2->v3 has NO schema migration and
        # fails Recorder check -> auto-rollback restores v2 code/services, NEVER touches DB.
        ca = tmp_path / "no_mig_v3"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="v1-orig")
        bin_a, _, state_a = _install_fake_tools(ca, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)

        tb_a1, _ = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )
        tb_a2, rel_a2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a, ["--root", str(root_a), "install", "--check-timeout", "3", str(tb_a2)]
            )[0]
            == 0
        )
        conn_a = sqlite3.connect(db_a)
        try:
            conn_a.execute("INSERT INTO stations (id, name) VALUES (2, 'v2-live-row')")
            conn_a.commit()
        finally:
            conn_a.close()

        tb_a3, _ = _build_stage2_tarball(
            ca,
            version="0.15.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        # Seed a stale switch-in-progress record targeting rel_a3 -> auto-rollback on a
        # no-migration v2->v3 upgrade must never touch the DB.
        assert not (root_a / "opt" / "silvasonic" / "last-migration.json").exists()
        journal_a = json.loads((db_a.parent / "migration-journal.json").read_text(encoding="utf-8"))
        assert any(e.get("kind") == "migration" for e in journal_a["entries"])

        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_modes"][rec1] = "wrong_version"
        state_a.write_text(json.dumps(st_a), encoding="utf-8")

        code_a3, out_a3 = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--check-timeout", "0.5", str(tb_a3)]
        )
        assert code_a3 == 5, out_a3
        assert out_a3["rolled_back"] is True
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_a2
        ver_a, _, rows_a = _read_db_summary(db_a)
        assert ver_a == 2, f"auto-rollback restored DB from foreign disk record to v{ver_a}!"
        assert (2, "v2-live-row") in rows_a
        assert not list(db_a.parent.glob("silvasonic.db.rollback-*"))
        assert not (
            root_a / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()

        # Case B: Completed v1->v2 record sits on disk; v2->v3 migrates 2->3 and fails Recorder
        # check -> auto-rollback restores ONLY this run's v2 backup (not older v1 backup!).
        cb = tmp_path / "mig_v3"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="v1-orig")
        bin_b, _, state_b = _install_fake_tools(cb, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)

        tb_b1, _ = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_b1),
                ],
            )[0]
            == 0
        )
        tb_b2, rel_b2 = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="5" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--check-timeout", "3", str(tb_b2)]
            )[0]
            == 0
        )
        journal_b = json.loads((db_b.parent / "migration-journal.json").read_text(encoding="utf-8"))
        v1_backup = str(
            db_b.parent
            / [e for e in journal_b["entries"] if e["kind"] == "migration"][-1]["backup"]
        )
        conn_b = sqlite3.connect(db_b)
        try:
            conn_b.execute("INSERT INTO stations (id, name) VALUES (2, 'v2-kept-data')")
            conn_b.commit()
        finally:
            conn_b.close()

        tb_b3, _ = _build_stage2_tarball(
            cb,
            version="0.15.0",
            commit="6" * 40,
            stage=2,
            min_schema_version=3,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=3),
        )
        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_modes"][rec1] = "wrong_version"
        state_b.write_text(json.dumps(st_b), encoding="utf-8")

        code_b3, out_b3 = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--check-timeout", "0.5", str(tb_b3)]
        )
        assert code_b3 == 5, out_b3
        assert out_b3["rolled_back"] is True
        assert out_b3["database_restored"] is True
        assert out_b3["rollback"]["database_rollback"]["backup_path"] != v1_backup
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b2
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2, f"expected v2 restored, got v{ver_b}"
        assert (2, "v2-kept-data") in rows_b

    def test_c3_rerun_adopts_own_interrupted_migration_record_after_kill_before_switch(
        self, tmp_path: Path
    ) -> None:
        """C3 (L1): killing v1->v2 after migration & before switch is adopted cleanly on re-run."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        def _setup_killed_upgrade(case_dir: Path) -> tuple[Path, Path, Path, Path, Path, str, str]:
            case_dir.mkdir()
            root, data_dir = _setup_station_root(case_dir)
            db_path = data_dir / "database" / "silvasonic.db"
            _create_station_sqlite_db(db_path, schema_version=1, station_name="c3-v1-orig")
            bin_dir, _, state_file = _install_fake_tools(case_dir, root=root, active_units=[rec1])
            _init_station_env(bin_dir, root)

            tb_v1, rel_v1 = _build_stage2_tarball(
                case_dir,
                version="0.13.0",
                commit="1" * 40,
                stage=2,
                min_schema_version=1,
                venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
            )
            rc1, out1 = _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )
            assert rc1 == 0, out1
            assert not (root / "opt" / "silvasonic" / "previous").exists()

            tb_v2, rel_v2 = _build_stage2_tarball(
                case_dir,
                version="0.14.0",
                commit="2" * 40,
                stage=2,
                min_schema_version=2,
                venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
            )

            # Kill the first v1->v2 run with SIGKILL right after pre-switch migration and
            # immediately before switching previous/current symlinks (L1 scenario).
            kill_harness = (
                "import importlib.util, os, signal, sys\n"
                f"script_path = {str(_INSTALL_SCRIPT)!r}\n"
                "spec = importlib.util.spec_from_file_location('inst_kill', script_path)\n"
                "assert spec and spec.loader\n"
                "inst = importlib.util.module_from_spec(spec)\n"
                "sys.modules['inst_kill'] = inst\n"
                "spec.loader.exec_module(inst)\n"
                "def _kill_before_switch(*args, **kwargs):\n"
                "    os.kill(os.getpid(), signal.SIGKILL)\n"
                "inst._atomic_symlink = _kill_before_switch\n"
                f"argv = ['--root', {str(root)!r}, 'install', '--check-timeout', '3', "
                f"{str(tb_v2)!r}]\n"
                "inst.main(argv)\n"
            )
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            proc = subprocess.run(
                [sys.executable, "-c", kill_harness],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            assert proc.returncode == -signal.SIGKILL, (
                f"expected SIGKILL (-9), got {proc.returncode}, stderr={proc.stderr!r}"
            )
            assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
            assert not (root / "opt" / "silvasonic" / "previous").exists()
            ver_mid, _, _ = _read_db_summary(db_path)
            assert ver_mid == 2
            sw_rec = json.loads(
                (root / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json").read_text(
                    encoding="utf-8"
                )
            )
            assert sw_rec["from_release"] == rel_v1
            assert sw_rec["to_release"] == rel_v2
            j_mid = json.loads(
                (db_path.parent / "migration-journal.json").read_text(encoding="utf-8")
            )
            assert any(
                e["kind"] == "migration" and e["from_version"] == 1 and e["to_version"] == 2
                for e in j_mid["entries"]
            )
            return root, db_path, bin_dir, state_file, tb_v2, rel_v1, rel_v2

        # Sub-case A: second run fails Recorder check -> adopts interrupted migration from journal,
        # rolls back DB to schema 1 via recover unit, preserves schema-2 set-aside, restarts v1.
        root_a, db_a, bin_a, state_a, tb_a2, rel_a1, _ = _setup_killed_upgrade(
            tmp_path / "c3_rollback"
        )
        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_modes"][rec1] = "wrong_version"
        state_a.write_text(json.dumps(st_a), encoding="utf-8")

        rc_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--check-timeout", "0.5", str(tb_a2)]
        )
        assert rc_a == 5, out_a
        assert out_a["rolled_back"] is True, out_a
        assert out_a["database_restored"] is True, out_a
        assert out_a["rollback"]["database_rollback"]["performed"] is True, out_a
        assert out_a["stage2_services_started"] is True, out_a
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_a1
        ver_a, _, rows_a = _read_db_summary(db_a)
        assert ver_a == 1, f"expected DB restored to schema 1, got {ver_a}"
        assert (1, "c3-v1-orig") in rows_a
        set_aside = list(db_a.parent.glob("silvasonic.db.rollback-*"))
        assert len(set_aside) == 1, set_aside
        ver_aside, _, rows_aside = _read_db_summary(set_aside[0])
        assert ver_aside == 2
        assert (1, "c3-v1-orig") in rows_aside
        assert not (
            root_a / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()

        # Sub-case B: second run with healthy Recorder finishes cleanly with zero manual steps.
        root_b, db_b, bin_b, _, tb_b2, _, rel_b2 = _setup_killed_upgrade(tmp_path / "c3_succeed")
        rc_b, out_b = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--check-timeout", "3", str(tb_b2)]
        )
        assert rc_b == 0, out_b
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b2
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2
        assert (1, "c3-v1-orig") in rows_b
        assert not (
            root_b / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()

    def test_l1_explicit_rollback_with_broken_caddy_refuses_before_switching_current(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L1: broken/missing Caddy probe on rollback refuses before switching current."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="2" * 40, stage=2
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)])[
                0
            ]
            == 0
        )
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == rel_v1

        # Break Caddy binary so its version output is unparsable.
        caddy_bin = root / "usr" / "bin" / "caddy"
        caddy_bin.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('corrupt-caddy-output\\n')\n",
            encoding="utf-8",
        )
        caddy_bin.chmod(0o755)

        log_file.write_text("", encoding="utf-8")
        before_rb = _tree_digest(root)

        rc, out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc == 3, out
        assert out["ok"] is False
        assert "caddy" in out["error"].lower(), out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2, (
            f"rollback switched current before probing Caddy: {out}"
        )
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == rel_v1
        assert _tree_digest(root) == before_rb
        assert not any(c["tool"] == "systemctl" for c in _read_calls(log_file))

    def test_c4_f2_d5_explicit_rollback_refuses_completed_or_missing_and_supports_flags(
        self, tmp_path: Path
    ) -> None:
        """C4 F2 / D5: explicit rollback refuses completed/missing record without choice flag."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A + B + D: Completed record -> refuse without flag (zero changes, zero systemctl);
        # missing record -> refuse without flag; --restore-database restores + reports timestamp;
        # mutually exclusive flags -> exit 2.
        ca = tmp_path / "restore_case"
        ca.mkdir()
        root, data_dir = _setup_station_root(ca)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="d5-v1")
        bin_dir, log_file, _ = _install_fake_tools(ca, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_v2)]
            )[0]
            == 0
        )

        journal_path = db_path.parent / "migration-journal.json"
        journal_raw = journal_path.read_text(encoding="utf-8")
        journal_doc = json.loads(journal_raw)
        mig_entries = [e for e in journal_doc["entries"] if e["kind"] == "migration"]
        assert mig_entries and mig_entries[-1]["state"] == "applied"
        assert not (root / "opt" / "silvasonic" / "last-migration.json").exists()
        assert not (
            root / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()
        backup_name = mig_entries[-1]["backup"]

        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO stations (id, name) VALUES (2, 'post-v2-row')")
            conn.commit()
        finally:
            conn.close()

        # Remove lock file to verify refusal does not even recreate run/silvasonic-install.lock.
        lock_file = root / "run" / "silvasonic-install.lock"
        if lock_file.exists():
            lock_file.unlink()
        tree_before = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")

        code_refuse, out_refuse = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--check-timeout", "3"]
        )
        assert code_refuse == 3, out_refuse
        assert out_refuse["ok"] is False
        assert backup_name in out_refuse["error"], out_refuse
        assert "--restore-database" in out_refuse["error"], out_refuse
        assert "--keep-database" in out_refuse["error"], out_refuse
        assert out_refuse.get("backup_timestamp"), out_refuse
        assert out_refuse["backup_timestamp"] in out_refuse["error"], out_refuse
        assert "Recordings are indexed again from their journals" in out_refuse["error"], out_refuse
        assert _tree_digest(root) == tree_before
        assert not lock_file.exists()
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        # Missing migration journal also refuses without a flag, leaving tree & systemctl untouched.
        journal_path.unlink()
        tree_missing = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")
        code_miss, out_miss = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--check-timeout", "3"]
        )
        assert code_miss == 3, out_miss
        assert out_miss["ok"] is False
        assert "--restore-database" in out_miss["error"]
        assert "--keep-database" in out_miss["error"]
        assert _tree_digest(root) == tree_missing
        assert not [c for c in _read_calls(log_file) if c["tool"] == "systemctl"]

        # Passing both mutually exclusive flags returns EXIT_USAGE (2).
        code_both, out_both = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--keep-database"],
        )
        assert code_both == 2, out_both
        assert out_both["ok"] is False

        # Restore migration journal and run --restore-database -> restores v1 + reports timestamp.
        journal_path.write_text(journal_raw, encoding="utf-8")
        code_rest, out_rest = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--check-timeout", "3"],
        )
        assert code_rest == 0, out_rest
        assert out_rest["ok"] is True
        assert out_rest["current"] == rel_v1
        assert out_rest["database_restored"] is True
        assert out_rest["stage2_services_started"] is True
        assert out_rest.get("backup_timestamp"), out_rest
        assert out_rest["database_rollback"].get("backup_timestamp") == out_rest["backup_timestamp"]
        ver_rest, _, rows_rest = _read_db_summary(db_path)
        assert ver_rest == 1
        assert rows_rest == [(1, "d5-v1")]
        set_aside = Path(out_rest["database_rollback"]["set_aside_path"])
        assert set_aside.is_file()
        assert (2, "post-v2-row") in _read_db_summary(set_aside)[2]

        # Case C: --keep-database rolls back code + Recorders only, keeps live DB untouched,
        # leaves target Stage 2 services stopped, and reports the D1 fields.
        cc = tmp_path / "keep_case"
        cc.mkdir()
        root_k, data_k = _setup_station_root(cc)
        db_k = data_k / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_k, schema_version=1, station_name="d5-keep-v1")
        bin_k, log_k, _ = _install_fake_tools(cc, root=root_k, active_units=[rec1])
        _init_station_env(bin_k, root_k)

        tb_k1, rel_k1 = _build_stage2_tarball(
            cc,
            version="0.13.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_k,
                [
                    "--root",
                    str(root_k),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_k1),
                ],
            )[0]
            == 0
        )
        tb_k2, _ = _build_stage2_tarball(
            cc,
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_k, ["--root", str(root_k), "install", "--check-timeout", "3", str(tb_k2)]
            )[0]
            == 0
        )
        conn_k = sqlite3.connect(db_k)
        try:
            conn_k.execute("INSERT INTO stations (id, name) VALUES (2, 'kept-v2-row')")
            conn_k.commit()
        finally:
            conn_k.close()

        log_k.write_text("", encoding="utf-8")
        code_k, out_k = _run_installer(
            bin_k,
            ["--root", str(root_k), "rollback", "--keep-database", "--check-timeout", "3"],
        )
        assert code_k == 0, out_k
        assert out_k["ok"] is True
        assert out_k["current"] == rel_k1
        assert out_k["rolled_back"] is True
        assert out_k["database_restored"] is False
        assert "database_rollback_error" in out_k and out_k["database_rollback_error"] is None
        assert out_k["stage2_services_started"] is False
        assert out_k["database_rollback"]["performed"] is False
        assert out_k["database_rollback"]["kept"] is True
        assert (root_k / "opt" / "silvasonic" / "current").resolve().name == rel_k1
        ver_k, _, rows_k = _read_db_summary(db_k)
        assert ver_k == 2
        assert (2, "kept-v2-row") in rows_k
        assert not list(db_k.parent.glob("silvasonic.db.rollback-*"))
        sys_k = [c["args"] for c in _read_calls(log_k) if c["tool"] == "systemctl"]
        assert ["restart", rec1] in sys_k, sys_k
        assert ["stop", "silvasonic.target"] in sys_k, sys_k
        stop_idx_k = sys_k.index(["stop", "silvasonic.target"])
        assert not any(
            a[:1] in (["restart"], ["start"])
            and any(u in a for u in ("silvasonic.target", "silvasonic-database-migrate.service"))
            for a in sys_k[stop_idx_k + 1 :]
        ), sys_k

    def test_c4_f2_d5_explicit_rollback_uncompleted_record_and_stage1_target_need_no_flag(
        self, tmp_path: Path
    ) -> None:
        """C4 F2 / D5: uncompleted record runs D1 without flag; Stage 1 target never restores DB."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A: Not-completed migration record -> plain rollback runs D1 DB restore without flag.
        ca = tmp_path / "uncompleted"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="uncompleted-v1")
        bin_a, _, _ = _install_fake_tools(ca, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)

        tb_a1, rel_a1 = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="5" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )
        tb_a2, rel_a2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="6" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a, ["--root", str(root_a), "install", "--check-timeout", "3", str(tb_a2)]
            )[0]
            == 0
        )
        # Simulate an install that failed mid-way and left switch-in-progress.json on disk.
        sw_a = root_a / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        sw_a.write_text(
            json.dumps(
                {
                    "from_release": rel_a1,
                    "to_release": rel_a2,
                    "started_at": "2026-12-22T00:00:00Z",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "rollback", "--check-timeout", "3"]
        )
        assert code_a == 0, out_a
        assert out_a["ok"] is True
        assert out_a["current"] == rel_a1
        assert out_a["database_restored"] is True
        assert out_a["stage2_services_started"] is True
        assert out_a.get("backup_timestamp"), out_a
        assert _read_db_summary(db_a)[0] == 1

        # Case B: Rollback to Stage 1 release needs neither flag and NEVER restores the database.
        cb = tmp_path / "to_stage1"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="s1-init")
        bin_b, log_b, _ = _install_fake_tools(cb, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)

        tb_s1, rel_s1 = _build_stage2_tarball(cb, version="0.12.0", commit="7" * 40, stage=1)
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--check-timeout", "3", str(tb_s1)]
            )[0]
            == 0
        )
        tb_s2, _ = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="8" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_s2),
                ],
            )[0]
            == 0
        )
        conn_b = sqlite3.connect(db_b)
        try:
            conn_b.execute(
                "INSERT INTO stations (id, name) VALUES (2, 'stage2-data-kept-on-s1-rb')"
            )
            conn_b.commit()
        finally:
            conn_b.close()

        log_b.write_text("", encoding="utf-8")
        code_b, out_b = _run_installer(
            bin_b, ["--root", str(root_b), "rollback", "--check-timeout", "3"]
        )
        assert code_b == 0, out_b
        assert out_b["ok"] is True
        assert out_b["current"] == rel_s1
        assert out_b["database_rollback"]["performed"] is False
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2, f"Stage 1 rollback must never restore DB, got v{ver_b}"
        assert (2, "stage2-data-kept-on-s1-rb") in rows_b
        assert not list(db_b.parent.glob("silvasonic.db.rollback-*"))
        sys_b = [c["args"] for c in _read_calls(log_b) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_b, sys_b
        assert ["disable", "silvasonic.target"] in sys_b, sys_b
        assert ["restart", rec1] in sys_b, sys_b

    def test_rv4_m1_rollback_stage2_restart_failure_preserves_exit_5_and_recorder_fields(
        self, tmp_path: Path
    ) -> None:
        """RV4 M1: failing Stage 2 restart in rollback step (d) keeps exit 5 and rollback fields."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        def _wrap_fail_target_restart_on_rel(bin_dir: Path, root: Path, rel: str) -> None:
            real = bin_dir / "systemctl.real"
            (bin_dir / "systemctl").rename(real)
            wrapper = bin_dir / "systemctl"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                f"cur = Path({str(root / 'opt' / 'silvasonic' / 'current')!r})\n"
                "args = sys.argv[1:]\n"
                f"if args == ['restart', 'silvasonic.target'] and cur.resolve().name == {rel!r}:\n"
                "    sys.stderr.write('Job for silvasonic.target failed (api start timeout)\\n')\n"
                "    sys.exit(1)\n"
                f"os.execv({str(real)!r}, [{str(real)!r}, *args])\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

        # Case A: Recorder failure on v2 -> auto-rollback flips to v1 & restores DB, then
        # restart silvasonic.target on v1 fails -> exit 5, rolled_back=True, original failed_unit.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="m1-a")
        bin_a, _, state_a = _install_fake_tools(ca, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)

        tb_a1, rel_a1 = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )
        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_modes"][rec1] = "wrong_version"
        state_a.write_text(json.dumps(st_a), encoding="utf-8")
        _wrap_fail_target_restart_on_rel(bin_a, root_a, rel_a1)

        tb_a2, rel_a2 = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_a, out_a = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--check-timeout", "0.5", str(tb_a2)]
        )
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_a1
        assert code_a == 5, out_a
        assert out_a["ok"] is False
        assert out_a["release_id"] == rel_a2
        assert out_a["rolled_back"] is True, out_a
        assert out_a["failed_unit"] == rec1, out_a
        assert out_a.get("failed_check"), out_a
        assert out_a["database_restored"] is True, out_a
        assert out_a["stage2_services_started"] is False, out_a
        assert "silvasonic.target" in out_a.get("rollback_error", ""), out_a
        assert _read_db_summary(db_a)[0] == 1
        st_file_a = json.loads(
            (root_a / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert st_file_a.get("stage2_start_pending") is True, st_file_a

        # Case B: Post-switch error path -> rollback flips to v1 & restores DB, then v1 target
        # restart fails -> rolled_back=True, exit 5, stage2_services_started=False, rollback_error.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="m1-b")
        bin_b, _, state_b = _install_fake_tools(cb, root=root_b)
        _init_station_env(bin_b, root_b)

        tb_b1, rel_b1 = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--containers-stopped", str(tb_b1)]
            )[0]
            == 0
        )
        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_once_cmds"] = {
            "restart silvasonic-database-migrate.service": (1, "v2 start fail")
        }
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        _wrap_fail_target_restart_on_rel(bin_b, root_b, rel_b1)

        tb_b2, _ = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_b, out_b = _run_installer(bin_b, ["--root", str(root_b), "install", str(tb_b2)])
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b1
        assert code_b == 5, out_b
        assert out_b["ok"] is False
        assert out_b["rolled_back"] is True, out_b
        assert out_b["database_restored"] is True, out_b
        assert out_b["stage2_services_started"] is False, out_b
        assert "silvasonic.target" in out_b.get("rollback_error", ""), out_b
        assert _read_db_summary(db_b)[0] == 1

        # Case C: post_version < min_schema_version -> DB restored, then v1 target restart fails
        # -> exit 5, rolled_back=True, database_restored=True, stage2_services_started=False.
        cc = tmp_path / "case_c"
        cc.mkdir()
        root_c, data_c = _setup_station_root(cc)
        db_c = data_c / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_c, schema_version=1, station_name="m1-c")
        bin_c, _, _ = _install_fake_tools(cc, root=root_c)
        _init_station_env(bin_c, root_c)

        tb_c1, rel_c1 = _build_stage2_tarball(
            cc,
            version="0.13.0",
            commit="5" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_c, ["--root", str(root_c), "install", "--containers-stopped", str(tb_c1)]
            )[0]
            == 0
        )
        _wrap_fail_target_restart_on_rel(bin_c, root_c, rel_c1)

        tb_c2, _ = _build_stage2_tarball(
            cc,
            version="0.14.0",
            commit="6" * 40,
            stage=2,
            min_schema_version=3,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code_c, out_c = _run_installer(bin_c, ["--root", str(root_c), "install", str(tb_c2)])
        assert (root_c / "opt" / "silvasonic" / "current").resolve().name == rel_c1
        assert code_c == 5, out_c
        assert out_c["ok"] is False
        assert out_c["rolled_back"] is True, out_c
        assert out_c["database_restored"] is True, out_c
        assert out_c["stage2_services_started"] is False, out_c
        assert "silvasonic.target" in out_c.get("rollback_error", ""), out_c
        assert _read_db_summary(db_c)[0] == 1

        # Case D: Explicit rollback --restore-database -> flips to v1 & restores DB, then v1
        # target restart fails -> exit 5, rolled_back=True, database_restored=True, rollback_error.
        cd = tmp_path / "case_d"
        cd.mkdir()
        root_d, data_d = _setup_station_root(cd)
        db_d = data_d / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_d, schema_version=1, station_name="m1-d")
        bin_d, _, _ = _install_fake_tools(cd, root=root_d)
        _init_station_env(bin_d, root_d)

        tb_d1, rel_d1 = _build_stage2_tarball(
            cd,
            version="0.13.0",
            commit="7" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_d, ["--root", str(root_d), "install", "--containers-stopped", str(tb_d1)]
            )[0]
            == 0
        )
        tb_d2, _ = _build_stage2_tarball(
            cd,
            version="0.14.0",
            commit="8" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert _run_installer(bin_d, ["--root", str(root_d), "install", str(tb_d2)])[0] == 0
        _wrap_fail_target_restart_on_rel(bin_d, root_d, rel_d1)

        code_d, out_d = _run_installer(
            bin_d, ["--root", str(root_d), "rollback", "--restore-database"]
        )
        assert (root_d / "opt" / "silvasonic" / "current").resolve().name == rel_d1
        assert code_d == 5, out_d
        assert out_d["ok"] is False
        assert out_d["rolled_back"] is True, out_d
        assert out_d["current"] == rel_d1
        assert out_d["database_restored"] is True, out_d
        assert out_d["stage2_services_started"] is False, out_d
        assert "silvasonic.target" in out_d.get("rollback_error", ""), out_d
        assert _read_db_summary(db_d)[0] == 1

    def test_rv4_l2_db_restore_preserves_original_group_and_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RV4 L2: non-destructive DB restore preserves original st_gid and file mode."""
        inst = _load_module("silvasonic_install_rv4_l2", _INSTALL_SCRIPT)

        # Case A: End-to-end rollback preserves mode 0o660 (and real supplementary gid if present).
        ca = tmp_path / "e2e"
        ca.mkdir()
        root, data_dir = _setup_station_root(ca)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="l2-gid")
        bin_dir, _, _ = _install_fake_tools(ca, root=root)
        _init_station_env(bin_dir, root)

        tb1, _ = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb1)]
            )[0]
            == 0
        )
        tb2, _ = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb2)])[0] == 0

        os.chmod(db_path, 0o660)
        alt_gids = [g for g in os.getgroups() if g != os.getegid() and g != 65534]
        if alt_gids:
            os.chown(db_path, -1, alt_gids[0])
        orig_st = db_path.stat()

        code_rb, out_rb = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--restore-database"]
        )
        assert code_rb == 0, out_rb
        restored_st = db_path.stat()
        assert (restored_st.st_mode & 0o777) == 0o660, oct(restored_st.st_mode & 0o777)
        assert restored_st.st_gid == orig_st.st_gid

        # Case B: Deterministic spy verifying _DB_RESTORE_HELPER calls os.fchown(fd, -1, orig_gid)
        # before os.fchmod(fd, orig_mode) and os.replace even when sandbox has 1 real group.
        cb = tmp_path / "helper_spy"
        cb.mkdir()
        db_b = cb / "silvasonic.db"
        bk_b = cb / "silvasonic.db.pre-migration-20261212T000000Z"
        _create_station_sqlite_db(db_b, schema_version=2, station_name="spy-v2")
        _create_station_sqlite_db(bk_b, schema_version=1, station_name="spy-v1")
        os.chmod(db_b, 0o660)
        target_gid = os.getegid() + 77
        spy_driver = (
            "import io, json, os, sys\n"
            f"target_gid = {target_gid}\n"
            "events = []\n"
            "orig_lstat = os.lstat\n"
            "orig_fchown = os.fchown\n"
            "orig_fchmod = os.fchmod\n"
            "orig_replace = os.replace\n"
            "class _FakeStat:\n"
            "    def __init__(self, st, gid):\n"
            "        self._st = st\n"
            "        self.st_gid = gid\n"
            "    def __getattr__(self, name):\n"
            "        return getattr(self._st, name)\n"
            "def _spy_lstat(path, *a, **kw):\n"
            "    st = orig_lstat(path, *a, **kw)\n"
            "    if path == 'silvasonic.db':\n"
            "        return _FakeStat(st, target_gid)\n"
            "    return st\n"
            "def _spy_fchown(fd, uid, gid):\n"
            "    events.append(('fchown', uid, gid))\n"
            "def _spy_fchmod(fd, mode):\n"
            "    events.append(('fchmod', mode))\n"
            "    return orig_fchmod(fd, mode)\n"
            "def _spy_replace(src, dst, *a, **kw):\n"
            "    events.append(('replace', src, dst))\n"
            "    return orig_replace(src, dst, *a, **kw)\n"
            "os.lstat = _spy_lstat\n"
            "os.fchown = _spy_fchown\n"
            "os.fchmod = _spy_fchmod\n"
            "os.replace = _spy_replace\n"
            "sys.stdin = io.StringIO(json.dumps({\n"
            f"    'db_dir': {str(cb)!r},\n"
            "    'db_name': 'silvasonic.db',\n"
            f"    'backup_name': {bk_b.name!r},\n"
            "}))\n"
            "buf = io.StringIO()\n"
            "orig_stdout = sys.stdout\n"
            "sys.stdout = buf\n"
            f"exec({inst._DB_RESTORE_HELPER!r}, {{'__name__': '__main__'}})\n"
            "sys.stdout = orig_stdout\n"
            "print(json.dumps({'out': json.loads(buf.getvalue()), 'events': events}))\n"
        )
        proc_spy = subprocess.run(
            [sys.executable, "-c", spy_driver],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_spy.returncode == 0, proc_spy.stderr
        spy_res = json.loads(proc_spy.stdout)
        ev = spy_res["events"]
        assert ["fchown", -1, target_gid] in ev, ev
        assert ["fchmod", 0o660] in ev, ev
        fchown_idx = ev.index(["fchown", -1, target_gid])
        fchmod_idx = ev.index(["fchmod", 0o660])
        replace_idx = next(i for i, e in enumerate(ev) if e[0] == "replace")
        assert fchown_idx < fchmod_idx < replace_idx, ev

        # Case C: Root fallback restores target_gid if runuser helper hit PermissionError.
        cc = tmp_path / "root_fallback"
        cc.mkdir()
        db_c = cc / "silvasonic.db"
        bk_c = cc / "silvasonic.db.pre-migration-20261212T000001Z"
        _create_station_sqlite_db(db_c, schema_version=1, station_name="root-fb")
        fake_owner = inst.OwnerInfo(
            user="station", uid=os.geteuid(), group="station", gid=os.getegid()
        )
        root_fchown_calls: list[tuple[int, int]] = []

        def _fake_run_tool(*_args: Any, **_kwargs: Any) -> Any:
            return subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "set_aside_path": str(cc / "silvasonic.db.rollback-20261212T000002Z"),
                        "set_aside_wal_path": None,
                        "set_aside_shm_path": None,
                        "restored_from": str(bk_c),
                        "orig_gid": target_gid,
                        "orig_mode": 0o660,
                        "group_preserved": False,
                    }
                ),
                stderr="",
            )

        with monkeypatch.context() as mp:
            mp.setattr(inst, "_run_tool", _fake_run_tool)
            mp.setattr(inst.os, "geteuid", lambda: 0)
            mp.setattr(
                inst.os, "fchown", lambda _fd, uid, gid: root_fchown_calls.append((uid, gid))
            )
            inst._restore_db_from_backup_non_destructive(db_c, bk_c, fake_owner, actions=[])
        assert root_fchown_calls == [(fake_owner.uid, target_gid)], root_fchown_calls
        assert (db_c.stat().st_mode & 0o777) == 0o660

    def test_rv4_l1_stage1_rollback_restore_database_refusal_message_is_accurate(
        self, tmp_path: Path
    ) -> None:
        """RV4 L1: D5 Stage 1 --restore-database refusal does not misstate container stack DB."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="l1-msg")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_s1, _ = _build_stage2_tarball(tmp_path, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1)])[0] == 0
        tb_s2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--containers-stopped", str(tb_s2)]
            )[0]
            == 0
        )

        code, out = _run_installer(bin_dir, ["--root", str(root), "rollback", "--restore-database"])
        assert code == 3, out
        assert out["ok"] is False
        assert "stage 1 does not use the database" not in out["error"].lower(), out
        assert "recorder" in out["error"].lower(), out
        assert "container" in out["error"].lower(), out
        assert _read_db_summary(db_path)[0] == 2

    def test_rev2_m1_interrupted_install_rerun_marks_migration_completed_for_d5(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 M1: green re-run after an interrupted upgrade marks migration completed."""
        # Case A: Killed after migration + current flip + host files, before service restart.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root_a, data_a = _setup_station_root(ca)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="v1-a")
        bin_a, _, state_a = _install_fake_tools(ca, root=root_a)
        _init_station_env(bin_a, root_a)

        tb_v1a, _ = _build_stage2_tarball(
            ca,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1a),
                ],
            )[0]
            == 0
        )

        tb_v2a, rel_v2a = _build_stage2_tarball(
            ca,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        inst_a = _load_module("silvasonic_install_rev2_m1_a", _INSTALL_SCRIPT)

        def _kill_restart(*_args: Any, **_kwargs: Any) -> Any:
            raise SystemExit(137)

        with monkeypatch.context() as mp:
            mp.setattr(inst_a, "_restart_stage2_services", _kill_restart)
            mp.setenv("PATH", f"{bin_a}{os.pathsep}{os.environ.get('PATH', '')}")
            with pytest.raises(SystemExit):
                inst_a.main(["--root", str(root_a), "install", "--skip-models", str(tb_v2a)])

        sw_path_a = root_a / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_v2a
        assert sw_path_a.is_file()
        assert json.loads(sw_path_a.read_text(encoding="utf-8")).get("to_release") == rel_v2a

        # A1: --dry-run re-run must not clear switch-in-progress.json.
        code_dr, out_dr = _run_installer(
            bin_a, ["--root", str(root_a), "--dry-run", "install", "--skip-models", str(tb_v2a)]
        )
        assert code_dr == 0, out_dr
        assert sw_path_a.is_file()

        # A2: Failing re-run (D4a) keeps switch-in-progress.json so operator can still roll back.
        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_cmds"]["restart silvasonic.target"] = [1, "simulated restart error"]
        state_a.write_text(json.dumps(st_a), encoding="utf-8")
        code_fail, out_fail = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_v2a)]
        )
        assert code_fail == 1, out_fail
        assert out_fail["rolled_back"] is False
        assert sw_path_a.is_file()

        # A3: Green re-run converges and clears switch-in-progress.json.
        st_a["fail_cmds"].pop("restart silvasonic.target", None)
        state_a.write_text(json.dumps(st_a), encoding="utf-8")
        code_ok, out_ok = _run_installer(
            bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_v2a)]
        )
        assert code_ok == 0, out_ok
        assert not sw_path_a.exists()

        conn_a = sqlite3.connect(db_a, isolation_level=None)
        conn_a.execute("INSERT INTO stations (id, name) VALUES (2, 'written-after-upgrade')")
        conn_a.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn_a.close()

        # Later flag-less rollback must refuse with exit 3 (D5) and keep the live DB untouched.
        rb_code_a, rb_out_a = _run_installer(bin_a, ["--root", str(root_a), "rollback"])
        assert rb_code_a == 3, rb_out_a
        assert rb_out_a.get("requires_choice") is True, rb_out_a
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_v2a
        ver_a, _, rows_a = _read_db_summary(db_a)
        assert ver_a == 2
        assert (2, "written-after-upgrade") in rows_a
        assert not list((data_a / "database").glob("silvasonic.db.rollback-*"))

        # Case B: Killed after pre-switch DB migration but BEFORE current symlink flip.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, data_b = _setup_station_root(cb)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="v1-b")
        bin_b, _, _ = _install_fake_tools(cb, root=root_b)
        _init_station_env(bin_b, root_b)

        tb_v1b, rel_v1b = _build_stage2_tarball(
            cb,
            version="0.13.0",
            commit="3" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1b),
                ],
            )[0]
            == 0
        )

        tb_v2b, rel_v2b = _build_stage2_tarball(
            cb,
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        inst_b = _load_module("silvasonic_install_rev2_m1_b", _INSTALL_SCRIPT)
        orig_symlink = inst_b._atomic_symlink

        def _kill_on_current_flip(
            link_path: Path, target: str, *, root: Path | None = None
        ) -> None:
            if link_path.name == "current" and rel_v2b in target:
                raise SystemExit(137)
            orig_symlink(link_path, target, root=root)

        with monkeypatch.context() as mp:
            mp.setattr(inst_b, "_atomic_symlink", _kill_on_current_flip)
            mp.setenv("PATH", f"{bin_b}{os.pathsep}{os.environ.get('PATH', '')}")
            with pytest.raises(SystemExit):
                inst_b.main(["--root", str(root_b), "install", "--skip-models", str(tb_v2b)])

        sw_path_b = root_b / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_v1b
        assert sw_path_b.is_file()
        assert json.loads(sw_path_b.read_text(encoding="utf-8")).get("to_release") == rel_v2b

        # Re-run finishes the upgrade (migration is now a no-op since DB is already v2).
        code_ok_b, out_ok_b = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--skip-models", str(tb_v2b)]
        )
        assert code_ok_b == 0, out_ok_b
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_v2b
        assert not sw_path_b.exists()

        conn_b = sqlite3.connect(db_b, isolation_level=None)
        conn_b.execute("INSERT INTO stations (id, name) VALUES (3, 'written-after-pre-flip-kill')")
        conn_b.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn_b.close()

        rb_code_b, rb_out_b = _run_installer(bin_b, ["--root", str(root_b), "rollback"])
        assert rb_code_b == 3, rb_out_b
        assert rb_out_b.get("requires_choice") is True, rb_out_b
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2
        assert (3, "written-after-pre-flip-kill") in rows_b
        assert not list((data_b / "database").glob("silvasonic.db.rollback-*"))

    def test_rev2_l2_stage1_rollback_recorder_failure_preserves_base_exit_1(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L2 / F2: pure Stage 1 rollback verification failure exits 1 like base."""
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"

        # Case A: Explicit Stage 1 -> Stage 1 rollback whose Recorder check fails exits 1.
        ca = tmp_path / "case_a"
        ca.mkdir()
        root_a, _ = _setup_station_root(ca)
        bin_a, _, state_a = _install_fake_tools(ca, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)
        tb1_a, rel1_a = _build_stage2_tarball(ca, version="0.12.0", commit="1" * 40, stage=1)
        tb2_a, _ = _build_stage2_tarball(ca, version="0.12.1", commit="2" * 40, stage=1)
        for tb in (tb1_a, tb2_a):
            code, out = _run_installer(
                bin_a, ["--root", str(root_a), "install", "--check-timeout", "3", str(tb)]
            )
            assert code == 0, out

        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["fail_modes"][rec1] = "wrong_version"
        state_a.write_text(json.dumps(st_a), encoding="utf-8")

        code_rb, out_rb = _run_installer(
            bin_a, ["--root", str(root_a), "rollback", "--check-timeout", "0.5"]
        )
        assert code_rb == 1, out_rb
        assert out_rb["ok"] is False
        assert out_rb["failed_unit"] == rec1
        assert out_rb["restarted_units"] == [rec1]
        assert "rollback verification failed" in out_rb["error"].lower()
        assert "rolled_back" not in out_rb
        assert "rollback_failed_unit" not in out_rb
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel1_a

        # Case B: Automatic Stage 1 -> Stage 1 rollback whose own Recorder check fails exits 1.
        cb = tmp_path / "case_b"
        cb.mkdir()
        root_b, _ = _setup_station_root(cb)
        bin_b, _, state_b = _install_fake_tools(cb, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)
        tb1_b, rel1_b = _build_stage2_tarball(cb, version="0.12.0", commit="3" * 40, stage=1)
        tb2_b, _ = _build_stage2_tarball(cb, version="0.12.1", commit="4" * 40, stage=1)
        assert (
            _run_installer(
                bin_b, ["--root", str(root_b), "install", "--check-timeout", "3", str(tb1_b)]
            )[0]
            == 0
        )

        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_modes"][rec1] = "wrong_version"
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        sc_b = bin_b / "systemctl"
        sc_b_text = sc_b.read_text(encoding="utf-8")
        old_pop = 'fail_mode = state["fail_modes"].pop(unit, None)'
        assert old_pop in sc_b_text
        sc_b.write_text(
            sc_b_text.replace(old_pop, 'fail_mode = state["fail_modes"].get(unit)'),
            encoding="utf-8",
        )

        code_inst, out_inst = _run_installer(
            bin_b, ["--root", str(root_b), "install", "--check-timeout", "0.5", str(tb2_b)]
        )
        assert code_inst == 1, out_inst
        assert out_inst["ok"] is False
        assert out_inst["failed_unit"] == rec1
        assert "rollback verification failed" in out_inst["error"].lower()
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel1_b


@pytest.mark.unit
class TestStage2UninstallAndStage1RollbackOwnership:
    """B7: uninstall and Stage 1 rollback on a Stage 2 host never remove foreign system units."""

    def test_b7_uninstall_on_stage2_removes_only_manifest_files_and_keeps_foreign_units(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        (data_dir / "recordings").mkdir(parents=True, exist_ok=True)
        (data_dir / "recordings" / "keep.flac").write_bytes(b"KEEP-AUDIO")

        # Foreign host units installed by Ansible or Debian packages (NOT in release manifest).
        sys_dir = root / "etc" / "systemd" / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        foreign_net_helper = sys_dir / "silvasonic-network-helper.service"
        foreign_net_helper.write_text(
            "[Unit]\nDescription=Externally managed helper\n", encoding="utf-8"
        )
        foreign_caddy = sys_dir / "caddy.service"
        foreign_caddy.write_text(
            "[Unit]\nDescription=Debian Caddy package unit\n", encoding="utf-8"
        )
        foreign_other = sys_dir / "other-pkg.service"
        foreign_other.write_text("[Unit]\nDescription=Unrelated system unit\n", encoding="utf-8")
        foreign_caddy_dropin = sys_dir / "caddy.service.d" / "99-local-admin.conf"
        foreign_caddy_dropin.parent.mkdir(parents=True, exist_ok=True)
        foreign_caddy_dropin.write_text("[Service]\n# local admin drop-in\n", encoding="utf-8")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        # Stage 2 release that omits silvasonic-network-helper.service from its manifest.
        tb_s2, rel_s2 = _build_stage2_tarball(
            tmp_path,
            stage=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-network-helper.service"},
        )
        code1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_s2)]
        )
        assert code1 == 0, out1
        enc_key = root / "etc" / "silvasonic" / "credentials" / "encryption-key"
        assert enc_key.is_file()
        enc_key_bytes = enc_key.read_bytes()

        log_file.write_text("", encoding="utf-8")
        code_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code_un == 0, out_un
        assert out_un["ok"] is True
        assert out_un["releases_kept"] is True
        assert out_un["data_kept"] is True

        # silvasonic.target + active Recorder stopped; journald restarted (50-silvasonic.conf gone).
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        assert ["stop", rec1] in sys_calls, sys_calls
        assert ["restart", "systemd-journald"] in sys_calls, sys_calls
        assert ["daemon-reload"] in sys_calls

        # Manifest-owned Stage 2/1 host files removed + empty managed drop-in dirs removed.
        assert not (sys_dir / "silvasonic.target").exists()
        assert not (sys_dir / "silvasonic-api.service").exists()
        assert not (sys_dir / "silvasonic-api.service.d").exists()
        assert not (sys_dir / "silvasonic-birdnet.service.d").exists()
        assert not (sys_dir / "silvasonic-recorder@.service").exists()
        assert not (sys_dir / "caddy.service.d" / "silvasonic.conf").exists()
        assert not (root / "etc" / "caddy" / "Caddyfile").exists()
        assert not (root / "etc" / "systemd" / "journald.conf.d" / "50-silvasonic.conf").exists()

        # Foreign units and foreign drop-ins NEVER disabled and NEVER removed!
        assert foreign_net_helper.is_file()
        assert foreign_caddy.is_file()
        assert foreign_other.is_file()
        assert foreign_caddy_dropin.is_file()
        assert ["disable", "silvasonic-network-helper.service"] not in sys_calls
        assert ["disable", "caddy.service"] not in sys_calls
        assert ["disable", "other-pkg.service"] not in sys_calls

        # Releases, data, station.env, and encryption-key preserved.
        assert (root / "opt" / "silvasonic" / "releases" / rel_s2).is_dir()
        assert (data_dir / "recordings" / "keep.flac").read_bytes() == b"KEEP-AUDIO"
        assert (root / "etc" / "silvasonic" / "station.env").is_file()
        assert enc_key.read_bytes() == enc_key_bytes

    def test_b7_stage1_rollback_on_stage2_removes_only_stage2_files_keeps_foreign_units(
        self, tmp_path: Path
    ) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="stage1-origin")

        sys_dir = root / "etc" / "systemd" / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        foreign_net_helper = sys_dir / "silvasonic-network-helper.service"
        foreign_net_helper.write_text(
            "[Unit]\nDescription=Ansible network helper\n", encoding="utf-8"
        )
        foreign_caddy = sys_dir / "caddy.service"
        foreign_caddy.write_text("[Unit]\nDescription=Debian Caddy unit\n", encoding="utf-8")
        foreign_other = sys_dir / "other-pkg.service"
        foreign_other.write_text("[Unit]\nDescription=Foreign package unit\n", encoding="utf-8")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        # 1. Start on Stage 1 release v1.
        tb_s1, rel_s1 = _build_stage2_tarball(
            tmp_path,
            version="0.12.0",
            commit="1111111111111111111111111111111111111111",
            stage=1,
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb_s1)]
            )[0]
            == 0
        )

        # 2. Upgrade to Stage 2 release v2 (omitting foreign network helper from manifest,
        #    migrating DB v1 -> v2).
        tb_s2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.14.0",
            commit="2222222222222222222222222222222222222222",
            stage=2,
            min_schema_version=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-network-helper.service"},
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        code2, out2 = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "install",
                "--containers-stopped",
                "--check-timeout",
                "3",
                str(tb_s2),
            ],
        )
        assert code2 == 0, out2
        assert (sys_dir / "silvasonic.target").is_file()
        assert (root / "etc" / "caddy" / "Caddyfile").is_file()
        assert _read_db_summary(db_path)[0] == 2
        enc_key = root / "etc" / "silvasonic" / "credentials" / "encryption-key"
        enc_key_bytes = enc_key.read_bytes()

        # 3. Roll back to Stage 1 v1.
        log_file.write_text("", encoding="utf-8")
        rb_code, rb_out = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--check-timeout", "3"]
        )
        assert rb_code == 0, rb_out
        assert rb_out["ok"] is True
        assert rb_out["current"] == rel_s1

        # Stage 2 manifest-owned files removed; Stage 1 files restored.
        assert not (sys_dir / "silvasonic.target").exists()
        assert not (sys_dir / "silvasonic-api.service").exists()
        assert not (sys_dir / "silvasonic-birdnet.service.d").exists()
        assert not (sys_dir / "caddy.service.d" / "silvasonic.conf").exists()
        assert not (root / "etc" / "caddy" / "Caddyfile").exists()
        assert not (root / "etc" / "systemd" / "journald.conf.d" / "50-silvasonic.conf").exists()
        assert (sys_dir / "silvasonic-recorder@.service").is_file()
        assert (sys_dir / "silvasonic-recorder@.service.d" / "10-silvasonic-station.conf").is_file()

        # Foreign units and encryption-key preserved!
        assert foreign_net_helper.is_file()
        assert foreign_caddy.is_file()
        assert foreign_other.is_file()
        assert enc_key.read_bytes() == enc_key_bytes

        # Stage 2 target stopped & obsolete managed units disabled; Stage 2 services NOT restarted!
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        assert ["disable", "silvasonic.target"] in sys_calls, sys_calls
        assert ["disable", "silvasonic-api.service"] in sys_calls, sys_calls
        assert ["disable", "silvasonic-network-helper.service"] not in sys_calls
        assert ["disable", "caddy.service"] not in sys_calls
        assert ["disable", "other-pkg.service"] not in sys_calls
        assert ["restart", "silvasonic.target"] not in sys_calls
        assert ["restart", "silvasonic-database-migrate.service"] not in sys_calls
        assert ["restart", "caddy.service"] not in sys_calls
        assert ["restart", "systemd-journald"] in sys_calls
        assert ["restart", rec1] in sys_calls

        # D5: rollback to a Stage 1 release needs neither flag and never restores the DB.
        assert rb_out["database_rollback"]["performed"] is False
        ver, _, rows = _read_db_summary(db_path)
        assert ver == 2
        assert rows == [(1, "stage1-origin")]
        assert not list(db_path.parent.glob("silvasonic.db.rollback-*"))

    def test_h1_foreign_network_helper_survives_stage1_rollback_when_shipped_in_release(
        self, tmp_path: Path
    ) -> None:
        """H1/B7: pre-existing foreign network-helper unit restored & never disabled on rollback."""
        root, data_dir = _setup_station_root(tmp_path)
        _create_station_sqlite_db(data_dir / "database" / "silvasonic.db", schema_version=1)
        sys_dir = root / "etc" / "systemd" / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        foreign_text = "[Unit]\nDescription=Network helper installed by prototype playbook\n"
        helper_unit = sys_dir / "silvasonic-network-helper.service"
        helper_unit.write_text(foreign_text, encoding="utf-8")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb1, _ = _build_stage2_tarball(tmp_path, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb1)])[0] == 0

        # Default Stage 2 tarball ships stage2/systemd/silvasonic-network-helper.service.
        tb2, _ = _build_stage2_tarball(
            tmp_path, version="0.14.0", commit="2" * 40, stage=2, min_schema_version=None
        )
        code2, out2 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--containers-stopped", str(tb2)],
        )
        assert code2 == 0, out2

        log_file.write_text("", encoding="utf-8")
        code_rb, out_rb = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert code_rb == 0, out_rb

        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["disable", "silvasonic-network-helper.service"] not in calls, calls
        assert helper_unit.is_file(), "foreign network helper unit was deleted on Stage 1 rollback"
        assert helper_unit.read_text(encoding="utf-8") == foreign_text

    def test_h1_foreign_network_helper_survives_upgrade_and_uninstall_when_shipped(
        self, tmp_path: Path
    ) -> None:
        """H1/B7: pre-existing network-helper unit restored across Stage 2 upgrade + uninstall."""
        root, _ = _setup_station_root(tmp_path)
        sys_dir = root / "etc" / "systemd" / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        foreign_text = "[Unit]\nDescription=Externally installed network helper\n"
        helper_unit = sys_dir / "silvasonic-network-helper.service"
        helper_unit.write_text(foreign_text, encoding="utf-8")

        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # Install Stage 2 v1 then upgrade to Stage 2 v2 (both shipping the helper unit).
        tb1, _ = _build_stage2_tarball(tmp_path, version="0.13.0", commit="1" * 40, stage=2)
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb1)])[0]
            == 0
        )
        tb2, _ = _build_stage2_tarball(tmp_path, version="0.14.0", commit="2" * 40, stage=2)
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb2)])[0]
            == 0
        )

        log_file.write_text("", encoding="utf-8")
        code_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code_un == 0, out_un
        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["disable", "silvasonic-network-helper.service"] not in calls, calls
        assert helper_unit.is_file(), "foreign network helper unit was deleted on uninstall"
        assert helper_unit.read_text(encoding="utf-8") == foreign_text

    def test_l1_package_caddyfile_restored_and_caddy_handled_on_uninstall_and_stage1_rollback(
        self, tmp_path: Path
    ) -> None:
        """L1: Debian caddy package Caddyfile is restored on uninstall and Stage 1 rollback."""
        pkg_caddy = ":80 {\n\troot * /usr/share/caddy\n\tfile_server\n}\n"

        # Case 1: uninstall restores pre-existing Caddyfile and reloads active caddy.service.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        caddyfile1 = root1 / "etc" / "caddy" / "Caddyfile"
        caddyfile1.parent.mkdir(parents=True)
        caddyfile1.write_text(pkg_caddy, encoding="utf-8")
        bin_dir1, log1, _ = _install_fake_tools(c1, root=root1)
        _init_station_env(bin_dir1, root1)
        tb_s2, _ = _build_stage2_tarball(c1, stage=2)
        assert (
            _run_installer(
                bin_dir1, ["--root", str(root1), "install", "--skip-models", str(tb_s2)]
            )[0]
            == 0
        )
        log1.write_text("", encoding="utf-8")
        code_un, out_un = _run_installer(bin_dir1, ["--root", str(root1), "uninstall"])
        assert code_un == 0, out_un
        assert caddyfile1.is_file(), "package /etc/caddy/Caddyfile was deleted on uninstall"
        assert caddyfile1.read_text(encoding="utf-8") == pkg_caddy
        calls1 = [c["args"] for c in _read_calls(log1) if c["tool"] == "systemctl"]
        assert ["reload-or-restart", "caddy.service"] in calls1, calls1

        # Case 2: Stage 1 rollback restores pre-existing Caddyfile and reloads active caddy.service.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        caddyfile2 = root2 / "etc" / "caddy" / "Caddyfile"
        caddyfile2.parent.mkdir(parents=True)
        caddyfile2.write_text(pkg_caddy, encoding="utf-8")
        bin_dir2, log2, _ = _install_fake_tools(c2, root=root2)
        _init_station_env(bin_dir2, root2)
        tb_s1, _ = _build_stage2_tarball(c2, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir2, ["--root", str(root2), "install", str(tb_s1)])[0] == 0
        tb_s2_b, _ = _build_stage2_tarball(c2, version="0.14.0", commit="2" * 40, stage=2)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_s2_b),
                ],
            )[0]
            == 0
        )
        log2.write_text("", encoding="utf-8")
        code_rb, out_rb = _run_installer(bin_dir2, ["--root", str(root2), "rollback"])
        assert code_rb == 0, out_rb
        assert caddyfile2.is_file(), "package /etc/caddy/Caddyfile was deleted on Stage 1 rollback"
        assert caddyfile2.read_text(encoding="utf-8") == pkg_caddy
        calls2 = [c["args"] for c in _read_calls(log2) if c["tool"] == "systemctl"]
        assert ["reload-or-restart", "caddy.service"] in calls2, calls2

        # Case 3: when no Caddyfile existed before Stage 2, uninstall stops active caddy.service.
        c3 = tmp_path / "case3"
        c3.mkdir()
        root3, _ = _setup_station_root(c3)
        bin_dir3, log3, _ = _install_fake_tools(c3, root=root3)
        _init_station_env(bin_dir3, root3)
        tb_s2_c, _ = _build_stage2_tarball(c3, stage=2)
        assert (
            _run_installer(
                bin_dir3, ["--root", str(root3), "install", "--skip-models", str(tb_s2_c)]
            )[0]
            == 0
        )
        log3.write_text("", encoding="utf-8")
        assert _run_installer(bin_dir3, ["--root", str(root3), "uninstall"])[0] == 0
        assert not (root3 / "etc" / "caddy" / "Caddyfile").exists()
        calls3 = [c["args"] for c in _read_calls(log3) if c["tool"] == "systemctl"]
        assert ["stop", "caddy.service"] in calls3, calls3

    def test_m2_stage1_to_stage1_rollback_ignores_symlinked_db_and_restarts_recorder(
        self, tmp_path: Path
    ) -> None:
        """M2/F2: Stage 1->Stage 1 rollback never opens SQLite DB and keeps base unit behaviour."""
        root, data_dir = _setup_station_root(tmp_path)
        other_disk = tmp_path / "other-disk"
        _create_station_sqlite_db(other_disk / "silvasonic.db", schema_version=1)
        (data_dir / "database").mkdir(parents=True, exist_ok=True)
        (data_dir / "database" / "silvasonic.db").symlink_to(other_disk / "silvasonic.db")

        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb1, rel1 = _build_stage2_tarball(tmp_path, version="0.12.0", commit="1" * 40, stage=1)
        tb2, _ = _build_stage2_tarball(
            tmp_path,
            version="0.12.1",
            commit="2" * 40,
            stage=1,
            extra_files={
                "deploy/native/systemd/silvasonic-v2-only.service": (
                    b"[Unit]\nDescription=v2 only\n",
                    False,
                )
            },
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb1)]
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb2)]
            )[0]
            == 0
        )

        log_file.write_text("", encoding="utf-8")
        rb_code, rb_out = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--check-timeout", "3"]
        )
        assert rb_code == 0, rb_out
        assert rb_out["ok"] is True
        assert rb_out["current"] == rel1
        assert "database_rollback" not in rb_out
        assert rb_out["restarted_units"] == [rec1]

        calls = _read_calls(log_file)
        # Zero runuser SQLite reads and zero unexpected systemctl disable calls on Stage 1->1.
        ru_calls = [c["args"] for c in calls if c["tool"] == "runuser"]
        assert ru_calls == [], ru_calls
        sys_calls = [c["args"] for c in calls if c["tool"] == "systemctl"]
        assert not any(a and a[0] == "disable" for a in sys_calls), sys_calls
        assert ["restart", rec1] in sys_calls

    def test_r2_f3_byte_identical_foreign_unit_preserved_on_uninstall_and_stage1_rollback(
        self, tmp_path: Path
    ) -> None:
        """R2 F3/B7: byte-identical pre-existing foreign unit is preserved, never deleted."""
        shipped = (
            _NATIVE_DIR / "stage2" / "systemd" / "silvasonic-network-helper.service"
        ).read_bytes()

        # Case 1: uninstall after fresh Stage 2 install.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        sys_dir1 = root1 / "etc" / "systemd" / "system"
        sys_dir1.mkdir(parents=True, exist_ok=True)
        foreign1 = sys_dir1 / "silvasonic-network-helper.service"
        foreign1.write_bytes(shipped)
        foreign1.chmod(0o644)
        bin_dir1, log1, _ = _install_fake_tools(c1, root=root1)
        _init_station_env(bin_dir1, root1)
        tb_s2, _ = _build_stage2_tarball(c1, stage=2)
        assert (
            _run_installer(
                bin_dir1, ["--root", str(root1), "install", "--skip-models", str(tb_s2)]
            )[0]
            == 0
        )
        log1.write_text("", encoding="utf-8")
        code1, out1 = _run_installer(bin_dir1, ["--root", str(root1), "uninstall"])
        assert code1 == 0, out1
        assert foreign1.is_file(), f"identical foreign unit deleted: {out1['removed_host_files']}"
        assert foreign1.read_bytes() == shipped
        assert (
            "etc/systemd/system/silvasonic-network-helper.service" not in out1["removed_host_files"]
        )
        calls1 = [c["args"] for c in _read_calls(log1) if c["tool"] == "systemctl"]
        assert ["disable", "silvasonic-network-helper.service"] not in calls1

        # Case 2: Stage 1 rollback after Stage 1 -> Stage 2 upgrade.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        sys_dir2 = root2 / "etc" / "systemd" / "system"
        sys_dir2.mkdir(parents=True, exist_ok=True)
        foreign2 = sys_dir2 / "silvasonic-network-helper.service"
        foreign2.write_bytes(shipped)
        foreign2.chmod(0o644)
        bin_dir2, log2, _ = _install_fake_tools(c2, root=root2)
        _init_station_env(bin_dir2, root2)
        tb_s1, _ = _build_stage2_tarball(c2, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir2, ["--root", str(root2), "install", str(tb_s1)])[0] == 0
        tb_s2_b, _ = _build_stage2_tarball(c2, version="0.14.0", commit="2" * 40, stage=2)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_s2_b),
                ],
            )[0]
            == 0
        )
        log2.write_text("", encoding="utf-8")
        code2, out2 = _run_installer(bin_dir2, ["--root", str(root2), "rollback"])
        assert code2 == 0, out2
        assert foreign2.is_file(), "identical foreign unit deleted on Stage 1 rollback"
        assert foreign2.read_bytes() == shipped
        calls2 = [c["args"] for c in _read_calls(log2) if c["tool"] == "systemctl"]
        assert ["disable", "silvasonic-network-helper.service"] not in calls2

    def test_r2_f7_active_preserved_network_helper_restarted_on_stage1_rollback_and_uninstall(
        self, tmp_path: Path
    ) -> None:
        """R2 F7: active preserved foreign helper stopped via PartOf= is restarted after restore."""
        proto_unit = (
            "[Unit]\nDescription=Prototype Network Helper\n[Service]\nExecStart=/usr/bin/true\n"
        )
        helper = "silvasonic-network-helper.service"

        # Case 1: Stage 1 -> Stage 2 -> rollback to Stage 1.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        unit1 = root1 / "etc" / "systemd" / "system" / helper
        unit1.parent.mkdir(parents=True, exist_ok=True)
        unit1.write_text(proto_unit, encoding="utf-8")
        bin_dir1, log1, _ = _install_fake_tools(c1, root=root1, active_units=[helper])
        _init_station_env(bin_dir1, root1)
        tb_s1, _ = _build_stage2_tarball(c1, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir1, ["--root", str(root1), "install", str(tb_s1)])[0] == 0
        tb_s2, _ = _build_stage2_tarball(c1, version="0.14.0", commit="2" * 40, stage=2)
        assert (
            _run_installer(
                bin_dir1,
                [
                    "--root",
                    str(root1),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_s2),
                ],
            )[0]
            == 0
        )
        log1.write_text("", encoding="utf-8")
        code1, out1 = _run_installer(bin_dir1, ["--root", str(root1), "rollback"])
        assert code1 == 0, out1
        assert unit1.read_text(encoding="utf-8") == proto_unit
        calls1 = [c["args"] for c in _read_calls(log1) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in calls1, calls1
        reload_idx1 = calls1.index(["daemon-reload"])
        assert ["restart", helper] in calls1[reload_idx1 + 1 :], calls1

        # Case 2: Stage 2 -> uninstall.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        unit2 = root2 / "etc" / "systemd" / "system" / helper
        unit2.parent.mkdir(parents=True, exist_ok=True)
        unit2.write_text(proto_unit, encoding="utf-8")
        bin_dir2, log2, _ = _install_fake_tools(c2, root=root2, active_units=[helper])
        _init_station_env(bin_dir2, root2)
        tb_s2_b, _ = _build_stage2_tarball(c2, stage=2)
        assert (
            _run_installer(
                bin_dir2, ["--root", str(root2), "install", "--skip-models", str(tb_s2_b)]
            )[0]
            == 0
        )
        log2.write_text("", encoding="utf-8")
        code2, out2 = _run_installer(bin_dir2, ["--root", str(root2), "uninstall"])
        assert code2 == 0, out2
        assert unit2.read_text(encoding="utf-8") == proto_unit
        calls2 = [c["args"] for c in _read_calls(log2) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in calls2, calls2
        reload_idx2 = calls2.index(["daemon-reload"])
        assert ["restart", helper] in calls2[reload_idx2 + 1 :], calls2

    def test_c3_f8_stale_stage1_dropins_preserved_and_restored_on_stage1_rollback_and_uninstall(
        self, tmp_path: Path
    ) -> None:
        """C3 F8: stale Stage 1 Recorder drop-ins are preserved before removal and restored."""
        stale_rel = "etc/systemd/system/silvasonic-recorder@.service.d/20-legacy-home.conf"
        stale_body = "[Service]\nReadWritePaths=/home/silvasonic/recordings\n"

        # Case 1: Stage 1 -> Stage 2 v1 -> Stage 2 v2 -> rollback Stage 2 v1 -> rollback Stage 1.
        c1 = tmp_path / "case1"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin_dir1, _, _ = _install_fake_tools(c1, root=root1)
        _init_station_env(bin_dir1, root1)
        tb_s1, _ = _build_stage2_tarball(c1, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir1, ["--root", str(root1), "install", str(tb_s1)])[0] == 0

        stale1 = root1 / stale_rel
        stale1.parent.mkdir(parents=True, exist_ok=True)
        stale1.write_text(stale_body, encoding="utf-8")
        os.chmod(stale1, 0o640)

        tb_s2_v1, _ = _build_stage2_tarball(c1, version="0.14.0", commit="2" * 40, stage=2)
        code, out = _run_installer(
            bin_dir1,
            [
                "--root",
                str(root1),
                "install",
                "--skip-models",
                "--containers-stopped",
                str(tb_s2_v1),
            ],
        )
        assert code == 0, out
        assert not stale1.exists(), "Stage 2 must remove stale Stage 1 drop-in"
        state1 = json.loads(
            (root1 / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert stale_rel in state1.get("preserved", {}), state1
        backup1 = root1 / state1["preserved"][stale_rel]["backup"]
        assert backup1.is_file()
        assert backup1.read_text(encoding="utf-8") == stale_body
        assert (backup1.stat().st_mode & 0o777) == 0o640

        # Upgrading Stage 2 v1 -> Stage 2 v2 keeps the stale drop-in absent and preserved.
        tb_s2_v2, _ = _build_stage2_tarball(c1, version="0.15.0", commit="3" * 40, stage=2)
        code, out = _run_installer(
            bin_dir1,
            ["--root", str(root1), "install", "--skip-models", str(tb_s2_v2)],
        )
        assert code == 0, out
        assert not stale1.exists()
        state2 = json.loads(
            (root1 / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert stale_rel in state2.get("preserved", {}), state2
        assert backup1.is_file()

        # Rolling back Stage 2 v2 -> Stage 2 v1 keeps it absent and preserved.
        code, out = _run_installer(bin_dir1, ["--root", str(root1), "rollback"])
        assert code == 0, out
        assert not stale1.exists()
        state_rb_s2 = json.loads(
            (root1 / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert stale_rel in state_rb_s2.get("preserved", {}), state_rb_s2

        # Case 1b: Stage 1 -> Stage 2 -> rollback to Stage 1 keeps a stale drop-in preserved
        # (with warning) while station.env differs, and restores it if station.env matches.
        c1b = tmp_path / "case1b"
        c1b.mkdir()
        root1b, _ = _setup_station_root(c1b)
        bin_dir1b, _, _ = _install_fake_tools(c1b, root=root1b)
        _init_station_env(bin_dir1b, root1b)
        tb1b_s1, _ = _build_stage2_tarball(c1b, version="0.12.0", commit="7" * 40, stage=1)
        assert _run_installer(bin_dir1b, ["--root", str(root1b), "install", str(tb1b_s1)])[0] == 0
        stale1b = root1b / stale_rel
        stale1b.parent.mkdir(parents=True, exist_ok=True)
        stale1b.write_text(stale_body, encoding="utf-8")
        os.chmod(stale1b, 0o640)
        tb1b_s2, _ = _build_stage2_tarball(c1b, version="0.14.0", commit="8" * 40, stage=2)
        assert (
            _run_installer(
                bin_dir1b,
                [
                    "--root",
                    str(root1b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb1b_s2),
                ],
            )[0]
            == 0
        )
        assert not stale1b.exists()

        code, out = _run_installer(bin_dir1b, ["--root", str(root1b), "rollback"])
        assert code == 0, out
        assert not stale1b.exists(), "stale drop-in must stay preserved when station.env differs"
        assert any(stale_rel in w for w in out.get("warnings", [])), out
        state_s1 = json.loads(
            (root1b / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert stale_rel in state_s1.get("preserved", {}), state_s1
        assert (root1b / state_s1["preserved"][stale_rel]["backup"]).read_text(
            encoding="utf-8"
        ) == stale_body

        # Case 2: Stage 1 -> Stage 2 -> uninstall (dry-run + real) restores the stale drop-in.
        c2 = tmp_path / "case2"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        bin_dir2, _, _ = _install_fake_tools(c2, root=root2)
        _init_station_env(bin_dir2, root2)
        tb2_s1, _ = _build_stage2_tarball(c2, version="0.12.0", commit="4" * 40, stage=1)
        assert _run_installer(bin_dir2, ["--root", str(root2), "install", str(tb2_s1)])[0] == 0
        stale2 = root2 / stale_rel
        stale2.parent.mkdir(parents=True, exist_ok=True)
        stale2.write_text(stale_body, encoding="utf-8")
        os.chmod(stale2, 0o640)
        tb2_s2, _ = _build_stage2_tarball(c2, version="0.14.0", commit="5" * 40, stage=2)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb2_s2),
                ],
            )[0]
            == 0
        )
        assert not stale2.exists()

        code_dr, out_dr = _run_installer(bin_dir2, ["--root", str(root2), "--dry-run", "uninstall"])
        assert code_dr == 0, out_dr
        assert stale_rel in out_dr.get("restored_host_files", []), out_dr
        assert not any(a == f"rmdir {stale2.parent}" for a in out_dr.get("actions", [])), out_dr
        assert not stale2.exists()

        code_un, out_un = _run_installer(bin_dir2, ["--root", str(root2), "uninstall"])
        assert code_un == 0, out_un
        assert stale_rel in out_un.get("restored_host_files", []), out_un
        assert stale2.is_file()
        assert stale2.read_text(encoding="utf-8") == stale_body
        assert (stale2.stat().st_mode & 0o777) == 0o640
        assert not (root2 / "var" / "lib" / "silvasonic-install" / "preserved-host-files").exists()

        # Case 3: Fresh Stage 2 install failing after host files restores the stale drop-in.
        c3 = tmp_path / "case3"
        c3.mkdir()
        root3, _ = _setup_station_root(c3)
        stale3 = root3 / stale_rel
        stale3.parent.mkdir(parents=True, exist_ok=True)
        stale3.write_text(stale_body, encoding="utf-8")
        os.chmod(stale3, 0o640)
        bin_dir3, _, _ = _install_fake_tools(
            c3,
            root=root3,
            fail_systemctl_cmd={
                "restart silvasonic-database-migrate.service": (1, "migrate failed")
            },
        )
        _init_station_env(bin_dir3, root3)
        tb3_s2, _ = _build_stage2_tarball(c3, version="0.14.0", commit="6" * 40, stage=2)
        code_f, out_f = _run_installer(
            bin_dir3, ["--root", str(root3), "install", "--skip-models", str(tb3_s2)]
        )
        assert code_f != 0, out_f
        assert stale3.is_file(), "failed fresh Stage 2 cleanup must restore stale drop-in"
        assert stale3.read_text(encoding="utf-8") == stale_body
        assert (stale3.stat().st_mode & 0o777) == 0o640

    def test_c4_f3_l1_stale_preserved_stage1_dropin_stays_preserved_with_warning_on_rollback(
        self, tmp_path: Path
    ) -> None:
        """C4 F3 / L1: stale preserved Stage 1 drop-in is not restored live on Stage 1 rollback."""
        stale_rel = "etc/systemd/system/silvasonic-recorder@.service.d/20-legacy-home.conf"
        stale_body = "[Service]\nReadWritePaths=/home/silvasonic/recordings\n"

        root, _ = _setup_station_root(tmp_path, data_root="/var/lib/custom-station")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root, data_root="/var/lib/custom-station")

        tb_s1, rel_s1 = _build_stage2_tarball(tmp_path, version="0.12.0", commit="1" * 40, stage=1)
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb_s1)])[0] == 0

        stale_path = root / stale_rel
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_text(stale_body, encoding="utf-8")
        os.chmod(stale_path, 0o640)

        tb_s2, _ = _build_stage2_tarball(tmp_path, version="0.14.0", commit="2" * 40, stage=2)
        code_up, out_up = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--containers-stopped", str(tb_s2)],
        )
        assert code_up == 0, out_up
        assert not stale_path.exists()

        # Roll back to Stage 1 while station.env still has /var/lib/custom-station (differs from
        # /home/silvasonic/recordings): stale drop-in must NOT be restored live, must stay in
        # preserved files, and must be named in warnings.
        code_rb, out_rb = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert code_rb == 0, out_rb
        assert out_rb["ok"] is True
        assert out_rb["current"] == rel_s1
        assert not stale_path.exists(), (
            "stale Stage 1 drop-in must not be restored live when it disagrees with station.env"
        )
        warnings = out_rb.get("warnings", [])
        assert warnings and any(stale_rel in w for w in warnings), out_rb
        state_after = json.loads(
            (root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert stale_rel in state_after.get("preserved", {}), state_after
        backup_path = root / state_after["preserved"][stale_rel]["backup"]
        assert backup_path.is_file()
        assert backup_path.read_text(encoding="utf-8") == stale_body
        assert (backup_path.stat().st_mode & 0o777) == 0o640

        # Uninstall still restores the preserved drop-in so nothing is ever lost.
        code_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code_un == 0, out_un
        assert stale_rel in out_un.get("restored_host_files", []), out_un
        assert stale_path.is_file()
        assert stale_path.read_text(encoding="utf-8") == stale_body
        assert (stale_path.stat().st_mode & 0o777) == 0o640

    def test_c3_f9_preserved_dir_is_0700_and_copies_keep_original_mode_and_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C3 F9: preserved dir is 0700 root and copies/restores keep original mode & owner."""
        # Part A: End-to-end non-root mode preservation + tightening of pre-existing wider dir.
        e2e = tmp_path / "e2e"
        e2e.mkdir()
        root, _ = _setup_station_root(e2e)
        preserved_dir = root / "var" / "lib" / "silvasonic-install" / "preserved-host-files"
        preserved_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(preserved_dir, 0o755)  # Pre-existing wider mode must be tightened to 0700.

        caddyfile = root / "etc" / "caddy" / "Caddyfile"
        caddyfile.parent.mkdir(parents=True, exist_ok=True)
        secret_caddy = ":443 {\n    basicauth * {\n        admin $2a$14$secret\n    }\n}\n"
        caddyfile.write_text(secret_caddy, encoding="utf-8")
        os.chmod(caddyfile, 0o600)

        helper = root / "etc" / "systemd" / "system" / "silvasonic-network-helper.service"
        helper.parent.mkdir(parents=True, exist_ok=True)
        proto_helper = "[Unit]\nDescription=Prototype\n[Service]\nExecStart=/usr/bin/true\n"
        helper.write_text(proto_helper, encoding="utf-8")
        os.chmod(helper, 0o640)

        bin_dir, _, _ = _install_fake_tools(e2e, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(e2e, stage=2)
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out

        assert (preserved_dir.stat().st_mode & 0o777) == 0o700, (
            f"preserved dir must be 0700, got {oct(preserved_dir.stat().st_mode & 0o777)}"
        )
        state = json.loads(
            (root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        c_entry = state["preserved"]["etc/caddy/Caddyfile"]
        h_entry = state["preserved"]["etc/systemd/system/silvasonic-network-helper.service"]
        assert c_entry["mode"] == 0o600
        assert c_entry["uid"] == os.getuid()
        assert c_entry["gid"] == os.getgid()
        assert h_entry["mode"] == 0o640
        assert (root / c_entry["backup"]).stat().st_mode & 0o777 == 0o600
        assert (root / h_entry["backup"]).stat().st_mode & 0o777 == 0o640

        code_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code_un == 0, out_un
        assert caddyfile.read_text(encoding="utf-8") == secret_caddy
        assert (caddyfile.stat().st_mode & 0o777) == 0o600
        assert helper.read_text(encoding="utf-8") == proto_helper
        assert (helper.stat().st_mode & 0o777) == 0o640

        # Part B: Simulated root (geteuid() == 0) verifies dir chown(0, 0), never-wider open
        # modes, and fchown(orig_uid, orig_gid) before fchmod(orig_mode) on preserve & restore.
        inst = _load_module("silvasonic_install_f9", _INSTALL_SCRIPT)
        unit_root = tmp_path / "root_sim"
        unit_root.mkdir()
        orig_path = unit_root / "etc" / "caddy" / "Caddyfile"
        orig_path.parent.mkdir(parents=True, exist_ok=True)
        orig_path.write_bytes(b"secret-caddy-content\n")
        os.chmod(orig_path, 0o640)

        orig_fstat = os.fstat
        orig_open = os.open
        orig_fchmod = os.fchmod
        events: list[tuple[str, Any]] = []

        def _fake_fstat(fd: int) -> os.stat_result:
            st = orig_fstat(fd)
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    112,
                    119,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )

        def _spy_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
            if flags & os.O_CREAT:
                events.append(("open_create", (str(path), mode)))
            return orig_open(path, flags, mode, **kwargs)

        def _spy_chown(path: Any, uid: int, gid: int) -> None:
            events.append(("chown", (str(path), uid, gid)))

        def _spy_fchown(fd: int, uid: int, gid: int) -> None:
            events.append(("fchown", (uid, gid)))

        def _spy_fchmod(fd: int, mode: int) -> None:
            events.append(("fchmod", mode))
            orig_fchmod(fd, mode)

        monkeypatch.setattr(inst.os, "geteuid", lambda: 0)
        monkeypatch.setattr(inst.os, "fstat", _fake_fstat)
        monkeypatch.setattr(inst.os, "open", _spy_open)
        monkeypatch.setattr(inst.os, "chown", _spy_chown)
        monkeypatch.setattr(inst.os, "fchown", _spy_fchown)
        monkeypatch.setattr(inst.os, "fchmod", _spy_fchmod)

        snap = inst._preserve_pre_existing_host_file(
            unit_root, "etc/caddy/Caddyfile", dry_run=False, actions=[]
        )
        assert snap is not None
        assert snap["mode"] == 0o640
        assert snap["uid"] == 112
        assert snap["gid"] == 119
        pdir = unit_root / "var" / "lib" / "silvasonic-install" / "preserved-host-files"
        assert (pdir.stat().st_mode & 0o777) == 0o700
        assert ("chown", (str(pdir), 0, 0)) in events, events
        open_creates = [val[1] for k, val in events if k == "open_create"]
        assert open_creates, f"preserve must use os.open(O_CREAT) with bounded mode, got {events}"
        assert all((m & ~0o640) == 0 and (m & 0o077) == 0 for m in open_creates), open_creates
        assert ("fchown", (112, 119)) in events, events
        assert ("fchmod", 0o640) in events, events
        assert events.index(("fchown", (112, 119))) < events.index(("fchmod", 0o640)), events

        # Replace destination with a world-readable Stage 2 file, then restore.
        orig_path.write_bytes(b"stage2-caddy\n")
        os.chmod(orig_path, 0o644)
        events.clear()
        ok_restored = inst._restore_preserved_host_file(
            unit_root, "etc/caddy/Caddyfile", snap, dry_run=False, actions=[]
        )
        assert ok_restored is True
        assert orig_path.read_bytes() == b"secret-caddy-content\n"
        assert (orig_path.stat().st_mode & 0o777) == 0o640
        restore_opens = [val[1] for k, val in events if k == "open_create"]
        assert restore_opens, f"restore must use os.open(O_CREAT) with bounded mode, got {events}"
        assert all((m & ~0o640) == 0 and (m & 0o077) == 0 for m in restore_opens), restore_opens
        assert ("fchown", (112, 119)) in events, events
        assert ("fchmod", 0o640) in events, events
        assert events.index(("fchown", (112, 119))) < events.index(("fchmod", 0o640)), events


@pytest.mark.unit
class TestStage2IsolationZstdAndDocstring:
    """Chief findings 10-12: station-user isolation, zstd -dc fallback, docstring exit codes."""

    def test_c3_f10_station_user_tools_run_isolated_minimal_env_and_kill_pgrp_on_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C3 F10: venv Python uses -I, runuser gets minimal env, timeout kills process group."""
        # Part A & B: End-to-end Stage 2 install with DB migration under polluted root env
        # (PYTHONPATH decoy + cwd decoy + leaked secret env var).
        e2e = tmp_path / "e2e"
        e2e.mkdir()
        root, data_dir = _setup_station_root(e2e)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1)

        bin_dir, log_file, _ = _install_fake_tools(e2e, root=root)
        env_log = e2e / "runuser-envs.jsonl"
        # Replace fake runuser with one that also records the exact environment it inherited.
        runuser_path = bin_dir / "runuser"
        runuser_path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"log_file = Path({str(log_file)!r})\n"
            f"env_log = Path({str(env_log)!r})\n"
            "args = sys.argv[1:]\n"
            "with log_file.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'runuser', 'args': args}) + '\\n')\n"
            "with env_log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'args': args, 'env': dict(os.environ)}) + '\\n')\n"
            "if '--' not in args:\n"
            "    sys.exit(2)\n"
            "cmd = args[args.index('--') + 1 :]\n"
            "proc = subprocess.run(cmd, check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        runuser_path.chmod(0o755)
        # Also wrap fake systemd-run so its inherited env is logged in env_log too (ADR-0056 P2 R1).
        sr_real = bin_dir / "systemd-run.real"
        (bin_dir / "systemd-run").rename(sr_real)
        sr_path = bin_dir / "systemd-run"
        sr_path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"env_log = Path({str(env_log)!r})\n"
            "args = sys.argv[1:]\n"
            "with env_log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'systemd-run', 'args': args, "
            "'env': dict(os.environ)}) + '\\n')\n"
            f"os.execv({str(sr_real)!r}, [{str(sr_real)!r}, *args])\n",
            encoding="utf-8",
        )
        sr_path.chmod(0o755)
        _init_station_env(bin_dir, root)

        # Plant decoy silvasonic package in BOTH a PYTHONPATH dir and a working dir.
        decoy_pp = e2e / "decoy_pp"
        (decoy_pp / "silvasonic").mkdir(parents=True)
        (decoy_pp / "silvasonic" / "__init__.py").write_text(
            "raise RuntimeError('POISONED BY PYTHONPATH')\n", encoding="utf-8"
        )
        decoy_cwd = e2e / "decoy_cwd"
        (decoy_cwd / "silvasonic").mkdir(parents=True)
        (decoy_cwd / "silvasonic" / "__init__.py").write_text(
            "raise RuntimeError('POISONED BY CWD')\n", encoding="utf-8"
        )

        tb, _ = _build_stage2_tarball(
            e2e,
            version="0.14.0",
            commit="a" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        polluted_env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(decoy_pp),
            "ROOT_LEAK_SECRET_TEST": "super-secret-root-value",
            "SUDO_USER": "root-operator",
        }
        proc = subprocess.run(
            [
                sys.executable,
                str(_INSTALL_SCRIPT),
                "--root",
                str(root),
                "install",
                "--skip-models",
                "--containers-stopped",
                str(tb),
            ],
            cwd=str(decoy_cwd),
            capture_output=True,
            text=True,
            env=polluted_env,
            check=False,
        )
        out = json.loads(proc.stdout.strip())
        assert proc.returncode == 0, out
        assert out["ok"] is True, out

        # Verify -I and -B were passed to BOTH venv import check and venv DB migration.
        env_records = [
            json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines() if line
        ]
        assert env_records, "expected runuser invocations"
        venv_import_recs = [
            r
            for r in env_records
            if any("venv/bin/python" in a for a in r["args"]) and "-c" in r["args"]
        ]
        venv_migrate_recs = [
            r
            for r in env_records
            if any("venv/bin/python" in a for a in r["args"])
            and "silvasonic.core.database.migrate" in r["args"]
        ]
        assert venv_import_recs, env_records
        assert venv_migrate_recs, env_records
        for rec in venv_import_recs + venv_migrate_recs:
            assert "-I" in rec["args"], f"venv python must run with -I: {rec['args']}"
            assert "-B" in rec["args"], f"venv python must run with -B: {rec['args']}"

        # Verify EVERY runuser invocation received an explicit minimal env (nothing from root).
        allowed_keys = {
            "PATH",
            "LANG",
            "LC_ALL",
            "PYTHONDONTWRITEBYTECODE",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
        }
        for rec in env_records:
            seen_env = rec["env"]
            assert "ROOT_LEAK_SECRET_TEST" not in seen_env, (
                f"root secret env leaked to runuser {rec['args']}"
            )
            assert "SUDO_USER" not in seen_env, f"SUDO_USER leaked to runuser {rec['args']}"
            assert "PYTHONPATH" not in seen_env, f"PYTHONPATH leaked to runuser {rec['args']}"
            assert set(seen_env.keys()) <= allowed_keys, (
                f"unexpected env keys inherited by runuser: {set(seen_env.keys()) - allowed_keys}"
            )
            assert seen_env.get("PYTHONDONTWRITEBYTECODE") == "1"

        # Part C: Timeout kills the ENTIRE process group (including a SIGTERM-ignoring grandchild)
        # BEFORE _run_tool reports InstallerError(EXIT_ERROR).
        inst = _load_module("silvasonic_install_f10", _INSTALL_SCRIPT)
        slow_bin = tmp_path / "slow-bin"
        slow_bin.mkdir()
        gc_pid_file = tmp_path / "grandchild.pid"
        gc_lock_file = tmp_path / "grandchild.lock"
        slow_tool = slow_bin / "slowtool"
        gc_script = (
            "import fcntl, os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"lock_fh = open({str(gc_lock_file)!r}, 'w', encoding='utf-8')\n"
            "fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)\n"
            f"open({str(gc_pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
            "time.sleep(60)\n"
        )
        slow_tool.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {gc_script!r}])\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        slow_tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{slow_bin}{os.pathsep}{os.environ.get('PATH', '')}")

        gc_pid: int | None = None
        try:
            with pytest.raises(inst.InstallerError) as exc_info:
                inst._run_tool(["slowtool"], timeout=0.6)
            assert exc_info.value.code == inst.EXIT_ERROR
            assert "timed out" in str(exc_info.value).lower()
            assert gc_pid_file.is_file(), "grandchild did not start before timeout"
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            # Grandchild must ALREADY be terminated (its exclusive flock released by the kernel)
            # before _run_tool reports the timeout error.
            with gc_lock_file.open("r+", encoding="utf-8") as check_fh:
                fcntl.flock(check_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(check_fh.fileno(), fcntl.LOCK_UN)
        finally:
            if gc_pid is None and gc_pid_file.is_file():
                raw_pid = gc_pid_file.read_text(encoding="utf-8").strip()
                if raw_pid.isdigit():
                    gc_pid = int(raw_pid)
            if gc_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(gc_pid, 9)

    def test_c3_f11_real_install_via_zstd_cli_fallback_and_truncated_tarball_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """C3 F11: real install uses zstd -dc when compression.zstd is absent + truncated."""
        real_zstd = shutil.which("zstd")
        assert real_zstd is not None, "zstd binary required to test Python 3.13 fallback path"

        inst = _load_module("silvasonic_install_f11", _INSTALL_SCRIPT)
        orig_import_module = inst.importlib.import_module

        def _block_stdlib_zstd(name: str, package: str | None = None) -> Any:
            if name == "compression.zstd":
                raise ModuleNotFoundError("No module named 'compression.zstd'")
            return orig_import_module(name, package)

        monkeypatch.setattr(inst.importlib, "import_module", _block_stdlib_zstd)

        # Case 1: Real Stage 2 install succeeds through the zstd -dc CLI pipeline.
        c1 = tmp_path / "ok_case"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin_dir1, log1, _ = _install_fake_tools(c1, root=root1)
        zstd_wrap = bin_dir1 / "zstd"
        zstd_wrap.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"with Path({str(log1)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'zstd', 'args': sys.argv[1:]}) + '\\n')\n"
            f"os.execv({real_zstd!r}, [{real_zstd!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        zstd_wrap.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir1}{os.pathsep}{os.environ.get('PATH', '')}")

        _init_station_env(bin_dir1, root1)
        tb, rel_id = _build_stage2_tarball(c1, version="0.14.0", commit="b" * 40, stage=2)
        log1.write_text("", encoding="utf-8")
        capsys.readouterr()
        rc = inst.main(["--root", str(root1), "install", "--skip-models", str(tb)])
        out = json.loads(capsys.readouterr().out.strip())
        assert rc == 0, out
        assert out["ok"] is True, out
        assert out["release_id"] == rel_id
        assert (root1 / "opt" / "silvasonic" / "current").resolve() == (
            root1 / "opt" / "silvasonic" / "releases" / rel_id
        ).resolve()
        zstd_calls = [c["args"] for c in _read_calls(log1) if c["tool"] == "zstd"]
        assert len(zstd_calls) >= 2, f"expected zstd -dc for verify + unpack, got {zstd_calls}"
        assert all(a == ["-dc", str(tb)] for a in zstd_calls), zstd_calls

        # Case 2: Truncated tarballs (mid-archive AND missing zstd trailer) fail EXIT_VERIFICATION
        # cleanly with zero changes to --root.
        raw_tb = tb.read_bytes()
        for label, cut_bytes in (
            ("mid_archive", raw_tb[: max(16, len(raw_tb) // 2)]),
            ("missing_trailer", raw_tb[:-4]),
        ):
            case_dir = tmp_path / f"trunc_{label}"
            case_dir.mkdir()
            root_t, _ = _setup_station_root(case_dir)
            bin_t, log_t, _ = _install_fake_tools(case_dir, root=root_t)
            zstd_wrap_t = bin_t / "zstd"
            zstd_wrap_t.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                f"with Path({str(log_t)!r}).open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'tool': 'zstd', 'args': sys.argv[1:]}) + '\\n')\n"
                f"os.execv({real_zstd!r}, [{real_zstd!r}, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            zstd_wrap_t.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_t}{os.pathsep}{os.environ.get('PATH', '')}")
            _init_station_env(bin_t, root_t)

            trunc_tb = case_dir / f"truncated-{label}.tar.zst"
            trunc_tb.write_bytes(cut_bytes)
            before_digest = _tree_digest(root_t)
            capsys.readouterr()
            rc_t = inst.main(["--root", str(root_t), "install", "--skip-models", str(trunc_tb)])
            out_t = json.loads(capsys.readouterr().out.strip())
            assert rc_t == inst.EXIT_VERIFICATION, f"{label}: {out_t}"
            assert out_t["ok"] is False
            assert "zstd" in out_t["error"].lower() or "corrupt" in out_t["error"].lower(), out_t
            assert _tree_digest(root_t) == before_digest, f"{label} mutated root!"
            zstd_calls_t = [c["args"] for c in _read_calls(log_t) if c["tool"] == "zstd"]
            assert any(a == ["-dc", str(trunc_tb)] for a in zstd_calls_t), zstd_calls_t

    def test_c3_f12_module_docstring_exit_codes_match_constants_and_help_epilog(self) -> None:
        """C3 F12: module docstring and --help epilog document every EXIT_* code accurately."""
        inst = _load_module("silvasonic_install_f12", _INSTALL_SCRIPT)
        doc = inst.__doc__ or ""
        epilog = inst._HELP_EPILOG
        exit_codes = {
            inst.EXIT_OK,
            inst.EXIT_ERROR,
            inst.EXIT_USAGE,
            inst.EXIT_PRECONDITION,
            inst.EXIT_VERIFICATION,
            inst.EXIT_ROLLBACK,
        }
        for code in sorted(exit_codes):
            assert f"    {code}  " in doc, f"exit code {code} missing from module docstring"
            assert f"  {code}  " in epilog, f"exit code {code} missing from _HELP_EPILOG"

        # Module docstring must cover Stage 2 preconditions, verification, and D1 DB rollback (5).
        doc_lower = doc.lower()
        assert "caddy" in doc_lower, "module docstring missing Stage 2 caddy precondition"
        assert "--containers-stopped" in doc_lower, "module docstring missing --containers-stopped"
        assert "venv" in doc_lower and "model" in doc_lower, (
            "module docstring missing Stage 2 venv/model verification under exit code 4"
        )
        assert "database" in doc_lower and "rollback" in doc_lower, (
            "module docstring missing D1 database rollback outcome under exit code 5"
        )
        epilog_lower = epilog.lower()
        assert "database" in epilog_lower and "stopped" in epilog_lower, (
            "_HELP_EPILOG missing D1 database rollback outcome under exit code 5"
        )

    @pytest.mark.parametrize(
        ("label", "raw_bytes"),
        [
            ("truncated_json", b'{"files": ['),
            ("list_instead_of_object", b'["etc/systemd/system/silvasonic.target"]'),
            ("missing_files_key", b'{"release": "0.13.0+11111111", "stage2_start_pending": false}'),
            ("wrong_type_files", b'{"files": "not-a-list"}'),
            ("wrong_type_pending", b'{"files": [], "stage2_start_pending": "yes"}'),
            ("invalid_utf8", b"\xff\xfe\x00"),
            ("symlink", None),
        ],
    )
    def test_c5_corrupt_managed_host_files_raises_named_error_in_every_reader(
        self, tmp_path: Path, label: str, raw_bytes: bytes | None
    ) -> None:
        """C5 (accept L2): every reader raises ManagedHostStateError with path on corrupt state."""
        inst = _load_module("silvasonic_install_c5", _INSTALL_SCRIPT)
        root = tmp_path / label
        state_path = root / "opt" / "silvasonic" / "managed-host-files.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if raw_bytes is None:
            decoy = tmp_path / f"{label}_decoy.json"
            decoy.write_text('{"files": []}\n', encoding="utf-8")
            state_path.symlink_to(decoy)
        else:
            state_path.write_bytes(raw_bytes)

        for reader in (
            lambda: inst._load_managed_host_state(root),
            lambda: inst._load_managed_host_files(root),
            lambda: inst._load_preserved_host_files(root),
            lambda: inst._is_stage2_start_pending(root),
            lambda: inst._set_stage2_start_pending(root, False),
        ):
            with pytest.raises(inst.ManagedHostStateError) as exc_info:
                reader()
            assert str(state_path) in str(exc_info.value), str(exc_info.value)

    def test_c5_cli_install_reports_named_error_on_corrupt_managed_host_files(
        self, tmp_path: Path
    ) -> None:
        """C5: CLI install surfaces ManagedHostStateError naming the corrupt state file."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)
        state_path = root / "opt" / "silvasonic" / "managed-host-files.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_bytes(b'{"files": [')

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 1, out
        assert out["ok"] is False
        assert str(state_path) in out["error"], out

    def test_m1_corrupt_managed_state_on_upgrade_and_fresh_install_refused_before_any_change(
        self, tmp_path: Path
    ) -> None:
        """Review 1 M1: corrupt managed-host-files.json refuses in preflight with zero mutations."""
        # Case 1: Stage 2 v1->v2 upgrade with truncated managed-host-files.json must NOT migrate
        # the DB, must NOT switch current, and must leave the tree digest and systemctl untouched.
        c_up = tmp_path / "upgrade"
        c_up.mkdir()
        root, data_dir = _setup_station_root(c_up)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="m1-v1")
        bin_dir, log_file, _ = _install_fake_tools(c_up, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            c_up,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        rc1, out1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--containers-stopped", "--skip-models", str(tb_v1)],
        )
        assert rc1 == 0, out1

        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        state_path.write_bytes(b'{"files": [')
        tb_v2, _ = _build_stage2_tarball(
            c_up,
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        log_file.write_text("", encoding="utf-8")
        before_upgrade = _tree_digest(root)

        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc2 == 1, out2
        assert out2["ok"] is False
        assert str(state_path) in out2["error"], out2
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert _tree_digest(root) == before_upgrade
        ver_after, _, _ = _read_db_summary(db_path)
        assert ver_after == 1, f"DB was migrated to schema {ver_after} despite corrupt state file!"
        assert not any(c["tool"] == "systemctl" for c in _read_calls(log_file))

        # Case 2: Fresh install with pre-existing corrupt managed-host-files.json leaves zero
        # mutations under --root (no lock file, no unpacked release, no current symlink).
        c_fresh = tmp_path / "fresh"
        c_fresh.mkdir()
        root_f, _ = _setup_station_root(c_fresh)
        bin_f, log_f, _ = _install_fake_tools(c_fresh, root=root_f)
        _init_station_env(bin_f, root_f)
        tb_f, _ = _build_stage2_tarball(c_fresh, stage=2)
        state_f = root_f / "opt" / "silvasonic" / "managed-host-files.json"
        state_f.parent.mkdir(parents=True, exist_ok=True)
        state_f.write_bytes(b'["not-an-object"]')
        log_f.write_text("", encoding="utf-8")
        before_fresh = _tree_digest(root_f)

        rc_f, out_f = _run_installer(
            bin_f, ["--root", str(root_f), "install", "--skip-models", str(tb_f)]
        )
        assert rc_f == 1, out_f
        assert out_f["ok"] is False
        assert str(state_f) in out_f["error"], out_f
        assert not (root_f / "opt" / "silvasonic" / "current").exists()
        assert _tree_digest(root_f) == before_fresh
        assert not any(c["tool"] == "systemctl" for c in _read_calls(log_f))

    @pytest.mark.parametrize(
        ("label", "payload"),
        [
            ("non_string_release", {"release": 123, "files": []}),
            ("unsafe_file_path", {"files": ["../../etc/passwd"]}),
            (
                "preserved_entry_not_object",
                {"files": [], "preserved": {"etc/caddy/Caddyfile": "x"}},
            ),
            (
                "preserved_backup_not_string",
                {"files": [], "preserved": {"etc/caddy/Caddyfile": {"backup": 42}}},
            ),
            (
                "preserved_backup_missing",
                {"files": [], "preserved": {"etc/caddy/Caddyfile": {"mode": 420}}},
            ),
            (
                "preserved_backup_unsafe",
                {"files": [], "preserved": {"etc/caddy/Caddyfile": {"backup": "../escape"}}},
            ),
            (
                "preserved_key_unsafe",
                {"files": [], "preserved": {"../escape": {"backup": "safe.bak"}}},
            ),
            (
                "preserved_mode_wrong_type",
                {
                    "files": [],
                    "preserved": {"etc/caddy/Caddyfile": {"backup": "safe.bak", "mode": "0644"}},
                },
            ),
            (
                "preserved_uid_negative",
                {
                    "files": [],
                    "preserved": {"etc/caddy/Caddyfile": {"backup": "safe.bak", "uid": -1}},
                },
            ),
        ],
    )
    def test_r2_l2_nested_corrupt_managed_host_files_raises_named_error_in_every_reader(
        self, tmp_path: Path, label: str, payload: dict[str, Any]
    ) -> None:
        """Review 2 L2: wrong-typed or unsafe nested fields raise ManagedHostStateError."""
        inst = _load_module("silvasonic_install_r2_l2", _INSTALL_SCRIPT)
        root = tmp_path / label
        state_path = root / "opt" / "silvasonic" / "managed-host-files.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(payload), encoding="utf-8")

        for reader in (
            lambda: inst._load_managed_host_state(root),
            lambda: inst._load_managed_host_files(root),
            lambda: inst._load_preserved_host_files(root),
            lambda: inst._is_stage2_start_pending(root),
            lambda: inst._set_stage2_start_pending(root, False),
        ):
            with pytest.raises(inst.ManagedHostStateError) as exc_info:
                reader()
            assert str(state_path) in str(exc_info.value), str(exc_info.value)

    def test_r2_l2_rollback_with_corrupt_managed_state_refuses_before_lock_or_switch(
        self, tmp_path: Path
    ) -> None:
        """Review 2: explicit rollback with corrupt managed state refuses before lock or switch."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="2" * 40, stage=2
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)])[
                0
            ]
            == 0
        )
        # Remove install lock so we prove rollback refuses before creating one.
        lock_file = root / "opt" / "silvasonic" / ".install.lock"
        if lock_file.exists():
            lock_file.unlink()
        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        state_path.write_text(
            json.dumps({"files": [], "preserved": {"etc/caddy/Caddyfile": {"backup": 99}}}),
            encoding="utf-8",
        )
        log_file.write_text("", encoding="utf-8")
        before = _tree_digest(root)

        rc, out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc == 1, out
        assert out["ok"] is False
        assert str(state_path) in out["error"], out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert not lock_file.exists()
        assert _tree_digest(root) == before
        assert not any(c["tool"] == "systemctl" for c in _read_calls(log_file))


@pytest.mark.unit
class TestS218R1ReleaseAndStateFsync:
    """s2-18 R1 (F1): release tree, symlinks, and state files are fsynced in strict order."""

    @staticmethod
    def _install_fsync_recorder(
        monkeypatch: pytest.MonkeyPatch,
        inst: Any,
    ) -> list[tuple[str, ...]]:
        """Record fsync/sync/replace/symlink calls with their resolved paths in order."""
        events: list[tuple[str, ...]] = []
        real_fsync = os.fsync
        real_sync = os.sync
        real_replace = os.replace
        real_symlink = os.symlink

        def _rec_fsync(fd: int) -> None:
            st = os.fstat(fd)
            try:
                path_str = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                path_str = f"<fd:{fd}>"
            kind = "fsync_dir" if stat.S_ISDIR(st.st_mode) else "fsync_file"
            events.append((kind, path_str))
            real_fsync(fd)

        def _rec_sync() -> None:
            events.append(("sync",))
            real_sync()

        def _rec_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            events.append(("replace", str(src), str(dst)))
            real_replace(src, dst, *args, **kwargs)

        def _rec_symlink(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            events.append(("symlink", str(src), str(dst)))
            real_symlink(src, dst, *args, **kwargs)

        monkeypatch.setattr(inst.os, "fsync", _rec_fsync)
        monkeypatch.setattr(inst.os, "sync", _rec_sync)
        monkeypatch.setattr(inst.os, "replace", _rec_replace)
        monkeypatch.setattr(inst.os, "symlink", _rec_symlink)
        return events

    def test_r1_install_fsyncs_release_and_dirs_before_symlink_switch_and_syncs_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """R1: install under --root fsyncs release files + dirs before symlink and parent after."""
        inst = _load_module("silvasonic_install_s218_r1_install", _INSTALL_SCRIPT)
        root, data_root = _setup_station_root(tmp_path)
        db_path = data_root / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r1-sync")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _rel_v1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )

        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        v1_argv = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--containers-stopped",
            str(tb_v1),
        ]
        assert inst.main(v1_argv) == 0
        capsys.readouterr()

        events = self._install_fsync_recorder(monkeypatch, inst)
        rc = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out["ok"] is True

        opt_dir = str((root / "opt" / "silvasonic").resolve())
        releases_dir = str((root / "opt" / "silvasonic" / "releases").resolve())
        final_dir = str((root / "opt" / "silvasonic" / "releases" / rel_v2).resolve())
        prev_link = str(root / "opt" / "silvasonic" / "previous")
        cur_link = str(root / "opt" / "silvasonic" / "current")

        # Locate the release rename and the symlink switches.
        rename_indices = [
            i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == final_dir
        ]
        assert rename_indices, f"missing release dir rename to {final_dir}"
        rename_idx = rename_indices[0]

        prev_switch_indices = [
            i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == prev_link
        ]
        cur_switch_indices = [
            i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == cur_link
        ]
        assert prev_switch_indices, "expected previous symlink switch"
        assert cur_switch_indices, "expected current symlink switch"
        prev_switch_idx = prev_switch_indices[0]
        cur_switch_idx = cur_switch_indices[0]
        first_switch_idx = min(prev_switch_idx, cur_switch_idx)
        assert rename_idx < first_switch_idx

        # Every artifact file in manifest.json + manifest.json itself was fsynced before rename.
        mf = json.loads((Path(final_dir) / "manifest.json").read_text(encoding="utf-8"))
        expected_rels = {entry["path"] for entry in mf["artifacts"]} | {"manifest.json"}
        fsynced_before_rename = [
            ev[1]
            for ev in events[:rename_idx]
            if ev[0] == "fsync_file" and f".staging-{rel_v2}-" in ev[1]
        ]
        for rel in expected_rels:
            assert any(p.endswith(f"/{rel}") for p in fsynced_before_rename), (
                f"release file {rel!r} was not fsynced before rename"
            )

        # Staging directory was fsynced before rename.
        stage_dir_fsyncs = [
            i
            for i, ev in enumerate(events[:rename_idx])
            if ev[0] == "fsync_dir" and f".staging-{rel_v2}-" in ev[1]
        ]
        assert stage_dir_fsyncs, "release staging directory was not fsynced before rename"

        # Release dir and `releases/` parent fsynced after rename and before first symlink switch.
        between_rename_and_switch = events[rename_idx + 1 : first_switch_idx]
        assert ("fsync_dir", final_dir) in between_rename_and_switch, (
            f"release dir {final_dir} not fsynced after rename before symlink switch"
        )
        assert ("fsync_dir", releases_dir) in between_rename_and_switch, (
            f"releases parent dir {releases_dir} not fsynced after rename before symlink switch"
        )

        # Parent dir of symlinks (`/opt/silvasonic`) fsynced after EACH symlink switch.
        between_prev_and_cur = events[prev_switch_idx + 1 : cur_switch_idx]
        assert ("fsync_dir", opt_dir) in between_prev_and_cur, (
            "symlink parent dir not fsynced after previous symlink switch"
        )
        after_cur = events[cur_switch_idx + 1 :]
        assert ("fsync_dir", opt_dir) in after_cur, (
            "symlink parent dir not fsynced after current symlink switch"
        )

        # Switch record and managed-host-files marker each synced file + parent dir.
        install_state_dir = str((root / "var" / "lib" / "silvasonic-install").resolve())
        state_checks = (
            ("var/lib/silvasonic-install/switch-in-progress.json", install_state_dir),
            ("var/lib/silvasonic-install/managed-host-files.json", install_state_dir),
        )
        for state_rel, expected_parent in state_checks:
            target_str = str(root / state_rel)
            replaces = [
                i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == target_str
            ]
            assert replaces, f"expected atomic replace for {state_rel}"
            for rep_idx in replaces:
                assert any(
                    ev == ("fsync_dir", expected_parent) for ev in events[rep_idx + 1 : rep_idx + 5]
                ), f"parent dir not fsynced immediately after atomic write of {state_rel}"

    def test_r1_rollback_fsyncs_symlink_parent_and_state_under_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """R1: rollback under --root fsyncs symlink parent dir after switching current back."""
        inst = _load_module("silvasonic_install_s218_r1_rb", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="3" * 40, stage=2
        )
        tb_v2, _ = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="4" * 40, stage=2
        )
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)]) == 0
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)]) == 0
        capsys.readouterr()

        events = self._install_fsync_recorder(monkeypatch, inst)
        rc = inst.main(["--root", str(root), "rollback"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out["current"] == rel_v1

        opt_dir = str((root / "opt" / "silvasonic").resolve())
        cur_link = str(root / "opt" / "silvasonic" / "current")
        cur_switches = [
            i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == cur_link
        ]
        assert cur_switches, "expected current symlink switch during rollback"
        sw_idx = cur_switches[0]
        assert any(ev == ("fsync_dir", opt_dir) for ev in events[sw_idx + 1 : sw_idx + 5]), (
            "symlink parent dir not fsynced after rollback current switch"
        )

        # L1: managed-host-files.json written during rollback must also fsync its parent dir.
        install_state_dir = str((root / "var" / "lib" / "silvasonic-install").resolve())
        managed_state = str(root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json")
        state_replaces = [
            i for i, ev in enumerate(events) if ev[0] == "replace" and ev[2] == managed_state
        ]
        assert state_replaces, "expected atomic replace of managed-host-files.json during rollback"
        for rep_idx in state_replaces:
            assert any(
                ev == ("fsync_dir", install_state_dir) for ev in events[rep_idx + 1 : rep_idx + 5]
            ), "parent dir not fsynced immediately after managed-host-files.json write on rollback"

    def test_l4_reused_verified_release_dir_is_fsynced_before_symlink_switch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review 1 L4: fast-path reuse of an existing verified release fsyncs it before switch."""
        inst = _load_module("silvasonic_install_s218_l4", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="5" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="6" * 40, stage=2
        )
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)]) == 0

        # Pre-populate releases/<rel_v2> as if an interrupted earlier run unpacked it unsynced.
        manifest_v2, files_v2, _ = inst._read_and_verify_tarball(tb_v2)
        inst._unpack_release(root, rel_v2, manifest_v2, files_v2, tarball_path=tb_v2)
        final_dir = root / "opt" / "silvasonic" / "releases" / rel_v2
        assert inst._release_dir_matches_manifest(final_dir, manifest_v2)
        capsys.readouterr()

        events = self._install_fsync_recorder(monkeypatch, inst)
        rc = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out

        final_str = str(final_dir.resolve())
        releases_str = str((root / "opt" / "silvasonic" / "releases").resolve())
        prev_link = str(root / "opt" / "silvasonic" / "previous")
        cur_link = str(root / "opt" / "silvasonic" / "current")
        switch_indices = [
            i
            for i, ev in enumerate(events)
            if ev[0] == "replace" and ev[2] in (prev_link, cur_link)
        ]
        assert switch_indices, "expected symlink switch"
        first_switch = switch_indices[0]

        before_switch = events[:first_switch]
        fsynced_files = {ev[1] for ev in before_switch if ev[0] == "fsync_file"}
        expected_rels = {entry["path"] for entry in manifest_v2["artifacts"]} | {"manifest.json"}
        for rel in expected_rels:
            assert any(p.endswith(f"/{rel}") and final_str in p for p in fsynced_files), (
                f"reused release file {rel!r} was not fsynced before first symlink switch"
            )
        assert ("fsync_dir", final_str) in before_switch, (
            "reused release dir was not fsynced before first symlink switch"
        )
        assert ("fsync_dir", releases_str) in before_switch, (
            "releases parent dir was not fsynced before first symlink switch"
        )


@pytest.mark.unit
class TestS218R2TornReleaseRepair:
    """s2-18 R2 (F1): torn current/previous releases are repaired atomically; conflicts refuse."""

    @pytest.mark.parametrize(
        "damage_mode",
        ["corrupt_bytes", "truncated", "missing_file", "corrupt_manifest"],
    )
    def test_r2_torn_current_release_repaired_atomically_with_recorder_restart(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        damage_mode: str,
    ) -> None:
        """R2: torn file in current is repaired atomically without exposing an unverified tree."""
        inst = _load_module(f"silvasonic_install_s218_r2_{damage_mode}", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="a" * 40, stage=2
        )
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)]) == 0
        capsys.readouterr()

        final_dir = root / "opt" / "silvasonic" / "releases" / rel_v1
        manifest = json.loads((final_dir / "manifest.json").read_text(encoding="utf-8"))
        assert inst._release_dir_matches_manifest(final_dir, manifest)

        # Simulate a power-cut torn release in `current`.
        victim = final_dir / "release.env"
        if damage_mode == "corrupt_bytes":
            victim.write_bytes(b"CORRUPTED-RELEASE-ENV\n")
        elif damage_mode == "truncated":
            victim.write_bytes(b"")
        elif damage_mode == "missing_file":
            victim.unlink()
        elif damage_mode == "corrupt_manifest":
            (final_dir / "manifest.json").write_bytes(b"{truncated")

        assert not inst._release_dir_matches_manifest(final_dir, manifest)
        log_file.write_text("", encoding="utf-8")

        # Record fsync, replace, symlink, and directory-exchange order.
        order_log: list[tuple[str, Any]] = []
        real_fsync = os.fsync
        real_replace = os.replace
        real_symlink = os.symlink
        cur_link = root / "opt" / "silvasonic" / "current"

        def _rec_fsync(fd: int) -> None:
            st = os.fstat(fd)
            try:
                p = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                p = f"<fd:{fd}>"
            order_log.append(("fsync_dir" if stat.S_ISDIR(st.st_mode) else "fsync_file", p))
            real_fsync(fd)

        def _rec_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            src_s, dst_s = str(src), str(dst)
            order_log.append(("replace", (src_s, dst_s)))
            # Must NEVER move final_dir away leaving `current` dangling!
            assert src_s != str(final_dir), (
                f"non-atomic rename moved live release {final_dir} out from under current"
            )
            if dst_s == str(cur_link):
                # Target symlink must point to an already-verified tree.
                target_rel = os.readlink(src_s)
                target_dir = (cur_link.parent / target_rel).resolve()
                assert inst._release_dir_matches_manifest(target_dir, manifest), (
                    f"current switched to unverified tree {target_dir}"
                )
            real_replace(src, dst, *args, **kwargs)

        def _rec_symlink(target: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            order_log.append(("symlink", (str(target), str(dst))))
            real_symlink(target, dst, *args, **kwargs)

        monkeypatch.setattr(inst.os, "fsync", _rec_fsync)
        monkeypatch.setattr(inst.os, "replace", _rec_replace)
        monkeypatch.setattr(inst.os, "symlink", _rec_symlink)

        if hasattr(inst, "_atomic_exchange_dirs"):
            real_exchange = inst._atomic_exchange_dirs

            def _rec_exchange(stage_d: Path, target_d: Path) -> None:
                # Stage tree MUST verify against manifest BEFORE atomic swap!
                assert inst._release_dir_matches_manifest(stage_d, manifest), (
                    f"stage tree {stage_d} was not verified before atomic exchange"
                )
                order_log.append(("exchange", (str(stage_d), str(target_d))))
                real_exchange(stage_d, target_d)
                # Immediately after exchange, `current` resolves to a verified tree!
                assert inst._release_dir_matches_manifest(cur_link.resolve(), manifest), (
                    "current did not resolve to a verified tree immediately after exchange"
                )

            monkeypatch.setattr(inst, "_atomic_exchange_dirs", _rec_exchange)

        rc = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out["ok"] is True
        assert out["changed"] is True
        assert out["release_id"] == rel_v1
        assert inst._release_dir_matches_manifest(final_dir, manifest)
        assert cur_link.resolve() == final_dir.resolve()
        assert out["restarted_units"] == [rec_unit]

        # Assert every release file was fsynced BEFORE the atomic exchange happened.
        ex_indices = [i for i, ev in enumerate(order_log) if ev[0] == "exchange"]
        assert ex_indices, f"expected atomic directory exchange during repair, got {order_log[:10]}"
        ex_idx = ex_indices[0]
        fsynced_before = [
            ev[1]
            for ev in order_log[:ex_idx]
            if ev[0] == "fsync_file" and f".staging-{rel_v1}-" in ev[1]
        ]
        for entry in manifest["artifacts"]:
            assert any(p.endswith(f"/{entry['path']}") for p in fsynced_before), (
                f"repaired file {entry['path']!r} not fsynced before atomic swap"
            )

    def test_r2_torn_previous_repaired_while_intact_different_manifest_still_refused(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R2: torn previous is repaired; intact release with conflicting manifest still refuses."""
        inst = _load_module("silvasonic_install_s218_r2_prev", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="b" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="c" * 40, stage=2
        )
        tb_v2_conflict, rel_v2_conflict = _build_stage2_tarball(
            tmp_path / "v2_conflict",
            version="0.14.0",
            commit="c" * 40,
            stage=2,
            min_schema_version=99,
        )
        assert rel_v2_conflict == rel_v2

        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)]) == 0
        assert inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)]) == 0
        capsys.readouterr()

        # Corrupt a file in `previous` (rel_v1), then install tb_v1 -> must repair and succeed.
        prev_dir = root / "opt" / "silvasonic" / "releases" / rel_v1
        prev_manifest = json.loads((prev_dir / "manifest.json").read_text(encoding="utf-8"))
        (prev_dir / "release.env").write_bytes(b"TORN")
        assert not inst._release_dir_matches_manifest(prev_dir, prev_manifest)

        rc_rep = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v1)])
        out_rep = json.loads(capsys.readouterr().out)
        assert rc_rep == 0, out_rep
        assert inst._release_dir_matches_manifest(prev_dir, prev_manifest)
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == rel_v2

        # Intact `previous` (rel_v2) with a conflicting manifest MUST still be refused (exit 4).
        rc_conf = inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2_conflict)])
        out_conf = json.loads(capsys.readouterr().out)
        assert rc_conf == 4, out_conf
        assert out_conf["ok"] is False
        assert "different manifest" in out_conf["error"]

    @pytest.mark.parametrize("wrong", ["recorder", "network_helper"])
    def test_repair_refuses_a_program_with_another_release_id_before_the_exchange(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        wrong: str,
    ) -> None:
        """A torn release is not exchanged for a tree whose program reports another id."""
        inst = _load_module(f"silvasonic_install_repair_id_{wrong}", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        good, rel = _build_stage2_tarball(
            tmp_path / "good", version="0.13.0", commit="d" * 40, stage=2
        )
        other = "0.99.9+deadbeef"
        name, content = {
            "recorder": ("bin/silvasonic-recorder", _make_fake_recorder_bytes(other)),
            "network_helper": (
                "bin/silvasonic-network-helper",
                _make_fake_network_helper_bytes(other),
            ),
        }[wrong]
        bad, bad_rel = _build_stage2_tarball(
            tmp_path / "bad",
            version="0.13.0",
            commit="d" * 40,
            stage=2,
            extra_files={name: (content, True)},
        )
        assert bad_rel == rel
        assert inst.main(["--root", str(root), "install", "--skip-models", str(good)]) == 0
        capsys.readouterr()

        release_dir = root / "opt" / "silvasonic" / "releases" / rel
        # A torn manifest: with a readable one the other bundle is refused for that alone.
        (release_dir / "manifest.json").write_bytes(b"{truncated")
        before = _tree_digest(release_dir)

        def _no_exchange(stage_dir: Path, final_dir: Path) -> None:
            raise AssertionError(f"exchanged {final_dir} for an unchecked tree")

        monkeypatch.setattr(inst, "_atomic_exchange_dirs", _no_exchange)
        code = inst.main(["--root", str(root), "install", "--skip-models", str(bad)])
        out = json.loads(capsys.readouterr().out)
        assert code == 4, out
        assert name in out["error"], out
        assert _tree_digest(release_dir) == before


@pytest.mark.unit
class TestS218R3RecorderRecordingRollbackTrigger:
    """s2-18 R3 (F2): shared recording-again definition and standby rollback trigger."""

    def test_r3_standby_after_recording_triggers_rollback_naming_unit_and_state(
        self, tmp_path: Path
    ) -> None:
        """R3: a Recorder that recorded before and lands in standby triggers auto-rollback."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="2" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        # Next restart on v2 lands in standby(device_busy) instead of recording.
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = "standby:device_busy"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == rec_unit
        assert "standby" in out["failed_check"], out
        assert out.get("failed_recorder_state") == "standby", out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

    def test_r3_standby_same_reason_passes_and_different_reason_rolls_back(
        self, tmp_path: Path
    ) -> None:
        """R3: standby before and after with same reason passes; changed reason rolls back."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        inst_id = "0869-0389-00000001"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="3" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="4" * 40, stage=2
        )
        tb_v3, _rel_v3 = _build_stage2_tarball(
            tmp_path / "v3", version="0.15.0", commit="5" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        # Put Recorder into standby(device_missing) before upgrading to v2.
        status_file = root / "run" / "silvasonic" / inst_id / "status.json"
        status_file.write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": inst_id,
                    "timestamp": time.time(),
                    "health": {"status": "ok", "live": True, "components": {}},
                    "activity": "standby",
                    "meta": {},
                    "interval_s": 10.0,
                    "version": rel_v1,
                    "recorder": {
                        "state": "standby",
                        "reason": "device_missing",
                        "start_count": 1,
                        "frames_dropped": 0,
                        "segments_promoted": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = "standby:device_missing"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc_v2, out_v2 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.6", str(tb_v2)],
        )
        assert rc_v2 == 0, out_v2
        assert out_v2["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

        # Standby(device_missing) before v3, but v3 reports standby(config_rejected) -> rollback!
        st2 = json.loads(state_file.read_text(encoding="utf-8"))
        st2["fail_modes"][rec_unit] = "standby:config_rejected"
        state_file.write_text(json.dumps(st2), encoding="utf-8")
        # Rollback back to v2 will restart the unit; let it stay standby:device_missing or record.
        rc_v3, out_v3 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v3)],
        )
        assert rc_v3 == 5, out_v3
        assert out_v3["ok"] is False
        assert out_v3["rolled_back"] is True
        assert out_v3["failed_unit"] == rec_unit
        assert "standby" in out_v3["failed_check"], out_v3
        assert out_v3.get("failed_recorder_state") == "standby", out_v3
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

    @pytest.mark.parametrize("fail_mode", ["no_segment", "stale_segment"])
    def test_r3_recording_without_new_segment_triggers_rollback(
        self, tmp_path: Path, fail_mode: str
    ) -> None:
        """R3: recording without a segment newer than the switch triggers automatic rollback."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="6" * 40, stage=2
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="7" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = fail_mode
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == rec_unit
        assert "recording" in out["failed_check"], out
        assert out.get("failed_recorder_state") == "recording", out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

    @pytest.mark.parametrize("fail_mode", ["wrong_version", "stale_status"])
    def test_r3_version_mismatch_and_stale_status_still_trigger_rollback(
        self, tmp_path: Path, fail_mode: str
    ) -> None:
        """R3: version mismatch and stale status continue to trigger automatic rollback."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="8" * 40, stage=2
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="9" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = fail_mode
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == rec_unit
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

    def test_r3_shared_recorder_check_module_exists_stdlib_only_and_is_bundled(self) -> None:
        """R3: shared module lives in deploy/native/, uses stdlib only, and is bundled."""
        shared_path = _NATIVE_DIR / "recorder_check.py"
        assert shared_path.is_file(), f"missing shared module: {shared_path}"
        source = shared_path.read_text(encoding="utf-8")
        assert "# type: ignore" not in source
        tree = ast.parse(source, filename=str(shared_path))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib, f"non-stdlib import {top!r} in recorder_check.py"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib, f"non-stdlib import {top!r} in recorder_check.py"

        # L6: behaviourally verify both install.py and migrate_station.py load the exact same
        # deploy/native/recorder_check.py module (no source string-matching).
        inst_mod = _load_module("silvasonic_install_l6", _INSTALL_SCRIPT)
        mig_mod = _load_module("silvasonic_migrate_l6", _NATIVE_DIR / "migrate_station.py")
        inst_rc = inst_mod._load_recorder_check_module()
        mig_rc = mig_mod._load_recorder_check_module()
        assert Path(inst_rc.__file__).resolve() == shared_path.resolve()
        assert Path(mig_rc.__file__).resolve() == shared_path.resolve()
        assert inst_rc is mig_rc
        assert callable(inst_rc.evaluate_recorder_status)
        assert callable(inst_rc.verify_recorder_after_switch)

        # Release builder collects deploy/native/recorder_check.py into the bundle automatically.
        scripts_dir = _ROOT / "scripts"
        br_mod = _load_module("silvasonic_build_release_r3", scripts_dir / "build_release.py")
        native_rels = {rel for rel, _ in br_mod._collect_native_files(_ROOT)}
        assert "deploy/native/recorder_check.py" in native_rels
        assert "deploy/native/install.py" in native_rels
        assert "deploy/native/migrate_station.py" in native_rels

    def test_l2_convergence_skips_standby_on_current_release_and_restarts_unknown_state(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L2: convergence skips current-release standby but restarts unknown states."""
        root, _ = _setup_station_root(tmp_path)
        inst_id = "0869-0389-00000001"
        rec_unit = f"silvasonic-recorder@{inst_id}.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="a" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        # 1. Recorder already on current release in standby(device_missing) -> no restart.
        status_file = root / "run" / "silvasonic" / inst_id / "status.json"
        status_file.write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": inst_id,
                    "timestamp": time.time(),
                    "health": {"status": "ok", "live": True, "components": {}},
                    "activity": "standby",
                    "meta": {},
                    "interval_s": 10.0,
                    "version": rel_v1,
                    "recorder": {
                        "state": "standby",
                        "reason": "device_missing",
                        "start_count": 1,
                        "frames_dropped": 0,
                        "segments_promoted": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        log_file.write_text("", encoding="utf-8")
        rc_sb, out_sb = _run_installer(bin_dir, v1_cmd)
        assert rc_sb == 0, out_sb
        assert out_sb["restarted_units"] == []
        assert not any(
            c["tool"] == "systemctl" and c["args"] == ["restart", rec_unit]
            for c in _read_calls(log_file)
        )

        # 2. Same Recorder reporting an unknown state -> convergence MUST restart it.
        status_file.write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": inst_id,
                    "timestamp": time.time(),
                    "health": {"status": "ok", "live": True, "components": {}},
                    "activity": "unknown",
                    "meta": {},
                    "interval_s": 10.0,
                    "version": rel_v1,
                    "recorder": {
                        "state": "unknown",
                        "start_count": 1,
                        "frames_dropped": 0,
                        "segments_promoted": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        log_file.write_text("", encoding="utf-8")
        rc_unk, out_unk = _run_installer(bin_dir, v1_cmd)
        assert rc_unk == 0, out_unk
        assert out_unk["restarted_units"] == [rec_unit]


@pytest.mark.unit
class TestS218R4Stage2ServiceStartVerification:
    """s2-18 R4: verify silvasonic.target active and no release unit failed after start."""

    def test_r4_failed_release_unit_after_target_restart_rolls_back_and_names_unit(
        self, tmp_path: Path
    ) -> None:
        """R4: a release unit entering failed after target restart rolls back before Recorders."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, state_file = _install_fake_tools(
            tmp_path, root=root, active_units=[rec_unit]
        )
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="2" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0
        log_file.write_text("", encoding="utf-8")

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["post_target_unit_states"] = {"silvasonic-api.service": "failed"}
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.6", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == "silvasonic-api.service"
        assert "failed" in out.get("failed_check", ""), out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        # Recorder was never restarted because target verification failed before Recorder restarts.
        rec_restarts = [
            c
            for c in _read_calls(log_file)
            if c["tool"] == "systemctl" and c["args"] == ["restart", rec_unit]
        ]
        assert not rec_restarts, (
            f"Recorder was restarted despite Stage 2 unit failure: {rec_restarts}"
        )

    def test_r4_target_not_active_within_timeout_triggers_rollback(self, tmp_path: Path) -> None:
        """R4: silvasonic.target stuck activating beyond --check-timeout triggers rollback."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="3" * 40, stage=2
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="4" * 40, stage=2
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["post_target_unit_states"] = {"silvasonic.target": "activating"}
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.3", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == "silvasonic.target"
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1

    def test_r4_activating_units_settling_and_optional_inactive_units_pass(
        self, tmp_path: Path
    ) -> None:
        """R4: units that settle from activating -> active pass; optional inactive units pass."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="5" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="6" * 40, stage=2
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["unit_is_active_sequence"] = {
            "silvasonic.target": ["activating", "active"],
            "silvasonic-api.service": ["activating", "active"],
            "silvasonic-fleet-agent.service": ["inactive"],
            "silvasonic-network-helper.service": ["inactive"],
        }
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "2", str(tb_v2)],
        )
        assert rc == 0, out
        assert out["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

    def test_r4_failed_unit_after_db_migration_rolls_back_code_and_restores_db(
        self, tmp_path: Path
    ) -> None:
        """R4: failed release unit after schema migration restores DB via existing rollback path."""
        root, data_root = _setup_station_root(tmp_path)
        db_path = data_root / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r4-db")
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="7" * 40,
            stage=2,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="8" * 40,
            stage=2,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--containers-stopped",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["post_target_unit_states"] = {"silvasonic-processor.service": "failed"}
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.6", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == "silvasonic-processor.service"
        assert out.get("database_restored") is True, out
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        finally:
            conn.close()


@pytest.mark.unit
class TestS218Review1H1StandaloneRollbackToPreHelperRelease:
    """Review 1 H1: standalone install.py rolls back cleanly to a release lacking recorder_check."""

    @staticmethod
    def _run_staged_installer(
        staged_install_py: Path, bin_dir: Path, argv: list[str]
    ) -> tuple[int, dict[str, Any]]:
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [sys.executable, "-I", str(staged_install_py), *argv],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.stdout.strip(), f"empty stdout; stderr={proc.stderr!r}"
        return proc.returncode, json.loads(proc.stdout)

    def test_h1_standalone_install_auto_rollback_to_pre_s218_release_completes(
        self, tmp_path: Path
    ) -> None:
        """H1: standalone install.py auto-rolls back to a v1 release without recorder_check.py."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        # v1 simulates a pre-s2-18 release (no deploy/native/recorder_check.py in its tree).
        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        # v2 is a post-s2-18 release shipping deploy/native/recorder_check.py.
        helper_bytes = (_NATIVE_DIR / "recorder_check.py").read_bytes()
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
            extra_files={"deploy/native/recorder_check.py": (helper_bytes, True)},
        )

        # Install v1 normally (e.g. from repo/previous installer), then verify v1 has no helper.
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--check-timeout",
                    "2",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        assert not (
            root
            / "opt"
            / "silvasonic"
            / "releases"
            / rel_v1
            / "deploy"
            / "native"
            / "recorder_check.py"
        ).exists()

        # Stage install.py ALONE (as README prescribes) and trigger standby failure on v2.
        stage_dir = tmp_path / "silvasonic-release"
        stage_dir.mkdir(mode=0o700)
        staged_install = stage_dir / "install.py"
        shutil.copy2(_INSTALL_SCRIPT, staged_install)

        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = "standby:device_busy"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = self._run_staged_installer(
            staged_install,
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v2)],
        )
        assert rc == 5, out
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert "rollback_error" not in out, out
        assert out["rollback"] is not None, out
        assert out["rollback"]["current"] == rel_v1
        assert out["rollback"]["restarted_units"] == [rec_unit]
        assert out["rollback"]["stage2_services_started"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1
        assert (
            root
            / "opt"
            / "silvasonic"
            / "releases"
            / rel_v2
            / "deploy"
            / "native"
            / "recorder_check.py"
        ).is_file()

    def test_h1_standalone_manual_rollback_to_pre_s218_release_completes(
        self, tmp_path: Path
    ) -> None:
        """H1: standalone install.py rollback from v2 to pre-s2-18 v1 completes cleanly."""
        root, _ = _setup_station_root(tmp_path)
        rec_unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="3" * 40, stage=2
        )
        helper_bytes = (_NATIVE_DIR / "recorder_check.py").read_bytes()
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="4" * 40,
            stage=2,
            extra_files={"deploy/native/recorder_check.py": (helper_bytes, True)},
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--check-timeout",
                    "2",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        stage_dir = tmp_path / "silvasonic-release"
        stage_dir.mkdir(mode=0o700)
        staged_install = stage_dir / "install.py"
        shutil.copy2(_INSTALL_SCRIPT, staged_install)

        rc_v2, out_v2 = self._run_staged_installer(
            staged_install,
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "2", str(tb_v2)],
        )
        assert rc_v2 == 0, out_v2
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

        rc_rb, out_rb = self._run_staged_installer(
            staged_install,
            bin_dir,
            ["--root", str(root), "rollback", "--check-timeout", "2"],
        )
        assert rc_rb == 0, out_rb
        assert out_rb["ok"] is True
        assert out_rb["current"] == rel_v1
        assert out_rb["restarted_units"] == [rec_unit]
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v1


@pytest.mark.unit
class TestS218Review1M1DerivedRecorderCheckTimeout:
    """Review 1 M1: per-Recorder check timeout derives a floor from segment + heartbeat config."""

    def test_m1_install_derives_recorder_timeout_from_segment_and_heartbeat_config(
        self, tmp_path: Path
    ) -> None:
        """M1: Recorder promoting after --check-timeout succeeds when config needs longer wait."""
        root, data_root = _setup_station_root(tmp_path)
        inst_id = "0869-0389-00000001"
        rec_unit = f"silvasonic-recorder@{inst_id}.service"
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=[rec_unit])
        _init_station_env(bin_dir, root)

        # Configure a Recorder with segment_duration_s=2 and heartbeat_interval_s=1.0.
        cfg_dir = data_root / "config" / "recorder"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / f"{inst_id}.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "revision": 1,
                    "instance_id": inst_id,
                    "profile_slug": "ultramic-384-evo",
                    "workspace_name": "ultramic-384-evo-01",
                    "stream": {
                        "raw_enabled": True,
                        "processed_enabled": True,
                        "segment_duration_s": 2,
                    },
                    "heartbeat_interval_s": 1.0,
                }
            ),
            encoding="utf-8",
        )

        tb_v1, _rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="5" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="6" * 40, stage=2
        )
        v1_cmd = [
            "--root",
            str(root),
            "install",
            "--skip-models",
            "--check-timeout",
            "2",
            str(tb_v1),
        ]
        assert _run_installer(bin_dir, v1_cmd)[0] == 0

        # Simulate first segment promotion at 0.7 s (> --check-timeout 0.4 s, but well within
        # the config-derived wait of segment_duration_s + heartbeat_interval_s + margin).
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["fail_modes"][rec_unit] = "delayed_segment:0.7"
        state_file.write_text(json.dumps(st), encoding="utf-8")

        rc, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "0.4", str(tb_v2)],
        )
        assert rc == 0, out
        assert out["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

    def test_m1_effective_timeout_helper_handles_defaults_long_configs_and_corrupt_files(
        self, tmp_path: Path
    ) -> None:
        """M1: recorder_check.effective_recorder_check_timeout_s derives safe per-Recorder wait."""
        rc_mod = _load_module("silvasonic_rc_m1", _NATIVE_DIR / "recorder_check.py")
        fn = rc_mod.effective_recorder_check_timeout_s

        # Missing or minimal config -> keeps base_timeout_s unchanged.
        assert fn(30.0, tmp_path / "missing.json") == 30.0
        minimal = tmp_path / "minimal.json"
        minimal.write_text(json.dumps({"instance_id": "x"}), encoding="utf-8")
        assert fn(30.0, minimal) == 30.0

        # Default 10s segment + 10s heartbeat + 10s margin == 30s.
        default_cfg = tmp_path / "default.json"
        default_cfg.write_text(
            json.dumps({"stream": {"segment_duration_s": 10}, "heartbeat_interval_s": 10.0}),
            encoding="utf-8",
        )
        assert fn(30.0, default_cfg) == 30.0

        # 30s segment + 10s heartbeat + 10s margin == 50s (> 30s default).
        seg30 = tmp_path / "seg30.json"
        seg30.write_text(
            json.dumps({"stream": {"segment_duration_s": 30}, "heartbeat_interval_s": 10.0}),
            encoding="utf-8",
        )
        assert fn(30.0, seg30) == 50.0
        # Explicit higher --check-timeout is never lowered.
        assert fn(120.0, seg30) == 120.0

        # 10s segment + 60s heartbeat + 10s margin == 80s.
        hb60 = tmp_path / "hb60.json"
        hb60.write_text(
            json.dumps({"stream": {"segment_duration_s": 10}, "heartbeat_interval_s": 60.0}),
            encoding="utf-8",
        )
        assert fn(30.0, hb60) == 80.0

        # 120s segment with omitted heartbeat (schema default 10s) + 10s margin == 140s.
        seg120 = tmp_path / "seg120.json"
        seg120.write_text(json.dumps({"stream": {"segment_duration_s": 120}}), encoding="utf-8")
        assert fn(30.0, seg120) == 140.0

        # Corrupt JSON or symlink -> safely falls back to base_timeout_s.
        corrupt = tmp_path / "corrupt.json"
        corrupt.write_text("{not-json", encoding="utf-8")
        assert fn(30.0, corrupt) == 30.0
        sym = tmp_path / "sym.json"
        sym.symlink_to(seg120)
        assert fn(30.0, sym) == 30.0

    def test_p1_r7_restarts_database_recover_when_present_and_skips_for_older_release(
        self, tmp_path: Path
    ) -> None:
        """ADR-0056 P1 R7: installer restarts recover before migrate when shipped, skips if not."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        # 1. Install older release (without silvasonic-database-recover.service).
        tb_old, _ = _build_stage2_tarball(
            tmp_path / "old",
            version="0.13.0",
            commit="a" * 40,
            stage=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-database-recover.service"},
        )
        log_file.write_text("", encoding="utf-8")
        rc1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_old)]
        )
        assert rc1 == 0, out1
        calls1 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic-database-recover.service"] not in calls1
        assert ["restart", "silvasonic-database-migrate.service"] in calls1

        # 2. Upgrade to P1 release (ships silvasonic-database-recover.service).
        tb_new, _ = _build_stage2_tarball(
            tmp_path / "new",
            version="0.14.0",
            commit="b" * 40,
            stage=2,
        )
        log_file.write_text("", encoding="utf-8")
        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_new)]
        )
        assert rc2 == 0, out2
        calls2 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic-database-recover.service"] in calls2
        assert ["restart", "silvasonic-database-migrate.service"] in calls2
        assert calls2.index(["restart", "silvasonic-database-recover.service"]) < calls2.index(
            ["restart", "silvasonic-database-migrate.service"]
        )

        # 3. Roll back to older release without recover unit -> must NOT restart absent unit.
        log_file.write_text("", encoding="utf-8")
        rc3, out3 = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc3 == 0, out3
        calls3 = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic-database-recover.service"] not in calls3
        assert ["restart", "silvasonic-database-migrate.service"] in calls3


@pytest.mark.unit
class TestAdr0056P2RecordsAndMove:
    """ADR-0056 P2 R5 & R6: records in /var/lib/silvasonic-install, boot IDs, rollback move."""

    @staticmethod
    def _write_boot_id(root: Path, boot_id: str) -> Path:
        p = root / "proc" / "sys" / "kernel" / "random" / "boot_id"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{boot_id}\n", encoding="utf-8")
        return p

    def test_r5_records_live_in_var_lib_silvasonic_install_and_opt_holds_releases_only(
        self, tmp_path: Path
    ) -> None:
        """R5: /var/lib/silvasonic-install is 0700; /opt/silvasonic holds releases only."""
        root, _ = _setup_station_root(tmp_path)
        self._write_boot_id(root, "11111111-1111-4111-8111-111111111111")
        # Seed a pre-existing foreign Caddyfile so preserved-host-files is populated.
        foreign_caddy = root / "etc" / "caddy" / "Caddyfile"
        foreign_caddy.parent.mkdir(parents=True, exist_ok=True)
        foreign_caddy.write_text("# pre-existing host caddyfile\n", encoding="utf-8")

        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="1" * 40, stage=2
        )
        rc1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)]
        )
        assert rc1 == 0, out1

        state_dir = root / "var" / "lib" / "silvasonic-install"
        assert state_dir.is_dir() and not state_dir.is_symlink()
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert (state_dir / "managed-host-files.json").is_file()
        assert (state_dir / "preserved-host-files").is_dir()
        assert stat.S_IMODE((state_dir / "preserved-host-files").stat().st_mode) == 0o700
        assert not (state_dir / "switch-in-progress.json").exists()

        opt_entries = {p.name for p in (root / "opt" / "silvasonic").iterdir()}
        assert opt_entries == {"releases", "current"}, opt_entries

        # Upgrade to v2 -> /opt/silvasonic holds ONLY releases, current, previous.
        tb_v2, _ = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="2" * 40, stage=2
        )
        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc2 == 0, out2
        opt_entries2 = {p.name for p in (root / "opt" / "silvasonic").iterdir()}
        assert opt_entries2 == {"releases", "current", "previous"}, opt_entries2
        assert not (state_dir / "switch-in-progress.json").exists()

    def test_r5_pending_markers_carry_boot_id_and_earlier_boot_is_treated_as_satisfied(
        self, tmp_path: Path
    ) -> None:
        """R5: pending markers carry boot_id; earlier boot is satisfied and re-applies host."""
        inst = _load_module("silvasonic_install_r5_boot", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        boot1 = "11111111-1111-4111-8111-111111111111"
        boot2 = "22222222-2222-4222-8222-222222222222"
        self._write_boot_id(root, boot1)

        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="3" * 40, stage=2
        )
        # Install with --no-start-target so stage2_start_pending stays set under boot1.
        rc1, out1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(tb_v1)],
        )
        assert rc1 == 0, out1

        state_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        doc = json.loads(state_path.read_text(encoding="utf-8"))
        assert doc["stage2_start_pending"] is True
        assert doc.get("pending_boot_ids", {}).get("stage2_start_pending") == boot1
        assert inst._is_stage2_start_pending(root) is True

        # Switch to a new boot (simulating reboot, which started silvasonic.target).
        self._write_boot_id(root, boot2)
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["units"]["silvasonic.target"] = {"active": True, "pid": 0}
        state_file.write_text(json.dumps(st), encoding="utf-8")

        # Marker from boot1 is treated as satisfied under boot2.
        assert inst._is_stage2_start_pending(root) is False

        # Re-run install under boot2: clears stale marker without bouncing Stage 2 or Caddy.
        log_file.write_text("", encoding="utf-8")
        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)]
        )
        assert rc2 == 0, out2
        calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic.target"] not in calls
        assert ["restart", "caddy.service"] not in calls
        doc2 = json.loads(state_path.read_text(encoding="utf-8"))
        assert doc2["stage2_start_pending"] is False
        assert not doc2.get("pending_boot_ids")

    def test_r5_switch_record_exists_during_interrupted_install_and_clears_on_completion(
        self, tmp_path: Path
    ) -> None:
        """R5: switch-in-progress.json records (from, to) during switch and clears when done."""
        root, _ = _setup_station_root(tmp_path)
        self._write_boot_id(root, "33333333-3333-4333-8333-333333333333")
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1", version="0.13.0", commit="4" * 40, stage=2
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2", version="0.14.0", commit="5" * 40, stage=2
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )

        # Capture switch-in-progress.json at the moment systemctl restart silvasonic.target runs.
        snap_file = tmp_path / "switch-snap.json"
        real_sc = bin_dir / "systemctl"
        sc_copy = bin_dir / "systemctl.real"
        shutil.copy2(real_sc, sc_copy)
        real_sc.write_text(
            f"#!{sys.executable}\n"
            "import os, shutil, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            f"sw = Path({str(root / 'var/lib/silvasonic-install/switch-in-progress.json')!r})\n"
            f"snap = Path({str(snap_file)!r})\n"
            "if args == ['restart', 'silvasonic.target'] and sw.is_file():\n"
            "    shutil.copy2(sw, snap)\n"
            f"os.execv({str(sc_copy)!r}, [{str(sc_copy)!r}, *args])\n",
            encoding="utf-8",
        )
        real_sc.chmod(0o755)
        _ = state_file

        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc2 == 0, out2
        assert snap_file.is_file(), "switch-in-progress.json was not present during switch"
        snap = json.loads(snap_file.read_text(encoding="utf-8"))
        assert snap["from_release"] == rel_v1
        assert snap["to_release"] == rel_v2
        assert snap["boot_id"] == "33333333-3333-4333-8333-333333333333"
        assert not (root / "var/lib/silvasonic-install/switch-in-progress.json").exists()

    def test_r6_rollback_across_move_leaves_records_in_one_place_and_roundtrips_older_update(
        self, tmp_path: Path
    ) -> None:
        """R6: rollback to pre-P2 moves records back to /opt; older update + re-upgrade work."""
        root, _ = _setup_station_root(tmp_path)
        self._write_boot_id(root, "44444444-4444-4444-8444-444444444444")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        legacy_installer_stub = (
            b"#!/usr/bin/env python3\n"
            b'_MANAGED_STATE_REL = "opt/silvasonic/managed-host-files.json"\n'
            b'_PRESERVED_DIR_REL = "opt/silvasonic/preserved-host-files"\n'
        )
        p2_installer_stub = (
            b"#!/usr/bin/env python3\n"
            b'_INSTALL_STATE_DIR_REL = "var/lib/silvasonic-install"\n'
            b'_MANAGED_STATE_REL = "var/lib/silvasonic-install/managed-host-files.json"\n'
        )

        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="6" * 40,
            stage=2,
            extra_files={"deploy/native/install.py": (legacy_installer_stub, True)},
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="7" * 40,
            stage=2,
            extra_files={"deploy/native/install.py": (p2_installer_stub, True)},
        )

        # Install v1, then place records in legacy /opt/silvasonic/ as pre-P2 installer did.
        foreign_caddy = root / "etc" / "caddy" / "Caddyfile"
        foreign_caddy.parent.mkdir(parents=True, exist_ok=True)
        foreign_caddy.write_text("# pre-existing caddyfile\n", encoding="utf-8")
        foreign_unit = root / "etc" / "systemd" / "system" / "operator-foreign.service"
        foreign_unit.parent.mkdir(parents=True, exist_ok=True)
        foreign_unit.write_text("[Unit]\nDescription=Operator unit\n", encoding="utf-8")

        rc1, out1 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)]
        )
        assert rc1 == 0, out1

        # Simulate a station that was originally installed by the pre-P2 installer:
        # move state to /opt/silvasonic and add a legacy last-migration.json.
        new_state_dir = root / "var" / "lib" / "silvasonic-install"
        opt_dir = root / "opt" / "silvasonic"
        if new_state_dir.exists():
            state_doc = json.loads(
                (new_state_dir / "managed-host-files.json").read_text(encoding="utf-8")
            )
            state_doc.pop("pending_boot_ids", None)
            if "preserved" in state_doc:
                (opt_dir / "preserved-host-files").mkdir(mode=0o700, exist_ok=True)
                for entry in state_doc["preserved"].values():
                    old_b = Path(entry["backup"])
                    new_rel = f"opt/silvasonic/preserved-host-files/{old_b.name}"
                    shutil.copy2(root / old_b, root / new_rel)
                    entry["backup"] = new_rel
            (opt_dir / "managed-host-files.json").write_text(
                json.dumps(state_doc, indent=2) + "\n", encoding="utf-8"
            )
            shutil.rmtree(new_state_dir)
        (opt_dir / "last-migration.json").write_text(
            json.dumps({"from_release": None, "to_release": rel_v1, "completed": True}) + "\n",
            encoding="utf-8",
        )

        # Step 1: Upgrade across the move (pre-P2 v1 -> P2 v2).
        rc2, out2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc2 == 0, out2
        assert {p.name for p in opt_dir.iterdir()} == {"releases", "current", "previous"}
        assert (new_state_dir / "managed-host-files.json").is_file()
        assert (new_state_dir / "preserved-host-files").is_dir()

        # Step 2: Roll back across the move (P2 v2 -> pre-P2 v1).
        rc_rb, out_rb = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc_rb == 0, out_rb
        assert out_rb["current"] == rel_v1
        assert not new_state_dir.exists(), "no record may remain in /var/lib/silvasonic-install"
        legacy_state_path = opt_dir / "managed-host-files.json"
        assert legacy_state_path.is_file()
        legacy_doc = json.loads(legacy_state_path.read_text(encoding="utf-8"))
        assert "pending_boot_ids" not in legacy_doc
        assert "etc/caddy/Caddyfile" in legacy_doc.get("preserved", {})
        assert legacy_doc["preserved"]["etc/caddy/Caddyfile"]["backup"].startswith(
            "opt/silvasonic/preserved-host-files/"
        )
        assert (root / legacy_doc["preserved"]["etc/caddy/Caddyfile"]["backup"]).is_file()

        # Step 3: Older release's installer runs an update adding a host file in /opt state,
        # without touching foreign_unit.
        extra_rel = "etc/systemd/system/silvasonic-legacy-extra.service"
        (root / extra_rel).write_text("[Unit]\nDescription=Legacy extra\n", encoding="utf-8")
        legacy_doc["files"] = sorted({*legacy_doc["files"], extra_rel})
        legacy_state_path.write_text(json.dumps(legacy_doc, indent=2) + "\n", encoding="utf-8")
        assert foreign_unit.is_file()

        # Step 4: Upgrade across the move to P2 v2 again -> carries/reconciles the added file
        # and leaves foreign_unit untouched.
        rc3, out3 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc3 == 0, out3
        assert out3["release_id"] == rel_v2
        assert {p.name for p in opt_dir.iterdir()} == {"releases", "current", "previous"}
        assert (new_state_dir / "managed-host-files.json").is_file()
        assert not (root / extra_rel).exists(), "P2 did not carry legacy installer's added file"
        assert foreign_unit.is_file(), "foreign operator unit must never be removed"

    def test_r6_kill_mid_record_move_and_rerun_converges_to_one_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """R6: crash between writing reverse-moved /opt state and deleting /var/lib converges."""
        inst = _load_module("silvasonic_install_r6_kill", _INSTALL_SCRIPT)
        root, _ = _setup_station_root(tmp_path)
        self._write_boot_id(root, "55555555-5555-4555-8555-555555555555")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        legacy_stub = (
            b"#!/usr/bin/env python3\n"
            b'_MANAGED_STATE_REL = "opt/silvasonic/managed-host-files.json"\n'
        )
        p2_stub = b'#!/usr/bin/env python3\n_INSTALL_STATE_DIR_REL = "var/lib/silvasonic-install"\n'
        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="8" * 40,
            stage=2,
            extra_files={"deploy/native/install.py": (legacy_stub, True)},
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="9" * 40,
            stage=2,
            extra_files={"deploy/native/install.py": (p2_stub, True)},
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v1)])[
                0
            ]
            == 0
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)])[
                0
            ]
            == 0
        )

        # Inject a crash immediately after writing /opt/silvasonic/managed-host-files.json
        # during rollback to pre-P2 v1 (before /var/lib/silvasonic-install is removed or
        # current is switched).
        orig_write = inst._atomic_write_bytes
        tripped = {"hit": False}

        def _crash_after_legacy_write(dest: Path, *args: Any, **kwargs: Any) -> None:
            orig_write(dest, *args, **kwargs)
            if (
                not tripped["hit"]
                and dest == root / "opt" / "silvasonic" / "managed-host-files.json"
            ):
                tripped["hit"] = True
                raise OSError(5, "simulated power loss mid-move")

        monkeypatch.setattr(inst, "_atomic_write_bytes", _crash_after_legacy_write)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

        rc_fail = inst.main(["--root", str(root), "rollback"])
        capsys.readouterr()
        assert rc_fail != 0
        assert tripped["hit"] is True
        # current MUST NOT have switched before the move completed.
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2

        # Re-run rollback cleanly: finishes move, leaves records ONLY in /opt/silvasonic.
        monkeypatch.setattr(inst, "_atomic_write_bytes", orig_write)
        rc_ok = inst.main(["--root", str(root), "rollback"])
        out_ok = json.loads(capsys.readouterr().out)
        assert rc_ok == 0, out_ok
        assert out_ok["current"] == rel_v1
        assert (root / "opt" / "silvasonic" / "managed-host-files.json").is_file()
        assert not (root / "var" / "lib" / "silvasonic-install").exists()


@pytest.mark.unit
class TestAdr0056P2JournalRecoverAndTransientUnit:
    """ADR-0056 P2 R1, R2, R3, R4, R7, and R9(L5, L8)."""

    def test_r1_l8_pre_switch_migration_runs_in_transient_unit_with_unit_limits_and_release(
        self, tmp_path: Path
    ) -> None:
        """R1 & L8: pre-switch migration runs via systemd-run with migrate unit limits/release."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r1-test")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        log_file.write_text("", encoding="utf-8")
        rc, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc == 0, out

        calls = _read_calls(log_file)
        # Migration MUST NOT run through runuser.
        runuser_mig = [
            c
            for c in calls
            if c["tool"] == "runuser" and "silvasonic.core.database.migrate" in c["args"]
        ]
        assert runuser_mig == [], f"migration ran through runuser: {runuser_mig}"

        # Migration MUST run through systemd-run with every limit & sandbox property of the unit.
        sr_mig = [
            c
            for c in calls
            if c["tool"] == "systemd-run"
            and "silvasonic.core.database.migrate" in c["args"]
            and "--prune-set-aside" not in c["args"]
        ]
        assert len(sr_mig) == 1, calls
        args = sr_mig[0]["args"]
        assert "--wait" in args and "--pipe" in args and "--collect" in args
        assert "--service-type=oneshot" in args

        unit_parsed = _parse_unit_text(
            (_NATIVE_DIR / "stage2" / "systemd" / "silvasonic-database-migrate.service").read_text(
                encoding="utf-8"
            )
        )
        props: dict[str, list[str]] = defaultdict(list)
        envs: dict[str, str] = {}
        i = 0
        while i < len(args) and args[i] != "--":
            if args[i] == "-p" and i + 1 < len(args):
                k, v = args[i + 1].split("=", 1)
                props[k].append(v)
                i += 2
                continue
            if args[i] == "-E" and i + 1 < len(args):
                k, v = args[i + 1].split("=", 1)
                envs[k] = v
                i += 2
                continue
            i += 1

        assert props["User"] and props["Group"]
        assert props["ReadWritePaths"] == [str(db_path.parent)]
        for key in (
            "MemoryHigh",
            "MemoryMax",
            "CPUQuota",
            "IOWeight",
            "OOMScoreAdjust",
            "Nice",
            "NoNewPrivileges",
            "PrivateTmp",
            "ProtectSystem",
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
        ):
            assert props[key] == unit_parsed["Service"][key], (key, props[key])

        # L8: journal entry carries the release that ran the migration; no last-migration.json.
        assert envs.get("SILVASONIC_RELEASE_VERSION") == rel_v2
        journal_path = db_path.with_name("migration-journal.json")
        assert journal_path.is_file()
        jdoc = json.loads(journal_path.read_text(encoding="utf-8"))
        mig_entries = [e for e in jdoc["entries"] if e["kind"] == "migration"]
        assert len(mig_entries) == 1
        assert mig_entries[0]["state"] == "applied"
        assert mig_entries[0]["release"] == rel_v2
        assert not (root / "opt" / "silvasonic" / "last-migration.json").exists()

    def test_r2_set_aside_pruning_runs_after_verified_update_and_not_after_rollback(
        self, tmp_path: Path
    ) -> None:
        """R2: installer drops backup record/pruning; prunes set-aside only after verified run."""
        inst = _load_module("silvasonic_install_r2_check", _INSTALL_SCRIPT)
        assert not hasattr(inst, "_prune_db_backups")
        assert not hasattr(inst, "_LAST_MIGRATION_REL")

        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r2-test")
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="3" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        # Seed two pre-existing set-aside databases beside silvasonic.db.
        sa1 = db_path.with_name("silvasonic.db.rollback-20261201T000000Z")
        sa2 = db_path.with_name("silvasonic.db.rollback-20261202T000000Z")
        sa1.write_bytes(b"older-set-aside")
        sa1.with_name(sa1.name + "-wal").write_bytes(b"older-wal")
        sa2.write_bytes(b"newer-set-aside")

        # Part A: Failed update that rolls back MUST NOT call --prune-set-aside.
        tb_bad, _ = _build_stage2_tarball(
            tmp_path / "v2bad",
            version="0.14.0",
            commit="4" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["post_target_unit_states"] = {"silvasonic-api.service": "failed"}
        state_file.write_text(json.dumps(st), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        rc_bad, out_bad = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "1", str(tb_bad)],
        )
        assert rc_bad == 5 and out_bad["rolled_back"] is True, out_bad
        prune_calls_bad = [
            c
            for c in _read_calls(log_file)
            if c["tool"] == "systemd-run" and "--prune-set-aside" in c["args"]
        ]
        assert prune_calls_bad == [], prune_calls_bad
        assert sa1.is_file() and sa2.is_file()

        # Part B: Verified update calls --prune-set-aside in transient unit and removes sa1.
        tb_ok, _ = _build_stage2_tarball(
            tmp_path / "v2ok",
            version="0.14.0",
            commit="5" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        log_file.write_text("", encoding="utf-8")
        rc_ok, out_ok = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_ok)]
        )
        assert rc_ok == 0, out_ok
        prune_calls_ok = [
            c
            for c in _read_calls(log_file)
            if c["tool"] == "systemd-run" and "--prune-set-aside" in c["args"]
        ]
        assert len(prune_calls_ok) == 1, prune_calls_ok
        assert not sa1.exists() and not sa1.with_name(sa1.name + "-wal").exists()
        assert sa2.is_file()

    def test_r3_l5_rollback_uses_recover_chain_legacy_fallback_and_keep_database_sets_hold(
        self, tmp_path: Path
    ) -> None:
        """R3 & L5: rollback goes through §2.4 chain; legacy fallback works; --keep sets hold."""
        from silvasonic.core.database import recover as db_recover
        from silvasonic.core.database.schema import Migration

        # Part A: With recover unit on previous -> §2.4 chain restores DB (no in-installer restore).
        c_a = tmp_path / "with_recover"
        c_a.mkdir()
        root_a, data_a = _setup_station_root(c_a)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="r3-a")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_a, log_a, _ = _install_fake_tools(c_a, root=root_a, active_units=[rec1])
        _init_station_env(bin_a, root_a)

        tb_v1, rel_v1 = _build_stage2_tarball(
            c_a / "v1",
            version="0.13.0",
            commit="6" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _ = _build_stage2_tarball(
            c_a / "v2",
            version="0.14.0",
            commit="7" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--check-timeout",
                    "3",
                    str(tb_v2),
                ],
            )[0]
            == 0
        )
        assert _read_db_summary(db_a)[0] == 2

        log_a.write_text("", encoding="utf-8")
        rc_rb, out_rb = _run_installer(
            bin_a, ["--root", str(root_a), "rollback", "--restore-database", "--check-timeout", "3"]
        )
        assert rc_rb == 0, out_rb
        assert out_rb["current"] == rel_v1
        assert out_rb["database_restored"] is True
        assert _read_db_summary(db_a)[0] == 1

        sys_calls = [c["args"] for c in _read_calls(log_a) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_calls, sys_calls
        assert ["restart", "silvasonic-database-recover.service"] in sys_calls, sys_calls
        assert ["restart", "silvasonic-database-migrate.service"] in sys_calls, sys_calls
        assert ["restart", "silvasonic.target"] in sys_calls, sys_calls
        idx_stop = sys_calls.index(["stop", "silvasonic.target"])
        idx_rec = sys_calls.index(["restart", "silvasonic-database-recover.service"])
        idx_mig = sys_calls.index(["restart", "silvasonic-database-migrate.service"])
        idx_tgt = sys_calls.index(["restart", "silvasonic.target"])
        assert idx_stop < idx_rec < idx_mig < idx_tgt, sys_calls

        # Restore entry was written to migration-journal.json by the recover unit.
        jdoc = json.loads(db_a.with_name("migration-journal.json").read_text(encoding="utf-8"))
        assert any(e["kind"] == "restore" for e in jdoc["entries"]), jdoc

        # Part B: Rollback to previous WITHOUT silvasonic-database-recover.service still restores.
        c_b = tmp_path / "legacy_prev"
        c_b.mkdir()
        root_b, data_b = _setup_station_root(c_b)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="r3-b")
        bin_b, log_b, _ = _install_fake_tools(c_b, root=root_b)
        _init_station_env(bin_b, root_b)

        tb_old, rel_old = _build_stage2_tarball(
            c_b / "old",
            version="0.13.0",
            commit="8" * 40,
            min_schema_version=1,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-database-recover.service"},
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_new, _ = _build_stage2_tarball(
            c_b / "new",
            version="0.14.0",
            commit="9" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_old),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_b, ["--root", str(root_b), "install", "--skip-models", str(tb_new)])[
                0
            ]
            == 0
        )
        assert _read_db_summary(db_b)[0] == 2
        assert not (root_b / "opt" / "silvasonic" / "last-migration.json").exists()

        log_b.write_text("", encoding="utf-8")
        rc_leg, out_leg = _run_installer(
            bin_b, ["--root", str(root_b), "rollback", "--restore-database"]
        )
        assert rc_leg == 0, out_leg
        assert out_leg["current"] == rel_old
        assert out_leg["database_restored"] is True
        assert _read_db_summary(db_b)[0] == 1
        leg_calls = [c["args"] for c in _read_calls(log_b) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic-database-recover.service"] not in leg_calls

        # Part C (L5): rollback --keep-database sets hold=true; recover then refuses with exit 12.
        c_c = tmp_path / "keep_hold"
        c_c.mkdir()
        root_c, data_c = _setup_station_root(c_c)
        db_c = data_c / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_c, schema_version=1, station_name="r3-c")
        bin_c, _, _ = _install_fake_tools(c_c, root=root_c)
        _init_station_env(bin_c, root_c)

        tb_c1, _ = _build_stage2_tarball(
            c_c / "v1",
            version="0.13.0",
            commit="a" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_c2, _ = _build_stage2_tarball(
            c_c / "v2",
            version="0.14.0",
            commit="b" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_c,
                [
                    "--root",
                    str(root_c),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_c1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_c, ["--root", str(root_c), "install", "--skip-models", str(tb_c2)])[
                0
            ]
            == 0
        )
        conn_c = sqlite3.connect(db_c)
        try:
            conn_c.execute("INSERT INTO stations (id, name) VALUES (2, 'operator-kept')")
            conn_c.commit()
        finally:
            conn_c.close()

        rc_keep, out_keep = _run_installer(
            bin_c, ["--root", str(root_c), "rollback", "--keep-database"]
        )
        assert rc_keep == 0, out_keep
        assert out_keep["database_restored"] is False
        assert out_keep["stage2_services_started"] is False

        jdoc_c = json.loads(db_c.with_name("migration-journal.json").read_text(encoding="utf-8"))
        cand = [e for e in jdoc_c["entries"] if e["kind"] == "migration" and e["to_version"] == 2][
            -1
        ]
        assert cand["hold"] is True, jdoc_c

        # Running recover unit for v1 schema head (1) MUST refuse with EXIT_CANDIDATE_HOLD (12).
        v1_steps = [
            Migration(
                1,
                "init",
                "CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL);",
            )
        ]
        rec_rc = db_recover.main(["--database", str(db_c)], available=v1_steps)
        assert rec_rc == db_recover.EXIT_CANDIDATE_HOLD
        ver_c, _, rows_c = _read_db_summary(db_c)
        assert ver_c == 2
        assert (2, "operator-kept") in rows_c

    def test_r4_explicit_rollback_names_backup_time_and_loss_before_any_change(
        self, tmp_path: Path
    ) -> None:
        """R4: explicit rollback names backup timestamp and what is lost before mutating."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r4-test")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="c" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _ = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="d" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)])[
                0
            ]
            == 0
        )

        # Case 1: Bare rollback refuses before any mutation and names backup time + loss.
        before_digest = _tree_digest(root)
        rc_ref, out_ref = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc_ref == 3, out_ref
        assert _tree_digest(root) == before_digest
        assert out_ref.get("backup_timestamp"), out_ref
        assert out_ref.get("loss_summary"), out_ref
        err_low = out_ref["error"].lower()
        assert str(out_ref["backup_timestamp"]).lower() in err_low
        assert "set-aside" in err_low and "reviews" in err_low and "detections" in err_low

        # Case 2: --dry-run rollback --restore-database names backup time + loss without mutation.
        proc_dry = _run_installer_raw(
            bin_dir, ["--root", str(root), "--dry-run", "rollback", "--restore-database"]
        )
        assert proc_dry.returncode == 0, proc_dry.stderr
        out_dry = json.loads(proc_dry.stdout)
        assert _tree_digest(root) == before_digest
        plan_dry = out_dry.get("database_restore_plan", {})
        assert plan_dry.get("will_restore") is True, out_dry
        assert plan_dry.get("backup_timestamp") == out_ref["backup_timestamp"]
        assert "set-aside" in str(plan_dry.get("loss_summary", "")).lower()

        # Case 3: Live rollback --restore-database announces backup time + loss on stderr upfront.
        proc_live = _run_installer_raw(
            bin_dir, ["--root", str(root), "rollback", "--restore-database"]
        )
        assert proc_live.returncode == 0, proc_live.stderr
        assert str(out_ref["backup_timestamp"]) in proc_live.stderr
        assert "set-aside" in proc_live.stderr.lower()
        out_live = json.loads(proc_live.stdout)
        assert out_live.get("database_restore_plan", {}).get("will_restore") is True

    def test_r7_recorder_stop_has_no_new_step_between_stop_and_start(self, tmp_path: Path) -> None:
        """R7: neither install nor rollback inserts any step between a Recorder's stop and start."""
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name="r7-test")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1])
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="e" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _ = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="f" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        # Install upgrade: Recorder is never stopped separately; restarted atomically after Stage 2
        # and BEFORE set-aside pruning.
        log_file.write_text("", encoding="utf-8")
        rc_up, out_up = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--check-timeout", "3", str(tb_v2)],
        )
        assert rc_up == 0, out_up
        calls_up = _read_calls(log_file)
        assert not any(
            c["tool"] == "systemctl" and c["args"] == ["stop", rec1] for c in calls_up
        ), calls_up
        idx_mig_up = next(
            i
            for i, c in enumerate(calls_up)
            if c["tool"] == "systemd-run" and "--prune-set-aside" not in c["args"]
        )
        idx_rec_up = next(
            i
            for i, c in enumerate(calls_up)
            if c["tool"] == "systemctl" and c["args"] == ["restart", rec1]
        )
        idx_prune_up = next(
            i
            for i, c in enumerate(calls_up)
            if c["tool"] == "systemd-run" and "--prune-set-aside" in c["args"]
        )
        assert idx_mig_up < idx_rec_up < idx_prune_up, (idx_mig_up, idx_rec_up, idx_prune_up)

        # Rollback: Recorder is never stopped separately; restarted atomically on its own.
        log_file.write_text("", encoding="utf-8")
        rc_rb, out_rb = _run_installer(
            bin_dir,
            ["--root", str(root), "rollback", "--restore-database", "--check-timeout", "3"],
        )
        assert rc_rb == 0, out_rb
        calls_rb = _read_calls(log_file)
        assert not any(
            c["tool"] == "systemctl" and c["args"] == ["stop", rec1] for c in calls_rb
        ), calls_rb
        assert any(c["tool"] == "systemctl" and c["args"] == ["restart", rec1] for c in calls_rb), (
            calls_rb
        )

    @pytest.mark.parametrize(
        "kill_point",
        [
            "after_switch_record",
            "after_pre_switch_migration",
            "after_current_switch",
            "after_host_files_before_stage2_restart",
            "after_stage2_restart_before_set_aside_prune",
        ],
    )
    def test_p2_kill_at_every_install_step_and_rerun_converges(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kill_point: str,
    ) -> None:
        """P2: a kill at every step of install followed by a re-run converges cleanly."""
        inst = _load_module(f"silvasonic_install_kill_{kill_point}", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name=f"kill-{kill_point}")
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)

        tb_v1, _ = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, rel_v2 = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )

        # Seed two set-aside files so we prove re-run converges and prunes to 1.
        sa1 = db_path.with_name("silvasonic.db.rollback-20261201T000000Z")
        sa2 = db_path.with_name("silvasonic.db.rollback-20261202T000000Z")
        sa1.write_bytes(b"sa1")
        sa2.write_bytes(b"sa2")

        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        tripped = {"hit": False}

        if kill_point == "after_switch_record":
            orig_fn = inst._save_switch_record

            def _kill_after_sw(*a: Any, **kw: Any) -> Any:
                res = orig_fn(*a, **kw)
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return res

            monkeypatch.setattr(inst, "_save_switch_record", _kill_after_sw)
        elif kill_point == "after_pre_switch_migration":
            orig_fn = inst._run_pre_switch_db_migration

            def _kill_after_mig(*a: Any, **kw: Any) -> Any:
                res = orig_fn(*a, **kw)
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return res

            monkeypatch.setattr(inst, "_run_pre_switch_db_migration", _kill_after_mig)
        elif kill_point == "after_current_switch":
            orig_fn = inst._atomic_symlink

            def _kill_after_cur(link_path: Path, *a: Any, **kw: Any) -> Any:
                res = orig_fn(link_path, *a, **kw)
                if not tripped["hit"] and link_path == root / "opt" / "silvasonic" / "current":
                    tripped["hit"] = True
                    raise SystemExit(137)
                return res

            monkeypatch.setattr(inst, "_atomic_symlink", _kill_after_cur)
        elif kill_point == "after_host_files_before_stage2_restart":
            orig_fn = inst._restart_stage2_services

            def _kill_before_s2(*a: Any, **kw: Any) -> Any:
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return orig_fn(*a, **kw)

            monkeypatch.setattr(inst, "_restart_stage2_services", _kill_before_s2)
        elif kill_point == "after_stage2_restart_before_set_aside_prune":
            assert hasattr(inst, "_run_set_aside_prune"), "missing _run_set_aside_prune"
            orig_fn = inst._run_set_aside_prune

            def _kill_before_prune(*a: Any, **kw: Any) -> Any:
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return orig_fn(*a, **kw)

            monkeypatch.setattr(inst, "_run_set_aside_prune", _kill_before_prune)

        with pytest.raises(SystemExit) as exc_info:
            inst.main(["--root", str(root), "install", "--skip-models", str(tb_v2)])
        assert exc_info.value.code == 137
        assert tripped["hit"] is True
        capsys.readouterr()

        # Re-run install cleanly (fresh process via CLI): converges to v2, DB schema 2,
        # no switch-in-progress.json, /opt holds releases only, set-aside pruned to 1.
        rc_ok, out_ok = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_v2)]
        )
        assert rc_ok == 0, out_ok
        assert out_ok["release_id"] == rel_v2
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_v2
        assert _read_db_summary(db_path)[0] == 2
        assert not (
            root / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()
        assert {p.name for p in (root / "opt" / "silvasonic").iterdir()} == {
            "releases",
            "current",
            "previous",
        }
        assert not sa1.exists() and sa2.is_file()


@pytest.mark.unit
class TestAdr0056P2Review3Fixes:
    """Red-first tests for abp2 review 3 findings M1, L1, and L2."""

    @pytest.mark.parametrize(
        "kill_point",
        [
            "at_record_move",
            "before_current_switch",
            "after_current_switch",
            "after_host_files",
            "at_recorder_restart",
        ],
    )
    def test_m1_keep_database_kill_at_every_step_after_target_stop_preserves_hold(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kill_point: str,
    ) -> None:
        """M1: hold is written right after target stop and before record move / switch."""
        from silvasonic.core.database import recover as db_recover
        from silvasonic.core.database.schema import Migration

        inst = _load_module(f"silvasonic_install_m1_{kill_point}", _INSTALL_SCRIPT)
        root, data_dir = _setup_station_root(tmp_path)
        db_path = data_dir / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_path, schema_version=1, station_name=f"m1-{kill_point}")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        rec2 = "silvasonic-recorder@0869-0389-00000002.service"
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=[rec1, rec2])
        _init_station_env(bin_dir, root)

        legacy_prev = kill_point == "at_record_move"
        tb_v1, rel_v1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_v2, _ = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_v1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "install",
                    "--skip-models",
                    "--check-timeout",
                    "3",
                    str(tb_v2),
                ],
            )[0]
            == 0
        )

        if legacy_prev:
            # Mark v1's unpacked install.py as pre-P2 so rollback triggers _move_records_to_legacy.
            v1_install = (
                root
                / "opt"
                / "silvasonic"
                / "releases"
                / rel_v1
                / "deploy"
                / "native"
                / "install.py"
            )
            v1_install.write_text(
                '_MANAGED_FILES_REL = "opt/silvasonic/managed-host-files.json"\n',
                encoding="utf-8",
            )

        conn = sqlite3.connect(db_path)
        try:
            conn.execute("INSERT INTO stations (id, name) VALUES (2, 'operator-kept')")
            conn.commit()
        finally:
            conn.close()

        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        log_file.write_text("", encoding="utf-8")
        tripped = {"hit": False}

        if kill_point == "at_record_move":
            orig_move = inst._move_records_to_legacy

            def _kill_at_move(*a: Any, **kw: Any) -> Any:
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return orig_move(*a, **kw)

            monkeypatch.setattr(inst, "_move_records_to_legacy", _kill_at_move)
        elif kill_point == "before_current_switch":
            orig_sym = inst._atomic_symlink

            def _kill_before_cur(link_path: Path, *a: Any, **kw: Any) -> Any:
                if not tripped["hit"] and link_path == root / "opt" / "silvasonic" / "current":
                    tripped["hit"] = True
                    raise SystemExit(137)
                return orig_sym(link_path, *a, **kw)

            monkeypatch.setattr(inst, "_atomic_symlink", _kill_before_cur)
        elif kill_point == "after_current_switch":
            orig_sym = inst._atomic_symlink

            def _kill_after_cur(link_path: Path, *a: Any, **kw: Any) -> Any:
                res = orig_sym(link_path, *a, **kw)
                if not tripped["hit"] and link_path == root / "opt" / "silvasonic" / "current":
                    tripped["hit"] = True
                    raise SystemExit(137)
                return res

            monkeypatch.setattr(inst, "_atomic_symlink", _kill_after_cur)
        elif kill_point == "after_host_files":
            orig_apply = inst.apply_host_files

            def _kill_after_apply(*a: Any, **kw: Any) -> Any:
                res = orig_apply(*a, **kw)
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return res

            monkeypatch.setattr(inst, "apply_host_files", _kill_after_apply)
        elif kill_point == "at_recorder_restart":
            orig_rec = inst._restart_recorders_rolling

            def _kill_at_rec(*a: Any, **kw: Any) -> Any:
                if not tripped["hit"]:
                    tripped["hit"] = True
                    raise SystemExit(137)
                return orig_rec(*a, **kw)

            monkeypatch.setattr(inst, "_restart_recorders_rolling", _kill_at_rec)

        with pytest.raises(SystemExit) as exc_info:
            inst.main(["--root", str(root), "rollback", "--keep-database", "--check-timeout", "3"])
        assert exc_info.value.code == 137
        assert tripped["hit"] is True
        capsys.readouterr()

        # Verify target stopped BEFORE hold was written as DB owner.
        calls = _read_calls(log_file)
        stop_idxs = [
            i
            for i, c in enumerate(calls)
            if c["tool"] == "systemctl" and c["args"] == ["stop", "silvasonic.target"]
        ]
        hold_idxs = [
            i
            for i, c in enumerate(calls)
            if c["tool"] == "runuser" and any("hold" in a for a in c["args"])
        ]
        assert stop_idxs, f"silvasonic.target was not stopped before kill: {calls}"
        assert hold_idxs, f"hold was not written before {kill_point}: {calls}"
        assert stop_idxs[0] < hold_idxs[0], (stop_idxs, hold_idxs)

        # Journal MUST already record hold=true right after the kill.
        jdoc = json.loads(db_path.with_name("migration-journal.json").read_text(encoding="utf-8"))
        cand = [e for e in jdoc["entries"] if e["kind"] == "migration" and e["to_version"] == 2][-1]
        assert cand.get("hold") is True, jdoc

        # Simulated boot of the older v1 release: recover exits 12 and DB stays operator's.
        v1_steps = [
            Migration(
                1,
                "init",
                "CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL);",
            )
        ]
        rec_rc = db_recover.main(["--database", str(db_path)], available=v1_steps)
        assert rec_rc == db_recover.EXIT_CANDIDATE_HOLD
        ver_after, _, rows_after = _read_db_summary(db_path)
        assert ver_after == 2
        assert (2, "operator-kept") in rows_after
        assert list(db_path.parent.glob("silvasonic.db.rollback-*")) == []

        # Re-run rollback --keep-database cleanly to verify convergence.
        rc_ok, out_ok = _run_installer(
            bin_dir, ["--root", str(root), "rollback", "--keep-database", "--check-timeout", "3"]
        )
        assert rc_ok == 0, out_ok
        assert out_ok["current"] == rel_v1
        assert out_ok["database_restored"] is False
        assert out_ok["stage2_services_started"] is False
        assert (2, "operator-kept") in _read_db_summary(db_path)[2]

    def test_l1_transient_migration_timeout_and_interrupt_stop_unit_and_set_timeout_start(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L1/M1: TimeoutStartSec= bounds oneshot; timeout/interrupt stops unit; stuck keeps rec."""
        # Part A: TimeoutStartSec= (not no-op RuntimeMaxSec=) bounds --service-type=oneshot.
        c_a = tmp_path / "case_a"
        c_a.mkdir()
        root_a, data_a = _setup_station_root(c_a)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="l1-a")
        bin_a, log_a, _ = _install_fake_tools(c_a, root=root_a)
        _init_station_env(bin_a, root_a)
        tb_a1, _ = _build_stage2_tarball(
            c_a / "v1",
            version="0.13.0",
            commit="3" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_a2, _ = _build_stage2_tarball(
            c_a / "v2",
            version="0.14.0",
            commit="4" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )
        log_a.write_text("", encoding="utf-8")
        assert (
            _run_installer(bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_a2)])[
                0
            ]
            == 0
        )
        sr_calls = [c["args"] for c in _read_calls(log_a) if c["tool"] == "systemd-run"]
        mig_sr = [a for a in sr_calls if "--prune-set-aside" not in a]
        prune_sr = [a for a in sr_calls if "--prune-set-aside" in a]
        assert len(mig_sr) == 1 and len(prune_sr) == 1
        mig_tstart = [a.split("=", 1)[1] for a in mig_sr[0] if a.startswith("TimeoutStartSec=")]
        prune_tstart = [a.split("=", 1)[1] for a in prune_sr[0] if a.startswith("TimeoutStartSec=")]
        assert mig_tstart and int(mig_tstart[0].rstrip("s")) > 900, mig_sr[0]
        assert prune_tstart and int(prune_tstart[0].rstrip("s")) > 120, prune_sr[0]
        assert not any(a.startswith("RuntimeMaxSec=") for a in mig_sr[0]), mig_sr[0]
        assert not any(a.startswith("RuntimeMaxSec=") for a in prune_sr[0]), prune_sr[0]

        # Part B: Timeout stops the transient unit, polls until inactive, clears switch record.
        c_b = tmp_path / "case_b"
        c_b.mkdir()
        root_b, data_b = _setup_station_root(c_b)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="l1-b")
        bin_b, log_b, state_b = _install_fake_tools(c_b, root=root_b)
        _init_station_env(bin_b, root_b)
        tb_b1, _ = _build_stage2_tarball(
            c_b / "v1",
            version="0.13.0",
            commit="5" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_b2, _ = _build_stage2_tarball(
            c_b / "v2",
            version="0.14.0",
            commit="6" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_b1),
                ],
            )[0]
            == 0
        )

        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["sleep_systemd_run"] = {"silvasonic-database-migrate-pre-switch": 5.0}
        st_b["unit_is_active_sequence"] = {
            "silvasonic-database-migrate-pre-switch": ["deactivating", "inactive"]
        }
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        log_b.write_text("", encoding="utf-8")

        inst_b = _load_module("silvasonic_install_l1_b", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_b}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(inst_b, "_DB_MIGRATE_TIMEOUT_S", 0.25)
        if hasattr(inst_b, "_TRANSIENT_STOP_POLL_S"):
            monkeypatch.setattr(inst_b, "_TRANSIENT_STOP_POLL_S", 0.02)
        rc_b = inst_b.main(["--root", str(root_b), "install", "--skip-models", str(tb_b2)])
        out_b = json.loads(capsys.readouterr().out)
        assert rc_b != 0 and out_b["ok"] is False, out_b

        calls_b = _read_calls(log_b)
        sr_b = [c["args"] for c in calls_b if c["tool"] == "systemd-run"]
        assert len(sr_b) == 1
        unit_b = next(a.split("=", 1)[1] for a in sr_b[0] if a.startswith("--unit="))
        sys_b = [c["args"] for c in calls_b if c["tool"] == "systemctl"]
        assert ["stop", unit_b] in sys_b, sys_b
        stop_i = sys_b.index(["stop", unit_b])
        is_act_after = [a for a in sys_b[stop_i + 1 :] if a == ["is-active", unit_b]]
        assert len(is_act_after) >= 2, sys_b
        assert out_b.get("transient_unit") == unit_b, out_b
        assert out_b.get("transient_unit_stopped") is True, out_b
        assert not (
            root_b / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()

        # Part C: If the transient unit cannot be stopped, switch-in-progress.json STAYS and
        # output names the running unit.
        c_c = tmp_path / "case_c"
        c_c.mkdir()
        root_c, data_c = _setup_station_root(c_c)
        db_c = data_c / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_c, schema_version=1, station_name="l1-c")
        bin_c, log_c, state_c = _install_fake_tools(c_c, root=root_c)
        _init_station_env(bin_c, root_c)
        tb_c1, _ = _build_stage2_tarball(
            c_c / "v1",
            version="0.13.0",
            commit="7" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_c2, _ = _build_stage2_tarball(
            c_c / "v2",
            version="0.14.0",
            commit="8" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_c,
                [
                    "--root",
                    str(root_c),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_c1),
                ],
            )[0]
            == 0
        )
        st_c = json.loads(state_c.read_text(encoding="utf-8"))
        st_c["sleep_systemd_run"] = {"silvasonic-database-migrate-pre-switch": 5.0}
        st_c["fail_stop_prefixes"] = ["silvasonic-database-migrate-pre-switch"]
        st_c["unit_is_active_sequence"] = {"silvasonic-database-migrate-pre-switch": ["active"]}
        state_c.write_text(json.dumps(st_c), encoding="utf-8")
        log_c.write_text("", encoding="utf-8")

        inst_c = _load_module("silvasonic_install_l1_c", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_c}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(inst_c, "_DB_MIGRATE_TIMEOUT_S", 0.2)
        if hasattr(inst_c, "_TRANSIENT_STOP_WAIT_S"):
            monkeypatch.setattr(inst_c, "_TRANSIENT_STOP_WAIT_S", 0.15)
        if hasattr(inst_c, "_TRANSIENT_STOP_POLL_S"):
            monkeypatch.setattr(inst_c, "_TRANSIENT_STOP_POLL_S", 0.02)
        rc_c = inst_c.main(["--root", str(root_c), "install", "--skip-models", str(tb_c2)])
        out_c = json.loads(capsys.readouterr().out)
        assert rc_c != 0 and out_c["ok"] is False, out_c
        sr_c = [c["args"] for c in _read_calls(log_c) if c["tool"] == "systemd-run"]
        unit_c = next(a.split("=", 1)[1] for a in sr_c[0] if a.startswith("--unit="))
        assert out_c.get("transient_unit_stopped") is False, out_c
        assert out_c.get("running_unit") == unit_c, out_c
        assert unit_c in out_c["error"], out_c
        assert (root_c / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json").is_file()

        # Part D: Client interruption (KeyboardInterrupt) stops the transient unit before reporting.
        c_d = tmp_path / "case_d"
        c_d.mkdir()
        root_d, data_d = _setup_station_root(c_d)
        db_d = data_d / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_d, schema_version=1, station_name="l1-d")
        bin_d, log_d, _ = _install_fake_tools(c_d, root=root_d)
        _init_station_env(bin_d, root_d)
        tb_d1, _ = _build_stage2_tarball(
            c_d / "v1",
            version="0.13.0",
            commit="9" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_d2, _ = _build_stage2_tarball(
            c_d / "v2",
            version="0.14.0",
            commit="a" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_d,
                [
                    "--root",
                    str(root_d),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_d1),
                ],
            )[0]
            == 0
        )
        log_d.write_text("", encoding="utf-8")

        inst_d = _load_module("silvasonic_install_l1_d", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_d}:{os.environ.get('PATH', '')}")
        orig_run_tool = inst_d._run_tool
        captured_unit: dict[str, str] = {}

        def _interrupt_sr(cmd: list[str], *a: Any, **kw: Any) -> Any:
            if cmd and cmd[0] == "systemd-run":
                captured_unit["name"] = next(
                    tok.split("=", 1)[1] for tok in cmd if tok.startswith("--unit=")
                )
                raise KeyboardInterrupt("simulated client interrupt")
            return orig_run_tool(cmd, *a, **kw)

        monkeypatch.setattr(inst_d, "_run_tool", _interrupt_sr)
        rc_d = inst_d.main(["--root", str(root_d), "install", "--skip-models", str(tb_d2)])
        out_d = json.loads(capsys.readouterr().out)
        assert rc_d != 0 and out_d["ok"] is False, out_d
        unit_d = captured_unit["name"]
        sys_d = [c["args"] for c in _read_calls(log_d) if c["tool"] == "systemctl"]
        assert ["stop", unit_d] in sys_d, sys_d
        assert ["is-active", unit_d] in sys_d, sys_d
        assert not (
            root_d / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()

    def test_l2_restore_clears_hold_and_auto_rollback_keeps_hold(self, tmp_path: Path) -> None:
        """L2: --restore-database clears hold and names both; auto rollback keeps hold."""
        # Part A: rollback --keep-database followed by rollback --restore-database clears hold,
        # sets aside the kept DB, restores backup, and names both hold_cleared and set_aside_path.
        c_a = tmp_path / "case_a"
        c_a.mkdir()
        root_a, data_a = _setup_station_root(c_a)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="l2-a-v1")
        bin_a, _, _ = _install_fake_tools(c_a, root=root_a)
        _init_station_env(bin_a, root_a)

        tb_a1, rel_a1 = _build_stage2_tarball(
            c_a / "v1",
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_a2, _ = _build_stage2_tarball(
            c_a / "v2",
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_a, ["--root", str(root_a), "install", "--skip-models", str(tb_a2)])[
                0
            ]
            == 0
        )
        conn_a = sqlite3.connect(db_a)
        try:
            conn_a.execute("INSERT INTO stations (id, name) VALUES (2, 'kept-then-restored')")
            conn_a.commit()
        finally:
            conn_a.close()

        rc_keep, out_keep = _run_installer(
            bin_a, ["--root", str(root_a), "rollback", "--keep-database"]
        )
        assert rc_keep == 0, out_keep
        assert out_keep["current"] == rel_a1
        assert _read_db_summary(db_a)[0] == 2

        proc_rest = _run_installer_raw(
            bin_a, ["--root", str(root_a), "rollback", "--restore-database"]
        )
        assert proc_rest.returncode == 0, f"{proc_rest.stdout}\n{proc_rest.stderr}"
        out_rest = json.loads(proc_rest.stdout)
        assert out_rest["ok"] is True
        assert out_rest["database_restored"] is True
        assert out_rest["stage2_services_started"] is True
        assert out_rest.get("hold_cleared") is True, out_rest
        assert out_rest["database_rollback"].get("hold_cleared") is True, out_rest
        sa_path_str = out_rest.get("set_aside_path") or out_rest["database_rollback"].get(
            "set_aside_path"
        )
        assert sa_path_str and Path(sa_path_str).is_file(), out_rest
        assert out_rest.get("set_aside_path") == sa_path_str, out_rest
        assert (2, "kept-then-restored") in _read_db_summary(Path(sa_path_str))[2]
        assert "hold" in proc_rest.stderr.lower(), proc_rest.stderr
        assert _read_db_summary(db_a)[0] == 1
        jdoc_a = json.loads(db_a.with_name("migration-journal.json").read_text(encoding="utf-8"))
        cand_a = [
            e for e in jdoc_a["entries"] if e["kind"] == "migration" and e["to_version"] == 2
        ][-1]
        assert cand_a.get("hold") is False, jdoc_a
        assert any(
            e["kind"] == "restore" and e["spends_seq"] == cand_a["seq"] for e in jdoc_a["entries"]
        )

        # Part B: Automatic rollback NEVER clears an existing hold.
        c_b = tmp_path / "case_b"
        c_b.mkdir()
        root_b, data_b = _setup_station_root(c_b)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="l2-b-v1")
        rec1 = "silvasonic-recorder@0869-0389-00000001.service"
        bin_b, _, state_b = _install_fake_tools(c_b, root=root_b, active_units=[rec1])
        _init_station_env(bin_b, root_b)

        tb_b1, rel_b1 = _build_stage2_tarball(
            c_b / "v1",
            version="0.13.0",
            commit="3" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_b2, _ = _build_stage2_tarball(
            c_b / "v2",
            version="0.14.0",
            commit="4" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        tb_b2_bad, _ = _build_stage2_tarball(
            c_b / "v2_bad",
            version="0.14.1",
            commit="5" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    "--check-timeout",
                    "3",
                    str(tb_b1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--check-timeout",
                    "3",
                    str(tb_b2),
                ],
            )[0]
            == 0
        )
        conn_b = sqlite3.connect(db_b)
        try:
            conn_b.execute("INSERT INTO stations (id, name) VALUES (2, 'auto-must-not-touch')")
            conn_b.commit()
        finally:
            conn_b.close()
        assert (
            _run_installer(
                bin_b,
                ["--root", str(root_b), "rollback", "--keep-database", "--check-timeout", "3"],
            )[0]
            == 0
        )

        # Now install v2_bad which fails Recorder check -> automatic rollback back to rel_b1.
        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["fail_modes"][rec1] = "wrong_version"
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        rc_auto, out_auto = _run_installer(
            bin_b,
            [
                "--root",
                str(root_b),
                "install",
                "--skip-models",
                "--check-timeout",
                "0.5",
                str(tb_b2_bad),
            ],
        )
        assert rc_auto == 5, out_auto
        assert out_auto["rolled_back"] is True, out_auto
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b1
        assert out_auto["database_restored"] is False, out_auto
        assert out_auto["stage2_services_started"] is False, out_auto
        assert out_auto.get("database_hold") is True, out_auto
        assert out_auto.get("database_rollback_error") is None, out_auto
        jdoc_b = json.loads(db_b.with_name("migration-journal.json").read_text(encoding="utf-8"))
        cand_b = [
            e for e in jdoc_b["entries"] if e["kind"] == "migration" and e["to_version"] == 2
        ][-1]
        assert cand_b.get("hold") is True, jdoc_b
        ver_b, _, rows_b = _read_db_summary(db_b)
        assert ver_b == 2 and (2, "auto-must-not-touch") in rows_b
        assert list(db_b.parent.glob("silvasonic.db.rollback-*")) == []

    def test_l2_preflight_refuses_spent_or_missing_backup_before_systemctl(
        self, tmp_path: Path
    ) -> None:
        """L2: preflight refuses spent candidate or missing backup before first systemctl call."""
        # Part C: Preflight refuses a SPENT candidate before the first systemctl call.
        c_c = tmp_path / "case_c"
        c_c.mkdir()
        root_c, data_c = _setup_station_root(c_c)
        db_c = data_c / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_c, schema_version=1, station_name="l2-c-v1")
        bin_c, log_c, _ = _install_fake_tools(c_c, root=root_c)
        _init_station_env(bin_c, root_c)
        tb_c1, _ = _build_stage2_tarball(
            c_c / "v1",
            version="0.13.0",
            commit="6" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_c2, rel_c2 = _build_stage2_tarball(
            c_c / "v2",
            version="0.14.0",
            commit="7" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_c,
                [
                    "--root",
                    str(root_c),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_c1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_c, ["--root", str(root_c), "install", "--skip-models", str(tb_c2)])[
                0
            ]
            == 0
        )
        # Append a restore entry spending the v2 candidate while DB stays at v2.
        jp_c = db_c.with_name("migration-journal.json")
        jdoc_c = json.loads(jp_c.read_text(encoding="utf-8"))
        cand_c = [
            e for e in jdoc_c["entries"] if e["kind"] == "migration" and e["to_version"] == 2
        ][-1]
        jdoc_c["entries"].append(
            {
                "seq": cand_c["seq"] + 1,
                "kind": "restore",
                "spends_seq": cand_c["seq"],
                "from_version": 2,
                "to_version": 1,
                "backup": cand_c["backup"],
                "set_aside": "silvasonic.db.rollback-20261201T000000Z",
                "recorded_at": "2026-12-20T00:00:00Z",
                "applied_at": "2026-12-20T00:00:01Z",
            }
        )
        jp_c.write_text(json.dumps(jdoc_c, indent=2) + "\n", encoding="utf-8")
        lock_c = root_c / "run" / "silvasonic-install.lock"
        if lock_c.exists():
            lock_c.unlink()
        digest_c = _tree_digest(root_c)
        log_c.write_text("", encoding="utf-8")

        rc_spent, out_spent = _run_installer(
            bin_c, ["--root", str(root_c), "rollback", "--restore-database"]
        )
        assert rc_spent == 3, out_spent
        assert out_spent["ok"] is False
        assert "spent" in out_spent["error"].lower(), out_spent
        assert "--keep-database" in out_spent["error"], out_spent
        assert _tree_digest(root_c) == digest_c
        assert not lock_c.exists()
        assert (root_c / "opt" / "silvasonic" / "current").resolve().name == rel_c2
        assert not [c for c in _read_calls(log_c) if c["tool"] == "systemctl"]

        # Part D: Preflight refuses a MISSING backup before the first systemctl call.
        c_d = tmp_path / "case_d"
        c_d.mkdir()
        root_d, data_d = _setup_station_root(c_d)
        db_d = data_d / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_d, schema_version=1, station_name="l2-d-v1")
        bin_d, log_d, _ = _install_fake_tools(c_d, root=root_d)
        _init_station_env(bin_d, root_d)
        tb_d1, _ = _build_stage2_tarball(
            c_d / "v1",
            version="0.13.0",
            commit="8" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_d2, rel_d2 = _build_stage2_tarball(
            c_d / "v2",
            version="0.14.0",
            commit="9" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_d,
                [
                    "--root",
                    str(root_d),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_d1),
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(bin_d, ["--root", str(root_d), "install", "--skip-models", str(tb_d2)])[
                0
            ]
            == 0
        )
        for bp in db_d.parent.glob("silvasonic.db.pre-migration-*"):
            bp.unlink()
        lock_d = root_d / "run" / "silvasonic-install.lock"
        if lock_d.exists():
            lock_d.unlink()
        digest_d = _tree_digest(root_d)
        log_d.write_text("", encoding="utf-8")

        rc_miss, out_miss = _run_installer(
            bin_d, ["--root", str(root_d), "rollback", "--restore-database"]
        )
        assert rc_miss == 3, out_miss
        assert out_miss["ok"] is False
        assert "missing" in out_miss["error"].lower(), out_miss
        assert "--keep-database" in out_miss["error"], out_miss
        assert _tree_digest(root_d) == digest_d
        assert not lock_d.exists()
        assert (root_d / "opt" / "silvasonic" / "current").resolve().name == rel_d2
        assert not [c for c in _read_calls(log_d) if c["tool"] == "systemctl"]

    def test_timed_out_committed_migration_recovers_legacy_previous(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A timed-out, committed migration recovers a previous release without the recover unit."""
        root, data = _setup_station_root(tmp_path)
        db = data / "database" / "silvasonic.db"
        _create_station_sqlite_db(db, schema_version=1, station_name="probe")
        bin_dir, log, state = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb1, rel1 = _build_stage2_tarball(
            tmp_path / "v1",
            version="0.13.0",
            commit="5" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-database-recover.service"},
        )
        tb2, _ = _build_stage2_tarball(
            tmp_path / "v2",
            version="0.14.0",
            commit="6" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        rc1, out1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--containers-stopped", str(tb1)],
        )
        assert rc1 == 0, out1
        st = json.loads(state.read_text(encoding="utf-8"))
        st["post_exec_sleep_systemd_run"] = {
            "silvasonic-database-migrate-pre-switch": _COMMIT_THEN_HANG_SLEEP_S
        }
        state.write_text(json.dumps(st), encoding="utf-8")
        log.write_text("", encoding="utf-8")

        inst = _load_module("silvasonic_install_legacy_timeout", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(inst, "_DB_MIGRATE_TIMEOUT_S", _COMMIT_THEN_HANG_TIMEOUT_S)
        monkeypatch.setattr(inst, "_TRANSIENT_STOP_POLL_S", 0.02)
        rc = inst.main(["--root", str(root), "install", "--skip-models", str(tb2)])
        out = json.loads(capsys.readouterr().out)
        assert rc != 0 and out["ok"] is False
        assert out.get("migration_committed") is True, out
        assert out.get("database_restored") is True, out
        assert _read_db_summary(db)[0] == 1
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel1
        assert not (
            root / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()
        sys_calls = [c["args"] for c in _read_calls(log) if c["tool"] == "systemctl"]
        assert ["restart", "silvasonic.target"] in sys_calls, sys_calls

    def test_r4_l2_timed_out_migration_that_already_committed_reports_and_recovers_old_release(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review 1 L2: timeout after commit reports committed schema and recovers old release."""
        # Case A: Migration commits v1->v2 and then hangs past timeout -> installer stops unit,
        # detects committed schema 2, restores v1 via old release's recover chain, and restarts
        # old Stage 2 cleanly.
        c_a = tmp_path / "committed_recovers"
        c_a.mkdir()
        root_a, data_a = _setup_station_root(c_a)
        db_a = data_a / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_a, schema_version=1, station_name="r4-l2-a")
        bin_a, log_a, state_a = _install_fake_tools(c_a, root=root_a)
        _init_station_env(bin_a, root_a)
        tb_a1, rel_a1 = _build_stage2_tarball(
            c_a / "v1",
            version="0.13.0",
            commit="1" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_a2, _ = _build_stage2_tarball(
            c_a / "v2",
            version="0.14.0",
            commit="2" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_a,
                [
                    "--root",
                    str(root_a),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_a1),
                ],
            )[0]
            == 0
        )

        st_a = json.loads(state_a.read_text(encoding="utf-8"))
        st_a["post_exec_sleep_systemd_run"] = {
            "silvasonic-database-migrate-pre-switch": _COMMIT_THEN_HANG_SLEEP_S
        }
        state_a.write_text(json.dumps(st_a), encoding="utf-8")
        log_a.write_text("", encoding="utf-8")

        inst_a = _load_module("silvasonic_install_r4_l2_a", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_a}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(inst_a, "_DB_MIGRATE_TIMEOUT_S", _COMMIT_THEN_HANG_TIMEOUT_S)
        monkeypatch.setattr(inst_a, "_TRANSIENT_STOP_POLL_S", 0.02)
        rc_a = inst_a.main(["--root", str(root_a), "install", "--skip-models", str(tb_a2)])
        out_a = json.loads(capsys.readouterr().out)
        assert rc_a != 0 and out_a["ok"] is False, out_a
        assert out_a.get("migration_committed") is True, out_a
        assert out_a.get("committed_schema_version") == 2, out_a
        assert out_a.get("database_restored") is True, out_a
        assert "2" in out_a["error"], out_a
        assert (root_a / "opt" / "silvasonic" / "current").resolve().name == rel_a1
        assert _read_db_summary(db_a)[0] == 1
        assert not (
            root_a / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json"
        ).exists()
        sys_a = [c["args"] for c in _read_calls(log_a) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_a, sys_a
        assert ["restart", "silvasonic-database-recover.service"] in sys_a, sys_a
        assert ["restart", "silvasonic-database-migrate.service"] in sys_a, sys_a
        assert ["restart", "silvasonic.target"] in sys_a, sys_a

        # Case B: Migration commits v1->v2 but backup vanished before timeout -> recover fails,
        # silvasonic.target stays stopped, switch-in-progress.json stays, and output names both.
        c_b = tmp_path / "committed_recover_fails"
        c_b.mkdir()
        root_b, data_b = _setup_station_root(c_b)
        db_b = data_b / "database" / "silvasonic.db"
        _create_station_sqlite_db(db_b, schema_version=1, station_name="r4-l2-b")
        bin_b, log_b, state_b = _install_fake_tools(c_b, root=root_b)
        _init_station_env(bin_b, root_b)
        tb_b1, rel_b1 = _build_stage2_tarball(
            c_b / "v1",
            version="0.13.0",
            commit="3" * 40,
            min_schema_version=1,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=1),
        )
        tb_b2, _ = _build_stage2_tarball(
            c_b / "v2",
            version="0.14.0",
            commit="4" * 40,
            min_schema_version=2,
            venv_python_bytes=_make_migrating_venv_python_bytes(target_schema_version=2),
        )
        assert (
            _run_installer(
                bin_b,
                [
                    "--root",
                    str(root_b),
                    "install",
                    "--skip-models",
                    "--containers-stopped",
                    str(tb_b1),
                ],
            )[0]
            == 0
        )

        st_b = json.loads(state_b.read_text(encoding="utf-8"))
        st_b["post_exec_unlink_backups"] = True
        st_b["post_exec_sleep_systemd_run"] = {
            "silvasonic-database-migrate-pre-switch": _COMMIT_THEN_HANG_SLEEP_S
        }
        state_b.write_text(json.dumps(st_b), encoding="utf-8")
        log_b.write_text("", encoding="utf-8")

        inst_b = _load_module("silvasonic_install_r4_l2_b", _INSTALL_SCRIPT)
        monkeypatch.setenv("PATH", f"{bin_b}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(inst_b, "_DB_MIGRATE_TIMEOUT_S", _COMMIT_THEN_HANG_TIMEOUT_S)
        monkeypatch.setattr(inst_b, "_TRANSIENT_STOP_POLL_S", 0.02)
        rc_b = inst_b.main(["--root", str(root_b), "install", "--skip-models", str(tb_b2)])
        out_b = json.loads(capsys.readouterr().out)
        assert rc_b != 0 and out_b["ok"] is False, out_b
        assert out_b.get("migration_committed") is True, out_b
        assert out_b.get("committed_schema_version") == 2, out_b
        assert out_b.get("database_restored") is False, out_b
        assert out_b.get("database_recovery_error"), out_b
        assert (root_b / "opt" / "silvasonic" / "current").resolve().name == rel_b1
        assert _read_db_summary(db_b)[0] == 2
        assert (root_b / "var" / "lib" / "silvasonic-install" / "switch-in-progress.json").is_file()
        sys_b = [c["args"] for c in _read_calls(log_b) if c["tool"] == "systemctl"]
        assert ["stop", "silvasonic.target"] in sys_b, sys_b
        stop_idx = sys_b.index(["stop", "silvasonic.target"])
        assert ["restart", "silvasonic.target"] not in sys_b[stop_idx + 1 :], sys_b


@pytest.mark.unit
class TestAdr0056P3UserDirectoriesMountsAndOptionalEnv:
    """ADR-0056 P3 (R1, R3, R4, R5, R8): sysusers/tmpfiles, optional station.env, and mounts."""

    def test_r3_read_station_env_optional_file_operator_only_and_both_keys(
        self, tmp_path: Path
    ) -> None:
        """R3: read_station_env accepts no file, operator-only file, and both path keys."""
        inst = _load_module("silvasonic_install_p3_r3", _INSTALL_SCRIPT)

        # 1. Absent station.env -> built-in ADR-0042 defaults.
        r_none = tmp_path / "root-none"
        r_none.mkdir()
        env_none = inst.read_station_env(r_none)
        assert env_none.data_root == "/var/lib/silvasonic"
        assert env_none.runtime_path == "/run/silvasonic"

        # 2. File holding only operator keys -> built-in defaults, file untouched.
        r_op = tmp_path / "root-op"
        env_file = r_op / "etc" / "silvasonic" / "station.env"
        env_file.parent.mkdir(parents=True)
        op_content = (
            "SILVASONIC_API_WRITES_ENABLED=true\nSILVASONIC_ARCHIVE_BUDGET_BYTES=10737418240\n"
        )
        env_file.write_text(op_content, encoding="utf-8")
        env_op = inst.read_station_env(r_op)
        assert env_op.data_root == "/var/lib/silvasonic"
        assert env_op.runtime_path == "/run/silvasonic"

        # 3. File holding both path keys plus an operator key -> parsed & validated.
        r_both = tmp_path / "root-both"
        both_file = r_both / "etc" / "silvasonic" / "station.env"
        both_file.parent.mkdir(parents=True)
        both_file.write_text(
            "SILVASONIC_DATA_ROOT=/srv/silvasonic-alt\n"
            "SILVASONIC_RUNTIME_PATH=/run/silvasonic-alt\n"
            "SILVASONIC_API_WRITES_ENABLED=true\n",
            encoding="utf-8",
        )
        env_both = inst.read_station_env(r_both)
        assert env_both.data_root == "/srv/silvasonic-alt"
        assert env_both.runtime_path == "/run/silvasonic-alt"

        # 4. Present but invalid path key still raises EXIT_PRECONDITION.
        r_bad = tmp_path / "root-bad"
        bad_file = r_bad / "etc" / "silvasonic" / "station.env"
        bad_file.parent.mkdir(parents=True)
        bad_file.write_text("SILVASONIC_DATA_ROOT=relative/path\n", encoding="utf-8")
        with pytest.raises(inst.InstallerError) as exc_info:
            inst.read_station_env(r_bad)
        assert exc_info.value.code == inst.EXIT_PRECONDITION

    def test_r8_empty_root_without_gateway_env_refuses_before_writing_anything(
        self, tmp_path: Path
    ) -> None:
        """R8: Stage 2 install on bare root without gateway.env refuses with zero changes."""
        root = tmp_path / "bare-root"
        root.mkdir()
        _write_meminfo(root, 4096)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        before_tree = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        after_tree = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

        assert code == 3, out
        assert out["ok"] is False
        assert "gateway.env" in out["error"].lower(), out
        assert after_tree == before_tree, f"root mutated on refusal: {after_tree} vs {before_tree}"
        assert _read_calls(log_file) == []

    def test_r4_standard_host_writes_no_station_dropins_and_deviating_writes_mounts(
        self, tmp_path: Path
    ) -> None:
        """R4 & ADR-0056 §2.6: standard host gets no 10-silvasonic-station.conf; deviating does."""
        inst = _load_module("silvasonic_install_p3_r4", _INSTALL_SCRIPT)
        std_env = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")
        std_owner = inst.OwnerInfo(uid=450, gid=450, user="silvasonic", group="silvasonic")
        dev_env = inst.StationEnv(
            data_root="/srv/silvasonic-alt", runtime_path="/run/silvasonic-alt"
        )
        dev_owner = inst.OwnerInfo(uid=2042, gid=2042, user="station_alt", group="station_alt")

        source_files: dict[str, bytes] = {}
        for rel_dir in (
            "deploy/native/systemd",
            "deploy/native/udev",
            "deploy/native/tmpfiles",
            "deploy/native/sysusers",
            "deploy/native/stage2/systemd",
            "deploy/native/stage2/caddy",
            "deploy/native/stage2/caddy/caddy.service.d",
            "deploy/native/stage2/journald",
        ):
            src_dir = _ROOT / rel_dir
            if src_dir.is_dir():
                for src in sorted(src_dir.iterdir()):
                    if src.is_file():
                        source_files[f"{rel_dir}/{src.name}"] = src.read_bytes()

        # Standard host: zero 10-silvasonic-station.conf drop-ins, verbatim tmpfiles + sysusers.
        std_desired = inst._desired_host_files_from_mapping(
            source_files,
            std_env,
            std_owner,
            stage2=True,
            caddy_version=(2, 6, 2),
        )
        assert not any(rel.endswith("/10-silvasonic-station.conf") for rel in std_desired), sorted(
            rel for rel in std_desired if "10-silvasonic-station" in rel
        )
        assert "etc/sysusers.d/silvasonic.conf" in std_desired
        assert (
            std_desired["etc/tmpfiles.d/silvasonic.conf"]
            == source_files["deploy/native/tmpfiles/silvasonic.conf"]
        )

        # Deviating host: drop-ins add RequiresMountsFor=/srv/silvasonic-alt and rendered tmpfiles
        # rewrites both /var/lib/silvasonic and /run/silvasonic lines (zero default-path lines).
        dev_desired = inst._desired_host_files_from_mapping(
            source_files,
            dev_env,
            dev_owner,
            stage2=True,
            caddy_version=(2, 6, 2),
        )
        tmpfiles_rendered = dev_desired["etc/tmpfiles.d/silvasonic.conf"].decode("utf-8")
        non_comment = [
            ln.strip()
            for ln in tmpfiles_rendered.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert not any(
            ln.split()[1] in ("/var/lib/silvasonic", "/run/silvasonic")
            or ln.split()[1].startswith(("/var/lib/silvasonic/", "/run/silvasonic/"))
            for ln in non_comment
        ), non_comment
        assert "d /srv/silvasonic-alt :0755 :station_alt :station_alt -" in non_comment
        assert "d /srv/silvasonic-alt/network-helper :0700 :root :root -" in non_comment
        assert "d /run/silvasonic-alt 0755 station_alt station_alt -" in non_comment

        for unit_name in (
            "silvasonic-recorder@.service",
            "silvasonic-database-recover.service",
            "silvasonic-database-migrate.service",
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
            "silvasonic-network-helper.service",
        ):
            dropin_rel = f"etc/systemd/system/{unit_name}.d/10-silvasonic-station.conf"
            assert dropin_rel in dev_desired, f"missing deviating drop-in {dropin_rel}"
            parsed = _parse_unit_text(dev_desired[dropin_rel].decode("utf-8"))
            assert "/srv/silvasonic-alt" in parsed["Unit"].get("RequiresMountsFor", []), (
                f"{dropin_rel} must declare [Unit] RequiresMountsFor=/srv/silvasonic-alt"
            )

    def test_r1_r5_empty_root_bootstraps_via_sysusers_tmpfiles_and_pre_p3_rollback_cleans_sysusers(
        self, tmp_path: Path
    ) -> None:
        """R1 & R5: bare root with gateway.env only installs via sysusers+tmpfiles; rollback."""
        root = tmp_path / "empty-root"
        root.mkdir()
        _write_meminfo(root, 4096)
        gw_env = root / "etc" / "silvasonic" / "gateway.env"
        gw_env.parent.mkdir(parents=True)
        gw_env.write_text(
            "SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$fakehash\n",
            encoding="utf-8",
        )
        gw_env.chmod(0o600)

        # Pre-seed a fake systemd-sysusers and directory-creating systemd-tmpfiles in bin_dir.
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        sysusers_tool = bin_dir / "systemd-sysusers"
        sysusers_tool.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(log_file)!r}).open('a', encoding='utf-8').write("
            "json.dumps({'tool': 'systemd-sysusers', 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        sysusers_tool.chmod(0o755)
        tmpfiles_tool = bin_dir / "systemd-tmpfiles"
        tmpfiles_tool.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"root = Path({str(root)!r})\n"
            f"Path({str(log_file)!r}).open('a', encoding='utf-8').write("
            "json.dumps({'tool': 'systemd-tmpfiles', 'args': sys.argv[1:]}) + '\\n')\n"
            "for arg in sys.argv[1:]:\n"
            "    if arg.startswith('-'):\n"
            "        continue\n"
            "    p = Path(arg)\n"
            "    if p.is_file():\n"
            "        for raw in p.read_text(encoding='utf-8').splitlines():\n"
            "            s = raw.strip()\n"
            "            if not s or s.startswith('#'):\n"
            "                continue\n"
            "            parts = s.split()\n"
            "            if parts[0] == 'd' and len(parts) >= 5:\n"
            "                target = root / parts[1].lstrip('/')\n"
            "                existed = target.exists()\n"
            "                target.mkdir(parents=True, exist_ok=True)\n"
            "                mode_str = parts[2]\n"
            "                if mode_str.startswith(':'):\n"
            "                    if not existed:\n"
            "                        os.chmod(target, int(mode_str[1:], 8))\n"
            "                elif mode_str != '-':\n"
            "                    os.chmod(target, int(mode_str, 8))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        tmpfiles_tool.chmod(0o755)

        tb_p3, rel_p3 = _build_stage2_tarball(
            tmp_path / "p3",
            version="0.14.0",
            commit="a" * 40,
            stage=2,
            extra_files={
                "deploy/native/sysusers/silvasonic.conf": (
                    (_NATIVE_DIR / "sysusers" / "silvasonic.conf").read_bytes(),
                    False,
                ),
            },
        )
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_p3)]
        )
        assert code == 0, out
        assert out["release_id"] == rel_p3
        assert (root / "etc" / "sysusers.d" / "silvasonic.conf").is_file()
        assert not (root / "etc" / "silvasonic" / "station.env").exists()
        for sub in (
            "recorder",
            "config",
            "config/recorder",
            "database",
            "models",
            "controller",
            "processor",
            "birdnet",
            "bats",
            "network-helper",
        ):
            assert (root / "var" / "lib" / "silvasonic" / sub).is_dir(), sub
        calls = _read_calls(log_file)
        tools_called = [c["tool"] for c in calls]
        assert "systemd-sysusers" in tools_called, calls
        assert "systemd-tmpfiles" in tools_called, calls
        assert tools_called.index("systemd-sysusers") < tools_called.index("runuser"), calls
        assert tools_called.index("systemd-tmpfiles") < tools_called.index("runuser"), calls

    def test_p3_review1_l2_deviating_missing_data_root_refuses_without_creating(
        self, tmp_path: Path
    ) -> None:
        """Review-1 L2: a deviating station.env naming a missing data root must refuse (exit 3)."""
        for stage in (2, 1):
            case_dir = tmp_path / f"stage-{stage}"
            case_dir.mkdir()
            root = case_dir / "root"
            root.mkdir()
            (root / "proc").mkdir()
            (root / "proc" / "meminfo").write_text(
                "MemTotal:        4096000 kB\n", encoding="utf-8"
            )
            (root / "etc" / "silvasonic").mkdir(parents=True)
            if stage == 2:
                gw_env = root / "etc" / "silvasonic" / "gateway.env"
                gw_env.write_text(
                    "SILVASONIC_GATEWAY_USER=admin\n"
                    "SILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$fakehash\n",
                    encoding="utf-8",
                )
                gw_env.chmod(0o600)
            station_env = root / "etc" / "silvasonic" / "station.env"
            station_env.write_text(
                "SILVASONIC_DATA_ROOT=/srv/typo-root\nSILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
                encoding="utf-8",
            )
            station_env.chmod(0o640)

            bin_dir, log_file, _ = _install_fake_tools(case_dir, root=root)
            tb, _ = _build_stage2_tarball(
                case_dir / "tb",
                version="0.14.0",
                commit="4" * 40,
                stage=stage,
            )

            for dry_args in (["--dry-run"], []):
                log_file.write_text("", encoding="utf-8")
                code, out = _run_installer(
                    bin_dir,
                    ["--root", str(root), *dry_args, "install", "--skip-models", str(tb)],
                )
                assert code == 3, (stage, dry_args, code, out)
                assert out["ok"] is False, (stage, dry_args, out)
                assert "does not exist" in out["error"].lower(), (stage, dry_args, out)
                assert not (root / "srv" / "typo-root").exists(), (stage, dry_args)
                assert not (root / "var" / "lib" / "silvasonic").exists(), (stage, dry_args)
                tools_called = [c["tool"] for c in _read_calls(log_file)]
                assert "systemd-sysusers" not in tools_called, (stage, dry_args, tools_called)
                assert "systemd-tmpfiles" not in tools_called, (stage, dry_args, tools_called)

    def test_r5_rollback_to_pre_p3_removes_sysusers_preserves_station_env_and_lets_old_run(
        self, tmp_path: Path
    ) -> None:
        """R5 / Review-1 M1: rollback to real 156a7291 pre-P3 release and run its own installer."""
        pre_p3_commit = "156a7291010b6090fb6b9cfc8bbd3ab18d0bafa1"
        ls_proc = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", pre_p3_commit, "--", "deploy/native/"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ls_proc.returncode == 0, (
            f"pre-P3 commit {pre_p3_commit} missing locally: {ls_proc.stderr.strip()}"
        )
        pre_native_files: dict[str, tuple[bytes, bool]] = {}
        for rel in sorted(ls_proc.stdout.splitlines()):
            if not rel or rel.endswith("README.md") or rel.endswith("migrate_station.py"):
                continue
            show_proc = subprocess.run(
                ["git", "show", f"{pre_p3_commit}:{rel}"],
                cwd=_ROOT,
                capture_output=True,
                check=True,
            )
            is_exec = rel.endswith(".py")
            pre_native_files[rel] = (show_proc.stdout, is_exec)

        assert "deploy/native/sysusers/silvasonic.conf" not in pre_native_files
        assert (
            b"EnvironmentFile=/etc/silvasonic/station.env"
            in pre_native_files["deploy/native/stage2/systemd/silvasonic-database-migrate.service"][
                0
            ]
        )
        assert (
            b"StateDirectory=silvasonic/network-helper"
            in pre_native_files["deploy/native/stage2/systemd/silvasonic-network-helper.service"][0]
        )

        root, data_dir = _setup_station_root(tmp_path)
        gw_env = root / "etc" / "silvasonic" / "gateway.env"
        gw_env.parent.mkdir(parents=True, exist_ok=True)
        gw_env.write_text(
            "SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH=$2a$14$fakehash\n",
            encoding="utf-8",
        )
        gw_env.chmod(0o600)
        station_env = root / "etc" / "silvasonic" / "station.env"
        orig_env_text = (
            "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
            "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
            "SILVASONIC_API_WRITES_ENABLED=true\n"
        )
        station_env.write_text(orig_env_text, encoding="utf-8")
        station_env.chmod(0o640)

        bin_dir, _log_file, _ = _install_fake_tools(tmp_path, root=root)

        # Stage the REAL 156a7291 installer and sibling helpers outside the root.
        pre_stage = tmp_path / "pre-stage"
        pre_stage.mkdir()
        for helper in ("install.py", "ram_dropin.py", "recorder_check.py"):
            dst = pre_stage / helper
            dst.write_bytes(pre_native_files[f"deploy/native/{helper}"][0])
            dst.chmod(0o755 if helper == "install.py" else 0o644)
        pre_install_script = pre_stage / "install.py"

        # Build two real pre-P3 bundles (all deploy/native/** from 156a7291, no sysusers.d).
        tb_pre1, rel_pre1 = _build_stage2_tarball(
            tmp_path / "pre_p3_1",
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            exclude_paths={"deploy/native/sysusers/silvasonic.conf"},
            extra_files=pre_native_files,
        )
        pre2_files = dict(pre_native_files)
        pre2_files["deploy/native/stage2/journald/60-pre-p3-extra.conf"] = (
            b"[Journal]\nRateLimitIntervalSec=30s\n",
            False,
        )
        tb_pre2, rel_pre2 = _build_stage2_tarball(
            tmp_path / "pre_p3_2",
            version="0.13.1",
            commit="3" * 40,
            stage=2,
            exclude_paths={"deploy/native/sysusers/silvasonic.conf"},
            extra_files=pre2_files,
        )
        tb_p3, rel_p3 = _build_stage2_tarball(
            tmp_path / "p3",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
        )

        # 1. Install real pre-P3 release 1 using real 156a7291 install.py.
        code_pre1, out_pre1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb_pre1)],
            script=pre_install_script,
        )
        assert code_pre1 == 0 and out_pre1["release_id"] == rel_pre1, out_pre1
        assert not (root / "etc" / "sysusers.d" / "silvasonic.conf").exists()

        # 2. Upgrade to P3 using HEAD install.py.
        code_up, out_up = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_p3)]
        )
        assert code_up == 0 and out_up["release_id"] == rel_p3, out_up
        assert (root / "etc" / "sysusers.d" / "silvasonic.conf").is_file()
        assert "EnvironmentFile=-/etc/silvasonic/station.env" in (
            root / "etc" / "systemd" / "system" / "silvasonic-database-migrate.service"
        ).read_text(encoding="utf-8")
        assert station_env.read_text(encoding="utf-8") == orig_env_text

        # 3. Roll back to pre-P3 release 1 -> sysusers.d removed, real pre-P3 units restored.
        code_rb, out_rb = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert code_rb == 0 and out_rb["current"] == rel_pre1, out_rb
        assert not (root / "etc" / "sysusers.d" / "silvasonic.conf").exists()
        assert "/var/lib/silvasonic" not in (
            root / "etc" / "tmpfiles.d" / "silvasonic.conf"
        ).read_text(encoding="utf-8")
        assert "EnvironmentFile=/etc/silvasonic/station.env" in (
            root / "etc" / "systemd" / "system" / "silvasonic-database-migrate.service"
        ).read_text(encoding="utf-8")
        assert "StateDirectory=silvasonic/network-helper" in (
            root / "etc" / "systemd" / "system" / "silvasonic-network-helper.service"
        ).read_text(encoding="utf-8")
        assert station_env.read_text(encoding="utf-8") == orig_env_text

        # 4. Run the rolled-back release's OWN 156a7291 install.py to install pre-P3 release 2.
        rolled_back_installer = (
            root / "opt" / "silvasonic" / "current" / "deploy" / "native" / "install.py"
        )
        assert rolled_back_installer.is_file()
        code_pre2, out_pre2 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb_pre2)],
            script=rolled_back_installer,
        )
        assert code_pre2 == 0 and out_pre2["release_id"] == rel_pre2, out_pre2
        assert not (root / "etc" / "sysusers.d" / "silvasonic.conf").exists()
        assert (root / "etc" / "systemd" / "journald.conf.d" / "60-pre-p3-extra.conf").is_file()
        assert station_env.read_text(encoding="utf-8") == orig_env_text

        # 5. Re-upgrade from pre-P3 release 2 back to P3 with HEAD install.py.
        code_up2, out_up2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_p3)]
        )
        assert code_up2 == 0 and out_up2["release_id"] == rel_p3, out_up2
        assert (root / "etc" / "sysusers.d" / "silvasonic.conf").is_file()
        assert not (root / "etc" / "systemd" / "journald.conf.d" / "60-pre-p3-extra.conf").exists()
        assert station_env.read_text(encoding="utf-8") == orig_env_text
        assert (data_dir / "recorder" / "sample.flac").read_bytes() == b"precious-audio"


@pytest.mark.unit
class TestAdr0056P6bInstallerMemoryClass:
    """ADR-0044 §5.8 row P6b / ADR-0056 §2.7 (R4, R6): no meminfo, upgrade cleanup, rollback."""

    _PRE_P6B_COMMIT = "9314a619"

    @classmethod
    def _load_pre_p6b_native_files(cls) -> dict[str, tuple[bytes, bool]]:
        ls_proc = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", cls._PRE_P6B_COMMIT, "--", "deploy/native/"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ls_proc.returncode == 0, (
            f"pre-P6b commit {cls._PRE_P6B_COMMIT} missing locally: {ls_proc.stderr.strip()}"
        )
        pre_files: dict[str, tuple[bytes, bool]] = {}
        for rel in sorted(ls_proc.stdout.splitlines()):
            if not rel or rel.endswith("README.md") or rel.endswith("migrate_station.py"):
                continue
            show_proc = subprocess.run(
                ["git", "show", f"{cls._PRE_P6B_COMMIT}:{rel}"],
                cwd=_ROOT,
                capture_output=True,
                check=True,
            )
            pre_files[rel] = (show_proc.stdout, rel.endswith(".py"))
        return pre_files

    def test_r4_r6_install_without_proc_meminfo_writes_oneshot_and_runs_before_target(
        self, tmp_path: Path
    ) -> None:
        """R4 & R6: Stage 2 install needs no proc/meminfo, writes no 20-silvasonic-ram.conf."""
        root, _ = _setup_station_root(tmp_path)
        shutil.rmtree(root / "proc")
        assert not (root / "proc" / "meminfo").exists()

        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        tb, rel_id = _build_stage2_tarball(tmp_path / "p6b", stage=2)

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out
        assert out["ok"] is True and out["release_id"] == rel_id
        assert (root / "etc" / "systemd" / "system" / "silvasonic-memory-class.service").is_file()
        for worker in ("silvasonic-birdnet.service", "silvasonic-bats.service"):
            dropin = root / "etc" / "systemd" / "system" / f"{worker}.d" / "20-silvasonic-ram.conf"
            assert not dropin.exists(), f"unexpected legacy drop-in written: {dropin}"

        # Oneshot runs before silvasonic.target restarts the workers (no reboot needed).
        restarts = [
            c["args"][1]
            for c in _read_calls(log_file)
            if c["tool"] == "systemctl" and len(c["args"]) >= 2 and c["args"][0] == "restart"
        ]
        assert "silvasonic-memory-class.service" in restarts, restarts
        assert "silvasonic.target" in restarts, restarts
        assert restarts.index("silvasonic-memory-class.service") < restarts.index(
            "silvasonic.target"
        ), restarts

    def test_r4_upgrade_from_pre_p6b_removes_ram_dropins_keeps_operator_file_and_rollback_restores(
        self, tmp_path: Path
    ) -> None:
        """R4: upgrade cleans legacy ram conf, keeps operator file, and rollback restores it."""
        pre_files = self._load_pre_p6b_native_files()
        assert "deploy/native/stage2/systemd/silvasonic-memory-class.service" not in pre_files

        root, _ = _setup_station_root(tmp_path, mem_mib=8192)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)

        pre_stage = tmp_path / "pre-stage"
        pre_stage.mkdir()
        for helper in ("install.py", "ram_dropin.py", "recorder_check.py"):
            dst = pre_stage / helper
            dst.write_bytes(pre_files[f"deploy/native/{helper}"][0])
            dst.chmod(0o755 if helper == "install.py" else 0o644)

        tb_pre, rel_pre = _build_stage2_tarball(
            tmp_path / "pre",
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-memory-class.service"},
            extra_files=pre_files,
        )
        tb_p6b, rel_p6b = _build_stage2_tarball(
            tmp_path / "p6b",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
        )

        # 1. Install real pre-P6b release with its own installer on an 8 GB root.
        c1, o1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb_pre)],
            script=pre_stage / "install.py",
        )
        assert c1 == 0 and o1["release_id"] == rel_pre, o1
        birdnet_dir = root / "etc" / "systemd" / "system" / "silvasonic-birdnet.service.d"
        bats_dir = root / "etc" / "systemd" / "system" / "silvasonic-bats.service.d"
        birdnet_ram = birdnet_dir / "20-silvasonic-ram.conf"
        bats_ram = bats_dir / "20-silvasonic-ram.conf"
        assert birdnet_ram.is_file() and bats_ram.is_file()
        orig_birdnet_ram = birdnet_ram.read_bytes()
        orig_bats_ram = bats_ram.read_bytes()
        assert b"MemoryHigh=1024M" in orig_birdnet_ram
        assert b"MemoryHigh=512M" in orig_bats_ram

        # Operator puts a custom drop-in beside BirdNET's 20-silvasonic-ram.conf.
        op_file = birdnet_dir / "99-operator.conf"
        op_bytes = b"[Service]\nNice=15\n"
        op_file.write_bytes(op_bytes)

        # Remove proc/meminfo before upgrading to prove P6b installer does not read it.
        (root / "proc" / "meminfo").unlink()
        log_file.write_text("", encoding="utf-8")

        # 2. Upgrade to P6b release.
        c2, o2 = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_p6b)]
        )
        assert c2 == 0 and o2["release_id"] == rel_p6b, o2
        assert (root / "etc" / "systemd" / "system" / "silvasonic-memory-class.service").is_file()
        assert not birdnet_ram.exists()
        assert not bats_ram.exists()
        assert [p.name for p in bats_dir.iterdir()] == ["10-silvasonic-station.conf"]
        assert birdnet_dir.is_dir(), "non-empty drop-in dir with operator file must stay"
        assert op_file.read_bytes() == op_bytes

        restarts = [
            c["args"][1]
            for c in _read_calls(log_file)
            if c["tool"] == "systemctl" and len(c["args"]) >= 2 and c["args"][0] == "restart"
        ]
        assert restarts.index("silvasonic-memory-class.service") < restarts.index(
            "silvasonic.target"
        ), restarts

        # Simulate runtime properties that silvasonic-memory-class.service wrote in /run.
        for unit in ("silvasonic-birdnet.service", "silvasonic-bats.service"):
            ctrl_dir = root / "run" / "systemd" / "system.control" / f"{unit}.d"
            ctrl_dir.mkdir(parents=True, exist_ok=True)
            (ctrl_dir / "50-MemoryHigh.conf").write_text("[Service]\nMemoryHigh=1024M\n")
            (ctrl_dir / "50-MemoryMax.conf").write_text("[Service]\nMemoryMax=1152M\n")

        # 3. Roll back to pre-P6b release (still without proc/meminfo!).
        c3, o3 = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert c3 == 0 and o3["current"] == rel_pre, o3
        assert not (
            root / "etc" / "systemd" / "system" / "silvasonic-memory-class.service"
        ).exists()
        assert birdnet_ram.read_bytes() == orig_birdnet_ram
        assert bats_ram.read_bytes() == orig_bats_ram
        assert op_file.read_bytes() == op_bytes
        for unit in ("silvasonic-birdnet.service", "silvasonic-bats.service"):
            ctrl_dir = root / "run" / "systemd" / "system.control" / f"{unit}.d"
            assert not (ctrl_dir / "50-MemoryHigh.conf").exists()
            assert not (ctrl_dir / "50-MemoryMax.conf").exists()

        managed = json.loads(
            (root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").read_text(
                encoding="utf-8"
            )
        )
        assert (
            "etc/systemd/system/silvasonic-birdnet.service.d/20-silvasonic-ram.conf"
            in (managed["files"])
        )
        assert (
            "etc/systemd/system/silvasonic-bats.service.d/20-silvasonic-ram.conf"
            in (managed["files"])
        )
        assert not any(
            rel.endswith("/20-silvasonic-ram.conf") for rel in managed.get("preserved", {})
        )

    @pytest.mark.parametrize(
        "fail_phase",
        ["after_switch_before_apply", "after_pre_state_before_unlink", "after_unlink_before_final"],
    )
    @pytest.mark.parametrize("recovery", ["retry_install", "rollback"])
    def test_r4_interrupted_upgrade_ends_in_one_of_the_two_states(
        self, tmp_path: Path, fail_phase: str, recovery: str
    ) -> None:
        """R4: crash during pre-P6b -> P6b upgrade converges cleanly on retry or rollback."""
        pre_files = self._load_pre_p6b_native_files()
        root, _ = _setup_station_root(tmp_path, mem_mib=8192)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)

        pre_stage = tmp_path / "pre-stage"
        pre_stage.mkdir()
        for helper in ("install.py", "ram_dropin.py", "recorder_check.py"):
            dst = pre_stage / helper
            dst.write_bytes(pre_files[f"deploy/native/{helper}"][0])
            dst.chmod(0o755 if helper == "install.py" else 0o644)

        tb_pre, rel_pre = _build_stage2_tarball(
            tmp_path / "pre",
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-memory-class.service"},
            extra_files=pre_files,
        )
        tb_p6b, rel_p6b = _build_stage2_tarball(
            tmp_path / "p6b",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
        )

        c1, o1 = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", str(tb_pre)],
            script=pre_stage / "install.py",
        )
        assert c1 == 0, o1
        birdnet_dir = root / "etc" / "systemd" / "system" / "silvasonic-birdnet.service.d"
        bats_dir = root / "etc" / "systemd" / "system" / "silvasonic-bats.service.d"
        birdnet_ram = birdnet_dir / "20-silvasonic-ram.conf"
        bats_ram = bats_dir / "20-silvasonic-ram.conf"
        orig_birdnet_ram = birdnet_ram.read_bytes()
        orig_bats_ram = bats_ram.read_bytes()
        op_file = birdnet_dir / "99-operator.conf"
        op_file.write_bytes(b"[Service]\nNice=15\n")

        # Unpack P6b release and switch symlinks as cmd_install does, then interrupt at fail_phase.
        inst = _load_module(
            f"silvasonic_install_p6b_crash_{fail_phase}_{recovery}", _INSTALL_SCRIPT
        )
        manifest_p6b, files_p6b, _ = inst._read_and_verify_tarball(tb_p6b)
        env = inst.read_station_env(root)
        owner = inst.resolve_data_root_owner(root, env.data_root)
        inst._unpack_release(
            root, rel_p6b, manifest_p6b, files_p6b, tarball_path=tb_p6b, owner=owner
        )
        inst._atomic_symlink(root / "opt/silvasonic/previous", f"releases/{rel_pre}", root=root)
        inst._atomic_symlink(root / "opt/silvasonic/current", f"releases/{rel_p6b}", root=root)

        if fail_phase != "after_switch_before_apply":
            orig_atomic = inst._atomic_write_bytes
            orig_run_tool = inst._run_tool
            state_writes = {"count": 0}

            def _fault_atomic(
                dest: Path, data: bytes, *, mode: int, uid: int, gid: int, root: Path | None = None
            ) -> None:
                if dest.name == "managed-host-files.json":
                    state_writes["count"] += 1
                    orig_atomic(dest, data, mode=mode, uid=uid, gid=gid, root=root)
                    if fail_phase == "after_pre_state_before_unlink" and state_writes["count"] == 1:
                        raise RuntimeError("simulated power cut after pre_state")
                    return
                orig_atomic(dest, data, mode=mode, uid=uid, gid=gid, root=root)

            def _fault_run_tool(cmd: list[str], **kwargs: Any) -> Any:
                if fail_phase == "after_unlink_before_final" and cmd[:2] == [
                    "systemctl",
                    "daemon-reload",
                ]:
                    raise RuntimeError("simulated power cut before final_state")
                return orig_run_tool(cmd, **kwargs)

            inst._atomic_write_bytes = _fault_atomic
            inst._run_tool = _fault_run_tool
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
            try:
                with pytest.raises(RuntimeError, match="simulated power cut"):
                    inst.apply_host_files(root, env, owner, stage2=True, caddy_version=(2, 6, 2))
            finally:
                os.environ["PATH"] = old_path

        # Recover without proc/meminfo.
        (root / "proc" / "meminfo").unlink()
        if recovery == "retry_install":
            rc, res = _run_installer(
                bin_dir, ["--root", str(root), "install", "--skip-models", str(tb_p6b)]
            )
            assert rc == 0 and res["release_id"] == rel_p6b, res
            assert (root / "etc/systemd/system/silvasonic-memory-class.service").is_file()
            assert not birdnet_ram.exists()
            assert not bats_ram.exists()
            assert [p.name for p in bats_dir.iterdir()] == ["10-silvasonic-station.conf"]
            assert op_file.read_bytes() == b"[Service]\nNice=15\n"
        else:
            rc, res = _run_installer(bin_dir, ["--root", str(root), "rollback"])
            assert rc == 0 and res["current"] == rel_pre, res
            assert not (root / "etc/systemd/system/silvasonic-memory-class.service").exists()
            assert birdnet_ram.read_bytes() == orig_birdnet_ram
            assert bats_ram.read_bytes() == orig_bats_ram
            assert op_file.read_bytes() == b"[Service]\nNice=15\n"

    def test_r4_uninstall_and_stage1_rollback_do_not_restore_legacy_ram_dropin(
        self, tmp_path: Path
    ) -> None:
        """R4: uninstall and Stage 1 rollback discard preserved legacy 20-silvasonic-ram.conf."""
        pre_files = self._load_pre_p6b_native_files()
        pre_stage = tmp_path / "pre-stage"
        pre_stage.mkdir()
        for helper in ("install.py", "ram_dropin.py", "recorder_check.py"):
            dst = pre_stage / helper
            dst.write_bytes(pre_files[f"deploy/native/{helper}"][0])
            dst.chmod(0o755 if helper == "install.py" else 0o644)

        tb_pre, _ = _build_stage2_tarball(
            tmp_path / "pre",
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            exclude_paths={"deploy/native/stage2/systemd/silvasonic-memory-class.service"},
            extra_files=pre_files,
        )
        tb_p6b, _ = _build_stage2_tarball(
            tmp_path / "p6b",
            version="0.14.0",
            commit="2" * 40,
            stage=2,
        )

        # Case 1: upgrade pre-P6b -> P6b, then uninstall -> no 20-silvasonic-ram.conf left.
        u_dir = tmp_path / "u"
        u_dir.mkdir()
        root1, _ = _setup_station_root(u_dir, mem_mib=8192)
        bin1, _, _ = _install_fake_tools(u_dir, root=root1)
        assert (
            _run_installer(
                bin1,
                ["--root", str(root1), "install", "--skip-models", str(tb_pre)],
                script=pre_stage / "install.py",
            )[0]
            == 0
        )
        assert (
            _run_installer(bin1, ["--root", str(root1), "install", "--skip-models", str(tb_p6b)])[0]
            == 0
        )
        rc_u, out_u = _run_installer(bin1, ["--root", str(root1), "uninstall"])
        assert rc_u == 0, out_u
        for worker in ("silvasonic-birdnet.service", "silvasonic-bats.service"):
            assert not (
                root1 / "etc/systemd/system" / f"{worker}.d" / "20-silvasonic-ram.conf"
            ).exists()
            assert not (root1 / "etc/systemd/system" / f"{worker}.d").exists()

        # Case 2: standard host (user=silvasonic, no 10-silvasonic-station.conf) upgrade removes
        # empty .d dir when 20-silvasonic-ram.conf is its only file, while keeping non-empty .d
        # dir with an operator drop-in beside it.
        s_dir = tmp_path / "std"
        s_dir.mkdir()
        std_root, _ = _setup_station_root(s_dir)
        std_bin, _, _ = _install_fake_tools(s_dir, root=std_root)
        inst = _load_module("silvasonic_install_p6b_std_rmdir", _INSTALL_SCRIPT)
        std_env = inst.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")
        std_owner = inst.OwnerInfo(uid=450, gid=450, user="silvasonic", group="silvasonic")

        # Seed pre-P6b state on standard host with both 20-silvasonic-ram.conf files.
        b_dir = std_root / "etc/systemd/system/silvasonic-birdnet.service.d"
        t_dir = std_root / "etc/systemd/system/silvasonic-bats.service.d"
        b_dir.mkdir(parents=True)
        t_dir.mkdir(parents=True)
        (b_dir / "20-silvasonic-ram.conf").write_text("[Service]\nMemoryHigh=1024M\n")
        (t_dir / "20-silvasonic-ram.conf").write_text("[Service]\nMemoryHigh=512M\n")
        op_conf = b_dir / "99-operator.conf"
        op_conf.write_text("[Service]\nNice=15\n")
        state_path = std_root / "var/lib/silvasonic-install/managed-host-files.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "release": "0.13.0+11111111",
                    "files": [
                        "etc/systemd/system/silvasonic-birdnet.service.d/20-silvasonic-ram.conf",
                        "etc/systemd/system/silvasonic-bats.service.d/20-silvasonic-ram.conf",
                    ],
                    "reloads_pending": False,
                }
            ),
            encoding="utf-8",
        )

        # Apply P6b release onto standard host.
        _, files_p6b, rel_p6b = inst._read_and_verify_tarball(tb_p6b)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{std_bin}{os.pathsep}{old_path}"
        try:
            inst.apply_host_files(
                std_root,
                std_env,
                std_owner,
                release_id_override=rel_p6b,
                source_files=files_p6b,
                stage2=True,
                caddy_version=(2, 6, 2),
            )
            assert not (b_dir / "20-silvasonic-ram.conf").exists()
            assert not (t_dir / "20-silvasonic-ram.conf").exists()
            assert not t_dir.exists(), "empty drop-in directory on standard host must be rmdir'd"
            assert b_dir.is_dir(), "drop-in directory with operator file must stay"
            assert op_conf.read_text(encoding="utf-8") == "[Service]\nNice=15\n"

            # Now apply Stage 1 release (rollback to Stage 1): must discard preserved ram drop-in,
            # NOT restore it into /etc!
            tb_s1, rel_s1 = _build_stage2_tarball(
                s_dir / "s1", version="0.12.0", commit="9" * 40, stage=1
            )
            _, files_s1, _ = inst._read_and_verify_tarball(tb_s1)
            inst.apply_host_files(
                std_root,
                std_env,
                std_owner,
                release_id_override=rel_s1,
                source_files=files_s1,
                stage2=False,
            )
            assert not (b_dir / "20-silvasonic-ram.conf").exists()
            assert not (t_dir / "20-silvasonic-ram.conf").exists()
            assert not t_dir.exists()
            assert op_conf.read_text(encoding="utf-8") == "[Service]\nNice=15\n"
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert not any(
                rel.endswith("/20-silvasonic-ram.conf") for rel in final_state.get("preserved", {})
            )
        finally:
            os.environ["PATH"] = old_path
