#!/usr/bin/env python3
"""Read ``[tool.tiers]`` from ``pyproject.toml`` and select tiers for a change.

Single source of truth used by ``scripts/ci.py``, ``scripts/test.py``,
``scripts/attest.py``, ``scripts/ci_tier.py``, and ``scripts/git-hooks/pre-push``.

Semantics (safe by construction — default is every tier and stage):
- Uses strictly the template vocabulary: ``[tool.tiers].push``,
  ``[tool.tiers.paths.<tier>]``, and ``[tool.tiers.paths].none``.
- ``[tool.tiers].push`` (``unit``) is always on and never narrowed away: it runs
  on every pull request, every push to ``main``, and in the pre-push hook,
  whatever paths changed (docs and tests feed unit tests directly).
- ``[tool.tiers.paths]`` narrows only explicitly proved path families (currently
  ``docs/**`` & ``**/*.md`` -> ``unit`` only; ``web/**`` -> ``unit``, ``web``,
  ``smoke``, ``e2e`` only). Files under those prefixes that other tiers read are
  listed across all active tier keys so they select every tier.
- Globs are anchored at the repository root; ``**`` spans zero or more directories.
- A path matching both an active tier and ``none`` selects the active tier(s)
  plus the always-on ``push`` tier(s).
- A path matching only ``none`` selects only the always-on ``push`` tier(s).
- Every other path (matching no glob in ``paths``) selects every tier by default.
- Empty ``TIERS_BASE``, all-zero SHA, unreadable base, empty diff, or a tag ref
  (``refs/tags/...``) selects every tier.

Strictly relies on the Python Standard Library (Python 3.12+, no .venv required).
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Environment variable holding the base commit a change is measured from.
TIERS_BASE_VAR = "TIERS_BASE"

#: GitHub / Git null object ID sent for new branches or deleted refs.
ZERO_SHA = "0" * 40

#: Skip reason printed by pipelines when a stage is omitted by the path table.
SKIP_REASON_NO_PATH = "no changed path needs it"

#: Tiers whose stages require built container images.
#: ``smoke`` needs only the ``fleet`` server image (``tests/smoke/test_fleet.py``);
#: ``e2e`` uses native API + native Caddy plus the pulled Playwright browser image.
IMAGE_NEEDING_TIERS: frozenset[str] = frozenset({"images", "system", "smoke"})

#: Tiers whose stages require the full CI image set (station containers + ``fleet``).
FULL_IMAGE_TIERS: frozenset[str] = frozenset({"images", "system"})

#: Tiers whose stages require the native Rust Recorder binary.
RECORDER_NEEDING_TIERS: frozenset[str] = frozenset({"system", "smoke"})

#: Tiers that serve the built Station app (``web/build``) through native Caddy.
WEB_BUILD_NEEDING_TIERS: frozenset[str] = frozenset({"smoke", "e2e"})

#: Tiers executed by the GitHub ``Full Pipeline (ci)`` rest job.
FULL_JOB_TIERS: frozenset[str] = frozenset({"integration", "images", "system", "smoke", "e2e"})

#: Path-scoped tiers selected strictly by their own ``[tool.tiers.paths.<tier>]`` globs.
#: Unnamed repository paths do not pull these tiers in, and matching only a
#: path-scoped tier does not narrow away the default fail-closed CI tiers.
PATH_SCOPED_TIERS: frozenset[str] = frozenset({"box"})


@dataclass(frozen=True)
class TiersConfig:
    """Parsed ``[tool.tiers]`` and ``[tool.tiers.paths]`` table."""

    push: tuple[str, ...]
    paths: dict[str, tuple[str, ...]]
    all_tiers: frozenset[str]
    rest_tiers: frozenset[str]


@dataclass(frozen=True)
class TierSelection:
    """Selected tiers and diagnostic metadata for one change."""

    tiers: frozenset[str]
    all_selected: bool
    reason: str
    changed_files: tuple[str, ...] = ()
    unknown_files: tuple[str, ...] = ()


def _normalize_path(raw: str) -> str:
    """Normalize a repository-relative POSIX path."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _translate_segment(segment: str) -> str:
    """Translate a single non-``**`` glob path segment to a regex."""
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = segment[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


@functools.lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a root-anchored glob pattern where ``**`` spans zero or more dirs."""
    norm = _normalize_path(pattern)
    if not norm:
        return re.compile(r"^$")
    segments = norm.split("/")
    parts: list[str] = ["^"]
    for idx, seg in enumerate(segments):
        is_last = idx == len(segments) - 1
        if seg == "**":
            if len(segments) == 1:
                parts.append(".+")
            elif is_last:
                # Preceding segment already appended its body without a trailing slash.
                parts.append("/.+")
            elif idx == 0:
                parts.append("(?:.+/)?")
            else:
                parts.append("/(?:.+/)?")
        else:
            if idx > 0 and segments[idx - 1] != "**":
                parts.append("/")
            parts.append(_translate_segment(seg))
    parts.append("$")
    return re.compile("".join(parts))


def glob_match(path: str, pattern: str) -> bool:
    """Return whether repository-relative ``path`` matches ``pattern``."""
    return _compile_glob(pattern).match(_normalize_path(path)) is not None


def load_tiers_config(root: Path = PROJECT_ROOT) -> TiersConfig:
    """Read ``[tool.tiers]`` and ``[tool.tiers.paths]`` from ``root/pyproject.toml``."""
    pyproject_path = root / "pyproject.toml"
    with pyproject_path.open("rb") as handle:
        data = tomllib.load(handle)

    tool_tiers = data.get("tool", {}).get("tiers")
    if not isinstance(tool_tiers, dict):
        raise ValueError(f"Missing [tool.tiers] table in {pyproject_path}")

    unknown_keys = set(tool_tiers) - {"push", "paths"}
    if unknown_keys:
        raise ValueError(
            f"Unknown [tool.tiers] key(s) {sorted(unknown_keys)} in {pyproject_path} "
            "(allowed: push, paths)"
        )

    raw_push = tool_tiers.get("push")
    if not isinstance(raw_push, list) or not all(isinstance(x, str) for x in raw_push):
        raise ValueError(f"[tool.tiers].push must be a list of strings in {pyproject_path}")

    raw_paths = tool_tiers.get("paths")
    if not isinstance(raw_paths, dict) or not raw_paths:
        raise ValueError(f"Missing or empty [tool.tiers.paths] table in {pyproject_path}")

    paths: dict[str, tuple[str, ...]] = {}
    for key, globs in raw_paths.items():
        if not isinstance(key, str) or not isinstance(globs, list):
            raise ValueError(f"Invalid [tool.tiers.paths] entry for {key!r}")
        if not all(isinstance(g, str) for g in globs):
            raise ValueError(f"Non-string glob in [tool.tiers.paths].{key}")
        paths[key] = tuple(globs)

    push = tuple(raw_push)
    if "none" in push:
        raise ValueError(f"[tool.tiers].push must not include 'none' in {pyproject_path}")

    path_tiers = frozenset(k for k in paths if k != "none")
    default_path_tiers = path_tiers - PATH_SCOPED_TIERS
    all_tiers = frozenset(push) | default_path_tiers
    if not all_tiers:
        raise ValueError(f"[tool.tiers] defines no active tiers in {pyproject_path}")

    return TiersConfig(
        push=push,
        paths=paths,
        all_tiers=all_tiers,
        rest_tiers=all_tiers - frozenset(push),
    )


def select_tiers_for_paths(paths: Sequence[str], config: TiersConfig) -> TierSelection:
    """Return the required tiers for ``paths`` according to ``config``.

    Always includes ``config.push`` (e.g. ``unit``), which is never narrowed away.
    Empty path lists and any path matched by no default glob select all default
    tiers. Path-scoped tiers (e.g. ``box``) are added strictly when at least one
    changed path matches their own glob list.
    """
    normalized = tuple(_normalize_path(p) for p in paths if _normalize_path(p))
    if not normalized:
        return TierSelection(
            tiers=config.all_tiers,
            all_selected=True,
            reason="no changed paths provided; selecting all tiers",
            changed_files=(),
            unknown_files=(),
        )

    none_globs = config.paths.get("none", ())
    scoped_items = [
        (tier, globs) for tier, globs in config.paths.items() if tier in PATH_SCOPED_TIERS
    ]
    active_items = [
        (tier, globs)
        for tier, globs in config.paths.items()
        if tier != "none" and tier not in PATH_SCOPED_TIERS
    ]

    # Push tiers (unit) are always on; only explicit narrowings reduce the rest.
    selected: set[str] = set(config.push)
    selected_scoped: set[str] = set()
    unknown: list[str] = []

    for path in normalized:
        for tier, globs in scoped_items:
            if any(glob_match(path, g) for g in globs):
                selected_scoped.add(tier)
        matched_active = [
            tier for tier, globs in active_items if any(glob_match(path, g) for g in globs)
        ]
        if matched_active:
            selected.update(matched_active)
            continue
        if any(glob_match(path, g) for g in none_globs):
            continue
        unknown.append(path)

    if unknown:
        preview = ", ".join(unknown[:3])
        suffix = f" (+{len(unknown) - 3} more)" if len(unknown) > 3 else ""
        return TierSelection(
            tiers=config.all_tiers | frozenset(selected_scoped),
            all_selected=True,
            reason=f"path(s) {preview}{suffix} select all tiers",
            changed_files=normalized,
            unknown_files=tuple(unknown),
        )

    chosen = frozenset(selected | selected_scoped)
    all_default_selected = config.all_tiers <= chosen
    if not chosen:
        reason = f"{len(normalized)} changed path(s) need no test tier"
    else:
        reason = f"{len(normalized)} changed path(s) select: {', '.join(sorted(chosen))}"

    return TierSelection(
        tiers=chosen,
        all_selected=all_default_selected,
        reason=reason,
        changed_files=normalized,
        unknown_files=(),
    )


def changed_paths(
    base: str,
    head: str = "HEAD",
    *,
    cwd: Path = PROJECT_ROOT,
) -> tuple[str, ...] | None:
    """Return paths changed between ``base`` and ``head``, or ``None`` on any Git error.

    Passes ``--no-renames`` so moving a file out of a tiered directory reports
    both the removed source path and the new destination path (fail-closed).
    """
    try:
        res = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", f"{base}...{head}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return tuple(line.strip() for line in res.stdout.splitlines() if line.strip())


def tags_at_commit(
    head: str = "HEAD",
    *,
    cwd: Path = PROJECT_ROOT,
) -> tuple[str, ...]:
    """Return local Git tag names pointing at ``head``, or ``()`` if none/unavailable."""
    try:
        res = subprocess.run(
            ["git", "tag", "--points-at", head],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ()
    if res.returncode != 0:
        return ()
    return tuple(line.strip() for line in res.stdout.splitlines() if line.strip())


def resolve_change_tiers(
    *,
    base: str | None = None,
    head: str = "HEAD",
    ref: str = "",
    config: TiersConfig | None = None,
    cwd: Path = PROJECT_ROOT,
) -> TierSelection:
    """Resolve required tiers for ``base..head`` with fail-closed fallbacks."""
    cfg = load_tiers_config(cwd) if config is None else config

    cleaned_ref = ref.strip()
    if cleaned_ref.startswith("refs/tags/"):
        return TierSelection(
            tiers=cfg.all_tiers,
            all_selected=True,
            reason=f"tag ref {cleaned_ref!r} selects all tiers",
        )
    if not cleaned_ref:
        local_tags = tags_at_commit(head, cwd=cwd)
        if local_tags:
            return TierSelection(
                tiers=cfg.all_tiers,
                all_selected=True,
                reason=f"local tag {local_tags[0]!r} at {head} selects all tiers",
            )

    cleaned_base = (base or "").strip()
    if not cleaned_base or cleaned_base == ZERO_SHA:
        return TierSelection(
            tiers=cfg.all_tiers,
            all_selected=True,
            reason="empty TIERS_BASE selects all tiers",
        )

    files = changed_paths(cleaned_base, head, cwd=cwd)
    if files is None:
        return TierSelection(
            tiers=cfg.all_tiers,
            all_selected=True,
            reason=f"could not diff {cleaned_base[:12]}...{head}; selecting all tiers",
        )

    return select_tiers_for_paths(files, cfg)


def docs_touched(paths: Sequence[str], *, all_selected: bool = False) -> bool:
    """Return whether documentation files or MkDocs config changed (or full run)."""
    if all_selected:
        return True
    return any(
        glob_match(path, "docs/**")
        or glob_match(path, "**/*.md")
        or _normalize_path(path) == "mkdocs.yml"
        for path in paths
    )


def needs_images(selected: frozenset[str]) -> bool:
    """Return whether any selected tier requires built container images."""
    return bool(selected & IMAGE_NEEDING_TIERS)


def needs_full_images(selected: frozenset[str], *, all_selected: bool = False) -> bool:
    """Return whether ``selected`` needs the full CI image set (not just ``fleet``)."""
    return all_selected or bool(selected & FULL_IMAGE_TIERS)


def needs_recorder(selected: frozenset[str]) -> bool:
    """Return whether any selected tier requires the native Recorder binary."""
    return bool(selected & RECORDER_NEEDING_TIERS)


def needs_web_build(selected: frozenset[str]) -> bool:
    """Return whether any selected tier serves ``web/build`` through native Caddy."""
    return bool(selected & WEB_BUILD_NEEDING_TIERS)


def stage_required(stage_name: str, selected: frozenset[str], *, all_selected: bool) -> bool:
    """Return whether ``scripts/ci.py`` stage ``stage_name`` must run for ``selected``."""
    if all_selected:
        return True

    always_gate = {
        "Lock-File Check",
        "Dep Audit",
        "Containerfile Lint",
        "Ruff Lint",
        "Type-ignore Syntax",
        "Test Tiers",
        "Release Consistency",
        "Workflow Audit",
        "ty",
    }
    if stage_name in always_gate:
        return True

    direct_tier: dict[str, str] = {
        "Rust Static": "rust",
        "Web Gate": "web",
        "Unit Tests": "unit",
        "Rust Tests": "rust",
        "Integration Tests": "integration",
        "System Tests": "system",
        "Smoke Tests": "smoke",
        "E2E Tests": "e2e",
    }
    if stage_name in direct_tier:
        return direct_tier[stage_name] in selected

    if stage_name in ("Clear", "Build Images"):
        return needs_images(selected)

    if stage_name == "Build Network Helper":
        return "integration" in selected

    if stage_name == "Build Recorder":
        return needs_recorder(selected)

    # Unknown stage name: fail closed and run it.
    return True


def stage_skip_reasons(
    stage_names: Sequence[str],
    selection: TierSelection,
) -> dict[str, str]:
    """Return ``{stage_name: SKIP_REASON_NO_PATH}`` for stages omitted by ``selection``."""
    if selection.all_selected:
        return {}
    return {
        name: SKIP_REASON_NO_PATH
        for name in stage_names
        if not stage_required(name, selection.tiers, all_selected=False)
    }


def default_push_base(remote: str = "origin", *, cwd: Path = PROJECT_ROOT) -> str:
    """Return the merge-base commit with ``<remote>/main`` for ``just push``, or ``""``."""
    for candidate in (f"{remote}/main", "origin/main"):
        try:
            res = subprocess.run(
                ["git", "merge-base", "HEAD", candidate],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return ""
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return ""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for inspecting tier selection."""
    parser = argparse.ArgumentParser(
        prog="tiers.py",
        description="Resolve required CI tiers for a Git diff or path list.",
    )
    parser.add_argument(
        "--base",
        default=os.environ.get(TIERS_BASE_VAR, ""),
        help=f"Base commit to diff from (default: ${TIERS_BASE_VAR}).",
    )
    parser.add_argument("--head", default="HEAD", help="Head commit (default: HEAD).")
    parser.add_argument(
        "--ref",
        default=os.environ.get("GITHUB_REF", ""),
        help="Git ref (refs/tags/... forces all tiers).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument(
        "paths",
        nargs="*",
        help="Explicit repository-relative paths instead of reading git diff.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entry point for inspecting selected tiers."""
    args = parse_args(argv)
    cfg = load_tiers_config(PROJECT_ROOT)
    if args.paths:
        selection = select_tiers_for_paths(args.paths, cfg)
    else:
        selection = resolve_change_tiers(
            base=args.base,
            head=args.head,
            ref=args.ref,
            config=cfg,
            cwd=PROJECT_ROOT,
        )

    if args.json:
        payload = {
            "tiers": sorted(selection.tiers),
            "all_selected": selection.all_selected,
            "reason": selection.reason,
            "changed_files": list(selection.changed_files),
            "unknown_files": list(selection.unknown_files),
            "needs_images": needs_images(selection.tiers),
            "needs_recorder": needs_recorder(selection.tiers),
            "docs_touched": docs_touched(
                selection.changed_files, all_selected=selection.all_selected
            ),
        }
        print(json.dumps(payload, indent=2))
        return

    print(f"tiers: {', '.join(sorted(selection.tiers)) or '(none)'}")
    print(f"reason: {selection.reason}")


if __name__ == "__main__":
    main()
