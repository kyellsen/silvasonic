# Silvasonic Data Contracts

> **Authority:** [ADR-0042](../docs/adr/0042-native-units-rust-first.md) · **Source of Truth:** `packages/core/src/silvasonic/core/schemas/` ([AGENTS.md §8](../AGENTS.md))

## What a Contract Is

A **contract** is a versioned JSON Schema (Draft 2020-12) describing a data structure exchanged across a process, language, or host boundary in Silvasonic — between Python services, Rust binaries, systemd units, CI release bundles, and the fleet server.

Every contract lives under `contracts/<name>/`:

```text
contracts/<name>/
├── schema.json          # Generated from packages/core — NEVER edit by hand
├── schema.prev.json     # Schema of the last release (refreshed by the release author in the release commit)
└── examples/
    ├── valid_*.json     # Payloads every implementation MUST accept
    ├── invalid_*.json   # Payloads every implementation MUST reject
    └── *_vectors.json   # Shared parser/formatter vectors (where applicable, e.g. device identity, segment names)
```

The prose specification for each contract lives in [`docs/arch/contracts/`](../docs/arch/contracts/index.md).

## Exported Contracts

| Contract | Source Pydantic Model | Prose Specification | Current Version |
| --- | --- | --- | --- |
| `recorder-config` | `silvasonic.core.schemas.recorder.RecorderConfig` | [Recorder Config](../docs/arch/contracts/recorder_config.md) | `1.0.0` |
| `service-status` | `silvasonic.core.schemas.status.HeartbeatPayload` | [Service Status](../docs/arch/contracts/service_status.md) | `1.1.0` |
| `segment-journal` | `silvasonic.core.schemas.segment_journal.SegmentJournalEntry` | [Segment Journal](../docs/arch/contracts/segment_journal.md) | `1.1.0` |
| `release-manifest` | `silvasonic.core.schemas.release.ReleaseManifest` | [Release Manifest](../docs/arch/contracts/release_manifest.md) | `1.1.0` |
| `fleet-report` | `silvasonic.core.schemas.fleet.StationReport` | [Fleet Report](../docs/arch/contracts/fleet_report.md) | `1.1.0` |
| `migration-journal` | `silvasonic.core.schemas.migration_journal.MigrationJournal` | [Migration Journal](../docs/arch/contracts/migration_journal.md) | `1.0.0` |
| `slot-bundle` | `silvasonic.core.schemas.slot_bundle.SlotBundleManifest` | [Slot Bundle](../docs/arch/contracts/slot_bundle.md) | `1.1.0` |
| `network-helper` | `silvasonic.core.schemas.network.NetworkHelperContract` | [Network Helper](../docs/arch/contracts/network_helper.md) | `1.0.0` |
| `update-channel` | `silvasonic.core.schemas.update_channel.UpdateChannelPayload` | [Update Channel](../docs/arch/contracts/update_channel.md) | `1.0.0` |

