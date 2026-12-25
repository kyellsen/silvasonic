"""Unit tests for ``scripts/build_venv.py``, processor packaging, and CI ``venv-proof``.

Covers:
- R1: CLI argument parsing, final-path construction
  (``/opt/silvasonic/releases/<version>+<sha>/{python,venv}``), station package
  selection and exclusion of ``silvasonic-fleet`` / ``silvasonic-test-utils`` /
  ``silvasonic-weather``, self-containment checks, console entry point checks,
  import probe (including conditional ``dbus_fast`` once declared in
  ``services/network-helper/pyproject.toml``), ``readelf`` glibc ``<= 2.41``
  comparator, and ``DT_NEEDED`` Debian 13 runtime allowlist enforcement.
- R3: ``services/processor/pyproject.toml`` declares ``silvasonic-core[enrichment]``.
- R4: ``.github/workflows/ci.yml`` raises ``SILVASONIC_INTEGRATION_WORKERS`` to
  ``"4"``, exposes ``jobs.ci.outputs.tier``, and adds the ``full``-tier-only
  ``venv-proof`` job on ``ubuntu-24.04-arm`` with verbatim PIN-1 / PIN-4 digests
  and SHA-pinned actions.
"""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import re
import shutil
import struct
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_venv  # noqa: E402

_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"

_PIN1_IMAGE = (
    "docker.io/library/debian:trixie-slim"
    "@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
)
_PIN4_AARCH64_URL = (
    "https://github.com/astral-sh/uv/releases/download/0.13.13/uv-aarch64-unknown-linux-gnu.tar.gz"
)
_PIN4_AARCH64_SHA256 = "0fde2c32458c8679c6abfd391a99a3c313527d777859ac2331aa9882bff0aa9e"


def _minimal_elf() -> bytes:
    return b"\x7fELF\x02\x01\x01" + b"\x00" * 57


@pytest.mark.unit
class TestBuildVenvCliAndPaths:
    """CLI parsing, canonical final release paths, and workspace package sets."""

    def test_cli_defaults_and_flag_parsing(self) -> None:
        parser = build_venv.build_parser()
        args = parser.parse_args([])
        assert args.release_root == Path("/opt/silvasonic/releases")
        assert args.repo_root == _ROOT
        assert args.offline is False
        assert args.verify_only is False

        custom = parser.parse_args(
            [
                "--release-root",
                "/srv/releases",
                "--version",
                "0.13.0",
                "--commit",
                "a" * 40,
                "--arch",
                "arm64",
                "--uv-bin",
                "/usr/local/bin/uv",
                "--offline",
                "--verify-only",
            ]
        )
        assert custom.release_root == Path("/srv/releases")
        assert custom.version == "0.13.0"
        assert custom.commit == "a" * 40
        assert custom.arch == "arm64"
        assert custom.uv_bin == "/usr/local/bin/uv"
        assert custom.offline is True
        assert custom.verify_only is True

    def test_final_path_construction_and_validation(self) -> None:
        commit = "0123456789abcdef0123456789abcdef01234567"
        paths = build_venv.release_paths(Path("/opt/silvasonic/releases"), "0.13.0", commit)
        assert paths.release_id == "0.13.0+01234567"
        assert paths.release_dir == Path("/opt/silvasonic/releases/0.13.0+01234567")
        assert paths.python_dir == Path("/opt/silvasonic/releases/0.13.0+01234567/python")
        assert paths.venv_dir == Path("/opt/silvasonic/releases/0.13.0+01234567/venv")

        with pytest.raises(build_venv.VenvBuildError, match="version"):
            build_venv.release_paths(Path("/opt/silvasonic/releases"), "0.13.0+build", commit)

        with pytest.raises(build_venv.VenvBuildError, match="commit"):
            build_venv.release_paths(Path("/opt/silvasonic/releases"), "0.13.0", "shortsha")

    def test_station_and_excluded_packages_partition_workspace(self) -> None:
        station = set(build_venv.STATION_PACKAGES)
        excluded = set(build_venv.EXCLUDED_PACKAGES)

        assert station.isdisjoint(excluded)
        assert {
            "silvasonic-core",
            "silvasonic-apikit",
            "silvasonic-analysis",
            "silvasonic-controller",
            "silvasonic-processor",
            "silvasonic-api",
            "silvasonic-birdnet",
            "silvasonic-bats",
            "silvasonic-fleet-agent",
            "silvasonic-network-helper",
        } == station
        assert {
            "silvasonic-fleet",
            "silvasonic-test-utils",
            "silvasonic-weather",
        } == excluded
        # Deleted Python Recorder package is absent from the workspace and exclusion list.
        assert "silvasonic-recorder" not in station
        assert "silvasonic-recorder" not in excluded

        # Every workspace member on disk belongs to either station or excluded.
        discovered: set[str] = set()
        for pyproject in (
            *(_ROOT / "packages").glob("*/pyproject.toml"),
            *(_ROOT / "services").glob("*/pyproject.toml"),
            *(_ROOT / "central").glob("*/pyproject.toml"),
        ):
            with pyproject.open("rb") as fh:
                data = tomllib.load(fh)
            discovered.add(data["project"]["name"])
        assert station | excluded == discovered

    def test_sync_command_uses_frozen_no_dev_no_editable_and_excludes_non_station(self) -> None:
        paths = build_venv.release_paths(
            Path("/opt/silvasonic/releases"),
            "0.13.0",
            "abcdef0123456789abcdef0123456789abcdef01",
        )
        cmd, env = build_venv.build_uv_sync_command(
            uv_bin="/usr/local/bin/uv",
            paths=paths,
            offline=True,
        )
        assert cmd[:5] == [
            "/usr/local/bin/uv",
            "sync",
            "--frozen",
            "--no-dev",
            "--no-editable",
        ]
        assert "--no-python-downloads" in cmd
        assert "--offline" in cmd
        assert "--python" in cmd
        assert cmd[cmd.index("--python") + 1] == str(paths.python_dir / "bin" / "python3")

        selected: list[str] = []
        for idx, token in enumerate(cmd):
            if token == "--package":
                selected.append(cmd[idx + 1])
        assert selected == list(build_venv.STATION_PACKAGES)
        for excluded in build_venv.EXCLUDED_PACKAGES:
            assert excluded not in selected
        assert env["UV_PROJECT_ENVIRONMENT"] == str(paths.venv_dir)

    def test_sync_command_rebuilds_every_own_package_instead_of_taking_a_cached_wheel(self) -> None:
        """Uv keys a path package by its ``pyproject.toml``: a changed module alone is not seen."""
        paths = build_venv.release_paths(Path("/opt/silvasonic/releases"), "0.13.0", "ab" * 20)
        cmd, _env = build_venv.build_uv_sync_command(uv_bin="uv", paths=paths)
        rebuilt = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--reinstall-package"]
        assert rebuilt == list(build_venv.STATION_PACKAGES)


