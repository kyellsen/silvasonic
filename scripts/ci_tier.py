#!/usr/bin/env python3
"""Plan which GitHub Actions CI jobs and tiers run for an event.

Single planning step for ``.github/workflows/ci.yml`` (job ``plan``).
Combines the repository path table (``scripts/tiers.py``, ``[tool.tiers]`` in
``pyproject.toml``) with the GitHub commit status ``local-ci`` posted by
``just push`` / ``just attest``:

- ``workflow_dispatch`` and ``v*`` tag pushes clear ``TIERS_BASE`` and run every
  job and tier, ignoring ``local-ci``.
- ``pull_request`` narrows tiers from ``PR_BASE_SHA...HEAD`` and consults the
  head commit's newest ``local-ci`` status only when ``Full Pipeline (ci)``
  would otherwise have work to do; a ``local-ci=success`` status skips the full
  job while keeping ``fast`` and any selected ``web`` / ``rust`` / ``release`` /
  ``venv-proof`` jobs running.
- ``push`` to ``main`` narrows tiers from ``PUSH_BEFORE_SHA...HEAD`` (never
  skipped by ``local-ci``).
- Any unknown event, unknown path, empty/zero/unreadable base, API error, or
  malformed status payload fails closed to running more, never less.

Strictly relies on the Python Standard Library (Python 3.12+, no .venv required).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import tiers

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Commit status context posted by ``just push`` / ``just attest`` (``scripts/attest.py``).
ATTESTATION_CONTEXT = "local-ci"

#: Default GitHub REST API base URL.
DEFAULT_GITHUB_API_URL = "https://api.github.com"

#: Safety cap on REST pagination pages when reading commit statuses.
MAX_STATUS_PAGES = 20

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_LINK_PART_RE = re.compile(r"<([^>]+)>\s*;\s*(.+)$")
_REL_NEXT_RE = re.compile(r'(?:^|;)\s*rel="?next"?(?:\s*;|\s*$)')


class StatusFetchError(RuntimeError):
    """Raised when GitHub commit statuses cannot be read reliably."""


@dataclass(frozen=True)
class _ParsedStatus:
    """Validated ``local-ci`` commit status entry."""

    state: str
    timestamp: datetime
    status_id: int | None


@dataclass(frozen=True)
class PlanDecision:
    """Shared planning outputs emitted by job ``plan`` for all downstream CI jobs."""

    tiers_base: str
    selected_tiers: frozenset[str]
    all_selected: bool
    local_ci: bool
    run_unit: bool
    run_docs: bool
    run_full: bool
    run_web: bool
    run_rust: bool
    run_release: bool
    run_venv_proof: bool
    need_images: bool
    need_recorder: bool
    need_e2e: bool
    need_web_build: bool
    reason: str

    def github_outputs(self) -> dict[str, str]:
        """Serialize every planning field as GitHub Actions ``$GITHUB_OUTPUT`` strings."""
        flag = lambda value: "true" if value else "false"  # noqa: E731
        return {
            "tiers_base": self.tiers_base,
            "selected_tiers": ",".join(sorted(self.selected_tiers)),
            "local_ci": flag(self.local_ci),
            "run_unit": flag(self.run_unit),
            "run_docs": flag(self.run_docs),
            "run_full": flag(self.run_full),
            "run_web": flag(self.run_web),
            "run_rust": flag(self.run_rust),
            "run_release": flag(self.run_release),
            "run_venv_proof": flag(self.run_venv_proof),
            "need_images": flag(self.need_images),
            "need_recorder": flag(self.need_recorder),
            "need_e2e": flag(self.need_e2e),
            "need_web_build": flag(self.need_web_build),
        }


StatusFetcher = Callable[[str, str, str | None, str], object]


def _parse_iso_timestamp(raw: object) -> datetime | None:
    """Parse an RFC 3339 / ISO 8601 timezone-aware timestamp, or return ``None``."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _parse_local_ci_statuses(statuses: object) -> list[_ParsedStatus] | None:
    """Validate the REST status list and return parsed ``local-ci`` entries.

    Returns ``None`` if ``statuses`` or any entry in it is malformed so callers
    fail closed.
    """
    if not isinstance(statuses, list):
        return None

    matched: list[_ParsedStatus] = []
    for entry in statuses:
        if not isinstance(entry, dict):
            return None
        context = entry.get("context")
        state = entry.get("state")
        if not isinstance(context, str) or not isinstance(state, str):
            return None
        if context != ATTESTATION_CONTEXT:
            continue

        raw_ts = entry.get("created_at") if entry.get("created_at") else entry.get("updated_at")
        timestamp = _parse_iso_timestamp(raw_ts)
        if timestamp is None:
            return None

        raw_id = entry.get("id")
        status_id: int | None = None
        if raw_id is not None:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                return None
            status_id = raw_id

        matched.append(_ParsedStatus(state=state, timestamp=timestamp, status_id=status_id))

    return matched


