#!/usr/bin/env python3
"""Build and verify a self-contained Debian 13 station Python 3.14 virtual environment.

Builds a lockfile-pinned virtual environment at its exact final release path::

    /opt/silvasonic/releases/<version>+<sha>/python   # copied uv standalone CPython 3.14
    /opt/silvasonic/releases/<version>+<sha>/venv     # non-editable station packages

Stations never run ``uv sync`` or ``pip`` (ADR-0042 §2.8, B-8).  After building,
this script runs a self-containment check, console-script check, isolated import
probe, and ``readelf`` ABI audit across every ELF shared library inside ``venv/``
and ``python/`` (enforcing ``GLIBC <= 2.41`` and the Debian 13 ``DT_NEEDED``
runtime allowlist).

Standard library only (runs under system Python 3.12+).
"""

from __future__ import annotations

import argparse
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

#: Workspace packages intentionally excluded from station release venvs.
#: (``silvasonic-recorder`` is a native Rust crate; its Python package was deleted in Stage 1.)
EXCLUDED_PACKAGES: tuple[str, ...] = (
    "silvasonic-fleet",
    "silvasonic-db-viewer",
    "silvasonic-test-utils",
)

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
        cmd.extend(["--package", package])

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


def build_release_venv(
    *,
    repo_root: Path,
    paths: ReleasePaths,
    uv_bin: str,
    python_version: str,
    offline: bool = False,
) -> None:
    """Build ``<release_dir>/python`` and ``<release_dir>/venv`` at their exact target path."""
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
    """Execute the isolated import probe using ``<release_dir>/venv/bin/python -I``."""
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
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    proc = subprocess.run(
        [str(venv_python), "-I", "-c", script],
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
    """Run all four verification gates on a built release Python tree."""
    self_errors = verify_self_contained(paths.release_dir)
    if self_errors:
        raise VenvBuildError("self-containment check failed: " + "; ".join(self_errors))

    scripts = required_console_scripts(repo_root)
    script_errors = verify_console_scripts(paths.release_dir, scripts)
    if script_errors:
        raise VenvBuildError("console script check failed: " + "; ".join(script_errors))

    imports = required_imports(repo_root)
    probe_result = run_import_probe(
        release_dir=paths.release_dir,
        required_modules=imports,
        excluded_packages=EXCLUDED_PACKAGES,
        station_packages=STATION_PACKAGES,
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
        "excluded_packages": list(EXCLUDED_PACKAGES),
        "console_scripts_checked": list(scripts),
        "imports_checked": len(imports),
        "dbus_fast_checked": is_dbus_fast_declared(repo_root),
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
