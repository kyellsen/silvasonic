#!/usr/bin/env python3
"""Single-source pinned ML model catalog, verifier, and fetcher (ADR-0042 §2.4, §2.8).

Subcommands:
    export-manifest  Export all pinned BirdNET and BSG-BAT assets as
                     ``release-manifest`` v1.1.0 ``ModelAsset`` JSON objects.
    verify           Verify every pinned file in ``<models_dir>`` against its
                     expected SHA-256 (and byte size when pinned), exiting
                     non-zero on the first missing or mismatched file.
    fetch            Populate ``<models_dir>`` atomically from ``--cache-dir``
                     or pinned HTTPS URLs (direct downloads and exact-path
                     ``.zip``/``.whl`` archive extraction), copying attribution
                     and licence files beside the weights.

Top-level imports are strictly Python Standard Library so ``verify`` and
``fetch`` run on a station under bare system Python 3.12+ without third-party
dependencies. ``export-manifest`` lazily imports ``silvasonic.core.schemas.release``
and the BirdNET / Bats pin modules so zero file hashes are duplicated here.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Safe relative POSIX path regex matching ``silvasonic.core.schemas.release``.
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
RELATIVE_PATH_RE = re.compile(f"^{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*$")
HTTPS_URL_RE = re.compile(r"^https://[!-~]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_CHUNK_BYTES = 1024 * 1024
_DEFAULT_TIMEOUT_S = 120.0

#: PIN-5: birdnetlib==0.18.1 wheel carrying BirdNET V2.4 weights and English labels.
PIN5_WHEEL_URL = (
    "https://files.pythonhosted.org/packages/6a/0e/"
    "40f2109f86702e4da61eaf13d06a0af9ad38f8a614216d7f027ee0845c34/"
    "birdnetlib-0.18.1-py3-none-any.whl"
)
PIN5_WHEEL_SHA256 = "d2283e5f747ee181b90c41b88a247ee5570152b1ad0298242bda820871d33c49"
PIN5_WHEEL_MEMBERS: dict[str, tuple[str, str]] = {
    "BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite": (
        "birdnet-v2.4-weights",
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite",
    ),
    "BirdNET_GLOBAL_6K_V2.4_MData_Model_V2_FP16.tflite": (
        "birdnet-v2.4-meta",
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_MData_Model_V2_FP16.tflite",
    ),
    "BirdNET_GLOBAL_6K_V2.4_Labels.txt": (
        "birdnet-v2.4-labels-en",
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_Labels.txt",
    ),
}

#: BirdNET+ V3.0 direct Zenodo asset IDs (hashes and sizes read from repo pins).
_V3_DIRECT_IDS: dict[str, str] = {
    "BirdNET+_V3.0_Global_12K_FP32.onnx": "birdnet-v3.0-12k-fp32",
    "BirdNET+_V3.0_Global_12K_FP16.onnx": "birdnet-v3.0-12k-fp16",
    "BirdNET+_V3.0_Global_12K_Labels.csv": "birdnet-v3.0-12k-labels",
    "MODEL_LICENSE.txt": "birdnet-v3.0-license",
}

#: PIN-6: BirdNET+ V3.0 Zenodo archive member mapping (archive SHA-256 read from v3_downloads).
PIN6_ARCHIVE_MEMBERS: dict[str, tuple[str, str, str]] = {
    "BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx": (
        "birdnet-v3.0-geomodel-14k-fp32",
        "BirdNET+_Geomodel_V3.0.5_Global_14K.zip",
        "BirdNET+_Geomodel_V3.0.5_Global_14K/BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx",
    ),
    "BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv": (
        "birdnet-v3.0-geomodel-14k-labels",
        "BirdNET+_Geomodel_V3.0.5_Global_14K.zip",
        "BirdNET+_Geomodel_V3.0.5_Global_14K/BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv",
    ),
    "BirdNET+_V3.0_Global_10K_FP16_BNL.onnx": (
        "birdnet-v3.0-10k-bnl-fp16",
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_V3.0_Global_10K_FP16_BNL.onnx",
    ),
    "BirdNET+_Geomodel_V3.0.5_Global_10K_FP16_BNL.onnx": (
        "birdnet-v3.0-geomodel-10k-bnl-fp16",
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_Geomodel_V3.0.5_Global_10K_FP16_BNL.onnx",
    ),
    "BirdNET+_V3.0_Global_10K_Labels.csv": (
        "birdnet-v3.0-10k-bnl-labels",
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_V3.0_Global_10K_Labels.csv",
    ),
}

#: Attribution and licence notices copied beside fetched model files.
NOTICE_FILES: dict[str, tuple[str, str]] = {
    "birdnet": (
        "services/birdnet/notices/BirdNET_GLOBAL_6K_V2.4_NOTICE.txt",
        "birdnet/BirdNET_GLOBAL_6K_V2.4_NOTICE.txt",
    ),
    "bats": (
        "services/bats/models/ATTRIBUTION.md",
        "bats/ATTRIBUTION.md",
    ),
}


class ModelAssetError(RuntimeError):
    """Raised when a model catalog entry, archive, or target file fails validation."""


@dataclasses.dataclass(frozen=True)
class AssetSpec:
    """Stdlib-only view of one ``release-manifest`` v1.1.0 ``ModelAsset`` entry."""

    id: str
    path: str
    source_url: str
    sha256: str
    license: str
    size_bytes: int | None = None
    archive_url: str | None = None
    archive_sha256: str | None = None
    archive_member: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a ``ModelAsset`` JSON dictionary, omitting null optional fields."""
        doc: dict[str, Any] = {
            "id": self.id,
            "path": self.path,
            "source_url": self.source_url,
            "sha256": self.sha256,
            "license": self.license,
        }
        if self.size_bytes is not None:
            doc["size_bytes"] = self.size_bytes
        if self.archive_url is not None:
            doc["archive_url"] = self.archive_url
        if self.archive_sha256 is not None:
            doc["archive_sha256"] = self.archive_sha256
        if self.archive_member is not None:
            doc["archive_member"] = self.archive_member
        return doc


