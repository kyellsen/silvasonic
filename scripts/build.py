#!/usr/bin/env python3
"""Build all Silvasonic container images via compose build.

Each Python service has a self-contained multi-stage Containerfile,
so no manual build ordering is needed.
Includes per-service timing to identify bottlenecks.
"""

import os
import subprocess
import sys
import time
from collections.abc import Sequence

from common import (
    ensure_initialized,
    fmt_duration,
    load_env_value,
    print_error,
    print_header,
    print_step,
    print_success,
    print_warning,
)
from compose import compose, fleet_agent_runs

# Default services. database-migrate is the Controller's image under a second
# name (ADR-0039): built from the cache, right after it. gateway is Caddy with
# the Station app built inside (ADR-0036).
SERVICES = ["controller", "database-migrate", "processor", "api", "gateway"]

# Managed-profile services (require --profile managed to be visible).
# The Recorder runs as a native systemd template unit (ADR-0042 / ADR-0051),
# not a container image.
MANAGED_SERVICES = ["birdnet", "bats"]

# The build ID that `just ci` gives each run (scripts/ci.py): compose.yml
# writes it into every image as BUILD_LABEL, and the system and smoke stages
# check it on the images BUILT_SERVICES_VAR names (silvasonic.test_utils.
# built_images, which uses the same names).
BUILD_ID_VAR = "SILVASONIC_BUILD_ID"
BUILT_SERVICES_VAR = "SILVASONIC_BUILT_SERVICES"
BUILD_LABEL = "org.silvasonic.build"

# The fleet server runs on a host of its own (deploy/fleet), never in the
# station's stack, so compose.yml has no service for it and the Pi never
# builds it. `just ci` builds it beside the Fleet-Agent, under the name the
# tests start (built_images.image_of), so that its system stage tests both
# images of this run (ADR-0047).
FLEET_SERVER = "fleet"

# The Fleet-Agent's compose profile. compose() names it only where the agent
# runs (SILVASONIC_FLEET_URL), and podman-compose knows no service of a
# profile it was not given: `just ci` builds the agent everywhere, so it
# names the profile itself, once (gate run 9, 2026-12-06).
FLEET_AGENT = "fleet-agent"
FLEET_PROFILE = "fleet"
FLEET_SERVER_IMAGE = f"localhost/silvasonic_{FLEET_SERVER}:latest"
FLEET_SERVER_CONTAINERFILE = "services/fleet/Containerfile"


def services_to_build(*, db_viewer: bool, fleet: bool, ci: bool = False) -> list[str]:
    """Return the services ``just build`` builds, in build order.

    Each is a compose service, except :data:`FLEET_SERVER`.

    Args:
        db_viewer: Whether the DB-Viewer runs here (SILVASONIC_DB_VIEWER_RUN).
        fleet: Whether this station reports to a fleet server (ADR-0047).
        ci: Whether this is a ``just ci`` run, which builds the Fleet-Agent
            and the fleet server as well, so that it tests them.
    """
    services = list(SERVICES)
    if db_viewer:
        services.append("db-viewer")
    if fleet or ci:
        services.append(FLEET_AGENT)
    services += MANAGED_SERVICES
    if ci:
        services.append(FLEET_SERVER)
    return services


def build_compose_service(service: str) -> None:
    """Build one compose service with the profile that makes it visible."""
    if service in MANAGED_SERVICES:
        compose("--profile", "managed", "build", service)
    elif service == FLEET_AGENT and not fleet_agent_runs():
        compose("--profile", FLEET_PROFILE, "build", service)
    else:
        compose("build", service)


def _build_fleet_server() -> None:
    """Build the fleet server's image with this run's build ID, as compose would."""
    build_id = os.environ.get(BUILD_ID_VAR, "")
    command = [
        "podman",
        "build",
        "--tag",
        FLEET_SERVER_IMAGE,
        "--file",
        FLEET_SERVER_CONTAINERFILE,
        "--label",
        f"{BUILD_LABEL}={build_id}",
        ".",
    ]
    if subprocess.run(command, check=False).returncode != 0:
        print_error(f"Building {FLEET_SERVER_IMAGE} failed")
        sys.exit(1)


