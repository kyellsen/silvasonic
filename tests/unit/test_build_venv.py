"""Unit tests for ``scripts/build_venv.py``, processor packaging, and CI ``venv-proof``.

Covers:
- R1: CLI argument parsing, final-path construction
  (``/opt/silvasonic/releases/<version>+<sha>/{python,venv}``), station package
  selection and exclusion of ``silvasonic-fleet`` / ``silvasonic-db-viewer`` /
  ``silvasonic-test-utils``, self-containment checks, console entry point checks,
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

import json
import os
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
        assert {"silvasonic-fleet", "silvasonic-db-viewer", "silvasonic-test-utils"} == excluded
        # Deleted Python Recorder package is absent from the workspace and exclusion list.
        assert "silvasonic-recorder" not in station
        assert "silvasonic-recorder" not in excluded

        # Every workspace member on disk belongs to either station or excluded.
        discovered: set[str] = set()
        for pyproject in (
            *(_ROOT / "packages").glob("*/pyproject.toml"),
            *(_ROOT / "services").glob("*/pyproject.toml"),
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
            "silvasonic.processor",
            "silvasonic.birdnet",
            "silvasonic.bats",
            "silvasonic.fleet_agent",
            "silvasonic.network_helper",
            "silvasonic.core.database.migrate",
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

    def test_ci_exposes_tier_and_conditions_venv_proof_on_full_tier_only(self) -> None:
        workflow: dict[str, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]

        # Job `ci` exposes its computed tier without changing existing jobs' needs.
        assert jobs["ci"]["outputs"] == {"tier": "${{ steps.tier.outputs.tier }}"}
        for existing_job in ("changes", "ci", "web", "rust", "release"):
            needs = jobs[existing_job].get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            assert "venv-proof" not in needs

        # Standalone venv-proof job runs directly on ubuntu-24.04-arm on full tier only.
        assert "venv-proof" in jobs
        vp = jobs["venv-proof"]
        assert "container" not in vp
        assert vp["runs-on"] == "ubuntu-24.04-arm"
        assert vp["permissions"] == {"contents": "read"}
        vp_needs = vp["needs"] if isinstance(vp["needs"], list) else [vp["needs"]]
        assert "ci" in vp_needs
        assert vp["if"] == "needs.ci.outputs.tier == 'full'"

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
