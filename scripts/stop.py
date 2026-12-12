#!/usr/bin/env python3
"""Stop all Silvasonic services via compose."""

import subprocess
import sys

from common import print_header, print_step, print_success
from compose import compose


def _stop_managed_workers() -> None:
    """Stop and remove any Controller-managed Tier 2 worker containers.

    These containers (BirdNET, Bats) are created dynamically via podman-py
    (ADR-0013) and are NOT managed by Compose.  They must be removed before
    ``compose down`` can tear down the shared network.  Native Recorder
    systemd units (ADR-0042) are outside Compose and stay untouched here.

    Uses a **label filter** (``io.silvasonic.owner=controller``) so that
    test containers (owner ``controller-test-*``) are never affected by
    a ``just stop`` command.
    """
    result = subprocess.run(
        [
            "podman",
            "ps",
            "-a",
            "--filter",
            "label=io.silvasonic.owner=controller",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
    )
    names = result.stdout.strip().splitlines()
    if not names or names == [""]:
        return

    print_step(f"Removing {len(names)} managed Tier 2 worker container(s)...")
    for name in names:
        subprocess.run(
            ["podman", "rm", "-f", name],
            check=False,
            capture_output=True,
        )


def main() -> None:
    """Stop all Silvasonic services.

    Flags:
        --keep-tier2  Leave Tier 2 worker containers running.
                      Used by ``just restart`` so the new Controller
                      can adopt them without interrupting work
                      (ADR-0013 §2.4).
    """
    print_header("Stopping Silvasonic Services")
    keep_tier2 = "--keep-tier2" in sys.argv
    if not keep_tier2:
        print_step("Stopping Controller to prevent Tier 2 respawn...")
        compose("stop", "controller")
        _stop_managed_workers()
    else:
        print_step("Keeping Tier 2 containers (--keep-tier2)")
    compose("down")
    print_success("All Silvasonic services stopped.")


if __name__ == "__main__":
    main()
