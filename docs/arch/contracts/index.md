# Cross-Language Data Contracts

> **Status:** Normative (Mandatory) · **Implemented:** Schemas, exporter, vector suites, and Python validation are **AS-IS**; Rust codegen and native-unit producers/consumers are **TO-BE** ([ADR-0042](../../adr/0042-native-units-rust-first.md))
> **Scope:** Every file and wire boundary shared across Python services, Rust binaries, systemd units, CI releases, and the fleet server

## 1. Single Source of Truth & Tolerant Reading (AS-IS)

Pydantic v2 models in `packages/core/src/silvasonic/core/schemas/` remain the single source of truth ([AGENTS.md §8](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)). `scripts/export_contracts.py` exports them to deterministic Draft 2020-12 JSON Schema files under [`contracts/`](https://github.com/kyellsen/silvasonic/blob/main/contracts/README.md).

Within one major version, readers in both Python and Rust **ignore unknown fields at every level** (B-2). Every document carries its major version in an integer field (`contract_version`, `v`, or `protocol_version`; absent means `1`) and readers refuse only a higher major version.

```text
packages/core/src/silvasonic/core/schemas/*.py   (Source of truth)
        │
        ▼  scripts/export_contracts.py (--check in CI)
contracts/<name>/schema.json                     (Checked-in Draft 2020-12 JSON Schema)
        │
        ├──► Python unit tests (jsonschema + Pydantic) against examples/ & *_vectors.json
        └──► Rust serde validation (TO-BE)            against examples/ & *_vectors.json
```

## 2. Contract Catalogue

| Contract | File / Transport | Producer → Consumer | Status | Spec |
| --- | --- | --- | --- | --- |
| `recorder-config` | `<data_root>/config/recorder/<instance_id>.json` | Controller → Recorder | **TO-BE** | [Recorder Config](recorder_config.md) |
| `service-status` | `<runtime_path>/<instance_id>/status.json` | Every service → API, Controller | **AS-IS** | [Service Status](service_status.md) |
| `segment-journal` | `<data_root>/recorder/<workspace_name>/journal/segments-YYYY-MM-DD.jsonl` | Recorder → Processor Indexer | **TO-BE** | [Segment Journal](segment_journal.md) |
| `release-manifest` | `/opt/silvasonic/releases/<version>+<sha>/manifest.json` | CI → Station installer / Fleet | **TO-BE** | [Release Manifest](release_manifest.md) |
| `fleet-report` | Outbound HTTPS `POST /api/v1/reports` | Fleet-Agent → Fleet Server | **AS-IS** | [Fleet Report](fleet_report.md) |
| `migration-journal` | `<data_root>/database/migration-journal.json` | Database Migrate ↔ Database Recover | **AS-IS** | [Migration Journal](migration_journal.md) |
| `slot-bundle` | `manifest.json` inside `<release>-<platform>.slot.tar` | Slot Bundle Builder → `silvasonic-slot` | **AS-IS** | [Slot Bundle](slot_bundle.md) |
| `network-helper` | Unix socket (`/run/silvasonic-network-helper/network-helper.sock`) & `last_trial.json` | Station API ↔ Network Helper | **AS-IS** | [Network Helper](network_helper.md) |
| `update-channel` | Signed JSON envelope at `v1/<platform>/<channel>.json` | Update Publisher → Station Pull Client | **AS-IS** | [Update Channel](update_channel.md) |

Versioning, tolerant-reading rules, and the procedure for changing a contract are maintained in [`contracts/README.md`](https://github.com/kyellsen/silvasonic/blob/main/contracts/README.md).

## See Also

*   [ADR-0042: Native systemd Units and Rust-First Station Architecture](../../adr/0042-native-units-rust-first.md)
*   [Station API & Fleet API OpenAPI Contracts](../../api/index.md)
*   [ADR-0033: Unified Naming and Global Identifiers](../../adr/0033-unified-naming-and-global-identifiers.md)
