"""Pytest fixtures for the station-in-a-box tier (``tests/box/``, ``@pytest.mark.box``)."""

from __future__ import annotations

import dataclasses
import fcntl
import shutil
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    BoxError,
    BundleInfo,
    StationBox,
    compute_derived_cache_key,
    create_failing_service_bundle,
    create_previous_schema_bundle,
    create_schema_upgrade_bundle,
    create_standin_models_cache,
    derive_second_commit,
    find_box_image,
    find_stage2_bundle,
    read_bundle_info,
    repack_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclasses.dataclass(frozen=True)
class BoxBundles:
    """Content-keyed Stage 2 bundles and stand-in offline models cache shared across boxes."""

    base_bundle: Path
    models_cache: Path
    release_a: BundleInfo
    release_b: BundleInfo
    release_b_failing: BundleInfo
    release_b_schema: BundleInfo
    release_prev: BundleInfo | None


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
    """Locate the pre-built Stage 2 bundle and derive test release variants (D3)."""
    _ = box_image
    try:
        base_tarball = find_stage2_bundle(REPO_ROOT)
    except BoxError as exc:
        pytest.fail(str(exc))
    base_info = read_bundle_info(base_tarball)
    derived_key = compute_derived_cache_key(base_tarball)

    derived_root = REPO_ROOT / ".tmp" / "box-derived" / derived_key
    derived_root.mkdir(parents=True, exist_ok=True)
    lock_path = derived_root / ".derive.lock"

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        models_cache_dir = derived_root / "models-cache"
        models_list, models_cache_dir = create_standin_models_cache(models_cache_dir)

        commit_b = derive_second_commit(base_info.commit)
        commit_bad = derive_second_commit(commit_b)
        commit_schema = derive_second_commit(commit_bad)
        commit_prev = derive_second_commit(commit_schema)

        rel_a_dir = derived_root / "release-a"
        rel_b_dir = derived_root / "release-b"
        rel_bad_dir = derived_root / "release-b-failing"
        rel_schema_dir = derived_root / "release-b-schema"
        rel_prev_dir = derived_root / "release-prev"

        a_existing = sorted(rel_a_dir.glob("silvasonic-*.tar.zst")) if rel_a_dir.is_dir() else []
        a_path = (
            a_existing[0]
            if len(a_existing) == 1
            else repack_bundle(base_tarball, rel_a_dir, models_override=models_list)
        )

        b_existing = sorted(rel_b_dir.glob("silvasonic-*.tar.zst")) if rel_b_dir.is_dir() else []
        b_path = (
            b_existing[0]
            if len(b_existing) == 1
            else repack_bundle(
                base_tarball, rel_b_dir, new_commit=commit_b, models_override=models_list
            )
        )

        bad_existing = (
            sorted(rel_bad_dir.glob("silvasonic-*.tar.zst")) if rel_bad_dir.is_dir() else []
        )
        bad_path = (
            bad_existing[0]
            if len(bad_existing) == 1
            else create_failing_service_bundle(
                base_tarball,
                rel_bad_dir,
                new_commit=commit_bad,
                unit_name="silvasonic-api.service",
                models_override=models_list,
            )
        )

        schema_existing = (
            sorted(rel_schema_dir.glob("silvasonic-*.tar.zst")) if rel_schema_dir.is_dir() else []
        )
        schema_path = (
            schema_existing[0]
            if len(schema_existing) == 1
            else create_schema_upgrade_bundle(
                base_tarball,
                rel_schema_dir,
                new_commit=commit_schema,
                models_override=models_list,
            )
        )

        prev_info: BundleInfo | None = None
        if base_info.min_schema_version >= 2:
            prev_existing = (
                sorted(rel_prev_dir.glob("silvasonic-*.tar.zst")) if rel_prev_dir.is_dir() else []
            )
            prev_path = (
                prev_existing[0]
                if len(prev_existing) == 1
                else create_previous_schema_bundle(
                    base_tarball,
                    rel_prev_dir,
                    new_commit=commit_prev,
                    models_override=models_list,
                )
            )
            prev_info = read_bundle_info(prev_path)

    return BoxBundles(
        base_bundle=base_tarball,
        models_cache=models_cache_dir,
        release_a=read_bundle_info(a_path),
        release_b=read_bundle_info(b_path),
        release_b_failing=read_bundle_info(bad_path),
        release_b_schema=read_bundle_info(schema_path),
        release_prev=prev_info,
    )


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
