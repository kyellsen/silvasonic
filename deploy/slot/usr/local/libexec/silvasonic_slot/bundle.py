"""Signed A/B slot bundle verification, SemVer comparison, and streaming writes.

Implements step 1 signature/manifest verification (R8) and step 3 compressed
image streaming + read-back verification (ADR-0044 §5.4) using Python's
standard library plus ``openssl`` and ``zstd`` (when on Python <3.14).
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import hashlib
import importlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

#: Highest ``slot-bundle`` contract major version supported by this switcher.
SUPPORTED_CONTRACT_VERSION = 1

#: Optional ``kind`` value inside a ``slot-bundle`` manifest (slot-bundle 1.1.0, ADR-0044 §6 D3).
SLOT_BUNDLE_KIND = "silvasonic-slot-bundle"

REQUIRED_BUNDLE_MEMBERS: tuple[str, ...] = (
    "manifest.json",
    "manifest.json.cms",
    "boot.img.zst",
    "root.img.zst",
)

_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_SIGNATURE_BYTES = 256 * 1024
_CHUNK_BYTES = 1024 * 1024

_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_BUILD_ID = r"[0-9A-Za-z-]+"
_SEMVER_RE = re.compile(
    rf"\A(?P<major>{_SEMVER_NUMERIC})\.(?P<minor>{_SEMVER_NUMERIC})\.(?P<patch>{_SEMVER_NUMERIC})"
    rf"(?:-(?P<pre>{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*))?"
    rf"(?:\+(?P<build>{_SEMVER_BUILD_ID}(?:\.{_SEMVER_BUILD_ID})*))?\Z"
)
_PLATFORM_RE = re.compile(r"\A[a-z0-9]+(?:[-_][a-z0-9]+)+\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_RFC3339_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
_REL_PATH_RE = re.compile(rf"\A{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*\Z")


class BundleVerificationError(RuntimeError):
    """Structured error raised when a slot bundle fails archive, CMS, or manifest checks."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        """Store machine-readable error code and optional diagnostic fields."""
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = details or {}


@dataclass(frozen=True)
class ModelSpec:
    """One pinned ML model entry from a verified ``slot-bundle`` manifest."""

    id: str
    path: str
    sha256: str
    size_bytes: int | None = None


@dataclass(frozen=True)
class ParsedBundleManifest:
    """Verified ``slot-bundle`` manifest metadata and archive digest."""

    contract_version: int
    release: str
    platform: str
    built_at: str
    schema_head: int
    boot_size_bytes: int
    boot_sha256: str
    root_size_bytes: int
    root_sha256: str
    models: tuple[ModelSpec, ...]
    bundle_name: str
    bundle_sha256: str


def parse_rfc3339_utc(raw: str) -> dt.datetime | None:
    """Parse an RFC 3339 timestamp with timezone into an aware UTC ``datetime``."""
    if not isinstance(raw, str) or _RFC3339_RE.fullmatch(raw) is None:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.UTC)


def compare_semver(left: str, right: str) -> int:
    """Compare two SemVer 2.0.0 strings per SemVer precedence (returns -1, 0, or 1)."""
    ml = _SEMVER_RE.fullmatch(left)
    mr = _SEMVER_RE.fullmatch(right)
    if ml is None or mr is None:
        raise ValueError(f"cannot compare non-SemVer strings: {left!r} vs {right!r}")

    core_l = (int(ml.group("major")), int(ml.group("minor")), int(ml.group("patch")))
    core_r = (int(mr.group("major")), int(mr.group("minor")), int(mr.group("patch")))
    if core_l != core_r:
        return -1 if core_l < core_r else 1

    pre_l = ml.group("pre")
    pre_r = mr.group("pre")
    if pre_l is None and pre_r is None:
        return 0
    if pre_l is None:
        return 1
    if pre_r is None:
        return -1

    parts_l = pre_l.split(".")
    parts_r = pre_r.split(".")
    for a, b in zip(parts_l, parts_r, strict=False):
        if a == b:
            continue
        a_num = a.isdigit()
        b_num = b.isdigit()
        if a_num and b_num:
            return -1 if int(a) < int(b) else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if a < b else 1
    if len(parts_l) != len(parts_r):
        return -1 if len(parts_l) < len(parts_r) else 1
    return 0


def hash_file_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _drop_page_cache(fd: int, size_bytes: int) -> None:
    """Advise the kernel to drop clean pages so read-back reads from the medium (F11)."""
    if hasattr(os, "posix_fadvise") and size_bytes > 0:
        with contextlib.suppress(OSError):
            os.posix_fadvise(fd, 0, size_bytes, os.POSIX_FADV_DONTNEED)


def hash_partition_prefix(path: Path, size_bytes: int) -> str:
    """Read exactly ``size_bytes`` from ``path`` (dropping cache first) and return SHA-256."""
    if size_bytes < 1:
        raise BundleVerificationError("image_size_mismatch", f"invalid size_bytes={size_bytes}")
    digest = hashlib.sha256()
    remaining = size_bytes
    with path.open("rb") as fh:
        _drop_page_cache(fh.fileno(), size_bytes)
        while remaining > 0:
            chunk = fh.read(min(_CHUNK_BYTES, remaining))
            if not chunk:
                raise BundleVerificationError(
                    "image_size_mismatch",
                    f"partition/file {path} shorter than expected {size_bytes} bytes",
                )
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _classify_openssl_cms_error(stderr: str) -> str:
    low = stderr.lower()
    if "certificate has expired" in low:
        return "certificate_expired"
    if "certificate is not yet valid" in low:
        return "certificate_not_yet_valid"
    if (
        "unable to get local issuer certificate" in low
        or "self-signed certificate" in low
        or "self signed certificate" in low
        or "unable to verify the first certificate" in low
        or "untrusted" in low
    ):
        return "certificate_untrusted"
    return "signature_invalid"


def _verify_cms_signature(
    manifest_bytes: bytes,
    sig_bytes: bytes,
    *,
    keyring_path: Path,
    work_parent: Path | None,
    now_utc: dt.datetime,
    clock_floor_utc: dt.datetime | None,
    clock_synced: bool,
) -> None:
    if not sig_bytes:
        raise BundleVerificationError("signature_missing", "slot bundle signature is empty")
    if not keyring_path.is_file():
        raise BundleVerificationError(
            "keyring_missing", f"slot keyring not found at {keyring_path}"
        )
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        raise BundleVerificationError("openssl_missing", "openssl CLI is required for CMS check")

    effective_time = now_utc
    floor_applied = False
    # F3: apply the monotonic floor only when the clock is unsynchronized (or sync state unknown).
    if not clock_synced and clock_floor_utc is not None and clock_floor_utc > effective_time:
        effective_time = clock_floor_utc
        floor_applied = True
    attime = int(effective_time.timestamp())

    if work_parent is not None:
        work_parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=work_parent, prefix=".slot-verify-") as tmp:
        tmp_dir = Path(tmp)
        mf = tmp_dir / "manifest.json"
        sf = tmp_dir / "manifest.json.cms"
        mf.write_bytes(manifest_bytes)
        sf.write_bytes(sig_bytes)

        proc = subprocess.run(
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
                "-out",
                "/dev/null",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode != 0:
        err_text = proc.stderr.strip() or proc.stdout.strip() or "openssl cms -verify failed"
        code = _classify_openssl_cms_error(err_text)
        details: dict[str, Any] = {
            "clock_synced": clock_synced,
            "wall_clock_utc": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "effective_check_time_utc": effective_time.isoformat(timespec="seconds").replace(
                "+00:00", "Z"
            ),
            "clock_floor_applied": floor_applied,
            "openssl_stderr": err_text,
        }
        if clock_floor_utc is not None:
            details["clock_floor_utc"] = clock_floor_utc.isoformat(timespec="seconds").replace(
                "+00:00", "Z"
            )
        clock_note = ""
        if not clock_synced and code in ("certificate_expired", "certificate_not_yet_valid"):
            clock_note = (
                " (system clock is not synchronized; sync clock before retrying — "
                "signature time checks are never bypassed)"
            )
        raise BundleVerificationError(
            code,
            f"slot bundle signature verification failed ({code}): {err_text}{clock_note}",
            details=details,
        )


def _validate_image_spec(raw: Any, *, label: str) -> tuple[int, str]:
    if not isinstance(raw, dict):
        raise BundleVerificationError("manifest_invalid", f"manifest.{label} must be an object")
    size = raw.get("size_bytes")
    sha = raw.get("sha256")
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise BundleVerificationError(
            "manifest_invalid", f"manifest.{label}.size_bytes must be a positive integer"
        )
    if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
        raise BundleVerificationError(
            "manifest_invalid", f"manifest.{label}.sha256 must be 64 lowercase hex digits"
        )
    return size, sha


def _validate_manifest_doc(
    doc: Any, *, bundle_name: str, bundle_sha256: str
) -> ParsedBundleManifest:
    """Tolerantly validate a parsed ``slot-bundle`` manifest (ADR-0042 B-2)."""
    if not isinstance(doc, dict):
        raise BundleVerificationError("manifest_invalid", "manifest.json must be a JSON object")

    raw_cv = doc.get("contract_version", 1)
    if isinstance(raw_cv, bool) or not isinstance(raw_cv, int) or raw_cv < 1:
        raise BundleVerificationError("manifest_invalid", f"invalid contract_version: {raw_cv!r}")
    if raw_cv > SUPPORTED_CONTRACT_VERSION:
        raise BundleVerificationError(
            "contract_version_unsupported",
            f"unsupported slot-bundle contract_version {raw_cv} "
            f"(max supported: {SUPPORTED_CONTRACT_VERSION})",
        )

    kind = doc.get("kind")
    if kind is not None and kind != SLOT_BUNDLE_KIND:
        raise BundleVerificationError(
            "manifest_invalid",
            f"unexpected slot-bundle kind {kind!r} (expected {SLOT_BUNDLE_KIND!r})",
        )

    release = doc.get("release")
    if not isinstance(release, str) or _SEMVER_RE.fullmatch(release) is None:
        raise BundleVerificationError("manifest_invalid", f"invalid release SemVer: {release!r}")

    platform = doc.get("platform")
    if (
        not isinstance(platform, str)
        or not (3 <= len(platform) <= 64)
        or _PLATFORM_RE.fullmatch(platform) is None
    ):
        raise BundleVerificationError("manifest_invalid", f"invalid platform: {platform!r}")

    built_at = doc.get("built_at")
    if not isinstance(built_at, str) or parse_rfc3339_utc(built_at) is None:
        raise BundleVerificationError(
            "manifest_invalid", f"invalid RFC 3339 built_at timestamp: {built_at!r}"
        )

    schema_head = doc.get("schema_head")
    if isinstance(schema_head, bool) or not isinstance(schema_head, int) or schema_head < 1:
        raise BundleVerificationError(
            "manifest_invalid", f"schema_head must be an integer >= 1, got {schema_head!r}"
        )

    boot_size, boot_sha = _validate_image_spec(doc.get("boot"), label="boot")
    root_size, root_sha = _validate_image_spec(doc.get("root"), label="root")

    raw_models = doc.get("models", [])
    if not isinstance(raw_models, list):
        raise BundleVerificationError("manifest_invalid", "manifest.models must be a list")

    models: list[ModelSpec] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for idx, entry in enumerate(raw_models):
        if not isinstance(entry, dict):
            raise BundleVerificationError("manifest_invalid", f"models[{idx}] must be an object")
        mid = entry.get("id")
        mpath = entry.get("path")
        msha = entry.get("sha256")
        msize = entry.get("size_bytes")
        if not isinstance(mid, str) or not (1 <= len(mid) <= 128):
            raise BundleVerificationError("manifest_invalid", f"models[{idx}].id invalid")
        if not isinstance(mpath, str) or _REL_PATH_RE.fullmatch(mpath) is None:
            raise BundleVerificationError("manifest_invalid", f"models[{idx}].path invalid")
        if not isinstance(msha, str) or _SHA256_RE.fullmatch(msha) is None:
            raise BundleVerificationError("manifest_invalid", f"models[{idx}].sha256 invalid")
        if msize is not None and (
            isinstance(msize, bool) or not isinstance(msize, int) or msize < 1
        ):
            raise BundleVerificationError("manifest_invalid", f"models[{idx}].size_bytes invalid")
        if mid in seen_ids:
            raise BundleVerificationError("manifest_invalid", f"duplicate model id {mid!r}")
        if mpath in seen_paths:
            raise BundleVerificationError("manifest_invalid", f"duplicate model path {mpath!r}")
        seen_ids.add(mid)
        seen_paths.add(mpath)
        models.append(ModelSpec(id=mid, path=mpath, sha256=msha, size_bytes=msize))

    return ParsedBundleManifest(
        contract_version=raw_cv,
        release=release,
        platform=platform,
        built_at=built_at,
        schema_head=schema_head,
        boot_size_bytes=boot_size,
        boot_sha256=boot_sha,
        root_size_bytes=root_size,
        root_sha256=root_sha,
        models=tuple(models),
        bundle_name=bundle_name,
        bundle_sha256=bundle_sha256,
    )


def verify_and_read_bundle(
    bundle_path: Path,
    *,
    keyring_path: Path,
    now_utc: dt.datetime | None = None,
    clock_floor_utc: dt.datetime | None = None,
    clock_synced: bool = True,
    work_dir: Path | None = None,
) -> ParsedBundleManifest:
    """Inspect a slot bundle archive, verify its CMS signature, and parse its manifest."""
    try:
        st = os.lstat(bundle_path)
    except OSError as exc:
        raise BundleVerificationError(
            "bundle_missing", f"slot bundle not found at {bundle_path}: {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise BundleVerificationError(
            "bundle_invalid_archive",
            f"slot bundle must be a regular non-symlink file: {bundle_path}",
        )

    manifest_bytes: bytes | None = None
    sig_bytes: bytes | None = None
    seen_names: list[str] = []
    try:
        with tarfile.open(bundle_path, "r:") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    raise BundleVerificationError(
                        "bundle_invalid_archive",
                        f"bundle member {member.name!r} is not a regular file",
                    )
                if member.name in seen_names:
                    raise BundleVerificationError(
                        "bundle_invalid_archive",
                        f"duplicate bundle member: {member.name!r}",
                    )
                if member.name not in REQUIRED_BUNDLE_MEMBERS:
                    raise BundleVerificationError(
                        "bundle_invalid_archive",
                        f"unexpected bundle member: {member.name!r}",
                    )
                seen_names.append(member.name)
                if member.name == "manifest.json":
                    if member.size > _MAX_MANIFEST_BYTES:
                        raise BundleVerificationError(
                            "manifest_invalid", "manifest.json exceeds size limit"
                        )
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise BundleVerificationError(
                            "manifest_invalid", "cannot read manifest.json from bundle"
                        )
                    manifest_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
                elif member.name == "manifest.json.cms":
                    if member.size > _MAX_SIGNATURE_BYTES:
                        raise BundleVerificationError(
                            "signature_invalid", "manifest.json.cms exceeds size limit"
                        )
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise BundleVerificationError(
                            "signature_missing", "cannot read manifest.json.cms from bundle"
                        )
                    sig_bytes = fh.read(_MAX_SIGNATURE_BYTES + 1)
    except BundleVerificationError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise BundleVerificationError(
            "bundle_invalid_archive", f"invalid tar archive {bundle_path}: {exc}"
        ) from exc

    if sig_bytes is None:
        raise BundleVerificationError(
            "signature_missing", "slot bundle is missing manifest.json.cms signature"
        )
    if manifest_bytes is None:
        raise BundleVerificationError("manifest_invalid", "slot bundle is missing manifest.json")
    missing_members = [m for m in REQUIRED_BUNDLE_MEMBERS if m not in seen_names]
    if missing_members:
        raise BundleVerificationError(
            "bundle_invalid_archive",
            f"slot bundle missing required members: {', '.join(missing_members)}",
        )

    effective_now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    _verify_cms_signature(
        manifest_bytes,
        sig_bytes,
        keyring_path=keyring_path,
        work_parent=work_dir,
        now_utc=effective_now,
        clock_floor_utc=clock_floor_utc,
        clock_synced=clock_synced,
    )

    try:
        parsed_doc = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleVerificationError(
            "manifest_invalid", f"manifest.json is not valid UTF-8 JSON: {exc}"
        ) from exc

    bundle_sha256 = hash_file_sha256(bundle_path)
    return _validate_manifest_doc(
        parsed_doc,
        bundle_name=bundle_path.name,
        bundle_sha256=bundle_sha256,
    )


_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_BE = 2
_IOPRIO_LOWEST_BE = (_IOPRIO_CLASS_BE << 13) | 7
_SYS_IOPRIO_SET: dict[str, int] = {"x86_64": 251, "aarch64": 30}
_SYS_IOPRIO_GET: dict[str, int] = {"x86_64": 252, "aarch64": 31}


@contextlib.contextmanager
def _low_io_priority() -> Generator[None]:
    """Best-effort lowest best-effort I/O priority during slot image streaming (ADR-0044 §5.4).

    Aligns image streaming with the analysis workers' I/O weight (1/20 of capture)
    and restores the prior ``ioprio`` on exit.  Silently no-ops when the syscall
    is unavailable or disallowed in an unprivileged sandbox.
    """
    arch = platform.machine()
    nr_set = _SYS_IOPRIO_SET.get(arch)
    nr_get = _SYS_IOPRIO_GET.get(arch)
    if nr_set is None or nr_get is None:
        yield
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prev = int(libc.syscall(nr_get, _IOPRIO_WHO_PROCESS, 0))
        if prev >= 0:
            libc.syscall(nr_set, _IOPRIO_WHO_PROCESS, 0, _IOPRIO_LOWEST_BE)
    except OSError:
        prev = -1
    try:
        yield
    finally:
        if prev >= 0:
            with contextlib.suppress(OSError):
                libc = ctypes.CDLL(None, use_errno=True)
                libc.syscall(nr_set, _IOPRIO_WHO_PROCESS, 0, prev)


def _iter_decompressed_zstd_chunks(
    src_fh: IO[bytes],
    *,
    member_name: str,
    expected_size: int,
) -> Generator[bytes]:
    """Stream-decompress a Zstandard member in bounded chunks with strict size cap (F3)."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None

    total = 0
    if stdlib_zstd is not None:
        decompressor = stdlib_zstd.ZstdDecompressor()
        while chunk := src_fh.read(_CHUNK_BYTES):
            # Bound every decompress() call to _CHUNK_BYTES so sparse/zero images never
            # allocate gigabytes in one call (Review 3 F7).
            plain: bytes = decompressor.decompress(chunk, max_length=_CHUNK_BYTES)
            while True:
                if plain:
                    if total + len(plain) > expected_size:
                        raise BundleVerificationError(
                            "image_size_mismatch",
                            f"{member_name} decompressed beyond expected {expected_size} bytes",
                        )
                    total += len(plain)
                    yield plain
                if decompressor.needs_input or decompressor.eof:
                    break
                plain = decompressor.decompress(b"", max_length=_CHUNK_BYTES)
        if total != expected_size:
            raise BundleVerificationError(
                "image_size_mismatch",
                f"{member_name} decompressed to {total} bytes, expected {expected_size}",
            )
        return

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise BundleVerificationError("zstd_missing", "zstd CLI required to decompress slot image")

    proc = subprocess.Popen(
        [zstd_bin, "-d", "-q", "-c"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    feed_error: list[BaseException] = []

    def _feed_stdin() -> None:
        assert proc.stdin is not None
        try:
            while in_chunk := src_fh.read(_CHUNK_BYTES):
                try:
                    proc.stdin.write(in_chunk)
                except BrokenPipeError:
                    break
        except BaseException as exc:
            feed_error.append(exc)
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

    feeder = threading.Thread(target=_feed_stdin, daemon=True)
    feeder.start()

    try:
        while out_chunk := proc.stdout.read(_CHUNK_BYTES):
            if total + len(out_chunk) > expected_size:
                proc.kill()
                raise BundleVerificationError(
                    "image_size_mismatch",
                    f"{member_name} decompressed beyond expected {expected_size} bytes",
                )
            total += len(out_chunk)
            yield out_chunk
    finally:
        with contextlib.suppress(OSError):
            proc.stdout.close()
        feeder.join(timeout=5.0)
        stderr_bytes = b""
        with contextlib.suppress(OSError):
            stderr_bytes = proc.stderr.read()
            proc.stderr.close()
        rc = proc.wait()

    if feed_error:
        raise BundleVerificationError(
            "bundle_invalid_archive", f"error reading {member_name}: {feed_error[0]}"
        )
    if rc != 0:
        raise BundleVerificationError(
            "bundle_invalid_archive",
            f"zstd decompression failed for {member_name}: "
            f"{stderr_bytes.decode('utf-8', 'replace').strip()}",
        )
    if total != expected_size:
        raise BundleVerificationError(
            "image_size_mismatch",
            f"{member_name} decompressed to {total} bytes, expected {expected_size}",
        )


def verify_bundle_images(bundle_path: Path, manifest: ParsedBundleManifest) -> None:
    """Stream-verify both compressed images against ``manifest`` before writing anything (F4)."""
    checks = (
        ("boot.img.zst", manifest.boot_size_bytes, manifest.boot_sha256),
        ("root.img.zst", manifest.root_size_bytes, manifest.root_sha256),
    )
    with tarfile.open(bundle_path, "r:") as tf:
        for member_name, expected_size, expected_sha in checks:
            try:
                member = tf.getmember(member_name)
            except KeyError as exc:
                raise BundleVerificationError(
                    "bundle_invalid_archive", f"missing bundle member {member_name!r}"
                ) from exc
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise BundleVerificationError(
                    "bundle_invalid_archive", f"cannot read bundle member {member_name!r}"
                )
            digest = hashlib.sha256()
            for plain in _iter_decompressed_zstd_chunks(
                src_fh, member_name=member_name, expected_size=expected_size
            ):
                digest.update(plain)
            actual = digest.hexdigest()
            if actual != expected_sha:
                raise BundleVerificationError(
                    "image_hash_mismatch",
                    f"{member_name} SHA-256 mismatch before write: got {actual}, "
                    f"expected {expected_sha}",
                )


def stream_decompress_member_to_device(
    bundle_path: Path,
    member_name: str,
    target_path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
) -> None:
    """Stream-decompress ``member_name`` (``.zst``) into ``target_path``, sync, and read back."""
    written = 0
    with _low_io_priority(), tarfile.open(bundle_path, "r:") as tf:
        try:
            member = tf.getmember(member_name)
        except KeyError as exc:
            raise BundleVerificationError(
                "bundle_invalid_archive", f"missing bundle member {member_name!r}"
            ) from exc
        src_fh = tf.extractfile(member)
        if src_fh is None:
            raise BundleVerificationError(
                "bundle_invalid_archive", f"cannot read bundle member {member_name!r}"
            )

        out_fd = os.open(target_path, os.O_RDWR | os.O_CLOEXEC)
        try:
            for plain in _iter_decompressed_zstd_chunks(
                src_fh, member_name=member_name, expected_size=expected_size
            ):
                os.pwrite(out_fd, plain, written)
                written += len(plain)
            os.fsync(out_fd)
            _drop_page_cache(out_fd, expected_size)
        finally:
            os.close(out_fd)

    if written != expected_size:
        raise BundleVerificationError(
            "image_size_mismatch",
            f"{member_name} wrote {written} bytes, expected {expected_size}",
        )

    # Read back from the target partition/file (page cache dropped) and compare SHA-256.
    actual_sha = hash_partition_prefix(target_path, expected_size)
    if actual_sha != expected_sha256:
        raise BundleVerificationError(
            "image_hash_mismatch",
            f"{member_name} read-back SHA-256 mismatch: got {actual_sha}, "
            f"expected {expected_sha256}",
        )
