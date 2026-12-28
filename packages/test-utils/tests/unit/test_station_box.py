"""Unit tests for the station-in-a-box helper (``silvasonic.test_utils.station_box``).

Covers every pure, Podman-free part of the helper (R1, R2, R3, R4, R7):
- deterministic content keys for the box image, builder image, and Stage 2 bundle;
- Podman command construction (systemd PID 1, no host ports, no shared state, isolation);
- systemd state, unit property, unit list, JSON stdout, and accept_station.py parsers;
- Stage 2 bundle repacking (second release under another commit id without a second build,
  stand-in offline models cache, failing-service bundle, schema-upgrade bundle);
- syntax checks and dry calls for every shell and Python script that runs inside the box.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
import py_compile
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    DEBIAN13_IMAGE,
    RUST_DEBIAN13_IMAGE,
    BoxError,
    StationBox,
    build_image_cmd,
    classify_accept_station_result,
    compute_box_image_key,
    compute_builder_image_key,
    compute_bundle_content_key,
    compute_derived_cache_key,
    cp_to_cmd,
    create_failing_service_bundle,
    create_previous_schema_bundle,
    create_schema_upgrade_bundle,
    create_standin_models_cache,
    derive_second_commit,
    ensure_box_image,
    ensure_derived_bundles,
    exec_cmd,
    find_derived_bundles,
    journal_cmd,
    kill_cmd,
    parse_json_stdout,
    parse_systemd_state,
    parse_unit_list,
    parse_unit_properties,
    reap_process,
    repack_bundle,
    require_base_image,
    resolve_prebuilt_bundle,
    rm_cmd,
    run_container_cmd,
    start_cmd,
    verify_standin_recorder_state,
    web_build_is_fresh,
)
from silvasonic.test_utils.station_box.box import ASSETS_DIR, image_exists_for_arch
from silvasonic.test_utils.station_box.bundle import _retag_member_bytes, acquire_lock_bounded

_REPO_ROOT = Path(__file__).resolve().parents[4]
_STAGE2_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "stage2-bundle.yml"


def _compress_zstd(raw: bytes) -> bytes:
    """Compress raw tar bytes with stdlib compression.zstd or zstd CLI."""
    try:
        from compression import zstd as stdlib_zstd

        result: bytes = stdlib_zstd.compress(raw)
        return result
    except ImportError:
        proc = subprocess.run(
            ["zstd", "-q", "-c"],
            input=raw,
            capture_output=True,
            check=True,
        )
        return proc.stdout


def _decompress_zstd(data: bytes) -> bytes:
    """Decompress zstd bytes with stdlib compression.zstd or zstd CLI."""
    try:
        from compression import zstd as stdlib_zstd

        result: bytes = stdlib_zstd.decompress(data)
        return result
    except ImportError:
        proc = subprocess.run(
            ["zstd", "-q", "-d", "-c"],
            input=data,
            capture_output=True,
            check=True,
        )
        return proc.stdout


def _make_synthetic_stage2_bundle(
    dest_dir: Path,
    *,
    version: str = "0.9.5",
    commit: str = "1111111122222222333333334444444455555555",
    min_schema_version: int = 7,
    include_release_id_in_binary: bool = True,
    include_release_id_in_helper_binary: bool = True,
    operator_scripts: tuple[str, ...] = ("install.py", "migrate_station.py", "recorder_check.py"),
) -> Path:
    """Create a minimal but structurally valid Stage 2 .tar.zst bundle for unit tests."""
    release_id = f"{version}+{commit[:8]}"
    binary_payload = (
        f"\x7fELF\x02\x01\x01\x00FAKE_BINARY_PREFIX_{release_id}_SUFFIX\x00".encode()
        if include_release_id_in_binary
        else b"\x7fELF\x02\x01\x01\x00NO_VERSION_HERE\x00"
    )
    helper_payload = (
        f"\x7fELF\x02\x01\x01\x00FAKE_HELPER_PREFIX_{release_id}_SUFFIX\x00".encode()
        if include_release_id_in_helper_binary
        else b"\x7fELF\x02\x01\x01\x00NO_HELPER_VERSION_HERE\x00"
    )
    site_mig_prefix = "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations"
    files: dict[str, tuple[bytes, bool, str]] = {
        "bin/silvasonic-recorder": (binary_payload, True, "binary"),
        "bin/silvasonic-network-helper": (helper_payload, True, "binary"),
        "release.env": (f"SILVASONIC_RELEASE_VERSION={release_id}\n".encode(), False, "config"),
        "python/bin/python3.14": (b"#!/bin/sh\nexit 0\n", True, "python_env"),
        "venv/bin/python": (b"#!/bin/sh\nexit 0\n", True, "python_env"),
        "venv/bin/uvicorn": (
            f"#!/opt/silvasonic/releases/{release_id}/venv/bin/python\nprint('ok')\n".encode(),
            True,
            "python_env",
        ),
        "venv/pyvenv.cfg": (
            f"home = /opt/silvasonic/releases/{release_id}/python/bin\n"
            "include-system-site-packages = false\n".encode(),
            False,
            "python_env",
        ),
        "web/index.html": (b"<!doctype html><title>Silvasonic</title>\n", False, "web_bundle"),
        "share/openapi.yaml": (b"openapi: 3.1.0\n", False, "contract"),
        "share/config/defaults.yml": (b"station: {}\n", False, "config"),
        "deploy/native/stage2/systemd/silvasonic-api.service": (
            b"[Unit]\nDescription=API\n\n[Service]\n"
            b"ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.api\n",
            False,
            "systemd_unit",
        ),
    }
    for name in operator_scripts:
        files[f"deploy/native/{name}"] = (b"#!/usr/bin/env python3\n", True, "other")
    for num in range(1, min_schema_version + 1):
        files[f"{site_mig_prefix}/{num:04d}_step_{num}.sql"] = (
            f"CREATE TABLE t_{num} (id INTEGER PRIMARY KEY);\n".encode(),
            False,
            "python_env",
        )

    artifacts = [
        {
            "path": rel,
            "kind": kind,
            "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "executable": is_exec,
        }
        for rel, (payload, is_exec, kind) in sorted(files.items())
    ]
    manifest: dict[str, Any] = {
        "contract_version": 1,
        "version": version,
        "commit": commit,
        "built_at": "2026-12-21T00:00:00Z",
        "target_arch": "x86_64",
        "target_os": "debian-13",
        "min_schema_version": min_schema_version,
        "contracts": {"release-manifest": "1.1.0"},
        "artifacts": artifacts,
        "models": [
            {
                "id": "orig-model",
                "path": "birdnet/orig.onnx",
                "source_url": "https://example.invalid/orig.onnx",
                "size_bytes": 4,
                "sha256": hashlib.sha256(b"orig").hexdigest(),
                "license": "MIT",
            }
        ],
    }
    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        rows = [
            (rel, payload, 0o755 if is_exec else 0o644)
            for rel, (payload, is_exec, _kind) in files.items()
        ]
        rows.append(("manifest.json", manifest_bytes, 0o644))
        rows.sort(key=lambda r: r[0])
        for rel, payload, mode in rows:
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))

    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"silvasonic-{release_id}-linux-amd64.tar.zst"
    out.write_bytes(_compress_zstd(buf.getvalue()))
    return out


def _read_bundle_members(tarball: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    raw = _decompress_zstd(tarball.read_bytes())
    members: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fh = tf.extractfile(member)
                assert fh is not None
                members[member.name] = fh.read()
    manifest = json.loads(members["manifest.json"].decode("utf-8"))
    return manifest, members


@pytest.mark.unit
class TestPinnedDigestsAndContentKeys:
    """R1 & R2: pinned Debian 13 digests match stage2-bundle.yml and keys track inputs."""

    def test_pinned_images_match_stage2_bundle_workflow(self) -> None:
        workflow_text = _STAGE2_WORKFLOW.read_text(encoding="utf-8")
        assert f"DEBIAN13_IMAGE: {DEBIAN13_IMAGE}" in workflow_text
        assert f"RUST_DEBIAN13_IMAGE: {RUST_DEBIAN13_IMAGE}" in workflow_text

        box_cf = (ASSETS_DIR / "Containerfile.box").read_text(encoding="utf-8")
        builder_cf = (ASSETS_DIR / "Containerfile.builder").read_text(encoding="utf-8")
        assert DEBIAN13_IMAGE in box_cf
        assert RUST_DEBIAN13_IMAGE in builder_cf

    def test_box_and_builder_image_keys_are_deterministic_and_sensitive(
        self, tmp_path: Path
    ) -> None:
        k1 = compute_box_image_key(arch="amd64")
        k2 = compute_box_image_key(arch="amd64")
        assert k1 == k2
        assert re.fullmatch(r"[0-9a-f]{16}", k1)
        # D1: image key must include the target architecture.
        assert compute_box_image_key(arch="arm64") != k1

        b1 = compute_builder_image_key(arch="amd64")
        b2 = compute_builder_image_key(arch="amd64")
        assert b1 == b2
        assert re.fullmatch(r"[0-9a-f]{16}", b1)
        assert compute_builder_image_key(arch="arm64") != b1
        assert k1 != b1

        # Copy assets to tmp_path and mutate one byte to prove key sensitivity.
        alt_assets = tmp_path / "assets"
        alt_assets.mkdir()
        for src in ASSETS_DIR.iterdir():
            if src.is_file():
                (alt_assets / src.name).write_bytes(src.read_bytes())
        assert compute_box_image_key(arch="amd64", assets_dir=alt_assets) == k1
        (alt_assets / "udevadm_shim.sh").write_text("#!/bin/sh\nexit 0\n# mutated\n")
        assert compute_box_image_key(arch="amd64", assets_dir=alt_assets) != k1

    def test_bundle_content_key_tracks_inputs_and_ignores_unrelated_docs(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        (repo / "deploy" / "native").mkdir(parents=True)
        (repo / "scripts").mkdir(parents=True)
        (repo / "docs" / "notes").mkdir(parents=True)
        (repo / "pyproject.toml").write_text('[project]\nversion = "0.9.5"\n')
        (repo / "deploy" / "native" / "install.py").write_text("print('v1')\n")
        (repo / "scripts" / "build_release.py").write_text("# builder\n")
        (repo / "docs" / "notes" / "scratch.md").write_text("# note\n")

        k1 = compute_bundle_content_key(repo, arch="amd64")
        k2 = compute_bundle_content_key(repo, arch="amd64")
        assert k1 == k2

        # Unrelated docs change does not invalidate the bundle key.
        (repo / "docs" / "notes" / "scratch.md").write_text("# changed note\n")
        assert compute_bundle_content_key(repo, arch="amd64") == k1

        # Changing a bundle input or arch invalidates the key.
        (repo / "deploy" / "native" / "install.py").write_text("print('v2')\n")
        assert compute_bundle_content_key(repo, arch="amd64") != k1
        assert compute_bundle_content_key(repo, arch="arm64") != k1

    def test_bundle_content_key_ignores_files_the_web_build_generates(self, tmp_path: Path) -> None:
        """The first web build of a fresh clone must not move the key its bundle is stored under."""
        repo = tmp_path / "repo"
        (repo / "web" / "src" / "lib").mkdir(parents=True)
        (repo / "web" / "src" / "app.ts").write_text("export {}\n", encoding="utf-8")
        (repo / "web" / ".gitignore").write_text("src/lib/paraglide\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        before = compute_bundle_content_key(repo, arch="amd64")

        generated = repo / "web" / "src" / "lib" / "paraglide"
        generated.mkdir()
        (generated / "messages.js").write_text("// generated\n", encoding="utf-8")
        assert compute_bundle_content_key(repo, arch="amd64") == before

        # A new source file nobody has added yet is still an input.
        (repo / "web" / "src" / "new.ts").write_text("export {}\n", encoding="utf-8")
        assert compute_bundle_content_key(repo, arch="amd64") != before

    def test_bundle_content_key_changes_when_containerfile_builder_changes(
        self, tmp_path: Path
    ) -> None:
        """L4: editing Containerfile.builder (e.g. apt packages) invalidates the bundle key."""
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "build_release.py").write_text("# builder\n", encoding="utf-8")
        cf = tmp_path / "Containerfile.builder"
        cf.write_bytes((ASSETS_DIR / "Containerfile.builder").read_bytes())

        k1 = compute_bundle_content_key(repo, arch="amd64", builder_containerfile=cf)
        cf.write_text(
            cf.read_text(encoding="utf-8") + "\n# extra apt package\n",
            encoding="utf-8",
        )
        k2 = compute_bundle_content_key(repo, arch="amd64", builder_containerfile=cf)
        assert k2 != k1

    def test_bundle_and_slot_image_keys_change_when_network_helper_source_changes(
        self, tmp_path: Path
    ) -> None:
        """R6: editing crates/silvasonic-network-helper busts both bundle and slot image keys."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import compute_slot_rehearsal_key

        repo = tmp_path / "repo"
        helper_src = repo / "crates" / "silvasonic-network-helper" / "src"
        helper_src.mkdir(parents=True)
        main_rs = helper_src / "main.rs"
        build_rs = repo / "crates" / "silvasonic-network-helper" / "build.rs"
        main_rs.write_text("fn main() {}\n", encoding="utf-8")
        build_rs.write_text("fn main() {}\n", encoding="utf-8")

        b1 = compute_bundle_content_key(repo, arch="amd64")
        s1 = compute_slot_rehearsal_key(repo, arch="amd64", bundle_key=b1, cert_sha256="a" * 64)

        # Changing Rust source busts both bundle cache key and slot image/bundle key.
        main_rs.write_text("fn main() { /* changed */ }\n", encoding="utf-8")
        b2 = compute_bundle_content_key(repo, arch="amd64")
        s2 = compute_slot_rehearsal_key(repo, arch="amd64", bundle_key=b2, cert_sha256="a" * 64)
        assert b2 != b1
        assert s2 != s1

        # Changing build.rs also busts both keys.
        build_rs.write_text(
            'fn main() { println!("cargo:rerun-if-env-changed=X"); }\n', encoding="utf-8"
        )
        b3 = compute_bundle_content_key(repo, arch="amd64")
        s3 = compute_slot_rehearsal_key(repo, arch="amd64", bundle_key=b3, cert_sha256="a" * 64)
        assert b3 != b2
        assert s3 != s2

    def test_web_build_freshness_rejects_stale_build_and_accepts_fresh(
        self, tmp_path: Path
    ) -> None:
        """L1: stale web/build older than web/ sources is rejected."""
        repo = tmp_path / "repo"
        src_file = repo / "web" / "src" / "App.svelte"
        build_idx = repo / "web" / "build" / "index.html"
        src_file.parent.mkdir(parents=True)
        src_file.write_text("<h1>v1</h1>\n", encoding="utf-8")
        assert web_build_is_fresh(repo) is False

        build_idx.parent.mkdir(parents=True)
        build_idx.write_text("<!doctype html>\n", encoding="utf-8")
        os.utime(src_file, (1_700_000_000, 1_700_000_000))
        os.utime(build_idx, (1_700_000_100, 1_700_000_100))
        assert web_build_is_fresh(repo) is True

        # Source newer than build/index.html -> stale.
        os.utime(src_file, (1_700_000_200, 1_700_000_200))
        assert web_build_is_fresh(repo) is False

    def test_derived_cache_key_tracks_base_bundle_and_repacker_code(self, tmp_path: Path) -> None:
        """L4: derived bundle cache key tracks both the base tarball and bundle.py."""
        tb = tmp_path / "base.tar.zst"
        tb.write_bytes(b"base-v1")
        mod = tmp_path / "bundle.py"
        mod.write_text("# repacker v1\n", encoding="utf-8")

        k1 = compute_derived_cache_key(tb, bundle_module=mod)
        assert k1 == compute_derived_cache_key(tb, bundle_module=mod)

        mod.write_text("# repacker v2\n", encoding="utf-8")
        k2 = compute_derived_cache_key(tb, bundle_module=mod)
        assert k2 != k1

        tb.write_bytes(b"base-v2")
        k3 = compute_derived_cache_key(tb, bundle_module=mod)
        assert k3 != k2


