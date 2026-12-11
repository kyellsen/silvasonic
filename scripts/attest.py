#!/usr/bin/env python3
"""Run the full local CI pipeline on a clean tree and attest HEAD on GitHub.

Refuses a working tree with uncommitted or untracked-unignored changes, records
``HEAD``, runs ``scripts/ci.py`` (identically to ``just ci``), verifies that
``HEAD`` did not move during the run, and posts the ``local-ci`` = ``success``
commit status for that commit via ``gh api``.

Usage:
    python3 scripts/attest.py [--dry-run] [--remote origin]

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from common import print_error, print_step, print_success

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)

#: Commit status context read by ``scripts/ci_tier.py``.
ATTESTATION_CONTEXT = "local-ci"
ATTESTATION_STATE = "success"

_SCP_GITHUB_RE = re.compile(
    r"^[^@\s/]+@github\.com:(?P<path>[^\s]+)$",
    re.IGNORECASE,
)
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def find_tool(name: str) -> str | None:
    """Find a CLI binary on PATH or in Homebrew's bin directory."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


def parse_github_owner_repo(remote_url: str) -> tuple[str, str]:
    """Extract ``(owner, repo)`` from a GitHub Git remote URL.

    Supports HTTPS, HTTP, ``ssh://``, ``git://``, and SCP-style
    (``git@github.com:owner/repo.git``) remotes pointing at ``github.com``.

    Raises:
        ValueError: If ``remote_url`` is empty, malformed, or not a GitHub remote.
    """
    raw = remote_url.strip()
    if not raw:
        raise ValueError("GitHub remote URL is empty.")

    scp_match = _SCP_GITHUB_RE.match(raw)
    if scp_match:
        raw_path = scp_match.group("path")
    else:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme.lower() not in ("https", "http", "ssh", "git"):
            raise ValueError(f"Unsupported or non-GitHub remote URL: {raw!r}")
        if (parsed.hostname or "").lower() != "github.com":
            raise ValueError(f"Remote host is not GitHub (github.com): {raw!r}")
        raw_path = parsed.path

    segments = [part for part in raw_path.strip("/").split("/") if part]
    if len(segments) != 2:
        raise ValueError(f"Expected GitHub owner/repo path in remote URL: {raw!r}")

    owner, repo = segments[0], segments[1].removesuffix(".git")
    for part in (owner, repo):
        if not part or part in (".", "..") or not _SEGMENT_RE.match(part):
            raise ValueError(f"Invalid GitHub owner/repo segment in remote URL: {raw!r}")
    return owner, repo


def format_duration_mmss(elapsed_seconds: float) -> str:
    """Format elapsed seconds as ``<mm:ss>`` (zero-padded minutes and seconds)."""
    total = max(0, round(elapsed_seconds))
    minutes, seconds = divmod(total, 60)
    return f"{minutes:02d}:{seconds:02d}"


def format_description(elapsed_seconds: float) -> str:
    """Build the public commit status description without host, user, or path."""
    return f"full pipeline green locally in {format_duration_mmss(elapsed_seconds)}"


def build_status_command(
    owner: str,
    repo: str,
    sha: str,
    *,
    description: str,
    context: str = ATTESTATION_CONTEXT,
    state: str = ATTESTATION_STATE,
    gh: str = "gh",
) -> list[str]:
    """Assemble the ``gh api`` command that posts the commit status."""
    return [
        gh,
        "api",
        "--method",
        "POST",
        f"repos/{owner}/{repo}/statuses/{sha}",
        "-f",
        f"state={state}",
        "-f",
        f"context={context}",
        "-f",
        f"description={description}",
    ]


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a ``git`` subcommand in ``cwd`` without shell expansion."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def dirty_entries(cwd: Path = PROJECT_ROOT) -> list[str]:
    """Return uncommitted and untracked-unignored working-tree status lines."""
    result = _run_git(["status", "--porcelain=v1", "--untracked-files=all"], cwd)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"Could not inspect git status: {detail}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def head_sha(cwd: Path = PROJECT_ROOT) -> str:
    """Return the full 40-character commit SHA of ``HEAD``."""
    result = _run_git(["rev-parse", "--verify", "HEAD"], cwd)
    sha = result.stdout.strip()
    if result.returncode != 0 or not _SHA_RE.match(sha):
        detail = result.stderr.strip() or f"unexpected output {sha!r}"
        raise RuntimeError(f"Could not resolve HEAD commit: {detail}")
    return sha


def origin_owner_repo(remote: str = "origin", cwd: Path = PROJECT_ROOT) -> tuple[str, str]:
    """Resolve ``(owner, repo)`` from the configured Git remote."""
    result = _run_git(["remote", "get-url", remote], cwd)
    if result.returncode != 0 or not result.stdout.strip():
        detail = result.stderr.strip() or f"remote {remote!r} not found"
        raise RuntimeError(f"Could not read remote '{remote}': {detail}")
    return parse_github_owner_repo(result.stdout.strip())


