#!/usr/bin/env python3
"""Centralized test runner for all pytest-based test suites.

Single source of truth for pytest commands — used by both the justfile
targets (just test-unit, just test-int, …) and the CI pipeline scripts
(check.py, ci.py).

Usage:
    python3 scripts/test.py unit          # fast mocked tests
    python3 scripts/test.py rust          # Rust workspace tests (cargo test)
    python3 scripts/test.py integration   # testcontainers DB tests
    python3 scripts/test.py system        # full-stack lifecycle (Podman, no HW)
    python3 scripts/test.py system_hw     # hardware system tests (USB mic)
    python3 scripts/test.py smoke         # native station + fleet server smoke tests
    python3 scripts/test.py e2e           # Playwright browser tests
    python3 scripts/test.py box           # station-in-a-box (Debian 13 + systemd)
    python3 scripts/test.py vm               # station VM (Debian 13 under QEMU)
    python3 scripts/test.py vm-slots         # real-image A/B slot rehearsal (parallel, KVM)
    python3 scripts/test.py vm-slots-faults  # slot fault rehearsal (cases 4, 5, 6, 10, 11)
    python3 scripts/test.py all              # all non-HW tests (unit+rust+int+system+smoke+e2e)
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, MutableMapping
from pathlib import Path

from common import (
    Colors,
    configure_podman_env,
    configure_test_tmpdir,
    discover_cov_args,
    ensure_initialized,
    print_error,
    print_header,
    print_success,
)
from memory_cap import end_process_group, memory_max, run_capped
from rust_gate import (
    build_network_helper_binary,
    run_rust_tests,
)
from rust_gate import (
    find_tool as find_rust_tool,
)

# ── Project root = parent of scripts/ ─────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Per-suite parallel workers (0 = sequential).
# Override via SILVASONIC_{UNIT,INTEGRATION,SYSTEM}_WORKERS env vars.
UNIT_WORKERS = int(os.environ.get("SILVASONIC_UNIT_WORKERS", "10"))
INTEGRATION_WORKERS = int(os.environ.get("SILVASONIC_INTEGRATION_WORKERS", "6"))
# System tests: 6 is the sweet-spot.  At 8+ workers the rootless Podman
# socket becomes a bottleneck (60s read timeouts on the API).
SYSTEM_WORKERS = int(os.environ.get("SILVASONIC_SYSTEM_WORKERS", "6"))
# Station-in-a-box: 4 parallel systemd containers fit a 4-core runner (R7).
BOX_WORKERS = int(os.environ.get("SILVASONIC_BOX_WORKERS", "4"))
# Station VM: sequential by default so ten-boot timing and QEMU RAM stay clean.
VM_WORKERS = int(os.environ.get("SILVASONIC_VM_WORKERS", "1"))
# Upper bound for `station_box prepare` (box image + Stage 2 bundle + derived variants, L3).
BOX_PREPARE_TIMEOUT_S = float(os.environ.get("SILVASONIC_BOX_PREPARE_TIMEOUT_S", "2400"))

# Pin native linear-algebra thread pools to 1 thread per xdist worker when unset.
BLAS_ENV_DEFAULTS: dict[str, str] = {
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
}


def tier_dirs(tier: str, root: Path | None = None) -> list[str]:
    """Return the explicit test directories holding ``tier`` tests, relative to ``root``.

    ``scripts/tier_scan.py`` enforces a 1:1 mapping between each test's tier
    marker and its directory (``tests/<tier>``, ``packages/*/tests/<tier>``,
    ``services/*/tests/<tier>``, ``central/*/tests/<tier>``), so passing these
    paths avoids collecting and deselecting every other tier.
    """
    base = PROJECT_ROOT if root is None else root
    candidates: list[Path] = [
        base / "tests" / tier,
        *sorted((base / "packages").glob(f"*/tests/{tier}")),
        *sorted((base / "services").glob(f"*/tests/{tier}")),
        *sorted((base / "central").glob(f"*/tests/{tier}")),
    ]
    return [path.relative_to(base).as_posix() for path in candidates if path.is_dir()]


