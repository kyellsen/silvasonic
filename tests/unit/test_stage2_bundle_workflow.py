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
import py_compile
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
        if rel in (
            "deploy/native/stage2/systemd/silvasonic-memory-class.service",
            "deploy/native/stage2/systemd/silvasonic-network-helper.service",
        ):
            # Plain systemd oneshot (memory-class, ADR-0056 §2.7 P6b) and native Rust binary
            # (network-helper, ADR-0059 step 1) do not start through Python.
            continue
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


def _write_root_mode_python_shim(
    shim_path: Path,
    *,
    sandbox_root: Path,
    non_root_prefixes: list[Path],
) -> None:
    """Write a ``python3`` shim that runs ``install.py`` with simulated root permission checks.

    For ``python3 -I <...>/install.py ...`` calls, simulates ``os.geteuid() == 0`` while keeping
    the real filesystem ``st_mode`` bits for every path under ``sandbox_root`` (so a ``0o1777``
    parent directory or non-``0o700`` staging dir triggers ``install.py``'s real
    ``_verify_root_only_writable`` guard).  Paths under ``non_root_prefixes`` (the station data
    root) keep their real non-zero UID so ``resolve_data_root_owner`` accepts them.  Ancestors
    strictly above ``sandbox_root`` have ``0o022`` masked off so the test runner's own temp root
    never interferes with the test's controlled ``0o700`` / ``0o1777`` directories.
    """
    sandbox_str = str(sandbox_root.resolve())
    non_root_strs = [str(p.resolve()) for p in non_root_prefixes]
    bootstrap = (
        "import os, runpy, sys\n"
        f"_SANDBOX = {sandbox_str!r}\n"
        f"_NON_ROOT = {non_root_strs!r}\n"
        "_real_stat = os.stat\n"
        "_real_lstat = os.lstat\n"
        "def _adjust(path, st):\n"
        "    if not isinstance(path, (str, bytes, os.PathLike)):\n"
        "        return st\n"
        "    p = os.path.normpath(os.fsdecode(os.fspath(path)))\n"
        "    for nr in _NON_ROOT:\n"
        "        if p == nr or p.startswith(nr + '/'):\n"
        "            return st\n"
        "    if p == _SANDBOX or p.startswith(_SANDBOX + '/'):\n"
        "        mode = st.st_mode\n"
        "    else:\n"
        "        mode = st.st_mode & ~0o022\n"
        "    return os.stat_result((mode, st.st_ino, st.st_dev, st.st_nlink, 0, 0, "
        "st.st_size, st.st_atime, st.st_mtime, st.st_ctime))\n"
        "def _stat(path, *args, **kwargs):\n"
        "    st = _real_stat(path, *args, **kwargs)\n"
        "    return st if kwargs.get('dir_fd') is not None else _adjust(path, st)\n"
        "def _lstat(path, *args, **kwargs):\n"
        "    st = _real_lstat(path, *args, **kwargs)\n"
        "    return st if kwargs.get('dir_fd') is not None else _adjust(path, st)\n"
        "os.geteuid = lambda: 0\n"
        "os.chown = lambda *a, **kw: None\n"
        "os.fchown = lambda *a, **kw: None\n"
        "os.stat = _stat\n"
        "os.lstat = _lstat\n"
        "script = sys.argv[1]\n"
        "sys.argv = [script, *sys.argv[2:]]\n"
        "runpy.run_path(script, run_name='__main__')\n"
    )
    shim_path.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"_REAL_PY = {sys.executable!r}\n"
        f"_BOOT = {bootstrap!r}\n"
        "args = sys.argv[1:]\n"
        "if len(args) >= 2 and args[0] == '-I' and args[1].endswith('/install.py'):\n"
        "    os.execv(_REAL_PY, [_REAL_PY, '-I', '-c', _BOOT, *args[1:]])\n"
        "os.execv(_REAL_PY, [_REAL_PY, *args])\n",
        encoding="utf-8",
    )
    shim_path.chmod(0o755)