def _resolve_newest_status(entries: list[_ParsedStatus]) -> tuple[str, bool]:
    """Return ``(state, ambiguous_tie)`` for the newest ``local-ci`` status."""
    newest_ts = max(entry.timestamp for entry in entries)
    newest = [entry for entry in entries if entry.timestamp == newest_ts]
    if len(newest) == 1:
        return newest[0].state, False

    ids = [entry.status_id for entry in newest]
    if all(item is not None for item in ids) and len(set(ids)) == len(newest):
        winner = max(newest, key=lambda item: item.status_id if item.status_id is not None else -1)
        return winner.state, False

    non_success = [entry for entry in newest if entry.state != "success"]
    if non_success:
        return non_success[0].state, True
    return "success", False


def _evaluate_local_ci(statuses: object, status_error: str | None = None) -> tuple[bool, str]:
    """Return ``(attested, note)`` for a pull request's ``local-ci`` commit statuses."""
    if status_error:
        return False, f"could not read commit statuses ({status_error})"

    parsed = _parse_local_ci_statuses(statuses)
    if parsed is None:
        return False, "malformed commit statuses payload"
    if not parsed:
        return False, f"no '{ATTESTATION_CONTEXT}' status"

    newest_state, ambiguous_tie = _resolve_newest_status(parsed)
    if ambiguous_tie:
        return (
            False,
            f"conflicting '{ATTESTATION_CONTEXT}' statuses share newest timestamp "
            f"(including {newest_state!r})",
        )
    if newest_state == "success":
        return True, f"newest '{ATTESTATION_CONTEXT}' status is 'success'"
    return False, f"newest '{ATTESTATION_CONTEXT}' status is {newest_state!r}"


def _event_base_sha(
    event_name: str,
    ref: str,
    *,
    pr_base_sha: str,
    push_before_sha: str,
) -> tuple[str, bool, str]:
    """Return ``(tiers_base, force_full, event_note)`` for the triggering event."""
    if event_name == "workflow_dispatch":
        return "", True, "workflow_dispatch runs everything"
    if event_name == "push":
        if ref.startswith("refs/tags/"):
            return "", True, f"tag push ({ref}) runs everything"
        cleaned = push_before_sha.strip()
        if not cleaned or cleaned == tiers.ZERO_SHA:
            return "", True, f"push ({ref or '<empty>'}) has no previous SHA; running everything"
        return cleaned, False, f"push ({ref})"
    if event_name == "pull_request":
        cleaned = pr_base_sha.strip()
        if not cleaned or cleaned == tiers.ZERO_SHA:
            return "", True, "pull_request has no base SHA; running everything"
        return cleaned, False, "pull_request"
    return "", True, f"unhandled event {event_name!r} runs everything"


