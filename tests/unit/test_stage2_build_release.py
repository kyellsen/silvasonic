"""Unit tests for Stage 2 release bundling in ``scripts/build_release.py``.

Covers WP-s2-11 / s11a (S11-1, R1, Decision D-A, A1-A5):
- Stage 1 default build stays byte-identical to the pre-Stage-2 baseline (A1, F2).
- Stage 2 (``--stage 2``) packs ``bin/silvasonic-recorder``, ``python/``, ``venv/``,
  ``web/``, ``share/openapi.yaml``, ``share/config/``, ``deploy/native/**`` (both
  Stage 1 and ``stage2/`` host files), ``release.env``, and ``manifest.json``
  conforming to ``contracts/release-manifest/schema.json`` (v1.1.0) with exact
  ``min_schema_version``, populated ``models``, and all 5 station contracts (S11-1, A2).
- Decision D-A: Stage 2 manifests contain at least one ``python_env`` artefact;
  Stage 1 manifests contain none.
- Bytecode packing & proof on the unpacked tarball: ``__pycache__/*.pyc`` inside
  ``python/`` and ``venv/`` are packed and recorded in ``manifest.json``, skipped
  outside them, and verified on the unpacked tarball rather than the source tree,
  refusing when any required module would compile from source (A3, A4).
- Deterministic builds from identical inputs yield identical tarball digests (A4).
- Missing required artefacts, escaping/dangling symlinks, migration gaps, and
  invalid filenames are refused without publishing a tarball.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402
import build_venv  # noqa: E402
import fetch_release  # noqa: E402
import model_assets  # noqa: E402

_MANIFEST_SCHEMA = json.loads(
    (_ROOT / "contracts" / "release-manifest" / "schema.json").read_text(encoding="utf-8")
)

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_BUILT_AT = "2026-12-12T12:00:00Z"

#: Exact Stage 1 baseline tar stream SHA-256 captured before Stage 2 changes on
#: ``_make_stage1_baseline_repo`` (including ``deploy/native/stage2/`` on disk).
_STAGE1_BASELINE_TAR_SHA256 = "9a3a6f950d4c747f9ba147b9df1c9280622957029c8bfc6c861efd5f3d087d84"
_STAGE1_BASELINE_MEMBERS: list[tuple[str, int, int]] = [
    ("bin/silvasonic-recorder", 0o755, 30),
    ("deploy/native/README.md", 0o644, 16),
    ("deploy/native/accept_recorder.py", 0o755, 44),
    ("deploy/native/install.py", 0o755, 36),
    ("deploy/native/ram_dropin.py", 0o755, 39),
    ("deploy/native/stage2/caddy/Caddyfile", 0o644, 7),
    ("deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf", 0o644, 10),
    ("deploy/native/stage2/journald/50-silvasonic.conf", 0o644, 10),
    ("deploy/native/stage2/systemd/silvasonic-api.service", 0o644, 23),
    ("deploy/native/stage2/systemd/silvasonic.target", 0o644, 26),
    ("deploy/native/systemd/silvasonic-capture.slice", 0o644, 23),
    ("deploy/native/systemd/silvasonic-recorder@.service", 0o644, 28),
    ("deploy/native/systemd/silvasonic.slice", 0o644, 25),
    ("deploy/native/sysusers/silvasonic.conf", 0o644, 84),
    ("deploy/native/tmpfiles/silvasonic.conf", 0o644, 47),
    ("deploy/native/udev/90-silvasonic-recorder.rules", 0o644, 19),
    ("manifest.json", 0o644, 4034),
]

_STAGE2_SYSTEMD_UNITS: tuple[str, ...] = (
    "silvasonic.target",
    "silvasonic-memory-class.service",
    "silvasonic-database-recover.service",
    "silvasonic-database-migrate.service",
    "silvasonic-controller.service",
    "silvasonic-processor.service",
    "silvasonic-api.service",
    "silvasonic-birdnet.service",
    "silvasonic-bats.service",
    "silvasonic-fleet-agent.service",
    "silvasonic-network-helper.service",
)


def _decompress_tar_zst(tarball: Path) -> bytes:
    """Decompress a ``.tar.zst`` file to raw tar bytes using stdlib or ``zstd``."""
    try:
        from compression import zstd as stdlib_zstd

        return stdlib_zstd.decompress(tarball.read_bytes())
    except ImportError:
        zstd_bin = shutil.which("zstd")
        assert zstd_bin is not None, "zstd CLI required on Python <3.14"
        proc = subprocess.run(
            [zstd_bin, "-dc", str(tarball)],
            capture_output=True,
            check=True,
        )
        return proc.stdout


def _make_stage1_baseline_repo(base: Path) -> tuple[Path, Path]:
    """Build the exact deterministic fixture repo used to verify Stage 1 byte identity (A1)."""
    repo = base / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "silvasonic"\nversion = "0.13.0"\n',
        encoding="utf-8",
    )
    for name in (
        "fleet-report",
        "recorder-config",
        "release-manifest",
        "segment-journal",
        "service-status",
    ):
        cdir = repo / "contracts" / name
        cdir.mkdir(parents=True)
        ver = "1.1.0" if name == "release-manifest" else "1.0.0"
        (cdir / "schema.json").write_text(
            json.dumps({"x-contract-name": name, "x-contract-version": ver}),
            encoding="utf-8",
        )

    native = repo / "deploy" / "native"
    native.mkdir(parents=True)
    for script in ("install.py", "accept_recorder.py", "ram_dropin.py"):
        p = native / script
        p.write_text(f"#!/usr/bin/env python3\n# {script}\n", encoding="utf-8")
        p.chmod(0o755)
    (native / "README.md").write_text("# Native Deploy\n", encoding="utf-8")
    (native / "systemd").mkdir()
    (native / "systemd" / "silvasonic-recorder@.service").write_text(
        "[Unit]\nDescription=Recorder\n", encoding="utf-8"
    )
    (native / "systemd" / "silvasonic-capture.slice").write_text(
        "[Slice]\nCPUWeight=1000\n", encoding="utf-8"
    )
    (native / "systemd" / "silvasonic.slice").write_text(
        "[Slice]\nMemoryHigh=2560M\n", encoding="utf-8"
    )
    (native / "udev").mkdir()
    (native / "udev" / "90-silvasonic-recorder.rules").write_text(
        'SUBSYSTEM=="sound"\n', encoding="utf-8"
    )
    (native / "tmpfiles").mkdir()
    (native / "tmpfiles" / "silvasonic.conf").write_text(
        "d /run/silvasonic 0755 silvasonic silvasonic -\n", encoding="utf-8"
    )
    (native / "sysusers").mkdir()
    (native / "sysusers" / "silvasonic.conf").write_text(
        'u silvasonic 450 "Silvasonic Station Service" /var/lib/silvasonic /usr/sbin/nologin\n',
        encoding="utf-8",
    )
    (native / "stage2" / "systemd").mkdir(parents=True)
    (native / "stage2" / "systemd" / "silvasonic.target").write_text(
        "[Unit]\nDescription=Target\n", encoding="utf-8"
    )
    (native / "stage2" / "systemd" / "silvasonic-api.service").write_text(
        "[Unit]\nDescription=API\n", encoding="utf-8"
    )
    (native / "stage2" / "caddy" / "caddy.service.d").mkdir(parents=True)
    (native / "stage2" / "caddy" / "Caddyfile").write_text(":80 {}\n", encoding="utf-8")
    (native / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf").write_text(
        "[Service]\n", encoding="utf-8"
    )
    (native / "stage2" / "journald").mkdir(parents=True)
    (native / "stage2" / "journald" / "50-silvasonic.conf").write_text(
        "[Journal]\n", encoding="utf-8"
    )

    binary = base / "silvasonic-recorder"
    binary.write_bytes(b"\x7fELFfake-recorder-binary-bytes")
    binary.chmod(0o755)
    return repo, binary


def _make_stage2_fixture(
    base: Path,
    *,
    compile_bytecode: bool = True,
    with_uncompiled_mod: bool = False,
    migration_count: int = 5,
    copy_model_pins: bool = True,
) -> dict[str, Path]:
    """Create a complete synthetic Stage 2 fixture repository, venv, python, web, and binary."""
    repo = base / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "silvasonic"\nversion = "0.13.0"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text("3.14\n", encoding="utf-8")

    # All 6 contracts
    for name in (
        "fleet-report",
        "migration-journal",
        "recorder-config",
        "release-manifest",
        "segment-journal",
        "service-status",
    ):
        cdir = repo / "contracts" / name
        cdir.mkdir(parents=True)
        ver = "1.1.0" if name == "release-manifest" else "1.0.0"
        (cdir / "schema.json").write_text(
            json.dumps({"x-contract-name": name, "x-contract-version": ver}),
            encoding="utf-8",
        )

    # Migrations
    mig_dir = repo / "packages" / "core" / "src" / "silvasonic" / "core" / "database" / "migrations"
    mig_dir.mkdir(parents=True)
    for idx in range(1, migration_count + 1):
        (mig_dir / f"{idx:04d}_step_{idx}.sql").write_text(
            f"CREATE TABLE t{idx} (id INTEGER PRIMARY KEY);\n",
            encoding="utf-8",
        )

    # Copy real BirdNET checksum pin files so model_assets.export_manifest_dicts(repo) works
    if copy_model_pins:
        src_birdnet = _ROOT / "services" / "birdnet" / "src" / "silvasonic" / "birdnet"
        dst_birdnet = repo / "services" / "birdnet" / "src" / "silvasonic" / "birdnet"
        dst_birdnet.mkdir(parents=True)
        for pin_name in (
            "v24_common_names.sha256",
            "v3_downloads.sha256",
            "v3_unpacked.sha256",
        ):
            shutil.copy2(src_birdnet / pin_name, dst_birdnet / pin_name)

    # OpenAPI + config
    (repo / "docs" / "api").mkdir(parents=True)
    (repo / "docs" / "api" / "openapi.yaml").write_text(
        "openapi: 3.1.0\ninfo:\n  title: Silvasonic Station API\n  version: 0.13.0\n",
        encoding="utf-8",
    )
    (repo / "config" / "profiles").mkdir(parents=True)
    (repo / "config" / "defaults.yml").write_text("station:\n  name: test\n", encoding="utf-8")
    (repo / "config" / "profiles" / ".gitkeep").write_text("", encoding="utf-8")
    (repo / "config" / "profiles" / "generic_usb.yml").write_text(
        "slug: generic_usb\n", encoding="utf-8"
    )
    (repo / "config" / "profiles" / "ultramic_384_evo.yml").write_text(
        "slug: ultramic_384_evo\n", encoding="utf-8"
    )

    # Static SvelteKit web/build
    web_dir = repo / "web" / "build"
    (web_dir / "_app" / "immutable").mkdir(parents=True)
    (web_dir / "index.html").write_text("<!doctype html><html></html>\n", encoding="utf-8")
    (web_dir / "_app" / "immutable" / "app.js").write_text("console.log('ok');\n", encoding="utf-8")

    # Stage 1 + Stage 2 deploy/native/**
    native = repo / "deploy" / "native"
    native.mkdir(parents=True)
    for script in ("install.py", "accept_recorder.py"):
        p = native / script
        p.write_text(f"#!/usr/bin/env python3\n# {script}\n", encoding="utf-8")
        p.chmod(0o755)
    (native / "README.md").write_text("# Native Deploy\n", encoding="utf-8")

    (native / "systemd").mkdir()
    (native / "systemd" / "silvasonic-recorder@.service").write_text(
        "[Unit]\nDescription=Recorder\n", encoding="utf-8"
    )
    (native / "systemd" / "silvasonic-capture.slice").write_text(
        "[Slice]\nCPUWeight=1000\n", encoding="utf-8"
    )
    (native / "systemd" / "silvasonic.slice").write_text(
        "[Slice]\nMemoryHigh=2560M\n", encoding="utf-8"
    )
    (native / "udev").mkdir()
    (native / "udev" / "90-silvasonic-recorder.rules").write_text(
        'SUBSYSTEM=="sound"\n', encoding="utf-8"
    )
    (native / "tmpfiles").mkdir()
    (native / "tmpfiles" / "silvasonic.conf").write_text(
        "d /run/silvasonic 0755 silvasonic silvasonic -\n", encoding="utf-8"
    )
    (native / "sysusers").mkdir()
    (native / "sysusers" / "silvasonic.conf").write_text(
        'u silvasonic 450 "Silvasonic Station Service" /var/lib/silvasonic /usr/sbin/nologin\n',
        encoding="utf-8",
    )

    (native / "stage2" / "systemd").mkdir(parents=True)
    for unit_name in _STAGE2_SYSTEMD_UNITS:
        (native / "stage2" / "systemd" / unit_name).write_text(
            f"[Unit]\nDescription={unit_name}\n", encoding="utf-8"
        )
    (native / "stage2" / "caddy" / "caddy.service.d").mkdir(parents=True)
    (native / "stage2" / "caddy" / "Caddyfile").write_text(":80 {}\n", encoding="utf-8")
    (native / "stage2" / "caddy" / "caddy.service.d" / "silvasonic.conf").write_text(
        "[Service]\nEnvironmentFile=-/etc/silvasonic/gateway.env\n", encoding="utf-8"
    )
    (native / "stage2" / "journald").mkdir(parents=True)
    (native / "stage2" / "journald" / "50-silvasonic.conf").write_text(
        "[Journal]\nSystemMaxUse=200M\n", encoding="utf-8"
    )

    # Synthetic python/ + venv/ release environment
    env_root = base / "built-env" / f"0.13.0+{_COMMIT[:8]}"
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    python_dir = env_root / "python"
    venv_dir = env_root / "venv"
    py_bin = python_dir / "bin"
    stdlib_dir = python_dir / "lib" / py_ver
    venv_bin = venv_dir / "bin"
    site_packages = venv_dir / "lib" / py_ver / "site-packages"
    py_bin.mkdir(parents=True)
    stdlib_dir.mkdir(parents=True)
    venv_bin.mkdir(parents=True)
    site_packages.mkdir(parents=True)

    py_exe = py_bin / py_ver
    py_exe.write_text("#!/bin/sh\necho fake-python\n", encoding="utf-8")
    py_exe.chmod(0o755)
    (py_bin / "python3").symlink_to(py_ver)
    (venv_bin / "python").symlink_to(py_exe)
    (venv_bin / "python3").symlink_to("python")
    uvicorn_script = venv_bin / "uvicorn"
    uvicorn_script.write_text(
        f"#!/opt/silvasonic/releases/0.13.0+{_COMMIT[:8]}/venv/bin/python\nprint('ok')\n",
        encoding="utf-8",
    )
    uvicorn_script.chmod(0o755)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = /opt/silvasonic/releases/0.13.0+{_COMMIT[:8]}/python/bin\n"
        "include-system-site-packages = false\n",
        encoding="utf-8",
    )

    (stdlib_dir / "synth_stdlib_mod.py").write_text("STDLIB_READY = True\n", encoding="utf-8")
    pkg = site_packages / "synth_station"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import core\n", encoding="utf-8")
    (pkg / "core.py").write_text("VERSION = '0.13.0'\n", encoding="utf-8")

    if with_uncompiled_mod:
        bad_pkg = site_packages / "uncompiled_worker"
        bad_pkg.mkdir()
        (bad_pkg / "__init__.py").write_text("BROKEN = True\n", encoding="utf-8")

    if compile_bytecode:
        to_compile = [
            stdlib_dir / "synth_stdlib_mod.py",
            pkg / "__init__.py",
            pkg / "core.py",
        ]
        for src in to_compile:
            py_compile.compile(
                str(src),
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )

    binary = base / "silvasonic-recorder"
    binary.write_bytes(b"\x7fELFfake-recorder-binary-bytes")
    binary.chmod(0o755)
    helper_binary = base / "silvasonic-network-helper"
    helper_binary.write_bytes(b"\x7fELFfake-network-helper-binary-bytes")
    helper_binary.chmod(0o755)

    return {
        "repo": repo,
        "binary": binary,
        "network_helper_binary": helper_binary,
        "python_dir": python_dir,
        "venv_dir": venv_dir,
        "web_dir": web_dir,
        "env_root": env_root,
        "site_packages": site_packages,
        "stdlib_dir": stdlib_dir,
    }


@pytest.mark.unit
class TestStage1DefaultByteIdentity:
    """A1 / F2 / D-A: default Stage 1 build stays byte-identical to pre-Stage-2 behaviour."""

    def test_default_build_is_byte_identical_to_pre_stage2_baseline(self, tmp_path: Path) -> None:
        repo, binary = _make_stage1_baseline_repo(tmp_path)

        res_default = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="arm64",
            commit=_COMMIT,
            output_dir=tmp_path / "out-default",
            built_at=_BUILT_AT,
        )
        res_explicit = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="arm64",
            commit=_COMMIT,
            output_dir=tmp_path / "out-stage1",
            built_at=_BUILT_AT,
            stage=1,
        )

        raw_default = _decompress_tar_zst(res_default.tarball_path)
        raw_explicit = _decompress_tar_zst(res_explicit.tarball_path)
        assert raw_default == raw_explicit
        assert res_default.tarball_sha256 == res_explicit.tarball_sha256
        assert hashlib.sha256(raw_default).hexdigest() == _STAGE1_BASELINE_TAR_SHA256

        with tarfile.open(fileobj=io.BytesIO(raw_default), mode="r:") as tf:
            members = [(m.name, m.mode, m.size) for m in tf.getmembers()]
            assert members == _STAGE1_BASELINE_MEMBERS
            manifest_fh = tf.extractfile("manifest.json")
            assert manifest_fh is not None
            manifest = json.loads(manifest_fh.read().decode("utf-8"))

        assert build_release.is_stage2_manifest(manifest) is False
        assert "min_schema_version" not in manifest
        assert "models" not in manifest
        assert not any(a["kind"] == "python_env" for a in manifest["artifacts"])
        assert set(manifest["contracts"]) == set(build_release.STAGE1_CONTRACTS)

    def test_cli_defaults_to_stage1_and_rejects_stage2_flags_without_stage2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parser = build_release.build_parser()
        assert parser.parse_args([]).stage == 1

        code = build_release.main(
            [
                "--output-dir",
                str(tmp_path / "out"),
                "--web-dir",
                str(tmp_path / "web"),
            ]
        )
        assert code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert "--stage 2" in payload["error"]

    def test_l2_required_files_none_skips_required_file_check(self, tmp_path: Path) -> None:
        """Review-1 L2: explicit ``required_files=None`` skips required-file enforcement."""
        repo, binary = _make_stage1_baseline_repo(tmp_path)
        (repo / "deploy" / "native" / "systemd" / "silvasonic-recorder@.service").unlink()

        res = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="arm64",
            commit=_COMMIT,
            output_dir=tmp_path / "out-none",
            built_at=_BUILT_AT,
            required_files=None,
        )
        assert res.tarball_path.is_file()

        # Omitting required_files still enforces REQUIRED_NATIVE_FILES on Stage 1.
        with pytest.raises(
            build_release.ReleaseBuildError,
            match=r"silvasonic-recorder@\.service",
        ):
            build_release.package_release(
                repo_root=repo,
                binary_path=binary,
                arch="arm64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-default",
                built_at=_BUILT_AT,
            )


@pytest.mark.unit
class TestStage2ReleasePackaging:
    """S11-1 / R1 / D-A / A2 / A4: full Stage 2 tarball layout, manifest v1.1.0 & determinism."""

    def test_packs_full_stage2_bundle_valid_against_v1_1_0_schema(self, tmp_path: Path) -> None:
        fx = _make_stage2_fixture(tmp_path)
        out_dir = tmp_path / "out"

        result = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="arm64",
            commit=_COMMIT,
            output_dir=out_dir,
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=("synth_station", "synth_station.core", "synth_stdlib_mod"),
            bytecode_python_executable=Path(sys.executable),
        )

        assert result.stage == 2
        assert result.release_id == f"0.13.0+{_COMMIT[:8]}"
        assert result.min_schema_version == 5
        assert result.model_count == len(model_assets.export_manifest_dicts(_ROOT))
        assert (
            result.tarball_path == out_dir / f"silvasonic-0.13.0+{_COMMIT[:8]}-linux-arm64.tar.zst"
        )
        assert result.tarball_path.is_file()

        # fetch_release.py must also accept the Stage 2 tarball cleanly (all regular members).
        verified = fetch_release.verify_tarball_manifest(
            result.tarball_path,
            expected_commit=_COMMIT,
            expected_arch="arm64",
        )
        assert verified["release_id"] == result.release_id

        raw_tar = _decompress_tar_zst(result.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            assert names == sorted(names)
            assert all(m.isfile() for m in members)
            assert all(m.uid == 0 and m.gid == 0 and m.uname == "root" for m in members)

            # Required Stage 2 payload paths
            for expected_member in (
                "manifest.json",
                "release.env",
                "bin/silvasonic-recorder",
                "bin/silvasonic-network-helper",
                "python/bin/python3",
                "venv/bin/python",
                "venv/bin/uvicorn",
                "venv/pyvenv.cfg",
                "web/index.html",
                "web/_app/immutable/app.js",
                "share/openapi.yaml",
                "share/config/defaults.yml",
                "share/config/profiles/generic_usb.yml",
                "share/config/profiles/ultramic_384_evo.yml",
                "deploy/native/install.py",
                "deploy/native/accept_recorder.py",
                "deploy/native/systemd/silvasonic-recorder@.service",
                "deploy/native/systemd/silvasonic-capture.slice",
                "deploy/native/systemd/silvasonic.slice",
                "deploy/native/udev/90-silvasonic-recorder.rules",
                "deploy/native/tmpfiles/silvasonic.conf",
                "deploy/native/sysusers/silvasonic.conf",
                "deploy/native/stage2/caddy/Caddyfile",
                "deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf",
                "deploy/native/stage2/journald/50-silvasonic.conf",
                *(f"deploy/native/stage2/systemd/{unit}" for unit in _STAGE2_SYSTEMD_UNITS),
            ):
                assert expected_member in names, f"missing {expected_member} in Stage 2 tarball"

            # Dotfile .gitkeep under config/profiles must be excluded.
            assert "share/config/profiles/.gitkeep" not in names

            # release.env exact content
            rel_env_fh = tf.extractfile("release.env")
            assert rel_env_fh is not None
            assert (
                rel_env_fh.read().decode("utf-8")
                == f"SILVASONIC_RELEASE_VERSION=0.13.0+{_COMMIT[:8]}\n"
            )

            # Validate manifest.json against schema v1.1.0 and Pydantic ReleaseManifest
            manifest_fh = tf.extractfile("manifest.json")
            assert manifest_fh is not None
            manifest = json.loads(manifest_fh.read().decode("utf-8"))
            jsonschema.validate(instance=manifest, schema=_MANIFEST_SCHEMA)
            parsed = ReleaseManifest.model_validate(manifest)

            assert build_release.is_stage2_manifest(manifest) is True
            assert parsed.min_schema_version == 5
            assert set(parsed.contracts) == {
                "fleet-report",
                "migration-journal",
                "recorder-config",
                "release-manifest",
                "segment-journal",
                "service-status",
            }
            assert len(parsed.models) == result.model_count
            assert any(m.archive_url is not None for m in parsed.models)
            assert any(m.archive_url is None and m.size_bytes is None for m in parsed.models)
            assert any(m.archive_url is None and m.size_bytes is not None for m in parsed.models)

            by_path = {a["path"]: a for a in manifest["artifacts"]}
            assert "manifest.json" not in by_path
            assert [a["path"] for a in manifest["artifacts"]] == sorted(by_path)
            assert by_path["bin/silvasonic-recorder"]["kind"] == "binary"
            assert by_path["bin/silvasonic-recorder"]["executable"] is True
            assert by_path["bin/silvasonic-network-helper"]["kind"] == "binary"
            assert by_path["bin/silvasonic-network-helper"]["executable"] is True
            assert by_path["venv/bin/python"]["kind"] == "python_env"
            assert by_path["venv/bin/python"]["executable"] is True
            assert by_path["python/bin/python3"]["kind"] == "python_env"
            assert by_path["web/index.html"]["kind"] == "web_bundle"
            assert by_path["web/index.html"]["executable"] is False
            assert by_path["share/openapi.yaml"]["kind"] == "contract"
            assert by_path["share/config/defaults.yml"]["kind"] == "config"
            assert by_path["share/config/profiles/generic_usb.yml"]["kind"] == "config"
            assert by_path["release.env"]["kind"] == "config"
            assert (
                by_path["deploy/native/stage2/systemd/silvasonic-api.service"]["kind"]
                == "systemd_unit"
            )
            assert (
                by_path["deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf"]["kind"]
                == "systemd_unit"
            )
            assert by_path["deploy/native/stage2/caddy/Caddyfile"]["kind"] == "config"
            assert by_path["deploy/native/sysusers/silvasonic.conf"]["kind"] == "config"
            assert by_path["deploy/native/stage2/journald/50-silvasonic.conf"]["kind"] == "config"
            assert (
                by_path["deploy/native/stage2/systemd/silvasonic-memory-class.service"]["kind"]
                == "systemd_unit"
            )
            assert "deploy/native/ram_dropin.py" not in by_path

            # Every packed .pyc in python/ and venv/ is listed in manifest with exact size + sha256.
            pyc_members = [n for n in names if n.endswith(".pyc")]
            assert len(pyc_members) == 3, pyc_members
            for pyc_name in pyc_members:
                assert pyc_name in by_path
                assert by_path[pyc_name]["kind"] == "python_env"
                assert by_path[pyc_name]["executable"] is False

            # Every manifest artifact matches its tar member's exact length and SHA-256.
            for path, entry in by_path.items():
                extracted = tf.extractfile(path)
                assert extracted is not None
                data = extracted.read()
                assert len(data) == entry["size_bytes"]
                assert hashlib.sha256(data).hexdigest() == entry["sha256"]

    def test_min_schema_version_matches_repo_migrations_and_refuses_gaps(
        self, tmp_path: Path
    ) -> None:
        assert build_release.read_min_schema_version(_ROOT) == SCHEMA_VERSION

        # Missing migrations directory
        with pytest.raises(build_release.ReleaseBuildError, match="migrations"):
            build_release.read_min_schema_version(tmp_path / "empty-repo")

        # Gap in numbering (0001 and 0003)
        gap_repo = tmp_path / "gap-repo"
        mig_dir = (
            gap_repo
            / "packages"
            / "core"
            / "src"
            / "silvasonic"
            / "core"
            / "database"
            / "migrations"
        )
        mig_dir.mkdir(parents=True)
        (mig_dir / "0001_init.sql").write_text("CREATE TABLE a (id INT);\n", encoding="utf-8")
        (mig_dir / "0003_skip.sql").write_text("CREATE TABLE c (id INT);\n", encoding="utf-8")
        with pytest.raises(build_release.ReleaseBuildError, match=r"gaps|numbered"):
            build_release.read_min_schema_version(gap_repo)

    def test_stage2_deterministic_builds_produce_identical_tarball_digest(
        self, tmp_path: Path
    ) -> None:
        fx = _make_stage2_fixture(tmp_path)
        mods = ("synth_station", "synth_station.core", "synth_stdlib_mod")

        res1 = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="amd64",
            commit=_COMMIT,
            output_dir=tmp_path / "out1",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=mods,
            bytecode_python_executable=Path(sys.executable),
        )
        res2 = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="amd64",
            commit=_COMMIT,
            output_dir=tmp_path / "out2",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=mods,
            bytecode_python_executable=Path(sys.executable),
        )

        assert res1.tarball_sha256 == res2.tarball_sha256
        assert res1.tarball_path.read_bytes() == res2.tarball_path.read_bytes()
        assert _decompress_tar_zst(res1.tarball_path) == _decompress_tar_zst(res2.tarball_path)

    def test_stage2_handles_in_tree_symlinks_and_refuses_escaping_or_dangling(
        self, tmp_path: Path
    ) -> None:
        fx = _make_stage2_fixture(tmp_path)
        # In-tree directory symlink (e.g., Fedora venv/lib64 -> lib) is skipped without duplicating.
        (fx["venv_dir"] / "lib64").symlink_to("lib")
        mods = ("synth_station", "synth_station.core", "synth_stdlib_mod")

        res = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="amd64",
            commit=_COMMIT,
            output_dir=tmp_path / "out-ok",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=mods,
            bytecode_python_executable=Path(sys.executable),
        )
        raw_tar = _decompress_tar_zst(res.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            names = [m.name for m in tf.getmembers()]
            assert not any(n.startswith("venv/lib64/") for n in names)
            assert "venv/bin/python" in names
            assert "python/bin/python3" in names

        # Dangling file symlink is refused.
        dangling = fx["python_dir"] / "bin" / "broken-link"
        dangling.symlink_to("does-not-exist")
        with pytest.raises(build_release.ReleaseBuildError, match="dangling symlink"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-dangling",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )
        dangling.unlink()

        # Escaping symlink outside python/ and venv/ is refused.
        outside = tmp_path / "outside-secret.txt"
        outside.write_text("secret\n", encoding="utf-8")
        escape_link = fx["venv_dir"] / "bin" / "escape"
        escape_link.symlink_to(outside)
        with pytest.raises(build_release.ReleaseBuildError, match="escapes"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-escape",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )


@pytest.mark.unit
class TestStage2BytecodePackingAndUnpackedVerification:
    """A3 / F3 / A4 / A5: bytecode is packed in python/ & venv/ and verified on unpacked tarball."""

    def test_packs_pycache_inside_python_and_venv_but_skips_outside(self, tmp_path: Path) -> None:
        fx = _make_stage2_fixture(tmp_path)
        # Drop stray __pycache__ / .pyc outside python/ and venv/ -> must still be skipped!
        native_cache = fx["repo"] / "deploy" / "native" / "__pycache__"
        native_cache.mkdir()
        (native_cache / "install.cpython-314.pyc").write_bytes(b"stray")
        (fx["repo"] / "deploy" / "native" / "stray.pyc").write_bytes(b"stray")
        web_cache = fx["web_dir"] / "__pycache__"
        web_cache.mkdir()
        (web_cache / "junk.cpython-314.pyc").write_bytes(b"stray")

        res = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="amd64",
            commit=_COMMIT,
            output_dir=tmp_path / "out",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=("synth_station", "synth_station.core", "synth_stdlib_mod"),
            bytecode_python_executable=Path(sys.executable),
        )

        raw_tar = _decompress_tar_zst(res.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            names = [m.name for m in tf.getmembers()]

        assert any(n.startswith("python/") and "__pycache__/" in n for n in names)
        assert any(n.startswith("venv/") and "__pycache__/" in n for n in names)
        assert not any(
            n.startswith("deploy/") and ("__pycache__" in n or n.endswith(".pyc")) for n in names
        )
        assert not any(
            n.startswith("web/") and ("__pycache__" in n or n.endswith(".pyc")) for n in names
        )

    def test_refuses_when_required_module_missing_pyc_and_names_module(
        self, tmp_path: Path
    ) -> None:
        fx = _make_stage2_fixture(tmp_path, compile_bytecode=True, with_uncompiled_mod=True)
        out_dir = tmp_path / "out"

        with pytest.raises(build_release.ReleaseBuildError) as exc_info:
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=out_dir,
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=(
                    "synth_station",
                    "synth_station.core",
                    "uncompiled_worker",
                ),
                bytecode_python_executable=Path(sys.executable),
            )

        msg = str(exc_info.value)
        assert "uncompiled_worker" in msg
        assert re.search(r"\bsynth_station\b", msg) is None
        assert not out_dir.exists() or list(out_dir.iterdir()) == []

    def test_refuses_stale_and_timestamp_pyc_in_unpacked_tarball(self, tmp_path: Path) -> None:
        fx = _make_stage2_fixture(tmp_path)
        mods = ("synth_station", "synth_station.core", "synth_stdlib_mod")

        # Case 1: source modified after unchecked-hash compile -> stale .pyc refused
        core_py = fx["site_packages"] / "synth_station" / "core.py"
        core_py.write_text("VERSION = '0.13.1'\n", encoding="utf-8")
        with pytest.raises(build_release.ReleaseBuildError, match=r"synth_station\.core"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-stale",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # Case 2: timestamp-mode .pyc instead of unchecked-hash -> refused
        py_compile.compile(
            str(core_py),
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        with pytest.raises(build_release.ReleaseBuildError, match=r"synth_station\.core"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-ts",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

    def test_bytecode_proof_runs_on_unpacked_tarball_not_source_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _make_stage2_fixture(tmp_path)
        mods = ("synth_station", "synth_station.core", "synth_stdlib_mod")
        observed_dirs: list[Path] = []
        observed_had_manifest: list[bool] = []
        real_verify = build_venv.verify_release_bytecode

        def _spy_verify(**kwargs: Any) -> dict[str, Any]:
            rel_dir = Path(kwargs["release_dir"]).resolve()
            observed_dirs.append(rel_dir)
            observed_had_manifest.append((rel_dir / "manifest.json").is_file())
            return real_verify(**kwargs)

        monkeypatch.setattr(build_venv, "verify_release_bytecode", _spy_verify)
        res = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch="amd64",
            commit=_COMMIT,
            output_dir=tmp_path / "out",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=fx["python_dir"],
            venv_dir=fx["venv_dir"],
            web_dir=fx["web_dir"],
            bytecode_required_modules=mods,
            bytecode_python_executable=Path(sys.executable),
        )

        assert len(observed_dirs) == 1
        assert observed_dirs[0] != fx["env_root"].resolve()
        assert observed_dirs[0] != fx["python_dir"].resolve()
        assert observed_dirs[0] != fx["venv_dir"].resolve()
        assert observed_had_manifest == [True]

        # Build a tampered copy of the tarball missing one .pyc while source tree remains intact.
        raw_tar = _decompress_tar_zst(res.tarball_path)
        tampered_buf = io.BytesIO()
        dropped = 0
        with (
            tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as src_tf,
            tarfile.open(fileobj=tampered_buf, mode="w", format=tarfile.PAX_FORMAT) as dst_tf,
        ):
            for member in src_tf.getmembers():
                if member.name.endswith(".pyc") and "core." in member.name:
                    dropped += 1
                    continue
                fh = src_tf.extractfile(member)
                assert fh is not None
                dst_tf.addfile(member, io.BytesIO(fh.read()))
        assert dropped == 1
        tampered_tb = tmp_path / "tampered-no-core-pyc.tar.zst"
        tampered_tb.write_bytes(build_release._compress_zstd(tampered_buf.getvalue()))

        with pytest.raises(build_release.ReleaseBuildError, match=r"synth_station\.core"):
            build_release.verify_tarball_bytecode(
                tampered_tb,
                repo_root=fx["repo"],
                required_modules=mods,
                python_executable=Path(sys.executable),
            )

    def test_real_standalone_interpreter_verifies_unpacked_tarball_directly(
        self, tmp_path: Path
    ) -> None:
        base = Path(sys.base_prefix).resolve()
        if base in {Path("/usr"), Path("/usr/local")} or not (base / "bin").is_dir():
            pytest.skip("requires standalone CPython base_prefix")

        fx = _make_stage2_fixture(tmp_path, compile_bytecode=False)
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        python_dir = fx["python_dir"]
        venv_dir = fx["venv_dir"]
        shutil.rmtree(python_dir)
        shutil.rmtree(venv_dir)

        # Populate a genuine standalone CPython copy + venv with final /opt path in pyvenv.cfg.
        shutil.copytree(base / "bin", python_dir / "bin", symlinks=True)
        (python_dir / "lib").mkdir(parents=True)
        shutil.copytree(base / "lib" / py_ver, python_dir / "lib" / py_ver, symlinks=True)

        venv_bin = venv_dir / "bin"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        (venv_bin / "python").symlink_to(python_dir / "bin" / py_ver)
        (venv_bin / "python3").symlink_to("python")

        canonical_home = f"/opt/silvasonic/releases/0.13.0+{_COMMIT[:8]}/python/bin"
        # First compile using the local tree path so pyvenv.cfg can use local path during compile.
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {python_dir / 'bin'}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )
        pkg = site_packages / "synth_station"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("from . import core\n", encoding="utf-8")
        (pkg / "core.py").write_text("READY = True\n", encoding="utf-8")
        build_venv.compile_release_bytecode(fx["env_root"], workers=1)

        # Now point pyvenv.cfg to the final station path (which does NOT exist on this host!).
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {canonical_home}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )

        # No python_executable override: builder runs the UNPACKED venv/bin/python directly!
        res = build_release.package_release(
            repo_root=fx["repo"],
            binary_path=fx["binary"],
            network_helper_binary_path=fx["network_helper_binary"],
            arch=build_release._default_arch(),
            commit=_COMMIT,
            output_dir=tmp_path / "out-real",
            built_at=_BUILT_AT,
            stage=2,
            python_dir=python_dir,
            venv_dir=venv_dir,
            web_dir=fx["web_dir"],
            bytecode_required_modules=("synth_station", "synth_station.core", "json"),
        )
        assert res.tarball_path.is_file()

        # Confirm the published tarball kept the untouched canonical station pyvenv.cfg!
        raw_tar = _decompress_tar_zst(res.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            cfg_fh = tf.extractfile("venv/pyvenv.cfg")
            assert cfg_fh is not None
            assert f"home = {canonical_home}" in cfg_fh.read().decode("utf-8")

        # Removing one .pyc causes the unpacked interpreter to refuse naming that module.
        core_pyc = Path(importlib.util.cache_from_source(str(pkg / "core.py")))
        core_pyc.unlink()
        with pytest.raises(build_release.ReleaseBuildError, match=r"synth_station\.core"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch=build_release._default_arch(),
                commit=_COMMIT,
                output_dir=tmp_path / "out-real-fail",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=python_dir,
                venv_dir=venv_dir,
                web_dir=fx["web_dir"],
                bytecode_required_modules=("synth_station", "synth_station.core", "json"),
            )


@pytest.mark.unit
class TestStage2MissingArtifactsAndValidation:
    """S11-1 / R1: refusal on any missing required Stage 2 artefact or bad input."""

    @pytest.mark.parametrize(
        ("missing_rel", "expected_match"),
        [
            ("docs/api/openapi.yaml", r"openapi\.yaml"),
            ("config/defaults.yml", r"defaults\.yml"),
            ("web/build/index.html", r"web/index\.html"),
            (
                "deploy/native/stage2/systemd/silvasonic-memory-class.service",
                r"silvasonic-memory-class\.service",
            ),
            ("deploy/native/systemd/silvasonic.slice", r"silvasonic\.slice"),
            ("deploy/native/stage2/systemd/silvasonic.target", r"silvasonic\.target"),
            (
                "deploy/native/stage2/systemd/silvasonic-api.service",
                r"silvasonic-api\.service",
            ),
            ("deploy/native/stage2/caddy/Caddyfile", r"Caddyfile"),
            (
                "deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf",
                r"caddy\.service\.d/silvasonic\.conf",
            ),
            ("deploy/native/stage2/journald/50-silvasonic.conf", r"50-silvasonic\.conf"),
            (
                "deploy/native/stage2/systemd/silvasonic-database-recover.service",
                r"silvasonic-database-recover\.service",
            ),
            ("contracts/fleet-report/schema.json", r"fleet-report"),
            ("contracts/migration-journal/schema.json", r"migration-journal"),
        ],
    )
    def test_refuses_when_required_stage2_file_is_missing(
        self, tmp_path: Path, missing_rel: str, expected_match: str
    ) -> None:
        fx = _make_stage2_fixture(tmp_path)
        (fx["repo"] / missing_rel).unlink()
        out_dir = tmp_path / "out"

        with pytest.raises(build_release.ReleaseBuildError, match=expected_match):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=out_dir,
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=("synth_station", "synth_station.core"),
                bytecode_python_executable=Path(sys.executable),
            )
        assert not out_dir.exists() or list(out_dir.iterdir()) == []

    def test_refuses_missing_profiles_python_venv_models_or_invalid_filename(
        self, tmp_path: Path
    ) -> None:
        mods = ("synth_station", "synth_station.core")

        # 1. Missing config/profiles/*.yml
        fx1 = _make_stage2_fixture(tmp_path / "c1")
        for yml in (fx1["repo"] / "config" / "profiles").glob("*.yml"):
            yml.unlink()
        with pytest.raises(build_release.ReleaseBuildError, match="profiles"):
            build_release.package_release(
                repo_root=fx1["repo"],
                binary_path=fx1["binary"],
                network_helper_binary_path=fx1["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out1",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx1["python_dir"],
                venv_dir=fx1["venv_dir"],
                web_dir=fx1["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # 2. Missing python_dir
        fx2 = _make_stage2_fixture(tmp_path / "c2")
        with pytest.raises(build_release.ReleaseBuildError, match="python"):
            build_release.package_release(
                repo_root=fx2["repo"],
                binary_path=fx2["binary"],
                network_helper_binary_path=fx2["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out2",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=tmp_path / "no-such-python",
                venv_dir=fx2["venv_dir"],
                web_dir=fx2["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # 3. Missing venv/pyvenv.cfg
        fx3 = _make_stage2_fixture(tmp_path / "c3")
        (fx3["venv_dir"] / "pyvenv.cfg").unlink()
        with pytest.raises(build_release.ReleaseBuildError, match=r"pyvenv\.cfg"):
            build_release.package_release(
                repo_root=fx3["repo"],
                binary_path=fx3["binary"],
                network_helper_binary_path=fx3["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out3",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx3["python_dir"],
                venv_dir=fx3["venv_dir"],
                web_dir=fx3["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # 4. Empty models list refused in Stage 2
        fx4 = _make_stage2_fixture(tmp_path / "c4")
        with pytest.raises(build_release.ReleaseBuildError, match="models"):
            build_release.package_release(
                repo_root=fx4["repo"],
                binary_path=fx4["binary"],
                network_helper_binary_path=fx4["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out4",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx4["python_dir"],
                venv_dir=fx4["venv_dir"],
                web_dir=fx4["web_dir"],
                models=[],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # 5. Unsafe/non-schema-compliant artifact filename (space) refused
        fx5 = _make_stage2_fixture(tmp_path / "c5")
        (fx5["site_packages"] / "bad filename.txt").write_text("x\n", encoding="utf-8")
        with pytest.raises(build_release.ReleaseBuildError, match="bad filename"):
            build_release.package_release(
                repo_root=fx5["repo"],
                binary_path=fx5["binary"],
                network_helper_binary_path=fx5["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out5",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx5["python_dir"],
                venv_dir=fx5["venv_dir"],
                web_dir=fx5["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

        # 6. pyvenv.cfg pointing to wrong release or host /usr/bin refused
        fx6 = _make_stage2_fixture(tmp_path / "c6")
        (fx6["venv_dir"] / "pyvenv.cfg").write_text(
            "home = /opt/silvasonic/releases/0.13.0+ffffffff/python/bin\n",
            encoding="utf-8",
        )
        with pytest.raises(build_release.ReleaseBuildError, match=r"pyvenv\.cfg"):
            build_release.package_release(
                repo_root=fx6["repo"],
                binary_path=fx6["binary"],
                network_helper_binary_path=fx6["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=tmp_path / "out6",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx6["python_dir"],
                venv_dir=fx6["venv_dir"],
                web_dir=fx6["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )

    def test_m1_refuses_pyvenv_cfg_home_pointing_at_build_host_python_dir(
        self, tmp_path: Path
    ) -> None:
        """Review-1 M1: Stage 2 refuses build-host ``pyvenv.cfg`` ``home`` outside ``/opt``."""
        fx = _make_stage2_fixture(tmp_path)
        mods = ("synth_station", "synth_station.core", "synth_stdlib_mod")
        build_host_home = fx["python_dir"].resolve() / "bin"
        (fx["venv_dir"] / "pyvenv.cfg").write_text(
            f"home = {build_host_home}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "out-m1"

        with pytest.raises(build_release.ReleaseBuildError, match=r"pyvenv\.cfg"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=out_dir,
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )
        assert not out_dir.exists() or list(out_dir.iterdir()) == []

        # Canonical /opt path without /bin suffix is also refused.
        (fx["venv_dir"] / "pyvenv.cfg").write_text(
            f"home = /opt/silvasonic/releases/0.13.0+{_COMMIT[:8]}/python\n",
            encoding="utf-8",
        )
        out_dir_nobin = tmp_path / "out-m1-nobin"
        with pytest.raises(build_release.ReleaseBuildError, match=r"pyvenv\.cfg"):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="amd64",
                commit=_COMMIT,
                output_dir=out_dir_nobin,
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=mods,
                bytecode_python_executable=Path(sys.executable),
            )
        assert not out_dir_nobin.exists() or list(out_dir_nobin.iterdir()) == []


@pytest.mark.unit
class TestStage2CliAndFallbacks:
    """CLI ``--stage 2``, ``--models-manifest``, ``--build-venv``, and stdlib-only fallbacks."""

    def test_cli_stage2_with_models_manifest_and_json_output(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fx = _make_stage2_fixture(tmp_path, copy_model_pins=False)
        models_file = tmp_path / "models.json"
        models_file.write_text(
            json.dumps(model_assets.export_manifest_dicts(_ROOT)[:3], indent=2),
            encoding="utf-8",
        )
        out_dir = tmp_path / "out"

        real_verify_tb = build_release.verify_tarball_bytecode

        def _verify_with_fixture_mods(tarball_path: Path, **kwargs: Any) -> dict[str, Any]:
            return real_verify_tb(
                tarball_path,
                repo_root=kwargs["repo_root"],
                required_modules=("synth_station", "synth_station.core", "synth_stdlib_mod"),
                python_executable=Path(sys.executable),
            )

        monkeypatch.setattr(build_release, "verify_tarball_bytecode", _verify_with_fixture_mods)

        code = build_release.main(
            [
                "--stage",
                "2",
                "--repo-root",
                str(fx["repo"]),
                "--arch",
                "arm64",
                "--commit",
                _COMMIT,
                "--binary",
                str(fx["binary"]),
                "--network-helper-binary",
                str(fx["network_helper_binary"]),
                "--python-dir",
                str(fx["python_dir"]),
                "--venv-dir",
                str(fx["venv_dir"]),
                "--web-dir",
                str(fx["web_dir"]),
                "--models-manifest",
                str(models_file),
                "--built-at",
                _BUILT_AT,
                "--output-dir",
                str(out_dir),
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0, payload
        assert payload["ok"] is True
        assert payload["stage"] == 2
        assert payload["min_schema_version"] == 5
        assert payload["model_count"] == 3
        assert Path(payload["tarball_path"]).is_file()

    def test_read_model_assets_falls_back_to_venv_python_when_pydantic_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _make_stage2_fixture(tmp_path, copy_model_pins=False)
        sample_models = model_assets.export_manifest_dicts(_ROOT)[:2]

        def _missing_pydantic(_repo_root: Path) -> list[dict[str, Any]]:
            raise ModuleNotFoundError("No module named 'pydantic'")

        monkeypatch.setattr(model_assets, "export_manifest_dicts", _missing_pydantic)

        seen_cmd: list[str] = []

        def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(sample_models), "")

        monkeypatch.setattr(build_release.subprocess, "run", _fake_run)

        loaded = build_release.read_model_assets(
            repo_root=fx["repo"],
            venv_dir=fx["venv_dir"],
        )
        assert loaded == sample_models
        assert seen_cmd[0] == str(fx["venv_dir"] / "bin" / "python")
        assert "-I" in seen_cmd
        assert "-B" in seen_cmd
        assert "export-manifest" in seen_cmd

    def test_stage2_zstd_cli_fallback_compress_and_decompress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_import = build_release.importlib.import_module

        def _no_stdlib_zstd(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "compression.zstd":
                raise ImportError("simulated Python 3.12")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(build_release.importlib, "import_module", _no_stdlib_zstd)

        fake_zstd = tmp_path / "zstd"
        fake_zstd.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "out_idx = args.index('-o')\n"
            "out_path = Path(args[out_idx + 1])\n"
            "src_path = Path(args[-1])\n"
            "data = src_path.read_bytes()\n"
            "if '-d' in args:\n"
            "    assert data.startswith(b'ZSTD:')\n"
            "    out_path.write_bytes(data[5:])\n"
            "else:\n"
            "    out_path.write_bytes(b'ZSTD:' + data)\n",
            encoding="utf-8",
        )
        fake_zstd.chmod(0o755)
        monkeypatch.setattr(build_release.shutil, "which", lambda _cmd: str(fake_zstd))

        src = tmp_path / "sample.tar"
        src.write_bytes(b"tar-stream-bytes")
        dst_zst = tmp_path / "sample.tar.zst"
        dst_tar = tmp_path / "unpacked.tar"

        sha = build_release._compress_file_zstd(src, dst_zst)
        assert sha == hashlib.sha256(b"ZSTD:tar-stream-bytes").hexdigest()
        build_release._decompress_file_zstd(dst_zst, dst_tar)
        assert dst_tar.read_bytes() == b"tar-stream-bytes"

    def test_cli_stage2_build_venv_flag_and_invalid_flag_combinations(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fx = _make_stage2_fixture(tmp_path)
        called: dict[str, Any] = {}

        def _fake_build_stage2_venv(**kwargs: Any) -> tuple[Path, Path]:
            called.update(kwargs)
            return fx["python_dir"], fx["venv_dir"]

        real_verify_tb = build_release.verify_tarball_bytecode

        def _verify_with_fixture_mods(tarball_path: Path, **kwargs: Any) -> dict[str, Any]:
            return real_verify_tb(
                tarball_path,
                repo_root=kwargs["repo_root"],
                required_modules=("synth_station", "synth_station.core", "synth_stdlib_mod"),
                python_executable=Path(sys.executable),
            )

        monkeypatch.setattr(build_release, "build_stage2_venv", _fake_build_stage2_venv)
        monkeypatch.setattr(build_release, "verify_tarball_bytecode", _verify_with_fixture_mods)

        code = build_release.main(
            [
                "--stage",
                "2",
                "--repo-root",
                str(fx["repo"]),
                "--arch",
                "arm64",
                "--commit",
                _COMMIT,
                "--binary",
                str(fx["binary"]),
                "--network-helper-binary",
                str(fx["network_helper_binary"]),
                "--build-venv",
                "--release-root",
                str(tmp_path / "relroot"),
                "--uv-bin",
                "/usr/local/bin/uv",
                "--offline",
                "--web-dir",
                str(fx["web_dir"]),
                "--built-at",
                _BUILT_AT,
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0, payload
        assert payload["stage"] == 2
        assert called["release_root"] == tmp_path / "relroot"
        assert called["uv_bin"] == "/usr/local/bin/uv"
        assert called["offline"] is True
        assert called["arch"] == "arm64"

        # --stage 2 with --allow-missing-r2a-units is refused.
        code_bad_r2a = build_release.main(["--stage", "2", "--allow-missing-r2a-units"])
        err_r2a = json.loads(capsys.readouterr().out)
        assert code_bad_r2a == 1
        assert err_r2a["ok"] is False
        assert "--allow-missing-r2a-units" in err_r2a["error"]

        # --stage 2 --build-venv with --python-dir is refused.
        code_bad_combo = build_release.main(
            [
                "--stage",
                "2",
                "--repo-root",
                str(fx["repo"]),
                "--arch",
                "arm64",
                "--commit",
                _COMMIT,
                "--binary",
                str(fx["binary"]),
                "--network-helper-binary",
                str(fx["network_helper_binary"]),
                "--build-venv",
                "--python-dir",
                str(fx["python_dir"]),
            ]
        )
        err_combo = json.loads(capsys.readouterr().out)
        assert code_bad_combo == 1
        assert err_combo["ok"] is False
        assert "--build-venv" in err_combo["error"]

    def test_r7_stage2_requires_sysusers_and_refuses_bundle_without_it(
        self, tmp_path: Path
    ) -> None:
        """ADR-0056 P3 R7: Stage 2 builder requires deploy/native/sysusers/silvasonic.conf."""
        assert "deploy/native/sysusers/silvasonic.conf" in build_release.REQUIRED_STAGE2_FILES
        fx = _make_stage2_fixture(tmp_path)
        sysusers_file = fx["repo"] / "deploy" / "native" / "sysusers" / "silvasonic.conf"
        if sysusers_file.exists():
            sysusers_file.unlink()

        with pytest.raises(
            build_release.ReleaseBuildError,
            match=r"deploy/native/sysusers/silvasonic\.conf",
        ):
            build_release.package_release(
                repo_root=fx["repo"],
                binary_path=fx["binary"],
                network_helper_binary_path=fx["network_helper_binary"],
                arch="arm64",
                commit=_COMMIT,
                output_dir=tmp_path / "out-missing-sysusers",
                built_at=_BUILT_AT,
                stage=2,
                python_dir=fx["python_dir"],
                venv_dir=fx["venv_dir"],
                web_dir=fx["web_dir"],
                bytecode_required_modules=(
                    "synth_station",
                    "synth_station.core",
                    "synth_stdlib_mod",
                ),
                bytecode_python_executable=Path(sys.executable),
            )

    def test_p6b_r5_stage2_requires_memory_class_unit_and_drops_ram_dropin(self) -> None:
        """ADR-0044 §5.8 row P6b / R5: builder requires memory-class oneshot, drops ram_dropin."""
        mem_unit_rel = "deploy/native/stage2/systemd/silvasonic-memory-class.service"
        assert mem_unit_rel in build_release.REQUIRED_STAGE2_FILES
        assert "deploy/native/ram_dropin.py" not in build_release.REQUIRED_STAGE2_FILES
        assert build_release.classify_artifact_kind(mem_unit_rel, stage=2) == "systemd_unit"

    def test_nhc3_stage2_builds_packs_and_checks_network_helper_in_one_cargo_call(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R2 & R3: Stage 2 builds both binaries in one cargo call, packs 0755, and ABI-checks."""
        assert "bin/silvasonic-network-helper" in build_release.REQUIRED_STAGE2_FILES
        assert "bin/silvasonic-network-helper" not in build_release.REQUIRED_NATIVE_FILES

        fx = _make_stage2_fixture(tmp_path)
        helper_bin = tmp_path / "silvasonic-network-helper"
        helper_bin.write_bytes(b"\x7fELFfake-network-helper-binary")
        helper_bin.chmod(0o755)

        # Stage 1 rejects --network-helper-binary.
        code_s1 = build_release.main(
            [
                "--stage",
                "1",
                "--repo-root",
                str(fx["repo"]),
                "--arch",
                "arm64",
                "--commit",
                _COMMIT,
                "--binary",
                str(fx["binary"]),
                "--network-helper-binary",
                str(helper_bin),
                "--output-dir",
                str(tmp_path / "out-s1"),
            ]
        )
        err_s1 = json.loads(capsys.readouterr().out)
        assert code_s1 == 1
        assert "--network-helper-binary" in err_s1["error"]

        # Stage 2 with only --binary or only --network-helper-binary must fail and say so.
        for label, extra_args in (
            ("only_recorder", ["--binary", str(fx["binary"])]),
            ("only_helper", ["--network-helper-binary", str(helper_bin)]),
        ):
            code_one = build_release.main(
                [
                    "--stage",
                    "2",
                    "--repo-root",
                    str(fx["repo"]),
                    "--arch",
                    "arm64",
                    "--commit",
                    _COMMIT,
                    *extra_args,
                    "--python-dir",
                    str(fx["python_dir"]),
                    "--venv-dir",
                    str(fx["venv_dir"]),
                    "--web-dir",
                    str(fx["web_dir"]),
                    "--output-dir",
                    str(tmp_path / f"out-{label}"),
                ]
            )
            err_one = json.loads(capsys.readouterr().out)
            assert code_one == 1, f"{label}: {err_one}"
            assert "--binary" in err_one["error"] and "--network-helper-binary" in err_one["error"]

        # Stage 2 without pre-built binaries compiles both in ONE cargo invocation and ABI-checks
        # both binaries with their respective checks.
        cargo_calls: list[tuple[list[str], dict[str, str]]] = []
        target_dir = tmp_path / "cargo-target"
        real_run = subprocess.run

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            if cmd and cmd[0] == "cargo":
                cargo_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                rel_dir = target_dir / "release"
                rel_dir.mkdir(parents=True, exist_ok=True)
                (rel_dir / "silvasonic-recorder").write_bytes(fx["binary"].read_bytes())
                (rel_dir / "silvasonic-network-helper").write_bytes(helper_bin.read_bytes())
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, **kwargs)

        abi_checked: list[tuple[str, Path, str | None]] = []

        def _fake_verify_recorder(binary_path: Path, *, expected_arch: str | None = None) -> None:
            abi_checked.append(("recorder", binary_path, expected_arch))

        def _fake_verify_helper(binary_path: Path, *, expected_arch: str | None = None) -> None:
            abi_checked.append(("network-helper", binary_path, expected_arch))

        real_verify_tb = build_release.verify_tarball_bytecode

        def _verify_with_fixture_mods(tarball_path: Path, **kwargs: Any) -> dict[str, Any]:
            return real_verify_tb(
                tarball_path,
                repo_root=kwargs["repo_root"],
                required_modules=("synth_station", "synth_station.core", "synth_stdlib_mod"),
                python_executable=Path(sys.executable),
            )

        host_arch = build_release._default_arch()
        monkeypatch.setattr(build_release.subprocess, "run", _fake_run)
        monkeypatch.setattr(build_release, "verify_debian13_abi", _fake_verify_recorder)
        monkeypatch.setattr(
            build_release, "verify_network_helper_debian13_abi", _fake_verify_helper
        )
        monkeypatch.setattr(build_release, "verify_tarball_bytecode", _verify_with_fixture_mods)

        out_dir = tmp_path / "out-stage2-cargo"
        code_ok = build_release.main(
            [
                "--stage",
                "2",
                "--repo-root",
                str(fx["repo"]),
                "--arch",
                host_arch,
                "--commit",
                _COMMIT,
                "--python-dir",
                str(fx["python_dir"]),
                "--venv-dir",
                str(fx["venv_dir"]),
                "--web-dir",
                str(fx["web_dir"]),
                "--target-dir",
                str(target_dir),
                "--built-at",
                _BUILT_AT,
                "--verify-debian13-abi",
                "--output-dir",
                str(out_dir),
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code_ok == 0, payload
        assert len(cargo_calls) == 1, f"expected one cargo call, got {cargo_calls}"
        cmd, env = cargo_calls[0]
        assert cmd[:4] == ["cargo", "build", "--release", "--locked"]
        pkg_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-p" and i + 1 < len(cmd)]
        assert pkg_args == ["silvasonic-recorder", "silvasonic-network-helper"]
        assert env["SILVASONIC_RELEASE_VERSION"] == f"0.13.0+{_COMMIT[:8]}"
        assert abi_checked == [
            ("recorder", target_dir / "release" / "silvasonic-recorder", host_arch),
            ("network-helper", target_dir / "release" / "silvasonic-network-helper", host_arch),
        ]

        raw_tar = _decompress_tar_zst(Path(payload["tarball_path"]))
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            member = tf.getmember("bin/silvasonic-network-helper")
            assert member.isfile()
            assert member.mode == 0o755
            mf_fh = tf.extractfile("manifest.json")
            assert mf_fh is not None
            manifest = json.loads(mf_fh.read().decode("utf-8"))
        by_path = {a["path"]: a for a in manifest["artifacts"]}
        assert by_path["bin/silvasonic-network-helper"]["kind"] == "binary"
        assert by_path["bin/silvasonic-network-helper"]["executable"] is True
