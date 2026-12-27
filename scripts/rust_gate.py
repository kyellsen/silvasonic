#!/usr/bin/env python3
"""Rust workspace static checks (fmt, clippy) and tests for the repository gate.

Shared by ``scripts/check.py``, ``scripts/ci.py``, ``scripts/test.py`` and the
``justfile`` recipes so the Rust recorder crate (``crates/silvasonic-recorder``)
is checked with the exact same commands locally and in CI.

Usage:
    python3 scripts/rust_gate.py static   # cargo fmt --check + cargo clippy
    python3 scripts/rust_gate.py test     # cargo test
    python3 scripts/rust_gate.py all      # static + test

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from common import print_error, print_header, print_step, print_success
from memory_cap import run_capped
from pipeline import StageNote

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUST_GATE_VAR = "SILVASONIC_RUST_GATE"

# Extra tool directories searched after PATH so non-login shells still locate
# rustup/cargo and Homebrew tools (e.g. flac CLI). Never prepended ahead of
# /usr/bin so Homebrew's python3 never shadows the system interpreter.
EXTRA_TOOL_DIRS: tuple[str, ...] = (
    str(Path.home() / ".cargo" / "bin"),
    "/home/linuxbrew/.linuxbrew/bin",
)

# Extra pkg-config directories appended after any user-configured PKG_CONFIG_PATH
# so native audio headers (libflac, libsoxr, alsa) installed via Homebrew resolve
# cleanly on Fedora/Aurora developer workstations while leaving Debian/Ubuntu CI
# system libraries first in priority.
EXTRA_PKG_CONFIG_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/lib/pkgconfig",)


def find_tool(name: str) -> str | None:
    """Locate ``name`` on PATH first, then in ``EXTRA_TOOL_DIRS``."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_TOOL_DIRS))


def _append_unique_paths(existing: str, candidates: tuple[str, ...]) -> str:
    """Append existing directories from ``candidates`` that are not yet in ``existing``."""
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    for directory in candidates:
        if directory not in parts and Path(directory).is_dir():
            parts.append(directory)
    return os.pathsep.join(parts)


