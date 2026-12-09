#!/usr/bin/env python3
"""Push the current feature branch, open (or reuse) a PR to main, and enable auto-merge.

Usage:
    python3 scripts/pr.py [--title TEXT] [--body TEXT] [--draft]
                          [--merge | --squash | --rebase] [--no-auto]
                          [--remote origin] [--base main]

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common import print_error, print_header, print_step, print_success, print_warning

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)

#: Mapping from CLI merge strategy flag name to `gh repo view --json` field.
MERGE_STRATEGY_FIELDS: tuple[tuple[str, str], ...] = (
    ("merge", "mergeCommitAllowed"),
    ("squash", "squashMergeAllowed"),
    ("rebase", "rebaseMergeAllowed"),
)


@dataclass(frozen=True)
class RepoMergeSettings:
    """Merge settings reported by GitHub for the current repository."""

    auto_merge_allowed: bool
    merge_commit_allowed: bool
    squash_merge_allowed: bool
    rebase_merge_allowed: bool

    def allows(self, strategy: str) -> bool:
        """Return whether ``strategy`` (merge/squash/rebase) is enabled in GitHub."""
        return {
            "merge": self.merge_commit_allowed,
            "squash": self.squash_merge_allowed,
            "rebase": self.rebase_merge_allowed,
        }.get(strategy, False)

    def allowed_strategies(self) -> list[str]:
        """Return all merge strategies enabled on the repository, in preference order."""
        return [strategy for strategy, _ in MERGE_STRATEGY_FIELDS if self.allows(strategy)]


def find_tool(name: str) -> str | None:
    """Find a CLI binary on PATH or in Homebrew's bin directory."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


