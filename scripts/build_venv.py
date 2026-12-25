#!/usr/bin/env python3
"""Build and verify a self-contained Debian 13 station Python 3.14 virtual environment.

Builds a lockfile-pinned virtual environment at its exact final release path::

    /opt/silvasonic/releases/<version>+<sha>/python   # copied uv standalone CPython 3.14
    /opt/silvasonic/releases/<version>+<sha>/venv     # non-editable station packages

Stations never run ``uv sync`` or ``pip`` (ADR-0042 §2.8, B-8).  After syncing,
this script pre-compiles both the bundled standard library (``python/lib``) and
installed packages (``venv/lib``) into PEP 552 ``unchecked-hash`` ``.pyc``
bytecode using the release's own interpreter, then runs a self-containment
check, console-script check, isolated no-write import probe, behavioural
bytecode verification, and ``readelf`` ABI audit across every ELF shared library
inside ``venv/`` and ``python/`` (enforcing ``GLIBC <= 2.41`` and the Debian 13
``DT_NEEDED`` runtime allowlist).

Standard library only (runs under system Python 3.12+).
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RELEASE_ROOT = Path("/opt/silvasonic/releases")

#: Station Python packages installed into every Stage 2+ station release venv.
STATION_PACKAGES: tuple[str, ...] = (
    "silvasonic-core",
    "silvasonic-apikit",
    "silvasonic-analysis",
    "silvasonic-controller",
    "silvasonic-processor",
    "silvasonic-api",
    "silvasonic-birdnet",
    "silvasonic-bats",
    "silvasonic-fleet-agent",
    "silvasonic-network-helper",
)

#: Non-central workspace packages intentionally excluded from station release venvs.
#: (``silvasonic-recorder`` is a native Rust crate; its Python package was deleted in Stage 1.)
STATIC_EXCLUDED_PACKAGES: tuple[str, ...] = (
    "silvasonic-test-utils",
    # Joins STATION_PACKAGES with the package that ships its fetch job (ADR-0053).
    "silvasonic-weather",
)


def central_packages(repo_root: Path = PROJECT_ROOT) -> tuple[str, ...]:
    """Return every Python distribution declared under ``central/*/pyproject.toml``."""
    central_dir = repo_root / "central"
    if not central_dir.is_dir():
        return ()
    names: set[str] = set()
    for pyproject in sorted(central_dir.glob("*/pyproject.toml")):
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
        name = data.get("project", {}).get("name")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return tuple(sorted(names))


def excluded_packages(repo_root: Path = PROJECT_ROOT) -> tuple[str, ...]:
    """Return every workspace package excluded from station release venvs (ADR-0058 §2.1).

    Derives central-application distributions from ``central/*/pyproject.toml``
    instead of keeping a hand-maintained list.
    """
    return tuple(sorted({*central_packages(repo_root), *STATIC_EXCLUDED_PACKAGES}))


#: Workspace packages excluded from station release venvs for this checkout.
EXCLUDED_PACKAGES: tuple[str, ...] = excluded_packages(PROJECT_ROOT)

#: Always-checked runtime imports in the station venv (``argon2`` replaced ``bcrypt`` per ADR-0034).
BASE_REQUIRED_IMPORTS: tuple[str, ...] = (
    "silvasonic.core",
    "silvasonic.apikit",
    "silvasonic.analysis",
    "silvasonic.api",
    "silvasonic.api.__main__",
    "silvasonic.controller",
    "silvasonic.controller.__main__",
    "silvasonic.processor",
    "silvasonic.processor.__main__",
    "silvasonic.birdnet",
    "silvasonic.birdnet.__main__",
    "silvasonic.bats",
    "silvasonic.bats.__main__",
    "silvasonic.fleet_agent",
    "silvasonic.fleet_agent.__main__",
    "silvasonic.network_helper",
    "silvasonic.network_helper.__main__",
    "silvasonic.core.database.migrate",
    "silvasonic.core.database.recover",
    "silvasonic.core.enrichment",
    "onnxruntime",
    "ai_edge_litert",
    "numpy",
    "soundfile",
    "soxr",
    "uvloop",
    "cryptography",
    "argon2",
    "httpx",
)

#: Debian 13 ("trixie") glibc symbol version ceiling.
DEBIAN13_MAX_GLIBC: tuple[int, ...] = (2, 41)

#: Explicit Debian 13 runtime ``DT_NEEDED`` allowlist for external system shared libraries.
DEBIAN13_ALLOWED_NEEDED: frozenset[str] = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libmvec.so.1",
        "libpthread.so.0",
        "libdl.so.2",
        "librt.so.1",
        "libutil.so.1",
        "libresolv.so.2",
        "libgcc_s.so.1",
        "libstdc++.so.6",
        "libz.so.1",
        "ld-linux-aarch64.so.1",
        "ld-linux-x86-64.so.2",
    }
)

#: Optional third-party hardware NPU accelerator plugin subtrees whose vendor SDK
#: ``DT_NEEDED`` entries (e.g. Qualcomm QNN / Intel OpenVINO) are never loaded on
#: CPU stations.  ``GLIBC <= 2.41`` is still enforced on these libraries.
OPTIONAL_DT_NEEDED_SUBPATHS: tuple[tuple[str, ...], ...] = (("ai_edge_litert", "vendors"),)

_ARCH_TO_ELF_MACHINE: dict[str, int] = {
    "amd64": 62,
    "arm64": 183,
}
_ELF_MACHINE_NAMES: dict[int, str] = {
    62: "x86_64 (EM_X86_64)",
    183: "aarch64 (EM_AARCH64)",
}

_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_RELEASE_VERSION_RE = re.compile(
    rf"^{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?$"
)
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
_SONAME_RE = re.compile(r"\(SONAME\)\s+Library soname:\s+\[([^\]]+)\]")
_GLIBC_VER_RE = re.compile(r"\bName:\s+GLIBC_([0-9][0-9.]*|PRIVATE)\b")

