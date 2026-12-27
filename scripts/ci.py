"""Full CI pipeline.

Lock → Audit → Containerfile → Lint → Tiers → Release → Type → Rust Static → Web → Unit → Rust Tests
→ Build Network Helper → Int → Clear → Build Images → Build Recorder → System → Smoke → E2E.

Dep Audit runs pip-audit to check for known vulnerabilities in dependencies.

Usage:
    python3 scripts/ci.py

Orchestrates all CI stages in order and prints a unified final summary
with colored pass/fail indicators.

Non-critical stages (Lock-File Check, Dep Audit, Containerfile Lint)
may fail without aborting the pipeline; their results are still
reported in the summary and affect the exit code.

Ruff Lint, Type-ignore Syntax, Test Tiers, Release Consistency, ty and Rust Static always all
run so the developer gets full lint+type feedback in a single pass.  If any fails the
pipeline aborts before moving on to the test stages.

The Web Gate runs the Station app's own gate (``pnpm run gate`` in web/).
Without pnpm or node it fails; SILVASONIC_WEB_GATE=skip skips it on purpose,
which the summary shows as WARN. On GitHub the job ``ci`` sets that, because
the job ``web`` runs the same gate; there the summary says so instead. A
missing hadolint or ansible-lint shows WARN with its name, never PASS.

Smoke tests run native station services plus the built fleet server image —
no need to start/stop the real compose stack.
"""

import argparse
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

import tiers
from check import (
    check_release_consistency,
    check_test_tiers,
    check_type_ignores,
    exit_on_pytest_failure,
    make_cmd_runner,
    venv_tool_cmd,
)
from common import Colors, configure_podman_env, configure_test_tmpdir, ensure_initialized
from compose import RUNTIME_VAR
from memory_cap import run_capped
from pipeline import StageNote, StageReturn
from rust_gate import (
    build_network_helper_binary,
    build_recorder_binary,
    check_rust_static,
    run_rust_tests,
)
from test import (
    cmd_e2e,
    cmd_integration,
    cmd_smoke,
    cmd_system,
    cmd_unit,
    configure_blas_env,
)

# ── Project root = parent of scripts/ ─────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Stages that may fail without aborting the pipeline.
# Their result is still shown in the summary and affects the exit code.
NON_CRITICAL_STAGES: set[str] = {"Lock-File Check", "Dep Audit", "Containerfile Lint"}

# Stages that always run even if a sibling fails.
# After all ALWAYS_RUN stages have executed, the pipeline aborts if
# any of them failed.
ALWAYS_RUN_STAGES: set[str] = {
    "Ruff Lint",
    "Type-ignore Syntax",
    "Test Tiers",
    "Release Consistency",
    "Workflow Audit",
    "ty",
    "Rust Static",
}

# Static gate stages included in ``just ci-push`` (beside ``[tool.tiers].push``).
_PUSH_GATE_STAGES: frozenset[str] = frozenset(
    {
        "Lock-File Check",
        "Ruff Lint",
        "Type-ignore Syntax",
        "Test Tiers",
        "Release Consistency",
        "Workflow Audit",
        "ty",
        "Rust Static",
    }
)

_TIER_TO_STAGE: dict[str, str] = {
    "unit": "Unit Tests",
    "integration": "Integration Tests",
    "system": "System Tests",
    "smoke": "Smoke Tests",
    "e2e": "E2E Tests",
    "rust": "Rust Tests",
    "web": "Web Gate",
}

# Stages that are skipped by default (dev convenience).
# Remove a stage name from this set to re-enable it.
SKIPPED_BY_DEFAULT: set[str] = set()


# ── Stage Functions ───────────────────────────────────────────────────────────


def _run_pytest_stage(cmd_func: Callable[[], list[str]], label: str) -> int:
    """Run a pytest command, parse JUnit XML for skipped tests, return skip count."""
    import xml.etree.ElementTree as ET

    configure_podman_env()
    configure_blas_env()
    configure_test_tmpdir()
    xml_path = PROJECT_ROOT / f".tmp/junit_{label.strip().replace(' ', '_').lower()}.xml"
    xml_path.parent.mkdir(exist_ok=True)
    if xml_path.exists():
        xml_path.unlink()

    cmd = [*cmd_func(), f"--junitxml={xml_path}"]
    result = run_capped(cmd, stage=label, cwd=PROJECT_ROOT)
    exit_on_pytest_failure(result.returncode, label)

    skipped = 0
    if xml_path.exists():
        try:
            tree = ET.parse(xml_path)
            testsuite = tree.getroot()
            if testsuite.tag == "testsuites" and len(testsuite) > 0:
                testsuite = testsuite[0]
            skipped = int(testsuite.attrib.get("skipped", 0))
        except Exception:
            pass

    return skipped


