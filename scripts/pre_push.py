#!/usr/bin/env python3
"""Pre-push hook wrapper: runs ``just check`` on branch pushes, skips tag pushes.

Git invokes the ``pre-push`` hook on tag pushes as well, and ``pre-commit``
forwards the pushed ref in ``PRE_COMMIT_REMOTE_BRANCH`` /
``PRE_COMMIT_LOCAL_BRANCH``. Pushing a release tag (``refs/tags/...``) points
at an already verified commit, so the check is skipped here. Branch pushes run
``just check`` (~25 s, static analysis + all unit tests, no Podman required);
full integration, system, smoke, and E2E suites are enforced by GitHub Actions
before a PR can merge into ``main`` (and remain available locally via
``just v`` / ``just ci``).

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def tag_push_ref(env: Mapping[str, str]) -> str | None:
    """Return the tag ref if ``pre-commit`` is running for a tag push, else None."""
    remote_ref = env.get("PRE_COMMIT_REMOTE_BRANCH", "").strip()
    local_ref = env.get("PRE_COMMIT_LOCAL_BRANCH", "").strip()
    if remote_ref.startswith("refs/tags/"):
        return remote_ref
    if not remote_ref and local_ref.startswith("refs/tags/"):
        return local_ref
    return None


def main() -> None:
    """Skip checks on tag pushes; otherwise run ``just check``."""
    tag_ref = tag_push_ref(os.environ)
    if tag_ref is not None:
        print(f"Skipping check for tag push ({tag_ref}).")
        return

    result = subprocess.run(["just", "check"], cwd=PROJECT_ROOT, check=False)
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
