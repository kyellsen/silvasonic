"""Stage 2 release bundle building, content-keyed caching, and derived repacking (R2, R4).

The Stage 2 bundle is built once per content of its inputs for the host's
architecture via ``scripts/build_release.py --stage 2`` inside the pinned
Debian 13 Rust container and cached below ``.tmp/box-bundles/``. Setting
``SILVASONIC_BOX_BUNDLE=<path>`` uses a finished bundle directly.

A second release for update tests (R2) is created by :func:`repack_bundle`
without running a second Cargo/venv/web build: because ``<version>+<sha8>``
keeps the exact same byte length when replacing the 8-character commit prefix,
repacking updates ``manifest.json``, ``release.env``, ``venv/pyvenv.cfg``,
``venv/bin/*`` script shebangs, and the contiguous embedded release string in
``bin/silvasonic-recorder`` and ``bin/silvasonic-network-helper`` while
recomputing every modified artifact's SHA-256
and size. The same repacker builds the offline stand-in models bundle, the
failing-service update bundle (R4c), and the additive schema-upgrade bundle
(R4e/R4f).
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import importlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import time
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: Multi-arch Debian 13 (Trixie) slim base image digest (pinned in stage2-bundle.yml).
DEBIAN13_IMAGE: str = (
    "docker.io/library/debian:trixie-slim"
    "@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
)

#: Multi-arch Debian 13 (Trixie) Rust builder digest (pinned in stage2-bundle.yml).
RUST_DEBIAN13_IMAGE: str = (
    "docker.io/library/rust:1.100-slim-trixie"
    "@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578"
)

#: Multi-arch uv image pinned to match services/*/Containerfile and stage2-bundle.yml.
UV_IMAGE: str = "ghcr.io/astral-sh/uv:0.13.13"

#: Environment variable supplying a finished Stage 2 bundle tarball.
BOX_BUNDLE_ENV: str = "SILVASONIC_BOX_BUNDLE"

#: Environment variable supplying the prepared derived-bundles manifest JSON (D3, M1).
BOX_DERIVED_MANIFEST_ENV: str = "SILVASONIC_BOX_DERIVED_MANIFEST"

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MACHINE_TO_ARCH: dict[str, str] = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
}
_CHUNK_BYTES = 1024 * 1024

#: Station packages shipped inside Stage 2 venvs (mirrors scripts/build_venv.py).
_STATION_PACKAGE_DIRS: tuple[str, ...] = (
    "packages/core",
    "packages/apikit",
    "packages/analysis",
    "services/controller",
    "services/processor",
    "services/api",
    "services/birdnet",
    "services/bats",
    "services/fleet-agent",
    "services/network-helper",
)

_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        ".tmp",
        ".svelte-kit",
        "node_modules",
        "build",
        "e2e",
        "test-results",
        "tests",
        "target",
    }
)


class BoxError(RuntimeError):
    """Raised when a station-in-a-box image, bundle, or container operation fails."""


@dataclasses.dataclass(frozen=True)
class BundleInfo:
    """Parsed metadata of a Stage 2 release bundle tarball."""

    tarball_path: Path
    version: str
    commit: str
    release_id: str
    target_arch: str
    min_schema_version: int


@dataclasses.dataclass(frozen=True)
class DerivedBundleSet:
    """Prepared Stage 2 base bundle, offline models cache, and derived test variants (M1)."""

    base_bundle: Path
    models_cache: Path
    release_a: BundleInfo
    release_b: BundleInfo
    release_b_failing: BundleInfo
    release_b_schema: BundleInfo
    release_prev: BundleInfo | None


def acquire_lock_bounded(
    lock_fh: Any,
    *,
    timeout_s: float = 900.0,
    label: str = "station-box",
) -> None:
    """Acquire an exclusive ``fcntl.flock`` within ``timeout_s`` or raise :class:`BoxError`."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BoxError(f"timed out after {timeout_s}s waiting for {label} lock") from None
            time.sleep(min(0.05, remaining))


def host_arch() -> str:
    """Return the host tarball architecture token (``amd64`` or ``arm64``)."""
    machine = platform.machine().lower()
    arch = _MACHINE_TO_ARCH.get(machine)
    if arch is None:
        raise BoxError(f"unsupported host architecture for station box: {machine!r}")
    return arch


