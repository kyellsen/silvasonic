"""CLI entry point for building or inspecting station-in-a-box images and bundles."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from silvasonic.test_utils.station_box.box import (
    compute_box_image_key,
    compute_builder_image_key,
    ensure_box_image,
)
from silvasonic.test_utils.station_box.bundle import (
    compute_bundle_content_key,
    ensure_stage2_bundle,
    host_arch,
)


def main(argv: list[str] | None = None) -> int:
    """Run one station-box helper subcommand."""
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.test_utils.station_box",
        description="Build or inspect Debian 13 station-in-a-box images and Stage 2 bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build-image", help="Build (or reuse) the Debian 13 systemd box image.")
    sub.add_parser("build-bundle", help="Build (or reuse) the Stage 2 release bundle.")
    sub.add_parser("print-keys", help="Print content keys for box image, builder, and bundle.")
    args = parser.parse_args(argv)

    repo_root = Path.cwd()
    if args.command == "build-image":
        print(ensure_box_image(cache_root=repo_root / ".tmp" / "box-images"))
        return 0
    if args.command == "build-bundle":
        print(ensure_stage2_bundle(repo_root))
        return 0
    if args.command == "print-keys":
        import subprocess

        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True
        ).strip()
        arch = host_arch()
        payload = {
            "arch": arch,
            "box_image_key": compute_box_image_key(),
            "builder_image_key": compute_builder_image_key(),
            "bundle_content_key": compute_bundle_content_key(repo_root, arch=arch, commit=commit),
        }
        print(json.dumps(payload, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
