"""Bundle verification, image cache, ``debugfs`` inspection, and model fetch (ADR-0057 §2.4-§2.5).

Verifies the slot bundle with ``silvasonic_slot.bundle``, enforces platform
``rpi5-arm64`` and at least 180 days of signing certificate validity, unpacks
``boot.img`` and ``root.img`` into a workstation cache, reads the release's
manifest, defaults, profiles, and account tables directly from the verified
``root.img`` via ``debugfs`` (no mount, no root), cross-checks bundle vs release
model lists, and fetches/verifies the models via ``scripts/model_assets.py``
with zero pins or addresses taken from the checkout.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _provision import DEFAULT_KEYRING_PATH, ensure_repo_import_paths
from _provision.secrets import SecretRedactor, run_clean_subprocess

ensure_repo_import_paths()

import model_assets  # noqa: E402
from silvasonic_layout import persistence  # noqa: E402
from silvasonic_slot import bundle as slot_bundle  # noqa: E402

#: Target hardware platform required for provisioned Pi 5 media (ADR-0057 §2.3).
REQUIRED_PLATFORM: str = "rpi5-arm64"

#: Minimum remaining validity of the bundle's signing certificate (ADR-0057 §2.4, §2.9).
MIN_CERT_VALIDITY_DAYS: int = 180

_DEBUGFS_BANNER_RE: re.Pattern[str] = re.compile(r"^debugfs\s+\d+\.\d+")
_PROFILE_SLUG_RE: re.Pattern[str] = re.compile(r"^\s*slug\s*:\s*['\"]?([A-Za-z0-9._-]+)['\"]?\s*$")
_MAX_MICS_RE: re.Pattern[str] = re.compile(r"^\s*max_microphones\s*:\s*(\d+)\s*(?:#.*)?$")


class BundleCheckError(RuntimeError):
    """Raised when a slot bundle, signing certificate, root image, or model set fails checks."""


@dataclass(frozen=True)
class VerifiedBundleImages:
    """Verified slot bundle manifest, signing expiry, and unpacked cache image paths."""

    bundle_manifest: slot_bundle.ParsedBundleManifest
    boot_img_path: Path
    root_img_path: Path
    cert_not_after: dt.datetime


@dataclass(frozen=True)
class PreparedBundle:
    """Verified slot bundle, unpacked images, release metadata, and verified model cache."""

    bundle_manifest: slot_bundle.ParsedBundleManifest
    boot_img_path: Path
    root_img_path: Path
    models_dir: Path
    release_models: tuple[model_assets.AssetSpec, ...]
    profile_slugs: frozenset[str]
    max_microphones: int
    accounts: persistence.AccountMap
    cert_not_after: dt.datetime


def default_cache_dir() -> Path:
    """Return default workstation cache directory for unpacked bundles and models."""
    override = os.environ.get("SILVASONIC_PROVISION_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "silvasonic-provision"


def _parse_openssl_enddate(raw_output: str) -> dt.datetime:
    for line in raw_output.splitlines():
        if line.startswith("notAfter="):
            raw_date = " ".join(line.removeprefix("notAfter=").strip().split())
            for fmt in ("%b %d %H:%M:%S %Y %Z", "%b %d %H:%M:%S %Y"):
                try:
                    parsed = dt.datetime.strptime(raw_date, fmt)
                except ValueError:
                    continue
                return parsed.replace(tzinfo=dt.UTC)
    raise BundleCheckError(f"cannot parse signing certificate expiry from openssl: {raw_output!r}")


def _verify_signer_certificate_validity(
    bundle_path: Path,
    *,
    keyring_path: Path,
    now_utc: dt.datetime,
    work_dir: Path,
    redactor: SecretRedactor | None = None,
) -> dt.datetime:
    """Extract the verified CMS signer cert and refuse expiry within 180 days."""
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        raise BundleCheckError("openssl CLI is required to inspect signing certificate expiry")

    manifest_bytes: bytes | None = None
    sig_bytes: bytes | None = None
    with tarfile.open(bundle_path, "r:") as tf:
        for name in ("manifest.json", "manifest.json.cms"):
            fh = tf.extractfile(tf.getmember(name))
            if fh is None:
                raise BundleCheckError(f"cannot read {name} from {bundle_path}")
            data = fh.read()
            if name == "manifest.json":
                manifest_bytes = data
            else:
                sig_bytes = data
    assert manifest_bytes is not None and sig_bytes is not None

    work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work_dir, prefix=".cert-check-") as tmp:
        tmp_path = Path(tmp)
        mf = tmp_path / "manifest.json"
        sf = tmp_path / "manifest.json.cms"
        signer_pem = tmp_path / "signer.pem"
        mf.write_bytes(manifest_bytes)
        sf.write_bytes(sig_bytes)

        attime = int(now_utc.timestamp())
        verify_proc = run_clean_subprocess(
            [
                openssl_bin,
                "cms",
                "-verify",
                "-binary",
                "-inform",
                "DER",
                "-in",
                str(sf),
                "-content",
                str(mf),
                "-CAfile",
                str(keyring_path),
                "-no-CApath",
                "-no-CAstore",
                "-purpose",
                "any",
                "-attime",
                str(attime),
                "-signer",
                str(signer_pem),
                "-out",
                "/dev/null",
            ],
            redactor=redactor,
        )
        if verify_proc.returncode != 0 or not signer_pem.is_file():
            err = verify_proc.stderr.decode("utf-8", errors="replace").strip()
            raise BundleCheckError(f"cannot extract verified signer certificate: {err}")

        date_proc = run_clean_subprocess(
            [openssl_bin, "x509", "-in", str(signer_pem), "-noout", "-enddate"],
            redactor=redactor,
        )
        if date_proc.returncode != 0:
            err = date_proc.stderr.decode("utf-8", errors="replace").strip()
            raise BundleCheckError(f"cannot read signer certificate expiry: {err}")
        not_after = _parse_openssl_enddate(date_proc.stdout.decode("utf-8", errors="replace"))

    remaining = not_after - now_utc
    if remaining < dt.timedelta(days=MIN_CERT_VALIDITY_DAYS):
        raise BundleCheckError(
            f"signing certificate expires on {not_after.date().isoformat()} "
            f"({remaining.days} days remaining; minimum required is {MIN_CERT_VALIDITY_DAYS} days)"
        )
    return not_after


def _file_matches_spec(path: Path, *, expected_size: int, expected_sha256: str) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        if path.stat().st_size != expected_size:
            return False
        return slot_bundle.hash_file_sha256(path) == expected_sha256
    except OSError:
        return False


def _unpack_bundle_images(
    bundle_path: Path,
    manifest: slot_bundle.ParsedBundleManifest,
    *,
    bundle_cache_dir: Path,
) -> tuple[Path, Path]:
    """Unpack ``boot.img`` and ``root.img`` into cache atomically, verifying SHA-256."""
    bundle_cache_dir.mkdir(parents=True, exist_ok=True)
    targets = (
        (
            "boot.img.zst",
            bundle_cache_dir / "boot.img",
            manifest.boot_size_bytes,
            manifest.boot_sha256,
        ),
        (
            "root.img.zst",
            bundle_cache_dir / "root.img",
            manifest.root_size_bytes,
            manifest.root_sha256,
        ),
    )

    with tarfile.open(bundle_path, "r:") as tf:
        for member_name, dest_path, expected_size, expected_sha in targets:
            if _file_matches_spec(
                dest_path, expected_size=expected_size, expected_sha256=expected_sha
            ):
                continue
            member = tf.getmember(member_name)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise BundleCheckError(f"cannot read {member_name} from {bundle_path}")

            tmp_path = (
                bundle_cache_dir / f".{dest_path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
            )
            digest = hashlib.sha256()
            written = 0
            try:
                with tmp_path.open("wb") as out_fh:
                    for chunk in slot_bundle._iter_decompressed_zstd_chunks(
                        src_fh, member_name=member_name, expected_size=expected_size
                    ):
                        out_fh.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                actual_sha = digest.hexdigest()
                if written != expected_size or actual_sha != expected_sha:
                    raise BundleCheckError(
                        f"{member_name} verification failed on unpack: "
                        f"size={written}/{expected_size}, sha={actual_sha}/{expected_sha}"
                    )
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, dest_path)
            finally:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    return bundle_cache_dir / "boot.img", bundle_cache_dir / "root.img"


def _run_debugfs(
    root_img: Path,
    command: str,
    *,
    redactor: SecretRedactor | None = None,
) -> bytes:
    debugfs_bin = shutil.which("debugfs")
    if debugfs_bin is None:
        raise BundleCheckError("debugfs (e2fsprogs) is required to inspect root.img")
    proc = run_clean_subprocess(
        [debugfs_bin, "-R", command, str(root_img)],
        redactor=redactor,
    )
    stderr_lines = [
        line
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
    ]
    if proc.returncode != 0 or stderr_lines:
        detail = "; ".join(stderr_lines) or f"exit status {proc.returncode}"
        raise BundleCheckError(f"debugfs {command!r} failed on {root_img.name}: {detail}")
    return proc.stdout


def _read_root_text(
    root_img: Path,
    inner_path: str,
    *,
    redactor: SecretRedactor | None = None,
) -> str:
    raw = _run_debugfs(root_img, f"cat {inner_path}", redactor=redactor)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleCheckError(f"{inner_path} in root.img is not valid UTF-8: {exc}") from exc


def _list_root_dir(
    root_img: Path,
    inner_dir: str,
    *,
    redactor: SecretRedactor | None = None,
) -> list[str]:
    raw = _run_debugfs(root_img, f"ls -p {inner_dir}", redactor=redactor).decode(
        "utf-8", errors="replace"
    )
    names: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("/"):
            continue
        parts = line.split("/")
        # Format: /inode/mode/uid/gid/name/size/
        if len(parts) >= 6:
            name = parts[5]
            if name and name not in {".", ".."}:
                names.append(name)
    return sorted(names)


def _parse_max_microphones(defaults_yml_text: str) -> int:
    in_recording = False
    for raw_line in defaults_yml_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw_line.startswith((" ", "\t")):
            in_recording = stripped.startswith("recording:")
            continue
        if in_recording:
            match = _MAX_MICS_RE.match(raw_line)
            if match is not None:
                val = int(match.group(1))
                if val >= 1:
                    return val
    raise BundleCheckError("cannot parse recording.max_microphones from release defaults.yml")


def _parse_profile_slug(profile_yml_text: str, *, fallback_filename: str) -> str:
    for line in profile_yml_text.splitlines():
        match = _PROFILE_SLUG_RE.match(line)
        if match is not None:
            return match.group(1)
    return Path(fallback_filename).stem


def _reconcile_model_lists(
    bundle_models: tuple[slot_bundle.ModelSpec, ...],
    release_models: list[model_assets.AssetSpec],
) -> None:
    """Refuse a bundle whose bundle manifest and release manifest model lists differ."""
    bundle_by_id: dict[str, slot_bundle.ModelSpec] = {}
    for item in bundle_models:
        if item.id in bundle_by_id:
            raise BundleCheckError(f"duplicate model id {item.id!r} in bundle manifest")
        bundle_by_id[item.id] = item

    release_by_id: dict[str, model_assets.AssetSpec] = {}
    for item in release_models:
        if item.id in release_by_id:
            raise BundleCheckError(f"duplicate model id {item.id!r} in release manifest")
        release_by_id[item.id] = item

    if set(bundle_by_id) != set(release_by_id):
        only_bundle = sorted(set(bundle_by_id) - set(release_by_id))
        only_release = sorted(set(release_by_id) - set(bundle_by_id))
        raise BundleCheckError(
            "bundle manifest and release manifest model lists differ "
            f"(only in bundle: {only_bundle}, only in release: {only_release})"
        )

    for model_id in sorted(bundle_by_id):
        b_item = bundle_by_id[model_id]
        r_item = release_by_id[model_id]
        if b_item.path != r_item.path:
            raise BundleCheckError(
                f"model {model_id!r} path differs between bundle ({b_item.path!r}) "
                f"and release manifest ({r_item.path!r})"
            )
        if b_item.sha256 != r_item.sha256:
            raise BundleCheckError(
                f"model {model_id!r} sha256 differs between bundle ({b_item.sha256}) "
                f"and release manifest ({r_item.sha256})"
            )
        if (
            b_item.size_bytes is not None
            and r_item.size_bytes is not None
            and b_item.size_bytes != r_item.size_bytes
        ):
            raise BundleCheckError(
                f"model {model_id!r} size_bytes differs between bundle ({b_item.size_bytes}) "
                f"and release manifest ({r_item.size_bytes})"
            )


def prepare_verified_bundle_images(
    bundle_path: Path,
    *,
    expected_sha256: str | None = None,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    now_utc: dt.datetime | None = None,
    redactor: SecretRedactor | None = None,
    required_platform: str = REQUIRED_PLATFORM,
) -> VerifiedBundleImages:
    """Verify bundle + 180-day cert and unpack ``boot.img``/``root.img`` into cache (no models)."""
    effective_now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    effective_cache = cache_dir if cache_dir is not None else default_cache_dir()
    effective_cache.mkdir(parents=True, exist_ok=True)

    try:
        manifest = slot_bundle.verify_and_read_bundle(
            bundle_path,
            keyring_path=keyring_path,
            now_utc=effective_now,
            clock_synced=True,
            work_dir=effective_cache,
        )
    except slot_bundle.BundleVerificationError as exc:
        raise BundleCheckError(f"bundle verification failed ({exc.code}): {exc}") from exc

    if expected_sha256 is not None and manifest.bundle_sha256 != expected_sha256:
        raise BundleCheckError(
            f"bundle SHA-256 mismatch: expected {expected_sha256}, got {manifest.bundle_sha256}"
        )

    if manifest.platform != required_platform:
        raise BundleCheckError(
            f"unsupported bundle platform {manifest.platform!r} (expected {required_platform!r})"
        )

    cert_not_after = _verify_signer_certificate_validity(
        bundle_path,
        keyring_path=keyring_path,
        now_utc=effective_now,
        work_dir=effective_cache,
        redactor=redactor,
    )

    bundle_images_dir = effective_cache / "bundles" / manifest.bundle_sha256
    try:
        boot_img, root_img = _unpack_bundle_images(
            bundle_path,
            manifest,
            bundle_cache_dir=bundle_images_dir,
        )
    except slot_bundle.BundleVerificationError as exc:
        raise BundleCheckError(f"bundle image verification failed ({exc.code}): {exc}") from exc

    return VerifiedBundleImages(
        bundle_manifest=manifest,
        boot_img_path=boot_img,
        root_img_path=root_img,
        cert_not_after=cert_not_after,
    )


def prepare_bundle_and_models(
    bundle_path: Path,
    *,
    expected_sha256: str | None = None,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    model_source_cache: Path | None = None,
    now_utc: dt.datetime | None = None,
    redactor: SecretRedactor | None = None,
    required_platform: str = REQUIRED_PLATFORM,
) -> PreparedBundle:
    """Verify bundle + cert, unpack images into cache, inspect release, and fetch/verify models."""
    effective_cache = cache_dir if cache_dir is not None else default_cache_dir()
    verified = prepare_verified_bundle_images(
        bundle_path,
        expected_sha256=expected_sha256,
        keyring_path=keyring_path,
        cache_dir=effective_cache,
        now_utc=now_utc,
        redactor=redactor,
        required_platform=required_platform,
    )
    manifest = verified.bundle_manifest
    boot_img = verified.boot_img_path
    root_img = verified.root_img_path
    cert_not_after = verified.cert_not_after

    # Read release manifest, defaults, profiles, and accounts from verified root.img via debugfs.
    release_manifest_raw = _read_root_text(
        root_img, "/opt/silvasonic/current/manifest.json", redactor=redactor
    )
    try:
        release_doc: Any = json.loads(release_manifest_raw)
    except json.JSONDecodeError as exc:
        raise BundleCheckError(f"invalid release manifest.json in root.img: {exc}") from exc
    if not isinstance(release_doc, dict) or not isinstance(release_doc.get("models"), list):
        raise BundleCheckError("release manifest.json in root.img is missing a 'models' list")

    try:
        release_models = [model_assets.parse_asset_dict(item) for item in release_doc["models"]]
    except model_assets.ModelAssetError as exc:
        raise BundleCheckError(f"invalid model entry in release manifest: {exc}") from exc

    _reconcile_model_lists(manifest.models, release_models)

    defaults_yml = _read_root_text(
        root_img, "/opt/silvasonic/current/share/config/defaults.yml", redactor=redactor
    )
    max_microphones = _parse_max_microphones(defaults_yml)

    profile_files = _list_root_dir(
        root_img, "/opt/silvasonic/current/share/config/profiles", redactor=redactor
    )
    slugs: set[str] = set()
    for filename in profile_files:
        if not filename.endswith(".yml"):
            continue
        prof_text = _read_root_text(
            root_img,
            f"/opt/silvasonic/current/share/config/profiles/{filename}",
            redactor=redactor,
        )
        slugs.add(_parse_profile_slug(prof_text, fallback_filename=filename))

    passwd_text = _read_root_text(root_img, "/etc/passwd", redactor=redactor)
    group_text = _read_root_text(root_img, "/etc/group", redactor=redactor)
    try:
        accounts = persistence.AccountMap.from_passwd_group(passwd_text, group_text)
    except persistence.PersistenceError as exc:
        raise BundleCheckError(f"invalid /etc/passwd or /etc/group in root.img: {exc}") from exc

    models_dir = effective_cache / "models"
    try:
        # repo_root=None guarantees zero pins or files come from the repository checkout.
        model_assets.fetch_assets(
            release_models,
            models_dir,
            cache_dir=model_source_cache,
            repo_root=None,
        )
        model_assets.verify_assets(release_models, models_dir)
    except model_assets.ModelAssetError as exc:
        raise BundleCheckError(f"model fetch/verification failed: {exc}") from exc

    return PreparedBundle(
        bundle_manifest=manifest,
        boot_img_path=boot_img,
        root_img_path=root_img,
        models_dir=models_dir,
        release_models=tuple(release_models),
        profile_slugs=frozenset(slugs),
        max_microphones=max_microphones,
        accounts=accounts,
        cert_not_after=cert_not_after,
    )
