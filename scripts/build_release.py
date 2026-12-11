#!/usr/bin/env python3
"""Build and package a Stage 1 Silvasonic native Recorder release tarball.

Produces ``silvasonic-<version>+<sha>-linux-<arch>.tar.zst`` for ``arm64`` or
``amd64`` containing:

* ``bin/silvasonic-recorder`` (release build, ``--locked``, stripped)
* ``deploy/native/**`` as checked into the repository
* ``manifest.json`` conforming to ``contracts/release-manifest/schema.json``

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
import tomllib
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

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

#: Native deployment files required in a complete Stage 1 release tarball.
REQUIRED_NATIVE_FILES: tuple[str, ...] = (
    "deploy/native/install.py",
    "deploy/native/accept_recorder.py",
    "deploy/native/handover.py",
    "deploy/native/systemd/silvasonic-recorder@.service",
    "deploy/native/systemd/silvasonic-capture.slice",
    "deploy/native/udev/90-silvasonic-recorder.rules",
    "deploy/native/tmpfiles/silvasonic.conf",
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

_HELP_EPILOG = """exit codes:
  0  success
  1  build, verification, or unexpected internal error (JSON on stdout)
  2  CLI usage error
"""

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SEMVER_BASE_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
_VER_NEED_RE = re.compile(r"\bName:\s+([A-Z]+)_([0-9][0-9.]*[A-Za-z0-9._]*|PRIVATE)\b")
_SKIPPED_NAMES = frozenset({"__pycache__", ".DS_Store"})
_SKIPPED_SUFFIXES = (".pyc", ".pyo")


class ReleaseBuildError(RuntimeError):
    """Raised when building, verifying, or packaging a release fails."""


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


def read_contract_versions(repo_root: Path) -> dict[str, str]:
    """Read semantic contract versions from ``contracts/<name>/schema.json``."""
    versions: dict[str, str] = {}
    for name in STAGE1_CONTRACTS:
        schema_file = repo_root / "contracts" / name / "schema.json"
        if not schema_file.is_file():
            raise ReleaseBuildError(f"missing contract schema: {schema_file}")
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        version = schema.get("x-contract-version")
        if not isinstance(version, str) or not version:
            raise ReleaseBuildError(f"missing x-contract-version in {schema_file}")
        versions[name] = version
    return dict(sorted(versions.items()))


def classify_artifact_kind(rel_path: str) -> str:
    """Map a release-relative POSIX path to a ``release-manifest`` ``ArtifactKind``."""
    if rel_path.startswith("bin/"):
        return "binary"
    if rel_path.startswith("deploy/native/systemd/"):
        return "systemd_unit"
    if rel_path.startswith("deploy/native/udev/"):
        return "udev_rule"
    if rel_path.startswith("deploy/native/tmpfiles/"):
        return "tmpfiles_conf"
    return "other"


def is_executable_artifact(rel_path: str, source_path: Path) -> bool:
    """Return whether ``rel_path`` should be installed with executable permissions (0755)."""
    if rel_path.startswith("bin/"):
        return True
    if rel_path.startswith("deploy/native/") and rel_path.endswith(".py"):
        return True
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


def check_debian13_abi_outputs(readelf_d: str, readelf_v: str, ldd_out: str) -> list[str]:
    """Validate ``readelf -d -W``, ``readelf -V -W``, and ``ldd`` output against Debian 13."""
    errors: list[str] = []
    needed = set(_NEEDED_RE.findall(readelf_d))

    for soname in sorted(needed):
        if soname not in DEBIAN13_ALLOWED_NEEDED:
            errors.append(
                f"unexpected DT_NEEDED library {soname!r} "
                f"(allowed on Debian 13: {sorted(DEBIAN13_ALLOWED_NEEDED)})"
            )

    for soname in sorted(DEBIAN13_REQUIRED_NEEDED - needed):
        errors.append(
            f"missing required DT_NEEDED library {soname!r} "
            f"(required on Debian 13: {sorted(DEBIAN13_REQUIRED_NEEDED)})"
        )

    for family, ver_str in _VER_NEED_RE.findall(readelf_v):
        if ver_str == "PRIVATE":
            errors.append(f"forbidden private symbol version {family}_{ver_str}")
            continue
        ceiling = DEBIAN13_MAX_SYMBOL_VERSIONS.get(family)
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


def verify_debian13_abi(binary_path: Path, *, expected_arch: str | None = None) -> None:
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

    errors = check_debian13_abi_outputs(proc_d.stdout, proc_v.stdout, proc_ldd.stdout)
    if errors:
        joined = "; ".join(errors)
        raise ReleaseBuildError(f"Debian 13 ABI check failed for {binary_path}: {joined}")


def _append_existing_dirs(existing: str, candidates: tuple[str, ...]) -> str:
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    for directory in candidates:
        if directory not in parts and Path(directory).is_dir():
            parts.append(directory)
    return os.pathsep.join(parts)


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
    if arch is not None:
        host_arch = _default_arch()
        if arch != host_arch:
            raise ReleaseBuildError(
                f"cannot natively compile for --arch {arch!r} on host architecture "
                f"{host_arch!r}; build on a matching host or pass --binary <path>"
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

    cmd = ["cargo", "build", "--release", "--locked", "-p", "silvasonic-recorder"]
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
    binary_path = resolved_target / "release" / "silvasonic-recorder"
    if not binary_path.is_file():
        raise ReleaseBuildError(f"built binary not found at {binary_path}")
    return binary_path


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


def package_release(
    *,
    repo_root: Path,
    binary_path: Path,
    arch: str,
    commit: str,
    output_dir: Path,
    built_at: str | None = None,
    target_os: str = "debian-13",
    required_files: tuple[str, ...] | None = REQUIRED_NATIVE_FILES,
) -> PackageResult:
    """Pack ``binary_path``, ``deploy/native/**``, and ``manifest.json`` into a ``.tar.zst``."""
    if arch not in ARCH_TO_TARGET:
        expected = sorted(ARCH_TO_TARGET)
        raise ReleaseBuildError(f"unsupported arch {arch!r}; expected one of {expected}")
    if not binary_path.is_file():
        raise ReleaseBuildError(f"release binary is missing: {binary_path}")
    verify_binary_architecture(binary_path, arch, require_elf=False)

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

    contracts = read_contract_versions(repo_root)

    # Assemble all packaged files: binary + deploy/native/**
    entries: dict[str, Path] = {"bin/silvasonic-recorder": binary_path}
    for rel_path, src_path in _collect_native_files(repo_root):
        entries[rel_path] = src_path

    if required_files is not None:
        missing = [req for req in required_files if req not in entries]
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
                "kind": classify_artifact_kind(rel_path),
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
    )


def _default_arch() -> str:
    machine = platform.machine().lower()
    if machine not in MACHINE_TO_ARCH:
        raise ReleaseBuildError(f"unsupported host architecture: {machine!r}")
    return MACHINE_TO_ARCH[machine]


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/build_release.py``."""
    parser = argparse.ArgumentParser(
        description="Build and pack a Silvasonic native Recorder release tarball (.tar.zst).",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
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
        "--built-at",
        default=None,
        help="Explicit UTC RFC 3339 build timestamp (for deterministic builds).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Pass --offline to cargo build.",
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
        help="Allow packaging when R2a's systemd/udev/tmpfiles files are not in the tree yet.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success and 1 on error."""
    args = build_parser().parse_args(argv)
    try:
        arch = args.arch or _default_arch()
        version = read_workspace_version(PROJECT_ROOT)
        commit = resolve_commit(PROJECT_ROOT, args.commit)
        release_id = f"{version}+{commit[:8]}"

        if args.binary is not None:
            binary_path = args.binary
        else:
            binary_path = build_recorder_binary(
                repo_root=PROJECT_ROOT,
                release_id=release_id,
                arch=arch,
                offline=args.offline,
                jobs=args.jobs,
                cargo_home=args.cargo_home,
                target_dir=args.target_dir,
            )

        if args.verify_debian13_abi:
            verify_debian13_abi(binary_path, expected_arch=arch)

        required: tuple[str, ...] = (
            (
                "deploy/native/install.py",
                "deploy/native/accept_recorder.py",
                "deploy/native/handover.py",
            )
            if args.allow_missing_r2a_units
            else REQUIRED_NATIVE_FILES
        )
        result = package_release(
            repo_root=PROJECT_ROOT,
            binary_path=binary_path,
            arch=arch,
            commit=commit,
            output_dir=args.output_dir,
            built_at=args.built_at,
            required_files=required,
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

    print(
        json.dumps(
            {
                "ok": True,
                "release_id": result.release_id,
                "version": result.version,
                "commit": result.commit,
                "arch": result.arch,
                "target_arch": result.target_arch,
                "tarball_path": str(result.tarball_path),
                "tarball_sha256": result.tarball_sha256,
                "artifact_count": result.artifact_count,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
