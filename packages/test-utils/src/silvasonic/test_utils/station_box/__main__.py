"""CLI entry point for building or inspecting station-in-a-box images and bundles."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from silvasonic.test_utils.station_box.box import (
    compute_box_image_key,
    compute_builder_image_key,
    ensure_box_image,
)
from silvasonic.test_utils.station_box.bundle import (
    BoxError,
    compute_bundle_content_key,
    ensure_derived_bundles,
    ensure_stage2_bundle,
    host_arch,
)


def _require_podman() -> None:
    if shutil.which("podman") is None:
        raise BoxError("podman is not on PATH; rootless Podman is required for the box tier")
    proc = subprocess.run(
        ["podman", "info"],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        raise BoxError(f"podman info failed (exit {proc.returncode}): {proc.stderr.strip()}")


def main(argv: list[str] | None = None) -> int:
    """Run one station-box helper subcommand."""
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.test_utils.station_box",
        description="Build or inspect Debian 13 station-in-a-box images and Stage 2 bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "prepare",
        help="Build (or reuse) the host-arch box image and Stage 2 bundle before pytest starts.",
    )
    sub.add_parser("build-image", help="Build (or reuse) the Debian 13 systemd box image.")
    sub.add_parser("build-bundle", help="Build (or reuse) the Stage 2 release bundle.")
    sub.add_parser("print-keys", help="Print content keys for box image, builder, and bundle.")
    args = parser.parse_args(argv)

    repo_root = Path.cwd()
    try:
        arch = host_arch()
        if args.command == "prepare":
            _require_podman()
            box_image = ensure_box_image(
                arch=arch,
                cache_root=repo_root / ".tmp" / "box-images",
            )
            bundle_path = ensure_stage2_bundle(repo_root, arch=arch)
            derived_manifest = ensure_derived_bundles(
                bundle_path,
                derived_base=repo_root / ".tmp" / "box-derived",
            )
            print(
                json.dumps(
                    {
                        "arch": arch,
                        "box_image": box_image,
                        "bundle_path": str(bundle_path),
                        "derived_manifest": str(derived_manifest),
                    }
                )
            )
            return 0
        if args.command == "build-image":
            _require_podman()
            print(ensure_box_image(arch=arch, cache_root=repo_root / ".tmp" / "box-images"))
            return 0
        if args.command == "build-bundle":
            _require_podman()
            print(ensure_stage2_bundle(repo_root, arch=arch))
            return 0
        if args.command == "print-keys":
            payload = {
                "arch": arch,
                "box_image_key": compute_box_image_key(arch=arch),
                "builder_image_key": compute_builder_image_key(arch=arch),
                "bundle_content_key": compute_bundle_content_key(repo_root, arch=arch),
            }
            print(json.dumps(payload, indent=2))
            return 0
    except BoxError as exc:
        print(f"station-box error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