def _run(
    cmd: list[str],
    *,
    capture: bool = True,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command in the repository root without shell expansion."""
    return subprocess.run(
        cmd,
        cwd=cwd or PROJECT_ROOT,
        capture_output=capture,
        text=True,
        check=False,
    )


def choose_merge_strategy(settings: RepoMergeSettings, requested: str | None) -> str:
    """Pick the merge strategy flag according to repository settings.

    Args:
        settings: Repository merge permissions from GitHub.
        requested: Explicit strategy requested on the CLI, or None for automatic choice.

    Returns:
        One of ``"merge"``, ``"squash"``, or ``"rebase"``.

    Raises:
        ValueError: If the requested strategy is disallowed or no strategy is allowed.
    """
    allowed = settings.allowed_strategies()
    if not allowed:
        raise ValueError("Repository has no enabled merge strategy (merge, squash, or rebase).")
    if requested is not None:
        if not settings.allows(requested):
            raise ValueError(
                f"Merge strategy '--{requested}' is disabled on this repository. "
                f"Allowed: {', '.join(f'--{s}' for s in allowed)}."
            )
        return requested
    return allowed[0]


def parse_repo_merge_settings(raw_json: str) -> RepoMergeSettings:
    """Parse JSON returned by ``gh repo view --json ...``."""
    data: dict[str, Any] = json.loads(raw_json)
    return RepoMergeSettings(
        auto_merge_allowed=bool(data.get("autoMergeAllowed", False)),
        merge_commit_allowed=bool(data.get("mergeCommitAllowed", False)),
        squash_merge_allowed=bool(data.get("squashMergeAllowed", False)),
        rebase_merge_allowed=bool(data.get("rebaseMergeAllowed", False)),
    )


def current_branch(cwd: Path | None = None) -> str:
    """Return the checked-out Git branch name, or exit on detached HEAD."""
    res = _run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=cwd)
    branch = res.stdout.strip()
    if res.returncode != 0 or not branch:
        print_error("Detached HEAD: check out a feature branch before running 'just pr'.")
        sys.exit(1)
    return branch


def ensure_clean_worktree(cwd: Path | None = None) -> None:
    """Abort if the working tree or index has uncommitted changes."""
    res = _run(["git", "status", "--porcelain"], cwd=cwd)
    if res.returncode != 0:
        print_error(f"Could not inspect git status: {res.stderr.strip()}")
        sys.exit(res.returncode or 1)
    dirty_lines = [line for line in res.stdout.splitlines() if line.strip()]
    if dirty_lines:
        preview = "\n   ".join(dirty_lines[:10])
        suffix = f"\n   ... and {len(dirty_lines) - 10} more" if len(dirty_lines) > 10 else ""
        print_error(
            "Working tree is dirty. Commit or clean your changes before running 'just pr':\n"
            f"   {preview}{suffix}"
        )
        sys.exit(1)


def commits_ahead_of_base(remote: str, base: str, cwd: Path | None = None) -> int:
    """Fetch ``remote/base`` and return how many commits HEAD is ahead of it."""
    fetch = _run(["git", "fetch", "--quiet", remote, base], cwd=cwd)
    if fetch.returncode != 0:
        print_error(f"Failed to fetch {remote}/{base}: {fetch.stderr.strip()}")
        sys.exit(fetch.returncode or 1)
    rev = _run(["git", "rev-list", "--count", f"{remote}/{base}..HEAD"], cwd=cwd)
    if rev.returncode != 0:
        print_error(f"Failed to compare HEAD against {remote}/{base}: {rev.stderr.strip()}")
        sys.exit(rev.returncode or 1)
    return int(rev.stdout.strip())


def find_open_pr(gh: str, branch: str, base: str, cwd: Path | None = None) -> dict[str, Any] | None:
    """Return the first open PR for ``branch`` -> ``base``, or None."""
    res = _run(
        [
            gh,
            "pr",
            "list",
            "--head",
            branch,
            "--base",
            base,
            "--state",
            "open",
            "--json",
            "number,url,isDraft,autoMergeRequest",
        ],
        cwd=cwd,
    )
    if res.returncode != 0:
        print_error(f"Failed to query open pull requests: {res.stderr.strip()}")
        sys.exit(res.returncode or 1)
    prs: list[dict[str, Any]] = json.loads(res.stdout or "[]")
    return prs[0] if prs else None


def build_pr_create_command(
    gh: str,
    *,
    base: str,
    branch: str,
    title: str | None,
    body: str | None,
    draft: bool,
) -> list[str]:
    """Assemble the ``gh pr create`` argument vector."""
    cmd = [gh, "pr", "create", "--base", base, "--head", branch]
    if title is not None:
        cmd.extend(["--title", title])
    if body is not None:
        cmd.extend(["--body", body])
    if title is None or body is None:
        cmd.append("--fill")
    if draft:
        cmd.append("--draft")
    return cmd


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for ``just pr``."""
    parser = argparse.ArgumentParser(
        prog="just pr",
        description="Push the current branch, open/reuse a PR against main, and enable auto-merge.",
    )
    parser.add_argument("--title", default=None, help="Pull request title (defaults to --fill).")
    parser.add_argument("--body", default=None, help="Pull request body (defaults to --fill).")
    parser.add_argument(
        "--draft",
        action="store_true",
        help="Create the pull request as a draft (skips auto-merge).",
    )
    parser.add_argument(
        "--no-auto",
        action="store_true",
        help="Do not enable GitHub auto-merge on the pull request.",
    )
    strategy = parser.add_mutually_exclusive_group()
    strategy.add_argument("--merge", dest="strategy", action="store_const", const="merge")
    strategy.add_argument("--squash", dest="strategy", action="store_const", const="squash")
    strategy.add_argument("--rebase", dest="strategy", action="store_const", const="rebase")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin).")
    parser.add_argument("--base", default="main", help="Target base branch (default: main).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Push current feature branch, open or reuse a PR, and enable GitHub auto-merge."""
    args = parse_args(argv)

    gh = find_tool("gh")
    if gh is None:
        print_error("'gh' (GitHub CLI) not found in PATH.")
        sys.exit(1)

    branch = current_branch()
    if branch == args.base:
        print_error(
            f"Cannot open a pull request from '{args.base}'. Switch to a feature branch first."
        )
        sys.exit(1)

    ensure_clean_worktree()

    print_header(f"Pull Request: {branch} -> {args.base}")
    ahead = commits_ahead_of_base(args.remote, args.base)
    if ahead == 0:
        print_error(
            f"No commits ahead of '{args.remote}/{args.base}'. "
            "Commit your changes before running 'just pr'."
        )
        sys.exit(1)
    print_success(f"{ahead} commit(s) ahead of {args.remote}/{args.base}.")

    print_step(f"Pushing '{branch}' to '{args.remote}'...")
    push = _run(["git", "push", "-u", args.remote, branch], capture=False)
    if push.returncode != 0:
        print_error(f"git push failed with exit code {push.returncode}.")
        sys.exit(push.returncode)

    existing = find_open_pr(gh, branch, args.base)
    if existing is not None:
        pr_url = str(existing["url"])
        is_draft = bool(existing.get("isDraft", False))
        has_auto = existing.get("autoMergeRequest") is not None
        print_success(f"Using existing open PR #{existing['number']}: {pr_url}")
    else:
        print_step(f"Creating pull request against '{args.base}'...")
        create_cmd = build_pr_create_command(
            gh,
            base=args.base,
            branch=branch,
            title=args.title,
            body=args.body,
            draft=args.draft,
        )
        created = _run(create_cmd)
        if created.returncode != 0:
            print_error(f"Failed to create pull request: {created.stderr.strip()}")
            sys.exit(created.returncode or 1)
        lines = [line.strip() for line in created.stdout.splitlines() if line.strip()]
        pr_url = lines[-1] if lines else ""
        is_draft = args.draft
        has_auto = False
        print_success(f"Opened PR: {pr_url}")

    if args.no_auto:
        print_warning("Auto-merge skipped (--no-auto).")
        return

    if is_draft:
        print_warning("PR is a draft; skipping auto-merge until marked ready for review.")
        return

    if has_auto:
        print_success(f"Auto-merge is already enabled on {pr_url}.")
        return

    print_step("Checking repository merge settings...")
    fields = "autoMergeAllowed,mergeCommitAllowed,squashMergeAllowed,rebaseMergeAllowed"
    repo_res = _run([gh, "repo", "view", "--json", fields])
    if repo_res.returncode != 0:
        print_error(f"Failed to query repository settings: {repo_res.stderr.strip()}")
        sys.exit(repo_res.returncode or 1)

    settings = parse_repo_merge_settings(repo_res.stdout)
    if not settings.auto_merge_allowed:
        print_error(
            "Repository setting 'allow_auto_merge' is disabled on GitHub. "
            f"Enable it first, then run 'gh pr merge --auto' on {pr_url}."
        )
        sys.exit(1)

    try:
        chosen = choose_merge_strategy(settings, args.strategy)
    except ValueError as exc:
        print_error(str(exc))
        sys.exit(1)

    print_step(f"Enabling GitHub auto-merge (--{chosen})...")
    merge_res = _run([gh, "pr", "merge", pr_url, "--auto", f"--{chosen}"])
    if merge_res.returncode != 0:
        print_error(f"Failed to enable auto-merge: {merge_res.stderr.strip()}")
        sys.exit(merge_res.returncode or 1)

    print_success(f"Auto-merge enabled (--{chosen}) for {pr_url}")


if __name__ == "__main__":
    main()
