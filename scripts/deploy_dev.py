#!/usr/bin/env python3
"""Fast single-service arm64 deploy to the desk test Raspberry Pi (Stage 1).

Builds only the requested service locally for ``linux/arm64`` (sharing the
isolated Podman build cache of ``deploy/prototype/station.yml``; ``gateway``
builds the Svelte SPA natively via ``$BUILDPLATFORM``), transfers only that
image via ``deploy/prototype/transfer_image.sh`` (content-digest checked,
tmpfs-backed, low priority), and recreates ONLY that container on the Pi.

Running Recorders are never stopped (0 s recording gap).

Usage:
    python3 scripts/deploy_dev.py <service> [--host USER@HOST]
                                  [--inventory deploy/prototype/inventory.yml]
                                  [--station-dir ~/silvasonic]
                                  [--build-dir /var/tmp/silvasonic-pi4]
                                  [--allow-disruptive]
                                  [--skip-migration-check]
                                  [--dry-run]

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from common import (
    fmt_duration,
    print_error,
    print_header,
    print_step,
    print_success,
    print_warning,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = PROJECT_ROOT / "compose.yml"
DEFAULT_INVENTORY = PROJECT_ROOT / "deploy" / "prototype" / "inventory.yml"
TRANSFER_SCRIPT = PROJECT_ROOT / "deploy" / "prototype" / "transfer_image.sh"
DEFAULT_BUILD_DIR = Path("/var/tmp/silvasonic-pi4")
DEFAULT_STATION_DIR = "~/silvasonic"
DEFAULT_PROJECT_NAME = "silvasonic"
DEFAULT_LOAD_DIR = "/dev/shm/silvasonic-load"

#: Services safe for fast single-container replacement with 0 s recording gap.
SAFE_SERVICES: frozenset[str] = frozenset({"gateway", "api", "fleet-agent", "db-viewer"})

#: Tier 1 services that can interrupt Tier 2 adoption or assume DB schema changes;
#: refused unless ``--allow-disruptive`` is passed explicitly.
DISRUPTIVE_SERVICES: dict[str, str] = {
    "controller": (
        "writes native Recorder config files, manages Tier 2 worker containers, "
        "and shares the database-migrate image; recreating it may disrupt "
        "reconciliation or assume schema changes"
    ),
    "processor": (
        "writes to the station database and owns Janitor deletion; may assume schema migrations"
    ),
}

#: Services unconditionally refused by fast dev deploy (must use full station.yml).
FORBIDDEN_SERVICES: dict[str, str] = {
    "database-migrate": (
        "one-shot database schema migration requires a full station.yml rollout "
        "with preflight backup while the old stack records"
    ),
    "recorder": (
        "native systemd unit (silvasonic-recorder@<id>.service, ADR-0042 / ADR-0051), "
        "not a Compose container; deploy via release tarball / install.py"
    ),
    "birdnet": (
        "Controller-managed Tier 2 worker (profile 'managed'), not a standalone "
        "compose service — use station.yml"
    ),
    "bats": (
        "Controller-managed Tier 2 worker (profile 'managed'), not a standalone "
        "compose service — use station.yml"
    ),
    "redis": (
        "third-party registry image with no local build; shared status bus across all services"
    ),
}

#: Paths whose modification relative to the station checkout indicates DB migrations.
MIGRATION_WATCH_PATHS: tuple[str, ...] = (
    "packages/core/src/silvasonic/core/database/migrations",
    "packages/core/src/silvasonic/core/database/schema.py",
)

_FULL_ROLLOUT_HINT = (
    "Run a full rollout instead:\n"
    "   ansible-playbook -i deploy/prototype/inventory.yml deploy/prototype/station.yml"
)


@dataclass(frozen=True)
class ComposeServiceSpec:
    """Build metadata extracted from a service entry in ``compose.yml``."""

    name: str
    dockerfile: str | None
    context: str | None
    container_name: str | None
    profiles: tuple[str, ...]


@dataclass(frozen=True)
class RecorderSnapshot:
    """Identity and start time of a running native Recorder systemd unit on the Pi."""

    name: str
    main_pid: str
    started_at: str


def _unquote(value: str) -> str:
    """Strip inline YAML comments and matching surrounding quotes."""
    stripped = value.strip()
    if stripped and stripped[0] in ("'", '"'):
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end != -1:
            return stripped[1:end]
    # Remove unquoted trailing comment
    comment = stripped.find(" #")
    if comment != -1:
        stripped = stripped[:comment].rstrip()
    return stripped


def parse_compose_services(compose_path: Path = COMPOSE_FILE) -> dict[str, ComposeServiceSpec]:
    """Parse service build specs from ``compose.yml`` using stdlib only.

    Extracts ``build.context``, ``build.dockerfile``, ``container_name``, and
    ``profiles`` for every top-level service under ``services:``.
    """
    services: dict[str, ComposeServiceSpec] = {}
    in_services = False
    current: str | None = None
    in_build = False
    in_profiles = False
    buf_dockerfile: str | None = None
    buf_context: str | None = None
    buf_container: str | None = None
    buf_profiles: list[str] = []

    def flush() -> None:
        nonlocal current, buf_dockerfile, buf_context, buf_container, buf_profiles
        if current is not None:
            services[current] = ComposeServiceSpec(
                name=current,
                dockerfile=buf_dockerfile,
                context=buf_context,
                container_name=buf_container,
                profiles=tuple(buf_profiles),
            )
        current = None
        buf_dockerfile = None
        buf_context = None
        buf_container = None
        buf_profiles = []

    for raw_line in compose_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()

        if indent == 0:
            flush()
            in_build = False
            in_profiles = False
            in_services = line == "services:"
            continue

        if not in_services:
            continue

        if indent == 2 and line.endswith(":"):
            flush()
            current = line[:-1].strip()
            in_build = False
            in_profiles = False
            continue

        if current is None:
            continue

        if indent == 4:
            in_build = False
            in_profiles = False
            if line == "build:":
                in_build = True
            elif line.startswith("container_name:"):
                buf_container = _unquote(line.partition(":")[2])
            elif line.startswith("profiles:"):
                rest = _unquote(line.partition(":")[2])
                if rest.startswith("[") and rest.endswith("]"):
                    items = [_unquote(part) for part in rest[1:-1].split(",") if part.strip()]
                    buf_profiles.extend(items)
                else:
                    in_profiles = True
            continue

        if indent == 6 and in_build:
            if line.startswith("dockerfile:"):
                buf_dockerfile = _unquote(line.partition(":")[2])
            elif line.startswith("context:"):
                buf_context = _unquote(line.partition(":")[2])
            continue

        if indent == 6 and in_profiles and line.startswith("- "):
            buf_profiles.append(_unquote(line[2:]))

    flush()
    return services


def parse_inventory_ssh_target(inventory_path: Path) -> str | None:
    """Extract ``user@host`` (or ``host``) for ``station`` from Ansible inventory YAML."""
    if not inventory_path.is_file():
        return None
    ansible_host: str | None = None
    ansible_user: str | None = None
    in_station = False
    station_indent: int | None = None

    for raw_line in inventory_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        if line == "station:":
            in_station = True
            station_indent = indent
            continue
        if in_station and station_indent is not None:
            if indent <= station_indent:
                break
            if line.startswith("ansible_host:"):
                ansible_host = _unquote(line.partition(":")[2])
            elif line.startswith("ansible_user:"):
                ansible_user = _unquote(line.partition(":")[2])

    if not ansible_host:
        return None
    return f"{ansible_user}@{ansible_host}" if ansible_user else ansible_host


def resolve_ssh_target(cli_host: str | None, inventory_path: Path) -> str:
    """Resolve SSH target from ``--host``, ``SILVASONIC_DEV_PI_HOST``, or inventory."""
    if cli_host:
        return cli_host.strip()
    env_host = os.environ.get("SILVASONIC_DEV_PI_HOST", "").strip()
    if env_host:
        return env_host
    inv_host = parse_inventory_ssh_target(inventory_path)
    if inv_host:
        return inv_host
    raise ValueError(
        "No target Pi configured. Pass '--host user@host', set SILVASONIC_DEV_PI_HOST, "
        f"or create {inventory_path} from deploy/prototype/inventory.example.yml."
    )


def validate_service_for_fast_deploy(
    service: str,
    compose_services: dict[str, ComposeServiceSpec],
    *,
    allow_disruptive: bool,
) -> tuple[ComposeServiceSpec, str | None]:
    """Validate that ``service`` may be deployed via ``just deploy-dev``.

    Returns:
        Tuple ``(spec, warning)`` where ``warning`` is non-None when a disruptive
        service was allowed explicitly via ``--allow-disruptive``.

    Raises:
        ValueError: When the service is unknown, has no build section, is
            unconditionally forbidden, or is disruptive without ``--allow-disruptive``.
    """
    if service in FORBIDDEN_SERVICES:
        raise ValueError(
            f"Refusing fast deploy for '{service}': {FORBIDDEN_SERVICES[service]}.\n"
            f"   {_FULL_ROLLOUT_HINT}"
        )

    if service not in compose_services:
        known = ", ".join(sorted(SAFE_SERVICES))
        raise ValueError(
            f"Unknown service '{service}' (not in compose.yml). Safe fast-deploy services: {known}."
        )

    spec = compose_services[service]
    if not spec.dockerfile or not spec.context:
        raise ValueError(f"Service '{service}' has no local build section in compose.yml.")

    if service in DISRUPTIVE_SERVICES:
        reason = DISRUPTIVE_SERVICES[service]
        if not allow_disruptive:
            raise ValueError(
                f"Refusing fast deploy for '{service}': {reason}.\n"
                "   Pass '--allow-disruptive' to override this guard, or run a full rollout:\n"
                f"   {_FULL_ROLLOUT_HINT}"
            )
        return (
            spec,
            f"Disruptive fast deploy override enabled for '{service}': {reason}.",
        )

    if service not in SAFE_SERVICES:
        if not allow_disruptive:
            raise ValueError(
                f"Service '{service}' is not in the fast-deploy allowlist "
                f"({', '.join(sorted(SAFE_SERVICES))}). "
                "Pass '--allow-disruptive' only if you verified it needs no DB migration "
                "and cannot interrupt running Recorders."
            )
        return (
            spec,
            f"Fast deploy override enabled for non-allowlisted service '{service}'.",
        )

    return spec, None


def build_podman_argv(build_dir: Path) -> list[str]:
    """Return the isolated arm64 build Podman command prefix matching ``station.yml``."""
    return [
        "podman",
        "--root",
        str(build_dir / "storage"),
        "--runroot",
        str(build_dir / "run"),
    ]


def build_image_command(
    spec: ComposeServiceSpec,
    *,
    build_dir: Path,
    image_tag: str,
) -> list[str]:
    """Construct the local ``linux/arm64`` build command for one service."""
    assert spec.dockerfile is not None and spec.context is not None
    return [
        *build_podman_argv(build_dir),
        "build",
        "--platform",
        "linux/arm64",
        "-f",
        spec.dockerfile,
        "-t",
        image_tag,
        spec.context,
    ]


def build_remote_restart_script(
    *,
    service: str,
    image_tag: str,
    latest_tag: str,
    station_dir: str,
) -> str:
    """Build the remote shell command that retags and recreates ONLY ``service``.

    Preflights ``compose.build_recreate_plan`` / ``compose.recreate_service``
    BEFORE ``podman tag`` moves ``:latest`` so older station checkouts (which
    lack ``recreate_service``) and non-leaf services with active dependents fail
    loudly without leaving ``:latest`` out of sync with the running container.
    """
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", service):
        raise ValueError(f"Invalid service name: {service!r}")
    # Expand leading ~/ on the remote shell rather than quoting ~ literally.
    if station_dir == "~":
        cd_target = '"$HOME"'
    elif station_dir.startswith("~/"):
        cd_target = f'"$HOME"/{shlex.quote(station_dir[2:])}'
    else:
        cd_target = shlex.quote(station_dir)

    preflight_py = (
        "import sys; sys.path.insert(0, './scripts'); import compose; "
        "plan_fn = getattr(compose, 'build_recreate_plan', None); "
        "rec_fn = getattr(compose, 'recreate_service', None); "
        "sys.exit('Station checkout predates scripts/compose.py recreate_service; "
        "run station.yml once to update ~/silvasonic.') "
        "if (plan_fn is None or rec_fn is None) else None; "
        "plan_fn(sys.argv[1])"
    )
    recreate_py = (
        "import sys; sys.path.insert(0, './scripts'); import compose; "
        "sys.exit(compose.recreate_service(sys.argv[1], check=False))"
    )
    quoted_service = shlex.quote(service)
    return "\n".join(
        [
            "set -euo pipefail",
            'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"',
            'export XDG_RUNTIME_DIR="/run/user/$(id -u)"',
            f"cd {cd_target}",
            f"python3 -c {shlex.quote(preflight_py)} {quoted_service}",
            f"podman tag {shlex.quote(image_tag)} {shlex.quote(latest_tag)}",
            f"python3 -c {shlex.quote(recreate_py)} {quoted_service}",
        ]
    )


def parse_recorder_snapshots(raw: str) -> list[RecorderSnapshot]:
    """Parse ``systemctl show`` stanzas for active ``silvasonic-recorder@*.service`` units."""
    snapshots: list[RecorderSnapshot] = []
    stanza: dict[str, str] = {}

    def flush() -> None:
        if not stanza:
            return
        unit_id = stanza.get("Id", "").strip()
        active = stanza.get("ActiveState", "").strip()
        pid = stanza.get("MainPID", "").strip()
        started = stanza.get("ActiveEnterTimestamp", "").strip()
        if unit_id and active == "active" and pid and pid != "0":
            snapshots.append(RecorderSnapshot(name=unit_id, main_pid=pid, started_at=started))
        stanza.clear()

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            if key == "Id" and "Id" in stanza:
                flush()
            stanza[key] = value
    flush()
    return sorted(snapshots, key=lambda item: item.name)


def check_recorders_untouched(
    before: list[RecorderSnapshot],
    after: list[RecorderSnapshot],
) -> list[str]:
    """Return human-readable problems if any Recorder unit stopped or restarted."""
    after_by_name = {item.name: item for item in after}
    problems: list[str] = []
    for prev in before:
        curr = after_by_name.get(prev.name)
        if curr is None:
            problems.append(f"{prev.name} is no longer running")
        elif curr.main_pid != prev.main_pid or curr.started_at != prev.started_at:
            problems.append(
                f"{prev.name} restarted (was PID {prev.main_pid} @ {prev.started_at}, "
                f"now PID {curr.main_pid} @ {curr.started_at})"
            )
    return problems


def detect_migration_changes(station_commit: str, cwd: Path = PROJECT_ROOT) -> list[str]:
    """Return changed DB migration/schema paths between ``station_commit`` and the working tree."""
    verify = subprocess.run(
        ["git", "cat-file", "-e", f"{station_commit}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        return []
    diff = subprocess.run(
        ["git", "diff", "--name-only", station_commit, "--", *MIGRATION_WATCH_PATHS],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        return []
    return [line.strip() for line in diff.stdout.splitlines() if line.strip()]


def _ssh_capture(ssh_target: str, remote_cmd: str) -> subprocess.CompletedProcess[str]:
    """Run a non-interactive SSH command on the station and capture output."""
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", ssh_target, remote_cmd],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot_recorders(ssh_target: str) -> list[RecorderSnapshot]:
    """Read active native Recorder systemd units on the station."""
    cmd = (
        "systemctl show 'silvasonic-recorder@*.service' "
        "--property=Id,ActiveState,MainPID,ActiveEnterTimestamp --no-pager"
    )
    res = _ssh_capture(ssh_target, cmd)
    if res.returncode != 0:
        return []
    return parse_recorder_snapshots(res.stdout)


def _remote_station_commit(ssh_target: str, station_dir: str) -> str | None:
    """Read HEAD commit of the station checkout, or None if unavailable."""
    if station_dir == "~":
        git_dir = '"$HOME"'
    elif station_dir.startswith("~/"):
        git_dir = f'"$HOME"/{shlex.quote(station_dir[2:])}'
    else:
        git_dir = shlex.quote(station_dir)
    res = _ssh_capture(ssh_target, f"git -C {git_dir} rev-parse HEAD")
    if res.returncode != 0:
        return None
    commit = res.stdout.strip()
    return commit if re.fullmatch(r"[0-9a-f]{7,40}", commit) else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for ``just deploy-dev``."""
    parser = argparse.ArgumentParser(
        prog="just deploy-dev",
        description=(
            "Fast single-service arm64 deploy to the desk test Pi without stopping Recorders."
        ),
    )
    parser.add_argument(
        "service",
        help=f"Compose service to deploy (safe: {', '.join(sorted(SAFE_SERVICES))}).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="SSH target (user@host or ~/.ssh/config alias). Overrides inventory.yml.",
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        default=DEFAULT_INVENTORY,
        help=f"Ansible inventory file to read station host from (default: {DEFAULT_INVENTORY}).",
    )
    parser.add_argument(
        "--station-dir",
        default=DEFAULT_STATION_DIR,
        help=f"Silvasonic checkout path on the station (default: {DEFAULT_STATION_DIR}).",
    )
    parser.add_argument(
        "--build-dir",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_BUILD_DIR", str(DEFAULT_BUILD_DIR))),
        help=f"Isolated arm64 Podman storage directory (default: {DEFAULT_BUILD_DIR}).",
    )
    parser.add_argument(
        "--allow-disruptive",
        action="store_true",
        help="Override the safety guard for disruptive services or pending DB migration diffs.",
    )
    parser.add_argument(
        "--skip-migration-check",
        action="store_true",
        help="Skip comparing DB migration files against the station checkout.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned build, transfer and restart commands without executing them.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Build, transfer, and restart a single service on the test Pi with 0 s recording gap."""
    args = parse_args(argv)
    compose_services = parse_compose_services(COMPOSE_FILE)

    try:
        spec, warning = validate_service_for_fast_deploy(
            args.service,
            compose_services,
            allow_disruptive=args.allow_disruptive,
        )
        ssh_target = resolve_ssh_target(args.host, args.inventory)
    except ValueError as exc:
        print_error(str(exc))
        sys.exit(1)

    if warning:
        print_warning(warning)

    for tool in ("podman", "ssh"):
        if not args.dry_run and not shutil.which(tool):
            print_error(f"Required tool '{tool}' not found in PATH.")
            sys.exit(1)

    image_tag = f"localhost/{DEFAULT_PROJECT_NAME}_{args.service}:dev"
    latest_tag = f"localhost/{DEFAULT_PROJECT_NAME}_{args.service}:latest"
    build_cmd = build_image_command(spec, build_dir=args.build_dir, image_tag=image_tag)
    restart_script = build_remote_restart_script(
        service=args.service,
        image_tag=image_tag,
        latest_tag=latest_tag,
        station_dir=args.station_dir,
    )

    print_header(f"Fast Dev Deploy (Stage 1): {args.service} -> {ssh_target}")

    if args.dry_run:
        print_step("Dry run — planned commands:")
        print(f"  1. Build:    {' '.join(shlex.quote(p) for p in build_cmd)}")
        print(f"  2. Transfer: {TRANSFER_SCRIPT} {image_tag} (SILVASONIC_REMOTE={ssh_target})")
        print(f"  3. Restart on {ssh_target}:")
        for line in restart_script.splitlines():
            print(f"       {line}")
        return

    if not args.skip_migration_check:
        print_step("Checking station schema against local migration files...")
        station_commit = _remote_station_commit(ssh_target, args.station_dir)
        if station_commit:
            changed_migrations = detect_migration_changes(station_commit)
            if changed_migrations:
                listing = ", ".join(changed_migrations)
                if not args.allow_disruptive:
                    print_error(
                        f"Database migration/schema files changed since station commit "
                        f"{station_commit[:12]}: {listing}.\n"
                        "   Fast deploy does not run migrations. Pass '--allow-disruptive' "
                        f"to override, or:\n   {_FULL_ROLLOUT_HINT}"
                    )
                    sys.exit(1)
                print_warning(
                    f"Proceeding despite migration changes since {station_commit[:12]} "
                    f"({listing}) because --allow-disruptive was passed."
                )
            else:
                print_success(f"No schema/migration diff against station ({station_commit[:12]}).")
        else:
            print_warning("Could not read station checkout commit; skipping migration diff check.")

    total_start = time.monotonic()

    print_step(f"Building '{args.service}' for linux/arm64...")
    build_start = time.monotonic()
    build_res = subprocess.run(build_cmd, cwd=PROJECT_ROOT, check=False)
    if build_res.returncode != 0:
        print_error(f"arm64 build for '{args.service}' failed (exit {build_res.returncode}).")
        sys.exit(build_res.returncode)
    print_success(f"Built {image_tag} in {fmt_duration(time.monotonic() - build_start)}.")

    print_step(f"Transferring {image_tag} to {ssh_target} via transfer_image.sh...")
    transfer_start = time.monotonic()
    transfer_env = {
        **os.environ,
        "SILVASONIC_SAVE_PODMAN": " ".join(build_podman_argv(args.build_dir)),
        "SILVASONIC_WORK_DIR": str(args.build_dir / "transfer" / "dev"),
        "SILVASONIC_REMOTE": ssh_target,
        "SILVASONIC_LOAD_DIR": DEFAULT_LOAD_DIR,
    }
    transfer_res = subprocess.run(
        [str(TRANSFER_SCRIPT), image_tag],
        cwd=PROJECT_ROOT,
        env=transfer_env,
        check=False,
    )
    if transfer_res.returncode != 0:
        print_error(f"Image transfer failed (exit {transfer_res.returncode}).")
        sys.exit(transfer_res.returncode)
    print_success(f"Transfer step finished in {fmt_duration(time.monotonic() - transfer_start)}.")

    recorders_before = _snapshot_recorders(ssh_target)

    print_step(f"Recreating ONLY container '{args.service}' on {ssh_target}...")
    restart_start = time.monotonic()
    restart_res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", ssh_target, restart_script],
        cwd=PROJECT_ROOT,
        check=False,
    )
    if restart_res.returncode != 0:
        print_error(f"Remote container restart failed (exit {restart_res.returncode}).")
        sys.exit(restart_res.returncode)
    print_success(
        f"Recreated '{args.service}' in {fmt_duration(time.monotonic() - restart_start)}."
    )

    recorders_after = _snapshot_recorders(ssh_target)
    if not recorders_before:
        print_warning(
            "No active native Recorder units found before restart; continuity check skipped."
        )
    else:
        problems = check_recorders_untouched(recorders_before, recorders_after)
        if problems:
            print_warning("Recorder continuity check reported changes: " + "; ".join(problems))
        else:
            print_success(
                f"Recorders untouched ({len(recorders_before)} running, 0 restarted — 0 s gap)."
            )

    elapsed = fmt_duration(time.monotonic() - total_start)
    print_success(f"Fast deploy of '{args.service}' complete in {elapsed}.")


if __name__ == "__main__":
    main()
