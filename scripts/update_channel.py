#!/usr/bin/env python3
"""Publish, roll out, promote, verify, inspect, and prune signed update channels.

Implements ADR-0044 §6 (D1-D9) using the Python standard library plus
``openssl`` (and ``zstd`` on Python <3.14).

Served static tree layout (relative to ``--tree <dir>``)::

    v1/<platform>/<channel>.json        # signed UpdateChannelEnvelope (D2)
    v1/<platform>/bundles/<file>        # signed .slot.tar bundle (D1)

Every mutating command holds an exclusive ``fcntl.flock`` lock on
``<tree>/.update-channel.lock``, writes bundles atomically before channels,
self-verifies before publishing, and leaves a tree that ``verify`` accepts even
if killed between any two steps.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib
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
import threading
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

#: Highest ``update-channel`` and ``slot-bundle`` contract major version supported.
SUPPORTED_CONTRACT_VERSION = 1

#: Required ``kind`` value inside every ``update-channel`` payload (D3).
UPDATE_CHANNEL_KIND = "silvasonic-update-channel"

#: Optional ``kind`` value inside a ``slot-bundle`` manifest (slot-bundle 1.1.0, D3).
SLOT_BUNDLE_KIND = "silvasonic-slot-bundle"

#: Default target hardware platform identifier.
DEFAULT_PLATFORM = "rpi5-arm64"

#: Default channel validity window in days (D4).
DEFAULT_VALIDITY_DAYS = 180

#: Highest channel ``sequence`` (contract ``update-channel``, 2**53 - 1).
MAX_SEQUENCE = 9_007_199_254_740_991

#: Remaining signing-certificate days threshold below which a warning is emitted (R3).
CERT_WARN_DAYS = 180

#: Permissive SPDX model licences allowed for redistribution on the update server (up2 R5).
PERMISSIVE_MODEL_LICENSES: frozenset[str] = frozenset(
    {
        "Apache-2.0",
        "MIT",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "CC0-1.0",
        "CC-BY-4.0",
    }
)

_DEBUGFS_BANNER_RE = re.compile(r"^debugfs\s+\d+\.\d+")
_REPO_ROOT = Path(__file__).resolve().parent.parent

#: Required slot-bundle tar members in canonical order.
REQUIRED_BUNDLE_MEMBERS: tuple[str, ...] = (
    "manifest.json",
    "manifest.json.cms",
    "boot.img.zst",
    "root.img.zst",
)

_CHUNK_BYTES = 1024 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_SIGNATURE_BYTES = 256 * 1024
_MAX_CHANNEL_BYTES = 2 * 1024 * 1024

_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_BUILD_ID = r"[0-9A-Za-z-]+"
_SEMVER_RE = re.compile(
    rf"\A(?P<major>{_SEMVER_NUMERIC})\.(?P<minor>{_SEMVER_NUMERIC})\.(?P<patch>{_SEMVER_NUMERIC})"
    rf"(?:-(?P<pre>{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*))?"
    rf"(?:\+(?P<build>{_SEMVER_BUILD_ID}(?:\.{_SEMVER_BUILD_ID})*))?\Z"
)
_PLATFORM_RE = re.compile(r"\A[a-z0-9]+(?:[-_][a-z0-9]+)+\Z")
_CHANNEL_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_GROUP_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_NOTE_LANG_RE = re.compile(r"\A[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")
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
_PEM_CERT_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*[A-Za-z0-9+/=\s]+?\s*-----END CERTIFICATE-----",
    re.DOTALL,
)


class UpdateChannelError(RuntimeError):
    """Raised when channel verification, signing, rollout rules, or locking fail."""


@dataclass(frozen=True)
class VerifiedBundleModel:
    """One pinned ML model entry parsed from a verified slot bundle's manifest."""

    id: str
    path: str
    sha256: str
    size_bytes: int | None = None


@dataclass(frozen=True)
class VerifiedBundle:
    """Verified slot bundle manifest metadata and archive digest."""

    release: str
    platform: str
    schema_head: int
    size_bytes: int
    sha256: str
    boot_size_bytes: int
    boot_sha256: str
    root_size_bytes: int
    root_sha256: str
    models: tuple[VerifiedBundleModel, ...] = ()


@dataclass(frozen=True)
class ChannelBundleRef:
    """Bundle location, byte size, and SHA-256 recorded in a channel payload."""

    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ChannelRollout:
    """Wave parameters recorded in a channel payload."""

    groups: tuple[str, ...]
    percent: int
    paused: bool


@dataclass(frozen=True)
class VerifiedChannel:
    """Parsed and verified ``update-channel`` payload."""

    contract_version: int
    kind: str
    platform: str
    channel: str
    sequence: int
    published_at: dt.datetime
    expires_at: dt.datetime
    release: str
    schema_head: int
    bundle: ChannelBundleRef
    rollout: ChannelRollout
    notes: dict[str, str] | None
    expired: bool


@dataclass(frozen=True)
class ChannelShowEntry:
    """Summary line data returned by ``show``."""

    platform: str
    channel: str
    release: str
    sequence: int
    groups: tuple[str, ...]
    percent: int
    paused: bool
    expires_at: dt.datetime
    signer_not_after: dt.datetime
    bundle_signer_not_after: dt.datetime | None = None
    signature_status: str = "unverified"
    expired: bool = False


def _require_openssl() -> str:
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        raise UpdateChannelError("openssl CLI is required")
    return openssl_bin


