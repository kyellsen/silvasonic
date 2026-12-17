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
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import tiers
from common import print_error, print_step, print_success

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)

#: Commit status context read by ``scripts/ci_tier.py``.
ATTESTATION_CONTEXT = "local-ci"
ATTESTATION_STATE = "success"

#: Optional heavy-run serializer wrapper (e.g. ``/var/tmp/silvasonic-heavy``).
HEAVY_WRAPPER_VAR = "SILVASONIC_HEAVY"

#: Re-entrancy guard set in child environments once ``SILVASONIC_HEAVY`` wraps a run.
HEAVY_ACTIVE_VAR = "SILVASONIC_HEAVY_ACTIVE"

#: Environment variable telling ``scripts/git-hooks/pre-push`` HEAD is already verified.
PUSH_VERIFIED_SHA_VAR = "SILVASONIC_PUSH_VERIFIED_SHA"

_SCP_GITHUB_RE = re.compile(
    r"^[^@\s/]+@github\.com:(?P<path>[^\s]+)$",
    re.IGNORECASE,
)
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
PushRunner = Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[str]]


def resolve_heavy_wrapper(env: Mapping[str, str] | None = None) -> list[str]:
    """Return ``[wrapper]`` when ``SILVASONIC_HEAVY`` is a safe user-owned executable."""
    source = os.environ if env is None else env
    if (source.get(HEAVY_ACTIVE_VAR) or "").strip():
        return []
    raw = (source.get(HEAVY_WRAPPER_VAR) or "").strip()
    if not raw:
        return []
    candidate = Path(raw)
    try:
        st = candidate.stat()
    except OSError:
        return []
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or bool(st.st_mode & stat.S_IWOTH)
        or not os.access(candidate, os.X_OK)
    ):
        return []
    return [str(candidate)]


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


def format_description(elapsed_seconds: float, *, tiers_base: str = "") -> str:
    """Build the public commit status description without host, user, or path."""
    duration = format_duration_mmss(elapsed_seconds)
    cleaned_base = tiers_base.strip()
    if cleaned_base:
        return f"selected tiers green locally in {duration} (base {cleaned_base[:12]})"
    return f"full pipeline green locally in {duration}"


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


def run_full_pipeline(
    cwd: Path = PROJECT_ROOT,
    *,
    tiers_base: str | None = None,
    env: Mapping[str, str] | None = None,
    use_heavy_wrapper: bool = False,
) -> int:
    """Run ``scripts/ci.py`` with clean interruption handling and return its exit code.

    Keeps ``scripts/ci.py`` in the same process group, forwards ``SIGTERM`` to
    it, and waits for it to finish its own stage and container cleanup on either
    ``SIGTERM`` or ``SIGINT`` (Ctrl-C) instead of leaving it orphaned or sending
    ``SIGKILL`` before ``memory_cap`` cleans up. When ``use_heavy_wrapper`` is
    True, wraps the run with ``SILVASONIC_HEAVY`` (if executable and not already
    active) and clears ``SILVASONIC_HEAVY`` in the child environment to prevent
    re-entrant lock deadlocks.
    """
    child_env = dict(os.environ if env is None else env)
    if tiers_base is not None and tiers_base.strip():
        child_env[tiers.TIERS_BASE_VAR] = tiers_base.strip()
    else:
        child_env.pop(tiers.TIERS_BASE_VAR, None)

    wrapper = resolve_heavy_wrapper(child_env) if use_heavy_wrapper else []
    if wrapper:
        child_env.pop(HEAVY_WRAPPER_VAR, None)
        child_env[HEAVY_ACTIVE_VAR] = "1"
    cmd = [*wrapper, sys.executable, str(cwd / "scripts" / "ci.py")]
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
        proc = subprocess.Popen(cmd, cwd=cwd, env=child_env)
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


