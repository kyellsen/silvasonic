#!/usr/bin/env python3
"""Build and sign a Silvasonic A/B slot update bundle (ADR-0044 §5.4).

Produces a single uncompressed POSIX tar archive containing four regular
members in fixed order:

1. ``manifest.json`` — UTF-8 JSON conforming to ``contracts/slot-bundle/schema.json``.
2. ``manifest.json.cms`` — detached DER CMS signature over ``manifest.json``
   created with ``openssl cms -sign -binary -nosmimecap -md sha256``.
3. ``boot.img.zst`` — Zstandard-compressed FAT32 boot partition image.
4. ``root.img.zst`` — Zstandard-compressed ext4 read-only root partition image.

Standard library only (Python 3.12+; uses ``compression.zstd`` on 3.14+ and
falls back to the ``zstd`` CLI on older interpreters).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

#: Slot-bundle contract major version emitted in ``manifest.json``.
CONTRACT_VERSION = 1

#: Document type discriminator emitted in ``manifest.json`` (slot-bundle 1.1.0, ADR-0044 §6 D3).
MANIFEST_KIND = "silvasonic-slot-bundle"

#: Default target platform identifier (ADR-0044 §5.4).
DEFAULT_PLATFORM = "rpi5-arm64"

#: Manifest of the release inside the root image; it names the pinned models.
RELEASE_MANIFEST_PATH = "/opt/silvasonic/current/manifest.json"

_CHUNK_BYTES = 1024 * 1024

_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_BUILD_ID = r"[0-9A-Za-z-]+"
_SEMVER_RE = re.compile(
    rf"\A{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?"
    rf"(?:\+{_SEMVER_BUILD_ID}(?:\.{_SEMVER_BUILD_ID})*)?\Z"
)
_PLATFORM_RE = re.compile(r"\A[a-z0-9]+(?:[-_][a-z0-9]+)+\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
_REL_PATH_RE = re.compile(rf"\A{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*\Z")


class SlotBundleBuildError(RuntimeError):
    """Raised when slot bundle inputs, compression, or CMS signing fail."""


def _validate_regular_nonempty_file(path: Path, label: str) -> tuple[int, str]:
    """Ensure ``path`` is a readable non-empty regular file and return ``(size, sha256)``."""
    try:
        st = path.stat()
    except OSError as exc:
        raise SlotBundleBuildError(f"{label} not found or unreadable at {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise SlotBundleBuildError(f"{label} must be a regular file: {path}")
    if st.st_size < 1:
        raise SlotBundleBuildError(f"{label} must not be empty: {path}")

    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    if total != st.st_size:
        raise SlotBundleBuildError(f"{label} changed size while hashing: {path}")
    return total, digest.hexdigest()


def _load_models(models_path: Path | None) -> list[dict[str, Any]]:
    """Load and validate optional model references JSON list."""
    if models_path is None:
        return []
    try:
        raw = json.loads(models_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SlotBundleBuildError(f"cannot read models JSON {models_path}: {exc}") from exc
    return _validate_models(raw)


def _read_root_image_models(root_image: Path) -> list[dict[str, Any]]:
    """Read the model references of the release that ``root_image`` holds.

    A bundle that names other models than its release is refused when a station disk is
    written, and lets an installed station switch to a slot whose models are missing.
    """
    debugfs = shutil.which("debugfs", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")
    if debugfs is None:
        raise SlotBundleBuildError("debugfs (e2fsprogs) is required to read the root image")
    proc = subprocess.run(
        [debugfs, "-R", f"cat {RELEASE_MANIFEST_PATH}", str(root_image)],
        capture_output=True,
        check=False,
    )
    # debugfs exits 0 on a missing file and prints nothing to stdout.
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SlotBundleBuildError(f"cannot read {RELEASE_MANIFEST_PATH} in {root_image}: {detail}")
    try:
        doc = json.loads(proc.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SlotBundleBuildError(
            f"invalid {RELEASE_MANIFEST_PATH} in {root_image}: {exc}"
        ) from exc
    if not isinstance(doc, dict) or "models" not in doc:
        raise SlotBundleBuildError(f"{RELEASE_MANIFEST_PATH} in {root_image} has no models list")
    return _validate_models(doc["models"])


def _validate_models(raw: object) -> list[dict[str, Any]]:
    """Validate model references and keep the fields the slot-bundle contract has."""
    if not isinstance(raw, list):
        raise SlotBundleBuildError("models JSON must be a list of model objects")

    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    validated: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise SlotBundleBuildError(f"models[{idx}] must be an object")
        model_id = entry.get("id")
        model_path = entry.get("path")
        sha256 = entry.get("sha256")
        size_bytes = entry.get("size_bytes")

        if not isinstance(model_id, str) or not (1 <= len(model_id) <= 128):
            raise SlotBundleBuildError(f"models[{idx}].id must be a non-empty string")
        if not isinstance(model_path, str) or _REL_PATH_RE.fullmatch(model_path) is None:
            raise SlotBundleBuildError(f"models[{idx}].path is not a safe relative path")
        if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
            raise SlotBundleBuildError(f"models[{idx}].sha256 must be 64 lowercase hex digits")
        if size_bytes is not None and (
            isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 1
        ):
            raise SlotBundleBuildError(f"models[{idx}].size_bytes must be a positive integer")
        if model_id in seen_ids:
            raise SlotBundleBuildError(f"duplicate model id: {model_id!r}")
        if model_path in seen_paths:
            raise SlotBundleBuildError(f"duplicate model path: {model_path!r}")
        seen_ids.add(model_id)
        seen_paths.add(model_path)

        item: dict[str, Any] = {"id": model_id, "path": model_path, "sha256": sha256}
        if size_bytes is not None:
            item["size_bytes"] = size_bytes
        validated.append(item)
    return validated


def _compress_file_zstd(src_path: Path, dst_path: Path) -> None:
    """Stream-compress ``src_path`` to ``dst_path`` as a Zstandard frame."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None

    if stdlib_zstd is not None:
        compressor = stdlib_zstd.ZstdCompressor()
        with src_path.open("rb") as in_fh, dst_path.open("wb") as out_fh:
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
        raise SlotBundleBuildError("zstd CLI is required on Python <3.14 (install package 'zstd')")
    proc = subprocess.run(
        [zstd_bin, "-q", "-f", "-o", str(dst_path), str(src_path)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise SlotBundleBuildError(f"zstd compression failed for {src_path}: {err}")


def _sign_manifest_cms(
    manifest_path: Path,
    sig_path: Path,
    *,
    key_path: Path,
    cert_path: Path,
    certfile_path: Path | None = None,
) -> None:
    """Create a detached DER CMS signature over ``manifest_path`` using ``openssl cms``."""
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        raise SlotBundleBuildError("openssl CLI is required to sign slot bundle manifests")
    for label, p in (("signing key", key_path), ("signing certificate", cert_path)):
        if not p.is_file():
            raise SlotBundleBuildError(f"{label} not found at {p}")
    if certfile_path is not None and not certfile_path.is_file():
        raise SlotBundleBuildError(f"extra certfile not found at {certfile_path}")

    cmd = [
        openssl_bin,
        "cms",
        "-sign",
        "-binary",
        "-nosmimecap",
        "-md",
        "sha256",
        "-signer",
        str(cert_path),
        "-inkey",
        str(key_path),
        "-in",
        str(manifest_path),
        "-out",
        str(sig_path),
        "-outform",
        "DER",
    ]
    if certfile_path is not None:
        cmd.extend(["-certfile", str(certfile_path)])

    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise SlotBundleBuildError(f"openssl cms -sign failed: {err}")


def _add_file_member(tf: tarfile.TarFile, name: str, path: Path, *, mtime: int) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = path.stat().st_size
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mtime = mtime
    with path.open("rb") as fh:
        tf.addfile(info, fh)


def _add_bytes_member(tf: tarfile.TarFile, name: str, payload: bytes, *, mtime: int) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mtime = mtime
    tf.addfile(info, io.BytesIO(payload))


def build_slot_bundle(
    *,
    boot_image: Path,
    root_image: Path,
    release: str,
    platform: str,
    schema_head: int,
    key_path: Path,
    cert_path: Path,
    output_path: Path,
    models_path: Path | None = None,
    models_from_root_image: bool = False,
    certfile_path: Path | None = None,
    built_at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build and sign one slot bundle archive atomically at ``output_path``."""
    if _SEMVER_RE.fullmatch(release) is None:
        raise SlotBundleBuildError(f"invalid SemVer release string: {release!r}")
    if _PLATFORM_RE.fullmatch(platform) is None or len(platform) > 64:
        raise SlotBundleBuildError(f"invalid platform identifier: {platform!r}")
    if isinstance(schema_head, bool) or not isinstance(schema_head, int) or schema_head < 1:
        raise SlotBundleBuildError(f"schema_head must be an integer >= 1, got {schema_head!r}")

    boot_size, boot_sha256 = _validate_regular_nonempty_file(boot_image, "boot image")
    root_size, root_sha256 = _validate_regular_nonempty_file(root_image, "root image")
    models = (
        _read_root_image_models(root_image) if models_from_root_image else _load_models(models_path)
    )

    ts = built_at.astimezone(dt.UTC) if built_at is not None else dt.datetime.now(dt.UTC)
    built_at_iso = ts.isoformat(timespec="seconds").replace("+00:00", "Z")
    archive_mtime = int(ts.timestamp())

    manifest: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "kind": MANIFEST_KIND,
        "release": release,
        "platform": platform,
        "built_at": built_at_iso,
        "schema_head": schema_head,
        "boot": {"size_bytes": boot_size, "sha256": boot_sha256},
        "root": {"size_bytes": root_size, "sha256": root_sha256},
        "models": models,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_archive = output_path.with_name(
        f".{output_path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    )
    replaced = False
    try:
        with tempfile.TemporaryDirectory(dir=output_path.parent, prefix=".slot-build-") as work:
            work_dir = Path(work)
            manifest_file = work_dir / "manifest.json"
            sig_file = work_dir / "manifest.json.cms"
            boot_zst = work_dir / "boot.img.zst"
            root_zst = work_dir / "root.img.zst"

            manifest_file.write_bytes(manifest_bytes)
            _sign_manifest_cms(
                manifest_file,
                sig_file,
                key_path=key_path,
                cert_path=cert_path,
                certfile_path=certfile_path,
            )
            _compress_file_zstd(boot_image, boot_zst)
            _compress_file_zstd(root_image, root_zst)

            with tarfile.open(tmp_archive, "w:", format=tarfile.PAX_FORMAT) as tf:
                _add_bytes_member(tf, "manifest.json", manifest_bytes, mtime=archive_mtime)
                _add_file_member(tf, "manifest.json.cms", sig_file, mtime=archive_mtime)
                _add_file_member(tf, "boot.img.zst", boot_zst, mtime=archive_mtime)
                _add_file_member(tf, "root.img.zst", root_zst, mtime=archive_mtime)

            with tmp_archive.open("rb") as fh:
                os.fsync(fh.fileno())
        os.replace(tmp_archive, output_path)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_archive.unlink(missing_ok=True)

    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and CMS-sign a Silvasonic A/B slot bundle from boot.img and root.img."
    )
    parser.add_argument("--boot-image", type=Path, required=True, help="Path to FAT32 boot.img")
    parser.add_argument("--root-image", type=Path, required=True, help="Path to ext4 root.img")
    parser.add_argument("--release", required=True, help="SemVer release identifier")
    parser.add_argument(
        "--platform",
        default=DEFAULT_PLATFORM,
        help=f"Target hardware platform (default: {DEFAULT_PLATFORM})",
    )
    parser.add_argument(
        "--schema-head",
        type=int,
        required=True,
        help="SQLite PRAGMA user_version schema head of this slot image",
    )
    parser.add_argument(
        "--models-json",
        type=Path,
        default=None,
        help="JSON list of pinned model references, for a root image that holds no release "
        "(default: read from the release in the root image)",
    )
    parser.add_argument("--key", type=Path, required=True, help="Path to PEM signing private key")
    parser.add_argument(
        "--cert", type=Path, required=True, help="Path to PEM signing X.509 certificate"
    )
    parser.add_argument(
        "--chain",
        "--certfile",
        dest="certfile",
        type=Path,
        default=None,
        help="Optional PEM intermediate certificate chain to embed in the CMS signature",
    )
    parser.add_argument("--output", type=Path, required=True, help="Destination slot bundle path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for building and signing a slot bundle."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        build_slot_bundle(
            boot_image=args.boot_image,
            root_image=args.root_image,
            release=args.release,
            platform=args.platform,
            schema_head=args.schema_head,
            key_path=args.key,
            cert_path=args.cert,
            output_path=args.output,
            models_path=args.models_json,
            models_from_root_image=args.models_json is None,
            certfile_path=args.certfile,
        )
    except SlotBundleBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
