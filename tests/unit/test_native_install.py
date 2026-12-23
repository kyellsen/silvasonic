"""Unit tests for ``deploy/native/install.py`` (WP-R2c P-3 to P-5, R2).

Runs entirely unprivileged against a temporary ``--root`` directory and fake
``systemctl``, ``udevadm``, ``systemd-tmpfiles``, and ``runuser`` binaries on
``PATH`` that log every invocation.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import platform
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_INSTALL_SCRIPT = _ROOT / "deploy" / "native" / "install.py"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402


def _forbid_root_writes_below(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> None:
    """Fail immediately if the root process (main thread) mutates any path below ``data_root``."""
    main_thread = threading.current_thread()
    data_str = os.path.normpath(str(data_root))
    try:
        data_real = os.path.realpath(data_root)
    except OSError:
        data_real = data_str

    def _is_below(path: Any) -> bool:
        if isinstance(path, int):
            return False
        try:
            raw = os.fspath(path)
        except TypeError:
            return False
        p_str = os.path.normpath(
            raw.decode("utf-8", "surrogateescape") if isinstance(raw, bytes) else raw
        )
        if p_str == data_str or p_str.startswith(data_str + os.sep):
            return True
        try:
            p_real = os.path.realpath(p_str)
            if p_real == data_real or p_real.startswith(data_real + os.sep):
                return True
        except OSError:
            pass
        return False

    def _guard(op: str, *paths: Any) -> None:
        if threading.current_thread() is not main_thread:
            return
        for p in paths:
            if _is_below(p):
                raise AssertionError(f"root process performed {op} below data_root: {p}")

    real_open = builtins.open
    real_io_open = io.open
    real_os_open = os.open
    real_mkdir = os.mkdir
    real_makedirs = os.makedirs
    real_path_mkdir = Path.mkdir
    real_chmod = os.chmod
    real_path_chmod = Path.chmod
    real_chown = os.chown
    real_replace = os.replace
    real_rename = os.rename
    real_path_replace = Path.replace
    real_path_rename = Path.rename
    real_unlink = os.unlink
    real_remove = os.remove
    real_path_unlink = Path.unlink
    real_path_open = Path.open

    def _w_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"open({mode!r})", file)
        return real_open(file, mode, *args, **kwargs)

    def _w_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"io.open({mode!r})", file)
        return real_io_open(file, mode, *args, **kwargs)

    def _w_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            _guard("os.open(write)", path)
        return real_os_open(path, flags, *args, **kwargs)

    def _w_mkdir(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.mkdir", path)
        real_mkdir(path, *args, **kwargs)

    def _w_makedirs(name: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.makedirs", name)
        real_makedirs(name, *args, **kwargs)

    def _w_path_mkdir(self_p: Path, *args: Any, **kwargs: Any) -> None:
        _guard("Path.mkdir", self_p)
        real_path_mkdir(self_p, *args, **kwargs)

    def _w_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        _guard("os.chmod", path)
        real_chmod(path, mode, *args, **kwargs)

    def _w_path_chmod(self_p: Path, mode: int, *args: Any, **kwargs: Any) -> None:
        _guard("Path.chmod", self_p)
        real_path_chmod(self_p, mode, *args, **kwargs)

    def _w_chown(path: Any, uid: int, gid: int, *args: Any, **kwargs: Any) -> None:
        _guard("os.chown", path)
        real_chown(path, uid, gid, *args, **kwargs)

    def _w_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.replace", src, dst)
        real_replace(src, dst, *args, **kwargs)

    def _w_rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.rename", src, dst)
        real_rename(src, dst, *args, **kwargs)

    def _w_path_replace(self_p: Path, target: Any) -> Path:
        _guard("Path.replace", self_p, target)
        return real_path_replace(self_p, target)

    def _w_path_rename(self_p: Path, target: Any) -> Path:
        _guard("Path.rename", self_p, target)
        return real_path_rename(self_p, target)

    def _w_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.unlink", path)
        real_unlink(path, *args, **kwargs)

    def _w_remove(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.remove", path)
        real_remove(path, *args, **kwargs)

    def _w_path_unlink(self_p: Path, *args: Any, **kwargs: Any) -> None:
        _guard("Path.unlink", self_p)
        real_path_unlink(self_p, *args, **kwargs)

    def _w_path_open(self_p: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"Path.open({mode!r})", self_p)
        return real_path_open(self_p, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _w_open)
    monkeypatch.setattr(io, "open", _w_io_open)
    monkeypatch.setattr(os, "open", _w_os_open)
    monkeypatch.setattr(os, "mkdir", _w_mkdir)
    monkeypatch.setattr(os, "makedirs", _w_makedirs)
    monkeypatch.setattr(Path, "mkdir", _w_path_mkdir)
    monkeypatch.setattr(os, "chmod", _w_chmod)
    monkeypatch.setattr(Path, "chmod", _w_path_chmod)
    monkeypatch.setattr(os, "chown", _w_chown)
    monkeypatch.setattr(os, "replace", _w_replace)
    monkeypatch.setattr(os, "rename", _w_rename)
    monkeypatch.setattr(Path, "replace", _w_path_replace)
    monkeypatch.setattr(Path, "rename", _w_path_rename)
    monkeypatch.setattr(os, "unlink", _w_unlink)
    monkeypatch.setattr(os, "remove", _w_remove)
    monkeypatch.setattr(Path, "unlink", _w_path_unlink)
    monkeypatch.setattr(Path, "open", _w_path_open)


def _host_arch_token() -> str:
    return build_release.MACHINE_TO_ARCH[platform.machine().lower()]


def _tree_digest(root: Path) -> str:
    """Compute a deterministic hash over every path, symlink target, and file content under root."""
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


def _make_fake_recorder_binary(
    path: Path,
    *,
    reported_version: str | None = None,
    exit_code: int = 0,
    stderr_msg: str = "",
) -> Path:
    """Create a small fake ``silvasonic-recorder`` executable answering ``--version``."""
    ver_line = (
        f"silvasonic-recorder {reported_version}\nlibs: alsa=1.2.14 flac=1.5.0 soxr=0.1.3"
        if reported_version is not None
        else ""
    )
    path.write_text(
        f"""#!{sys.executable}
import sys
if "--version" in sys.argv:
    if {exit_code} != 0:
        sys.stderr.write({stderr_msg!r} + "\\n")
        sys.exit({exit_code})
    sys.stdout.write({ver_line!r} + "\\n")
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _build_test_tarball(
    tmp_path: Path,
    *,
    version: str,
    commit: str,
    unit_extra: dict[str, str] | None = None,
    udev_content: str = 'SUBSYSTEM=="sound", TAG+="systemd"\n',
    unit_content: str = "[Unit]\nDescription=Silvasonic Recorder (%i)\n",
    reported_version: str | None = None,
    binary_exit_code: int = 0,
    binary_stderr: str = "",
    corrupt_tarball: bool = False,
) -> tuple[Path, str]:
    """Build a valid (or corrupted) release tarball using ``scripts/build_release.py``."""
    release_id = f"{version}+{commit[:8]}"
    repo = tmp_path / f"src-{release_id}-{corrupt_tarball}-{binary_exit_code}"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "silvasonic"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    for name in ("recorder-config", "service-status", "segment-journal", "release-manifest"):
        cdir = repo / "contracts" / name
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "schema.json").write_text(
            json.dumps({"x-contract-name": name, "x-contract-version": "1.0.0"}),
            encoding="utf-8",
        )
    native = repo / "deploy" / "native"
    (native / "systemd").mkdir(parents=True, exist_ok=True)
    (native / "udev").mkdir(parents=True, exist_ok=True)
    (native / "tmpfiles").mkdir(parents=True, exist_ok=True)
    (native / "sysusers").mkdir(parents=True, exist_ok=True)
    for s in ("install.py", "accept_recorder.py"):
        p = native / s
        p.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        p.chmod(0o755)
    (native / "systemd" / "silvasonic-recorder@.service").write_text(unit_content, encoding="utf-8")
    (native / "systemd" / "silvasonic-capture.slice").write_text(
        f"[Slice]\n# release {release_id}\nCPUWeight=1000\n", encoding="utf-8"
    )
    for extra_name, extra_body in (unit_extra or {}).items():
        (native / "systemd" / extra_name).write_text(extra_body, encoding="utf-8")
    (native / "udev" / "90-silvasonic-recorder.rules").write_text(udev_content, encoding="utf-8")
    (native / "tmpfiles" / "silvasonic.conf").write_text(
        "d /run/silvasonic 0755 silvasonic silvasonic -\n"
        "d /var/lib/silvasonic :0755 :silvasonic :silvasonic -\n"
        "d /var/lib/silvasonic/recorder :0755 :silvasonic :silvasonic -\n",
        encoding="utf-8",
    )
    (native / "sysusers" / "silvasonic.conf").write_text(
        'u silvasonic 450 "Silvasonic Station Service" /var/lib/silvasonic /usr/sbin/nologin\n',
        encoding="utf-8",
    )

    bin_path = _make_fake_recorder_binary(
        repo / "fake-recorder",
        reported_version=release_id if reported_version is None else reported_version,
        exit_code=binary_exit_code,
        stderr_msg=binary_stderr,
    )
    res = build_release.package_release(
        repo_root=repo,
        binary_path=bin_path,
        arch=_host_arch_token(),
        commit=commit,
        output_dir=tmp_path / "tarballs",
        built_at="2026-12-10T14:00:00Z",
    )
    if corrupt_tarball:
        data = bytearray(res.tarball_path.read_bytes())
        data[-10] ^= 0xFF
        res.tarball_path.write_bytes(bytes(data))
    return res.tarball_path, release_id


