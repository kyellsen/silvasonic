"""Unit tests for Stage 1 -> Stage 2 station migration (``deploy/native/migrate_station.py``).

Runs completely unprivileged and offline against temporary ``--root`` trees,
real SQLite databases, synthetic Stage 1 and Stage 2 tarballs installed by the
real ``deploy/native/install.py``, and fake ``systemctl``, ``runuser``,
``podman``, ``useradd``, ``caddy``, ``ss``, ``udevadm``, and
``systemd-tmpfiles`` executables on ``PATH``.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import dataclasses
import datetime as dt
import fcntl
import grp
import hashlib
import http.server
import importlib
import importlib.util
import io
import json
import os
import platform
import pwd
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.schema import STATION_APPLICATION_ID
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_NATIVE_DIR = _ROOT / "deploy" / "native"
_INSTALL_SCRIPT = _NATIVE_DIR / "install.py"
_MIGRATE_SCRIPT = _NATIVE_DIR / "migrate_station.py"
_NETWORK_HELPER_STAGE1_UNIT = (
    _ROOT / "deploy" / "network-helper" / "silvasonic-network-helper.service"
)

_ARCH_MAP: dict[str, tuple[str, str]] = {
    "aarch64": ("arm64", "aarch64"),
    "arm64": ("arm64", "aarch64"),
    "x86_64": ("amd64", "x86_64"),
    "amd64": ("amd64", "x86_64"),
}

_TEST_INSTANCE_ID = "0869-0389-00000000CAFE"
_TEST_RECORDER_UNIT = f"silvasonic-recorder@{_TEST_INSTANCE_ID}.service"
_TEST_ENCRYPTION_KEY = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
_TEST_GATEWAY_HASH = "$2a$14$syntheticBcryptHashMarkerValue01234567890123456789012"
_TEST_CLOUD_PASS = "synthetic-cloud-secret-marker-999"
_TEST_FLEET_TOKEN = "sft_syntheticFleetTokenMarker0123456789"
_TEST_MODEL_BYTES = b"synthetic-onnx-model-weights-v1\n"
_TEST_MODEL_SHA256 = hashlib.sha256(_TEST_MODEL_BYTES).hexdigest()
_TEST_MODEL_REL = "birdnet/model.onnx"

_LEFTOVER_JOURNALD_REL = "etc/systemd/journald.conf.d/60-silvasonic-persistent.conf"
_LEFTOVER_NETHELPER_DROPIN_REL = (
    "etc/systemd/system/silvasonic-network-helper.service.d/10-prototype.conf"
)


def _host_arch_pair() -> tuple[str, str]:
    machine = platform.machine().lower()
    return _ARCH_MAP[machine]


def _current_user_info() -> tuple[int, int, str, str]:
    uid = os.getuid()
    gid = os.getgid()
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    try:
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = str(gid)
    return uid, gid, user, group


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


def _tree_digest(root: Path, *, exclude_prefixes: tuple[str, ...] = ()) -> str:
    """Hash names, contents, modes, and symlink targets beneath ``root``."""
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir != "." and any(
            rel_dir == p or rel_dir.startswith(p + "/") for p in exclude_prefixes
        ):
            dirnames.clear()
            continue
        dir_st = os.lstat(dirpath)
        h.update(f"D:{rel_dir}:{oct(dir_st.st_mode & 0o7777)}\n".encode())
        kept_dirs: list[str] = []
        for name in dirnames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if any(rel == p or rel.startswith(p + "/") for p in exclude_prefixes):
                continue
            p = Path(dirpath) / name
            if p.is_symlink():
                h.update(f"SL:{rel}->{os.readlink(p)}\n".encode())
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if any(rel == p or rel.startswith(p + "/") for p in exclude_prefixes):
                continue
            p = Path(dirpath) / name
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                h.update(f"SL:{rel}->{os.readlink(p)}\n".encode())
            else:
                h.update(f"F:{rel}:{oct(st.st_mode & 0o7777)}:".encode())
                h.update(hashlib.sha256(p.read_bytes()).digest())
                h.update(b"\n")
    return h.hexdigest()


def _make_fake_recorder_bytes(reported_version: str) -> bytes:
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        f"    sys.stdout.write('silvasonic-recorder {reported_version}\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    return script.encode("utf-8")


def _make_migrating_venv_python_bytes(
    *,
    target_schema_version: int = 1,
    fail_import: bool = False,
    fail_migrate: bool = False,
) -> bytes:
    """Create a fake ``venv/bin/python`` supporting imports and real schema migration."""
    if fail_import:
        return (
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('ImportError: broken synthetic venv\\n')\n"
            "sys.exit(1)\n"
        ).encode()

    core_src = str(_ROOT / "packages" / "core" / "src")
    script = (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = list(sys.argv[1:])\n"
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
        "                        'add_stage2_notes',\n"
        '                        "CREATE TABLE stage2_notes "\n'
        '                        "(id INTEGER PRIMARY KEY, body TEXT NOT NULL);\\n"\n'
        '                        "INSERT INTO stage2_notes (id, body) "\n'
        "                        \"VALUES (1, 'stage2');\\n\",\n"
        "                    )\n"
        "                )\n"
        f"        if {target_schema_version} >= 3:\n"
        "            steps.append(\n"
        "                Migration(\n"
        "                    3,\n"
        "                    'add_stage2_v3',\n"
        "                    'CREATE TABLE stage2_v3 (id INTEGER PRIMARY KEY);',\n"
        "                )\n"
        "            )\n"
        "        rc = db_migrate.main(args[m_idx + 2 :], available=steps)\n"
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


def _default_test_model_manifest() -> list[dict[str, Any]]:
    return [
        {
            "id": "birdnet-synth-v1",
            "path": _TEST_MODEL_REL,
            "source_url": "https://models.example.invalid/birdnet/model.onnx",
            "sha256": _TEST_MODEL_SHA256,
            "size_bytes": len(_TEST_MODEL_BYTES),
            "license": "MIT",
        }
    ]


_TARBALL_BYTES_CACHE: dict[tuple[Any, ...], bytes] = {}


def _build_release_tarball(
    tmp_path: Path,
    *,
    version: str,
    commit: str,
    stage: int,
    min_schema_version: int | None = 1,
    target_schema_version: int = 1,
    models: list[dict[str, Any]] | None = None,
    venv_fail_import: bool = False,
    fail_migrate: bool = False,
    web_marker: str = "stage2-v1",
) -> tuple[Path, str]:
    """Pack a Stage 1 or Stage 2 release tarball using real repo host files."""
    arch_token, target_arch = _host_arch_pair()
    release_id = f"{version}+{commit[:8]}"
    cache_key = (
        version,
        commit,
        stage,
        min_schema_version,
        target_schema_version,
        json.dumps(models, sort_keys=True) if models is not None else None,
        venv_fail_import,
        fail_migrate,
        web_marker,
        arch_token,
    )
    cached_bytes = _TARBALL_BYTES_CACHE.get(cache_key)
    if cached_bytes is not None:
        out_dir = tmp_path / "tarballs"
        out_dir.mkdir(parents=True, exist_ok=True)
        name = f"silvasonic-{release_id}-linux-{arch_token}.tar.zst"
        tarball_path = out_dir / name
        if tarball_path.exists():
            tarball_path = out_dir / f"{len(list(out_dir.iterdir()))}-{name}"
        tarball_path.write_bytes(cached_bytes)
        return tarball_path, release_id

    entries: dict[str, tuple[bytes, bool]] = {
        "bin/silvasonic-recorder": (_make_fake_recorder_bytes(release_id), True),
        "deploy/native/install.py": (b"#!/usr/bin/env python3\n", True),
        "deploy/native/accept_recorder.py": (b"#!/usr/bin/env python3\n", True),
    }
    for subdir in ("systemd", "udev", "tmpfiles", "sysusers"):
        for src in sorted((_NATIVE_DIR / subdir).iterdir()):
            if src.is_file():
                entries[f"deploy/native/{subdir}/{src.name}"] = (src.read_bytes(), False)

    if stage == 2:
        entries["bin/silvasonic-network-helper"] = (
            (
                f"#!{sys.executable}\n"
                "import sys\n"
                "if '--version' in sys.argv:\n"
                f"    sys.stdout.write('silvasonic-network-helper {release_id}\\n')\n"
                "sys.exit(0)\n"
            ).encode(),
            True,
        )
        for src in sorted((_NATIVE_DIR / "stage2" / "systemd").iterdir()):
            if src.is_file():
                entries[f"deploy/native/stage2/systemd/{src.name}"] = (src.read_bytes(), False)
        entries["deploy/native/stage2/caddy/Caddyfile"] = (
            (_NATIVE_DIR / "stage2" / "caddy" / "Caddyfile").read_bytes(),
            False,
        )
        entries["deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf"] = (
            (_NATIVE_DIR / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf").read_bytes(),
            False,
        )
        entries["deploy/native/stage2/journald/50-silvasonic.conf"] = (
            (_NATIVE_DIR / "stage2" / "journald" / "50-silvasonic.conf").read_bytes(),
            False,
        )
        entries["python/bin/python3"] = (b"#!/bin/sh\nexit 0\n", True)
        entries["venv/pyvenv.cfg"] = (
            f"home = /opt/silvasonic/releases/{release_id}/python/bin\n".encode(),
            False,
        )
        entries["venv/bin/python"] = (
            _make_migrating_venv_python_bytes(
                target_schema_version=target_schema_version,
                fail_import=venv_fail_import,
                fail_migrate=fail_migrate,
            ),
            True,
        )
        entries["venv/site-packages/silvasonic/__init__.py"] = (b"", False)
        for pkg in ("core", "api", "controller", "processor", "birdnet", "bats"):
            entries[f"venv/site-packages/silvasonic/{pkg}/__init__.py"] = (
                f'"""Stub {pkg} for {release_id}."""\n'.encode(),
                False,
            )
        entries["web/index.html"] = (f"<html><body>{web_marker}</body></html>\n".encode(), False)
        entries["share/openapi.yaml"] = (b"openapi: 3.1.0\n", False)
        entries["share/config/defaults.yml"] = (b"station: {}\n", False)
        entries["release.env"] = (f"SILVASONIC_RELEASE_VERSION={release_id}\n".encode(), False)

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
    if stage == 2 and models is not None:
        manifest["models"] = models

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
    if tarball_path.exists():
        tarball_path = out_dir / f"{len(list(out_dir.iterdir()))}-{name}"
    compressed = _compress_zstd(tar_buf.getvalue())
    _TARBALL_BYTES_CACHE[cache_key] = compressed
    tarball_path.write_bytes(compressed)
    return tarball_path, release_id


def _create_station_db(db_path: Path, *, user_version: int = 1) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
        conn.execute("CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute("INSERT INTO stations (id, name) VALUES (1, 'bench-station-01')")
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()
    finally:
        conn.close()
    os.chmod(db_path, 0o644)


def _write_recorder_status(
    runtime_dir: Path,
    instance_id: str,
    *,
    release_id: str,
    state: str = "recording",
    timestamp: float | None = None,
) -> Path:
    status_dir = runtime_dir / instance_id
    status_dir.mkdir(parents=True, exist_ok=True)
    status_file = status_dir / "status.json"
    ts = time.time() if timestamp is None else timestamp
    status_file.write_text(
        json.dumps(
            {
                "contract_version": 1,
                "service": "recorder",
                "instance_id": instance_id,
                "timestamp": ts,
                "health": {"status": "ok", "live": True, "components": {}},
                "activity": state,
                "meta": {},
                "interval_s": 10.0,
                "version": release_id,
                "recorder": {
                    "state": state,
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 4,
                },
            }
        ),
        encoding="utf-8",
    )
    return status_file


def _install_fake_tools(
    tmp_path: Path,
    *,
    root: Path,
    runtime_rel: str = "run/silvasonic",
    active_recorders: list[str] | None = None,
    caddy_version_output: str | None = "v2.8.4 h1:synthetic",
    caddy_exit_code: int = 0,
    include_rclone: bool = True,
    ss_lines: list[str] | None = None,
    podman_containers: list[dict[str, Any]] | None = None,
    podman_images: list[str] | None = None,
    exec_stop_removes_containers: bool = False,
    user_service_enabled: bool = True,
    user_service_active: bool = True,
    user_linger_user: str | None = None,
    user_linger_enabled: bool = True,
    other_enabled_user_units: list[str] | None = None,
    require_linger_for_user_session: bool = False,
    network_helper_enabled: bool = False,
    network_helper_active: bool = False,
    caddy_enabled: bool = False,
    caddy_active: bool = False,
    controller_reconcile_mode: str = "ok",
    fail_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
    fail_once_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
    fail_recorder_modes: dict[str, str] | None = None,
) -> tuple[Path, Path, Path, Path]:
    """Install fake host binaries on a private ``PATH`` directory and log every invocation."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "tool-calls.jsonl"
    systemctl_state = tmp_path / "systemctl-state.json"
    podman_state = tmp_path / "podman-state.json"
    ss_state = tmp_path / "ss-state.json"
    loginctl_state = tmp_path / "loginctl-state.json"

    units: dict[str, dict[str, Any]] = {
        "caddy.service": {"active": caddy_active, "enabled": caddy_enabled},
        "silvasonic-network-helper.service": {
            "active": network_helper_active,
            "enabled": network_helper_enabled,
        },
        "silvasonic.target": {"active": False, "enabled": False},
    }
    pid_counter = 7000
    for unit in active_recorders or []:
        pid_counter += 1
        units[unit] = {"active": True, "enabled": False, "pid": pid_counter}

    systemctl_state.write_text(
        json.dumps(
            {
                "units": units,
                "user_units": {
                    "silvasonic.service": {
                        "active": user_service_active,
                        "enabled": user_service_enabled,
                    }
                },
                "other_enabled_user_units": list(other_enabled_user_units or []),
                "next_pid": pid_counter + 1,
                "fail_modes": fail_recorder_modes or {},
                "fail_cmds": fail_systemctl_cmd or {},
                "fail_once_cmds": fail_once_systemctl_cmd or {},
                "root": str(root),
                "runtime_rel": runtime_rel,
                "controller_reconcile_mode": controller_reconcile_mode,
            }
        ),
        encoding="utf-8",
    )

    if podman_containers is None:
        podman_containers = [
            {
                "name": "silvasonic-gateway",
                "image": "localhost/silvasonic_gateway:latest",
                "running": True,
                "ports": "0.0.0.0:8080->80/tcp",
            },
            {
                "name": "silvasonic-controller",
                "image": "localhost/silvasonic_controller:latest",
                "running": True,
                "ports": "",
            },
            {
                "name": "silvasonic-api",
                "image": "localhost/silvasonic_api:latest",
                "running": True,
                "ports": "127.0.0.1:8000->8000/tcp",
            },
        ]
    if podman_images is None:
        podman_images = sorted({str(c["image"]) for c in podman_containers if c.get("image")})
    podman_state.write_text(
        json.dumps(
            {
                "containers": podman_containers,
                "images": podman_images,
                "refuse_stop": [],
                "exec_stop_removes_containers": exec_stop_removes_containers,
            }
        ),
        encoding="utf-8",
    )

    if ss_lines is None:
        ss_lines = [
            'LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:(("rootlessport",pid=2222,fd=7))',
            'LISTEN 0 4096 127.0.0.1:8000 0.0.0.0:* users:(("rootlessport",pid=2223,fd=8))',
        ]
    ss_state.write_text(json.dumps({"lines": ss_lines, "exit_code": 0}), encoding="utf-8")
    linger_map: dict[str, bool] = {}
    if user_linger_user:
        linger_map[user_linger_user] = bool(user_linger_enabled)
    loginctl_state.write_text(
        json.dumps(
            {
                "linger": linger_map,
                "require_linger_for_user_session": bool(require_linger_for_user_session),
            }
        ),
        encoding="utf-8",
    )

    def _write_exec(name: str, body: str) -> None:
        p = bin_dir / name
        p.write_text(f"#!{sys.executable} -S\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    def _write_sh(name: str, body: str) -> None:
        p = bin_dir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    # Portable env shim so isolated PATH works without /usr/bin on PATH.
    if Path("/usr/bin/env").is_file():
        (bin_dir / "env").symlink_to("/usr/bin/env")
    else:
        _write_exec(
            "env",
            """
import os, sys
args = sys.argv[1:]
env = dict(os.environ)
idx = 0
while idx < len(args) and "=" in args[idx] and not args[idx].startswith("-"):
    k, v = args[idx].split("=", 1)
    env[k] = v
    idx += 1
cmd = args[idx:]
if not cmd:
    for k, v in sorted(env.items()):
        print(f"{k}={v}")
    sys.exit(0)
os.execvpe(cmd[0], cmd, env)
""",
        )

    _write_exec(
        "systemctl",
        f"""
import json, os, sys, time
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(systemctl_state)!r})
args = sys.argv[1:]
is_user = "--user" in args
clean_args = [a for a in args if a != "--user"]
state = json.loads(state_file.read_text(encoding="utf-8"))
root = Path(state["root"])
cur_link = root / "opt" / "silvasonic" / "current"
managed_path = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
if not managed_path.is_file():
    managed_path = root / "opt" / "silvasonic" / "managed-host-files.json"
pending_marker = None
if managed_path.is_file():
    try:
        pending_marker = json.loads(managed_path.read_text(encoding="utf-8")).get(
            "stage2_start_pending"
        )
    except Exception:
        pending_marker = None
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "tool": "systemctl",
        "args": args,
        "via_runuser": os.environ.get("SILVASONIC_TEST_VIA_RUNUSER"),
        "xdg": os.environ.get("XDG_RUNTIME_DIR"),
        "dbus": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
        "has_encryption_key": (
            root / "etc" / "silvasonic" / "credentials" / "encryption-key"
        ).is_file(),
        "has_gateway_env": (root / "etc" / "silvasonic" / "gateway.env").is_file(),
        "new_data_exists": (
            root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db"
        ).is_file(),
        "stage2_start_pending": pending_marker,
        "current_release": cur_link.resolve().name if cur_link.exists() else None,
    }}) + "\\n")
cmd_key = " ".join(args)
if cmd_key in state.get("fail_once_cmds", {{}}):
    rc, msg = state["fail_once_cmds"].pop(cmd_key)
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.stderr.write(msg + "\\n")
    sys.exit(rc)
if cmd_key in state.get("fail_cmds", {{}}):
    rc, msg = state["fail_cmds"][cmd_key]
    sys.stderr.write(msg + "\\n")
    sys.exit(rc)

root = Path(state["root"])
runtime_dir = root / state["runtime_rel"]
bucket = state["user_units"] if is_user else state["units"]

def _write_controller_status(release_id: str) -> None:
    mode = state.get("controller_reconcile_mode", "ok")
    c_dir = runtime_dir / "controller"
    c_dir.mkdir(parents=True, exist_ok=True)
    time.sleep(0.005)
    if mode == "never_reconcile":
        components = {{
            "controller": {{"healthy": True, "details": "running", "required": True}},
            "database": {{"healthy": True, "details": "Connected", "required": True}},
            "reconciler": {{"healthy": True, "details": "running", "required": False}},
            "recorders": {{"healthy": True, "details": "no desired recorders", "required": False}},
            "worker_markers": {{"healthy": True, "details": "ok", "required": False}},
            "status_files": {{"healthy": True, "details": "ok", "required": False}},
        }}
    else:
        if mode in ("delete_config", "delete_config_and_standby"):
            cfg_dir = root / "var" / "lib" / "silvasonic" / "config" / "recorder"
            if cfg_dir.is_dir():
                for cfg in cfg_dir.glob("*.json"):
                    inst = cfg.stem
                    cfg.unlink()
                    if mode == "delete_config_and_standby":
                        r_status = runtime_dir / inst / "status.json"
                        if r_status.is_file():
                            r_doc = json.loads(r_status.read_text(encoding="utf-8"))
                            r_doc["activity"] = "standby"
                            r_doc["timestamp"] = time.time()
                            r_doc["recorder"]["state"] = "standby"
                            r_doc["recorder"]["reason"] = "no_config"
                            r_status.write_text(json.dumps(r_doc), encoding="utf-8")
        components = {{
            "controller": {{"healthy": True, "details": "running", "required": True}},
            "database": {{"healthy": True, "details": "Connected", "required": True}},
            "reconciler": {{"healthy": True, "details": "running", "required": False}},
            "recorders": {{"healthy": True, "details": "1 recording", "required": False}},
            "worker_markers": {{
                "healthy": True,
                "details": "no workers enabled",
                "required": False,
            }},
            "status_files": {{"healthy": True, "details": "2 fresh", "required": False}},
        }}
    (c_dir / "status.json").write_text(
        json.dumps({{
            "contract_version": 1,
            "service": "controller",
            "instance_id": "controller",
            "timestamp": time.time(),
            "health": {{"status": "ok", "live": True, "components": components}},
            "activity": "running",
            "meta": {{}},
            "interval_s": 10.0,
            "version": release_id,
        }}),
        encoding="utf-8",
    )

def _start_recorder(unit: str) -> None:
    current_link = root / "opt" / "silvasonic" / "current"
    release_dir = current_link.resolve()
    release_id = release_dir.name
    instance_id = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    pid = state["next_pid"]
    state["next_pid"] = pid + 1
    bucket.setdefault(unit, {{}})["active"] = True
    bucket[unit]["pid"] = pid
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

    rec_uid = 9999 if fail_mode == "wrong_uid" else os.getuid()
    if fail_mode != "wrong_uid":
        user_name = None
        for cfg in (
            root
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-recorder@.service.d"
            / "10-silvasonic-station.conf",
            root / "etc" / "systemd" / "system" / "silvasonic-recorder@.service",
        ):
            if cfg.is_file():
                for ln in cfg.read_text(encoding="utf-8").splitlines():
                    s = ln.strip()
                    if s.startswith("User="):
                        user_name = s.split("=", 1)[1].strip()
                        break
            if user_name:
                break
        if user_name:
            pw_file = root / "etc" / "passwd"
            if pw_file.is_file():
                for ln in pw_file.read_text(encoding="utf-8").splitlines():
                    parts = ln.split(":")
                    if len(parts) >= 3 and parts[0] == user_name:
                        rec_uid = int(parts[2])
                        break
    (proc_dir / "status").write_text(
        f"Name:\\tsilvasonic-recorder\\nUid:\\t{{rec_uid}}\\t{{rec_uid}}\\t{{rec_uid}}\\t{{rec_uid}}\\n",
        encoding="utf-8",
    )

    if fail_mode != "stale_status":
        status_dir = runtime_dir / instance_id
        status_dir.mkdir(parents=True, exist_ok=True)
        delay_s = float(state.get("recorder_start_delays", {{}}).get(unit, 0.005))
        if delay_s > 0:
            time.sleep(delay_s)
        reported = "0.0.0+wrongver" if fail_mode == "wrong_version" else release_id
        data_root_ok = True
        st_env_file = root / "etc" / "silvasonic" / "station.env"
        if st_env_file.is_file():
            for env_ln in st_env_file.read_text(encoding="utf-8").splitlines():
                stripped_ln = env_ln.strip()
                if stripped_ln.startswith("SILVASONIC_DATA_ROOT="):
                    val = stripped_ln.split("=", 1)[1].strip().strip('"').strip("'")
                    if val and not (root / val.lstrip("/")).is_dir():
                        data_root_ok = False
                    break
        rec_state = (
            "standby"
            if (fail_mode == "standby" or not data_root_ok)
            else ("stopped" if fail_mode == "stopped" else "recording")
        )
        now_ts = time.time()
        rec_payload = {{
            "state": rec_state,
            "start_count": 2,
            "frames_dropped": 0,
            "segments_promoted": 1,
        }}
        seg_offset = state.get("recorder_last_segment_offsets", {{}}).get(unit)
        if seg_offset is not None or rec_state == "recording":
            import datetime as _dt
            offset_val = float(seg_offset) if seg_offset is not None else 0.0
            seg_dt = _dt.datetime.fromtimestamp(now_ts + offset_val, tz=_dt.UTC)
            rec_payload["last_segment_at"] = seg_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        (status_dir / "status.json").write_text(
            json.dumps({{
                "contract_version": 1,
                "service": "recorder",
                "instance_id": instance_id,
                "timestamp": now_ts,
                "health": {{"status": "ok", "live": True, "components": {{}}}},
                "activity": rec_state,
                "meta": {{}},
                "interval_s": 10.0,
                "version": reported,
                "recorder": rec_payload,
            }}),
            encoding="utf-8",
        )

if not clean_args:
    sys.exit(0)

verb = clean_args[0]

if verb == "list-units":
    wanted_states = None
    for a in clean_args[1:]:
        if a.startswith("--state="):
            wanted_states = set(a.split("=", 1)[1].split(","))
    for name in sorted(bucket):
        if not name.startswith("silvasonic-recorder@"):
            continue
        default_st = "active" if bucket[name].get("active") else "inactive"
        u_state = str(bucket[name].get("state") or default_st)
        if wanted_states is None or u_state in wanted_states:
            print(f"{{name}} loaded {{u_state}} running Silvasonic Recorder")
    sys.exit(0)

if verb == "list-unit-files":
    wanted_states = None
    for a in clean_args[1:]:
        if a.startswith("--state="):
            wanted_states = set(a.split("=", 1)[1].split(","))
    if is_user:
        for name, info in sorted(bucket.items()):
            u_state = "enabled" if info.get("enabled") else "disabled"
            if wanted_states is None or u_state in wanted_states:
                print(f"{{name}} {{u_state}}")
        for extra_name in sorted(state.get("other_enabled_user_units", [])):
            if wanted_states is None or "enabled" in wanted_states:
                print(f"{{extra_name}} enabled")
    sys.exit(0)

if verb == "is-active":
    unit = clean_args[-1]
    if unit in bucket and bucket[unit].get("active"):
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)

if verb == "is-enabled":
    unit = clean_args[-1]
    if unit in bucket and bucket[unit].get("enabled"):
        print("enabled")
        sys.exit(0)
    print("disabled")
    sys.exit(1)

if verb == "show":
    unit = clean_args[-1]
    pid = bucket.get(unit, {{}}).get("pid", 0)
    print(str(pid) if ("-p" in clean_args and "MainPID" in clean_args) else f"MainPID={{pid}}")
    sys.exit(0)

if verb in ("enable", "reenable"):
    now_flag = "--now" in clean_args
    unit = clean_args[-1]
    bucket.setdefault(unit, {{}})["enabled"] = True
    if now_flag:
        bucket[unit]["active"] = True
        if is_user and unit == "silvasonic.service":
            p_path = Path({str(podman_state)!r})
            p_doc = json.loads(p_path.read_text(encoding="utf-8"))
            if p_doc.get("exec_stop_removes_containers"):
                p_doc["containers"] = [
                    {{
                        "name": f"silvasonic-recreated-{{idx}}",
                        "image": img,
                        "running": True,
                        "ports": "",
                    }}
                    for idx, img in enumerate(p_doc.get("images", []))
                ]
                p_path.write_text(json.dumps(p_doc), encoding="utf-8")
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if verb == "disable":
    now_flag = "--now" in clean_args
    unit = clean_args[-1]
    bucket.setdefault(unit, {{}})["enabled"] = False
    if now_flag:
        bucket[unit]["active"] = False
        if is_user and unit == "silvasonic.service":
            p_path = Path({str(podman_state)!r})
            p_doc = json.loads(p_path.read_text(encoding="utf-8"))
            if p_doc.get("exec_stop_removes_containers"):
                p_doc["containers"] = []
                p_path.write_text(json.dumps(p_doc), encoding="utf-8")
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if verb in ("start", "restart", "reload-or-restart"):
    unit = clean_args[-1]
    if not is_user and unit.startswith("silvasonic-recorder@"):
        _start_recorder(unit)
        sys.exit(0)
    bucket.setdefault(unit, {{}})["active"] = True
    if not is_user and unit == "silvasonic.target":
        current_link = root / "opt" / "silvasonic" / "current"
        release_id = current_link.resolve().name if current_link.exists() else "unknown"
        for svc in (
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
        ):
            bucket.setdefault(svc, {{}})["active"] = True
        _write_controller_status(release_id)
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if verb == "stop":
    for unit in clean_args[1:]:
        if unit in bucket:
            bucket[unit]["active"] = False
        if not is_user and unit == "silvasonic.target":
            for svc in (
                "silvasonic-controller.service",
                "silvasonic-processor.service",
                "silvasonic-api.service",
                "silvasonic-birdnet.service",
                "silvasonic-bats.service",
            ):
                if svc in bucket:
                    bucket[svc]["active"] = False
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

sys.exit(0)
""",
    )

    _write_exec(
        "runuser",
        f"""
import json, os, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "runuser", "args": args}}) + "\\n")
if "--" not in args:
    sys.exit(2)
target_user = ""
if "-u" in args:
    u_idx = args.index("-u")
    if u_idx + 1 < len(args):
        target_user = args[u_idx + 1]
lc_path = Path({str(loginctl_state)!r})
if lc_path.is_file():
    lc_doc = json.loads(lc_path.read_text(encoding="utf-8"))
    if (
        lc_doc.get("require_linger_for_user_session")
        and any(a.startswith("XDG_RUNTIME_DIR=/run/user/") for a in args)
        and lc_doc.get("linger", {{}}).get(target_user) is False
    ):
        sys.stderr.write(
            "Failed to obtain podman configuration: "
            "lstat /run/user/1000: no such file or directory\\n"
        )
        sys.exit(125)
    delay = int(lc_doc.get("user_manager_bus_delay_calls", 0))
    if delay > 0 and any(a.startswith("XDG_RUNTIME_DIR=/run/user/") for a in args):
        lc_doc["user_manager_bus_delay_calls"] = delay - 1
        lc_path.write_text(json.dumps(lc_doc), encoding="utf-8")
        sys.stderr.write("Failed to connect to bus: No such file or directory\\n")
        sys.exit(1)
cmd = args[args.index("--") + 1 :]
child_env = dict(os.environ)
child_env["SILVASONIC_TEST_VIA_RUNUSER"] = target_user
os.execvpe(cmd[0], cmd, child_env)
""",
    )

    _write_exec(
        "systemd-run",
        f"""
import json, os, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemd-run", "args": args}}) + "\\n")
if "--" not in args:
    sys.exit(2)
sep = args.index("--")
opts = args[:sep]
cmd = args[sep + 1 :]
child_env = dict(os.environ)
idx = 0
while idx < len(opts):
    tok = opts[idx]
    if tok == "-E" and idx + 1 < len(opts):
        kv = opts[idx + 1]
        if "=" in kv:
            k, v = kv.split("=", 1)
            child_env[k] = v
        idx += 2
        continue
    if tok.startswith("--setenv="):
        kv = tok.split("=", 1)[1]
        if "=" in kv:
            k, v = kv.split("=", 1)
            child_env[k] = v
    idx += 1
os.execvpe(cmd[0], cmd, child_env)
""",
    )

    _write_exec(
        "podman",
        f"""
import json, os, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(podman_state)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "tool": "podman",
        "args": args,
        "via_runuser": os.environ.get("SILVASONIC_TEST_VIA_RUNUSER"),
        "xdg": os.environ.get("XDG_RUNTIME_DIR"),
        "dbus": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
    }}) + "\\n")

state = json.loads(state_file.read_text(encoding="utf-8"))
if args and args[0] == "ps":
    include_all = "-a" in args or "--all" in args
    fmt = "{{{{.Names}}}}"
    if "--format" in args:
        fmt = args[args.index("--format") + 1]
    for c in state["containers"]:
        if not include_all and not c.get("running"):
            continue
        line = fmt.replace("{{{{.Names}}}}", c["name"])
        line = line.replace("{{{{.Ports}}}}", c.get("ports", ""))
        line = line.replace("{{{{.Image}}}}", c.get("image", ""))
        print(line)
    sys.exit(0)

if args and args[0] == "images":
    import hashlib as _hl
    fmt = "{{{{.Repository}}}}:{{{{.Tag}}}}"
    if "--format" in args:
        fmt = args[args.index("--format") + 1]
    for img in state.get("images", []):
        if ":" in img.rsplit("/", 1)[-1]:
            repo, tag = img.rsplit(":", 1)
        else:
            repo, tag = img, "latest"
        img_id = _hl.sha256(img.encode("utf-8")).hexdigest()[:12]
        line = fmt.replace("{{{{.Repository}}}}", repo)
        line = line.replace("{{{{.Tag}}}}", tag)
        line = line.replace("{{{{.ID}}}}", img_id)
        print(line)
    sys.exit(0)

if args and args[0] == "stop":
    targets = [a for a in args[1:] if not a.startswith("-")]
    refuse = set(state.get("refuse_stop", []))
    for c in state["containers"]:
        if c["name"] in targets and c["name"] not in refuse:
            c["running"] = False
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

sys.exit(0)
""",
    )

    _write_exec(
        "useradd",
        f"""
import json, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
expected_root = Path({str(root)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "useradd", "args": args}}) + "\\n")

target_root = None
if "--root" in args:
    target_root = Path(args[args.index("--root") + 1])
elif "-R" in args:
    target_root = Path(args[args.index("-R") + 1])
if target_root is None or target_root.resolve() != expected_root.resolve():
    sys.stderr.write(f"fake useradd requires --root {{expected_root}}, got {{args!r}}\\n")
    sys.exit(2)

username = args[-1]
home_dir = "/var/lib/silvasonic"
shell = "/usr/sbin/nologin"
if "--home-dir" in args:
    home_dir = args[args.index("--home-dir") + 1]
if "--shell" in args:
    shell = args[args.index("--shell") + 1]

passwd_path = target_root / "etc" / "passwd"
group_path = target_root / "etc" / "group"
passwd_path.parent.mkdir(parents=True, exist_ok=True)
existing_pw = passwd_path.read_text(encoding="utf-8") if passwd_path.exists() else ""
existing_gr = group_path.read_text(encoding="utf-8") if group_path.exists() else ""
if not any(line.startswith(username + ":") for line in existing_pw.splitlines()):
    with passwd_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{{username}}:x:995:995::{{home_dir}}:{{shell}}\\n")
if "--user-group" in args and not any(
    line.startswith(username + ":") for line in existing_gr.splitlines()
):
    with group_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{{username}}:x:995:\\n")
sys.exit(0)
""",
    )

    ss_lines_file = tmp_path / "ss-lines.txt"
    ss_lines_file.write_text(
        ("\n".join(ss_lines) + "\n") if ss_lines else "",
        encoding="utf-8",
    )
    _write_sh(
        "ss",
        f"""printf '{{"tool":"ss","args":[' >> {str(log_file)!r}
sep=""
for a in "$@"; do
    printf '%s"%s"' "$sep" "$a" >> {str(log_file)!r}
    sep=","
done
printf ']}}\\n' >> {str(log_file)!r}
while IFS= read -r line; do
    printf '%s\\n' "$line"
done < {str(ss_lines_file)!r}
exit 0
""",
    )

    for simple_tool in ("udevadm", "systemd-tmpfiles", "systemd-sysusers"):
        _write_sh(
            simple_tool,
            f"""printf '{{"tool":"{simple_tool}","args":[' >> {str(log_file)!r}
sep=""
for a in "$@"; do
    printf '%s"%s"' "$sep" "$a" >> {str(log_file)!r}
    sep=","
done
printf ']}}\\n' >> {str(log_file)!r}
exit 0
""",
        )

    if caddy_version_output is not None:
        caddy_out_file = tmp_path / "caddy-output.txt"
        caddy_out_file.write_text(caddy_version_output + "\n", encoding="utf-8")
        redirect = ">&2" if caddy_exit_code != 0 else ""
        caddy_bin = root / "usr" / "bin" / "caddy"
        caddy_bin.parent.mkdir(parents=True, exist_ok=True)
        caddy_bin.write_text(
            "#!/bin/sh\n"
            f"""printf '{{"tool":"caddy","args":[' >> {str(log_file)!r}
sep=""
for a in "$@"; do
    printf '%s"%s"' "$sep" "$a" >> {str(log_file)!r}
    sep=","
done
printf ']}}\\n' >> {str(log_file)!r}
while IFS= read -r line; do
    printf '%s\\n' "$line" {redirect}
done < {str(caddy_out_file)!r}
exit {int(caddy_exit_code)}
""",
            encoding="utf-8",
        )
        os.chmod(caddy_bin, 0o755)

    if include_rclone:
        _write_sh(
            "rclone",
            f"""printf '{{"tool":"rclone","args":[' >> {str(log_file)!r}
sep=""
for a in "$@"; do
    printf '%s"%s"' "$sep" "$a" >> {str(log_file)!r}
    sep=","
done
printf ']}}\\n' >> {str(log_file)!r}
printf 'rclone v1.68.0\\n'
exit 0
""",
        )

    _write_exec(
        "loginctl",
        f"""
import json, sys
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(loginctl_state)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "loginctl", "args": args}}) + "\\n")

doc = json.loads(state_file.read_text(encoding="utf-8"))
linger = doc.setdefault("linger", {{}})
if not args:
    sys.exit(0)
verb = args[0]
if verb == "show-user":
    user = args[1] if len(args) > 1 else ""
    print("yes" if linger.get(user, False) else "no")
    sys.exit(0)
if verb == "disable-linger":
    user = args[-1]
    linger[user] = False
    state_file.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)
if verb == "enable-linger":
    user = args[-1]
    linger[user] = True
    if doc.get("bus_delay_on_enable_linger"):
        doc["user_manager_bus_delay_calls"] = int(doc["bus_delay_on_enable_linger"])
    state_file.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""",
    )

    return bin_dir, log_file, systemctl_state, ss_state


def _read_calls(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


@dataclasses.dataclass
class Stage1Fixture:
    """Realistic Stage 1 station layout installed by the real ``install.py``."""

    tmp_path: Path
    root: Path
    bin_dir: Path
    log_file: Path
    systemctl_state: Path
    ss_state: Path
    old_repo_host: str
    old_repo_dir: Path
    old_data_host: str
    old_data_dir: Path
    container_user: str
    container_uid: int
    container_gid: int
    stage1_release: str
    stage1_tarball: Path
    stage2_release: str
    stage2_tarball: Path
    api_health_url: str
    _health_server: http.server.ThreadingHTTPServer | None = None

    def close(self) -> None:
        if self._health_server is not None:
            self._health_server.shutdown()
            self._health_server.server_close()
            self._health_server = None

    def run_migrate(
        self,
        argv: list[str],
        *,
        isolated_path: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        path_val = (
            str(self.bin_dir)
            if isolated_path
            else f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "SILVASONIC_TEST_VIA_RUNUSER",
                "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS",
            }
        }
        env.update(
            {
                "PATH": path_val,
                "PYTHONDONTWRITEBYTECODE": "1",
                "SILVASONIC_MIGRATE_API_HEALTH_URL": self.api_health_url,
                **(extra_env or {}),
            }
        )
        proc = subprocess.run(
            [sys.executable, str(_MIGRATE_SCRIPT), *argv],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        raw = proc.stdout.strip()
        assert raw, f"expected JSON on stdout, rc={proc.returncode}, stderr={proc.stderr!r}"
        return proc.returncode, json.loads(raw), proc.stderr


def _start_local_health_server(
    *, status_code: int = 200
) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/v1/health":
                body = b'{"status":"ok"}' if status_code == 200 else b'{"status":"error"}'
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    return server, f"http://127.0.0.1:{port}/api/v1/health"


def _setup_stage1_station(
    tmp_path: Path,
    *,
    db_user_version: int = 1,
    stage2_target_schema: int = 1,
    stage2_min_schema: int | None = 1,
    include_model_in_data: bool = True,
    stage2_models: list[dict[str, Any]] | None = None,
    caddy_version_output: str | None = "v2.8.4 h1:synthetic",
    caddy_exit_code: int = 0,
    include_rclone: bool = True,
    include_audio_group: bool = True,
    include_station_user_in_passwd: bool = False,
    ss_lines: list[str] | None = None,
    podman_containers: list[dict[str, Any]] | None = None,
    podman_images: list[str] | None = None,
    exec_stop_removes_containers: bool = False,
    user_linger_enabled: bool = True,
    other_enabled_user_units: list[str] | None = None,
    require_linger_for_user_session: bool = False,
    recorder_status_state: str = "recording",
    extra_env_lines: list[str] | None = None,
    network_helper_enabled: bool = False,
    network_helper_active: bool = False,
    pre_existing_target_network_helper: bool = False,
    api_health_status: int = 200,
    controller_reconcile_mode: str = "ok",
    fail_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
    fail_once_systemctl_cmd: dict[str, tuple[int, str]] | None = None,
    fail_recorder_modes: dict[str, str] | None = None,
    venv_fail_import: bool = False,
    prebuilt_stage1: tuple[Path, str] | None = None,
    prebuilt_stage2: tuple[Path, str] | None = None,
    fast_stage1_install: bool = True,
) -> Stage1Fixture:
    uid, gid, user, group = _current_user_info()
    root = tmp_path / "root"
    root.mkdir(parents=True)
    (root / "proc").mkdir()
    (root / "proc" / "meminfo").write_text(
        "MemTotal:        4194304 kB\nMemFree:          512000 kB\n",
        encoding="utf-8",
    )
    (root / "var" / "lib").mkdir(parents=True)
    (root / "etc" / "caddy").mkdir(parents=True)
    (root / "etc" / "caddy" / "Caddyfile").write_text(':80 {\n\trespond "debian-default"\n}\n')

    passwd_lines = [
        "root:x:0:0:root:/root:/bin/bash",
        f"{user}:x:{uid}:{gid}::/home/{user}:/bin/bash",
    ]
    group_lines = [
        "root:x:0:",
        f"{group}:x:{gid}:{user}",
    ]
    if include_audio_group:
        group_lines.append(f"audio:x:29:{user}")
    if include_station_user_in_passwd and user != "silvasonic":
        passwd_lines.append("silvasonic:x:995:995::/var/lib/silvasonic:/usr/sbin/nologin")
        group_lines.append("silvasonic:x:995:")
    (root / "etc" / "passwd").write_text("\n".join(passwd_lines) + "\n", encoding="utf-8")
    (root / "etc" / "group").write_text("\n".join(group_lines) + "\n", encoding="utf-8")

    old_data_host = f"/home/{user}/silvasonic-data"
    old_repo_host = f"/home/{user}/silvasonic"
    old_data_dir = root / old_data_host.lstrip("/")
    old_repo_dir = root / old_repo_host.lstrip("/")
    old_repo_dir.mkdir(parents=True)

    # Realistic Stage 1 workspace contents.
    for sub in (
        "config/recorder",
        "database",
        "recorder/ultramic-384-evo-cafe/data/raw",
        "recorder/ultramic-384-evo-cafe/journal",
        "controller",
        "processor",
        "birdnet",
        "bats",
        "models/birdnet",
    ):
        (old_data_dir / sub).mkdir(parents=True, exist_ok=True)

    (
        old_data_dir / "recorder/ultramic-384-evo-cafe/data/raw/2026-12-12T10-00-00Z.flac"
    ).write_bytes(b"precious-stage1-flac-audio-bytes")
    (old_data_dir / "recorder/ultramic-384-evo-cafe/journal/segments-2026-12-12.jsonl").write_text(
        '{"v":1,"segment":"2026-12-12T10-00-00Z"}\n', encoding="utf-8"
    )
    (old_data_dir / "config/recorder" / f"{_TEST_INSTANCE_ID}.json").write_text(
        json.dumps(
            {
                "contract_version": 1,
                "revision": 1,
                "instance_id": _TEST_INSTANCE_ID,
                "profile_slug": "ultramic_384_evo",
                "workspace_name": "ultramic-384-evo-cafe",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _create_station_db(old_data_dir / "database" / "silvasonic.db", user_version=db_user_version)
    if include_model_in_data:
        (old_data_dir / "models" / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)

    if pre_existing_target_network_helper:
        nh_dir = root / "var" / "lib" / "silvasonic" / "network-helper"
        nh_dir.mkdir(parents=True, mode=0o700)
        os.chmod(nh_dir, 0o700)
        (nh_dir / "last_trial.json").write_text('{"trial": 1}\n', encoding="utf-8")

    # Stage 1 .env with single-quoted hash, double-quoted key, allowlisted and excluded keys.
    env_lines = [
        "# Stage 1 station environment",
        f"SILVASONIC_WORKSPACE_PATH={old_data_host}/",
        "SILVASONIC_RUNTIME_PATH=/run/silvasonic",
        "SILVASONIC_GATEWAY_HTTP_PORT=8080",
        "SILVASONIC_GATEWAY_USER=admin",
        f"SILVASONIC_GATEWAY_PASSWORD_HASH='{_TEST_GATEWAY_HASH}'",
        f'SILVASONIC_ENCRYPTION_KEY="{_TEST_ENCRYPTION_KEY}"',
        "SILVASONIC_API_WRITES_ENABLED=true",
        "SILVASONIC_ARCHIVE_BUDGET_BYTES=1250000000000",
        "SILVASONIC_ARCHIVE_BUDGET_START=2027-01-01",
        "SILVASONIC_ARCHIVE_BUDGET_END=2027-03-31",
        "SILVASONIC_HW_PRIMARY_PROFILE=ultramic_384_evo",
        "SILVASONIC_HW_SECONDARY_PROFILE=rode_nt_usb",
        "SILVASONIC_CLOUD_REMOTE_TYPE=webdav",
        "SILVASONIC_CLOUD_REMOTE_URL=https://cloud.example.invalid/remote.php/webdav/",
        "SILVASONIC_CLOUD_REMOTE_USER=station-sync",
        f'SILVASONIC_CLOUD_REMOTE_PASS="{_TEST_CLOUD_PASS}"',
        "SILVASONIC_REDIS_URL=redis://localhost:6379/0",
        "# SILVASONIC_FLEET_URL=https://fleet.example.invalid",
        f"# SILVASONIC_FLEET_TOKEN={_TEST_FLEET_TOKEN}",
        *(extra_env_lines or []),
    ]
    env_file = old_repo_dir / ".env"
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    os.chmod(env_file, 0o600)

    # Stage 1 leftovers from deploy/prototype/station.yml.
    j_leftover = root / _LEFTOVER_JOURNALD_REL
    j_leftover.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chmod(j_leftover.parent, 0o755)
    j_leftover.write_text("[Journal]\nStorage=persistent\nSystemMaxUse=500M\n", encoding="utf-8")
    os.chmod(j_leftover, 0o644)

    nh_leftover = root / _LEFTOVER_NETHELPER_DROPIN_REL
    nh_leftover.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chmod(nh_leftover.parent, 0o755)
    nh_leftover.write_text(
        "[Service]\nExecStart=\n"
        "ExecStart=/home/station/silvasonic/.venv/bin/python3 -m silvasonic.network_helper\n",
        encoding="utf-8",
    )
    os.chmod(nh_leftover, 0o644)

    if network_helper_enabled:
        nh_unit_dst = root / "etc" / "systemd" / "system" / "silvasonic-network-helper.service"
        nh_unit_dst.parent.mkdir(parents=True, exist_ok=True)
        nh_unit_dst.write_bytes(_NETWORK_HELPER_STAGE1_UNIT.read_bytes())
        os.chmod(nh_unit_dst, 0o644)

    bin_dir, log_file, systemctl_state, ss_state = _install_fake_tools(
        tmp_path,
        root=root,
        active_recorders=[_TEST_RECORDER_UNIT],
        caddy_version_output=caddy_version_output,
        caddy_exit_code=caddy_exit_code,
        include_rclone=include_rclone,
        ss_lines=ss_lines,
        podman_containers=podman_containers,
        podman_images=podman_images,
        exec_stop_removes_containers=exec_stop_removes_containers,
        user_linger_user=user,
        user_linger_enabled=user_linger_enabled,
        other_enabled_user_units=other_enabled_user_units,
        require_linger_for_user_session=require_linger_for_user_session,
        network_helper_enabled=network_helper_enabled,
        network_helper_active=network_helper_active,
        controller_reconcile_mode=controller_reconcile_mode,
        fail_systemctl_cmd=fail_systemctl_cmd,
        fail_once_systemctl_cmd=fail_once_systemctl_cmd,
        fail_recorder_modes=fail_recorder_modes,
    )

    if prebuilt_stage1 is not None:
        stage1_tarball, stage1_release = prebuilt_stage1
    else:
        stage1_tarball, stage1_release = _build_release_tarball(
            tmp_path,
            version="0.12.0",
            commit="a" * 40,
            stage=1,
        )
    models_list = _default_test_model_manifest() if stage2_models is None else stage2_models
    if prebuilt_stage2 is not None:
        stage2_tarball, stage2_release = prebuilt_stage2
    else:
        stage2_tarball, stage2_release = _build_release_tarball(
            tmp_path,
            version="0.13.0",
            commit="1" * 40,
            stage=2,
            min_schema_version=stage2_min_schema,
            target_schema_version=stage2_target_schema,
            models=models_list,
            venv_fail_import=venv_fail_import,
        )

    # Install Stage 1 release using the REAL deploy/native/install.py.
    if fast_stage1_install:
        mod_inst = _load_migrate_module()._install
        prev_path = os.environ.get("PATH")
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{prev_path or ''}"
        try:
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                rc_init = mod_inst.main(
                    [
                        "--root",
                        str(root),
                        "init-env",
                        "--data-root",
                        old_data_host,
                        "--runtime-path",
                        "/run/silvasonic",
                    ]
                )
                assert rc_init == 0
                rc_inst = mod_inst.main(
                    [
                        "--root",
                        str(root),
                        "install",
                        str(stage1_tarball),
                        "--check-timeout",
                        "5",
                    ]
                )
                assert rc_inst == 0
        finally:
            if prev_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = prev_path
    else:
        install_env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        init_proc = subprocess.run(
            [
                sys.executable,
                str(_INSTALL_SCRIPT),
                "--root",
                str(root),
                "init-env",
                "--data-root",
                old_data_host,
                "--runtime-path",
                "/run/silvasonic",
            ],
            capture_output=True,
            text=True,
            env=install_env,
            check=False,
        )
        assert init_proc.returncode == 0, init_proc.stdout + init_proc.stderr

        inst_proc = subprocess.run(
            [
                sys.executable,
                str(_INSTALL_SCRIPT),
                "--root",
                str(root),
                "install",
                str(stage1_tarball),
                "--check-timeout",
                "5",
            ],
            capture_output=True,
            text=True,
            env=install_env,
            check=False,
        )
        assert inst_proc.returncode == 0, inst_proc.stdout + inst_proc.stderr

    # Adjust recorder status if a test wants a non-recording Stage 1 state.
    if recorder_status_state != "recording":
        _write_recorder_status(
            root / "run" / "silvasonic",
            _TEST_INSTANCE_ID,
            release_id=stage1_release,
            state=recorder_status_state,
        )

    # Clear installer setup calls so test assertions see only migrate_station.py calls.
    if log_file.exists():
        log_file.unlink()

    server, health_url = _start_local_health_server(status_code=api_health_status)

    return Stage1Fixture(
        tmp_path=tmp_path,
        root=root,
        bin_dir=bin_dir,
        log_file=log_file,
        systemctl_state=systemctl_state,
        ss_state=ss_state,
        old_repo_host=old_repo_host,
        old_repo_dir=old_repo_dir,
        old_data_host=old_data_host,
        old_data_dir=old_data_dir,
        container_user=user,
        container_uid=uid,
        container_gid=gid,
        stage1_release=stage1_release,
        stage1_tarball=stage1_tarball,
        stage2_release=stage2_release,
        stage2_tarball=stage2_tarball,
        api_health_url=health_url,
        _health_server=server,
    )


_CACHED_MIGRATE_MODULE: Any = None


def _load_migrate_module(*, reload: bool = False) -> Any:
    global _CACHED_MIGRATE_MODULE
    if _CACHED_MIGRATE_MODULE is not None and not reload:
        mod = _CACHED_MIGRATE_MODULE
        mod._RUNTIME_SECRETS.clear()
        mod._ACTIVE_CREDENTIAL_SECRETS.clear()
        mod._STRUCTURAL_ARGV_VALUES.clear()
        return mod
    spec = importlib.util.spec_from_file_location("migrate_station", _MIGRATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["migrate_station"] = mod
    spec.loader.exec_module(mod)
    _CACHED_MIGRATE_MODULE = mod
    return mod


def _check_argv(fx: Stage1Fixture, *extra: str) -> list[str]:
    return [
        "--root",
        str(fx.root),
        "--old-repo",
        fx.old_repo_host,
        "check",
        "--tarball",
        str(fx.stage2_tarball),
        *extra,
    ]


@pytest.mark.unit
class TestMigrateCheck:
    """R1: ``check`` preconditions, multi-failure reporting, and zero-byte read-only guarantee."""

    def test_healthy_fixture_passes_and_writes_zero_bytes(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, include_rclone=False)
        try:
            before = _tree_digest(fx.root)
            code, out, _stderr = fx.run_migrate(_check_argv(fx))
            after = _tree_digest(fx.root)

            assert code == 0, out
            assert out["ok"] is True
            assert out["command"] == "check"
            assert out["dry_run"] is False
            assert out["already_migrated"] is False
            assert out["failed_preconditions"] == []
            assert out["current_release"] == fx.stage1_release
            assert out["target_release"] == fx.stage2_release
            assert out["user_version"] == 1
            assert out["recorder_instances"] == [_TEST_INSTANCE_ID]
            assert out["missing_models"] == []
            assert out["station_user"]["name"] == "silvasonic"
            assert out["station_user"]["exists"] is False
            assert out["station_user"]["will_create"] is True
            assert out["container_service"]["enabled"] is True
            assert out["container_service"]["active"] is True
            assert sorted(out["leftovers"]) == sorted(
                [f"/{_LEFTOVER_JOURNALD_REL}", f"/{_LEFTOVER_NETHELPER_DROPIN_REL}"]
            )
            assert out["rclone_available"] is False
            assert any("rclone" in w.lower() for w in out["warnings"])
            assert isinstance(out["plan"], list) and len(out["plan"]) >= 10
            assert before == after
            # Verify no -wal or -shm files were created beside sqlite DB, and
            # PRAGMA user_version read went through runuser as the DB owner.
            db_dir = fx.old_data_dir / "database"
            assert not (db_dir / "silvasonic.db-wal").exists()
            assert not (db_dir / "silvasonic.db-shm").exists()
            chk_calls = _read_calls(fx.log_file)
            assert any(
                c["tool"] == "runuser"
                and c["args"][:2] == ["-u", fx.container_user]
                and any("PRAGMA user_version" in tok for tok in c["args"])
                for c in chk_calls
            ), chk_calls
        finally:
            fx.close()

    def test_check_reads_live_wal_database_via_runuser_mode_ro(self, tmp_path: Path) -> None:
        """L6/R1: check takes mode=ro branch on a live WAL DB without modifying DB or WAL."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_min_schema=1, stage2_target_schema=2
        )
        db_path = fx.old_data_dir / "database" / "silvasonic.db"
        wal_path = fx.old_data_dir / "database" / "silvasonic.db-wal"
        writer = sqlite3.connect(db_path)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            # Bump user_version only inside the uncheckpointed WAL frame so only mode=ro
            # (never immutable=1) can observe user_version == 2.
            writer.execute("PRAGMA user_version = 2")
            writer.commit()
            assert wal_path.is_file() and wal_path.stat().st_size > 0

            before_db = db_path.read_bytes()
            before_wal = wal_path.read_bytes()
            shm_rel = str((fx.old_data_dir / "database" / "silvasonic.db-shm").relative_to(fx.root))
            before_root = _list_tree_entries(fx.root, exclude_prefixes=(shm_rel,))

            fx.log_file.unlink() if fx.log_file.exists() else None
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["user_version"] == 2
            assert db_path.read_bytes() == before_db
            assert wal_path.read_bytes() == before_wal
            assert _list_tree_entries(fx.root, exclude_prefixes=(shm_rel,)) == before_root

            chk_calls = _read_calls(fx.log_file)
            assert any(
                c["tool"] == "runuser"
                and c["args"][:2] == ["-u", fx.container_user]
                and any("PRAGMA user_version" in tok for tok in c["args"])
                for c in chk_calls
            ), chk_calls
        finally:
            writer.close()
            fx.close()

    def test_already_migrated_returns_zero(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            # Simulate a completed Stage 2 release + state.json.
            s2_dir = fx.root / "opt" / "silvasonic" / "releases" / fx.stage2_release
            s2_dir.mkdir(parents=True)
            (s2_dir / "manifest.json").write_text(
                json.dumps({"artifacts": [{"path": "venv/bin/python", "kind": "python_env"}]}),
                encoding="utf-8",
            )
            cur_link = fx.root / "opt" / "silvasonic" / "current"
            cur_link.unlink()
            cur_link.symlink_to(f"releases/{fx.stage2_release}")
            state_dir = fx.root / "etc" / "silvasonic" / "stage2-migration"
            state_dir.mkdir(parents=True, mode=0o700)
            (state_dir / "state.json").write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "target_release": fx.stage2_release,
                        "completed_steps": ["preflight_check", "verify_stage2"],
                    }
                ),
                encoding="utf-8",
            )

            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["already_migrated"] is True
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_1_fails_when_old_data_mismatches_station_env(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            other = fx.root / "home" / fx.container_user / "other-data"
            (other / "database").mkdir(parents=True)
            (other / "models" / "birdnet").mkdir(parents=True)
            _create_station_db(other / "database" / "silvasonic.db", user_version=1)
            (other / "models" / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(
                _check_argv(fx, "--old-data", f"/home/{fx.container_user}/other-data")
            )
            assert code == 3, out
            assert out["ok"] is False
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["current_stage1_and_station_env"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_2_fails_for_stage1_tarball(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            other_s1, _ = _build_release_tarball(
                tmp_path, version="0.12.1", commit="b" * 40, stage=1
            )
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(
                [
                    "--root",
                    str(fx.root),
                    "--old-repo",
                    fx.old_repo_host,
                    "check",
                    "--tarball",
                    str(other_s1),
                ]
            )
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["tarball_stage2"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_3_fails_on_old_caddy_version(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, caddy_version_output="v2.6.1 h1:old")
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["caddy_and_address"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_3_fails_when_other_process_listens_on_gateway_port(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            ss_lines=['LISTEN 0 4096 0.0.0.0:80 0.0.0.0:* users:(("nginx",pid=999,fd=6))'],
        )
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["caddy_and_address"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_3_allows_old_gateway_on_target_port(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            ss_lines=[
                'LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:(("rootlessport",pid=2222,fd=7))'
            ],
        )
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx, "--gateway-address", ":8080"))
            assert code == 0, out
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_3_allows_active_debian_caddy_and_rollback_restarts_it(
        self, tmp_path: Path
    ) -> None:
        """F2: active Debian caddy.service on :80 is allowed with warning and reloaded on RB."""
        fx = _setup_stage1_station(
            tmp_path,
            ss_lines=['LISTEN 0 4096 *:80 *:* users:(("caddy",pid=412,fd=7))'],
        )
        try:
            # First verify an unmanaged caddy listener while caddy.service is inactive still fails.
            before_inact = _tree_digest(fx.root)
            c_inact, o_inact, _ = fx.run_migrate(_check_argv(fx))
            assert c_inact == 3, o_inact
            assert [p["name"] for p in o_inact["failed_preconditions"]] == ["caddy_and_address"]
            assert _tree_digest(fx.root) == before_inact

            # Now mark Debian's caddy.service enabled & active with a pre-existing Caddyfile.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"]["caddy.service"] = {"active": True, "enabled": True}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            debian_caddyfile = fx.root / "etc" / "caddy" / "Caddyfile"
            debian_caddyfile.parent.mkdir(parents=True, exist_ok=True)
            debian_body = b':80 {\n\trespond "debian default"\n}\n'
            debian_caddyfile.write_bytes(debian_body)

            before_act = _tree_digest(fx.root)
            c_act, o_act, _ = fx.run_migrate(_check_argv(fx))
            assert c_act == 0, o_act
            assert any("caddy.service" in w for w in o_act["warnings"])
            assert _tree_digest(fx.root) == before_act

            # Round trip: forward + rollback must restore Debian Caddyfile and restart caddy.
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            fx.log_file.unlink()
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert debian_caddyfile.read_bytes() == debian_body
            rb_calls = _read_calls(fx.log_file)
            assert any(
                c["tool"] == "systemctl" and c["args"] == ["restart", "caddy.service"]
                for c in rb_calls
            ), f"expected systemctl restart caddy.service on rollback, got {rb_calls}"
        finally:
            fx.close()

    def test_precondition_4_fails_when_target_dir_has_unexpected_files(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            target = fx.root / "var" / "lib" / "silvasonic"
            target.mkdir(parents=True)
            (target / "stray.txt").write_text("stray", encoding="utf-8")
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["data_filesystem_and_target"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_4_allows_only_network_helper_in_target_dir(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, pre_existing_target_network_helper=True)
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 0, out
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_4_fails_on_cross_filesystem_move(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setattr(
                mod,
                "_path_st_dev",
                lambda p: 101 if "silvasonic-data" in str(p) else 202,
            )

            before = _tree_digest(fx.root)
            buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", buf)
            code = mod.main(_check_argv(fx))
            out = json.loads(buf.getvalue())
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["data_filesystem_and_target"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_5_fails_on_insufficient_free_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            # Grow the SQLite database to ~2 MiB so the 2 * db_size factor is clearly distinct
            # from 1 * db_size and from the 1 GiB baseline.
            db_path = fx.old_data_dir / "database" / "silvasonic.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE blob_pad (id INTEGER PRIMARY KEY, payload BLOB)")
                conn.executemany(
                    "INSERT INTO blob_pad (payload) VALUES (?)",
                    [(b"x" * 65536,) for _ in range(36)],
                )
                conn.commit()
            finally:
                conn.close()
            db_bytes = db_path.stat().st_size
            assert db_bytes >= 2 * 1024 * 1024, db_bytes
            one_gib = 1024 * 1024 * 1024

            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            for free_val in (
                512 * 1024 * 1024,
                one_gib + db_bytes,
                one_gib + 2 * db_bytes - 1,
            ):
                monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p, v=free_val: v)
                before = _tree_digest(fx.root)
                buf = io.StringIO()
                monkeypatch.setattr(sys, "stdout", buf)
                code = mod.main(_check_argv(fx))
                out = json.loads(buf.getvalue())
                assert code == 3, (free_val, out)
                names = [p["name"] for p in out["failed_preconditions"]]
                assert names == ["free_space"], (free_val, names)
                assert _tree_digest(fx.root) == before

            # Exact boundary 2 * db_size + 1 GiB passes.
            monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p: one_gib + 2 * db_bytes)
            before_ok = _tree_digest(fx.root)
            buf_ok = io.StringIO()
            monkeypatch.setattr(sys, "stdout", buf_ok)
            code_ok = mod.main(_check_argv(fx))
            out_ok = json.loads(buf_ok.getvalue())
            assert code_ok == 0, out_ok
            assert _tree_digest(fx.root) == before_ok
        finally:
            fx.close()

    def test_precondition_6_fails_on_bad_encryption_key_or_conflict(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            # Existing encryption-key with different content fails precondition 6.
            cred_dir = fx.root / "etc" / "silvasonic" / "credentials"
            cred_dir.mkdir(parents=True, mode=0o700)
            other_key = base64.urlsafe_b64encode(b"fedcba9876543210fedcba9876543210").decode(
                "ascii"
            )
            (cred_dir / "encryption-key").write_text(other_key, encoding="utf-8")
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["old_env_and_encryption_key"]
            assert other_key not in json.dumps(out)
            assert _TEST_ENCRYPTION_KEY not in json.dumps(out)
            assert _tree_digest(fx.root) == before

            # Invalid encryption key shape and missing gateway hash also fail precondition 6.
            (cred_dir / "encryption-key").unlink()
            cred_dir.rmdir()
            (fx.old_repo_dir / ".env").write_text(
                'SILVASONIC_ENCRYPTION_KEY="not-a-valid-fernet-key"\n',
                encoding="utf-8",
            )
            before2 = _tree_digest(fx.root)
            code2, out2, _ = fx.run_migrate(_check_argv(fx))
            assert code2 == 3, out2
            names2 = [p["name"] for p in out2["failed_preconditions"]]
            assert set(names2) == {"old_env_and_encryption_key"}
            assert _tree_digest(fx.root) == before2
        finally:
            fx.close()

    def test_precondition_7_warns_on_missing_model_and_clears_with_cache(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 0, out
            assert out["failed_preconditions"] == []
            assert len(out["missing_models"]) == 1
            assert out["missing_models"][0]["id"] == "birdnet-synth-v1"
            assert out["missing_models_total_bytes"] == len(_TEST_MODEL_BYTES)
            assert any("birdnet-synth-v1" in w for w in out["warnings"]), out["warnings"]
            assert _tree_digest(fx.root) == before

            # --allow-model-download remains accepted for backwards compatibility.
            code2, out2, _ = fx.run_migrate(_check_argv(fx, "--allow-model-download"))
            assert code2 == 0, json.dumps(out2, indent=1)
            assert len(out2["missing_models"]) == 1
            assert _tree_digest(fx.root) == before

            # With --models-cache holding the hash-verified model: passes with 0 missing.
            cache_dir = tmp_path / "models-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)
            code3, out3, _ = fx.run_migrate(_check_argv(fx, "--models-cache", str(cache_dir)))
            assert code3 == 0, out3
            assert out3["missing_models"] == []
            assert out3["missing_models_total_bytes"] == 0
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_8_fails_when_database_missing_or_corrupt(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            (fx.old_data_dir / "database" / "silvasonic.db").write_bytes(b"not-a-sqlite-file")
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["database_readable"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_9_fails_when_recorder_not_recording(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, recorder_status_state="standby")
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["recorders_recording"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_10_fails_when_audio_group_missing(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, include_audio_group=False)
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["station_user_and_audio_group"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_multiple_failing_preconditions_are_all_listed_together(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            caddy_version_output="v2.6.1 h1:old",
            include_model_in_data=False,
            recorder_status_state="standby",
            include_audio_group=False,
        )
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            names = {p["name"] for p in out["failed_preconditions"]}
            assert names == {
                "caddy_and_address",
                "recorders_recording",
                "station_user_and_audio_group",
            }
            assert len(out["missing_models"]) == 1
            assert any("birdnet-synth-v1" in w for w in out["warnings"])
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_legacy_etc_silvasonic_recorder_file_warned_and_kept_untouched(
        self, tmp_path: Path
    ) -> None:
        """F8: old root-owned file in /etc/silvasonic/recorder/ is warned and left untouched."""
        fx = _setup_stage1_station(tmp_path)
        try:
            legacy_dir = fx.root / "etc" / "silvasonic" / "recorder"
            legacy_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
            legacy_file = legacy_dir / "trial-mic.json"
            legacy_bytes = b'{"legacy": "trial"}\n'
            legacy_file.write_bytes(legacy_bytes)
            os.chmod(legacy_file, 0o644)

            before_chk = _tree_digest(fx.root)
            code_chk, out_chk, _ = fx.run_migrate(_check_argv(fx))
            assert code_chk == 0, out_chk
            assert _tree_digest(fx.root) == before_chk
            warnings_blob = "\n".join(out_chk["warnings"])
            assert "/etc/silvasonic/recorder" in warnings_blob
            assert "trial-mic.json" in warnings_blob

            code_fwd, out_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert code_fwd == 0, out_fwd
            assert legacy_file.is_file()
            assert legacy_file.read_bytes() == legacy_bytes

            code_rb, out_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb == 0, out_rb
            assert legacy_file.is_file()
            assert legacy_file.read_bytes() == legacy_bytes
        finally:
            fx.close()

    def test_precondition_1_fails_when_current_is_stage2_without_completed_state(
        self, tmp_path: Path
    ) -> None:
        """F10: precondition 1 fails if current is already Stage 2 with no completed state."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Put a different Stage 2 release in place and point current to it without state.json
            # so precondition 1 fails alone (avoiding tarball_stage2's same-release check).
            s2_rel = "0.13.0+eeeeeeee"
            s2_dir = fx.root / "opt" / "silvasonic" / "releases" / s2_rel
            (s2_dir / "venv" / "bin").mkdir(parents=True, exist_ok=True)
            (s2_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.1.0",
                        "release_id": s2_rel,
                        "artifacts": [{"path": "venv/bin/python", "kind": "python_env"}],
                    }
                ),
                encoding="utf-8",
            )
            cur = fx.root / "opt" / "silvasonic" / "current"
            cur.unlink()
            cur.symlink_to(f"releases/{s2_rel}")

            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 3, out
            assert out["already_migrated"] is False
            names = [p["name"] for p in out["failed_preconditions"]]
            assert names == ["current_stage1_and_station_env"]
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_precondition_2_fails_for_same_release_or_invalid_manifest(
        self, tmp_path: Path
    ) -> None:
        """F10: precondition 2 fails when tarball matches current release or manifest is invalid."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Subcase A: Stage 2 tarball carrying the same release_id as current.
            same_tarball, _ = _build_release_tarball(
                tmp_path / "same_rel",
                version="0.12.0",
                commit="a" * 40,
                stage=2,
            )
            before_a = _tree_digest(fx.root)
            code_a, out_a, _ = fx.run_migrate(
                [
                    "--root",
                    str(fx.root),
                    "--old-repo",
                    fx.old_repo_host,
                    "check",
                    "--tarball",
                    str(same_tarball),
                ]
            )
            assert code_a == 3, out_a
            names_a = [p["name"] for p in out_a["failed_preconditions"]]
            assert names_a == ["tarball_stage2"]
            assert _tree_digest(fx.root) == before_a

            # Subcase B: Tarball with invalid/corrupt manifest JSON.
            bad_tar = tmp_path / "corrupt-manifest.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                payload = b"{not valid json"
                ti = tarfile.TarInfo(name="manifest.json")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            before_b = _tree_digest(fx.root)
            code_b, out_b, _ = fx.run_migrate(
                [
                    "--root",
                    str(fx.root),
                    "--old-repo",
                    fx.old_repo_host,
                    "check",
                    "--tarball",
                    str(bad_tar),
                ]
            )
            assert code_b == 3, out_b
            names_b = [p["name"] for p in out_b["failed_preconditions"]]
            assert names_b == ["tarball_stage2"]
            assert _tree_digest(fx.root) == before_b
        finally:
            fx.close()

    def test_precondition_6_empty_gateway_hash_alone_and_fleet_url_token_edges(
        self, tmp_path: Path
    ) -> None:
        """F10: precondition 6 covers empty hash alone, fleet URL without token, orphan token."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Subcase A: valid encryption key, empty gateway hash alone -> exit 3.
            (fx.old_repo_dir / ".env").write_text(
                f'SILVASONIC_ENCRYPTION_KEY="{_TEST_ENCRYPTION_KEY}"\n'
                "SILVASONIC_GATEWAY_PASSWORD_HASH=''\n",
                encoding="utf-8",
            )
            before_a = _tree_digest(fx.root)
            code_a, out_a, _ = fx.run_migrate(_check_argv(fx))
            assert code_a == 3, out_a
            names_a = [p["name"] for p in out_a["failed_preconditions"]]
            assert names_a == ["old_env_and_encryption_key"]
            assert _tree_digest(fx.root) == before_a

            # Subcase B: SILVASONIC_FLEET_URL set without SILVASONIC_FLEET_TOKEN -> exit 3.
            (fx.old_repo_dir / ".env").write_text(
                f'SILVASONIC_ENCRYPTION_KEY="{_TEST_ENCRYPTION_KEY}"\n'
                f"SILVASONIC_GATEWAY_PASSWORD_HASH='{_TEST_GATEWAY_HASH}'\n"
                'SILVASONIC_FLEET_URL="https://fleet.example.invalid"\n',
                encoding="utf-8",
            )
            before_b = _tree_digest(fx.root)
            code_b, out_b, _ = fx.run_migrate(_check_argv(fx))
            assert code_b == 3, out_b
            names_b = [p["name"] for p in out_b["failed_preconditions"]]
            assert names_b == ["old_env_and_encryption_key"]
            assert _tree_digest(fx.root) == before_b

            # Subcase C: orphan SILVASONIC_FLEET_TOKEN without URL -> exit 0 + warning, no leak.
            (fx.old_repo_dir / ".env").write_text(
                f'SILVASONIC_ENCRYPTION_KEY="{_TEST_ENCRYPTION_KEY}"\n'
                f"SILVASONIC_GATEWAY_PASSWORD_HASH='{_TEST_GATEWAY_HASH}'\n"
                f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'\n",
                encoding="utf-8",
            )
            before_c = _tree_digest(fx.root)
            code_c, out_c, _ = fx.run_migrate(_check_argv(fx))
            assert code_c == 0, out_c
            assert any("SILVASONIC_FLEET_TOKEN" in w for w in out_c["warnings"])
            assert _TEST_FLEET_TOKEN not in json.dumps(out_c)
            assert _tree_digest(fx.root) == before_c
        finally:
            fx.close()


def _forward_argv(fx: Stage1Fixture, *extra: str) -> list[str]:
    return [
        "--root",
        str(fx.root),
        "--old-repo",
        fx.old_repo_host,
        "forward",
        "--tarball",
        str(fx.stage2_tarball),
        "--check-timeout",
        "5",
        *extra,
    ]


def _snapshot_tree_files(base: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for p in sorted(base.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(base).as_posix()] = p.read_bytes()
    return out


@pytest.mark.unit
class TestMigrateForwardAndFleet:
    """R2 & R3: ``forward`` happy path against real ``install.py``, users, and fleet modes."""

    def test_forward_happy_path_order_runuser_files_and_marker(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            before_data_files = _snapshot_tree_files(fx.old_data_dir)
            code, out, _stderr = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["command"] == "forward"
            assert out["dry_run"] is False
            assert out["recording"] is True
            assert out["failed_step"] is None
            assert isinstance(out["recording_gap_s"], (int, float))
            assert out["recording_gap_s"] >= 0.0
            assert len(out["completed_steps"]) == 14
            assert out["completed_steps"][-1] == "verify_stage2"

            calls = _read_calls(fx.log_file)

            # Every systemctl --user and podman call went through runuser with XDG/DBUS env.
            expected_xdg = f"/run/user/{fx.container_uid}"
            expected_dbus = f"unix:path=/run/user/{fx.container_uid}/bus"
            user_sc_calls = [c for c in calls if c["tool"] == "systemctl" and "--user" in c["args"]]
            sys_sc_calls = [
                c for c in calls if c["tool"] == "systemctl" and "--user" not in c["args"]
            ]
            podman_calls = [c for c in calls if c["tool"] == "podman"]
            assert user_sc_calls, calls
            assert sys_sc_calls, calls
            assert podman_calls, calls
            for c in [*user_sc_calls, *podman_calls]:
                assert c["via_runuser"] == fx.container_user, c
                assert c["xdg"] == expected_xdg, c
                assert c["dbus"] == expected_dbus, c
            for c in sys_sc_calls:
                assert c["via_runuser"] is None, c
            runuser_calls = [c for c in calls if c["tool"] == "runuser"]
            assert any(
                a[:2] == ["-u", fx.container_user]
                and "systemctl" in a
                and "--user" in a
                and "disable" in a
                for a in (c["args"] for c in runuser_calls)
            )
            assert any(
                a[:2] == ["-u", fx.container_user] and "podman" in a and "stop" in a
                for a in (c["args"] for c in runuser_calls)
            )
            # Every SQLite access (Step 1 PRAGMA user_version, Step 3 VACUUM INTO) ran via runuser.
            assert any(
                a[:2] == ["-u", fx.container_user]
                and any("PRAGMA user_version" in tok for tok in a)
                for a in (c["args"] for c in runuser_calls)
            )
            assert any(
                a[:2] == ["-u", fx.container_user] and any("VACUUM INTO" in tok for tok in a)
                for a in (c["args"] for c in runuser_calls)
            )

            # Exact ordering from call log:
            # 1. containers stopped before VACUUM INTO snapshot
            idx_disable = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "systemctl" and "--user" in c["args"] and "disable" in c["args"]
            )
            idx_podman_stop = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "podman" and c["args"][:1] == ["stop"]
            )
            idx_vacuum = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "runuser" and any("VACUUM INTO" in tok for tok in c["args"])
            )
            assert idx_disable < idx_podman_stop < idx_vacuum

            # 2. credentials written BEFORE Recorder stop, and Recorder stop BEFORE rename.
            idx_rec_stop = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
            )
            rec_stop_entry = calls[idx_rec_stop]
            assert rec_stop_entry["has_encryption_key"] is True
            assert rec_stop_entry["has_gateway_env"] is True
            assert rec_stop_entry["new_data_exists"] is False
            assert idx_vacuum < idx_rec_stop

            # 3. First install (--no-start-target --containers-stopped) ran BEFORE Recorder start,
            #    setting stage2_start_pending=True and switching current to Stage 2.
            idx_rec_start = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "systemctl" and c["args"] == ["start", _TEST_RECORDER_UNIT]
            )
            rec_start_entry = calls[idx_rec_start]
            assert idx_rec_stop < idx_rec_start
            assert rec_start_entry["new_data_exists"] is True
            assert rec_start_entry["current_release"] == fx.stage2_release
            assert rec_start_entry["stage2_start_pending"] is True

            # 4. Recorder start BEFORE second install's silvasonic.target restart.
            idx_target_restart = next(
                i
                for i, c in enumerate(calls)
                if c["tool"] == "systemctl" and c["args"] == ["restart", "silvasonic.target"]
            )
            assert idx_rec_start < idx_target_restart

            # useradd created silvasonic system user.
            useradd_calls = [c["args"] for c in calls if c["tool"] == "useradd"]
            assert len(useradd_calls) == 1
            assert "--system" in useradd_calls[0]
            assert "--no-create-home" in useradd_calls[0]
            assert "/var/lib/silvasonic" in useradd_calls[0]
            assert useradd_calls[0][-1] == "silvasonic"

            # Data tree at /var/lib/silvasonic holds every pre-existing file byte-identical.
            new_data_dir = fx.root / "var" / "lib" / "silvasonic"
            assert new_data_dir.is_dir()
            assert not fx.old_data_dir.exists()
            for rel, content in before_data_files.items():
                assert (new_data_dir / rel).read_bytes() == content, rel

            # Encryption key equals unwrapped value; installer generated no other.
            enc_file = fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key"
            assert enc_file.read_text(encoding="utf-8") == _TEST_ENCRYPTION_KEY
            assert (enc_file.stat().st_mode & 0o777) == 0o600
            assert (enc_file.parent.stat().st_mode & 0o777) == 0o700

            # gateway.env holds unwrapped hash without quotes and no Stage 1 port 8080.
            gw_file = fx.root / "etc" / "silvasonic" / "gateway.env"
            gw_text = gw_file.read_text(encoding="utf-8")
            assert (gw_file.stat().st_mode & 0o777) == 0o600
            assert f"SILVASONIC_GATEWAY_PASSWORD_HASH={_TEST_GATEWAY_HASH}\n" in gw_text
            assert "'" not in gw_text and '"' not in gw_text
            assert "SILVASONIC_GATEWAY_ADDRESS" not in gw_text
            assert "8080" not in gw_text

            # station.env holds allowlisted keys unquoted and none of the excluded keys.
            st_env_file = fx.root / "etc" / "silvasonic" / "station.env"
            st_env_text = st_env_file.read_text(encoding="utf-8")
            assert (st_env_file.stat().st_mode & 0o777) == 0o640
            assert "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n" in st_env_text
            assert "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n" in st_env_text
            assert "SILVASONIC_API_WRITES_ENABLED=true\n" in st_env_text
            assert "SILVASONIC_ARCHIVE_BUDGET_BYTES=1250000000000\n" in st_env_text
            assert "SILVASONIC_ARCHIVE_BUDGET_START=2027-01-01\n" in st_env_text
            assert "SILVASONIC_ARCHIVE_BUDGET_END=2027-03-31\n" in st_env_text
            for forbidden in (
                "SILVASONIC_REDIS_",
                "SILVASONIC_HW_PRIMARY_PROFILE",
                "SILVASONIC_HW_SECONDARY_PROFILE",
                "SILVASONIC_GATEWAY_",
                "SILVASONIC_FLEET_",
                "SILVASONIC_ENCRYPTION_KEY",
                "SILVASONIC_CLOUD_REMOTE_",
            ):
                assert forbidden not in st_env_text, forbidden

            # Both leftovers moved into state directory.
            state_dir = fx.root / "etc" / "silvasonic" / "stage2-migration"
            assert (state_dir.stat().st_mode & 0o777) == 0o700
            assert not (fx.root / _LEFTOVER_JOURNALD_REL).exists()
            assert not (fx.root / _LEFTOVER_NETHELPER_DROPIN_REL).exists()
            leftover_backups = list((state_dir / "leftovers").iterdir())
            assert len(leftover_backups) == 2

            # Installer pending marker is cleared (ADR-0056 P2: /var/lib/silvasonic-install/).
            managed = json.loads(
                (
                    fx.root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
                ).read_text(encoding="utf-8")
            )
            assert managed.get("stage2_start_pending") is False

            # state.json is 0600 and completed; snapshot exists beside old_data.
            state_file = state_dir / "state.json"
            assert (state_file.stat().st_mode & 0o777) == 0o600
            state_doc = json.loads(state_file.read_text(encoding="utf-8"))
            assert state_doc["status"] == "completed"
            snap_path = Path(state_doc["snapshot_path"])
            assert snap_path.is_file()
            assert snap_path.parent == fx.old_data_dir.parent

            # R3 no-fleet check: neither fleet.env nor fleet-token exists.
            assert not (fx.root / "etc" / "silvasonic" / "fleet.env").exists()
            assert not (fx.root / "etc" / "silvasonic" / "credentials" / "fleet-token").exists()
        finally:
            fx.close()

    def test_forward_when_login_user_already_is_station_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            chown_calls: list[Path] = []
            orig_chown = mod._chown_tree_nofollow

            def _spy_chown(path: Path, uid: int, gid: int, **kw: Any) -> None:
                chown_calls.append(path)
                orig_chown(path, uid, gid, **kw)

            monkeypatch.setattr(mod, "_chown_tree_nofollow", _spy_chown)
            code, out = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--station-user", fx.container_user), monkeypatch
            )
            assert code == 0, out
            calls = _read_calls(fx.log_file)
            assert not any(c["tool"] == "useradd" for c in calls)
            assert chown_calls == [], (
                f"unexpected chown when station_user == login_user: {chown_calls}"
            )
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["created_station_user"] is False
            assert state_doc["ownership_changed"] is False
        finally:
            fx.close()

    def test_forward_preserves_existing_target_network_helper_and_reenables_unit(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            network_helper_enabled=True,
            network_helper_active=True,
            pre_existing_target_network_helper=True,
        )
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx, "--gateway-address", ":8443"))
            assert code == 0, out
            nh_dir = fx.root / "var" / "lib" / "silvasonic" / "network-helper"
            assert (nh_dir / "last_trial.json").read_text(encoding="utf-8") == '{"trial": 1}\n'
            assert (nh_dir.stat().st_mode & 0o777) == 0o700

            gw_text = (fx.root / "etc" / "silvasonic" / "gateway.env").read_text(encoding="utf-8")
            assert "SILVASONIC_GATEWAY_ADDRESS=:8443\n" in gw_text

            calls = _read_calls(fx.log_file)
            assert (fx.root / "etc" / "silvasonic" / "network-helper.enabled").is_file()
            assert (
                (fx.root / "etc" / "silvasonic" / "network-helper.enabled").stat().st_mode & 0o777
            ) == 0o644
            assert not any(
                c["tool"] == "systemctl"
                and c["args"] == ["reenable", "silvasonic-network-helper.service"]
                for c in calls
            )
            assert any(
                c["tool"] == "systemctl"
                and c["args"] == ["restart", "silvasonic-network-helper.service"]
                for c in calls
            )
        finally:
            fx.close()

    def test_forward_with_fleet_writes_fleet_env_and_token_with_strict_modes(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            extra_env_lines=[
                'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
                f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
                "SILVASONIC_FLEET_REPORT_INTERVAL_S=120",
                "SILVASONIC_FLEET_ALLOW_HTTP=false",
            ],
        )
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out

            fleet_env = fx.root / "etc" / "silvasonic" / "fleet.env"
            fleet_token = fx.root / "etc" / "silvasonic" / "credentials" / "fleet-token"
            assert fleet_env.is_file()
            assert fleet_token.is_file()
            assert (fleet_env.stat().st_mode & 0o777) == 0o640
            assert (fleet_token.stat().st_mode & 0o777) == 0o600

            env_text = fleet_env.read_text(encoding="utf-8")
            assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid\n" in env_text
            assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=120\n" in env_text
            assert "SILVASONIC_FLEET_ALLOW_HTTP=false\n" in env_text
            assert _TEST_FLEET_TOKEN not in env_text
            assert fleet_token.read_text(encoding="utf-8") == _TEST_FLEET_TOKEN

            # Token appears in NO other file under etc/ or opt/.
            for root_sub in (fx.root / "etc", fx.root / "opt"):
                for p in root_sub.rglob("*"):
                    if not p.is_file() or p.is_symlink() or p == fleet_token:
                        continue
                    assert _TEST_FLEET_TOKEN not in p.read_text(
                        encoding="utf-8", errors="replace"
                    ), p
        finally:
            fx.close()

    def test_step13_fails_without_rollback_when_controller_never_reconciles(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, controller_reconcile_mode="never_reconcile")
        try:
            code, out, _ = fx.run_migrate(
                [
                    "--root",
                    str(fx.root),
                    "--old-repo",
                    fx.old_repo_host,
                    "forward",
                    "--tarball",
                    str(fx.stage2_tarball),
                    "--check-timeout",
                    "0.5",
                ]
            )
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "verify_stage2"
            assert out["recording"] is True
            assert (fx.root / "var" / "lib" / "silvasonic").is_dir()
        finally:
            fx.close()

    def test_step13_fails_without_rollback_when_recorder_config_missing_after_reconcile(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, controller_reconcile_mode="delete_config")
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "verify_stage2"
            assert out["recording"] is True
        finally:
            fx.close()

    def test_step13_reports_recording_false_when_config_deleted_and_recorder_stands_by(
        self, tmp_path: Path
    ) -> None:
        """F5d: when Controller deletes config and Recorder enters standby, recording is False."""
        fx = _setup_stage1_station(tmp_path, controller_reconcile_mode="delete_config_and_standby")
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "verify_stage2"
            assert out["recording"] is False, out
        finally:
            fx.close()

    def test_recording_gap_s_excludes_second_recorder_delay_and_polling(
        self, tmp_path: Path
    ) -> None:
        """F4: recording_gap_s measures Step 7 stop to earliest new segment, not second delay."""
        fx = _setup_stage1_station(tmp_path)
        try:
            second_id = "0869-0389-00000000D00D"
            second_unit = f"silvasonic-recorder@{second_id}.service"
            (fx.old_data_dir / "config" / "recorder" / f"{second_id}.json").write_text(
                json.dumps(
                    {
                        "contract_version": 1,
                        "revision": 1,
                        "instance_id": second_id,
                        "profile_slug": "ultramic_384_evo",
                        "workspace_name": "ultramic-384-evo-d00d",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            pid2 = int(s_doc["next_pid"])
            s_doc["next_pid"] = pid2 + 1
            s_doc["units"][second_unit] = {"enabled": True, "active": True, "pid": pid2}
            # Delay ONLY the second Recorder by 1.8 s on Stage 2 start.
            s_doc["recorder_start_delays"] = {second_unit: 1.8}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            proc2 = fx.root / "proc" / str(pid2)
            proc2.mkdir(parents=True, exist_ok=True)
            (proc2 / "status").write_text(
                f"Name:\tsilvasonic-recorder\n"
                f"Uid:\t{fx.container_uid}\t{fx.container_uid}\t{fx.container_uid}\t{fx.container_uid}\n",
                encoding="utf-8",
            )
            (proc2 / "exe").symlink_to(
                fx.root
                / "opt"
                / "silvasonic"
                / "releases"
                / fx.stage1_release
                / "bin"
                / "silvasonic-recorder"
            )
            st2_dir = fx.root / "run" / "silvasonic" / second_id
            st2_dir.mkdir(parents=True, exist_ok=True)
            (st2_dir / "status.json").write_text(
                json.dumps(
                    {
                        "contract_version": 1,
                        "service": "recorder",
                        "instance_id": second_id,
                        "timestamp": time.time(),
                        "health": {"status": "ok", "live": True, "components": {}},
                        "activity": "recording",
                        "meta": {},
                        "interval_s": 10.0,
                        "version": fx.stage1_release,
                        "recorder": {
                            "state": "recording",
                            "start_count": 1,
                            "frames_dropped": 0,
                            "segments_promoted": 5,
                        },
                    }
                ),
                encoding="utf-8",
            )

            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["recording"] is True

            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            stopped_wall = float(state_doc["recorders_stopped_wall_s"])
            cafe_ts = float(
                json.loads(
                    (fx.root / "run" / "silvasonic" / _TEST_INSTANCE_ID / "status.json").read_text(
                        encoding="utf-8"
                    )
                )["timestamp"]
            )
            d00d_ts = float(
                json.loads(
                    (fx.root / "run" / "silvasonic" / second_id / "status.json").read_text(
                        encoding="utf-8"
                    )
                )["timestamp"]
            )
            assert d00d_ts - cafe_ts >= 1.5
            gap_s = float(out["recording_gap_s"])
            expected_gap = max(0.0, round(cafe_ts - stopped_wall, 3))
            assert abs(gap_s - expected_gap) < 0.25, (
                f"recording_gap_s={gap_s}s != earliest Recorder gap {expected_gap}s "
                f"(second Recorder gap was {round(d00d_ts - stopped_wall, 3)}s)"
            )
        finally:
            fx.close()

    def test_recording_gap_s_uses_last_segment_at_when_earlier_than_status_timestamp(
        self, tmp_path: Path
    ) -> None:
        """F5b: exercise the recorder.last_segment_at branch when a segment already promoted."""
        fx = _setup_stage1_station(tmp_path)
        try:
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            # Delay status.json write by 1.0 s while placing last_segment_at 0.7 s earlier
            # (still strictly after Step 7 stopped the Recorder).
            s_doc["recorder_start_delays"] = {_TEST_RECORDER_UNIT: 1.0}
            s_doc["recorder_last_segment_offsets"] = {_TEST_RECORDER_UNIT: -0.7}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            stopped_wall = float(state_doc["recorders_stopped_wall_s"])
            status_doc = json.loads(
                (fx.root / "run" / "silvasonic" / _TEST_INSTANCE_ID / "status.json").read_text(
                    encoding="utf-8"
                )
            )
            status_ts = float(status_doc["timestamp"])
            seg_iso = str(status_doc["recorder"]["last_segment_at"])
            seg_ts = dt.datetime.fromisoformat(seg_iso.replace("Z", "+00:00")).timestamp()
            assert seg_ts >= stopped_wall
            assert status_ts - seg_ts >= 0.65

            gap_s = float(out["recording_gap_s"])
            expected_seg_gap = max(0.0, round(seg_ts - stopped_wall, 3))
            status_gap = max(0.0, round(status_ts - stopped_wall, 3))
            assert abs(gap_s - expected_seg_gap) < 0.1, (
                f"expected last_segment_at gap {expected_seg_gap}s, got {gap_s}s "
                f"(status timestamp gap was {status_gap}s)"
            )
            assert status_gap - gap_s >= 0.65
        finally:
            fx.close()

    def test_zero_active_recorders_warns_and_reports_recording_false(self, tmp_path: Path) -> None:
        """L2: zero active Recorders warns in check and reports recording=False."""
        fx = _setup_stage1_station(tmp_path)
        try:
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"][_TEST_RECORDER_UNIT]["active"] = False
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["active_recorders"] == []
            assert any("no active" in w.lower() for w in o_chk["warnings"]), o_chk["warnings"]

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            assert o_fwd["recording"] is False, o_fwd
            assert "recording_gap_s" not in o_fwd, o_fwd

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is False, o_rb
        finally:
            fx.close()

    def test_first_install_argv_flags_and_no_sqlite3_outside_runuser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: assert exact Step 10 install.py argv flags and zero sqlite3 outside runuser."""
        # 1. Static check: migrate_station.py itself never imports sqlite3.
        tree = ast.parse(_MIGRATE_SCRIPT.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "sqlite3" for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "sqlite3"

        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            # 2. Forbid any direct sqlite3.connect inside the migrate_station.py process.
            def _forbid_direct_sqlite(*_a: Any, **_k: Any) -> Any:
                raise AssertionError("direct sqlite3.connect outside runuser is forbidden")

            monkeypatch.setattr(sqlite3, "connect", _forbid_direct_sqlite)

            # 3. Record every child argv spawned by migrate_station.py and in-process install.py.
            spawned_argvs: list[list[str]] = []
            real_popen = subprocess.Popen

            def _spy_popen(args: Any, *p_args: Any, **p_kwargs: Any) -> Any:
                if isinstance(args, (list, tuple)):
                    spawned_argvs.append([str(a) for a in args])
                return real_popen(args, *p_args, **p_kwargs)

            monkeypatch.setattr(subprocess, "Popen", _spy_popen)

            def _run_inproc(argv: list[str]) -> tuple[int, dict[str, Any]]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = mod.main(argv)
                return rc, json.loads(buf.getvalue())

            c_chk, o_chk = _run_inproc(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["user_version"] == 1

            fwd_start_idx = len(spawned_argvs)
            c_fwd, o_fwd = _run_inproc(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            fwd_argvs = spawned_argvs[fwd_start_idx:]

            c_rb, o_rb = _run_inproc(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["database_restored"] is True

            # Verify exact installer child argv for Step 10 (first install) and Step 12 (second).
            install_calls = [
                (idx, a)
                for idx, a in enumerate(fwd_argvs)
                if str(_INSTALL_SCRIPT) in a and "install" in a
            ]
            assert len(install_calls) == 2, install_calls
            idx_first_inst, first_argv = install_calls[0]
            idx_second_inst, second_argv = install_calls[1]
            assert "--no-start-target" in first_argv, first_argv
            assert "--containers-stopped" in first_argv, first_argv
            assert str(fx.stage2_tarball) in first_argv, first_argv
            assert "--no-start-target" not in second_argv, second_argv
            assert "--containers-stopped" in second_argv, second_argv
            assert str(fx.stage2_tarball) in second_argv, second_argv

            idx_rec_start = next(
                idx
                for idx, a in enumerate(fwd_argvs)
                if a[:3] == ["systemctl", "start", _TEST_RECORDER_UNIT]
            )
            assert idx_first_inst < idx_rec_start < idx_second_inst

            # No secret ever appears in any install.py child argv.
            all_installer_argvs = [a for a in spawned_argvs if str(_INSTALL_SCRIPT) in a]
            assert len(all_installer_argvs) >= 4
            joined_installer = "\n".join(" ".join(a) for a in all_installer_argvs)
            for secret in (_TEST_ENCRYPTION_KEY, _TEST_GATEWAY_HASH, _TEST_CLOUD_PASS):
                assert secret not in joined_installer

            # Every child invocation referencing SQLite / user_version / VACUUM ran via runuser.
            sqlite_argvs = [
                a
                for a in spawned_argvs
                if any(
                    tok in arg
                    for arg in a
                    for tok in ("sqlite3", "VACUUM INTO", "PRAGMA user_version", "silvasonic.db")
                )
            ]
            assert sqlite_argvs, "expected SQLite commands via runuser"
            for a in sqlite_argvs:
                assert Path(a[0]).name == "runuser" and a[1:3] == ["-u", fx.container_user], a
        finally:
            fx.close()


def _rollback_argv(fx: Stage1Fixture, *extra: str) -> list[str]:
    return [
        "--root",
        str(fx.root),
        "rollback",
        "--check-timeout",
        "5",
        *extra,
    ]


def _read_db_version_and_tables(db_path: Path) -> tuple[int, list[str]]:
    uri = f"file:{db_path}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = sorted(
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )
        return ver, tables
    finally:
        conn.close()


def _list_tree_entries(base: Path, *, exclude_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    """Return relative path -> content/mode/dir/symlink signature for exact tree diffing."""
    entries: dict[str, str] = {}
    if not base.exists():
        return entries
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(base).as_posix()
        if rel_dir != "." and any(
            rel_dir == p or rel_dir.startswith(p + "/") for p in exclude_prefixes
        ):
            dirnames.clear()
            continue
        if rel_dir != ".":
            dir_mode = stat.S_IMODE(os.lstat(dirpath).st_mode)
            entries[rel_dir] = f"dir:{dir_mode:04o}"
        kept: list[str] = []
        for name in dirnames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if any(rel == p or rel.startswith(p + "/") for p in exclude_prefixes):
                continue
            p = Path(dirpath) / name
            if p.is_symlink():
                entries[rel] = f"symlink:{os.readlink(p)}"
            else:
                kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if any(rel == p or rel.startswith(p + "/") for p in exclude_prefixes):
                continue
            p = Path(dirpath) / name
            if p.is_symlink():
                entries[rel] = f"symlink:{os.readlink(p)}"
            else:
                file_mode = stat.S_IMODE(os.lstat(p).st_mode)
                entries[rel] = f"file:{file_mode:04o}:{hashlib.sha256(p.read_bytes()).hexdigest()}"
    return entries


@pytest.mark.unit
class TestMigrateFailuresAndResume:
    """R4: M3 failure classes (steps 1-6, 7-11 auto-rollback/exit 5/6/no-auto, 12-13) and resume."""

    def test_step3_failure_leaves_recorders_untouched_and_exits_1(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        parent = fx.old_data_dir.parent
        orig_mode = parent.stat().st_mode & 0o777
        try:
            # Make old_data's parent read-only so VACUUM INTO beside old_data fails.
            os.chmod(parent, 0o555)
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "snapshot_database"
            assert out["recording"] is True
            assert out["completed_steps"] == ["preflight_check", "fetch_models", "stop_containers"]
            assert fx.old_data_dir.is_dir()
            calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
                for c in calls
            )
        finally:
            os.chmod(parent, orig_mode)
            fx.close()

    def test_step10_failure_auto_rolls_back_to_stage1_and_exits_5(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, venv_fail_import=True)
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 5, out
            assert out["ok"] is False
            assert out["failed_step"] == "install_stage2_nostart"
            assert out["rolled_back"] is True
            assert out["recording"] is True
            assert fx.old_data_dir.is_dir()
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            cur = os.readlink(fx.root / "opt" / "silvasonic" / "current")
            assert cur == f"releases/{fx.stage1_release}"
            assert (fx.root / _LEFTOVER_JOURNALD_REL).is_file()
            assert (fx.root / _LEFTOVER_NETHELPER_DROPIN_REL).is_file()
            st_env = (fx.root / "etc" / "silvasonic" / "station.env").read_text(encoding="utf-8")
            assert f"SILVASONIC_DATA_ROOT={fx.old_data_host}\n" in st_env
            rec_status = json.loads(
                (fx.root / "run" / "silvasonic" / _TEST_INSTANCE_ID / "status.json").read_text(
                    encoding="utf-8"
                )
            )
            assert rec_status["version"] == fx.stage1_release
            assert rec_status["recorder"]["state"] == "recording"
        finally:
            fx.close()

    def test_step10_failure_with_failing_rollback_exits_6_and_warns_stderr(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            venv_fail_import=True,
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "recorder failed to start")},
        )
        try:
            code, out, stderr = fx.run_migrate(_forward_argv(fx))
            assert code == 6, out
            assert out["ok"] is False
            assert out["recording"] is False
            assert out["rolled_back"] is False
            assert any("not recording" in line.lower() for line in stderr.splitlines()), stderr
        finally:
            fx.close()

    def test_step10_failure_with_no_auto_rollback_exits_1(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path, venv_fail_import=True)
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx, "--no-auto-rollback"))
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "install_stage2_nostart"
            assert out["recording"] is False
            # Data stayed at Stage 2 path; nothing was rolled back.
            assert (fx.root / "var" / "lib" / "silvasonic").is_dir()
            assert not fx.old_data_dir.exists()
        finally:
            fx.close()

    def test_step11_failure_auto_rolls_back_with_schema_restore_and_exits_5(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            db_user_version=1,
            stage2_target_schema=2,
            stage2_min_schema=2,
        )
        try:
            # Make the NEXT Recorder start (Step 11 on Stage 2) land in standby;
            # the subsequent rollback start on Stage 1 will succeed cleanly.
            st_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            st_doc["fail_modes"][_TEST_RECORDER_UNIT] = "standby"
            fx.systemctl_state.write_text(json.dumps(st_doc), encoding="utf-8")

            code, out, _ = fx.run_migrate(
                [
                    "--root",
                    str(fx.root),
                    "--old-repo",
                    fx.old_repo_host,
                    "forward",
                    "--tarball",
                    str(fx.stage2_tarball),
                    "--check-timeout",
                    "0.5",
                ]
            )
            assert code == 5, out
            assert out["ok"] is False
            assert out["failed_step"] == "start_and_verify_recorders"
            assert out["rolled_back"] is True
            assert out["recording"] is True
            assert out["rollback"]["database_restored"] is True
            assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == (
                f"releases/{fx.stage1_release}"
            )
            ver, _ = _read_db_version_and_tables(fx.old_data_dir / "database" / "silvasonic.db")
            assert ver == 1
        finally:
            fx.close()

    def test_step12_failure_exits_1_and_rolls_nothing_back(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            fail_systemctl_cmd={"restart silvasonic.target": (1, "target failed")},
        )
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "activate_stage2_services"
            assert out["recording"] is True
            assert (fx.root / "var" / "lib" / "silvasonic").is_dir()
            cur = os.readlink(fx.root / "opt" / "silvasonic" / "current")
            assert cur == f"releases/{fx.stage2_release}"
        finally:
            fx.close()

    def test_resume_after_kill_at_step8_completes_without_repeating_steps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _simulate_kill(_root: Path, _state: dict[str, Any]) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_write_station_env", _simulate_kill)
            with pytest.raises(SystemExit) as exc_info:
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137

            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["completed_steps"][-1] == "move_data_dir"
            assert len(state_doc["completed_steps"]) == 9

            # Snapshot Step 4/6 file identities before resuming to verify neither step repeats.
            enc_key_path = fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key"
            gw_env_path = fx.root / "etc" / "silvasonic" / "gateway.env"
            leftovers_dir = fx.root / "etc" / "silvasonic" / "stage2-migration" / "leftovers"
            enc_id_before = (os.lstat(enc_key_path).st_ino, os.lstat(enc_key_path).st_mtime_ns)
            gw_id_before = (os.lstat(gw_env_path).st_ino, os.lstat(gw_env_path).st_mtime_ns)
            leftovers_before = sorted(p.name for p in leftovers_dir.iterdir())

            # Clear call log before resuming in a fresh process.
            fx.log_file.unlink()
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["recording"] is True
            assert len(out["completed_steps"]) == 14
            assert len(set(out["completed_steps"])) == 14

            resume_calls = _read_calls(fx.log_file)
            assert not any(c["tool"] == "podman" for c in resume_calls)
            assert not any(c["tool"] == "useradd" for c in resume_calls)
            assert not any(
                c["tool"] == "systemctl" and "--user" in c["args"] and "disable" in c["args"]
                for c in resume_calls
            )
            assert not any(
                c["tool"] == "runuser" and any("VACUUM INTO" in tok for tok in c["args"])
                for c in resume_calls
            )
            assert not any(
                c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
                for c in resume_calls
            )
            assert any(
                c["tool"] == "systemctl" and c["args"] == ["start", _TEST_RECORDER_UNIT]
                for c in resume_calls
            )
            assert (os.lstat(enc_key_path).st_ino, os.lstat(enc_key_path).st_mtime_ns) == (
                enc_id_before
            )
            assert (os.lstat(gw_env_path).st_ino, os.lstat(gw_env_path).st_mtime_ns) == gw_id_before
            assert sorted(p.name for p in leftovers_dir.iterdir()) == leftovers_before
        finally:
            fx.close()

    @pytest.mark.parametrize(
        ("expected_step", "patch_target", "exc_kind"),
        [
            ("stop_recorders", "_step_stop_recorders", "oserror"),
            ("move_data_dir", "_step_move_data_dir", "oserror"),
            ("write_station_env", "_step_write_station_env", "oserror"),
            ("install_stage2_nostart", "_backup_recorder_dropins", "oserror"),
            ("start_and_verify_recorders", "_unit_main_pid", "installer_error"),
        ],
    )
    def test_unexpected_exception_in_steps_7_to_11_auto_rolls_back(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        expected_step: str,
        patch_target: str,
        exc_kind: str,
    ) -> None:
        """F1: non-MigrateError exceptions in steps 7-11 trigger auto-rollback (exit 5)."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            if exc_kind == "installer_error":
                orig_main_pid = mod._install._unit_main_pid
                triggered = {"done": False}

                def _flaky_main_pid(unit: str) -> int:
                    if not triggered["done"]:
                        triggered["done"] = True
                        raise mod._install.InstallerError(1, "systemctl show timed out")
                    return int(orig_main_pid(unit))

                monkeypatch.setattr(mod._install, "_unit_main_pid", _flaky_main_pid)
            else:

                def _boom(*_args: Any, **_kwargs: Any) -> None:
                    raise OSError(f"unexpected I/O failure during {expected_step}")

                monkeypatch.setattr(mod, patch_target, _boom)

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            monkeypatch.setattr(sys, "stderr", err_buf)

            code = mod.main(_forward_argv(fx))
            parsed = json.loads(out_buf.getvalue())
            assert code == 5, parsed
            assert parsed["ok"] is False
            assert parsed["exit_code"] == 5
            assert parsed["failed_step"] == expected_step
            assert parsed["recording"] is True
            assert parsed["rolled_back"] is True
            assert "Traceback" in err_buf.getvalue()
            assert fx.old_data_dir.is_dir()
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            cur = os.readlink(fx.root / "opt" / "silvasonic" / "current")
            assert cur == f"releases/{fx.stage1_release}"
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["status"] == "rolled_back"
        finally:
            fx.close()

    def test_unexpected_exception_in_step10_failing_rollback_and_no_auto_rollback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F1: unexpected step 10 error honors exit 6 (failed rollback) and --no-auto-rollback."""
        # Case A: automatic rollback also fails -> exit 6, recording=False, stderr warning.
        fx_a = _setup_stage1_station(
            tmp_path / "case_a",
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "cannot restart")},
        )
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx_a.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx_a.api_health_url)

            def _boom_a(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("unexpected dropin backup error")

            monkeypatch.setattr(mod, "_backup_recorder_dropins", _boom_a)
            out_a = io.StringIO()
            err_a = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_a)
            monkeypatch.setattr(sys, "stderr", err_a)

            code_a = mod.main(_forward_argv(fx_a))
            parsed_a = json.loads(out_a.getvalue())
            assert code_a == 6, parsed_a
            assert parsed_a["ok"] is False
            assert parsed_a["exit_code"] == 6
            assert parsed_a["failed_step"] == "install_stage2_nostart"
            assert parsed_a["recording"] is False
            assert parsed_a["rolled_back"] is False
            assert "not recording" in err_a.getvalue().lower()
            state_a = json.loads(
                (fx_a.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_a["status"] == "rollback_failed"
        finally:
            fx_a.close()

        # Case B: --no-auto-rollback -> exit 1 with failed_step and recording=False.
        fx_b = _setup_stage1_station(tmp_path / "case_b")
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx_b.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx_b.api_health_url)

            def _boom_b(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("unexpected dropin backup error")

            monkeypatch.setattr(mod, "_backup_recorder_dropins", _boom_b)
            out_b = io.StringIO()
            err_b = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_b)
            monkeypatch.setattr(sys, "stderr", err_b)

            code_b = mod.main(_forward_argv(fx_b, "--no-auto-rollback"))
            parsed_b = json.loads(out_b.getvalue())
            assert code_b == 1, parsed_b
            assert parsed_b["ok"] is False
            assert parsed_b["failed_step"] == "install_stage2_nostart"
            assert parsed_b["recording"] is False
            assert (fx_b.root / "var" / "lib" / "silvasonic").is_dir()
            assert not fx_b.old_data_dir.exists()
            state_b = json.loads(
                (fx_b.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_b["status"] == "failed"
            assert state_b["failed_step"] == "install_stage2_nostart"
        finally:
            fx_b.close()

    def test_resume_after_kill_inside_step8_after_rename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F3: a kill inside Step 8 after os.rename still resumes to exit 0."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Pre-populate /var/lib/silvasonic/network-helper to exercise full Step 8 dance.
            target_nh = fx.root / "var" / "lib" / "silvasonic" / "network-helper"
            target_nh.mkdir(parents=True, mode=0o700)
            (target_nh / "last_trial.json").write_text('{"trial": 7}\n', encoding="utf-8")

            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _kill_during_chown(*_args: Any, **_kwargs: Any) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_chown_tree_nofollow", _kill_during_chown)
            with pytest.raises(SystemExit) as exc_info:
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137

            # Rename already happened, but move_data_dir was not yet marked complete.
            assert (fx.root / "var" / "lib" / "silvasonic").is_dir()
            assert not fx.old_data_dir.exists()
            state_mid = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert "move_data_dir" not in state_mid["completed_steps"]

            # Resuming in a fresh process must finish Step 8 and reach exit 0.
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["recording"] is True
            assert len(out["completed_steps"]) == 14
            assert (
                fx.root / "var" / "lib" / "silvasonic" / "network-helper" / "last_trial.json"
            ).read_text(encoding="utf-8") == '{"trial": 7}\n'
        finally:
            fx.close()

    def test_rollback_after_kill_inside_step8_during_chown_chowns_back_and_renames(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F3: kill mid-chown persists ownership_changed so rollback chowns and renames back."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            orig_chown = mod._chown_tree_nofollow

            def _kill_during_chown(*_args: Any, **_kwargs: Any) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_chown_tree_nofollow", _kill_during_chown)
            with pytest.raises(SystemExit) as exc_info:
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137

            state_mid = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_mid.get("ownership_changed") is True
            assert state_mid.get("data_dir_renamed") is True

            chown_calls: list[tuple[Path, int, int]] = []

            def _spy_chown(
                root_dir: Path,
                uid: int,
                gid: int,
                *,
                skip_top_dirs: frozenset[str] = frozenset(),
            ) -> None:
                chown_calls.append((root_dir, uid, gid))
                orig_chown(root_dir, uid, gid, skip_top_dirs=skip_top_dirs)

            monkeypatch.setattr(mod, "_chown_tree_nofollow", _spy_chown)
            out_rb = io.StringIO()
            err_rb = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_rb)
            monkeypatch.setattr(sys, "stderr", err_rb)

            code_rb = mod.main(_rollback_argv(fx))
            parsed_rb = json.loads(out_rb.getvalue())
            assert code_rb == 0, parsed_rb
            assert parsed_rb["ok"] is True
            assert parsed_rb["recording"] is True
            assert fx.old_data_dir.is_dir()
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            assert any(
                uid == int(state_mid["old_data_uid"]) and gid == int(state_mid["old_data_gid"])
                for _, uid, gid in chown_calls
            ), f"expected chown back to old owner, got {chown_calls}"
        finally:
            fx.close()

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["sigint", "sigterm"])
    def test_signal_during_step10_auto_rolls_back_with_json(
        self, tmp_path: Path, sig: signal.Signals
    ) -> None:
        """F1: SIGINT/SIGTERM during Step 10 triggers auto-rollback (exit 5) with one JSON."""
        fx = _setup_stage1_station(tmp_path)
        try:
            marker = tmp_path / "step10_entered.marker"
            once_flag = tmp_path / "udevadm_slept.flag"
            udevadm_path = fx.bin_dir / "udevadm"
            udevadm_path.write_text(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "from pathlib import Path\n"
                f"marker = Path({str(marker)!r})\n"
                f"once = Path({str(once_flag)!r})\n"
                "if not once.exists():\n"
                "    once.write_text('1', encoding='utf-8')\n"
                "    marker.write_text('entered', encoding='utf-8')\n"
                "    deadline = time.monotonic() + 8.0\n"
                "    while time.monotonic() < deadline:\n"
                "        if os.getppid() == 1:\n"
                "            break\n"
                "        time.sleep(0.05)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            udevadm_path.chmod(udevadm_path.stat().st_mode | stat.S_IEXEC)

            env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "SILVASONIC_TEST_VIA_RUNUSER",
                    "XDG_RUNTIME_DIR",
                    "DBUS_SESSION_BUS_ADDRESS",
                }
            }
            env.update(
                {
                    "PATH": str(fx.bin_dir),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "SILVASONIC_MIGRATE_API_HEALTH_URL": fx.api_health_url,
                }
            )

            def _reset_signals() -> None:
                os.setsid()
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                signal.signal(signal.SIGHUP, signal.SIG_DFL)

            proc = subprocess.Popen(
                [sys.executable, str(_MIGRATE_SCRIPT), *_forward_argv(fx)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                preexec_fn=_reset_signals,
            )
            try:
                wait_deadline = time.monotonic() + 60.0
                while not marker.exists() and time.monotonic() < wait_deadline:
                    assert proc.poll() is None, (
                        f"process exited before Step 10 marker: rc={proc.returncode}"
                    )
                    time.sleep(0.05)
                assert marker.exists(), "Step 10 udevadm marker was never created"
                proc.send_signal(sig)
                stdout_text, stderr_text = proc.communicate(timeout=20.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

            assert proc.returncode == 5, (
                f"expected exit 5 on {sig.name}, got rc={proc.returncode}, "
                f"stdout={stdout_text!r}, stderr={stderr_text!r}"
            )
            parsed = json.loads(stdout_text.strip())
            assert parsed["ok"] is False
            assert parsed["exit_code"] == 5
            assert parsed["failed_step"] == "install_stage2_nostart"
            assert parsed["recording"] is True
            assert parsed["rolled_back"] is True
            assert fx.old_data_dir.is_dir()
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == (
                f"releases/{fx.stage1_release}"
            )
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["status"] == "rolled_back"
        finally:
            fx.close()

    def test_sighup_during_step10_is_ignored_and_forward_completes(self, tmp_path: Path) -> None:
        """F1: SIGHUP (SSH drop) to process group during Step 10 is ignored; forward finishes."""
        fx = _setup_stage1_station(tmp_path)
        try:
            marker = tmp_path / "step10_sighup.marker"
            once_flag = tmp_path / "udevadm_sighup.flag"
            udevadm_path = fx.bin_dir / "udevadm"
            udevadm_path.write_text(
                f"#!{sys.executable}\n"
                "import sys, time\n"
                "from pathlib import Path\n"
                f"marker = Path({str(marker)!r})\n"
                f"once = Path({str(once_flag)!r})\n"
                "if not once.exists():\n"
                "    once.write_text('1', encoding='utf-8')\n"
                "    marker.write_text('entered', encoding='utf-8')\n"
                "    time.sleep(0.8)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            udevadm_path.chmod(udevadm_path.stat().st_mode | stat.S_IEXEC)

            env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "SILVASONIC_TEST_VIA_RUNUSER",
                    "XDG_RUNTIME_DIR",
                    "DBUS_SESSION_BUS_ADDRESS",
                }
            }
            env.update(
                {
                    "PATH": str(fx.bin_dir),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "SILVASONIC_MIGRATE_API_HEALTH_URL": fx.api_health_url,
                }
            )

            def _reset_signals() -> None:
                os.setsid()
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                signal.signal(signal.SIGHUP, signal.SIG_DFL)

            proc = subprocess.Popen(
                [sys.executable, str(_MIGRATE_SCRIPT), *_forward_argv(fx)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                preexec_fn=_reset_signals,
            )
            try:
                wait_deadline = time.monotonic() + 300.0
                while not marker.exists() and time.monotonic() < wait_deadline:
                    assert proc.poll() is None, (
                        f"process exited before Step 10 marker: rc={proc.returncode}"
                    )
                    time.sleep(0.05)
                assert marker.exists(), "Step 10 udevadm marker was never created"
                os.killpg(proc.pid, signal.SIGHUP)
                stdout_text, stderr_text = proc.communicate(timeout=120.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

            assert proc.returncode == 0, (
                f"expected exit 0 after SIGHUP, got rc={proc.returncode}, "
                f"stdout={stdout_text!r}, stderr={stderr_text!r}"
            )
            parsed = json.loads(stdout_text.strip())
            assert parsed["ok"] is True
            assert parsed["recording"] is True
            assert len(parsed["completed_steps"]) == 14
        finally:
            fx.close()

    def test_keyboard_interrupt_outside_steps_returns_json_and_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F1 / M0: KeyboardInterrupt outside steps 7-11 still emits one redacted JSON object."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _interrupt(*_args: Any, **_kwargs: Any) -> Any:
                raise KeyboardInterrupt("user pressed Ctrl-C")

            monkeypatch.setattr(mod, "_evaluate_check", _interrupt)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            monkeypatch.setattr(sys, "stderr", err_buf)

            code = mod.main(_check_argv(fx))
            assert code == 1
            parsed = json.loads(out_buf.getvalue())
            assert parsed["ok"] is False
            assert parsed["exit_code"] == 1
            assert parsed["error_type"] == "KeyboardInterrupt"
            assert "KeyboardInterrupt" in err_buf.getvalue()
        finally:
            fx.close()

    def test_forward_precondition_and_dry_run_failure_preserve_verified_recording_state(
        self, tmp_path: Path
    ) -> None:
        """F3: forward Step 1 / dry-run precondition failure reports recording as last verified."""
        fx_ok_rec = _setup_stage1_station(tmp_path / "rec_ok", include_audio_group=False)
        try:
            for extra in ((), ("--dry-run",)):
                code, out, _ = fx_ok_rec.run_migrate(_forward_argv(fx_ok_rec, *extra))
                assert code == 3, out
                assert out["failed_step"] == "preflight_check"
                assert out["recording"] is True, out
        finally:
            fx_ok_rec.close()

        fx_bad_rec = _setup_stage1_station(tmp_path / "rec_bad", recorder_status_state="standby")
        try:
            code, out, _ = fx_bad_rec.run_migrate(_forward_argv(fx_bad_rec))
            assert code == 3, out
            assert out["failed_step"] == "preflight_check"
            assert out["recording"] is False, out
        finally:
            fx_bad_rec.close()

    def test_dry_run_after_interrupted_forward_lists_remaining_steps_and_exits_0(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F4: forward --dry-run on a resumable state exits 0 and lists only remaining steps."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _kill_at_step9(_root: Path, _state: dict[str, Any]) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_write_station_env", _kill_at_step9)
            with pytest.raises(SystemExit) as exc_info:
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137

            before_dry = _tree_digest(fx.root)
            c_dry, o_dry, _ = fx.run_migrate(_forward_argv(fx, "--dry-run"))
            assert c_dry == 0, o_dry
            assert o_dry["ok"] is True
            assert o_dry["dry_run"] is True
            assert o_dry["resuming"] is True
            assert len(o_dry["completed_steps"]) == 9
            assert len(o_dry["plan"]) == 5
            assert all(
                not item.startswith(("1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.", "9."))
                for item in o_dry["plan"]
            )
            assert _tree_digest(fx.root) == before_dry

            # Real resume still completes cleanly.
            c_res, o_res, _ = fx.run_migrate(_forward_argv(fx))
            assert c_res == 0, o_res
            assert o_res["ok"] is True
        finally:
            fx.close()

    def test_resume_refuses_mismatched_tarball_with_exit_3_and_no_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F8: resuming forward with a different Stage 2 tarball exits 3 before any step runs."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _kill_at_step9(_root: Path, _state: dict[str, Any]) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_write_station_env", _kill_at_step9)
            with pytest.raises(SystemExit):
                mod.main(_forward_argv(fx))

            other_tarball, _other_rel = _build_release_tarball(
                tmp_path / "other_s2",
                version="0.14.0",
                commit="c" * 40,
                stage=2,
            )
            before_resume = _tree_digest(fx.root)
            fx.log_file.unlink()
            other_argv = [
                "--root",
                str(fx.root),
                "--old-repo",
                fx.old_repo_host,
                "forward",
                "--tarball",
                str(other_tarball),
                "--check-timeout",
                "5",
            ]
            for extra in (("--dry-run",), ()):
                c_mis, o_mis, _ = fx.run_migrate([*other_argv, *extra])
                assert c_mis == 3, o_mis
                assert o_mis["ok"] is False
                assert o_mis["exit_code"] == 3
                assert o_mis["recording"] is False
                assert o_mis["failed_step"] == "resume_tarball_check"
                assert _tree_digest(fx.root) == before_resume
                # Only read-only systemctl list-units (live recording check) may run on refusal.
                refusal_calls = _read_calls(fx.log_file)
                assert all(
                    c["tool"] == "systemctl" and c["args"][:1] == ["list-units"]
                    for c in refusal_calls
                ), refusal_calls
        finally:
            fx.close()

    def test_resume_refuses_changed_gateway_address_or_station_user_with_exit_3(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L2: resumed forward refuses changed --gateway-address or --station-user."""
        fx = _setup_stage1_station(
            tmp_path,
            fail_once_systemctl_cmd={f"stop {_TEST_RECORDER_UNIT}": (1, "transient")},
        )
        try:
            c1, o1, _ = fx.run_migrate(_forward_argv(fx, "--no-auto-rollback"))
            assert c1 == 1, o1
            assert o1["failed_step"] == "stop_recorders", o1
            assert "write_credentials" in o1["completed_steps"]

            before_digest = _tree_digest(fx.root)
            for extra_flags in (
                ("--gateway-address", ":8081"),
                ("--gateway-address", ":8081", "--dry-run"),
                ("--station-user", "otheruser"),
                ("--station-user", "otheruser", "--dry-run"),
            ):
                argv = _forward_argv(fx)
                if extra_flags[0] == "--station-user":
                    # Insert top-level --station-user before the subcommand.
                    sub_idx = argv.index("forward")
                    argv = [*argv[:sub_idx], extra_flags[0], extra_flags[1], *argv[sub_idx:]]
                    if "--dry-run" in extra_flags:
                        argv.append("--dry-run")
                else:
                    argv.extend(extra_flags)
                c_ref, o_ref, _ = fx.run_migrate(argv)
                assert c_ref == 3, (extra_flags, o_ref)
                assert o_ref["ok"] is False
                assert o_ref["failed_step"] == "resume_options_check", o_ref
                assert isinstance(o_ref["recording"], bool), o_ref
                assert _tree_digest(fx.root) == before_digest

            # Resuming with the original options still completes cleanly.
            c_ok, o_ok, _ = fx.run_migrate(_forward_argv(fx))
            assert c_ok == 0, o_ok
            assert o_ok["recording"] is True
        finally:
            fx.close()

    def test_state_write_failure_after_step8_triggers_auto_rollback_and_exit_5_or_6(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: OSError in post-step _save_state during steps 7-11 stays inside step boundary."""
        # Case A: transient EIO on post-step state save after Step 8 -> auto-rollback (exit 5).
        fx_a = _setup_stage1_station(tmp_path / "case_a")
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx_a.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx_a.api_health_url)

            orig_save = mod._save_state
            fired = {"done": False}

            def _fail_once_after_step8(root: Path, state: dict[str, Any]) -> Path:
                if not fired["done"] and state.get("completed_steps", [])[-1:] == ["move_data_dir"]:
                    fired["done"] = True
                    raise OSError("EROFS: simulated read-only state write after step 8")
                return orig_save(root, state)

            monkeypatch.setattr(mod, "_save_state", _fail_once_after_step8)
            out_a = io.StringIO()
            err_a = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_a)
            monkeypatch.setattr(sys, "stderr", err_a)

            code_a = mod.main(_forward_argv(fx_a))
            parsed_a = json.loads(out_a.getvalue())
            assert code_a == 5, parsed_a
            assert parsed_a["ok"] is False
            assert parsed_a["failed_step"] == "move_data_dir"
            assert parsed_a["recording"] is True
            assert parsed_a["rolled_back"] is True
            assert fx_a.old_data_dir.is_dir()
            assert not (fx_a.root / "var" / "lib" / "silvasonic").exists()
        finally:
            fx_a.close()

        # Case B: post-step _save_state fails AND rollback also fails -> exit 6 + stderr line.
        fx_b = _setup_stage1_station(
            tmp_path / "case_b",
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "ro fs")},
        )
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx_b.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx_b.api_health_url)

            orig_save_b = mod._save_state

            def _fail_after_step8_b(root: Path, state: dict[str, Any]) -> Path:
                if state.get("completed_steps", [])[-1:] == ["move_data_dir"]:
                    raise OSError("EROFS: simulated read-only state write after step 8")
                return orig_save_b(root, state)

            monkeypatch.setattr(mod, "_save_state", _fail_after_step8_b)
            out_b = io.StringIO()
            err_b = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_b)
            monkeypatch.setattr(sys, "stderr", err_b)

            code_b = mod.main(_forward_argv(fx_b))
            parsed_b = json.loads(out_b.getvalue())
            assert code_b == 6, parsed_b
            assert parsed_b["ok"] is False
            assert parsed_b["failed_step"] == "move_data_dir"
            assert parsed_b["recording"] is False
            assert "not recording" in err_b.getvalue().lower()
        finally:
            fx_b.close()

    def test_crash_inside_step6_does_not_mark_tool_files_as_preexisting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: a crash mid-Step 6 records already-written files so resume/rollback stay clean."""
        fleet_env = [
            'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
            f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
        ]
        fx = _setup_stage1_station(tmp_path, extra_env_lines=fleet_env)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            orig_write = mod._atomic_write_strict

            def _kill_on_fleet_env(dest: Path, *args: Any, **kwargs: Any) -> None:
                if dest.name == "fleet.env":
                    raise SystemExit(137)
                orig_write(dest, *args, **kwargs)

            monkeypatch.setattr(mod, "_atomic_write_strict", _kill_on_fleet_env)
            with pytest.raises(SystemExit) as exc_info:
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137

            # encryption-key and gateway.env were written before the crash.
            assert (fx.root / "etc" / "silvasonic" / "gateway.env").is_file()
            assert (fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key").is_file()

            # Resuming must NOT classify the tool's own gateway.env as pre-existing.
            c_res, o_res, _ = fx.run_migrate(_forward_argv(fx))
            assert c_res == 0, o_res
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc.get("preexisting_credential_backups", []) == []

            # Rollback must remove all tool-created credential files from /etc/silvasonic.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert not (fx.root / "etc" / "silvasonic" / "gateway.env").exists()
            assert not (fx.root / "etc" / "silvasonic" / "fleet.env").exists()
            assert not (fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key").exists()
            assert not (fx.root / "etc" / "silvasonic" / "credentials" / "fleet-token").exists()
        finally:
            fx.close()

    def test_resume_refusal_json_carries_recording_and_failed_step(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: resume refusal and corrupt state.json always report live recording & failed_step."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _kill(_root: Path, _state: dict[str, Any]) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_write_station_env", _kill)
            with pytest.raises(SystemExit):
                mod.main(_forward_argv(fx))

            other, _rel = _build_release_tarball(
                tmp_path / "other", version="0.14.0", commit="c" * 40, stage=2
            )
            for extra in ((), ("--dry-run",)):
                argv = _forward_argv(fx, *extra)
                argv[argv.index("--tarball") + 1] = str(other)
                code, out, _ = fx.run_migrate(argv)
                assert code == 3, (extra, out)
                # Recorders stopped in step 7 and never restarted: station is NOT recording.
                assert "recording" in out and out["recording"] is False, (extra, out)
                assert isinstance(out.get("failed_step"), str) and out["failed_step"], (extra, out)

            # Corrupt state.json: every forward/rollback/dry-run exit reports live recording & step.
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_path.write_text("{corrupt-json", encoding="utf-8")
            for argv in (
                _forward_argv(fx),
                _forward_argv(fx, "--dry-run"),
                _rollback_argv(fx),
                _rollback_argv(fx, "--dry-run"),
            ):
                code_c, out_c, _ = fx.run_migrate(argv)
                assert code_c == 1, (argv, out_c)
                assert "recording" in out_c and out_c["recording"] is False, (argv, out_c)
                assert isinstance(out_c.get("failed_step"), str) and out_c["failed_step"], (
                    argv,
                    out_c,
                )

            # Mark Recorder active with fresh status: live measurement must now return True.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"][_TEST_RECORDER_UNIT]["active"] = True
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            _write_recorder_status(
                fx.root / "run" / "silvasonic",
                _TEST_INSTANCE_ID,
                release_id=fx.stage1_release,
                state="recording",
            )
            for argv in (_forward_argv(fx), _rollback_argv(fx)):
                code_l, out_l, _ = fx.run_migrate(argv)
                assert code_l == 1, (argv, out_l)
                assert "recording" in out_l and out_l["recording"] is True, (argv, out_l)
                assert isinstance(out_l.get("failed_step"), str) and out_l["failed_step"], (
                    argv,
                    out_l,
                )
        finally:
            fx.close()

    def test_rollback_refusals_and_failures_carry_live_recording_and_failed_step(
        self, tmp_path: Path
    ) -> None:
        """M1: rollback refusals (missing state) and runtime failures carry live recording/step."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Missing state.json while Stage 1 Recorder is recording -> exit 3, recording=True.
            for extra in ((), ("--dry-run",)):
                code_m, out_m, _ = fx.run_migrate(_rollback_argv(fx, *extra))
                assert code_m == 3, (extra, out_m)
                assert "recording" in out_m and out_m["recording"] is True, (extra, out_m)
                assert isinstance(out_m.get("failed_step"), str) and out_m["failed_step"], (
                    extra,
                    out_m,
                )

            # Complete forward, then break Stage 1 Recorder start during manual rollback -> exit 1.
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"][f"start {_TEST_RECORDER_UNIT}"] = [1, "usb error"]
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 1, o_rb
            assert "recording" in o_rb and o_rb["recording"] is False, o_rb
            assert o_rb.get("failed_step") == "installer_rollback_and_recorders", o_rb
        finally:
            fx.close()

    def test_kill_inside_step4_preserves_moved_leftover_record_for_rollback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: a leftover moved right before a kill is recorded in state.json before os.replace."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            real_replace = os.replace

            def _replace_then_kill(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
                real_replace(src, dst, *args, **kwargs)
                if "/stage2-migration/leftovers/" in str(dst):
                    raise SystemExit(137)

            monkeypatch.setattr(os, "replace", _replace_then_kill)
            with pytest.raises(SystemExit):
                mod.main(_forward_argv(fx))
            monkeypatch.setattr(os, "replace", real_replace)

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_r == 0, o_r
            assert (fx.root / _LEFTOVER_JOURNALD_REL).is_file(), (
                "journald leftover stayed in the state dir after rollback"
            )
            assert (fx.root / _LEFTOVER_NETHELPER_DROPIN_REL).is_file()
        finally:
            fx.close()

    def test_forward_after_exit6_refuses_and_preserves_state_for_rollback(
        self, tmp_path: Path
    ) -> None:
        """F1: forward after exit 6 (rollback_failed) must refuse with exit 3, never start over."""
        fx = _setup_stage1_station(
            tmp_path,
            venv_fail_import=True,
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "usb glitch")},
        )
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 6, out
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            st6 = json.loads(state_path.read_text(encoding="utf-8"))
            assert st6["status"] == "rollback_failed"
            assert st6["active_recorders"] == [_TEST_RECORDER_UNIT]
            assert st6["container_service_enabled_before"] is True

            # Operator clears the glitch and tries re-running forward with a good Stage 2 tarball.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            good_tar, _good_rel = _build_release_tarball(
                tmp_path,
                version="0.13.2",
                commit="3" * 40,
                stage=2,
                models=_default_test_model_manifest(),
            )
            for extra in (("--dry-run",), ()):
                argv = _forward_argv(fx, *extra)
                argv[argv.index(str(fx.stage2_tarball))] = str(good_tar)
                code2, out2, _ = fx.run_migrate(argv)
                assert code2 == 3, (extra, out2)
                assert out2["ok"] is False
                assert out2["recording"] is False
                assert out2.get("failed_step") == "rollback_incomplete_guard", out2

            # Original state.json was preserved intact so rollback still recovers Stage 1 fully.
            st_after_refusal = json.loads(state_path.read_text(encoding="utf-8"))
            assert st_after_refusal["status"] == "rollback_failed"
            assert st_after_refusal["active_recorders"] == [_TEST_RECORDER_UNIT]
            assert st_after_refusal["container_service_enabled_before"] is True

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True
        finally:
            fx.close()

    def test_crash_in_rollback_step2_after_set_aside_still_restores_database(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F2: power loss between moving Stage 2 DB aside and copying snapshot still restores DB."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _power_loss(*_a: Any, **_k: Any) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_copy_file_atomic", _power_loss)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_rollback_argv(fx))
            assert exc_info.value.code == 137
            monkeypatch.undo()

            # Re-running rollback must finish copying the snapshot and report set_aside_path.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["database_restored"] is True, o_rb
            assert isinstance(o_rb.get("set_aside_path"), str) and o_rb["set_aside_path"], o_rb

            live_db = fx.old_data_dir / "database" / "silvasonic.db"
            assert live_db.is_file(), o_rb
            ver, tables = _read_db_version_and_tables(live_db)
            assert ver == 1
            assert "stations" in tables
            assert "stage2_notes" not in tables
            assert Path(o_rb["set_aside_path"]).is_file()
        finally:
            fx.close()

    def test_stage1_station_env_backup_from_earlier_round_is_not_restored(
        self, tmp_path: Path
    ) -> None:
        """F3: round 2 rollback restores round 2's Stage 1 station.env, not round 1's backup."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 0, o1
            cr1, or1, _ = fx.run_migrate(_rollback_argv(fx))
            assert cr1 == 0, or1

            env_path = fx.root / "etc" / "silvasonic" / "station.env"
            env_path.write_text(
                env_path.read_text(encoding="utf-8") + "# round-2 operator note\n",
                encoding="utf-8",
            )
            round2_content = env_path.read_text(encoding="utf-8")

            c2, o2, _ = fx.run_migrate(_forward_argv(fx))
            assert c2 == 0, o2
            cr2, or2, _ = fx.run_migrate(_rollback_argv(fx))
            assert cr2 == 0, or2
            assert env_path.read_text(encoding="utf-8") == round2_content
        finally:
            fx.close()

    def test_resume_before_step6_preserves_recorded_gateway_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F6: --gateway-address from Step 1 is persisted and honored when resuming Step 6."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _kill_at_step6(*_a: Any, **_k: Any) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_write_credentials", _kill_at_step6)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_forward_argv(fx, "--gateway-address", ":8443"))
            assert exc_info.value.code == 137
            monkeypatch.undo()

            # Resume WITHOUT passing --gateway-address again: --dry-run plan and gateway.env
            # must both keep the preflight-checked :8443 address recorded in state.json.
            c_dry, o_dry, _ = fx.run_migrate(_forward_argv(fx, "--dry-run"))
            assert c_dry == 0, o_dry
            assert any(":8443" in step for step in o_dry["plan"]), o_dry["plan"]

            c_res, o_res, _ = fx.run_migrate(_forward_argv(fx))
            assert c_res == 0, o_res
            gw_text = (fx.root / "etc" / "silvasonic" / "gateway.env").read_text(encoding="utf-8")
            assert "SILVASONIC_GATEWAY_ADDRESS=:8443\n" in gw_text, gw_text
        finally:
            fx.close()

    def test_forward_resume_after_partial_manual_rollback_step10(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1 Scenario A: forward refuses exit 3 after partial manual rollback (no foreign key)."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            orig = mod._step_install_stage2_nostart

            def _boom(*_a: Any, **_k: Any) -> None:
                raise mod.MigrateError(1, "injected step10 failure")

            monkeypatch.setattr(mod, "_step_install_stage2_nostart", _boom)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = mod.main(_forward_argv(fx, "--no-auto-rollback"))
            assert rc == 1
            monkeypatch.setattr(mod, "_step_install_stage2_nostart", orig)
            monkeypatch.undo()

            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {f"start {_TEST_RECORDER_UNIT}": [1, "usb glitch"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_rb1, o_rb1, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb1 == 1, o_rb1
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            st_rb1 = json.loads(state_path.read_text(encoding="utf-8"))
            assert st_rb1.get("direction") == "rollback", st_rb1
            assert st_rb1["status"] == "rollback_failed", st_rb1

            # Clear the glitch and attempt forward: must refuse exit 3 and name 'rollback'.
            s_doc["fail_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_f2, o_f2, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f2 == 3, o_f2
            assert o_f2["recording"] is False, o_f2
            assert o_f2.get("recommended_command") == "rollback", o_f2
            assert "rollback" in o_f2.get("error", "").lower(), o_f2

            # No foreign encryption key was generated by install.py.
            enc_path = fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key"
            assert not enc_path.exists(), "foreign key generated while rollback incomplete"

            # Completing rollback recovers Stage 1 and clears forward steps for a fresh forward.
            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 0, o_rb2
            assert o_rb2["recording"] is True, o_rb2
            st_done = json.loads(state_path.read_text(encoding="utf-8"))
            assert st_done["status"] == "rolled_back"
            assert st_done["completed_steps"] == []
            assert st_done.get("begun_steps", []) == []

            c_f3, o_f3, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f3 == 0, o_f3
            assert enc_path.read_text(encoding="utf-8").strip() == _TEST_ENCRYPTION_KEY
        finally:
            fx.close()

    def test_forward_resume_after_partial_manual_rollback_step12(self, tmp_path: Path) -> None:
        """H1 Scenario B (step 12): forward refuses exit 3 after partial manual rollback."""
        fx = _setup_stage1_station(
            tmp_path, fail_systemctl_cmd={"restart silvasonic.target": (1, "target failed")}
        )
        try:
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 1 and o1["failed_step"] == "activate_stage2_services", o1

            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {f"start {_TEST_RECORDER_UNIT}": [1, "usb glitch"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_rb1, o_rb1, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb1 == 1, o_rb1

            s_doc["fail_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_f2, o_f2, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f2 == 3, o_f2
            assert o_f2.get("recommended_command") == "rollback", o_f2

            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 0, o_rb2
            assert o_rb2["recording"] is True, o_rb2
        finally:
            fx.close()

    def test_partial_rollback_then_forward_then_rollback_raised_schema(
        self, tmp_path: Path
    ) -> None:
        """H1 Scenario B (raised schema): forward refuses; rollback finishes with DB uv == 1."""
        fx = _setup_stage1_station(
            tmp_path,
            db_user_version=1,
            stage2_target_schema=2,
            stage2_min_schema=2,
            fail_systemctl_cmd={"restart silvasonic.target": (1, "target failed")},
        )
        try:
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 1, o1

            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {f"start {_TEST_RECORDER_UNIT}": [1, "usb glitch"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_rb1, o_rb1, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb1 == 1, o_rb1

            s_doc["fail_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_f2, o_f2, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f2 == 3, o_f2

            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 0, o_rb2
            assert o_rb2["recording"] is True, o_rb2
            assert o_rb2["database_restored"] is True, o_rb2
            db_path = fx.old_data_dir / "database" / "silvasonic.db"
            assert _read_db_version_and_tables(db_path)[0] == 1

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
        finally:
            fx.close()

    def test_kill_inside_step7_then_rollback_restarts_recorders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: hard kill inside Step 7 records intent so rollback restarts Recorders cleanly."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            orig = mod._step_stop_recorders

            def _kill_after(state: Any, *, timeout_s: float) -> None:
                orig(state, timeout_s=timeout_s)
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_stop_recorders", _kill_after)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137
            monkeypatch.undo()

            # Rollback must restart the stopped Recorder and re-enable user container service.
            c_rb1, o_rb1, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb1 == 0, o_rb1
            assert o_rb1["recording"] is True, o_rb1
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert s_doc["units"][_TEST_RECORDER_UNIT]["active"] is True
            assert s_doc["user_units"]["silvasonic.service"]["enabled"] is True
            assert s_doc["user_units"]["silvasonic.service"]["active"] is True

            # Second rollback is an idempotent no-op.
            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 0 and o_rb2["already_rolled_back"] is True, o_rb2

            # Subsequent forward starts fresh from Step 1 and keeps the original encryption key.
            c_f2, o_f2, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f2 == 0, o_f2
            enc_path = fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key"
            assert enc_path.read_text(encoding="utf-8").strip() == _TEST_ENCRYPTION_KEY
        finally:
            fx.close()

    def test_kill_inside_step2_then_rollback_restores_container_service(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: hard kill inside Step 2 records intent so rollback restores user service."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            orig = mod._step_stop_containers

            def _kill_after(state: Any) -> None:
                orig(state)
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_stop_containers", _kill_after)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_forward_argv(fx))
            assert exc_info.value.code == 137
            monkeypatch.undo()

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True, o_rb
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert s_doc["user_units"]["silvasonic.service"]["enabled"] is True
            assert s_doc["user_units"]["silvasonic.service"]["active"] is True
        finally:
            fx.close()

    def test_manual_rollback_sigterm_saves_state_and_blocks_forward(self, tmp_path: Path) -> None:
        """Pillar 1: SIGTERM during manual rollback saves rollback_failed and blocks forward."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            # Make Recorder start slow enough that SIGTERM arrives during RB Step 5.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc.setdefault("recorder_start_delays", {})[_TEST_RECORDER_UNIT] = 1.5
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            env = dict(os.environ)
            env["PATH"] = f"{fx.bin_dir}{os.pathsep}{env.get('PATH', '')}"
            env["SILVASONIC_MIGRATE_API_HEALTH_URL"] = fx.api_health_url
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            cmd = [sys.executable, "-I", str(_MIGRATE_SCRIPT), *_rollback_argv(fx)]

            def _reset_sigs() -> None:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                preexec_fn=_reset_sigs,
            )
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            deadline = time.monotonic() + 15.0
            sent = False
            while time.monotonic() < deadline:
                if state_path.is_file():
                    st_live = json.loads(state_path.read_text(encoding="utf-8"))
                    if "restore_env_and_leftovers" in st_live.get("rollback_completed_steps", []):
                        proc.send_signal(signal.SIGTERM)
                        sent = True
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            assert sent, "failed to deliver SIGTERM during manual rollback"
            stdout, _stderr = proc.communicate(timeout=20.0)
            assert proc.returncode == 1, (proc.returncode, stdout)
            out_sig = json.loads(stdout)
            assert out_sig["ok"] is False

            st_after = json.loads(state_path.read_text(encoding="utf-8"))
            assert st_after.get("direction") == "rollback", st_after
            assert st_after["status"] == "rollback_failed", st_after

            # Forward must refuse while rollback is incomplete.
            s_doc["recorder_start_delays"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_f2, o_f2, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f2 == 3, o_f2
            assert o_f2.get("recommended_command") == "rollback", o_f2

            # Manual rollback finishes cleanly and clears forward steps.
            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 0, o_rb2
            assert o_rb2["recording"] is True, o_rb2
            st_final = json.loads(state_path.read_text(encoding="utf-8"))
            assert st_final["status"] == "rolled_back"
            assert st_final["completed_steps"] == []
        finally:
            fx.close()

    def test_pre_installer_key_guard_stops_before_installer_and_rollback_restores_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pillar 3: missing/wrong encryption-key stops before install.py; rollback verifies key."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Pre-populate Stage 1 encryption-key matching .env.
            cred_dir = fx.root / "etc" / "silvasonic" / "credentials"
            cred_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            enc_path = cred_dir / "encryption-key"
            enc_path.write_text(_TEST_ENCRYPTION_KEY, encoding="utf-8")
            os.chmod(enc_path, 0o600)

            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            # Kill right after Step 9 so Step 10 has not run yet.
            def _kill_before_step10(*_a: Any, **_k: Any) -> None:
                raise SystemExit(137)

            monkeypatch.setattr(mod, "_step_install_stage2_nostart", _kill_before_step10)
            with (
                pytest.raises(SystemExit),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_forward_argv(fx))
            monkeypatch.undo()

            # Delete encryption-key before Step 10 and spy on _run_installer: must stop exit 1
            # BEFORE install.py is ever called!
            enc_path.unlink()
            installer_calls: list[list[str]] = []
            orig_run_installer = mod._run_installer

            def _spy_installer(root: Path, sub_argv: list[str], **kwargs: Any) -> Any:
                installer_calls.append(list(sub_argv))
                return orig_run_installer(root, sub_argv, **kwargs)

            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            monkeypatch.setattr(mod, "_run_installer", _spy_installer)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main(_forward_argv(fx, "--no-auto-rollback"))
            assert rc == 1, buf.getvalue()
            assert installer_calls == [], f"install.py ran without station key: {installer_calls}"
            assert not enc_path.exists(), "a new encryption key was generated"

            # Also verify a wrong key stops before install.py.
            foreign_key = base64.urlsafe_b64encode(b"9" * 32).decode("ascii")
            enc_path.write_text(foreign_key, encoding="utf-8")
            os.chmod(enc_path, 0o600)
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = mod.main(_forward_argv(fx, "--no-auto-rollback"))
            assert rc2 == 1, buf2.getvalue()
            assert installer_calls == [], f"install.py ran with foreign key: {installer_calls}"
            monkeypatch.undo()

            # Manual rollback must restore the original pre-existing encryption-key and verify hash,
            # leaving no original key stranded in rollback-aside/ or preexisting-credentials/.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert enc_path.is_file()
            assert enc_path.read_text(encoding="utf-8").strip() == _TEST_ENCRYPTION_KEY
            state_dir = fx.root / "etc" / "silvasonic" / "stage2-migration"
            rb_aside = state_dir / "rollback-aside"
            assert rb_aside.is_dir(), "foreign encryption-key should be archived in rollback-aside"
            assert any("encryption-key__foreign" in p.name for p in rb_aside.iterdir()), list(
                rb_aside.iterdir()
            )
            for sub in ("rollback-aside", "preexisting-credentials"):
                d = state_dir / sub
                if d.is_dir():
                    for p in d.iterdir():
                        if p.is_file():
                            assert p.read_text(encoding="utf-8").strip() != _TEST_ENCRYPTION_KEY, p
        finally:
            fx.close()

    def test_rollback_verifies_live_db_user_version_and_units_before_exit_0(
        self, tmp_path: Path
    ) -> None:
        """Pillars 2 & 4: rollback refuses exit 0 if live DB uv != recorded or user service down."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            # Tamper state.json so rollback_completed_steps falsely claims DB restore done while
            # live DB is still at user_version 2: rollback MUST fail, never print restored=True.
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st["rollback_completed_steps"] = ["restore_database_if_needed"]
            st["database_restored"] = True
            state_path.write_text(json.dumps(st), encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 1, o_rb
            assert o_rb.get("database_restored") is not True, o_rb

            # Now clear the tampered step so DB restores cleanly, but make user service fail
            # to stay enabled/active after enable (verify, do not assume!).
            st2 = json.loads(state_path.read_text(encoding="utf-8"))
            st2["rollback_completed_steps"] = [
                s for s in st2["rollback_completed_steps"] if s != "restore_database_if_needed"
            ]
            st2["database_restored"] = False
            state_path.write_text(json.dumps(st2), encoding="utf-8")
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {"--user is-active silvasonic.service": [3, "inactive"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 1, o_rb2
            assert o_rb2["ok"] is False
        finally:
            fx.close()


@pytest.mark.unit
class TestMigrateRollbackRoundTrip:
    """R5: ``forward`` then ``rollback`` against the real ``install.py``."""

    def test_round_trip_with_raised_schema_dropins_and_second_rollback(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            db_user_version=1,
            stage2_target_schema=2,
            stage2_min_schema=2,
            network_helper_enabled=True,
            network_helper_active=True,
            pre_existing_target_network_helper=True,
        )
        try:
            # Add two extra Stage 1 Recorder drop-ins to prove real install.py rollback behavior:
            # 1. pointing inside old_data (install.py rollback restores it once station.env is back)
            # 2. pointing to another /home path (install.py rollback keeps it out; tool restores it)
            dropin_dir = fx.root / "etc" / "systemd" / "system" / "silvasonic-recorder@.service.d"
            home_in_data = dropin_dir / "20-home-in-data.conf"
            home_in_data.write_text(
                f"[Service]\nReadWritePaths={fx.old_data_host}/recorder\n",
                encoding="utf-8",
            )
            os.chmod(home_in_data, 0o644)
            home_outside = dropin_dir / "30-home-outside.conf"
            home_outside.write_text(
                f"[Service]\nReadWritePaths=/home/{fx.container_user}/extra-home-dir\n",
                encoding="utf-8",
            )
            os.chmod(home_outside, 0o644)

            before_data_files = _snapshot_tree_files(fx.old_data_dir)
            before_dropins_digest = _tree_digest(dropin_dir)
            before_etc_entries = _list_tree_entries(
                fx.root / "etc",
                exclude_prefixes=("silvasonic/stage2-migration", "passwd", "group"),
            )
            before_opt_entries = _list_tree_entries(fx.root / "opt" / "silvasonic")

            # Forward to Stage 2 (schema bumps 1 -> 2).
            code_f, out_f, _ = fx.run_migrate(_forward_argv(fx))
            assert code_f == 0, out_f
            new_data_dir = fx.root / "var" / "lib" / "silvasonic"
            assert _read_db_version_and_tables(new_data_dir / "database" / "silvasonic.db")[0] == 2

            # Simulate audio recorded during Stage 2 and WAL/SHM sidecars beside the Stage 2 DB.
            stage2_audio_rel = "recorder/ultramic-384-evo-cafe/data/raw/2026-12-12T10-05-00Z.flac"
            (new_data_dir / stage2_audio_rel).write_bytes(b"audio-captured-during-stage2")
            (new_data_dir / "database" / "silvasonic.db-wal").write_bytes(b"synthetic-wal-bytes")
            (new_data_dir / "database" / "silvasonic.db-shm").write_bytes(b"synthetic-shm-bytes")

            # Clear call log so we can verify rollback calls cleanly.
            fx.log_file.unlink()
            code_rb, out_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb == 0, out_rb
            assert out_rb["ok"] is True
            assert out_rb["command"] == "rollback"
            assert out_rb["recording"] is True
            assert out_rb["database_restored"] is True
            assert out_rb["set_aside_path"] is not None

            # Data back at old_data_dir: pre-existing non-DB files byte-identical,
            # Stage 2 audio kept, and ownership matches recorded uid/gid across the tree.
            assert fx.old_data_dir.is_dir()
            for rel, content in before_data_files.items():
                if rel == "database/silvasonic.db":
                    continue
                assert (fx.old_data_dir / rel).read_bytes() == content, rel
            assert (fx.old_data_dir / stage2_audio_rel).read_bytes() == (
                b"audio-captured-during-stage2"
            )
            root_st = os.lstat(fx.old_data_dir)
            assert (root_st.st_uid, root_st.st_gid) == (fx.container_uid, fx.container_gid)
            for dirpath, dirnames, filenames in os.walk(fx.old_data_dir, followlinks=False):
                cur_dir = Path(dirpath)
                for entry_name in (*dirnames, *filenames):
                    est = os.lstat(cur_dir / entry_name)
                    assert (est.st_uid, est.st_gid) == (
                        fx.container_uid,
                        fx.container_gid,
                    ), cur_dir / entry_name

            # Live DB restored to snapshot (user_version == 1, mode 0644),
            # Stage 2 DB+WAL+SHM set aside.
            live_db = fx.old_data_dir / "database" / "silvasonic.db"
            ver, tables = _read_db_version_and_tables(live_db)
            assert ver == 1
            assert "stations" in tables
            assert "stage2_notes" not in tables
            assert (live_db.stat().st_mode & 0o777) == 0o644
            assert not (fx.old_data_dir / "database" / "silvasonic.db-wal").exists()
            assert not (fx.old_data_dir / "database" / "silvasonic.db-shm").exists()

            # Set-aside path exists inside old_data_dir/database (renamed back with tree)
            # with WAL+SHM.
            set_aside_name = Path(out_rb["set_aside_path"]).name
            set_aside_db = fx.old_data_dir / "database" / set_aside_name
            assert set_aside_db.is_file()
            assert (fx.old_data_dir / "database" / (set_aside_name + "-wal")).is_file()
            assert (fx.old_data_dir / "database" / (set_aside_name + "-shm")).is_file()
            assert _read_db_version_and_tables(set_aside_db)[0] == 2

            # Snapshot file itself is kept.
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["status"] == "rolled_back"
            assert Path(state_doc["snapshot_path"]).is_file()

            # Pre-existing target network-helper/ restored at /var/lib/silvasonic/network-helper.
            assert (
                fx.root / "var" / "lib" / "silvasonic" / "network-helper" / "last_trial.json"
            ).read_text(encoding="utf-8") == '{"trial": 1}\n'

            # Recorder drop-in directory is identical to before forward; prove 30-home-outside was
            # restored by migrate_station.py while 20-home-in-data was restored by install.py.
            assert _tree_digest(dropin_dir) == before_dropins_digest
            assert "30-home-outside.conf" in out_rb["restored_recorder_dropins"]
            assert "20-home-in-data.conf" not in out_rb["restored_recorder_dropins"]

            # /etc outside state dir (and passwd/group per M0) matches pre-forward exactly.
            after_etc_entries = _list_tree_entries(
                fx.root / "etc",
                exclude_prefixes=("silvasonic/stage2-migration", "passwd", "group"),
            )
            assert after_etc_entries == before_etc_entries

            # /opt/silvasonic/current points back to Stage 1 release, and every diff under
            # /opt/silvasonic is strictly within the justified set (stage2 release dir,
            # previous symlink, last-migration.json, managed-host-files.json, preserved backup).
            assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == (
                f"releases/{fx.stage1_release}"
            )
            assert os.readlink(fx.root / "opt" / "silvasonic" / "previous") == (
                f"releases/{fx.stage1_release}"
            )
            after_opt_entries = _list_tree_entries(fx.root / "opt" / "silvasonic")
            opt_diffs = sorted(
                k
                for k in (set(before_opt_entries) | set(after_opt_entries))
                if before_opt_entries.get(k) != after_opt_entries.get(k)
            )
            assert "current" not in opt_diffs
            for diff_rel in opt_diffs:
                assert (
                    diff_rel == "previous"
                    or diff_rel == "last-migration.json"
                    or diff_rel == "managed-host-files.json"
                    or diff_rel == f"releases/{fx.stage2_release}"
                    or diff_rel.startswith(f"releases/{fx.stage2_release}/")
                    or diff_rel == "preserved-host-files"
                    or diff_rel.startswith("preserved-host-files/")
                ), f"unexpected /opt/silvasonic diff: {diff_rel}"

            # SQLite user_version reads during rollback went via runuser (pre-restore + verify),
            # Recorders stopped BEFORE install.py rollback's daemon-reload (so install.py saw zero
            # active Recorders) and restarted afterwards, and user container service re-enabled.
            rb_calls = _read_calls(fx.log_file)
            rb_uv_calls = [
                c
                for c in rb_calls
                if c["tool"] == "runuser"
                and c["args"][:2] == ["-u", fx.container_user]
                and any("PRAGMA user_version" in tok for tok in c["args"])
            ]
            assert len(rb_uv_calls) >= 2, rb_calls
            idx_rb_stop = next(
                i
                for i, c in enumerate(rb_calls)
                if c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
            )
            idx_rb_reload = next(
                i
                for i, c in enumerate(rb_calls)
                if c["tool"] == "systemctl" and c["args"] == ["daemon-reload"]
            )
            idx_rb_start = next(
                i
                for i, c in enumerate(rb_calls)
                if c["tool"] == "systemctl" and c["args"] == ["start", _TEST_RECORDER_UNIT]
            )
            assert idx_rb_stop < idx_rb_reload < idx_rb_start
            assert any(
                c["tool"] == "runuser"
                and c["args"][:2] == ["-u", fx.container_user]
                and "systemctl" in c["args"]
                and "--user" in c["args"]
                and "enable" in c["args"]
                and "silvasonic.service" in c["args"]
                for c in rb_calls
            )

            # Second rollback is a no-op: exits 0 and changes zero bytes.
            before_second = _tree_digest(fx.root)
            code_rb2, out_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb2 == 0, out_rb2
            assert out_rb2["ok"] is True
            assert out_rb2["already_rolled_back"] is True
            assert _tree_digest(fx.root) == before_second
        finally:
            fx.close()

    def test_round_trip_with_distinct_station_user_chowns_forward_and_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L6/R5: full forward -> rollback chowns forward to station uid/gid and back to old."""
        fx = _setup_stage1_station(tmp_path, include_station_user_in_passwd=True)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            chown_calls: list[tuple[Path, int, int, frozenset[str]]] = []
            real_chown = mod._chown_tree_nofollow

            def _spy_chown(
                tree_root: Path,
                uid: int,
                gid: int,
                *,
                skip_top_dirs: frozenset[str] = frozenset(),
            ) -> None:
                chown_calls.append((tree_root, uid, gid, skip_top_dirs))
                real_chown(tree_root, uid, gid, skip_top_dirs=skip_top_dirs)

            monkeypatch.setattr(mod, "_chown_tree_nofollow", _spy_chown)

            buf_fwd = io.StringIO()
            with contextlib.redirect_stdout(buf_fwd):
                c_fwd = mod.main(_forward_argv(fx))
            o_fwd = json.loads(buf_fwd.getvalue())
            assert c_fwd == 0, o_fwd
            target_dir = fx.root / "var" / "lib" / "silvasonic"
            assert chown_calls == [(target_dir, 995, 995, frozenset({"network-helper"}))]

            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["ownership_changed"] is True

            chown_calls.clear()
            buf_rb = io.StringIO()
            with contextlib.redirect_stdout(buf_rb):
                c_rb = mod.main(_rollback_argv(fx))
            o_rb = json.loads(buf_rb.getvalue())
            assert c_rb == 0, o_rb
            assert chown_calls == [
                (target_dir, fx.container_uid, fx.container_gid, frozenset({"network-helper"}))
            ]

            for dirpath, dirnames, filenames in os.walk(fx.old_data_dir, followlinks=False):
                cur_dir = Path(dirpath)
                for entry_name in (*dirnames, *filenames):
                    est = os.lstat(cur_dir / entry_name)
                    assert (est.st_uid, est.st_gid) == (
                        fx.container_uid,
                        fx.container_gid,
                    ), cur_dir / entry_name
        finally:
            fx.close()

    def test_round_trip_with_unchanged_schema_leaves_database_untouched(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=1, stage2_min_schema=1
        )
        try:
            code_f, out_f, _ = fx.run_migrate(_forward_argv(fx))
            assert code_f == 0, out_f

            # Write a row during Stage 2 without raising user_version.
            stage2_db = fx.root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db"
            conn = sqlite3.connect(stage2_db)
            try:
                conn.execute("INSERT INTO stations (id, name) VALUES (2, 'kept-during-stage2')")
                conn.commit()
            finally:
                conn.close()

            code_rb, out_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb == 0, out_rb
            assert out_rb["database_restored"] is False
            assert out_rb["set_aside_path"] is None

            live_db = fx.old_data_dir / "database" / "silvasonic.db"
            conn2 = sqlite3.connect(live_db)
            try:
                rows = conn2.execute("SELECT name FROM stations ORDER BY id").fetchall()
            finally:
                conn2.close()
            assert rows == [("bench-station-01",), ("kept-during-stage2",)]
        finally:
            fx.close()

    def test_rollback_refuses_with_exit_3_after_later_stage2_install(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            code_f, out_f, _ = fx.run_migrate(_forward_argv(fx))
            assert code_f == 0, out_f

            # Install a second Stage 2 release so previous != stage1_release.
            s2_v2_tarball, s2_v2_rel = _build_release_tarball(
                tmp_path,
                version="0.13.1",
                commit="2" * 40,
                stage=2,
                min_schema_version=1,
                target_schema_version=1,
                models=_default_test_model_manifest(),
                web_marker="stage2-v2",
            )
            inst_env = {**os.environ, "PATH": str(fx.bin_dir)}
            inst2 = subprocess.run(
                [
                    sys.executable,
                    str(_INSTALL_SCRIPT),
                    "--root",
                    str(fx.root),
                    "install",
                    str(s2_v2_tarball),
                    "--check-timeout",
                    "5",
                ],
                capture_output=True,
                text=True,
                env=inst_env,
                check=False,
            )
            assert inst2.returncode == 0, inst2.stdout + inst2.stderr
            assert (
                os.readlink(fx.root / "opt" / "silvasonic" / "current") == f"releases/{s2_v2_rel}"
            )

            before = _tree_digest(fx.root)
            code_rb, out_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb == 3, out_rb
            assert out_rb["ok"] is False
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    @pytest.mark.parametrize("preexisting_target", [False, True])
    def test_rollback_after_failed_auto_rollback_recovers_station(
        self, tmp_path: Path, preexisting_target: bool
    ) -> None:
        """H1: manual rollback after exit 6 persists rollback progress and recovers station."""
        fx = _setup_stage1_station(
            tmp_path,
            venv_fail_import=True,
            pre_existing_target_network_helper=preexisting_target,
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "usb glitch")},
        )
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 6, out
            assert fx.old_data_dir.is_dir(), "auto-rollback already moved data back"

            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_after_6 = json.loads(state_path.read_text(encoding="utf-8"))
            rb_done_after_6 = state_after_6.get("rollback_completed_steps", [])
            assert "restore_data_dir" in rb_done_after_6, state_after_6
            assert "restore_env_and_leftovers" in rb_done_after_6, state_after_6

            # Operator fixed the USB glitch: clear fake systemctl failure.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {}
            s_doc["fail_once_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_dry, o_dry, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_dry == 0, o_dry
            assert not any("rename /var/lib/silvasonic back" in step for step in o_dry["plan"]), (
                o_dry["plan"]
            )

            code2, out2, _ = fx.run_migrate(_rollback_argv(fx))
            assert code2 == 0, json.dumps(out2, indent=1)
            assert out2["recording"] is True, out2
            assert (
                fx.old_data_dir
                / "recorder/ultramic-384-evo-cafe/data/raw/2026-12-12T10-00-00Z.flac"
            ).read_bytes() == b"precious-stage1-flac-audio-bytes"
            if preexisting_target:
                assert (
                    fx.root / "var" / "lib" / "silvasonic" / "network-helper" / "last_trial.json"
                ).is_file()
        finally:
            fx.close()

    def test_forward_rollback_forward_rollback_again(self, tmp_path: Path) -> None:
        """H1: try forward, roll back, try forward again, roll back again."""
        fx = _setup_stage1_station(tmp_path)
        try:
            for round_no in (1, 2):
                c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
                assert c_f == 0, (round_no, o_f)
                c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
                assert c_r == 0, (round_no, o_r)
                assert o_r["recording"] is True
                assert (fx.root / _LEFTOVER_JOURNALD_REL).is_file()
        finally:
            fx.close()

    def test_manual_rollback_after_step12_failure(self, tmp_path: Path) -> None:
        """H1: manual rollback recovers station after Step 12 failure."""
        fx = _setup_stage1_station(
            tmp_path, fail_systemctl_cmd={"restart silvasonic.target": (1, "target failed")}
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 1 and o_f["failed_step"] == "activate_stage2_services", o_f
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {}
            s_doc["fail_once_cmds"] = {}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_r == 0, o_r
            assert o_r["recording"] is True
            assert fx.old_data_dir.is_dir()
            assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == (
                f"releases/{fx.stage1_release}"
            )
        finally:
            fx.close()

    def test_rollback_refuses_before_stopping_recorders_when_snapshot_missing(
        self, tmp_path: Path
    ) -> None:
        """Review 1 M1-A: missing snapshot refuses exit 3 before stopping Recorders."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            snap = Path(o_f["snapshot_path"])
            assert snap.is_file()
            snap.rename(snap.with_name(snap.name + ".moved-by-operator"))

            before_digest = _tree_digest(fx.root)
            fx.log_file.write_text("", encoding="utf-8")

            c_dr, o_dr, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_dr == 3, o_dr
            assert o_dr["recording"] is True, o_dr

            c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_r == 3, o_r
            assert o_r["ok"] is False
            assert o_r["recording"] is True, o_r
            calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"] and c["args"][0] == "stop" for c in calls
            ), calls
            assert _tree_digest(fx.root) == before_digest
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["direction"] == "forward"
            assert state_doc["status"] == "completed"
        finally:
            fx.close()

    def test_rollback_refuses_before_stopping_recorders_when_old_env_missing(
        self, tmp_path: Path
    ) -> None:
        """Review 1 M1-B: missing old .env refuses exit 3 without stopping Recorders."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            env_file = fx.old_repo_dir / ".env"
            env_file.rename(env_file.with_name(".env.moved-by-operator"))

            before_digest = _tree_digest(fx.root)
            fx.log_file.write_text("", encoding="utf-8")

            c_dr, o_dr, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_dr == 3, o_dr
            assert o_dr["recording"] is True, o_dr

            c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_r == 3, o_r
            assert o_r["ok"] is False
            assert o_r["recording"] is True, o_r
            calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"] and c["args"][0] == "stop" for c in calls
            ), calls
            assert _tree_digest(fx.root) == before_digest
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["direction"] == "forward"
            assert state_doc["status"] == "completed"
        finally:
            fx.close()

    def test_mid_rollback_missing_old_env_restarts_recorders_before_failing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 1 M1-B mid-rollback: if .env vanishes after RB step 1, Recorders still restart."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            mod = _load_migrate_module()
            orig_save = mod._save_state

            def _kill_after_rb_step1(root: Path, state: dict[str, Any]) -> Path:
                saved = orig_save(root, state)
                if "stop_stage2_services" in state.get("rollback_completed_steps", []):
                    raise SystemExit(137)
                return saved

            monkeypatch.setattr(mod, "_save_state", _kill_after_rb_step1)
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(_rollback_argv(fx))
            assert exc_info.value.code == 137
            monkeypatch.undo()

            # Now old .env disappears while rollback is already past RB step 1.
            env_file = fx.old_repo_dir / ".env"
            env_file.rename(env_file.with_name(".env.gone"))

            c_r, o_r, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_r == 1, o_r
            assert o_r["recording"] is True, o_r
            assert o_r["failed_step"] == "restore_container_service", o_r
            assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == (
                f"releases/{fx.stage1_release}"
            )
        finally:
            fx.close()


@pytest.mark.unit
class TestMigrateSecretsBoundaryAndDryRun:
    """R6: secret redaction across all modes, injected exception boundary, and dry-run."""

    def _assert_no_secrets_leaked(
        self,
        *,
        stdout_obj: dict[str, Any],
        stderr: str,
        root: Path,
        log_file: Path,
    ) -> None:
        markers = (
            _TEST_ENCRYPTION_KEY,
            _TEST_GATEWAY_HASH,
            _TEST_CLOUD_PASS,
            _TEST_FLEET_TOKEN,
        )
        stdout_text = json.dumps(stdout_obj)
        state_path = root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
        state_text = state_path.read_text(encoding="utf-8") if state_path.is_file() else ""
        calls_text = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""
        for marker in markers:
            assert marker not in stdout_text, f"secret leaked to stdout: {marker[:12]}"
            assert marker not in stderr, f"secret leaked to stderr: {marker[:12]}"
            assert marker not in state_text, f"secret leaked to state.json: {marker[:12]}"
            assert marker not in calls_text, f"secret leaked to child argv: {marker[:12]}"

    def test_no_secret_leaks_in_check_forward_and_failure_classes(self, tmp_path: Path) -> None:
        fleet_env = [
            'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
            f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
        ]

        # 1. check + green forward
        fx1 = _setup_stage1_station(tmp_path / "case1", extra_env_lines=fleet_env)
        try:
            c_chk, o_chk, e_chk = fx1.run_migrate(_check_argv(fx1))
            assert c_chk == 0, o_chk
            self._assert_no_secrets_leaked(
                stdout_obj=o_chk, stderr=e_chk, root=fx1.root, log_file=fx1.log_file
            )
            c_fwd, o_fwd, e_fwd = fx1.run_migrate(_forward_argv(fx1))
            assert c_fwd == 0, o_fwd
            self._assert_no_secrets_leaked(
                stdout_obj=o_fwd, stderr=e_fwd, root=fx1.root, log_file=fx1.log_file
            )
        finally:
            fx1.close()

        # 2. step 10 failure -> exit 5 auto-rollback
        fx2 = _setup_stage1_station(
            tmp_path / "case2", extra_env_lines=fleet_env, venv_fail_import=True
        )
        try:
            c2, o2, e2 = fx2.run_migrate(_forward_argv(fx2))
            assert c2 == 5, o2
            self._assert_no_secrets_leaked(
                stdout_obj=o2, stderr=e2, root=fx2.root, log_file=fx2.log_file
            )
        finally:
            fx2.close()

        # 3. step 10 failure + rollback failure -> exit 6
        fx3 = _setup_stage1_station(
            tmp_path / "case3",
            extra_env_lines=fleet_env,
            venv_fail_import=True,
            fail_systemctl_cmd={f"start {_TEST_RECORDER_UNIT}": (1, "boom")},
        )
        try:
            c3, o3, e3 = fx3.run_migrate(_forward_argv(fx3))
            assert c3 == 6, o3
            self._assert_no_secrets_leaked(
                stdout_obj=o3, stderr=e3, root=fx3.root, log_file=fx3.log_file
            )
        finally:
            fx3.close()

        # 4. step 12 failure -> exit 1
        fx4 = _setup_stage1_station(
            tmp_path / "case4",
            extra_env_lines=fleet_env,
            fail_systemctl_cmd={"restart silvasonic.target": (1, "boom")},
        )
        try:
            c4, o4, e4 = fx4.run_migrate(_forward_argv(fx4))
            assert c4 == 1, o4
            self._assert_no_secrets_leaked(
                stdout_obj=o4, stderr=e4, root=fx4.root, log_file=fx4.log_file
            )
        finally:
            fx4.close()

    def test_no_secret_leaks_in_step3_rollback_and_no_auto_rollback(self, tmp_path: Path) -> None:
        fleet_env = [
            'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
            f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
        ]

        # 5. step 3 failure -> exit 1
        fx5 = _setup_stage1_station(tmp_path / "case5", extra_env_lines=fleet_env)
        parent5 = fx5.old_data_dir.parent
        orig_mode5 = parent5.stat().st_mode & 0o777
        try:
            os.chmod(parent5, 0o555)
            c5, o5, e5 = fx5.run_migrate(_forward_argv(fx5))
            assert c5 == 1, o5
            self._assert_no_secrets_leaked(
                stdout_obj=o5, stderr=e5, root=fx5.root, log_file=fx5.log_file
            )
        finally:
            os.chmod(parent5, orig_mode5)
            fx5.close()

        # 6. rollback after green forward -> exit 0
        fx6 = _setup_stage1_station(tmp_path / "case6", extra_env_lines=fleet_env)
        try:
            c6f, o6f, e6f = fx6.run_migrate(_forward_argv(fx6))
            assert c6f == 0, o6f
            self._assert_no_secrets_leaked(
                stdout_obj=o6f, stderr=e6f, root=fx6.root, log_file=fx6.log_file
            )
            c6r, o6r, e6r = fx6.run_migrate(_rollback_argv(fx6))
            assert c6r == 0, o6r
            self._assert_no_secrets_leaked(
                stdout_obj=o6r, stderr=e6r, root=fx6.root, log_file=fx6.log_file
            )
        finally:
            fx6.close()

        # 7. step 10 failure with --no-auto-rollback -> exit 1 (R6 every failure class)
        fx7 = _setup_stage1_station(
            tmp_path / "case7", extra_env_lines=fleet_env, venv_fail_import=True
        )
        try:
            c7, o7, e7 = fx7.run_migrate(_forward_argv(fx7, "--no-auto-rollback"))
            assert c7 == 1, o7
            assert o7["recording"] is False
            self._assert_no_secrets_leaked(
                stdout_obj=o7, stderr=e7, root=fx7.root, log_file=fx7.log_file
            )
        finally:
            fx7.close()

    def test_unexpected_exception_in_step10_with_secrets_redacts_and_rolls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F1 + R6: unexpected exception in steps 7-11 redacts all secrets and auto-rolls back."""
        fx = _setup_stage1_station(
            tmp_path,
            extra_env_lines=[
                'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
                f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
            ],
        )
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _explode(_root: Path, _state: dict[str, Any]) -> None:
                raise RuntimeError(
                    f"step10 boom {_TEST_ENCRYPTION_KEY} {_TEST_GATEWAY_HASH} "
                    f"{_TEST_CLOUD_PASS} {_TEST_FLEET_TOKEN}"
                )

            monkeypatch.setattr(mod, "_backup_recorder_dropins", _explode)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            monkeypatch.setattr(sys, "stderr", err_buf)

            code = mod.main(_forward_argv(fx))
            parsed = json.loads(out_buf.getvalue())
            assert code == 5, parsed
            assert parsed["ok"] is False
            assert parsed["failed_step"] == "install_stage2_nostart"
            assert parsed["recording"] is True
            assert parsed["rolled_back"] is True
            assert "Traceback" in err_buf.getvalue()
            self._assert_no_secrets_leaked(
                stdout_obj=parsed, stderr=err_buf.getvalue(), root=fx.root, log_file=fx.log_file
            )
        finally:
            fx.close()

    def test_injected_exception_returns_redacted_json_and_stderr_traceback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            extra_env_lines=[
                'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
                f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
            ],
        )
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", str(fx.bin_dir))
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            def _explode(_root: Path, _state: dict[str, Any]) -> None:
                raise RuntimeError(
                    f"unexpected failure with {_TEST_ENCRYPTION_KEY} {_TEST_GATEWAY_HASH} "
                    f"{_TEST_CLOUD_PASS} {_TEST_FLEET_TOKEN}"
                )

            monkeypatch.setattr(mod, "_step_move_leftovers", _explode)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            monkeypatch.setattr(sys, "stderr", err_buf)

            code = mod.main(_forward_argv(fx))
            assert code == 1
            parsed = json.loads(out_buf.getvalue())
            assert parsed["ok"] is False
            assert parsed["error_type"] == "RuntimeError"
            assert "snapshot_database" in parsed["completed_steps"]
            assert "Traceback" in err_buf.getvalue()
            self._assert_no_secrets_leaked(
                stdout_obj=parsed, stderr=err_buf.getvalue(), root=fx.root, log_file=fx.log_file
            )
        finally:
            fx.close()

    def test_usage_error_exits_2_as_json(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            code, out, _ = fx.run_migrate(["--root", str(fx.root), "check"])
            assert code == 2, out
            assert out["ok"] is False
            assert out["exit_code"] == 2
        finally:
            fx.close()

    def test_dry_run_of_forward_and_rollback_changes_zero_bytes(self, tmp_path: Path) -> None:
        fx = _setup_stage1_station(tmp_path)
        try:
            before_fwd = _tree_digest(fx.root)
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx, "--dry-run"))
            assert c_f == 0, o_f
            assert o_f["ok"] is True
            assert o_f["dry_run"] is True
            assert isinstance(o_f["plan"], list) and len(o_f["plan"]) >= 10
            assert _tree_digest(fx.root) == before_fwd

            # Now perform a real forward, then test rollback --dry-run.
            c_real, o_real, _ = fx.run_migrate(_forward_argv(fx))
            assert c_real == 0, o_real

            before_rb = _tree_digest(fx.root)
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_rb == 0, o_rb
            assert o_rb["ok"] is True
            assert o_rb["dry_run"] is True
            assert isinstance(o_rb["plan"], list) and len(o_rb["plan"]) >= 5
            assert _tree_digest(fx.root) == before_rb
        finally:
            fx.close()

    def test_rollback_refuses_with_exit_3_when_old_data_path_recreated(
        self, tmp_path: Path
    ) -> None:
        """L1: rollback refuses with exit 3 before changing anything if old_data exists."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            # Simulate Stage 1 playbook or operator recreating <old-data> during Stage 2.
            fx.old_data_dir.mkdir(parents=True)
            (fx.old_data_dir / "recreated.txt").write_text("stray\n", encoding="utf-8")

            before_rb = _tree_digest(fx.root)
            fx.log_file.unlink()
            for extra in (("--dry-run",), ()):
                c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx, *extra))
                assert c_rb == 3, o_rb
                assert o_rb["ok"] is False
                assert o_rb["exit_code"] == 3
                err_low = o_rb["error"].lower()
                assert "move or remove" not in err_low, o_rb["error"]
                assert f"remove {fx.old_data_host.lower()}" not in err_low, o_rb["error"]
                assert _tree_digest(fx.root) == before_rb
                rb_calls = _read_calls(fx.log_file)
                assert not any(
                    c["tool"] == "systemctl" and c["args"][:1] == ["stop"] for c in rb_calls
                ), rb_calls
            assert (fx.root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db").is_file()
        finally:
            fx.close()

    def test_rollback_after_step3_failure_does_not_stop_healthy_stage1_recorders(
        self, tmp_path: Path
    ) -> None:
        """L3: rollback after a steps 1-6 failure leaves Stage 1 Recorders running untouched."""
        fx = _setup_stage1_station(tmp_path)
        parent = fx.old_data_dir.parent
        orig_mode = parent.stat().st_mode & 0o777
        try:
            os.chmod(parent, 0o555)
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 1, o_fwd
            assert o_fwd["failed_step"] == "snapshot_database"
        finally:
            os.chmod(parent, orig_mode)

        try:
            fx.log_file.unlink()
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["ok"] is True
            assert o_rb["recording"] is True
            rb_calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl"
                and c["args"][:1] in (["stop"], ["start"], ["restart"])
                and _TEST_RECORDER_UNIT in c["args"]
                for c in rb_calls
            ), f"rollback after step 3 touched Stage 1 Recorder: {rb_calls}"
            assert any(
                c["tool"] == "runuser"
                and c["args"][:2] == ["-u", fx.container_user]
                and "systemctl" in c["args"]
                and "--user" in c["args"]
                and "enable" in c["args"]
                and "silvasonic.service" in c["args"]
                for c in rb_calls
            )
        finally:
            fx.close()

    def test_preexisting_gateway_and_fleet_files_preserved_and_restored_on_rollback(
        self, tmp_path: Path
    ) -> None:
        """F5: pre-existing gateway.env/fleet.env/fleet-token move to state dir and restore."""
        fleet_env = [
            'SILVASONIC_FLEET_URL="https://fleet.example.invalid"',
            f"SILVASONIC_FLEET_TOKEN='{_TEST_FLEET_TOKEN}'",
            "SILVASONIC_FLEET_REPORT_INTERVAL_S=120",
        ]
        fx = _setup_stage1_station(tmp_path, extra_env_lines=fleet_env)
        try:
            orig_gw = b"# prior gateway config\nSILVASONIC_GATEWAY_USER=prior_admin\n"
            orig_fleet = (
                b"# prior fleet config\nSILVASONIC_FLEET_URL=https://prior.example.invalid\n"
            )
            orig_tok = b"sft_prior_existing_token_001"

            gw_path = fx.root / "etc" / "silvasonic" / "gateway.env"
            fleet_path = fx.root / "etc" / "silvasonic" / "fleet.env"
            cred_dir = fx.root / "etc" / "silvasonic" / "credentials"
            cred_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            tok_path = cred_dir / "fleet-token"

            gw_path.write_bytes(orig_gw)
            os.chmod(gw_path, 0o600)
            fleet_path.write_bytes(orig_fleet)
            os.chmod(fleet_path, 0o640)
            tok_path.write_bytes(orig_tok)
            os.chmod(tok_path, 0o600)

            code_chk, out_chk, _ = fx.run_migrate(_check_argv(fx))
            assert code_chk == 0, out_chk
            warnings_blob = "\n".join(out_chk["warnings"])
            assert "gateway.env" in warnings_blob
            assert "fleet.env" in warnings_blob
            assert "fleet-token" in warnings_blob
            assert "sft_prior_existing_token_001" not in json.dumps(out_chk)

            code_fwd, out_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert code_fwd == 0, out_fwd
            assert _TEST_GATEWAY_HASH in gw_path.read_text(encoding="utf-8")
            assert "https://fleet.example.invalid" in fleet_path.read_text(encoding="utf-8")
            assert tok_path.read_text(encoding="utf-8") == _TEST_FLEET_TOKEN

            # Original files must have been preserved inside the state directory, not deleted.
            state_dir = fx.root / "etc" / "silvasonic" / "stage2-migration"
            preserved_blobs = [
                p.read_bytes()
                for p in state_dir.rglob("*")
                if p.is_file() and p.name != "state.json"
            ]
            assert orig_gw in preserved_blobs
            assert orig_fleet in preserved_blobs
            assert orig_tok in preserved_blobs

            code_rb, out_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert code_rb == 0, out_rb
            assert gw_path.read_bytes() == orig_gw
            assert (gw_path.stat().st_mode & 0o777) == 0o600
            assert fleet_path.read_bytes() == orig_fleet
            assert (fleet_path.stat().st_mode & 0o777) == 0o640
            assert tok_path.read_bytes() == orig_tok
            assert (tok_path.stat().st_mode & 0o777) == 0o600
        finally:
            fx.close()

    def test_install_timeout_flag_threads_to_installer_and_validates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L7: --install-timeout validates positive floats and threads to install.py."""
        fx = _setup_stage1_station(tmp_path)
        try:
            for bad in ("0", "-10", "nan", "inf"):
                c_bad, o_bad, _ = fx.run_migrate(_forward_argv(fx, "--install-timeout", bad))
                assert c_bad == 2, (bad, o_bad)
                assert o_bad["ok"] is False
                assert o_bad["exit_code"] == 2
                assert "positive" in o_bad["error"].lower(), o_bad
                c_rb_bad, o_rb_bad, _ = fx.run_migrate(_rollback_argv(fx, "--install-timeout", bad))
                assert c_rb_bad == 2, (bad, o_rb_bad)
                assert o_rb_bad["ok"] is False
                assert o_rb_bad["exit_code"] == 2
                assert "positive" in o_rb_bad["error"].lower(), o_rb_bad

            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            recorded: list[tuple[str, float]] = []
            real_run_installer = mod._run_installer

            def _spy_run_installer(
                root: Path,
                sub_argv: list[str],
                *,
                timeout: float = 900.0,
            ) -> tuple[int, dict[str, Any] | None, str]:
                recorded.append((sub_argv[0], timeout))
                return real_run_installer(root, sub_argv, timeout=timeout)

            monkeypatch.setattr(mod, "_run_installer", _spy_run_installer)

            buf_fwd = io.StringIO()
            with contextlib.redirect_stdout(buf_fwd):
                c_fwd = mod.main(_forward_argv(fx, "--install-timeout", "1800"))
            o_fwd = json.loads(buf_fwd.getvalue())
            assert c_fwd == 0, o_fwd
            install_timeouts = [t for cmd, t in recorded if cmd == "install"]
            assert install_timeouts == [1800.0, 1800.0], recorded

            recorded.clear()
            buf_rb = io.StringIO()
            with contextlib.redirect_stdout(buf_rb):
                c_rb = mod.main(_rollback_argv(fx, "--install-timeout", "1200"))
            o_rb = json.loads(buf_rb.getvalue())
            assert c_rb == 0, o_rb
            rb_timeouts = [t for cmd, t in recorded if cmd == "rollback"]
            assert rb_timeouts == [1200.0], recorded
        finally:
            fx.close()

    def test_check_and_dry_run_write_no_bytecode_next_to_the_tool(self, tmp_path: Path) -> None:
        """L2: check and --dry-run write zero bytes anywhere, including __pycache__ under -I."""
        fx = _setup_stage1_station(tmp_path)
        try:
            stage = tmp_path / "staging"
            stage.mkdir()
            for name in ("migrate_station.py", "install.py"):
                shutil.copy2(_NATIVE_DIR / name, stage / name)
            stage_before = _tree_digest(stage)

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}
            }
            clean_env["PATH"] = str(fx.bin_dir)

            for argv in (_check_argv(fx), _forward_argv(fx, "--dry-run")):
                root_before = _tree_digest(fx.root)
                proc = subprocess.run(
                    [sys.executable, "-I", str(stage / "migrate_station.py"), *argv],
                    capture_output=True,
                    text=True,
                    env=clean_env,
                    check=False,
                )
                assert proc.returncode == 0, proc.stdout + proc.stderr
                assert not (stage / "__pycache__").exists(), sorted(
                    p.name for p in (stage / "__pycache__").iterdir()
                )
                assert _tree_digest(stage) == stage_before
                assert _tree_digest(fx.root) == root_before

            # Also verify rollback --dry-run writes no bytecode next to the staged tool.
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            root_before_rb = _tree_digest(fx.root)
            proc_rb = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(stage / "migrate_station.py"),
                    *_rollback_argv(fx, "--dry-run"),
                ],
                capture_output=True,
                text=True,
                env=clean_env,
                check=False,
            )
            assert proc_rb.returncode == 0, proc_rb.stdout + proc_rb.stderr
            assert not (stage / "__pycache__").exists(), sorted(
                p.name for p in (stage / "__pycache__").iterdir()
            )
            assert _tree_digest(stage) == stage_before
            assert _tree_digest(fx.root) == root_before_rb
        finally:
            fx.close()

    def test_old_repo_is_strictly_scoped_under_root(self, tmp_path: Path) -> None:
        """L3: --old-repo never escapes --root to read a host path outside --root."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Put a valid .env at a real host path OUTSIDE fx.root.
            outside_repo = tmp_path / "host-only-repo"
            outside_repo.mkdir()
            (outside_repo / ".env").write_bytes((fx.old_repo_dir / ".env").read_bytes())

            # Passing --old-repo <outside_repo> must look under <fx.root>/<outside_repo>, NOT
            # fall back to the real host path outside --root.
            argv_outside = [
                "--root",
                str(fx.root),
                "--old-repo",
                str(outside_repo),
                "check",
                "--tarball",
                str(fx.stage2_tarball),
            ]
            c_out, o_out, _ = fx.run_migrate(argv_outside)
            assert c_out == 3, o_out
            assert [p["name"] for p in o_out["failed_preconditions"]] == [
                "old_env_and_encryption_key"
            ], o_out

            # Path traversal via '..' must also stay scoped under --root.
            argv_trav = [
                "--root",
                str(fx.root),
                "--old-repo",
                f"/home/{fx.container_user}/../../../../{outside_repo.as_posix().lstrip('/')}",
                "check",
                "--tarball",
                str(fx.stage2_tarball),
            ]
            c_tr, o_tr, _ = fx.run_migrate(argv_trav)
            assert c_tr == 3, o_tr
            assert [p["name"] for p in o_tr["failed_preconditions"]] == [
                "old_env_and_encryption_key"
            ], o_tr

            # Forward records old_repo_host scoped under root (not raw unrooted host path).
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc.get("old_repo_host") == fx.old_repo_host, state_doc
        finally:
            fx.close()

    def test_useradd_receives_root_flag_when_root_is_not_slash(self, tmp_path: Path) -> None:
        """F4: useradd passes --root <root> whenever --root != / so it never mutates host /etc."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            ua_calls = [c for c in _read_calls(fx.log_file) if c["tool"] == "useradd"]
            assert len(ua_calls) == 1, ua_calls
            ua_args = ua_calls[0]["args"]
            assert "--root" in ua_args, ua_args
            assert ua_args[ua_args.index("--root") + 1] == str(fx.root), ua_args
        finally:
            fx.close()

    def test_concurrent_forward_and_rollback_refuse_when_migration_lock_held(
        self, tmp_path: Path
    ) -> None:
        """F5: exclusive flock on <root>/run/silvasonic-migrate.lock blocks concurrent mutators."""
        fx = _setup_stage1_station(tmp_path)
        try:
            lock_path = fx.root / "run" / "silvasonic-migrate.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    before = _tree_digest(fx.root)
                    c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
                    assert c_fwd == 3, o_fwd
                    assert o_fwd["ok"] is False
                    assert o_fwd.get("failed_step") == "migration_lock", o_fwd
                    assert o_fwd.get("recording") is True, o_fwd
                    assert _tree_digest(fx.root) == before

                    # Read-only check and --dry-run still succeed while lock is held.
                    c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
                    assert c_chk == 0, o_chk
                    c_dry, o_dry, _ = fx.run_migrate(_forward_argv(fx, "--dry-run"))
                    assert c_dry == 0, o_dry
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

            # Lock released: forward succeeds cleanly.
            c_ok, o_ok, _ = fx.run_migrate(_forward_argv(fx))
            assert c_ok == 0, o_ok

            with lock_path.open("a+", encoding="utf-8") as lock_fh2:
                fcntl.flock(lock_fh2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    before_rb = _tree_digest(fx.root)
                    c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
                    assert c_rb == 3, o_rb
                    assert o_rb["ok"] is False
                    assert o_rb.get("failed_step") == "migration_lock", o_rb
                    assert o_rb.get("recording") is True, o_rb
                    assert _tree_digest(fx.root) == before_rb

                    c_rb_dry, o_rb_dry, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
                    assert c_rb_dry == 0, o_rb_dry
                finally:
                    fcntl.flock(lock_fh2.fileno(), fcntl.LOCK_UN)
        finally:
            fx.close()

    def test_rollback_moves_recreated_leftover_and_preserves_prior_backups(
        self, tmp_path: Path
    ) -> None:
        """F7: M0 move-not-delete moves replaced live files aside and keeps earlier backups."""
        fx = _setup_stage1_station(tmp_path)
        try:
            orig_leftover = (fx.root / _LEFTOVER_JOURNALD_REL).read_bytes()
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 0, o1

            # Recreate the leftover path during Stage 2 with distinct content.
            recreated_bytes = b"[Journal]\n# recreated-during-stage2\n"
            live_leftover = fx.root / _LEFTOVER_JOURNALD_REL
            live_leftover.parent.mkdir(parents=True, exist_ok=True)
            live_leftover.write_bytes(recreated_bytes)

            cr1, or1, _ = fx.run_migrate(_rollback_argv(fx))
            assert cr1 == 0, or1
            assert live_leftover.read_bytes() == orig_leftover

            aside_dir = fx.root / "etc" / "silvasonic" / "stage2-migration" / "rollback-aside"
            aside_blobs = [p.read_bytes() for p in aside_dir.rglob("*") if p.is_file()]
            assert recreated_bytes in aside_blobs, "recreated live leftover was deleted, not moved"

            # Round 2 with edited leftover must keep prior backups inside state_dir/leftovers/.
            round2_bytes = b"[Journal]\nStorage=persistent\n# round-2\n"
            live_leftover.write_bytes(round2_bytes)
            c2, o2, _ = fx.run_migrate(_forward_argv(fx))
            assert c2 == 0, o2
            # Second rollback restores round-2 leftover cleanly.
            cr2, or2, _ = fx.run_migrate(_rollback_argv(fx))
            assert cr2 == 0, or2
            assert live_leftover.read_bytes() == round2_bytes
        finally:
            fx.close()

    def test_activating_recorder_fails_precondition_9_and_wrong_uid_fails_rollback(
        self, tmp_path: Path
    ) -> None:
        """F8: activating Recorder fails check; wrong Stage 1 Recorder UID fails rollback."""
        fx = _setup_stage1_station(tmp_path)
        try:
            # Subcase A: Recorder in 'activating' back-off must fail precondition 9, not warn 0.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"][_TEST_RECORDER_UNIT]["active"] = False
            s_doc["units"][_TEST_RECORDER_UNIT]["state"] = "activating"
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 3, o_chk
            assert [p["name"] for p in o_chk["failed_preconditions"]] == ["recorders_recording"], (
                o_chk
            )

            # Restore active Recorder, complete forward, then inject wrong UID on rollback restart.
            s_doc["units"][_TEST_RECORDER_UNIT]["active"] = True
            s_doc["units"][_TEST_RECORDER_UNIT].pop("state", None)
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            s_doc2 = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc2["fail_modes"][_TEST_RECORDER_UNIT] = "wrong_uid"
            fx.systemctl_state.write_text(json.dumps(s_doc2), encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 1, o_rb
            assert o_rb["ok"] is False
            assert o_rb.get("failed_step") == "installer_rollback_and_recorders", o_rb
            assert "uid" in o_rb["error"].lower(), o_rb["error"]
        finally:
            fx.close()

    def test_redaction_does_not_rewrite_old_data_host_in_state(self, tmp_path: Path) -> None:
        """H3: weak .env secret matching a path fragment must not corrupt state.json or rollback."""
        fx = _setup_stage1_station(
            tmp_path, extra_env_lines=["SILVASONIC_BACKUP_PASSWORD=silvasonic-data"]
        )
        try:
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 0, o1
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            st = json.loads(state_path.read_text(encoding="utf-8"))
            assert st["old_data_host"] == fx.old_data_host, st
            assert "<REDACTED>" not in str(st.get("snapshot_path", "")), st

            c2, o2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c2 == 0, o2
            assert fx.old_data_dir.is_dir()
            assert not (fx.old_data_dir.parent / "<REDACTED>").exists()
        finally:
            fx.close()

    def test_save_state_preserves_structural_fields_with_weak_secrets(self, tmp_path: Path) -> None:
        """H3/R2-L1: state.json saves fixed structural fields unredacted; last_error is redacted."""
        mod = _load_migrate_module()
        mod._RUNTIME_SECRETS.clear()
        login = pwd.getpwuid(os.getuid()).pw_name
        mod.parse_dotenv(
            "\n".join(
                [
                    "SILVASONIC_CLOUD_REMOTE_PASS=home",
                    "SILVASONIC_BACKUP_PASSWORD=silvasonic-data",
                    "SILVASONIC_UNIT_TOKEN=CAFE",
                    f"SILVASONIC_LOGIN_SECRET={login}",
                ]
            )
            + "\n"
        )
        root = tmp_path / "root"
        (root / "etc" / "silvasonic").mkdir(parents=True)
        state = {
            "schema_version": 1,
            "direction": "forward",
            "status": "in_progress",
            "started_at": "2026-12-13T00:00:00Z",
            "begun_steps": ["preflight_check"],
            "completed_steps": ["preflight_check"],
            "rollback_begun_steps": [],
            "rollback_completed_steps": [],
            "failed_step": None,
            "last_error": mod._redact_text(f"child failed with secret {login}", root=root),
            "recording": True,
            "old_data_host": f"/home/{login}/silvasonic-data",
            "old_data_uid": 1000,
            "old_data_gid": 1000,
            "old_data_user": login,
            "old_data_group": login,
            "old_repo_host": f"/home/{login}/silvasonic",
            "container_user": login,
            "container_uid": 1000,
            "station_user": "silvasonic",
            "stage1_release": "0.12.0+aaaaaaaa",
            "target_release": "0.13.0+11111111",
            "stage1_runtime_path": "/run/silvasonic",
            "stage1_station_env_content": (
                f"SILVASONIC_DATA_ROOT=/home/{login}/silvasonic-data\n"
                "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
            ),
            "stage1_station_env_mode": 0o640,
            "stage1_env_backup_name": "stage1-station.env",
            "gateway_address": ":80",
            "gateway_address_arg": None,
            "user_version": 1,
            "db_mode": 0o644,
            "active_recorders": [f"silvasonic-recorder@{_TEST_INSTANCE_ID}.service"],
            "recorder_instances": [_TEST_INSTANCE_ID],
            "existing_recorder_configs": [f"{_TEST_INSTANCE_ID}.json"],
            "snapshot_path": f"/home/{login}/silvasonic-stage1-snapshot-20261213T000000Z.db",
            "encryption_key_sha256": "a" * 64,
        }
        mod._save_state(root, state)
        loaded = json.loads((root / mod.STATE_FILE_REL).read_text(encoding="utf-8"))
        for key, value in state.items():
            if key == "last_error":
                continue
            assert loaded[key] == value, (key, loaded[key], value)
        assert "<REDACTED>" in str(loaded["last_error"])

        # Unknown / non-structural keys must be rejected by _save_state.
        bad_state = dict(state)
        bad_state["raw_secret_field"] = "never-allowed"
        with pytest.raises(mod.MigrateError):
            mod._save_state(root, bad_state)

    def test_weak_env_secret_equal_to_login_name_does_not_block_forward(
        self, tmp_path: Path
    ) -> None:
        """R2-L1: weak .env secret equal to login name or path/unit fragment must not break runs."""
        login = pwd.getpwuid(os.getuid()).pw_name
        extra = [
            f"SILVASONIC_CLOUD_REMOTE_PASS={login}",
            "SILVASONIC_BACKUP_PASSWORD=silvasonic-data",
            "SILVASONIC_EXTRA_TOKEN=CAFE",
        ]
        fx = _setup_stage1_station(tmp_path, extra_env_lines=extra)
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert fx.old_data_dir.is_dir()
            assert o_rb["recording"] is True
        finally:
            fx.close()

    def test_weak_secret_matching_tool_verb_or_flag_completes_and_preserves_service_probes(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L1: weak .env secret like 'active'/'user'/'service' must not break tool argv."""
        extra = [
            "SILVASONIC_UPLOAD_TOKEN=active",
            "SILVASONIC_EXTRA_KEY=user",
            "SILVASONIC_OTHER_SECRET=service",
        ]
        fx = _setup_stage1_station(tmp_path, extra_env_lines=extra)
        try:
            # Make network-helper active & enabled so we verify check didn't swallow the probe.
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"]["silvasonic-network-helper.service"] = {
                "active": True,
                "enabled": True,
            }
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert state_doc["network_helper_active_before"] is True, state_doc
            assert state_doc["network_helper_enabled_before"] is True, state_doc

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True, o_rb

            # Guard must still refuse non-structural args carrying a runtime secret and
            # refuse active credentials in any arg.
            mod = _load_migrate_module()
            mod._RUNTIME_SECRETS.clear()
            mod._ACTIVE_CREDENTIAL_SECRETS.clear()
            mod._register_secret("active", active_credential=False)
            mod._register_secret(_TEST_ENCRYPTION_KEY, active_credential=True)
            with pytest.raises(mod.MigrateError):
                mod._assert_no_secret_in_argv(["systemctl", "--unexpected=active"])
            with pytest.raises(mod.MigrateError):
                mod._assert_no_secret_in_argv(["systemctl", _TEST_ENCRYPTION_KEY])
        finally:
            fx.close()

    def test_step8_refuses_swapped_symlink_or_changed_inode_and_chown_stays_in_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: Step 8 refuses symlink/inode swap; _chown_tree_nofollow never leaves its tree."""
        mod = _load_migrate_module()
        root = tmp_path / "root"
        victim = tmp_path / "victim-etc"
        (victim / "sub").mkdir(parents=True)
        (victim / "passwd").write_text("x", encoding="utf-8")
        (victim / "sub" / "shadow").write_text("y", encoding="utf-8")
        home = root / "home" / "login"
        home.mkdir(parents=True)
        (root / "var" / "lib").mkdir(parents=True)

        # Subcase A: login user swaps old_data_dir for a symlink before Step 8.
        old_link = home / "silvasonic-data"
        old_link.symlink_to(victim)
        state = {
            "old_data_host": "/home/login/silvasonic-data",
            "old_data_uid": 1000,
            "old_data_gid": 1000,
            "station_uid": 995,
            "station_gid": 995,
        }
        monkeypatch.setattr(mod, "_save_state", lambda *_a, **_k: None)
        with pytest.raises(mod.MigrateError):
            mod._step_move_data_dir(root, state)
        tgt = root / "var" / "lib" / "silvasonic"
        assert not tgt.exists() and not tgt.is_symlink(), "symlink was renamed into target"

        # Subcase B: real dir swapped with a different inode than recorded at preflight.
        old_link.unlink()
        orig_dir = home / "silvasonic-data"
        orig_dir.mkdir()
        orig_st = os.lstat(orig_dir)
        orig_dir.rmdir()
        swapped_dir = home / "silvasonic-data"
        swapped_dir.mkdir()
        # Ensure swapped dir genuinely differs in inode by creating a sibling placeholder first.
        if os.lstat(swapped_dir).st_ino == orig_st.st_ino:
            holder = home / "inode-holder"
            swapped_dir.rename(holder)
            swapped_dir.mkdir()
        assert os.lstat(swapped_dir).st_ino != orig_st.st_ino
        state_ino = {
            **state,
            "old_data_dev": orig_st.st_dev,
            "old_data_ino": orig_st.st_ino,
        }
        with pytest.raises(mod.MigrateError):
            mod._step_move_data_dir(root, state_ino)
        assert not tgt.exists(), "swapped directory with different inode was renamed"

        # Subcase C: _chown_tree_nofollow refuses a top-level symlink outright.
        top_sym = tmp_path / "top-sym"
        top_sym.symlink_to(victim)
        touched_paths: list[str] = []
        monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            mod.os, "lchown", lambda p, u, g: touched_paths.append(str(Path(p).resolve()))
        )
        monkeypatch.setattr(mod.os, "fchown", lambda fd, u, g: touched_paths.append(f"fd:{fd}"))
        monkeypatch.setattr(
            mod.os,
            "chown",
            lambda p, u, g, **kw: touched_paths.append(f"{p}:{kw}"),
        )
        with pytest.raises(mod.MigrateError):
            mod._chown_tree_nofollow(top_sym, 995, 995)
        assert touched_paths == [], touched_paths

        # Subcase D: interior symlink to victim inside a real dir is never followed.
        real_tree = tmp_path / "real-tree"
        real_tree.mkdir()
        (real_tree / "audio.flac").write_bytes(b"flac")
        (real_tree / "escape").symlink_to(victim)
        fchown_inos: list[int] = []
        chown_entries: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            mod.os,
            "fchown",
            lambda fd, u, g: fchown_inos.append(os.fstat(fd).st_ino),
        )
        monkeypatch.setattr(
            mod.os,
            "chown",
            lambda name, u, g, **kw: chown_entries.append(
                (str(name), bool(kw.get("follow_symlinks", True)))
            ),
        )
        mod._chown_tree_nofollow(real_tree, 995, 995)
        victim_inos = {
            os.lstat(victim).st_ino,
            os.lstat(victim / "sub").st_ino,
            os.lstat(victim / "passwd").st_ino,
        }
        assert not (set(fchown_inos) & victim_inos), fchown_inos
        assert os.lstat(real_tree).st_ino in fchown_inos
        assert all(follow is False for _name, follow in chown_entries), chown_entries
        assert any(name == "audio.flac" for name, _ in chown_entries), chown_entries

    def test_rollback_refuses_swapped_data_dir_or_symlinked_snapshot(self, tmp_path: Path) -> None:
        """M1: rollback refuses swapped target dir inode and symlinked snapshot before copy."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            st = json.loads(state_path.read_text(encoding="utf-8"))
            assert isinstance(st.get("old_data_dev"), int), st
            assert isinstance(st.get("old_data_ino"), int), st
            assert isinstance(st.get("snapshot_dev"), int), st
            assert isinstance(st.get("snapshot_ino"), int), st

            # Swap snapshot for a symlink pointing elsewhere: RB Step 2 must refuse.
            snap_path = Path(st["snapshot_path"])
            real_copy = tmp_path / "other-snap.db"
            real_copy.write_bytes(snap_path.read_bytes())
            snap_path.unlink()
            snap_path.symlink_to(real_copy)
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["recording"] is True, o_rb

            # Restore real snapshot (still different inode from recorded snapshot_ino -> refuse).
            snap_path.unlink()
            snap_path.write_bytes(real_copy.read_bytes())
            if os.lstat(snap_path).st_ino == st["snapshot_ino"]:
                alt = tmp_path / "alt-snap.db"
                alt.write_bytes(real_copy.read_bytes())
                snap_path.unlink()
                alt.rename(snap_path)
            c_rb2, o_rb2, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb2 == 3, o_rb2
            assert o_rb2["recording"] is True, o_rb2
        finally:
            fx.close()

    def test_step3_verifies_snapshot_integrity_and_user_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """IndRev L1: Step 3 fails before moving data if snapshot is corrupt or wrong uv."""
        fx = _setup_stage1_station(tmp_path, db_user_version=1)
        try:
            mod = _load_migrate_module()
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)

            # Subcase A: corrupt snapshot file written by helper must fail Step 3.
            bad_helper = (
                "import json, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "open(req['snapshot_path'], 'wb').write(b'not-a-valid-sqlite-database')\n"
                "print(json.dumps({'snapshot_path': req['snapshot_path'], 'size_bytes': 27}))\n"
            )
            monkeypatch.setattr(mod, "_SQLITE_SNAPSHOT_HELPER", bad_helper)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main(_forward_argv(fx))
            out = json.loads(buf.getvalue())
            assert rc == 1, out
            assert out["failed_step"] == "snapshot_database", out
            assert fx.old_data_dir.is_dir(), "data moved despite corrupt snapshot"
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()

            # Subcase B: valid SQLite snapshot with mismatched user_version (99 != 1) fails Step 3.
            wrong_uv_helper = (
                "import json, sqlite3, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "c = sqlite3.connect(req['snapshot_path'])\n"
                "c.execute('PRAGMA user_version = 99')\n"
                "c.commit(); c.close()\n"
                "print(json.dumps({'snapshot_path': req['snapshot_path'], 'size_bytes': 4096}))\n"
            )
            monkeypatch.setattr(mod, "_SQLITE_SNAPSHOT_HELPER", wrong_uv_helper)
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = mod.main(_forward_argv(fx))
            out2 = json.loads(buf2.getvalue())
            assert rc2 == 1, out2
            assert out2["failed_step"] == "snapshot_database", out2
        finally:
            fx.close()

    def test_measure_recording_now_checks_all_recorded_recorders(self, tmp_path: Path) -> None:
        """IndRev L3: with 2 recorded Recorders and 1 stopped, refusal JSON says recording=False."""
        fx = _setup_stage1_station(tmp_path)
        try:
            inst2 = "0869-0389-00000000BEEF"
            unit2 = f"silvasonic-recorder@{inst2}.service"
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["units"][unit2] = {"active": True, "enabled": True, "pid": 43002}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            _write_recorder_status(
                fx.root / "run" / "silvasonic",
                inst2,
                release_id=fx.stage1_release,
                state="recording",
            )
            proc2 = fx.root / "proc" / "43002"
            proc2.mkdir(parents=True, exist_ok=True)
            (proc2 / "exe").symlink_to(
                fx.root / "opt" / "silvasonic" / "current" / "bin" / "silvasonic-recorder"
            )
            (proc2 / "status").write_text(
                f"Name:\tsilvasonic-recorder\nUid:\t{fx.container_uid}\t{fx.container_uid}\t"
                f"{fx.container_uid}\t{fx.container_uid}\n",
                encoding="utf-8",
            )

            # Fail Step 12 so both Recorders are recorded in state.json.
            s_doc["fail_cmds"] = {"restart silvasonic.target": [1, "target failed"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c1, o1, _ = fx.run_migrate(_forward_argv(fx))
            assert c1 == 1, o1

            # Stop Recorder 2 while Recorder 1 remains active+recording; trigger a refusal (exit 3)
            # via mismatched tarball -> recording MUST be False (not all recorded Recorders run).
            s_doc2 = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc2["units"][unit2]["active"] = False
            fx.systemctl_state.write_text(json.dumps(s_doc2), encoding="utf-8")

            other_tar, _ = _build_release_tarball(
                tmp_path,
                version="0.14.0",
                commit="4" * 40,
                stage=2,
                models=_default_test_model_manifest(),
            )
            argv = _forward_argv(fx)
            argv[argv.index(str(fx.stage2_tarball))] = str(other_tar)
            c2, o2, _ = fx.run_migrate(argv)
            assert c2 == 3, o2
            assert o2["recording"] is False, o2
        finally:
            fx.close()

    def test_rollback_step1_checks_unit_stop_before_db_restore(self, tmp_path: Path) -> None:
        """IndRev L4: failing systemctl stop silvasonic.target aborts rollback before DB restore."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_cmds"] = {"stop silvasonic.target": [1, "stop refused"]}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 1, o_rb
            assert o_rb["failed_step"] == "stop_stage2_services", o_rb
            # Database must not have been restored or set aside while target stop failed.
            db_dir = fx.root / "var" / "lib" / "silvasonic" / "database"
            assert _read_db_version_and_tables(db_dir / "silvasonic.db")[0] == 2
            assert not any("set-aside" in p.name for p in db_dir.iterdir())
        finally:
            fx.close()

    def test_save_state_fsyncs_parent_directory_after_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """IndRev L6: _save_state fsyncs the state directory fd after os.replace."""
        mod = _load_migrate_module()
        root = tmp_path / "root"
        (root / "etc" / "silvasonic").mkdir(parents=True)
        events: list[tuple[str, int]] = []
        orig_replace = mod.os.replace
        orig_fsync = mod.os.fsync

        def _spy_replace(src: Any, dst: Any) -> None:
            orig_replace(src, dst)
            if str(dst).endswith("state.json"):
                events.append(("replace", os.lstat(Path(dst).parent).st_ino))

        def _spy_fsync(fd: int) -> None:
            st = os.fstat(fd)
            events.append(("fsync", st.st_ino))
            orig_fsync(fd)

        monkeypatch.setattr(mod.os, "replace", _spy_replace)
        monkeypatch.setattr(mod.os, "fsync", _spy_fsync)
        mod._save_state(root, {"schema_version": 1, "status": "in_progress"})

        state_dir_ino = os.lstat(root / mod.STATE_DIR_REL).st_ino
        replace_idx = next(i for i, (ev, _) in enumerate(events) if ev == "replace")
        post_dir_fsyncs = [
            ino for ev, ino in events[replace_idx + 1 :] if ev == "fsync" and ino == state_dir_ino
        ]
        assert post_dir_fsyncs, f"expected directory fsync after os.replace, got {events}"

    def test_exit6_after_recorders_verified_reports_live_recording_truthfully(
        self, tmp_path: Path
    ) -> None:
        """R2-L2: exit 6 reports recording=True when RB Step 5 verified Stage 1 Recorders."""
        fx = _setup_stage1_station(
            tmp_path,
            venv_fail_import=True,
            fail_systemctl_cmd={"--user enable --now silvasonic.service": (1, "user bus gone")},
        )
        try:
            code, out, stderr = fx.run_migrate(_forward_argv(fx))
            assert code == 6, out
            rec_status = json.loads(
                (fx.root / "run" / "silvasonic" / _TEST_INSTANCE_ID / "status.json").read_text(
                    encoding="utf-8"
                )
            )
            assert rec_status["version"] == fx.stage1_release
            assert rec_status["recorder"]["state"] == "recording"
            assert out["recording"] is True, (out["recording"], stderr)
            assert "station is NOT recording" not in stderr
        finally:
            fx.close()

    def test_rollback_moves_replaced_recorder_dropin_aside_instead_of_overwriting(
        self, tmp_path: Path
    ) -> None:
        """R2-L3: differing Stage 1 Recorder drop-in is moved aside before restoring backup."""
        fx = _setup_stage1_station(tmp_path)
        try:
            dropin = (
                fx.root
                / "etc"
                / "systemd"
                / "system"
                / "silvasonic-recorder@.service.d"
                / "10-silvasonic-station.conf"
            )
            old_bytes = dropin.read_bytes().replace(
                b"# Managed by silvasonic deploy/native/install.py",
                b"# written by an older installer",
            )
            assert old_bytes != dropin.read_bytes()
            dropin.write_bytes(old_bytes)

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert dropin.read_bytes() == old_bytes
            assert "10-silvasonic-station.conf" in o_rb["restored_recorder_dropins"], o_rb
            aside = fx.root / "etc" / "silvasonic" / "stage2-migration" / "rollback-aside"
            names = sorted(p.name for p in aside.iterdir()) if aside.is_dir() else []
            assert any("10-silvasonic-station.conf" in n for n in names), names
        finally:
            fx.close()

    def test_snapshot_captures_nonempty_uncheckpointed_wal_and_survives_rollback(
        self, tmp_path: Path
    ) -> None:
        """IndRev L5 (kills Mutation M7): Step 3 VACUUM INTO captures a non-empty WAL."""
        fx = _setup_stage1_station(
            tmp_path, db_user_version=1, stage2_target_schema=2, stage2_min_schema=2
        )
        try:
            db_path = fx.old_data_dir / "database" / "silvasonic.db"
            sentinel = "wal-uncheckpointed-sentinel-row"
            # Simulate a container SIGKILL leaving a non-empty uncheckpointed WAL on disk.
            writer_code = (
                "import sqlite3, sys, time\n"
                "conn = sqlite3.connect(sys.argv[1])\n"
                "conn.execute('PRAGMA journal_mode=WAL')\n"
                "conn.execute('PRAGMA wal_autocheckpoint=0')\n"
                "conn.execute('INSERT INTO stations (name) VALUES (?)', (sys.argv[2],))\n"
                "conn.commit()\n"
                "print('READY', flush=True)\n"
                "time.sleep(60)\n"
            )
            writer = subprocess.Popen(
                [sys.executable, "-c", writer_code, str(db_path), sentinel],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert writer.stdout is not None
                assert writer.stdout.readline().strip() == "READY"
                writer.kill()
                writer.wait(timeout=5.0)
            finally:
                if writer.poll() is None:
                    writer.kill()
                    writer.wait(timeout=5.0)

            wal_path = db_path.with_name(db_path.name + "-wal")
            assert wal_path.is_file() and wal_path.stat().st_size > 0, "expected non-empty WAL"

            # Prove sentinel lives ONLY in the uncheckpointed WAL (immutable=1 misses it).
            imm_uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
            imm_conn = sqlite3.connect(imm_uri, uri=True)
            try:
                imm_names = [r[0] for r in imm_conn.execute("SELECT name FROM stations").fetchall()]
            finally:
                imm_conn.close()
            assert sentinel not in imm_names, f"sentinel was already checkpointed: {imm_names}"

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            snap_path = Path(o_f["snapshot_path"])
            assert snap_path.is_file()
            snap_conn = sqlite3.connect(f"file:{snap_path.as_posix()}?mode=ro", uri=True)
            try:
                snap_names = [
                    r[0] for r in snap_conn.execute("SELECT name FROM stations").fetchall()
                ]
            finally:
                snap_conn.close()
            assert sentinel in snap_names, f"snapshot missed uncheckpointed WAL: {snap_names}"

            # Full raised-schema rollback restores the WAL row into Stage 1's live DB.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["database_restored"] is True
            rb_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                rb_names = [r[0] for r in rb_conn.execute("SELECT name FROM stations").fetchall()]
            finally:
                rb_conn.close()
            assert sentinel in rb_names, f"restored DB missed WAL row: {rb_names}"
        finally:
            fx.close()

    def test_migrate_station_parses_with_python_3_11_grammar(self) -> None:
        """Review 1 L6: deploy/native/migrate_station.py parses under Python 3.11 syntax."""
        source = _MIGRATE_SCRIPT.read_text(encoding="utf-8")
        ast.parse(source, filename=str(_MIGRATE_SCRIPT), feature_version=(3, 11))

    def test_check_and_dry_runs_make_no_mutating_calls_and_leave_fake_state_unchanged(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L5: check, forward --dry-run, rollback --dry-run make zero mutating calls."""
        ro_systemctl = {
            "list-units",
            "is-active",
            "is-enabled",
            "show",
            "show-environment",
            "cat",
            "status",
            "list-unit-files",
        }

        def _mutating_calls(log_path: Path) -> list[Any]:
            bad: list[Any] = []
            for c in _read_calls(log_path):
                a = [x for x in c["args"] if x != "--user"]
                if (
                    (c["tool"] == "systemctl" and (not a or a[0] not in ro_systemctl))
                    or (c["tool"] == "podman" and (not a or a[0] not in {"ps", "images"}))
                    or (c["tool"] == "loginctl" and (not a or a[0] != "show-user"))
                ):
                    bad.append(c["args"])
                elif c["tool"] in ("useradd", "udevadm", "systemd-tmpfiles"):
                    bad.append([c["tool"], *c["args"]])
            return bad

        def _fake_states(fx_obj: Stage1Fixture) -> dict[str, bytes]:
            return {p.name: p.read_bytes() for p in fx_obj.tmp_path.glob("*-state.json")}

        fx = _setup_stage1_station(tmp_path)
        try:
            for argv in (_check_argv(fx), _forward_argv(fx, "--dry-run")):
                before_states = _fake_states(fx)
                if fx.log_file.exists():
                    fx.log_file.unlink()
                c, o, _ = fx.run_migrate(argv)
                assert c == 0, o
                assert _mutating_calls(fx.log_file) == []
                assert _fake_states(fx) == before_states

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f

            before_rb_states = _fake_states(fx)
            fx.log_file.unlink()
            c_dr, o_dr, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_dr == 0, o_dr
            assert _mutating_calls(fx.log_file) == []
            assert _fake_states(fx) == before_rb_states
        finally:
            fx.close()

    def test_caddy_absent_and_wrong_model_hash_fail_preconditions(self, tmp_path: Path) -> None:
        """Review 1 L5: absent caddy fails precondition 3; bad model hash fails models check."""
        fx_c = _setup_stage1_station(tmp_path / "no_caddy", caddy_version_output=None)
        try:
            c, o, _ = fx_c.run_migrate(_check_argv(fx_c))
            assert c == 3, o
            assert [p["name"] for p in o["failed_preconditions"]] == ["caddy_and_address"]
        finally:
            fx_c.close()

        fx_m = _setup_stage1_station(tmp_path / "bad_model")
        try:
            (fx_m.old_data_dir / "models" / _TEST_MODEL_REL).write_bytes(b"tampered-weights")
            c2, o2, _ = fx_m.run_migrate(_check_argv(fx_m))
            assert c2 == 0, o2
            assert len(o2["missing_models"]) == 1
            assert o2["missing_models"][0]["id"] == "birdnet-synth-v1"
            assert any("birdnet-synth-v1" in w for w in o2["warnings"])
        finally:
            fx_m.close()

    def test_step2_refuse_stop_and_step13_health_503_failures(self, tmp_path: Path) -> None:
        """Review 1 L5: step 2 refuses lingering container; step 13 fails on non-200 health."""
        fx_s2 = _setup_stage1_station(tmp_path / "step2")
        try:
            ps = fx_s2.tmp_path / "podman-state.json"
            pdoc = json.loads(ps.read_text(encoding="utf-8"))
            pdoc["refuse_stop"] = ["silvasonic-controller"]
            ps.write_text(json.dumps(pdoc), encoding="utf-8")
            c, o, _ = fx_s2.run_migrate(_forward_argv(fx_s2))
            assert c == 1, o
            assert o["failed_step"] == "stop_containers", o
            calls = _read_calls(fx_s2.log_file)
            assert not any(
                c_item["tool"] == "systemctl" and c_item["args"] == ["stop", _TEST_RECORDER_UNIT]
                for c_item in calls
            )
        finally:
            fx_s2.close()

        fx_s13 = _setup_stage1_station(tmp_path / "step13", api_health_status=503)
        try:
            argv = _forward_argv(fx_s13)
            argv[argv.index("--check-timeout") + 1] = "1"
            c2, o2, _ = fx_s13.run_migrate(argv)
            assert c2 == 1, o2
            assert o2["failed_step"] == "verify_stage2", o2
            assert o2["recording"] is True, o2
        finally:
            fx_s13.close()

    @pytest.mark.parametrize("mode", ["wrong_version", "stale_status", "wrong_exe", "stopped"])
    def test_step11_rejects_bad_recorder_modes_and_auto_rolls_back(
        self, tmp_path: Path, mode: str
    ) -> None:
        """Review 1 L5: Step 11 rejects bad Recorder states and auto-rolls back with exit 5."""
        fx = _setup_stage1_station(tmp_path)
        try:
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["fail_modes"][_TEST_RECORDER_UNIT] = mode
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            argv = _forward_argv(fx)
            argv[argv.index("--check-timeout") + 1] = "1"
            c, o, _ = fx.run_migrate(argv)
            assert c == 5, (mode, o)
            assert o["failed_step"] == "start_and_verify_recorders", o
            assert o["recording"] is True, o
        finally:
            fx.close()

    def test_rollback_keeps_disabled_user_service_disabled(self, tmp_path: Path) -> None:
        """Review 1 L5: rollback step 6 does not enable a user unit that was disabled before."""
        fx = _setup_stage1_station(tmp_path)
        try:
            s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            s_doc["user_units"]["silvasonic.service"] = {"active": False, "enabled": False}
            fx.systemctl_state.write_text(json.dumps(s_doc), encoding="utf-8")
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            s2 = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert s2["user_units"]["silvasonic.service"] == {"active": False, "enabled": False}
        finally:
            fx.close()

    def test_rollback_preserves_stage2_created_network_helper_statedir(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L4: Stage 2 StateDirectory network-helper/ moves back cleanly on rollback."""
        fx = _setup_stage1_station(tmp_path)
        try:
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            nh = fx.root / "var" / "lib" / "silvasonic" / "network-helper"
            nh.mkdir(mode=0o700, exist_ok=True)
            os.chmod(nh, 0o700)
            (nh / "last_trial.json").write_text('{"stage":2}\n', encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True
            assert (fx.old_data_dir / "network-helper" / "last_trial.json").read_text(
                encoding="utf-8"
            ) == '{"stage":2}\n'
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
        finally:
            fx.close()

    def test_real_sigkill_subprocess_mid_forward_recovers_on_rollback_and_forward(
        self, tmp_path: Path
    ) -> None:
        """Review 1 L5: real OS SIGKILL mid-Step-7 (no finally cleanup) recovers cleanly."""
        fx = _setup_stage1_station(tmp_path)
        try:
            ready_marker = tmp_path / "sigkill-ready.flag"
            real_systemctl = fx.bin_dir / "systemctl"
            orig_systemctl = fx.bin_dir / "systemctl.real"
            real_systemctl.rename(orig_systemctl)
            real_systemctl.write_text(
                "#!/bin/sh\n"
                f'if [ "$1" = "stop" ] && [ "$2" = "{_TEST_RECORDER_UNIT}" ]; then\n'
                f'    "{orig_systemctl}" "$@"\n'
                f'    printf "ready" > "{ready_marker}"\n'
                "    sleep 30\n"
                "fi\n"
                f'exec "{orig_systemctl}" "$@"\n',
                encoding="utf-8",
            )
            os.chmod(real_systemctl, 0o755)

            env = dict(os.environ)
            env["PATH"] = f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["SILVASONIC_MIGRATE_API_HEALTH_URL"] = fx.api_health_url
            proc = subprocess.Popen(
                [sys.executable, str(_MIGRATE_SCRIPT), *_forward_argv(fx)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while not ready_marker.is_file() and time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.02)
                assert ready_marker.is_file(), f"child exited early: rc={proc.poll()}"
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5.0)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            # Restore real systemctl shim (stale lock file remains on disk after SIGKILL).
            real_systemctl.unlink()
            orig_systemctl.rename(real_systemctl)
            lock_file = fx.root / "run" / "silvasonic-migrate.lock"
            assert lock_file.is_file(), "lock file should remain on disk after SIGKILL"

            # Manual rollback must acquire the released flock and recover Stage 1 completely.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True, o_rb
            assert fx.old_data_dir.is_dir()

            # Subsequent forward starts fresh and completes cleanly.
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            assert o_f["recording"] is True, o_f
        finally:
            fx.close()

    def test_debian13_caddy_2_6_2_and_no_credentials_dir_check_forward_and_rollback(
        self, tmp_path: Path
    ) -> None:
        """wp/s11c first-station case: Debian 13 Caddy 2.6.2-12+deb13u1, no credentials dir yet."""
        fx = _setup_stage1_station(tmp_path, caddy_version_output="2.6.2-12+deb13u1")
        try:
            cred_dir = fx.root / "etc" / "silvasonic" / "credentials"
            enc_key = cred_dir / "encryption-key"
            assert not cred_dir.exists()
            assert not enc_key.exists()
            assert not (fx.bin_dir / "caddy").exists()
            assert (fx.root / "usr" / "bin" / "caddy").is_file()

            before_check = _tree_digest(fx.root)
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["ok"] is True
            assert o_chk["failed_preconditions"] == []
            assert not cred_dir.exists()
            assert _tree_digest(fx.root) == before_check

            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            assert o_f["ok"] is True
            assert o_f["recording"] is True
            assert cred_dir.is_dir() and not cred_dir.is_symlink()
            assert (os.lstat(cred_dir).st_mode & 0o777) == 0o700
            assert enc_key.is_file() and not enc_key.is_symlink()
            assert (os.lstat(enc_key).st_mode & 0o777) == 0o600
            assert enc_key.read_text(encoding="utf-8") == _TEST_ENCRYPTION_KEY

            # Caddy 2.6.2-12+deb13u1 (< 2.8.0) must render 'basicauth', not 'basic_auth'.
            caddyfile = (fx.root / "etc" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
            non_comment = "\n".join(
                ln for ln in caddyfile.splitlines() if not ln.lstrip().startswith("#")
            )
            assert "basicauth " in non_comment, caddyfile
            assert "basic_auth " not in non_comment, caddyfile

            # Rollback removes the empty credentials dir and restores Debian Caddyfile.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True
            assert not enc_key.exists()
            assert not cred_dir.exists()
            assert "debian-default" in (fx.root / "etc" / "caddy" / "Caddyfile").read_text(
                encoding="utf-8"
            )
        finally:
            fx.close()

    def test_check_probes_host_caddy_dropin_binary_not_path(self, tmp_path: Path) -> None:
        """wp/s11c C2/R2-L3: check probes merged host+release Caddy drop-in binary under --root."""
        fx = _setup_stage1_station(tmp_path, caddy_version_output="2.6.2-12+deb13u1")
        try:
            # Put a bogus newer caddy on PATH to prove PATH is ignored.
            path_caddy = fx.bin_dir / "caddy"
            path_caddy.write_text("#!/bin/sh\necho 'v2.9.9'\n", encoding="utf-8")
            os.chmod(path_caddy, 0o755)

            # Host drop-in sorting after silvasonic.conf overrides ExecStart to a custom binary.
            dropin_dir = fx.root / "etc" / "systemd" / "system" / "caddy.service.d"
            dropin_dir.mkdir(parents=True, exist_ok=True)
            (dropin_dir / "zz-local.conf").write_text(
                "[Service]\nExecStart=\nExecStart=/usr/local/bin/caddy-custom run\n",
                encoding="utf-8",
            )
            c1, o1, _ = fx.run_migrate(_check_argv(fx))
            assert c1 == 3, o1
            assert [p["name"] for p in o1["failed_preconditions"]] == ["caddy_and_address"]

            # Place a valid Debian 13 Caddy 2.6.2 binary at that exact path under --root.
            custom_bin = fx.root / "usr" / "local" / "bin" / "caddy-custom"
            custom_bin.parent.mkdir(parents=True, exist_ok=True)
            custom_bin.write_text("#!/bin/sh\necho '2.6.2-12+deb13u1'\n", encoding="utf-8")
            os.chmod(custom_bin, 0o755)
            c2, o2, _ = fx.run_migrate(_check_argv(fx))
            assert c2 == 0, o2
        finally:
            fx.close()

    def test_corrupt_managed_host_state_and_missing_meminfo_become_named_failures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """wp/s11c C4/C5: every installer error maps to a named precondition or failed_step."""
        fx = _setup_stage1_station(tmp_path)
        try:
            managed = fx.root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
            orig_managed = managed.read_bytes()
            meminfo = fx.root / "proc" / "meminfo"
            orig_meminfo = meminfo.read_bytes()

            # 1. Corrupt managed-host-files.json in check -> exit 3 (missing meminfo is fine
            #    since P6b removed install.py's proc/meminfo read).
            managed.write_text("{corrupt-json", encoding="utf-8")
            meminfo.unlink()
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 3, o_chk
            names = {p["name"] for p in o_chk["failed_preconditions"]}
            assert names == {"managed_host_state"}, o_chk

            # Restore managed-host-files.json and complete forward cleanly without proc/meminfo.
            managed.write_bytes(orig_managed)
            c_f, o_f, _ = fx.run_migrate(_forward_argv(fx))
            assert c_f == 0, o_f
            meminfo.write_bytes(orig_meminfo)

            # 2. Corrupt managed-host-files.json before rollback -> exit 3 before stopping units.
            stage2_managed = managed.read_bytes()
            managed.write_text('{"files": "not-a-list"}', encoding="utf-8")
            fx.log_file.write_text("", encoding="utf-8")
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["failed_step"] == "rollback_managed_host_state", o_rb
            assert o_rb["recording"] is True, o_rb
            assert not any(
                c["tool"] == "systemctl" and c["args"] and c["args"][0] == "stop"
                for c in _read_calls(fx.log_file)
            )
            managed.write_bytes(stage2_managed)

            # 3. Corrupt managed-host-files.json inside Step 13 -> named failed_step verify_stage2.
            mod = _load_migrate_module()
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            managed.write_text("{corrupt-step13", encoding="utf-8")
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            with pytest.raises(mod.MigrateError) as exc_info:
                mod._step_verify_stage2(fx.root, state_doc, timeout_s=1.0)
            assert exc_info.value.code == mod.EXIT_ERROR
            assert "managed host state" in str(exc_info.value).lower()
        finally:
            fx.close()


_MATRIX_FORWARD_STEP_FUNCS: dict[str, str] = {
    "stop_containers": "_step_stop_containers",
    "snapshot_database": "_step_snapshot_database",
    "move_leftovers": "_step_move_leftovers",
    "ensure_station_user": "_step_ensure_station_user",
    "write_credentials": "_step_write_credentials",
    "stop_recorders": "_step_stop_recorders",
    "move_data_dir": "_step_move_data_dir",
    "write_station_env": "_step_write_station_env",
    "install_stage2_nostart": "_step_install_stage2_nostart",
    "start_and_verify_recorders": "_step_start_and_verify_recorders",
    "activate_stage2_services": "_step_activate_stage2_services",
    "verify_stage2": "_step_verify_stage2",
}

_MATRIX_ROLLBACK_STEPS: tuple[str, ...] = (
    "stop_stage2_services",
    "restore_database_if_needed",
    "restore_data_dir",
    "restore_env_and_leftovers",
    "installer_rollback_and_recorders",
    "restore_container_service",
    "mark_rolled_back",
)

_STATE_SPACE_CASES: list[tuple[str, str, str, str]] = [
    ("forward", step_name, kill_point, follow_up)
    for step_name in _MATRIX_FORWARD_STEP_FUNCS
    for kill_point in ("before", "inside", "after")
    for follow_up in ("forward", "rollback_twice")
] + [
    ("rollback", step_name, kill_point, follow_up)
    for step_name in _MATRIX_ROLLBACK_STEPS
    for kill_point in ("before", "inside", "after")
    for follow_up in ("forward", "rollback_twice")
]


def _patch_inprocess_installer(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real ``deploy/native/install.py`` in-process for matrix speed (same argv/code)."""

    def _fast_run_installer(
        root: Path,
        sub_argv: list[str],
        *,
        timeout: float = 900.0,
    ) -> tuple[int, dict[str, Any] | None, str]:
        _ = timeout
        mod._register_structural_argv([sys.executable, str(mod._INSTALL_SCRIPT), str(root)])
        full_argv = [sys.executable, "-I", str(mod._INSTALL_SCRIPT), "--root", str(root), *sub_argv]
        mod._assert_no_secret_in_argv(full_argv)
        mod._check_interrupted()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                rc = int(mod._install.main(["--root", str(root), *sub_argv]))
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else 1
        safe_stdout = mod._redact_text(out_buf.getvalue().strip(), root=root)
        safe_stderr = mod._redact_text(err_buf.getvalue().strip(), root=root)
        parsed: dict[str, Any] | None = None
        if safe_stdout:
            with contextlib.suppress(json.JSONDecodeError):
                doc = json.loads(safe_stdout)
                if isinstance(doc, dict):
                    parsed = mod._redact_json(doc, root=root)
        if parsed is not None and isinstance(parsed.get("error"), str):
            detail = parsed["error"]
        elif safe_stderr:
            detail = safe_stderr
        elif safe_stdout:
            detail = safe_stdout[:400]
        else:
            detail = f"exit code {rc}"
        return rc, parsed, detail

    monkeypatch.setattr(mod, "_run_installer", _fast_run_installer)


def _patch_inprocess_matrix_tools(
    mod: Any, fx: Stage1Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatch fake host tools and real ``install.py`` in-process for matrix speed.

    Executes the exact compiled fake-tool scripts in ``fx.bin_dir`` and the exact SQLite
    helper snippets without per-call Python subprocess startups. Only used in
    ``TestMigrateStateSpaceMatrix``; all R1-R6 tests keep full subprocess execution.
    """
    _patch_inprocess_installer(mod, monkeypatch)
    compiled_cache: dict[str, Any] = {}
    orig_run_cmd = mod._run_cmd
    orig_run_tool = mod._install._run_tool

    def _exec_script(
        tool_name: str,
        args: list[str],
        *,
        input_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        code_obj = compiled_cache.get(tool_name)
        script_path = fx.bin_dir / tool_name
        if code_obj is None:
            src = script_path.read_text(encoding="utf-8")
            code_obj = compile(src, str(script_path), "exec")
            compiled_cache[tool_name] = code_obj
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_argv = sys.argv
        old_stdin = sys.stdin
        saved_env: dict[str, str | None] = {}
        if extra_env:
            for k, v in extra_env.items():
                saved_env[k] = os.environ.get(k)
                os.environ[k] = v
        rc = 0
        try:
            sys.argv = [str(script_path), *args]
            if input_text is not None:
                sys.stdin = io.StringIO(input_text)
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                try:
                    exec(code_obj, {"__name__": "__main__"})
                except SystemExit as exc:
                    rc = (
                        int(exc.code)
                        if isinstance(exc.code, int)
                        else (0 if exc.code is None else 1)
                    )
        finally:
            sys.argv = old_argv
            sys.stdin = old_stdin
            for k, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev
        return subprocess.CompletedProcess(
            args=[tool_name, *args],
            returncode=rc,
            stdout=out_buf.getvalue(),
            stderr=err_buf.getvalue(),
        )

    def _dispatch(
        argv: list[str],
        *,
        input_text: str | None = None,
        env_extra: dict[str, str] | None = None,
        timeout: float | None = 60.0,
    ) -> subprocess.CompletedProcess[str] | None:
        if not argv:
            return None
        tool = Path(argv[0]).name
        args = list(argv[1:])
        if tool in ("systemctl", "podman", "useradd"):
            return _exec_script(tool, args, input_text=input_text, extra_env=env_extra)
        if tool == "caddy":
            with fx.log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "caddy", "args": args}) + "\n")
            out_file = fx.tmp_path / "caddy-output.txt"
            txt = out_file.read_text(encoding="utf-8") if out_file.is_file() else "v2.9.0\n"
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=txt, stderr="")
        if tool == "ss":
            with fx.log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "ss", "args": args}) + "\n")
            lines_file = fx.tmp_path / "ss-lines.txt"
            txt = lines_file.read_text(encoding="utf-8") if lines_file.is_file() else ""
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=txt, stderr="")
        if tool in ("udevadm", "systemd-tmpfiles"):
            with fx.log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": tool, "args": args}) + "\n")
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
        if tool == "runuser":
            with fx.log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "runuser", "args": args}) + "\n")
            if "--" not in args:
                return subprocess.CompletedProcess(args=argv, returncode=2, stdout="", stderr="")
            target_user = ""
            if "-u" in args:
                u_idx = args.index("-u")
                if u_idx + 1 < len(args):
                    target_user = args[u_idx + 1]
            inner = args[args.index("--") + 1 :]
            sub_env: dict[str, str] = dict(env_extra or {})
            sub_env["SILVASONIC_TEST_VIA_RUNUSER"] = target_user
            if inner and inner[0] == "env":
                idx = 1
                while idx < len(inner) and "=" in inner[idx] and not inner[idx].startswith("-"):
                    ek, ev = inner[idx].split("=", 1)
                    sub_env[ek] = ev
                    idx += 1
                inner = inner[idx:]
            if not inner:
                return subprocess.CompletedProcess(args=argv, returncode=2, stdout="", stderr="")
            # Run inline Python SQLite helper scripts in-process (same real sqlite3 calls).
            if inner[0] == sys.executable and "-c" in inner:
                c_idx = inner.index("-c")
                if c_idx + 1 < len(inner):
                    helper_src = inner[c_idx + 1]
                    h_code = compiled_cache.get(helper_src)
                    if h_code is None:
                        h_code = compile(helper_src, "<inline-helper>", "exec")
                        compiled_cache[helper_src] = h_code
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    old_stdin = sys.stdin
                    old_argv = sys.argv
                    saved_env: dict[str, str | None] = {}
                    for k, v in sub_env.items():
                        saved_env[k] = os.environ.get(k)
                        os.environ[k] = v
                    rc = 0
                    try:
                        sys.argv = ["-c", *inner[c_idx + 2 :]]
                        sys.stdin = io.StringIO(input_text or "")
                        with (
                            contextlib.redirect_stdout(out_buf),
                            contextlib.redirect_stderr(err_buf),
                        ):
                            try:
                                exec(h_code, {"__name__": "__main__"})
                            except SystemExit as exc:
                                rc = (
                                    int(exc.code)
                                    if isinstance(exc.code, int)
                                    else (0 if exc.code is None else 1)
                                )
                    finally:
                        sys.argv = old_argv
                        sys.stdin = old_stdin
                        for k, prev in saved_env.items():
                            if prev is None:
                                os.environ.pop(k, None)
                            else:
                                os.environ[k] = prev
                    return subprocess.CompletedProcess(
                        args=argv,
                        returncode=rc,
                        stdout=out_buf.getvalue(),
                        stderr=err_buf.getvalue(),
                    )
            if Path(inner[0]).name in ("systemctl", "podman"):
                return _dispatch(inner, input_text=input_text, env_extra=sub_env, timeout=timeout)
            # Fall back to real subprocess (e.g. release venv/bin/python migration & smoke check).
            proc_env = dict(os.environ)
            proc_env.update(sub_env)
            return subprocess.run(
                inner,
                input=input_text,
                capture_output=True,
                text=True,
                env=proc_env,
                timeout=timeout,
                check=False,
            )
        return None

    def _fast_run_cmd(
        argv: list[str],
        *,
        timeout: float = 60.0,
        input_text: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        mod._assert_no_secret_in_argv(argv)
        mod._check_interrupted()
        res = _dispatch(argv, input_text=input_text, env_extra=env_extra, timeout=timeout)
        if res is not None:
            return res
        return orig_run_cmd(argv, timeout=timeout, input_text=input_text, env_extra=env_extra)

    def _fast_run_tool(
        cmd: list[str],
        *,
        check: bool = True,
        input_text: str | None = None,
        env_extra: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        res = _dispatch(cmd, input_text=input_text, env_extra=env_extra, timeout=timeout)
        if res is None:
            return orig_run_tool(
                cmd, check=check, input_text=input_text, env_extra=env_extra, timeout=timeout
            )
        if check and res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
            raise mod._install.InstallerError(
                mod._install.EXIT_ERROR, f"command {' '.join(cmd)} failed: {detail}"
            )
        return res

    monkeypatch.setattr(mod, "_run_cmd", _fast_run_cmd)
    monkeypatch.setattr(mod._install, "_run_tool", _fast_run_tool)


def _run_migrate_in_process(
    mod: Any, fx: Stage1Fixture, argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.main(argv)
    return code, json.loads(buf.getvalue())


def _assert_station_invariants(
    mod: Any,
    fx: Stage1Fixture,
    *,
    expected_stage: int,
    out: dict[str, Any],
    stage2_audio_rel: str | None = None,
) -> None:
    """Assert the three station invariants after any exit-0 recovery transition."""
    # Invariant 1: no recording or database file is lost or stranded at an unreferenced path.
    st_env = mod._install.read_station_env(fx.root)
    live_data_dir = mod._install.under_root(fx.root, st_env.data_root)
    target_dir = fx.root / "var" / "lib" / "silvasonic"
    if expected_stage == 1:
        assert live_data_dir == fx.old_data_dir, (live_data_dir, fx.old_data_dir)
        assert not mod._target_dir_has_data(target_dir), "Stage 2 data stranded at target_dir"
    else:
        assert live_data_dir == target_dir, (live_data_dir, target_dir)
        assert not fx.old_data_dir.exists(), "Stage 1 data dir still present after Stage 2 finish"

    stage1_audio = (
        live_data_dir
        / "recorder"
        / "ultramic-384-evo-cafe"
        / "data"
        / "raw"
        / "2026-12-12T10-00-00Z.flac"
    )
    assert stage1_audio.is_file()
    assert stage1_audio.read_bytes() == b"precious-stage1-flac-audio-bytes"
    if stage2_audio_rel is not None:
        stage2_audio = live_data_dir / stage2_audio_rel
        assert stage2_audio.is_file()
        assert stage2_audio.read_bytes() == b"stage2-matrix-audio-bytes"

    live_db = live_data_dir / "database" / "silvasonic.db"
    assert live_db.is_file() and not live_db.is_symlink()
    uv, _tables = _read_db_version_and_tables(live_db)
    assert uv == (1 if expected_stage == 1 else 2), (expected_stage, uv)
    conn = sqlite3.connect(f"file:{live_db.as_posix()}?mode=ro", uri=True)
    try:
        ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    finally:
        conn.close()
    assert ic == ["ok"], ic

    # Invariant 2: exit 0 only when the station records and every unit that ran before runs again.
    assert out["recording"] is True, out
    s_doc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
    assert s_doc["units"][_TEST_RECORDER_UNIT]["active"] is True
    rec_status = json.loads(
        (fx.root / "run" / "silvasonic" / _TEST_INSTANCE_ID / "status.json").read_text(
            encoding="utf-8"
        )
    )
    expected_rel = fx.stage1_release if expected_stage == 1 else fx.stage2_release
    assert rec_status["version"] == expected_rel, rec_status
    assert rec_status["recorder"]["state"] == "recording", rec_status
    assert os.readlink(fx.root / "opt" / "silvasonic" / "current") == f"releases/{expected_rel}"
    if expected_stage == 1:
        assert s_doc["user_units"]["silvasonic.service"]["enabled"] is True
        assert s_doc["user_units"]["silvasonic.service"]["active"] is True
    else:
        assert s_doc["units"]["silvasonic.target"]["active"] is True
        assert s_doc["units"]["caddy.service"]["active"] is True

    # Invariant 3: the encryption key in use is the original.
    env_parsed = mod.parse_dotenv((fx.old_repo_dir / ".env").read_text(encoding="utf-8"))
    assert env_parsed["SILVASONIC_ENCRYPTION_KEY"] == _TEST_ENCRYPTION_KEY
    enc_path = fx.root / "etc" / "silvasonic" / "credentials" / "encryption-key"
    if expected_stage == 2:
        assert enc_path.is_file() and not enc_path.is_symlink()
        assert enc_path.read_text(encoding="utf-8").strip() == _TEST_ENCRYPTION_KEY
    else:
        assert not enc_path.exists() and not enc_path.is_symlink()


@pytest.fixture(scope="module")
def _matrix_shared_tarballs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[tuple[Path, str], tuple[Path, str]]:
    base = tmp_path_factory.mktemp("s2_12b_matrix_tarballs")
    s1 = _build_release_tarball(base, version="0.12.0", commit="a" * 40, stage=1)
    s2 = _build_release_tarball(
        base,
        version="0.13.0",
        commit="1" * 40,
        stage=2,
        min_schema_version=2,
        target_schema_version=2,
        models=_default_test_model_manifest(),
    )
    return s1, s2


@pytest.mark.unit
class TestMigrateStateSpaceMatrix:
    """Exhaustive kill-recovery state-space matrix across every forward and rollback step."""

    @pytest.mark.parametrize(
        ("phase", "step_name", "kill_point", "follow_up"),
        _STATE_SPACE_CASES,
        ids=[f"{p}-{s}-{k}-{f}" for p, s, k, f in _STATE_SPACE_CASES],
    )
    def test_kill_at_every_step_boundary_preserves_invariants(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        _matrix_shared_tarballs: tuple[tuple[Path, str], tuple[Path, str]],
        phase: str,
        step_name: str,
        kill_point: str,
        follow_up: str,
    ) -> None:
        s1, s2 = _matrix_shared_tarballs
        fx = _setup_stage1_station(
            tmp_path,
            db_user_version=1,
            stage2_target_schema=2,
            stage2_min_schema=2,
            prebuilt_stage1=s1,
            prebuilt_stage2=s2,
            fast_stage1_install=True,
        )
        stage2_audio_rel: str | None = None
        try:
            mod = _load_migrate_module()
            _patch_inprocess_matrix_tools(mod, fx, monkeypatch)

            if phase == "rollback":
                c0, o0 = _run_migrate_in_process(mod, fx, _forward_argv(fx), monkeypatch)
                assert c0 == 0, o0
                stage2_audio_rel = (
                    "recorder/ultramic-384-evo-cafe/data/raw/2026-12-12T10-05-00Z.flac"
                )
                (fx.root / "var" / "lib" / "silvasonic" / stage2_audio_rel).write_bytes(
                    b"stage2-matrix-audio-bytes"
                )

            # Inject hard kill (SystemExit 137) at the exact (phase, step_name, kill_point).
            orig_save = mod._save_state
            if phase == "forward" and kill_point == "inside":
                fn_name = _MATRIX_FORWARD_STEP_FUNCS[step_name]
                orig_fn = getattr(mod, fn_name)

                def _kill_inside_forward(*args: Any, **kwargs: Any) -> Any:
                    orig_fn(*args, **kwargs)
                    raise SystemExit(137)

                monkeypatch.setattr(mod, fn_name, _kill_inside_forward)
            else:
                begun_key = "begun_steps" if phase == "forward" else "rollback_begun_steps"
                done_key = "completed_steps" if phase == "forward" else "rollback_completed_steps"

                def _kill_on_save(root: Path, state: dict[str, Any]) -> Path:
                    begun_list = state.get(begun_key, [])
                    done_list = state.get(done_key, [])
                    if (
                        kill_point == "before"
                        and step_name in begun_list
                        and step_name not in done_list
                    ):
                        raise SystemExit(137)
                    if kill_point == "inside" and step_name in done_list:
                        raise SystemExit(137)
                    saved = orig_save(root, state)
                    if kill_point == "after" and step_name in done_list:
                        raise SystemExit(137)
                    return saved

                monkeypatch.setattr(mod, "_save_state", _kill_on_save)

            kill_argv = _forward_argv(fx) if phase == "forward" else _rollback_argv(fx)
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            monkeypatch.setenv("SILVASONIC_MIGRATE_API_HEALTH_URL", fx.api_health_url)
            with (
                pytest.raises(SystemExit) as exc_info,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                mod.main(kill_argv)
            assert exc_info.value.code == 137
            monkeypatch.undo()
            _patch_inprocess_matrix_tools(mod, fx, monkeypatch)

            # Execute follow-up and verify all three invariants.
            if follow_up == "forward":
                if phase == "rollback" and not (
                    step_name == "mark_rolled_back" and kill_point == "after"
                ):
                    c_ref, o_ref = _run_migrate_in_process(mod, fx, _forward_argv(fx), monkeypatch)
                    assert c_ref == 3, o_ref
                    assert o_ref.get("recommended_command") == "rollback", o_ref
                    assert o_ref.get("failed_step") == "rollback_incomplete_guard", o_ref
                    # Following the refusal with rollback must still recover Stage 1 completely.
                    c_rec, o_rec = _run_migrate_in_process(mod, fx, _rollback_argv(fx), monkeypatch)
                    assert c_rec == 0, o_rec
                    _assert_station_invariants(
                        mod, fx, expected_stage=1, out=o_rec, stage2_audio_rel=stage2_audio_rel
                    )
                else:
                    c_f, o_f = _run_migrate_in_process(mod, fx, _forward_argv(fx), monkeypatch)
                    assert c_f == 0, o_f
                    _assert_station_invariants(
                        mod, fx, expected_stage=2, out=o_f, stage2_audio_rel=stage2_audio_rel
                    )
            else:
                # follow_up == "rollback_twice": tests both single rollback and repeated rollback.
                c_r1, o_r1 = _run_migrate_in_process(mod, fx, _rollback_argv(fx), monkeypatch)
                assert c_r1 == 0, o_r1
                _assert_station_invariants(
                    mod, fx, expected_stage=1, out=o_r1, stage2_audio_rel=stage2_audio_rel
                )
                after_r1 = _tree_digest(fx.root)
                c_r2, o_r2 = _run_migrate_in_process(mod, fx, _rollback_argv(fx), monkeypatch)
                assert c_r2 == 0, o_r2
                assert o_r2["already_rolled_back"] is True, o_r2
                assert _tree_digest(fx.root) == after_r1
                _assert_station_invariants(
                    mod, fx, expected_stage=1, out=o_r2, stage2_audio_rel=stage2_audio_rel
                )
        finally:
            fx.close()


class _FakeHttpResponse:
    """Minimal context-manager HTTP response supporting 200 and 206 Range slices."""

    def __init__(
        self,
        data: bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        fail_after: int | None = None,
    ) -> None:
        self._data = data
        self._pos = 0
        self.status = status
        self.headers = headers or {"Content-Length": str(len(data))}
        self._fail_after = fail_after

    def getcode(self) -> int:
        return self.status

    def read(self, n: int = -1) -> bytes:
        if self._fail_after is not None and self._pos >= self._fail_after:
            raise urllib.error.URLError("simulated mid-stream connection reset")
        if self._pos >= len(self._data):
            return b""
        end = len(self._data) if n is None or n < 0 else min(len(self._data), self._pos + n)
        if self._fail_after is not None:
            end = min(end, self._fail_after)
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.mark.unit
class TestMigratePreStopModelFetch:
    """s2-16 R1: pre-stop resumable model fetch, check warning with total size, offline step 10."""

    def test_check_warns_missing_models_with_total_size_and_dry_run_shows_fetch_step(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            before = _tree_digest(fx.root)
            code, out, _ = fx.run_migrate(_check_argv(fx))
            assert code == 0, out
            assert out["ok"] is True
            assert out["failed_preconditions"] == []
            assert len(out["missing_models"]) == 1
            assert out["missing_models"][0]["id"] == "birdnet-synth-v1"
            assert out["missing_models"][0]["size_bytes"] == len(_TEST_MODEL_BYTES)
            assert out["missing_models_total_bytes"] == len(_TEST_MODEL_BYTES)
            assert any(
                "birdnet-synth-v1" in w and str(len(_TEST_MODEL_BYTES)) in w and "1" in w
                for w in out["warnings"]
            ), out["warnings"]
            assert any("fetch" in step.lower() for step in out["plan"]), out["plan"]
            assert _tree_digest(fx.root) == before

            code_dry, out_dry, _ = fx.run_migrate(_forward_argv(fx, "--dry-run"))
            assert code_dry == 0, out_dry
            assert out_dry["ok"] is True
            plan = out_dry["plan"]
            fetch_idx = next(i for i, s in enumerate(plan) if "fetch" in s.lower())
            stop_ctr_idx = next(i for i, s in enumerate(plan) if "silvasonic.service" in s.lower())
            snap_idx = next(i for i, s in enumerate(plan) if "snapshot" in s.lower())
            stop_rec_idx = next(
                i
                for i, s in enumerate(plan)
                if "active recorder" in s.lower() and "stop" in s.lower()
            )
            assert fetch_idx < stop_ctr_idx < snap_idx < stop_rec_idx, plan
            assert _tree_digest(fx.root) == before
        finally:
            fx.close()

    def test_forward_fetches_missing_direct_and_archive_before_stopping_recorders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        direct_bytes = b"PRE-STOP-DIRECT-MODEL-" * 32
        member_bytes = b"PRE-STOP-ARCHIVE-MEMBER-" * 24
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("pkg/weights.onnx", member_bytes)
        archive_bytes = zip_buf.getvalue()

        direct_url = "https://example.invalid/models/direct.onnx"
        archive_url = "https://example.invalid/wheels/pkg-1.0.whl"
        models = [
            {
                "id": "direct-v1",
                "path": "birdnet/direct.onnx",
                "source_url": direct_url,
                "size_bytes": len(direct_bytes),
                "sha256": hashlib.sha256(direct_bytes).hexdigest(),
                "license": "MIT",
            },
            {
                "id": "archive-v1",
                "path": "birdnet/weights.onnx",
                "source_url": archive_url,
                "size_bytes": len(member_bytes),
                "sha256": hashlib.sha256(member_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": archive_url,
                "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
                "archive_member": "pkg/weights.onnx",
            },
        ]
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            # Replace Stage 2 tarball with one pinning both direct & archive models.
            s2_tb, s2_rel = _build_release_tarball(
                tmp_path / "s2-multi",
                version="0.13.0",
                commit="22222222" * 5,
                stage=2,
                models=models,
            )
            fx.stage2_tarball = s2_tb
            fx.stage2_release = s2_rel

            cache_dir = tmp_path / "models-cache"
            mod = _load_migrate_module(reload=True)
            payloads = {direct_url: direct_bytes, archive_url: archive_bytes}
            orig_urlopen = mod.urllib.request.urlopen

            def _fake_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                if url not in payloads:
                    raise urllib.error.URLError(f"unexpected URL {url}")
                with fx.log_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"tool": "fetch", "url": url}) + "\n")
                return _FakeHttpResponse(payloads[url], status=200)

            monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)
            # Capture argv passed to install.py to assert --offline-models is always passed.
            seen_installer_argvs: list[list[str]] = []
            orig_run_installer = mod._run_installer

            def _spy_run_installer(
                root: Path, sub_argv: list[str], *, timeout: float = mod.DEFAULT_INSTALL_TIMEOUT_S
            ) -> tuple[int, dict[str, Any] | None, str]:
                seen_installer_argvs.append(list(sub_argv))
                return orig_run_installer(root, sub_argv, timeout=timeout)

            monkeypatch.setattr(mod, "_run_installer", _spy_run_installer)

            code, out = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code == 0, out
            assert out["ok"] is True
            steps = out["completed_steps"]
            assert (
                steps.index("fetch_models")
                < steps.index("stop_containers")
                < steps.index("snapshot_database")
                < steps.index("stop_recorders")
            ), steps

            calls = _read_calls(fx.log_file)
            fetch_indices = [i for i, c in enumerate(calls) if c["tool"] == "fetch"]
            stop_rec_indices = [
                i
                for i, c in enumerate(calls)
                if c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
            ]
            assert len(fetch_indices) == 2, calls
            assert stop_rec_indices, calls
            assert max(fetch_indices) < min(stop_rec_indices), (
                f"model fetch happened after Recorder stop: "
                f"fetch={fetch_indices}, stop={stop_rec_indices}"
            )

            install_calls = [a for a in seen_installer_argvs if a and a[0] == "install"]
            assert install_calls, seen_installer_argvs
            for inst_argv in install_calls:
                assert "--offline-models" in inst_argv, inst_argv
                assert "--models-cache" in inst_argv, inst_argv

            models_root = fx.root / "var" / "lib" / "silvasonic" / "models"
            assert (models_root / "birdnet" / "direct.onnx").read_bytes() == direct_bytes
            assert (models_root / "birdnet" / "weights.onnx").read_bytes() == member_bytes
        finally:
            fx.close()

    def test_forward_fetch_failure_stops_recording_untouched_and_resumes_from_partial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            cache_dir = tmp_path / "resumable-cache"
            mod = _load_migrate_module(reload=True)
            cut_point = len(_TEST_MODEL_BYTES) // 2
            attempts: list[dict[str, Any]] = []
            orig_urlopen = mod.urllib.request.urlopen

            def _flaky_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                rng = req.get_header("Range") if hasattr(req, "get_header") else None
                attempts.append({"url": url, "range": rng})
                if len(attempts) == 1:
                    return _FakeHttpResponse(
                        _TEST_MODEL_BYTES,
                        status=200,
                        headers={"Content-Length": str(len(_TEST_MODEL_BYTES))},
                        fail_after=cut_point,
                    )
                assert rng == f"bytes={cut_point}-", f"expected Range resume header, got {rng!r}"
                rest = _TEST_MODEL_BYTES[cut_point:]
                total_len = len(_TEST_MODEL_BYTES)
                return _FakeHttpResponse(
                    rest,
                    status=206,
                    headers={
                        "Content-Length": str(len(rest)),
                        "Content-Range": f"bytes {cut_point}-{total_len - 1}/{total_len}",
                    },
                )

            monkeypatch.setattr(mod.urllib.request, "urlopen", _flaky_urlopen)

            # First run fails mid-download -> exit 1, Recorders untouched & still recording.
            code1, out1 = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code1 == 1, out1
            assert out1["ok"] is False
            assert out1["failed_step"] == "fetch_models"
            assert out1["recording"] is True
            assert "rolled_back" not in out1
            calls1 = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"] == ["stop", _TEST_RECORDER_UNIT]
                for c in calls1
            ), "Recorder must not be stopped when fetch_models fails"
            # Partial file is kept for resume.
            part_file = cache_dir / "birdnet" / f".{Path(_TEST_MODEL_REL).name}.part"
            assert part_file.is_file() and part_file.stat().st_size == cut_point

            # Second run resumes from partial via HTTP Range 206 and completes cut-over.
            code2, out2 = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code2 == 0, json.dumps(out2, indent=1)
            assert out2["ok"] is True
            assert len(attempts) == 2
            assert not part_file.exists()
            assert (cache_dir / _TEST_MODEL_REL).read_bytes() == _TEST_MODEL_BYTES
            assert (
                fx.root / "var" / "lib" / "silvasonic" / "models" / _TEST_MODEL_REL
            ).read_bytes() == _TEST_MODEL_BYTES
        finally:
            fx.close()

    def test_forward_complete_cache_makes_zero_network_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            cache_dir = tmp_path / "complete-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)

            mod = _load_migrate_module(reload=True)
            fetch_calls: list[str] = []
            orig_urlopen = mod.urllib.request.urlopen

            def _forbid_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                fetch_calls.append(url)
                raise AssertionError(f"unexpected network download for {url}")

            monkeypatch.setattr(mod.urllib.request, "urlopen", _forbid_urlopen)

            code, out = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code == 0, out
            assert out["ok"] is True
            assert fetch_calls == []
        finally:
            fx.close()

    def test_step11_install_offline_refuses_and_rolls_back_if_cache_removed_after_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            cache_dir = tmp_path / "tampered-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)

            mod = _load_migrate_module(reload=True)
            orig_write_env = mod._step_write_station_env

            def _remove_cached_model_before_install(root: Path, state: dict[str, Any]) -> None:
                orig_write_env(root, state)
                # Remove the cached model after fetch_models completed; Step 11 must refuse offline!
                (cache_dir / _TEST_MODEL_REL).unlink()

            monkeypatch.setattr(mod, "_step_write_station_env", _remove_cached_model_before_install)

            code, out = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            # Step 11 fails offline (never downloads) -> auto-rollback -> exit 5, Stage 1 recording.
            assert code == 5, out
            assert out["failed_step"] == "install_stage2_nostart"
            assert out["rolled_back"] is True
            assert out["recording"] is True
            assert "offline" in out["error"].lower()
        finally:
            fx.close()

    def test_check_on_legacy_13_step_migrated_station_still_says_already_migrated(
        self, tmp_path: Path
    ) -> None:
        """Rule 3: a station already migrated by the 13-step version stays already_migrated."""
        fx = _setup_stage1_station(tmp_path)
        try:
            code, out, _ = fx.run_migrate(_forward_argv(fx))
            assert code == 0, out
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            doc = json.loads(state_path.read_text(encoding="utf-8"))
            # Mimic prior 13-step state.json (no fetch_models, no models_cache_path).
            doc["completed_steps"] = [s for s in doc["completed_steps"] if s != "fetch_models"]
            doc["begun_steps"] = [s for s in doc["begun_steps"] if s != "fetch_models"]
            doc.pop("models_cache_path", None)
            state_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["already_migrated"] is True
            assert o_chk["failed_preconditions"] == []
        finally:
            fx.close()

    def test_archive_backed_asset_with_only_extracted_member_in_cache_is_fetched_as_archive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 H1: extracted member in --models-cache must not mask a missing archive."""
        member_bytes = b"ARCHIVE-MEMBER-PAYLOAD-" * 24
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("pkg/model.onnx", member_bytes)
        archive_bytes = zip_buf.getvalue()
        archive_url = "https://example.invalid/wheels/model-1.0.whl"
        models = [
            {
                "id": "archive-only-v1",
                "path": "birdnet/model.onnx",
                "source_url": archive_url,
                "size_bytes": len(member_bytes),
                "sha256": hashlib.sha256(member_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": archive_url,
                "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
                "archive_member": "pkg/model.onnx",
            }
        ]
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            s2_tb, s2_rel = _build_release_tarball(
                tmp_path / "s2-h1",
                version="0.13.0",
                commit="33333333" * 5,
                stage=2,
                models=models,
            )
            fx.stage2_tarball = s2_tb
            fx.stage2_release = s2_rel

            # Operator pre-filled the extracted member file rather than the .whl archive.
            cache_dir = tmp_path / "extracted-only-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / "birdnet" / "model.onnx").write_bytes(member_bytes)

            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx, "--models-cache", str(cache_dir)))
            assert c_chk == 0, o_chk
            assert [m["id"] for m in o_chk["missing_models"]] == ["archive-only-v1"], o_chk
            assert o_chk["missing_models_total_bytes"] == len(member_bytes)

            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen

            def _fake_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                assert url == archive_url, url
                return _FakeHttpResponse(archive_bytes, status=200)

            monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)

            code, out = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code == 0, out
            assert out["ok"] is True
            assert (cache_dir / "model-1.0.whl").is_file()
            assert (
                fx.root / "var" / "lib" / "silvasonic" / "models" / "birdnet" / "model.onnx"
            ).read_bytes() == member_bytes
        finally:
            fx.close()

    def test_forward_fetch_failure_leaves_stage1_stack_enabled_active_and_nothing_to_roll_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 M1: failed fetch_models leaves Stage 1 container stack & Recorders untouched."""
        fx = _setup_stage1_station(
            tmp_path,
            include_model_in_data=False,
            exec_stop_removes_containers=True,
        )
        try:
            cache_dir = tmp_path / "m1-cache"
            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen

            def _failing_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                raise urllib.error.URLError("simulated network failure")

            monkeypatch.setattr(mod.urllib.request, "urlopen", _failing_urlopen)

            code, out = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "fetch_models"
            assert out["recording"] is True
            assert "rolled_back" not in out
            assert out["completed_steps"] == ["preflight_check"], out

            # Stage 1 user service and containers remain untouched — nothing to roll back.
            sc_state = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert sc_state["user_units"]["silvasonic.service"]["enabled"] is True
            assert sc_state["user_units"]["silvasonic.service"]["active"] is True
            p_state = json.loads((fx.tmp_path / "podman-state.json").read_text(encoding="utf-8"))
            assert len(p_state["containers"]) == 3
            assert all(c["running"] for c in p_state["containers"])
        finally:
            fx.close()

    def test_check_free_space_precondition_includes_missing_models_size(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 L4: free_space check must reserve room for missing models to download & install."""
        declared_model_bytes = 200 * 1024 * 1024  # 200 MiB declared missing model
        models = [
            {
                "id": "large-model-v1",
                "path": "birdnet/large.onnx",
                "source_url": "https://example.invalid/models/large.onnx",
                "size_bytes": declared_model_bytes,
                "sha256": "a" * 64,
                "license": "MIT",
            }
        ]
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            s2_tb, s2_rel = _build_release_tarball(
                tmp_path / "s2-l4",
                version="0.13.0",
                commit="44444444" * 5,
                stage=2,
                models=models,
            )
            fx.stage2_tarball = s2_tb
            fx.stage2_release = s2_rel

            mod = _load_migrate_module(reload=True)
            db_bytes = mod._database_total_bytes(fx.old_data_dir / "database" / "silvasonic.db")
            one_gib = 1024 * 1024 * 1024
            # Enough for 2*db + 1 GiB, but NOT enough for 2*db + 1 GiB + 2*missing_models.
            tight_free = one_gib + 2 * db_bytes + declared_model_bytes
            monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p: tight_free)

            code, out = _run_migrate_in_process(mod, fx, _check_argv(fx), monkeypatch)
            assert code == 3, out
            names = [p["name"] for p in out["failed_preconditions"]]
            assert "free_space" in names, out

            # Exact boundary (2*db + 1 GiB + 2*missing_models on same fs) passes.
            exact_free = one_gib + 2 * db_bytes + 2 * declared_model_bytes
            monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p: exact_free)
            code_ok, out_ok = _run_migrate_in_process(mod, fx, _check_argv(fx), monkeypatch)
            assert code_ok == 0, out_ok
        finally:
            fx.close()

    def test_resume_from_legacy_13_step_state_past_stop_recorders_never_downloads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 L5: resuming legacy state past stop_recorders must refuse rather than download."""
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            cache_dir = tmp_path / "empty-cache"
            cache_dir.mkdir()
            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen

            # Pre-populate cache only long enough to reach stop_recorders with --no-auto-rollback,
            # then fail at move_data_dir and rewrite state.json to mimic a legacy 13-step run.
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)

            def _fail_move(_root: Path, _state: dict[str, Any]) -> None:
                raise mod.MigrateError(mod.EXIT_ERROR, "simulated failure after stop_recorders")

            monkeypatch.setattr(mod, "_step_move_data_dir", _fail_move)
            c1, o1 = _run_migrate_in_process(
                mod,
                fx,
                _forward_argv(fx, "--no-auto-rollback", "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert c1 == 1, o1
            assert o1["failed_step"] == "move_data_dir"
            assert "stop_recorders" in o1["completed_steps"]

            # Remove cached model and strip fetch_models from state.json (legacy 13-step state).
            (cache_dir / _TEST_MODEL_REL).unlink()
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            state_doc["completed_steps"] = [
                s for s in state_doc["completed_steps"] if s != "fetch_models"
            ]
            state_doc["begun_steps"] = [s for s in state_doc["begun_steps"] if s != "fetch_models"]
            state_doc.pop("models_cache_path", None)
            state_path.write_text(json.dumps(state_doc, indent=2) + "\n", encoding="utf-8")

            # Reload cleanly and forbid any network download on resume.
            mod2 = _load_migrate_module(reload=True)
            download_attempted: list[str] = []

            def _forbid_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                download_attempted.append(url)
                raise AssertionError(f"download attempted while Recorders stopped: {url}")

            monkeypatch.setattr(mod2.urllib.request, "urlopen", _forbid_urlopen)

            c2, o2 = _run_migrate_in_process(
                mod2,
                fx,
                _forward_argv(fx, "--models-cache", str(cache_dir)),
                monkeypatch,
            )
            assert download_attempted == [], download_attempted
            assert c2 == 3, o2
            assert o2["ok"] is False
            assert o2["failed_step"] == "legacy_resume_models_missing"
            assert o2.get("recommended_command") == "rollback"
        finally:
            fx.close()

    def test_recorder_started_during_fetch_refuses_before_stopping_stage1_or_moving_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R2 M1: Recorder hot-plugged during fetch_models must block cut-over before stop."""
        fx = _setup_stage1_station(
            tmp_path, include_model_in_data=False, exec_stop_removes_containers=True
        )
        try:
            cache_dir = tmp_path / "hotplug-cache"
            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen
            new_unit = "silvasonic-recorder@0869-0389-00000000BEEF.service"

            def _hotplug_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                sc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
                sc["units"][new_unit] = {"active": True, "enabled": False, "pid": 9999}
                fx.systemctl_state.write_text(json.dumps(sc), encoding="utf-8")
                return _FakeHttpResponse(_TEST_MODEL_BYTES, status=200)

            monkeypatch.setattr(mod.urllib.request, "urlopen", _hotplug_urlopen)

            code, out = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert code == 1, out
            assert out["ok"] is False
            assert out["failed_step"] == "fetch_models"
            assert out["recording"] is True
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            # Downloaded model is already safely cached; Stage 1 stack & Recorders untouched.
            assert (cache_dir / _TEST_MODEL_REL).read_bytes() == _TEST_MODEL_BYTES
            sc_after = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert sc_after["user_units"]["silvasonic.service"]["active"] is True
            assert sc_after["user_units"]["silvasonic.service"]["enabled"] is True
            calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"][:1] in (["stop"], ["disable"]) for c in calls
            ), calls
        finally:
            fx.close()

    def test_free_space_exhausted_during_fetch_refuses_before_stopping_stage1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R2 M1: disk filling up during long fetch_models must refuse before stopping."""
        fx = _setup_stage1_station(
            tmp_path, include_model_in_data=False, exec_stop_removes_containers=True
        )
        try:
            cache_dir = tmp_path / "diskfull-cache"
            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen
            orig_free = mod._disk_free_bytes
            disk_dropped = [False]

            def _shrinking_free(path: Path) -> int:
                if disk_dropped[0]:
                    return 64 * 1024 * 1024  # 64 MiB < 1 GiB reserve
                return orig_free(path)

            def _urlopen_drop_disk(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                disk_dropped[0] = True
                return _FakeHttpResponse(_TEST_MODEL_BYTES, status=200)

            monkeypatch.setattr(mod, "_disk_free_bytes", _shrinking_free)
            monkeypatch.setattr(mod.urllib.request, "urlopen", _urlopen_drop_disk)

            code, out = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert code == 1, out
            assert out["failed_step"] == "fetch_models"
            assert "free space" in out["error"].lower()
            assert out["recording"] is True
            sc_after = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert sc_after["user_units"]["silvasonic.service"]["active"] is True
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
        finally:
            fx.close()

    def test_recorder_hotplugged_between_fetch_and_stop_recorders_refuses_before_data_move(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R3 M1: pre-stop guard refuses exit 1 with default flags, zero stops/rollback."""
        fx = _setup_stage1_station(tmp_path)
        try:
            mod = _load_migrate_module(reload=True)
            new_unit = "silvasonic-recorder@0869-0389-00000000FEED.service"
            orig_write_creds = mod._step_write_credentials

            def _hotplug_during_creds(
                root: Path, state: dict[str, Any], *, gateway_address_arg: str | None
            ) -> None:
                orig_write_creds(root, state, gateway_address_arg=gateway_address_arg)
                sc = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
                sc["units"][new_unit] = {"active": True, "enabled": False, "pid": 9998}
                fx.systemctl_state.write_text(json.dumps(sc), encoding="utf-8")

            monkeypatch.setattr(mod, "_step_write_credentials", _hotplug_during_creds)

            # Default flags (no --no-auto-rollback): must refuse exit 1 before stop_recorders
            # begins, with no auto-rollback and zero Recorder stop calls.
            code, out = _run_migrate_in_process(mod, fx, _forward_argv(fx), monkeypatch)
            assert code == 1, out
            assert out["ok"] is False
            assert "rolled_back" not in out, out
            assert out["recording"] is True, out
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            calls = _read_calls(fx.log_file)
            recorder_stops = [
                c["args"]
                for c in calls
                if c["tool"] == "systemctl"
                and c["args"][:1] == ["stop"]
                and any(a.startswith("silvasonic-recorder@") for a in c["args"][1:])
            ]
            assert recorder_stops == [], recorder_stops
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert "stop_recorders" not in state_doc["begun_steps"], state_doc["begun_steps"]
        finally:
            fx.close()

    def test_oversized_archive_download_is_bounded_and_aborted_early(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R2 L3: archive downloads must enforce an upper size cap before exhausting disk."""
        member_bytes = b"M" * 100
        archive_url = "https://example.invalid/wheels/huge-1.0.whl"
        models = [
            {
                "id": "archive-bounded-v1",
                "path": "birdnet/bounded.onnx",
                "source_url": archive_url,
                "size_bytes": len(member_bytes),
                "sha256": hashlib.sha256(member_bytes).hexdigest(),
                "license": "MIT",
                "archive_url": archive_url,
                "archive_sha256": "b" * 64,
                "archive_member": "pkg/bounded.onnx",
            }
        ]
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            s2_tb, s2_rel = _build_release_tarball(
                tmp_path / "s2-l3",
                version="0.13.0",
                commit="55555555" * 5,
                stage=2,
                models=models,
            )
            fx.stage2_tarball = s2_tb
            fx.stage2_release = s2_rel

            cache_dir = tmp_path / "bounded-cache"
            mod = _load_migrate_module(reload=True)
            monkeypatch.setattr(mod, "_ARCHIVE_MAX_EXTRA_BYTES", 1024, raising=False)
            orig_urlopen = mod.urllib.request.urlopen

            oversized_body = b"X" * (64 * 1024)
            bytes_served = [0]

            class _CountingResp(_FakeHttpResponse):
                def read(self, n: int = -1) -> bytes:
                    chunk = super().read(min(n, 512) if n and n > 0 else 512)
                    bytes_served[0] += len(chunk)
                    return chunk

            def _oversized_urlopen(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                return _CountingResp(oversized_body, status=200)

            monkeypatch.setattr(mod.urllib.request, "urlopen", _oversized_urlopen)

            code, out = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert code == 1, out
            assert out["failed_step"] == "fetch_models"
            assert out["recording"] is True
            assert "maximum allowed size" in out["error"].lower(), out
            # Must abort shortly past 100 + 1024 = 1124 bytes, long before reading all 64 KiB.
            assert bytes_served[0] <= 2048, bytes_served[0]
            assert not (cache_dir / ".huge-1.0.whl.part").exists()
        finally:
            fx.close()

    def test_default_internal_models_cache_is_cleaned_up_after_verify_stage2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R2 L4: default /etc/.../models-cache is removed once Stage 2 verifies cleanly."""
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            mod = _load_migrate_module(reload=True)
            orig_urlopen = mod.urllib.request.urlopen

            def _serve_model(req: Any, timeout: float = 30.0) -> Any:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "127.0.0.1" in url or "localhost" in url:
                    return orig_urlopen(req, timeout=timeout)
                return _FakeHttpResponse(_TEST_MODEL_BYTES, status=200)

            monkeypatch.setattr(mod.urllib.request, "urlopen", _serve_model)

            # Omit --models-cache so forward uses the default internal cache under state dir.
            code, out = _run_migrate_in_process(mod, fx, _forward_argv(fx), monkeypatch)
            assert code == 0, out
            assert (
                fx.root / "var" / "lib" / "silvasonic" / "models" / _TEST_MODEL_REL
            ).read_bytes() == _TEST_MODEL_BYTES
            default_cache = fx.root / "etc" / "silvasonic" / "stage2-migration" / "models-cache"
            assert not default_cache.exists(), "default internal models-cache must be cleaned up"
        finally:
            fx.close()

    def test_check_and_forward_agree_on_free_space_when_models_are_prefilled_in_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 R3 L5: check and forward must reserve the exact same model install space."""
        model_bytes = b"P" * (4 * 1024 * 1024)  # 4 MiB pre-filled in --models-cache
        models = [
            {
                "id": "prefilled-4m-v1",
                "path": "birdnet/prefilled.onnx",
                "source_url": "https://example.invalid/models/prefilled.onnx",
                "size_bytes": len(model_bytes),
                "sha256": hashlib.sha256(model_bytes).hexdigest(),
                "license": "MIT",
            }
        ]
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            s2_tb, s2_rel = _build_release_tarball(
                tmp_path / "s2-l5",
                version="0.13.0",
                commit="66666666" * 5,
                stage=2,
                models=models,
            )
            fx.stage2_tarball = s2_tb
            fx.stage2_release = s2_rel

            cache_dir = tmp_path / "prefilled-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / "birdnet" / "prefilled.onnx").write_bytes(model_bytes)

            mod = _load_migrate_module(reload=True)
            db_bytes = mod._database_total_bytes(fx.old_data_dir / "database" / "silvasonic.db")
            one_gib = 1024 * 1024 * 1024

            # Free space covers 2*db + 1 GiB + 1 MiB, which is below the 4 MiB install requirement.
            tight_free = one_gib + 2 * db_bytes + (1 * 1024 * 1024)
            monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p: tight_free)
            c_chk, o_chk = _run_migrate_in_process(
                mod, fx, _check_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert c_chk == 3, o_chk
            assert "free_space" in [p["name"] for p in o_chk["failed_preconditions"]], o_chk

            # At exact boundary (2*db + 1 GiB + 4 MiB), both check and forward agree and pass.
            exact_free = one_gib + 2 * db_bytes + len(model_bytes)
            monkeypatch.setattr(mod, "_disk_free_bytes", lambda _p: exact_free)
            c_ok, o_ok = _run_migrate_in_process(
                mod, fx, _check_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert c_ok == 0, o_ok
            c_fwd, o_fwd = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert c_fwd == 0, o_fwd
        finally:
            fx.close()

    def test_cache_deleted_before_stop_recorders_refuses_exit_1_without_stopping_recorders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-16 rv1 L6: cache lost before Step 8 refuses exit 1 without stopping Recorders."""
        fx = _setup_stage1_station(tmp_path, include_model_in_data=False)
        try:
            cache_dir = tmp_path / "l6-cache"
            (cache_dir / "birdnet").mkdir(parents=True)
            (cache_dir / _TEST_MODEL_REL).write_bytes(_TEST_MODEL_BYTES)

            mod = _load_migrate_module(reload=True)
            orig_write_creds = mod._step_write_credentials

            def _delete_cache_at_step7(
                root: Path, state: dict[str, Any], *, gateway_address_arg: str | None
            ) -> None:
                orig_write_creds(root, state, gateway_address_arg=gateway_address_arg)
                (cache_dir / _TEST_MODEL_REL).unlink()

            monkeypatch.setattr(mod, "_step_write_credentials", _delete_cache_at_step7)

            code, out = _run_migrate_in_process(
                mod, fx, _forward_argv(fx, "--models-cache", str(cache_dir)), monkeypatch
            )
            assert code == 1, out
            assert out["ok"] is False
            assert "rolled_back" not in out, out
            assert out["recording"] is True, out
            assert not (fx.root / "var" / "lib" / "silvasonic").exists()
            calls = _read_calls(fx.log_file)
            recorder_stops = [
                c["args"]
                for c in calls
                if c["tool"] == "systemctl"
                and c["args"][:1] == ["stop"]
                and any(a.startswith("silvasonic-recorder@") for a in c["args"][1:])
            ]
            assert recorder_stops == [], recorder_stops
            state_doc = json.loads(
                (fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            assert "stop_recorders" not in state_doc["begun_steps"], state_doc["begun_steps"]
        finally:
            fx.close()


@pytest.mark.unit
class TestMigrateStage1ImagesAndRollback:
    """s2-16 R2: ExecStop removes containers while images remain; rollback guards missing images."""

    def test_forward_leaves_podman_ps_a_empty_and_rollback_restores_stack_and_recorders(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, exec_stop_removes_containers=True)
        try:
            expected_images = [
                "localhost/silvasonic_api:latest",
                "localhost/silvasonic_controller:latest",
                "localhost/silvasonic_gateway:latest",
            ]
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["stage1_images"] == expected_images

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            assert o_fwd["ok"] is True

            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            assert state_doc["stage1_images"] == expected_images

            # After forward, ExecStop removed every container (`podman ps -a` is empty).
            p_state = json.loads((fx.tmp_path / "podman-state.json").read_text(encoding="utf-8"))
            assert p_state["containers"] == []
            assert p_state["images"] == expected_images

            # Rollback still succeeds from images + checkout + .env, bringing unit + Recorders up.
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["ok"] is True
            assert o_rb["recording"] is True
            sc_state = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert sc_state["user_units"]["silvasonic.service"]["enabled"] is True
            assert sc_state["user_units"]["silvasonic.service"]["active"] is True
            p_after = json.loads((fx.tmp_path / "podman-state.json").read_text(encoding="utf-8"))
            assert len(p_after["containers"]) == len(expected_images)
        finally:
            fx.close()

    def test_rollback_refuses_exit_3_when_required_image_missing_leaving_stage2_active(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, exec_stop_removes_containers=True)
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            # Remove one required Stage 1 image from Podman's local store.
            p_path = fx.tmp_path / "podman-state.json"
            p_state = json.loads(p_path.read_text(encoding="utf-8"))
            missing_img = "localhost/silvasonic_api:latest"
            p_state["images"] = [img for img in p_state["images"] if img != missing_img]
            p_path.write_text(json.dumps(p_state), encoding="utf-8")

            fx.log_file.unlink()
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["ok"] is False
            assert o_rb["failed_step"] == "rollback_stage1_images_preflight"
            assert missing_img in o_rb["error"]
            assert o_rb["missing_images"] == [missing_img]
            assert o_rb["recording"] is True

            # Station stays untouched on Stage 2: nothing was stopped.
            rb_calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"][:1] == ["stop"] for c in rb_calls
            ), rb_calls
            sc_state = json.loads(fx.systemctl_state.read_text(encoding="utf-8"))
            assert sc_state["units"]["silvasonic.target"]["active"] is True
            cur_rel = (fx.root / "opt" / "silvasonic" / "current").resolve().name
            assert cur_rel == fx.stage2_release
        finally:
            fx.close()

    def test_rollback_refuses_exit_3_when_old_checkout_missing_leaving_stage2_active(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(tmp_path, exec_stop_removes_containers=True)
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            # Remove the old Stage 1 checkout directory.
            shutil.rmtree(fx.old_repo_dir)
            fx.log_file.unlink()

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["ok"] is False
            assert o_rb["recording"] is True
            rb_calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"][:1] == ["stop"] for c in rb_calls
            ), rb_calls
            cur_rel = (fx.root / "opt" / "silvasonic" / "current").resolve().name
            assert cur_rel == fx.stage2_release
        finally:
            fx.close()

    def test_empty_containers_derives_images_from_compose_yml_and_guards_rollback(
        self, tmp_path: Path
    ) -> None:
        """s2-16 M2: compose.yml supplies stage1_images when podman ps -a is empty at check time."""
        compose_images = [
            "docker.io/library/redis:8-alpine",
            "localhost/silvasonic_controller:latest",
            "localhost/silvasonic_gateway:latest",
        ]
        fx = _setup_stage1_station(
            tmp_path,
            podman_containers=[],
            podman_images=list(compose_images),
            exec_stop_removes_containers=True,
        )
        try:
            (fx.old_repo_dir / "compose.yml").write_text(
                "\n".join(
                    [
                        "name: silvasonic",
                        "services:",
                        "  gateway:",
                        "    build:",
                        "      context: .",
                        "      dockerfile: services/gateway/Containerfile",
                        "  controller:",
                        "    build:",
                        "      context: .",
                        "  redis:",
                        "    image: docker.io/library/redis:8-alpine",
                        "  birdnet:",
                        '    profiles: ["managed"]',
                        "    build:",
                        "      context: .",
                        "  fleet-agent:",
                        "    profiles:",
                        "      - fleet",
                        "    build:",
                        "      context: .",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["stage1_images"] == compose_images, o_chk

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            p_path = fx.tmp_path / "podman-state.json"
            p_state = json.loads(p_path.read_text(encoding="utf-8"))
            p_state["images"] = [
                img for img in p_state["images"] if img != "docker.io/library/redis:8-alpine"
            ]
            p_path.write_text(json.dumps(p_state), encoding="utf-8")

            fx.log_file.unlink()
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["failed_step"] == "rollback_stage1_images_preflight"
            assert o_rb["missing_images"] == ["docker.io/library/redis:8-alpine"]
            assert o_rb["recording"] is True
            rb_calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"][:1] == ["stop"] for c in rb_calls
            ), rb_calls
        finally:
            fx.close()

    def test_empty_containers_and_no_compose_yml_still_guards_empty_podman_store_on_rollback(
        self, tmp_path: Path
    ) -> None:
        """s2-16 M2: rollback refuses exit 3 when image store is empty even without containers."""
        fx = _setup_stage1_station(
            tmp_path,
            podman_containers=[],
            podman_images=["localhost/silvasonic_api:latest"],
            exec_stop_removes_containers=True,
        )
        try:
            # With no containers and no compose.yml, check falls back to local podman images.
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["stage1_images"] == ["localhost/silvasonic_api:latest"], o_chk

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            # Wipe Podman's local store and also clear stage1_images to test the empty-store guard.
            p_path = fx.tmp_path / "podman-state.json"
            p_state = json.loads(p_path.read_text(encoding="utf-8"))
            p_state["images"] = []
            p_path.write_text(json.dumps(p_state), encoding="utf-8")

            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            state_doc["stage1_images"] = []
            state_path.write_text(json.dumps(state_doc, indent=2) + "\n", encoding="utf-8")

            fx.log_file.unlink()
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 3, o_rb
            assert o_rb["failed_step"] == "rollback_stage1_images_preflight"
            assert o_rb["recording"] is True
            rb_calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "systemctl" and c["args"][:1] == ["stop"] for c in rb_calls
            ), rb_calls
        finally:
            fx.close()

    def test_native_readme_documents_real_cutover_facts_and_what_stays(self) -> None:
        """s2-16 R2 & R4: deploy/native/README.md matches facts from the first station cut-over."""
        readme = (_NATIVE_DIR / "README.md").read_text(encoding="utf-8")
        cutover_section = readme.split("## Moving a Stage 1 station to Stage 2", 1)[1]
        assert "not yet been run on a physical station" not in cutover_section
        assert "15 s" in cutover_section
        assert "9 of 9" in cutover_section or "9/9" in cutover_section
        assert "systemd-run --wait --collect" in cutover_section
        assert "setsid" in cutover_section and "nohup" in cutover_section
        assert "exit code" in cutover_section.lower()
        assert "rclone" in cutover_section
        assert ":80" in cutover_section and "8080" in cutover_section
        assert "--offline-models" in cutover_section
        assert "stopped Stage 1 container stack" not in cutover_section
        assert "containers" in cutover_section and "images" in cutover_section
        assert "sha256" in cutover_section.lower() or "SHA-256" in cutover_section


@pytest.mark.unit
class TestMigrateUserLingering:
    """s2-16 R3 (c): disable container-user lingering after forward if no other user unit exists."""

    def test_forward_disables_user_linger_when_no_other_unit_enabled_and_rollback_reenables_it(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            user_linger_enabled=True,
            other_enabled_user_units=[],
        )
        try:
            c_chk, o_chk, _ = fx.run_migrate(_check_argv(fx))
            assert c_chk == 0, o_chk
            assert o_chk["container_service"]["linger_enabled"] is True, o_chk

            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            assert state_doc["container_user_linger_enabled_before"] is True
            assert state_doc["container_user_linger_disabled"] is True

            c_user = state_doc["container_user"]
            lc_path = fx.tmp_path / "loginctl-state.json"
            lc_after_fwd = json.loads(lc_path.read_text(encoding="utf-8"))
            assert lc_after_fwd["linger"][c_user] is False

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            lc_after_rb = json.loads(lc_path.read_text(encoding="utf-8"))
            assert lc_after_rb["linger"][c_user] is True
            state_after_rb = json.loads(state_path.read_text(encoding="utf-8"))
            assert state_after_rb["container_user_linger_disabled"] is False
        finally:
            fx.close()

    def test_forward_keeps_user_linger_enabled_when_other_user_unit_is_enabled(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_stage1_station(
            tmp_path,
            user_linger_enabled=True,
            other_enabled_user_units=["backup.timer"],
        )
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            assert state_doc["container_user_linger_enabled_before"] is True
            assert state_doc["container_user_linger_disabled"] is False

            c_user = state_doc["container_user"]
            lc_path = fx.tmp_path / "loginctl-state.json"
            lc_after_fwd = json.loads(lc_path.read_text(encoding="utf-8"))
            assert lc_after_fwd["linger"][c_user] is True
            calls = _read_calls(fx.log_file)
            assert not any(
                c["tool"] == "loginctl" and c["args"][:1] == ["disable-linger"] for c in calls
            ), calls
        finally:
            fx.close()

    def test_rollback_reenables_linger_before_podman_precheck_and_reverts_on_refusal(
        self, tmp_path: Path
    ) -> None:
        """s2-16 rv1 H1: rollback must re-enable lingering before running podman images."""
        fx = _setup_stage1_station(
            tmp_path,
            exec_stop_removes_containers=True,
            user_linger_enabled=True,
            other_enabled_user_units=[],
            require_linger_for_user_session=True,
        )
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd
            state_path = fx.root / "etc" / "silvasonic" / "stage2-migration" / "state.json"
            state_doc = json.loads(state_path.read_text(encoding="utf-8"))
            assert state_doc["container_user_linger_disabled"] is True
            c_user = state_doc["container_user"]
            lc_path = fx.tmp_path / "loginctl-state.json"
            assert json.loads(lc_path.read_text(encoding="utf-8"))["linger"][c_user] is False

            # 1. rollback --dry-run must NOT mutate lingering and must still succeed with warning.
            fx.log_file.unlink(missing_ok=True)
            c_dry, o_dry, _ = fx.run_migrate(_rollback_argv(fx, "--dry-run"))
            assert c_dry == 0, o_dry
            assert json.loads(lc_path.read_text(encoding="utf-8"))["linger"][c_user] is False
            assert any("linger" in w.lower() for w in o_dry["warnings"]), o_dry["warnings"]
            assert not any(
                c["tool"] == "loginctl" and c["args"][:1] in (["enable-linger"], ["disable-linger"])
                for c in _read_calls(fx.log_file)
            )

            # 2. Missing image on live rollback -> refuses exit 3 and restores linger back to off.
            p_path = fx.tmp_path / "podman-state.json"
            p_orig = json.loads(p_path.read_text(encoding="utf-8"))
            p_missing = dict(p_orig)
            p_missing["images"] = [
                img for img in p_orig["images"] if img != "localhost/silvasonic_api:latest"
            ]
            p_path.write_text(json.dumps(p_missing), encoding="utf-8")

            c_ref, o_ref, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_ref == 3, o_ref
            assert o_ref["failed_step"] == "rollback_stage1_images_preflight"
            assert o_ref["missing_images"] == ["localhost/silvasonic_api:latest"]
            assert json.loads(lc_path.read_text(encoding="utf-8"))["linger"][c_user] is False
            assert (
                json.loads(state_path.read_text(encoding="utf-8"))["container_user_linger_disabled"]
                is True
            )

            # 3. Restore missing image -> live rollback re-enables linger, inspects Podman, exits 0.
            p_path.write_text(json.dumps(p_orig), encoding="utf-8")
            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True
            assert json.loads(lc_path.read_text(encoding="utf-8"))["linger"][c_user] is True
            assert (
                json.loads(state_path.read_text(encoding="utf-8"))["container_user_linger_disabled"]
                is False
            )
        finally:
            fx.close()

    def test_rollback_waits_for_user_manager_bus_after_enable_linger(self, tmp_path: Path) -> None:
        """s2-16 rv1 L1: rollback polls until user@<uid>.service bus responds after linger."""
        fx = _setup_stage1_station(
            tmp_path,
            exec_stop_removes_containers=True,
            user_linger_enabled=True,
            other_enabled_user_units=[],
            require_linger_for_user_session=True,
        )
        try:
            c_fwd, o_fwd, _ = fx.run_migrate(_forward_argv(fx))
            assert c_fwd == 0, o_fwd

            # Simulate async user@<uid>.service startup: first 2 user-session calls after
            # loginctl enable-linger fail with "Failed to connect to bus".
            lc_path = fx.tmp_path / "loginctl-state.json"
            lc_doc = json.loads(lc_path.read_text(encoding="utf-8"))
            lc_doc["bus_delay_on_enable_linger"] = 2
            lc_path.write_text(json.dumps(lc_doc), encoding="utf-8")

            c_rb, o_rb, _ = fx.run_migrate(_rollback_argv(fx))
            assert c_rb == 0, o_rb
            assert o_rb["recording"] is True
            assert (
                json.loads(lc_path.read_text(encoding="utf-8"))["user_manager_bus_delay_calls"] == 0
            )
        finally:
            fx.close()

    def test_dry_run_plans_announce_linger_disable_and_enable(self, tmp_path: Path) -> None:
        """s2-16 rv1 L2: forward/rollback dry-run plans must announce linger changes (intent)."""
        # Case A: linger enabled and no other user unit -> forward plan names disable-linger,
        # and after forward, rollback --dry-run plan names enable-linger.
        fx_a = _setup_stage1_station(
            tmp_path / "case-a",
            user_linger_enabled=True,
            other_enabled_user_units=[],
        )
        try:
            c_fd, o_fd, _ = fx_a.run_migrate(_forward_argv(fx_a, "--dry-run"))
            assert c_fd == 0, o_fd
            assert any("disable-linger" in step for step in o_fd["plan"]), o_fd["plan"]

            c_fwd, o_fwd, _ = fx_a.run_migrate(_forward_argv(fx_a))
            assert c_fwd == 0, o_fwd

            c_rd, o_rd, _ = fx_a.run_migrate(_rollback_argv(fx_a, "--dry-run"))
            assert c_rd == 0, o_rd
            assert any("enable-linger" in step for step in o_rd["plan"]), o_rd["plan"]
        finally:
            fx_a.close()

        # Case B: another enabled user unit exists -> forward plan must NOT announce disable-linger.
        fx_b = _setup_stage1_station(
            tmp_path / "case-b",
            user_linger_enabled=True,
            other_enabled_user_units=["backup.timer"],
        )
        try:
            c_fdb, o_fdb, _ = fx_b.run_migrate(_forward_argv(fx_b, "--dry-run"))
            assert c_fdb == 0, o_fdb
            assert not any("disable-linger" in step for step in o_fdb["plan"]), o_fdb["plan"]
        finally:
            fx_b.close()

    def test_s218_r3_verify_recorder_recording_uses_shared_segment_and_standby_rules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-18 R3: migrate_station shares recorder_check.py (segment freshness + standby)."""
        fx = _setup_stage1_station(tmp_path)
        try:
            monkeypatch.setenv("PATH", f"{fx.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            mig = _load_migrate_module()
            rc_mod = mig._load_recorder_check_module()
            assert Path(rc_mod.__file__).name == "recorder_check.py"

            now_ts = time.time()
            inst_id = _TEST_INSTANCE_ID
            status_path = fx.root / "run" / "silvasonic" / inst_id / "status.json"
            status_path.parent.mkdir(parents=True, exist_ok=True)

            # 1. Recording with segments_promoted == 0 (no segment yet) MUST be rejected.
            status_path.write_text(
                json.dumps(
                    {
                        "contract_version": 1,
                        "service": "recorder",
                        "instance_id": inst_id,
                        "timestamp": now_ts + 0.5,
                        "health": {"status": "ok", "live": True, "components": {}},
                        "activity": "recording",
                        "meta": {},
                        "interval_s": 10.0,
                        "version": fx.stage1_release,
                        "recorder": {
                            "state": "recording",
                            "start_count": 2,
                            "frames_dropped": 0,
                            "segments_promoted": 0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            ok_no_seg, reason_no_seg, _ = mig._verify_recorder_recording(
                fx.root,
                "/run/silvasonic",
                _TEST_RECORDER_UNIT,
                fx.stage1_release,
                before_mtime_ns=0,
                started_wall_s=now_ts,
                timeout_s=0.05,
            )
            assert ok_no_seg is False, reason_no_seg
            assert "segment" in reason_no_seg

            # 2. Recording with last_segment_at older than switch MUST be rejected.
            old_iso = dt.datetime.fromtimestamp(now_ts - 60.0, tz=dt.UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            )
            status_path.write_text(
                json.dumps(
                    {
                        "contract_version": 1,
                        "service": "recorder",
                        "instance_id": inst_id,
                        "timestamp": now_ts + 0.5,
                        "health": {"status": "ok", "live": True, "components": {}},
                        "activity": "recording",
                        "meta": {},
                        "interval_s": 10.0,
                        "version": fx.stage1_release,
                        "recorder": {
                            "state": "recording",
                            "start_count": 2,
                            "frames_dropped": 0,
                            "segments_promoted": 1,
                            "last_segment_at": old_iso,
                        },
                    }
                ),
                encoding="utf-8",
            )
            ok_stale_seg, reason_stale_seg, _ = mig._verify_recorder_recording(
                fx.root,
                "/run/silvasonic",
                _TEST_RECORDER_UNIT,
                fx.stage1_release,
                before_mtime_ns=0,
                started_wall_s=now_ts,
                timeout_s=0.05,
            )
            assert ok_stale_seg is False, reason_stale_seg
            assert "segment" in reason_stale_seg
        finally:
            fx.close()
