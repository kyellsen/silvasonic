#!/usr/bin/env python3
"""Build and package a Stage 1 or Stage 2 Silvasonic native release tarball.

Produces ``silvasonic-<version>+<sha>-linux-<arch>.tar.zst`` for ``arm64`` or
``amd64``.

Stage 1 (default, ``--stage 1``) contains:

* ``bin/silvasonic-recorder`` (release build, ``--locked``, stripped)
* ``deploy/native/**`` as checked into the repository
* ``manifest.json`` conforming to ``contracts/release-manifest/schema.json``

Stage 2 (``--stage 2``) adds the full station stack (ADR-0042 §2.8, B-8, E-2):

* ``bin/silvasonic-network-helper`` (the native network helper)
* ``python/`` and ``venv/`` (including pre-compiled PEP 552 ``__pycache__/*.pyc``)
* ``web/`` (static SvelteKit SPA from ``web/build``)
* ``share/openapi.yaml`` and ``share/config/{defaults.yml,profiles/*.yml}``
* ``release.env`` (``SILVASONIC_RELEASE_VERSION=<version>+<sha>``)
* ``manifest.json`` v1.1.0 with ``min_schema_version``, ``models``, all 5
  station contracts, and ``python_env`` artefacts (Decision D-A), verified by
  running bytecode verification on the unpacked tarball before publishing.

Both the GitHub Actions ``release`` job and ``just release-local`` invoke this
script.  Standard library only (runs under system Python 3.12+).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import importlib
import io
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RELEASE_ROOT = Path("/opt/silvasonic/releases")

#: Tarball architecture token -> ``release-manifest.target_arch`` enum value.
ARCH_TO_TARGET: dict[str, str] = {
    "arm64": "aarch64",
    "amd64": "x86_64",
}

#: Tarball architecture token -> expected 64-bit ELF ``e_machine`` value.
_ARCH_TO_ELF_MACHINE: dict[str, int] = {
    "amd64": 62,
    "arm64": 183,
}

_ELF_MACHINE_NAMES: dict[int, str] = {
    62: "x86_64 (EM_X86_64)",
    183: "aarch64 (EM_AARCH64)",
}

#: Host ``platform.machine()`` -> tarball architecture token.
MACHINE_TO_ARCH: dict[str, str] = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
}

#: Contracts carried by the Stage 1 native Recorder release.
STAGE1_CONTRACTS: tuple[str, ...] = (
    "recorder-config",
    "release-manifest",
    "segment-journal",
    "service-status",
)

#: Contracts carried by the Stage 2 full-stack station release.
STAGE2_CONTRACTS: tuple[str, ...] = (
    "fleet-report",
    "migration-journal",
    "recorder-config",
    "release-manifest",
    "segment-journal",
    "service-status",
)

#: Native deployment files required in a complete Stage 1 release tarball.
REQUIRED_NATIVE_FILES: tuple[str, ...] = (
    "deploy/native/install.py",
    "deploy/native/accept_recorder.py",
    "deploy/native/systemd/silvasonic-recorder@.service",
    "deploy/native/systemd/silvasonic-capture.slice",
    "deploy/native/udev/90-silvasonic-recorder.rules",
    "deploy/native/tmpfiles/silvasonic.conf",
    "deploy/native/sysusers/silvasonic.conf",
)

#: Files required in a complete Stage 2 full-stack release tarball (S11-1, F1, A2).
REQUIRED_STAGE2_FILES: tuple[str, ...] = (
    "bin/silvasonic-recorder",
    "bin/silvasonic-network-helper",
    "release.env",
    "venv/bin/python",
    "venv/pyvenv.cfg",
    "web/index.html",
    "share/openapi.yaml",
    "share/config/defaults.yml",
    *REQUIRED_NATIVE_FILES,
    "deploy/native/systemd/silvasonic.slice",
    "deploy/native/stage2/systemd/silvasonic.target",
    "deploy/native/stage2/systemd/silvasonic-memory-class.service",
    "deploy/native/stage2/systemd/silvasonic-database-recover.service",
    "deploy/native/stage2/systemd/silvasonic-database-migrate.service",
    "deploy/native/stage2/systemd/silvasonic-controller.service",
    "deploy/native/stage2/systemd/silvasonic-processor.service",
    "deploy/native/stage2/systemd/silvasonic-api.service",
    "deploy/native/stage2/systemd/silvasonic-birdnet.service",
    "deploy/native/stage2/systemd/silvasonic-bats.service",
    "deploy/native/stage2/systemd/silvasonic-fleet-agent.service",
    "deploy/native/stage2/systemd/silvasonic-network-helper.service",
    "deploy/native/stage2/caddy/Caddyfile",
    "deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf",
    "deploy/native/stage2/journald/50-silvasonic.conf",
)

#: Debian 13 (Trixie) runtime ABI ceiling for ``silvasonic-recorder``.
DEBIAN13_MAX_SYMBOL_VERSIONS: dict[str, tuple[int, ...]] = {
    "GLIBC": (2, 41),
    "GCC": (14, 2, 0),
    "ALSA": (1, 2, 14),
}

#: Allowed ``DT_NEEDED`` SONAMEs on a Debian 13 (Trixie) station.
DEBIAN13_ALLOWED_NEEDED: frozenset[str] = frozenset(
    {
        "libasound.so.2",
        "libFLAC.so.14",
        "libsoxr.so.0",
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libgcc_s.so.1",
        "ld-linux-aarch64.so.1",
        "ld-linux-x86-64.so.2",
    }
)

#: Required ``DT_NEEDED`` SONAMEs that ``silvasonic-recorder`` must link on Debian 13.
DEBIAN13_REQUIRED_NEEDED: frozenset[str] = frozenset(
    {
        "libasound.so.2",
        "libFLAC.so.14",
        "libsoxr.so.0",
        "libc.so.6",
    }
)

#: Debian 13 (Trixie) runtime ABI ceiling for ``silvasonic-network-helper``.
DEBIAN13_NETWORK_HELPER_MAX_SYMBOL_VERSIONS: dict[str, tuple[int, ...]] = {
    "GLIBC": (2, 41),
    "GCC": (14, 2, 0),
}

#: Allowed ``DT_NEEDED`` SONAMEs for ``silvasonic-network-helper`` on Debian 13:
#: strictly the C library family, ``libgcc_s``, and the dynamic loader (no audio libraries).
DEBIAN13_NETWORK_HELPER_ALLOWED_NEEDED: frozenset[str] = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libgcc_s.so.1",
        "ld-linux-aarch64.so.1",
        "ld-linux-x86-64.so.2",
    }
)

#: Required ``DT_NEEDED`` SONAMEs that ``silvasonic-network-helper`` must link on Debian 13.
DEBIAN13_NETWORK_HELPER_REQUIRED_NEEDED: frozenset[str] = frozenset(
    {
        "libc.so.6",
    }
)

_HELP_EPILOG = """exit codes:
  0  success
  1  build, verification, or unexpected internal error (JSON on stdout)
  2  CLI usage error
"""

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SEMVER_BASE_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
_VER_NEED_RE = re.compile(r"\bName:\s+([A-Z]+)_([0-9][0-9.]*[A-Za-z0-9._]*|PRIVATE)\b")
_MIGRATION_FILE_RE = re.compile(r"^(?P<number>\d{4})_(?P<name>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
_RELATIVE_PATH_RE = re.compile(f"^{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*$")
_SKIPPED_NAMES = frozenset({"__pycache__", ".DS_Store"})
_SKIPPED_SUFFIXES = (".pyc", ".pyo")
_CHUNK_BYTES = 1024 * 1024


class ReleaseBuildError(RuntimeError):
    """Raised when building, verifying, or packaging a release fails."""


class _DefaultRequiredSentinel:
    """Sentinel selecting the stage's default required-files tuple."""


_DEFAULT_REQUIRED_FILES = _DefaultRequiredSentinel()


@dataclasses.dataclass(frozen=True)
class PackageResult:
    """Metadata of a built release tarball."""

    release_id: str
    version: str
    commit: str
    arch: str
    target_arch: str
    tarball_path: Path
    tarball_sha256: str
    artifact_count: int
    stage: int = 1
    min_schema_version: int | None = None
    model_count: int = 0


