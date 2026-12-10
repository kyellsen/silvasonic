# Cross-Language Data Contracts

> **Status:** Normative (Mandatory) · **Implemented:** Schemas, exporter, and Python validation are **AS-IS**; Rust codegen and native-unit producers/consumers are **TO-BE** ([ADR-0042](../../adr/0042-native-units-rust-first.md))
> **Scope:** Every file and wire boundary shared across Python services, Rust binaries, systemd units, CI releases, and the fleet server

## 1. Single Source of Truth (AS-IS)

Pydantic v2 models in `packages/core/src/silvasonic/core/schemas/` remain the single source of truth ([AGENTS.md §8](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)). `scripts/export_contracts.py` exports them to deterministic Draft 2020-12 JSON Schema files under [`contracts/`](https://github.com/kyellsen/silvasonic/blob/main/contracts/README.md).

```text
packages/core/src/silvasonic/core/schemas/*.py   (Source of truth)
        │
        ▼  scripts/export_contracts.py (--check in CI)
contracts/<name>/schema.json                     (Checked-in Draft 2020-12 JSON Schema)
        │
        ├──► Python unit tests (jsonschema + Pydantic) against contracts/<name>/examples/
        └──► Rust codegen / serde validation (TO-BE)   against contracts/<name>/examples/
```

## 2. Contract Catalogue

| Contract | File / Transport | Producer → Consumer | Status | Spec |
| --- | --- | --- | --- | --- |
| `recorder-config` | `/var/lib/silvasonic/config/recorder/<instance_id>.json` | Controller → Recorder | **TO-BE** | [Recorder Config](recorder_config.md) |
| `service-status` | `/run/silvasonic/<instance_id>/status.json` | Every service → API, Controller | **AS-IS** | [Service Status](service_status.md) |
| `segment-journal` | `<data_root>/recorder/<workspace>/data/<stream>/segments-YYYY-MM-DD.jsonl` | Recorder → Processor Indexer | **TO-BE** | [Segment Journal](segment_journal.md) |
| `release-manifest` | `/opt/silvasonic/releases/<version>/release-manifest.json` | CI → Station installer / Fleet | **TO-BE** | [Release Manifest](release_manifest.md) |
| `fleet-report` | Outbound HTTPS `POST /api/v1/reports` | Fleet-Agent → Fleet Server | **AS-IS** (`protocol_version` **TO-BE** in services) | [Fleet Report](fleet_report.md) |

Versioning, compatibility guarantees, and the procedure for changing a contract are maintained in [`contracts/README.md`](https://github.com/kyellsen/silvasonic/blob/main/contracts/README.md).

## See Also

*   [ADR-0042: Native systemd Units and Rust-First Station Architecture](../../adr/0042-native-units-rust-first.md)
*   [Station API & Fleet API OpenAPI Contracts](../../api/index.md)
*   [ADR-0033: Unified Naming and Global Identifiers](../../adr/0033-unified-naming-and-global-identifiers.md)