def _format_rfc3339(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_rfc3339_utc(raw: Any) -> dt.datetime | None:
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


def _parse_openssl_date(raw: str) -> dt.datetime:
    cleaned = " ".join(raw.strip().split())
    try:
        parsed = dt.datetime.strptime(cleaned, "%b %d %H:%M:%S %Y %Z")
    except ValueError as exc:
        raise UpdateChannelError(f"cannot parse OpenSSL certificate date {raw!r}: {exc}") from exc
    return parsed.replace(tzinfo=dt.UTC)


def compare_semver(left: str, right: str) -> int:
    """Compare two SemVer 2.0.0 strings per SemVer precedence (returns -1, 0, or 1)."""
    ml = _SEMVER_RE.fullmatch(left)
    mr = _SEMVER_RE.fullmatch(right)
    if ml is None or mr is None:
        raise UpdateChannelError(f"cannot compare non-SemVer strings: {left!r} vs {right!r}")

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


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    mode: int = 0o644,
    before_replace: Callable[[], None] | None = None,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    replaced = False
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, target)
        replaced = True
        _fsync_dir(target.parent)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    expected_sha256: str,
    before_replace: Callable[[], None] | None = None,
) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and not dst.is_symlink():
        existing_size, existing_sha = _hash_regular_file(dst)
        if existing_size == src.stat().st_size and existing_sha == expected_sha256:
            if before_replace is not None:
                before_replace()
            return

    tmp_path = dst.with_name(f".{dst.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    replaced = False
    try:
        digest = hashlib.sha256()
        with src.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            while chunk := in_fh.read(_CHUNK_BYTES):
                digest.update(chunk)
                out_fh.write(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if digest.hexdigest() != expected_sha256:
            raise UpdateChannelError(f"bundle changed while copying {src}")
        os.chmod(tmp_path, 0o644)
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, dst)
        replaced = True
        _fsync_dir(dst.parent)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _hash_regular_file(path: Path) -> tuple[int, str]:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise UpdateChannelError(f"cannot stat {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise UpdateChannelError(f"must be a regular non-symlink file: {path}")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


@contextlib.contextmanager
def _tree_lock(tree: Path) -> Generator[None, None, None]:
    """Hold an exclusive non-blocking ``flock`` on ``<tree>/.update-channel.lock``."""
    tree.mkdir(parents=True, exist_ok=True)
    lock_path = tree / ".update-channel.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateChannelError(
                f"update tree {tree} is locked by another update_channel process"
            ) from exc
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_cert_validity(cert_pem: bytes) -> tuple[dt.datetime, dt.datetime]:
    openssl_bin = _require_openssl()
    proc = subprocess.run(
        [openssl_bin, "x509", "-inform", "PEM", "-noout", "-startdate", "-enddate"],
        input=cert_pem,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise UpdateChannelError(f"invalid certificate PEM: {err}")
    not_before_raw = ""
    not_after_raw = ""
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("notBefore="):
            not_before_raw = line.removeprefix("notBefore=").strip()
        elif line.startswith("notAfter="):
            not_after_raw = line.removeprefix("notAfter=").strip()
    if not not_before_raw or not not_after_raw:
        raise UpdateChannelError("openssl x509 returned incomplete validity dates")
    return _parse_openssl_date(not_before_raw), _parse_openssl_date(not_after_raw)


def _check_signing_cert_validity(cert_path: Path, *, now_utc: dt.datetime) -> list[str]:
    """Refuse expired/not-yet-valid signing certs; warn when < 180 days remain (R3)."""
    if not cert_path.is_file():
        raise UpdateChannelError(f"signing certificate not found at {cert_path}")
    not_before, not_after = _read_cert_validity(cert_path.read_bytes())
    if now_utc < not_before:
        raise UpdateChannelError(
            f"signing certificate is not valid until {_format_rfc3339(not_before)}"
        )
    if now_utc >= not_after:
        raise UpdateChannelError(f"signing certificate expired at {_format_rfc3339(not_after)}")
    remaining = not_after - now_utc
    warnings: list[str] = []
    if remaining < dt.timedelta(days=CERT_WARN_DAYS):
        warnings.append(
            f"warning: signing certificate expires in {remaining.days} days "
            f"({_format_rfc3339(not_after)})"
        )
    return warnings


def _extract_signer_not_after_from_cms(sig_bytes: bytes) -> dt.datetime:
    """Extract the embedded leaf signing certificate's ``notAfter`` from a DER CMS signature."""
    openssl_bin = _require_openssl()
    proc = subprocess.run(
        [openssl_bin, "pkcs7", "-inform", "DER", "-print_certs"],
        input=sig_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise UpdateChannelError(f"cannot read certificates from CMS signature: {err}")

    pem_blocks = _PEM_CERT_RE.findall(proc.stdout.decode("utf-8", errors="replace"))
    if not pem_blocks:
        raise UpdateChannelError("CMS signature contains no embedded signing certificate")

    fallback_end: dt.datetime | None = None
    for block in pem_blocks:
        cert_bytes = (block + "\n").encode("utf-8")
        _, not_after = _read_cert_validity(cert_bytes)
        if fallback_end is None:
            fallback_end = not_after
        ext_proc = subprocess.run(
            [openssl_bin, "x509", "-inform", "PEM", "-noout", "-ext", "basicConstraints"],
            input=cert_bytes,
            capture_output=True,
            check=False,
        )
        ext_text = ext_proc.stdout.decode("utf-8", errors="replace")
        if "CA:TRUE" not in ext_text:
            return not_after

    assert fallback_end is not None
    return fallback_end


def _extract_bundle_signer_not_after(bundle_path: Path) -> dt.datetime | None:
    """Extract the embedded leaf signing cert ``notAfter`` from a slot bundle's CMS member."""
    try:
        with tarfile.open(bundle_path, "r:") as tf:
            cms_member = tf.getmember("manifest.json.cms")
            fh = tf.extractfile(cms_member)
            if fh is None:
                return None
            sig_bytes = fh.read(_MAX_SIGNATURE_BYTES + 1)
    except (OSError, tarfile.TarError, KeyError):
        return None
    if not sig_bytes or len(sig_bytes) > _MAX_SIGNATURE_BYTES:
        return None
    try:
        return _extract_signer_not_after_from_cms(sig_bytes)
    except UpdateChannelError:
        return None


def _sign_cms_bytes(
    payload_bytes: bytes,
    *,
    key_path: Path,
    cert_path: Path,
    chain_path: Path | None = None,
    work_parent: Path | None = None,
) -> bytes:
    """Create a detached DER CMS signature using the exact call of ``build_slot_bundle.py``."""
    openssl_bin = _require_openssl()
    for label, p in (("signing key", key_path), ("signing certificate", cert_path)):
        if not p.is_file():
            raise UpdateChannelError(f"{label} not found at {p}")
    if chain_path is not None and not chain_path.is_file():
        raise UpdateChannelError(f"chain certificate file not found at {chain_path}")

    with tempfile.TemporaryDirectory(dir=work_parent, prefix=".uc-sign-") as work:
        work_dir = Path(work)
        in_file = work_dir / "payload.bin"
        out_file = work_dir / "payload.cms"
        in_file.write_bytes(payload_bytes)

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
            str(in_file),
            "-out",
            str(out_file),
            "-outform",
            "DER",
        ]
        if chain_path is not None:
            cmd.extend(["-certfile", str(chain_path)])

        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise UpdateChannelError(f"openssl cms -sign failed: {err}")
        return out_file.read_bytes()


def _verify_cms_bytes(
    payload_bytes: bytes,
    sig_bytes: bytes,
    *,
    keyring_path: Path,
    now_utc: dt.datetime,
    work_parent: Path | None = None,
) -> None:
    """Verify a detached DER CMS signature using the exact call of ``silvasonic_slot/bundle.py``."""
    if not sig_bytes:
        raise UpdateChannelError("CMS signature is empty")
    if not keyring_path.is_file():
        raise UpdateChannelError(f"keyring not found at {keyring_path}")
    openssl_bin = _require_openssl()
    attime = int(now_utc.timestamp())

    with tempfile.TemporaryDirectory(dir=work_parent, prefix=".uc-verify-") as work:
        work_dir = Path(work)
        in_file = work_dir / "payload.bin"
        sig_file = work_dir / "payload.cms"
        in_file.write_bytes(payload_bytes)
        sig_file.write_bytes(sig_bytes)

        proc = subprocess.run(
            [
                openssl_bin,
                "cms",
                "-verify",
                "-binary",
                "-inform",
                "DER",
                "-in",
                str(sig_file),
                "-content",
                str(in_file),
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
        err = proc.stderr.strip() or proc.stdout.strip() or "openssl cms -verify failed"
        raise UpdateChannelError(f"CMS signature verification failed: {err}")


def _iter_decompressed_zstd_chunks(
    src_fh: IO[bytes],
    *,
    member_name: str,
    expected_size: int,
) -> Generator[bytes, None, None]:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None

    total = 0
    if stdlib_zstd is not None:
        decompressor = stdlib_zstd.ZstdDecompressor()
        zstd_error: type[BaseException] = stdlib_zstd.ZstdError
        try:
            while chunk := src_fh.read(_CHUNK_BYTES):
                plain: bytes = decompressor.decompress(chunk, max_length=_CHUNK_BYTES)
                while True:
                    if plain:
                        if total + len(plain) > expected_size:
                            raise UpdateChannelError(
                                f"{member_name} decompressed beyond expected {expected_size} bytes"
                            )
                        total += len(plain)
                        yield plain
                    if decompressor.needs_input or decompressor.eof:
                        break
                    plain = decompressor.decompress(b"", max_length=_CHUNK_BYTES)
        except zstd_error as exc:
            raise UpdateChannelError(f"zstd decompression failed for {member_name}: {exc}") from exc
        if total != expected_size:
            raise UpdateChannelError(
                f"{member_name} decompressed to {total} bytes, expected {expected_size}"
            )
        return

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise UpdateChannelError("zstd CLI is required on Python <3.14")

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
                raise UpdateChannelError(
                    f"{member_name} decompressed beyond expected {expected_size} bytes"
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
        raise UpdateChannelError(f"error reading {member_name}: {feed_error[0]}")
    if rc != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise UpdateChannelError(f"zstd decompression failed for {member_name}: {err}")
    if total != expected_size:
        raise UpdateChannelError(
            f"{member_name} decompressed to {total} bytes, expected {expected_size}"
        )


def verify_slot_bundle(
    bundle_path: Path,
    *,
    keyring_path: Path,
    now_utc: dt.datetime | None = None,
    work_parent: Path | None = None,
) -> VerifiedBundle:
    """Completely verify a slot bundle: archive, CMS signature, manifest, and both images."""
    size_bytes, bundle_sha256 = _hash_regular_file(bundle_path)
    manifest_bytes: bytes | None = None
    sig_bytes: bytes | None = None
    seen: list[str] = []

    try:
        with tarfile.open(bundle_path, "r:") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    raise UpdateChannelError(f"bundle member {member.name!r} is not a regular file")
                if member.name in seen:
                    raise UpdateChannelError(f"duplicate bundle member {member.name!r}")
                if member.name not in REQUIRED_BUNDLE_MEMBERS:
                    raise UpdateChannelError(f"unexpected bundle member {member.name!r}")
                seen.append(member.name)
                if member.name == "manifest.json":
                    if member.size > _MAX_MANIFEST_BYTES:
                        raise UpdateChannelError("manifest.json exceeds size limit")
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise UpdateChannelError("cannot read manifest.json")
                    manifest_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
                elif member.name == "manifest.json.cms":
                    if member.size > _MAX_SIGNATURE_BYTES:
                        raise UpdateChannelError("manifest.json.cms exceeds size limit")
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise UpdateChannelError("cannot read manifest.json.cms")
                    sig_bytes = fh.read(_MAX_SIGNATURE_BYTES + 1)
    except UpdateChannelError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise UpdateChannelError(f"invalid tar archive {bundle_path}: {exc}") from exc

    if seen != list(REQUIRED_BUNDLE_MEMBERS) or manifest_bytes is None or sig_bytes is None:
        raise UpdateChannelError(
            f"slot bundle {bundle_path} must contain {list(REQUIRED_BUNDLE_MEMBERS)} in order"
        )

    effective_now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    _verify_cms_bytes(
        manifest_bytes,
        sig_bytes,
        keyring_path=keyring_path,
        now_utc=effective_now,
        work_parent=work_parent,
    )

    try:
        doc = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(f"manifest.json is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise UpdateChannelError("bundle manifest.json must be a JSON object")

    raw_cv = doc.get("contract_version", 1)
    if isinstance(raw_cv, bool) or not isinstance(raw_cv, int) or raw_cv < 1:
        raise UpdateChannelError(f"invalid bundle contract_version: {raw_cv!r}")
    if raw_cv > SUPPORTED_CONTRACT_VERSION:
        raise UpdateChannelError(f"unsupported slot-bundle contract_version {raw_cv}")

    kind = doc.get("kind")
    if kind is not None and kind != SLOT_BUNDLE_KIND:
        raise UpdateChannelError(
            f"unexpected slot-bundle kind {kind!r} (expected {SLOT_BUNDLE_KIND!r})"
        )

    release = doc.get("release")
    if not isinstance(release, str) or _SEMVER_RE.fullmatch(release) is None:
        raise UpdateChannelError(f"invalid bundle release SemVer: {release!r}")

    platform = doc.get("platform")
    if (
        not isinstance(platform, str)
        or not (3 <= len(platform) <= 64)
        or _PLATFORM_RE.fullmatch(platform) is None
    ):
        raise UpdateChannelError(f"invalid bundle platform: {platform!r}")

    if _parse_rfc3339_utc(doc.get("built_at")) is None:
        raise UpdateChannelError("invalid bundle built_at timestamp")

    schema_head = doc.get("schema_head")
    if isinstance(schema_head, bool) or not isinstance(schema_head, int) or schema_head < 1:
        raise UpdateChannelError(f"invalid bundle schema_head: {schema_head!r}")

    def _check_img_spec(label: str) -> tuple[int, str]:
        spec = doc.get(label)
        if not isinstance(spec, dict):
            raise UpdateChannelError(f"bundle manifest.{label} must be an object")
        sz = spec.get("size_bytes")
        sha = spec.get("sha256")
        if isinstance(sz, bool) or not isinstance(sz, int) or sz < 1:
            raise UpdateChannelError(f"invalid bundle manifest.{label}.size_bytes")
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise UpdateChannelError(f"invalid bundle manifest.{label}.sha256")
        return sz, sha

    boot_size, boot_sha = _check_img_spec("boot")
    root_size, root_sha = _check_img_spec("root")

    raw_models = doc.get("models", [])
    if not isinstance(raw_models, list):
        raise UpdateChannelError("bundle manifest.models must be a list")
    seen_model_ids: set[str] = set()
    seen_model_paths: set[str] = set()
    parsed_models: list[VerifiedBundleModel] = []
    for idx, entry in enumerate(raw_models):
        if not isinstance(entry, dict):
            raise UpdateChannelError(f"bundle manifest.models[{idx}] must be an object")
        mid = entry.get("id")
        mpath = entry.get("path")
        msha = entry.get("sha256")
        msize = entry.get("size_bytes")
        if not isinstance(mid, str) or not (1 <= len(mid) <= 128):
            raise UpdateChannelError(f"bundle manifest.models[{idx}].id invalid")
        if (
            not isinstance(mpath, str)
            or not (1 <= len(mpath) <= 512)
            or _REL_PATH_RE.fullmatch(mpath) is None
        ):
            raise UpdateChannelError(f"bundle manifest.models[{idx}].path invalid")
        if not isinstance(msha, str) or _SHA256_RE.fullmatch(msha) is None:
            raise UpdateChannelError(f"bundle manifest.models[{idx}].sha256 invalid")
        if msize is not None and (
            isinstance(msize, bool) or not isinstance(msize, int) or msize < 1
        ):
            raise UpdateChannelError(f"bundle manifest.models[{idx}].size_bytes invalid")
        if mid in seen_model_ids:
            raise UpdateChannelError(f"duplicate model id in bundle manifest.models: {mid!r}")
        if mpath in seen_model_paths:
            raise UpdateChannelError(f"duplicate model path in bundle manifest.models: {mpath!r}")
        seen_model_ids.add(mid)
        seen_model_paths.add(mpath)
        parsed_models.append(VerifiedBundleModel(id=mid, path=mpath, sha256=msha, size_bytes=msize))

    # Stream-decompress and hash both partition images completely.
    with tarfile.open(bundle_path, "r:") as tf:
        for member_name, expected_size, expected_sha in (
            ("boot.img.zst", boot_size, boot_sha),
            ("root.img.zst", root_size, root_sha),
        ):
            fh = tf.extractfile(tf.getmember(member_name))
            if fh is None:
                raise UpdateChannelError(f"cannot read {member_name} from bundle")
            digest = hashlib.sha256()
            for plain in _iter_decompressed_zstd_chunks(
                fh, member_name=member_name, expected_size=expected_size
            ):
                digest.update(plain)
            actual = digest.hexdigest()
            if actual != expected_sha:
                raise UpdateChannelError(
                    f"{member_name} SHA-256 mismatch: got {actual}, expected {expected_sha}"
                )

    return VerifiedBundle(
        release=release,
        platform=platform,
        schema_head=schema_head,
        size_bytes=size_bytes,
        sha256=bundle_sha256,
        boot_size_bytes=boot_size,
        boot_sha256=boot_sha,
        root_size_bytes=root_size,
        root_sha256=root_sha,
        models=tuple(parsed_models),
    )


def _read_release_manifest_licenses(
    bundle_path: Path,
    verified_bundle: VerifiedBundle,
    *,
    work_parent: Path | None = None,
) -> dict[str, str]:
    """Read ``/opt/silvasonic/current/manifest.json`` from ``root.img`` and return model licences.

    Reconciles every model id, path, sha256, and optional size_bytes against
    ``verified_bundle.models`` and validates every licence against
    :data:`PERMISSIVE_MODEL_LICENSES` (up2 R5).
    """
    if not verified_bundle.models:
        return {}
    debugfs_bin = shutil.which("debugfs")
    if debugfs_bin is None:
        raise UpdateChannelError(
            "debugfs (e2fsprogs) is required to inspect release manifest model licences"
        )

    with tempfile.TemporaryDirectory(dir=work_parent, prefix=".uc-verify-") as work:
        root_img = Path(work) / "root.img"
        with tarfile.open(bundle_path, "r:") as tf:
            fh = tf.extractfile(tf.getmember("root.img.zst"))
            if fh is None:
                raise UpdateChannelError("cannot read root.img.zst from bundle")
            with root_img.open("wb") as out_fh:
                for plain in _iter_decompressed_zstd_chunks(
                    fh,
                    member_name="root.img.zst",
                    expected_size=verified_bundle.root_size_bytes,
                ):
                    out_fh.write(plain)

        proc = subprocess.run(
            [debugfs_bin, "-R", "cat /opt/silvasonic/current/manifest.json", str(root_img)],
            capture_output=True,
            check=False,
        )
        stderr_lines = [
            line
            for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
            if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
        ]
        if proc.returncode != 0 or stderr_lines or not proc.stdout:
            detail = "; ".join(stderr_lines) or f"exit {proc.returncode}"
            raise UpdateChannelError(
                f"cannot read /opt/silvasonic/current/manifest.json from bundle root.img: {detail}"
            )
        try:
            rel_doc = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UpdateChannelError(f"invalid release manifest.json in root.img: {exc}") from exc

    if not isinstance(rel_doc, dict) or not isinstance(rel_doc.get("models"), list):
        raise UpdateChannelError("release manifest.json in root.img is missing 'models' list")

    rel_by_id: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(rel_doc["models"]):
        if not isinstance(item, dict):
            raise UpdateChannelError(f"release manifest models[{idx}] must be an object")
        mid = item.get("id")
        if not isinstance(mid, str) or not mid:
            raise UpdateChannelError(f"release manifest models[{idx}].id invalid")
        if mid in rel_by_id:
            raise UpdateChannelError(f"duplicate model id {mid!r} in release manifest")
        rel_by_id[mid] = item

    licenses: dict[str, str] = {}
    for bm in verified_bundle.models:
        if bm.id not in rel_by_id:
            raise UpdateChannelError(
                f"bundle model {bm.id!r} missing from release manifest.json in root.img"
            )
        rm = rel_by_id[bm.id]
        if rm.get("path") != bm.path or rm.get("sha256") != bm.sha256:
            raise UpdateChannelError(
                f"bundle model {bm.id!r} path/sha256 differs from release manifest.json"
            )
        if (
            bm.size_bytes is not None
            and rm.get("size_bytes") is not None
            and rm.get("size_bytes") != bm.size_bytes
        ):
            raise UpdateChannelError(
                f"bundle model {bm.id!r} size_bytes differs from release manifest.json"
            )
        raw_lic = rm.get("license")
        if not isinstance(raw_lic, str) or raw_lic not in PERMISSIVE_MODEL_LICENSES:
            raise UpdateChannelError(
                f"refusing to publish model {bm.id!r} with non-permissive or missing licence "
                f"{raw_lic!r} (allowed: {sorted(PERMISSIVE_MODEL_LICENSES)})"
            )
        licenses[bm.id] = raw_lic
    return licenses


def _find_cached_model_file(model_cache: Path, model: VerifiedBundleModel) -> Path | None:
    candidates = (
        model_cache / model.path,
        model_cache / model.sha256,
        model_cache / Path(model.path).name,
    )
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _find_model_license_file(
    model_cache: Path, model: VerifiedBundleModel, spdx_license: str
) -> Path | None:
    top_dir = model.path.split("/", 1)[0] if "/" in model.path else ""
    candidates: list[Path] = [
        model_cache / f"{model.path}.license.txt",
        model_cache / f"{model.sha256}.license.txt",
    ]
    if top_dir:
        candidates.extend(
            [
                model_cache / top_dir / "MODEL_LICENSE.txt",
                model_cache / top_dir / "LICENSE.txt",
                model_cache / top_dir / "LICENSE",
            ]
        )
    candidates.append(model_cache / "licenses" / f"{spdx_license}.txt")
    if Path(model.path).name.upper().startswith(("MODEL_LICENSE", "LICENSE")):
        cached_self = _find_cached_model_file(model_cache, model)
        if cached_self is not None:
            candidates.append(cached_self)
    if top_dir:
        candidates.extend(
            [
                _REPO_ROOT / "services" / top_dir / "models" / "MODEL_LICENSE.txt",
                _REPO_ROOT / "services" / top_dir / "models" / "LICENSE.txt",
                _REPO_ROOT / "services" / top_dir / "models" / "LICENSE",
            ]
        )
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink() and cand.stat().st_size > 0:
            return cand
    return None


def _find_model_attribution_file(model_cache: Path, model: VerifiedBundleModel) -> Path | None:
    top_dir = model.path.split("/", 1)[0] if "/" in model.path else ""
    candidates: list[Path] = [
        model_cache / f"{model.path}.attribution.txt",
        model_cache / f"{model.sha256}.attribution.txt",
    ]
    if top_dir:
        candidates.extend(
            [
                model_cache / top_dir / "ATTRIBUTION.md",
                model_cache / top_dir / "ATTRIBUTION.txt",
                model_cache / top_dir / "NOTICE.txt",
                model_cache / top_dir / "NOTICE",
                _REPO_ROOT / "services" / top_dir / "models" / "ATTRIBUTION.md",
            ]
        )
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink() and cand.stat().st_size > 0:
            return cand
    return None


def _publish_bundle_models(
    *,
    tree: Path,
    bundle_path: Path,
    verified_bundle: VerifiedBundle,
    model_cache: Path | None,
) -> None:
    """Validate model licences and publish ``v1/models/<sha256>`` plus licence/attribution."""
    if not verified_bundle.models:
        return
    licenses = _read_release_manifest_licenses(bundle_path, verified_bundle, work_parent=tree)
    if model_cache is None or not model_cache.is_dir():
        raise UpdateChannelError(
            "bundle declares models; --model-cache <dir> is required to publish v1/models/<sha256>"
        )

    models_dir = tree / "v1" / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    # Validate all models, hashes, licences, and attributions BEFORE writing any file.
    plan: list[tuple[VerifiedBundleModel, Path, Path, Path | None]] = []
    for model in verified_bundle.models:
        src = _find_cached_model_file(model_cache, model)
        if src is None:
            raise UpdateChannelError(
                f"required model {model.id!r} ({model.path}) missing from --model-cache "
                f"{model_cache}"
            )
        actual_size, actual_sha = _hash_regular_file(src)
        if model.size_bytes is not None and actual_size != model.size_bytes:
            raise UpdateChannelError(
                f"cached model {model.id!r} size {actual_size} != manifest {model.size_bytes}"
            )
        if actual_sha != model.sha256:
            raise UpdateChannelError(
                f"cached model {model.id!r} SHA-256 mismatch: got {actual_sha}, "
                f"expected {model.sha256}"
            )
        spdx = licenses[model.id]
        lic_file = _find_model_license_file(model_cache, model, spdx)
        if lic_file is None:
            raise UpdateChannelError(
                f"missing licence text for model {model.id!r} ({spdx}) in --model-cache "
                f"{model_cache}"
            )
        attr_file = _find_model_attribution_file(model_cache, model)
        if spdx == "CC-BY-4.0" and attr_file is None:
            raise UpdateChannelError(
                f"missing CC-BY-4.0 attribution file for model {model.id!r} in --model-cache "
                f"{model_cache}"
            )
        plan.append((model, src, lic_file, attr_file))

    for model, src, lic_file, attr_file in plan:
        dst_model = models_dir / model.sha256
        _atomic_copy_file(src, dst_model, expected_sha256=model.sha256)
        _atomic_write_bytes(models_dir / f"{model.sha256}.license.txt", lic_file.read_bytes())
        if attr_file is not None:
            _atomic_write_bytes(
                models_dir / f"{model.sha256}.attribution.txt", attr_file.read_bytes()
            )


def _verify_bundle_models_in_tree(
    *,
    tree: Path,
    bundle_path: Path,
    verified_bundle: VerifiedBundle,
) -> None:
    """Verify every model of ``verified_bundle`` exists in ``v1/models/<sha256>`` with notices."""
    if not verified_bundle.models:
        return
    licenses = _read_release_manifest_licenses(bundle_path, verified_bundle, work_parent=None)
    models_dir = tree / "v1" / "models"
    for model in verified_bundle.models:
        model_file = models_dir / model.sha256
        if model_file.is_symlink() or not model_file.is_file():
            raise UpdateChannelError(f"published model {model.id!r} missing at {model_file}")
        disk_size, disk_sha = _hash_regular_file(model_file)
        if model.size_bytes is not None and disk_size != model.size_bytes:
            raise UpdateChannelError(
                f"published model {model.id!r} size {disk_size} != manifest {model.size_bytes}"
            )
        if disk_sha != model.sha256:
            raise UpdateChannelError(
                f"published model {model.id!r} SHA-256 mismatch: got {disk_sha}, "
                f"expected {model.sha256}"
            )
        lic_file = models_dir / f"{model.sha256}.license.txt"
        if lic_file.is_symlink() or not lic_file.is_file() or lic_file.stat().st_size == 0:
            raise UpdateChannelError(
                f"published model {model.id!r} missing licence text at {lic_file}"
            )
        if licenses[model.id] == "CC-BY-4.0":
            attr_file = models_dir / f"{model.sha256}.attribution.txt"
            if attr_file.is_symlink() or not attr_file.is_file() or attr_file.stat().st_size == 0:
                raise UpdateChannelError(
                    f"published model {model.id!r} missing CC-BY-4.0 attribution at {attr_file}"
                )


def _decode_envelope(raw_bytes: bytes) -> tuple[bytes, bytes]:
    if len(raw_bytes) > _MAX_CHANNEL_BYTES:
        raise UpdateChannelError("channel envelope exceeds size limit")
    try:
        env = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(f"channel file is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(env, dict):
        raise UpdateChannelError("channel envelope must be a JSON object")

    raw_payload = env.get("payload")
    raw_sig = env.get("signature")
    if not isinstance(raw_payload, str) or not raw_payload:
        raise UpdateChannelError("channel envelope missing base64 'payload'")
    if not isinstance(raw_sig, str) or not raw_sig:
        raise UpdateChannelError("channel envelope missing base64 'signature'")

    try:
        payload_bytes = base64.b64decode(raw_payload, validate=True)
        sig_bytes = base64.b64decode(raw_sig, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UpdateChannelError(f"invalid base64 in channel envelope: {exc}") from exc
    return payload_bytes, sig_bytes


def _validate_channel_payload(
    doc: Any,
    *,
    expected_platform: str | None = None,
    expected_channel: str | None = None,
    now_utc: dt.datetime,
) -> VerifiedChannel:
    """Validate a decoded ``update-channel`` payload under B-2 tolerant-reading rules."""
    if not isinstance(doc, dict):
        raise UpdateChannelError("channel payload must be a JSON object")

    raw_cv = doc.get("contract_version", 1)
    if isinstance(raw_cv, bool) or not isinstance(raw_cv, int) or raw_cv < 1:
        raise UpdateChannelError(f"invalid contract_version: {raw_cv!r}")
    if raw_cv > SUPPORTED_CONTRACT_VERSION:
        raise UpdateChannelError(
            f"unsupported update-channel contract_version {raw_cv} "
            f"(max supported: {SUPPORTED_CONTRACT_VERSION})"
        )

    kind = doc.get("kind")
    if kind != UPDATE_CHANNEL_KIND:
        raise UpdateChannelError(
            f"invalid channel payload kind {kind!r} (expected {UPDATE_CHANNEL_KIND!r})"
        )

    platform = doc.get("platform")
    if (
        not isinstance(platform, str)
        or not (3 <= len(platform) <= 64)
        or _PLATFORM_RE.fullmatch(platform) is None
    ):
        raise UpdateChannelError(f"invalid platform in channel payload: {platform!r}")
    if expected_platform is not None and platform != expected_platform:
        raise UpdateChannelError(
            f"channel payload platform {platform!r} does not match expected {expected_platform!r}"
        )

    channel = doc.get("channel")
    if not isinstance(channel, str) or _CHANNEL_RE.fullmatch(channel) is None:
        raise UpdateChannelError(f"invalid channel name in payload: {channel!r}")
    if expected_channel is not None and channel != expected_channel:
        raise UpdateChannelError(
            f"channel payload channel {channel!r} does not match expected {expected_channel!r}"
        )

    sequence = doc.get("sequence")
    if (
        isinstance(sequence, bool)
        or not isinstance(sequence, int)
        or not (1 <= sequence <= MAX_SEQUENCE)
    ):
        raise UpdateChannelError(f"invalid sequence: {sequence!r}")

    published_at = _parse_rfc3339_utc(doc.get("published_at"))
    expires_at = _parse_rfc3339_utc(doc.get("expires_at"))
    if published_at is None or expires_at is None:
        raise UpdateChannelError("invalid RFC 3339 published_at or expires_at")
    if expires_at <= published_at:
        raise UpdateChannelError("expires_at must be strictly after published_at")

    release = doc.get("release")
    if not isinstance(release, str) or _SEMVER_RE.fullmatch(release) is None:
        raise UpdateChannelError(f"invalid release SemVer: {release!r}")

    schema_head = doc.get("schema_head")
    if isinstance(schema_head, bool) or not isinstance(schema_head, int) or schema_head < 1:
        raise UpdateChannelError(f"invalid schema_head: {schema_head!r}")

    raw_bundle = doc.get("bundle")
    if not isinstance(raw_bundle, dict):
        raise UpdateChannelError("channel payload missing 'bundle' object")
    b_path = raw_bundle.get("path")
    b_size = raw_bundle.get("size_bytes")
    b_sha = raw_bundle.get("sha256")
    if (
        not isinstance(b_path, str)
        or not (1 <= len(b_path) <= 512)
        or _REL_PATH_RE.fullmatch(b_path) is None
    ):
        raise UpdateChannelError(f"invalid bundle.path: {b_path!r}")
    if isinstance(b_size, bool) or not isinstance(b_size, int) or b_size < 1:
        raise UpdateChannelError(f"invalid bundle.size_bytes: {b_size!r}")
    if not isinstance(b_sha, str) or _SHA256_RE.fullmatch(b_sha) is None:
        raise UpdateChannelError(f"invalid bundle.sha256: {b_sha!r}")

    raw_rollout = doc.get("rollout")
    if not isinstance(raw_rollout, dict):
        raise UpdateChannelError("channel payload missing 'rollout' object")
    raw_groups = raw_rollout.get("groups", [])
    if not isinstance(raw_groups, list):
        raise UpdateChannelError("rollout.groups must be a list")
    groups: list[str] = []
    seen_groups: set[str] = set()
    for g in raw_groups:
        if not isinstance(g, str) or _GROUP_RE.fullmatch(g) is None:
            raise UpdateChannelError(f"invalid rollout group: {g!r}")
        if g in seen_groups:
            raise UpdateChannelError(f"duplicate rollout group: {g!r}")
        seen_groups.add(g)
        groups.append(g)

    percent = raw_rollout.get("percent")
    if isinstance(percent, bool) or not isinstance(percent, int) or not (0 <= percent <= 100):
        raise UpdateChannelError(f"invalid rollout.percent: {percent!r}")
    paused = raw_rollout.get("paused", False)
    if not isinstance(paused, bool):
        raise UpdateChannelError(f"invalid rollout.paused: {paused!r}")

    raw_notes = doc.get("notes")
    notes: dict[str, str] | None = None
    if raw_notes is not None:
        if not isinstance(raw_notes, dict):
            raise UpdateChannelError("notes must be an object or null")
        notes = {}
        for lang, text in raw_notes.items():
            if not isinstance(lang, str) or _NOTE_LANG_RE.fullmatch(lang) is None:
                raise UpdateChannelError(f"invalid notes language tag: {lang!r}")
            if not isinstance(text, str) or not (1 <= len(text) <= 500):
                raise UpdateChannelError(f"invalid note text for {lang!r}")
            notes[lang] = text

    return VerifiedChannel(
        contract_version=raw_cv,
        kind=kind,
        platform=platform,
        channel=channel,
        sequence=sequence,
        published_at=published_at,
        expires_at=expires_at,
        release=release,
        schema_head=schema_head,
        bundle=ChannelBundleRef(path=b_path, size_bytes=b_size, sha256=b_sha),
        rollout=ChannelRollout(groups=tuple(groups), percent=percent, paused=paused),
        notes=notes,
        expired=now_utc >= expires_at,
    )


def verify_channel_envelope(
    raw_bytes: bytes,
    *,
    keyring_path: Path,
    expected_platform: str | None = None,
    expected_channel: str | None = None,
    now_utc: dt.datetime | None = None,
    allow_expired: bool = True,
    work_parent: Path | None = None,
) -> VerifiedChannel:
    """Decode, CMS-verify, and validate one signed channel envelope."""
    effective_now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    payload_bytes, sig_bytes = _decode_envelope(raw_bytes)
    _verify_cms_bytes(
        payload_bytes,
        sig_bytes,
        keyring_path=keyring_path,
        now_utc=effective_now,
        work_parent=work_parent,
    )
    try:
        doc = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(f"signed payload is not valid UTF-8 JSON: {exc}") from exc

    parsed = _validate_channel_payload(
        doc,
        expected_platform=expected_platform,
        expected_channel=expected_channel,
        now_utc=effective_now,
    )
    if parsed.expired and not allow_expired:
        raise UpdateChannelError(
            f"channel {parsed.platform}/{parsed.channel} expired at "
            f"{_format_rfc3339(parsed.expires_at)}"
        )
    return parsed


def _verify_existing_channel_for_update(
    raw_bytes: bytes,
    *,
    keyring_path: Path,
    expected_platform: str,
    expected_channel: str,
    now_utc: dt.datetime,
    allow_expired_previous: bool = False,
    work_parent: Path | None = None,
) -> tuple[VerifiedChannel, list[str]]:
    """Verify an existing channel file before advancing its ``sequence``.

    Verifies strictly at ``now_utc`` by default so a key whose certificate has
    ended cannot silently author channel state.  Only when the ``now_utc`` check
    fails specifically with ``certificate has expired`` AND the operator passes
    ``allow_expired_previous=True`` (``--allow-expired-previous``) does this
    fall back to verifying at the file's own ``published_at`` (``<= now_utc``)
    and emit a warning listing the carried-over release, bundle, and rollout.
    """
    payload_bytes, sig_bytes = _decode_envelope(raw_bytes)
    try:
        doc = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(
            f"existing channel payload is not valid UTF-8 JSON: {exc}"
        ) from exc
    if not isinstance(doc, dict):
        raise UpdateChannelError("existing channel payload must be a JSON object")

    try:
        _verify_cms_bytes(
            payload_bytes,
            sig_bytes,
            keyring_path=keyring_path,
            now_utc=now_utc,
            work_parent=work_parent,
        )
        parsed = _validate_channel_payload(
            doc,
            expected_platform=expected_platform,
            expected_channel=expected_channel,
            now_utc=now_utc,
        )
        return parsed, []
    except UpdateChannelError as exc:
        err_low = str(exc).lower()
        if (
            any(
                marker in err_low
                for marker in (
                    "unable to get local issuer certificate",
                    "self-signed certificate",
                    "self signed certificate",
                    "unable to verify the first certificate",
                    "certificate verify error",
                    "untrusted",
                )
            )
            and "certificate has expired" not in err_low
        ):
            raise UpdateChannelError(
                f"existing channel {expected_platform}/{expected_channel} was signed by a "
                f"certificate no longer trusted by --keyring {keyring_path}; pass a transition "
                "keyring containing both the old and new certificates (then run 'refresh' with "
                f"the new signer before dropping the old certificate) ({exc})"
            ) from exc
        if "certificate has expired" not in err_low:
            raise
        if not allow_expired_previous:
            raise UpdateChannelError(
                f"existing channel {expected_platform}/{expected_channel} was signed by an "
                "expired certificate; inspect it with 'show --keyring' and re-run with "
                f"--allow-expired-previous to adopt its state ({exc})"
            ) from exc

    published_at = _parse_rfc3339_utc(doc.get("published_at"))
    if published_at is None:
        raise UpdateChannelError("existing channel payload has invalid published_at")
    if published_at > now_utc + dt.timedelta(seconds=60):
        raise UpdateChannelError(
            f"existing channel published_at {_format_rfc3339(published_at)} is in the future"
        )

    _verify_cms_bytes(
        payload_bytes,
        sig_bytes,
        keyring_path=keyring_path,
        now_utc=published_at,
        work_parent=work_parent,
    )
    parsed = _validate_channel_payload(
        doc,
        expected_platform=expected_platform,
        expected_channel=expected_channel,
        now_utc=now_utc,
    )
    groups_str = ",".join(parsed.rollout.groups) if parsed.rollout.groups else "-"
    adopted_warning = (
        f"warning: adopting {parsed.platform}/{parsed.channel} from expired prior signer "
        f"(seq={parsed.sequence} release={parsed.release} bundle={parsed.bundle.path} "
        f"groups=[{groups_str}] percent={parsed.rollout.percent} paused={parsed.rollout.paused})"
    )
    return parsed, [adopted_warning]


def _validate_channel_name(channel: str) -> str:
    if _CHANNEL_RE.fullmatch(channel) is None:
        raise UpdateChannelError(
            f"invalid channel name {channel!r} (must match ^[a-z0-9-]{{1,40}}$)"
        )
    return channel


def _validate_platform_name(platform: str) -> str:
    if not (3 <= len(platform) <= 64) or _PLATFORM_RE.fullmatch(platform) is None:
        raise UpdateChannelError(f"invalid platform {platform!r}")
    return platform


def _normalize_groups(groups: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for g in groups or ():
        if _GROUP_RE.fullmatch(g) is None:
            raise UpdateChannelError(f"invalid group name {g!r} (must match ^[a-z0-9-]{{1,40}}$)")
        if g not in seen:
            seen.add(g)
            out.append(g)
    return out


def _load_notes(notes_json: Path | None) -> dict[str, str] | None:
    if notes_json is None:
        return None
    try:
        raw = json.loads(notes_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(f"cannot read notes JSON {notes_json}: {exc}") from exc
    if not isinstance(raw, dict):
        raise UpdateChannelError("notes JSON must be an object mapping language tags to strings")
    notes: dict[str, str] = {}
    for lang, text in raw.items():
        if not isinstance(lang, str) or _NOTE_LANG_RE.fullmatch(lang) is None:
            raise UpdateChannelError(f"invalid notes language tag: {lang!r}")
        if not isinstance(text, str) or not (1 <= len(text) <= 500):
            raise UpdateChannelError(f"invalid note text for {lang!r}")
        notes[lang] = text
    return notes


def _build_signed_envelope(
    *,
    platform: str,
    channel: str,
    sequence: int,
    published_at: dt.datetime,
    expires_at: dt.datetime,
    release: str,
    schema_head: int,
    bundle_ref: ChannelBundleRef,
    rollout: ChannelRollout,
    notes: dict[str, str] | None,
    key_path: Path,
    cert_path: Path,
    chain_path: Path | None,
    keyring_path: Path,
    now_utc: dt.datetime,
    work_parent: Path,
) -> bytes:
    payload: dict[str, Any] = {
        "contract_version": SUPPORTED_CONTRACT_VERSION,
        "kind": UPDATE_CHANNEL_KIND,
        "platform": platform,
        "channel": channel,
        "sequence": sequence,
        "published_at": _format_rfc3339(published_at),
        "expires_at": _format_rfc3339(expires_at),
        "release": release,
        "schema_head": schema_head,
        "bundle": {
            "path": bundle_ref.path,
            "size_bytes": bundle_ref.size_bytes,
            "sha256": bundle_ref.sha256,
        },
        "rollout": {
            "groups": list(rollout.groups),
            "percent": rollout.percent,
            "paused": rollout.paused,
        },
    }
    if notes is not None:
        payload["notes"] = notes

    payload_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    sig_bytes = _sign_cms_bytes(
        payload_bytes,
        key_path=key_path,
        cert_path=cert_path,
        chain_path=chain_path,
        work_parent=work_parent,
    )
    envelope = {
        "payload": base64.b64encode(payload_bytes).decode("ascii"),
        "signature": base64.b64encode(sig_bytes).decode("ascii"),
    }
    envelope_bytes = (json.dumps(envelope, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    # Self-verify against the keyring before anything is written to the channel file.
    verify_channel_envelope(
        envelope_bytes,
        keyring_path=keyring_path,
        expected_platform=platform,
        expected_channel=channel,
        now_utc=now_utc,
        allow_expired=False,
        work_parent=work_parent,
    )
    return envelope_bytes


def _resolve_bundle_path(platform_dir: Path, rel_path: str) -> Path:
    if _REL_PATH_RE.fullmatch(rel_path) is None:
        raise UpdateChannelError(f"unsafe relative bundle path: {rel_path!r}")
    candidate = platform_dir / rel_path
    resolved_root = platform_dir.resolve()
    resolved_target = candidate.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise UpdateChannelError(f"bundle path escapes platform directory: {rel_path!r}") from exc
    if candidate.is_symlink() or not candidate.is_file():
        raise UpdateChannelError(f"bundle file missing or symlink: {candidate}")
    return candidate


def _bundle_filename(release: str, platform: str, sha256: str) -> str:
    return f"silvasonic-{release}-{platform}-{sha256[:12]}.slot.tar"


def _resolve_publish_rollout(
    *,
    existing: VerifiedChannel | None,
    new_release: str,
    groups: Sequence[str] | None,
    percent: int | None,
    paused: bool | None,
    force: bool,
) -> tuple[ChannelRollout, list[str]]:
    """Compute rollout for ``publish``/``promote`` without silently dropping wave or pause."""
    warnings: list[str] = []
    same_release = existing is not None and existing.release == new_release
    if same_release:
        assert existing is not None
        eff_groups = (
            tuple(_normalize_groups(groups)) if groups is not None else existing.rollout.groups
        )
        eff_percent = existing.rollout.percent if percent is None else percent
    else:
        eff_groups = tuple(_normalize_groups(groups))
        eff_percent = 0 if percent is None else percent

    if existing is not None and existing.rollout.paused:
        eff_paused = True
        warnings.append(
            f"note: channel {existing.platform}/{existing.channel} is paused and remains paused "
            f"(only 'resume' lifts a pause)"
        )
    else:
        eff_paused = False if paused is None else paused

    if isinstance(eff_percent, bool) or not (0 <= eff_percent <= 100):
        raise UpdateChannelError(f"percent must be between 0 and 100, got {eff_percent!r}")
    if same_release:
        assert existing is not None
        if eff_percent < existing.rollout.percent and not force:
            raise UpdateChannelError(
                f"refusing to lower rollout percent from {existing.rollout.percent} "
                f"to {eff_percent} for release {new_release} without --force "
                "(stations that already installed keep it)"
            )
    return ChannelRollout(groups=eff_groups, percent=eff_percent, paused=eff_paused), warnings


def publish_bundle(
    *,
    tree: Path,
    bundle_path: Path,
    channel: str,
    groups: Sequence[str] | None = None,
    percent: int | None = None,
    paused: bool | None = None,
    allow_downgrade: bool = False,
    allow_expired_previous: bool = False,
    force: bool = False,
    min_sequence: int = 1,
    days: int = DEFAULT_VALIDITY_DAYS,
    notes: dict[str, str] | None = None,
    key_path: Path,
    cert_path: Path,
    chain_path: Path | None = None,
    keyring_path: Path,
    model_cache: Path | None = None,
    now_utc: dt.datetime | None = None,
    _step_hook: Callable[[str], None] | None = None,
) -> tuple[VerifiedChannel, list[str]]:
    """Verify ``bundle_path``, copy it into ``tree`` before updating ``channel``, and sign."""
    _validate_channel_name(channel)
    if groups is not None:
        _normalize_groups(groups)
    if percent is not None and (isinstance(percent, bool) or not (0 <= percent <= 100)):
        raise UpdateChannelError(f"percent must be between 0 and 100, got {percent!r}")
    if isinstance(min_sequence, bool) or not (1 <= min_sequence <= MAX_SEQUENCE):
        raise UpdateChannelError(
            f"min_sequence must be between 1 and {MAX_SEQUENCE}, got {min_sequence!r}"
        )
    if days < 1:
        raise UpdateChannelError(f"validity days must be >= 1, got {days}")

    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    warnings = _check_signing_cert_validity(cert_path, now_utc=now)

    with _tree_lock(tree):
        verified_bundle = verify_slot_bundle(
            bundle_path, keyring_path=keyring_path, now_utc=now, work_parent=tree
        )
        if _step_hook is not None:
            _step_hook("after_verify_bundle")

        platform_dir = tree / "v1" / verified_bundle.platform
        channel_path = platform_dir / f"{channel}.json"

        existing: VerifiedChannel | None = None
        if channel_path.exists():
            existing, adopt_warnings = _verify_existing_channel_for_update(
                channel_path.read_bytes(),
                keyring_path=keyring_path,
                expected_platform=verified_bundle.platform,
                expected_channel=channel,
                now_utc=now,
                allow_expired_previous=allow_expired_previous,
                work_parent=tree,
            )
            warnings.extend(adopt_warnings)
            if (
                not allow_downgrade
                and compare_semver(verified_bundle.release, existing.release) < 0
            ):
                raise UpdateChannelError(
                    f"refusing downgrade on {verified_bundle.platform}/{channel}: "
                    f"{verified_bundle.release} < {existing.release} (pass --allow-downgrade)"
                )
            next_sequence = max(existing.sequence + 1, min_sequence)
        else:
            next_sequence = min_sequence
            if min_sequence == 1:
                warnings.append(
                    f"note: creating new channel {verified_bundle.platform}/{channel} at "
                    "sequence=1 (if this channel was published before, sync the served tree "
                    "first or pass --min-sequence)"
                )

        rollout, rollout_warnings = _resolve_publish_rollout(
            existing=existing,
            new_release=verified_bundle.release,
            groups=groups,
            percent=percent,
            paused=paused,
            force=force,
        )
        warnings.extend(rollout_warnings)

        _publish_bundle_models(
            tree=tree,
            bundle_path=bundle_path,
            verified_bundle=verified_bundle,
            model_cache=model_cache,
        )

        bundle_name = _bundle_filename(
            verified_bundle.release,
            verified_bundle.platform,
            verified_bundle.sha256,
        )
        rel_bundle = f"bundles/{bundle_name}"
        dst_bundle = platform_dir / rel_bundle

        def _after_bundle_tmp() -> None:
            if _step_hook is not None:
                _step_hook("after_bundle_tmp_write")

        _atomic_copy_file(
            bundle_path,
            dst_bundle,
            expected_sha256=verified_bundle.sha256,
            before_replace=_after_bundle_tmp,
        )
        if _step_hook is not None:
            _step_hook("after_bundle_replace")

        bundle_ref = ChannelBundleRef(
            path=rel_bundle,
            size_bytes=verified_bundle.size_bytes,
            sha256=verified_bundle.sha256,
        )
        expires_at = now + dt.timedelta(days=days)
        envelope_bytes = _build_signed_envelope(
            platform=verified_bundle.platform,
            channel=channel,
            sequence=next_sequence,
            published_at=now,
            expires_at=expires_at,
            release=verified_bundle.release,
            schema_head=verified_bundle.schema_head,
            bundle_ref=bundle_ref,
            rollout=rollout,
            notes=notes,
            key_path=key_path,
            cert_path=cert_path,
            chain_path=chain_path,
            keyring_path=keyring_path,
            now_utc=now,
            work_parent=tree,
        )

        def _after_channel_tmp() -> None:
            if _step_hook is not None:
                _step_hook("after_channel_tmp_write")

        _atomic_write_bytes(channel_path, envelope_bytes, before_replace=_after_channel_tmp)
        if _step_hook is not None:
            _step_hook("after_channel_replace")

        parsed = verify_channel_envelope(
            envelope_bytes,
            keyring_path=keyring_path,
            expected_platform=verified_bundle.platform,
            expected_channel=channel,
            now_utc=now,
            allow_expired=False,
            work_parent=tree,
        )
        return parsed, warnings


def update_channel_state(
    *,
    tree: Path,
    platform: str,
    channel: str,
    groups: Sequence[str] | None = None,
    clear_groups: bool = False,
    percent: int | None = None,
    paused: bool | None = None,
    force: bool = False,
    allow_expired_previous: bool = False,
    min_sequence: int = 1,
    days: int = DEFAULT_VALIDITY_DAYS,
    key_path: Path,
    cert_path: Path,
    chain_path: Path | None = None,
    keyring_path: Path,
    now_utc: dt.datetime | None = None,
) -> tuple[VerifiedChannel, list[str]]:
    """Publish next ``sequence`` for ``wave``, ``pause``, ``resume``, or ``refresh``."""
    _validate_platform_name(platform)
    _validate_channel_name(channel)
    if isinstance(min_sequence, bool) or not (1 <= min_sequence <= MAX_SEQUENCE):
        raise UpdateChannelError(
            f"min_sequence must be between 1 and {MAX_SEQUENCE}, got {min_sequence!r}"
        )
    if days < 1:
        raise UpdateChannelError(f"validity days must be >= 1, got {days}")

    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    warnings = _check_signing_cert_validity(cert_path, now_utc=now)

    with _tree_lock(tree):
        platform_dir = tree / "v1" / platform
        channel_path = platform_dir / f"{channel}.json"
        if not channel_path.is_file():
            raise UpdateChannelError(f"channel not found: {channel_path}")

        existing, adopt_warnings = _verify_existing_channel_for_update(
            channel_path.read_bytes(),
            keyring_path=keyring_path,
            expected_platform=platform,
            expected_channel=channel,
            now_utc=now,
            allow_expired_previous=allow_expired_previous,
            work_parent=tree,
        )
        warnings.extend(adopt_warnings)

        # Ensure the referenced bundle is still intact before re-signing.
        # Emergency `pause` is allowed without a local copy of the multi-GB bundle.
        bundle_file: Path | None
        try:
            bundle_file = _resolve_bundle_path(platform_dir, existing.bundle.path)
        except UpdateChannelError:
            if paused is not True:
                raise
            bundle_file = None
            warnings.append(
                f"note: referenced bundle {existing.bundle.path} not present locally; "
                "pausing channel without local bundle check"
            )

        if bundle_file is not None:
            actual_size, actual_sha = _hash_regular_file(bundle_file)
            if actual_size != existing.bundle.size_bytes or actual_sha != existing.bundle.sha256:
                raise UpdateChannelError(f"referenced bundle {bundle_file} does not match channel")

            bundle_signer_end = _extract_bundle_signer_not_after(bundle_file)
            if bundle_signer_end is not None:
                if now >= bundle_signer_end:
                    warnings.append(
                        f"warning: referenced bundle signing certificate expired at "
                        f"{_format_rfc3339(bundle_signer_end)}; rebuild or re-sign bundle "
                        "before stations pull"
                    )
                elif bundle_signer_end - now < dt.timedelta(days=CERT_WARN_DAYS):
                    remaining = (bundle_signer_end - now).days
                    warnings.append(
                        f"warning: referenced bundle signing certificate expires in "
                        f"{remaining} days ({_format_rfc3339(bundle_signer_end)})"
                    )

        if clear_groups:
            new_groups: tuple[str, ...] = ()
        elif groups is not None:
            new_groups = tuple(_normalize_groups(groups))
        else:
            new_groups = existing.rollout.groups

        if percent is not None:
            if isinstance(percent, bool) or not (0 <= percent <= 100):
                raise UpdateChannelError(f"percent must be between 0 and 100, got {percent!r}")
            if percent < existing.rollout.percent and not force:
                raise UpdateChannelError(
                    f"refusing to lower rollout percent from {existing.rollout.percent} "
                    f"to {percent} without --force (stations that already installed keep it)"
                )
            new_percent = percent
        else:
            new_percent = existing.rollout.percent

        new_paused = existing.rollout.paused if paused is None else paused
        rollout = ChannelRollout(groups=new_groups, percent=new_percent, paused=new_paused)
        expires_at = now + dt.timedelta(days=days)

        envelope_bytes = _build_signed_envelope(
            platform=platform,
            channel=channel,
            sequence=max(existing.sequence + 1, min_sequence),
            published_at=now,
            expires_at=expires_at,
            release=existing.release,
            schema_head=existing.schema_head,
            bundle_ref=existing.bundle,
            rollout=rollout,
            notes=existing.notes,
            key_path=key_path,
            cert_path=cert_path,
            chain_path=chain_path,
            keyring_path=keyring_path,
            now_utc=now,
            work_parent=tree,
        )
        _atomic_write_bytes(channel_path, envelope_bytes)
        parsed = verify_channel_envelope(
            envelope_bytes,
            keyring_path=keyring_path,
            expected_platform=platform,
            expected_channel=channel,
            now_utc=now,
            allow_expired=False,
            work_parent=tree,
        )
        return parsed, warnings


def promote_channel(
    *,
    tree: Path,
    platform: str,
    src_channel: str,
    dst_channel: str,
    groups: Sequence[str] | None = None,
    percent: int | None = None,
    paused: bool | None = None,
    allow_downgrade: bool = False,
    allow_expired_previous: bool = False,
    force: bool = False,
    min_sequence: int = 1,
    days: int = DEFAULT_VALIDITY_DAYS,
    key_path: Path,
    cert_path: Path,
    chain_path: Path | None = None,
    keyring_path: Path,
    now_utc: dt.datetime | None = None,
) -> tuple[VerifiedChannel, list[str]]:
    """Promote ``src_channel`` to ``dst_channel`` reusing the exact same bundle file."""
    _validate_platform_name(platform)
    _validate_channel_name(src_channel)
    _validate_channel_name(dst_channel)
    if src_channel == dst_channel:
        raise UpdateChannelError("source and destination channels must differ")
    if groups is not None:
        _normalize_groups(groups)
    if percent is not None and (isinstance(percent, bool) or not (0 <= percent <= 100)):
        raise UpdateChannelError(f"percent must be between 0 and 100, got {percent!r}")
    if isinstance(min_sequence, bool) or not (1 <= min_sequence <= MAX_SEQUENCE):
        raise UpdateChannelError(
            f"min_sequence must be between 1 and {MAX_SEQUENCE}, got {min_sequence!r}"
        )
    if days < 1:
        raise UpdateChannelError(f"validity days must be >= 1, got {days}")

    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    warnings = _check_signing_cert_validity(cert_path, now_utc=now)

    with _tree_lock(tree):
        platform_dir = tree / "v1" / platform
        src_path = platform_dir / f"{src_channel}.json"
        dst_path = platform_dir / f"{dst_channel}.json"
        if not src_path.is_file():
            raise UpdateChannelError(f"source channel not found: {src_path}")

        src, src_warnings = _verify_existing_channel_for_update(
            src_path.read_bytes(),
            keyring_path=keyring_path,
            expected_platform=platform,
            expected_channel=src_channel,
            now_utc=now,
            allow_expired_previous=allow_expired_previous,
            work_parent=tree,
        )
        warnings.extend(src_warnings)
        bundle_file = _resolve_bundle_path(platform_dir, src.bundle.path)
        verified_bundle = verify_slot_bundle(
            bundle_file, keyring_path=keyring_path, now_utc=now, work_parent=tree
        )
        if (
            verified_bundle.size_bytes != src.bundle.size_bytes
            or verified_bundle.sha256 != src.bundle.sha256
            or verified_bundle.release != src.release
            or verified_bundle.platform != src.platform
            or verified_bundle.schema_head != src.schema_head
        ):
            raise UpdateChannelError(
                f"source channel {src_channel} does not match bundle {bundle_file}"
            )

        dst_existing: VerifiedChannel | None = None
        if dst_path.exists():
            dst_existing, dst_warnings = _verify_existing_channel_for_update(
                dst_path.read_bytes(),
                keyring_path=keyring_path,
                expected_platform=platform,
                expected_channel=dst_channel,
                now_utc=now,
                allow_expired_previous=allow_expired_previous,
                work_parent=tree,
            )
            warnings.extend(dst_warnings)
            if not allow_downgrade and compare_semver(src.release, dst_existing.release) < 0:
                raise UpdateChannelError(
                    f"refusing downgrade on {platform}/{dst_channel}: "
                    f"{src.release} < {dst_existing.release} (pass --allow-downgrade)"
                )
            next_sequence = max(dst_existing.sequence + 1, min_sequence)
        else:
            next_sequence = min_sequence
            if min_sequence == 1:
                warnings.append(
                    f"note: creating new channel {platform}/{dst_channel} at sequence=1 "
                    "(if this channel was published before, sync the served tree first or "
                    "pass --min-sequence)"
                )

        rollout, rollout_warnings = _resolve_publish_rollout(
            existing=dst_existing,
            new_release=src.release,
            groups=groups,
            percent=percent,
            paused=paused,
            force=force,
        )
        warnings.extend(rollout_warnings)
        expires_at = now + dt.timedelta(days=days)
        envelope_bytes = _build_signed_envelope(
            platform=platform,
            channel=dst_channel,
            sequence=next_sequence,
            published_at=now,
            expires_at=expires_at,
            release=src.release,
            schema_head=src.schema_head,
            bundle_ref=src.bundle,
            rollout=rollout,
            notes=src.notes,
            key_path=key_path,
            cert_path=cert_path,
            chain_path=chain_path,
            keyring_path=keyring_path,
            now_utc=now,
            work_parent=tree,
        )
        _atomic_write_bytes(dst_path, envelope_bytes)
        parsed = verify_channel_envelope(
            envelope_bytes,
            keyring_path=keyring_path,
            expected_platform=platform,
            expected_channel=dst_channel,
            now_utc=now,
            allow_expired=False,
            work_parent=tree,
        )
        return parsed, warnings


def _iter_platform_dirs(tree: Path, platform: str | None) -> list[Path]:
    v1_dir = tree / "v1"
    if not v1_dir.exists():
        return []
    if not v1_dir.is_dir():
        raise UpdateChannelError(f"v1 path is not a directory: {v1_dir}")
    if platform is not None:
        _validate_platform_name(platform)
        pdir = v1_dir / platform
        return [pdir] if pdir.is_dir() else []
    return sorted(
        p
        for p in v1_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name != "models"
    )


def _iter_channel_files(platform_dir: Path) -> list[Path]:
    return sorted(
        p
        for p in platform_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix == ".json"
    )


def verify_tree(
    *,
    tree: Path,
    keyring_path: Path,
    platform: str | None = None,
    now_utc: dt.datetime | None = None,
) -> list[VerifiedChannel]:
    """Verify every channel and referenced bundle in ``tree`` as a station would."""
    if not tree.is_dir():
        raise UpdateChannelError(f"tree directory does not exist: {tree}")
    if not keyring_path.is_file():
        raise UpdateChannelError(f"keyring not found at {keyring_path}")

    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    verified_channels: list[VerifiedChannel] = []
    verified_bundles: dict[Path, VerifiedBundle] = {}

    for platform_dir in _iter_platform_dirs(tree, platform):
        plat_name = platform_dir.name
        _validate_platform_name(plat_name)
        for ch_path in _iter_channel_files(platform_dir):
            if ch_path.is_symlink():
                raise UpdateChannelError(f"channel file must not be a symlink: {ch_path}")
            ch_name = ch_path.stem
            parsed = verify_channel_envelope(
                ch_path.read_bytes(),
                keyring_path=keyring_path,
                expected_platform=plat_name,
                expected_channel=ch_name,
                now_utc=now,
                allow_expired=False,
            )
            bundle_file = _resolve_bundle_path(platform_dir, parsed.bundle.path)
            disk_size, disk_sha = _hash_regular_file(bundle_file)
            if disk_size != parsed.bundle.size_bytes:
                raise UpdateChannelError(
                    f"bundle size mismatch for {plat_name}/{ch_name}: "
                    f"disk={disk_size}, channel={parsed.bundle.size_bytes}"
                )
            if disk_sha != parsed.bundle.sha256:
                raise UpdateChannelError(
                    f"bundle SHA-256 mismatch for {plat_name}/{ch_name}: "
                    f"disk={disk_sha}, channel={parsed.bundle.sha256}"
                )
            if bundle_file not in verified_bundles:
                verified_bundles[bundle_file] = verify_slot_bundle(
                    bundle_file, keyring_path=keyring_path, now_utc=now
                )
                _verify_bundle_models_in_tree(
                    tree=tree,
                    bundle_path=bundle_file,
                    verified_bundle=verified_bundles[bundle_file],
                )
            vb = verified_bundles[bundle_file]
            if vb.platform != parsed.platform:
                raise UpdateChannelError(
                    f"bundle platform {vb.platform!r} != channel platform {parsed.platform!r}"
                )
            if vb.release != parsed.release:
                raise UpdateChannelError(
                    f"bundle release {vb.release!r} != channel release {parsed.release!r}"
                )
            if vb.schema_head != parsed.schema_head:
                raise UpdateChannelError(
                    f"bundle schema_head {vb.schema_head} != channel {parsed.schema_head}"
                )
            verified_channels.append(parsed)

    if not verified_channels:
        # A first publication interrupted after copying the bundle and before
        # replacing the channel file leaves valid bundle(s) with no channel yet.
        unreferenced_bundles = 0
        for platform_dir in _iter_platform_dirs(tree, platform):
            plat_name = platform_dir.name
            _validate_platform_name(plat_name)
            bundles_dir = platform_dir / "bundles"
            if not bundles_dir.is_dir():
                continue
            for candidate in sorted(bundles_dir.iterdir()):
                if candidate.name.startswith("."):
                    continue
                if candidate.is_symlink():
                    raise UpdateChannelError(f"bundle file must not be a symlink: {candidate}")
                if not candidate.is_file():
                    continue
                vb = verify_slot_bundle(candidate, keyring_path=keyring_path, now_utc=now)
                if vb.platform != plat_name:
                    raise UpdateChannelError(
                        f"bundle platform {vb.platform!r} != directory platform {plat_name!r}"
                    )
                _verify_bundle_models_in_tree(tree=tree, bundle_path=candidate, verified_bundle=vb)
                unreferenced_bundles += 1
        if unreferenced_bundles == 0:
            scope = f" for platform {platform!r}" if platform is not None else ""
            raise UpdateChannelError(f"no channels found to verify in {tree}{scope}")

    return verified_channels


def show_tree(
    *,
    tree: Path,
    platform: str | None = None,
    keyring_path: Path | None = None,
    now_utc: dt.datetime | None = None,
) -> list[ChannelShowEntry]:
    """Read channels in ``tree`` and return summary entries including signing certificate ends.

    When ``keyring_path`` is provided, every channel signature is verified against
    the keyring before its metadata is displayed; a channel whose prior signer
    expired is verified at its ``published_at`` and marked ``signer_expired``.
    """
    if not tree.is_dir():
        raise UpdateChannelError(f"tree directory does not exist: {tree}")

    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    entries: list[ChannelShowEntry] = []
    for platform_dir in _iter_platform_dirs(tree, platform):
        plat_name = platform_dir.name
        for ch_path in _iter_channel_files(platform_dir):
            raw_bytes = ch_path.read_bytes()
            payload_bytes, sig_bytes = _decode_envelope(raw_bytes)
            if keyring_path is not None:
                try:
                    parsed = verify_channel_envelope(
                        raw_bytes,
                        keyring_path=keyring_path,
                        expected_platform=plat_name,
                        expected_channel=ch_path.stem,
                        now_utc=now,
                        allow_expired=True,
                    )
                    sig_status = "verified"
                except UpdateChannelError as exc:
                    if "certificate has expired" not in str(exc).lower():
                        raise
                    parsed, _ = _verify_existing_channel_for_update(
                        raw_bytes,
                        keyring_path=keyring_path,
                        expected_platform=plat_name,
                        expected_channel=ch_path.stem,
                        now_utc=now,
                        allow_expired_previous=True,
                    )
                    sig_status = "signer_expired"
            else:
                try:
                    doc = json.loads(payload_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise UpdateChannelError(f"invalid payload JSON in {ch_path}: {exc}") from exc
                parsed = _validate_channel_payload(
                    doc,
                    expected_platform=plat_name,
                    expected_channel=ch_path.stem,
                    now_utc=now,
                )
                sig_status = "unverified"
            signer_end = _extract_signer_not_after_from_cms(sig_bytes)
            bundle_signer_end: dt.datetime | None = None
            try:
                bundle_file = _resolve_bundle_path(platform_dir, parsed.bundle.path)
            except UpdateChannelError:
                bundle_file = None
            if bundle_file is not None:
                bundle_signer_end = _extract_bundle_signer_not_after(bundle_file)
            entries.append(
                ChannelShowEntry(
                    platform=parsed.platform,
                    channel=parsed.channel,
                    release=parsed.release,
                    sequence=parsed.sequence,
                    groups=parsed.rollout.groups,
                    percent=parsed.rollout.percent,
                    paused=parsed.rollout.paused,
                    expires_at=parsed.expires_at,
                    signer_not_after=signer_end,
                    bundle_signer_not_after=bundle_signer_end,
                    signature_status=sig_status,
                    expired=parsed.expired,
                )
            )
    return entries


def _is_orphaned_staging_tmp(path: Path) -> bool:
    return path.is_file() and path.name.startswith(".") and ".tmp." in path.name


def _is_orphaned_work_dir(path: Path) -> bool:
    return (
        path.is_dir()
        and not path.is_symlink()
        and (path.name.startswith(".uc-sign-") or path.name.startswith(".uc-verify-"))
    )


def _extract_bundle_model_shas(bundle_path: Path) -> set[str]:
    """Read model SHA-256 digests declared in ``bundle_path``'s ``manifest.json``."""
    try:
        with tarfile.open(bundle_path, "r:") as tf:
            fh = tf.extractfile(tf.getmember("manifest.json"))
            if fh is None:
                return set()
            doc = json.loads(fh.read(_MAX_MANIFEST_BYTES + 1).decode("utf-8"))
    except (OSError, tarfile.TarError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateChannelError(
            f"refusing to prune while referenced bundle {bundle_path} manifest is unreadable: {exc}"
        ) from exc
    if not isinstance(doc, dict):
        return set()
    raw_models = doc.get("models", [])
    if not isinstance(raw_models, list):
        return set()
    shas: set[str] = set()
    for entry in raw_models:
        if isinstance(entry, dict):
            sha = entry.get("sha256")
            if isinstance(sha, str) and _SHA256_RE.fullmatch(sha):
                shas.add(sha)
    return shas


def prune_tree(
    *,
    tree: Path,
    platform: str | None = None,
    yes: bool = False,
) -> list[Path]:
    """Find (and when ``yes=True``, delete) unreferenced bundles, models, and temp artefacts."""
    if not tree.is_dir():
        raise UpdateChannelError(f"tree directory does not exist: {tree}")

    now = dt.datetime.now(dt.UTC)
    with _tree_lock(tree):
        unreferenced: list[Path] = []
        for candidate in sorted(tree.iterdir()):
            if _is_orphaned_work_dir(candidate):
                unreferenced.append(candidate)

        # v1/models/ is shared across platforms; collect model refs across ALL platforms first.
        models_dir = tree / "v1" / "models"
        has_models_on_disk = models_dir.is_dir() and any(
            not p.name.startswith(".") for p in models_dir.iterdir()
        )
        referenced_model_shas: set[str] = set()
        for all_pdir in _iter_platform_dirs(tree, None):
            for ch_path in _iter_channel_files(all_pdir):
                payload_bytes, _ = _decode_envelope(ch_path.read_bytes())
                try:
                    doc = json.loads(payload_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise UpdateChannelError(
                        f"refusing to prune while {ch_path} is unreadable: {exc}"
                    ) from exc
                parsed = _validate_channel_payload(
                    doc,
                    expected_platform=all_pdir.name,
                    expected_channel=ch_path.stem,
                    now_utc=now,
                )
                bundle_file = all_pdir / parsed.bundle.path
                if bundle_file.is_file() and not bundle_file.is_symlink():
                    referenced_model_shas.update(_extract_bundle_model_shas(bundle_file))
                elif has_models_on_disk:
                    raise UpdateChannelError(
                        f"refusing to prune models while live channel {ch_path} references "
                        f"missing local bundle {bundle_file}"
                    )

        for platform_dir in _iter_platform_dirs(tree, platform):
            referenced: set[Path] = set()
            for ch_path in _iter_channel_files(platform_dir):
                payload_bytes, _ = _decode_envelope(ch_path.read_bytes())
                try:
                    doc = json.loads(payload_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise UpdateChannelError(
                        f"refusing to prune while {ch_path} is unreadable: {exc}"
                    ) from exc
                parsed = _validate_channel_payload(
                    doc,
                    expected_platform=platform_dir.name,
                    expected_channel=ch_path.stem,
                    now_utc=now,
                )
                referenced.add((platform_dir / parsed.bundle.path).resolve())

            for candidate in sorted(platform_dir.iterdir()):
                if _is_orphaned_staging_tmp(candidate):
                    unreferenced.append(candidate)

            bundles_dir = platform_dir / "bundles"
            if not bundles_dir.is_dir():
                continue
            for candidate in sorted(bundles_dir.iterdir()):
                if _is_orphaned_staging_tmp(candidate):
                    unreferenced.append(candidate)
                    continue
                if candidate.name.startswith(".") or not candidate.is_file():
                    continue
                if candidate.resolve() not in referenced:
                    unreferenced.append(candidate)

        models_dir = tree / "v1" / "models"
        if models_dir.is_dir():
            for candidate in sorted(models_dir.iterdir()):
                if _is_orphaned_staging_tmp(candidate):
                    unreferenced.append(candidate)
                    continue
                if candidate.name.startswith(".") or not candidate.is_file():
                    continue
                base_sha = candidate.name
                for suffix in (".license.txt", ".attribution.txt"):
                    if base_sha.endswith(suffix):
                        base_sha = base_sha.removesuffix(suffix)
                        break
                if base_sha not in referenced_model_shas:
                    unreferenced.append(candidate)

        if yes:
            touched_dirs: set[Path] = set()
            for path in unreferenced:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                touched_dirs.add(path.parent)
            for parent in sorted(touched_dirs):
                _fsync_dir(parent)
        return unreferenced


def _add_signing_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--key", type=Path, required=True, help="Path to PEM signing private key")
    parser.add_argument(
        "--cert", type=Path, required=True, help="Path to PEM signing X.509 certificate"
    )
    parser.add_argument(
        "--chain",
        "--certfile",
        dest="chain",
        type=Path,
        default=None,
        help="Optional PEM intermediate certificate chain to embed in the CMS signature",
    )
    parser.add_argument("--keyring", type=Path, required=True, help="Path to PEM trust keyring")
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_VALIDITY_DAYS,
        help=f"Channel validity in days (default: {DEFAULT_VALIDITY_DAYS})",
    )
    parser.add_argument(
        "--allow-expired-previous",
        action="store_true",
        help=(
            "Explicitly allow adopting a channel whose prior signing certificate expired "
            "(verifies the prior file at its published_at and prints carried-over state)"
        ),
    )
    parser.add_argument(
        "--min-sequence",
        type=int,
        default=1,
        help="Minimum sequence number to publish (use when recovering onto a fresh tree)",
    )


def _build_parser() -> argparse.ArgumentParser:
    tree_parent = argparse.ArgumentParser(add_help=False)
    tree_parent.add_argument(
        "--tree",
        type=Path,
        default=argparse.SUPPRESS,
        help="Local root directory of the static update tree",
    )

    parser = argparse.ArgumentParser(
        description="Manage signed Silvasonic static update channels (ADR-0044 §6)."
    )
    parser.add_argument(
        "--tree",
        type=Path,
        default=None,
        help="Local root directory of the static update tree",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pub = sub.add_parser(
        "publish",
        parents=[tree_parent],
        help="Verify a slot bundle, copy it into the tree, and publish a channel revision.",
    )
    p_pub.add_argument("--bundle", type=Path, required=True, help="Signed .slot.tar bundle file")
    p_pub.add_argument("--channel", required=True, help="Target channel name (e.g. beta, stable)")
    p_pub.add_argument(
        "--group",
        action="append",
        default=None,
        help="Station group receiving the wave immediately",
    )
    p_pub.add_argument(
        "--percent",
        type=int,
        default=None,
        help="Percentage (0-100) of other stations (default: 0, or kept on same-release republish)",
    )
    p_pub.add_argument(
        "--paused",
        action="store_true",
        default=None,
        help="Publish with rollout paused (kept automatically on same-release republish)",
    )
    p_pub.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow publishing a SemVer release lower than the channel's current release",
    )
    p_pub.add_argument(
        "--force",
        action="store_true",
        help="Allow lowering rollout percent when re-publishing the same release",
    )
    p_pub.add_argument(
        "--notes-json", type=Path, default=None, help="Optional JSON file of localized notes"
    )
    p_pub.add_argument(
        "--model-cache",
        type=Path,
        default=None,
        help="Local directory holding verified model files, licences, and CC BY attribution",
    )
    _add_signing_args(p_pub)

    p_wave = sub.add_parser(
        "wave",
        parents=[tree_parent],
        help="Update rollout groups/percent for the same release (next sequence).",
    )
    p_wave.add_argument("--channel", required=True, help="Channel name")
    p_wave.add_argument(
        "--platform", default=DEFAULT_PLATFORM, help=f"Platform (default: {DEFAULT_PLATFORM})"
    )
    p_wave.add_argument(
        "--group", action="append", default=None, help="Replace rollout groups (repeatable)"
    )
    p_wave.add_argument("--clear-groups", action="store_true", help="Clear rollout groups list")
    p_wave.add_argument("--percent", type=int, default=None, help="New rollout percent (0-100)")
    p_wave.add_argument("--force", action="store_true", help="Allow lowering rollout percent")
    _add_signing_args(p_wave)

    for cmd_name, help_text in (
        ("pause", "Pause rollout on a channel (next sequence)."),
        ("resume", "Resume a paused channel (next sequence)."),
        ("refresh", "Re-sign a channel with a new sequence and fresh expiry."),
    ):
        p_state = sub.add_parser(cmd_name, parents=[tree_parent], help=help_text)
        p_state.add_argument("--channel", required=True, help="Channel name")
        p_state.add_argument(
            "--platform", default=DEFAULT_PLATFORM, help=f"Platform (default: {DEFAULT_PLATFORM})"
        )
        _add_signing_args(p_state)

    p_prom = sub.add_parser(
        "promote",
        parents=[tree_parent],
        help="Promote one channel's bundle to another channel without rebuilding.",
    )
    p_prom.add_argument("--from", dest="src_channel", required=True, help="Source channel")
    p_prom.add_argument("--to", dest="dst_channel", required=True, help="Destination channel")
    p_prom.add_argument(
        "--platform", default=DEFAULT_PLATFORM, help=f"Platform (default: {DEFAULT_PLATFORM})"
    )
    p_prom.add_argument(
        "--group",
        action="append",
        default=None,
        help="Station group receiving the wave immediately",
    )
    p_prom.add_argument(
        "--percent",
        type=int,
        default=None,
        help="Percentage (0-100) of other stations (default: 0, or kept on same-release promote)",
    )
    p_prom.add_argument(
        "--paused",
        action="store_true",
        default=None,
        help="Promote with rollout paused (kept automatically on same-release promote)",
    )
    p_prom.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow promoting a release lower than the destination channel's current release",
    )
    p_prom.add_argument(
        "--force",
        action="store_true",
        help="Allow lowering rollout percent when promoting the same release",
    )
    _add_signing_args(p_prom)

    p_ver = sub.add_parser(
        "verify",
        parents=[tree_parent],
        help="Verify every channel envelope, signature, and referenced bundle in the tree.",
    )
    p_ver.add_argument("--keyring", type=Path, required=True, help="Path to PEM trust keyring")
    p_ver.add_argument("--platform", default=None, help="Limit verification to one platform")

    p_show = sub.add_parser(
        "show",
        parents=[tree_parent],
        help="Display channels, release, sequence, wave, expiry, and signing certificate end.",
    )
    p_show.add_argument("--platform", default=None, help="Limit listing to one platform")
    p_show.add_argument(
        "--keyring",
        type=Path,
        default=None,
        help="Optional PEM trust keyring to verify channel signatures before displaying",
    )

    p_prune = sub.add_parser(
        "prune",
        parents=[tree_parent],
        help="Remove bundles no channel references (dry run unless --yes).",
    )
    p_prune.add_argument("--platform", default=None, help="Limit pruning to one platform")
    p_prune.add_argument(
        "--yes", action="store_true", help="Delete unreferenced bundles instead of dry run"
    )

    return parser


def _print_warnings(warnings: Sequence[str]) -> None:
    for msg in warnings:
        print(msg, file=sys.stderr)


def _format_show_entry(entry: ChannelShowEntry) -> str:
    groups_str = ",".join(entry.groups) if entry.groups else "-"
    state = "paused" if entry.paused else "active"
    bundle_end = (
        _format_rfc3339(entry.bundle_signer_not_after)
        if entry.bundle_signer_not_after is not None
        else "missing"
    )
    expires_str = _format_rfc3339(entry.expires_at)
    if entry.expired:
        expires_str = f"{expires_str} (expired)"
    return (
        f"{entry.platform}/{entry.channel}  "
        f"release={entry.release}  seq={entry.sequence}  "
        f"wave=groups:[{groups_str}],percent:{entry.percent},{state}  "
        f"expires={expires_str}  "
        f"signer_expires={_format_rfc3339(entry.signer_not_after)}  "
        f"bundle_signer_expires={bundle_end}  "
        f"status={entry.signature_status}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for managing signed static update channels."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    tree: Path | None = getattr(args, "tree", None)
    if tree is None:
        print("error: --tree <dir> is required", file=sys.stderr)
        return 2

    try:
        if args.command == "publish":
            notes = _load_notes(args.notes_json)
            ch, warnings = publish_bundle(
                tree=tree,
                bundle_path=args.bundle,
                channel=args.channel,
                groups=args.group,
                percent=args.percent,
                paused=args.paused,
                allow_downgrade=args.allow_downgrade,
                allow_expired_previous=args.allow_expired_previous,
                force=args.force,
                min_sequence=args.min_sequence,
                days=args.days,
                notes=notes,
                key_path=args.key,
                cert_path=args.cert,
                chain_path=args.chain,
                keyring_path=args.keyring,
                model_cache=args.model_cache,
            )
            _print_warnings(warnings)
            print(f"published {ch.platform}/{ch.channel} seq={ch.sequence} release={ch.release}")
        elif args.command == "wave":
            ch, warnings = update_channel_state(
                tree=tree,
                platform=args.platform,
                channel=args.channel,
                groups=args.group,
                clear_groups=args.clear_groups,
                percent=args.percent,
                force=args.force,
                allow_expired_previous=args.allow_expired_previous,
                min_sequence=args.min_sequence,
                days=args.days,
                key_path=args.key,
                cert_path=args.cert,
                chain_path=args.chain,
                keyring_path=args.keyring,
            )
            _print_warnings(warnings)
            print(
                f"updated {ch.platform}/{ch.channel} seq={ch.sequence} "
                f"percent={ch.rollout.percent} groups={list(ch.rollout.groups)}"
            )
        elif args.command in ("pause", "resume", "refresh"):
            paused_val: bool | None = (
                True if args.command == "pause" else False if args.command == "resume" else None
            )
            ch, warnings = update_channel_state(
                tree=tree,
                platform=args.platform,
                channel=args.channel,
                paused=paused_val,
                allow_expired_previous=args.allow_expired_previous,
                min_sequence=args.min_sequence,
                days=args.days,
                key_path=args.key,
                cert_path=args.cert,
                chain_path=args.chain,
                keyring_path=args.keyring,
            )
            _print_warnings(warnings)
            verb = {"pause": "paused", "resume": "resumed", "refresh": "refreshed"}[args.command]
            print(
                f"{verb} {ch.platform}/{ch.channel} seq={ch.sequence} "
                f"release={ch.release} percent={ch.rollout.percent} "
                f"expires={_format_rfc3339(ch.expires_at)}"
            )
        elif args.command == "promote":
            ch, warnings = promote_channel(
                tree=tree,
                platform=args.platform,
                src_channel=args.src_channel,
                dst_channel=args.dst_channel,
                groups=args.group,
                percent=args.percent,
                paused=args.paused,
                allow_downgrade=args.allow_downgrade,
                allow_expired_previous=args.allow_expired_previous,
                force=args.force,
                min_sequence=args.min_sequence,
                days=args.days,
                key_path=args.key,
                cert_path=args.cert,
                chain_path=args.chain,
                keyring_path=args.keyring,
            )
            _print_warnings(warnings)
            print(
                f"promoted {args.src_channel} -> {ch.platform}/{ch.channel} "
                f"seq={ch.sequence} release={ch.release}"
            )
        elif args.command == "verify":
            channels = verify_tree(tree=tree, keyring_path=args.keyring, platform=args.platform)
            if not channels:
                print("verified 0 channel(s) (tree has verified bundle(s) and no channel yet)")
            else:
                print(f"verified {len(channels)} channel(s)")
        elif args.command == "show":
            entries = show_tree(tree=tree, platform=args.platform, keyring_path=args.keyring)
            if args.keyring is None:
                print(
                    "note: showing unverified channel metadata "
                    "(pass --keyring to verify signatures)",
                    file=sys.stderr,
                )
            for entry in entries:
                print(_format_show_entry(entry))
        elif args.command == "prune":
            targets = prune_tree(tree=tree, platform=args.platform, yes=args.yes)
            action = "removed" if args.yes else "would remove"
            for path in targets:
                print(f"{action}: {path}")
        else:  # pragma: no cover
            parser.error(f"unknown command: {args.command}")
    except UpdateChannelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