#: PEP 552 ``.pyc`` invalidation mode used when pre-compiling release bytecode.
#:
#: Hash-based unchecked bytecode ignores file modification times (surviving
#: deterministic tarball packing and ``deploy/native/install.py`` unpacking
#: without modifying the installer) and avoids opening and hashing every ``.py``
#: source file on every service start from the read-only release tree.  Safe
#: because nothing in the release pipeline edits any ``.py`` file after the
#: compile step.
BYTECODE_INVALIDATION_MODE: str = "unchecked-hash"

#: PEP 552 ``.pyc`` header flag word (little-endian uint32 at bytes 4..8).
_INVALIDATION_MODE_FLAGS: dict[str, int] = {
    "timestamp": 0b00,
    "unchecked-hash": 0b01,
    "checked-hash": 0b11,
}
_FLAGS_TO_INVALIDATION_MODE: dict[int, str] = {
    flags: mode for mode, flags in _INVALIDATION_MODE_FLAGS.items()
}
_CHECK_HASH_BASED_PYCS_MODES: frozenset[str] = frozenset({"default", "always", "never"})
_BYTECODE_PROBE_MARKER = "__SILVASONIC_BYTECODE_PROBE__:"
_TRACE_MATCHES_RE = re.compile(r"^# (.+\.pyc) matches (.+)$")
_TRACE_CODE_OBJECT_RE = re.compile(r"^# code object from (.+)$")
_VERBOSE_SHUTDOWN_PREFIXES: tuple[str, ...] = ("# clear ", "# cleanup[", "# destroy ")


class VenvBuildError(RuntimeError):
    """Raised when building or verifying the target Python venv fails."""


@dataclasses.dataclass(frozen=True)
class ReleasePaths:
    """Canonical target paths for one release's Python runtime and virtual environment."""

    release_id: str
    release_dir: Path
    python_dir: Path
    venv_dir: Path


def release_paths(release_root: Path, version: str, commit: str) -> ReleasePaths:
    """Validate ``version`` and ``commit`` and compute canonical target release paths."""
    clean_version = version.strip()
    if not _RELEASE_VERSION_RE.match(clean_version):
        raise VenvBuildError(
            f"invalid release version {version!r} (expected SemVer 2.0.0 without '+build')"
        )
    clean_commit = commit.strip().lower()
    if not _COMMIT_RE.match(clean_commit):
        raise VenvBuildError(
            f"invalid commit SHA {commit!r} (expected 40 lowercase hex characters)"
        )
    release_id = f"{clean_version}+{clean_commit[:8]}"
    release_dir = release_root / release_id
    return ReleasePaths(
        release_id=release_id,
        release_dir=release_dir,
        python_dir=release_dir / "python",
        venv_dir=release_dir / "venv",
    )


def read_workspace_version(repo_root: Path) -> str:
    """Read the workspace version from ``pyproject.toml``."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise VenvBuildError(f"missing pyproject.toml at {pyproject}")
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    version = str(data.get("project", {}).get("version", "")).strip()
    if not _RELEASE_VERSION_RE.match(version):
        raise VenvBuildError(f"invalid workspace version {version!r} in {pyproject}")
    return version


def read_python_version(repo_root: Path) -> str:
    """Read the target Python minor version from ``.python-version``."""
    pv_file = repo_root / ".python-version"
    if not pv_file.is_file():
        raise VenvBuildError(f"missing .python-version at {pv_file}")
    version = pv_file.read_text(encoding="utf-8").strip()
    if not version:
        raise VenvBuildError(f"empty .python-version at {pv_file}")
    return version


def resolve_commit(repo_root: Path, commit: str | None) -> str:
    """Return a validated 40-char lowercase Git commit SHA."""
    if commit is not None:
        normalized = commit.strip().lower()
        if not _COMMIT_RE.match(normalized):
            raise VenvBuildError(f"invalid commit SHA {commit!r}")
        return normalized
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise VenvBuildError(f"failed to resolve git HEAD: {proc.stderr.strip()}")
    sha = proc.stdout.strip().lower()
    if not _COMMIT_RE.match(sha):
        raise VenvBuildError(f"unexpected git HEAD SHA: {sha!r}")
    return sha


def _canonical_dep_name(requirement: str) -> str:
    raw_name = re.split(r"[<>=!~;\[\s@]", requirement.strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", raw_name).lower()


def is_dbus_fast_declared(repo_root: Path) -> bool:
    """Return True when ``services/network-helper/pyproject.toml`` declares ``dbus-fast``."""
    pyproject = repo_root / "services" / "network-helper" / "pyproject.toml"
    if not pyproject.is_file():
        return False
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    deps = data.get("project", {}).get("dependencies", [])
    if not isinstance(deps, list):
        return False
    return any(isinstance(dep, str) and _canonical_dep_name(dep) == "dbus-fast" for dep in deps)


def required_imports(repo_root: Path) -> tuple[str, ...]:
    """Return every module the verification probe must import in the target venv."""
    if is_dbus_fast_declared(repo_root):
        return (*BASE_REQUIRED_IMPORTS, "dbus_fast")
    return BASE_REQUIRED_IMPORTS


def required_console_scripts(repo_root: Path) -> tuple[str, ...]:
    """Discover console entry points declared by station packages plus ``uvicorn``."""
    scripts: set[str] = {"uvicorn"}
    station_set = set(STATION_PACKAGES)
    for base in (repo_root / "packages", repo_root / "services"):
        if not base.is_dir():
            continue
        for pyproject in sorted(base.glob("*/pyproject.toml")):
            with pyproject.open("rb") as handle:
                data = tomllib.load(handle)
            project = data.get("project", {})
            if project.get("name") not in station_set:
                continue
            declared = project.get("scripts", {})
            if isinstance(declared, dict):
                scripts.update(str(name) for name in declared)
    return tuple(sorted(scripts))


def _resolve_uv(uv_bin: str) -> str:
    if os.path.sep in uv_bin:
        candidate = Path(uv_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise VenvBuildError(f"uv executable not found or not executable: {uv_bin}")
    found = shutil.which(uv_bin) or shutil.which(uv_bin, path="/home/linuxbrew/.linuxbrew/bin")
    if found is None:
        raise VenvBuildError(f"uv executable not found on PATH: {uv_bin}")
    return found


def build_uv_sync_command(
    *,
    uv_bin: str,
    paths: ReleasePaths,
    offline: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Build the ``uv sync`` argv and isolated environment for the station packages."""
    cmd: list[str] = [
        uv_bin,
        "sync",
        "--frozen",
        "--no-dev",
        "--no-editable",
        "--no-python-downloads",
        "--python",
        str(paths.python_dir / "bin" / "python3"),
    ]
    if offline:
        cmd.append("--offline")
    for package in STATION_PACKAGES:
        # uv keys a path package's cached wheel by its pyproject.toml alone: without the
        # rebuild a warm cache puts yesterday's modules into today's release.
        cmd.extend(["--package", package, "--reinstall-package", package])

    env = {
        key: val
        for key, val in os.environ.items()
        if key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
    }
    env["UV_PROJECT_ENVIRONMENT"] = str(paths.venv_dir)
    return cmd, env