def _install_fake_tools(
    tmp_path: Path,
    *,
    root: Path,
    runtime_rel: str = "run/silvasonic",
    active_units: list[str] | None = None,
    fail_check_units: dict[str, str] | None = None,
) -> tuple[Path, Path, Path]:
    """Install fake ``systemctl``, ``udevadm``, ``systemd-tmpfiles``, and ``runuser`` on a bin dir.

    ``fail_check_units`` maps unit name -> failure mode on restart:
    ``"wrong_version"`` (keeps old version in status.json),
    ``"wrong_exe"`` (points /proc/<pid>/exe outside release dir),
    ``"stale_status"`` (does not update status.json).
    """
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "tool-calls.jsonl"
    state_file = tmp_path / "systemctl-state.json"

    units_state: dict[str, dict[str, Any]] = {}
    pid_counter = 5000
    for unit in active_units or []:
        pid_counter += 1
        units_state[unit] = {"active": True, "pid": pid_counter}
    state_file.write_text(
        json.dumps(
            {
                "units": units_state,
                "next_pid": pid_counter + 1,
                "fail_modes": fail_check_units or {},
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

    # Fake systemctl: tracks active units, updates /proc/<pid>/exe and status.json on restart.
    _write_exec(
        "systemctl",
        f"""
import json
import os
import sys
import time
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(state_file)!r})
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemctl", "args": args}}) + "\\n")

state = json.loads(state_file.read_text(encoding="utf-8"))
root = Path(state["root"])
runtime_dir = root / state["runtime_rel"]
units = state["units"]

if args and args[0] == "list-units":
    wanted_states = None
    for a in args[1:]:
        if a.startswith("--state="):
            wanted_states = set(a.split("=", 1)[1].split(","))
    for name in sorted(units):
        u_state = units[name].get("state")
        if u_state is None:
            u_state = "active" if units[name].get("active") else "inactive"
        if wanted_states is None or u_state in wanted_states:
            sub = "auto-restart" if u_state == "activating" else "running"
            print(f"{{name}} loaded {{u_state}} {{sub}} Silvasonic Recorder")
    sys.exit(0)

if args and args[0] == "is-active":
    unit = args[-1]
    if unit in units and units[unit]["active"]:
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)

if args and args[0] == "show":
    unit = args[-1]
    pid = units.get(unit, {{}}).get("pid", 0)
    if "-p" in args and "MainPID" in args:
        print(str(pid))
        sys.exit(0)
    print(f"MainPID={{pid}}")
    sys.exit(0)

if args and args[0] == "restart":
    unit = args[-1]
    current_link = root / "opt" / "silvasonic" / "current"
    release_dir = current_link.resolve()
    release_id = release_dir.name
    instance_id = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")

    pid = state["next_pid"]
    state["next_pid"] = pid + 1
    units.setdefault(unit, {{}})["active"] = True
    units[unit]["pid"] = pid
    state_file.write_text(json.dumps(state), encoding="utf-8")

    fail_mode = state["fail_modes"].get(unit)
    # Apply fail_mode only on the first restart; rollback restart succeeds.
    if fail_mode is not None:
        state["fail_modes"].pop(unit, None)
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
        if fail_mode == "non_dict_status":
            status_file.write_text("[]", encoding="utf-8")
        elif fail_mode == "null_timestamp":
            status_file.write_text(
                json.dumps({{"timestamp": None, "version": release_id}}),
                encoding="utf-8",
            )
        elif fail_mode == "iso_timestamp":
            status_file.write_text(
                json.dumps({{"timestamp": "2026-12-10T10:00:00Z", "version": release_id}}),
                encoding="utf-8",
            )
        else:
            import datetime as _dt

            now_ts = time.time()
            reported = "0.0.0+wrongver" if fail_mode == "wrong_version" else release_id
            seg_dt = _dt.datetime.fromtimestamp(now_ts, tz=_dt.UTC)
            status_file.write_text(
                json.dumps({{
                    "contract_version": 1,
                    "service": "recorder",
                    "instance_id": instance_id,
                    "timestamp": now_ts,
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
                        "last_segment_at": seg_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    }},
                }}),
                encoding="utf-8",
            )
    sys.exit(0)

if args and args[0] == "stop":
    for unit in args[1:]:
        if unit in units:
            units[unit]["active"] = False
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args and args[0] in ("daemon-reload", "disable", "enable", "start"):
    sys.exit(0)

sys.exit(0)
""",
    )

    for simple_tool in ("udevadm", "systemd-tmpfiles", "systemd-sysusers"):
        _write_exec(
            simple_tool,
            f"""
import json
import sys
from pathlib import Path

log_file = Path({str(log_file)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": {simple_tool!r}, "args": sys.argv[1:]}}) + "\\n")
sys.exit(0)
""",
        )

    # Fake runuser: records the call and directly executes the target command after '--'.
    _write_exec(
        "runuser",
        f"""
import json
import subprocess
import sys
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

    return bin_dir, log_file, state_file


def _run_installer(bin_dir: Path, argv: list[str]) -> tuple[int, dict[str, Any]]:
    """Run ``deploy/native/install.py`` with fake tools first on ``PATH``."""
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(
        [sys.executable, str(_INSTALL_SCRIPT), *argv],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    raw = proc.stdout.strip() or proc.stderr.strip()
    return proc.returncode, json.loads(raw)


def _read_calls(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


def _setup_station_root(
    tmp_path: Path, *, data_root: str = "/var/lib/silvasonic"
) -> tuple[Path, Path]:
    """Create a fake ``--root`` with an existing non-root-owned data root."""
    root = tmp_path / "root"
    root.mkdir()
    data_dir = root / data_root.lstrip("/")
    (data_dir / "recorder").mkdir(parents=True)
    (data_dir / "recorder" / "sample.flac").write_bytes(b"precious-audio")
    return root, data_dir


@pytest.mark.unit
class TestNativeInstaller:
    """Comprehensive unprivileged tests for ``deploy/native/install.py``."""

    def test_python311_syntax_and_stdlib_only(self) -> None:
        source = _INSTALL_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_INSTALL_SCRIPT), feature_version=(3, 11))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in stdlib, f"non-stdlib import {top!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                assert top in stdlib, f"non-stdlib import {top!r}"

    def test_init_env_writes_once_and_never_overwrites(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)

        code1, out1 = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code1 == 0
        assert out1["ok"] is True
        assert out1["changed"] is True
        env_file = root / "etc" / "silvasonic" / "station.env"
        lines = env_file.read_text(encoding="utf-8").splitlines()
        assert lines == [
            "SILVASONIC_DATA_ROOT=/var/lib/silvasonic",
            "SILVASONIC_RUNTIME_PATH=/run/silvasonic",
        ]

        # Second call with different arguments must not overwrite existing station.env.
        (root / "other-data").mkdir()
        code2, out2 = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/other-data",
                "--runtime-path",
                "/run/other",
            ],
        )
        assert code2 == 0
        assert out2["ok"] is True
        assert out2["changed"] is False
        assert env_file.read_text(encoding="utf-8").splitlines() == lines

    def test_init_env_refuses_paths_an_existing_file_does_not_carry(self, tmp_path: Path) -> None:
        """An operator-only file cannot make a host deviate without saying so (ADR-0056 §2.6)."""
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        env_file = root / "etc" / "silvasonic" / "station.env"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("SILVASONIC_API_WRITES_ENABLED=true\n", encoding="utf-8")
        (root / "other-data").mkdir()

        def init_env(data_root: str, runtime_path: str) -> tuple[int, dict[str, Any]]:
            paths = ["--data-root", data_root, "--runtime-path", runtime_path]
            return _run_installer(bin_dir, ["--root", str(root), "init-env", *paths])

        for data_root, runtime_path, key in (
            ("/other-data", "/run/silvasonic", "SILVASONIC_DATA_ROOT"),
            ("/var/lib/silvasonic", "/run/other", "SILVASONIC_RUNTIME_PATH"),
        ):
            code, out = init_env(data_root, runtime_path)
            assert code == 3
            assert key in out["error"]
        assert env_file.read_text(encoding="utf-8") == "SILVASONIC_API_WRITES_ENABLED=true\n"

        code, out = init_env("/var/lib/silvasonic", "/run/silvasonic")
        assert code == 0
        assert out["changed"] is False

    def test_refuses_root_owned_or_missing_data_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import importlib.util

        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)

        # Missing data root refused
        code_missing, out_missing = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/does-not-exist",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_missing != 0
        assert out_missing["ok"] is False
        assert not (root / "etc" / "silvasonic" / "station.env").exists()

        # Root-owned data root (st_uid == 0) refused (tested via os.stat so it holds in userns).
        spec = importlib.util.spec_from_file_location("native_install", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        install_mod = importlib.util.module_from_spec(spec)
        sys.modules["native_install"] = install_mod
        spec.loader.exec_module(install_mod)

        real_stat = os.stat
        target_dir = (root / "var" / "lib" / "silvasonic").resolve()

        def fake_stat(p: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_stat(p, *args, **kwargs)
            if Path(p).resolve() == target_dir:
                return os.stat_result(
                    (
                        st.st_mode,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        0,
                        0,
                        st.st_size,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        monkeypatch.setattr(install_mod.os, "stat", fake_stat)
        code_root = install_mod.main(
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ]
        )
        out_root = json.loads(capsys.readouterr().out)
        assert code_root == install_mod.EXIT_PRECONDITION
        assert out_root["ok"] is False
        assert "root" in out_root["error"].lower()
        assert not (root / "etc" / "silvasonic" / "station.env").exists()

    def test_fresh_install_applies_host_files_dropin_and_never_triggers_udev(
        self, tmp_path: Path
    ) -> None:
        root, _ = _setup_station_root(tmp_path, data_root="/home/station/silvasonic-data")
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        tb, rel_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="0123456789abcdef0123456789abcdef01234567",
        )

        code_env, _ = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/home/station/silvasonic-data",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_env == 0

        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])
        assert code == 0
        assert out["ok"] is True
        assert out["release_id"] == rel_id
        assert out["changed"] is True

        rel_dir = root / "opt" / "silvasonic" / "releases" / rel_id
        assert (rel_dir / "bin" / "silvasonic-recorder").is_file()
        assert (rel_dir / "bin" / "silvasonic-recorder").stat().st_mode & 0o022 == 0
        assert (root / "opt" / "silvasonic" / "current").resolve() == rel_dir.resolve()

        # Host files copied and drop-in written with ProtectHome=read-only for /home data root.
        assert (root / "etc" / "systemd" / "system" / "silvasonic-recorder@.service").is_file()
        assert (root / "etc" / "systemd" / "system" / "silvasonic-capture.slice").is_file()
        assert (root / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules").is_file()

        dropin = (
            root
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-recorder@.service.d"
            / "10-silvasonic-station.conf"
        ).read_text(encoding="utf-8")
        assert "User=" in dropin
        assert "ProtectHome=read-only" in dropin
        assert "ReadWritePaths=/run/silvasonic /home/station/silvasonic-data/recorder" in dropin

        tmpfiles_text = (root / "etc" / "tmpfiles.d" / "silvasonic.conf").read_text(
            encoding="utf-8"
        )
        assert "/run/silvasonic" in tmpfiles_text

        calls = _read_calls(log_file)
        assert any(c["tool"] == "runuser" and "--version" in c["args"] for c in calls)
        assert any(c["tool"] == "systemctl" and c["args"] == ["daemon-reload"] for c in calls)
        assert any(c["tool"] == "udevadm" and c["args"] == ["control", "--reload"] for c in calls)
        assert not any(c["tool"] == "udevadm" and "trigger" in c["args"] for c in calls)
        assert any(c["tool"] == "systemd-tmpfiles" and "--create" in c["args"] for c in calls)
        # Never starts inactive Recorder units.
        assert not any(c["tool"] == "systemctl" and c["args"][0] == "start" for c in calls)

    def test_same_version_twice_makes_no_change(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111122222222333333334444444455555555",
        )
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        code1, out1 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])
        assert code1 == 0
        assert out1["changed"] is True

        before_digest = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")

        code2, out2 = _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])
        assert code2 == 0
        assert out2["ok"] is True
        assert out2["changed"] is False
        assert _tree_digest(root) == before_digest
        # No mutating reload or restart invoked on idempotent re-install.
        calls = _read_calls(log_file)
        assert not any(
            c["tool"] == "systemctl" and c["args"][0] in ("daemon-reload", "restart") for c in calls
        )

    def test_corrupted_tarball_changes_nothing(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        bad_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="2222222233333333444444445555555566666666",
            corrupt_tarball=True,
        )
        before_digest = _tree_digest(root)

        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code != 0
        assert out["ok"] is False
        assert _tree_digest(root) == before_digest

    @pytest.mark.parametrize(
        ("reported_version", "exit_code", "stderr_msg"),
        [
            (None, 127, "error while loading shared libraries: libFLAC.so.14: cannot open"),
            ("0.10.0-dev", 0, ""),
        ],
    )
    def test_binary_failing_version_check_changes_nothing_outside_release_dir(
        self,
        tmp_path: Path,
        reported_version: str | None,
        exit_code: int,
        stderr_msg: str,
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(v1_tb)])[0] == 0

        etc_before = _tree_digest(root / "etc")
        current_before = os.readlink(root / "opt" / "silvasonic" / "current")

        bad_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            reported_version=reported_version,
            binary_exit_code=exit_code,
            binary_stderr=stderr_msg,
        )
        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code != 0
        assert out["ok"] is False
        assert os.readlink(root / "opt" / "silvasonic" / "current") == current_before
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert _tree_digest(root / "etc") == etc_before

    def test_second_install_and_rollback_restore_exact_host_files(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            unit_content="[Unit]\nDescription=Recorder v1\n",
            unit_extra={"silvasonic-v1-only.service": "[Unit]\nDescription=v1 only\n"},
            udev_content="# udev v1\n",
        )
        v2_tb, v2_id = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
            unit_content="[Unit]\nDescription=Recorder v2\n",
            unit_extra={"silvasonic-v2-only.service": "[Unit]\nDescription=v2 only\n"},
            udev_content="# udev v2\n",
        )

        assert _run_installer(bin_dir, ["--root", str(root), "install", str(v1_tb)])[0] == 0
        etc_v1 = _tree_digest(root / "etc")
        assert (root / "etc" / "systemd" / "system" / "silvasonic-v1-only.service").is_file()

        assert _run_installer(bin_dir, ["--root", str(root), "install", str(v2_tb)])[0] == 0
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v2_id
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == v1_id
        assert not (root / "etc" / "systemd" / "system" / "silvasonic-v1-only.service").exists()
        assert (root / "etc" / "systemd" / "system" / "silvasonic-v2-only.service").is_file()

        # Rollback restores v1's exact /etc host files and removes v2-only units.
        rb_code, rb_out = _run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rb_code == 0
        assert rb_out["ok"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert _tree_digest(root / "etc") == etc_v1
        assert (root / "etc" / "systemd" / "system" / "silvasonic-v1-only.service").is_file()
        assert not (root / "etc" / "systemd" / "system" / "silvasonic-v2-only.service").exists()

    def test_two_active_recorders_restarted_one_by_one_with_check_between(
        self, tmp_path: Path
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        units = [
            "silvasonic-recorder@0869-0389-00000001.service",
            "silvasonic-recorder@0869-0389-00000002.service",
        ]
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        tb, rel_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="3333333333333333333333333333333333333333",
        )

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--check-timeout", "3", str(tb)],
        )
        assert code == 0
        assert out["ok"] is True
        assert out["restarted_units"] == units

        # Verify unit 1 was checked (show MainPID) before unit 2 was restarted.
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        idx_restart_1 = sys_calls.index(["restart", units[0]])
        idx_restart_2 = sys_calls.index(["restart", units[1]])
        assert idx_restart_1 < idx_restart_2
        between = sys_calls[idx_restart_1 + 1 : idx_restart_2]
        assert any(args[0] == "show" and args[-1] == units[0] for args in between)

        # Status reports both active units running from rel_id.
        st_code, st_out = _run_installer(bin_dir, ["--root", str(root), "status"])
        assert st_code == 0
        assert st_out["current"] == rel_id
        assert len(st_out["active_recorders"]) == 2
        assert all(u["release"] == rel_id for u in st_out["active_recorders"])

    def test_failed_recorder_check_rolls_back_and_leaves_second_recorder_untouched(
        self, tmp_path: Path
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        units = [
            "silvasonic-recorder@0869-0389-00000001.service",
            "silvasonic-recorder@0869-0389-00000002.service",
        ]
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="4444444444444444444444444444444444444444",
            unit_content="[Unit]\nDescription=v1\n",
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )
        etc_v1 = _tree_digest(root / "etc")

        # Configure mic-1 to report wrong version when restarted onto v2.
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["fail_modes"] = {units[0]: "wrong_version"}
        state_file.write_text(json.dumps(state), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        v2_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="5555555555555555555555555555555555555555",
            unit_content="[Unit]\nDescription=v2\n",
        )
        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--check-timeout", "0.6", str(v2_tb)],
        )

        assert code != 0
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["failed_unit"] == units[0]
        assert "version" in out["failed_check"]
        # Rolled back current and /etc to v1.
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert _tree_digest(root / "etc") == etc_v1
        # Second Recorder was NEVER restarted!
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["restart", units[1]] not in sys_calls
        # First Recorder was restarted twice (forward attempt + rollback).
        assert sys_calls.count(["restart", units[0]]) == 2

    def test_uninstall_removes_host_files_and_keeps_releases_and_data(self, tmp_path: Path) -> None:
        root, data_dir = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        tb, rel_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="6666666666666666666666666666666666666666",
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(tb)]
            )[0]
            == 0
        )

        code, out = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code == 0
        assert out["ok"] is True

        # Host files outside /opt removed.
        assert not (root / "etc" / "systemd" / "system" / "silvasonic-recorder@.service").exists()
        assert not (root / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules").exists()
        assert not (root / "etc" / "tmpfiles.d" / "silvasonic.conf").exists()
        # Releases and recorded data kept untouched.
        assert (root / "opt" / "silvasonic" / "releases" / rel_id / "manifest.json").is_file()
        assert (data_dir / "recorder" / "sample.flac").read_bytes() == b"precious-audio"
        calls = _read_calls(log_file)
        assert any(c["tool"] == "systemctl" and c["args"][0] == "stop" for c in calls)
        assert any(c["tool"] == "systemctl" and c["args"][0] == "disable" for c in calls)

    def test_dry_run_changes_nothing_across_all_commands(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="7777777777777777777777777777777777777777",
        )

        # Dry-run init-env changes nothing.
        before_env = _tree_digest(root)
        code_e, out_e = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "--dry-run",
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_e == 0
        assert out_e["dry_run"] is True
        assert _tree_digest(root) == before_env

        # Real init-env, then dry-run install changes nothing.
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        before_install = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")

        code_i, out_i = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", str(tb)]
        )
        assert code_i == 0
        assert out_i["dry_run"] is True
        assert out_i["actions"]
        assert _tree_digest(root) == before_install
        calls = _read_calls(log_file)
        assert not any(
            c["tool"] in ("udevadm", "systemd-tmpfiles")
            or (c["tool"] == "systemctl" and c["args"][0] in ("daemon-reload", "restart", "stop"))
            for c in calls
        )

    def test_prune_keeps_current_and_previous(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        ids: list[str] = []
        for idx, ver in enumerate(("0.13.0", "0.13.1", "0.13.2"), start=1):
            tb, rid = _build_test_tarball(
                tmp_path,
                version=ver,
                commit=f"{idx:040x}",
            )
            assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])[0] == 0
            time.sleep(0.02)
            ids.append(rid)

        code, out = _run_installer(bin_dir, ["--root", str(root), "prune", "--keep", "1"])
        assert code == 0
        assert out["ok"] is True
        # Oldest (ids[0]) removed; both previous (ids[1]) and current (ids[2]) kept!
        assert not (root / "opt" / "silvasonic" / "releases" / ids[0]).exists()
        assert (root / "opt" / "silvasonic" / "releases" / ids[1]).is_dir()
        assert (root / "opt" / "silvasonic" / "releases" / ids[2]).is_dir()

    def test_dry_run_rollback_and_upgrade_report_exact_host_file_and_reload_actions(
        self, tmp_path: Path
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, log_file, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            unit_content="[Unit]\nDescription=Recorder v1\n",
            unit_extra={"silvasonic-v1-only.service": "[Unit]\nDescription=v1 only\n"},
            udev_content="# udev v1\n",
        )
        v2_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
            unit_content="[Unit]\nDescription=Recorder v2\n",
            unit_extra={"silvasonic-v2-only.service": "[Unit]\nDescription=v2 only\n"},
            udev_content="# udev v2\n",
        )
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(v1_tb)])[0] == 0

        # 1. Dry-run upgrade to unpacked-not-yet v2 must report exact /etc writes/removals/reloads.
        digest_before_up = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")
        up_code, up_out = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", str(v2_tb)]
        )
        assert up_code == 0
        assert _tree_digest(root) == digest_before_up
        up_actions = up_out["actions"]
        assert any(
            a.startswith("write ") and "silvasonic-v2-only.service" in a for a in up_actions
        ), up_actions
        assert any(
            a.startswith("remove ") and "silvasonic-v1-only.service" in a for a in up_actions
        ), up_actions
        assert "run systemctl daemon-reload" in up_actions
        assert "run udevadm control --reload" in up_actions
        assert any(a.startswith("run systemd-tmpfiles --create ") for a in up_actions)

        # Install v2 for real, then dry-run rollback and dry-run re-install of already-unpacked v1.
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(v2_tb)])[0] == 0
        digest_before_rb = _tree_digest(root)
        log_file.write_text("", encoding="utf-8")

        rb_code, rb_out = _run_installer(bin_dir, ["--root", str(root), "--dry-run", "rollback"])
        assert rb_code == 0
        assert _tree_digest(root) == digest_before_rb
        rb_actions = rb_out["actions"]
        assert any(
            a.startswith("write ") and "silvasonic-v1-only.service" in a for a in rb_actions
        ), rb_actions
        assert any(
            a.startswith("remove ") and "silvasonic-v2-only.service" in a for a in rb_actions
        ), rb_actions
        assert "run systemctl daemon-reload" in rb_actions
        assert "run udevadm control --reload" in rb_actions
        assert any(a.startswith("run systemd-tmpfiles --create ") for a in rb_actions)

        re_code, re_out = _run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", str(v1_tb)]
        )
        assert re_code == 0
        assert _tree_digest(root) == digest_before_rb
        re_actions = re_out["actions"]
        assert any(
            a.startswith("write ") and "silvasonic-v1-only.service" in a for a in re_actions
        ), re_actions
        assert "run systemctl daemon-reload" in re_actions

    def test_failed_upgrade_rollback_preserves_good_previous_release(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
        )
        v2_tb, v2_id = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
        )
        v3_tb, v3_id = _build_test_tarball(
            tmp_path,
            version="0.13.2",
            commit="3333333333333333333333333333333333333333",
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
            )[0]
            == 0
        )
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v2_id
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == v1_id

        # Cause v3 rolling restart check to fail.
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["fail_modes"] = {units[0]: "wrong_version"}
        state_file.write_text(json.dumps(state), encoding="utf-8")

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--check-timeout", "0.6", str(v3_tb)],
        )
        assert code == 5
        assert out["rolled_back"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v2_id
        # `previous` MUST still point to good v1, NEVER to broken v3!
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == v1_id
        assert (root / "opt" / "silvasonic" / "previous").resolve().name != v3_id

    @pytest.mark.parametrize(
        "defect",
        [
            "forbidden_kind",
            "missing_built_at",
            "empty_contracts",
            "missing_binary",
            "empty_target_os",
        ],
    )
    def test_refuses_schema_invalid_manifest_or_missing_binary_before_unpacking(
        self, tmp_path: Path, defect: str
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        before_digest = _tree_digest(root)

        commit = "9999999988888888777777776666666655555555"
        host_target = build_release.ARCH_TO_TARGET[_host_arch_token()]
        if defect == "missing_binary":
            files_map = {"deploy/native/udev/90-silvasonic-recorder.rules": b"# udev\n"}
            artifacts = [
                {
                    "path": "deploy/native/udev/90-silvasonic-recorder.rules",
                    "kind": "udev_rule",
                    "size_bytes": 7,
                    "sha256": hashlib.sha256(b"# udev\n").hexdigest(),
                    "executable": False,
                }
            ]
        else:
            payload = b"#!/bin/sh\necho ok\n"
            files_map = {"bin/silvasonic-recorder": payload}
            artifacts = [
                {
                    "path": "bin/silvasonic-recorder",
                    "kind": "polkit_rule" if defect == "forbidden_kind" else "binary",
                    "size_bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "executable": True,
                }
            ]

        manifest: dict[str, Any] = {
            "contract_version": 1,
            "version": "0.13.0",
            "commit": commit,
            "built_at": "2026-12-10T14:00:00Z",
            "target_arch": host_target,
            "target_os": "debian-13",
            "contracts": {"release-manifest": "1.0.0"},
            "artifacts": artifacts,
        }
        if defect == "missing_built_at":
            del manifest["built_at"]
        elif defect == "empty_contracts":
            manifest["contracts"] = {}
        elif defect == "empty_target_os":
            manifest["target_os"] = ""

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for name, data in (
                *files_map.items(),
                ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
        bad_tb = tmp_path / f"silvasonic-0.13.0+{commit[:8]}-linux-{_host_arch_token()}.tar.zst"
        bad_tb.write_bytes(build_release._compress_zstd(tar_buf.getvalue()))

        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code == 4
        assert out["ok"] is False
        # Nothing unpacked into /opt/silvasonic/releases/ or written anywhere under root!
        assert _tree_digest(root) == before_digest

    def test_uninstall_stops_activating_recorder_units(self, tmp_path: Path) -> None:
        root, _ = _setup_station_root(tmp_path)
        unit = "silvasonic-recorder@0869-0389-00000009.service"
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="7777777766666666555555554444444433333333",
        )
        assert _run_installer(bin_dir, ["--root", str(root), "install", str(tb)])[0] == 0

        # Place unit in systemd `activating` (auto-restart) state before uninstall.
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["units"][unit] = {"active": False, "state": "activating", "pid": 0}
        state_file.write_text(json.dumps(state), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")

        code, out = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert code == 0
        assert out["ok"] is True
        sys_calls = [c["args"] for c in _read_calls(log_file) if c["tool"] == "systemctl"]
        assert ["stop", unit] in sys_calls

    @pytest.mark.parametrize("fail_mode", ["non_dict_status", "null_timestamp", "iso_timestamp"])
    def test_malformed_fresh_status_json_triggers_clean_rollback_not_traceback(
        self, tmp_path: Path, fail_mode: str
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, state_file = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
        )
        v2_tb, _ = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )

        # Remove existing status.json so before_mtime_ns == 0 on the v2 restart check!
        status_file = root / "run" / "silvasonic" / "0869-0389-00000001" / "status.json"
        if status_file.exists():
            status_file.unlink()

        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["fail_modes"] = {units[0]: fail_mode}
        state_file.write_text(json.dumps(state), encoding="utf-8")

        code, out = _run_installer(
            bin_dir,
            ["--root", str(root), "install", "--check-timeout", "0.5", str(v2_tb)],
        )
        assert code == 5
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v1_id

    @pytest.mark.parametrize(
        ("label", "raw_status"),
        [
            ("json_array", "[]"),
            ("json_null", "null"),
            (
                "bool_contract_version",
                json.dumps(
                    {
                        "contract_version": True,
                        "instance_id": "0869-0389-00000001",
                        "timestamp": 1700000000.0,
                        "interval_s": 10.0,
                        "version": "0.13.0+11111111",
                        "recorder": {"state": "recording"},
                    }
                ),
            ),
            (
                "wrong_instance_id",
                json.dumps(
                    {
                        "contract_version": 1,
                        "instance_id": "WRONG-INSTANCE",
                        "timestamp": 1700000000.0,
                        "interval_s": 10.0,
                        "version": "0.13.0+11111111",
                        "recorder": {"state": "recording"},
                    }
                ),
            ),
            (
                "non_numeric_interval_s",
                json.dumps(
                    {
                        "contract_version": 1,
                        "instance_id": "0869-0389-00000001",
                        "timestamp": 1700000000.0,
                        "interval_s": "not-a-number",
                        "version": "0.13.0+11111111",
                        "recorder": {"state": "recording"},
                    }
                ),
            ),
        ],
    )
    def test_status_handles_invalid_status_json_via_shared_validator(
        self, tmp_path: Path, label: str, raw_status: str
    ) -> None:
        _ = label
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        status_file = root / "run" / "silvasonic" / "0869-0389-00000001" / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(raw_status, encoding="utf-8")

        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [sys.executable, str(_INSTALL_SCRIPT), "--root", str(root), "status"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["ok"] is True
        rec = out["active_recorders"][0]
        assert rec["status_version"] is None
        assert rec["state"] is None
        assert rec.get("status_error")

    def test_verify_restarted_unit_rejects_invalid_contract_interval_and_instance_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_install_c4", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        root, _ = _setup_station_root(tmp_path)
        unit = "silvasonic-recorder@0869-0389-00000001.service"
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[unit])
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        rel_id = "0.13.0+11111111"
        bin_path = root / "opt" / "silvasonic" / "releases" / rel_id / "bin" / "silvasonic-recorder"
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
        proc_dir = root / "proc" / "5001"
        proc_dir.mkdir(parents=True, exist_ok=True)
        (proc_dir / "exe").symlink_to(bin_path)

        status_file = root / "run" / "silvasonic" / "0869-0389-00000001" / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        env = inst_mod.StationEnv(data_root="/var/lib/silvasonic", runtime_path="/run/silvasonic")

        bad_docs = [
            {
                "contract_version": True,
                "instance_id": "0869-0389-00000001",
                "timestamp": time.time(),
                "interval_s": 10.0,
                "version": rel_id,
            },
            {
                "contract_version": 0,
                "instance_id": "0869-0389-00000001",
                "timestamp": time.time(),
                "interval_s": 10.0,
                "version": rel_id,
            },
            {
                "contract_version": 1,
                "instance_id": "0869-0389-00000001",
                "timestamp": time.time(),
                "interval_s": "ten",
                "version": rel_id,
            },
            {
                "contract_version": 1,
                "instance_id": "WRONG-INSTANCE",
                "timestamp": time.time(),
                "interval_s": 10.0,
                "version": rel_id,
            },
            {
                "contract_version": 1,
                "instance_id": "0869-0389-00000001",
                "timestamp": time.time(),
                "interval_s": 10.0,
                "version": rel_id,
                "recorder": {
                    "state": "stopped",
                    "reason": "crashed",
                    "start_count": 2,
                    "frames_dropped": 0,
                    "segments_promoted": 0,
                },
            },
        ]
        for bad in bad_docs:
            status_file.write_text(json.dumps(bad), encoding="utf-8")
            ok, reason = inst_mod._verify_restarted_unit(
                root,
                env,
                unit,
                rel_id,
                before_mtime_ns=0,
                before_wall_s=time.time() - 5.0,
                timeout_s=0.05,
            )
            assert ok is False, f"expected rejection for {bad}"
            assert reason != "ok"

    def test_main_outermost_json_error_boundary_on_unhandled_exception(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_install_err", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        def _boom(_args: Any) -> dict[str, Any]:
            raise RuntimeError("synthetic install crash")

        monkeypatch.setattr(inst_mod, "cmd_status", _boom)
        code = inst_mod.main(["--root", str(tmp_path), "status"])
        captured = capsys.readouterr()

        assert code == inst_mod.EXIT_ERROR
        assert "RuntimeError: synthetic install crash" in captured.err
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_type"] == "RuntimeError"
        assert "synthetic install crash" in payload["error"]
        assert payload["exit_code"] == inst_mod.EXIT_ERROR
        assert "exit codes" in inst_mod.build_parser().format_help().lower()

    def test_install_rolls_back_symlinks_and_host_files_when_apply_host_files_fails(
        self, tmp_path: Path
    ) -> None:
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        v0_tb, v0_id = _build_test_tarball(
            tmp_path,
            version="0.13.0",
            commit="1010101010101010101010101010101010101010",
            udev_content="# udev v0\n",
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path,
            version="0.13.1",
            commit="2020202020202020202020202020202020202020",
            udev_content="# udev v1\n",
        )
        v2_tb, v2_id = _build_test_tarball(
            tmp_path,
            version="0.13.2",
            commit="3030303030303030303030303030303030303030",
            udev_content="# udev v2\n",
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v0_tb)]
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )

        # Make systemd-tmpfiles fail once (when marker file exists), then succeed on rollback/retry.
        fail_once = tmp_path / "fail-tmpfiles-once"
        fail_once.write_text("1", encoding="utf-8")
        tmpfiles_tool = bin_dir / "systemd-tmpfiles"
        tmpfiles_tool.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"flag = Path({str(fail_once)!r})\n"
            "if flag.exists():\n"
            "    flag.unlink()\n"
            "    sys.stderr.write('simulated tmpfiles failure\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        tmpfiles_tool.chmod(0o755)

        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert code == 1, out
        assert out["ok"] is False
        assert out.get("rolled_back") is True
        # Symlinks and /etc/ host files must be back at v1, with previous still at v0!
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == v0_id
        udev_path = root / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules"
        assert udev_path.read_text(encoding="utf-8") == "# udev v1\n"

        # Now retrying `install v2` must perform the full upgrade and rolling restart!
        retry_code, retry_out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert retry_code == 0, retry_out
        assert retry_out["ok"] is True
        assert retry_out["already_current"] is False
        assert retry_out["restarted_units"] == units
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v2_id
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == v1_id

        _, st_out = _run_installer(bin_dir, ["--root", str(root), "status"])
        assert st_out["active_recorders"][0]["release"] == v2_id

    def test_decompress_zstd_cli_fallback_when_stdlib_zstd_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_install_zstd", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        real_import = inst_mod.importlib.import_module

        def _no_stdlib_zstd(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "compression.zstd":
                raise ImportError("simulated Python 3.13 without compression.zstd")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(inst_mod.importlib, "import_module", _no_stdlib_zstd)

        # 1. Missing zstd binary raises EXIT_PRECONDITION.
        monkeypatch.setattr(inst_mod.shutil, "which", lambda _cmd: None)
        with pytest.raises(inst_mod.InstallerError) as missing_exc:
            inst_mod._decompress_zstd(b"frame")
        assert missing_exc.value.code == inst_mod.EXIT_PRECONDITION

        # 2. Working fake zstd CLI returns decoded stdout.
        fake_zstd = tmp_path / "zstd"
        fake_zstd.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "assert sys.argv[1:] == ['-dc']\n"
            "sys.stdout.buffer.write(data.removeprefix(b'ZSTD:'))\n",
            encoding="utf-8",
        )
        fake_zstd.chmod(0o755)
        monkeypatch.setattr(inst_mod.shutil, "which", lambda _cmd: str(fake_zstd))
        assert inst_mod._decompress_zstd(b"ZSTD:tarbytes") == b"tarbytes"

        # 3. Failing zstd CLI raises EXIT_VERIFICATION.
        bad_zstd = tmp_path / "zstd-fail"
        bad_zstd.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stderr.write('bad frame\\n')\nsys.exit(1)\n",
            encoding="utf-8",
        )
        bad_zstd.chmod(0o755)
        monkeypatch.setattr(inst_mod.shutil, "which", lambda _cmd: str(bad_zstd))
        with pytest.raises(inst_mod.InstallerError) as bad_exc:
            inst_mod._decompress_zstd(b"bad")
        assert bad_exc.value.code == inst_mod.EXIT_VERIFICATION

    def test_o1_root_delegates_data_root_recorder_mkdir_and_refuses_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """O-1 / ADR-0056 P3: install never writes below data_root; delegates to tmpfiles."""
        spec = importlib.util.spec_from_file_location("silvasonic_install_o1", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        # 1. Missing <data-root>/recorder is never created by install.py (neither as root nor
        #    via ReadWritePaths=/runuser mkdir); apply_host_files delegates to systemd-tmpfiles.
        case1 = tmp_path / "case1"
        case1.mkdir()
        root1, data_root1 = _setup_station_root(case1)
        bin_dir1, log_file1, _ = _install_fake_tools(case1, root=root1)
        tarball1, rel_id1 = _build_test_tarball(
            case1, version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        code_env, _ = _run_installer(
            bin_dir1,
            [
                "--root",
                str(root1),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_env == 0
        code_inst, _ = _run_installer(bin_dir1, ["--root", str(root1), "install", str(tarball1)])
        assert code_inst == 0
        rec_dir1 = data_root1 / "recorder"
        if rec_dir1.exists():
            import shutil as _shutil

            _shutil.rmtree(rec_dir1)
        assert not rec_dir1.exists()

        env1 = inst_mod.read_station_env(root1)
        owner1 = inst_mod.resolve_data_root_owner(root1, env1.data_root)
        monkeypatch.setattr(inst_mod.os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "chown", lambda *_a, **_kw: None)
        monkeypatch.setattr(os, "fchown", lambda *_a, **_kw: None)
        monkeypatch.setenv("PATH", f"{bin_dir1}{os.pathsep}{os.environ.get('PATH', '')}")
        _forbid_root_writes_below(monkeypatch, data_root1)

        log_file1.write_text("", encoding="utf-8")
        (root1 / "etc" / "tmpfiles.d" / "silvasonic.conf").unlink()
        inst_mod.apply_host_files(root1, env1, owner1, dry_run=False, release_id_override=rel_id1)
        calls1 = [
            json.loads(line)
            for line in log_file1.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(
            c["tool"] == "systemd-tmpfiles"
            and "--create" in c["args"]
            and any(a.endswith("etc/tmpfiles.d/silvasonic.conf") for a in c["args"])
            for c in calls1
        )
        assert not any(c["tool"] == "runuser" and "-c" in c["args"] for c in calls1)
        tmpfiles_rendered = (root1 / "etc" / "tmpfiles.d" / "silvasonic.conf").read_text(
            encoding="utf-8"
        )
        assert f"d {env1.data_root}/recorder " in tmpfiles_rendered

        # 2. Symlink at <data-root>/recorder -> victim outside data_root is refused before
        #    systemd-tmpfiles runs, performing zero writes below data_root; victim untouched.
        victim = tmp_path / "victim-dir"
        victim.mkdir()
        os.chmod(victim, 0o700)
        before_victim = victim.stat()
        rec_dir1.symlink_to(victim)

        with pytest.raises(inst_mod.InstallerError) as sym_exc:
            inst_mod.apply_host_files(
                root1, env1, owner1, dry_run=False, release_id_override=rel_id1
            )
        assert "symlink" in str(sym_exc.value).lower()
        assert (victim.stat().st_mode & 0o777) == 0o700
        assert victim.stat().st_uid == before_victim.st_uid
        assert list(victim.iterdir()) == []

    def test_o2_root_refuses_non_root_writable_script_or_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-2: install.py run as root refuses if its file or directory is writable by non-root."""
        spec = importlib.util.spec_from_file_location("silvasonic_install_o2", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        root, _ = _setup_station_root(tmp_path)
        assert inst_mod.__file__ is not None
        script_path = os.path.normpath(str(Path(inst_mod.__file__).resolve()))
        script_dir = os.path.normpath(str(Path(inst_mod.__file__).resolve().parent))
        real_stat = os.stat

        def _fake_stat(overrides: dict[str, tuple[int, int]]) -> Any:
            def _inner(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                res = real_stat(p, *args, **kwargs)
                if not isinstance(p, int):
                    key = os.path.normpath(os.fspath(p))
                    if key in overrides:
                        uid, mode = overrides[key]
                        lst = list(res)
                        lst[stat.ST_UID] = uid
                        lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                        return os.stat_result(lst)
                return res

            return _inner

        # 1. Script owned by non-root (real uid 1000) while running as root -> refused (exit 3).
        with monkeypatch.context() as mp:
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            code1 = inst_mod.main(["--root", str(root), "status"])
        out1 = json.loads(capsys.readouterr().out)
        assert code1 == inst_mod.EXIT_PRECONDITION
        assert out1["ok"] is False
        assert "sudo install -d -m 0700" in out1["error"]

        # 2. Root-owned script in world-writable 01777 dir (like /tmp) -> refused (exit 3).
        with monkeypatch.context() as mp:
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            ov = {script_path: (0, 0o644), script_dir: (0, 0o1777)}
            mp.setattr(inst_mod.os, "stat", _fake_stat(ov))
            mp.setattr(inst_mod.os, "lstat", _fake_stat(ov))
            code2 = inst_mod.main(["--root", str(root), "status"])
        out2 = json.loads(capsys.readouterr().out)
        assert code2 == inst_mod.EXIT_PRECONDITION
        assert out2["ok"] is False

        # 3. Root-owned script 0644 in root-owned 0700 dir (all ancestors root-only) -> allowed.
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[])
        script_ancestors = {
            os.path.normpath(str(anc)): (0, 0o755)
            for candidate in (Path(inst_mod.__file__).absolute(), Path(inst_mod.__file__).resolve())
            for anc in candidate.parents
        }
        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            ov3 = {**script_ancestors, script_path: (0, 0o644), script_dir: (0, 0o700)}
            mp.setattr(inst_mod.os, "stat", _fake_stat(ov3))
            mp.setattr(inst_mod.os, "lstat", _fake_stat(ov3))
            code3 = inst_mod.main(["--root", str(root), "status"])
        out3 = json.loads(capsys.readouterr().out)
        assert code3 == 0, out3
        assert out3["ok"] is True

    def test_o4_rerun_after_interrupted_rolling_restart_converges_and_restarts_lagging_units(
        self, tmp_path: Path
    ) -> None:
        """O-4 (repro r2): re-running install after a killed rolling restart converges all units."""
        import signal as _signal

        root, _ = _setup_station_root(tmp_path)
        units = [
            "silvasonic-recorder@0869-0389-00000001.service",
            "silvasonic-recorder@0869-0389-00000002.service",
        ]
        bin_dir, _log_file, _state_file = _install_fake_tools(
            tmp_path, root=root, active_units=units
        )
        code_env, _ = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_env == 0
        v1_tb, v1_id = _build_test_tarball(
            tmp_path, version="0.13.0", commit="4444444444444444444444444444444444444444"
        )
        code1, _ = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
        )
        assert code1 == 0
        v2_tb, v2_id = _build_test_tarball(
            tmp_path, version="0.13.1", commit="5555555555555555555555555555555555555555"
        )

        # Hang `systemctl restart` for Recorder units in a separate bin dir to simulate
        # an SSH drop / kill mid-rolling-restart without mutating `bin_dir/systemctl` in
        # place. `_run_tool` spawns `systemctl` with `start_new_session=True`, so
        # `os.killpg(proc.pid, ...)` does not reach a child still starting up; keeping
        # `bin_dir/systemctl` untouched and waiting on a PID file prevents a raced child
        # from executing the real `systemctl restart` after `proc` is killed and avoids
        # leaving a sleeping orphan behind.
        real = bin_dir / "systemctl"
        hang_bin_dir = tmp_path / "hang-bin"
        hang_bin_dir.mkdir()
        restart_pid_file = tmp_path / "hang-restart.pid"
        hang_systemctl = hang_bin_dir / "systemctl"
        hang_systemctl.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "if (\n"
            "    len(sys.argv) > 2\n"
            "    and sys.argv[1] == 'restart'\n"
            "    and sys.argv[2].startswith('silvasonic-recorder@')\n"
            "):\n"
            f"    pid_path = Path({str(restart_pid_file)!r})\n"
            "    tmp_path = pid_path.with_suffix('.tmp')\n"
            "    tmp_path.write_text(str(os.getpid()), encoding='utf-8')\n"
            "    os.replace(tmp_path, pid_path)\n"
            "    time.sleep(60)\n"
            "    sys.exit(1)\n"
            f"os.execv({str(real)!r}, [{str(real)!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        hang_systemctl.chmod(0o755)
        env = {
            **os.environ,
            "PATH": (
                f"{hang_bin_dir}{os.pathsep}{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            ),
        }
        proc_out = tmp_path / "interrupted-install.out"
        with proc_out.open("wb") as out_fh:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(_INSTALL_SCRIPT),
                    "--root",
                    str(root),
                    "install",
                    "--check-timeout",
                    "3",
                    str(v2_tb),
                ],
                env=env,
                stdout=out_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                cur_link = root / "opt" / "silvasonic" / "current"
                if (
                    cur_link.is_symlink()
                    and cur_link.resolve().name == v2_id
                    and restart_pid_file.is_file()
                ):
                    break
                time.sleep(0.05)
            assert restart_pid_file.is_file(), (
                "interrupted install never reached systemctl restart; "
                f"rc={proc.poll()} output={proc_out.read_text(encoding='utf-8', errors='replace')}"
            )
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, _signal.SIGKILL)
            proc.wait()
            if restart_pid_file.is_file():
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.kill(int(restart_pid_file.read_text(encoding="utf-8")), _signal.SIGKILL)

        # Re-run the same install against the normal systemctl: must restart both v1 units!
        code_rerun, out_rerun = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert code_rerun == 0, out_rerun
        assert out_rerun["ok"] is True
        assert out_rerun["already_current"] is False
        assert out_rerun["changed"] is True
        assert out_rerun["restarted_units"] == units

        _, st = _run_installer(bin_dir, ["--root", str(root), "status"])
        assert st["current"] == v2_id
        assert {r["release"] for r in st["active_recorders"]} == {v2_id}

        # Third run (now converged): already_current=True, restarted_units=[], changed=False.
        code_third, out_third = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert code_third == 0, out_third
        assert out_third["already_current"] is True
        assert out_third["changed"] is False
        assert out_third["restarted_units"] == []

        # Also verify: if unit 1 has stale/wrong status.json version while exe is v2,
        # install restarts ONLY unit 1.
        st1 = root / "run" / "silvasonic" / "0869-0389-00000001" / "status.json"
        doc1 = json.loads(st1.read_text(encoding="utf-8"))
        doc1["version"] = v1_id
        st1.write_text(json.dumps(doc1), encoding="utf-8")
        code_partial, out_partial = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert code_partial == 0, out_partial
        assert out_partial["already_current"] is False
        assert out_partial["restarted_units"] == [units[0]]

    def test_o5_same_release_id_different_manifest_refused_before_unpack(
        self, tmp_path: Path
    ) -> None:
        """O-5 (repro r3): conflicting manifest for an installed release_id is refused untouched."""
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        code_env, _ = _run_installer(
            bin_dir,
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ],
        )
        assert code_env == 0

        commit = "6666666666666666666666666666666666666666"
        good_tb, rel_id = _build_test_tarball(tmp_path / "good", version="0.13.0", commit=commit)
        code1, _ = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(good_tb)]
        )
        assert code1 == 0
        running_bin = (
            root / "opt" / "silvasonic" / "releases" / rel_id / "bin" / "silvasonic-recorder"
        )
        installed_manifest_sha = hashlib.sha256(
            (root / "opt" / "silvasonic" / "releases" / rel_id / "manifest.json").read_bytes()
        ).hexdigest()
        good_bytes = running_bin.read_bytes()
        digest_before = _tree_digest(root)

        # Build a second tarball carrying the same release_id but a different binary & manifest.
        bad_tb, bad_id = _build_test_tarball(
            tmp_path / "other",
            version="0.13.0",
            commit=commit,
            binary_exit_code=1,
            binary_stderr="error while loading shared libraries: libFLAC.so.14",
        )
        assert bad_id == rel_id
        # Read incoming manifest SHA-256 from the bad tarball.
        import compression.zstd as _zstd

        with tarfile.open(
            fileobj=io.BytesIO(_zstd.decompress(bad_tb.read_bytes())), mode="r:"
        ) as tf:
            mf_member = tf.getmember("manifest.json")
            mf_file = tf.extractfile(mf_member)
            assert mf_file is not None
            incoming_manifest_sha = hashlib.sha256(mf_file.read()).hexdigest()
        assert incoming_manifest_sha != installed_manifest_sha

        code2, out2 = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code2 == 4
        assert out2["ok"] is False
        assert installed_manifest_sha in out2["error"]
        assert incoming_manifest_sha in out2["error"]
        # Running release binary and entire station tree remain byte-identical!
        assert (root / "opt" / "silvasonic" / "current").resolve().name == rel_id
        assert running_bin.read_bytes() == good_bytes
        assert _tree_digest(root) == digest_before

        # Also refused when the conflicting release_id is `previous` after upgrading to v2.
        v2_tb, v2_id = _build_test_tarball(
            tmp_path / "v2", version="0.13.1", commit="7777777777777777777777777777777777777777"
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
            )[0]
            == 0
        )
        assert (root / "opt" / "silvasonic" / "previous").resolve().name == rel_id
        digest_after_v2 = _tree_digest(root)
        code3, out3 = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code3 == 4
        assert installed_manifest_sha in out3["error"]
        assert incoming_manifest_sha in out3["error"]
        assert running_bin.read_bytes() == good_bytes
        assert _tree_digest(root) == digest_after_v2
        assert (root / "opt" / "silvasonic" / "current").resolve().name == v2_id

    def test_f1_failed_apply_removes_added_v2_file_reloads_and_cleans_fresh_install(
        self, tmp_path: Path
    ) -> None:
        """F-1: Failed apply_host_files leaves no orphaned /etc files on upgrade or fresh run."""
        # Case 1a: Upgrade v1 -> v2 adding a new unit file with byte-identical shared files.
        c1 = tmp_path / "upgrade"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        bin_dir1, log1, _ = _install_fake_tools(c1, root=root1)
        assert (
            _run_installer(
                bin_dir1,
                [
                    "--root",
                    str(root1),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, v1_id = _build_test_tarball(
            c1 / "v1", version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        v2_tb, _v2_id = _build_test_tarball(
            c1 / "v2",
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
            unit_extra={
                "silvasonic-v2-new.service": "[Unit]\nDescription=New v2 service\n",
            },
        )
        assert _run_installer(bin_dir1, ["--root", str(root1), "install", str(v1_tb)])[0] == 0

        # Fail systemd-tmpfiles once during v2 install, then succeed during rollback.
        fail_once = c1 / "fail-tmpfiles"
        fail_once.write_text("1", encoding="utf-8")
        tf_tool = bin_dir1 / "systemd-tmpfiles"
        tf_tool.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"with Path({str(log1)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'systemd-tmpfiles', 'args': sys.argv[1:]}) + '\\n')\n"
            f"flag = Path({str(fail_once)!r})\n"
            "if flag.exists():\n"
            "    flag.unlink()\n"
            "    sys.stderr.write('simulated tmpfiles failure\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        tf_tool.chmod(0o755)
        log1.write_text("", encoding="utf-8")

        code_up, out_up = _run_installer(bin_dir1, ["--root", str(root1), "install", str(v2_tb)])
        assert code_up == 1, out_up
        assert out_up.get("rolled_back") is True
        assert (root1 / "opt" / "silvasonic" / "current").resolve().name == v1_id
        # Newly added v2 host file must be removed on rollback!
        assert not (root1 / "etc" / "systemd" / "system" / "silvasonic-v2-new.service").exists()
        # Both systemd daemon-reload and udevadm control --reload ran AGAIN during rollback!
        calls = [json.loads(line) for line in log1.read_text(encoding="utf-8").splitlines() if line]
        daemon_reloads = [
            c for c in calls if c["tool"] == "systemctl" and c["args"] == ["daemon-reload"]
        ]
        udev_reloads = [
            c for c in calls if c["tool"] == "udevadm" and c["args"] == ["control", "--reload"]
        ]
        assert len(daemon_reloads) >= 2
        assert len(udev_reloads) >= 2

        # Case 1b: Fresh install failing at systemd-tmpfiles leaves zero /etc host files behind.
        c2 = tmp_path / "fresh"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        bin_dir2, _, _ = _install_fake_tools(c2, root=root2)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_fresh, _ = _build_test_tarball(
            c2 / "v1", version="0.13.0", commit="3333333333333333333333333333333333333333"
        )
        tf2 = bin_dir2 / "systemd-tmpfiles"
        tf2.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('tmpfiles failed\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        tf2.chmod(0o755)
        code_fr, out_fr = _run_installer(bin_dir2, ["--root", str(root2), "install", str(v1_fresh)])
        assert code_fr == 1, out_fr
        assert not (root2 / "opt" / "silvasonic" / "current").exists()
        assert not (root2 / "etc" / "systemd" / "system" / "silvasonic-recorder@.service").exists()
        assert not (root2 / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules").exists()
        assert not (root2 / "etc" / "tmpfiles.d" / "silvasonic.conf").exists()

    def test_f2_rollback_is_converging_idempotent_and_retries_cleanly(self, tmp_path: Path) -> None:
        """F-2: rollback leaves previous intact, converges idempotently, and retries safely."""
        # Case 2a: Repeated rollback twice stays on v1 with changed=False and never rolls forward.
        c1 = tmp_path / "repeat"
        c1.mkdir()
        root1, _ = _setup_station_root(c1)
        units1 = [
            "silvasonic-recorder@0869-0389-00000001.service",
            "silvasonic-recorder@0869-0389-00000002.service",
        ]
        bin_dir1, _, _ = _install_fake_tools(c1, root=root1, active_units=units1)
        assert (
            _run_installer(
                bin_dir1,
                [
                    "--root",
                    str(root1),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, v1_id = _build_test_tarball(
            c1 / "v1", version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        v2_tb, v2_id = _build_test_tarball(
            c1 / "v2", version="0.13.1", commit="2222222222222222222222222222222222222222"
        )
        assert (
            _run_installer(
                bin_dir1, ["--root", str(root1), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir1, ["--root", str(root1), "install", "--check-timeout", "3", str(v2_tb)]
            )[0]
            == 0
        )

        rb1_code, rb1_out = _run_installer(
            bin_dir1, ["--root", str(root1), "rollback", "--check-timeout", "3"]
        )
        assert rb1_code == 0, rb1_out
        assert rb1_out["current"] == v1_id
        assert rb1_out["changed"] is True
        assert rb1_out["restarted_units"] == units1
        assert (root1 / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert (root1 / "opt" / "silvasonic" / "previous").resolve().name == v1_id

        # Second rollback: converging no-op, stays on v1, changed=False, restarted_units=[].
        rb2_code, rb2_out = _run_installer(
            bin_dir1, ["--root", str(root1), "rollback", "--check-timeout", "3"]
        )
        assert rb2_code == 0, rb2_out
        assert rb2_out["current"] == v1_id
        assert rb2_out["changed"] is False
        assert rb2_out["restarted_units"] == []
        assert (root1 / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert (root1 / "opt" / "silvasonic" / "previous").resolve().name == v1_id

        # Case 2b: Transient systemd-tmpfiles failure during first rollback; retry converges on v1.
        c2 = tmp_path / "retry"
        c2.mkdir()
        root2, _ = _setup_station_root(c2)
        units2 = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir2, _, _ = _install_fake_tools(c2, root=root2, active_units=units2)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb2, v1_id2 = _build_test_tarball(
            c2 / "v1",
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            udev_content="# udev v1\n",
        )
        v2_tb2, _v2_id2 = _build_test_tarball(
            c2 / "v2",
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
            udev_content="# udev v2\n",
        )
        assert (
            _run_installer(
                bin_dir2, ["--root", str(root2), "install", "--check-timeout", "3", str(v1_tb2)]
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir2, ["--root", str(root2), "install", "--check-timeout", "3", str(v2_tb2)]
            )[0]
            == 0
        )

        fail_flag = c2 / "fail-tmpfiles-once"
        fail_flag.write_text("1", encoding="utf-8")
        tf2 = bin_dir2 / "systemd-tmpfiles"
        tf2.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"flag = Path({str(fail_flag)!r})\n"
            "if flag.exists():\n"
            "    flag.unlink()\n"
            "    sys.stderr.write('transient tmpfiles failure\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        tf2.chmod(0o755)

        rb_fail_code, _ = _run_installer(
            bin_dir2, ["--root", str(root2), "rollback", "--check-timeout", "3"]
        )
        assert rb_fail_code == 1
        assert (root2 / "opt" / "silvasonic" / "previous").resolve().name == v1_id2

        # Retry rollback: completes on v1 (never switches back forward to v2!).
        rb_retry_code, rb_retry_out = _run_installer(
            bin_dir2, ["--root", str(root2), "rollback", "--check-timeout", "3"]
        )
        assert rb_retry_code == 0, rb_retry_out
        assert rb_retry_out["current"] == v1_id2
        assert rb_retry_out["restarted_units"] == units2
        assert (root2 / "opt" / "silvasonic" / "current").resolve().name == v1_id2
        _, st2 = _run_installer(bin_dir2, ["--root", str(root2), "status"])
        assert st2["active_recorders"][0]["release"] == v1_id2
        assert v2_id != v1_id

    def test_o8_failed_systemctl_list_units_errors_on_install_and_uninstall_removes_nothing(
        self, tmp_path: Path
    ) -> None:
        """O-8: Failed systemctl list-units is an error, never []; uninstall removes nothing."""
        root, _ = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, _ = _build_test_tarball(
            tmp_path / "v1", version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        v2_tb, _ = _build_test_tarball(
            tmp_path / "v2", version="0.13.1", commit="2222222222222222222222222222222222222222"
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )

        # Wrap systemctl so list-units always exits 1.
        real = bin_dir / "systemctl"
        real_copy = bin_dir / "systemctl.real"
        real.rename(real_copy)
        real.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'list-units':\n"
            "    sys.stderr.write('Failed to connect to bus: Connection refused\\n')\n"
            "    sys.exit(1)\n"
            f"os.execv({str(real_copy)!r}, [{str(real_copy)!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        real.chmod(0o755)

        # 1. Re-running install of current release must NOT report ok.
        c_cur, out_cur = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
        )
        assert c_cur != 0, out_cur
        assert out_cur["ok"] is False
        assert "list-units" in out_cur["error"]

        # 2. uninstall must fail AND remove zero host files under /etc.
        etc_before = _tree_digest(root / "etc")
        managed_state = root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json"
        assert managed_state.is_file()
        c_un, out_un = _run_installer(bin_dir, ["--root", str(root), "uninstall"])
        assert c_un != 0, out_un
        assert out_un["ok"] is False
        assert "list-units" in out_un["error"]
        assert _tree_digest(root / "etc") == etc_before
        assert managed_state.is_file()

        # 3. Upgrading to v2 must also NOT report ok when list-units fails.
        c_up, out_up = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert c_up != 0, out_up
        assert out_up["ok"] is False
        assert "list-units" in out_up["error"]

    def test_o9_wrong_sha256_same_size_refused_before_writing(self, tmp_path: Path) -> None:
        """O-9: Wrong SHA-256 with identical byte size is refused (exit 4) before any write."""
        import compression.zstd as _zstd

        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[])
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        good_tb, _ = _build_test_tarball(
            tmp_path / "good", version="0.13.0", commit="9999999999999999999999999999999999999999"
        )
        # Re-pack with one byte flipped in the udev rule while keeping identical size_bytes.
        tar_buf = io.BytesIO()
        with (
            tarfile.open(
                fileobj=io.BytesIO(_zstd.decompress(good_tb.read_bytes())), mode="r:"
            ) as src_tf,
            tarfile.open(fileobj=tar_buf, mode="w:") as dst_tf,
        ):
            for member in src_tf.getmembers():
                fh = src_tf.extractfile(member)
                assert fh is not None
                data = fh.read()
                if member.name.endswith(".rules"):
                    flipped = bytes([data[0] ^ 0x01]) + data[1:]
                    assert len(flipped) == len(data)
                    data = flipped
                info = tarfile.TarInfo(member.name)
                info.size = len(data)
                info.mode = member.mode
                dst_tf.addfile(info, io.BytesIO(data))
        tampered_tb = tmp_path / "tampered-sha.tar.zst"
        tampered_tb.write_bytes(_zstd.compress(tar_buf.getvalue()))

        digest_before = _tree_digest(root)
        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(tampered_tb)])
        assert code == 4, out
        assert out["ok"] is False
        assert "sha256" in out["error"].lower()
        assert _tree_digest(root) == digest_before

    @pytest.mark.parametrize(
        ("kind", "expected_msg"),
        [
            ("symlink", "non-regular"),
            ("hardlink", "non-regular"),
            ("device", "non-regular"),
            ("absolute", "unsafe member path"),
            ("dotdot", "unsafe member path"),
        ],
    )
    def test_o9_unsafe_tar_members_refused_before_writing(
        self, tmp_path: Path, kind: str, expected_msg: str
    ) -> None:
        """O-9: Tarballs with symlinks, hardlinks, device nodes, /abs, or .. fail before writes."""
        import compression.zstd as _zstd

        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[])
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        good_tb, _ = _build_test_tarball(
            tmp_path / "base", version="0.13.0", commit="8888888888888888888888888888888888888888"
        )
        entries: dict[str, tuple[int, bytes]] = {}
        with tarfile.open(
            fileobj=io.BytesIO(_zstd.decompress(good_tb.read_bytes())), mode="r:"
        ) as src_tf:
            for member in src_tf.getmembers():
                fh = src_tf.extractfile(member)
                assert fh is not None
                entries[member.name] = (member.mode, fh.read())

        manifest = json.loads(entries["manifest.json"][1].decode("utf-8"))
        evil_bytes = b"evil-payload\n"
        extra_tar_members: list[tuple[tarfile.TarInfo, bytes | None]] = []

        if kind == "symlink":
            ti = tarfile.TarInfo("deploy/native/evil-link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            extra_tar_members.append((ti, None))
        elif kind == "hardlink":
            target_bytes = entries["bin/silvasonic-recorder"][1]
            ti = tarfile.TarInfo("deploy/native/evil-hardlink")
            ti.type = tarfile.LNKTYPE
            ti.linkname = "bin/silvasonic-recorder"
            extra_tar_members.append((ti, None))
            manifest["artifacts"].append(
                {
                    "path": "deploy/native/evil-hardlink",
                    "kind": "other",
                    "size_bytes": len(target_bytes),
                    "sha256": hashlib.sha256(target_bytes).hexdigest(),
                    "executable": False,
                }
            )
        elif kind == "device":
            ti = tarfile.TarInfo("deploy/native/evil-null")
            ti.type = tarfile.CHRTYPE
            ti.devmajor = 1
            ti.devminor = 3
            extra_tar_members.append((ti, None))
        elif kind == "absolute":
            evil_abs = str(tmp_path / "escaped-abs.txt")
            ti = tarfile.TarInfo(evil_abs)
            ti.size = len(evil_bytes)
            ti.mode = 0o644
            extra_tar_members.append((ti, evil_bytes))
            manifest["artifacts"].append(
                {
                    "path": evil_abs,
                    "kind": "other",
                    "size_bytes": len(evil_bytes),
                    "sha256": hashlib.sha256(evil_bytes).hexdigest(),
                    "executable": False,
                }
            )
        elif kind == "dotdot":
            evil_rel = "../escaped-dotdot.txt"
            ti = tarfile.TarInfo(evil_rel)
            ti.size = len(evil_bytes)
            ti.mode = 0o644
            extra_tar_members.append((ti, evil_bytes))
            manifest["artifacts"].append(
                {
                    "path": evil_rel,
                    "kind": "other",
                    "size_bytes": len(evil_bytes),
                    "sha256": hashlib.sha256(evil_bytes).hexdigest(),
                    "executable": False,
                }
            )

        entries["manifest.json"] = (0o644, json.dumps(manifest, indent=2).encode("utf-8"))
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:") as dst_tf:
            for name, (mode, payload) in entries.items():
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = mode
                dst_tf.addfile(info, io.BytesIO(payload))
            for ti, payload in extra_tar_members:
                dst_tf.addfile(ti, io.BytesIO(payload) if payload is not None else None)

        bad_tb = tmp_path / f"unsafe-{kind}.tar.zst"
        bad_tb.write_bytes(_zstd.compress(tar_buf.getvalue()))

        digest_before = _tree_digest(root)
        code, out = _run_installer(bin_dir, ["--root", str(root), "install", str(bad_tb)])
        assert code == 4, out
        assert out["ok"] is False
        assert expected_msg in out["error"].lower(), out
        assert _tree_digest(root) == digest_before
        assert not (tmp_path / "escaped-abs.txt").exists()
        assert not (root / "opt" / "silvasonic" / "releases" / "escaped-dotdot.txt").exists()

    def test_o10_exclusive_lock_blocks_concurrent_install_rollback_prune_and_uninstall(
        self, tmp_path: Path
    ) -> None:
        """O-10: install/rollback/prune/uninstall hold exclusive lock; contender exits 3 + PID."""
        root, data_root = _setup_station_root(tmp_path)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=units)
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, _ = _build_test_tarball(
            tmp_path / "v1", version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        v2_tb, _ = _build_test_tarball(
            tmp_path / "v2", version="0.13.1", commit="2222222222222222222222222222222222222222"
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )

        # Make systemctl restart pause inside the first install until released.
        pause_marker = tmp_path / "in-restart"
        release_marker = tmp_path / "release-restart"
        real = bin_dir / "systemctl"
        real_copy = bin_dir / "systemctl.real"
        real.rename(real_copy)
        real.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'restart':\n"
            f"    Path({str(pause_marker)!r}).write_text('1', encoding='utf-8')\n"
            f"    while not Path({str(release_marker)!r}).exists():\n"
            "        time.sleep(0.05)\n"
            f"os.execv({str(real_copy)!r}, [{str(real_copy)!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        real.chmod(0o755)

        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        holder = subprocess.Popen(
            [
                sys.executable,
                str(_INSTALL_SCRIPT),
                "--root",
                str(root),
                "install",
                "--check-timeout",
                "3",
                str(v2_tb),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not pause_marker.exists():
                time.sleep(0.05)
            assert pause_marker.exists(), "first install did not reach restart step"

            lock_file = root / "run" / "silvasonic-install.lock"
            assert lock_file.is_file(), "lock file missing outside data root"
            assert not lock_file.resolve().is_relative_to(data_root.resolve())
            assert str(holder.pid) in lock_file.read_text(encoding="utf-8")

            for subcmd in (
                ["install", "--check-timeout", "3", str(v2_tb)],
                ["rollback", "--check-timeout", "3"],
                ["prune", "--keep", "1"],
                ["uninstall"],
            ):
                code, out = _run_installer(bin_dir, ["--root", str(root), *subcmd])
                assert code == 3, f"{subcmd} expected EXIT_PRECONDITION (3), got {code}: {out}"
                assert out["ok"] is False
                assert str(holder.pid) in out["error"], f"{subcmd} error missing PID: {out}"
        finally:
            release_marker.write_text("go", encoding="utf-8")
            holder_out, holder_err = holder.communicate(timeout=15)
        assert holder.returncode == 0, f"holder failed: {holder_out}\n{holder_err}"

        # After holder exits, the lock is released and a subsequent prune succeeds.
        code_after, out_after = _run_installer(
            bin_dir, ["--root", str(root), "prune", "--keep", "1"]
        )
        assert code_after == 0, out_after
        assert out_after["ok"] is True

    def test_review_f3_convergence_rollback_leaves_untouched_unit_on_previous_alone(
        self, tmp_path: Path
    ) -> None:
        """Review F-3: Convergence rollback restarts only non-previous/attempted units, not mic3."""
        root, _ = _setup_station_root(tmp_path)
        mic1 = "silvasonic-recorder@0869-0389-00000001.service"
        mic2 = "silvasonic-recorder@0869-0389-00000002.service"
        mic3 = "silvasonic-recorder@0869-0389-00000003.service"
        units = [mic1, mic2, mic3]
        bin_dir, log_file, state_file = _install_fake_tools(tmp_path, root=root, active_units=units)
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, v1_id = _build_test_tarball(
            tmp_path / "v1", version="0.13.0", commit="1111111111111111111111111111111111111111"
        )
        v2_tb, v2_id = _build_test_tarball(
            tmp_path / "v2", version="0.13.1", commit="2222222222222222222222222222222222222222"
        )
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )
        # First install v2 cleanly to get v2 unpacked and mic1 on v2, then revert mic2 & mic3
        # to simulate an interrupted rolling restart where mic1 is on v2 and mic2/mic3 are on v1.
        assert (
            _run_installer(
                bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
            )[0]
            == 0
        )
        state = json.loads(state_file.read_text(encoding="utf-8"))
        v1_bin = root / "opt" / "silvasonic" / "releases" / v1_id / "bin" / "silvasonic-recorder"
        for lagging in (mic2, mic3):
            inst = lagging.removeprefix("silvasonic-recorder@").removesuffix(".service")
            pid = state["units"][lagging]["pid"]
            exe_link = root / "proc" / str(pid) / "exe"
            exe_link.unlink()
            exe_link.symlink_to(v1_bin)
            st_file = root / "run" / "silvasonic" / inst / "status.json"
            doc = json.loads(st_file.read_text(encoding="utf-8"))
            doc["version"] = v1_id
            st_file.write_text(json.dumps(doc), encoding="utf-8")

        # Make mic2 fail its post-restart verification when restarted onto v2 (succeed on v1).
        real_sc = bin_dir / "systemctl"
        real_sc_copy = bin_dir / "systemctl.real"
        real_sc.rename(real_sc_copy)
        real_sc.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"root = Path({str(root)!r})\n"
            f"mic2 = {mic2!r}\n"
            f"v2_id = {v2_id!r}\n"
            f"proc = subprocess.run([{str(real_sc_copy)!r}, *sys.argv[1:]], check=False)\n"
            "if len(sys.argv) >= 3 and sys.argv[1] == 'restart' and sys.argv[2] == mic2:\n"
            "    cur = (root / 'opt' / 'silvasonic' / 'current').resolve().name\n"
            "    if cur == v2_id:\n"
            "        st = root / 'run' / 'silvasonic' / '0869-0389-00000002' / 'status.json'\n"
            "        d = json.loads(st.read_text(encoding='utf-8'))\n"
            "        d['version'] = 'broken-v2-mismatch'\n"
            "        st.write_text(json.dumps(d), encoding='utf-8')\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        real_sc.chmod(0o755)

        log_file.write_text("", encoding="utf-8")
        code, out = _run_installer(
            bin_dir, ["--root", str(root), "install", "--check-timeout", "0.6", str(v2_tb)]
        )
        assert code == 5, out
        assert out["ok"] is False
        assert out["failed_unit"] == mic2
        assert out["rolled_back"] is True

        restarts = [
            c["args"][1]
            for c in _read_calls(log_file)
            if c["tool"] == "systemctl" and len(c["args"]) >= 2 and c["args"][0] == "restart"
        ]
        assert mic1 in restarts, restarts
        assert mic2 in restarts, restarts
        assert mic3 not in restarts, f"untouched mic3 on previous was restarted: {restarts}"
        _, st = _run_installer(bin_dir, ["--root", str(root), "status"])
        assert st["current"] == v1_id
        assert {r["release"] for r in st["active_recorders"]} == {v1_id}

    def test_review_f5_parent_dirs_are_0755_under_restrictive_umask(self, tmp_path: Path) -> None:
        """Review F-5: init-env and install enforce 0755 on parent dirs even under umask 0077."""
        fresh_dir = tmp_path / "fresh"
        fresh_dir.mkdir()
        root, _ = _setup_station_root(fresh_dir)
        bin_dir, _, _ = _install_fake_tools(fresh_dir, root=root)
        tarball, release_id = _build_test_tarball(
            tmp_path / "pkg",
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
        )
        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}

        def _run_with_umask077(argv: list[str]) -> tuple[int, dict[str, Any]]:
            proc = subprocess.run(
                [sys.executable, str(_INSTALL_SCRIPT), *argv],
                capture_output=True,
                text=True,
                env=env,
                umask=0o077,
                check=False,
            )
            raw = proc.stdout.strip() or proc.stderr.strip()
            return proc.returncode, json.loads(raw)

        c_env, out_env = _run_with_umask077(
            [
                "--root",
                str(root),
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ]
        )
        assert c_env == 0, out_env

        c_inst, out_inst = _run_with_umask077(
            ["--root", str(root), "install", "--check-timeout", "3", str(tarball)]
        )
        assert c_inst == 0, out_inst

        for rel_dir in (
            "etc/silvasonic",
            "opt/silvasonic",
            "opt/silvasonic/releases",
            f"opt/silvasonic/releases/{release_id}",
            "etc/systemd/system/silvasonic-recorder@.service.d",
            "etc/udev/rules.d",
            "etc/tmpfiles.d",
        ):
            target_dir = root / rel_dir
            assert target_dir.is_dir(), f"missing {rel_dir}"
            mode = target_dir.stat().st_mode & 0o777
            assert mode == 0o755, f"{rel_dir} has mode {oct(mode)}, expected 0o755"

        assert ((root / "etc" / "silvasonic" / "station.env").stat().st_mode & 0o777) == 0o640

    def test_r6_f1_rollback_retry_reruns_pending_reloads_after_reload_failure(
        self, tmp_path: Path
    ) -> None:
        """Review-6 F-1: retry after a failed reload re-runs daemon-reload/udev/tmpfiles."""

        def _setup_v2_station(sub: Path) -> tuple[Path, Path, Path, str, list[str]]:
            sub.mkdir()
            root, _ = _setup_station_root(sub)
            units = ["silvasonic-recorder@0869-0389-00000001.service"]
            bin_dir, log_file, _ = _install_fake_tools(sub, root=root, active_units=units)
            assert (
                _run_installer(
                    bin_dir,
                    [
                        "--root",
                        str(root),
                        "init-env",
                        "--data-root",
                        "/var/lib/silvasonic",
                        "--runtime-path",
                        "/run/silvasonic",
                    ],
                )[0]
                == 0
            )
            v1_tb, v1_id = _build_test_tarball(
                sub / "v1",
                version="0.13.0",
                commit="1111111111111111111111111111111111111111",
                udev_content="# udev v1\n",
            )
            v2_tb, _ = _build_test_tarball(
                sub / "v2",
                version="0.13.1",
                commit="2222222222222222222222222222222222222222",
                udev_content="# udev v2\n",
            )
            assert (
                _run_installer(
                    bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v1_tb)]
                )[0]
                == 0
            )
            assert (
                _run_installer(
                    bin_dir, ["--root", str(root), "install", "--check-timeout", "3", str(v2_tb)]
                )[0]
                == 0
            )
            return root, bin_dir, log_file, v1_id, units

        # 1. Permanently failing systemd-tmpfiles must keep failing on retry (never exit 0).
        root1, bin_dir1, log1, _, _ = _setup_v2_station(tmp_path / "fail-always")
        tf_always = bin_dir1 / "systemd-tmpfiles"
        tf_always.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"with Path({str(log1)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'systemd-tmpfiles', 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.stderr.write('persistent tmpfiles failure\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        tf_always.chmod(0o755)
        log1.write_text("", encoding="utf-8")

        rc1, _ = _run_installer(
            bin_dir1, ["--root", str(root1), "rollback", "--check-timeout", "3"]
        )
        assert rc1 == 1
        tf_calls_after_1 = [c for c in _read_calls(log1) if c["tool"] == "systemd-tmpfiles"]
        assert len(tf_calls_after_1) == 1

        rc2, out2 = _run_installer(
            bin_dir1, ["--root", str(root1), "rollback", "--check-timeout", "3"]
        )
        assert rc2 == 1, f"retry skipped failing systemd-tmpfiles and exited {rc2}: {out2}"
        tf_calls_after_2 = [c for c in _read_calls(log1) if c["tool"] == "systemd-tmpfiles"]
        assert len(tf_calls_after_2) == 2

        # 2. Fail-once systemd-tmpfiles: retry runs all 3 reloads BEFORE restart; 3rd run is no-op.
        root2, bin_dir2, log2, v1_id2, units2 = _setup_v2_station(tmp_path / "fail-once-tmpfiles")
        flag2 = tmp_path / "fail-once-tmpfiles" / "fail-once"
        flag2.write_text("1", encoding="utf-8")
        tf_once = bin_dir2 / "systemd-tmpfiles"
        tf_once.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"with Path({str(log2)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'tool': 'systemd-tmpfiles', 'args': sys.argv[1:]}) + '\\n')\n"
            f"flag = Path({str(flag2)!r})\n"
            "if flag.exists():\n"
            "    flag.unlink()\n"
            "    sys.stderr.write('transient tmpfiles failure\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        tf_once.chmod(0o755)
        log2.write_text("", encoding="utf-8")

        rc_a, _ = _run_installer(
            bin_dir2, ["--root", str(root2), "rollback", "--check-timeout", "3"]
        )
        assert rc_a == 1
        log2.write_text("", encoding="utf-8")

        rc_b, out_b = _run_installer(
            bin_dir2, ["--root", str(root2), "rollback", "--check-timeout", "3"]
        )
        assert rc_b == 0, out_b
        assert out_b["current"] == v1_id2
        assert out_b["restarted_units"] == units2
        retry_calls = _read_calls(log2)
        reload_idx = next(
            (
                i
                for i, c in enumerate(retry_calls)
                if c["tool"] == "systemctl" and c["args"] == ["daemon-reload"]
            ),
            None,
        )
        udev_idx = next(
            (
                i
                for i, c in enumerate(retry_calls)
                if c["tool"] == "udevadm" and c["args"] == ["control", "--reload"]
            ),
            None,
        )
        tf_idx = next(
            (i for i, c in enumerate(retry_calls) if c["tool"] == "systemd-tmpfiles"), None
        )
        restart_idx = next(
            (
                i
                for i, c in enumerate(retry_calls)
                if c["tool"] == "systemctl" and c["args"][:1] == ["restart"]
            ),
            None,
        )
        assert reload_idx is not None, f"daemon-reload missing on retry: {retry_calls}"
        assert udev_idx is not None, f"udevadm reload missing on retry: {retry_calls}"
        assert tf_idx is not None, f"systemd-tmpfiles missing on retry: {retry_calls}"
        assert restart_idx is not None and reload_idx < udev_idx < tf_idx < restart_idx

        # Converged 3rd rollback skips reloads and reports changed=False.
        log2.write_text("", encoding="utf-8")
        rc_c, out_c = _run_installer(
            bin_dir2, ["--root", str(root2), "rollback", "--check-timeout", "3"]
        )
        assert rc_c == 0, out_c
        assert out_c["changed"] is False
        assert not [c for c in _read_calls(log2) if c["tool"] == "systemd-tmpfiles"]

        # 3. Fail-once systemctl daemon-reload: retry re-runs daemon-reload and succeeds.
        root3, bin_dir3, log3, v1_id3, _ = _setup_v2_station(tmp_path / "fail-once-daemon")
        flag3 = tmp_path / "fail-once-daemon" / "fail-daemon-once"
        flag3.write_text("1", encoding="utf-8")
        sc_real = bin_dir3 / "systemctl.real"
        (bin_dir3 / "systemctl").rename(sc_real)
        sc_wrap = bin_dir3 / "systemctl"
        sc_wrap.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            f"flag = Path({str(flag3)!r})\n"
            "if sys.argv[1:] == ['daemon-reload'] and flag.exists():\n"
            "    flag.unlink()\n"
            "    sys.stderr.write('transient dbus timeout\\n')\n"
            "    sys.exit(1)\n"
            f"rc = subprocess.run([{str(sc_real)!r}, *sys.argv[1:]], check=False).returncode\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        sc_wrap.chmod(0o755)
        log3.write_text("", encoding="utf-8")

        rc_d1, _ = _run_installer(
            bin_dir3, ["--root", str(root3), "rollback", "--check-timeout", "3"]
        )
        assert rc_d1 == 1
        log3.write_text("", encoding="utf-8")

        rc_d2, out_d2 = _run_installer(
            bin_dir3, ["--root", str(root3), "rollback", "--check-timeout", "3"]
        )
        assert rc_d2 == 0, out_d2
        assert out_d2["current"] == v1_id3
        calls3 = _read_calls(log3)
        assert any(c["tool"] == "systemctl" and c["args"] == ["daemon-reload"] for c in calls3)
        assert any(c["tool"] == "systemd-tmpfiles" for c in calls3)

    def test_r6_f4_install_upgrade_list_units_failure_leaves_v1_intact(
        self, tmp_path: Path
    ) -> None:
        """Review-6 F-4: failed systemctl list-units during upgrade keeps current and /etc on v1."""
        # 1. list-units failing immediately must fail before mutating current or /etc/.
        sub1 = tmp_path / "fail-immediate"
        sub1.mkdir()
        root1, _ = _setup_station_root(sub1)
        units = ["silvasonic-recorder@0869-0389-00000001.service"]
        bin_dir1, _, _ = _install_fake_tools(sub1, root=root1, active_units=units)
        assert (
            _run_installer(
                bin_dir1,
                [
                    "--root",
                    str(root1),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        v1_tb, v1_id = _build_test_tarball(
            sub1 / "v1",
            version="0.13.0",
            commit="1111111111111111111111111111111111111111",
            udev_content="# udev v1\n",
        )
        v2_tb, _ = _build_test_tarball(
            sub1 / "v2",
            version="0.13.1",
            commit="2222222222222222222222222222222222222222",
            udev_content="# udev v2\n",
        )
        assert (
            _run_installer(
                bin_dir1, ["--root", str(root1), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )

        sc1_real = bin_dir1 / "systemctl.real"
        (bin_dir1 / "systemctl").rename(sc1_real)
        sc1 = bin_dir1 / "systemctl"
        sc1.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "if sys.argv[1:2] == ['list-units']:\n"
            "    sys.stderr.write('Failed to connect to bus\\n')\n"
            "    sys.exit(1)\n"
            f"rc = subprocess.run([{str(sc1_real)!r}, *sys.argv[1:]], check=False).returncode\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        sc1.chmod(0o755)

        c1, out1 = _run_installer(
            bin_dir1, ["--root", str(root1), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert c1 == 1, out1
        assert (root1 / "opt" / "silvasonic" / "current").resolve().name == v1_id
        assert not (root1 / "opt" / "silvasonic" / "previous").exists()
        udev1 = root1 / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules"
        assert udev1.read_text(encoding="utf-8") == "# udev v1\n"

        # 2. list-units succeeding pre-switch but failing right after daemon-reload rolls back v2.
        sub2 = tmp_path / "fail-after-apply"
        sub2.mkdir()
        root2, _ = _setup_station_root(sub2)
        bin_dir2, _, _ = _install_fake_tools(sub2, root=root2, active_units=units)
        assert (
            _run_installer(
                bin_dir2,
                [
                    "--root",
                    str(root2),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )
        assert (
            _run_installer(
                bin_dir2, ["--root", str(root2), "install", "--check-timeout", "3", str(v1_tb)]
            )[0]
            == 0
        )
        reloaded_flag = sub2 / "saw-v2-reload"
        sc2_real = bin_dir2 / "systemctl.real"
        (bin_dir2 / "systemctl").rename(sc2_real)
        sc2 = bin_dir2 / "systemctl"
        sc2.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            f"flag = Path({str(reloaded_flag)!r})\n"
            "if sys.argv[1:] == ['daemon-reload']:\n"
            "    flag.write_text('1', encoding='utf-8')\n"
            "if sys.argv[1:2] == ['list-units'] and flag.exists():\n"
            "    sys.stderr.write('transient bus error after apply\\n')\n"
            "    sys.exit(1)\n"
            f"rc = subprocess.run([{str(sc2_real)!r}, *sys.argv[1:]], check=False).returncode\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        sc2.chmod(0o755)

        c2, out2 = _run_installer(
            bin_dir2, ["--root", str(root2), "install", "--check-timeout", "3", str(v2_tb)]
        )
        assert c2 == 1, out2
        assert out2.get("rolled_back") is True, out2
        assert (root2 / "opt" / "silvasonic" / "current").resolve().name == v1_id
        udev2 = root2 / "etc" / "udev" / "rules.d" / "90-silvasonic-recorder.rules"
        assert udev2.read_text(encoding="utf-8") == "# udev v1\n"


@pytest.mark.unit
class TestR2cReviewFixes:
    """Regression tests for R2c review findings on install.py."""

    def test_f1_root_install_refuses_non_root_tarball_and_untrusted_ancestors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Finding 1: root install verifies tarball ownership and every ancestor dir up to /."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_install_f1", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        root, _ = _setup_station_root(tmp_path)
        bin_dir, _, _ = _install_fake_tools(tmp_path, root=root, active_units=[])
        assert (
            _run_installer(
                bin_dir,
                [
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    "/var/lib/silvasonic",
                    "--runtime-path",
                    "/run/silvasonic",
                ],
            )[0]
            == 0
        )

        # Build a valid tarball inside a nested directory under tmp_path.
        grandparent = tmp_path / "user-grandparent"
        stage_dir = grandparent / "root-stage"
        stage_dir.mkdir(parents=True)
        tb_built, _ = _build_test_tarball(
            tmp_path, version="0.13.0", commit="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        )
        tb = stage_dir / tb_built.name
        tb.write_bytes(tb_built.read_bytes())

        real_stat = os.stat
        real_lstat = os.lstat

        def _make_stat(orig: Any, overrides: dict[str, tuple[int, int]]) -> Any:
            def _inner(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                res = orig(p, *args, **kwargs)
                if not isinstance(p, int):
                    key = os.path.normpath(os.fspath(p))
                    if key in overrides:
                        uid, mode = overrides[key]
                        lst = list(res)
                        lst[stat.ST_UID] = uid
                        lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                        return os.stat_result(lst)
                return res

            return _inner

        def _root_chain(p: Path, file_mode: int = 0o644) -> dict[str, tuple[int, int]]:
            ov: dict[str, tuple[int, int]] = {}
            for candidate in (p.absolute(), p.resolve()):
                ov[os.path.normpath(str(candidate))] = (0, file_mode)
                for anc in candidate.parents:
                    ov[os.path.normpath(str(anc))] = (0, 0o755)
            return ov

        assert inst_mod.__file__ is not None
        script_path = Path(inst_mod.__file__)

        # 1. Script root-staged, tarball owned by uid=1000 (mode 0o666) -> exit 3 before unpack.
        ov1 = {
            **_root_chain(script_path),
            **_root_chain(tb),
            os.path.normpath(str(tb.resolve())): (1000, 0o666),
            os.path.normpath(str(tb.absolute())): (1000, 0o666),
        }
        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            mp.setattr(inst_mod.os, "stat", _make_stat(real_stat, ov1))
            mp.setattr(inst_mod.os, "lstat", _make_stat(real_lstat, ov1))
            code1 = inst_mod.main(["--root", str(root), "--dry-run", "install", str(tb)])
        out1 = json.loads(capsys.readouterr().out)
        assert code1 == inst_mod.EXIT_PRECONDITION, out1
        assert out1["ok"] is False
        assert "tarball" in out1["error"].lower()
        assert "sudo install -d -m 0700" in out1["error"]

        # 2. Tarball and immediate parent root-owned 0700, but grandparent owned by uid=1000
        #    -> refused with exit 3.
        ov2 = {
            **_root_chain(script_path),
            **_root_chain(tb),
            os.path.normpath(str(stage_dir.resolve())): (0, 0o700),
            os.path.normpath(str(stage_dir.absolute())): (0, 0o700),
            os.path.normpath(str(grandparent.resolve())): (1000, 0o755),
            os.path.normpath(str(grandparent.absolute())): (1000, 0o755),
        }
        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            mp.setattr(inst_mod.os, "stat", _make_stat(real_stat, ov2))
            mp.setattr(inst_mod.os, "lstat", _make_stat(real_lstat, ov2))
            code2 = inst_mod.main(["--root", str(root), "--dry-run", "install", str(tb)])
        out2 = json.loads(capsys.readouterr().out)
        assert code2 == inst_mod.EXIT_PRECONDITION, out2
        assert out2["ok"] is False
        assert "tarball" in out2["error"].lower()

        # 3. Both script and tarball root-owned all the way to / -> dry-run install succeeds.
        ov3 = {**_root_chain(script_path), **_root_chain(tb)}
        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            mp.setattr(inst_mod.os, "stat", _make_stat(real_stat, ov3))
            mp.setattr(inst_mod.os, "lstat", _make_stat(real_lstat, ov3))
            code3 = inst_mod.main(["--root", str(root), "--dry-run", "install", str(tb)])
        out3 = json.loads(capsys.readouterr().out)
        assert code3 == 0, out3
        assert out3["ok"] is True

    @pytest.mark.parametrize("case", ["symlink_file", "symlink_dir", "oversized", "fifo"])
    def test_f2_read_and_validate_status_enforces_service_status_contract_limits(
        self, tmp_path: Path, case: str
    ) -> None:
        """Finding 2: read_and_validate_status rejects symlinks, >64 KiB files, and FIFOs."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_install_f2", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        valid_doc = {
            "contract_version": 1,
            "instance_id": "0869-0389-00000001",
            "service": "recorder",
            "version": "0.13.0+11111111",
            "timestamp": time.time(),
            "interval_s": 10.0,
            "recorder": {"state": "recording", "start_count": 1},
        }
        runtime = tmp_path / "run" / "silvasonic"
        inst_dir = runtime / "0869-0389-00000001"
        status_path = inst_dir / "status.json"

        if case == "symlink_file":
            inst_dir.mkdir(parents=True)
            outside = tmp_path / "forged.json"
            outside.write_text(json.dumps(valid_doc), encoding="utf-8")
            status_path.symlink_to(outside)
        elif case == "symlink_dir":
            runtime.mkdir(parents=True)
            outside_dir = tmp_path / "forged-dir"
            outside_dir.mkdir()
            (outside_dir / "status.json").write_text(json.dumps(valid_doc), encoding="utf-8")
            inst_dir.symlink_to(outside_dir)
        elif case == "oversized":
            inst_dir.mkdir(parents=True)
            payload = dict(valid_doc)
            payload["pad"] = "a" * (65537 - len(json.dumps(valid_doc)))
            raw = json.dumps(payload).encode("utf-8")
            assert len(raw) > 65536
            status_path.write_bytes(raw)
        else:
            inst_dir.mkdir(parents=True)
            os.mkfifo(status_path)

        doc, st, err = inst_mod.read_and_validate_status(
            status_path, expected_instance_id="0869-0389-00000001"
        )
        assert doc is None, f"case={case} unexpectedly accepted doc"
        assert st is None
        assert err is not None
        if case == "fifo":
            assert err == "status_not_regular_file"

    def test_f7_no_python313_single_arg_generator_annotation(self) -> None:
        """Finding 7 (low): avoid Python 3.13-only 1-arg Generator[T] for 3.11+ compatibility."""
        import ast

        tree = ast.parse(_INSTALL_SCRIPT.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id == "Generator"
            ):
                assert isinstance(node.slice, ast.Tuple) and len(node.slice.elts) == 3, (
                    f"1-arg Generator[...] at line {node.lineno} breaks typing on Python 3.11/3.12"
                )

    def test_r2_f6_root_verify_refuses_user_owned_symlink_dir_and_resolved_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 F6: _verify_root_only_writable refuses user symlink dirs and resolved dirs."""
        spec = importlib.util.spec_from_file_location("silvasonic_install_r2f6", _INSTALL_SCRIPT)
        assert spec is not None and spec.loader is not None
        inst_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = inst_mod
        spec.loader.exec_module(inst_mod)

        real_stat = os.stat
        real_lstat = os.lstat

        def _fake_stat_pair(
            stat_ov: dict[str, tuple[int, int]],
            lstat_ov: dict[str, tuple[int, int]],
        ) -> tuple[Any, Any]:
            def _make(fn: Any, ov: dict[str, tuple[int, int]], *, is_lstat: bool) -> Any:
                def _inner(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                    res = fn(path, *args, **kwargs)
                    if not isinstance(path, int):
                        key = os.path.normpath(os.fspath(path))
                        if key in ov:
                            uid, mode = ov[key]
                            lst = list(res)
                            lst[stat.ST_UID] = uid
                            if is_lstat and (mode & stat.S_IFMT(mode)):
                                lst[stat.ST_MODE] = mode
                            else:
                                lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                            return os.stat_result(lst)
                    return res

                return _inner

            return _make(real_stat, stat_ov, is_lstat=False), _make(
                real_lstat, lstat_ov, is_lstat=True
            )

        def _all_root(p: Path, file_mode: int = 0o644) -> dict[str, tuple[int, int]]:
            ov: dict[str, tuple[int, int]] = {}
            for base in (p.absolute(), p.resolve()):
                ov[os.path.normpath(str(base))] = (0, file_mode)
                for anc in base.parents:
                    ov[os.path.normpath(str(anc))] = (0, 0o755)
            return ov

        # 1. Symlinked ancestor directory owned by uid=1000 while target dir is root 0700.
        real_dir = tmp_path / "real-stage"
        real_dir.mkdir()
        target_a = real_dir / "release.tar.zst"
        target_a.write_bytes(b"x")
        link_dir = tmp_path / "link-stage"
        link_dir.symlink_to(real_dir)
        via_link_dir = link_dir / "release.tar.zst"

        stat_ov1 = _all_root(via_link_dir)
        lstat_ov1 = dict(stat_ov1)
        lstat_ov1[os.path.normpath(str(link_dir.absolute()))] = (1000, stat.S_IFLNK | 0o777)
        f_stat1, f_lstat1 = _fake_stat_pair(stat_ov1, lstat_ov1)

        with monkeypatch.context() as mp:
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            mp.setattr(inst_mod.os, "stat", f_stat1)
            mp.setattr(inst_mod.os, "lstat", f_lstat1)
            with pytest.raises(RuntimeError, match="non-root symlink directory"):
                inst_mod._verify_root_only_writable(via_link_dir, label="tarball")

        # 2. Root-owned symlink inside root-owned lexical dirs pointing into a user-owned
        #    resolved directory -> refused by the resolved half of _ancestor_dirs.
        root_dir = tmp_path / "lexical-root"
        user_dir = tmp_path / "resolved-user"
        root_dir.mkdir()
        user_dir.mkdir()
        real_tb = user_dir / "release.tar.zst"
        real_tb.write_bytes(b"x")
        sym_tb = root_dir / "release.tar.zst"
        sym_tb.symlink_to(real_tb)

        stat_ov2 = _all_root(sym_tb)
        # Only the resolved parent (user_dir) is non-root writable; every lexical ancestor is root.
        stat_ov2[os.path.normpath(str(user_dir.resolve()))] = (1000, 0o777)
        stat_ov2[os.path.normpath(str(user_dir.absolute()))] = (1000, 0o777)
        lstat_ov2 = dict(stat_ov2)
        f_stat2, f_lstat2 = _fake_stat_pair(stat_ov2, lstat_ov2)

        with monkeypatch.context() as mp:
            mp.setattr(inst_mod.os, "geteuid", lambda: 0)
            mp.setattr(inst_mod.os, "stat", f_stat2)
            mp.setattr(inst_mod.os, "lstat", f_lstat2)
            with pytest.raises(RuntimeError, match="writable by non-root"):
                inst_mod._verify_root_only_writable(sym_tb, label="tarball")
