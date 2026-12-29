"""Unit tests for ``scripts/build_slot_bundle.py`` (ADR-0044 §5.4, AB2 R1)."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "contracts" / "slot-bundle" / "schema.json"


def _generate_temp_signing_pair(tmp_path: Path, *, name: str = "signer") -> tuple[Path, Path]:
    """Create an ephemeral self-signed X.509 key and certificate in ``tmp_path``."""
    key_path = tmp_path / f"{name}.key.pem"
    cert_path = tmp_path / f"{name}.cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "30",
            "-subj",
            f"/CN=silvasonic-test-{name}",
        ],
        check=True,
        capture_output=True,
    )
    return key_path, cert_path


def _decompress_zstd(data: bytes) -> bytes:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        out: bytes = stdlib_zstd.decompress(data)
        return out
    zstd_bin = shutil.which("zstd")
    assert zstd_bin is not None, "zstd CLI required on Python <3.14"
    proc = subprocess.run(
        [zstd_bin, "-d", "-q", "-c"],
        input=data,
        capture_output=True,
        check=True,
    )
    return proc.stdout


@pytest.mark.unit
class TestBuildSlotBundle:
    """Build and sign a slot bundle from two images using a temporary key."""

    def test_build_slot_bundle_creates_signed_archive_matching_contract(
        self, tmp_path: Path
    ) -> None:
        import build_slot_bundle

        key_path, cert_path = _generate_temp_signing_pair(tmp_path)
        boot_img = tmp_path / "boot.img"
        root_img = tmp_path / "root.img"
        boot_bytes = b"BOOT-IMAGE-PAYLOAD-" * 256
        root_bytes = b"ROOT-IMAGE-PAYLOAD-" * 1024
        boot_img.write_bytes(boot_bytes)
        root_img.write_bytes(root_bytes)

        models_file = tmp_path / "models.json"
        models_payload: list[dict[str, Any]] = [
            {
                "id": "birdnet-v3.0-10k-bnl-fp16",
                "path": "birdnet/model.onnx",
                "sha256": hashlib.sha256(b"fake-model").hexdigest(),
                "size_bytes": 10,
            }
        ]
        models_file.write_text(json.dumps(models_payload), encoding="utf-8")

        output_path = tmp_path / "silvasonic-0.14.0+12345678-rpi5-arm64.slot.tar"
        rc = build_slot_bundle.main(
            [
                "--boot-image",
                str(boot_img),
                "--root-image",
                str(root_img),
                "--release",
                "0.14.0+12345678",
                "--platform",
                "rpi5-arm64",
                "--schema-head",
                "9",
                "--models-json",
                str(models_file),
                "--key",
                str(key_path),
                "--cert",
                str(cert_path),
                "--output",
                str(output_path),
            ]
        )
        assert rc == 0
        assert output_path.is_file()

        with tarfile.open(output_path, "r:") as tf:
            names = tf.getnames()
            assert names == [
                "manifest.json",
                "manifest.json.cms",
                "boot.img.zst",
                "root.img.zst",
            ]
            manifest_raw = tf.extractfile("manifest.json")
            cms_raw = tf.extractfile("manifest.json.cms")
            boot_zst = tf.extractfile("boot.img.zst")
            root_zst = tf.extractfile("root.img.zst")
            assert manifest_raw is not None
            assert cms_raw is not None
            assert boot_zst is not None
            assert root_zst is not None

            manifest_bytes = manifest_raw.read()
            cms_bytes = cms_raw.read()
            boot_out = _decompress_zstd(boot_zst.read())
            root_out = _decompress_zstd(root_zst.read())

        assert boot_out == boot_bytes
        assert root_out == root_bytes

        manifest = json.loads(manifest_bytes.decode("utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(manifest)

        assert manifest["contract_version"] == 1
        assert manifest["kind"] == "silvasonic-slot-bundle"
        assert manifest["release"] == "0.14.0+12345678"
        assert manifest["platform"] == "rpi5-arm64"
        assert manifest["schema_head"] == 9
        assert manifest["boot"] == {
            "size_bytes": len(boot_bytes),
            "sha256": hashlib.sha256(boot_bytes).hexdigest(),
        }
        assert manifest["root"] == {
            "size_bytes": len(root_bytes),
            "sha256": hashlib.sha256(root_bytes).hexdigest(),
        }
        assert manifest["models"] == models_payload

        # Verify detached CMS signature with openssl against the temporary certificate.
        verify_manifest = tmp_path / "extracted-manifest.json"
        verify_sig = tmp_path / "extracted-manifest.json.cms"
        verify_manifest.write_bytes(manifest_bytes)
        verify_sig.write_bytes(cms_bytes)
        proc = subprocess.run(
            [
                "openssl",
                "cms",
                "-verify",
                "-binary",
                "-inform",
                "DER",
                "-in",
                str(verify_sig),
                "-content",
                str(verify_manifest),
                "-CAfile",
                str(cert_path),
                "-no-CApath",
                "-no-CAstore",
                "-purpose",
                "any",
                "-out",
                "/dev/null",
            ],
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")

    @pytest.mark.parametrize("release_manifest", ["complete", "no-models-key", "absent"])
    def test_bundle_names_the_models_of_the_release_in_the_root_image(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], release_manifest: str
    ) -> None:
        """A bundle that nobody gave a list to said "no models", whatever its release needs."""
        import build_slot_bundle

        key_path, cert_path = _generate_temp_signing_pair(tmp_path)
        wanted = {
            "id": "birdnet-v3.0-10k-bnl-fp16",
            "path": "birdnet/model.onnx",
            "sha256": hashlib.sha256(b"fake-model").hexdigest(),
            "size_bytes": 10,
        }
        rootfs = tmp_path / "rootfs"
        release_dir = rootfs / "opt" / "silvasonic" / "releases" / "0.14.0"
        release_dir.mkdir(parents=True)
        (rootfs / "opt" / "silvasonic" / "current").symlink_to("releases/0.14.0")
        doc: dict[str, Any] = {"version": "0.14.0"}
        if release_manifest == "complete":
            doc["models"] = [{**wanted, "source_url": "https://example.org/m", "license": "MIT"}]
        if release_manifest != "absent":
            (release_dir / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
        root_img = tmp_path / "root.img"
        with root_img.open("wb") as fh:
            fh.truncate(8 * 1024 * 1024)
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(rootfs), str(root_img)], check=True
        )
        boot_img = tmp_path / "boot.img"
        boot_img.write_bytes(b"boot-bytes")
        output_path = tmp_path / "out.slot.tar"

        argv = {
            "--boot-image": boot_img,
            "--root-image": root_img,
            "--release": "0.14.0+12345678",
            "--schema-head": 9,
            "--key": key_path,
            "--cert": cert_path,
            "--output": output_path,
        }
        rc = build_slot_bundle.main([str(part) for pair in argv.items() for part in pair])

        if release_manifest != "complete":
            assert rc == 1
            assert "/opt/silvasonic/current/manifest.json" in capsys.readouterr().err
            assert not output_path.exists()
            return
        assert rc == 0
        with tarfile.open(output_path, "r:") as tf:
            member = tf.extractfile("manifest.json")
            assert member is not None
            assert json.loads(member.read())["models"] == [wanted]

    def test_build_slot_bundle_refuses_empty_image_and_leaves_no_output(
        self, tmp_path: Path
    ) -> None:
        import build_slot_bundle

        key_path, cert_path = _generate_temp_signing_pair(tmp_path)
        boot_img = tmp_path / "boot.img"
        root_img = tmp_path / "root.img"
        boot_img.write_bytes(b"")
        root_img.write_bytes(b"non-empty-root")
        output_path = tmp_path / "out.slot.tar"

        rc = build_slot_bundle.main(
            [
                "--boot-image",
                str(boot_img),
                "--root-image",
                str(root_img),
                "--release",
                "0.14.0+12345678",
                "--platform",
                "rpi5-arm64",
                "--schema-head",
                "9",
                "--key",
                str(key_path),
                "--cert",
                str(cert_path),
                "--output",
                str(output_path),
            ]
        )
        assert rc != 0
        assert not output_path.exists()

    def test_build_slot_bundle_refuses_mismatched_key_and_cert(self, tmp_path: Path) -> None:
        import build_slot_bundle

        key_a, _cert_a = _generate_temp_signing_pair(tmp_path, name="a")
        _key_b, cert_b = _generate_temp_signing_pair(tmp_path, name="b")
        boot_img = tmp_path / "boot.img"
        root_img = tmp_path / "root.img"
        boot_img.write_bytes(b"boot-bytes")
        root_img.write_bytes(b"root-bytes")
        models_file = tmp_path / "models.json"
        models_file.write_text("[]", encoding="utf-8")
        output_path = tmp_path / "out.slot.tar"

        rc = build_slot_bundle.main(
            [
                "--boot-image",
                str(boot_img),
                "--root-image",
                str(root_img),
                "--release",
                "0.14.0+12345678",
                "--platform",
                "rpi5-arm64",
                "--schema-head",
                "9",
                "--models-json",
                str(models_file),
                "--key",
                str(key_a),
                "--cert",
                str(cert_b),
                "--output",
                str(output_path),
            ]
        )
        assert rc != 0
        assert not output_path.exists()