@pytest.mark.unit
class TestBuildVenvVerification:
    """Self-containment, console scripts, import probe (incl. dbus_fast), and ELF ABI checks."""

    def test_self_containment_checks_pyvenv_cfg_and_symlink_boundaries(
        self, tmp_path: Path
    ) -> None:
        release_dir = tmp_path / "0.13.0+01234567"
        python_bin = release_dir / "python" / "bin"
        venv_bin = release_dir / "venv" / "bin"
        python_bin.mkdir(parents=True)
        venv_bin.mkdir(parents=True)

        py_exe = python_bin / "python3.14"
        py_exe.write_bytes(_minimal_elf())
        py_exe.chmod(0o755)
        (python_bin / "python3").symlink_to("python3.14")
        (venv_bin / "python").symlink_to(py_exe)
        (venv_bin / "python3").symlink_to("python")

        cfg = release_dir / "venv" / "pyvenv.cfg"
        cfg.write_text(
            f"home = {python_bin}\ninclude-system-site-packages = false\n", encoding="utf-8"
        )
        assert build_venv.verify_self_contained(release_dir) == []

        # External home in pyvenv.cfg must fail.
        cfg.write_text(
            "home = /root/.local/share/uv/python/cpython-3.14/bin\n",
            encoding="utf-8",
        )
        errors = build_venv.verify_self_contained(release_dir)
        assert any("pyvenv.cfg" in err for err in errors)

        # Restore valid pyvenv.cfg, but add an escaping symlink.
        cfg.write_text(f"home = {python_bin}\n", encoding="utf-8")
        outside = tmp_path / "outside-python"
        outside.write_text("x", encoding="utf-8")
        (venv_bin / "escaped").symlink_to(outside)
        errors = build_venv.verify_self_contained(release_dir)
        assert any("escapes" in err for err in errors)

    def test_console_scripts_check_presence_exec_bit_and_final_shebang(
        self, tmp_path: Path
    ) -> None:
        release_dir = tmp_path / "0.13.0+01234567"
        venv_bin = release_dir / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        expected_python = venv_bin / "python"

        scripts = build_venv.required_console_scripts(_ROOT)
        assert {"silvasonic-birdnet", "silvasonic-bats", "uvicorn"} <= set(scripts)

        for name in scripts:
            p = venv_bin / name
            p.write_text(f"#!{expected_python}\nprint('ok')\n", encoding="utf-8")
            p.chmod(0o755)
        assert build_venv.verify_console_scripts(release_dir, scripts) == []

        # Wrong shebang fails.
        (venv_bin / "silvasonic-birdnet").write_text("#!/usr/bin/python3\n", encoding="utf-8")
        (venv_bin / "silvasonic-birdnet").chmod(0o755)
        errors = build_venv.verify_console_scripts(release_dir, scripts)
        assert any("shebang" in err and "silvasonic-birdnet" in err for err in errors)

        # Missing script fails.
        (venv_bin / "silvasonic-bats").unlink()
        errors = build_venv.verify_console_scripts(release_dir, scripts)
        assert any("silvasonic-bats" in err for err in errors)

    def test_required_imports_include_station_runtime_and_conditional_dbus_fast(
        self, tmp_path: Path
    ) -> None:
        imports_now = build_venv.required_imports(_ROOT)
        for expected in (
            "silvasonic.core",
            "silvasonic.apikit",
            "silvasonic.analysis",
            "silvasonic.api",
            "silvasonic.controller",
            "silvasonic.controller.__main__",
            "silvasonic.processor",
            "silvasonic.birdnet",
            "silvasonic.bats",
            "silvasonic.fleet_agent",
            "silvasonic.network_helper",
            "silvasonic.core.database.migrate",
            "silvasonic.core.database.recover",
            "onnxruntime",
            "ai_edge_litert",
            "numpy",
            "soundfile",
            "soxr",
            "uvloop",
            "cryptography",
            "argon2",
        ):
            assert expected in imports_now

        # Offline tree does not yet lock dbus-fast -> not required until declared.
        assert build_venv.is_dbus_fast_declared(_ROOT) is False
        assert "dbus_fast" not in imports_now

        # Once services/network-helper/pyproject.toml declares dbus-fast, build_venv probes it.
        fake_repo = tmp_path / "repo"
        nh_toml = fake_repo / "services" / "network-helper" / "pyproject.toml"
        nh_toml.parent.mkdir(parents=True)
        nh_toml.write_text(
            '[project]\nname = "silvasonic-network-helper"\n'
            'dependencies = ["silvasonic-core", "dbus-fast>=2.24.0"]\n',
            encoding="utf-8",
        )
        assert build_venv.is_dbus_fast_declared(fake_repo) is True
        assert "dbus_fast" in build_venv.required_imports(fake_repo)

    @pytest.mark.parametrize(
        ("ver_str", "expected_ok"),
        [
            ("2.17", True),
            ("2.9", True),
            ("2.10", True),
            ("2.34", True),
            ("2.41", True),
            ("2.41.0", True),
            ("2.42", False),
            ("2.42.1", False),
            ("3.0", False),
            ("PRIVATE", False),
        ],
    )
    def test_glibc_version_comparator_enforces_debian_13_ceiling(
        self, ver_str: str, expected_ok: bool
    ) -> None:
        readelf_d = " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n"
        readelf_v = f"  0x0010:   Name: GLIBC_{ver_str}  Flags: none  Version: 2\n"
        errors = build_venv.check_elf_abi_outputs(
            rel_path="venv/lib/python3.14/site-packages/demo.so",
            so_path=Path(
                "/opt/silvasonic/releases/0.13.0+01234567/venv/lib/python3.14/site-packages/demo.so"
            ),
            release_dir=Path("/opt/silvasonic/releases/0.13.0+01234567"),
            readelf_d=readelf_d,
            readelf_v=readelf_v,
            bundled_sonames=set(),
        )
        if expected_ok:
            assert errors == [], errors
        else:
            assert errors, f"expected GLIBC_{ver_str} to fail Debian 13 check"
            assert any(f"GLIBC_{ver_str}" in err for err in errors)

    def test_dt_needed_allowlist_and_in_tree_resolution(self, tmp_path: Path) -> None:
        release_dir = tmp_path / "0.13.0+01234567"
        py_lib = release_dir / "python" / "lib"
        py_lib.mkdir(parents=True)
        (py_lib / "libpython3.14.so.1.0").write_bytes(_minimal_elf())
        so_path = py_lib / "libpython3.so"
        so_path.write_bytes(_minimal_elf())

        # Allowed Debian 13 runtime libs + bundled SONAME + $ORIGIN inside release tree pass.
        good_d = "\n".join(
            [
                " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libm.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libmvec.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libpthread.so.0]",
                " 0x0000000000000001 (NEEDED) Shared library: [libdl.so.2]",
                " 0x0000000000000001 (NEEDED) Shared library: [librt.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libutil.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libgcc_s.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libstdc++.so.6]",
                " 0x0000000000000001 (NEEDED) Shared library: [libz.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [ld-linux-aarch64.so.1]",
                " 0x0000000000000001 (NEEDED) Shared library: [libbundled.so.1]",
                (
                    " 0x0000000000000001 (NEEDED) Shared library: "
                    "[$ORIGIN/../lib/libpython3.14.so.1.0]"
                ),
            ]
        )
        assert (
            build_venv.check_elf_abi_outputs(
                rel_path="python/lib/libpython3.so",
                so_path=so_path,
                release_dir=release_dir,
                readelf_d=good_d,
                readelf_v="",
                bundled_sonames={"libbundled.so.1"},
            )
            == []
        )

        # Unallowlisted external library is refused.
        bad_d = " 0x0000000000000001 (NEEDED) Shared library: [libunexpected_host.so.9]\n"
        errors = build_venv.check_elf_abi_outputs(
            rel_path="venv/lib/python3.14/site-packages/ext.so",
            so_path=release_dir / "venv/lib/python3.14/site-packages/ext.so",
            release_dir=release_dir,
            readelf_d=bad_d,
            readelf_v="",
            bundled_sonames=set(),
        )
        assert any("libunexpected_host.so.9" in err for err in errors)

        # Optional ai_edge_litert vendor NPU plugins allow vendor SDK DT_NEEDED,
        # but still enforce the GLIBC <= 2.41 ceiling.
        vendor_rel = (
            "venv/lib/python3.14/site-packages/ai_edge_litert/vendors/qualcomm/"
            "compiler/libLiteRtCompilerPlugin_Qualcomm.so"
        )
        vendor_d = " 0x0000000000000001 (NEEDED) Shared library: [libQnnHtp.so]\n"
        assert (
            build_venv.check_elf_abi_outputs(
                rel_path=vendor_rel,
                so_path=release_dir / vendor_rel,
                release_dir=release_dir,
                readelf_d=vendor_d,
                readelf_v="  0x0010:   Name: GLIBC_2.14  Flags: none  Version: 2\n",
                bundled_sonames=set(),
            )
            == []
        )
        vendor_glibc_err = build_venv.check_elf_abi_outputs(
            rel_path=vendor_rel,
            so_path=release_dir / vendor_rel,
            release_dir=release_dir,
            readelf_d=vendor_d,
            readelf_v="  0x0010:   Name: GLIBC_2.42  Flags: none  Version: 2\n",
            bundled_sonames=set(),
        )
        assert any("GLIBC_2.42" in err for err in vendor_glibc_err)

    def test_verify_tree_abi_walks_venv_and_python_elfs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release_dir = tmp_path / "0.13.0+01234567"
        so1 = release_dir / "venv" / "lib" / "python3.14" / "site-packages" / "ok.so"
        so2 = release_dir / "python" / "lib" / "bad.so"
        so1.parent.mkdir(parents=True)
        so2.parent.mkdir(parents=True)
        so1.write_bytes(_minimal_elf())
        so2.write_bytes(_minimal_elf())
        (so1.parent / "not_elf.so").write_text("plain text", encoding="utf-8")

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            flag = cmd[1]
            target = Path(cmd[-1])
            if flag == "-d":
                if target == so2:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        " 0x0000000000000001 (NEEDED) Shared library: [libforbidden.so.1]\n",
                        "",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n",
                    "",
                )
            if flag == "-V":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    "  0x0010:   Name: GLIBC_2.41  Flags: none  Version: 2\n",
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(build_venv.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(build_venv.subprocess, "run", fake_run)

        checked, errors = build_venv.verify_tree_abi(release_dir)
        assert checked == 2
        assert len(errors) == 1
        assert "libforbidden.so.1" in errors[0]

    def test_import_probe_script_checks_zoneinfo_and_excluded_packages(
        self, tmp_path: Path
    ) -> None:
        script = build_venv.build_import_probe_script(
            required_modules=("json",),
            excluded_packages=("silvasonic-nonexistent-excluded",),
            station_packages=(),
            release_dir=tmp_path,
        )
        assert 'ZoneInfo("Europe/Berlin")' in script
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            check=False,
        )
        # Fails because sys.executable is not under tmp_path (proving self-containment check works).
        assert proc.returncode != 0
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False