def install_standalone_python(
    *,
    uv_bin: str,
    python_version: str,
    python_dir: Path,
    offline: bool = False,
) -> Path:
    """Install/locate ``uv``'s standalone CPython and copy it verbatim into ``python_dir``."""
    env = {
        key: val
        for key, val in os.environ.items()
        if key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
    }
    if not offline:
        install_proc = subprocess.run(
            [uv_bin, "python", "install", "--managed-python", "--no-bin", python_version],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if install_proc.returncode != 0:
            detail = install_proc.stderr.strip() or install_proc.stdout.strip()
            raise VenvBuildError(f"uv python install failed: {detail}")

    find_cmd = [uv_bin, "python", "find", "--managed-python", "--resolve-links"]
    if offline:
        find_cmd.append("--no-python-downloads")
    find_cmd.append(python_version)
    find_proc = subprocess.run(find_cmd, env=env, capture_output=True, text=True, check=False)
    if find_proc.returncode != 0:
        detail = find_proc.stderr.strip() or find_proc.stdout.strip()
        raise VenvBuildError(f"uv python find failed: {detail}")

    found_exe = Path(find_proc.stdout.strip()).resolve()
    source_home = found_exe.parent.parent
    if not (source_home / "bin").is_dir() or not (source_home / "lib").is_dir():
        raise VenvBuildError(f"unexpected standalone Python layout at {source_home}")

    python_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = python_dir.parent / f".python-stage-{os.getpid()}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    try:
        shutil.copytree(source_home, stage_dir, symlinks=True)
        if python_dir.exists():
            shutil.rmtree(python_dir)
        os.replace(stage_dir, python_dir)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)

    target_python = python_dir / "bin" / "python3"
    if not target_python.exists():
        raise VenvBuildError(f"copied standalone Python missing {target_python}")
    return target_python


def _bytecode_target_dirs(release_dir: Path) -> list[Path]:
    """Return distinct stdlib and venv library directories to compile inside ``release_dir``."""
    required_libs = (release_dir / "python" / "lib", release_dir / "venv" / "lib")
    missing = [str(path) for path in required_libs if not path.is_dir()]
    if missing:
        raise VenvBuildError(
            f"cannot compile release bytecode; missing library directory: {', '.join(missing)}"
        )
    targets: list[Path] = []
    seen: set[Path] = set()
    for candidate in (
        release_dir / "python" / "lib",
        release_dir / "python" / "lib64",
        release_dir / "venv" / "lib",
        release_dir / "venv" / "lib64",
    ):
        if not candidate.is_dir():
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        targets.append(candidate)
    return targets


