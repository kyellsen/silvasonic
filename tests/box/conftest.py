"""Pytest fixtures for the station-in-a-box tier (``tests/box/``, ``@pytest.mark.box``)."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    BoxError,
    DerivedBundleSet,
    StationBox,
    find_box_image,
    find_derived_bundles,
    find_stage2_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Alias preserved for test type annotations in ``tests/box/test_station_box.py``.
BoxBundles = DerivedBundleSet


def _podman_available() -> tuple[bool, str]:
    podman = shutil.which("podman")
    if podman is None:
        return False, "podman executable not found on PATH"
    try:
        proc = subprocess.run(
            [podman, "info", "--format", "{{.Version.Version}}"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"podman info failed: {exc}"
    if proc.returncode != 0:
        return False, f"podman info exited {proc.returncode}: {proc.stderr.strip()}"
    return True, proc.stdout.strip()


@pytest.hookimpl(tryfirst=True, wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Record per-phase test outcomes on ``item`` so teardown dumps box journals on failure."""
    _ = call
    rep = yield
    setattr(item, f"_box_rep_{rep.when}", rep)
    return rep


@pytest.fixture(scope="session")
def box_image() -> str:
    """Locate the pre-built host-arch Debian 13 + systemd + Caddy box image (D1, D3).

    Never builds or pulls inside pytest (``just test-box`` runs preparation
    outside test timeouts). Fails loudly when Podman is unavailable or the
    image is missing/wrong-arch so the dedicated ``station-box.yml`` gate can
    never turn green having run nothing (M2, D3).
    """
    ok, detail = _podman_available()
    if not ok:
        pytest.fail(f"station-in-a-box requires rootless Podman: {detail}")
    try:
        return find_box_image()
    except BoxError as exc:
        pytest.fail(str(exc))


@pytest.fixture(scope="session")
def box_bundles(box_image: str) -> BoxBundles:
    """Locate the pre-built Stage 2 bundle and derived variants without repacking (D3, M1)."""
    _ = box_image
    try:
        base_tarball = find_stage2_bundle(REPO_ROOT)
        return find_derived_bundles(
            base_tarball,
            derived_base=REPO_ROOT / ".tmp" / "box-derived",
        )
    except BoxError as exc:
        pytest.fail(str(exc))


@pytest.fixture
def station_box(box_image: str, request: pytest.FixtureRequest) -> Iterator[StationBox]:
    """Start one fresh, isolated Debian 13 + systemd box per test and remove it on teardown."""
    box = StationBox(box_image, case_name=request.node.name)
    try:
        box.start(boot_timeout=60.0)
        yield box
    finally:
        rep_call = getattr(request.node, "_box_rep_call", None)
        rep_setup = getattr(request.node, "_box_rep_setup", None)
        if (rep_call is not None and rep_call.failed) or (
            rep_setup is not None and rep_setup.failed
        ):
            diag = box.collect_journal(lines=300) if box._started else box.last_journal
            if diag:
                print(diag)
        box.close()