def _derive_operator_staged_files(native_dir: Path) -> set[str]:
    """Transitively derive every native ``.py`` loaded beside ``install.py``/``migrate_station.py``.

    Walks AST imports (non-stdlib), ``.with_name("<file>.py")``, and ``... / "<file>.py"``
    expressions starting from the operator-staged entrypoints so adding a new sibling module
    can never be forgotten in the single staged-file list.
    """
    entrypoints = ("install.py", "migrate_station.py")
    discovered: set[str] = set(entrypoints)
    frontier: list[str] = list(entrypoints)
    stdlib = sys.stdlib_module_names

    while frontier:
        current = frontier.pop()
        src_path = native_dir / current
        assert src_path.is_file(), f"missing native script: {src_path}"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        found_here: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib and (native_dir / f"{top}.py").is_file():
                        found_here.add(f"{top}.py")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top not in stdlib and (native_dir / f"{top}.py").is_file():
                    found_here.add(f"{top}.py")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "with_name"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.endswith(".py")
                and (native_dir / node.args[0].value).is_file()
            ):
                found_here.add(node.args[0].value)
            elif (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant)
                and isinstance(node.right.value, str)
                and node.right.value.endswith(".py")
                and (native_dir / node.right.value).is_file()
            ):
                found_here.add(node.right.value)
        for item in sorted(found_here - discovered):
            discovered.add(item)
            frontier.append(item)
    return discovered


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
        assert "bin/silvasonic-network-helper" in proof_run
        assert '"$RELEASE_DIR/bin/silvasonic-network-helper" --version' in proof_run
        assert '"opt/silvasonic/current/bin/silvasonic-network-helper"' in proof_run
        assert 'entries["bin/silvasonic-network-helper"]' in proof_run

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
        """F1 + s2-18: run Proof 4 (including staging) under simulated root mode checks."""
        installer_tests_path = _ROOT / "tests" / "unit" / "test_stage2_installer.py"
        spec = importlib.util.spec_from_file_location(
            "_stage2_installer_fixture", installer_tests_path
        )
        assert spec is not None and spec.loader is not None
        installer_fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer_fixture)

        native_dir = _ROOT / "deploy" / "native"
        tarball_path, release_id = installer_fixture._build_stage2_tarball(
            tmp_path,
            stage=2,
            extra_files={
                "deploy/native/install.py": ((native_dir / "install.py").read_bytes(), True),
                "deploy/native/migrate_station.py": (
                    (native_dir / "migrate_station.py").read_bytes(),
                    False,
                ),
                "deploy/native/recorder_check.py": (
                    (native_dir / "recorder_check.py").read_bytes(),
                    False,
                ),
            },
        )
        # Unpack the tarball into a simulated $RELEASE_DIR just like Proof 1 does before Proof 4.
        release_dir = tmp_path / "unpacked-release"
        release_dir.mkdir()
        raw_tar = importlib.import_module("compression.zstd").decompress(tarball_path.read_bytes())
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            tf.extractall(release_dir, filter="data")

        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        start_marker = 'echo "=== Proof 4:'
        end_marker = 'echo "=== Proof 5:'
        start_idx = proof_run.index(start_marker)
        end_idx = proof_run.index(end_marker)
        proof4_section = proof_run[start_idx:end_idx]

        # Simulated `/root` (0700) for staging and `/tmp` (01777, world-writable sticky) for
        # $FAKE_ROOT — matching the exact permission layout inside the GitHub proof container.
        sim_root = tmp_path / "sim-root"
        sim_root.mkdir(mode=0o700)
        sim_root.chmod(0o700)
        stage_dir = sim_root / "silvasonic-stage2-proof"

        sim_tmp = tmp_path / "sim-tmp"
        sim_tmp.mkdir()
        sim_tmp.chmod(0o1777)
        fake_root = sim_tmp / "silvasonic-fake-root"
        fake_bin = sim_tmp / "silvasonic-fake-bin"
        install_json = sim_tmp / "install-result.json"
        status_json = sim_tmp / "status-result.json"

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
        _write_root_mode_python_shim(
            extra_bin / "python3",
            sandbox_root=tmp_path,
            non_root_prefixes=[fake_root / "var" / "lib" / "silvasonic"],
        )
        caddy_standin = extra_bin / "caddy-2.6.2"
        caddy_standin.write_text(
            "#!/bin/sh\necho 'v2.6.2 h1:synthetic'\nexit 0\n",
            encoding="utf-8",
        )
        caddy_standin.chmod(0o755)

        def _build_proof4_script(section: str, target_stage: Path) -> str:
            adapted = (
                section.replace("/root/silvasonic-stage2-proof", str(target_stage))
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
            return (
                "set -euo pipefail\n"
                f'RELEASE_DIR="{release_dir}"\n'
                f'TARBALL="{tarball_path}"\n'
                f'TARBALL_NAME="{tarball_path.name}"\n'
                f'RELEASE_ID="{release_id}"\n'
                f'export PATH="{extra_bin}:$PATH"\n'
                f'export SILVASONIC_PROOF_INSTALL_JSON="{install_json}"\n'
                f'export SILVASONIC_PROOF_STATUS_JSON="{status_json}"\n'
                f"{adapted}\n"
            )

        res = subprocess.run(
            ["bash", "-c", _build_proof4_script(proof4_section, stage_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Proof 4 failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        assert f"Verified install.py Stage 2 --root install + status for {release_id}" in res.stdout

        # Negative control 1 (s2-18): a world-writable parent of the staging directory MUST make
        # Proof 4 fail under the real root-only-writable check (cannot pass locally and fail in CI).
        ww_parent = tmp_path / "world-writable-parent"
        ww_parent.mkdir()
        ww_parent.chmod(0o1777)
        ww_res = subprocess.run(
            ["bash", "-c", _build_proof4_script(proof4_section, ww_parent / "proof")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert ww_res.returncode == 3, (
            f"expected exit 3 on world-writable staging parent, got {ww_res.returncode}\n"
            f"STDOUT:\n{ww_res.stdout}\nSTDERR:\n{ww_res.stderr}"
        )
        assert "writable by non-root" in ww_res.stdout, ww_res.stdout

        # Negative control 2 (s2-18): removing recorder_check.py from stage_dir while $FAKE_ROOT
        # lives under 0o1777 sim-tmp MUST reproduce the exact GitHub Proof 4 failure (exit 3).
        rc_staged = stage_dir / "recorder_check.py"
        assert rc_staged.is_file(), "Proof 4 must stage recorder_check.py beside install.py"
        rc_staged.unlink()
        shutil.rmtree(fake_root)
        missing_rc_section = proof4_section[proof4_section.index('FAKE_ROOT="/tmp/') :]
        missing_rc_res = subprocess.run(
            ["bash", "-c", _build_proof4_script(missing_rc_section, stage_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_rc_res.returncode == 3, (
            f"expected exit 3 when recorder_check.py is omitted from stage_dir, "
            f"got {missing_rc_res.returncode}\nSTDOUT:\n{missing_rc_res.stdout}"
        )
        assert "refusing recorder_check.py" in missing_rc_res.stdout, missing_rc_res.stdout
        assert "writable by non-root" in missing_rc_res.stdout, missing_rc_res.stdout

        # Re-run clean Proof 4 so the installed tree is ready for the Caddyfile & validator checks.
        res_clean = subprocess.run(
            ["bash", "-c", _build_proof4_script(proof4_section, stage_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr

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

        native_dir = _ROOT / "deploy" / "native"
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
            extra_files={
                "deploy/native/install.py": ((native_dir / "install.py").read_bytes(), True),
                "deploy/native/migrate_station.py": (
                    (native_dir / "migrate_station.py").read_bytes(),
                    False,
                ),
                "deploy/native/recorder_check.py": (
                    (native_dir / "recorder_check.py").read_bytes(),
                    False,
                ),
            },
        )

        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        start_marker = 'echo "=== Proof 6:'
        start_idx = proof_run.index(start_marker)
        end_idx = proof_run.index("PROOF_EOF", start_idx)
        proof6_section = proof_run[start_idx:end_idx]

        sim_root = tmp_path / "sim-root"
        sim_root.mkdir(mode=0o700)
        sim_root.chmod(0o700)
        stage_dir = sim_root / "stage"
        stage_dir.mkdir(mode=0o700)
        stage_dir.chmod(0o700)
        for name in ("install.py", "migrate_station.py", "recorder_check.py"):
            shutil.copy2(native_dir / name, stage_dir / name)
            (stage_dir / name).chmod(0o644)
        shutil.copy2(tarball_path, stage_dir / tarball_path.name)
        (stage_dir / tarball_path.name).chmod(0o644)

        sim_tmp = tmp_path / "sim-tmp"
        sim_tmp.mkdir()
        sim_tmp.chmod(0o1777)
        offline_work = sim_tmp / "offline-proof"

        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        for tool_name, body in (
            (
                "systemctl",
                '#!/bin/sh\nif [ "$1" = "is-active" ]; then echo inactive; exit 3; fi\nexit 0\n',
            ),
            ("udevadm", "#!/bin/sh\nexit 0\n"),
            ("systemd-tmpfiles", "#!/bin/sh\nexit 0\n"),
            ("systemd-sysusers", "#!/bin/sh\nexit 0\n"),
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
        _write_root_mode_python_shim(
            extra_bin / "python3",
            sandbox_root=tmp_path,
            non_root_prefixes=[
                offline_work / "empty-root" / "var" / "lib" / "silvasonic",
                offline_work / "cache-root" / "var" / "lib" / "silvasonic",
            ],
        )
        caddy_standin = extra_bin / "caddy-2.6.2"
        caddy_standin.write_text(
            "#!/bin/sh\necho 'v2.6.2 h1:synthetic'\nexit 0\n", encoding="utf-8"
        )
        caddy_standin.chmod(0o755)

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

    def test_operator_staged_files_derived_from_imports_match_workflow_and_guide(
        self, tmp_path: Path
    ) -> None:
        """s2-18 (3): one canonical staged-file list derived from imports matches code/wf/guide."""
        native_dir = _ROOT / "deploy" / "native"
        derived = _derive_operator_staged_files(native_dir)
        assert derived == {"install.py", "migrate_station.py", "recorder_check.py"}

        # Negative control: a 4th sibling loaded by install.py MUST be detected by derivation.
        synth_dir = tmp_path / "synth-native"
        synth_dir.mkdir()
        (synth_dir / "install.py").write_text(
            'from pathlib import Path\nPath(__file__).with_name("recorder_check.py")\n'
            'Path(__file__).with_name("extra_helper.py")\n',
            encoding="utf-8",
        )
        (synth_dir / "migrate_station.py").write_text(
            'from pathlib import Path\nPath(__file__).with_name("install.py")\n',
            encoding="utf-8",
        )
        (synth_dir / "recorder_check.py").write_text("", encoding="utf-8")
        (synth_dir / "extra_helper.py").write_text("", encoding="utf-8")
        assert "extra_helper.py" in _derive_operator_staged_files(synth_dir)

        # 1. Single source of truth in deploy/native/install.py matches derived list + _STAGE_HINT.
        spec = importlib.util.spec_from_file_location(
            "silvasonic_install_staged_sot", native_dir / "install.py"
        )
        assert spec is not None and spec.loader is not None
        install_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = install_mod
        spec.loader.exec_module(install_mod)

        assert hasattr(install_mod, "OPERATOR_STAGED_FILES"), (
            "deploy/native/install.py must define OPERATOR_STAGED_FILES as the single file list"
        )
        canonical = tuple(install_mod.OPERATOR_STAGED_FILES)
        assert set(canonical) == derived, f"OPERATOR_STAGED_FILES={canonical!r} != {derived!r}"
        for fname in canonical:
            assert fname in install_mod._STAGE_HINT, f"{fname} missing from install._STAGE_HINT"

        # 2. Workflow Proof 4 stages the exact same list into /root/silvasonic-stage2-proof.
        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        p4_start = proof_run.index('echo "=== Proof 4:')
        p4_end = proof_run.index('FAKE_ROOT="/tmp/silvasonic-fake-root"', p4_start)
        p4_stage_block = proof_run[p4_start:p4_end]
        wf_staged: set[str] = set()
        for match in re.finditer(r"\bfor\s+\w+\s+in\s+([^;\n]+)", p4_stage_block):
            wf_staged.update(re.findall(r"[A-Za-z0-9_]+\.py", match.group(1)))
        for match in re.finditer(
            r"\$RELEASE_DIR/deploy/native/([A-Za-z0-9_]+\.py)", p4_stage_block
        ):
            wf_staged.add(match.group(1))
        assert wf_staged == derived, (
            f"Proof 4 staging block stages {sorted(wf_staged)}, expected {sorted(derived)}"
        )

        # 3. Guide staging section & cut-over section both name the exact same list.
        readme = (native_dir / "README.md").read_text(encoding="utf-8")

        stage_sec_start = readme.index("### Root-Only Staging Before Running `install.py`")
        stage_sec_end = readme.index("After installation,", stage_sec_start)
        stage_sec = readme[stage_sec_start:stage_sec_end]
        guide_stage_files = set(re.findall(r"\b([A-Za-z0-9_]+\.py)\b", stage_sec))
        assert guide_stage_files == derived, (
            f"README staging section lists {sorted(guide_stage_files)}, expected {sorted(derived)}"
        )
        bash_match = re.search(r"```bash\n(.*?)```", stage_sec, re.DOTALL)
        assert bash_match is not None, "README staging section missing bash snippet"
        guide_stage_cmd_files = set(re.findall(r"\b([A-Za-z0-9_]+\.py)\b", bash_match.group(1)))
        assert guide_stage_cmd_files == derived, (
            f"README staging bash snippet copies {sorted(guide_stage_cmd_files)}, "
            f"expected {sorted(derived)}"
        )

        cutover_sec_start = readme.index("### Operator Command Sequence (AS-IS)")
        cutover_sec_end = readme.index("A station has", cutover_sec_start)
        cutover_sec = readme[cutover_sec_start:cutover_sec_end]
        guide_cutover_files = set(re.findall(r"\b([A-Za-z0-9_]+\.py)\b", cutover_sec))
        assert guide_cutover_files == derived, (
            f"README cut-over section lists {sorted(guide_cutover_files)}, "
            f"expected {sorted(derived)}"
        )

    def test_packed_stage2_tarball_contains_every_operator_staged_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """s2-18 (4): packed Stage 2 tarball member list contains every operator-staged file."""
        native_dir = _ROOT / "deploy" / "native"
        derived = _derive_operator_staged_files(native_dir)

        work_tmp = tmp_path / "work-tmp"
        work_tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(work_tmp))

        fake_bin = tmp_path / "silvasonic-recorder"
        fake_bin.write_bytes(b"#!/bin/sh\necho 0.13.0+aaaaaaaa\n")
        fake_bin.chmod(0o755)
        fake_helper_bin = tmp_path / "silvasonic-network-helper"
        fake_helper_bin.write_bytes(b"#!/bin/sh\necho silvasonic-network-helper 0.13.0+aaaaaaaa\n")
        fake_helper_bin.chmod(0o755)

        python_dir = tmp_path / "python"
        (python_dir / "bin").mkdir(parents=True)
        (python_dir / "bin" / "python3").write_bytes(b"#!/bin/sh\nexit 0\n")
        (python_dir / "bin" / "python3").chmod(0o755)

        version = build_release.read_workspace_version(_ROOT)
        commit = build_release.resolve_commit(_ROOT, None)
        release_id = f"{version}+{commit[:8]}"

        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        venv_dir = tmp_path / "venv"
        (venv_dir / "bin").mkdir(parents=True)
        (venv_dir / "bin" / "python").write_bytes(b"#!/bin/sh\nexit 0\n")
        (venv_dir / "bin" / "python").chmod(0o755)
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = /opt/silvasonic/releases/{release_id}/python/bin\n",
            encoding="utf-8",
        )
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        site_packages.mkdir(parents=True)
        probe_mod = site_packages / "_s2_probe.py"
        probe_mod.write_text("READY = True\n", encoding="utf-8")
        py_compile.compile(
            str(probe_mod),
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )

        web_dir = tmp_path / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<!doctype html><html></html>\n", encoding="utf-8")

        pkg = build_release.package_release(
            repo_root=_ROOT,
            binary_path=fake_bin,
            network_helper_binary_path=fake_helper_bin,
            arch="arm64",
            commit=commit,
            output_dir=tmp_path / "out",
            built_at="2026-12-18T00:00:00Z",
            stage=2,
            python_dir=python_dir,
            venv_dir=venv_dir,
            web_dir=web_dir,
            models=None,
            bytecode_required_modules=["_s2_probe"],
            bytecode_python_executable=Path(sys.executable),
        )
        raw_tar = importlib.import_module("compression.zstd").decompress(
            pkg.tarball_path.read_bytes()
        )
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            members = set(tf.getnames())
            mf_fh = tf.extractfile("manifest.json")
            assert mf_fh is not None
            manifest = json.loads(mf_fh.read().decode("utf-8"))

        manifest_paths = {a["path"] for a in manifest["artifacts"]}
        for fname in sorted(derived):
            rel = f"deploy/native/{fname}"
            assert rel in members, f"{rel} missing from packed tarball members"
            assert rel in manifest_paths, f"{rel} missing from packed tarball manifest.json"

    def test_p6b_r6_workflow_proofs_omit_proc_meminfo_and_assert_memory_class_unit(self) -> None:
        """ADR-0044 §5.8 row P6b / R6: Proof 4 & 6 drop proc/meminfo and prove memory-class unit."""
        steps: list[dict[str, Any]] = _load(_WORKFLOW)["jobs"]["bundle"]["steps"]
        proof_run = str(next(step for step in steps if step.get("id") == "prove")["run"])
        p4_start = proof_run.index('echo "=== Proof 4:')
        p4_and_after = proof_run[p4_start:]

        assert "proc/meminfo" not in p4_and_after, (
            "Proof 4 and Proof 6 fake roots must no longer create proc/meminfo"
        )
        assert "etc/systemd/system/silvasonic-memory-class.service" in p4_and_after, (
            "Proof 4 must assert etc/systemd/system/silvasonic-memory-class.service"
        )
        assert "assert not legacy_ram.exists()" in p4_and_after
        # Ensure Proof 4 does not require 20-silvasonic-ram.conf to exist (asserts its absence).
        p4_end = proof_run.index('echo "=== Proof 5:')
        p4_block = proof_run[p4_start:p4_end]
        assert '"etc/systemd/system/silvasonic-birdnet.service.d/20-silvasonic-ram.conf",' not in (
            p4_block
        ), "Proof 4 must not assert 20-silvasonic-ram.conf exists"
        assert 'for key in ("Wants", "After"):' in p4_block, (
            "Proof 4 must verify that both workers want and follow silvasonic-memory-class.service"
        )
