"""Export Silvasonic Pydantic data contracts to JSON Schema files (ADR-0042).

Pydantic models in ``packages/core/src/silvasonic/core/schemas/`` are the single
source of truth (AGENTS.md §8).  This script generates deterministic Draft
2020-12 JSON Schema files under ``contracts/<name>/schema.json`` so Rust crates
and external validators consume the exact same shapes.

Usage:
    uv run python scripts/export_contracts.py          # write/update schema.json files
    uv run python scripts/export_contracts.py --check  # fail if checked-in files drift
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.core.schemas.migration_journal import MigrationJournal
from silvasonic.core.schemas.network import NetworkHelperContract
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.release import ReleaseManifest
from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
from silvasonic.core.schemas.slot_bundle import SlotBundleManifest
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.core.schemas.update_channel import UpdateChannelPayload

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTRACTS_DIR = PROJECT_ROOT / "contracts"

#: JSON Schema meta-schema emitted by Pydantic v2 and validated by jsonschema.
JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"

#: Base URI used for contract ``$id`` identifiers.
CONTRACT_ID_BASE = "https://silvasonic.de/contracts"


@dataclass(frozen=True)
class ContractSpec:
    """One exported contract: directory name, semantic version, and source Pydantic model."""

    name: str
    version: str
    model: type[BaseModel]
    prose_doc: str


#: Canonical registry of cross-language contracts exported to ``contracts/``.
CONTRACTS: tuple[ContractSpec, ...] = (
    ContractSpec(
        name="recorder-config",
        version="1.0.0",
        model=RecorderConfig,
        prose_doc="docs/arch/contracts/recorder_config.md",
    ),
    ContractSpec(
        name="service-status",
        version="1.1.0",
        model=HeartbeatPayload,
        prose_doc="docs/arch/contracts/service_status.md",
    ),
    ContractSpec(
        name="segment-journal",
        version="1.1.0",
        model=SegmentJournalEntry,
        prose_doc="docs/arch/contracts/segment_journal.md",
    ),
    ContractSpec(
        name="release-manifest",
        version="1.1.0",
        model=ReleaseManifest,
        prose_doc="docs/arch/contracts/release_manifest.md",
    ),
    ContractSpec(
        name="fleet-report",
        version="1.2.0",
        model=StationReport,
        prose_doc="docs/arch/contracts/fleet_report.md",
    ),
    ContractSpec(
        name="migration-journal",
        version="1.0.0",
        model=MigrationJournal,
        prose_doc="docs/arch/contracts/migration_journal.md",
    ),
    ContractSpec(
        name="slot-bundle",
        version="1.1.0",
        model=SlotBundleManifest,
        prose_doc="docs/arch/contracts/slot_bundle.md",
    ),
    ContractSpec(
        name="network-helper",
        version="1.0.0",
        model=NetworkHelperContract,
        prose_doc="docs/arch/contracts/network_helper.md",
    ),
    ContractSpec(
        name="update-channel",
        version="1.0.0",
        model=UpdateChannelPayload,
        prose_doc="docs/arch/contracts/update_channel.md",
    ),
)


def build_schema(spec: ContractSpec) -> dict[str, Any]:
    """Generate the canonical Draft 2020-12 JSON Schema dictionary for ``spec``."""
    raw = spec.model.model_json_schema(mode="validation")
    major = spec.version.split(".", 1)[0]
    schema: dict[str, Any] = {
        "$schema": JSON_SCHEMA_DRAFT,
        "$id": f"{CONTRACT_ID_BASE}/{spec.name}/v{major}.schema.json",
        "x-contract-name": spec.name,
        "x-contract-version": spec.version,
        "x-source-model": f"{spec.model.__module__}.{spec.model.__qualname__}",
        "x-spec-doc": spec.prose_doc,
    }
    for key, value in raw.items():
        if key == "$defs" and isinstance(value, dict):
            schema[key] = dict(sorted(value.items()))
        else:
            schema[key] = value
    return schema


def render_schema(spec: ContractSpec) -> str:
    """Serialize the generated JSON Schema for ``spec`` with deterministic formatting."""
    return json.dumps(build_schema(spec), indent=2, ensure_ascii=False) + "\n"


def schema_path(spec: ContractSpec, contracts_dir: Path = CONTRACTS_DIR) -> Path:
    """Return the path to ``schema.json`` for ``spec`` under ``contracts_dir``."""
    return contracts_dir / spec.name / "schema.json"


def export_contracts(contracts_dir: Path = CONTRACTS_DIR, *, check: bool = False) -> list[str]:
    """Write or verify all contract schemas under ``contracts_dir``.

    Args:
        contracts_dir: Root directory holding ``<contract-name>/schema.json``.
        check: When ``True``, do not write files; return a list of drift findings.

    Returns:
        List of human-readable drift messages (empty when up to date or after writing).
    """
    drifted: list[str] = []
    for spec in CONTRACTS:
        target = schema_path(spec, contracts_dir)
        rendered = render_schema(spec)
        if check:
            if not target.is_file():
                drifted.append(f"{spec.name}: missing {target}")
            elif target.read_text(encoding="utf-8") != rendered:
                drifted.append(f"{spec.name}: {target} differs from Pydantic model export")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8")
    return drifted


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for exporting or checking JSON Schema contracts."""
    parser = argparse.ArgumentParser(
        description="Export Silvasonic Pydantic schemas to contracts/<name>/schema.json."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify checked-in schemas match the Pydantic models without writing files.",
    )
    parser.add_argument(
        "--contracts-dir",
        type=Path,
        default=CONTRACTS_DIR,
        help="Target contracts directory (defaults to repository contracts/).",
    )
    args = parser.parse_args(argv)

    drifted = export_contracts(args.contracts_dir, check=args.check)
    if args.check:
        if drifted:
            for item in drifted:
                print(f"DRIFT: {item}", file=sys.stderr)
            print(
                "Run `uv run python scripts/export_contracts.py` to regenerate schemas.",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(CONTRACTS)} contract schemas are up to date.")
        return 0

    print(f"Exported {len(CONTRACTS)} contract schemas to {args.contracts_dir}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
