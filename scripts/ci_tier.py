#!/usr/bin/env python3
"""Select the GitHub Actions CI tier for ``Full Pipeline (ci)``.

Three tiers exist:

- ``docs``: docs-only pull request (``just check --static`` + strict MkDocs build).
- ``fast``: static stages and the unit suite (``just check``), without Podman,
  image pulls, Playwright, or container builds.
- ``full``: the complete ``just ci`` pipeline.

The tier is decided purely from ``(event_name, ref, docs_only, statuses)``:

- ``schedule``, ``workflow_dispatch``, and ``v*`` tag pushes always run ``full``.
- ``pull_request`` runs ``docs`` when docs-only, ``fast`` when the newest
  ``local-ci`` commit status on the head commit is ``success``, and ``full``
  otherwise (including any API error or malformed status list).
- ``push`` to ``refs/heads/main`` runs ``fast`` (the nightly ``schedule`` run is
  the full check on ``main``).

Strictly relies on the Python Standard Library (no .venv required).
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
from typing import Literal

Tier = Literal["docs", "fast", "full"]

#: Commit status context posted by ``just attest`` (``scripts/attest.py``).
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
class TierDecision:
    """Selected CI tier together with a one-line human-readable reason."""

    tier: Tier
    reason: str


@dataclass(frozen=True)
class _ParsedStatus:
    """Validated ``local-ci`` commit status entry."""

    state: str
    timestamp: datetime
    status_id: int | None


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
    can fail closed to ``full``.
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


def decide_tier(
    event_name: str,
    ref: str,
    docs_only: bool,
    statuses: object,
) -> TierDecision:
    """Choose the ``Full Pipeline (ci)`` tier from workflow metadata and commit statuses.

    Args:
        event_name: GitHub Actions event name (``GITHUB_EVENT_NAME``).
        ref: Git ref for the run (``GITHUB_REF``).
        docs_only: Whether ``changes`` classified the pull request as docs-only.
        statuses: Commit statuses list as returned by the GitHub REST API.

    Returns:
        ``TierDecision`` containing ``tier`` (``"docs"``, ``"fast"``, or ``"full"``)
        and a single-line reason.
    """
    if event_name == "schedule":
        return TierDecision("full", "nightly schedule on main always runs the full pipeline")

    if event_name == "workflow_dispatch":
        return TierDecision("full", "workflow_dispatch always runs the full pipeline")

    if event_name == "push":
        if ref.startswith("refs/tags/v"):
            return TierDecision("full", f"release tag push ({ref}) always runs the full pipeline")
        if ref == "refs/heads/main":
            return TierDecision(
                "fast",
                "push to main runs fast tier (the nightly schedule runs the full pipeline)",
            )
        shown_ref = ref or "<empty>"
        return TierDecision(
            "full",
            f"push to non-main ref ({shown_ref}) falls back to the full pipeline",
        )

    if event_name == "pull_request":
        if docs_only:
            return TierDecision("docs", "docs-only pull request runs docs checks")

        parsed = _parse_local_ci_statuses(statuses)
        if parsed is None:
            return TierDecision(
                "full",
                "malformed commit statuses payload; falling back to the full pipeline",
            )
        if not parsed:
            return TierDecision(
                "full",
                f"pull request head commit has no '{ATTESTATION_CONTEXT}' status; "
                "running the full pipeline",
            )

        newest_state, ambiguous_tie = _resolve_newest_status(parsed)
        if ambiguous_tie:
            return TierDecision(
                "full",
                f"conflicting '{ATTESTATION_CONTEXT}' statuses share the newest timestamp "
                f"(including {newest_state!r}); running the full pipeline",
            )
        if newest_state == "success":
            return TierDecision(
                "fast",
                f"pull request head commit carries newest '{ATTESTATION_CONTEXT}' status "
                "'success'; running fast tier",
            )
        return TierDecision(
            "full",
            f"pull request head commit newest '{ATTESTATION_CONTEXT}' status is "
            f"{newest_state!r}; running the full pipeline",
        )

    return TierDecision(
        "full",
        f"unhandled event {event_name!r}; falling back to the full pipeline",
    )


def choose_tier(
    event_name: str,
    ref: str,
    docs_only: bool,
    statuses: object,
) -> Tier:
    """Return only the chosen tier string (``docs``, ``fast``, or ``full``)."""
    return decide_tier(event_name, ref, docs_only, statuses).tier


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


def _write_github_output(path: str, tier: Tier) -> None:
    """Append ``tier=<tier>`` to ``$GITHUB_OUTPUT``."""
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(f"tier={tier}\n")


def parse_args(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> argparse.Namespace:
    """Parse CLI arguments, defaulting from GitHub Actions environment variables."""
    source = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        prog="ci_tier.py",
        description="Choose the GitHub Actions CI tier (docs, fast, or full).",
    )
    parser.add_argument("--event", default=source.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--ref", default=source.get("GITHUB_REF", ""))
    parser.add_argument("--docs-only", default=source.get("DOCS_ONLY", "false"))
    parser.add_argument("--repo", default=source.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--sha", default=source.get("HEAD_SHA", ""))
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
) -> TierDecision:
    """Resolve the CI tier, write ``tier=...`` to ``$GITHUB_OUTPUT``, and log one reason line."""
    source = os.environ if env is None else env
    args = parse_args(argv, env=source)
    docs_only = str(args.docs_only).strip().lower() == "true"

    if args.event == "pull_request" and not docs_only:
        token = source.get("GH_TOKEN") or source.get("GITHUB_TOKEN") or None
        fetch = _default_fetcher if fetcher is None else fetcher
        try:
            statuses = fetch(args.repo, args.sha, token, args.api_url)
        except Exception as exc:
            decision = TierDecision(
                "full",
                f"could not read commit statuses ({exc}); falling back to the full pipeline",
            )
        else:
            decision = decide_tier(args.event, args.ref, docs_only, statuses)
    else:
        decision = decide_tier(args.event, args.ref, docs_only, [])

    output_path = str(args.github_output).strip()
    if not output_path:
        print("Error: GITHUB_OUTPUT is not set (pass --github-output PATH).", file=sys.stderr)
        sys.exit(1)

    _write_github_output(output_path, decision.tier)
    one_line_reason = " ".join(decision.reason.split())
    print(f"CI tier: {decision.tier} — {one_line_reason}")
    return decision


if __name__ == "__main__":
    main()
