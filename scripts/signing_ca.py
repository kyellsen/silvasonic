#!/usr/bin/env python3
"""Manage the Silvasonic offline root CA, signing certificates, and public keyrings.

Implements ADR-0044 §6 D6 (offline ECDSA P-384 root CA with ``pathlen:1`` and
20-year lifetime, ECDSA P-256 code-signing leaf certificates capped at the
root's expiry, and public-only PEM keyrings) using only the Python standard
library and the ``openssl`` CLI.

Passphrases and private keys never pass through this program's arguments, logs,
or standard output: ``openssl`` prompts directly on the operator's terminal.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

#: Default root CA lifetime in days (20 years, ADR-0044 §6 D6).
DEFAULT_ROOT_DAYS = 7300

#: Default signing certificate lifetime in days (2 years, ADR-0044 §6 D6).
DEFAULT_SIGNER_DAYS = 730

#: Default subject common name for the offline root CA.
DEFAULT_ROOT_CN = "Silvasonic Offline Root CA"

#: Default subject common name for a signing certificate.
DEFAULT_SIGNER_CN = "Silvasonic Update Signer"

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN ([A-Z0-9 ]+)-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END \1-----",
    re.DOTALL,
)
_PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----")
_FORBIDDEN_CN_CHARS = frozenset("\r\n[]=")


class SigningCAError(RuntimeError):
    """Raised when CA creation, certificate issuance, or keyring validation fails."""


@dataclass(frozen=True)
class CertInfo:
    """Parsed public metadata for one X.509 certificate."""

    subject: str
    not_before: dt.datetime
    not_after: dt.datetime
    sha256_fingerprint: str
    pem: str


def _require_openssl() -> str:
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        raise SigningCAError("openssl CLI is required")
    return openssl_bin


def _parse_openssl_date(raw: str) -> dt.datetime:
    """Parse an OpenSSL ``notBefore``/``notAfter`` GMT string into an aware UTC datetime."""
    cleaned = " ".join(raw.strip().split())
    try:
        parsed = dt.datetime.strptime(cleaned, "%b %d %H:%M:%S %Y %Z")
    except ValueError as exc:
        raise SigningCAError(f"cannot parse OpenSSL certificate date {raw!r}: {exc}") from exc
    return parsed.replace(tzinfo=dt.UTC)


def _validate_cn(cn: str) -> str:
    cleaned = cn.strip()
    if not cleaned or len(cleaned) > 64 or any(ch in _FORBIDDEN_CN_CHARS for ch in cleaned):
        raise SigningCAError(f"invalid common name: {cn!r}")
    return cleaned


def _prepare_fresh_secret_dir(out_dir: Path, *, label: str) -> bool:
    """Ensure ``out_dir`` does not overwrite existing files; create with mode ``0700``.

    Returns ``True`` when ``out_dir`` was newly created by this call.
    """
    if out_dir.exists():
        if out_dir.is_symlink() or not out_dir.is_dir():
            raise SigningCAError(f"{label} output path already exists and is not a directory")
        if any(out_dir.iterdir()):
            raise SigningCAError(f"{label} output directory already exists and is not empty")
        os.chmod(out_dir, 0o700)
        return False
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(mode=0o700)
    os.chmod(out_dir, 0o700)
    return True


def _precreate_private_key_file(path: Path) -> None:
    """Create an empty file with mode ``0600`` exclusively before ``openssl`` writes the key."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)


def _is_encrypted_pem_key(key_path: Path) -> bool:
    """Detect whether a PEM private key file is passphrase-encrypted without logging its body."""
    try:
        with key_path.open("rb") as fh:
            head = fh.read(256).decode("ascii", errors="ignore")
    except OSError as exc:
        raise SigningCAError(f"cannot read private key file {key_path}: {exc}") from exc
    return "BEGIN ENCRYPTED PRIVATE KEY" in head or "Proc-Type: 4,ENCRYPTED" in head


