#!/usr/bin/env python3
"""Fast static web check (Biome lint + Svelte typecheck) for pre-commit.

Invoked by ``scripts/git-hooks/pre-commit`` only when files under ``web/`` are
staged. Keeps commits touching ``web/`` fast without running unit/E2E tests.

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from common import print_error, print_step, print_success

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)


def find_tool(name: str) -> str | None:
    """Locate a binary on PATH or in Homebrew's bin directory."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


def main() -> None:
    """Run Biome lint and svelte-check in ``web/``."""
    pnpm = find_tool("pnpm")
    node = find_tool("node")
    missing = [name for name, path in (("pnpm", pnpm), ("node", node)) if path is None]
    if missing:
        print_error(
            f"{' and '.join(missing)} not found in PATH — cannot run the web pre-commit check."
        )
        sys.exit(1)
    assert pnpm is not None

    env = dict(os.environ)
    # Ensure child scripts (`svelte-kit`, `node`, `biome`) find Homebrew node/pnpm.
    extra = os.pathsep.join(EXTRA_TOOL_DIRS)
    if extra not in env.get("PATH", ""):
        env["PATH"] = f"{env.get('PATH', '')}{os.pathsep}{extra}"

    if not (WEB_DIR / "node_modules").is_dir():
        print_step("Installing web/ dependencies from offline store...")
        install = subprocess.run(
            [pnpm, "install", "--frozen-lockfile", "--prefer-offline"],
            cwd=WEB_DIR,
            env=env,
            check=False,
        )
        if install.returncode != 0:
            print_error("pnpm install failed.")
            sys.exit(install.returncode)

    for label, script in (("Biome lint", "lint"), ("Svelte typecheck", "check")):
        print_step(f"Web {label} (pnpm run {script})...")
        result = subprocess.run(
            [pnpm, "run", script],
            cwd=WEB_DIR,
            env=env,
            check=False,
        )
        if result.returncode != 0:
            print_error(f"Web {label} failed.")
            sys.exit(result.returncode)

    print_success("Web static checks passed (Biome + svelte-check).")


if __name__ == "__main__":
    main()