def rust_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment for cargo/rustc and Rust integration tests."""
    env = dict(os.environ if base is None else base)
    path_val = _append_unique_paths(env.get("PATH", ""), EXTRA_TOOL_DIRS)
    if path_val:
        env["PATH"] = path_val
    pkg_config_val = _append_unique_paths(env.get("PKG_CONFIG_PATH", ""), EXTRA_PKG_CONFIG_DIRS)
    if pkg_config_val:
        env["PKG_CONFIG_PATH"] = pkg_config_val
    return env


def cmd_rust_fmt(cargo: str = "cargo") -> list[str]:
    """Build the ``cargo fmt --check`` command."""
    return [cargo, "fmt", "--check"]


def cmd_rust_clippy(cargo: str = "cargo") -> list[str]:
    """Build the ``cargo clippy`` command treating all warnings as errors."""
    return [cargo, "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"]


def cmd_rust_test(cargo: str = "cargo") -> list[str]:
    """Build the ``cargo test`` command for the Rust workspace."""
    return [cargo, "test", "--workspace"]


def cmd_rust_build_recorder(cargo: str = "cargo") -> list[str]:
    """Build the ``cargo build`` command for the native Recorder binary."""
    return [cargo, "build", "--bin", "silvasonic-recorder", "--locked"]


def cmd_rust_build_network_helper(cargo: str = "cargo") -> list[str]:
    """Build the ``cargo build`` command for the native network-helper binary."""
    return [cargo, "build", "--bin", "silvasonic-network-helper", "--locked"]


def _skip_note(label: str) -> StageNote | None:
    """Return a StageNote if Rust checks are delegated or skipped, else None.

    Locally ``SILVASONIC_RUST_GATE=skip`` skips with a warning. On GitHub
    Actions the dedicated ``rust`` job runs ``cargo fmt``, ``clippy``, and
    ``cargo test`` natively on x86_64 and arm64, so unset or ``skip`` inside
    another job (such as ``ci``) delegates to that job without editing it.
    """
    mode = os.environ.get(RUST_GATE_VAR, "").strip().lower()
    if mode == "skip":
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"  ↪️  {RUST_GATE_VAR}=skip: {label} runs in the rust job.")
            return StageNote("runs in the rust job", elsewhere=True)
        print(f"  ⚠️  {RUST_GATE_VAR}=skip: {label} did not run.")
        return StageNote(f"skipped by {RUST_GATE_VAR}=skip")
    if os.environ.get("GITHUB_ACTIONS") and not mode:
        print(f"  ↪️  GITHUB_ACTIONS: {label} runs in the rust job.")
        return StageNote("runs in the rust job", elsewhere=True)
    return None


def check_rust_static() -> StageNote | None:
    """Run ``cargo fmt --check`` and ``cargo clippy --workspace --all-targets -- -D warnings``."""
    note = _skip_note("Rust Static")
    if note is not None:
        return note

    cargo = find_tool("cargo")
    if cargo is None:
        print(
            f"  ❌ cargo not found: Rust static checks cannot run. "
            f"Put cargo on PATH, or set {RUST_GATE_VAR}=skip to skip it on purpose."
        )
        sys.exit(1)

    env = rust_env()
    for label, cmd in (
        ("Rust fmt", cmd_rust_fmt(cargo)),
        ("Rust clippy", cmd_rust_clippy(cargo)),
    ):
        print_step(f"{label}: {' '.join(cmd)}")
        result = run_capped(cmd, stage=label, cwd=PROJECT_ROOT, env=env)
        if result.returncode != 0:
            sys.exit(result.returncode)
    return None


def run_rust_tests() -> StageNote | None:
    """Run ``cargo test --workspace`` (requires ``cargo`` and the ``flac`` CLI)."""
    note = _skip_note("Rust Tests")
    if note is not None:
        return note

    missing = [tool for tool in ("cargo", "flac") if find_tool(tool) is None]
    if missing:
        print(
            f"  ❌ {' and '.join(missing)} not found: Rust tests cannot run. "
            f"Put it on PATH, or set {RUST_GATE_VAR}=skip to skip it on purpose."
        )
        sys.exit(1)

    cargo = find_tool("cargo")
    assert cargo is not None
    env = rust_env()
    cmd = cmd_rust_test(cargo)
    print_step(f"Rust Tests: {' '.join(cmd)}")
    result = run_capped(cmd, stage="Rust Tests", cwd=PROJECT_ROOT, env=env)
    if result.returncode != 0:
        sys.exit(result.returncode)
    return None


def build_recorder_binary() -> StageNote | None:
    """Build ``target/debug/silvasonic-recorder`` for System and Smoke tests.

    Never delegates to the GitHub ``rust`` job: the ``ci`` job runs System and
    Smoke tests directly against ``target/debug/silvasonic-recorder`` even when
    ``Rust Static`` and ``Rust Tests`` run in the parallel ``rust`` job.
    """
    cargo = find_tool("cargo")
    if cargo is None:
        print(
            "  ❌ cargo not found: native silvasonic-recorder binary cannot be built "
            "for System and Smoke tests. Put cargo on PATH."
        )
        sys.exit(1)

    env = rust_env()
    cmd = cmd_rust_build_recorder(cargo)
    print_step(f"Build Recorder: {' '.join(cmd)}")
    result = run_capped(cmd, stage="Build Recorder", cwd=PROJECT_ROOT, env=env)
    if result.returncode != 0:
        sys.exit(result.returncode)
    return None


def build_network_helper_binary() -> StageNote | None:
    """Build ``target/debug/silvasonic-network-helper`` for Integration tests.

    Never delegates to the GitHub ``rust`` job: the ``ci`` job runs Integration
    tests directly against ``target/debug/silvasonic-network-helper`` even when
    ``Rust Static`` and ``Rust Tests`` run in the parallel ``rust`` job.
    """
    cargo = find_tool("cargo")
    if cargo is None:
        print(
            "  ❌ cargo not found: native silvasonic-network-helper binary cannot be built "
            "for Integration tests. Put cargo on PATH."
        )
        sys.exit(1)

    env = rust_env()
    cmd = cmd_rust_build_network_helper(cargo)
    print_step(f"Build Network Helper: {' '.join(cmd)}")
    result = run_capped(cmd, stage="Build Network Helper", cwd=PROJECT_ROOT, env=env)
    if result.returncode != 0:
        sys.exit(result.returncode)
    return None


def main() -> None:
    """CLI entry point for ``just check-rust`` and ``just test-rust``."""
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    if mode == "static":
        print_header("Rust Static Checks (fmt + clippy)")
        check_rust_static()
        print_success("Rust static checks passed.")
    elif mode == "test":
        print_header("Rust Workspace Tests")
        run_rust_tests()
        print_success("Rust tests passed.")
    elif mode == "build":
        print_header("Build Native Rust Binaries")
        build_recorder_binary()
        build_network_helper_binary()
        print_success("Native Rust binaries built.")
    elif mode == "build-network-helper":
        print_header("Build Native Network Helper Binary")
        build_network_helper_binary()
        print_success("Native Network Helper binary built.")
    elif mode == "all":
        print_header("Rust Static Checks + Tests")
        check_rust_static()
        run_rust_tests()
        print_success("Rust static checks and tests passed.")
    else:
        print_error(
            "Usage: python3 scripts/rust_gate.py <static|test|build|build-network-helper|all>"
        )
        sys.exit(2)


if __name__ == "__main__":
    main()