def run_full_pipeline(cwd: Path = PROJECT_ROOT) -> int:
    """Run ``scripts/ci.py`` with clean interruption handling and return its exit code.

    Keeps ``scripts/ci.py`` in the same process group, forwards ``SIGTERM`` to
    it, and waits for it to finish its own stage and container cleanup on either
    ``SIGTERM`` or ``SIGINT`` (Ctrl-C) instead of leaving it orphaned or sending
    ``SIGKILL`` before ``memory_cap`` cleans up.
    """
    cmd = [sys.executable, str(cwd / "scripts" / "ci.py")]
    is_main = threading.current_thread() is threading.main_thread()
    proc: subprocess.Popen[bytes] | None = None
    interrupted_by: int | None = None

    def _on_signal(signum: int, _frame: object) -> None:
        nonlocal interrupted_by
        if interrupted_by is None:
            interrupted_by = signum
        if signum == signal.SIGTERM and proc is not None and proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.send_signal(signal.SIGTERM)

    previous = (
        {sig: signal.signal(sig, _on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
        if is_main
        else {}
    )
    try:
        proc = subprocess.Popen(cmd, cwd=cwd)
        if interrupted_by == signal.SIGTERM and proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.send_signal(signal.SIGTERM)
        while True:
            try:
                returncode = proc.wait()
                break
            except KeyboardInterrupt:
                if interrupted_by is None:
                    interrupted_by = signal.SIGINT
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    if returncode < 0:
        return 128 + (-returncode)
    if interrupted_by is not None and returncode == 0:
        return 128 + interrupted_by
    return returncode


def post_commit_status(
    owner: str,
    repo: str,
    sha: str,
    *,
    description: str,
    context: str = ATTESTATION_CONTEXT,
    state: str = ATTESTATION_STATE,
    gh: str | None = None,
    cwd: Path = PROJECT_ROOT,
    command_runner: CommandRunner | None = None,
) -> list[str]:
    """Post a GitHub commit status via ``gh api`` and return the executed argv.

    Separated from pipeline execution so tests can replace ``gh`` directly.
    """
    gh_bin = gh or find_tool("gh")
    if gh_bin is None:
        raise RuntimeError("'gh' (GitHub CLI) not found in PATH.")

    cmd = build_status_command(
        owner,
        repo,
        sha,
        description=description,
        context=context,
        state=state,
        gh=gh_bin,
    )

    if command_runner is not None:
        result = command_runner(cmd)
    else:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit {result.returncode}"
        raise RuntimeError(f"Failed to post commit status via gh api: {detail}")
    return cmd


def _format_dirty_preview(entries: list[str]) -> str:
    """Format up to 10 dirty status lines for an error message."""
    preview = "\n   ".join(entries[:10])
    suffix = f"\n   ... and {len(entries) - 10} more" if len(entries) > 10 else ""
    return f"   {preview}{suffix}"


def run_attest(
    *,
    dry_run: bool = False,
    remote: str = "origin",
    cwd: Path = PROJECT_ROOT,
    pipeline_runner: Callable[[], int] | None = None,
    gh_runner: CommandRunner | None = None,
    gh_bin: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Validate clean tree, run the full pipeline, verify HEAD, and attest via ``gh api``."""
    try:
        dirty = dirty_entries(cwd)
    except RuntimeError as exc:
        print_error(str(exc))
        return 1

    if dirty:
        print_error(
            "Working tree is dirty. Commit or clean uncommitted and untracked changes "
            f"before running 'just attest':\n{_format_dirty_preview(dirty)}"
        )
        return 1

    try:
        sha_before = head_sha(cwd)
        owner, repo = origin_owner_repo(remote=remote, cwd=cwd)
    except (RuntimeError, ValueError) as exc:
        print_error(str(exc))
        return 1

    resolved_gh = gh_bin or find_tool("gh")
    if not dry_run and resolved_gh is None:
        if gh_runner is not None:
            resolved_gh = "gh"
        else:
            print_error("'gh' (GitHub CLI) not found in PATH.")
            return 1

    print_step(f"Running full pipeline for {owner}/{repo}@{sha_before[:12]}...")
    run_ci = (lambda: run_full_pipeline(cwd)) if pipeline_runner is None else pipeline_runner
    started = clock()
    exit_code = run_ci()
    elapsed = max(0.0, clock() - started)

    if exit_code != 0:
        print_error(f"Full pipeline failed (exit {exit_code}); nothing attested.")
        return exit_code

    try:
        sha_after = head_sha(cwd)
        dirty_after = dirty_entries(cwd)
    except RuntimeError as exc:
        print_error(str(exc))
        return 1

    if sha_after != sha_before:
        print_error(
            f"HEAD moved during the pipeline run ({sha_before[:12]} -> {sha_after[:12]}); "
            "refusing to attest."
        )
        return 1

    if dirty_after:
        print_error(
            "Working tree became dirty during the pipeline run; refusing to attest:\n"
            f"{_format_dirty_preview(dirty_after)}"
        )
        return 1

    description = format_description(elapsed)
    if dry_run:
        cmd = build_status_command(
            owner,
            repo,
            sha_before,
            description=description,
            gh=resolved_gh or "gh",
        )
        print(f"Dry run — would run: {shlex.join(cmd)}")
        return 0

    try:
        post_commit_status(
            owner,
            repo,
            sha_before,
            description=description,
            gh=resolved_gh,
            cwd=cwd,
            command_runner=gh_runner,
        )
    except RuntimeError as exc:
        print_error(str(exc))
        return 1

    print_success(
        f"Attested {owner}/{repo}@{sha_before[:12]} "
        f"({ATTESTATION_CONTEXT}={ATTESTATION_STATE}: {description})"
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for ``just attest``."""
    parser = argparse.ArgumentParser(
        prog="just attest",
        description=(
            "Run the full CI pipeline on a clean tree and post the 'local-ci' "
            "commit status to GitHub."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the full pipeline and print the gh api call without posting.",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote name used to resolve owner/repo (default: origin).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``just attest``."""
    args = parse_args(argv)
    code = run_attest(dry_run=args.dry_run, remote=args.remote)
    if code != 0:
        sys.exit(code)


if __name__ == "__main__":
    main()
