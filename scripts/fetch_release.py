#!/usr/bin/env python3
"""Fetch and verify a CI-built Silvasonic native Recorder release tarball.

Downloads the release artefact(s) of a commit's successful CI run using
``gh run download`` into ``.tmp/releases/`` and verifies the embedded
``manifest.json`` and every artefact checksum before moving the tarball into
place.  Refuses any run that is not green.  Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")

_TARGET_TO_ARCH: dict[str, str] = {
    "aarch64": "arm64",
    "x86_64": "amd64",
}

_HELP_EPILOG = """exit codes:
  0  success
  1  fetch, verification, or unexpected internal error (JSON on stdout)
  2  CLI usage error
"""

_ALLOWED_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "binary",
        "python_env",
        "web_bundle",
        "systemd_unit",
        "udev_rule",
        "tmpfiles_conf",
        "migration",
        "config",
        "contract",
        "other",
    }
)

_CONTRACT_SEMVER_RE = re.compile(
    r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)

_MAX_SUPPORTED_CONTRACT_VERSION = 1


class FetchReleaseError(RuntimeError):
    """Raised when fetching or verifying a release artefact fails."""


def _decompress_zstd(data: bytes) -> bytes:
    """Decompress a Zstandard frame using Python 3.14 stdlib or the ``zstd`` CLI."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        try:
            decompressed: bytes = stdlib_zstd.decompress(data)
            return decompressed
        except Exception as exc:
            raise FetchReleaseError(f"corrupted zstd archive: {exc}") from exc

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise FetchReleaseError(
            "zstd CLI is required to verify .tar.zst on Python <3.14 (install package 'zstd')"
        )
    proc = subprocess.run(
        [zstd_bin, "-dc"],
        input=data,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise FetchReleaseError(f"zstd decompression failed: {err}")
    return proc.stdout


def _is_safe_relpath(rel_path: str) -> bool:
    """Return True iff ``rel_path`` is a safe relative POSIX path with no traversal."""
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return False
    parts = rel_path.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def verify_tarball_manifest(
    tarball_path: Path,
    *,
    expected_commit: str,
    expected_arch: str | None = None,
) -> dict[str, Any]:
    """Verify ``tarball_path`` against its embedded ``manifest.json`` and ``expected_commit``.

    Returns summary metadata for the verified tarball.
    """
    raw_bytes = tarball_path.read_bytes()
    tar_bytes = _decompress_zstd(raw_bytes)

    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    raise FetchReleaseError(
                        f"unsafe non-regular tar member {member.name!r} in {tarball_path.name}"
                    )
                if not _is_safe_relpath(member.name):
                    raise FetchReleaseError(
                        f"unsafe tar member path {member.name!r} in {tarball_path.name}"
                    )
                if member.name in files:
                    raise FetchReleaseError(
                        f"duplicate tar member {member.name!r} in {tarball_path.name}"
                    )
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise FetchReleaseError(f"unable to read tar member {member.name!r}")
                files[member.name] = extracted.read()
    except tarfile.TarError as exc:
        raise FetchReleaseError(f"corrupted tar archive {tarball_path.name}: {exc}") from exc

    if "manifest.json" not in files:
        raise FetchReleaseError(f"manifest.json missing from {tarball_path.name}")

    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchReleaseError(f"invalid manifest.json in {tarball_path.name}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise FetchReleaseError("manifest.json must be a JSON object")

    contract_version = manifest.get("contract_version", 1)
    if (
        not isinstance(contract_version, int)
        or isinstance(contract_version, bool)
        or contract_version < 1
    ):
        raise FetchReleaseError(f"invalid manifest contract_version: {contract_version!r}")
    if contract_version > _MAX_SUPPORTED_CONTRACT_VERSION:
        raise FetchReleaseError(
            f"unsupported release-manifest contract_version {contract_version} "
            f"(max supported: {_MAX_SUPPORTED_CONTRACT_VERSION})"
        )

    version = manifest.get("version")
    commit = manifest.get("commit")
    built_at = manifest.get("built_at")
    target_arch = manifest.get("target_arch")
    contracts = manifest.get("contracts")
    artifacts = manifest.get("artifacts")

    if not isinstance(version, str) or not _SEMVER_RE.match(version):
        raise FetchReleaseError(f"invalid manifest version: {version!r}")
    if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
        raise FetchReleaseError(f"invalid manifest commit: {commit!r}")
    if commit != expected_commit:
        raise FetchReleaseError(
            f"manifest commit {commit} does not match requested commit {expected_commit}"
        )
    if not isinstance(built_at, str) or not built_at.strip():
        raise FetchReleaseError(f"invalid manifest built_at: {built_at!r}")
    try:
        parsed_built_at = dt.datetime.fromisoformat(built_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FetchReleaseError(f"invalid manifest built_at timestamp: {built_at!r}") from exc
    if parsed_built_at.tzinfo is None:
        raise FetchReleaseError(f"manifest built_at must include timezone offset: {built_at!r}")
    if not isinstance(target_arch, str) or target_arch not in _TARGET_TO_ARCH:
        raise FetchReleaseError(f"unsupported manifest target_arch: {target_arch!r}")
    mapped_arch = _TARGET_TO_ARCH[target_arch]
    if expected_arch is not None and mapped_arch != expected_arch:
        raise FetchReleaseError(
            f"manifest target_arch {target_arch!r} ({mapped_arch!r}) in {tarball_path.name} "
            f"does not match requested arch {expected_arch!r}"
        )
    if "target_os" in manifest:
        target_os = manifest["target_os"]
        if not isinstance(target_os, str) or not target_os.strip():
            raise FetchReleaseError(f"invalid manifest target_os: {target_os!r}")
    if not isinstance(contracts, dict) or not contracts:
        raise FetchReleaseError("manifest contracts must be a non-empty object")
    for cname, cver in contracts.items():
        if (
            not isinstance(cname, str)
            or not cname.strip()
            or not isinstance(cver, str)
            or not _CONTRACT_SEMVER_RE.match(cver)
        ):
            raise FetchReleaseError(f"invalid manifest contract entry {cname!r}: {cver!r}")

    release_id = f"{version}+{commit[:8]}"
    expected_name = f"silvasonic-{release_id}-linux-{_TARGET_TO_ARCH[target_arch]}.tar.zst"
    if tarball_path.name != expected_name:
        raise FetchReleaseError(
            f"tarball name {tarball_path.name!r} does not match manifest {expected_name!r}"
        )

    if not isinstance(artifacts, list) or not artifacts:
        raise FetchReleaseError("manifest artifacts must be a non-empty list")

    listed_paths: set[str] = set()
    for item in artifacts:
        if not isinstance(item, dict):
            raise FetchReleaseError("manifest artifact entry must be an object")
        rel_path = item.get("path")
        kind = item.get("kind")
        size_bytes = item.get("size_bytes")
        sha256 = item.get("sha256")
        executable = item.get("executable", False)
        if not isinstance(rel_path, str) or not _is_safe_relpath(rel_path):
            raise FetchReleaseError(f"invalid artifact path in manifest: {rel_path!r}")
        if not isinstance(kind, str) or kind not in _ALLOWED_ARTIFACT_KINDS:
            raise FetchReleaseError(f"unsupported artifact kind for {rel_path}: {kind!r}")
        if not isinstance(executable, bool):
            raise FetchReleaseError(
                f"invalid artifact executable flag for {rel_path}: {executable!r}"
            )
        if rel_path in listed_paths:
            raise FetchReleaseError(f"duplicate artifact path in manifest: {rel_path!r}")
        listed_paths.add(rel_path)

        if rel_path not in files:
            raise FetchReleaseError(f"artifact listed in manifest missing from tarball: {rel_path}")
        payload = files[rel_path]
        if (
            not isinstance(size_bytes, int)
            or isinstance(size_bytes, bool)
            or len(payload) != size_bytes
        ):
            raise FetchReleaseError(
                f"size mismatch for {rel_path}: expected {size_bytes}, got {len(payload)}"
            )
        if not isinstance(sha256, str) or not _SHA256_RE.match(sha256):
            raise FetchReleaseError(f"invalid sha256 format for {rel_path}: {sha256!r}")
        actual_sha = hashlib.sha256(payload).hexdigest()
        if actual_sha != sha256:
            raise FetchReleaseError(
                f"sha256 mismatch for {rel_path}: expected {sha256}, got {actual_sha}"
            )

    extra = sorted(set(files) - listed_paths - {"manifest.json"})
    if extra:
        raise FetchReleaseError(f"unlisted file(s) in tarball: {', '.join(extra)}")

    return {
        "release_id": release_id,
        "version": version,
        "commit": commit,
        "target_arch": target_arch,
        "arch": _TARGET_TO_ARCH[target_arch],
        "tarball_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "artifact_count": len(artifacts),
    }


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Invoke the ``gh`` CLI found on ``PATH``."""
    gh_bin = shutil.which("gh")
    if gh_bin is None:
        raise FetchReleaseError("gh CLI not found on PATH")
    return subprocess.run([gh_bin, *args], capture_output=True, text=True, check=False)


def _select_green_run(runs: list[dict[str, Any]], commit_prefix: str) -> dict[str, Any]:
    """Select the newest completed successful CI run matching ``commit_prefix``."""
    matching = [
        run
        for run in runs
        if isinstance(run.get("headSha"), str) and run["headSha"].lower().startswith(commit_prefix)
    ]
    if not matching:
        raise FetchReleaseError(f"no CI workflow run found for commit {commit_prefix}")

    distinct_shas = sorted({run["headSha"].lower() for run in matching})
    if len(distinct_shas) > 1:
        matched_list = ", ".join(sha[:12] for sha in distinct_shas)
        raise FetchReleaseError(
            f"ambiguous commit prefix {commit_prefix!r}: matches multiple commits ({matched_list})"
        )

    green = [
        run
        for run in matching
        if run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("event") == "push"
        and run.get("headBranch") == "main"
    ]
    if not green:
        summary = ", ".join(
            f"run {run.get('databaseId')} ({run.get('event')}/{run.get('headBranch')}: "
            f"{run.get('status')}/{run.get('conclusion')})"
            for run in matching
        )
        raise FetchReleaseError(
            f"refusing to fetch release for commit {commit_prefix}: "
            f"no green push run on main ({summary})"
        )

    green.sort(key=lambda run: str(run.get("createdAt", "")), reverse=True)
    return green[0]


def fetch_release(
    *,
    commit: str,
    output_dir: Path,
    arch: str = "all",
    workflow: str = "ci.yml",
    repo: str | None = None,
) -> dict[str, Any]:
    """Download and verify CI release tarball(s) for ``commit`` into ``output_dir``."""
    normalized = commit.strip().lower()
    if not _HEX_PREFIX_RE.match(normalized):
        raise FetchReleaseError(f"commit must be 7-40 lowercase hex characters, got {commit!r}")

    list_cmd = [
        "run",
        "list",
        "--workflow",
        workflow,
        "--json",
        "databaseId,headSha,event,headBranch,status,conclusion,url,createdAt",
        "--limit",
        "50",
    ]
    if _COMMIT_RE.match(normalized):
        list_cmd.extend(["--commit", normalized])
    if repo:
        list_cmd.extend(["--repo", repo])

    proc = _run_gh(list_cmd)
    if proc.returncode != 0:
        raise FetchReleaseError(f"gh run list failed: {proc.stderr.strip() or proc.stdout.strip()}")

    try:
        runs = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise FetchReleaseError(f"invalid JSON from gh run list: {exc}") from exc
    if not isinstance(runs, list):
        raise FetchReleaseError("unexpected non-list JSON from gh run list")

    chosen = _select_green_run(runs, normalized)
    full_sha = str(chosen["headSha"]).lower()
    run_id = int(chosen["databaseId"])

    with tempfile.TemporaryDirectory(prefix="silvasonic-fetch-") as tmp:
        stage_dir = Path(tmp)
        dl_cmd = ["run", "download", str(run_id), "--dir", str(stage_dir)]
        if arch == "all":
            dl_cmd.extend(["--pattern", f"silvasonic-release-{full_sha}-*"])
        else:
            dl_cmd.extend(["--name", f"silvasonic-release-{full_sha}-{arch}"])
        if repo:
            dl_cmd.extend(["--repo", repo])

        dl_proc = _run_gh(dl_cmd)
        if dl_proc.returncode != 0:
            msg = dl_proc.stderr.strip() or dl_proc.stdout.strip()
            raise FetchReleaseError(f"gh run download failed for run {run_id}: {msg}")

        downloaded = sorted(stage_dir.rglob("*.tar.zst"))
        if not downloaded:
            raise FetchReleaseError(
                f"no .tar.zst release tarball found in CI run {run_id} artefacts"
            )

        verified_entries: list[tuple[Path, dict[str, Any]]] = []
        req_arch = None if arch == "all" else arch
        for tarball in downloaded:
            meta = verify_tarball_manifest(
                tarball, expected_commit=full_sha, expected_arch=req_arch
            )
            verified_entries.append((tarball, meta))

        output_dir.mkdir(parents=True, exist_ok=True)
        installed_files: list[dict[str, Any]] = []
        for tarball, meta in verified_entries:
            dest = output_dir / tarball.name
            tmp_dest = output_dir / f".{tarball.name}.tmp.{os.getpid()}"
            try:
                shutil.copy2(tarball, tmp_dest)
                os.replace(tmp_dest, dest)
            finally:
                if tmp_dest.exists():
                    tmp_dest.unlink()
            installed_files.append({"path": str(dest), **meta})

    return {
        "ok": True,
        "commit": full_sha,
        "run_id": run_id,
        "run_url": chosen.get("url"),
        "files": installed_files,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``scripts/fetch_release.py``."""
    parser = argparse.ArgumentParser(
        description=(
            "Download and verify a commit's Silvasonic release tarball from its green CI run."
        ),
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "commit",
        help="Full 40-char Git commit SHA or unique hex prefix (>=7 chars).",
    )
    parser.add_argument(
        "--arch",
        choices=("arm64", "amd64", "all"),
        default="all",
        help="Architecture artefact to download (default: all).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROJECT_ROOT / ".tmp" / "releases",
        help="Target directory for verified tarballs (default: .tmp/releases).",
    )
    parser.add_argument(
        "--workflow",
        default="ci.yml",
        help="GitHub Actions workflow filename (default: ci.yml).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Optional GitHub repository override (<owner>/<name>) passed to gh.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success and 1 on error."""
    args = build_parser().parse_args(argv)
    try:
        result = fetch_release(
            commit=args.commit,
            output_dir=args.output_dir,
            arch=args.arch,
            workflow=args.workflow,
            repo=args.repo,
        )
    except FetchReleaseError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 1,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                indent=2,
            )
        )
        return 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 1,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                indent=2,
            )
        )
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