def plan_ci(
    event_name: str,
    ref: str,
    *,
    pr_base_sha: str = "",
    push_before_sha: str = "",
    selection: tiers.TierSelection | None = None,
    statuses: object = None,
    status_error: str | None = None,
    cwd: Path = PROJECT_ROOT,
) -> PlanDecision:
    """Compute all CI job decisions from event metadata, path selection, and statuses."""
    cfg = tiers.load_tiers_config(cwd)
    tiers_base, force_full, event_note = _event_base_sha(
        event_name,
        ref,
        pr_base_sha=pr_base_sha,
        push_before_sha=push_before_sha,
    )

    if force_full:
        resolved = tiers.TierSelection(
            tiers=cfg.all_tiers,
            all_selected=True,
            reason=event_note,
        )
    elif selection is not None:
        resolved = selection
    else:
        resolved = tiers.resolve_change_tiers(
            base=tiers_base,
            head="HEAD",
            ref=ref,
            config=cfg,
            cwd=cwd,
        )

    selected = resolved.tiers
    full_needed_by_paths = bool(selected & tiers.FULL_JOB_TIERS)

    local_ci = False
    status_note = ""
    if event_name == "pull_request" and not force_full and full_needed_by_paths:
        local_ci, status_note = _evaluate_local_ci(statuses, status_error)

    run_full = full_needed_by_paths and not local_ci
    run_unit = "unit" in selected
    run_docs = tiers.docs_touched(resolved.changed_files, all_selected=resolved.all_selected)
    run_web = "web" in selected
    run_rust = "rust" in selected
    # Every commit on main must upload a release tarball so `scripts/fetch_release.py`
    # can roll out any green main SHA; pull requests still gate `release` on `bundle`.
    run_release = ("bundle" in selected) or (event_name == "push" and ref == "refs/heads/main")
    run_venv_proof = "bundle" in selected
    need_images = run_full and tiers.needs_images(selected)
    need_recorder = run_full and tiers.needs_recorder(selected)
    need_e2e = run_full and ("e2e" in selected)
    need_web_build = run_full and tiers.needs_web_build(selected)

    reason_parts = [event_note, resolved.reason]
    if status_note:
        reason_parts.append(status_note)
    reason = "; ".join(part for part in reason_parts if part)

    return PlanDecision(
        tiers_base=tiers_base,
        selected_tiers=selected,
        all_selected=resolved.all_selected,
        local_ci=local_ci,
        run_unit=run_unit,
        run_docs=run_docs,
        run_full=run_full,
        run_web=run_web,
        run_rust=run_rust,
        run_release=run_release,
        run_venv_proof=run_venv_proof,
        need_images=need_images,
        need_recorder=need_recorder,
        need_e2e=need_e2e,
        need_web_build=need_web_build,
        reason=reason,
    )


def _next_link(link_header: str | None) -> str | None:
    """Extract the ``rel="next"`` URL from an HTTP ``Link`` header, if any."""
    if not link_header:
        return None
    for part in link_header.split(","):
        match = _LINK_PART_RE.match(part.strip())
        if match and _REL_NEXT_RE.search(match.group(2)):
            return match.group(1)
    return None


def fetch_commit_statuses(
    repo: str,
    sha: str,
    *,
    token: str | None = None,
    api_url: str = DEFAULT_GITHUB_API_URL,
    timeout: float = 30.0,
) -> list[object]:
    """Fetch all commit statuses for ``sha`` from the GitHub REST API.

    Raises:
        StatusFetchError: On invalid inputs, network/HTTP errors, invalid JSON,
            non-list responses, cross-origin pagination redirects, or excessive pages.
    """
    if not _REPO_RE.match(repo):
        raise StatusFetchError(f"invalid repository name: {repo!r}")
    if not _SHA_RE.match(sha):
        raise StatusFetchError(f"invalid commit SHA: {sha!r}")

    base = urllib.parse.urlparse(api_url)
    if base.scheme not in ("http", "https") or not base.netloc:
        raise StatusFetchError(f"invalid GitHub API URL: {api_url!r}")
    expected_origin = (base.scheme, base.netloc)

    url: str | None = f"{api_url.rstrip('/')}/repos/{repo}/commits/{sha}/statuses?per_page=100"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "silvasonic-ci-tier",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    collected: list[object] = []
    for _ in range(MAX_STATUS_PAGES):
        if url is None:
            return collected
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw_bytes = response.read()
                link_header = response.headers.get("Link")
        except urllib.error.HTTPError as exc:
            raise StatusFetchError(f"GitHub API HTTP {exc.code}: {exc.reason}") from exc
        except (http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError) as exc:
            raise StatusFetchError(f"GitHub API request failed: {exc}") from exc

        try:
            payload: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StatusFetchError(f"GitHub API returned invalid JSON: {exc}") from exc

        if not isinstance(payload, list):
            raise StatusFetchError(
                f"GitHub API expected a JSON list of statuses, got {type(payload).__name__}"
            )
        collected.extend(payload)

        next_url = _next_link(link_header)
        if next_url is None:
            return collected

        parsed_next = urllib.parse.urlparse(next_url)
        if (parsed_next.scheme, parsed_next.netloc) != expected_origin:
            raise StatusFetchError("refusing cross-origin pagination link from GitHub API")
        url = next_url

    raise StatusFetchError(f"commit status list exceeded {MAX_STATUS_PAGES} pages")