HTTP APIs remain specified in OpenAPI 3.1 under `docs/api/openapi.yaml` and `docs/api/fleet-openapi.yaml`; `fleet-report` exports the station report envelope directly from `StationReport` (which reuses the Station API's Pydantic models) and is tested for agreement with `docs/api/openapi.yaml`.

## Single Source of Truth & Multi-Language Consumption

1. **Python (`packages/core`):** Pydantic v2 models are the single source of truth.
2. **JSON Schema export:** Run `scripts/export_contracts.py` to regenerate `contracts/<name>/schema.json`. CI and unit tests (`tests/unit/test_contracts.py`) run the exporter in `--check` mode and fail if any checked-in `schema.json` differs from the Pydantic models.
3. **Rust:** Rust crates generate or validate their `serde` types from `contracts/<name>/schema.json` and run contract tests verifying every `examples/valid_*.json` passes and every `examples/invalid_*.json` fails.
4. **Regex portability:** Patterns in contract models avoid regex lookarounds and Unicode shorthand classes (`\d`, `\w`, `\s`) so JSON Schema (ECMA-262), Python, and Rust `regex` engines accept and reject inputs identically.
5. **Cross-field rules:** Whenever a Pydantic contract model enforces a cross-field rule that JSON Schema Draft 2020-12 cannot express, that rule must be documented explicitly in the contract's prose specification under `docs/arch/contracts/` and proven by an invalid example rejected by both Python and Rust implementations.

## Versioning & Compatibility Rules

Each contract carries a Semantic Version in `x-contract-version` (`MAJOR.MINOR.PATCH`), embeds the major version in `$id` (`.../v<MAJOR>.schema.json`), and carries its major version in every document (B-2):

| Contract | Document Major Version Field | Default When Absent |
| --- | --- | --- |
| `recorder-config` | `contract_version` (integer `>= 1`) | `1` |
| `service-status` | `contract_version` (integer `>= 1`) | `1` |
| `segment-journal` | `v` (integer `>= 1`) | `1` |
| `release-manifest` | `contract_version` (integer `>= 1`) | `1` |
| `fleet-report` | `protocol_version` (integer `>= 1`) | `1` |
| `migration-journal` | `contract_version` (integer `>= 1`) | `1` |
| `slot-bundle` | `contract_version` (integer `>= 1`) | `1` |
| `network-helper` | `v` (integer `>= 1`) | `1` |
| `update-channel` | `contract_version` (integer `>= 1`) | `1` |

*   **Tolerant reading (B-2):** Within one major version, readers in both Python and Rust **ignore unknown fields at every level**. Neither `#[serde(deny_unknown_fields)]` nor Pydantic `extra="forbid"` is permitted in these contracts, except inside the closed discriminated union that needs it to distinguish variants (`DeviceSelector` variants in `recorder-config`) and `network-helper` wire request models (ADR-0048: the helper refuses unknown request arguments so it never silently drops an unrecognised parameter, while responses and `last_trial.json` remain open). A reader refuses a document for version mismatch **only** when its major version field is greater than the highest major version the reader supports (for `network-helper` wire requests, `v` must equal `1`).
*   **Unknown-field proof fixtures:** Every contract ships at least `examples/valid_unknown_top_level_field.json` and `examples/valid_unknown_nested_field.json`, which both JSON Schema validation and Pydantic / Rust readers must accept.
*   **PATCH (`1.0.x`):** Documentation, description text, or example additions that do not change accepted or rejected payloads.
*   **MINOR (`1.x.0`):** Backward-compatible additive changes only:
    *   Adding an **optional** field with a default value.
    *   Widening an open vocabulary or relaxing an overly strict bound.
    *   Within a major version, **nothing is removed**, renamed, or narrowed in type/enum, and no new required field is added.
*   **MAJOR (`x.0.0`):** Breaking changes (removing/renaming a field, making a field required, narrowing a type or enum).
    *   For `fleet-report`, the wire `protocol_version` integer tracks major versions and the fleet server **must accept both the current (`N`) and previous (`N - 1`) protocol version** so stations and servers can upgrade independently.
*   **Automated breaking-change gate:** Every contract ships the previous release's `schema.prev.json` beside `schema.json` (and `docs/api/openapi.prev.yaml` and `docs/api/fleet-openapi.prev.yaml` sit beside the OpenAPI documents). `tests/unit/test_contract_compat.py` and `scripts/contract_compat.py --check` fail when a property disappears, becomes required, narrows its type, bounds, or newly typed keys of an open object, loses an allowed enum value, or tightens OpenAPI operation security without a new major version (with OpenAPI documents governed by ADR-0032). The release author refreshes all `*.prev.*` baselines in the release commit via `uv run python scripts/contract_compat.py --refresh-baseline` ([release checklist §1](../docs/development/release_checklist.md)).

## How to Change a Contract

1. Edit the source Pydantic model in `packages/core/src/silvasonic/core/schemas/`.
2. If the change affects `fleet-report`, update `docs/api/fleet-openapi.yaml` and regenerate `web/src/lib/api/fleet-schema.d.ts` (`cd web && pnpm run gen:api`) in the same commit so `test_api_contract_models.py`, `test_fleet_schemas.py`, and the web gate (`pnpm run gen:api:check`) stay aligned.
3. Update the contract version in `scripts/export_contracts.py` (`CONTRACTS`) according to the versioning rules above.
4. Regenerate the JSON Schemas:
   ```bash
   uv run python scripts/export_contracts.py
   ```
5. Add or update `examples/valid_*.json` and `examples/invalid_*.json` to cover the new behaviour — **never weaken or delete a historical valid example** within the same major version.
6. Update the prose specification in `docs/arch/contracts/`.
7. Run the contract unit tests (`tests/unit/test_contracts.py` and `tests/unit/test_contract_compat.py`) and the Rust contract test suite before committing.