def _stage_lock_check() -> None:
    """Stage 1: Verify uv.lock is in sync with pyproject.toml."""
    result = subprocess.run(["uv", "lock", "--check"], cwd=PROJECT_ROOT)
    if result.returncode != 0:
        sys.exit(result.returncode)


def _stage_dep_audit() -> None:
    """Stage 2: Security audit of dependencies via pip-audit.

    Hinweis: Wir ignorieren vorerst CVE-2026-4539 (pygments), da noch kein Fix
    verfügbar ist. Wir nutzen absichtlich kein `--ignore-vuln`, damit der Fehler
    weiterhin im Log angezeigt wird und wir an das Update erinnert werden!
    """
    result = subprocess.run(["uv", "run", "pip-audit"], cwd=PROJECT_ROOT)
    if result.returncode != 0:
        sys.exit(result.returncode)


def _stage_ruff() -> None:
    """Stage 3: Ruff lint."""
    result = subprocess.run(["uv", "run", "ruff", "check", "."], cwd=PROJECT_ROOT)
    if result.returncode != 0:
        sys.exit(result.returncode)


def _stage_ty() -> None:
    """Stage 4: ty over the workspace ([tool.ty] in pyproject.toml)."""
    result = subprocess.run(["uv", "run", "ty", "check"], cwd=PROJECT_ROOT)
    if result.returncode != 0:
        sys.exit(result.returncode)


def _stage_unit_tests() -> int:
    """Stage 5: Unit tests."""
    return _run_pytest_stage(cmd_unit, "Unit Tests")


def _stage_integration_tests() -> int:
    """Stage 6: Integration tests."""
    return _run_pytest_stage(cmd_integration, "Integration Tests")


def _stage_system_tests() -> int:
    """Stage 10: System lifecycle tests (real Podman, no hardware).

    Requires a running Podman socket and built images. Tests the full
    Controller lifecycle: seeding, device detection, reconciliation,
    container start/stop.
    """
    return _run_pytest_stage(cmd_system, "System Tests")


# The deploy playbooks ansible-lint checks, relative to the project root.
ANSIBLE_PLAYBOOKS: tuple[str, ...] = ("deploy/prototype/station.yml",)

# Where a lint tool may be installed although PATH does not name the
# directory: Homebrew's bin on the developer machines is missing from the PATH
# of a systemd unit, of cron and of `ssh host cmd`. Searched after PATH, and
# PATH itself stays as it is: with Brew in front of /usr/bin, Brew's python3
# would shadow the system's.
EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)