def _default_fetcher(repo: str, sha: str, token: str | None, api_url: str) -> object:
    """Default commit status fetcher backed by :func:`fetch_commit_statuses`."""
    return fetch_commit_statuses(repo, sha, token=token, api_url=api_url)


def _write_github_outputs(path: str, outputs: Mapping[str, str]) -> None:
    """Append key=value lines to ``$GITHUB_OUTPUT``."""
    with Path(path).open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def parse_args(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> argparse.Namespace:
    """Parse CLI arguments, defaulting from GitHub Actions environment variables."""
    source = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        prog="ci_tier.py",
        description="Plan GitHub Actions CI jobs from [tool.tiers] and local-ci status.",
    )
    parser.add_argument("--event", default=source.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--ref", default=source.get("GITHUB_REF", ""))
    parser.add_argument("--repo", default=source.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--sha", default=source.get("HEAD_SHA", ""))
    parser.add_argument("--pr-base", default=source.get("PR_BASE_SHA", ""))
    parser.add_argument("--push-before", default=source.get("PUSH_BEFORE_SHA", ""))
    parser.add_argument(
        "--api-url",
        default=source.get("GITHUB_API_URL", DEFAULT_GITHUB_API_URL),
    )
    parser.add_argument("--github-output", default=source.get("GITHUB_OUTPUT", ""))
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    fetcher: StatusFetcher | None = None,
    cwd: Path = PROJECT_ROOT,
) -> PlanDecision:
    """Resolve the CI plan, write outputs to ``$GITHUB_OUTPUT``, and log one line."""
    source = os.environ if env is None else env
    args = parse_args(argv, env=source)

    output_path = str(args.github_output).strip()
    if not output_path:
        print("Error: GITHUB_OUTPUT is not set (pass --github-output PATH).", file=sys.stderr)
        sys.exit(1)

    tiers_base, force_full, _ = _event_base_sha(
        args.event,
        args.ref,
        pr_base_sha=args.pr_base,
        push_before_sha=args.push_before,
    )

    cfg = tiers.load_tiers_config(cwd)
    selection: tiers.TierSelection | None = None
    if not force_full:
        selection = tiers.resolve_change_tiers(
            base=tiers_base,
            head="HEAD",
            ref=args.ref,
            config=cfg,
            cwd=cwd,
        )

    statuses: object = []
    status_error: str | None = None
    if (
        args.event == "pull_request"
        and not force_full
        and selection is not None
        and bool(selection.tiers & tiers.FULL_JOB_TIERS)
    ):
        token = source.get("GH_TOKEN") or source.get("GITHUB_TOKEN") or None
        fetch = _default_fetcher if fetcher is None else fetcher
        try:
            statuses = fetch(args.repo, args.sha, token, args.api_url)
        except Exception as exc:
            status_error = str(exc)

    decision = plan_ci(
        args.event,
        args.ref,
        pr_base_sha=args.pr_base,
        push_before_sha=args.push_before,
        selection=selection,
        statuses=statuses,
        status_error=status_error,
        cwd=cwd,
    )

    _write_github_outputs(output_path, decision.github_outputs())
    one_line_reason = " ".join(decision.reason.split())
    print(
        f"CI plan: full={decision.run_full} web={decision.run_web} "
        f"rust={decision.run_rust} release={decision.run_release} "
        f"venv={decision.run_venv_proof} — {one_line_reason}"
    )
    return decision


if __name__ == "__main__":
    main()