def _import_sibling_script(module_name: str) -> Any:
    """Import a sibling stdlib-only helper script from ``scripts/``."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    return importlib.import_module(module_name)


def is_stage2_manifest(manifest: dict[str, Any]) -> bool:
    """Return True iff ``manifest`` represents a Stage 2 release (Decision D-A).

    A release is Stage 2 if and only if its manifest lists at least one artefact
    of kind ``python_env``.
    """
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        return False
    return any(isinstance(entry, dict) and entry.get("kind") == "python_env" for entry in artifacts)


def read_workspace_version(repo_root: Path) -> str:
    """Return the workspace version from ``pyproject.toml`` without ``+build`` metadata."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise ReleaseBuildError(f"missing pyproject.toml at {pyproject}")
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    version = str(data.get("project", {}).get("version", "")).strip()
    if not _SEMVER_BASE_RE.match(version):
        raise ReleaseBuildError(
            f"invalid workspace version {version!r} in {pyproject} "
            "(expected semantic version without '+build' metadata)"
        )
    return version


def resolve_commit(repo_root: Path, commit: str | None) -> str:
    """Return a verified 40-character lowercase Git commit SHA matching ``repo_root`` HEAD."""
    head_sha: str | None = None
    if (repo_root / ".git").exists() or commit is None:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ReleaseBuildError(f"failed to resolve git HEAD: {proc.stderr.strip()}")
        head_sha = proc.stdout.strip().lower()
        if not _COMMIT_RE.match(head_sha):
            raise ReleaseBuildError(f"unexpected git HEAD SHA: {head_sha!r}")

    if commit is not None:
        normalized = commit.strip().lower()
        if not _COMMIT_RE.match(normalized):
            raise ReleaseBuildError(f"commit must be a 40-char lowercase hex SHA, got {commit!r}")
        if head_sha is not None and normalized != head_sha:
            raise ReleaseBuildError(
                f"--commit {normalized} does not match checked-out git HEAD {head_sha}"
            )
        return normalized

    assert head_sha is not None
    return head_sha


def read_contract_versions(
    repo_root: Path,
    *,
    contract_names: Sequence[str] = STAGE1_CONTRACTS,
) -> dict[str, str]:
    """Read semantic contract versions from ``contracts/<name>/schema.json``."""
    versions: dict[str, str] = {}
    for name in contract_names:
        schema_file = repo_root / "contracts" / name / "schema.json"
        if not schema_file.is_file():
            raise ReleaseBuildError(f"missing contract schema: {schema_file}")
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        version = schema.get("x-contract-version")
        if not isinstance(version, str) or not version:
            raise ReleaseBuildError(f"missing x-contract-version in {schema_file}")
        versions[name] = version
    return dict(sorted(versions.items()))


def read_min_schema_version(repo_root: Path) -> int:
    """Return the exact integer count of numbered SQL migration files in ``silvasonic-core``."""
    migrations_dir = (
        repo_root / "packages" / "core" / "src" / "silvasonic" / "core" / "database" / "migrations"
    )
    if not migrations_dir.is_dir():
        raise ReleaseBuildError(f"missing database migrations directory: {migrations_dir}")
    sql_files = sorted(p for p in migrations_dir.iterdir() if p.is_file() and p.suffix == ".sql")
    if not sql_files:
        raise ReleaseBuildError(f"no SQL migration files found in {migrations_dir}")
    numbers: list[int] = []
    for sql_file in sql_files:
        match = _MIGRATION_FILE_RE.match(sql_file.name)
        if match is None:
            raise ReleaseBuildError(
                f"invalid migration filename {sql_file.name!r} in {migrations_dir} "
                "(expected NNNN_<name>.sql)"
            )
        numbers.append(int(match.group("number")))
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        raise ReleaseBuildError(
            f"migration files in {migrations_dir} must be numbered 1..{len(numbers)} "
            f"without gaps, found {sorted(numbers)}"
        )
    return len(sql_files)