@pytest.mark.unit
class TestPackagingAndCiVenvProof:
    """R3 processor enrichment pin and R4 CI worker bump + full-tier venv-proof job."""

    def test_processor_declares_core_enrichment_dependency(self) -> None:
        pyproject = _ROOT / "services" / "processor" / "pyproject.toml"
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
        deps = data["project"]["dependencies"]
        assert "silvasonic-core[enrichment]" in deps

    def test_ci_raises_integration_workers_to_4_without_stale_comment(self) -> None:
        text = _CI_WORKFLOW.read_text(encoding="utf-8")
        workflow: dict[str, Any] = yaml.safe_load(text)
        assert workflow["env"]["SILVASONIC_INTEGRATION_WORKERS"] == "4"
        assert "2-vCPU" not in text

        # Local default in scripts/test.py remains untouched at "6".
        test_py = (_SCRIPTS / "test.py").read_text(encoding="utf-8")
        assert 'os.environ.get("SILVASONIC_INTEGRATION_WORKERS", "6")' in test_py

    def test_plan_exposes_venv_proof_decision_and_conditions_venv_proof_job(self) -> None:
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]

        # Job `plan` exposes `run_venv_proof` and no other job depends on `venv-proof`.
        assert "run_venv_proof" in jobs["plan"]["outputs"]
        for existing_job in ("plan", "fast", "ci", "web", "rust", "release"):
            needs = jobs[existing_job].get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            assert "venv-proof" not in needs

        # Standalone venv-proof job runs directly on ubuntu-24.04-arm when `bundle` is selected.
        assert "venv-proof" in jobs
        vp = jobs["venv-proof"]
        assert "container" not in vp
        assert vp["runs-on"] == "ubuntu-24.04-arm"
        assert vp["permissions"] == {"contents": "read"}
        vp_needs = vp["needs"] if isinstance(vp["needs"], list) else [vp["needs"]]
        assert "plan" in vp_needs
        assert "ci" in vp_needs
        vp_if = " ".join(str(vp.get("if", "")).split())
        assert "needs.plan.outputs.run_venv_proof == 'true'" in vp_if

        steps: list[dict[str, Any]] = vp["steps"]
        for step in steps:
            if "uses" in step:
                _, _, ref = step["uses"].partition("@")
                assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]
                if "checkout" in step["uses"]:
                    assert step.get("with", {}).get("persist-credentials") is False

        commands = "\n".join(str(step.get("run", "")) for step in steps)
        env_values = "\n".join(str(val) for step in steps for val in step.get("env", {}).values())
        combined = f"{commands}\n{env_values}"
        assert _PIN1_IMAGE in combined
        assert _PIN4_AARCH64_URL in combined
        assert _PIN4_AARCH64_SHA256 in combined
        assert "docker run --rm" in commands
        assert "binutils" in commands
        assert "ca-certificates" in commands
        assert "curl" in commands
        assert "sha256sum" in commands
        assert "scripts/build_venv.py" in commands
        assert "scripts/model_assets.py" in commands
        assert "export-manifest" in commands
        # No custom retry shell loop.
        assert "for attempt" not in commands
        assert "until docker pull" not in commands


