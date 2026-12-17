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
import re
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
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

_STAGE2_ENTRY_MODULES: tuple[str, ...] = (
    "silvasonic.api.__main__",
    "silvasonic.bats.__main__",
    "silvasonic.birdnet.__main__",
    "silvasonic.controller.__main__",
    "silvasonic.core.database.migrate",
    "silvasonic.fleet_agent.__main__",
    "silvasonic.network_helper.__main__",
    "silvasonic.processor.__main__",
)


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
        assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] > 0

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
        for mod in _STAGE2_ENTRY_MODULES:
            assert mod in proof_run, f"proof step must import service entry module {mod}"
        assert "/usr/bin/caddy validate" in proof_run
        assert "deploy/native/stage2/caddy/Caddyfile" in proof_run
        assert "install.py" in proof_run
        assert "--root" in proof_run
        assert "init-env" in proof_run
        assert "--skip-models" in proof_run
        assert "--no-start-target" in proof_run

        py_blocks = _PYEOF_BLOCK_RE.findall(proof_run)
        assert len(py_blocks) >= 3, "expected embedded Python proof blocks"
        for idx, block in enumerate(py_blocks):
            ast.parse(block, filename=f"stage2-bundle.yml:PYEOF[{idx}]")

    @pytest.mark.parametrize(
        "result_file",
        ["/tmp/install-result.json", "/tmp/status-result.json"],
    )
    def test_proof4_install_and_status_emit_error_json_to_log_on_failure(
        self, tmp_path: Path, result_file: str
    ) -> None:
        """L2: failing install.py install/status still prints its error JSON under set -euo pipefail."""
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
