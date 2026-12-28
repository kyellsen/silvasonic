"""Unit tests for ``scripts/build_release.py``, CI release job, and ``just release-local``.

Covers WP-R2c R1 (P-1, P-2, P-9):
- Canonical release directory name ``<version>+<commit[:8]>`` and tarball name
  ``silvasonic-<version>+<commit[:8]>-linux-<arch>.tar.zst``.
- Manifest content validated against ``contracts/release-manifest/schema.json``
  and ``ReleaseManifest`` Pydantic model (no ``min_schema_version``, only
  contract-defined artifact kinds, exact sizes and SHA-256 checksums, contract
  versions).
- Reproducible file ordering, ownership, timestamps, and file modes inside the
  tarball.
- Refusal when the binary or any listed/required file is missing.
- Debian 13 ABI compatibility verification via ``readelf`` and ``ldd`` outputs.
- ``.github/workflows/ci.yml`` release job gates on ``ci``, ``web``, and ``rust``,
  builds natively on ``arm64`` and ``amd64`` inside a digest-pinned Debian 13
  Rust container, pins actions by commit SHA, uploads artefacts named after the
  commit, does not publish on red runs, and never cancels in-progress runs on
  ``main``.
- ``justfile`` exposes ``release-local``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from silvasonic.core.schemas.release import ReleaseManifest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402

_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_JUSTFILE = _ROOT / "justfile"
_MANIFEST_SCHEMA = json.loads(
    (_ROOT / "contracts" / "release-manifest" / "schema.json").read_text(encoding="utf-8")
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


def _make_fake_repo(tmp_path: Path, *, with_units: bool = True) -> tuple[Path, Path]:
    """Create a minimal repository layout with contracts, pyproject.toml, and deploy/native."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "silvasonic"\nversion = "0.13.0"\n',
        encoding="utf-8",
    )
    for name in ("recorder-config", "service-status", "segment-journal", "release-manifest"):
        cdir = repo / "contracts" / name
        cdir.mkdir(parents=True)
        (cdir / "schema.json").write_text(
            json.dumps({"x-contract-name": name, "x-contract-version": "1.0.0"}),
            encoding="utf-8",
        )

    native = repo / "deploy" / "native"
    native.mkdir(parents=True)
    for script in ("install.py", "accept_recorder.py"):
        p = native / script
        p.write_text(f"#!/usr/bin/env python3\n# {script}\n", encoding="utf-8")
        p.chmod(0o755)
    (native / "README.md").write_text("# Native Deploy\n", encoding="utf-8")

    if with_units:
        (native / "systemd").mkdir()
        (native / "systemd" / "silvasonic-recorder@.service").write_text(
            "[Unit]\nDescription=Recorder\n", encoding="utf-8"
        )
        (native / "systemd" / "silvasonic-capture.slice").write_text(
            "[Slice]\nCPUWeight=1000\n", encoding="utf-8"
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

    binary = tmp_path / "silvasonic-recorder"
    binary.write_bytes(b"\x7fELFfake-recorder-binary-bytes")
    binary.chmod(0o755)
    return repo, binary


@pytest.mark.unit
class TestBuildReleasePackaging:
    """Tarball naming, manifest schema validity, determinism, and missing-file refusal."""

    def test_packs_tarball_with_canonical_name_and_valid_manifest(self, tmp_path: Path) -> None:
        repo, binary = _make_fake_repo(tmp_path)
        out_dir = tmp_path / "out"
        commit = "0123456789abcdef0123456789abcdef01234567"

        result = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="arm64",
            commit=commit,
            output_dir=out_dir,
            built_at="2026-12-10T14:00:00Z",
        )

        assert result.release_id == "0.13.0+01234567"
        assert result.tarball_path == out_dir / "silvasonic-0.13.0+01234567-linux-arm64.tar.zst"
        assert result.tarball_path.is_file()

        raw_tar = _decompress_tar_zst(result.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            assert names == sorted(names)
            assert "manifest.json" in names
            assert "bin/silvasonic-recorder" in names
            assert "deploy/native/systemd/silvasonic-recorder@.service" in names
            assert "deploy/native/udev/90-silvasonic-recorder.rules" in names
            assert "deploy/native/tmpfiles/silvasonic.conf" in names
            assert "deploy/native/sysusers/silvasonic.conf" in names

            manifest_fh = tf.extractfile("manifest.json")
            assert manifest_fh is not None
            manifest_bytes = manifest_fh.read()
            manifest = json.loads(manifest_bytes.decode("utf-8"))

            # Schema and Pydantic model validation
            jsonschema.validate(instance=manifest, schema=_MANIFEST_SCHEMA)
            parsed = ReleaseManifest.model_validate(manifest)
            assert parsed.version == "0.13.0"
            assert parsed.commit == commit
            assert parsed.target_arch == "aarch64"
            assert parsed.target_os == "debian-13"
            assert "min_schema_version" not in manifest
            assert parsed.contracts == {
                "recorder-config": "1.0.0",
                "release-manifest": "1.0.0",
                "segment-journal": "1.0.0",
                "service-status": "1.0.0",
            }

            # Every artifact entry matches its file in the tarball
            by_path = {a["path"]: a for a in manifest["artifacts"]}
            assert "manifest.json" not in by_path
            assert by_path["bin/silvasonic-recorder"]["kind"] == "binary"
            assert by_path["bin/silvasonic-recorder"]["executable"] is True
            assert (
                by_path["deploy/native/systemd/silvasonic-recorder@.service"]["kind"]
                == "systemd_unit"
            )
            assert (
                by_path["deploy/native/systemd/silvasonic-capture.slice"]["kind"] == "systemd_unit"
            )
            assert by_path["deploy/native/udev/90-silvasonic-recorder.rules"]["kind"] == "udev_rule"
            assert by_path["deploy/native/tmpfiles/silvasonic.conf"]["kind"] == "tmpfiles_conf"
            assert by_path["deploy/native/sysusers/silvasonic.conf"]["kind"] == "config"
            assert by_path["deploy/native/install.py"]["kind"] == "other"

            for path, entry in by_path.items():
                extracted = tf.extractfile(path)
                assert extracted is not None
                data = extracted.read()
                assert len(data) == entry["size_bytes"]
                assert hashlib.sha256(data).hexdigest() == entry["sha256"]

    def test_reproducible_order_modes_and_byte_identical_tar_stream(self, tmp_path: Path) -> None:
        repo, binary = _make_fake_repo(tmp_path)
        commit = "abcdef0123456789abcdef0123456789abcdef01"

        res1 = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="amd64",
            commit=commit,
            output_dir=tmp_path / "out1",
            built_at="2026-12-10T15:00:00Z",
        )
        res2 = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="amd64",
            commit=commit,
            output_dir=tmp_path / "out2",
            built_at="2026-12-10T15:00:00Z",
        )

        tar1 = _decompress_tar_zst(res1.tarball_path)
        tar2 = _decompress_tar_zst(res2.tarball_path)
        assert tar1 == tar2

        with tarfile.open(fileobj=io.BytesIO(tar1), mode="r:") as tf:
            for member in tf.getmembers():
                assert member.uid == 0
                assert member.gid == 0
                assert member.uname == "root"
                assert member.gname == "root"
                if member.name in {
                    "bin/silvasonic-recorder",
                    "deploy/native/install.py",
                    "deploy/native/accept_recorder.py",
                }:
                    assert member.mode == 0o755
                else:
                    assert member.mode == 0o644

    def test_refuses_when_binary_is_missing(self, tmp_path: Path) -> None:
        repo, _ = _make_fake_repo(tmp_path)
        commit = "0123456789abcdef0123456789abcdef01234567"

        with pytest.raises(build_release.ReleaseBuildError, match="binary"):
            build_release.package_release(
                repo_root=repo,
                binary_path=tmp_path / "nonexistent-binary",
                arch="amd64",
                commit=commit,
                output_dir=tmp_path / "out",
            )
        assert not (tmp_path / "out").exists()

    def test_refuses_when_listed_required_file_is_missing(self, tmp_path: Path) -> None:
        repo, binary = _make_fake_repo(tmp_path, with_units=False)
        commit = "0123456789abcdef0123456789abcdef01234567"

        with pytest.raises(
            build_release.ReleaseBuildError,
            match=r"silvasonic-recorder@\.service",
        ):
            build_release.package_release(
                repo_root=repo,
                binary_path=binary,
                arch="arm64",
                commit=commit,
                output_dir=tmp_path / "out",
            )
        out_dir = tmp_path / "out"
        assert not (out_dir.exists() and list(out_dir.glob("*.tar.zst")))

    def test_refuses_custom_required_file_missing(self, tmp_path: Path) -> None:
        repo, binary = _make_fake_repo(tmp_path, with_units=True)
        commit = "0123456789abcdef0123456789abcdef01234567"

        with pytest.raises(
            build_release.ReleaseBuildError,
            match=r"deploy/native/missing\.conf",
        ):
            build_release.package_release(
                repo_root=repo,
                binary_path=binary,
                arch="amd64",
                commit=commit,
                output_dir=tmp_path / "out",
                required_files=("deploy/native/missing.conf",),
            )

    def test_build_command_sets_release_version_and_locked_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, binary = _make_fake_repo(tmp_path)
        seen: dict[str, Any] = {}

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen["cmd"] = cmd
            seen["env"] = kwargs.get("env", {})
            target_dir = Path(seen["env"].get("CARGO_TARGET_DIR", repo / "target"))
            out_bin = target_dir / "release" / "silvasonic-recorder"
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            out_bin.write_bytes(binary.read_bytes())
            out_bin.chmod(0o755)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(build_release.subprocess, "run", fake_run)
        built = build_release.build_recorder_binary(
            repo_root=repo,
            release_id="0.13.0+deadbeef",
            offline=True,
            jobs=4,
            cargo_home=tmp_path / "cargo-home",
            target_dir=tmp_path / "cargo-target",
        )

        assert built.is_file()
        assert "--release" in seen["cmd"]
        assert "--locked" in seen["cmd"]
        assert "--offline" in seen["cmd"]
        assert seen["cmd"][seen["cmd"].index("-j") : seen["cmd"].index("-j") + 2] == ["-j", "4"]
        assert seen["env"]["SILVASONIC_RELEASE_VERSION"] == "0.13.0+deadbeef"

    def test_build_command_appends_homebrew_dirs_after_system_path_and_wraps_missing_cargo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, binary = _make_fake_repo(tmp_path)
        fake_home = tmp_path / "home"
        cargo_bin = fake_home / ".cargo" / "bin"
        cargo_bin.mkdir(parents=True)
        seen_env: dict[str, str] = {}

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen_env.update(kwargs.get("env", {}))
            target_dir = Path(seen_env["CARGO_TARGET_DIR"])
            out_bin = target_dir / "release" / "silvasonic-recorder"
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            out_bin.write_bytes(binary.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(build_release.Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        monkeypatch.setenv("PKG_CONFIG_PATH", "/custom/pkgconfig")
        monkeypatch.setattr(build_release.subprocess, "run", fake_run)

        build_release.build_recorder_binary(
            repo_root=repo,
            release_id="0.13.0+deadbeef",
            target_dir=tmp_path / "cargo-target",
        )
        path_parts = seen_env["PATH"].split(os.pathsep)
        assert path_parts[:2] == ["/usr/bin", "/bin"]
        assert str(cargo_bin) in path_parts
        assert path_parts.index("/usr/bin") < path_parts.index(str(cargo_bin))
        assert seen_env["PKG_CONFIG_PATH"].split(os.pathsep)[0] == "/custom/pkgconfig"

        # Missing cargo binary raises ReleaseBuildError instead of raw FileNotFoundError.
        def fake_run_missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory", "cargo")

        monkeypatch.setattr(build_release.subprocess, "run", fake_run_missing)
        with pytest.raises(build_release.ReleaseBuildError, match="cargo"):
            build_release.build_recorder_binary(
                repo_root=repo,
                release_id="0.13.0+deadbeef",
                target_dir=tmp_path / "cargo-target-2",
            )


@pytest.mark.unit
class TestDebian13AbiCheck:
    """``readelf`` + ``ldd`` verification enforces Debian 13 (glibc 2.41, libFLAC 14) bounds."""

    def test_accepts_valid_debian13_symbols_and_libraries(self) -> None:
        readelf_d = """
 0x0000000000000001 (NEEDED)             Shared library: [libasound.so.2]
 0x0000000000000001 (NEEDED)             Shared library: [libFLAC.so.14]
 0x0000000000000001 (NEEDED)             Shared library: [libsoxr.so.0]
 0x0000000000000001 (NEEDED)             Shared library: [libgcc_s.so.1]
 0x0000000000000001 (NEEDED)             Shared library: [libm.so.6]
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x0000000000000001 (NEEDED)             Shared library: [ld-linux-aarch64.so.1]
"""
        readelf_v = """
Version needs section '.gnu.version_r' contains 3 entries:
  0x0000: Version: 1  File: libc.so.6  Cnt: 3
  0x0010:   Name: GLIBC_2.17  Flags: none  Version: 5
  0x0020:   Name: GLIBC_2.34  Flags: none  Version: 4
  0x0030:   Name: GLIBC_2.41  Flags: none  Version: 3
  0x0040: Version: 1  File: libasound.so.2  Cnt: 1
  0x0050:   Name: ALSA_0.9  Flags: none  Version: 6
  0x0060: Version: 1  File: libgcc_s.so.1  Cnt: 1
  0x0070:   Name: GCC_4.2.0  Flags: none  Version: 7
"""
        ldd_out = """
        linux-vdso.so.1 (0x0000ffff81234000)
        libasound.so.2 => /lib/aarch64-linux-gnu/libasound.so.2 (0x0000ffff81000000)
        libFLAC.so.14 => /lib/aarch64-linux-gnu/libFLAC.so.14 (0x0000ffff80f00000)
        libsoxr.so.0 => /lib/aarch64-linux-gnu/libsoxr.so.0 (0x0000ffff80e00000)
        libc.so.6 => /lib/aarch64-linux-gnu/libc.so.6 (0x0000ffff80c00000)
"""
        errors = build_release.check_debian13_abi_outputs(readelf_d, readelf_v, ldd_out)
        assert errors == []

    def test_rejects_glibc_newer_than_2_41(self) -> None:
        readelf_d = " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n"
        readelf_v = "  0x0010:   Name: GLIBC_2.42  Flags: none  Version: 2\n"
        errors = build_release.check_debian13_abi_outputs(readelf_d, readelf_v, "")
        assert any("GLIBC_2.42" in err for err in errors)

    def test_rejects_wrong_flac_soname_or_missing_library(self) -> None:
        readelf_d = " 0x0000000000000001 (NEEDED) Shared library: [libFLAC.so.12]\n"
        ldd_out = "\tlibFLAC.so.12 => not found\n"
        errors = build_release.check_debian13_abi_outputs(readelf_d, "", ldd_out)
        assert any("libFLAC.so.12" in err for err in errors)
        assert any("not found" in err for err in errors)

    @pytest.mark.parametrize(
        ("missing_soname", "readelf_d"),
        [
            ("libasound.so.2", ""),
            (
                "libFLAC.so.14",
                "\n".join(
                    [
                        " 0x0000000000000001 (NEEDED) Shared library: [libasound.so.2]",
                        " 0x0000000000000001 (NEEDED) Shared library: [libsoxr.so.0]",
                        " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                    ]
                ),
            ),
            (
                "libsoxr.so.0",
                "\n".join(
                    [
                        " 0x0000000000000001 (NEEDED) Shared library: [libasound.so.2]",
                        " 0x0000000000000001 (NEEDED) Shared library: [libFLAC.so.14]",
                        " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                    ]
                ),
            ),
        ],
    )
    def test_rejects_empty_or_missing_required_dt_needed_libraries(
        self, missing_soname: str, readelf_d: str
    ) -> None:
        errors = build_release.check_debian13_abi_outputs(readelf_d, "", "")
        assert errors, f"expected ABI error when {missing_soname} is absent"
        assert any(missing_soname in err for err in errors), errors

    def test_network_helper_abi_check_allows_libc_gcc_loader_and_rejects_audio_libs(self) -> None:
        """R3: helper ABI list allows only libc family, libgcc_s, and dynamic loader."""
        recorder_required = build_release.DEBIAN13_REQUIRED_NEEDED
        helper_required = build_release.DEBIAN13_NETWORK_HELPER_REQUIRED_NEEDED
        helper_allowed = build_release.DEBIAN13_NETWORK_HELPER_ALLOWED_NEEDED
        assert recorder_required == frozenset(
            {"libasound.so.2", "libFLAC.so.14", "libsoxr.so.0", "libc.so.6"}
        )
        assert helper_required == frozenset({"libc.so.6"})
        assert helper_allowed == frozenset(
            {
                "libc.so.6",
                "libm.so.6",
                "libdl.so.2",
                "libpthread.so.0",
                "librt.so.1",
                "libgcc_s.so.1",
                "ld-linux-aarch64.so.1",
                "ld-linux-x86-64.so.2",
            }
        )

        readelf_d_ok = "\n".join(
            [
                " 0x0000000000000001 (NEEDED) Shared library: [libgcc_s.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libm.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [ld-linux-aarch64.so.1]",
            ]
        )
        readelf_v_ok = "\n".join(
            [
                "  0x0010:   Name: GLIBC_2.41  Flags: none  Version: 3",
                "  0x0020:   Name: GCC_4.2.0  Flags: none  Version: 7",
            ]
        )
        ldd_ok = "\tlibc.so.6 => /lib/aarch64-linux-gnu/libc.so.6 (0x0000ffff80c00000)\n"
        assert (
            build_release.check_network_helper_debian13_abi_outputs(
                readelf_d_ok, readelf_v_ok, ldd_ok
            )
            == []
        )

        # Any audio library in the network helper must be refused.
        for audio_lib in ("libasound.so.2", "libFLAC.so.14", "libsoxr.so.0"):
            bad_d = f"{readelf_d_ok}\n 0x0000000000000001 (NEEDED) Shared library: [{audio_lib}]\n"
            errs = build_release.check_network_helper_debian13_abi_outputs(
                bad_d, readelf_v_ok, ldd_ok
            )
            assert any(audio_lib in e for e in errs), f"{audio_lib} was not rejected: {errs}"

        # Newer GLIBC, missing libc, PRIVATE symbol, or unresolved ldd entry must be refused.
        errs_glibc = build_release.check_network_helper_debian13_abi_outputs(
            readelf_d_ok,
            "  0x0010:   Name: GLIBC_2.42  Flags: none  Version: 2\n",
            ldd_ok,
        )
        assert any("GLIBC_2.42" in e for e in errs_glibc), errs_glibc
        errs_missing_libc = build_release.check_network_helper_debian13_abi_outputs("", "", "")
        assert any("libc.so.6" in e for e in errs_missing_libc), errs_missing_libc
        errs_ldd = build_release.check_network_helper_debian13_abi_outputs(
            readelf_d_ok, readelf_v_ok, "\tlibgcc_s.so.1 => not found\n"
        )
        assert any("not found" in e for e in errs_ldd), errs_ldd

    def test_main_outermost_json_error_boundary_and_help_exit_codes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("synthetic build crash")

        monkeypatch.setattr(build_release, "read_workspace_version", _boom)
        code = build_release.main(["--output-dir", str(tmp_path)])
        captured = capsys.readouterr()

        assert code == 1
        assert "RuntimeError: synthetic build crash" in captured.err
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_type"] == "RuntimeError"
        assert "synthetic build crash" in payload["error"]

        help_text = build_release.build_parser().format_help()
        assert "exit codes" in help_text.lower()

    def test_compress_zstd_cli_fallback_when_stdlib_zstd_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_import = build_release.importlib.import_module

        def _no_stdlib_zstd(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "compression.zstd":
                raise ImportError("simulated Python 3.13 without compression.zstd")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(build_release.importlib, "import_module", _no_stdlib_zstd)

        # 1. Missing zstd binary raises ReleaseBuildError clearly.
        monkeypatch.setattr(build_release.shutil, "which", lambda _cmd: None)
        with pytest.raises(build_release.ReleaseBuildError, match="zstd"):
            build_release._compress_zstd(b"hello")

        # 2. Fake zstd CLI succeeding returns its stdout bytes.
        fake_zstd = tmp_path / "zstd"
        fake_zstd.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(b'ZSTD:' + data)\n",
            encoding="utf-8",
        )
        fake_zstd.chmod(0o755)
        monkeypatch.setattr(build_release.shutil, "which", lambda _cmd: str(fake_zstd))
        assert build_release._compress_zstd(b"payload") == b"ZSTD:payload"

        # 3. Failing zstd CLI raises ReleaseBuildError with stderr detail.
        bad_zstd = tmp_path / "zstd-fail"
        bad_zstd.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stderr.write('zstd boom\\n')\nsys.exit(1)\n",
            encoding="utf-8",
        )
        bad_zstd.chmod(0o755)
        monkeypatch.setattr(build_release.shutil, "which", lambda _cmd: str(bad_zstd))
        with pytest.raises(build_release.ReleaseBuildError, match="zstd boom"):
            build_release._compress_zstd(b"payload")


@pytest.mark.unit
class TestCiReleaseJobAndJustfile:
    """CI release job wiring (P-1, P-2) and ``just release-local`` (P-9)."""

    def test_ci_workflow_has_release_job_gated_on_full_pipeline_and_web(self) -> None:
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        # No workflow-level concurrency cancels in-progress runs on main.
        concurrency = workflow.get("concurrency")
        if concurrency is not None:
            assert concurrency.get("cancel-in-progress") is not True

        release = workflow["jobs"]["release"]
        needs = release["needs"]
        assert isinstance(needs, list)
        assert {"ci", "web", "rust"} <= set(needs)
        assert release["permissions"] == {"contents": "read"}

        matrix_entries = release["strategy"]["matrix"]["include"]
        runners = {(entry["arch"], entry["runner"]) for entry in matrix_entries}
        assert ("arm64", "ubuntu-24.04-arm") in runners
        assert ("amd64", "ubuntu-24.04") in runners

        steps = release["steps"]
        # Every action is pinned to a 40-char commit SHA.
        for step in steps:
            if "uses" in step:
                _, _, ref = step["uses"].partition("@")
                assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]

        # Builds inside a digest-pinned Debian 13 Rust container and verifies ABI.
        commands = "\n".join(step.get("run", "") for step in steps)
        assert "@sha256:" in commands
        assert "trixie" in commands
        assert "scripts/build_release.py" in commands
        assert "--verify-debian13-abi" in commands

        # Uploads workflow artefact named after commit SHA; no registry/GitHub Release publish.
        upload = next(
            step for step in steps if "uses" in step and "upload-artifact" in step["uses"]
        )
        assert "github.sha" in upload["with"]["name"]
        for forbidden in ("gh release", "podman push", "docker push", "ghcr.io"):
            assert forbidden not in commands

    def test_ci_release_job_builds_and_abi_checks_network_helper_without_new_actions(
        self,
    ) -> None:
        """R6: ci.yml builds and Debian-13 ABI-checks silvasonic-network-helper beside Recorder."""
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))

        rust_commands = "\n".join(step.get("run", "") for step in workflow["jobs"]["rust"]["steps"])
        assert "--bin silvasonic-recorder" in rust_commands
        assert "--bin silvasonic-network-helper" in rust_commands

        release_steps = workflow["jobs"]["release"]["steps"]
        uses_steps = [step["uses"] for step in release_steps if "uses" in step]
        assert len(uses_steps) == 2, f"no new action allowed in ci.yml release job: {uses_steps}"
        build_step = next(
            step for step in release_steps if "scripts/build_release.py" in step.get("run", "")
        )
        run_text = str(build_step["run"])
        assert "silvasonic-network-helper" in run_text
        assert "verify_network_helper_debian13_abi" in run_text
        assert "SILVASONIC_RELEASE_VERSION" in run_text
        assert "--version" in run_text

    def test_o6_resolve_commit_refuses_mismatched_commit_against_git_checkout(
        self, tmp_path: Path
    ) -> None:
        """O-6: build_release refuses when --commit does not match the checked-out HEAD."""
        repo = tmp_path / "git-repo"
        repo.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=git_env, check=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        assert build_release.resolve_commit(repo, head_sha) == head_sha
        other = "0" * 40 if head_sha != "0" * 40 else "1" * 40
        with pytest.raises(build_release.ReleaseBuildError, match="does not match"):
            build_release.resolve_commit(repo, other)

    def test_o6_ci_release_job_labels_checked_out_commit_not_pr_head_sha(self) -> None:
        """O-6: CI release job labels with checked-out github.sha, never pull_request.head.sha."""
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["release"]["steps"]
        build_step = next(
            step for step in steps if "scripts/build_release.py" in step.get("run", "")
        )
        upload_step = next(
            step for step in steps if "uses" in step and "upload-artifact" in step["uses"]
        )
        commit_expr = str(build_step.get("env", {}).get("COMMIT_SHA", ""))
        artefact_name = str(upload_step["with"]["name"])
        assert "github.event.pull_request.head.sha" not in commit_expr
        assert "github.sha" in commit_expr
        assert "github.event.pull_request.head.sha" not in artefact_name
        assert "github.sha" in artefact_name

    def test_justfile_exposes_release_local_recipe(self) -> None:
        text = _JUSTFILE.read_text(encoding="utf-8")
        assert "release-local" in text
        assert "scripts/build_release.py" in text

    def test_r6_f2_refuses_native_build_for_non_host_arch_without_invoking_cargo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review-6 F-2: native cargo build refuses --arch != host arch without running cargo."""
        host_arch = build_release._default_arch()
        other_arch = "arm64" if host_arch == "amd64" else "amd64"

        cargo_called = False

        def _forbid_cargo(*args: Any, **kwargs: Any) -> Any:
            nonlocal cargo_called
            cmd = args[0] if args else kwargs.get("args", [])
            if isinstance(cmd, list) and cmd and cmd[0] == "cargo":
                cargo_called = True
                raise AssertionError(f"cargo must not be invoked for mismatched arch: {cmd}")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(build_release.subprocess, "run", _forbid_cargo)
        monkeypatch.setattr(build_release, "resolve_commit", lambda *_a, **_kw: "a" * 40)

        code = build_release.main(
            [
                "--arch",
                other_arch,
                "--output-dir",
                str(tmp_path / "out"),
                "--allow-missing-r2a-units",
            ]
        )
        out = json.loads(capsys.readouterr().out)
        assert code == 1, out
        assert out["ok"] is False
        assert not cargo_called
        assert other_arch in out["error"]
        assert (
            not list((tmp_path / "out").glob("*.tar.zst")) if (tmp_path / "out").exists() else True
        )

        # justfile release-local must not hardcode --arch amd64 so arm64 hosts do not mislabel.
        just_lines = _JUSTFILE.read_text(encoding="utf-8").splitlines()
        rl_idx = next(i for i, ln in enumerate(just_lines) if ln.startswith("release-local"))
        rl_body = "\n".join(just_lines[rl_idx : rl_idx + 3])
        assert "--arch amd64" not in rl_body, rl_body

    def test_r6_f2_package_and_abi_check_refuse_mismatched_elf_architecture(
        self, tmp_path: Path
    ) -> None:
        """Review-6 F-2: package_release and verify_debian13_abi validate ELF e_machine."""
        repo, _ = _make_fake_repo(tmp_path)

        def _minimal_elf(e_machine: int) -> bytes:
            # 64-bit little-endian ELF header (EI_CLASS=2, EI_DATA=1, EI_VERSION=1, e_machine at 18)
            header = bytearray(64)
            header[0:4] = b"\x7fELF"
            header[4] = 2
            header[5] = 1
            header[6] = 1
            struct.pack_into("<H", header, 18, e_machine)
            return bytes(header)

        x86_bin = tmp_path / "recorder-x86_64"
        x86_bin.write_bytes(_minimal_elf(62))
        x86_bin.chmod(0o755)
        arm_bin = tmp_path / "recorder-aarch64"
        arm_bin.write_bytes(_minimal_elf(183))
        arm_bin.chmod(0o755)

        out_bad_arm = tmp_path / "out-bad-arm"
        with pytest.raises(build_release.ReleaseBuildError, match=r"architecture|aarch64|x86_64"):
            build_release.package_release(
                repo_root=repo,
                binary_path=x86_bin,
                arch="arm64",
                commit="a" * 40,
                output_dir=out_bad_arm,
                built_at="2026-12-10T12:00:00Z",
            )
        assert not out_bad_arm.exists() or not list(out_bad_arm.iterdir())

        out_bad_x86 = tmp_path / "out-bad-x86"
        with pytest.raises(build_release.ReleaseBuildError, match=r"architecture|aarch64|x86_64"):
            build_release.package_release(
                repo_root=repo,
                binary_path=arm_bin,
                arch="amd64",
                commit="a" * 40,
                output_dir=out_bad_x86,
                built_at="2026-12-10T12:00:00Z",
            )
        assert not out_bad_x86.exists() or not list(out_bad_x86.iterdir())

        with pytest.raises(build_release.ReleaseBuildError, match=r"architecture|aarch64|x86_64"):
            build_release.verify_debian13_abi(x86_bin, expected_arch="arm64")

        # Matching ELF architectures still package cleanly.
        res_x86 = build_release.package_release(
            repo_root=repo,
            binary_path=x86_bin,
            arch="amd64",
            commit="a" * 40,
            output_dir=tmp_path / "out-good-x86",
            built_at="2026-12-10T12:00:00Z",
        )
        assert res_x86.tarball_path.is_file()
        res_arm = build_release.package_release(
            repo_root=repo,
            binary_path=arm_bin,
            arch="arm64",
            commit="a" * 40,
            output_dir=tmp_path / "out-good-arm",
            built_at="2026-12-10T12:00:00Z",
        )
        assert res_arm.tarball_path.is_file()

    def test_stage1_default_manifest_has_no_python_env_artifacts(self, tmp_path: Path) -> None:
        """Decision D-A: default Stage 1 build emits zero python_env artefacts."""
        repo, binary = _make_fake_repo(tmp_path)
        res = build_release.package_release(
            repo_root=repo,
            binary_path=binary,
            arch="arm64",
            commit="0123456789abcdef0123456789abcdef01234567",
            output_dir=tmp_path / "out",
            built_at="2026-12-10T14:00:00Z",
        )
        assert res.stage == 1
        raw_tar = _decompress_tar_zst(res.tarball_path)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            assert mf_fh is not None
            manifest = json.loads(mf_fh.read().decode("utf-8"))
        assert build_release.is_stage2_manifest(manifest) is False
        assert not any(a["kind"] == "python_env" for a in manifest["artifacts"])

    def test_r7_stage1_requires_sysusers_and_classifies_as_config(self, tmp_path: Path) -> None:
        """ADR-0056 P3 R7: builder requires deploy/native/sysusers/silvasonic.conf -> config."""
        assert "deploy/native/sysusers/silvasonic.conf" in build_release.REQUIRED_NATIVE_FILES
        assert (
            build_release.classify_artifact_kind("deploy/native/sysusers/silvasonic.conf", stage=1)
            == "config"
        )
        assert (
            build_release.classify_artifact_kind("deploy/native/sysusers/silvasonic.conf", stage=2)
            == "config"
        )

        repo, binary = _make_fake_repo(tmp_path)
        sysusers_file = repo / "deploy" / "native" / "sysusers" / "silvasonic.conf"
        if sysusers_file.exists():
            sysusers_file.unlink()
        with pytest.raises(
            build_release.ReleaseBuildError,
            match=r"deploy/native/sysusers/silvasonic\.conf",
        ):
            build_release.package_release(
                repo_root=repo,
                binary_path=binary,
                arch="arm64",
                commit="0123456789abcdef0123456789abcdef01234567",
                output_dir=tmp_path / "out-missing-sysusers",
                built_at="2026-12-10T14:00:00Z",
            )