def _format_rfc3339(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def inspect_certificate_pem(pem_text: str) -> CertInfo:
    """Validate one PEM certificate block with ``openssl x509`` and return its metadata."""
    openssl_bin = _require_openssl()
    if _PRIVATE_KEY_HEADER_RE.search(pem_text):
        raise SigningCAError("input contains a private key; only public certificates are allowed")

    proc = subprocess.run(
        [
            openssl_bin,
            "x509",
            "-inform",
            "PEM",
            "-outform",
            "PEM",
            "-subject",
            "-startdate",
            "-enddate",
            "-fingerprint",
            "-sha256",
            "-nameopt",
            "RFC2253",
        ],
        input=pem_text.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SigningCAError(f"invalid X.509 certificate PEM: {err}")

    output = proc.stdout.decode("utf-8", errors="replace")
    subject = ""
    not_before_raw = ""
    not_after_raw = ""
    fingerprint = ""
    pem_lines: list[str] = []
    in_pem = False

    for line in output.splitlines():
        if line == "-----BEGIN CERTIFICATE-----":
            in_pem = True
            pem_lines.append(line)
            continue
        if in_pem:
            pem_lines.append(line)
            if line == "-----END CERTIFICATE-----":
                in_pem = False
            continue
        if line.startswith("subject="):
            subject = line.removeprefix("subject=").strip()
        elif line.startswith("notBefore="):
            not_before_raw = line.removeprefix("notBefore=").strip()
        elif line.startswith("notAfter="):
            not_after_raw = line.removeprefix("notAfter=").strip()
        elif "Fingerprint=" in line:
            fingerprint = line.split("Fingerprint=", 1)[1].strip()

    if not subject or not not_before_raw or not not_after_raw or not fingerprint or not pem_lines:
        raise SigningCAError("incomplete metadata returned by openssl x509")

    return CertInfo(
        subject=subject,
        not_before=_parse_openssl_date(not_before_raw),
        not_after=_parse_openssl_date(not_after_raw),
        sha256_fingerprint=fingerprint,
        pem="\n".join(pem_lines) + "\n",
    )


def inspect_certificate_file(path: Path) -> CertInfo:
    """Inspect a single-certificate PEM file."""
    entries = read_keyring_entries(path)
    if len(entries) != 1:
        raise SigningCAError(f"expected exactly 1 certificate in {path}, found {len(entries)}")
    return entries[0]


def read_keyring_entries(path: Path) -> list[CertInfo]:
    """Read and validate every public X.509 certificate in ``path``, refusing any private key."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SigningCAError(f"cannot read PEM file {path}: {exc}") from exc

    if _PRIVATE_KEY_HEADER_RE.search(raw):
        raise SigningCAError(f"refusing {path}: contains a private key")

    matches = list(_PEM_BLOCK_RE.finditer(raw))
    if not matches:
        raise SigningCAError(f"no PEM certificates found in {path}")

    # Refuse any non-certificate PEM blocks (CSR, public key, private key, etc.).
    for match in matches:
        block_type = match.group(1).strip()
        if block_type != "CERTIFICATE":
            raise SigningCAError(
                f"refusing {path}: unexpected PEM block {block_type!r} (only CERTIFICATE allowed)"
            )

    # Refuse non-whitespace garbage outside CERTIFICATE blocks (excluding OpenSSL comment lines).
    residual = _PEM_BLOCK_RE.sub("", raw)
    for line in residual.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            raise SigningCAError(f"refusing {path}: unexpected non-certificate content")

    return [inspect_certificate_pem(match.group(0)) for match in matches]


def _create_root_impl(
    out_dir: Path,
    *,
    days: int = DEFAULT_ROOT_DAYS,
    cn: str = DEFAULT_ROOT_CN,
    encrypted: bool,
) -> CertInfo:
    """Create an ECDSA P-384 offline root CA (``CA:TRUE, pathlen:1``, ``keyCertSign``)."""
    openssl_bin = _require_openssl()
    if days < 1:
        raise SigningCAError(f"days must be >= 1, got {days}")
    valid_cn = _validate_cn(cn)

    if encrypted and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SigningCAError(
            "create-root requires an interactive terminal so openssl can prompt for the passphrase"
        )

    created_dir = _prepare_fresh_secret_dir(out_dir, label="root CA")
    key_path = out_dir / "root.key.pem"
    cert_path = out_dir / "root.cert.pem"

    config_text = (
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_root\n"
        "prompt = no\n\n"
        "[dn]\n"
        f"CN = {valid_cn}\n\n"
        "[v3_root]\n"
        "basicConstraints = critical, CA:TRUE, pathlen:1\n"
        "keyUsage = critical, keyCertSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always\n"
    )

    succeeded = False
    try:
        _precreate_private_key_file(key_path)
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".ca-work-") as work:
            cfg_path = Path(work) / "root.cnf"
            cfg_path.write_text(config_text, encoding="utf-8")

            cmd = [
                openssl_bin,
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-384",
                "-sha384",
                "-days",
                str(days),
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-config",
                str(cfg_path),
                "-extensions",
                "v3_root",
            ]
            if not encrypted:
                cmd.append("-noenc")

            if encrypted:
                # Inherit stdin/stdout/stderr directly so the passphrase prompt
                # stays on the terminal and never passes through Python.
                proc = subprocess.run(cmd, check=False)
                if proc.returncode != 0:
                    raise SigningCAError(f"openssl req failed with exit status {proc.returncode}")
            else:
                proc_cap = subprocess.run(cmd, capture_output=True, check=False)
                if proc_cap.returncode != 0:
                    err = proc_cap.stderr.decode("utf-8", errors="replace").strip()
                    raise SigningCAError(f"openssl req failed: {err}")

        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o644)
        os.chmod(out_dir, 0o700)
        info = inspect_certificate_file(cert_path)
        succeeded = True
        return info
    finally:
        if not succeeded:
            for p in (key_path, cert_path):
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
            if created_dir:
                with contextlib.suppress(OSError):
                    out_dir.rmdir()


def create_root(
    out_dir: Path,
    *,
    days: int = DEFAULT_ROOT_DAYS,
    cn: str = DEFAULT_ROOT_CN,
) -> CertInfo:
    """Create a passphrase-encrypted ECDSA P-384 offline root CA (CLI path)."""
    return _create_root_impl(out_dir, days=days, cn=cn, encrypted=True)


def _create_root_for_tests(
    out_dir: Path,
    *,
    days: int = DEFAULT_ROOT_DAYS,
    cn: str = DEFAULT_ROOT_CN,
) -> CertInfo:
    """Test-only helper creating an unencrypted root CA; unreachable from the CLI."""
    return _create_root_impl(out_dir, days=days, cn=cn, encrypted=False)


def issue_signer(
    root_dir: Path,
    out_dir: Path,
    *,
    days: int = DEFAULT_SIGNER_DAYS,
    cn: str = DEFAULT_SIGNER_CN,
    now_utc: dt.datetime | None = None,
) -> CertInfo:
    """Issue a new ECDSA P-256 code-signing key and certificate signed by ``root_dir``."""
    openssl_bin = _require_openssl()
    if days < 1:
        raise SigningCAError(f"days must be >= 1, got {days}")
    valid_cn = _validate_cn(cn)

    root_key = root_dir / "root.key.pem"
    root_cert = root_dir / "root.cert.pem"
    if not root_key.is_file():
        raise SigningCAError(f"root private key not found at {root_key}")
    if not root_cert.is_file():
        raise SigningCAError(f"root certificate not found at {root_cert}")

    root_info = inspect_certificate_file(root_cert)
    now = now_utc.astimezone(dt.UTC) if now_utc is not None else dt.datetime.now(dt.UTC)
    if now >= root_info.not_after:
        raise SigningCAError(
            f"root CA certificate expired at {_format_rfc3339(root_info.not_after)}"
        )
    if now + dt.timedelta(days=days) > root_info.not_after:
        remaining = max(0, (root_info.not_after - now).days)
        raise SigningCAError(
            f"requested validity ({days} days) exceeds root CA expiry "
            f"{_format_rfc3339(root_info.not_after)} ({remaining} days remaining)"
        )

    root_encrypted = _is_encrypted_pem_key(root_key)
    if root_encrypted and not sys.stdin.isatty():
        raise SigningCAError(
            "root private key is encrypted; an interactive terminal is required for openssl"
        )

    created_dir = _prepare_fresh_secret_dir(out_dir, label="signer")
    key_path = out_dir / "signer.key.pem"
    cert_path = out_dir / "signer.cert.pem"

    ext_text = (
        "[v3_signer]\n"
        "basicConstraints = critical, CA:FALSE\n"
        "keyUsage = critical, digitalSignature\n"
        "extendedKeyUsage = codeSigning\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n"
    )

    succeeded = False
    try:
        _precreate_private_key_file(key_path)
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".signer-work-") as work:
            work_dir = Path(work)
            csr_path = work_dir / "signer.csr.pem"
            ext_path = work_dir / "signer.ext"
            ext_path.write_text(ext_text, encoding="utf-8")

            csr_proc = subprocess.run(
                [
                    openssl_bin,
                    "req",
                    "-new",
                    "-newkey",
                    "ec",
                    "-pkeyopt",
                    "ec_paramgen_curve:P-256",
                    "-noenc",
                    "-keyout",
                    str(key_path),
                    "-out",
                    str(csr_path),
                    "-subj",
                    f"/CN={valid_cn}",
                ],
                capture_output=True,
                check=False,
            )
            if csr_proc.returncode != 0:
                err = csr_proc.stderr.decode("utf-8", errors="replace").strip()
                raise SigningCAError(f"failed to generate signer key/CSR: {err}")

            # Use a random positive 127-bit serial so signing never writes a .srl file into root.
            serial_int = secrets.randbits(126) | (1 << 126)
            sign_cmd = [
                openssl_bin,
                "x509",
                "-req",
                "-in",
                str(csr_path),
                "-CA",
                str(root_cert),
                "-CAkey",
                str(root_key),
                "-set_serial",
                hex(serial_int),
                "-days",
                str(days),
                "-sha384",
                "-extfile",
                str(ext_path),
                "-extensions",
                "v3_signer",
                "-out",
                str(cert_path),
            ]
            if root_encrypted:
                sign_proc = subprocess.run(sign_cmd, check=False)
                if sign_proc.returncode != 0:
                    raise SigningCAError(
                        f"openssl x509 -req failed with exit status {sign_proc.returncode}"
                    )
            else:
                sign_cap = subprocess.run(sign_cmd, capture_output=True, check=False)
                if sign_cap.returncode != 0:
                    err = sign_cap.stderr.decode("utf-8", errors="replace").strip()
                    raise SigningCAError(f"openssl x509 -req failed: {err}")

        verify_proc = subprocess.run(
            [
                openssl_bin,
                "verify",
                "-CAfile",
                str(root_cert),
                "-no-CApath",
                "-no-CAstore",
                str(cert_path),
            ],
            capture_output=True,
            check=False,
        )
        if verify_proc.returncode != 0:
            err = verify_proc.stderr.decode("utf-8", errors="replace").strip()
            raise SigningCAError(f"issued signer certificate failed verification: {err}")

        signer_info = inspect_certificate_file(cert_path)
        if signer_info.not_after > root_info.not_after:
            raise SigningCAError(
                f"issued signer expires at {_format_rfc3339(signer_info.not_after)}, "
                f"after root CA expiry {_format_rfc3339(root_info.not_after)}"
            )

        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o644)
        os.chmod(out_dir, 0o700)
        succeeded = True
        return signer_info
    finally:
        if not succeeded:
            for p in (key_path, cert_path):
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
            if created_dir:
                with contextlib.suppress(OSError):
                    out_dir.rmdir()


def update_keyring(
    add_paths: Sequence[Path],
    out_path: Path,
    *,
    replace: bool = False,
) -> list[CertInfo]:
    """Write a public-only PEM keyring atomically from ``add_paths`` (merging existing ``out``)."""
    if not add_paths:
        raise SigningCAError("at least one --add certificate path is required")

    collected: list[CertInfo] = []
    seen_fps: set[str] = set()

    if not replace and out_path.exists():
        for entry in read_keyring_entries(out_path):
            if entry.sha256_fingerprint not in seen_fps:
                seen_fps.add(entry.sha256_fingerprint)
                collected.append(entry)

    for src in add_paths:
        for entry in read_keyring_entries(src):
            if entry.sha256_fingerprint not in seen_fps:
                seen_fps.add(entry.sha256_fingerprint)
                collected.append(entry)

    if not collected:
        raise SigningCAError("keyring would be empty")

    content = "".join(entry.pem for entry in collected).encode("utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    replaced = False
    try:
        with tmp_path.open("wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_path)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    return collected


def _format_cert_line(info: CertInfo) -> str:
    return (
        f"subject={info.subject}  "
        f"expires={_format_rfc3339(info.not_after)}  "
        f"sha256={info.sha256_fingerprint}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage the Silvasonic offline root CA, signing certificates, and keyrings."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_root = sub.add_parser(
        "create-root",
        help="Create a passphrase-encrypted ECDSA P-384 offline root CA (CA:TRUE, pathlen:1).",
    )
    p_root.add_argument("--out", type=Path, required=True, help="Output directory (mode 0700)")
    p_root.add_argument(
        "--days",
        type=int,
        default=DEFAULT_ROOT_DAYS,
        help=f"Root CA validity in days (default: {DEFAULT_ROOT_DAYS}, ~20 years)",
    )
    p_root.add_argument(
        "--cn",
        default=DEFAULT_ROOT_CN,
        help=f"Root CA subject common name (default: {DEFAULT_ROOT_CN!r})",
    )

    p_signer = sub.add_parser(
        "issue-signer",
        help="Generate a new ECDSA P-256 key and code-signing certificate signed by the root CA.",
    )
    p_signer.add_argument("--root", type=Path, required=True, help="Root CA directory")
    p_signer.add_argument("--out", type=Path, required=True, help="Output directory (mode 0700)")
    p_signer.add_argument(
        "--days",
        type=int,
        default=DEFAULT_SIGNER_DAYS,
        help=f"Signer validity in days (default: {DEFAULT_SIGNER_DAYS}, ~2 years)",
    )
    p_signer.add_argument(
        "--cn",
        default=DEFAULT_SIGNER_CN,
        help=f"Signer subject common name (default: {DEFAULT_SIGNER_CN!r})",
    )

    p_kr = sub.add_parser(
        "keyring",
        help="Write a public-only PEM keyring and list subject, expiry, and SHA-256 fingerprint.",
    )
    p_kr.add_argument(
        "--add",
        action="append",
        type=Path,
        required=True,
        help="Public certificate PEM file to include (repeatable)",
    )
    p_kr.add_argument("--out", type=Path, required=True, help="Destination keyring PEM path")
    p_kr.add_argument(
        "--replace",
        action="store_true",
        help="Rebuild keyring solely from --add inputs instead of merging existing --out",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for offline root CA and keyring operations."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "create-root":
            info = create_root(args.out, days=args.days, cn=args.cn)
            print(_format_cert_line(info))
        elif args.command == "issue-signer":
            info = issue_signer(args.root, args.out, days=args.days, cn=args.cn)
            print(_format_cert_line(info))
        elif args.command == "keyring":
            entries = update_keyring(args.add, args.out, replace=args.replace)
            for entry in entries:
                print(_format_cert_line(entry))
        else:  # pragma: no cover - argparse enforces known subcommands
            parser.error(f"unknown command: {args.command}")
    except SigningCAError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
