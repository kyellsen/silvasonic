"""Shared test fixtures for ``deploy/provision`` unit tests (ADR-0057, package ND2).

Builds real signed slot bundles (with ``openssl cms``, ``zstd``, and ext4
``root.img`` via ``mke2fs``), SSH public keys, and batch TOML files entirely
under ``tmp_path`` without network access or root privileges.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_PASSWD_TEXT = (
    "root:x:0:0:root:/root:/bin/bash\n"
    "silvasonic:x:450:450:Silvasonic:/var/lib/silvasonic:/usr/sbin/nologin\n"
    "caddy:x:451:451:Caddy:/var/lib/caddy:/usr/sbin/nologin\n"
    "systemd-timesync:x:452:452:systemd Time Synchronization:/:/usr/sbin/nologin\n"
    "silvasonic-update-fetch:x:454:454:Update Fetcher:/data/update-spool:/usr/sbin/nologin\n"
    "station:x:1000:1000:Station Operator:/home/station:/bin/bash\n"
)

DEFAULT_GROUP_TEXT = (
    "root:x:0:\n"
    "silvasonic:x:450:\n"
    "caddy:x:451:\n"
    "systemd-timesync:x:452:\n"
    "systemd-journal:x:453:\n"
    "silvasonic-update-fetch:x:454:\n"
    "station:x:1000:\n"
)

#: Valid bcrypt hash for invented test password (not a real credential).
TEST_BCRYPT_HASH = "$2b$12$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234"


@dataclass(frozen=True)
class BuiltTestBundle:
    """Paths and digests for a synthetic signed slot bundle built in ``tmp_path``."""

    bundle_path: Path
    bundle_sha256: str
    keyring_path: Path
    release: str
    models_spec: tuple[dict[str, Any], ...]
    model_blobs: dict[str, bytes]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compress_zstd(raw: bytes) -> bytes:
    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise RuntimeError("zstd binary required for provision unit tests")
    proc = subprocess.run(
        [zstd_bin, "-q", "-c", "-1"],
        input=raw,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def generate_signing_pair(
    out_dir: Path,
    *,
    days: int = 365,
    cn: str = "Silvasonic Test Slot Signer",
) -> tuple[Path, Path]:
    """Generate a self-signed EC P-256 signing key and X.509 certificate."""
    out_dir.mkdir(parents=True, exist_ok=True)
    key_path = out_dir / "signer.key"
    cert_path = out_dir / "signer.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            str(days),
            "-subj",
            f"/O=Silvasonic Test/CN={cn}",
        ],
        check=True,
        capture_output=True,
    )
    return key_path, cert_path


def build_test_slot_bundle(
    work_dir: Path,
    *,
    release: str = "0.14.0+12345678",
    platform: str = "rpi5-arm64",
    schema_head: int = 5,
    cert_days: int = 365,
    max_microphones: int = 5,
    profile_slugs: tuple[str, ...] = ("generic_usb", "ultramic_384_evo"),
    bundle_models: list[dict[str, Any]] | None = None,
    release_models: list[dict[str, Any]] | None = None,
    model_blobs: dict[str, bytes] | None = None,
    passwd_text: str = DEFAULT_PASSWD_TEXT,
    group_text: str = DEFAULT_GROUP_TEXT,
    include_release_manifest: bool = True,
    include_rpi_eeprom: bool = False,
    rpi_eeprom_date: str = "2026-01-15",
    include_recovery_dat: bool = True,
) -> BuiltTestBundle:
    """Create a real CMS-signed slot bundle with an ext4 ``root.img``."""
    work_dir.mkdir(parents=True, exist_ok=True)
    key_path, cert_path = generate_signing_pair(work_dir / "pki", days=cert_days)

    blobs: dict[str, bytes] = (
        dict(model_blobs)
        if model_blobs is not None
        else {
            "birdnet/test_model.bin": b"silvasonic-test-birdnet-weights-v1\n",
            "bats/test_bat.bin": b"silvasonic-test-bat-weights-v1\n",
        }
    )

    if release_models is None:
        release_models = [
            {
                "id": f"model-{idx}",
                "path": rel_path,
                "source_url": f"https://models.example.invalid/{rel_path}",
                "size_bytes": len(blob),
                "sha256": _sha256_bytes(blob),
                "license": "MIT",
            }
            for idx, (rel_path, blob) in enumerate(sorted(blobs.items()), start=1)
        ]

    if bundle_models is None:
        bundle_models = [
            {
                "id": item["id"],
                "path": item["path"],
                "sha256": item["sha256"],
                **(
                    {"size_bytes": item["size_bytes"]} if item.get("size_bytes") is not None else {}
                ),
            }
            for item in release_models
        ]

    # Build rootfs directory tree for ext4 root.img
    rootfs = work_dir / "rootfs"
    rel_dir = rootfs / "opt" / "silvasonic" / "releases" / release
    profiles_dir = rel_dir / "share" / "config" / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    (rootfs / "etc").mkdir(parents=True, exist_ok=True)
    (rootfs / "etc" / "passwd").write_text(passwd_text, encoding="utf-8")
    (rootfs / "etc" / "group").write_text(group_text, encoding="utf-8")
    (rootfs / "etc" / "machine-id").write_text("", encoding="utf-8")

    (rel_dir / "share" / "config" / "defaults.yml").write_text(
        f'station:\n  name: "Silvasonic MVP"\nrecording:\n  auto_enrollment: true\n'
        f"  max_microphones: {max_microphones}\n",
        encoding="utf-8",
    )
    for slug in profile_slugs:
        (profiles_dir / f"{slug}.yml").write_text(
            f'schema_version: "2.0"\nslug: {slug}\nname: Test {slug}\n',
            encoding="utf-8",
        )

    if include_release_manifest:
        version_core = release.split("+", 1)[0]
        release_manifest_doc = {
            "contract_version": 1,
            "version": version_core,
            "commit": "a" * 40,
            "built_at": "2026-12-24T12:00:00Z",
            "target_arch": "aarch64",
            "target_os": "debian-13",
            "min_schema_version": schema_head,
            "contracts": {"release-manifest": "1.1.0"},
            "artifacts": [
                {
                    "path": "share/config/defaults.yml",
                    "kind": "config",
                    "size_bytes": (rel_dir / "share" / "config" / "defaults.yml").stat().st_size,
                    "sha256": _sha256_bytes(
                        (rel_dir / "share" / "config" / "defaults.yml").read_bytes()
                    ),
                    "executable": False,
                }
            ],
            "models": release_models,
        }
        (rel_dir / "manifest.json").write_text(
            json.dumps(release_manifest_doc, indent=2) + "\n",
            encoding="utf-8",
        )

    current_link = rootfs / "opt" / "silvasonic" / "current"
    if current_link.exists() or current_link.is_symlink():
        current_link.unlink()
    os.symlink(f"releases/{release}", current_link)

    if include_rpi_eeprom:
        fw_base = rootfs / "usr" / "lib" / "firmware" / "raspberrypi" / "bootloader-2712"
        fw_latest = fw_base / "latest"
        fw_latest.mkdir(parents=True, exist_ok=True)
        (fw_latest / f"pieeprom-{rpi_eeprom_date}.bin").write_bytes(
            f"BASE-PI5-EEPROM-{rpi_eeprom_date}".encode("ascii")
        )
        (fw_latest / "recovery.bin").write_bytes(b"RECOVERY-BIN-2712")
        if include_recovery_dat:
            (fw_latest / "recovery.dat").write_bytes(b"RECOVERY-DAT-2712")
        os.symlink("latest", fw_base / "default")
        usr_bin = rootfs / "usr" / "bin"
        usr_bin.mkdir(parents=True, exist_ok=True)
        cfg_script = usr_bin / "rpi-eeprom-config"
        cfg_script.write_text(
            "#!/usr/bin/env python3\n"
            "import argparse, sys\n"
            "from pathlib import Path\n"
            "MAGIC = b'PI5EEPROM\\x00CONF:'\n"
            "END = b'\\x00ENDCONF\\x00'\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--config', default=None)\n"
            "p.add_argument('--out', default=None)\n"
            "p.add_argument('image')\n"
            "a = p.parse_args()\n"
            "raw = Path(a.image).read_bytes()\n"
            "if a.config:\n"
            "    cfg_bytes = Path(a.config).read_bytes()\n"
            "    Path(a.out).write_bytes(raw.split(MAGIC, 1)[0] + MAGIC + cfg_bytes + END)\n"
            "elif MAGIC in raw:\n"
            "    sys.stdout.buffer.write(raw.split(MAGIC, 1)[1].split(END, 1)[0])\n",
            encoding="utf-8",
        )
        os.chmod(cfg_script, 0o755)

    root_img = work_dir / "root.img"
    with root_img.open("wb") as fh:
        fh.truncate(8 * 1024 * 1024)
    subprocess.run(
        ["mke2fs", "-t", "ext4", "-q", "-F", "-d", str(rootfs), str(root_img)],
        check=True,
        capture_output=True,
    )
    root_bytes = root_img.read_bytes()
    boot_bytes = b"SILVASONIC-BOOT-IMAGE-TEST" * 1024

    boot_zst = _compress_zstd(boot_bytes)
    root_zst = _compress_zstd(root_bytes)

    bundle_manifest_doc: dict[str, Any] = {
        "contract_version": 1,
        "release": release,
        "platform": platform,
        "built_at": "2026-12-24T12:00:00Z",
        "schema_head": schema_head,
        "boot": {"size_bytes": len(boot_bytes), "sha256": _sha256_bytes(boot_bytes)},
        "root": {"size_bytes": len(root_bytes), "sha256": _sha256_bytes(root_bytes)},
        "models": bundle_models,
    }
    manifest_bytes = (json.dumps(bundle_manifest_doc, indent=2) + "\n").encode("utf-8")

    manifest_file = work_dir / "manifest.json"
    sig_file = work_dir / "manifest.json.cms"
    manifest_file.write_bytes(manifest_bytes)
    subprocess.run(
        [
            "openssl",
            "cms",
            "-sign",
            "-binary",
            "-outform",
            "DER",
            "-in",
            str(manifest_file),
            "-signer",
            str(cert_path),
            "-inkey",
            str(key_path),
            "-out",
            str(sig_file),
        ],
        check=True,
        capture_output=True,
    )
    sig_bytes = sig_file.read_bytes()

    bundle_path = work_dir / f"silvasonic-{release}-{platform}.slot.tar"
    with tarfile.open(bundle_path, "w:") as tf:
        for name, payload in (
            ("manifest.json", manifest_bytes),
            ("manifest.json.cms", sig_bytes),
            ("boot.img.zst", boot_zst),
            ("root.img.zst", root_zst),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))

    return BuiltTestBundle(
        bundle_path=bundle_path,
        bundle_sha256=_sha256_bytes(bundle_path.read_bytes()),
        keyring_path=cert_path,
        release=release,
        models_spec=tuple(release_models),
        model_blobs=blobs,
    )


def write_test_ssh_pubkey(path: Path, comment: str = "operator@example.invalid") -> Path:
    """Write a syntactically valid OpenSSH ed25519 public key file (not a real key)."""
    # 32-byte key blob inside standard OpenSSH ed25519 wire format (valid base64).
    key_blob = "AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"ssh-ed25519 {key_blob} {comment}\n", encoding="utf-8")
    return path
