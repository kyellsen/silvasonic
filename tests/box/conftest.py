"""Pytest fixtures for the station-in-a-box tier (``tests/box/``, ``@pytest.mark.box``)."""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import shutil
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    BundleInfo,
    StationBox,
    create_failing_service_bundle,
    create_schema_upgrade_bundle,
    create_standin_models_cache,
    derive_second_commit,
    ensure_box_image,
    ensure_stage2_bundle,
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


def _file_sha256_short(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()[:16]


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
    """Build or reuse the Debian 13 + systemd + Caddy box image once per content."""
    ok, detail = _podman_available()
    if not ok:
        pytest.skip(f"station-in-a-box requires rootless Podman: {detail}")
    return ensure_box_image(cache_root=REPO_ROOT / ".tmp" / "box-images")


@pytest.fixture(scope="session")
def box_bundles(box_image: str) -> BoxBundles:
    """Build or reuse the Stage 2 bundle and derive test release variants without rebuilding."""
    _ = box_image
    base_tarball = ensure_stage2_bundle(REPO_ROOT)
    base_info = read_bundle_info(base_tarball)
    base_sha = _file_sha256_short(base_tarball)

    derived_root = REPO_ROOT / ".tmp" / "box-derived" / base_sha
    derived_root.mkdir(parents=True, exist_ok=True)
    lock_path = derived_root / ".derive.lock"

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        models_cache_dir = derived_root / "models-cache"
        models_list, models_cache_dir = create_standin_models_cache(models_cache_dir)

        commit_b = derive_second_commit(base_info.commit)
        commit_bad = derive_second_commit(commit_b)
        commit_schema = derive_second_commit(commit_bad)

        rel_a_dir = derived_root / "release-a"
        rel_b_dir = derived_root / "release-b"
        rel_bad_dir = derived_root / "release-b-failing"
        rel_schema_dir = derived_root / "release-b-schema"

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

    return BoxBundles(
        base_bundle=base_tarball,
        models_cache=models_cache_dir,
        release_a=read_bundle_info(a_path),
        release_b=read_bundle_info(b_path),
        release_b_failing=read_bundle_info(bad_path),
        release_b_schema=read_bundle_info(schema_path),
    )


@pytest.fixture
def station_box(box_image: str, request: pytest.FixtureRequest) -> Iterator[StationBox]:
    """Start one fresh, isolated Debian 13 + systemd box per test and remove it on teardown."""
    box = StationBox(box_image, case_name=request.node.name)
    box.start(boot_timeout=60.0)
    try:
        yield box
    finally:
        rep_call = getattr(request.node, "_box_rep_call", None)
        rep_setup = getattr(request.node, "_box_rep_setup", None)
        if (rep_call is not None and rep_call.failed) or (
            rep_setup is not None and rep_setup.failed
        ):
            print(box.collect_journal(lines=300))
        box.close()