def compile_release_bytecode(
    release_dir: Path,
    *,
    invalidation_mode: str = BYTECODE_INVALIDATION_MODE,
    workers: int = 0,
    python_executable: Path | None = None,
    target_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Pre-compile bundled stdlib and venv packages with the release interpreter.

    Runs ``compileall`` under ``<release_dir>/venv/bin/python -I -B`` with
    ``--invalidation-mode=<invalidation_mode>`` and ``-f`` so pre-existing
    timestamp-based ``.pyc`` files copied from standalone Python are replaced.
    """
    if invalidation_mode not in _INVALIDATION_MODE_FLAGS:
        allowed = ", ".join(sorted(_INVALIDATION_MODE_FLAGS))
        raise VenvBuildError(
            f"unsupported bytecode invalidation mode {invalidation_mode!r} (expected: {allowed})"
        )
    if workers < 0:
        raise VenvBuildError(f"compileall workers must be >= 0, got {workers}")

    exe = python_executable or (release_dir / "venv" / "bin" / "python")
    if not exe.exists():
        raise VenvBuildError(f"missing Python executable for bytecode compilation: {exe}")

    dirs = list(target_dirs) if target_dirs is not None else _bytecode_target_dirs(release_dir)
    if not dirs:
        raise VenvBuildError(f"no target directories to compile under {release_dir}")

    resolved_root = release_dir.resolve()
    resolved_dirs = [d.resolve() for d in dirs]
    cmd: list[str] = [
        str(exe),
        "-I",
        "-B",
        "-m",
        "compileall",
        "-q",
        "-f",
        "-j",
        str(workers),
        "-e",
        str(resolved_root),
        f"--invalidation-mode={invalidation_mode}",
        *(str(d) for d in resolved_dirs),
    ]
    clean_env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
    }
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir:
        clean_env["TMPDIR"] = tmpdir
    proc = subprocess.run(cmd, env=clean_env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise VenvBuildError(f"bytecode compilation failed: {detail}")

    compiled_rel: list[str] = []
    for resolved_target in resolved_dirs:
        if _is_within(resolved_target, resolved_root):
            compiled_rel.append(resolved_target.relative_to(resolved_root).as_posix())
        else:
            compiled_rel.append(str(resolved_target))
    return {
        "invalidation_mode": invalidation_mode,
        "compiled_dirs": compiled_rel,
    }


def build_release_venv(
    *,
    repo_root: Path,
    paths: ReleasePaths,
    uv_bin: str,
    python_version: str,
    offline: bool = False,
) -> None:
    """Build ``<release_dir>/python`` and ``<release_dir>/venv`` and compile bytecode."""
    resolved_uv = _resolve_uv(uv_bin)
    paths.release_dir.mkdir(parents=True, exist_ok=True)
    install_standalone_python(
        uv_bin=resolved_uv,
        python_version=python_version,
        python_dir=paths.python_dir,
        offline=offline,
    )
    if paths.venv_dir.exists():
        shutil.rmtree(paths.venv_dir)

    cmd, env = build_uv_sync_command(uv_bin=resolved_uv, paths=paths, offline=offline)
    proc = subprocess.run(cmd, cwd=repo_root, env=env, check=False)
    if proc.returncode != 0:
        raise VenvBuildError(f"uv sync failed with exit code {proc.returncode}")

    compile_release_bytecode(paths.release_dir)


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def verify_self_contained(release_dir: Path) -> list[str]:
    """Verify ``pyvenv.cfg`` and every symlink inside ``venv/`` and ``python/`` stay in-tree."""
    errors: list[str] = []
    root = release_dir.resolve()
    python_dir = (release_dir / "python").resolve()
    venv_dir = (release_dir / "venv").resolve()

    pyvenv_cfg = venv_dir / "pyvenv.cfg"
    if not pyvenv_cfg.is_file():
        errors.append(f"missing pyvenv.cfg at {pyvenv_cfg}")
    else:
        home_val: str | None = None
        for line in pyvenv_cfg.read_text(encoding="utf-8").splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() == "home":
                home_val = val.strip()
                break
        if home_val is None:
            errors.append(f"pyvenv.cfg has no 'home =' entry: {pyvenv_cfg}")
        else:
            home_path = Path(home_val).resolve()
            if not _is_within(home_path, python_dir):
                errors.append(f"pyvenv.cfg home={home_val!r} points outside {python_dir}")

    for subtree in (venv_dir, python_dir):
        if not subtree.is_dir():
            errors.append(f"missing release directory: {subtree}")
            continue
        for dirpath, dirnames, filenames in os.walk(subtree, followlinks=False):
            dp = Path(dirpath)
            for name in (*dirnames, *filenames):
                entry = dp / name
                if not entry.is_symlink():
                    continue
                resolved = entry.resolve()
                if not resolved.exists():
                    errors.append(
                        f"dangling symlink in release tree: {entry} -> {os.readlink(entry)}"
                    )
                elif not _is_within(resolved, root):
                    errors.append(
                        f"symlink escapes release directory {root}: {entry} -> {resolved}"
                    )

    return errors


def verify_console_scripts(release_dir: Path, scripts: Sequence[str]) -> list[str]:
    """Verify every required console script is executable and uses the final-path shebang."""
    errors: list[str] = []
    venv_bin = release_dir / "venv" / "bin"
    expected_prefix = f"#!{venv_bin / 'python'}"
    for name in scripts:
        script_path = venv_bin / name
        if not script_path.is_file():
            errors.append(f"missing required console script: {script_path}")
            continue
        if not os.access(script_path, os.X_OK):
            errors.append(f"console script is not executable: {script_path}")
        first_line = script_path.read_bytes().splitlines()[:1]
        shebang = first_line[0].decode("utf-8", "replace") if first_line else ""
        if not shebang.startswith(expected_prefix):
            errors.append(
                f"console script {name} has unexpected shebang {shebang!r} "
                f"(expected prefix {expected_prefix!r})"
            )
    return errors


def build_import_probe_script(
    *,
    required_modules: Sequence[str],
    excluded_packages: Sequence[str],
    station_packages: Sequence[str],
    release_dir: Path,
) -> str:
    """Render an isolated Python probe checking imports, zoneinfo, exclusions, and non-editable."""
    cfg_json = json.dumps(
        {
            "release_dir": str(release_dir.resolve()),
            "required_modules": list(required_modules),
            "excluded_packages": [*excluded_packages, "pytest"],
            "station_packages": list(station_packages),
        }
    )
    return (
        "import importlib, importlib.metadata, json, sys, zoneinfo\n"
        "from pathlib import Path\n"
        f"cfg = json.loads({cfg_json!r})\n"
        "errors = []\n"
        "root = Path(cfg['release_dir']).resolve()\n"
        "for label, raw_p in (\n"
        "    ('sys.executable', sys.executable),\n"
        "    ('sys.prefix', sys.prefix),\n"
        "    ('sys.base_prefix', sys.base_prefix),\n"
        "):\n"
        "    resolved = Path(raw_p).resolve()\n"
        "    if resolved != root and root not in resolved.parents:\n"
        "        errors.append(f'{label}={resolved} is outside release_dir={root}')\n"
        "for mod in cfg['required_modules']:\n"
        "    try:\n"
        "        importlib.import_module(mod)\n"
        "    except Exception as exc:\n"
        "        errors.append(f'import {mod} failed: {type(exc).__name__}: {exc}')\n"
        "try:\n"
        '    tz = zoneinfo.ZoneInfo("Europe/Berlin")\n'
        '    if tz.key != "Europe/Berlin":\n'
        "        errors.append(f'unexpected ZoneInfo key: {tz.key!r}')\n"
        "except Exception as exc:\n"
        "    errors.append(f'ZoneInfo(\"Europe/Berlin\") failed: {type(exc).__name__}: {exc}')\n"
        "for pkg in cfg['excluded_packages']:\n"
        "    try:\n"
        "        dist = importlib.metadata.distribution(pkg)\n"
        "    except importlib.metadata.PackageNotFoundError:\n"
        "        pass\n"
        "    else:\n"
        "        errors.append(f'excluded package is installed: {pkg}=={dist.version}')\n"
        "for pkg in cfg['station_packages']:\n"
        "    try:\n"
        "        dist = importlib.metadata.distribution(pkg)\n"
        "    except importlib.metadata.PackageNotFoundError:\n"
        "        errors.append(f'missing station package distribution: {pkg}')\n"
        "        continue\n"
        "    direct = dist.read_text('direct_url.json')\n"
        "    if direct:\n"
        "        info = json.loads(direct)\n"
        "        if info.get('dir_info', {}).get('editable'):\n"
        "            errors.append(f'station package installed editable: {pkg}')\n"
        "print(json.dumps({\n"
        "    'ok': not errors,\n"
        "    'python_version': sys.version.split()[0],\n"
        "    'executable': sys.executable,\n"
        "    'base_prefix': sys.base_prefix,\n"
        "    'imported_count': len(cfg['required_modules']),\n"
        "    'errors': errors,\n"
        "}))\n"
        "sys.exit(0 if not errors else 1)\n"
    )


def run_import_probe(
    *,
    release_dir: Path,
    required_modules: Sequence[str],
    excluded_packages: Sequence[str] = EXCLUDED_PACKAGES,
    station_packages: Sequence[str] = STATION_PACKAGES,
) -> dict[str, Any]:
    """Execute the isolated no-write import probe using ``<release_dir>/venv/bin/python -I -B``."""
    venv_python = release_dir / "venv" / "bin" / "python"
    if not venv_python.exists():
        raise VenvBuildError(f"missing venv Python executable: {venv_python}")
    script = build_import_probe_script(
        required_modules=required_modules,
        excluded_packages=excluded_packages,
        station_packages=station_packages,
        release_dir=release_dir,
    )
    clean_env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    proc = subprocess.run(
        [str(venv_python), "-I", "-B", "-c", script],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        payload: dict[str, Any] = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise VenvBuildError(
            f"import probe produced non-JSON output (exit {proc.returncode}): "
            f"stdout={proc.stdout.strip()!r}, stderr={proc.stderr.strip()!r}"
        ) from exc
    if proc.returncode != 0 or not payload.get("ok"):
        details = "; ".join(payload.get("errors", [])) or proc.stderr.strip()
        raise VenvBuildError(f"import probe failed: {details}")
    return payload


def build_bytecode_probe_script(
    *,
    release_dir: Path,
    required_modules: Sequence[str],
    extra_sys_path: Sequence[Path] = (),
) -> str:
    """Render a Python probe that imports ``required_modules`` and inspects ``.pyc`` headers."""
    cfg_json = json.dumps(
        {
            "release_dir": str(release_dir.resolve()),
            "required_modules": list(required_modules),
            "extra_sys_path": [str(p.resolve()) for p in extra_sys_path],
            "marker": _BYTECODE_PROBE_MARKER,
        }
    )
    return (
        "import importlib, importlib.abc, importlib.util, json, struct, sys\n"
        "from pathlib import Path\n"
        f"cfg = json.loads({cfg_json!r})\n"
        "for extra in reversed(cfg['extra_sys_path']):\n"
        "    if extra not in sys.path:\n"
        "        sys.path.insert(0, extra)\n"
        "root = Path(cfg['release_dir']).resolve()\n"
        "import_errors = []\n"
        "for mod_name in cfg['required_modules']:\n"
        "    try:\n"
        "        importlib.import_module(mod_name)\n"
        "    except Exception as exc:\n"
        "        import_errors.append(f'{mod_name}: {type(exc).__name__}: {exc}')\n"
        "source_modules = {}\n"
        "for mod_name, mod in sorted(sys.modules.items()):\n"
        "    spec = getattr(mod, '__spec__', None)\n"
        "    loader = getattr(spec, 'loader', None)\n"
        "    raw_file = getattr(mod, '__file__', None)\n"
        "    if (\n"
        "        not isinstance(loader, importlib.abc.SourceLoader)\n"
        "        or not isinstance(raw_file, str)\n"
        "    ):\n"
        "        continue\n"
        "    resolved_src = Path(raw_file).resolve()\n"
        "    if resolved_src != root and root not in resolved_src.parents:\n"
        "        continue\n"
        "    pyc_path = Path(importlib.util.cache_from_source(raw_file)).resolve()\n"
        "    header_info = {'exists': pyc_path.is_file(), 'magic_ok': False, 'flags': None}\n"
        "    if header_info['exists']:\n"
        "        try:\n"
        "            hdr = pyc_path.read_bytes()[:16]\n"
        "        except OSError:\n"
        "            hdr = b''\n"
        "        if len(hdr) == 16:\n"
        "            header_info['magic_ok'] = hdr[:4] == importlib.util.MAGIC_NUMBER\n"
        "            header_info['flags'] = struct.unpack('<I', hdr[4:8])[0]\n"
        "    source_modules[mod_name] = {\n"
        "        'source': str(resolved_src),\n"
        "        'pyc': str(pyc_path),\n"
        "        'header': header_info,\n"
        "    }\n"
        "payload = {\n"
        "    'dont_write_bytecode': sys.dont_write_bytecode,\n"
        "    'import_errors': import_errors,\n"
        "    'source_modules': source_modules,\n"
        "}\n"
        "sys.stdout.write('\\n' + cfg['marker'] + json.dumps(payload) + '\\n')\n"
        "sys.exit(0 if not import_errors else 1)\n"
    )


def _parse_verbose_import_trace(
    stderr: str,
    release_dir: Path,
) -> tuple[dict[Path, Path], set[Path]]:
    """Parse CPython ``-v`` stderr into ``(matched_pyc_by_source, compiled_sources)``."""
    resolved_root = release_dir.resolve()
    matched_by_source: dict[Path, Path] = {}
    compiled_from_source: set[Path] = set()

    for line in stderr.splitlines():
        match = _TRACE_MATCHES_RE.match(line)
        if match is not None:
            pyc_path = Path(match.group(1)).resolve()
            src_path = Path(match.group(2)).resolve()
            if _is_within(src_path, resolved_root):
                matched_by_source[src_path] = pyc_path
            continue

        code_match = _TRACE_CODE_OBJECT_RE.match(line)
        if code_match is None:
            continue
        raw_target = code_match.group(1)
        if raw_target.startswith("<") and raw_target.endswith(">"):
            continue
        if len(raw_target) >= 2 and raw_target[0] == raw_target[-1] and raw_target[0] in ("'", '"'):
            try:
                unquoted = ast.literal_eval(raw_target)
            except (SyntaxError, ValueError):
                unquoted = None
            if isinstance(unquoted, str) and unquoted.endswith(".pyc"):
                continue
        compiled_path = Path(raw_target).resolve()
        if _is_within(compiled_path, resolved_root):
            compiled_from_source.add(compiled_path)

    return matched_by_source, compiled_from_source


def _stderr_tail(stderr: str, *, max_lines: int = 20) -> str:
    """Return the last meaningful stderr lines, skipping ``python -v`` shutdown chatter."""
    lines = [
        line
        for line in stderr.splitlines()
        if line and not line.startswith(_VERBOSE_SHUTDOWN_PREFIXES)
    ]
    if not lines:
        lines = [line for line in stderr.splitlines() if line]
    return "\n".join(lines[-max_lines:])


def verify_release_bytecode(
    *,
    release_dir: Path,
    required_modules: Sequence[str],
    expected_invalidation_mode: str = BYTECODE_INVALIDATION_MODE,
    python_executable: Path | None = None,
    extra_sys_path: Sequence[Path] = (),
    check_hash_based_pycs: str = "always",
    dont_write_bytecode: bool = True,
) -> dict[str, Any]:
    """Prove by behaviour that importing ``required_modules`` loads only ``.pyc`` bytecode.

    Starts the release interpreter with ``-I -v`` (plus ``-B`` when
    ``dont_write_bytecode=True`` and ``--check-hash-based-pycs``), imports
    ``required_modules``, and verifies both the CPython ``-v`` loader trace and
    every imported in-release ``.pyc`` header.  Raises ``VenvBuildError`` on
    any module compiled from source, any unexpected invalidation mode, or any
    failure to prove the result.
    """
    if expected_invalidation_mode not in _INVALIDATION_MODE_FLAGS:
        allowed = ", ".join(sorted(_INVALIDATION_MODE_FLAGS))
        raise VenvBuildError(
            f"unsupported bytecode invalidation mode {expected_invalidation_mode!r} "
            f"(expected: {allowed})"
        )
    if check_hash_based_pycs not in _CHECK_HASH_BASED_PYCS_MODES:
        allowed = ", ".join(sorted(_CHECK_HASH_BASED_PYCS_MODES))
        raise VenvBuildError(
            f"unsupported --check-hash-based-pycs mode {check_hash_based_pycs!r} "
            f"(expected: {allowed})"
        )

    exe = python_executable or (release_dir / "venv" / "bin" / "python")
    if not exe.exists():
        raise VenvBuildError(f"missing Python executable for bytecode check: {exe}")

    resolved_root = release_dir.resolve()
    script = build_bytecode_probe_script(
        release_dir=resolved_root,
        required_modules=required_modules,
        extra_sys_path=extra_sys_path,
    )
    cmd: list[str] = [str(exe), "-I"]
    if dont_write_bytecode:
        cmd.append("-B")
    cmd.extend(["-v", "--check-hash-based-pycs", check_hash_based_pycs, "-c", script])

    clean_env: dict[str, str] = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    if dont_write_bytecode:
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(cmd, env=clean_env, capture_output=True, text=True, check=False)

    payload: dict[str, Any] | None = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_BYTECODE_PROBE_MARKER):
            raw_json = line[len(_BYTECODE_PROBE_MARKER) :]
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                stderr_tail = _stderr_tail(proc.stderr)
                raise VenvBuildError(
                    f"bytecode probe emitted invalid JSON (exit {proc.returncode}): {exc}; "
                    f"stderr_tail={stderr_tail!r}"
                ) from exc
            if isinstance(parsed, dict):
                payload = parsed
            break

    if payload is None:
        stderr_tail = _stderr_tail(proc.stderr)
        raise VenvBuildError(
            f"bytecode probe produced no structured result (exit {proc.returncode}): "
            f"stdout={proc.stdout.strip()!r}, stderr_tail={stderr_tail!r}"
        )

    import_errors = payload.get("import_errors", [])
    if proc.returncode != 0 or import_errors:
        detail = "; ".join(str(err) for err in import_errors) or f"exit code {proc.returncode}"
        raise VenvBuildError(f"bytecode probe import failed: {detail}")

    actual_dont_write = payload.get("dont_write_bytecode")
    if actual_dont_write is not dont_write_bytecode:
        raise VenvBuildError(
            f"bytecode probe sys.dont_write_bytecode={actual_dont_write!r}, "
            f"expected {dont_write_bytecode!r}"
        )

    source_modules = payload.get("source_modules")
    if not isinstance(source_modules, dict) or not source_modules:
        raise VenvBuildError("bytecode verification checked zero in-release Python source modules")

    matched_by_source, compiled_from_source = _parse_verbose_import_trace(
        proc.stderr, resolved_root
    )

    modules_by_source: dict[Path, list[str]] = {}
    for mod_name, info in source_modules.items():
        src_path = Path(info["source"]).resolve()
        modules_by_source.setdefault(src_path, []).append(mod_name)

    expected_flags = _INVALIDATION_MODE_FLAGS[expected_invalidation_mode]
    errors: list[str] = []

    for compiled_path in sorted(compiled_from_source):
        names = modules_by_source.get(compiled_path)
        rel = compiled_path.relative_to(resolved_root).as_posix()
        if names:
            label = ", ".join(sorted(names))
            errors.append(f"{label} ({rel}): compiled from source at import time")
        else:
            errors.append(f"{rel}: compiled from source at import time")

    stdlib_root = (resolved_root / "python").resolve()
    venv_root = (resolved_root / "venv").resolve()
    stdlib_checked = 0
    venv_checked = 0

    for mod_name in sorted(source_modules):
        info = source_modules[mod_name]
        src_path = Path(info["source"]).resolve()
        expected_pyc = Path(info["pyc"]).resolve()
        rel_src = src_path.relative_to(resolved_root).as_posix()

        if _is_within(src_path, stdlib_root):
            stdlib_checked += 1
        elif _is_within(src_path, venv_root):
            venv_checked += 1

        if src_path in compiled_from_source:
            continue

        matched_pyc = matched_by_source.get(src_path)
        if matched_pyc is None:
            errors.append(f"{mod_name} ({rel_src}): import trace did not witness a .pyc load")
            continue
        if matched_pyc != expected_pyc:
            errors.append(
                f"{mod_name} ({rel_src}): loaded bytecode from unexpected path {matched_pyc} "
                f"(expected {expected_pyc})"
            )

        header = info.get("header", {})
        if not header.get("exists"):
            errors.append(f"{mod_name} ({rel_src}): missing .pyc at {expected_pyc}")
        elif not header.get("magic_ok"):
            errors.append(f"{mod_name} ({rel_src}): .pyc magic does not match interpreter")
        else:
            actual_flags = header.get("flags")
            if actual_flags != expected_flags:
                actual_label = (
                    _FLAGS_TO_INVALIDATION_MODE.get(actual_flags, f"flags={actual_flags!r}")
                    if isinstance(actual_flags, int)
                    else f"flags={actual_flags!r}"
                )
                errors.append(
                    f"{mod_name} ({rel_src}): unexpected .pyc invalidation mode "
                    f"{actual_label!r} (expected {expected_invalidation_mode!r})"
                )

    if errors:
        preview = "; ".join(errors[:10])
        suffix = f" (+{len(errors) - 10} more)" if len(errors) > 10 else ""
        raise VenvBuildError(
            f"bytecode verification failed ({len(errors)} errors): {preview}{suffix}"
        )

    return {
        "ok": True,
        "invalidation_mode": expected_invalidation_mode,
        "check_hash_based_pycs": check_hash_based_pycs,
        "dont_write_bytecode": dont_write_bytecode,
        "modules_checked": len(source_modules),
        "stdlib_modules_checked": stdlib_checked,
        "venv_modules_checked": venv_checked,
        "compiled_from_source": 0,
    }


def parse_glibc_version(raw: str) -> tuple[int, ...]:
    """Parse a dot-separated numeric GLIBC symbol version string into an integer tuple."""
    return tuple(int(part) for part in raw.split("."))


def glibc_exceeds_ceiling(version: tuple[int, ...], ceiling: tuple[int, ...]) -> bool:
    """Compare numeric version tuples by padding shorter tuples with trailing zeros."""
    width = max(len(version), len(ceiling))
    padded_ver = version + (0,) * (width - len(version))
    padded_ceil = ceiling + (0,) * (width - len(ceiling))
    return padded_ver > padded_ceil


def _is_optional_vendor_plugin(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    for pattern in OPTIONAL_DT_NEEDED_SUBPATHS:
        span = len(pattern)
        for idx in range(len(parts) - span + 1):
            if parts[idx : idx + span] == pattern:
                return True
    return False


def _origin_library_in_tree(soname: str, so_path: Path, release_dir: Path) -> bool:
    if not soname.startswith("$ORIGIN/"):
        return False
    candidate = (so_path.parent / soname[len("$ORIGIN/") :]).resolve()
    root = release_dir.resolve()
    return candidate.exists() and _is_within(candidate, root)


def check_elf_abi_outputs(
    *,
    rel_path: str,
    so_path: Path,
    release_dir: Path,
    readelf_d: str,
    readelf_v: str,
    bundled_sonames: set[str],
    allowed_needed: frozenset[str] = DEBIAN13_ALLOWED_NEEDED,
    max_glibc: tuple[int, ...] = DEBIAN13_MAX_GLIBC,
) -> list[str]:
    """Validate ``readelf -d -W`` and ``readelf -V -W`` outputs for one ELF file."""
    errors: list[str] = []

    for ver_str in _GLIBC_VER_RE.findall(readelf_v):
        if ver_str == "PRIVATE":
            errors.append(f"{rel_path}: forbidden private symbol version GLIBC_PRIVATE")
            continue
        parsed = parse_glibc_version(ver_str)
        if glibc_exceeds_ceiling(parsed, max_glibc):
            ceiling = ".".join(str(x) for x in max_glibc)
            errors.append(
                f"{rel_path}: symbol version GLIBC_{ver_str} exceeds Debian 13 ceiling "
                f"GLIBC_{ceiling}"
            )

    if not _is_optional_vendor_plugin(rel_path):
        for soname in sorted(set(_NEEDED_RE.findall(readelf_d))):
            if soname in allowed_needed:
                continue
            if soname in bundled_sonames:
                continue
            if _origin_library_in_tree(soname, so_path, release_dir):
                continue
            errors.append(
                f"{rel_path}: disallowed external DT_NEEDED library {soname!r} "
                f"(neither bundled in release tree nor in Debian 13 allowlist)"
            )

    return errors


def _is_elf_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def _verify_elf_machine(path: Path, expected_arch: str) -> str | None:
    expected_machine = _ARCH_TO_ELF_MACHINE[expected_arch]
    with path.open("rb") as handle:
        header = handle.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return f"{path}: truncated or invalid ELF header"
    ei_class = header[4]
    ei_data = header[5]
    fmt = "<H" if ei_data == 1 else ">H"
    e_machine = struct.unpack_from(fmt, header, 18)[0]
    if ei_class != 2 or e_machine != expected_machine:
        actual_label = _ELF_MACHINE_NAMES.get(e_machine, f"e_machine={e_machine}")
        expected_label = _ELF_MACHINE_NAMES[expected_machine]
        return (
            f"{path}: ELF {actual_label} does not match expected "
            f"--arch {expected_arch} ({expected_label})"
        )
    return None


def _iter_release_elfs(release_dir: Path) -> list[Path]:
    found: list[Path] = []
    for sub_name in ("venv", "python"):
        subtree = release_dir / sub_name
        if not subtree.is_dir():
            continue
        for path in sorted(subtree.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            is_so = path.name.endswith(".so") or ".so." in path.name
            is_python_bin = sub_name == "python" and path.parent.name == "bin"
            if not (is_so or is_python_bin):
                continue
            if _is_elf_file(path):
                found.append(path)
    return found


def verify_tree_abi(
    release_dir: Path,
    *,
    expected_arch: str | None = None,
) -> tuple[int, list[str]]:
    """Walk every ELF ``.so``/binary in ``venv/`` and ``python/`` and validate Debian 13 ABI."""
    readelf = shutil.which("readelf")
    if readelf is None:
        raise VenvBuildError("readelf (binutils) is required for Debian 13 ABI verification")

    elf_files = _iter_release_elfs(release_dir)
    bundled_sonames: set[str] = set()
    readelf_d_cache: dict[Path, str] = {}

    for sub_name in ("venv", "python"):
        subtree = release_dir / sub_name
        if not subtree.is_dir():
            continue
        for entry in subtree.rglob("*"):
            if entry.name.endswith(".so") or ".so." in entry.name:
                bundled_sonames.add(entry.name)

    errors: list[str] = []
    for elf_path in elf_files:
        rel_path = elf_path.relative_to(release_dir).as_posix()
        if expected_arch is not None:
            arch_err = _verify_elf_machine(elf_path, expected_arch)
            if arch_err is not None:
                errors.append(arch_err)

        proc_d = subprocess.run(
            [readelf, "-d", "-W", str(elf_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_d.returncode != 0:
            errors.append(f"{rel_path}: readelf -d failed: {proc_d.stderr.strip()}")
            continue
        readelf_d_cache[elf_path] = proc_d.stdout
        for soname in _SONAME_RE.findall(proc_d.stdout):
            bundled_sonames.add(soname)

    for elf_path in elf_files:
        if elf_path not in readelf_d_cache:
            continue
        rel_path = elf_path.relative_to(release_dir).as_posix()
        proc_v = subprocess.run(
            [readelf, "-V", "-W", str(elf_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_v.returncode != 0:
            errors.append(f"{rel_path}: readelf -V failed: {proc_v.stderr.strip()}")
            continue
        errors.extend(
            check_elf_abi_outputs(
                rel_path=rel_path,
                so_path=elf_path,
                release_dir=release_dir,
                readelf_d=readelf_d_cache[elf_path],
                readelf_v=proc_v.stdout,
                bundled_sonames=bundled_sonames,
            )
        )

    return len(elf_files), errors


def verify_release_venv(
    *,
    repo_root: Path,
    paths: ReleasePaths,
    expected_arch: str | None = None,
) -> dict[str, Any]:
    """Run all five verification gates on a built release Python tree."""
    self_errors = verify_self_contained(paths.release_dir)
    if self_errors:
        raise VenvBuildError("self-containment check failed: " + "; ".join(self_errors))

    scripts = required_console_scripts(repo_root)
    script_errors = verify_console_scripts(paths.release_dir, scripts)
    if script_errors:
        raise VenvBuildError("console script check failed: " + "; ".join(script_errors))

    excluded = (
        EXCLUDED_PACKAGES
        if repo_root.resolve() == PROJECT_ROOT.resolve()
        else excluded_packages(repo_root)
    )
    imports = required_imports(repo_root)
    probe_result = run_import_probe(
        release_dir=paths.release_dir,
        required_modules=imports,
        excluded_packages=excluded,
        station_packages=STATION_PACKAGES,
    )

    bytecode_result = verify_release_bytecode(
        release_dir=paths.release_dir,
        required_modules=imports,
        expected_invalidation_mode=BYTECODE_INVALIDATION_MODE,
    )

    elf_count, abi_errors = verify_tree_abi(paths.release_dir, expected_arch=expected_arch)
    if abi_errors:
        preview = "; ".join(abi_errors[:10])
        suffix = f" (+{len(abi_errors) - 10} more)" if len(abi_errors) > 10 else ""
        raise VenvBuildError(
            f"Debian 13 ABI check failed ({len(abi_errors)} errors): {preview}{suffix}"
        )

    return {
        "ok": True,
        "release_id": paths.release_id,
        "release_dir": str(paths.release_dir),
        "python_dir": str(paths.python_dir),
        "venv_dir": str(paths.venv_dir),
        "venv_python": str(paths.venv_dir / "bin" / "python"),
        "python_version": probe_result["python_version"],
        "station_packages": list(STATION_PACKAGES),
        "excluded_packages": list(excluded),
        "console_scripts_checked": list(scripts),
        "imports_checked": len(imports),
        "dbus_fast_checked": is_dbus_fast_declared(repo_root),
        "bytecode_verification": bytecode_result,
        "elf_files_checked": elf_count,
    }


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/build_venv.py``."""
    parser = argparse.ArgumentParser(
        prog="build_venv.py",
        description="Build and verify a self-contained Debian 13 Silvasonic release Python venv.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root holding pyproject.toml and uv.lock.",
    )
    parser.add_argument(
        "--release-root",
        type=Path,
        default=DEFAULT_RELEASE_ROOT,
        help=f"Parent directory for <version>+<sha>/ (default: {DEFAULT_RELEASE_ROOT}).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Release version without '+build' metadata (defaults to pyproject.toml).",
    )
    parser.add_argument(
        "--commit",
        default=None,
        help="40-character lowercase Git commit SHA (defaults to git HEAD).",
    )
    parser.add_argument(
        "--python-version",
        default=None,
        help="Target CPython version (defaults to .python-version).",
    )
    parser.add_argument(
        "--arch",
        choices=sorted(_ARCH_TO_ELF_MACHINE),
        default=None,
        help="Optional target architecture verified against ELF e_machine headers.",
    )
    parser.add_argument(
        "--uv-bin",
        default="uv",
        help="Path or name of the uv binary (default: uv).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Pass --offline to uv sync and avoid downloading Python.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Skip building and only run verification against an existing release directory.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional file path to also write the structured JSON summary.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success and 1 on error."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        version = args.version or read_workspace_version(args.repo_root)
        commit = resolve_commit(args.repo_root, args.commit)
        paths = release_paths(args.release_root, version, commit)
        python_version = args.python_version or read_python_version(args.repo_root)

        if not args.verify_only:
            build_release_venv(
                repo_root=args.repo_root,
                paths=paths,
                uv_bin=args.uv_bin,
                python_version=python_version,
                offline=args.offline,
            )

        summary = verify_release_venv(
            repo_root=args.repo_root,
            paths=paths,
            expected_arch=args.arch,
        )
    except VenvBuildError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    rendered = json.dumps(summary, indent=2) + "\n"
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