@pytest.mark.unit
class TestPodmanCommandBuilders:
    """R1: Podman commands enforce systemd PID 1, no host ports, and full isolation."""

    def test_run_container_cmd_uses_systemd_no_ports_no_shared_state(self) -> None:
        cmd = run_container_cmd(
            image="localhost/silvasonic-box:abc123-amd64",
            name="silvasonic-box-case1",
            owner_label="box-test-1",
            arch="amd64",
        )
        assert cmd[:2] == ["podman", "run"]
        assert "-d" in cmd
        assert "--platform" in cmd and cmd[cmd.index("--platform") + 1] == "linux/amd64"
        assert "--systemd=always" in cmd
        assert "--network=none" in cmd
        assert "--name" in cmd and cmd[cmd.index("--name") + 1] == "silvasonic-box-case1"
        assert "--security-opt=seccomp=unconfined" in cmd
        assert "--security-opt=label=disable" in cmd
        for cap in ("SYS_ADMIN", "NET_ADMIN", "NET_BIND_SERVICE", "SYS_PTRACE"):
            assert f"--cap-add={cap}" in cmd
        # No host port publishing and no shared host bind mounts.
        for forbidden in ("-p", "--publish", "-P", "--publish-all", "-v", "--volume"):
            assert forbidden not in cmd
        assert cmd[-1] == "localhost/silvasonic-box:abc123-amd64"

    def test_build_exec_cp_kill_start_rm_journal_cmds(self, tmp_path: Path) -> None:
        cf = tmp_path / "Containerfile.box"
        b_cmd = build_image_cmd(
            image_tag="localhost/silvasonic-box:1-amd64",
            containerfile=cf,
            context_dir=tmp_path,
            arch="amd64",
        )
        assert b_cmd[:2] == ["podman", "build"]
        assert "--platform" in b_cmd and b_cmd[b_cmd.index("--platform") + 1] == "linux/amd64"
        assert "--pull=never" in b_cmd
        assert "-t" in b_cmd and "localhost/silvasonic-box:1-amd64" in b_cmd
        assert "-f" in b_cmd and str(cf) in b_cmd

        e_cmd = exec_cmd("box-1", ["systemctl", "status"], env={"FOO": "bar"})
        assert e_cmd == ["podman", "exec", "-e", "FOO=bar", "box-1", "systemctl", "status"]
        assert exec_cmd("box-1", ["cat"], interactive=True) == [
            "podman",
            "exec",
            "-i",
            "box-1",
            "cat",
        ]

        assert cp_to_cmd(tmp_path / "a.tar.zst", "box-1", "/root/a.tar.zst") == [
            "podman",
            "cp",
            str(tmp_path / "a.tar.zst"),
            "box-1:/root/a.tar.zst",
        ]
        assert kill_cmd("box-1") == ["podman", "kill", "--signal=SIGKILL", "box-1"]
        assert start_cmd("box-1") == ["podman", "start", "box-1"]
        assert rm_cmd("box-1") == ["podman", "rm", "-f", "box-1"]
        j_cmd = journal_cmd("box-1", lines=150)
        assert j_cmd[:3] == ["podman", "exec", "box-1"]
        assert "journalctl" in j_cmd and "150" in j_cmd

    def test_station_box_start_removes_container_when_boot_does_not_settle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: if wait_for_boot fails after podman run, start() removes the container."""
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["podman", "run"]:
                return subprocess.CompletedProcess(cmd, 0, "cid123\n", "")
            if "wait-boot" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "starting\n", "timeout")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        box = StationBox("localhost/silvasonic-box:test", case_name="boot-fail")
        with pytest.raises(BoxError, match="did not settle"):
            box.start(boot_timeout=1.0)

        rm_indices = [
            idx
            for idx, cmd in enumerate(calls)
            if cmd[:3] == ["podman", "rm", "-f"] and box.name in cmd
        ]
        journal_indices = [
            idx for idx, cmd in enumerate(calls) if "journalctl" in cmd and box.name in cmd
        ]
        assert rm_indices, calls
        # D4: journal must be collected BEFORE the failed container is removed.
        assert journal_indices, calls
        assert max(journal_indices) < min(rm_indices), calls

    def test_start_collects_journal_before_rm_even_on_unexpected_boot_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """D4: even if wait_for_boot raises before collecting, start() collects journal then rms."""
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["podman", "run"]:
                return subprocess.CompletedProcess(cmd, 0, "cid123\n", "")
            if "journalctl" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "BOOT_FAIL_JOURNAL_LINE\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        box = StationBox("localhost/silvasonic-box:test", case_name="boot-err")
        monkeypatch.setattr(
            box, "wait_for_boot", lambda **_kw: (_ for _ in ()).throw(BoxError("boom"))
        )
        with pytest.raises(BoxError) as exc_info:
            box.start(boot_timeout=1.0)

        assert "BOOT_FAIL_JOURNAL_LINE" in str(exc_info.value)
        assert box.last_journal is not None and "BOOT_FAIL_JOURNAL_LINE" in box.last_journal
        rm_idx = next(i for i, c in enumerate(calls) if c[:3] == ["podman", "rm", "-f"])
        j_idx = next(i for i, c in enumerate(calls) if "journalctl" in c)
        assert j_idx < rm_idx, calls

    def test_require_base_image_and_arch_check_with_fake_podman(self, tmp_path: Path) -> None:
        """D1 & D2: fake podman proves arch checking, manifest support, and never pulling."""
        log_file = tmp_path / "podman.log"
        mode_file = tmp_path / "mode.txt"
        fake_podman = tmp_path / "podman"
        fake_podman.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{log_file}"\n'
            f'mode="$(cat "{mode_file}")"\n'
            'if [ "$1" = "pull" ]; then\n'
            "    echo 'MUST NOT PULL' >&2\n"
            "    exit 99\n"
            "fi\n"
            'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
            '    case "$mode" in\n'
            '        match) echo "amd64"; exit 0 ;;\n'
            '        wrong_arch) echo "arm64"; exit 0 ;;\n'
            "        missing|manifest_match) exit 125 ;;\n"
            "    esac\n"
            "fi\n"
            'if [ "$1" = "manifest" ] && [ "$2" = "exists" ]; then\n'
            '    [ "$mode" = "manifest_match" ] && exit 0 || exit 1\n'
            "fi\n"
            'if [ "$1" = "manifest" ] && [ "$2" = "inspect" ]; then\n'
            "    # Real online podman falls back to the remote registry and returns\n"
            "    # the multi-arch index even when the image is missing or wrong-arch locally.\n"
            '    printf \'{"manifests":[{"platform":{"os":"linux","architecture":"amd64"}},'
            '{"platform":{"os":"linux","architecture":"arm64"}}]}\'\n'
            "    exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_podman.chmod(0o755)

        # 1. Matching arch passes and cached image check accepts it.
        mode_file.write_text("match", encoding="utf-8")
        require_base_image(DEBIAN13_IMAGE, arch="amd64", podman_bin=str(fake_podman))
        assert image_exists_for_arch(
            "localhost/silvasonic-box:tag", arch="amd64", podman_bin=str(fake_podman)
        )

        # 2. Wrong arch (arm64 on amd64) is refused with exact pull command, never pulled.
        mode_file.write_text("wrong_arch", encoding="utf-8")
        assert not image_exists_for_arch(
            "localhost/silvasonic-box:tag", arch="amd64", podman_bin=str(fake_podman)
        )
        with pytest.raises(BoxError) as wrong_exc:
            require_base_image(DEBIAN13_IMAGE, arch="amd64", podman_bin=str(fake_podman))
        assert f"podman pull --platform linux/amd64 {DEBIAN13_IMAGE}" in str(wrong_exc.value)
        assert "arm64" in str(wrong_exc.value)

        # 3. Missing image is refused with exact pull command, never pulled.
        mode_file.write_text("missing", encoding="utf-8")
        with pytest.raises(BoxError) as miss_exc:
            require_base_image(DEBIAN13_IMAGE, arch="amd64", podman_bin=str(fake_podman))
        assert f"podman pull --platform linux/amd64 {DEBIAN13_IMAGE}" in str(miss_exc.value)

        # 4. Local manifest list containing linux/amd64 passes.
        mode_file.write_text("manifest_match", encoding="utf-8")
        require_base_image(DEBIAN13_IMAGE, arch="amd64", podman_bin=str(fake_podman))

        # Never invoked `podman pull`.
        logged = log_file.read_text(encoding="utf-8")
        assert not any(line.startswith("pull ") for line in logged.splitlines()), logged

    def test_ensure_box_image_rejects_wrong_arch_after_build(self, tmp_path: Path) -> None:
        """H1 & D1: post-build inspect refuses an image built with the wrong architecture."""
        built_flag = tmp_path / "built.flag"
        fake_podman = tmp_path / "podman"
        fake_podman.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
            '    ref="$5"\n'
            f'    if [ "$ref" = "{DEBIAN13_IMAGE}" ]; then\n'
            '        echo "amd64"\n'
            "        exit 0\n"
            "    fi\n"
            f'    if [ -f "{built_flag}" ]; then\n'
            '        echo "arm64"\n'
            "        exit 0\n"
            "    fi\n"
            "    exit 125\n"
            "fi\n"
            'if [ "$1" = "build" ]; then\n'
            f'    touch "{built_flag}"\n'
            "    exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_podman.chmod(0o755)

        with pytest.raises(BoxError) as exc_info:
            ensure_box_image(
                arch="amd64",
                cache_root=tmp_path / "box-images",
                podman_bin=str(fake_podman),
            )
        msg = str(exc_info.value)
        assert "arm64" in msg and "amd64" in msg

    def test_acquire_lock_bounded_raises_box_error_on_timeout(self, tmp_path: Path) -> None:
        """R7: lock waits are bounded instead of blocking forever."""
        lock_file = tmp_path / "test.lock"
        with lock_file.open("w", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            with (
                lock_file.open("w", encoding="utf-8") as waiter,
                pytest.raises(BoxError, match="timed out"),
            ):
                acquire_lock_bounded(waiter, timeout_s=0.1, label="unit-lock")

    def test_ensure_and_find_derived_bundles_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: prepare derives all variants once; find_derived_bundles reads manifest only."""
        from silvasonic.test_utils.station_box import bundle as bundle_mod

        base_tb = _make_synthetic_stage2_bundle(tmp_path / "src")
        derived_base = tmp_path / "derived"
        manifest_path = ensure_derived_bundles(base_tb, derived_base=derived_base)
        assert manifest_path.is_file()

        # Once prepared, find_derived_bundles must not repack or decompress any tarball.
        def _forbid(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("derived bundle lookup must not repack or decompress tarballs")

        monkeypatch.setattr(bundle_mod, "repack_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_failing_service_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_schema_upgrade_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_previous_schema_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_standin_models_cache", _forbid)
        monkeypatch.setattr(bundle_mod, "read_bundle_info", _forbid)

        loaded = find_derived_bundles(base_tb, derived_base=derived_base)
        assert loaded.base_bundle == base_tb.resolve()
        assert loaded.models_cache.is_dir()
        assert loaded.release_a.tarball_path.is_file()
        assert loaded.release_b.tarball_path.is_file()
        assert loaded.release_b_failing.tarball_path.is_file()
        assert loaded.release_b_schema.tarball_path.is_file()
        assert loaded.release_prev is not None and loaded.release_prev.tarball_path.is_file()

        # Missing manifest raises BoxError cleanly.
        with pytest.raises(BoxError, match="prepare"):
            find_derived_bundles(
                base_tb,
                derived_base=tmp_path / "missing-derived",
                env={"SILVASONIC_BOX_DERIVED_MANIFEST": str(tmp_path / "nope.json")},
            )

    def test_verify_standin_recorder_state_accepts_recording_and_rejects_bad_states(self) -> None:
        """M2: reject stopped (MainPID=0), wrong release, or non-recording stand-in states."""
        rel_a = "0.9.5+11111111"
        rel_b = "0.9.5+22222222"
        good_props = {"ActiveState": "active", "SubState": "running", "MainPID": "421"}
        good_status = {"version": rel_a, "recorder": {"state": "recording"}}
        good_exe = f"/opt/silvasonic/releases/{rel_a}/venv/bin/python"

        assert (
            verify_standin_recorder_state(
                good_props, good_status, expected_release_id=rel_a, exe_path=good_exe
            )
            == 421
        )

        # MainPID=0 (stopped unit) must be rejected instead of passing pid != pid_before.
        with pytest.raises(BoxError, match="MainPID"):
            verify_standin_recorder_state(
                {**good_props, "MainPID": "0"},
                good_status,
                expected_release_id=rel_a,
                exe_path=good_exe,
            )

        with pytest.raises(BoxError, match="ActiveState"):
            verify_standin_recorder_state(
                {**good_props, "ActiveState": "inactive"},
                good_status,
                expected_release_id=rel_a,
            )

        with pytest.raises(BoxError, match="recording"):
            verify_standin_recorder_state(
                good_props,
                {"version": rel_a, "recorder": {"state": "standby"}},
                expected_release_id=rel_a,
            )

        with pytest.raises(BoxError, match=re.escape(rel_b)):
            verify_standin_recorder_state(
                good_props,
                good_status,
                expected_release_id=rel_b,
            )

        with pytest.raises(BoxError, match="exe"):
            verify_standin_recorder_state(
                good_props,
                good_status,
                expected_release_id=rel_a,
                exe_path=f"/opt/silvasonic/releases/{rel_b}/venv/bin/python",
            )

    def test_host_podman_calls_enforce_timeout_on_hung_podman(self, tmp_path: Path) -> None:
        """L3: host-side podman calls raise BoxError within their timeout on a hung podman."""
        slow_podman = tmp_path / "podman"
        slow_podman.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
            '    ref="$5"\n'
            f'    if [ "$ref" = "{DEBIAN13_IMAGE}" ]; then\n'
            '        echo "amd64"\n'
            "        exit 0\n"
            "    fi\n"
            "    exit 125\n"
            "fi\n"
            "exec sleep 10\n",
            encoding="utf-8",
        )
        slow_podman.chmod(0o755)

        box = StationBox(
            "localhost/silvasonic-box:test-amd64",
            case_name="hang",
            podman_bin=str(slow_podman),
            cmd_timeout=0.15,
        )
        with pytest.raises(BoxError, match="timed out"):
            box.start(boot_timeout=1.0)

        with pytest.raises(BoxError, match="timed out"):
            ensure_box_image(
                arch="amd64",
                cache_root=tmp_path / "cache",
                podman_bin=str(slow_podman),
                build_timeout=0.15,
            )

    def test_reap_process_kills_hung_child_without_raising(self) -> None:
        """L3: reap_process terminates a still-running child cleanly without masking errors."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        reap_process(proc, timeout=2.0)
        assert proc.poll() is not None


@pytest.mark.unit
class TestParsersAndClassification:
    """R1 & R4: pure parsing of systemd states, unit properties, JSON stdout, and accept results."""

    @pytest.mark.parametrize(
        ("stdout", "rc", "expected_state", "expected_ready"),
        [
            ("running\n", 0, "running", True),
            ("degraded\n", 1, "degraded", True),
            ("starting\n", 1, "starting", False),
            ("initializing\n", 1, "initializing", False),
            ("stopping\n", 1, "stopping", False),
            ("", 1, "unknown", False),
        ],
    )
    def test_parse_systemd_state(
        self, stdout: str, rc: int, expected_state: str, expected_ready: bool
    ) -> None:
        parsed = parse_systemd_state(stdout, rc)
        assert parsed.state == expected_state
        assert parsed.boot_settled is expected_ready

    def test_parse_unit_properties_and_unit_list(self) -> None:
        props = parse_unit_properties(
            "LoadState=loaded\n"
            "ActiveState=active\n"
            "SubState=running\n"
            "MainPID=421\n"
            "Environment=FOO=bar BAZ=qux\n"
        )
        assert props["LoadState"] == "loaded"
        assert props["MainPID"] == "421"
        assert props["Environment"] == "FOO=bar BAZ=qux"

        units = parse_unit_list(
            "silvasonic-api.service       loaded active running Silvasonic Station API\n"
            "silvasonic-bats.service      loaded active running Silvasonic Bats Worker\n"
            "silvasonic-fleet-agent.service loaded inactive dead Silvasonic Fleet Agent\n"
        )
        assert len(units) == 3
        assert units[0].unit == "silvasonic-api.service"
        assert units[0].load == "loaded"
        assert units[0].active == "active"
        assert units[0].sub == "running"
        assert units[2].active == "inactive"

    def test_parse_json_stdout_accepts_object_and_rejects_malformed(self) -> None:
        assert parse_json_stdout('{"ok": true, "stage": 2}\n', context="install") == {
            "ok": True,
            "stage": 2,
        }
        with pytest.raises(BoxError, match="install"):
            parse_json_stdout("not json", context="install")
        with pytest.raises(BoxError, match="install"):
            parse_json_stdout("[1, 2, 3]", context="install")

    def test_classify_accept_station_result(self) -> None:
        doc = {
            "ok": False,
            "checks": [
                {"name": "units", "ok": True},
                {"name": "status_files", "ok": True},
                {"name": "listeners", "ok": True},
                {"name": "resources", "ok": True},
                {"name": "host_files", "ok": True},
                {"name": "recorder", "ok": False, "issues": ["no mic"]},
                {"name": "api", "ok": False, "issues": ["recording_count 0 < 1"]},
                {"name": "gateway", "ok": True},
                {"name": "database", "ok": True},
            ],
        }
        summary = classify_accept_station_result(
            doc, expected_box_failures=frozenset({"recorder", "api"})
        )
        assert summary.failed == frozenset({"recorder", "api"})
        assert summary.unexpected_failures == frozenset()
        assert summary.passed == frozenset(
            {"units", "status_files", "listeners", "resources", "host_files", "gateway", "database"}
        )

        # An unexpected failure (e.g. units) must be surfaced immediately.
        bad = classify_accept_station_result(doc, expected_box_failures=frozenset({"recorder"}))
        assert bad.unexpected_failures == frozenset({"api"})


@pytest.mark.unit
class TestBundleRepacking:
    """R2 & R4: retagging a finished bundle without a second build, plus derived test bundles."""

    def test_derive_second_commit_differs_in_short_and_full_sha(self) -> None:
        c1 = "a1b2c3d4" + "0" * 32
        c2 = derive_second_commit(c1)
        assert re.fullmatch(r"[0-9a-f]{40}", c2)
        assert c2 != c1
        assert c2[:8] != c1[:8]

    def test_repack_bundle_retags_all_release_id_locations_and_hashes(self, tmp_path: Path) -> None:
        src = _make_synthetic_stage2_bundle(tmp_path / "src")
        new_commit = "aaaaaaaabbbbbbbbccccccccddddddddeeeeeeee"
        out = repack_bundle(src, tmp_path / "out", new_commit=new_commit)

        assert out.name == "silvasonic-0.9.5+aaaaaaaa-linux-amd64.tar.zst"
        manifest, members = _read_bundle_members(out)
        assert manifest["commit"] == new_commit
        assert (
            members["release.env"].decode("utf-8") == "SILVASONIC_RELEASE_VERSION=0.9.5+aaaaaaaa\n"
        )
        assert "/opt/silvasonic/releases/0.9.5+aaaaaaaa/python/bin" in members[
            "venv/pyvenv.cfg"
        ].decode("utf-8")
        assert members["venv/bin/uvicorn"].startswith(
            b"#!/opt/silvasonic/releases/0.9.5+aaaaaaaa/venv/bin/python\n"
        )
        assert b"0.9.5+aaaaaaaa" in members["bin/silvasonic-recorder"]
        assert b"0.9.5+11111111" not in members["bin/silvasonic-recorder"]
        assert b"0.9.5+aaaaaaaa" in members["bin/silvasonic-network-helper"]
        assert b"0.9.5+11111111" not in members["bin/silvasonic-network-helper"]

        # Every manifest artifact hash and size matches the actual tar member bytes.
        by_path = {a["path"]: a for a in manifest["artifacts"]}
        for rel, data in members.items():
            if rel == "manifest.json":
                continue
            entry = by_path[rel]
            assert entry["size_bytes"] == len(data), rel
            assert entry["sha256"] == hashlib.sha256(data).hexdigest(), rel

    def test_repack_bundle_refuses_binary_without_embedded_release_id(self, tmp_path: Path) -> None:
        src = _make_synthetic_stage2_bundle(tmp_path / "src", include_release_id_in_binary=False)
        with pytest.raises(BoxError, match="silvasonic-recorder"):
            repack_bundle(src, tmp_path / "out", new_commit="b" * 40)

    def test_repack_bundle_refuses_network_helper_binary_without_embedded_release_id(
        self, tmp_path: Path
    ) -> None:
        """R7: retagging refuses bin/silvasonic-network-helper without an embedded release id."""
        src = _make_synthetic_stage2_bundle(
            tmp_path / "src", include_release_id_in_helper_binary=False
        )
        with pytest.raises(BoxError, match="silvasonic-network-helper"):
            repack_bundle(src, tmp_path / "out", new_commit="b" * 40)

    def test_retag_refuses_a_release_id_compiled_into_instructions(self) -> None:
        """A compiler may load a short string as two overlapping 8-byte constants."""
        data = b"rodata 0.9.5+11111111 text \x48\xb90.9.5+11\x48\xb811111111"
        for binary_member in ("bin/silvasonic-recorder", "bin/silvasonic-network-helper"):
            with pytest.raises(BoxError, match="compiled into"):
                _retag_member_bytes(
                    binary_member,
                    data,
                    old_release_id="0.9.5+11111111",
                    new_release_id="0.9.5+aaaaaaaa",
                )

    def test_standin_models_cache_and_repack(self, tmp_path: Path) -> None:
        src = _make_synthetic_stage2_bundle(tmp_path / "src")
        models, cache_dir = create_standin_models_cache(tmp_path / "models-cache")
        assert len(models) == 2
        assert all(m["source_url"].startswith("https://127.0.0.1:1/") for m in models)

        # Verify direct file and archive member exist and match manifest hashes.
        direct = next(m for m in models if "archive_url" not in m)
        direct_file = cache_dir / direct["path"]
        assert direct_file.is_file()
        assert hashlib.sha256(direct_file.read_bytes()).hexdigest() == direct["sha256"]

        archived = next(m for m in models if "archive_url" in m)
        whl_name = archived["archive_url"].rsplit("/", 1)[-1]
        whl_path = cache_dir / whl_name
        assert whl_path.is_file()
        assert hashlib.sha256(whl_path.read_bytes()).hexdigest() == archived["archive_sha256"]
        with zipfile.ZipFile(whl_path) as zf:
            member_bytes = zf.read(archived["archive_member"])
            assert hashlib.sha256(member_bytes).hexdigest() == archived["sha256"]

        out = repack_bundle(src, tmp_path / "out", models_override=models)
        manifest, _ = _read_bundle_members(out)
        assert manifest["models"] == models

    def test_create_failing_service_and_schema_upgrade_bundles(self, tmp_path: Path) -> None:
        src = _make_synthetic_stage2_bundle(tmp_path / "src", min_schema_version=7)

        bad = create_failing_service_bundle(
            src,
            tmp_path / "bad",
            new_commit="cccccccc11111111222222223333333344444444",
            unit_name="silvasonic-api.service",
        )
        bad_mf, bad_members = _read_bundle_members(bad)
        unit_text = bad_members["deploy/native/stage2/systemd/silvasonic-api.service"].decode()
        assert "ExecStart=/bin/false" in unit_text
        bad_entry = next(
            a
            for a in bad_mf["artifacts"]
            if a["path"] == "deploy/native/stage2/systemd/silvasonic-api.service"
        )
        assert bad_entry["sha256"] == hashlib.sha256(unit_text.encode()).hexdigest()

        upg = create_schema_upgrade_bundle(
            src,
            tmp_path / "upg",
            new_commit="dddddddd11111111222222223333333344444444",
        )
        upg_mf, upg_members = _read_bundle_members(upg)
        assert upg_mf["min_schema_version"] == 8
        mig_rel = (
            "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations/"
            "0008_box_schema_probe.sql"
        )
        assert mig_rel in upg_members
        assert "CREATE TABLE _box_schema_probe" in upg_members[mig_rel].decode()
        assert any(a["path"] == mig_rel for a in upg_mf["artifacts"])

    def test_create_previous_schema_bundle_drops_latest_migration_and_decrements_schema(
        self, tmp_path: Path
    ) -> None:
        """L5: derive a schema-(N-1) bundle to cross the real N-1 -> N migration backwards."""
        src = _make_synthetic_stage2_bundle(tmp_path / "src", min_schema_version=7)
        prev = create_previous_schema_bundle(
            src,
            tmp_path / "prev",
            new_commit="eeeeeeee11111111222222223333333344444444",
        )
        prev_mf, prev_members = _read_bundle_members(prev)
        assert prev_mf["min_schema_version"] == 6
        dropped = (
            "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations/0007_step_7.sql"
        )
        kept = (
            "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations/0006_step_6.sql"
        )
        assert dropped not in prev_members
        assert kept in prev_members
        by_path = {a["path"]: a for a in prev_mf["artifacts"]}
        assert dropped not in by_path
        assert kept in by_path
        for rel, data in prev_members.items():
            if rel == "manifest.json":
                continue
            assert by_path[rel]["sha256"] == hashlib.sha256(data).hexdigest(), rel

    def test_resolve_prebuilt_bundle_env(self, tmp_path: Path) -> None:
        assert resolve_prebuilt_bundle(env={}) is None
        bundle = tmp_path / "prebuilt.tar.zst"
        bundle.write_bytes(b"stub")
        assert resolve_prebuilt_bundle(env={"SILVASONIC_BOX_BUNDLE": str(bundle)}) == bundle
        with pytest.raises(BoxError, match="SILVASONIC_BOX_BUNDLE"):
            resolve_prebuilt_bundle(
                env={"SILVASONIC_BOX_BUNDLE": str(tmp_path / "missing.tar.zst")}
            )


@pytest.mark.unit
class TestInBoxScriptsSyntaxAndDryCalls:
    """Out-of-reach verification: syntax-check and dry-call every shell & Python asset."""

    @pytest.mark.parametrize("script_name", ["box_init.sh", "udevadm_shim.sh", "kill_hook.sh"])
    def test_shell_scripts_pass_sh_syntax_check(self, script_name: str) -> None:
        script = ASSETS_DIR / script_name
        assert script.is_file()
        proc = subprocess.run(
            ["sh", "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stderr

    @pytest.mark.parametrize(
        "script_name",
        ["standin_recorder.py", "box_event_wait.py", "box_db_continuity.py"],
    )
    def test_python_scripts_pass_compile_check(self, script_name: str, tmp_path: Path) -> None:
        script = ASSETS_DIR / script_name
        assert script.is_file()
        py_compile.compile(str(script), cfile=str(tmp_path / f"{script_name}c"), doraise=True)

    def test_box_db_continuity_preserves_rows_across_real_migration_and_catches_fault(
        self, tmp_path: Path
    ) -> None:
        """M1: product migrator + continuity helper prove data survives N-1->N and catch loss."""
        import sqlite3

        from silvasonic.core.database.schema import migrate as run_schema_migrate
        from silvasonic.core.database.schema import migrations as load_real_migrations

        continuity_script = ASSETS_DIR / "box_db_continuity.py"
        assert continuity_script.is_file()

        all_migs = load_real_migrations()
        assert len(all_migs) >= 2
        prev_migs = all_migs[:-1]
        db_path = tmp_path / "station.db"

        # 1. Build a genuine N-1 database using the product's schema migrator.
        con = sqlite3.connect(str(db_path))
        try:
            run_schema_migrate(con, prev_migs)
            con.commit()
        finally:
            con.close()

        # 2. Seed known rows into recordings, detections, and settings via the box helper.
        seed_res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(continuity_script),
                "seed",
                "--database",
                str(db_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert seed_res.returncode == 0, seed_res.stderr
        expected_json = tmp_path / "expected.json"
        expected_json.write_text(seed_res.stdout, encoding="utf-8")
        snapshot = json.loads(seed_res.stdout)
        assert len(snapshot["recordings"]) >= 2
        assert len(snapshot["detections"]) >= 1
        assert "box_continuity" in snapshot["settings"]

        # 3. Apply the real latest migration (N-1 -> N) over the populated database.
        con = sqlite3.connect(str(db_path))
        try:
            run_schema_migrate(con, all_migs)
            con.commit()
        finally:
            con.close()

        verify_ok = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(continuity_script),
                "verify",
                "--database",
                str(db_path),
                "--expected",
                str(expected_json),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_ok.returncode == 0, verify_ok.stderr

        # 4. Seeded fault: a buggy migration that drops a recording row must make verify fail.
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("DELETE FROM detections")
            con.execute(
                "DELETE FROM recordings WHERE id = ?",
                (next(iter(snapshot["recordings"])),),
            )
            con.commit()
        finally:
            con.close()

        verify_fail = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(continuity_script),
                "verify",
                "--database",
                str(db_path),
                "--expected",
                str(expected_json),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_fail.returncode != 0
        assert "recordings" in verify_fail.stderr or "detections" in verify_fail.stderr

    @pytest.mark.parametrize("missing", [None, "recorder_check.py"])
    def test_stage_tarball_inline_extract_snippet_dry_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str | None
    ) -> None:
        """Dry-call stage_tarball's inline snippet; a bundle without an operator script fails."""
        scripts = ("install.py", "migrate_station.py", "recorder_check.py")
        src = _make_synthetic_stage2_bundle(
            tmp_path / "src", operator_scripts=tuple(n for n in scripts if n != missing)
        )
        out_dir = tmp_path / "staged"
        out_dir.mkdir()
        captured: list[list[str]] = []

        box = StationBox("localhost/silvasonic-box:test-amd64", case_name="stage-dry")
        monkeypatch.setattr(box, "copy_in", lambda _h, _c: None)

        def fake_exec(cmd: list[str], **_kwargs: Any) -> Any:
            captured.append(list(cmd))
            if cmd[:4] == ["python3", "-I", "-B", "-c"]:
                snippet = (
                    cmd[4]
                    .replace(f"/root/silvasonic-release/{src.name}", str(src))
                    .replace("/root/silvasonic-release", str(out_dir))
                )
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", snippet],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise BoxError(proc.stderr)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(box, "exec", fake_exec)
        if missing is not None:
            with pytest.raises(BoxError, match=missing):
                box.stage_tarball(src, refresh_scripts=True)
            return
        box.stage_tarball(src, refresh_scripts=True)

        assert any(cmd[:4] == ["python3", "-I", "-B", "-c"] for cmd in captured)
        for name in scripts:
            assert (out_dir / name).read_text(encoding="utf-8").startswith("#!/usr/bin/env")

    def test_box_init_prepares_mounts_and_controllers_before_systemd(self, tmp_path: Path) -> None:
        """Without it services get no credentials, and an early exec costs every memory reading."""
        containerfile = (ASSETS_DIR / "Containerfile.box").read_text(encoding="utf-8")
        assert 'CMD ["/usr/local/lib/silvasonic-box/box_init.sh"]' in containerfile

        log = tmp_path / "log"
        for name in ("mount", "init"):
            tool = tmp_path / name
            tool.write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n', encoding="utf-8")
            tool.chmod(0o755)
        cgroup = tmp_path / "cgroup"
        cgroup.mkdir()

        def boot(controllers: str) -> subprocess.CompletedProcess[str]:
            (cgroup / "cgroup.controllers").write_text(f"{controllers}\n", encoding="utf-8")
            return subprocess.run(
                ["sh", str(ASSETS_DIR / "box_init.sh")],
                env={
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "BOX_CGROUP_ROOT": str(cgroup),
                    "BOX_INIT": str(tmp_path / "init"),
                },
                capture_output=True,
                text=True,
                check=False,
            )

        refused = boot("cpuset cpu")
        assert refused.returncode == 1 and "no memory controller" in refused.stderr
        assert log.read_text(encoding="utf-8").split() == ["mount", "--make-rshared", "/"]
        log.unlink()

        proc = boot("cpuset cpu memory pids")
        assert proc.returncode == 0, proc.stderr
        assert log.read_text(encoding="utf-8").split() == ["mount", "--make-rshared", "/", "init"]
        assert (cgroup / "init.scope" / "cgroup.procs").read_text(encoding="utf-8").strip()
        controllers = (cgroup / "cgroup.subtree_control").read_text(encoding="utf-8")
        assert controllers.split() == ["+cpu", "+memory", "+pids"]

    def test_box_init_moves_an_early_exec_out_of_the_root_cgroup(self, tmp_path: Path) -> None:
        """The harness's first exec waits for systemd: waiting for it to leave never ends."""
        cgroup = tmp_path / "cgroup"
        early_exec = "4242"
        # A directory refuses the write, as the kernel does while a process sits in the root.
        (cgroup / "cgroup.subtree_control").mkdir(parents=True)
        (cgroup / "cgroup.controllers").write_text("cpu memory pids\n", encoding="utf-8")
        (cgroup / "cgroup.procs").write_text(f"{early_exec}\n", encoding="utf-8")
        tools = {
            "mount": "",
            "init": "",
            "sleep": f'[ "$(cat {cgroup}/init.scope/cgroup.procs)" != {early_exec} ] || '
            f"rmdir {cgroup}/cgroup.subtree_control",
        }
        for name, body in tools.items():
            tool = tmp_path / name
            tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            tool.chmod(0o755)

        proc = subprocess.run(
            ["sh", str(ASSETS_DIR / "box_init.sh")],
            env={
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "BOX_CGROUP_ROOT": str(cgroup),
                "BOX_INIT": str(tmp_path / "init"),
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert proc.returncode == 0, proc.stderr
        controllers = (cgroup / "cgroup.subtree_control").read_text(encoding="utf-8")
        assert controllers.split() == ["+cpu", "+memory", "+pids"]

    def test_kill_hook_refills_missing_files_only(self, tmp_path: Path) -> None:
        kept, missing = tmp_path / "kept", tmp_path / "missing"
        kept.write_text("real", encoding="utf-8")
        proc = subprocess.run(
            ["sh", str(ASSETS_DIR / "kill_hook.sh")],
            env={
                **os.environ,
                "BOX_HOOK_REAL": "/bin/true",
                "BOX_HOOK_READY_FILE": str(tmp_path / "ready"),
                "BOX_HOOK_REFILL": f"{kept} {missing}",
            },
            check=False,
        )
        assert proc.returncode == 0
        assert kept.read_text(encoding="utf-8") == "real"
        assert missing.read_text(encoding="utf-8") == "placeholder\n"
        assert not (tmp_path / "ready").exists()

    def test_exec_hands_input_text_to_the_command(self, tmp_path: Path) -> None:
        """Like podman, the fake drops stdin without ``-i``: write_file wrote empty files."""
        fake_podman = tmp_path / "podman"
        fake_podman.write_text(
            '#!/bin/sh\n[ "$1" = exec ] || exit 2\nshift\n'
            'if [ "$1" = -i ]; then shift; else exec </dev/null; fi\nshift\nexec "$@"\n',
            encoding="utf-8",
        )
        fake_podman.chmod(0o755)
        box = StationBox(
            "localhost/silvasonic-box:test-amd64", case_name="stdin", podman_bin=str(fake_podman)
        )
        target = tmp_path / "gateway.env"
        box.write_file(str(target), "KEY=value\n", owner=f"{os.getuid()}:{os.getgid()}")
        assert target.read_text(encoding="utf-8") == "KEY=value\n"

    def test_box_image_does_not_wait_for_a_network_it_never_has(self) -> None:
        """--network=none with CAP_NET_ADMIN: networkd's wait-online blocks the boot for 120 s."""
        containerfile = (ASSETS_DIR / "Containerfile.box").read_text(encoding="utf-8")
        assert (
            "ln -sf /dev/null /etc/systemd/system/systemd-networkd-wait-online.service"
            in containerfile
        )

    def test_box_image_never_takes_a_boot_for_the_first_one(self) -> None:
        """A first boot enables every shipped unit; a second Caddy then shared port 80."""
        containerfile = (ASSETS_DIR / "Containerfile.box").read_text(encoding="utf-8")
        assert ": > /etc/machine-id" in containerfile
        assert "rm -f /etc/machine-id" not in containerfile

    def test_inline_shell_snippets_pass_syntax_and_write_file_dry_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1 follow-up: dry-call write_file and syntax-check every inline shell snippet."""
        from silvasonic.test_utils.station_box import bundle as bundle_mod

        box = StationBox("localhost/silvasonic-box:test-amd64", case_name="sh-dry")

        # 1. StationBox.write_file inline sh script runs cleanly end-to-end on tmp_path.
        target = tmp_path / "nested" / "gateway.env"
        owner = f"{os.getuid()}:{os.getgid()}"

        def run_local_sh(cmd: list[str], **kwargs: Any) -> Any:
            assert cmd[:3] == ["sh", "-eu", "-c"]
            proc = subprocess.run(
                cmd,
                input=kwargs.get("input_text"),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            return proc

        monkeypatch.setattr(box, "exec", run_local_sh)
        box.write_file(str(target), "KEY=value\n", mode=0o600, owner=owner)
        assert target.read_text(encoding="utf-8") == "KEY=value\n"
        assert (target.stat().st_mode & 0o777) == 0o600

        # 2. StationBox.prepare_empty_station_root setup_script passes sh -n syntax check.
        captured_sh: list[str] = []

        def capture_setup(cmd: list[str], **_kwargs: Any) -> Any:
            if cmd[:3] == ["sh", "-eu", "-c"]:
                captured_sh.append(cmd[3])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["/usr/bin/caddy", "hash-password"]:
                return subprocess.CompletedProcess(cmd, 0, "$2a$14$fakehash\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(box, "exec", capture_setup)
        box.prepare_empty_station_root()
        assert len(captured_sh) >= 2
        for script in captured_sh:
            syn = subprocess.run(["sh", "-n", "-c", script], capture_output=True, text=True)
            assert syn.returncode == 0, syn.stderr

        # 3. ensure_stage2_bundle inline bash command passes bash -n syntax check.
        builder_cmd = bundle_mod._builder_shell_command(arch="amd64", commit="a" * 40)
        bsyn = subprocess.run(["bash", "-n", "-c", builder_cmd], capture_output=True, text=True)
        assert bsyn.returncode == 0, bsyn.stderr

    def test_prepare_path_helpers_enforce_timeouts_on_pnpm_zstd_and_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: pnpm, zstd CLI fallback, and git rev-parse all raise BoxError on timeout."""
        from silvasonic.test_utils.station_box import bundle as bundle_mod

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        for tool in ("pnpm", "zstd", "git"):
            script = fake_bin / tool
            script.write_text("#!/bin/sh\nexec sleep 10\n", encoding="utf-8")
            script.chmod(0o755)

        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        # 1. pnpm install timeout in _ensure_web_build.
        repo = tmp_path / "repo"
        (repo / "web").mkdir(parents=True)
        with pytest.raises(BoxError, match="timed out"):
            bundle_mod._ensure_web_build(repo, tmp_path / "web-out", pnpm_timeout=0.15)

        # 2. git rev-parse timeout in _git_head.
        with pytest.raises(BoxError, match="timed out"):
            bundle_mod._git_head(repo, timeout=0.15)

        # 3. zstd CLI fallback timeouts (with stdlib compression.zstd disabled).
        monkeypatch.setattr(
            bundle_mod.importlib,
            "import_module",
            lambda name: (_ for _ in ()).throw(ImportError(name)),
        )
        dummy_in = tmp_path / "in.bin"
        dummy_in.write_bytes(b"hello")
        with pytest.raises(BoxError, match="timed out"):
            bundle_mod._decompress_zstd_to_file(dummy_in, tmp_path / "out.tar", timeout=0.15)
        with pytest.raises(BoxError, match="timed out"):
            bundle_mod._compress_file_to_zstd(dummy_in, tmp_path / "out.tar.zst", timeout=0.15)

    def test_udevadm_shim_dry_calls(self) -> None:
        shim = ASSETS_DIR / "udevadm_shim.sh"
        ok = subprocess.run(
            ["sh", str(shim), "control", "--reload"], capture_output=True, text=True, check=False
        )
        assert ok.returncode == 0, ok.stderr

        bad = subprocess.run(
            ["sh", str(shim), "trigger"], capture_output=True, text=True, check=False
        )
        assert bad.returncode != 0
        assert "unexpected" in bad.stderr.lower()

    def test_kill_hook_dry_call_passes_through_and_triggers_on_match(self, tmp_path: Path) -> None:
        hook = ASSETS_DIR / "kill_hook.sh"
        sentinel = tmp_path / "ready"
        real_echo = "/usr/bin/echo" if Path("/usr/bin/echo").exists() else "/bin/echo"

        # Non-matching trigger: passes straight through to wrapped binary.
        env_pass = {
            **os.environ,
            "BOX_HOOK_REAL": real_echo,
            "BOX_HOOK_TRIGGER_FILE": str(tmp_path / "absent"),
            "BOX_HOOK_READY_FILE": str(sentinel),
            "BOX_HOOK_HOLD_S": "1",
        }
        res_pass = subprocess.run(
            ["sh", str(hook), "hello-box"],
            env=env_pass,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_pass.returncode == 0
        assert res_pass.stdout.strip() == "hello-box"
        assert not sentinel.exists()

        # Matching trigger: writes sentinel and holds briefly (BOX_HOOK_HOLD_S=0 in dry test).
        trigger = tmp_path / "present"
        trigger.write_text("1", encoding="utf-8")
        env_hit = {
            **os.environ,
            "BOX_HOOK_REAL": real_echo,
            "BOX_HOOK_TRIGGER_FILE": str(trigger),
            "BOX_HOOK_READY_FILE": str(sentinel),
            "BOX_HOOK_HOLD_S": "0",
        }
        res_hit = subprocess.run(
            ["sh", str(hook), "after-trigger"],
            env=env_hit,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_hit.returncode == 0
        assert sentinel.is_file()

    def test_kill_hook_works_through_install_run_tool_for_runuser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: kill_hook.sh keeps its config when install._run_tool scrubs runuser env."""
        inst_spec = importlib.util.spec_from_file_location(
            "_box_test_install_h1", _REPO_ROOT / "deploy" / "native" / "install.py"
        )
        assert inst_spec is not None and inst_spec.loader is not None
        inst_mod = importlib.util.module_from_spec(inst_spec)
        sys.modules["_box_test_install_h1"] = inst_mod
        inst_spec.loader.exec_module(inst_mod)

        hook_dir = tmp_path / "box-hooks"
        hook_dir.mkdir()
        hook_bin = hook_dir / "runuser"
        hook_bin.write_text((ASSETS_DIR / "kill_hook.sh").read_text(encoding="utf-8"))
        hook_bin.chmod(0o755)

        real_echo = "/usr/bin/echo" if Path("/usr/bin/echo").exists() else "/bin/echo"
        trigger = tmp_path / "last-migration.json"
        ready = tmp_path / "ready"
        (hook_dir / "runuser.conf").write_text(
            f"BOX_HOOK_REAL={real_echo}\n"
            f"BOX_HOOK_TRIGGER_FILE={trigger}\n"
            f"BOX_HOOK_READY_FILE={ready}\n"
            "BOX_HOOK_HOLD_S=0\n",
            encoding="utf-8",
        )

        monkeypatch.setenv("PATH", f"{hook_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")

        # Pass-through before trigger file exists: _run_tool scrubs env to _minimal_user_env().
        proc_pass = inst_mod._run_tool(["runuser", "pass-ok"], check=False)
        assert proc_pass.returncode == 0, proc_pass.stderr
        assert proc_pass.stdout.strip() == "pass-ok"
        assert not ready.exists()

        # Once trigger file exists, hook writes ready file even under scrubbed env.
        trigger.write_text("{}", encoding="utf-8")
        proc_hit = inst_mod._run_tool(["runuser", "hit-ok"], check=False)
        assert proc_hit.returncode == 0, proc_hit.stderr
        assert ready.is_file()

    def test_standin_recorder_dry_call_matches_installer_contract(self, tmp_path: Path) -> None:
        script = ASSETS_DIR / "standin_recorder.py"
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        instance_id = "0869-0389-00000000BOX1"
        release_id = "0.9.5+a1b2c3d4"

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                "--instance",
                instance_id,
                "--once",
            ],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                "SILVASONIC_RELEASE_VERSION": release_id,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        status_path = runtime_dir / instance_id / "status.json"
        assert status_path.is_file()

        # Validate the emitted document against deploy/native/install.py and recorder_check.py.
        inst_spec = importlib.util.spec_from_file_location(
            "_box_test_install", _REPO_ROOT / "deploy" / "native" / "install.py"
        )
        assert inst_spec is not None and inst_spec.loader is not None
        inst_mod = importlib.util.module_from_spec(inst_spec)
        sys.modules["_box_test_install"] = inst_mod
        inst_spec.loader.exec_module(inst_mod)

        rc_spec = importlib.util.spec_from_file_location(
            "_box_test_recorder_check", _REPO_ROOT / "deploy" / "native" / "recorder_check.py"
        )
        assert rc_spec is not None and rc_spec.loader is not None
        rc_mod = importlib.util.module_from_spec(rc_spec)
        sys.modules["_box_test_recorder_check"] = rc_mod
        rc_spec.loader.exec_module(rc_mod)

        doc, st, err = inst_mod.read_and_validate_status(
            status_path, expected_instance_id=instance_id
        )
        assert err is None and doc is not None and st is not None
        ok, reason, obs_state = rc_mod.evaluate_recorder_status(
            doc, expected_release=release_id, switch_wall_s=0.0
        )
        assert ok is True, reason
        assert obs_state == "recording"

    @pytest.mark.parametrize("mode", ["recording", "standby"])
    def test_standin_recorder_status_validates_against_service_status_contract(
        self, tmp_path: Path, mode: str
    ) -> None:
        from jsonschema import Draft202012Validator
        from silvasonic.core.schemas.status import HeartbeatPayload

        script = ASSETS_DIR / "standin_recorder.py"
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        instance_id = "0869-0389-00000000BOX1"
        release_id = "0.9.6+a1b2c3d4"

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                "--instance",
                instance_id,
                "--mode",
                mode,
                "--once",
            ],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                "SILVASONIC_RELEASE_VERSION": release_id,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        status_path = runtime_dir / instance_id / "status.json"
        payload = json.loads(status_path.read_text(encoding="utf-8"))

        schema = json.loads(
            (_REPO_ROOT / "contracts" / "service-status" / "schema.json").read_text(
                encoding="utf-8"
            )
        )
        errors = list(Draft202012Validator(schema).iter_errors(payload))
        assert errors == [], [e.message for e in errors]

        beat = HeartbeatPayload.model_validate(payload)
        assert beat.service == "recorder"
        assert beat.instance_id == instance_id
        assert beat.version == release_id
        assert beat.recorder is not None
        assert beat.recorder.state == mode
        assert beat.recorder.start_count >= 1

    def test_box_event_wait_dry_calls(self, tmp_path: Path) -> None:
        script = ASSETS_DIR / "box_event_wait.py"
        help_res = subprocess.run(
            [sys.executable, "-I", "-B", str(script), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert help_res.returncode == 0

        # wait-file returns immediately when file already exists.
        target = tmp_path / "marker"
        target.write_text("ok", encoding="utf-8")
        wf_res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                "wait-file",
                str(target),
                "--timeout",
                "2",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert wf_res.returncode == 0, wf_res.stderr
        assert "EVENT:READY" in wf_res.stdout

        # wait-unpack returns immediately when a matching staging dir with a file already exists.
        rel_dir = tmp_path / "releases"
        staging = rel_dir / ".staging-0.9.5+aaaaaaaa-123-abc"
        staging.mkdir(parents=True)
        (staging / "release.env").write_text("x\n", encoding="utf-8")
        wu_res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                "wait-unpack",
                str(rel_dir),
                "0.9.5+aaaaaaaa",
                "--timeout",
                "2",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert wu_res.returncode == 0, wu_res.stderr
        assert "EVENT:UNPACK_STARTED" in wu_res.stdout
