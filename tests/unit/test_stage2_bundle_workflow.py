"""Unit tests for ``.github/workflows/stage2-bundle.yml`` (s2-15a).

Verifies:
- R1: Triggers on ``v*`` tags and ``workflow_dispatch`` with optional ``ref`` input,
  builds ``web/build`` with the pinned pnpm/Node setup from ``ci.yml``, runs
  ``scripts/build_release.py --arch arm64 --stage 2 --build-venv --verify-debian13-abi``
  using the exact pinned Debian 13 Rust image and pinned ``uv`` tarball from ``ci.yml``,
  uploads ``silvasonic-stage2-<sha>-arm64`` (30-day retention), and writes its SHA-256
  to the GitHub Actions job summary.
- R2: Proves the packed bundle before upload inside a fresh pinned Debian 13 container
  (manifest hashes, builder bytecode check, unprivileged import of every Stage 2 service
  entry module, ``deploy/native/install.py --root`` checks without systemd, and
  Debian 13 ``caddy validate`` on the Stage 2 Caddyfile); zero ``continue-on-error``.
- R3: Least-privilege ``permissions: contents: read`` only, zero secrets, zero external
  publication, every action pinned by 40-char commit SHA (matching ``ci.yml``), no
  Node/pnpm cache on the tag-triggered release bundle job.
- R4: ``deploy/native/README.md`` and ``docs/development/release_checklist.md`` document
  how to trigger and download the Stage 2 bundle and compare its SHA-256.
- R5: Cross-workflow guard verifying every workflow under ``.github/workflows/`` pins
  all actions by 40-char commit SHA, and embedded proof Python blocks parse cleanly.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402
import build_venv  # noqa: E402

_WORKFLOWS = _ROOT / ".github" / "workflows"
_WORKFLOW = _WORKFLOWS / "stage2-bundle.yml"
_CI_WORKFLOW = _WORKFLOWS / "ci.yml"

_SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")
_REGISTRY_IMAGE_RE = re.compile(
    r"\b(?:docker\.io|ghcr\.io|quay\.io|gcr\.io|registry\.k8s\.io)/[A-Za-z0-9._/-]+:[^\s'\"]+"
)
_DIGEST_SUFFIX_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_PYEOF_BLOCK_RE = re.compile(r"<<'PYEOF'\n(.*?)\nPYEOF\b", re.DOTALL)
_ENV_VAR_REF_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")

# Flags on `docker|podman run` and `pull` that consume the next argument token.
_CONTAINER_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-v",
        "--volume",
        "-w",
        "--workdir",
        "-e",
        "--env",
        "--env-file",
        "-u",
        "--user",
        "-p",
        "--publish",
        "--name",
        "--network",
        "--platform",
        "--entrypoint",
        "--mount",
        "--tmpfs",
        "--label",
        "--security-opt",
        "--cap-add",
        "--cap-drop",
        "--pull",
    }
)

_PIN_RUST_DEBIAN13 = (
    "docker.io/library/rust:1.100-slim-trixie"
    "@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578"
)
_PIN_DEBIAN13_SLIM = (
    "docker.io/library/debian:trixie-slim"
    "@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
)
_PIN_UV_AARCH64_URL = (
    "https://github.com/astral-sh/uv/releases/download/0.13.13/uv-aarch64-unknown-linux-gnu.tar.gz"
)
_PIN_UV_AARCH64_SHA256 = "0fde2c32458c8679c6abfd391a99a3c313527d777859ac2331aa9882bff0aa9e"
_EXEC_START_PY_MOD_RE = re.compile(
    r"^ExecStart=/opt/silvasonic/current/venv/bin/python\s+-m\s+(\S+)"
)
_PROOF3_PY_SNIPPET_RE = re.compile(
    r'\$RELEASE_DIR/venv/bin/python"\s+-I\s+-B\s+-c\s+"(.*?)"',
    re.DOTALL,
)


def _derive_stage2_entry_modules() -> set[str]:
    """Derive every Stage 2 Python service entry module from the Stage 2 systemd units."""
    modules: set[str] = set()
    stage2_units = [
        rel
        for rel in build_release.REQUIRED_STAGE2_FILES
        if rel.startswith("deploy/native/stage2/systemd/") and rel.endswith(".service")
    ]
    assert stage2_units, "expected Stage 2 systemd service units in REQUIRED_STAGE2_FILES"
    for rel in stage2_units:
        unit_text = (_ROOT / rel).read_text(encoding="utf-8")
        matches = [
            m.group(1)
            for line in unit_text.splitlines()
            if (m := _EXEC_START_PY_MOD_RE.match(line.strip()))
        ]
        assert len(matches) == 1, f"expected one Python ExecStart in {rel}, found {matches!r}"
        mod = matches[0]
        rel_main = Path(*mod.split(".")) / "__main__.py"
        if any((_ROOT / "services").glob(f"*/src/{rel_main.as_posix()}")):
            modules.add(f"{mod}.__main__")
        else:
            modules.add(mod)
    return modules


def _compress_zstd_bytes(raw: bytes) -> bytes:
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        compressed: bytes = stdlib_zstd.compress(raw)
        return compressed
    zstd_bin = shutil.which("zstd")
    assert zstd_bin is not None, "zstd CLI required on Python <3.14"
    proc = subprocess.run([zstd_bin, "-q", "-c"], input=raw, capture_output=True, check=True)
    return proc.stdout


def _build_synthetic_bundle(
    dest: Path,
    *,
    commit: str,
    version: str = "0.13.0",
    target_arch: str = "aarch64",
    include_python_env: bool = True,
    extra_unlisted_member: tuple[str, bytes] | None = None,
    flip_exec_bit: bool = False,
    tamper_member_bytes: bool = False,
    tamper_same_size: bool = False,
) -> Path:
    """Write a minimal synthetic ``.tar.zst`` release bundle for Proof 1 behavioural tests."""
    files: dict[str, tuple[bytes, bool, str]] = {
        "bin/silvasonic-recorder": (b"#!/bin/sh\necho ok\n", True, "binary"),
        "release.env": (
            f"SILVASONIC_RELEASE_VERSION={version}+{commit[:8]}\n".encode(),
            False,
            "config",
        ),
    }
    if include_python_env:
        files["venv/bin/python"] = (b"#!/bin/sh\necho py\n", True, "python_env")

    artifacts: list[dict[str, Any]] = []
    tar_entries: list[tuple[str, bytes, int]] = []
    for rel, (data, is_exec, kind) in sorted(files.items()):
        artifacts.append(
            {
                "path": rel,
                "kind": kind,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "executable": is_exec,
            }
        )
        if tamper_member_bytes and rel == "release.env":
            tar_data = data + b"!"
        elif tamper_same_size and rel == "release.env":
            tar_data = b"X" + data[1:]
        else:
            tar_data = data
        effective_exec = (
            (not is_exec) if (flip_exec_bit and rel == "bin/silvasonic-recorder") else is_exec
        )
        tar_entries.append((rel, tar_data, 0o755 if effective_exec else 0o644))

    if extra_unlisted_member is not None:
        tar_entries.append((extra_unlisted_member[0], extra_unlisted_member[1], 0o644))

    manifest: dict[str, Any] = {
        "contract_version": 1,
        "version": version,
        "commit": commit,
        "built_at": "2026-12-17T00:00:00Z",
        "target_arch": target_arch,
        "target_os": "debian-13",
        "min_schema_version": 5,
        "contracts": {"release-manifest": "1.1.0"},
        "artifacts": artifacts,
        "models": [
            {
                "id": "m1",
                "path": "models/m1.bin",
                "source_url": "https://example.invalid/m1",
                "sha256": "0" * 64,
                "license": "MIT",
            }
        ],
    }
    tar_entries.append(
        ("manifest.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"), 0o644)
    )
    tar_entries.sort(key=lambda item: item[0])

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel, payload, mode in tar_entries:
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))
    dest.write_bytes(_compress_zstd_bytes(buf.getvalue()))
    return dest


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads unquoted "on" as boolean True.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


def _ci_action_pins() -> set[str]:
    ci = _load(_CI_WORKFLOW)
    pins: set[str] = set()
    for job in ci["jobs"].values():
        for step in job.get("steps", []):
            if "uses" in step:
                pins.add(str(step["uses"]))
    return pins


def _extract_cli_images(run_text: str, env_map: dict[str, str]) -> list[str]:
    """Extract image arguments from ``docker|podman pull|run`` lines in a shell script."""
    joined = run_text.replace("\\\n", " ")
    found: list[str] = []
    for raw_line in joined.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            tokens = line.split()
        idx = 0
        while idx + 1 < len(tokens):
            if tokens[idx] in ("docker", "podman") and tokens[idx + 1] in ("pull", "run"):
                subcmd = tokens[idx + 1]
                pos = idx + 2
                while pos < len(tokens):
                    tok = tokens[pos]
                    if tok in ("&&", "||", ";", "|"):
                        break
                    if tok.startswith("-"):
                        if "=" not in tok and tok in _CONTAINER_VALUE_FLAGS:
                            pos += 2
                        else:
                            pos += 1
                        continue
                    unquoted = tok.strip("\"'")
                    var_match = _ENV_VAR_REF_RE.match(unquoted)
                    resolved = env_map.get(var_match.group(1), unquoted) if var_match else unquoted
                    found.append(resolved)
                    if subcmd == "run":
                        break
                    pos += 1
                idx = pos
            else:
                idx += 1
    return found


def _find_unpinned_images(workflow: dict[Any, Any]) -> list[str]:
    """Return any container image references in ``workflow`` lacking a ``@sha256:`` digest."""
    unpinned: list[str] = []
    wf_env = {str(k): str(v) for k, v in (workflow.get("env") or {}).items()}

    for key, val in wf_env.items():
        if (key == "IMAGE" or key.endswith("_IMAGE")) and not _DIGEST_SUFFIX_RE.search(val):
            unpinned.append(f"workflow.env.{key}={val}")

    for job_id, job in (workflow.get("jobs") or {}).items():
        job_env = {**wf_env, **{str(k): str(v) for k, v in (job.get("env") or {}).items()}}
        for key, val in (job.get("env") or {}).items():
            key_s, val_s = str(key), str(val)
            if (key_s == "IMAGE" or key_s.endswith("_IMAGE")) and not _DIGEST_SUFFIX_RE.search(
                val_s
            ):
                unpinned.append(f"{job_id}.env.{key_s}={val_s}")

        container = job.get("container")
        if isinstance(container, str) and not _DIGEST_SUFFIX_RE.search(container):
            unpinned.append(f"{job_id}.container={container}")
        elif isinstance(container, dict):
            c_img = str(container.get("image", ""))
            if c_img and not _DIGEST_SUFFIX_RE.search(c_img):
                unpinned.append(f"{job_id}.container.image={c_img}")

        for svc_name, svc in (job.get("services") or {}).items():
            if isinstance(svc, dict):
                s_img = str(svc.get("image", ""))
                if s_img and not _DIGEST_SUFFIX_RE.search(s_img):
                    unpinned.append(f"{job_id}.services.{svc_name}.image={s_img}")

        for step in job.get("steps") or []:
            step_env = {**job_env, **{str(k): str(v) for k, v in (step.get("env") or {}).items()}}
            for key, val in (step.get("env") or {}).items():
                key_s, val_s = str(key), str(val)
                if (key_s == "IMAGE" or key_s.endswith("_IMAGE")) and not _DIGEST_SUFFIX_RE.search(
                    val_s
                ):
                    unpinned.append(f"{job_id}.step.env.{key_s}={val_s}")

            run_text = str(step.get("run", ""))
            if not run_text:
                continue
            for img in _extract_cli_images(run_text, step_env):
                if not _DIGEST_SUFFIX_RE.search(img):
                    unpinned.append(f"{job_id}.run:{img}")
            for img in _REGISTRY_IMAGE_RE.findall(run_text):
                if not _DIGEST_SUFFIX_RE.search(img):
                    unpinned.append(f"{job_id}.run:{img}")

    return unpinned


@pytest.mark.unit
class TestStage2BundleWorkflow:
    """Contract tests for ``.github/workflows/stage2-bundle.yml``."""

    def test_triggers_on_release_tags_and_workflow_dispatch_with_optional_ref(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))

        assert sorted(triggers) == ["push", "workflow_dispatch"]
        assert "pull_request" not in triggers
        assert triggers["push"] == {"tags": ["v*"]}

        ref_input = triggers["workflow_dispatch"]["inputs"]["ref"]
        assert ref_input["required"] is False
        assert ref_input["type"] == "string"

    def test_permissions_are_read_only_with_no_secrets_and_no_publication(self) -> None:
        raw = _WORKFLOW.read_text(encoding="utf-8")
        workflow = _load(_WORKFLOW)

        assert workflow["permissions"] == {"contents": "read"}
        assert "secrets." not in raw

        for job_id, job in workflow["jobs"].items():
            assert job.get("permissions") == {"contents": "read"}, job_id
            assert job.get("continue-on-error") in (None, False), job_id
            for step in job["steps"]:
                assert step.get("continue-on-error") in (None, False), (
                    f"{job_id}.{step.get('name')}"
                )
                run_text = str(step.get("run", ""))
                for forbidden in ("podman push", "docker push", "gh release"):
                    assert forbidden not in run_text, f"{job_id}: {forbidden}"

    def test_pins_every_action_reusing_ci_shas_and_disables_release_cache(self) -> None:
        workflow = _load(_WORKFLOW)
        ci_pins = _ci_action_pins()
        steps: list[dict[str, Any]] = workflow["jobs"]["bundle"]["steps"]

        uses = [str(step["uses"]) for step in steps if "uses" in step]
        assert uses, "workflow must use pinned actions"
        for action_ref in uses:
            assert _SHA_PIN_RE.match(action_ref), f"action not SHA-pinned: {action_ref}"
            assert action_ref in ci_pins, f"action pin not reused from ci.yml: {action_ref}"

        checkout = next(step for step in steps if "actions/checkout@" in str(step.get("uses", "")))
        assert checkout.get("with", {}).get("persist-credentials") is False
        assert checkout.get("with", {}).get("ref") == "${{ inputs.ref }}"

        setup_node = next(
            step for step in steps if "actions/setup-node@" in str(step.get("uses", ""))
        )
        assert setup_node.get("with", {}).get("node-version-file") == ".node-version"
        assert "cache" not in setup_node.get("with", {}), (
            "disable setup-node cache on tag-triggered release bundle workflow"
        )
        assert setup_node.get("with", {}).get("package-manager-cache") is False, (
            "setup-node v7 requires package-manager-cache: false to disable caching"
        )

        setup_pnpm = next(
            step for step in steps if "pnpm/action-setup@" in str(step.get("uses", ""))
        )
        assert setup_pnpm.get("with", {}).get("package_json_file") == "web/package.json"

    def test_reuses_exact_ci_image_digests_and_uv_pin_with_no_floating_images(self) -> None:
        raw = _WORKFLOW.read_text(encoding="utf-8")
        ci_raw = _CI_WORKFLOW.read_text(encoding="utf-8")

        for pin in (
            _PIN_RUST_DEBIAN13,
            _PIN_DEBIAN13_SLIM,
            _PIN_UV_AARCH64_URL,
            _PIN_UV_AARCH64_SHA256,
        ):
            assert pin in ci_raw, f"expected baseline pin in ci.yml: {pin}"
            assert pin in raw, f"stage2-bundle.yml must reuse pin verbatim from ci.yml: {pin}"

        images = _REGISTRY_IMAGE_RE.findall(raw)
        assert images, "workflow must reference pinned container images"
        assert _find_unpinned_images(_load(_WORKFLOW)) == []

        assert "for attempt" not in raw
        assert "until docker pull" not in raw

    def test_image_pin_audit_flags_floating_short_and_non_dockerio_images(self) -> None:
        """L1: image-pin audit catches short names, non-docker.io registries, and *_IMAGE envs."""
        floating_cases: list[tuple[str, dict[Any, Any]]] = [
            (
                "debian:trixie-slim",
                {
                    "jobs": {
                        "j": {
                            "steps": [
                                {"run": "docker run --rm -v /a:/b debian:trixie-slim true"},
                            ]
                        }
                    }
                },
            ),
            (
                "ghcr.io/example/app:latest",
                {
                    "jobs": {
                        "j": {
                            "steps": [
                                {"run": "docker pull ghcr.io/example/app:latest"},
                            ]
                        }
                    }
                },
            ),
            (
                "ubuntu:24.04",
                {
                    "jobs": {
                        "j": {
                            "steps": [
                                {
                                    "env": {"CUSTOM_IMAGE": "ubuntu:24.04"},
                                    "run": 'docker run --rm "$CUSTOM_IMAGE" true',
                                },
                            ]
                        }
                    }
                },
            ),
            (
                "alpine:3.21",
                {
                    "jobs": {
                        "j": {
                            "container": {"image": "alpine:3.21"},
                            "steps": [{"run": "true"}],
                        }
                    }
                },
            ),
        ]
        for expected_ref, doc in floating_cases:
            flagged = _find_unpinned_images(doc)
            assert any(expected_ref in item for item in flagged), (
                f"expected image-pin audit to flag {expected_ref!r}, got {flagged!r}"
            )

    def test_builds_web_and_stage2_bundle_on_arm64_then_uploads_with_summary(self) -> None:
        workflow = _load(_WORKFLOW)
        job = workflow["jobs"]["bundle"]
        steps: list[dict[str, Any]] = job["steps"]

        assert job["runs-on"] == "ubuntu-24.04-arm"
        ci_jobs = _load(_CI_WORKFLOW)["jobs"]
        min_timeout = int(ci_jobs["release"]["timeout-minutes"]) + int(
            ci_jobs["venv-proof"]["timeout-minutes"]
        )
        assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] >= min_timeout

        web_step = next(step for step in steps if step.get("working-directory") == "web")
        assert "pnpm install --frozen-lockfile" in web_step["run"]
        assert "pnpm run build" in web_step["run"]

        build_idx = next(i for i, step in enumerate(steps) if step.get("id") == "build")
        build_run = str(steps[build_idx]["run"])
        assert "scripts/build_release.py" in build_run
        assert "--arch arm64" in build_run
        assert "--stage 2" in build_run
        assert "--build-venv" in build_run
        assert "--verify-debian13-abi" in build_run
        assert "sha256sum --check --strict" in build_run

        upload_idx = next(
            i for i, step in enumerate(steps) if "actions/upload-artifact@" in str(step.get("uses"))
        )
        upload_with = steps[upload_idx]["with"]
        assert upload_with["name"] == "silvasonic-stage2-${{ steps.commit.outputs.sha }}-arm64"
        assert upload_with["retention-days"] == 30
        assert upload_with["if-no-files-found"] == "error"

        summary_steps = [
            step for step in steps if "GITHUB_STEP_SUMMARY" in str(step.get("run", ""))
        ]
        assert summary_steps, "workflow must write tarball SHA-256 to GITHUB_STEP_SUMMARY"
        assert any("TARBALL_SHA256" in str(step.get("run", "")) for step in summary_steps)
        assert build_idx < upload_idx

    def test_proves_unpacked_bundle_in_fresh_debian13_before_upload(self) -> None:
        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]

        build_idx = next(i for i, step in enumerate(steps) if step.get("id") == "build")
        proof_idx = next(i for i, step in enumerate(steps) if step.get("id") == "prove")
        upload_idx = next(
            i for i, step in enumerate(steps) if "actions/upload-artifact@" in str(step.get("uses"))
        )
        assert build_idx < proof_idx < upload_idx, (
            "bundle proof must run after build and before artifact upload"
        )

        proof_step = steps[proof_idx]
        proof_env = proof_step.get("env", {})
        proof_run = str(proof_step["run"])

        assert proof_env.get("DEBIAN13_IMAGE") == _PIN_DEBIAN13_SLIM
        assert "docker run --rm" in proof_run
        assert "verify_release_bytecode" in proof_run
        assert "verify_self_contained" in proof_run
        assert "verify_console_scripts" in proof_run
        assert "manifest.json" in proof_run

        derived_modules = _derive_stage2_entry_modules()
        assert derived_modules <= set(build_venv.BASE_REQUIRED_IMPORTS)
        proof3_match = _PROOF3_PY_SNIPPET_RE.search(proof_run)
        assert proof3_match is not None, "could not extract Proof 3 Python import snippet"
        proof3_tree = ast.parse(proof3_match.group(1), filename="stage2-bundle.yml:Proof3")
        imported_modules = {
            alias.name
            for node in ast.walk(proof3_tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert imported_modules == derived_modules

        assert 'install -m 0755 /usr/bin/caddy "$FAKE_ROOT/usr/bin/caddy"' in proof_run
        assert "$FAKE_BIN/caddy" not in proof_run
        assert "/usr/bin/caddy validate" in proof_run
        assert '"$FAKE_ROOT/etc/caddy/Caddyfile"' in proof_run
        assert "install.py" in proof_run
        assert "--root" in proof_run
        assert "init-env" in proof_run
        assert "--skip-models" in proof_run
        assert "--offline-models" in proof_run
        assert "--models-cache" in proof_run
        assert "--no-start-target" in proof_run
        assert "=== Proof 6:" in proof_run

        py_blocks = _PYEOF_BLOCK_RE.findall(proof_run)
        assert len(py_blocks) >= 4, "expected embedded Python proof blocks including Proof 6"
        for idx, block in enumerate(py_blocks):
            ast.parse(block, filename=f"stage2-bundle.yml:PYEOF[{idx}]")

    def test_proof1_manifest_verifier_behaviour(self, tmp_path: Path) -> None:
        """L3: execute embedded Proof 1 script against valid and tampered synthetic bundles."""
        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        py_blocks = _PYEOF_BLOCK_RE.findall(proof_run)
        proof1_script = py_blocks[0]

        commit = "a" * 40
        env_base = {
            **os.environ,
            "SILVASONIC_PROOF_RELEASES_ROOT": str(tmp_path / "releases"),
            "SILVASONIC_PROOF_TMP_TAR": str(tmp_path / "proof.tar"),
        }

        def _run(tarball: Path, expected_commit: str = commit) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", "-", str(tarball), expected_commit],
                input=proof1_script,
                env=env_base,
                capture_output=True,
                text=True,
                check=False,
            )

        good = _build_synthetic_bundle(tmp_path / "good.tar.zst", commit=commit)
        res_good = _run(good)
        assert res_good.returncode == 0, res_good.stderr
        assert res_good.stdout.strip() == f"0.13.0+{commit[:8]}"

        bad_cases: list[tuple[str, Path, str, str]] = [
            (
                "wrong_commit",
                _build_synthetic_bundle(tmp_path / "wrong-commit.tar.zst", commit="b" * 40),
                commit,
                "manifest commit",
            ),
            (
                "wrong_arch",
                _build_synthetic_bundle(
                    tmp_path / "wrong-arch.tar.zst", commit=commit, target_arch="x86_64"
                ),
                commit,
                "target_arch",
            ),
            (
                "stage1_manifest",
                _build_synthetic_bundle(
                    tmp_path / "stage1.tar.zst", commit=commit, include_python_env=False
                ),
                commit,
                "python_env",
            ),
            (
                "unlisted_file",
                _build_synthetic_bundle(
                    tmp_path / "unlisted.tar.zst",
                    commit=commit,
                    extra_unlisted_member=("sneaky.txt", b"extra"),
                ),
                commit,
                "unlisted files",
            ),
            (
                "exec_bit_mismatch",
                _build_synthetic_bundle(
                    tmp_path / "exec-bit.tar.zst", commit=commit, flip_exec_bit=True
                ),
                commit,
                "executable bit mismatch",
            ),
            (
                "tampered_size",
                _build_synthetic_bundle(
                    tmp_path / "tampered-size.tar.zst", commit=commit, tamper_member_bytes=True
                ),
                commit,
                "size mismatch",
            ),
            (
                "tampered_sha256",
                _build_synthetic_bundle(
                    tmp_path / "tampered-sha.tar.zst", commit=commit, tamper_same_size=True
                ),
                commit,
                "sha256 mismatch",
            ),
        ]
        for label, tarball, exp_commit, expected_err in bad_cases:
            res = _run(tarball, exp_commit)
            assert res.returncode != 0, f"{label} unexpectedly passed"
            assert expected_err in res.stderr, (
                f"{label}: expected {expected_err!r} in {res.stderr!r}"
            )

    def test_proof4_runs_end_to_end_against_real_install_py(self, tmp_path: Path) -> None:
        """F1: run Proof 4's shims, install.py calls, and validator on a real Stage 2 tarball."""
        installer_tests_path = _ROOT / "tests" / "unit" / "test_stage2_installer.py"
        spec = importlib.util.spec_from_file_location(
            "_stage2_installer_fixture", installer_tests_path
        )
        assert spec is not None and spec.loader is not None
        installer_fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer_fixture)

        tarball_path, release_id = installer_fixture._build_stage2_tarball(tmp_path, stage=2)

        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        start_marker = 'FAKE_ROOT="/tmp/silvasonic-fake-root"'
        end_marker = 'echo "=== Proof 5:'
        start_idx = proof_run.index(start_marker)
        end_idx = proof_run.index(end_marker)
        proof4_section = proof_run[start_idx:end_idx]

        stage_dir = tmp_path / "stage"
        stage_dir.mkdir(mode=0o700)
        shutil.copy2(_ROOT / "deploy" / "native" / "install.py", stage_dir / "install.py")
        shutil.copy2(tarball_path, stage_dir / tarball_path.name)

        fake_root = tmp_path / "fake-root"
        fake_bin = tmp_path / "fake-bin"
        extra_bin = tmp_path / "extra-bin"
        extra_bin.mkdir()
        install_json = tmp_path / "install-result.json"
        status_json = tmp_path / "status-result.json"

        # Non-root pass-through runuser, python3, and a 2.6.2 caddy stand-in copied into
        # <fake-root>/usr/bin/caddy by Proof 4's own `install -m 0755` command.
        runuser_shim = extra_bin / "runuser"
        runuser_shim.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "cmd = args[args.index('--') + 1:]\n"
            "sys.exit(subprocess.run(cmd, check=False).returncode)\n",
            encoding="utf-8",
        )
        runuser_shim.chmod(0o755)
        python_shim = extra_bin / "python3"
        python_shim.symlink_to(sys.executable)
        caddy_standin = extra_bin / "caddy-2.6.2"
        caddy_standin.write_text(
            "#!/bin/sh\necho 'v2.6.2 h1:synthetic'\nexit 0\n",
            encoding="utf-8",
        )
        caddy_standin.chmod(0o755)

        adapted = (
            proof4_section.replace("/root/silvasonic-stage2-proof", str(stage_dir))
            .replace("/tmp/silvasonic-fake-root", str(fake_root))
            .replace("/tmp/silvasonic-fake-bin", str(fake_bin))
            .replace("/tmp/install-result.json", str(install_json))
            .replace("/tmp/status-result.json", str(status_json))
            .replace(" -o silvasonic -g silvasonic", "")
            .replace(
                'install -m 0755 /usr/bin/caddy "$FAKE_ROOT/usr/bin/caddy"',
                f'install -m 0755 "{caddy_standin}" "$FAKE_ROOT/usr/bin/caddy"',
            )
            .replace('INSTALL_PATH="${FAKE_BIN}:', f'INSTALL_PATH="${{FAKE_BIN}}:{extra_bin}:')
        )

        script = (
            "set -euo pipefail\n"
            f'TARBALL_NAME="{tarball_path.name}"\n'
            f'RELEASE_ID="{release_id}"\n'
            f'export PATH="{extra_bin}:$PATH"\n'
            f'export SILVASONIC_PROOF_INSTALL_JSON="{install_json}"\n'
            f'export SILVASONIC_PROOF_STATUS_JSON="{status_json}"\n'
            f"{adapted}\n"
        )
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"Proof 4 failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        assert f"Verified install.py Stage 2 --root install + status for {release_id}" in res.stdout

        # Proving the real installer probed <fake-root>/usr/bin/caddy (2.6.2) and rendered
        # etc/caddy/Caddyfile with `basicauth` (the directive Caddy 2.6.2 accepts in Proof 5).
        rendered_caddyfile = (fake_root / "etc/caddy/Caddyfile").read_text(encoding="utf-8")
        non_comment_lines = [
            ln.strip()
            for ln in rendered_caddyfile.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert any(ln.startswith("basicauth ") for ln in non_comment_lines), rendered_caddyfile
        assert not any(ln.startswith("basic_auth ") for ln in non_comment_lines), rendered_caddyfile

        # Negative controls on the real installed tree via the embedded Proof 4 validator.
        proof4_validator = _PYEOF_BLOCK_RE.findall(proof_run)[2]
        val_env = {
            **os.environ,
            "SILVASONIC_PROOF_INSTALL_JSON": str(install_json),
            "SILVASONIC_PROOF_STATUS_JSON": str(status_json),
        }

        dropin = fake_root / "etc/systemd/system/caddy.service.d/silvasonic.conf"
        assert dropin.is_file(), "real install.py must place caddy drop-in under etc/systemd/system"
        dropin.unlink()
        missing_res = subprocess.run(
            [sys.executable, "-B", "-", str(fake_root), release_id],
            input=proof4_validator,
            env=val_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_res.returncode != 0
        assert "missing installed host file" in missing_res.stderr
        dropin.write_text("[Service]\n", encoding="utf-8")

        status_json.write_text(
            json.dumps({"ok": True, "current": "0.13.0+bbbbbbbb"}), encoding="utf-8"
        )
        wrong_res = subprocess.run(
            [sys.executable, "-B", "-", str(fake_root), release_id],
            input=proof4_validator,
            env=val_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert wrong_res.returncode != 0

    def test_proof6_offline_models_cache_runs_end_to_end_against_real_install_py(
        self, tmp_path: Path
    ) -> None:
        """s2-16 R5: Proof 6 runs real install.py --offline-models on cache and fails on miss."""
        installer_tests_path = _ROOT / "tests" / "unit" / "test_stage2_installer.py"
        spec = importlib.util.spec_from_file_location(
            "_stage2_installer_fixture_p6", installer_tests_path
        )
        assert spec is not None and spec.loader is not None
        installer_fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer_fixture)

        model_bytes = b"PROOF6-REAL-BUNDLE-MODEL" * 8
        tarball_path, release_id = installer_fixture._build_stage2_tarball(
            tmp_path,
            stage=2,
            models=[
                {
                    "id": "proof6-bundle-model",
                    "path": "birdnet/real-bundle.onnx",
                    "source_url": "https://127.0.0.1:1/unreachable-bundle.onnx",
                    "size_bytes": len(model_bytes),
                    "sha256": hashlib.sha256(model_bytes).hexdigest(),
                    "license": "MIT",
                }
            ],
        )

        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        start_marker = 'echo "=== Proof 6:'
        start_idx = proof_run.index(start_marker)
        end_idx = proof_run.index("PROOF_EOF", start_idx)
        proof6_section = proof_run[start_idx:end_idx]

        stage_dir = tmp_path / "stage"
        stage_dir.mkdir(mode=0o700)
        shutil.copy2(_ROOT / "deploy" / "native" / "install.py", stage_dir / "install.py")
        shutil.copy2(tarball_path, stage_dir / tarball_path.name)

        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        for tool_name, body in (
            (
                "systemctl",
                '#!/bin/sh\nif [ "$1" = "is-active" ]; then echo inactive; exit 3; fi\nexit 0\n',
            ),
            ("udevadm", "#!/bin/sh\nexit 0\n"),
            ("systemd-tmpfiles", "#!/bin/sh\nexit 0\n"),
        ):
            t = fake_bin / tool_name
            t.write_text(body, encoding="utf-8")
            t.chmod(0o755)

        extra_bin = tmp_path / "extra-bin"
        extra_bin.mkdir()
        runuser_shim = extra_bin / "runuser"
        runuser_shim.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "cmd = args[args.index('--') + 1:]\n"
            "sys.exit(subprocess.run(cmd, check=False).returncode)\n",
            encoding="utf-8",
        )
        runuser_shim.chmod(0o755)
        (extra_bin / "python3").symlink_to(sys.executable)
        caddy_standin = extra_bin / "caddy-2.6.2"
        caddy_standin.write_text(
            "#!/bin/sh\necho 'v2.6.2 h1:synthetic'\nexit 0\n", encoding="utf-8"
        )
        caddy_standin.chmod(0o755)

        offline_work = tmp_path / "offline-proof"
        adapted = (
            proof6_section.replace("/root/silvasonic-stage2-proof", str(stage_dir))
            .replace("/tmp/silvasonic-offline-proof", str(offline_work))
            .replace(" -o silvasonic -g silvasonic", "")
            .replace(
                'install -m 0755 /usr/bin/caddy "$OFFLINE_ROOT/usr/bin/caddy"',
                f'install -m 0755 "{caddy_standin}" "$OFFLINE_ROOT/usr/bin/caddy"',
            )
            .replace(
                'install -m 0755 /usr/bin/caddy "$CACHE_ROOT/usr/bin/caddy"',
                f'install -m 0755 "{caddy_standin}" "$CACHE_ROOT/usr/bin/caddy"',
            )
        )

        script = (
            "set -euo pipefail\n"
            f'TARBALL_NAME="{tarball_path.name}"\n'
            f'RELEASE_ID="{release_id}"\n'
            f'INSTALL_PATH="{fake_bin}:{extra_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
            f'export PATH="{extra_bin}:$PATH"\n'
            f"{adapted}\n"
        )
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"Proof 6 failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        assert "Verified offline model-cache install" in res.stdout

    @pytest.mark.parametrize(
        "result_file",
        ["/tmp/install-result.json", "/tmp/status-result.json"],
    )
    def test_proof4_install_and_status_emit_error_json_to_log_on_failure(
        self, tmp_path: Path, result_file: str
    ) -> None:
        """L2: failing install.py install/status still prints error JSON under set -euo pipefail."""
        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        logical_lines = proof_run.replace("\\\n", " ").splitlines()

        cmd_idx = next(
            i
            for i, line in enumerate(logical_lines)
            if "install.py" in line and result_file in line
        )
        snippet_lines = [logical_lines[cmd_idx]]
        if cmd_idx + 1 < len(logical_lines) and f"cat {result_file}" in logical_lines[cmd_idx + 1]:
            snippet_lines.append(logical_lines[cmd_idx + 1])

        local_result = tmp_path / Path(result_file).name
        snippet = "\n".join(snippet_lines).replace(result_file, str(local_result))

        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        fake_py = fake_bin / "python3"
        fake_py.write_text(
            '#!/bin/sh\nprintf \'{"ok": false, "error": "boom-diagnostic"}\\n\'\nexit 4\n',
            encoding="utf-8",
        )
        fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)

        script = (
            "set -euo pipefail\n"
            f'INSTALL_PATH="{fake_bin}:/usr/bin:/bin"\n'
            f'FAKE_ROOT="{tmp_path / "fake-root"}"\n'
            'TARBALL_NAME="silvasonic-0.13.0+01234567-linux-arm64.tar.zst"\n'
            f"{snippet}\n"
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

        assert proc.returncode == 4, (
            f"expected failure exit 4, got {proc.returncode}: {proc.stderr}"
        )
        assert "boom-diagnostic" in proc.stdout, (
            f"error JSON was lost from job log on failure (stdout={proc.stdout!r})"
        )

    def test_all_workflows_pin_every_action_to_full_commit_sha(self) -> None:
        workflow_files = sorted(_WORKFLOWS.glob("*.yml"))
        assert _WORKFLOW in workflow_files
        assert (_WORKFLOWS / "fleet-image.yml") in workflow_files
        for wf_path in workflow_files:
            doc = _load(wf_path)
            for job_id, job in doc.get("jobs", {}).items():
                for step in job.get("steps", []):
                    if "uses" not in step:
                        continue
                    ref = str(step["uses"])
                    assert _SHA_PIN_RE.match(ref), f"{wf_path.name}:{job_id} unpinned action: {ref}"

    def test_docs_document_stage2_bundle_dispatch_download_and_sha256_check(self) -> None:
        native_readme = (_ROOT / "deploy" / "native" / "README.md").read_text(encoding="utf-8")
        checklist = (_ROOT / "docs" / "development" / "release_checklist.md").read_text(
            encoding="utf-8"
        )

        for label, text in (
            ("deploy/native/README.md", native_readme),
            ("docs/development/release_checklist.md", checklist),
        ):
            assert "gh workflow run stage2-bundle.yml -f ref=" in text, label
            assert "gh run download" in text, label
            assert "silvasonic-stage2-" in text, label
            assert "SHA-256" in text, label