def configure_blas_env(env: MutableMapping[str, str] | None = None) -> None:
    """Pin OpenBLAS and OpenMP thread pools to 1 thread per worker when unset.

    Under pytest-xdist, unpinned BLAS spawns one thread per host core inside
    every worker, oversubscribing CPU on NumPy/SciPy unit tests.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    for key, value in BLAS_ENV_DEFAULTS.items():
        if not target.get(key):
            target[key] = value


def _cov_flags(cov: bool) -> list[str]:
    """Return pytest coverage flags when ``cov`` is enabled, else disable pytest-cov."""
    if cov:
        return [*discover_cov_args(), "--cov-report=term-missing"]
    return ["-p", "no:cov"]


def _pytest(
    marker: str,
    cmd: list[str],
    *,
    extra_env: Mapping[str, str] | None = None,
    memory_limit: str | None = None,
) -> int:
    """Run pytest with the given command and return the exit code."""
    configure_podman_env()
    configure_blas_env()
    configure_test_tmpdir()
    print_header(f"Running tests: {marker}")
    merged_env = {**os.environ, **extra_env} if extra_env else None
    if memory_limit is not None:
        result = run_capped(
            cmd,
            stage=marker,
            cwd=PROJECT_ROOT,
            env=merged_env,
            memory_limit=memory_limit,
        )
    elif merged_env is not None:
        result = run_capped(cmd, stage=marker, cwd=PROJECT_ROOT, env=merged_env)
    else:
        result = run_capped(cmd, stage=marker, cwd=PROJECT_ROOT)
    if result.returncode == 0:
        print_success(f"{marker} tests passed.")
    else:
        print_error(f"{marker} tests FAILED (exit {result.returncode}).")
    return result.returncode


def cmd_unit(*, cov: bool = False) -> list[str]:
    """Build the pytest command for unit tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("unit"),
        "-m",
        "unit",
        "-n",
        str(UNIT_WORKERS),
        "--dist",
        "loadfile",
        "--no-loadscope-reorder",
        "--tb=short",
        "-q",
        "-rs",
        *_cov_flags(cov),
    ]


def cmd_integration(*, cov: bool = False) -> list[str]:
    """Build the pytest command for integration tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("integration"),
        "-m",
        "integration",
        "-n",
        str(INTEGRATION_WORKERS),
        "--tb=short",
        "-q",
        "-rs",
        *_cov_flags(cov),
    ]


def cmd_smoke() -> list[str]:
    """Build the pytest command for smoke tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("smoke"),
        "-m",
        "smoke",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_system() -> list[str]:
    """Build the pytest command for system lifecycle tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("system"),
        "-m",
        "system",
        "-n",
        str(SYSTEM_WORKERS),
        "--dist",
        "loadscope",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_system_hw_auto() -> list[str]:
    """Build the pytest command for automated hardware system tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("system"),
        "-m",
        "system_hw_auto",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_system_hw_manual() -> list[str]:
    """Build the pytest command for interactive hardware system tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("system"),
        "-m",
        "system_hw_manual",
        "-s",  # Disable capture — interactive input() in hot-plug tests
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_system_hw_all() -> list[str]:
    """Build the pytest command for all hardware system tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("system"),
        "-m",
        "system_hw_auto or system_hw_manual",
        "-s",  # Disable capture — interactive input() in hot-plug tests
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_e2e() -> list[str]:
    """Build the pytest command for E2E tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("e2e"),
        "-m",
        "e2e",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_box() -> list[str]:
    """Build the pytest command for station-in-a-box system tests."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("box"),
        "-m",
        "box",
        "-n",
        str(BOX_WORKERS),
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=600",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_vm() -> list[str]:
    """Build the pytest command for station VM tests (offline; run `just build-vm` first)."""
    cmd = [
        "uv",
        "run",
        "--offline",
        "--no-sync",
        "pytest",
        *tier_dirs("vm"),
        "--ignore=tests/vm/test_slot_rehearsal.py",
        "--ignore=tests/vm/test_slot_first_boot.py",
        "--ignore=tests/vm/test_provision_write_vm.py",
        "--ignore=tests/vm/test_network_helper_vm.py",
        "--ignore=tests/vm/test_pull_update_vm.py",
        "--ignore=tests/vm/test_slot_rehearsal_faults.py",
        # Needs a signed slot bundle and a half-converted disk nobody builds here.
        "--ignore=tests/vm/test_convert_steps_6_to_11.py",
        "-m",
        "vm",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=1200",
        "--durations=10",
        "--tb=short",
        "-v",
    ]
    if VM_WORKERS > 1:
        cmd.extend(["-n", str(VM_WORKERS)])
    return cmd