def _read_pyc_header(pyc_path: Path) -> tuple[bytes, int]:
    """Return ``(magic_bytes, flags)`` from a PEP 552 ``.pyc`` header."""
    header = pyc_path.read_bytes()[:16]
    assert len(header) == 16, f"truncated .pyc header: {pyc_path}"
    return header[:4], struct.unpack("<I", header[4:8])[0]


def _make_synthetic_release_tree(base: Path) -> tuple[Path, Path, Path]:
    """Create a minimal synthetic ``<release>/{python,venv}/lib`` tree for bytecode tests."""
    release_dir = base / "0.13.0+01234567"
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    stdlib_dir = release_dir / "python" / "lib" / py_ver
    site_packages = release_dir / "venv" / "lib" / py_ver / "site-packages"
    stdlib_dir.mkdir(parents=True)
    site_packages.mkdir(parents=True)

    (stdlib_dir / "synth_stdlib_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    (stdlib_dir / "precompiled_ts_mod.py").write_text("TS_VALUE = 7\n", encoding="utf-8")
    py_compile.compile(
        str(stdlib_dir / "precompiled_ts_mod.py"),
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )

    compiled_pkg = site_packages / "compiled_pkg"
    compiled_pkg.mkdir()
    (compiled_pkg / "__init__.py").write_text("from . import helper\n", encoding="utf-8")
    (compiled_pkg / "helper.py").write_text("ANSWER = 123\n", encoding="utf-8")

    uncompiled_pkg = site_packages / "uncompiled_pkg"
    uncompiled_pkg.mkdir()
    (uncompiled_pkg / "__init__.py").write_text("MISSING_PYC = True\n", encoding="utf-8")

    return release_dir, stdlib_dir, site_packages


def _set_tree_readonly(root: Path, *, readonly: bool) -> None:
    """Toggle write bits on every file and directory under ``root``."""
    entries = sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    if readonly:
        for path in entries:
            if path.is_symlink():
                continue
            os.chmod(path, 0o555 if path.is_dir() else 0o444)
        os.chmod(root, 0o555)
    else:
        os.chmod(root, 0o755)
        for path in reversed(entries):
            if path.is_symlink():
                continue
            os.chmod(path, 0o755 if path.is_dir() else 0o644)


@pytest.mark.unit
class TestReleaseBytecode:
    """R1-R3 & R6: bytecode compilation, hash-based travel survival, and behavioural proof."""

    def test_compile_release_bytecode_covers_stdlib_and_venv_with_unchecked_hash(
        self, tmp_path: Path
    ) -> None:
        release_dir, stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)
        ts_pyc = Path(importlib.util.cache_from_source(str(stdlib_dir / "precompiled_ts_mod.py")))
        assert _read_pyc_header(ts_pyc)[1] == 0

        result = build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=1,
        )
        assert result["invalidation_mode"] == build_venv.BYTECODE_INVALIDATION_MODE
        assert build_venv.BYTECODE_INVALIDATION_MODE == "unchecked-hash"

        for src in (
            stdlib_dir / "synth_stdlib_mod.py",
            stdlib_dir / "precompiled_ts_mod.py",
            site_packages / "compiled_pkg" / "__init__.py",
            site_packages / "compiled_pkg" / "helper.py",
            site_packages / "uncompiled_pkg" / "__init__.py",
        ):
            pyc = Path(importlib.util.cache_from_source(str(src)))
            assert pyc.is_file(), f"missing compiled bytecode for {src}"
            magic, flags = _read_pyc_header(pyc)
            assert magic == importlib.util.MAGIC_NUMBER
            # PEP 552 unchecked-hash: bit 0 (hash-based) set, bit 1 (check_source) clear.
            assert flags == 0b01, f"expected unchecked-hash flags (0b01) for {pyc}, got {flags:#b}"

    def test_verify_release_bytecode_fails_and_names_uncompiled_module(
        self, tmp_path: Path
    ) -> None:
        release_dir, _stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)
        for src in (
            site_packages / "compiled_pkg" / "__init__.py",
            site_packages / "compiled_pkg" / "helper.py",
        ):
            py_compile.compile(
                str(src),
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )

        uncompiled_pyc = Path(
            importlib.util.cache_from_source(str(site_packages / "uncompiled_pkg" / "__init__.py"))
        )
        assert not uncompiled_pyc.exists()

        with pytest.raises(build_venv.VenvBuildError) as exc_info:
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("compiled_pkg", "uncompiled_pkg"),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )

        msg = str(exc_info.value)
        assert "uncompiled_pkg" in msg
        assert re.search(r"\bcompiled_pkg\b", msg) is None
        # Verification ran with bytecode writing disabled; it must not create the missing .pyc.
        assert not uncompiled_pyc.exists()

        # Once compiled, the exact same check passes.
        py_compile.compile(
            str(site_packages / "uncompiled_pkg" / "__init__.py"),
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
        summary = build_venv.verify_release_bytecode(
            release_dir=release_dir,
            required_modules=("compiled_pkg", "uncompiled_pkg"),
            python_executable=Path(sys.executable),
            extra_sys_path=(site_packages,),
        )
        assert summary["ok"] is True
        assert summary["invalidation_mode"] == "unchecked-hash"
        assert summary["dont_write_bytecode"] is True
        assert summary["compiled_from_source"] == 0
        assert summary["modules_checked"] == 3

    def test_verify_release_bytecode_rejects_stale_and_timestamp_bytecode(
        self, tmp_path: Path
    ) -> None:
        release_dir, _stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)
        build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=1,
        )

        # Case 1: .py edited after unchecked-hash compile -> caught via --check-hash-based-pycs.
        helper_py = site_packages / "compiled_pkg" / "helper.py"
        helper_py.write_text("ANSWER = 999\n", encoding="utf-8")
        with pytest.raises(build_venv.VenvBuildError, match=r"compiled_pkg\.helper"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("compiled_pkg", "uncompiled_pkg"),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )

        # Recompile cleanly, then overwrite one .pyc with timestamp-mode bytecode.
        build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=1,
        )
        py_compile.compile(
            str(site_packages / "uncompiled_pkg" / "__init__.py"),
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        with pytest.raises(build_venv.VenvBuildError, match="uncompiled_pkg"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("compiled_pkg", "uncompiled_pkg"),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )

    def test_copied_tree_with_changed_mtimes_survives_read_only_import(
        self, tmp_path: Path
    ) -> None:
        # Build compiled hash-based tree, then copy it and shift every mtime (simulating tar +
        # install.py unpacking with fresh wall-clock mtimes).
        src_release, _stdlib_dir, _site_packages = _make_synthetic_release_tree(tmp_path / "build")
        build_venv.compile_release_bytecode(
            src_release,
            python_executable=Path(sys.executable),
            workers=1,
        )

        copied_release = tmp_path / "station" / "0.13.0+01234567"
        shutil.copytree(src_release, copied_release)
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        copied_site = copied_release / "venv" / "lib" / py_ver / "site-packages"

        # Shift all .py and .pyc mtimes (with .py newer than .pyc, which breaks timestamp mode).
        for path in copied_release.rglob("*.pyc"):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        for path in copied_release.rglob("*.py"):
            os.utime(path, (1_700_086_400, 1_700_086_400))

        _set_tree_readonly(copied_release, readonly=True)
        try:
            # R2 runtime conditions: sys.dont_write_bytecode unset, default hash validation,
            # directory read-only for the running user.
            summary = build_venv.verify_release_bytecode(
                release_dir=copied_release,
                required_modules=("compiled_pkg", "uncompiled_pkg"),
                python_executable=Path(sys.executable),
                extra_sys_path=(copied_site,),
                check_hash_based_pycs="default",
                dont_write_bytecode=False,
            )
            assert summary["ok"] is True
            assert summary["dont_write_bytecode"] is False
            assert summary["compiled_from_source"] == 0
            assert summary["modules_checked"] == 3
        finally:
            _set_tree_readonly(copied_release, readonly=False)

        # Negative control: timestamp-mode bytecode breaks under the exact same travel simulation.
        ts_release, _ts_stdlib, _ts_site = _make_synthetic_release_tree(tmp_path / "ts-build")
        build_venv.compile_release_bytecode(
            ts_release,
            invalidation_mode="timestamp",
            python_executable=Path(sys.executable),
            workers=1,
        )
        ts_copied = tmp_path / "ts-station" / "0.13.0+01234567"
        shutil.copytree(ts_release, ts_copied)
        ts_copied_site = ts_copied / "venv" / "lib" / py_ver / "site-packages"
        for path in ts_copied.rglob("*.pyc"):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        for path in ts_copied.rglob("*.py"):
            os.utime(path, (1_700_086_400, 1_700_086_400))

        _set_tree_readonly(ts_copied, readonly=True)
        try:
            with pytest.raises(build_venv.VenvBuildError, match="compiled_pkg"):
                build_venv.verify_release_bytecode(
                    release_dir=ts_copied,
                    required_modules=("compiled_pkg", "uncompiled_pkg"),
                    expected_invalidation_mode="timestamp",
                    python_executable=Path(sys.executable),
                    extra_sys_path=(ts_copied_site,),
                    check_hash_based_pycs="default",
                    dont_write_bytecode=False,
                )
        finally:
            _set_tree_readonly(ts_copied, readonly=False)

    def test_verify_release_bytecode_fails_when_nothing_could_be_checked(
        self, tmp_path: Path
    ) -> None:
        release_dir = tmp_path / "0.13.0+01234567"
        release_dir.mkdir()

        # Missing release interpreter fails loudly.
        with pytest.raises(build_venv.VenvBuildError, match="missing"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("json",),
            )

        # Zero in-release Python source modules checked fails loudly (Rule 3).
        with pytest.raises(build_venv.VenvBuildError, match="zero"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("math",),
                python_executable=Path(sys.executable),
            )

    def test_verify_release_bytecode_includes_stderr_tail_on_probe_crash(
        self, tmp_path: Path
    ) -> None:
        release_dir, _stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)
        (site_packages / "crash_with_msg.py").write_text(
            "import sys\nsys.stderr.write('fatal native init failure\\n')\nraise SystemExit(3)\n",
            encoding="utf-8",
        )
        (site_packages / "crash_silent.py").write_text(
            "raise SystemExit(3)\n",
            encoding="utf-8",
        )
        build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=1,
        )

        with pytest.raises(build_venv.VenvBuildError) as exc_msg:
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("crash_with_msg",),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )
        err_msg = str(exc_msg.value)
        assert "exit 3" in err_msg
        assert "fatal native init failure" in err_msg
        assert "crash_with_msg" in err_msg
        assert "# destroy " not in err_msg

        with pytest.raises(build_venv.VenvBuildError) as exc_silent:
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("crash_silent",),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )
        err_silent = str(exc_silent.value)
        assert "exit 3" in err_silent
        assert "crash_silent" in err_silent

    def test_compile_release_bytecode_refuses_missing_dirs_bad_mode_and_syntax_error(
        self, tmp_path: Path
    ) -> None:
        release_dir, _stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)

        with pytest.raises(build_venv.VenvBuildError, match="invalidation mode"):
            build_venv.compile_release_bytecode(
                release_dir,
                invalidation_mode="bogus",
                python_executable=Path(sys.executable),
                workers=1,
            )

        incomplete = tmp_path / "incomplete"
        (incomplete / "venv" / "lib").mkdir(parents=True)
        with pytest.raises(build_venv.VenvBuildError, match="missing library directory"):
            build_venv.compile_release_bytecode(
                incomplete,
                python_executable=Path(sys.executable),
                workers=1,
            )

        (site_packages / "broken_syntax.py").write_text("def broken(:\n", encoding="utf-8")
        with pytest.raises(build_venv.VenvBuildError, match="bytecode compilation failed"):
            build_venv.compile_release_bytecode(
                release_dir,
                python_executable=Path(sys.executable),
                workers=1,
            )

    def test_compile_release_bytecode_forwards_tmpdir_to_compileall(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release_dir, _stdlib_dir, _site_packages = _make_synthetic_release_tree(tmp_path)
        custom_tmp = tmp_path / "custom-tmp"
        custom_tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(custom_tmp))

        seen_env: dict[str, str] = {}

        def fake_run(
            cmd: list[str], *, env: dict[str, str], **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            seen_env.update(env)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(build_venv.subprocess, "run", fake_run)
        build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=0,
        )
        assert seen_env.get("TMPDIR") == str(custom_tmp)

    def test_verify_release_bytecode_handles_namespace_packages_and_unwitnessed_trace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release_dir, _stdlib_dir, site_packages = _make_synthetic_release_tree(tmp_path)
        ns_pkg = site_packages / "ns_station"
        ns_pkg.mkdir()
        (ns_pkg / "worker.py").write_text("OK = True\n", encoding="utf-8")

        # Namespace package itself has no __init__.py; uncompiled submodule still fails.
        with pytest.raises(build_venv.VenvBuildError, match=r"ns_station\.worker"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("ns_station.worker",),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )

        build_venv.compile_release_bytecode(
            release_dir,
            python_executable=Path(sys.executable),
            workers=1,
        )
        summary = build_venv.verify_release_bytecode(
            release_dir=release_dir,
            required_modules=("ns_station.worker",),
            python_executable=Path(sys.executable),
            extra_sys_path=(site_packages,),
        )
        assert summary["ok"] is True
        assert summary["modules_checked"] == 1

        # Rule 3: if -v trace fails to witness a .pyc load, verification must fail rather than pass.
        monkeypatch.setattr(build_venv, "_parse_verbose_import_trace", lambda *_a: ({}, set()))
        with pytest.raises(build_venv.VenvBuildError, match="did not witness"):
            build_venv.verify_release_bytecode(
                release_dir=release_dir,
                required_modules=("ns_station.worker",),
                python_executable=Path(sys.executable),
                extra_sys_path=(site_packages,),
            )

    def test_build_release_venv_compiles_bytecode_after_uv_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paths = build_venv.release_paths(
            tmp_path,
            "0.13.0",
            "0123456789abcdef0123456789abcdef01234567",
        )
        events: list[str] = []

        monkeypatch.setattr(build_venv, "_resolve_uv", lambda _bin: "/usr/local/bin/uv")

        def fake_install_python(**_kwargs: Any) -> Path:
            events.append("install_standalone_python")
            return paths.python_dir / "bin" / "python3"

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            events.append(f"uv:{cmd[1]}")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_compile(release_dir: Path, **_kwargs: Any) -> dict[str, Any]:
            assert release_dir == paths.release_dir
            events.append("compile_release_bytecode")
            return {"invalidation_mode": "unchecked-hash", "compiled_dirs": []}

        monkeypatch.setattr(build_venv, "install_standalone_python", fake_install_python)
        monkeypatch.setattr(build_venv.subprocess, "run", fake_run)
        monkeypatch.setattr(build_venv, "compile_release_bytecode", fake_compile)

        build_venv.build_release_venv(
            repo_root=tmp_path,
            paths=paths,
            uv_bin="uv",
            python_version="3.14",
            offline=True,
        )
        assert events == ["install_standalone_python", "uv:sync", "compile_release_bytecode"]

    def test_verify_release_venv_checks_stdlib_and_venv_bytecode_and_reports_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = Path(sys.base_prefix).resolve()
        if base in {Path("/usr"), Path("/usr/local")} or not (base / "bin").is_dir():
            pytest.skip("requires standalone CPython base_prefix")

        paths = build_venv.release_paths(
            tmp_path,
            "0.13.0",
            "0123456789abcdef0123456789abcdef01234567",
        )
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"

        # Build a genuine self-contained release tree from the local standalone CPython.
        shutil.copytree(base / "bin", paths.python_dir / "bin", symlinks=True)
        (paths.python_dir / "lib").mkdir(parents=True)
        for entry in (base / "lib").iterdir():
            if entry.name.startswith("libpython"):
                target = paths.python_dir / "lib" / entry.name
                if entry.is_symlink():
                    target.symlink_to(entry.readlink())
                else:
                    shutil.copy2(entry, target)
        shutil.copytree(base / "lib" / py_ver, paths.python_dir / "lib" / py_ver, symlinks=True)

        venv_bin = paths.venv_dir / "bin"
        site_packages = paths.venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        (venv_bin / "python").symlink_to(paths.python_dir / "bin" / py_ver)
        (venv_bin / "python3").symlink_to("python")
        (paths.venv_dir / "pyvenv.cfg").write_text(
            f"home = {paths.python_dir / 'bin'}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )

        # Install one synthetic console script and one synthetic package into the venv.
        script_path = venv_bin / "uvicorn"
        script_path.write_text(f"#!{venv_bin / 'python'}\nprint('ok')\n", encoding="utf-8")
        script_path.chmod(0o755)

        pkg_dir = site_packages / "synth_station"
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").write_text("from . import core\n", encoding="utf-8")
        (pkg_dir / "core.py").write_text("READY = True\n", encoding="utf-8")

        monkeypatch.setattr(build_venv, "STATION_PACKAGES", ())
        monkeypatch.setattr(build_venv, "EXCLUDED_PACKAGES", ())
        monkeypatch.setattr(build_venv, "required_console_scripts", lambda _root: ("uvicorn",))
        monkeypatch.setattr(
            build_venv,
            "required_imports",
            lambda _root: ("synth_station", "synth_station.core", "json"),
        )
        monkeypatch.setattr(build_venv, "verify_tree_abi", lambda *_a, **_kw: (0, []))

        # Before compilation: verify_release_venv MUST fail, and run_import_probe MUST NOT
        # write .pyc files into the release tree while running.
        core_pyc = Path(importlib.util.cache_from_source(str(pkg_dir / "core.py")))
        assert not core_pyc.exists()
        with pytest.raises(build_venv.VenvBuildError, match="synth_station"):
            build_venv.verify_release_venv(repo_root=_ROOT, paths=paths)
        assert not core_pyc.exists()

        # After compiling the entire release tree (both python/lib and venv/lib):
        build_venv.compile_release_bytecode(paths.release_dir, workers=1)
        summary = build_venv.verify_release_venv(repo_root=_ROOT, paths=paths)
        assert summary["ok"] is True
        bc = summary["bytecode_verification"]
        assert bc["ok"] is True
        assert bc["invalidation_mode"] == "unchecked-hash"
        assert bc["dont_write_bytecode"] is True
        assert bc["compiled_from_source"] == 0
        assert bc["stdlib_modules_checked"] > 0
        assert bc["venv_modules_checked"] >= 2
        assert bc["modules_checked"] == bc["stdlib_modules_checked"] + bc["venv_modules_checked"]

        # Removing a single .pyc from venv causes verify_release_venv to fail naming that module.
        core_pyc.unlink()
        with pytest.raises(build_venv.VenvBuildError, match=r"synth_station\.core"):
            build_venv.verify_release_venv(repo_root=_ROOT, paths=paths)
        assert not core_pyc.exists()