_PUSH_VALUE_OPTIONS: frozenset[str] = frozenset(
    {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
)
_PUSH_FORBIDDEN_OPTIONS: frozenset[str] = frozenset(
    {"--all", "--branches", "--mirror", "--delete", "-d", "--tags"}
)
_PUSH_DRY_RUN_OPTIONS: frozenset[str] = frozenset({"-n", "--dry-run"})


def _split_push_positionals(push_args: Sequence[str]) -> tuple[list[str], list[str]]:
    """Return ``(flags, positionals)`` from ``git push`` arguments."""
    flags: list[str] = []
    positionals: list[str] = []
    after_double_dash = False
    skip_next = False
    for arg in push_args:
        if skip_next:
            skip_next = False
            continue
        if after_double_dash:
            positionals.append(arg)
            continue
        if arg == "--":
            after_double_dash = True
            continue
        if arg.startswith("-"):
            flags.append(arg)
            if arg in _PUSH_VALUE_OPTIONS:
                skip_next = True
            continue
        positionals.append(arg)
    return flags, positionals


def validate_push_args_for_head(
    push_args: Sequence[str],
    expected_sha: str,
    *,
    cwd: Path = PROJECT_ROOT,
) -> None:
    """Ensure ``just push`` only pushes commits matching ``expected_sha`` (HEAD).

    Raises ``ValueError`` if ``push_args`` would delete refs, push multiple
    branches/tags, or push a refspec whose source does not resolve to HEAD.
    """
    flags, positionals = _split_push_positionals(push_args)
    for flag in flags:
        flag_name = flag.split("=", 1)[0]
        is_short_bundle = flag.startswith("-") and not flag.startswith("--") and len(flag) > 2
        if flag_name in _PUSH_DRY_RUN_OPTIONS or (is_short_bundle and "n" in flag[1:]):
            raise ValueError(
                f"Option {flag!r} cannot be forwarded to 'git push' because it skips pushing; "
                "use 'just push --dry-run' (or 'just push -n') directly."
            )
        if flag_name in _PUSH_FORBIDDEN_OPTIONS or (is_short_bundle and "d" in flag[1:]):
            raise ValueError(
                f"Option {flag!r} cannot be used with 'just push' because it pushes or deletes "
                "refs other than HEAD; use 'git push' directly."
            )

    # Zero positionals -> default remote & HEAD; one positional -> remote & HEAD.
    if len(positionals) <= 1:
        return

    for refspec in positionals[1:]:
        cleaned = refspec[1:] if refspec.startswith("+") else refspec
        src = cleaned.split(":", 1)[0] if ":" in cleaned else cleaned
        if not src:
            raise ValueError(
                f"Refusing to delete remote ref via refspec {refspec!r} in 'just push'; "
                "use 'git push' directly."
            )
        res = _run_git(["rev-parse", "--verify", "--end-of-options", f"{src}^{{commit}}"], cwd)
        if res.returncode != 0:
            raise ValueError(
                f"Refspec {refspec!r} does not resolve to a local commit matching HEAD "
                f"({expected_sha[:12]})."
            )
        resolved = res.stdout.strip()
        if resolved != expected_sha:
            raise ValueError(
                f"Refspec {refspec!r} resolves to {resolved[:12]}, not HEAD "
                f"({expected_sha[:12]}); 'just push' only verifies and attests HEAD."
            )


def infer_push_remote(
    push_args: Sequence[str],
    *,
    cwd: Path = PROJECT_ROOT,
    default: str = "origin",
) -> str:
    """Infer the target Git remote from ``git push`` arguments, defaulting to ``origin``."""
    res = _run_git(["remote"], cwd)
    remotes = (
        {line.strip() for line in res.stdout.splitlines() if line.strip()}
        if res.returncode == 0
        else set()
    )
    _, positionals = _split_push_positionals(push_args)
    if positionals and positionals[0] in remotes:
        return positionals[0]
    return default


def run_push(
    push_args: Sequence[str] = (),
    *,
    dry_run: bool = False,
    remote: str | None = None,
    tiers_base: str | None = None,
    cwd: Path = PROJECT_ROOT,
    pipeline_runner: Callable[[str], int] | None = None,
    push_runner: PushRunner | None = None,
    gh_runner: CommandRunner | None = None,
    gh_bin: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Validate clean tree, run selected CI tiers, push, and post ``local-ci``."""
    try:
        dirty = dirty_entries(cwd)
    except RuntimeError as exc:
        print_error(str(exc))
        return 1

    if dirty:
        print_error(
            "Working tree is dirty. Commit or clean uncommitted and untracked changes "
            f"before running 'just push':\n{_format_dirty_preview(dirty)}"
        )
        return 1

    resolved_remote = remote or infer_push_remote(push_args, cwd=cwd)
    try:
        sha_before = head_sha(cwd)
        validate_push_args_for_head(push_args, sha_before, cwd=cwd)
        owner, repo = origin_owner_repo(remote=resolved_remote, cwd=cwd)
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

    if tiers_base is not None:
        effective_base = tiers_base.strip()
    else:
        # Ignore any inherited TIERS_BASE from the shell: `local-ci` is trusted
        # for the entire PR on GitHub, so narrowing must always start from the
        # merge-base with `<remote>/main` (or run full CI when unavailable).
        effective_base = tiers.default_push_base(remote=resolved_remote, cwd=cwd)

    scope_note = f" (TIERS_BASE={effective_base[:12]})" if effective_base else " (full)"
    print_step(f"Running CI for {owner}/{repo}@{sha_before[:12]}{scope_note}...")
    run_ci = (
        (lambda base: run_full_pipeline(cwd, tiers_base=base, use_heavy_wrapper=True))
        if pipeline_runner is None
        else pipeline_runner
    )
    started = clock()
    exit_code = run_ci(effective_base)
    elapsed = max(0.0, clock() - started)

    if exit_code != 0:
        print_error(f"CI pipeline failed (exit {exit_code}); nothing pushed or attested.")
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
            "refusing to push or attest."
        )
        return 1

    if dirty_after:
        print_error(
            "Working tree became dirty during the pipeline run; refusing to push or attest:\n"
            f"{_format_dirty_preview(dirty_after)}"
        )
        return 1

    push_cmd = ["git", "push", *push_args]
    description = format_description(elapsed, tiers_base=effective_base)
    if dry_run:
        status_cmd = build_status_command(
            owner,
            repo,
            sha_before,
            description=description,
            gh=resolved_gh or "gh",
        )
        print(f"Dry run — would push: {shlex.join(push_cmd)}")
        print(f"Dry run — would run: {shlex.join(status_cmd)}")
        return 0

    push_env = {**os.environ, PUSH_VERIFIED_SHA_VAR: sha_before}
    print_step(f"Pushing: {shlex.join(push_cmd)}")
    if push_runner is not None:
        push_res = push_runner(push_cmd, push_env)
    else:
        push_res = subprocess.run(push_cmd, cwd=cwd, env=push_env, text=True, check=False)

    if push_res.returncode != 0:
        print_error(f"git push failed (exit {push_res.returncode}); nothing attested.")
        return push_res.returncode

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
        f"Pushed and attested {owner}/{repo}@{sha_before[:12]} "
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


def _split_push_argv(raw_args: Sequence[str]) -> tuple[bool, list[str]]:
    """Extract ``--dry-run`` / ``-n`` from ``--push`` args and forward the rest to ``git push``."""
    dry_run = False
    forwarded: list[str] = []
    passthrough = False
    for arg in raw_args:
        if not passthrough and arg == "--":
            passthrough = True
            continue
        if not passthrough and arg in ("--dry-run", "-n"):
            dry_run = True
            continue
        forwarded.append(arg)
    return dry_run, forwarded


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``just attest`` and ``just push``."""
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw and raw[0] == "--push":
        dry_run, push_args = _split_push_argv(raw[1:])
        code = run_push(push_args, dry_run=dry_run)
        if code != 0:
            sys.exit(code)
        return

    args = parse_args(raw)
    code = run_attest(dry_run=args.dry_run, remote=args.remote)
    if code != 0:
        sys.exit(code)


if __name__ == "__main__":
    main()