def _find_tool(name: str) -> str | None:
    """The tool's path: from PATH, else from a directory PATH may not name."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


# The Compose files the stage validates, with the profiles that switch on all their services.
COMPOSE_FILES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("compose.yml", ()),
    ("deploy/fleet/compose.yml", ("proxy",)),
)

# The image the Caddyfiles are validated with: the gateway's base and the fleet's
# proxy, which the gate builds from and CI pulls. The stage never pulls it.
CADDY_IMAGE = "docker.io/library/caddy:2-alpine"
# A bcrypt hash that stands in for the logins: the files are validated, never served.
_VALIDATION_HASH = "$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa"
# The Caddyfiles, each with the text that stands in for a line its operator fills in.
CADDYFILES: dict[str, dict[str, str]] = {
    # The gateway reads its login from the environment (_validate_caddyfile).
    "services/gateway/Caddyfile": {},
    # The fleet's template proxies public station paths only; no placeholders.
    "deploy/fleet/Caddyfile": {},
}


def _validate_caddyfile(relative: str, stand_ins: dict[str, str]) -> bool:
    """``caddy validate`` on a copy of the file, in the local Caddy image, without a network."""
    text = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
    for placeholder, value in stand_ins.items():
        if placeholder not in text:
            print(f"  ❌ {relative}: the placeholder {placeholder!r} is gone; update CADDYFILES")
            return False
        text = text.replace(placeholder, value)
    with tempfile.TemporaryDirectory(prefix="silvasonic-caddy-") as directory:
        (Path(directory) / "Caddyfile").write_text(text, encoding="utf-8")
        result = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "--security-opt=label=disable",
                f"--volume={directory}:/etc/caddy:ro",
                f"--env=SILVASONIC_GATEWAY_PASSWORD_HASH={_VALIDATION_HASH}",
                CADDY_IMAGE,
                "caddy",
                "validate",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        lines = [
            *(result.stdout or "").splitlines(),
            *(result.stderr or "").splitlines(),
        ]
        if not any(line.strip() for line in lines):
            print(f"  ❌ {relative} (exit {result.returncode}): no output")
        else:
            print(f"  ❌ {relative} (exit {result.returncode}):")
            for line in lines[-40:]:
                print(f"     {line}")
        return False
    return True


def _stage_containerfile_lint() -> StageNote | None:
    """Stage 3: hadolint, ansible-lint on the deploy playbook, Compose files, Caddyfiles.

    Without hadolint the Containerfiles go unchecked, without ansible-lint the
    playbook, without Podman or the local Caddy image the Caddyfiles: the
    stage says so (WARN) instead of passing.
    """
    failed = False
    missing: list[str] = []

    # ── Hadolint ──────────────────────────────────────────────────────────
    if not shutil.which("hadolint"):
        print("  ⚠️  hadolint not found — skipping Containerfile lint.")
        print("  Install: https://github.com/hadolint/hadolint#install")
        missing.append("hadolint")
    else:
        containerfiles = sorted(
            [
                *PROJECT_ROOT.glob("services/*/Containerfile"),
                *PROJECT_ROOT.glob("central/*/Containerfile"),
            ]
        )
        if not containerfiles:
            print("  No Containerfiles found.")
        else:
            for cf in containerfiles:
                print(f"  Linting {cf.relative_to(PROJECT_ROOT)} ...")
                result = subprocess.run(["hadolint", str(cf)], cwd=PROJECT_ROOT)
                if result.returncode != 0:
                    failed = True

    # ── ansible-lint ──────────────────────────────────────────────────────
    ansible_lint = _find_tool("ansible-lint")
    if ansible_lint is None:
        print("  ⚠️  ansible-lint not found — skipping the deploy playbook lint.")
        print("  Install: https://github.com/ansible/ansible-lint")
        missing.append("ansible-lint")
    else:
        for playbook in ANSIBLE_PLAYBOOKS:
            print(f"  Linting {playbook} ...")
            # --offline: nothing is fetched from Galaxy, the stage needs no network
            result = subprocess.run([ansible_lint, "--offline", playbook], cwd=PROJECT_ROOT)
            if result.returncode != 0:
                failed = True

    # ── Compose Validation ────────────────────────────────────────────────
    if not shutil.which("podman-compose"):
        print("  ⚠️  podman-compose not found — skipping Compose validation.")
        missing.append("podman-compose")
    else:
        for compose_file, profiles in COMPOSE_FILES:
            print(f"  Validating {compose_file} ...")
            switched_on = [arg for profile in profiles for arg in ("--profile", profile)]
            result = subprocess.run(
                ["podman-compose", "-f", compose_file, *switched_on, "config", "--quiet"],
                cwd=PROJECT_ROOT,
                # compose() exports the runtime directory before podman-compose
                # runs; unset, its mounts would read ":/run/silvasonic".
                env={RUNTIME_VAR: "/run/user/0/silvasonic", **os.environ},
            )
            if result.returncode != 0:
                failed = True

    # ── Caddyfiles ────────────────────────────────────────────────────────
    if not shutil.which("podman"):
        print("  ⚠️  podman not found — skipping the Caddyfile validation.")
        missing.append("podman")
    elif subprocess.run(["podman", "image", "exists", CADDY_IMAGE]).returncode != 0:
        print(f"  ⚠️  {CADDY_IMAGE} is not in the image store — skipping the Caddyfiles.")
        print(f"  Pull: podman pull {CADDY_IMAGE}")
        missing.append(CADDY_IMAGE.rsplit("/", 1)[-1])
    else:
        for caddyfile, stand_ins in CADDYFILES.items():
            print(f"  Validating {caddyfile} ...")
            if not _validate_caddyfile(caddyfile, stand_ins):
                failed = True

    if failed:
        sys.exit(1)
    return StageNote(f"{' and '.join(missing)} not found") if missing else None


WEB_DIR = PROJECT_ROOT / "web"
WEB_GATE_VAR = "SILVASONIC_WEB_GATE"


# The tracked files of web/ that `pnpm install` may write. The gate's own
# commands only read tracked files (lint, svelte-check, the --check scripts);
# Paraglide's output and .svelte-kit are ignored. Only these are compared: in
# a shared checkout another session may edit the rest of web/ meanwhile. The
# GitHub job `web` starts from a fresh checkout and checks all of web/.
WEB_MANIFESTS = ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml")


def _tracked_state(paths: list[Path]) -> str:
    """Git's view of these tracked files: changes and their content."""
    names = [str(path) for path in paths]
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=no", "--", *names],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    diff = subprocess.run(
        ["git", "diff", "--", *names],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return status + diff