def resolve_prebuilt_bundle(env: Mapping[str, str] | None = None) -> Path | None:
    """Return the pre-built bundle path from ``SILVASONIC_BOX_BUNDLE``, or ``None``."""
    source = os.environ if env is None else env
    raw = source.get(BOX_BUNDLE_ENV, "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_file():
        raise BoxError(f"{BOX_BUNDLE_ENV} points to a missing file: {path}")
    return path.resolve()


def _git_ignored_paths(repo_root: Path) -> frozenset[Path]:
    """Return the files and directories Git ignores; empty outside a repository.

    A build writes generated files beside its sources (``web/src/lib/paraglide``).
    They follow from the inputs and are absent in a fresh clone.
    """
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0:
        return frozenset()
    return frozenset(repo_root / rel for rel in proc.stdout.split("\0") if rel)


def _hash_tree(digest: Any, root: Path, rel_root: Path, ignored: frozenset[Path]) -> None:
    """Update ``digest`` deterministically with every regular file Git does not ignore."""
    if not rel_root.exists():
        return
    if rel_root.is_file():
        rel = rel_root.relative_to(root).as_posix()
        digest.update(f"F:{rel}\0".encode())
        with rel_root.open("rb") as fh:
            while chunk := fh.read(_CHUNK_BYTES):
                digest.update(chunk)
        digest.update(b"\0")
        return

    for dirpath, dirnames, filenames in os.walk(rel_root, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIR_NAMES and dp / d not in ignored
        )
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")) or fname == ".DS_Store":
                continue
            fpath = dp / fname
            if fpath in ignored or not fpath.is_file() or fpath.is_symlink():
                continue
            rel = fpath.relative_to(root).as_posix()
            digest.update(f"F:{rel}\0".encode())
            with fpath.open("rb") as fh:
                while chunk := fh.read(_CHUNK_BYTES):
                    digest.update(chunk)
            digest.update(b"\0")


def compute_bundle_content_key(
    repo_root: Path,
    *,
    arch: str,
    builder_containerfile: Path | None = None,
) -> str:
    """Compute a 16-hex-char content key over every input of a Stage 2 release bundle.

    Depends strictly on the bundle's inputs, target architecture, pinned
    builder images, and ``Containerfile.builder`` (not on the Git commit SHA)
    so docs-only commits reuse the built tarball while builder changes
    invalidate it (R2, L1, L4).
    """
    digest = hashlib.sha256()
    digest.update(f"arch={arch}\n".encode())
    digest.update(f"builder={RUST_DEBIAN13_IMAGE}\nuv={UV_IMAGE}\n".encode())

    builder_cf = (
        Path(__file__).resolve().parent / "assets" / "Containerfile.builder"
        if builder_containerfile is None
        else builder_containerfile
    )
    if builder_cf.is_file():
        digest.update(b"BUILDER_CF\0")
        digest.update(builder_cf.read_bytes())
        digest.update(b"\0")

    single_files = (
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".node-version",
        "Cargo.toml",
        "Cargo.lock",
        "docs/api/openapi.yaml",
        "config/defaults.yml",
        "scripts/build_release.py",
        "scripts/build_venv.py",
        "scripts/model_assets.py",
    )
    ignored = _git_ignored_paths(repo_root)
    for rel in single_files:
        _hash_tree(digest, repo_root, repo_root / rel, ignored)

    input_dirs = (
        "crates",
        "config/profiles",
        "contracts",
        "deploy/native",
        "web",
        *_STATION_PACKAGE_DIRS,
    )
    for rel_dir in input_dirs:
        _hash_tree(digest, repo_root, repo_root / rel_dir, ignored)

    return digest.hexdigest()[:16]


def compute_derived_cache_key(base_tarball: Path, *, bundle_module: Path | None = None) -> str:
    """Compute a 16-hex-char cache key combining ``base_tarball`` and repacker code (L4)."""
    digest = hashlib.sha256()
    with base_tarball.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    digest.update(b"\0")
    mod_path = Path(__file__).resolve() if bundle_module is None else bundle_module
    digest.update(mod_path.read_bytes())
    return digest.hexdigest()[:16]


def web_build_is_fresh(repo_root: Path) -> bool:
    """Return True iff ``web/build/index.html`` exists and is newer than all ``web/`` inputs."""
    web_dir = repo_root / "web"
    index_html = web_dir / "build" / "index.html"
    if not index_html.is_file():
        return False
    build_mtime = index_html.stat().st_mtime
    for dirpath, dirnames, filenames in os.walk(web_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIR_NAMES)
        dp = Path(dirpath)
        for fname in sorted(filenames):
            if fname == ".DS_Store":
                continue
            fpath = dp / fname
            if not fpath.is_file() or fpath.is_symlink():
                continue
            if fpath.stat().st_mtime > build_mtime:
                return False
    return True


def derive_higher_version(version: str) -> str:
    """Return a SemVer above ``version`` with the same length (next major version)."""
    major, dot, rest = version.partition(".")
    higher = f"{int(major) + 1}{dot}{rest}"
    if len(higher) != len(version):
        raise BoxError(f"no higher version of the same length for {version!r}")
    return higher


def derive_second_commit(commit: str) -> str:
    """Derive a deterministic, valid 40-hex commit SHA whose 8-char prefix differs."""
    clean = commit.strip().lower()
    if not _COMMIT_RE.match(clean):
        raise BoxError(f"invalid commit SHA: {commit!r}")
    flipped = "".join("0" if ch == "f" else f"{int(ch, 16) + 1:x}" for ch in clean[:8])
    return flipped + clean[8:]


def _decompress_zstd_to_file(src_zst: Path, dst_tar: Path, *, timeout: float = 300.0) -> None:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        with stdlib_zstd.open(src_zst, "rb") as in_fh, dst_tar.open("wb") as out_fh:
            shutil.copyfileobj(in_fh, out_fh, _CHUNK_BYTES)
        return
    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise BoxError("zstd CLI is required to decompress .tar.zst on Python <3.14")
    try:
        proc = subprocess.run(
            [zstd_bin, "-q", "-d", "-f", "-o", str(dst_tar), str(src_zst)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"zstd decompression timed out after {timeout}s for {src_zst}") from exc
    if proc.returncode != 0:
        raise BoxError(f"zstd decompression failed for {src_zst}: {proc.stderr.strip()}")


def _compress_file_to_zstd(src_tar: Path, dst_zst: Path, *, timeout: float = 300.0) -> None:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        compressor = stdlib_zstd.ZstdCompressor()
        with src_tar.open("rb") as in_fh, dst_zst.open("wb") as out_fh:
            while chunk := in_fh.read(_CHUNK_BYTES):
                compressed: bytes = compressor.compress(chunk)
                if compressed:
                    out_fh.write(compressed)
            tail: bytes = compressor.flush()
            if tail:
                out_fh.write(tail)
        return
    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise BoxError("zstd CLI is required to compress .tar.zst on Python <3.14")
    try:
        proc = subprocess.run(
            [zstd_bin, "-q", "-3", "-f", "-o", str(dst_zst), str(src_tar)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"zstd compression timed out after {timeout}s for {src_tar}") from exc
    if proc.returncode != 0:
        raise BoxError(f"zstd compression failed for {src_tar}: {proc.stderr.strip()}")


def read_bundle_info(tarball_path: Path) -> BundleInfo:
    """Read ``manifest.json`` from a Stage 2 tarball and return its metadata."""
    tmp_tar = tarball_path.with_name(f".{tarball_path.name}.inspect.{os.getpid()}.tar")
    try:
        _decompress_zstd_to_file(tarball_path, tmp_tar)
        with tarfile.open(tmp_tar, mode="r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            if mf_fh is None:
                raise BoxError(f"manifest.json missing from {tarball_path}")
            manifest = json.loads(mf_fh.read().decode("utf-8"))
    finally:
        if tmp_tar.exists():
            tmp_tar.unlink()

    version = str(manifest["version"])
    commit = str(manifest["commit"])
    min_schema = int(manifest.get("min_schema_version") or 1)
    return BundleInfo(
        tarball_path=tarball_path,
        version=version,
        commit=commit,
        release_id=f"{version}+{commit[:8]}",
        target_arch=str(manifest["target_arch"]),
        min_schema_version=min_schema,
    )


def create_standin_models_cache(cache_dir: Path) -> tuple[list[dict[str, Any]], Path]:
    """Build deterministic offline stand-in model assets (one direct + one wheel archive).

    Uses unreachable ``https://127.0.0.1:1/`` URLs so ``install.py --offline-models
    --models-cache <dir>`` proves local verification and staging without touching
    the network (same pattern as ``stage2-bundle.yml`` Proof 6).
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    direct_bytes = b"SILVASONIC-BOX-STANDIN-DIRECT-MODEL\n" * 16
    member_bytes = b"SILVASONIC-BOX-STANDIN-ARCHIVE-MEMBER\n" * 16

    direct_rel = "birdnet/box-standin-direct.onnx"
    direct_path = cache_dir / direct_rel
    direct_path.parent.mkdir(parents=True, exist_ok=True)
    direct_path.write_bytes(direct_bytes)

    whl_name = "box-standin-models-1.0.whl"
    whl_path = cache_dir / whl_name
    member_name = "pkg/box-standin-member.onnx"
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zinfo = zipfile.ZipInfo(member_name, date_time=(2026, 12, 21, 0, 0, 0))
        zf.writestr(zinfo, member_bytes)
    whl_sha = hashlib.sha256(whl_path.read_bytes()).hexdigest()
    whl_url = f"https://127.0.0.1:1/wheels/{whl_name}"

    models: list[dict[str, Any]] = [
        {
            "id": "box-standin-direct",
            "path": direct_rel,
            "source_url": "https://127.0.0.1:1/models/box-standin-direct.onnx",
            "size_bytes": len(direct_bytes),
            "sha256": hashlib.sha256(direct_bytes).hexdigest(),
            "license": "MIT",
        },
        {
            "id": "box-standin-archive",
            "path": "birdnet/box-standin-member.onnx",
            "source_url": whl_url,
            "size_bytes": len(member_bytes),
            "sha256": hashlib.sha256(member_bytes).hexdigest(),
            "license": "MIT",
            "archive_url": whl_url,
            "archive_sha256": whl_sha,
            "archive_member": member_name,
        },
    ]
    return models, cache_dir


_RETAGGED_BINARIES: frozenset[str] = frozenset(
    {
        "bin/silvasonic-recorder",
        "bin/silvasonic-network-helper",
    }
)


def _retag_member_bytes(
    name: str,
    data: bytes,
    *,
    old_release_id: str,
    new_release_id: str,
) -> tuple[bytes, bool]:
    """Update embedded ``old_release_id`` references in a repacked release member."""
    if old_release_id == new_release_id:
        return data, False

    old_b = old_release_id.encode("ascii")
    new_b = new_release_id.encode("ascii")
    if len(old_b) != len(new_b):
        raise BoxError(
            f"release id length mismatch: {old_release_id!r} ({len(old_b)}) vs "
            f"{new_release_id!r} ({len(new_b)})"
        )

    if name in _RETAGGED_BINARIES:
        if old_b not in data:
            raise BoxError(f"{name} does not contain embedded release id {old_release_id!r}")
        retagged = data.replace(old_b, new_b)
        if old_b[-8:] in retagged:
            raise BoxError(
                f"release id {old_release_id!r} is compiled into instructions of "
                f"{name}: the retagged binary would report two releases"
            )
        return retagged, True

    if name == "release.env":
        return f"SILVASONIC_RELEASE_VERSION={new_release_id}\n".encode(), True

    if name == "venv/pyvenv.cfg":
        old_prefix = f"/opt/silvasonic/releases/{old_release_id}/".encode("ascii")
        new_prefix = f"/opt/silvasonic/releases/{new_release_id}/".encode("ascii")
        if old_prefix in data:
            return data.replace(old_prefix, new_prefix), True
        return data, False

    if name.startswith("venv/bin/") and data.startswith(b"#!"):
        old_prefix = f"/opt/silvasonic/releases/{old_release_id}/".encode("ascii")
        new_prefix = f"/opt/silvasonic/releases/{new_release_id}/".encode("ascii")
        if old_prefix in data:
            return data.replace(old_prefix, new_prefix), True
        return data, False

    return data, False


def _arch_token_from_target(target_arch: str) -> str:
    if target_arch == "aarch64":
        return "arm64"
    if target_arch == "x86_64":
        return "amd64"
    raise BoxError(f"unsupported manifest target_arch: {target_arch!r}")


def repack_bundle(
    source_tarball: Path,
    output_dir: Path,
    *,
    new_commit: str | None = None,
    new_version: str | None = None,
    modified_files: Mapping[str, bytes] | None = None,
    extra_files: Mapping[str, tuple[bytes, bool, str]] | None = None,
    drop_files: frozenset[str] | set[str] | None = None,
    models_override: list[dict[str, Any]] | None = None,
    min_schema_version_override: int | None = None,
    output_name: str | None = None,
) -> Path:
    """Create a derived Stage 2 ``.tar.zst`` from ``source_tarball`` without rebuilding.

    Streams unmodified tar members directly from the decompressed archive so
    repacking a full Stage 2 tarball finishes in seconds with bounded memory.
    ``new_version`` must have the length of the old one: the id is patched into binaries.
    """
    if new_commit is not None:
        cleaned_commit = new_commit.strip().lower()
        if not _COMMIT_RE.match(cleaned_commit):
            raise BoxError(f"invalid new_commit SHA: {new_commit!r}")
    else:
        cleaned_commit = None

    output_dir.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    in_tar = output_dir / f".repack-in-{pid}.tar"
    out_tar = output_dir / f".repack-out-{pid}.tar"
    tmp_zst = output_dir / f".repack-out-{pid}.tar.zst"

    mods = dict(modified_files or {})
    extras = dict(extra_files or {})
    dropped = frozenset(drop_files or ())

    try:
        _decompress_zstd_to_file(source_tarball, in_tar)

        with tarfile.open(in_tar, mode="r:") as src_tf:
            mf_fh = src_tf.extractfile("manifest.json")
            if mf_fh is None:
                raise BoxError(f"manifest.json missing in {source_tarball}")
            manifest: dict[str, Any] = json.loads(mf_fh.read().decode("utf-8"))

            version = str(manifest["version"])
            old_commit = str(manifest["commit"])
            target_commit = cleaned_commit or old_commit
            old_release_id = f"{version}+{old_commit[:8]}"
            target_version = new_version or version
            new_release_id = f"{target_version}+{target_commit[:8]}"
            arch_token = _arch_token_from_target(str(manifest["target_arch"]))

            artifact_by_path: dict[str, dict[str, Any]] = {
                str(entry["path"]): dict(entry) for entry in manifest["artifacts"]
            }

            missing_mods = sorted(set(mods) - set(artifact_by_path))
            if missing_mods:
                raise BoxError(f"modified_files not present in source bundle: {missing_mods}")
            missing_drops = sorted(set(dropped) - set(artifact_by_path))
            if missing_drops:
                raise BoxError(f"drop_files not present in source bundle: {missing_drops}")
            for rel in dropped:
                artifact_by_path.pop(rel, None)
            colliding_extras = sorted(set(extras) & set(artifact_by_path))
            if colliding_extras:
                raise BoxError(f"extra_files already exist in source bundle: {colliding_extras}")

            # Track replacements for manifest updates and streaming output.
            replaced_payloads: dict[str, bytes] = {}
            retag_candidates = {*_RETAGGED_BINARIES, "release.env", "venv/pyvenv.cfg"}

            members_in = [
                m
                for m in src_tf.getmembers()
                if m.isfile() and m.name != "manifest.json" and m.name not in dropped
            ]
            for member in members_in:
                if member.name in mods:
                    payload = mods[member.name]
                    replaced_payloads[member.name] = payload
                    artifact_by_path[member.name]["size_bytes"] = len(payload)
                    artifact_by_path[member.name]["sha256"] = hashlib.sha256(payload).hexdigest()
                elif old_release_id != new_release_id and (
                    member.name in retag_candidates or member.name.startswith("venv/bin/")
                ):
                    fh = src_tf.extractfile(member)
                    if fh is None:
                        raise BoxError(f"unreadable tar member: {member.name}")
                    raw_bytes = fh.read()
                    updated, changed = _retag_member_bytes(
                        member.name,
                        raw_bytes,
                        old_release_id=old_release_id,
                        new_release_id=new_release_id,
                    )
                    if changed:
                        replaced_payloads[member.name] = updated
                        artifact_by_path[member.name]["size_bytes"] = len(updated)
                        artifact_by_path[member.name]["sha256"] = hashlib.sha256(
                            updated
                        ).hexdigest()

            for rel, (payload, is_exec, kind) in sorted(extras.items()):
                artifact_by_path[rel] = {
                    "path": rel,
                    "kind": kind,
                    "size_bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "executable": is_exec,
                }

            manifest["version"] = target_version
            manifest["commit"] = target_commit
            manifest["artifacts"] = [artifact_by_path[k] for k in sorted(artifact_by_path)]
            if models_override is not None:
                manifest["models"] = models_override
            if min_schema_version_override is not None:
                manifest["min_schema_version"] = min_schema_version_override

            manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode(
                "utf-8"
            )

            # Write deterministic sorted PAX tar.
            src_by_name = {m.name: m for m in members_in}
            all_names = sorted({*src_by_name, *extras, "manifest.json"})
            mtime = members_in[0].mtime if members_in else 0

            with tarfile.open(out_tar, mode="w", format=tarfile.PAX_FORMAT) as dst_tf:
                for name in all_names:
                    info = tarfile.TarInfo(name=name)
                    info.mtime = mtime
                    info.uid = 0
                    info.gid = 0
                    info.uname = "root"
                    info.gname = "root"
                    if name == "manifest.json":
                        info.size = len(manifest_bytes)
                        info.mode = 0o644
                        dst_tf.addfile(info, io.BytesIO(manifest_bytes))
                    elif name in extras:
                        payload, is_exec, _kind = extras[name]
                        info.size = len(payload)
                        info.mode = 0o755 if is_exec else 0o644
                        dst_tf.addfile(info, io.BytesIO(payload))
                    elif name in replaced_payloads:
                        src_m = src_by_name[name]
                        payload = replaced_payloads[name]
                        info.size = len(payload)
                        info.mode = 0o755 if (src_m.mode & 0o111) else 0o644
                        dst_tf.addfile(info, io.BytesIO(payload))
                    else:
                        src_m = src_by_name[name]
                        info.size = src_m.size
                        info.mode = 0o755 if (src_m.mode & 0o111) else 0o644
                        fh = src_tf.extractfile(src_m)
                        if fh is None:
                            raise BoxError(f"unreadable tar member: {name}")
                        with fh:
                            dst_tf.addfile(info, fh)

        _compress_file_to_zstd(out_tar, tmp_zst)
        final_name = output_name or f"silvasonic-{new_release_id}-linux-{arch_token}.tar.zst"
        final_path = output_dir / final_name
        tmp_zst.chmod(0o644)
        os.replace(tmp_zst, final_path)
        return final_path
    finally:
        for leftover in (in_tar, out_tar, tmp_zst):
            if leftover.exists():
                leftover.unlink()


def create_failing_service_bundle(
    source_tarball: Path,
    output_dir: Path,
    *,
    new_commit: str,
    unit_name: str = "silvasonic-api.service",
    models_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Derive a Stage 2 update bundle whose ``unit_name`` fails immediately after switch (R4c)."""
    unit_rel = f"deploy/native/stage2/systemd/{unit_name}"
    tmp_tar = output_dir / f".inspect-fail-{os.getpid()}.tar"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        _decompress_zstd_to_file(source_tarball, tmp_tar)
        with tarfile.open(tmp_tar, mode="r:") as tf:
            fh = tf.extractfile(unit_rel)
            if fh is None:
                raise BoxError(f"unit {unit_rel!r} missing from {source_tarball}")
            unit_text = fh.read().decode("utf-8")
    finally:
        if tmp_tar.exists():
            tmp_tar.unlink()

    lines = unit_text.splitlines()
    new_lines: list[str] = []
    replaced = False
    for line in lines:
        if line.startswith("ExecStart="):
            new_lines.append("ExecStart=/bin/false")
            replaced = True
        elif line.startswith(("Restart=", "Type=")):
            if line.startswith("Type="):
                new_lines.append("Type=simple")
            else:
                new_lines.append("Restart=no")
        else:
            new_lines.append(line)
    if not replaced:
        raise BoxError(f"no ExecStart= line found in {unit_rel}")
    broken_bytes = ("\n".join(new_lines) + "\n").encode("utf-8")

    return repack_bundle(
        source_tarball,
        output_dir,
        new_commit=new_commit,
        modified_files={unit_rel: broken_bytes},
        models_override=models_override,
    )


def create_schema_upgrade_bundle(
    source_tarball: Path,
    output_dir: Path,
    *,
    new_commit: str,
    models_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Derive a Stage 2 bundle with one additive SQL migration (``N -> N + 1``) (R4e, R4f)."""
    tmp_tar = output_dir / f".inspect-mig-{os.getpid()}.tar"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        _decompress_zstd_to_file(source_tarball, tmp_tar)
        with tarfile.open(tmp_tar, mode="r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            if mf_fh is None:
                raise BoxError(f"manifest.json missing from {source_tarball}")
            manifest = json.loads(mf_fh.read().decode("utf-8"))
            cur_schema = int(manifest.get("min_schema_version") or 0)
            mig_dir_prefix: str | None = None
            for entry in manifest["artifacts"]:
                rel = str(entry["path"])
                if (
                    rel.endswith("/0001_baseline.sql")
                    or "/silvasonic/core/database/migrations/" in rel
                ):
                    mig_dir_prefix = rel.rsplit("/", 1)[0]
                    break
    finally:
        if tmp_tar.exists():
            tmp_tar.unlink()

    if mig_dir_prefix is None:
        raise BoxError(f"could not locate core/database/migrations inside {source_tarball}")
    if cur_schema < 1:
        raise BoxError(f"source bundle has invalid min_schema_version={cur_schema!r}")

    next_schema = cur_schema + 1
    mig_rel = f"{mig_dir_prefix}/{next_schema:04d}_box_schema_probe.sql"
    mig_sql = (
        b"-- Synthetic additive migration for station-in-a-box schema upgrade/rollback test.\n"
        b"CREATE TABLE _box_schema_probe (\n"
        b"    id INTEGER PRIMARY KEY,\n"
        b"    note TEXT NOT NULL\n"
        b");\n"
        b"INSERT INTO _box_schema_probe (note) VALUES ('migrated');\n"
    )

    return repack_bundle(
        source_tarball,
        output_dir,
        new_commit=new_commit,
        extra_files={mig_rel: (mig_sql, False, "python_env")},
        models_override=models_override,
        min_schema_version_override=next_schema,
    )


def create_previous_schema_bundle(
    source_tarball: Path,
    output_dir: Path,
    *,
    new_commit: str,
    models_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Derive a Stage 2 bundle at real schema ``N - 1`` by dropping migration ``N`` (R4f, L5)."""
    tmp_tar = output_dir / f".inspect-prev-mig-{os.getpid()}.tar"
    output_dir.mkdir(parents=True, exist_ok=True)
    mig_re = re.compile(r"/silvasonic/core/database/migrations/(?P<num>\d{4})_[a-z0-9_]+\.sql$")
    try:
        _decompress_zstd_to_file(source_tarball, tmp_tar)
        with tarfile.open(tmp_tar, mode="r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            if mf_fh is None:
                raise BoxError(f"manifest.json missing from {source_tarball}")
            manifest = json.loads(mf_fh.read().decode("utf-8"))
            cur_schema = int(manifest.get("min_schema_version") or 0)
            latest_mig: tuple[int, str] | None = None
            for entry in manifest["artifacts"]:
                rel = str(entry["path"])
                match = mig_re.search(rel)
                if match is not None:
                    num = int(match.group("num"))
                    if latest_mig is None or num > latest_mig[0]:
                        latest_mig = (num, rel)
    finally:
        if tmp_tar.exists():
            tmp_tar.unlink()

    if cur_schema < 2 or latest_mig is None or latest_mig[0] != cur_schema:
        raise BoxError(
            f"cannot derive previous schema bundle from min_schema_version={cur_schema!r} "
            f"(latest_mig={latest_mig!r})"
        )

    return repack_bundle(
        source_tarball,
        output_dir,
        new_commit=new_commit,
        drop_files={latest_mig[1]},
        models_override=models_override,
        min_schema_version_override=cur_schema - 1,
    )


def _git_head(repo_root: Path, *, timeout: float = 30.0) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"git rev-parse HEAD timed out after {timeout}s in {repo_root}") from exc
    if proc.returncode != 0:
        raise BoxError(f"failed to resolve git HEAD in {repo_root}: {proc.stderr.strip()}")
    sha = proc.stdout.strip().lower()
    if not _COMMIT_RE.match(sha):
        raise BoxError(f"unexpected git HEAD SHA: {sha!r}")
    return sha


def _ensure_web_build(
    repo_root: Path,
    web_out_dir: Path,
    *,
    pnpm_timeout: float = 300.0,
) -> Path:
    """Reuse ``web/build`` only when fresher than ``web/`` inputs, otherwise rebuild (L1, L3)."""
    existing = repo_root / "web" / "build"
    if web_build_is_fresh(repo_root):
        return existing

    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise BoxError(
            "web/build/index.html is missing or stale and 'pnpm' is not on PATH; "
            "run 'pnpm --dir web install --frozen-lockfile && pnpm --dir web run build' "
            "or pass SILVASONIC_BOX_BUNDLE=<path>"
        )
    web_dir = repo_root / "web"
    try:
        install_res = subprocess.run(
            [pnpm, "install", "--frozen-lockfile"],
            cwd=web_dir,
            capture_output=True,
            text=True,
            timeout=pnpm_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"pnpm install timed out after {pnpm_timeout}s in {web_dir}") from exc
    if install_res.returncode != 0:
        raise BoxError(f"pnpm install failed: {install_res.stderr.strip()}")
    try:
        build_res = subprocess.run(
            [pnpm, "run", "build"],
            cwd=web_dir,
            capture_output=True,
            text=True,
            timeout=pnpm_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"pnpm run build timed out after {pnpm_timeout}s in {web_dir}") from exc
    if build_res.returncode != 0 or not (existing / "index.html").is_file():
        raise BoxError(f"pnpm run build failed: {build_res.stderr.strip()}")
    web_out_dir.mkdir(parents=True, exist_ok=True)
    return existing


def _builder_shell_command(*, arch: str, commit: str) -> str:
    """Build the bash script executed inside the Debian 13 Stage 2 bundle builder container."""
    return (
        "git config --global --add safe.directory /work && "
        "python3 scripts/build_release.py "
        f"--arch {arch} "
        "--stage 2 "
        f"--commit {commit} "
        "--build-venv "
        "--uv-bin /usr/local/bin/uv "
        "--web-dir /web-build "
        "--target-dir /cache/cargo-target "
        "--output-dir /out "
        "--verify-debian13-abi"
    )


def ensure_stage2_bundle(
    repo_root: Path,
    *,
    cache_root: Path | None = None,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
    builder_image: str | None = None,
    podman_bin: str = "podman",
    build_timeout: float = 1800.0,
    pnpm_timeout: float = 300.0,
) -> Path:
    """Return a Stage 2 bundle tarball, building once per input content inside Debian 13.

    Honours ``SILVASONIC_BOX_BUNDLE=<path>`` without building. Otherwise caches
    the tarball under ``<repo_root>/.tmp/box-bundles/<key>-<arch>/`` with an
    exclusive file lock so parallel xdist workers share one build, and retags
    an already-built same-content bundle when only the Git commit changed (L1).
    """
    prebuilt = resolve_prebuilt_bundle(env=env)
    if prebuilt is not None:
        return prebuilt

    from silvasonic.test_utils.station_box.box import ensure_builder_image

    target_arch = arch or host_arch()
    commit = _git_head(repo_root)
    key = compute_bundle_content_key(repo_root, arch=target_arch)
    base_cache = cache_root or (repo_root / ".tmp" / "box-bundles")
    bundle_dir = base_cache / f"{key}-{target_arch}"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    lock_path = base_cache / ".build.lock"

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        acquire_lock_bounded(lock_fh, timeout_s=1800.0, label="stage2-bundle-build")
        existing = sorted(bundle_dir.glob(f"silvasonic-*-linux-{target_arch}.tar.zst"))
        for candidate in existing:
            if candidate.is_file() and read_bundle_info(candidate).commit == commit:
                return candidate
        if existing and existing[0].is_file():
            return repack_bundle(existing[0], bundle_dir, new_commit=commit)

        web_build_dir = _ensure_web_build(repo_root, base_cache / "web", pnpm_timeout=pnpm_timeout)
        image = builder_image or ensure_builder_image(
            arch=target_arch, cache_root=repo_root / ".tmp" / "box-images"
        )
        cargo_cache = repo_root / ".tmp" / "box-cache" / "cargo-target"
        uv_cache = repo_root / ".tmp" / "box-cache" / "uv"
        cargo_cache.mkdir(parents=True, exist_ok=True)
        uv_cache.mkdir(parents=True, exist_ok=True)

        cmd = [
            podman_bin,
            "run",
            "--rm",
            "--platform",
            f"linux/{target_arch}",
            "--security-opt=label=disable",
            f"-v={repo_root.resolve()}:/work:ro",
            f"-v={web_build_dir.resolve()}:/web-build:ro",
            f"-v={bundle_dir.resolve()}:/out:rw",
            f"-v={cargo_cache.resolve()}:/cache/cargo-target:rw",
            f"-v={uv_cache.resolve()}:/cache/uv:rw",
            "-w=/work",
            "-e=UV_CACHE_DIR=/cache/uv",
            image,
            "bash",
            "-euo",
            "pipefail",
            "-c",
            _builder_shell_command(arch=target_arch, commit=commit),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=build_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(f"Stage 2 bundle build timed out after {build_timeout}s") from exc
        if proc.returncode != 0:
            raise BoxError(
                f"Stage 2 bundle build failed (exit {proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}"
            )

        built = sorted(bundle_dir.glob(f"silvasonic-*-linux-{target_arch}.tar.zst"))
        if len(built) != 1:
            raise BoxError(f"expected 1 built Stage 2 tarball in {bundle_dir}, found {built}")
        return built[0]


def find_stage2_bundle(
    repo_root: Path,
    *,
    cache_root: Path | None = None,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Find a pre-built Stage 2 bundle tarball without building (D3)."""
    prebuilt = resolve_prebuilt_bundle(env=env)
    if prebuilt is not None:
        return prebuilt

    target_arch = arch or host_arch()
    key = compute_bundle_content_key(repo_root, arch=target_arch)
    base_cache = cache_root or (repo_root / ".tmp" / "box-bundles")
    bundle_dir = base_cache / f"{key}-{target_arch}"
    existing = sorted(bundle_dir.glob(f"silvasonic-*-linux-{target_arch}.tar.zst"))
    if existing:
        commit = _git_head(repo_root)
        for candidate in existing:
            if candidate.is_file() and read_bundle_info(candidate).commit == commit:
                return candidate
        for candidate in existing:
            if candidate.is_file():
                return candidate

    raise BoxError(
        f"no pre-built Stage 2 bundle found in {bundle_dir} for linux/{target_arch}. "
        f"Run 'just test-box' or 'python -m silvasonic.test_utils.station_box prepare' first, "
        f"or set {BOX_BUNDLE_ENV}=<path>."
    )


def _bundle_info_to_dict(info: BundleInfo) -> dict[str, Any]:
    return {
        "tarball_path": str(info.tarball_path.resolve()),
        "version": info.version,
        "commit": info.commit,
        "release_id": info.release_id,
        "target_arch": info.target_arch,
        "min_schema_version": info.min_schema_version,
    }


def _bundle_info_from_dict(raw: Mapping[str, Any], *, label: str) -> BundleInfo:
    tb = Path(str(raw["tarball_path"]))
    if not tb.is_file():
        raise BoxError(f"derived bundle {label} is missing: {tb}")
    return BundleInfo(
        tarball_path=tb.resolve(),
        version=str(raw["version"]),
        commit=str(raw["commit"]),
        release_id=str(raw["release_id"]),
        target_arch=str(raw["target_arch"]),
        min_schema_version=int(raw["min_schema_version"]),
    )


def _load_derived_manifest(
    manifest_path: Path, *, expected_base: Path | None = None
) -> DerivedBundleSet:
    if not manifest_path.is_file():
        raise BoxError(
            f"derived box bundles manifest not found: {manifest_path}. "
            "Run 'just test-box' or 'python -m silvasonic.test_utils.station_box prepare' first."
        )
    try:
        doc: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BoxError(f"invalid derived bundles manifest {manifest_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise BoxError(f"derived bundles manifest {manifest_path} is not a JSON object")

    base_path = Path(str(doc["base_bundle"])).resolve()
    if expected_base is not None and base_path != expected_base.resolve():
        raise BoxError(
            f"derived bundles manifest {manifest_path} was built for {base_path}, "
            f"not {expected_base.resolve()}. "
            "Re-run 'python -m silvasonic.test_utils.station_box prepare'."
        )
    if not base_path.is_file():
        raise BoxError(f"base bundle referenced by {manifest_path} is missing: {base_path}")
    models_cache = Path(str(doc["models_cache"])).resolve()
    if not models_cache.is_dir():
        raise BoxError(f"models cache referenced by {manifest_path} is missing: {models_cache}")

    raw_prev = doc.get("release_prev")
    prev_info = (
        _bundle_info_from_dict(raw_prev, label="release_prev")
        if isinstance(raw_prev, dict)
        else None
    )
    return DerivedBundleSet(
        base_bundle=base_path,
        models_cache=models_cache,
        release_a=_bundle_info_from_dict(doc["release_a"], label="release_a"),
        release_b=_bundle_info_from_dict(doc["release_b"], label="release_b"),
        release_b_failing=_bundle_info_from_dict(
            doc["release_b_failing"], label="release_b_failing"
        ),
        release_b_schema=_bundle_info_from_dict(doc["release_b_schema"], label="release_b_schema"),
        release_prev=prev_info,
    )


def ensure_derived_bundles(
    base_tarball: Path,
    *,
    derived_base: Path | None = None,
    lock_timeout_s: float = 600.0,
) -> Path:
    """Derive all box test bundle variants once outside pytest and write a manifest JSON (M1)."""
    resolved_base = base_tarball.resolve()
    derived_key = compute_derived_cache_key(resolved_base)
    root_parent = derived_base if derived_base is not None else (resolved_base.parent / "derived")
    derived_root = root_parent / derived_key
    derived_root.mkdir(parents=True, exist_ok=True)
    manifest_path = derived_root / "derived-manifest.json"
    lock_path = derived_root / ".derive.lock"

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        acquire_lock_bounded(lock_fh, timeout_s=lock_timeout_s, label="derived-bundles")
        if manifest_path.is_file():
            try:
                _load_derived_manifest(manifest_path, expected_base=resolved_base)
                return manifest_path
            except BoxError:
                pass

        base_info = read_bundle_info(resolved_base)
        models_cache_dir = derived_root / "models-cache"
        models_list, models_cache_dir = create_standin_models_cache(models_cache_dir)

        commit_b = derive_second_commit(base_info.commit)
        commit_bad = derive_second_commit(commit_b)
        commit_schema = derive_second_commit(commit_bad)
        commit_prev = derive_second_commit(commit_schema)

        rel_a_dir = derived_root / "release-a"
        rel_b_dir = derived_root / "release-b"
        rel_bad_dir = derived_root / "release-b-failing"
        rel_schema_dir = derived_root / "release-b-schema"
        rel_prev_dir = derived_root / "release-prev"

        a_existing = sorted(rel_a_dir.glob("silvasonic-*.tar.zst")) if rel_a_dir.is_dir() else []
        a_path = (
            a_existing[0]
            if len(a_existing) == 1
            else repack_bundle(resolved_base, rel_a_dir, models_override=models_list)
        )

        b_existing = sorted(rel_b_dir.glob("silvasonic-*.tar.zst")) if rel_b_dir.is_dir() else []
        b_path = (
            b_existing[0]
            if len(b_existing) == 1
            else repack_bundle(
                resolved_base, rel_b_dir, new_commit=commit_b, models_override=models_list
            )
        )

        bad_existing = (
            sorted(rel_bad_dir.glob("silvasonic-*.tar.zst")) if rel_bad_dir.is_dir() else []
        )
        bad_path = (
            bad_existing[0]
            if len(bad_existing) == 1
            else create_failing_service_bundle(
                resolved_base,
                rel_bad_dir,
                new_commit=commit_bad,
                unit_name="silvasonic-api.service",
                models_override=models_list,
            )
        )

        schema_existing = (
            sorted(rel_schema_dir.glob("silvasonic-*.tar.zst")) if rel_schema_dir.is_dir() else []
        )
        schema_path = (
            schema_existing[0]
            if len(schema_existing) == 1
            else create_schema_upgrade_bundle(
                resolved_base,
                rel_schema_dir,
                new_commit=commit_schema,
                models_override=models_list,
            )
        )

        prev_info: BundleInfo | None = None
        if base_info.min_schema_version >= 2:
            prev_existing = (
                sorted(rel_prev_dir.glob("silvasonic-*.tar.zst")) if rel_prev_dir.is_dir() else []
            )
            prev_path = (
                prev_existing[0]
                if len(prev_existing) == 1
                else create_previous_schema_bundle(
                    resolved_base,
                    rel_prev_dir,
                    new_commit=commit_prev,
                    models_override=models_list,
                )
            )
            prev_info = read_bundle_info(prev_path)

        payload = {
            "base_bundle": str(resolved_base),
            "models_cache": str(models_cache_dir.resolve()),
            "release_a": _bundle_info_to_dict(read_bundle_info(a_path)),
            "release_b": _bundle_info_to_dict(read_bundle_info(b_path)),
            "release_b_failing": _bundle_info_to_dict(read_bundle_info(bad_path)),
            "release_b_schema": _bundle_info_to_dict(read_bundle_info(schema_path)),
            "release_prev": _bundle_info_to_dict(prev_info) if prev_info is not None else None,
        }
        tmp_manifest = derived_root / f".derived-manifest.{os.getpid()}.json"
        tmp_manifest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_manifest, manifest_path)
        return manifest_path


def find_derived_bundles(
    base_tarball: Path,
    *,
    derived_base: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> DerivedBundleSet:
    """Locate already-derived box bundles from the manifest JSON without repacking (D3, M1)."""
    source = os.environ if env is None else env
    raw_override = source.get(BOX_DERIVED_MANIFEST_ENV, "").strip()
    if raw_override:
        manifest_path = Path(raw_override).expanduser()
    else:
        resolved_base = base_tarball.resolve()
        derived_key = compute_derived_cache_key(resolved_base)
        root_parent = (
            derived_base if derived_base is not None else (resolved_base.parent / "derived")
        )
        manifest_path = root_parent / derived_key / "derived-manifest.json"
    return _load_derived_manifest(manifest_path, expected_base=base_tarball)
