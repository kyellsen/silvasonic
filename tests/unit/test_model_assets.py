"""Unit tests for ``scripts/model_assets.py`` (ADR-0042 §2.4, §2.8, release-manifest v1.1.0).

Verifies:
- Top-level imports of ``scripts/model_assets.py`` stay stdlib-only so ``verify``
  and ``fetch`` run without third-party dependencies on a station.
- ``export-manifest`` produces valid ``ModelAsset`` entries validated against
  ``contracts/release-manifest/schema.json`` and matching every pin in
  ``silvasonic.birdnet.models``, ``v24_common_names.sha256``,
  ``v3_downloads.sha256``, ``v3_unpacked.sha256``, and ``silvasonic.bats.model``
  with zero duplicated file hashes and verbatim PIN-5 / PIN-6 archive pins.
- ``verify`` catches missing files, wrong byte size (when pinned), bit-flipped
  content (both with and without ``size_bytes``), and unsafe paths.
- ``fetch --cache-dir`` atomically populates direct files, ``size_bytes=None``
  label files, exact-path archive members (never basename-guessing), and copies
  attribution/notice files while refusing tampered archives, missing exact
  members, path traversal, and non-HTTPS URLs without leaving partial files.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from jsonschema import Draft202012Validator
from silvasonic.bats import model as bats_model
from silvasonic.birdnet import models as birdnet_models
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import model_assets  # noqa: E402

_SCHEMA_PATH = _ROOT / "contracts" / "release-manifest" / "schema.json"
_BIRDNET_DIR = _ROOT / "services" / "birdnet" / "src" / "silvasonic" / "birdnet"

_PIN5_URL = (
    "https://files.pythonhosted.org/packages/6a/0e/"
    "40f2109f86702e4da61eaf13d06a0af9ad38f8a614216d7f027ee0845c34/"
    "birdnetlib-0.18.1-py3-none-any.whl"
)
_PIN5_SHA256 = "d2283e5f747ee181b90c41b88a247ee5570152b1ad0298242bda820871d33c49"
_PIN5_MEMBERS: dict[str, str] = {
    "BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite": (
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite"
    ),
    "BirdNET_GLOBAL_6K_V2.4_MData_Model_V2_FP16.tflite": (
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_MData_Model_V2_FP16.tflite"
    ),
    "BirdNET_GLOBAL_6K_V2.4_Labels.txt": (
        "birdnetlib/models/analyzer/BirdNET_GLOBAL_6K_V2.4_Labels.txt"
    ),
}

_PIN6_ARCHIVES: dict[str, str] = {
    "BirdNET+_Geomodel_V3.0.5_Global_14K.zip": (
        "3c1a7c36cc998596fa71688e0eab4fc3b08a663546feaa03c503b1ee1fefb41c"
    ),
    "BirdNET+_V3.0_Global_10K_BNL.zip": (
        "240911847d73d9ed36697779077f4520f6c69e9a37869f3771b5f5cfa342c560"
    ),
}
_PIN6_MEMBERS: dict[str, tuple[str, str]] = {
    "BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx": (
        "BirdNET+_Geomodel_V3.0.5_Global_14K.zip",
        "BirdNET+_Geomodel_V3.0.5_Global_14K/BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx",
    ),
    "BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv": (
        "BirdNET+_Geomodel_V3.0.5_Global_14K.zip",
        "BirdNET+_Geomodel_V3.0.5_Global_14K/BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv",
    ),
    "BirdNET+_V3.0_Global_10K_FP16_BNL.onnx": (
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_V3.0_Global_10K_FP16_BNL.onnx",
    ),
    "BirdNET+_Geomodel_V3.0.5_Global_10K_FP16_BNL.onnx": (
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_Geomodel_V3.0.5_Global_10K_FP16_BNL.onnx",
    ),
    "BirdNET+_V3.0_Global_10K_Labels.csv": (
        "BirdNET+_V3.0_Global_10K_BNL.zip",
        "BirdNET+_V3.0_Global_10K_BNL/BirdNET+_V3.0_Global_10K_Labels.csv",
    ),
}


def _read_sha256_file(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        digest, name = line.split(None, 1)
        pins[name.strip()] = digest.strip()
    return pins


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_zip(path: Path, members: dict[str, bytes]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for member_name, content in members.items():
            zf.writestr(member_name, content)
    return _sha256(path.read_bytes())


def _write_manifest(path: Path, models: list[dict[str, Any]]) -> Path:
    doc = {
        "contract_version": 1,
        "version": "0.13.0",
        "commit": "0123456789abcdef0123456789abcdef01234567",
        "built_at": "2026-12-12T00:00:00Z",
        "target_arch": "aarch64",
        "target_os": "debian-13",
        "contracts": {"release-manifest": "1.1.0"},
        "artifacts": [
            {
                "path": "bin/silvasonic-recorder",
                "kind": "binary",
                "size_bytes": 1,
                "sha256": "a" * 64,
                "executable": True,
            }
        ],
        "models": models,
    }
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path


@pytest.mark.unit
class TestModelAssetsCatalog:
    """Single-source ML model catalog export and zero-drift pin checks."""

    def test_top_level_imports_are_stdlib_only(self) -> None:
        source = (_SCRIPTS / "model_assets.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_modules: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_modules.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_modules.add(node.module.split(".", 1)[0])

        non_stdlib = top_modules - sys.stdlib_module_names
        assert non_stdlib == set(), f"Non-stdlib top-level imports in model_assets.py: {non_stdlib}"

    def test_export_manifest_validates_against_release_manifest_schema(
        self, tmp_path: Path
    ) -> None:
        out_file = tmp_path / "models.json"
        exit_code = model_assets.main(
            ["export-manifest", "--repo-root", str(_ROOT), "--output", str(out_file)]
        )
        assert exit_code == 0
        exported = json.loads(out_file.read_text(encoding="utf-8"))
        assert isinstance(exported, list)
        assert len(exported) == 50

        manifest_doc = {
            "contract_version": 1,
            "version": "0.13.0",
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "built_at": "2026-12-12T00:00:00Z",
            "target_arch": "aarch64",
            "target_os": "debian-13",
            "contracts": {"release-manifest": "1.1.0"},
            "artifacts": [
                {
                    "path": "bin/silvasonic-recorder",
                    "kind": "binary",
                    "size_bytes": 1,
                    "sha256": "a" * 64,
                    "executable": True,
                }
            ],
            "models": exported,
        }
        schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        errors = list(Draft202012Validator(schema).iter_errors(manifest_doc))
        assert errors == [], [e.message for e in errors]

        parsed = ReleaseManifest.model_validate(manifest_doc)
        ids = [m.id for m in parsed.models]
        paths = [m.path for m in parsed.models]
        assert len(ids) == len(set(ids))
        assert len(paths) == len(set(paths))
        for item in parsed.models:
            assert item.source_url.startswith("https://")
            if item.archive_url is not None:
                assert item.source_url == item.archive_url
                assert item.archive_member is not None

    def test_catalog_matches_every_repo_pin_and_pin5_pin6_with_zero_drift(self) -> None:
        exported = model_assets.export_manifest_dicts(_ROOT)
        by_path = {entry["path"]: entry for entry in exported}

        # 1. BirdNET V2.4 core files (PIN-5 wheel).
        v24_pinned = {
            f.name: f for pinned in birdnet_models.BIRDNET_V2_4.models for f in pinned.files
        }
        assert set(v24_pinned) == set(_PIN5_MEMBERS)
        for name, pinned_file in v24_pinned.items():
            asset = by_path[f"birdnet/{name}"]
            assert asset["sha256"] == pinned_file.sha256
            assert asset["size_bytes"] == pinned_file.size_bytes
            assert asset["license"] == "CC-BY-NC-SA-4.0"
            assert asset["source_url"] == _PIN5_URL
            assert asset["archive_url"] == _PIN5_URL
            assert asset["archive_sha256"] == _PIN5_SHA256
            assert asset["archive_member"] == _PIN5_MEMBERS[name]

        # 2. BirdNET V2.4 37-language labels (size_bytes omitted / None).
        v24_common = _read_sha256_file(_BIRDNET_DIR / "v24_common_names.sha256")
        assert len(v24_common) == 37
        for name, digest in v24_common.items():
            asset = by_path[f"birdnet/{name}"]
            assert asset["sha256"] == digest
            assert asset.get("size_bytes") is None
            assert asset["license"] == "CC-BY-NC-SA-4.0"
            assert asset.get("archive_url") is None
            assert asset["source_url"] == (
                "https://raw.githubusercontent.com/birdnet-team/BirdNET-Analyzer/"
                f"{birdnet_models.V24_COMMON_NAMES_COMMIT}/birdnet_analyzer/labels/V2.4/{name}"
            )

        # 3. BirdNET+ V3.0 standalone downloads + archive-extracted files (PIN-6).
        v3_downloads = _read_sha256_file(_BIRDNET_DIR / "v3_downloads.sha256")
        v3_unpacked = _read_sha256_file(_BIRDNET_DIR / "v3_unpacked.sha256")
        v3_pinned = {
            f.name: f
            for model in birdnet_models.PINNED.values()
            if model.runtime == "onnx"
            for pinned in model.models
            for f in pinned.files
        }
        for archive_name, expected_sha in _PIN6_ARCHIVES.items():
            assert v3_downloads[archive_name] == expected_sha

        direct_v3 = {k: v for k, v in v3_downloads.items() if k not in _PIN6_ARCHIVES}
        assert len(direct_v3) == 4
        for name, digest in direct_v3.items():
            asset = by_path[f"birdnet/{name}"]
            assert asset["sha256"] == digest == v3_pinned[name].sha256
            assert asset["size_bytes"] == v3_pinned[name].size_bytes
            assert asset["license"] == "Apache-2.0"
            assert asset.get("archive_url") is None
            assert (
                asset["source_url"]
                == f"https://zenodo.org/api/records/24362980/files/{name}/content"
            )

        assert set(v3_unpacked) == set(_PIN6_MEMBERS)
        for name, digest in v3_unpacked.items():
            zip_name, member_path = _PIN6_MEMBERS[name]
            expected_url = f"https://zenodo.org/api/records/24362980/files/{zip_name}/content"
            asset = by_path[f"birdnet/{name}"]
            assert asset["sha256"] == digest == v3_pinned[name].sha256
            assert asset["size_bytes"] == v3_pinned[name].size_bytes
            assert asset["license"] == "Apache-2.0"
            assert asset["source_url"] == expected_url
            assert asset["archive_url"] == expected_url
            assert asset["archive_sha256"] == _PIN6_ARCHIVES[zip_name]
            assert asset["archive_member"] == member_path

        # 4. BSG-BAT v0.21.
        bat_asset = by_path[f"bats/{bats_model.MODEL_FILE}"]
        assert bat_asset["sha256"] == bats_model.MODEL_SHA256
        assert bat_asset["size_bytes"] == bats_model.MODEL_SIZE_BYTES
        assert bat_asset["source_url"] == bats_model.MODEL_SOURCE_URL
        assert bat_asset["license"] == bats_model.MODEL_LICENCE
        assert bat_asset.get("archive_url") is None

        # Exact coverage: zero missing, zero extra.
        expected_paths = (
            {f"birdnet/{n}" for n in v24_pinned}
            | {f"birdnet/{n}" for n in v24_common}
            | {f"birdnet/{n}" for n in direct_v3}
            | {f"birdnet/{n}" for n in v3_unpacked}
            | {f"bats/{bats_model.MODEL_FILE}"}
        )
        assert set(by_path) == expected_paths

    def test_script_does_not_duplicate_pinned_model_hashes(self) -> None:
        source = (_SCRIPTS / "model_assets.py").read_text(encoding="utf-8")
        repo_hashes = {
            bats_model.MODEL_SHA256,
            *_read_sha256_file(_BIRDNET_DIR / "v24_common_names.sha256").values(),
            *_read_sha256_file(_BIRDNET_DIR / "v3_downloads.sha256").values(),
            *_read_sha256_file(_BIRDNET_DIR / "v3_unpacked.sha256").values(),
            *(
                f.sha256
                for model in birdnet_models.PINNED.values()
                for pinned in model.models
                for f in pinned.files
            ),
        }
        duplicated = [digest for digest in sorted(repo_hashes) if digest in source]
        assert duplicated == [], (
            f"model_assets.py must read hashes from single sources, found duplicates: {duplicated}"
        )


@pytest.mark.unit
class TestModelAssetsVerify:
    """``verify`` checks exact sha256 and optional size_bytes and fails fast."""

    def test_verify_passes_and_catches_missing_wrong_size_and_bit_flip(
        self, tmp_path: Path
    ) -> None:
        models_dir = tmp_path / "models"
        direct_bytes = b"direct-weights-payload"
        label_bytes = b"Turdus merula_Amsel\n"

        (models_dir / "bats").mkdir(parents=True)
        (models_dir / "birdnet").mkdir(parents=True)
        direct_file = models_dir / "bats" / "bat.onnx"
        label_file = models_dir / "birdnet" / "labels_de.txt"
        direct_file.write_bytes(direct_bytes)
        label_file.write_bytes(label_bytes)

        manifest_path = _write_manifest(
            tmp_path / "manifest.json",
            [
                {
                    "id": "bat-weights",
                    "path": "bats/bat.onnx",
                    "source_url": "https://example.invalid/bat.onnx",
                    "size_bytes": len(direct_bytes),
                    "sha256": _sha256(direct_bytes),
                    "license": "CC-BY-4.0",
                },
                {
                    "id": "birdnet-label-de",
                    "path": "birdnet/labels_de.txt",
                    "source_url": "https://example.invalid/labels_de.txt",
                    "sha256": _sha256(label_bytes),
                    "license": "CC-BY-NC-SA-4.0",
                },
            ],
        )

        # Clean pass
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 0
        )

        # Bit-flipped file with size_bytes=None fails
        flipped_label = bytearray(label_bytes)
        flipped_label[0] ^= 0x01
        label_file.write_bytes(bytes(flipped_label))
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 1
        )
        label_file.write_bytes(label_bytes)

        # Bit-flipped same-size file with size_bytes pinned fails
        flipped_direct = bytearray(direct_bytes)
        flipped_direct[0] ^= 0x01
        direct_file.write_bytes(bytes(flipped_direct))
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 1
        )

        # Wrong size fails
        direct_file.write_bytes(direct_bytes + b"!")
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 1
        )

        # Missing file fails
        direct_file.unlink()
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 1
        )


@pytest.mark.unit
class TestModelAssetsFetch:
    """``fetch --cache-dir`` populates atomically and refuses tampered or traversal inputs."""

    def test_fetch_from_cache_populates_direct_optional_size_and_exact_archive_member(
        self, tmp_path: Path
    ) -> None:
        cache_dir = tmp_path / "cache"
        models_dir = tmp_path / "models"
        direct_bytes = b"bat-model-bytes-0123456789"
        label_bytes = b"Turdus merula_Amsel\n"
        member_bytes = b"exact-member-onnx-bytes"
        decoy_bytes = b"wrong-decoy-same-basename"

        (cache_dir / "bats").mkdir(parents=True)
        (cache_dir / "bats" / "bat.onnx").write_bytes(direct_bytes)
        (cache_dir / "labels_de.txt").write_bytes(label_bytes)

        archive_path = cache_dir / "BirdNET+_Geomodel_V3.0.5_Global_14K.zip"
        archive_sha = _write_zip(
            archive_path,
            {
                "decoy_dir/model.onnx": decoy_bytes,
                "BirdNET+_Geomodel_V3.0.5_Global_14K/model.onnx": member_bytes,
            },
        )
        archive_url = (
            "https://zenodo.org/api/records/24362980/files/"
            "BirdNET+_Geomodel_V3.0.5_Global_14K.zip/content"
        )
        manifest_path = _write_manifest(
            tmp_path / "manifest.json",
            [
                {
                    "id": "bat-weights",
                    "path": "bats/bat.onnx",
                    "source_url": "https://example.invalid/bat.onnx",
                    "size_bytes": len(direct_bytes),
                    "sha256": _sha256(direct_bytes),
                    "license": "CC-BY-4.0",
                },
                {
                    "id": "birdnet-label-de",
                    "path": "birdnet/labels_de.txt",
                    "source_url": "https://example.invalid/labels_de.txt",
                    "sha256": _sha256(label_bytes),
                    "license": "CC-BY-NC-SA-4.0",
                },
                {
                    "id": "birdnet-geomodel",
                    "path": "birdnet/model.onnx",
                    "source_url": archive_url,
                    "size_bytes": len(member_bytes),
                    "sha256": _sha256(member_bytes),
                    "license": "Apache-2.0",
                    "archive_url": archive_url,
                    "archive_sha256": archive_sha,
                    "archive_member": "BirdNET+_Geomodel_V3.0.5_Global_14K/model.onnx",
                },
            ],
        )

        def _forbid_network(*_args: object, **_kwargs: object) -> Any:
            raise AssertionError("network must not be contacted when cache satisfies fetch")

        with patch("model_assets.urllib.request.urlopen", side_effect=_forbid_network):
            code = model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(manifest_path),
                    "--cache-dir",
                    str(cache_dir),
                    "--repo-root",
                    str(_ROOT),
                ]
            )
            assert code == 0

            # Re-running without cache skips already-verified files without network access.
            assert (
                model_assets.main(
                    [
                        "fetch",
                        "--dir",
                        str(models_dir),
                        "--manifest",
                        str(manifest_path),
                        "--repo-root",
                        str(_ROOT),
                    ]
                )
                == 0
            )

        assert (models_dir / "bats" / "bat.onnx").read_bytes() == direct_bytes
        assert (models_dir / "birdnet" / "labels_de.txt").read_bytes() == label_bytes
        assert (models_dir / "birdnet" / "model.onnx").read_bytes() == member_bytes
        assert (models_dir / "birdnet" / "BirdNET_GLOBAL_6K_V2.4_NOTICE.txt").is_file()
        assert (models_dir / "bats" / "ATTRIBUTION.md").is_file()
        assert (
            model_assets.main(
                ["verify", "--dir", str(models_dir), "--manifest", str(manifest_path)]
            )
            == 0
        )

        # No stray temp or staging files left behind.
        stray = [p for p in models_dir.rglob("*") if p.name.startswith(".")]
        assert stray == []

    def test_fetch_refuses_tampered_archive_without_leaving_partial_files(
        self, tmp_path: Path
    ) -> None:
        cache_dir = tmp_path / "cache"
        models_dir = tmp_path / "models"
        member_bytes = b"valid-member-bytes"
        archive_path = cache_dir / "bundle.zip"
        real_sha = _write_zip(archive_path, {"pkg/model.onnx": member_bytes})
        wrong_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]

        manifest_path = _write_manifest(
            tmp_path / "manifest.json",
            [
                {
                    "id": "tampered-archive-asset",
                    "path": "birdnet/model.onnx",
                    "source_url": "https://example.invalid/bundle.zip",
                    "size_bytes": len(member_bytes),
                    "sha256": _sha256(member_bytes),
                    "license": "Apache-2.0",
                    "archive_url": "https://example.invalid/bundle.zip",
                    "archive_sha256": wrong_sha,
                    "archive_member": "pkg/model.onnx",
                }
            ],
        )

        with patch(
            "model_assets.urllib.request.urlopen",
            side_effect=AssertionError("must not fall back to network on tampered cache"),
        ):
            code = model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(manifest_path),
                    "--cache-dir",
                    str(cache_dir),
                ]
            )
        assert code == 1
        assert not (models_dir / "birdnet" / "model.onnx").exists()
        assert list(models_dir.rglob(".*")) == []

    def test_fetch_refuses_wrong_or_traversal_member_path_without_partial_files(
        self, tmp_path: Path
    ) -> None:
        cache_dir = tmp_path / "cache"
        models_dir = tmp_path / "models"
        member_bytes = b"member-bytes"
        archive_path = cache_dir / "bundle.zip"
        archive_sha = _write_zip(
            archive_path,
            {"other_prefix/model.onnx": member_bytes, "../escape.onnx": member_bytes},
        )

        # 1. Exact path missing even though same basename exists under another directory.
        wrong_member_manifest = _write_manifest(
            tmp_path / "manifest_wrong.json",
            [
                {
                    "id": "wrong-member",
                    "path": "birdnet/model.onnx",
                    "source_url": "https://example.invalid/bundle.zip",
                    "size_bytes": len(member_bytes),
                    "sha256": _sha256(member_bytes),
                    "license": "Apache-2.0",
                    "archive_url": "https://example.invalid/bundle.zip",
                    "archive_sha256": archive_sha,
                    "archive_member": "expected_prefix/model.onnx",
                }
            ],
        )
        assert (
            model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(wrong_member_manifest),
                    "--cache-dir",
                    str(cache_dir),
                ]
            )
            == 1
        )
        assert not (models_dir / "birdnet" / "model.onnx").exists()
        assert list(models_dir.rglob(".*")) == []

        # 2. Traversal archive_member refused before extraction.
        traversal_manifest = _write_manifest(
            tmp_path / "manifest_traversal.json",
            [
                {
                    "id": "traversal-member",
                    "path": "birdnet/model.onnx",
                    "source_url": "https://example.invalid/bundle.zip",
                    "size_bytes": len(member_bytes),
                    "sha256": _sha256(member_bytes),
                    "license": "Apache-2.0",
                    "archive_url": "https://example.invalid/bundle.zip",
                    "archive_sha256": archive_sha,
                    "archive_member": "../escape.onnx",
                }
            ],
        )
        assert (
            model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(traversal_manifest),
                    "--cache-dir",
                    str(cache_dir),
                ]
            )
            == 1
        )
        assert not (models_dir / "birdnet" / "model.onnx").exists()
        assert list(models_dir.rglob(".*")) == []

    def test_fetch_refuses_tampered_direct_cached_file_without_partial_files(
        self, tmp_path: Path
    ) -> None:
        cache_dir = tmp_path / "cache"
        models_dir = tmp_path / "models"
        good_bytes = b"expected-weights"
        bad_bytes = b"tampered-weights"
        cache_dir.mkdir(parents=True)
        (cache_dir / "bat.onnx").write_bytes(bad_bytes)

        manifest_path = _write_manifest(
            tmp_path / "manifest.json",
            [
                {
                    "id": "bat-weights",
                    "path": "bats/bat.onnx",
                    "source_url": "https://example.invalid/bat.onnx",
                    "size_bytes": len(good_bytes),
                    "sha256": _sha256(good_bytes),
                    "license": "CC-BY-4.0",
                }
            ],
        )
        with patch(
            "model_assets.urllib.request.urlopen",
            side_effect=AssertionError("must not hit network on tampered cache"),
        ):
            code = model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(manifest_path),
                    "--cache-dir",
                    str(cache_dir),
                ]
            )
        assert code == 1
        assert not (models_dir / "bats" / "bat.onnx").exists()
        assert list(models_dir.rglob(".*")) == []

    def test_fetch_and_verify_support_asset_id_filtering(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--asset-id`` fetches and verifies only the named asset(s) and rejects unknown IDs."""
        cache_dir = tmp_path / "cache"
        models_dir = tmp_path / "models"
        bat_bytes = b"bsg-bat-onnx-bytes"
        bird_bytes = b"birdnet-onnx-bytes"
        cache_dir.mkdir(parents=True)
        (cache_dir / "bat.onnx").write_bytes(bat_bytes)
        (cache_dir / "bird.onnx").write_bytes(bird_bytes)

        manifest_path = _write_manifest(
            tmp_path / "manifest.json",
            [
                {
                    "id": "bats-bsg-bat-0.21-weights",
                    "path": "bats/bat.onnx",
                    "source_url": "https://example.invalid/bat.onnx",
                    "size_bytes": len(bat_bytes),
                    "sha256": _sha256(bat_bytes),
                    "license": "CC-BY-4.0",
                },
                {
                    "id": "birdnet-extra",
                    "path": "birdnet/bird.onnx",
                    "source_url": "https://example.invalid/bird.onnx",
                    "size_bytes": len(bird_bytes),
                    "sha256": _sha256(bird_bytes),
                    "license": "MIT",
                },
            ],
        )

        code = model_assets.main(
            [
                "fetch",
                "--dir",
                str(models_dir),
                "--manifest",
                str(manifest_path),
                "--cache-dir",
                str(cache_dir),
                "--asset-id",
                "bats-bsg-bat-0.21-weights",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["total"] == 1
        assert payload["fetched"] == 1
        assert (models_dir / "bats" / "bat.onnx").read_bytes() == bat_bytes
        assert not (models_dir / "birdnet" / "bird.onnx").exists()

        # Verify succeeds when filtered to the fetched asset, and fails on an unknown asset ID.
        assert (
            model_assets.main(
                [
                    "verify",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(manifest_path),
                    "--asset-id",
                    "bats-bsg-bat-0.21-weights",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["verified"] == 1

        assert (
            model_assets.main(
                [
                    "fetch",
                    "--dir",
                    str(models_dir),
                    "--manifest",
                    str(manifest_path),
                    "--asset-id",
                    "no-such-asset",
                ]
            )
            == 1
        )
        err = json.loads(capsys.readouterr().err)
        assert "no-such-asset" in err["error"]
