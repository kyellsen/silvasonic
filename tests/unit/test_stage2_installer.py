"""Unit tests for Stage 2 ``deploy/native/install.py`` (WP-s11b, R2 & R3).

Runs completely unprivileged and offline against temporary ``--root`` trees,
synthetic Stage 1 / Stage 2 release tarballs built from repo host files and
fixture trees (no dependency on ``scripts/build_release.py``), and fake
``systemctl``, ``udevadm``, ``systemd-tmpfiles``, ``runuser``, and ``caddy``
executables on ``PATH``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import importlib.util
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_NATIVE_DIR = _ROOT / "deploy" / "native"
_INSTALL_SCRIPT = _NATIVE_DIR / "install.py"
_RAM_DROPIN_SCRIPT = _NATIVE_DIR / "ram_dropin.py"

_ARCH_MAP: dict[str, tuple[str, str]] = {
    "aarch64": ("arm64", "aarch64"),
    "arm64": ("arm64", "aarch64"),
    "x86_64": ("amd64", "x86_64"),
    "amd64": ("amd64", "x86_64"),
}

_STAGE2_SERVICE_UNITS: tuple[str, ...] = (
    "silvasonic-database-migrate.service",
    "silvasonic-controller.service",
    "silvasonic-processor.service",
    "silvasonic-api.service",
    "silvasonic-birdnet.service",
    "silvasonic-bats.service",
    "silvasonic-fleet-agent.service",
    "silvasonic-network-helper.service",
)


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
        "cur_pp = env.get('PYTHONPATH', '')\n"
        "env['PYTHONPATH'] = site_dir + (os.pathsep + cur_pp if cur_pp else '')\n"
        if real_site_packages
        else ""
    )
    return (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "env = dict(os.environ)\n"
        f"{site_hook}"
        f"proc = subprocess.run([{sys.executable!r}, *sys.argv[1:]], env=env, check=False)\n"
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
    for subdir in ("systemd", "udev", "tmpfiles"):
        src_dir = _NATIVE_DIR / subdir
        for src in sorted(src_dir.iterdir()):
            if src.is_file():
                rel = f"deploy/native/{subdir}/{src.name}"
                entries[rel] = (src.read_bytes(), False)

    if stage == 2:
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
            status_dir = runtime_dir / instance_id
            status_dir.mkdir(parents=True, exist_ok=True)
            status_file = status_dir / "status.json"
            time.sleep(0.02)
            reported = "0.0.0+wrongver" if fail_mode == "wrong_version" else release_id
            status_file.write_text(
                json.dumps({{
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": instance_id,
                    "timestamp": time.time(),
                    "health": {{"status": "ok", "live": True, "components": {{}}}},
                    "activity": "recording",
                    "meta": {{}},
                    "interval_s": 10.0,
                    "version": reported,
                    "recorder": {{
                        "state": "recording",
                        "start_count": 1,
                        "frames_dropped": 0,
                        "segments_promoted": 1,
                    }},
                }}),
                encoding="utf-8",
            )
    else:
        units.setdefault(unit, {{}})["active"] = True
        if unit == "silvasonic.target":
            for svc in (
                "silvasonic-controller.service",
                "silvasonic-processor.service",
                "silvasonic-api.service",
                "silvasonic-birdnet.service",
                "silvasonic-bats.service",
            ):
                units.setdefault(svc, {{}})["active"] = True
        state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args and args[0] == "stop":
    for unit in args[1:]:
        if unit in units:
            units[unit]["active"] = False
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

    for simple_tool in ("udevadm", "systemd-tmpfiles"):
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

    if caddy_version_output is not None:
        _write_exec(
            "caddy",
            f"""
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
""",
        )

    return bin_dir, log_file, state_file


def _run_installer_raw(
    bin_dir: Path,
    argv: list[str],
    *,
    isolated_path: bool = False,
) -> subprocess.CompletedProcess[str]:
    path_val = (
        str(bin_dir) if isolated_path else f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    )
    env = {**os.environ, "PATH": path_val}
    return subprocess.run(
        [sys.executable, str(_INSTALL_SCRIPT), *argv],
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
) -> tuple[int, dict[str, Any]]:
    proc = _run_installer_raw(bin_dir, argv, isolated_path=isolated_path)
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
) -> tuple[Path, Path]:
    root = tmp_path / "root"
    root.mkdir()
    data_dir = root / data_root.lstrip("/")
    (data_dir / "recorder").mkdir(parents=True)
    (data_dir / "recorder" / "sample.flac").write_bytes(b"precious-audio")
    _write_meminfo(root, mem_mib)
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
            ("caddy_2_6_2", "v2.6.2 h1:old"),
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
        """B2: fresh non-systemd api/controller status aborts even with --containers-stopped."""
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
            [
                "--root",
                str(root),
                "install",
                "--skip-models",
                "--containers-stopped",
                str(tb),
            ],
        )
        assert code == 3, out
        assert out["ok"] is False
        assert running_svc in out["error"].lower()
        assert _tree_digest(root) == before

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

    @pytest.mark.parametrize(
        ("mem_mib", "expected_birdnet", "expected_bats"),
        [
            (4096, ("448M", "512M"), ("448M", "512M")),
            (8192, ("1024M", "1152M"), ("512M", "640M")),
        ],
    )
    def test_ram_dropins_written_from_root_meminfo_matching_ram_dropin_py(
        self,
        tmp_path: Path,
        mem_mib: int,
        expected_birdnet: tuple[str, str],
        expected_bats: tuple[str, str],
    ) -> None:
        """R2(b): 4 GB vs 8 GB /proc/meminfo writes exact worker RAM drop-ins."""
        ram_mod = _load_module("silvasonic_ram_dropin_s11b", _RAM_DROPIN_SCRIPT)
        root, _ = _setup_station_root(tmp_path, mem_mib=mem_mib)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _init_station_env(bin_dir, root)
        tb, _ = _build_stage2_tarball(tmp_path, stage=2)

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(tb)]
        )
        assert code == 0, out

        birdnet_dropin = (
            root
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-birdnet.service.d"
            / ram_mod.DROPIN_FILENAME
        )
        bats_dropin = (
            root
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-bats.service.d"
            / ram_mod.DROPIN_FILENAME
        )
        assert birdnet_dropin.is_file()
        assert bats_dropin.is_file()

        b_svc = _parse_unit_text(birdnet_dropin.read_text(encoding="utf-8"))["Service"]
        t_svc = _parse_unit_text(bats_dropin.read_text(encoding="utf-8"))["Service"]
        assert (b_svc["MemoryHigh"][-1], b_svc["MemoryMax"][-1]) == expected_birdnet
        assert (t_svc["MemoryHigh"][-1], t_svc["MemoryMax"][-1]) == expected_bats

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
            raise RuntimeError(f"unexpected boom with {marker_user} and {marker_hash}")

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