def _stage_web_gate() -> StageNote | None:
    """Stage 7: The Station app's gate (ADR-0036): ``pnpm run gate`` in web/.

    Lint, design-token copy, generated API types against docs/api/openapi.yaml,
    svelte-check and the unit tests. Dependencies come from the lock file and,
    once in pnpm's store, without the network. Fails without pnpm or node, on
    a failing install or gate, and when the install changes web/'s manifests.
    ``SILVASONIC_WEB_GATE=skip`` skips it: WARN here, "runs in the web job"
    on GitHub.
    """
    if os.environ.get(WEB_GATE_VAR, "").strip().lower() == "skip":
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"  ↪️  {WEB_GATE_VAR}=skip: the web job runs this gate.")
            return StageNote("runs in the web job", elsewhere=True)
        print(f"  ⚠️  {WEB_GATE_VAR}=skip: the web gate did not run.")
        return StageNote(f"skipped by {WEB_GATE_VAR}=skip")

    missing = [tool for tool in ("pnpm", "node") if not shutil.which(tool)]
    if missing:
        print(
            f"  ❌ {' and '.join(missing)} not found: the web gate cannot run. "
            f"Put it on PATH, or set {WEB_GATE_VAR}=skip to skip it on purpose."
        )
        sys.exit(1)

    manifests = [WEB_DIR / name for name in WEB_MANIFESTS]
    before = _tracked_state(manifests)
    for cmd in (
        ["pnpm", "install", "--frozen-lockfile", "--prefer-offline"],
        ["pnpm", "run", "gate"],
    ):
        result = run_capped(cmd, stage="Web Gate", cwd=WEB_DIR)
        if result.returncode != 0:
            sys.exit(result.returncode)
    if _tracked_state(manifests) != before:
        print("  ❌ The web gate changed web/'s manifests (see git status -- web).")
        sys.exit(1)
    return None


def _stage_clear() -> None:
    """Stage 8: Clear caches and build artifacts."""
    import clear

    clear.main(dry_run=False)


def _stage_build(services: Sequence[str] | None = None) -> None:
    """Stage 9: Build container images, each labelled with this run's build ID.

    The system and smoke stages check the label, so that they never test an
    older build that happens to carry the same name. When ``services`` is
    provided (such as ``("fleet",)`` for a web-only change), only those images
    are built.
    """
    import build

    os.environ[build.BUILD_ID_VAR] = uuid.uuid4().hex
    if services is None:
        build.main()
    else:
        build.main(services)


def _stage_smoke_tests() -> int:
    """Stage 11: Smoke tests (native station services + built fleet server image)."""
    return _run_pytest_stage(cmd_smoke, "Smoke Tests")


def _stage_e2e_tests() -> None:
    """Stage 13: End-to-end browser tests (recorded specs + native API/Caddy stack)."""
    configure_podman_env()
    configure_blas_env()
    configure_test_tmpdir()
    result = run_capped(cmd_e2e(), stage="E2E Tests", cwd=PROJECT_ROOT)
    exit_on_pytest_failure(result.returncode, "E2E Tests")