def _prune_earlier_builds() -> None:
    """Remove the images that earlier ``just ci`` runs left without a name.

    Each run labels its images with a new build ID, so the previous run's
    ``:latest`` images lose their names. Only dangling images with the build
    label go: never a named image, and never a builder layer, which carries
    no label, so the build cache stays.
    """
    subprocess.run(
        ["podman", "image", "prune", "--force", "--filter", f"label={BUILD_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
    )


def _check_dangling_images() -> None:
    """Warn about dangling (<none>) images without auto-pruning.

    Auto-pruning would destroy intermediate builder layers that
    Podman/Buildah uses for its build cache — so we only warn here.
    """
    binary = "podman"

    result = subprocess.run(
        [binary, "images", "--filter", "dangling=true", "-q"],
        capture_output=True,
        text=True,
    )
    dangling = [line for line in result.stdout.strip().splitlines() if line.strip()]
    if len(dangling) > 20:
        print_warning(
            f"{len(dangling)} dangling images found. "
            "Run 'podman image prune -f' to reclaim disk space."
        )


def main(services: Sequence[str] | None = None) -> None:
    """Build all images via compose with per-service timing.

    Args:
        services: Explicit service names to build. ``None`` reads ``sys.argv[1:]``
            (CLI mode, ``just build [services...]``); an empty sequence builds the
            full default/CI service set without reading ``sys.argv``.
    """
    ensure_initialized()

    target_services = list(sys.argv[1:]) if services is None else list(services)

    if target_services:
        print_header(f"Building Services: {', '.join(target_services)}")
        build_services = target_services
    else:
        print_header("Building Silvasonic Container Images")
        env_db_viewer = os.environ.get("SILVASONIC_DB_VIEWER_RUN")
        env_file_db_viewer = load_env_value("SILVASONIC_DB_VIEWER_RUN")
        db_viewer_run = (env_db_viewer or env_file_db_viewer or "true").lower() in (
            "true",
            "1",
            "yes",
        )
        build_services = services_to_build(
            db_viewer=db_viewer_run,
            fleet=fleet_agent_runs(),
            ci=bool(os.environ.get(BUILD_ID_VAR)),
        )

    if os.environ.get(BUILD_ID_VAR):
        # The stages after this one, in this process's environment, check these.
        os.environ[BUILT_SERVICES_VAR] = ",".join(build_services)

    timings: list[tuple[str, float]] = []
    total_start = time.monotonic()

    for service in build_services:
        if service == FLEET_SERVER:
            print_step(f"Building {service} (fleet server, own host)...")
            start = time.monotonic()
            _build_fleet_server()
            elapsed = time.monotonic() - start
        else:
            profile = " (managed profile)" if service in MANAGED_SERVICES else ""
            print_step(f"Building {service}{profile}...")
            start = time.monotonic()
            build_compose_service(service)
            elapsed = time.monotonic() - start
        timings.append((service, elapsed))

    total_elapsed = time.monotonic() - total_start

    # --- Timing Report ---
    print()
    print_step("Build Timing Report")
    max_name = max(len(name) for name, _ in timings)
    max_duration = max(duration for _, duration in timings) if timings else 1.0
    for name, duration in timings:
        bar_len = int(min(duration / max_duration, 1.0) * 30) if max_duration > 0 else 0
        bar = "█" * bar_len + "░" * (30 - bar_len)
        print(f"  {name:<{max_name}}  {bar}  {fmt_duration(duration)}")

    print(f"\n  {'TOTAL':<{max_name}}  {'─' * 30}  {fmt_duration(total_elapsed)}")

    # Check for dangling images (warn only, don't auto-prune)
    if os.environ.get(BUILD_ID_VAR):
        _prune_earlier_builds()
    _check_dangling_images()

    print_success("All images built! 🎉")


if __name__ == "__main__":
    main()