def _validate_relpath(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not (1 <= len(raw) <= 512) or not RELATIVE_PATH_RE.match(raw):
        raise ModelAssetError(f"unsafe or invalid {label}: {raw!r}")
    return raw


def _validate_https_url(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not HTTPS_URL_RE.match(raw):
        raise ModelAssetError(f"invalid HTTPS {label}: {raw!r}")
    return raw


def _validate_sha256(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not SHA256_RE.match(raw):
        raise ModelAssetError(f"invalid SHA-256 {label}: {raw!r}")
    return raw


def parse_asset_dict(entry: object) -> AssetSpec:
    """Validate a raw JSON dict into an :class:`AssetSpec` without third-party imports."""
    if not isinstance(entry, dict):
        raise ModelAssetError(
            f"model asset entry must be a JSON object, got {type(entry).__name__}"
        )

    asset_id = entry.get("id")
    if not isinstance(asset_id, str) or not (1 <= len(asset_id) <= 128):
        raise ModelAssetError(f"invalid model asset id: {asset_id!r}")

    path = _validate_relpath(entry.get("path"), label=f"{asset_id}.path")
    source_url = _validate_https_url(entry.get("source_url"), label=f"{asset_id}.source_url")
    sha256 = _validate_sha256(entry.get("sha256"), label=f"{asset_id}.sha256")

    license_id = entry.get("license")
    if not isinstance(license_id, str) or not license_id.strip():
        raise ModelAssetError(f"invalid model asset license for {asset_id}: {license_id!r}")

    raw_size = entry.get("size_bytes")
    size_bytes: int | None
    if raw_size is None:
        size_bytes = None
    elif isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 1:
        size_bytes = raw_size
    else:
        raise ModelAssetError(f"invalid size_bytes for {asset_id}: {raw_size!r}")

    raw_archive_url = entry.get("archive_url")
    raw_archive_sha = entry.get("archive_sha256")
    raw_archive_member = entry.get("archive_member")

    archive_url = (
        None
        if raw_archive_url is None
        else _validate_https_url(raw_archive_url, label=f"{asset_id}.archive_url")
    )
    archive_sha256 = (
        None
        if raw_archive_sha is None
        else _validate_sha256(raw_archive_sha, label=f"{asset_id}.archive_sha256")
    )
    archive_member = (
        None
        if raw_archive_member is None
        else _validate_relpath(raw_archive_member, label=f"{asset_id}.archive_member")
    )

    if (archive_url is None) != (archive_member is None):
        raise ModelAssetError(f"{asset_id}: archive_url and archive_member must be set together")
    if archive_sha256 is not None and archive_url is None:
        raise ModelAssetError(
            f"{asset_id}: archive_sha256 requires both archive_url and archive_member"
        )

    return AssetSpec(
        id=asset_id,
        path=path,
        source_url=source_url,
        size_bytes=size_bytes,
        sha256=sha256,
        license=license_id,
        archive_url=archive_url,
        archive_sha256=archive_sha256,
        archive_member=archive_member,
    )


def _read_sha256_file(path: Path) -> list[tuple[str, str]]:
    """Parse a ``sha256sum`` file into ordered ``(filename, sha256)`` pairs."""
    if not path.is_file():
        raise ModelAssetError(f"missing checksum pin file: {path}")
    entries: list[tuple[str, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ModelAssetError(f"{path}:{lineno}: malformed sha256sum line")
        digest = _validate_sha256(parts[0].strip(), label=f"{path.name}:{lineno}")
        filename = parts[1].strip()
        if "/" in filename or "\\" in filename or not filename:
            raise ModelAssetError(f"{path}:{lineno}: unexpected filename {filename!r}")
        entries.append((filename, digest))
    return entries


def _extract_zenodo_record(source_url: str) -> str:
    match = re.search(r"zenodo\.(\d+)$", source_url)
    if match is None:
        raise ModelAssetError(f"cannot extract Zenodo record id from {source_url!r}")
    return match.group(1)


def _language_id_suffix(filename: str) -> str:
    prefix = "BirdNET_GLOBAL_6K_V2.4_Labels_"
    if not (filename.startswith(prefix) and filename.endswith(".txt")):
        raise ModelAssetError(f"unexpected V2.4 common-name filename: {filename!r}")
    raw = filename[len(prefix) : -len(".txt")]
    return raw.lower().replace("_", "-")


def build_catalog(repo_root: Path = PROJECT_ROOT) -> list[Any]:
    """Build the validated ``list[ModelAsset]`` directly from single-source repo pins."""
    from silvasonic.bats import model as bats_model
    from silvasonic.birdnet import models as birdnet_models
    from silvasonic.core.schemas.release import ModelAsset

    birdnet_pkg_dir = repo_root / "services" / "birdnet" / "src" / "silvasonic" / "birdnet"
    assets: list[ModelAsset] = []

    # 1. BirdNET V2.4 core files (PIN-5 wheel).
    v24_files: dict[str, Any] = {}
    for pinned in birdnet_models.BIRDNET_V2_4.models:
        for pinned_file in pinned.files:
            v24_files.setdefault(pinned_file.name, pinned_file)
    if set(v24_files) != set(PIN5_WHEEL_MEMBERS):
        raise ModelAssetError(
            f"BirdNET V2.4 pinned files {sorted(v24_files)} differ from PIN-5 members "
            f"{sorted(PIN5_WHEEL_MEMBERS)}"
        )
    for filename, (asset_id, member_path) in PIN5_WHEEL_MEMBERS.items():
        pf = v24_files[filename]
        assets.append(
            ModelAsset(
                id=asset_id,
                path=f"birdnet/{filename}",
                source_url=PIN5_WHEEL_URL,
                size_bytes=pf.size_bytes,
                sha256=pf.sha256,
                license=birdnet_models.BIRDNET_V2_4.acoustic.license,
                archive_url=PIN5_WHEEL_URL,
                archive_sha256=PIN5_WHEEL_SHA256,
                archive_member=member_path,
            )
        )

    # 2. BirdNET V2.4 37-language common-name label files (SHA-256 only -> size_bytes=None).
    v24_commit = birdnet_models.V24_COMMON_NAMES_COMMIT
    v24_common = _read_sha256_file(birdnet_pkg_dir / "v24_common_names.sha256")
    for filename, digest in v24_common:
        url = (
            f"https://raw.githubusercontent.com/birdnet-team/BirdNET-Analyzer/"
            f"{v24_commit}/birdnet_analyzer/labels/V2.4/{filename}"
        )
        assets.append(
            ModelAsset(
                id=f"birdnet-v2.4-labels-{_language_id_suffix(filename)}",
                path=f"birdnet/{filename}",
                source_url=url,
                size_bytes=None,
                sha256=digest,
                license=birdnet_models.BIRDNET_V2_4.acoustic.license,
            )
        )

    # 3. BirdNET+ V3.0 standalone direct downloads and archive-extracted files (PIN-6).
    v3_record = _extract_zenodo_record(birdnet_models.BIRDNET_PLUS_V3_0_12K.acoustic.source_url)
    v3_license = birdnet_models.BIRDNET_PLUS_V3_0_12K.acoustic.license
    v3_pinned: dict[str, Any] = {}
    for model in birdnet_models.PINNED.values():
        if model.runtime != "onnx":
            continue
        for pinned in model.models:
            for pinned_file in pinned.files:
                v3_pinned.setdefault(pinned_file.name, pinned_file)

    v3_downloads = _read_sha256_file(birdnet_pkg_dir / "v3_downloads.sha256")
    v3_downloads_map = dict(v3_downloads)
    v3_unpacked = _read_sha256_file(birdnet_pkg_dir / "v3_unpacked.sha256")

    for filename, digest in v3_downloads:
        if filename.endswith(".zip"):
            continue
        if filename not in v3_pinned:
            raise ModelAssetError(f"v3_downloads.sha256 names unpinned file {filename!r}")
        pf = v3_pinned[filename]
        if pf.sha256 != digest:
            raise ModelAssetError(
                f"SHA-256 drift for {filename}: models.py={pf.sha256}, v3_downloads.sha256={digest}"
            )
        if filename not in _V3_DIRECT_IDS:
            raise ModelAssetError(f"missing stable asset id mapping for V3.0 file {filename!r}")
        url = f"https://zenodo.org/api/records/{v3_record}/files/{filename}/content"
        assets.append(
            ModelAsset(
                id=_V3_DIRECT_IDS[filename],
                path=f"birdnet/{filename}",
                source_url=url,
                size_bytes=pf.size_bytes,
                sha256=pf.sha256,
                license=v3_license,
            )
        )

    if {name for name, _ in v3_unpacked} != set(PIN6_ARCHIVE_MEMBERS):
        raise ModelAssetError(
            f"v3_unpacked.sha256 files {[n for n, _ in v3_unpacked]} differ from PIN-6 "
            f"{sorted(PIN6_ARCHIVE_MEMBERS)}"
        )
    for filename, digest in v3_unpacked:
        if filename not in v3_pinned:
            raise ModelAssetError(f"v3_unpacked.sha256 names unpinned file {filename!r}")
        pf = v3_pinned[filename]
        if pf.sha256 != digest:
            raise ModelAssetError(
                f"SHA-256 drift for {filename}: models.py={pf.sha256}, v3_unpacked.sha256={digest}"
            )
        asset_id, zip_name, member_path = PIN6_ARCHIVE_MEMBERS[filename]
        if zip_name not in v3_downloads_map:
            raise ModelAssetError(f"archive {zip_name!r} missing from v3_downloads.sha256")
        archive_sha = v3_downloads_map[zip_name]
        archive_url = f"https://zenodo.org/api/records/{v3_record}/files/{zip_name}/content"
        assets.append(
            ModelAsset(
                id=asset_id,
                path=f"birdnet/{filename}",
                source_url=archive_url,
                size_bytes=pf.size_bytes,
                sha256=pf.sha256,
                license=v3_license,
                archive_url=archive_url,
                archive_sha256=archive_sha,
                archive_member=member_path,
            )
        )

    # 4. BSG-BAT v0.21 (direct HTTPS download).
    assets.append(
        ModelAsset(
            id="bats-bsg-bat-0.21-weights",
            path=f"bats/{bats_model.MODEL_FILE}",
            source_url=bats_model.MODEL_SOURCE_URL,
            size_bytes=bats_model.MODEL_SIZE_BYTES,
            sha256=bats_model.MODEL_SHA256,
            license=bats_model.MODEL_LICENCE,
        )
    )

    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for asset in assets:
        if asset.id in seen_ids:
            raise ModelAssetError(f"duplicate model asset id: {asset.id!r}")
        if asset.path in seen_paths:
            raise ModelAssetError(f"duplicate model asset path: {asset.path!r}")
        seen_ids.add(asset.id)
        seen_paths.add(asset.path)

    return assets


def export_manifest_dicts(repo_root: Path = PROJECT_ROOT) -> list[dict[str, Any]]:
    """Return the validated model catalog as ``release-manifest`` v1.1.0 JSON dicts."""
    return [asset.model_dump(mode="json", exclude_none=True) for asset in build_catalog(repo_root)]


def load_assets_from_manifest(manifest_path: Path) -> list[AssetSpec]:
    """Load and validate ``ModelAsset`` entries from a manifest file (stdlib only)."""
    if not manifest_path.is_file():
        raise ModelAssetError(f"manifest file not found: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelAssetError(f"cannot parse manifest {manifest_path}: {exc}") from exc

    entries: object
    if isinstance(raw, dict):
        entries = raw.get("models", [])
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ModelAssetError(
            f"manifest {manifest_path} must be a JSON object or array, got {type(raw).__name__}"
        )
    if not isinstance(entries, list):
        raise ModelAssetError(f"manifest models field must be a list in {manifest_path}")

    return [parse_asset_dict(item) for item in entries]


def _resolve_assets(manifest_path: Path | None, repo_root: Path) -> list[AssetSpec]:
    if manifest_path is not None:
        return load_assets_from_manifest(manifest_path)
    return [parse_asset_dict(item) for item in export_manifest_dicts(repo_root)]


def _file_size_and_sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


def _safe_target_path(models_dir: Path, rel_path: str) -> Path:
    _validate_relpath(rel_path, label="asset path")
    root_resolved = models_dir.resolve()
    target = (models_dir / rel_path).resolve()
    if root_resolved not in target.parents:
        raise ModelAssetError(f"asset path escapes models_dir: {rel_path!r}")
    return models_dir / rel_path


def _check_existing_file(asset: AssetSpec, target: Path) -> str | None:
    """Return ``None`` when ``target`` matches ``asset``, else a human-readable error."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return f"missing model file: {target}"
    except OSError as exc:
        return f"cannot stat model file {target}: {exc}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return f"model target is not a regular file: {target}"
    if asset.size_bytes is not None and st.st_size != asset.size_bytes:
        return (
            f"size mismatch for {asset.path}: expected {asset.size_bytes} bytes, "
            f"got {st.st_size} bytes"
        )
    actual_size, actual_sha = _file_size_and_sha256(target)
    if asset.size_bytes is not None and actual_size != asset.size_bytes:
        return (
            f"size mismatch for {asset.path}: expected {asset.size_bytes} bytes, "
            f"got {actual_size} bytes"
        )
    if actual_sha != asset.sha256:
        return f"SHA-256 mismatch for {asset.path}: expected {asset.sha256}, got {actual_sha}"
    return None


def verify_assets(assets: Sequence[AssetSpec], models_dir: Path) -> int:
    """Verify every asset in ``models_dir``; raise :class:`ModelAssetError` on first fault."""
    for asset in assets:
        target = _safe_target_path(models_dir, asset.path)
        problem = _check_existing_file(asset, target)
        if problem is not None:
            raise ModelAssetError(problem)
    return len(assets)


def _archive_filename(archive_url: str) -> str:
    parsed = urllib.parse.urlparse(archive_url)
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        raise ModelAssetError(f"cannot determine archive filename from {archive_url!r}")
    name = parts[-2] if parts[-1] == "content" and len(parts) >= 2 else parts[-1]
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ModelAssetError(f"unsafe archive filename {name!r} from {archive_url!r}")
    return name


def _download_to_temp(url: str, temp_path: Path, *, timeout_s: float) -> tuple[int, str]:
    _validate_https_url(url, label="download URL")
    request = urllib.request.Request(url, headers={"User-Agent": "silvasonic-model-assets/1.1"})
    digest = hashlib.sha256()
    total = 0
    try:
        with (
            urllib.request.urlopen(request, timeout=timeout_s) as response,
            temp_path.open("wb") as out_fh,
        ):
            while chunk := response.read(_CHUNK_BYTES):
                out_fh.write(chunk)
                digest.update(chunk)
                total += len(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelAssetError(f"download failed for {url}: {exc}") from exc
    return total, digest.hexdigest()


def _copy_to_temp(src: Path, temp_path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with src.open("rb") as in_fh, temp_path.open("wb") as out_fh:
        while chunk := in_fh.read(_CHUNK_BYTES):
            out_fh.write(chunk)
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


def _atomic_install_file(
    *,
    asset: AssetSpec,
    target: Path,
    write_fn: Any,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    try:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()
        actual_size, actual_sha = write_fn(tmp_path)
        if asset.size_bytes is not None and actual_size != asset.size_bytes:
            raise ModelAssetError(
                f"size mismatch for {asset.path}: expected {asset.size_bytes} bytes, "
                f"got {actual_size} bytes"
            )
        if actual_sha != asset.sha256:
            raise ModelAssetError(
                f"SHA-256 mismatch for {asset.path}: expected {asset.sha256}, got {actual_sha}"
            )
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()


def _find_cached_direct(cache_dir: Path | None, asset: AssetSpec) -> Path | None:
    if cache_dir is None:
        return None
    for candidate in (cache_dir / asset.path, cache_dir / Path(asset.path).name):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def _find_cached_archive(cache_dir: Path | None, archive_name: str) -> Path | None:
    if cache_dir is None:
        return None
    for candidate in (cache_dir / archive_name, cache_dir / "archives" / archive_name):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def _obtain_verified_archive(
    *,
    archive_url: str,
    archive_sha256: str | None,
    cache_dir: Path | None,
    staging_dir: Path,
    verified_archives: dict[str, Path],
    timeout_s: float,
) -> Path:
    cached_ready = verified_archives.get(archive_url)
    if cached_ready is not None:
        if archive_sha256 is not None:
            _, actual_sha = _file_size_and_sha256(cached_ready)
            if actual_sha != archive_sha256:
                raise ModelAssetError(
                    f"archive SHA-256 mismatch for {archive_url}: "
                    f"expected {archive_sha256}, got {actual_sha}"
                )
        return cached_ready

    archive_name = _archive_filename(archive_url)
    local_cached = _find_cached_archive(cache_dir, archive_name)
    if local_cached is not None:
        archive_path = local_cached
        if archive_sha256 is not None:
            _, actual_sha = _file_size_and_sha256(archive_path)
            if actual_sha != archive_sha256:
                raise ModelAssetError(
                    f"cached archive SHA-256 mismatch for {archive_path}: "
                    f"expected {archive_sha256}, got {actual_sha}"
                )
        verified_archives[archive_url] = archive_path
        return archive_path

    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_path = staging_dir / f".dl-{hashlib.sha256(archive_url.encode()).hexdigest()[:16]}.zip"
    _, actual_sha = _download_to_temp(archive_url, staged_path, timeout_s=timeout_s)
    if archive_sha256 is not None and actual_sha != archive_sha256:
        staged_path.unlink(missing_ok=True)
        raise ModelAssetError(
            f"downloaded archive SHA-256 mismatch for {archive_url}: "
            f"expected {archive_sha256}, got {actual_sha}"
        )
    verified_archives[archive_url] = staged_path
    return staged_path


def _extract_member_to_temp(
    archive_path: Path, member_path: str, temp_path: Path
) -> tuple[int, str]:
    _validate_relpath(member_path, label="archive_member")
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            try:
                info = zf.getinfo(member_path)
            except KeyError as exc:
                raise ModelAssetError(
                    f"exact archive member {member_path!r} not found in {archive_path.name}"
                ) from exc
            if info.filename != member_path or info.is_dir():
                raise ModelAssetError(
                    f"archive member {member_path!r} in {archive_path.name} is not a file"
                )
            unix_mode = info.external_attr >> 16
            if stat.S_ISLNK(unix_mode):
                raise ModelAssetError(
                    f"refusing symlink archive member {member_path!r} in {archive_path.name}"
                )
            digest = hashlib.sha256()
            total = 0
            with zf.open(info, "r") as src_fh, temp_path.open("wb") as out_fh:
                while chunk := src_fh.read(_CHUNK_BYTES):
                    out_fh.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
            return total, digest.hexdigest()
    except zipfile.BadZipFile as exc:
        raise ModelAssetError(f"corrupted zip archive {archive_path}: {exc}") from exc


def _copy_notice_files(
    assets: Sequence[AssetSpec],
    models_dir: Path,
    repo_root: Path | None,
) -> list[str]:
    if repo_root is None:
        return []
    top_dirs = {asset.path.split("/", 1)[0] for asset in assets}
    copied: list[str] = []
    for top_dir, (src_rel, dst_rel) in NOTICE_FILES.items():
        if top_dir not in top_dirs:
            continue
        src_path = repo_root / src_rel
        if not src_path.is_file():
            continue
        dst_path = _safe_target_path(models_dir, dst_rel)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst_path.parent / f".{dst_path.name}.tmp.{os.getpid()}"
        try:
            shutil.copyfile(src_path, tmp_path)
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, dst_path)
        finally:
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink()
        copied.append(dst_rel)
    return copied


def fetch_assets(
    assets: Sequence[AssetSpec],
    models_dir: Path,
    *,
    cache_dir: Path | None = None,
    repo_root: Path | None = PROJECT_ROOT,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Fetch, extract, and verify every asset atomically into ``models_dir``."""
    models_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = models_dir / f".staging-model-assets-{os.getpid()}"
    verified_archives: dict[str, Path] = {}
    fetched = 0
    skipped = 0

    try:
        for asset in assets:
            target = _safe_target_path(models_dir, asset.path)
            if _check_existing_file(asset, target) is None:
                skipped += 1
                continue

            if asset.archive_url is None:
                cached = _find_cached_direct(cache_dir, asset)
                if cached is not None:
                    _atomic_install_file(
                        asset=asset,
                        target=target,
                        write_fn=lambda tmp, src=cached: _copy_to_temp(src, tmp),
                    )
                else:
                    _atomic_install_file(
                        asset=asset,
                        target=target,
                        write_fn=lambda tmp, url=asset.source_url: _download_to_temp(
                            url, tmp, timeout_s=timeout_s
                        ),
                    )
            else:
                if asset.archive_member is None:
                    raise ModelAssetError(f"{asset.id}: missing archive_member for archive asset")
                archive_path = _obtain_verified_archive(
                    archive_url=asset.archive_url,
                    archive_sha256=asset.archive_sha256,
                    cache_dir=cache_dir,
                    staging_dir=staging_dir,
                    verified_archives=verified_archives,
                    timeout_s=timeout_s,
                )
                member = asset.archive_member
                _atomic_install_file(
                    asset=asset,
                    target=target,
                    write_fn=lambda tmp, ap=archive_path, mp=member: _extract_member_to_temp(
                        ap, mp, tmp
                    ),
                )
            fetched += 1

        notices = _copy_notice_files(assets, models_dir, repo_root)
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)

    return {
        "ok": True,
        "total": len(assets),
        "fetched": fetched,
        "skipped": skipped,
        "notices": notices,
    }


def _filter_assets(
    assets: Sequence[AssetSpec],
    asset_ids: Sequence[str] | None,
) -> list[AssetSpec]:
    """Filter *assets* to *asset_ids* (preserving order), failing on any unknown ID."""
    if not asset_ids:
        return list(assets)
    wanted = list(dict.fromkeys(asset_ids))
    by_id = {asset.id: asset for asset in assets}
    unknown = [asset_id for asset_id in wanted if asset_id not in by_id]
    if unknown:
        raise ModelAssetError(f"unknown asset id(s): {', '.join(unknown)}")
    return [by_id[asset_id] for asset_id in wanted]


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``scripts/model_assets.py``."""
    parser = argparse.ArgumentParser(
        prog="model_assets.py",
        description="Export, verify, and fetch pinned Silvasonic ML model assets.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser(
        "export-manifest",
        help="Export all pinned ML model assets as release-manifest v1.1.0 JSON.",
    )
    p_export.add_argument(
        "--repo-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root containing services/birdnet and services/bats.",
    )
    p_export.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write JSON output atomically to this path instead of stdout.",
    )

    p_verify = sub.add_parser(
        "verify",
        help="Verify every pinned model file in --dir against SHA-256 (and size when pinned).",
    )
    p_verify.add_argument(
        "--dir",
        type=Path,
        required=True,
        help="Target <data_root>/models directory.",
    )
    p_verify.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to manifest.json or exported ModelAsset JSON array (stdlib-only mode).",
    )
    p_verify.add_argument(
        "--repo-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root used when --manifest is omitted.",
    )
    p_verify.add_argument(
        "--asset-id",
        action="append",
        dest="asset_ids",
        default=None,
        help="Limit verification to the named ModelAsset id (repeatable).",
    )

    p_fetch = sub.add_parser(
        "fetch",
        help="Fetch and verify missing model files into --dir atomically.",
    )
    p_fetch.add_argument(
        "--dir",
        type=Path,
        required=True,
        help="Target <data_root>/models directory.",
    )
    p_fetch.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to manifest.json or exported ModelAsset JSON array (stdlib-only mode).",
    )
    p_fetch.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Optional local cache directory checked for files/archives before HTTPS download.",
    )
    p_fetch.add_argument(
        "--repo-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root for notice files and default pin discovery.",
    )
    p_fetch.add_argument(
        "--asset-id",
        action="append",
        dest="asset_ids",
        default=None,
        help="Limit fetch to the named ModelAsset id (repeatable).",
    )
    p_fetch.add_argument(
        "--timeout",
        type=float,
        default=_DEFAULT_TIMEOUT_S,
        help=f"Per-request HTTPS timeout in seconds (default: {_DEFAULT_TIMEOUT_S}).",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success and 1 on error."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "export-manifest":
            rendered = json.dumps(export_manifest_dicts(args.repo_root), indent=2) + "\n"
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                tmp = args.output.parent / f".{args.output.name}.tmp.{os.getpid()}"
                try:
                    tmp.write_text(rendered, encoding="utf-8")
                    os.replace(tmp, args.output)
                finally:
                    if tmp.exists():
                        tmp.unlink()
            else:
                sys.stdout.write(rendered)
            return 0

        if args.command == "verify":
            assets = _filter_assets(_resolve_assets(args.manifest, args.repo_root), args.asset_ids)
            checked = verify_assets(assets, args.dir)
            print(json.dumps({"ok": True, "verified": checked, "dir": str(args.dir)}))
            return 0

        if args.command == "fetch":
            assets = _filter_assets(_resolve_assets(args.manifest, args.repo_root), args.asset_ids)
            result = fetch_assets(
                assets,
                args.dir,
                cache_dir=args.cache_dir,
                repo_root=args.repo_root,
                timeout_s=args.timeout,
            )
            print(json.dumps(result))
            return 0

        raise ModelAssetError(f"unsupported command: {args.command!r}")
    except ModelAssetError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