# ── Main Pipeline ─────────────────────────────────────────────────────────────


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI flags for ``scripts/ci.py``."""
    parser = argparse.ArgumentParser(
        prog="ci.py",
        description="Run the Silvasonic CI pipeline (full, push, or rest; obeys TIERS_BASE).",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Ignore TIERS_BASE and run every stage of the selected mode.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "push", "rest"),
        default="all",
        help=(
            "Which slice of the pipeline to run: all (default), push (gate + push tiers), or rest."
        ),
    )
    parser.add_argument(
        "--base",
        default=None,
        help=f"Override ${tiers.TIERS_BASE_VAR} for path-based stage selection.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the CI pipeline with unified summary and optional ``TIERS_BASE`` filtering."""
    args = parse_args([] if argv is None else argv)
    ensure_initialized()
    configure_podman_env()

    cfg = tiers.load_tiers_config(PROJECT_ROOT)
    push_stage_names = _PUSH_GATE_STAGES | {
        _TIER_TO_STAGE[tier] for tier in cfg.push if tier in _TIER_TO_STAGE
    }

    selection: tiers.TierSelection | None = None
    build_services: tuple[str, ...] | None = None
    if not args.full:
        raw_base = args.base if args.base is not None else os.environ.get(tiers.TIERS_BASE_VAR, "")
        ref = os.environ.get("GITHUB_REF", "")
        if raw_base.strip():
            selection = tiers.resolve_change_tiers(
                base=raw_base,
                head="HEAD",
                ref=ref,
                config=cfg,
                cwd=PROJECT_ROOT,
            )
            print(f"  🎯 Tier selection ({raw_base.strip()[:12]}..HEAD): {selection.reason}")
            if tiers.needs_images(selection.tiers) and not tiers.needs_full_images(
                selection.tiers, all_selected=selection.all_selected
            ):
                import build

                build_services = (build.FLEET_SERVER,)

    build_stage: Callable[[], StageReturn] = (
        _stage_build if build_services is None else functools.partial(_stage_build, build_services)
    )

    all_stages: list[tuple[str, Callable[[], StageReturn]]] = [
        ("Lock-File Check", _stage_lock_check),
        ("Dep Audit", _stage_dep_audit),
        ("Containerfile Lint", _stage_containerfile_lint),
        ("Ruff Lint", _stage_ruff),
        ("Type-ignore Syntax", check_type_ignores),
        ("Test Tiers", check_test_tiers),
        ("Release Consistency", check_release_consistency),
        (
            "Workflow Audit",
            make_cmd_runner(venv_tool_cmd("zizmor", "--offline", "--quiet", ".github/")),
        ),
        ("ty", _stage_ty),
        ("Rust Static", check_rust_static),
        ("Web Gate", _stage_web_gate),
        ("Unit Tests", _stage_unit_tests),
        ("Rust Tests", run_rust_tests),
        ("Build Network Helper", build_network_helper_binary),
        ("Integration Tests", _stage_integration_tests),
        ("Clear", _stage_clear),
        ("Build Images", build_stage),
        ("Build Recorder", build_recorder_binary),
        ("System Tests", _stage_system_tests),
        ("Smoke Tests", _stage_smoke_tests),
        ("E2E Tests", _stage_e2e_tests),
    ]

    if args.mode == "push":
        mode_stages = [stage for stage in all_stages if stage[0] in push_stage_names]
    elif args.mode == "rest":
        mode_stages = [stage for stage in all_stages if stage[0] not in push_stage_names]
    else:
        mode_stages = all_stages

    skipped_reasons: dict[str, str] = {}
    if selection is not None:
        skipped_reasons = tiers.stage_skip_reasons(
            [name for name, _ in mode_stages],
            selection,
        )

    from pipeline import run_pipeline

    footer_msg = (
        f"  {Colors.WARNING}🎤 Hardware tests excluded from this pipeline.{Colors.ENDC}\n"
        f"  {Colors.WARNING}   Run manually with USB microphone connected:"
        f" {Colors.BOLD}just test-hw-all{Colors.ENDC}"
    )

    passed = run_pipeline(
        all_stages=mode_stages,
        non_critical_stages=NON_CRITICAL_STAGES,
        always_run_stages=ALWAYS_RUN_STAGES,
        skipped_by_default=SKIPPED_BY_DEFAULT,
        skipped_reasons=skipped_reasons,
        footer_msg=footer_msg,
    )

    if not passed:
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
