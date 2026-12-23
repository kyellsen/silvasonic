"""Stage 2 release bundle reuse and VM-specific derived bundle variants (R1, R3c).

Reuses ``silvasonic.test_utils.station_box.bundle`` directly for building,
caching, and repacking Stage 2 release bundles so the station VM never duplicates
the bundle build logic. Adds one VM-specific variant: ``create_slow_migration_bundle``
whose additive SQL migration performs a bounded recursive CTE inside the migrating
transaction so R3(c) can kill QEMU deterministically mid-migration.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from silvasonic.test_utils.station_box.bundle import (
    BundleInfo,
    DerivedBundleSet,
    derive_second_commit,
    ensure_derived_bundles,
    ensure_stage2_bundle,
    find_derived_bundles,
    find_stage2_bundle,
    read_bundle_info,
    repack_bundle,
)


@dataclasses.dataclass(frozen=True)
class VmBundleSet:
    """Prepared Stage 2 bundles for VM tests, extending ``station_box``'s derived set."""

    box_bundles: DerivedBundleSet
    release_b_slow_schema: BundleInfo


def create_slow_migration_bundle(
    source_tarball: Path,
    output_dir: Path,
    *,
    new_commit: str,
    recursive_steps: int = 4_000_000,
    models_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Derive an ``N -> N+1`` schema bundle whose SQL migration runs a bounded CPU loop.

    Gives the VM mid-migration power-cut test (R3c) a real in-flight SQLite
    migrating transaction after ``migration-journal.json`` (``intent``) and the
    pre-migration backup have already been synced to disk.
    """
    info = read_bundle_info(source_tarball)
    next_schema = info.min_schema_version + 1
    mig_rel = (
        "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations/"
        f"{next_schema:04d}_vm_slow_schema_probe.sql"
    )
    sql = (
        "-- Synthetic additive migration for station VM mid-migration power-cut test (R3c).\n"
        "CREATE TABLE IF NOT EXISTS _vm_slow_schema_probe (\n"
        "    id INTEGER PRIMARY KEY,\n"
        "    checksum INTEGER NOT NULL\n"
        ");\n"
        "WITH RECURSIVE cnt(x) AS (\n"
        "    SELECT 1\n"
        "    UNION ALL\n"
        f"    SELECT x + 1 FROM cnt WHERE x < {recursive_steps}\n"
        ")\n"
        "INSERT INTO _vm_slow_schema_probe (checksum) SELECT sum(x) FROM cnt;\n"
    ).encode()

    return repack_bundle(
        source_tarball,
        output_dir,
        new_commit=new_commit,
        extra_files={mig_rel: (sql, False, "python_env")},
        models_override=models_override,
        min_schema_version_override=next_schema,
    )


def ensure_vm_bundles(
    repo_root: Path,
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path, Path]:
    """Ensure the Stage 2 bundle, ``station_box`` derived set, and slow-migration bundle exist."""
    base_tarball = ensure_stage2_bundle(repo_root, arch=arch, env=env)
    derived_manifest = ensure_derived_bundles(
        base_tarball,
        derived_base=repo_root / ".tmp" / "box-derived",
    )
    box_set = find_derived_bundles(
        base_tarball,
        derived_base=repo_root / ".tmp" / "box-derived",
        env={"SILVASONIC_BOX_DERIVED_MANIFEST": str(derived_manifest)},
    )
    slow_dir = derived_manifest.parent / "release-b-slow-schema"
    existing = sorted(slow_dir.glob("silvasonic-*.tar.zst")) if slow_dir.is_dir() else []
    if len(existing) == 1:
        slow_path = existing[0]
    else:
        commit_slow = derive_second_commit(box_set.release_b_schema.commit)
        slow_path = create_slow_migration_bundle(
            box_set.release_a.tarball_path,
            slow_dir,
            new_commit=commit_slow,
        )
    return base_tarball, derived_manifest, slow_path


def find_vm_bundles(
    repo_root: Path,
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
) -> VmBundleSet:
    """Locate pre-built Stage 2 bundles and the slow-migration variant without building."""
    base_tarball = find_stage2_bundle(repo_root, arch=arch, env=env)
    box_set = find_derived_bundles(
        base_tarball,
        derived_base=repo_root / ".tmp" / "box-derived",
        env=env,
    )
    slow_dir = box_set.models_cache.parent / "release-b-slow-schema"
    existing = sorted(slow_dir.glob("silvasonic-*.tar.zst")) if slow_dir.is_dir() else []
    if len(existing) != 1:
        from silvasonic.test_utils.station_vm.errors import VmError

        raise VmError(
            f"slow-migration VM bundle missing under {slow_dir}. Run 'just build-vm' first."
        )
    return VmBundleSet(
        box_bundles=box_set,
        release_b_slow_schema=read_bundle_info(existing[0]),
    )