def read_model_assets(
    *,
    repo_root: Path,
    venv_dir: Path | None = None,
    models_manifest: Path | None = None,
    models: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve and validate ``ModelAsset`` entries for a Stage 2 release manifest."""
    model_assets_mod = _import_sibling_script("model_assets")
    model_asset_error = model_assets_mod.ModelAssetError

    raw_entries: list[object]
    if models is not None:
        raw_entries = list(models)
    elif models_manifest is not None:
        try:
            specs = model_assets_mod.load_assets_from_manifest(models_manifest)
        except model_asset_error as exc:
            raise ReleaseBuildError(f"failed to load --models-manifest: {exc}") from exc
        raw_entries = [spec.to_dict() for spec in specs]
    else:
        try:
            raw_entries = list(model_assets_mod.export_manifest_dicts(repo_root))
        except ImportError:
            if venv_dir is None:
                raise ReleaseBuildError(
                    "cannot run model_assets.py export-manifest without silvasonic/pydantic "
                    "and no venv_dir was provided"
                ) from None
            venv_python = venv_dir / "bin" / "python"
            if not venv_python.exists():
                raise ReleaseBuildError(
                    f"missing venv Python for model_assets export: {venv_python}"
                ) from None
            repo_script = repo_root / "scripts" / "model_assets.py"
            script_path = (
                repo_script
                if repo_script.is_file()
                else Path(__file__).resolve().parent / "model_assets.py"
            )
            clean_env = {
                key: val
                for key, val in os.environ.items()
                if key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
            }
            proc = subprocess.run(
                [
                    str(venv_python),
                    "-I",
                    "-B",
                    str(script_path),
                    "export-manifest",
                    "--repo-root",
                    str(repo_root),
                ],
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise ReleaseBuildError(
                    f"model_assets.py export-manifest failed: {detail}"
                ) from None
            try:
                parsed = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                raise ReleaseBuildError(
                    f"model_assets.py export-manifest produced invalid JSON: {exc}"
                ) from exc
            if not isinstance(parsed, list):
                raise ReleaseBuildError(
                    "model_assets.py export-manifest must emit a JSON array of ModelAsset objects"
                ) from None
            raw_entries = parsed
        except model_asset_error as exc:
            raise ReleaseBuildError(f"model_assets.py export-manifest failed: {exc}") from exc

    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for entry in raw_entries:
        try:
            spec = model_assets_mod.parse_asset_dict(entry)
        except model_asset_error as exc:
            raise ReleaseBuildError(f"invalid model asset entry: {exc}") from exc
        if spec.id in seen_ids:
            raise ReleaseBuildError(f"duplicate model asset id: {spec.id!r}")
        if spec.path in seen_paths:
            raise ReleaseBuildError(f"duplicate model asset path: {spec.path!r}")
        seen_ids.add(spec.id)
        seen_paths.add(spec.path)
        validated.append(spec.to_dict())

    if not validated:
        raise ReleaseBuildError("Stage 2 release requires a non-empty models list")
    return validated


def classify_artifact_kind(rel_path: str, *, stage: int = 1) -> str:
    """Map a release-relative POSIX path to a ``release-manifest`` ``ArtifactKind``."""
    if rel_path.startswith("bin/"):
        return "binary"
    if rel_path.startswith(("python/", "venv/")):
        return "python_env"
    if rel_path.startswith("web/"):
        return "web_bundle"
    if rel_path == "share/openapi.yaml":
        return "contract"
    if rel_path.startswith("share/config/") or rel_path == "release.env":
        return "config"
    if rel_path.startswith("deploy/native/systemd/"):
        return "systemd_unit"
    if rel_path.startswith("deploy/native/udev/"):
        return "udev_rule"
    if rel_path.startswith("deploy/native/tmpfiles/"):
        return "tmpfiles_conf"
    if rel_path.startswith("deploy/native/sysusers/"):
        return "config"
    if stage >= 2:
        if rel_path.startswith("deploy/native/stage2/systemd/"):
            return "systemd_unit"
        if rel_path.startswith("deploy/native/stage2/caddy/caddy.service.d/"):
            return "systemd_unit"
        if rel_path == "deploy/native/stage2/caddy/Caddyfile":
            return "config"
        if rel_path.startswith("deploy/native/stage2/journald/"):
            return "config"
    return "other"


def is_executable_artifact(rel_path: str, source_path: Path) -> bool:
    """Return whether ``rel_path`` should be installed with executable permissions (0755)."""
    if rel_path.startswith("bin/"):
        return True
    if rel_path.startswith("deploy/native/") and rel_path.endswith(".py"):
        return True
    if rel_path.startswith(("web/", "share/")) or rel_path == "release.env":
        return False
    return bool(source_path.stat().st_mode & 0o111)


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    """Parse numeric dot-separated prefix of a symbol version (e.g. ``0.9.0rc4`` -> ``(0, 9, 0)``).

    Stops at the first non-numeric segment.
    """
    parts: list[int] = []
    for token in raw.split("."):
        match = re.match(r"^([0-9]+)", token)
        if not match:
            break
        parts.append(int(match.group(1)))
    return tuple(parts)


def check_debian13_abi_outputs(
    readelf_d: str,
    readelf_v: str,
    ldd_out: str,
    *,
    allowed_needed: frozenset[str] = DEBIAN13_ALLOWED_NEEDED,
    required_needed: frozenset[str] = DEBIAN13_REQUIRED_NEEDED,
    max_symbol_versions: dict[str, tuple[int, ...]] = DEBIAN13_MAX_SYMBOL_VERSIONS,
) -> list[str]:
    """Validate ``readelf -d -W``, ``readelf -V -W``, and ``ldd`` output against Debian 13."""
    errors: list[str] = []
    needed = set(_NEEDED_RE.findall(readelf_d))

    for soname in sorted(needed):
        if soname not in allowed_needed:
            errors.append(
                f"unexpected DT_NEEDED library {soname!r} "
                f"(allowed on Debian 13: {sorted(allowed_needed)})"
            )

    for soname in sorted(required_needed - needed):
        errors.append(
            f"missing required DT_NEEDED library {soname!r} "
            f"(required on Debian 13: {sorted(required_needed)})"
        )

    for family, ver_str in _VER_NEED_RE.findall(readelf_v):
        if ver_str == "PRIVATE":
            errors.append(f"forbidden private symbol version {family}_{ver_str}")
            continue
        ceiling = max_symbol_versions.get(family)
        if ceiling is None:
            continue
        parsed = _parse_version_tuple(ver_str)
        if parsed > ceiling:
            ceiling_str = ".".join(str(x) for x in ceiling)
            errors.append(
                f"symbol version {family}_{ver_str} exceeds Debian 13 ceiling "
                f"{family}_{ceiling_str}"
            )

    for line in ldd_out.splitlines():
        if "not found" in line:
            errors.append(f"unresolved runtime library in ldd: {line.strip()}")

    return errors


def check_network_helper_debian13_abi_outputs(
    readelf_d: str,
    readelf_v: str,
    ldd_out: str,
) -> list[str]:
    """Validate ``silvasonic-network-helper`` ``readelf``/``ldd`` outputs against Debian 13."""
    return check_debian13_abi_outputs(
        readelf_d,
        readelf_v,
        ldd_out,
        allowed_needed=DEBIAN13_NETWORK_HELPER_ALLOWED_NEEDED,
        required_needed=DEBIAN13_NETWORK_HELPER_REQUIRED_NEEDED,
        max_symbol_versions=DEBIAN13_NETWORK_HELPER_MAX_SYMBOL_VERSIONS,
    )


def verify_binary_architecture(binary_path: Path, arch: str, *, require_elf: bool = False) -> None:
    """Verify an ELF binary's class and ``e_machine`` match ``arch`` (``amd64`` / ``arm64``).

    Non-ELF script fakes (used in unit tests) are permitted when ``require_elf=False``.
    """
    if arch not in _ARCH_TO_ELF_MACHINE:
        expected = sorted(_ARCH_TO_ELF_MACHINE)
        raise ReleaseBuildError(f"unsupported arch {arch!r}; expected one of {expected}")
    with binary_path.open("rb") as fh:
        header = fh.read(20)
    is_valid_elf = (
        len(header) >= 20
        and header[:4] == b"\x7fELF"
        and header[4] in (1, 2)
        and header[5] in (1, 2)
        and header[6] == 1
    )
    if not is_valid_elf:
        if require_elf:
            raise ReleaseBuildError(
                f"binary {binary_path} is not a valid ELF executable for architecture {arch!r}"
            )
        return
    ei_class = header[4]
    ei_data = header[5]
    fmt = "<H" if ei_data == 1 else ">H"
    e_machine = struct.unpack_from(fmt, header, 18)[0]
    expected_machine = _ARCH_TO_ELF_MACHINE[arch]
    if ei_class != 2 or e_machine != expected_machine:
        actual_label = _ELF_MACHINE_NAMES.get(e_machine, f"e_machine={e_machine}")
        expected_label = _ELF_MACHINE_NAMES[expected_machine]
        raise ReleaseBuildError(
            f"binary architecture mismatch for {binary_path}: "
            f"ELF class={32 if ei_class == 1 else 64}-bit {actual_label}, "
            f"expected 64-bit {expected_label} for --arch {arch!r}"
        )


def verify_debian13_abi(
    binary_path: Path,
    *,
    expected_arch: str | None = None,
    allowed_needed: frozenset[str] = DEBIAN13_ALLOWED_NEEDED,
    required_needed: frozenset[str] = DEBIAN13_REQUIRED_NEEDED,
    max_symbol_versions: dict[str, tuple[int, ...]] = DEBIAN13_MAX_SYMBOL_VERSIONS,
) -> None:
    """Run ``readelf`` and ``ldd`` on ``binary_path`` and raise on Debian 13 ABI mismatches."""
    if expected_arch is not None:
        verify_binary_architecture(binary_path, expected_arch, require_elf=True)
    readelf = shutil.which("readelf")
    ldd = shutil.which("ldd")
    if readelf is None or ldd is None:
        raise ReleaseBuildError(
            "readelf and ldd are required for --verify-debian13-abi "
            f"(readelf={readelf!r}, ldd={ldd!r})"
        )

    proc_d = subprocess.run(
        [readelf, "-d", "-W", str(binary_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_d.returncode != 0:
        raise ReleaseBuildError(f"readelf -d failed: {proc_d.stderr.strip()}")

    proc_v = subprocess.run(
        [readelf, "-V", "-W", str(binary_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_v.returncode != 0:
        raise ReleaseBuildError(f"readelf -V failed: {proc_v.stderr.strip()}")

    proc_ldd = subprocess.run(
        [ldd, str(binary_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_ldd.returncode != 0:
        raise ReleaseBuildError(f"ldd failed: {proc_ldd.stderr.strip()}")

    errors = check_debian13_abi_outputs(
        proc_d.stdout,
        proc_v.stdout,
        proc_ldd.stdout,
        allowed_needed=allowed_needed,
        required_needed=required_needed,
        max_symbol_versions=max_symbol_versions,
    )
    if errors:
        joined = "; ".join(errors)
        raise ReleaseBuildError(f"Debian 13 ABI check failed for {binary_path}: {joined}")


def verify_network_helper_debian13_abi(
    binary_path: Path,
    *,
    expected_arch: str | None = None,
) -> None:
    """Verify ``silvasonic-network-helper`` against its stricter Debian 13 ABI allowlist."""
    verify_debian13_abi(
        binary_path,
        expected_arch=expected_arch,
        allowed_needed=DEBIAN13_NETWORK_HELPER_ALLOWED_NEEDED,
        required_needed=DEBIAN13_NETWORK_HELPER_REQUIRED_NEEDED,
        max_symbol_versions=DEBIAN13_NETWORK_HELPER_MAX_SYMBOL_VERSIONS,
    )


def _append_existing_dirs(existing: str, candidates: tuple[str, ...]) -> str:
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    for directory in candidates:
        if directory not in parts and Path(directory).is_dir():
            parts.append(directory)
    return os.pathsep.join(parts)


def _build_cargo_binaries(
    *,
    packages: Sequence[str],
    repo_root: Path,
    release_id: str,
    arch: str | None = None,
    offline: bool = False,
    jobs: int | None = None,
    cargo_home: Path | None = None,
    target_dir: Path | None = None,
) -> dict[str, Path]:
    """Compile one or more release Rust binaries in a single ``cargo build`` call."""
    if arch is not None:
        host_arch = _default_arch()
        if arch != host_arch:
            raise ReleaseBuildError(
                f"cannot natively compile for --arch {arch!r} on host architecture "
                f"{host_arch!r}; build on a matching host or pass pre-built binary paths"
            )
    env = dict(os.environ)
    env["SILVASONIC_RELEASE_VERSION"] = release_id
    path_val = _append_existing_dirs(
        env.get("PATH", ""),
        (str(Path.home() / ".cargo" / "bin"), "/home/linuxbrew/.linuxbrew/bin"),
    )
    if path_val:
        env["PATH"] = path_val
    pkg_val = _append_existing_dirs(
        env.get("PKG_CONFIG_PATH", ""),
        ("/home/linuxbrew/.linuxbrew/lib/pkgconfig",),
    )
    if pkg_val:
        env["PKG_CONFIG_PATH"] = pkg_val
    if cargo_home is not None:
        env["CARGO_HOME"] = str(cargo_home)
    if target_dir is not None:
        env["CARGO_TARGET_DIR"] = str(target_dir)

    cmd = ["cargo", "build", "--release", "--locked"]
    for pkg in packages:
        cmd.extend(["-p", pkg])
    if offline:
        cmd.append("--offline")
    if jobs is not None:
        cmd.extend(["-j", str(jobs)])

    try:
        proc = subprocess.run(cmd, cwd=repo_root, env=env, check=False)
    except FileNotFoundError as exc:
        raise ReleaseBuildError(f"cargo executable not found on PATH: {exc}") from exc
    if proc.returncode != 0:
        raise ReleaseBuildError(f"cargo build failed with exit code {proc.returncode}")

    resolved_target = target_dir if target_dir is not None else repo_root / "target"
    outputs: dict[str, Path] = {}
    for pkg in packages:
        binary_path = resolved_target / "release" / pkg
        if not binary_path.is_file():
            raise ReleaseBuildError(f"built binary not found at {binary_path}")
        outputs[pkg] = binary_path
    return outputs


def build_recorder_binary(
    *,
    repo_root: Path,
    release_id: str,
    arch: str | None = None,
    offline: bool = False,
    jobs: int | None = None,
    cargo_home: Path | None = None,
    target_dir: Path | None = None,
) -> Path:
    """Compile the release ``silvasonic-recorder`` binary with ``SILVASONIC_RELEASE_VERSION``."""
    outputs = _build_cargo_binaries(
        packages=("silvasonic-recorder",),
        repo_root=repo_root,
        release_id=release_id,
        arch=arch,
        offline=offline,
        jobs=jobs,
        cargo_home=cargo_home,
        target_dir=target_dir,
    )
    return outputs["silvasonic-recorder"]


def build_stage2_binaries(
    *,
    repo_root: Path,
    release_id: str,
    arch: str | None = None,
    offline: bool = False,
    jobs: int | None = None,
    cargo_home: Path | None = None,
    target_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Compile ``silvasonic-recorder`` and ``silvasonic-network-helper`` in one cargo call."""
    outputs = _build_cargo_binaries(
        packages=("silvasonic-recorder", "silvasonic-network-helper"),
        repo_root=repo_root,
        release_id=release_id,
        arch=arch,
        offline=offline,
        jobs=jobs,
        cargo_home=cargo_home,
        target_dir=target_dir,
    )
    return outputs["silvasonic-recorder"], outputs["silvasonic-network-helper"]


def _compress_zstd(raw_bytes: bytes) -> bytes:
    """Compress raw bytes into a standard Zstandard frame."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        compressed: bytes = stdlib_zstd.compress(raw_bytes)
        return compressed

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise ReleaseBuildError(
            "zstd CLI is required to compress .tar.zst on Python <3.14 (install package 'zstd')"
        )
    proc = subprocess.run(
        [zstd_bin, "-q", "-c", "-9"],
        input=raw_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise ReleaseBuildError(f"zstd compression failed: {err}")
    return proc.stdout


def _compress_file_zstd(src_path: Path, dst_path: Path) -> str:
    """Stream-compress ``src_path`` to ``dst_path`` as Zstandard and return its SHA-256."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    digest = hashlib.sha256()
    if stdlib_zstd is not None:
        compressor = stdlib_zstd.ZstdCompressor()
        with src_path.open("rb") as in_fh, dst_path.open("wb") as out_fh:
            while chunk := in_fh.read(_CHUNK_BYTES):
                out_chunk: bytes = compressor.compress(chunk)
                if out_chunk:
                    out_fh.write(out_chunk)
                    digest.update(out_chunk)
            tail: bytes = compressor.flush()
            if tail:
                out_fh.write(tail)
                digest.update(tail)
        return digest.hexdigest()

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise ReleaseBuildError(
            "zstd CLI is required to compress .tar.zst on Python <3.14 (install package 'zstd')"
        )
    proc = subprocess.run(
        [zstd_bin, "-q", "-9", "-f", "-o", str(dst_path), str(src_path)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise ReleaseBuildError(f"zstd compression failed: {err}")
    with dst_path.open("rb") as out_fh:
        while chunk := out_fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _decompress_file_zstd(src_path: Path, dst_path: Path) -> None:
    """Stream-decompress a Zstandard file ``src_path`` into ``dst_path``."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        try:
            with stdlib_zstd.open(src_path, "rb") as in_fh, dst_path.open("wb") as out_fh:
                shutil.copyfileobj(in_fh, out_fh, _CHUNK_BYTES)
        except Exception as exc:
            raise ReleaseBuildError(f"zstd decompression failed for {src_path}: {exc}") from exc
        return

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise ReleaseBuildError(
            "zstd CLI is required to decompress .tar.zst on Python <3.14 (install package 'zstd')"
        )
    proc = subprocess.run(
        [zstd_bin, "-q", "-d", "-f", "-o", str(dst_path), str(src_path)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise ReleaseBuildError(f"zstd decompression failed: {err}")


def _file_size_and_sha256(path: Path) -> tuple[int, str]:
    """Stream-compute ``(size_bytes, sha256_hex)`` of a regular file."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def _validate_artifact_path(rel_path: str) -> None:
    """Ensure ``rel_path`` matches ``release-manifest`` ``ReleaseArtifact.path``."""
    if not (1 <= len(rel_path) <= 512) or not _RELATIVE_PATH_RE.match(rel_path):
        raise ReleaseBuildError(
            f"release artefact path does not conform to release-manifest schema: {rel_path!r}"
        )


def _parse_iso_epoch(timestamp: str) -> int:
    """Parse an RFC 3339 UTC timestamp string into integer Unix epoch seconds."""
    normalized = timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ReleaseBuildError(f"built_at must carry UTC timezone: {timestamp!r}")
    return int(parsed.timestamp())


def _collect_native_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Collect all files under ``deploy/native/**`` in deterministic sorted POSIX order."""
    native_root = repo_root / "deploy" / "native"
    if not native_root.is_dir():
        return []
    collected: list[tuple[str, Path]] = []
    for path in sorted(native_root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _SKIPPED_NAMES for part in path.parts):
            continue
        if path.name.endswith(_SKIPPED_SUFFIXES) or path.name.startswith("."):
            continue
        rel = path.relative_to(repo_root).as_posix()
        collected.append((rel, path))
    return sorted(collected, key=lambda item: item[0])


def _collect_python_env_files(python_dir: Path, venv_dir: Path) -> list[tuple[str, Path]]:
    """Collect ``python/**`` and ``venv/**`` including ``__pycache__/*.pyc`` (A3).

    In-tree file symlinks are dereferenced into regular file entries so the
    tarball contains strictly regular files accepted by ``install.py`` and
    ``fetch_release.py``.  In-tree directory symlinks (such as ``venv/lib64 -> lib``)
    are skipped after verifying their target stays inside the environment.
    Any dangling or escaping symlink is refused loudly.
    """
    if not python_dir.is_dir():
        raise ReleaseBuildError(f"missing Stage 2 python directory: {python_dir}")
    if not venv_dir.is_dir():
        raise ReleaseBuildError(f"missing Stage 2 venv directory: {venv_dir}")

    allowed_roots = (python_dir.resolve(), venv_dir.resolve())
    collected: list[tuple[str, Path]] = []
    counts = {"python": 0, "venv": 0}

    for prefix, root in (("python", python_dir), ("venv", venv_dir)):
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname == ".DS_Store":
                    continue
                dentry = dp / dname
                if dentry.is_symlink():
                    resolved_dir = dentry.resolve()
                    if not resolved_dir.exists():
                        raise ReleaseBuildError(
                            f"dangling symlink in {prefix}: {dentry} -> {os.readlink(dentry)}"
                        )
                    if not any(_is_within(resolved_dir, allowed) for allowed in allowed_roots):
                        raise ReleaseBuildError(
                            f"symlink escapes release python/venv tree: {dentry} -> {resolved_dir}"
                        )
                    # Do not descend into in-tree directory symlinks (e.g. lib64 -> lib).
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if fname == ".DS_Store" or fname.endswith(".pyo"):
                    continue
                entry = dp / fname
                rel = f"{prefix}/{entry.relative_to(root).as_posix()}"
                if entry.is_symlink():
                    resolved = entry.resolve()
                    if not resolved.exists():
                        raise ReleaseBuildError(
                            f"dangling symlink in {prefix}: {entry} -> {os.readlink(entry)}"
                        )
                    if not any(_is_within(resolved, allowed) for allowed in allowed_roots):
                        raise ReleaseBuildError(
                            f"symlink escapes release python/venv tree: {entry} -> {resolved}"
                        )
                    if resolved.is_dir():
                        continue
                    if not resolved.is_file():
                        raise ReleaseBuildError(
                            f"non-regular symlink target in {prefix}: {entry} -> {resolved}"
                        )
                    collected.append((rel, resolved))
                    counts[prefix] += 1
                else:
                    if not entry.is_file():
                        raise ReleaseBuildError(f"non-regular file in {prefix}: {entry}")
                    collected.append((rel, entry))
                    counts[prefix] += 1

    if counts["python"] == 0:
        raise ReleaseBuildError(f"Stage 2 python directory is empty: {python_dir}")
    if counts["venv"] == 0:
        raise ReleaseBuildError(f"Stage 2 venv directory is empty: {venv_dir}")
    return sorted(collected, key=lambda item: item[0])


def _collect_web_files(web_dir: Path) -> list[tuple[str, Path]]:
    """Collect static SPA files under ``web_dir`` into ``web/**``."""
    if not web_dir.is_dir():
        raise ReleaseBuildError(f"missing Stage 2 static web directory: {web_dir}")
    collected: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(web_dir, followlinks=False):
        dp = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _SKIPPED_NAMES or dname.startswith("."):
                continue
            dentry = dp / dname
            if dentry.is_symlink():
                raise ReleaseBuildError(f"refusing symlink in static web directory: {dentry}")
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if (
                fname in _SKIPPED_NAMES
                or fname.endswith(_SKIPPED_SUFFIXES)
                or fname.startswith(".")
            ):
                continue
            entry = dp / fname
            if entry.is_symlink():
                raise ReleaseBuildError(f"refusing symlink in static web directory: {entry}")
            if not entry.is_file():
                continue
            rel = f"web/{entry.relative_to(web_dir).as_posix()}"
            collected.append((rel, entry))
    return sorted(collected, key=lambda item: item[0])


def _collect_share_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Collect ``share/openapi.yaml`` and ``share/config/{defaults.yml,profiles/*.yml}``."""
    collected: list[tuple[str, Path]] = []

    openapi_src = repo_root / "docs" / "api" / "openapi.yaml"
    if openapi_src.is_symlink() or not openapi_src.is_file():
        raise ReleaseBuildError(
            f"missing required release file share/openapi.yaml (source: {openapi_src})"
        )
    collected.append(("share/openapi.yaml", openapi_src))

    defaults_src = repo_root / "config" / "defaults.yml"
    if defaults_src.is_symlink() or not defaults_src.is_file():
        raise ReleaseBuildError(
            f"missing required release file share/config/defaults.yml (source: {defaults_src})"
        )
    collected.append(("share/config/defaults.yml", defaults_src))

    profiles_dir = repo_root / "config" / "profiles"
    if not profiles_dir.is_dir():
        raise ReleaseBuildError(f"missing required config profiles directory: {profiles_dir}")
    profile_count = 0
    for entry in sorted(profiles_dir.iterdir()):
        if entry.name.startswith(".") or entry.name in _SKIPPED_NAMES:
            continue
        if entry.suffix != ".yml":
            continue
        if entry.is_symlink() or not entry.is_file():
            raise ReleaseBuildError(f"refusing non-regular or symlink profile config: {entry}")
        collected.append((f"share/config/profiles/{entry.name}", entry))
        profile_count += 1
    if profile_count == 0:
        raise ReleaseBuildError(
            f"missing required profile YAML files under config/profiles/ ({profiles_dir})"
        )
    return sorted(collected, key=lambda item: item[0])


def _validate_pyvenv_cfg_home(venv_dir: Path, release_id: str) -> None:
    """Verify ``venv/pyvenv.cfg`` ``home`` equals the canonical station release path."""
    cfg_path = venv_dir / "pyvenv.cfg"
    if not cfg_path.is_file():
        raise ReleaseBuildError(f"missing required release file(s): venv/pyvenv.cfg ({cfg_path})")
    home_val: str | None = None
    for line in cfg_path.read_text(encoding="utf-8").splitlines():
        key, sep, val = line.partition("=")
        if sep and key.strip() == "home":
            home_val = val.strip()
            break
    if home_val is None or not home_val:
        raise ReleaseBuildError(f"venv/pyvenv.cfg has no 'home =' entry: {cfg_path}")
    home_path = Path(home_val)
    if not home_path.is_absolute():
        raise ReleaseBuildError(
            f"venv/pyvenv.cfg home={home_val!r} must be an absolute path: {cfg_path}"
        )
    canonical_home = DEFAULT_RELEASE_ROOT / release_id / "python" / "bin"
    normalized_home = Path(os.path.normpath(home_val))
    if normalized_home != canonical_home:
        raise ReleaseBuildError(
            f"venv/pyvenv.cfg home={home_val!r} must equal canonical station path "
            f"{str(canonical_home)!r}"
        )


def _rewrite_unpacked_pyvenv_cfg(unpack_dir: Path) -> None:
    """Point an unpacked temp copy's ``venv/pyvenv.cfg`` ``home`` at ``unpack_dir/python/bin``."""
    cfg_path = unpack_dir / "venv" / "pyvenv.cfg"
    if not cfg_path.is_file():
        raise ReleaseBuildError(f"unpacked tarball is missing venv/pyvenv.cfg at {cfg_path}")
    raw_lines = cfg_path.read_text(encoding="utf-8").splitlines()
    target_home = str((unpack_dir / "python" / "bin").resolve())
    found_home = False
    rewritten: list[str] = []
    for line in raw_lines:
        key, sep, _val = line.partition("=")
        if sep and key.strip() == "home":
            rewritten.append(f"home = {target_home}")
            found_home = True
        else:
            rewritten.append(line)
    if not found_home:
        raise ReleaseBuildError(f"unpacked venv/pyvenv.cfg has no 'home =' entry: {cfg_path}")
    if (unpack_dir / "python" / "bin").is_dir():
        cfg_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")


def verify_tarball_bytecode(
    tarball_path: Path,
    *,
    repo_root: Path,
    required_modules: Sequence[str] | None = None,
    python_executable: Path | None = None,
    expected_invalidation_mode: str | None = None,
) -> dict[str, Any]:
    """Unpack ``tarball_path`` to a fresh temp dir and prove bytecode loads with zero compilation.

    Runs :func:`build_venv.verify_release_bytecode` strictly on the unpacked
    tarball tree — never on the source build directory (A3, F3).
    """
    build_venv_mod = _import_sibling_script("build_venv")
    mode = expected_invalidation_mode or str(build_venv_mod.BYTECODE_INVALIDATION_MODE)
    modules: tuple[str, ...] = (
        tuple(required_modules)
        if required_modules is not None
        else tuple(build_venv_mod.required_imports(repo_root))
    )

    with tempfile.TemporaryDirectory(prefix="silvasonic-release-verify-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tar_path = tmp_root / "release.tar"
        unpack_dir = tmp_root / "unpacked"
        unpack_dir.mkdir(mode=0o755)

        _decompress_file_zstd(tarball_path, tar_path)

        seen_members: set[str] = set()
        try:
            with tarfile.open(tar_path, mode="r:") as tf:
                for member in tf.getmembers():
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise ReleaseBuildError(
                            f"unpacked tarball contains non-regular member: {member.name!r}"
                        )
                    _validate_artifact_path(member.name)
                    if member.name in seen_members:
                        raise ReleaseBuildError(
                            f"unpacked tarball contains duplicate member: {member.name!r}"
                        )
                    seen_members.add(member.name)
                    dest = unpack_dir / member.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    src_fh = tf.extractfile(member)
                    if src_fh is None:
                        raise ReleaseBuildError(f"cannot read tar member {member.name!r}")
                    with src_fh, dest.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh, _CHUNK_BYTES)
                    os.chmod(dest, 0o755 if (member.mode & 0o111) else 0o644)
        except tarfile.TarError as exc:
            raise ReleaseBuildError(f"corrupted tar archive {tarball_path}: {exc}") from exc

        _rewrite_unpacked_pyvenv_cfg(unpack_dir)

        extra_sys_path: list[Path] = []
        if python_executable is None:
            exe = unpack_dir / "venv" / "bin" / "python"
        else:
            exe = python_executable
            venv_lib = unpack_dir / "venv" / "lib"
            if venv_lib.is_dir():
                extra_sys_path.extend(
                    sorted(p for p in venv_lib.glob("python*/site-packages") if p.is_dir())
                )
            py_lib = unpack_dir / "python" / "lib"
            if py_lib.is_dir():
                extra_sys_path.extend(sorted(p for p in py_lib.glob("python*") if p.is_dir()))

        try:
            result: dict[str, Any] = build_venv_mod.verify_release_bytecode(
                release_dir=unpack_dir,
                required_modules=modules,
                expected_invalidation_mode=mode,
                python_executable=exe,
                extra_sys_path=tuple(extra_sys_path),
                check_hash_based_pycs="always",
                dont_write_bytecode=True,
            )
            return result
        except (build_venv_mod.VenvBuildError, OSError) as exc:
            raise ReleaseBuildError(
                f"unpacked tarball bytecode verification failed: {exc}"
            ) from exc


def build_stage2_venv(
    *,
    repo_root: Path,
    release_root: Path,
    version: str,
    commit: str,
    arch: str,
    uv_bin: str = "uv",
    offline: bool = False,
) -> tuple[Path, Path]:
    """Invoke ``scripts/build_venv.py`` to build and verify ``python/`` and ``venv/``."""
    build_venv_mod = _import_sibling_script("build_venv")
    try:
        paths = build_venv_mod.release_paths(release_root, version, commit)
        python_version = build_venv_mod.read_python_version(repo_root)
        build_venv_mod.build_release_venv(
            repo_root=repo_root,
            paths=paths,
            uv_bin=uv_bin,
            python_version=python_version,
            offline=offline,
        )
        build_venv_mod.verify_release_venv(
            repo_root=repo_root,
            paths=paths,
            expected_arch=arch,
        )
    except build_venv_mod.VenvBuildError as exc:
        raise ReleaseBuildError(f"Stage 2 venv build failed: {exc}") from exc
    return paths.python_dir, paths.venv_dir


def _write_stage2_tarball(
    *,
    file_entries: list[tuple[str, Path, int, int, str]],
    inline_entries: list[tuple[str, bytes, int]],
    mtime: int,
    tmp_zst_path: Path,
) -> str:
    """Stream a deterministic PAX tar to disk, compress as Zstandard, and return its SHA-256."""
    all_items: list[tuple[str, str, Any]] = [
        (rel_path, "file", (src_path, mode, size_bytes, expected_sha))
        for rel_path, src_path, mode, size_bytes, expected_sha in file_entries
    ]
    for rel_path, payload, mode in inline_entries:
        all_items.append((rel_path, "bytes", (payload, mode)))
    all_items.sort(key=lambda item: item[0])

    tmp_tar_path = tmp_zst_path.with_name(f"{tmp_zst_path.name}.tar")
    try:
        with tarfile.open(tmp_tar_path, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel_path, kind, spec in all_items:
                info = tarfile.TarInfo(name=rel_path)
                info.mtime = mtime
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                if kind == "bytes":
                    payload, mode = spec
                    info.size = len(payload)
                    info.mode = mode
                    tf.addfile(info, io.BytesIO(payload))
                else:
                    src_path, mode, expected_size, expected_sha = spec
                    actual_size, actual_sha = _file_size_and_sha256(src_path)
                    if actual_size != expected_size or actual_sha != expected_sha:
                        raise ReleaseBuildError(
                            f"source file changed during packaging: {rel_path} ({src_path})"
                        )
                    info.size = expected_size
                    info.mode = mode
                    with src_path.open("rb") as src_fh:
                        tf.addfile(info, src_fh)
        return _compress_file_zstd(tmp_tar_path, tmp_zst_path)
    finally:
        if tmp_tar_path.exists():
            tmp_tar_path.unlink()


def package_release(
    *,
    repo_root: Path,
    binary_path: Path,
    arch: str,
    commit: str,
    output_dir: Path,
    built_at: str | None = None,
    target_os: str = "debian-13",
    required_files: tuple[str, ...] | _DefaultRequiredSentinel | None = _DEFAULT_REQUIRED_FILES,
    stage: int = 1,
    network_helper_binary_path: Path | None = None,
    python_dir: Path | None = None,
    venv_dir: Path | None = None,
    web_dir: Path | None = None,
    models_manifest: Path | None = None,
    models: Sequence[dict[str, Any]] | None = None,
    bytecode_required_modules: Sequence[str] | None = None,
    bytecode_python_executable: Path | None = None,
) -> PackageResult:
    """Pack a Stage 1 or Stage 2 Silvasonic release bundle into a ``.tar.zst`` tarball."""
    if stage not in (1, 2):
        raise ReleaseBuildError(f"unsupported release stage {stage!r}; expected 1 or 2")
    if stage == 1 and network_helper_binary_path is not None:
        raise ReleaseBuildError("Stage 1 releases do not include bin/silvasonic-network-helper")
    if arch not in ARCH_TO_TARGET:
        expected = sorted(ARCH_TO_TARGET)
        raise ReleaseBuildError(f"unsupported arch {arch!r}; expected one of {expected}")
    if not binary_path.is_file():
        raise ReleaseBuildError(f"release binary is missing: {binary_path}")
    verify_binary_architecture(binary_path, arch, require_elf=False)
    if network_helper_binary_path is not None:
        if not network_helper_binary_path.is_file():
            raise ReleaseBuildError(
                f"network-helper release binary is missing: {network_helper_binary_path}"
            )
        verify_binary_architecture(network_helper_binary_path, arch, require_elf=False)

    version = read_workspace_version(repo_root)
    full_commit = resolve_commit(repo_root, commit)
    short_sha = full_commit[:8]
    release_id = f"{version}+{short_sha}"
    target_arch = ARCH_TO_TARGET[arch]

    if built_at is None:
        source_epoch = os.environ.get("SOURCE_DATE_EPOCH")
        if source_epoch is not None and source_epoch.isdigit():
            ts = dt.datetime.fromtimestamp(int(source_epoch), tz=dt.UTC)
        else:
            ts = dt.datetime.now(dt.UTC).replace(microsecond=0)
        built_at_str = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        built_at_str = built_at
    mtime = _parse_iso_epoch(built_at_str)

    if stage == 1:
        effective_required = (
            REQUIRED_NATIVE_FILES
            if isinstance(required_files, _DefaultRequiredSentinel)
            else required_files
        )
        contracts = read_contract_versions(repo_root, contract_names=STAGE1_CONTRACTS)

        # Assemble all packaged files: binary + deploy/native/**
        entries: dict[str, Path] = {"bin/silvasonic-recorder": binary_path}
        for rel_path, src_path in _collect_native_files(repo_root):
            entries[rel_path] = src_path

        if effective_required is not None:
            missing = [req for req in effective_required if req not in entries]
            if missing:
                raise ReleaseBuildError(f"missing required release file(s): {', '.join(missing)}")

        # Compute manifest artifacts in deterministic sorted path order.
        artifacts: list[dict[str, Any]] = []
        file_payloads: list[tuple[str, bytes, int]] = []
        for rel_path in sorted(entries):
            src_path = entries[rel_path]
            data = src_path.read_bytes()
            executable = is_executable_artifact(rel_path, src_path)
            mode = 0o755 if executable else 0o644
            artifacts.append(
                {
                    "path": rel_path,
                    "kind": classify_artifact_kind(rel_path, stage=1),
                    "size_bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "executable": executable,
                }
            )
            file_payloads.append((rel_path, data, mode))

        manifest: dict[str, Any] = {
            "contract_version": 1,
            "version": version,
            "commit": full_commit,
            "built_at": built_at_str,
            "target_arch": target_arch,
            "target_os": target_os,
            "contracts": contracts,
            "artifacts": artifacts,
        }
        manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        file_payloads.append(("manifest.json", manifest_bytes, 0o644))
        file_payloads.sort(key=lambda item: item[0])

        # Build deterministic uncompressed tar in memory, then zstd-compress.
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel_path, data, mode in file_payloads:
                info = tarfile.TarInfo(name=rel_path)
                info.size = len(data)
                info.mode = mode
                info.mtime = mtime
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                tf.addfile(info, io.BytesIO(data))

        compressed = _compress_zstd(tar_buf.getvalue())

        output_dir.mkdir(parents=True, exist_ok=True)
        tarball_name = f"silvasonic-{release_id}-linux-{arch}.tar.zst"
        tarball_path = output_dir / tarball_name
        tmp_path = output_dir / f".{tarball_name}.tmp.{os.getpid()}"
        try:
            tmp_path.write_bytes(compressed)
            tmp_path.chmod(0o644)
            os.replace(tmp_path, tarball_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

        return PackageResult(
            release_id=release_id,
            version=version,
            commit=full_commit,
            arch=arch,
            target_arch=target_arch,
            tarball_path=tarball_path,
            tarball_sha256=hashlib.sha256(compressed).hexdigest(),
            artifact_count=len(artifacts),
            stage=1,
            min_schema_version=None,
            model_count=0,
        )

    # --- Stage 2 full-stack station bundle (S11-1, D-A, A1-A4) ---
    resolved_python_dir = (
        python_dir if python_dir is not None else DEFAULT_RELEASE_ROOT / release_id / "python"
    )
    resolved_venv_dir = (
        venv_dir if venv_dir is not None else DEFAULT_RELEASE_ROOT / release_id / "venv"
    )
    resolved_web_dir = web_dir if web_dir is not None else repo_root / "web" / "build"

    contracts = read_contract_versions(repo_root, contract_names=STAGE2_CONTRACTS)
    min_schema_version = read_min_schema_version(repo_root)
    model_entries = read_model_assets(
        repo_root=repo_root,
        venv_dir=resolved_venv_dir,
        models_manifest=models_manifest,
        models=models,
    )

    stage2_entries: dict[str, Path] = {"bin/silvasonic-recorder": binary_path}
    if network_helper_binary_path is not None:
        stage2_entries["bin/silvasonic-network-helper"] = network_helper_binary_path
    for rel_path, src_path in _collect_native_files(repo_root):
        stage2_entries[rel_path] = src_path
    for rel_path, src_path in _collect_python_env_files(resolved_python_dir, resolved_venv_dir):
        stage2_entries[rel_path] = src_path
    for rel_path, src_path in _collect_web_files(resolved_web_dir):
        stage2_entries[rel_path] = src_path
    for rel_path, src_path in _collect_share_files(repo_root):
        stage2_entries[rel_path] = src_path

    release_env_bytes = f"SILVASONIC_RELEASE_VERSION={release_id}\n".encode()
    inline_artifacts: dict[str, bytes] = {"release.env": release_env_bytes}

    all_artifact_paths = set(stage2_entries) | set(inline_artifacts)
    effective_required = (
        REQUIRED_STAGE2_FILES
        if isinstance(required_files, _DefaultRequiredSentinel)
        else required_files
    )
    if effective_required is not None:
        missing = [req for req in effective_required if req not in all_artifact_paths]
        if missing:
            raise ReleaseBuildError(f"missing required release file(s): {', '.join(missing)}")

    _validate_pyvenv_cfg_home(resolved_venv_dir, release_id)
    venv_python_src = stage2_entries.get("venv/bin/python")
    if venv_python_src is not None and not os.access(venv_python_src, os.X_OK):
        raise ReleaseBuildError(f"venv/bin/python is not executable: {venv_python_src}")

    for rel_path in sorted(all_artifact_paths):
        _validate_artifact_path(rel_path)

    artifacts = []
    file_entries: list[tuple[str, Path, int, int, str]] = []
    inline_entries: list[tuple[str, bytes, int]] = []
    for rel_path in sorted(all_artifact_paths):
        if rel_path in inline_artifacts:
            data = inline_artifacts[rel_path]
            size_bytes = len(data)
            sha256 = hashlib.sha256(data).hexdigest()
            executable = False
            mode = 0o644
            inline_entries.append((rel_path, data, mode))
        else:
            src_path = stage2_entries[rel_path]
            size_bytes, sha256 = _file_size_and_sha256(src_path)
            executable = is_executable_artifact(rel_path, src_path)
            mode = 0o755 if executable else 0o644
            file_entries.append((rel_path, src_path, mode, size_bytes, sha256))
        artifacts.append(
            {
                "path": rel_path,
                "kind": classify_artifact_kind(rel_path, stage=2),
                "size_bytes": size_bytes,
                "sha256": sha256,
                "executable": executable,
            }
        )

    manifest = {
        "contract_version": 1,
        "version": version,
        "commit": full_commit,
        "built_at": built_at_str,
        "target_arch": target_arch,
        "target_os": target_os,
        "min_schema_version": min_schema_version,
        "contracts": contracts,
        "artifacts": artifacts,
        "models": model_entries,
    }
    if not is_stage2_manifest(manifest):
        raise ReleaseBuildError("Stage 2 release manifest must contain python_env artefacts")

    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    inline_entries.append(("manifest.json", manifest_bytes, 0o644))

    output_dir.mkdir(parents=True, exist_ok=True)
    tarball_name = f"silvasonic-{release_id}-linux-{arch}.tar.zst"
    tarball_path = output_dir / tarball_name
    tmp_path = output_dir / f".{tarball_name}.tmp.{os.getpid()}"
    try:
        tarball_sha256 = _write_stage2_tarball(
            file_entries=file_entries,
            inline_entries=inline_entries,
            mtime=mtime,
            tmp_zst_path=tmp_path,
        )
        tmp_path.chmod(0o644)
        verify_tarball_bytecode(
            tmp_path,
            repo_root=repo_root,
            required_modules=bytecode_required_modules,
            python_executable=bytecode_python_executable,
        )
        os.replace(tmp_path, tarball_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    return PackageResult(
        release_id=release_id,
        version=version,
        commit=full_commit,
        arch=arch,
        target_arch=target_arch,
        tarball_path=tarball_path,
        tarball_sha256=tarball_sha256,
        artifact_count=len(artifacts),
        stage=2,
        min_schema_version=min_schema_version,
        model_count=len(model_entries),
    )


def _default_arch() -> str:
    machine = platform.machine().lower()
    if machine not in MACHINE_TO_ARCH:
        raise ReleaseBuildError(f"unsupported host architecture: {machine!r}")
    return MACHINE_TO_ARCH[machine]


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/build_release.py``."""
    parser = argparse.ArgumentParser(
        description="Build and pack a Silvasonic native release tarball (.tar.zst).",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--stage",
        type=int,
        choices=(1, 2),
        default=1,
        help="Release stage: 1 = Stage 1 Recorder-only (default), 2 = Stage 2 full station bundle.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root containing pyproject.toml, contracts/, config/, and deploy/native/.",
    )
    parser.add_argument(
        "--arch",
        choices=sorted(ARCH_TO_TARGET),
        default=None,
        help="Target tarball architecture (defaults to host architecture).",
    )
    parser.add_argument(
        "--commit",
        default=None,
        help="40-character lowercase Git commit SHA (defaults to git HEAD).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROJECT_ROOT / ".tmp" / "releases",
        help="Directory where the .tar.zst tarball is written.",
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=None,
        help="Use a pre-built silvasonic-recorder binary instead of running cargo build.",
    )
    parser.add_argument(
        "--network-helper-binary",
        type=Path,
        default=None,
        help=(
            "Stage 2: use a pre-built silvasonic-network-helper binary instead of running "
            "cargo build (must be paired with --binary)."
        ),
    )
    parser.add_argument(
        "--release-root",
        type=Path,
        default=None,
        help=(
            f"Stage 2 parent directory for <version>+<sha>/{{python,venv}} "
            f"(default: {DEFAULT_RELEASE_ROOT})."
        ),
    )
    parser.add_argument(
        "--python-dir",
        type=Path,
        default=None,
        help="Stage 2 pre-built standalone python/ directory.",
    )
    parser.add_argument(
        "--venv-dir",
        type=Path,
        default=None,
        help="Stage 2 pre-built station venv/ directory.",
    )
    parser.add_argument(
        "--build-venv",
        action="store_true",
        help="Stage 2: run scripts/build_venv.py to build python/ and venv/ before packaging.",
    )
    parser.add_argument(
        "--uv-bin",
        default="uv",
        help="Stage 2: path or name of the uv binary passed to scripts/build_venv.py.",
    )
    parser.add_argument(
        "--web-dir",
        type=Path,
        default=None,
        help="Stage 2 static SvelteKit build directory (defaults to <repo-root>/web/build).",
    )
    parser.add_argument(
        "--models-manifest",
        type=Path,
        default=None,
        help=(
            "Stage 2 JSON file containing exported ModelAsset entries "
            "(defaults to scripts/model_assets.py export-manifest)."
        ),
    )
    parser.add_argument(
        "--built-at",
        default=None,
        help="Explicit UTC RFC 3339 build timestamp (for deterministic builds).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Pass --offline to cargo build (and scripts/build_venv.py when --build-venv is set).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Pass -j <N> to cargo build.",
    )
    parser.add_argument(
        "--cargo-home",
        type=Path,
        default=None,
        help="Optional CARGO_HOME directory for cargo build.",
    )
    parser.add_argument(
        "--target-dir",
        type=Path,
        default=None,
        help="Optional CARGO_TARGET_DIR for cargo build.",
    )
    parser.add_argument(
        "--verify-debian13-abi",
        action="store_true",
        help="Verify the binary's DT_NEEDED libraries and symbol versions fit Debian 13.",
    )
    parser.add_argument(
        "--allow-missing-r2a-units",
        action="store_true",
        help="Stage 1 only: allow packaging when R2a's systemd/udev/tmpfiles files are absent.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success and 1 on error."""
    args = build_parser().parse_args(argv)
    try:
        if args.stage == 1:
            stage2_flags = [
                flag
                for flag, val in (
                    ("--network-helper-binary", args.network_helper_binary),
                    ("--release-root", args.release_root),
                    ("--python-dir", args.python_dir),
                    ("--venv-dir", args.venv_dir),
                    ("--web-dir", args.web_dir),
                    ("--models-manifest", args.models_manifest),
                    ("--build-venv", args.build_venv or None),
                )
                if val is not None
            ]
            if stage2_flags:
                raise ReleaseBuildError(
                    f"Stage 2 option(s) {', '.join(stage2_flags)} require --stage 2"
                )
        elif args.allow_missing_r2a_units:
            raise ReleaseBuildError("--allow-missing-r2a-units is only valid with --stage 1")

        repo_root: Path = args.repo_root
        arch = args.arch or _default_arch()
        version = read_workspace_version(repo_root)
        commit = resolve_commit(repo_root, args.commit)
        release_id = f"{version}+{commit[:8]}"

        network_helper_binary_path: Path | None = None
        if args.stage == 1:
            if args.binary is not None:
                binary_path = args.binary
            else:
                binary_path = build_recorder_binary(
                    repo_root=repo_root,
                    release_id=release_id,
                    arch=arch,
                    offline=args.offline,
                    jobs=args.jobs,
                    cargo_home=args.cargo_home,
                    target_dir=args.target_dir,
                )
        else:
            if (args.binary is None) != (args.network_helper_binary is None):
                given = "--binary" if args.binary is not None else "--network-helper-binary"
                missing = "--network-helper-binary" if args.binary is not None else "--binary"
                raise ReleaseBuildError(
                    f"Stage 2 build with {given} also requires {missing} "
                    "(pass both pre-built binaries or omit both to build with cargo)"
                )
            if args.binary is not None and args.network_helper_binary is not None:
                binary_path = args.binary
                network_helper_binary_path = args.network_helper_binary
            else:
                binary_path, network_helper_binary_path = build_stage2_binaries(
                    repo_root=repo_root,
                    release_id=release_id,
                    arch=arch,
                    offline=args.offline,
                    jobs=args.jobs,
                    cargo_home=args.cargo_home,
                    target_dir=args.target_dir,
                )

        if args.verify_debian13_abi:
            verify_debian13_abi(binary_path, expected_arch=arch)
            if network_helper_binary_path is not None:
                verify_network_helper_debian13_abi(network_helper_binary_path, expected_arch=arch)

        if args.stage == 1:
            required: tuple[str, ...] | None = (
                (
                    "deploy/native/install.py",
                    "deploy/native/accept_recorder.py",
                )
                if args.allow_missing_r2a_units
                else REQUIRED_NATIVE_FILES
            )
            result = package_release(
                repo_root=repo_root,
                binary_path=binary_path,
                arch=arch,
                commit=commit,
                output_dir=args.output_dir,
                built_at=args.built_at,
                required_files=required,
                stage=1,
            )
        else:
            release_root = args.release_root or DEFAULT_RELEASE_ROOT
            python_dir = args.python_dir
            venv_dir = args.venv_dir
            if args.build_venv:
                if python_dir is not None or venv_dir is not None:
                    raise ReleaseBuildError(
                        "--build-venv cannot be combined with --python-dir or --venv-dir"
                    )
                python_dir, venv_dir = build_stage2_venv(
                    repo_root=repo_root,
                    release_root=release_root,
                    version=version,
                    commit=commit,
                    arch=arch,
                    uv_bin=args.uv_bin,
                    offline=args.offline,
                )
            else:
                if python_dir is None:
                    python_dir = release_root / release_id / "python"
                if venv_dir is None:
                    venv_dir = release_root / release_id / "venv"

            result = package_release(
                repo_root=repo_root,
                binary_path=binary_path,
                network_helper_binary_path=network_helper_binary_path,
                arch=arch,
                commit=commit,
                output_dir=args.output_dir,
                built_at=args.built_at,
                stage=2,
                python_dir=python_dir,
                venv_dir=venv_dir,
                web_dir=args.web_dir,
                models_manifest=args.models_manifest,
            )
    except ReleaseBuildError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 1,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                indent=2,
            )
        )
        return 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 1,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                indent=2,
            )
        )
        return 1

    output_payload: dict[str, Any] = {
        "ok": True,
        "release_id": result.release_id,
        "version": result.version,
        "commit": result.commit,
        "arch": result.arch,
        "target_arch": result.target_arch,
        "tarball_path": str(result.tarball_path),
        "tarball_sha256": result.tarball_sha256,
        "artifact_count": result.artifact_count,
    }
    if result.stage == 2:
        output_payload["stage"] = 2
        output_payload["min_schema_version"] = result.min_schema_version
        output_payload["model_count"] = result.model_count
    print(json.dumps(output_payload, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