#: Default systemd MemoryMax for ``vm-slots`` (4 x 2 GiB guests + QEMU/worker headroom, LV2).
VM_SLOTS_DEFAULT_MEMORY_MAX = "12G"


def _parse_memory_limit_mib(raw: str) -> int | None:
    """Parse a systemd MemoryMax string (e.g. ``8G``, ``12G``, ``4096M``) into MiB."""
    token = raw.strip()
    if not token or token.lower() == "infinity":
        return None
    suffix = token[-1:].upper()
    multipliers = {"K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024.0}
    try:
        if suffix in multipliers:
            return int(float(token[:-1].strip()) * multipliers[suffix])
        return int(float(token) / (1024 * 1024))
    except ValueError:
        return None


def _vm_slot_workers() -> int:
    """Compute parallel workers for slot rehearsal (2 GiB/guest, <=4 guests, bounded by cap)."""
    raw = os.environ.get("SILVASONIC_VM_SLOT_WORKERS", "").strip()
    if raw:
        try:
            return max(1, min(4, int(raw)))
        except ValueError:
            return 1
    avail_kib = 4 * 1024 * 1024
    try:
        vals: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                vals[parts[0].rstrip(":")] = int(parts[1])
        avail_kib = vals.get("MemAvailable") or vals.get("MemTotal") or avail_kib
    except OSError:
        pass
    usable_mib = max(0, (avail_kib // 1024) - 2048)
    by_host = usable_mib // 2048

    cap_str = memory_max(default=VM_SLOTS_DEFAULT_MEMORY_MAX)
    cap_mib = _parse_memory_limit_mib(cap_str)
    if cap_mib is not None:
        # Budget 2048 MiB guest + 512 MiB QEMU/xdist overhead per guest + 1536 MiB controller.
        by_cap = max(1, (cap_mib - 1536) // 2560)
        return max(1, min(4, by_host, by_cap))
    return max(1, min(4, by_host))


def cmd_vm_slots() -> list[str]:
    """Build pytest command for real-image A/B slot rehearsal (offline, parallel <= 4)."""
    workers = _vm_slot_workers()
    cmd = [
        "uv",
        "run",
        "--offline",
        "--no-sync",
        "pytest",
        "tests/vm/test_slot_rehearsal.py",
        "tests/vm/test_slot_first_boot.py",
        "tests/vm/test_provision_write_vm.py",
        "tests/vm/test_network_helper_vm.py",
        "tests/vm/test_pull_update_vm.py",
        "-m",
        "vm",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=600",
        "--durations=10",
        "--tb=short",
        "-v",
    ]
    if workers > 1:
        cmd.extend(["-n", str(workers)])
    return cmd


def cmd_vm_slots_faults() -> list[str]:
    """Build pytest command for A/B slot fault rehearsal (cases 4, 5, 6, 10, 11; offline)."""
    workers = _vm_slot_workers()
    cmd = [
        "uv",
        "run",
        "--offline",
        "--no-sync",
        "pytest",
        "tests/vm/test_slot_rehearsal_faults.py",
        "-m",
        "vm",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=1500",
        "--durations=10",
        "--tb=short",
        "-rfEP",
        "-v",
    ]
    if workers > 1:
        cmd.extend(["-n", str(workers)])
    return cmd


def cmd_test(*, cov: bool = False) -> list[str]:
    """Build the pytest command for quick dev tests (unit + integration)."""
    return [
        "uv",
        "run",
        "pytest",
        *tier_dirs("unit"),
        *tier_dirs("integration"),
        "-m",
        "unit or integration",
        "-n",
        str(INTEGRATION_WORKERS),
        "--tb=short",
        "-q",
        "-rs",
        *_cov_flags(cov),
    ]


def cmd_all() -> list[str]:
    """Build the pytest command for all tests (excl. system_hw)."""
    return [
        "uv",
        "run",
        "pytest",
        "-m",
        "unit or integration or system or smoke or e2e",
        "-n",
        str(SYSTEM_WORKERS),
        "--dist",
        "loadscope",
        "-p",
        "no:cov",
        "--override-ini",
        'addopts="--import-mode=importlib"',
        "--override-ini",
        "timeout=120",
        "--durations=10",
        "--tb=short",
        "-v",
    ]


def cmd_cov_all() -> list[str]:
    """Build the pytest command for combined coverage (unit+int+system+smoke+e2e)."""
    return [
        "uv",
        "run",
        "pytest",
        "-m",
        "unit or integration or system or smoke or e2e",
        "-n",
        str(SYSTEM_WORKERS),
        "--dist",
        "loadscope",
        "--tb=short",
        "-q",
        "-rs",
        *discover_cov_args(),
        "--cov-report=term-missing",
    ]


# ── Public API for check.py / ci.py ──────────────────────────────────


def run_unit(*, cov: bool = False) -> int:
    """Run unit tests. Returns exit code."""
    return _pytest("Unit", cmd_unit(cov=cov))


def build_network_helper_for_tests() -> int:
    """Build ``silvasonic-network-helper`` before integration runs when cargo is available.

    Fails if ``SILVASONIC_REQUIRE_NATIVE_TOOLS=1`` or ``CI=true`` and cargo is
    absent, or if the build itself fails. Without cargo on a local machine,
    returns 0 so the integration suite's Rust parameter skips with a clear hint.
    """
    ci_required = (
        os.environ.get("SILVASONIC_REQUIRE_NATIVE_TOOLS", "").strip().lower()
        in ("1", "true", "yes")
        or os.environ.get("CI", "").strip().lower() == "true"
    )
    if find_rust_tool("cargo") is None and not ci_required:
        return 0
    try:
        build_network_helper_binary()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    return 0


def run_integration(*, cov: bool = False) -> int:
    """Build native network-helper (when cargo is available) and run integration tests."""
    build_rc = build_network_helper_for_tests()
    if build_rc != 0:
        return build_rc
    return _pytest("Integration", cmd_integration(cov=cov))


def run_smoke() -> int:
    """Run smoke tests. Returns exit code."""
    return _pytest("Smoke", cmd_smoke())


def run_system() -> int:
    """Run system lifecycle tests. Returns exit code."""
    return _pytest("System", cmd_system())


_RECORDER_PATH_MODULE = (
    PROJECT_ROOT
    / "packages"
    / "test-utils"
    / "src"
    / "silvasonic"
    / "test_utils"
    / "_recorder_path.py"
)


def _find_recorder_binary() -> Path | None:
    """Locate the native Recorder binary via ``find_recorder_binary()``.

    Uses ``silvasonic.test_utils.recorder_binary.find_recorder_binary`` when
    the workspace virtualenv is active, and loads the stdlib-only
    ``_recorder_path.py`` module directly when invoked under system
    ``BOOTSTRAP_PYTHON`` so preflight and tests always share one search order.
    """
    try:
        from silvasonic.test_utils.recorder_binary import find_recorder_binary
    except ImportError:
        spec = importlib.util.spec_from_file_location(
            "_silvasonic_recorder_path", _RECORDER_PATH_MODULE
        )
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        finder: Callable[..., Path | None] = module.find_recorder_binary
        return finder(repo_root=PROJECT_ROOT)
    return find_recorder_binary(repo_root=PROJECT_ROOT)


def _preflight_hw() -> None:
    """Print a pre-flight diagnostic banner for hardware tests."""
    sep = "═" * 58
    thin = "─" * 58
    h = f"{Colors.BOLD}{Colors.HEADER}"
    e = Colors.ENDC
    ok = f"{Colors.OKGREEN}✅{e}"
    fail = f"{Colors.FAIL}❌{e}"

    print(f"\n{h}\n{sep}")
    print("  🎤  Hardware Test Pre-Flight Check (UltraMic 384K)")
    print(f"{sep}{e}")

    # 1. USB-Audio device
    usb_found = False
    usb_detail = "NOT FOUND"
    cards_path = Path("/proc/asound/cards")
    try:
        text = cards_path.read_text()
        if "USB-Audio" in text:
            usb_found = True
            # Extract name from the card line
            for line in text.splitlines():
                if "USB-Audio" in line:
                    usb_detail = line.split("- ", 1)[-1].strip()
                    break
    except (FileNotFoundError, PermissionError):
        pass

    icon = ok if usb_found else fail
    print(f"  {icon}  USB-Audio device .... {usb_detail}")

    # 2. Podman socket — use `podman info` instead of Path.exists() because
    #    systemd socket-activated files are not visible via stat().
    try:
        socket_ok = (
            subprocess.run(
                ["podman", "info", "--format", "{{.Host.RemoteSocket.Path}}"],
                capture_output=True,
                timeout=5,
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        socket_ok = False
    socket_detail = "podman info OK" if socket_ok else "unreachable"
    icon = ok if socket_ok else fail
    print(f"  {icon}  Podman socket ...... {socket_detail}")

    # 3. Native Recorder binary (ADR-0042 / ADR-0051) — exact same finder the tests use
    recorder_bin = _find_recorder_binary()
    binary_ok = recorder_bin is not None
    binary_detail = str(recorder_bin) if recorder_bin is not None else "NOT FOUND"
    icon = ok if binary_ok else fail
    print(f"  {icon}  Recorder binary .... {binary_detail}")

    # 4. Check for conflicting background services
    conflict_ok = True
    conflict_detail = "no background services"
    try:
        import json

        cs = subprocess.run(
            [
                "podman",
                "ps",
                "--filter",
                "name=silvasonic-controller",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        running = []
        if cs.returncode == 0 and cs.stdout.strip():
            containers = json.loads(cs.stdout)
            for c in containers:
                labels = c.get("Labels") or {}
                owner = labels.get("io.silvasonic.owner", "")
                if owner.startswith("controller-test-"):
                    continue  # Ignore test-owned containers

                # Also ignore containers attached to test networks
                networks = c.get("Networks") or []
                is_test_network = any(
                    net.startswith("silvasonic-test-") or net.startswith("silvasonic-hw-test-")
                    for net in networks
                )
                if is_test_network:
                    continue

                names = c.get("Names") or [""]
                running.append(names[0])

        if running:
            conflict_ok = False
            conflict_detail = "conflict: " + ", ".join(running)
            icon = fail
        else:
            icon = ok
    except Exception:
        icon = fail
        conflict_ok = False
        conflict_detail = "podman ps failed"

    print(f"  {icon}  Background services  {conflict_detail}")

    print(f"  {thin}")

    if usb_found and socket_ok and binary_ok and conflict_ok:
        print(
            f"  {Colors.OKGREEN}{Colors.BOLD}"
            f"✅ All prerequisites met — running full test suite."
            f"{e}",
        )
    else:
        hints: list[str] = []
        if not usb_found:
            hints.append(
                "  → Connect UltraMic 384K (VID:0869 PID:0389)\n"
                "  → Verify: cat /proc/asound/cards | grep USB-Audio",
            )
        if not socket_ok:
            hints.append(
                "  → Start Podman: systemctl --user start podman.socket",
            )
        if not binary_ok:
            hints.append("  → Build native Recorder: cargo build -p silvasonic-recorder")
        if not conflict_ok:
            hints.append(
                "  → Stop background services: just stop\n"
                "  → ALSA hardware requires exclusive access to avoid 'Device or resource busy'."
            )

        print(
            f"  {Colors.WARNING}{Colors.BOLD}"
            f"⚠️  Prerequisites missing or blocked — cannot run hardware tests."
            f"{e}",
        )
        for hint in hints:
            print(hint)

    print(f"{h}{sep}{e}\n")
    if not conflict_ok:
        sys.exit(1)


def run_system_hw_auto() -> int:
    """Run automated hardware system tests. Returns exit code."""
    _preflight_hw()
    return _pytest("System-HW (Auto)", cmd_system_hw_auto())


def run_system_hw_manual() -> int:
    """Run interactive hardware system tests. Returns exit code."""
    _preflight_hw()
    return _pytest("System-HW (Manual)", cmd_system_hw_manual())


def run_system_hw_all() -> int:
    """Run all hardware system tests. Returns exit code."""
    _preflight_hw()
    return _pytest("System-HW (All)", cmd_system_hw_all())


def run_e2e() -> int:
    """Run E2E tests. Returns exit code."""
    return _pytest("E2E", cmd_e2e())


def _prepare_box(
    *,
    timeout_s: float | None = None,
    cmd: list[str] | None = None,
) -> tuple[int, dict[str, str]]:
    """Build or reuse the host-arch box image and Stage 2 bundle before pytest starts (D3, L3).

    Runs in a new session so a timeout or interrupt terminates the entire
    process group (including any child ``pnpm`` or ``podman`` process holding
    ``.build.lock``).
    """
    configure_podman_env()
    print_header("Preparing station-in-a-box image and Stage 2 bundle")
    argv = cmd or [
        "uv",
        "run",
        "--no-progress",
        "python",
        "-m",
        "silvasonic.test_utils.station_box",
        "prepare",
    ]
    bound = BOX_PREPARE_TIMEOUT_S if timeout_s is None else timeout_s
    proc = subprocess.Popen(
        argv,
        cwd=PROJECT_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=bound)
    except subprocess.TimeoutExpired:
        end_process_group(proc.pid, grace_s=1.0, reap=proc.poll)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=2.0)
        print_error(f"Station-in-a-box preparation timed out after {bound:g}s.")
        return 1, {}
    except BaseException:
        end_process_group(proc.pid, grace_s=1.0, reap=proc.poll)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=2.0)
        raise

    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n", file=sys.stderr)
    if proc.returncode != 0:
        if stdout.strip():
            print(stdout.strip(), file=sys.stderr)
        print_error(f"Station-in-a-box preparation FAILED (exit {proc.returncode}).")
        return proc.returncode, {}

    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        print_error("Station-in-a-box preparation produced no JSON output.")
        return 1, {}
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        print_error(f"Station-in-a-box preparation returned invalid JSON: {exc}")
        return 1, {}

    box_image = str(payload.get("box_image", "")).strip()
    bundle_path = str(payload.get("bundle_path", "")).strip()
    derived_manifest = str(payload.get("derived_manifest", "")).strip()
    if not box_image or not bundle_path or not derived_manifest:
        print_error(f"Station-in-a-box preparation returned incomplete payload: {payload!r}")
        return 1, {}

    print_success(f"Box image ready: {box_image}")
    print_success(f"Stage 2 bundle ready: {bundle_path}")
    print_success(f"Derived bundles manifest ready: {derived_manifest}")
    return 0, {
        "SILVASONIC_BOX_IMAGE": box_image,
        "SILVASONIC_BOX_BUNDLE": bundle_path,
        "SILVASONIC_BOX_DERIVED_MANIFEST": derived_manifest,
    }


def run_box() -> int:
    """Prepare images and bundle once outside pytest timeouts, then run box tests (D3)."""
    rc, prepared_env = _prepare_box()
    if rc != 0:
        return rc
    return _pytest("Box", cmd_box(), extra_env=prepared_env)


def run_vm() -> int:
    """Run station VM tests offline against images prepared by ``just build-vm`` (R1)."""
    return _pytest("VM", cmd_vm())


def run_vm_slots() -> int:
    """Run real-image A/B slot rehearsal offline against images from ``just build-vm-slots``."""
    raw_budget = os.environ.get("SILVASONIC_VM_SLOT_MAX_TOTAL_S", "900").strip()
    try:
        max_total_s = float(raw_budget) if raw_budget else 900.0
    except ValueError:
        max_total_s = 900.0
    start = time.monotonic()
    rc = _pytest(
        "VM-Slots",
        cmd_vm_slots(),
        memory_limit=memory_max(default=VM_SLOTS_DEFAULT_MEMORY_MAX),
    )
    elapsed = time.monotonic() - start
    if rc == 0 and max_total_s > 0 and elapsed > max_total_s:
        print_error(
            f"VM-Slots took {elapsed:.1f}s, exceeding the R9 wall-clock budget of "
            f"{max_total_s:.0f}s (set SILVASONIC_VM_SLOT_MAX_TOTAL_S=0 to disable for TCG)."
        )
        return 1
    return rc


def run_vm_slots_faults() -> int:
    """Run real-image A/B slot fault rehearsal (cases 4, 5, 6, 10, 11) under 30-min budget."""
    raw_budget = os.environ.get("SILVASONIC_VM_SLOT_FAULTS_MAX_TOTAL_S", "1800").strip()
    try:
        max_total_s = float(raw_budget) if raw_budget else 1800.0
    except ValueError:
        max_total_s = 1800.0
    start = time.monotonic()
    rc = _pytest(
        "VM-Slots-Faults",
        cmd_vm_slots_faults(),
        memory_limit=memory_max(default=VM_SLOTS_DEFAULT_MEMORY_MAX),
    )
    elapsed = time.monotonic() - start
    if rc == 0 and max_total_s > 0 and elapsed > max_total_s:
        print_error(
            f"VM-Slots-Faults took {elapsed:.1f}s, exceeding the R7 wall-clock budget of "
            f"{max_total_s:.0f}s (set SILVASONIC_VM_SLOT_FAULTS_MAX_TOTAL_S=0 to disable for TCG)."
        )
        return 1
    return rc


def run_rust() -> int:
    """Run Rust workspace tests (``cargo test``). Returns exit code."""
    print_header("Running tests: Rust")
    try:
        run_rust_tests()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        print_error(f"Rust tests FAILED (exit {code}).")
        return code
    print_success("Rust tests passed.")
    return 0


def run_test(*, cov: bool = False) -> int:
    """Run quick dev tests (unit + integration + Rust), honouring ``TIERS_BASE``."""
    import tiers

    raw_base = os.environ.get(tiers.TIERS_BASE_VAR, "").strip()
    if not raw_base:
        build_rc = build_network_helper_for_tests()
        if build_rc != 0:
            return build_rc
        py_code = _pytest("Test", cmd_test(cov=cov))
        rust_code = run_rust()
        return py_code if py_code != 0 else rust_code

    selection = tiers.resolve_change_tiers(
        base=raw_base,
        head="HEAD",
        ref=os.environ.get("GITHUB_REF", ""),
        cwd=PROJECT_ROOT,
    )
    print(f"  🎯 Tier selection ({raw_base[:12]}..HEAD): {selection.reason}")

    need_unit = selection.all_selected or "unit" in selection.tiers
    need_int = selection.all_selected or "integration" in selection.tiers
    need_rust = selection.all_selected or "rust" in selection.tiers

    exit_code = 0
    if need_int:
        build_rc = build_network_helper_for_tests()
        if build_rc != 0:
            return build_rc
    if need_unit and need_int:
        exit_code = _pytest("Test", cmd_test(cov=cov))
    else:
        if need_unit:
            exit_code = _pytest("Unit", cmd_unit(cov=cov))
        else:
            print(f"  ⏭️  Unit Tests — skipped ({tiers.SKIP_REASON_NO_PATH})")

        if need_int:
            int_code = _pytest("Integration", cmd_integration(cov=cov))
            if exit_code == 0:
                exit_code = int_code
        else:
            print(f"  ⏭️  Integration Tests — skipped ({tiers.SKIP_REASON_NO_PATH})")

    if need_rust:
        rust_code = run_rust()
        if exit_code == 0:
            exit_code = rust_code
    else:
        print(f"  ⏭️  Rust Tests — skipped ({tiers.SKIP_REASON_NO_PATH})")

    return exit_code


def run_all(*, cov: bool = False) -> int:
    """Run all non-HW tests (unit+int+system+smoke+e2e+Rust)."""
    build_rc = build_network_helper_for_tests()
    if build_rc != 0:
        return build_rc
    py_code = run_cov_all() if cov else _pytest("All", cmd_all())
    rust_code = run_rust()
    return py_code if py_code != 0 else rust_code


def run_cov_all() -> int:
    """Run combined coverage tests. Returns exit code."""
    build_rc = build_network_helper_for_tests()
    if build_rc != 0:
        return build_rc
    return _pytest("Cov-All", cmd_cov_all())


# ── CLI entry point ───────────────────────────────────────────────────────────

SUITES: dict[str, Callable[[], int]] = {
    "unit": run_unit,
    "rust": run_rust,
    "integration": run_integration,
    "int": run_integration,
    "system": run_system,
    "system_hw_auto": run_system_hw_auto,
    "system_hw_manual": run_system_hw_manual,
    "system_hw_all": run_system_hw_all,
    "smoke": run_smoke,
    "e2e": run_e2e,
    "box": run_box,
    "vm": run_vm,
    "vm-slots": run_vm_slots,
    "vm-slots-faults": run_vm_slots_faults,
    "test": run_test,
    "all": run_all,
    "cov-all": run_cov_all,
}

_COV_SUITES: dict[str, Callable[..., int]] = {
    "unit": run_unit,
    "integration": run_integration,
    "int": run_integration,
    "test": run_test,
    "all": run_all,
}


def main() -> None:
    """Run a test suite by name from CLI arguments."""
    args = sys.argv[1:]
    cov = "--cov" in args
    positional = [arg for arg in args if arg != "--cov"]

    if len(positional) != 1 or positional[0] not in SUITES:
        valid = ", ".join(SUITES.keys())
        print_error(f"Usage: python3 scripts/test.py <{valid}> [--cov]")
        sys.exit(2)

    suite = positional[0]
    if cov and suite not in _COV_SUITES:
        supported = ", ".join(_COV_SUITES.keys())
        print_error(f"--cov is not supported for '{suite}' (supported: {supported})")
        sys.exit(2)

    # Box and VM tests run inside isolated Debian 13 guests and must not trigger
    # scripts/setup.py implicitly (D5: avoids printing generated .env credentials
    # or creating ~/workspaces inside a fresh clone).
    if suite not in ("box", "vm", "vm-slots", "vm-slots-faults"):
        ensure_initialized()
    configure_podman_env()
    configure_blas_env()

    exit_code = _COV_SUITES[suite](cov=cov) if suite in _COV_SUITES else SUITES[suite]()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
