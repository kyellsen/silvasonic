# Contract: `fleet-report`

> **Status:** Normative (**AS-IS** wire payload & OpenAPI contract; **`protocol_version` TO-BE** in `fleet-agent` and `fleet` services) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.fleet.StationReport`
> **JSON Schema:** [`contracts/fleet-report/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/fleet-report/schema.json)
> **HTTP Contract:** [`docs/api/fleet-openapi.yaml`](../../api/fleet-openapi.yaml) · **Authority:** [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-8)

## 1. Purpose & Alignment with the Station API (AS-IS)

A station reports its health and status to one fleet server by sending a `StationReport` envelope once per minute to `POST /api/v1/reports`.

**Confirmed single vocabulary:** The report does **not** invent a second status schema. Its embedded documents are the **exact representations served locally by the Station API** (`silvasonic.core.schemas.api`, [`docs/api/openapi.yaml`](../../api/openapi.yaml)):

| Report Field | Station API Endpoint & Schema | Nullable? |
| --- | --- | --- |
| `station` | `GET /api/v1/station` → `Station` (location coarsened to 2 decimals, no elevation) | No (remembered by `fleet-agent`) |
| `status` | `GET /api/v1/station/status` → `StationStatus` | Yes (`null` if unreadable) |
| `microphones` | `GET /api/v1/microphones` → `Microphone[]` | Yes |
| `storage` | `GET /api/v1/storage` → `Storage` | Yes |
| `detection_timeline` | `GET /api/v1/stats/detections/timeline?bucket=day` → `DetectionTimeline` | Yes |
| `alerts` | `GET /api/v1/alerts` → `Alert[]` | Optional & nullable |

The envelope adds four transport fields of its own:

*   **`protocol_version`** (`integer >= 1`, optional, default `1`): Fleet report protocol major version. Stations predating this field omit it and are read as version `1`.
*   **`id`**: Station-chosen UUIDv7 making repeated delivery idempotent.
*   **`sent_at`**: Station clock timestamp (UTC RFC 3339).
*   **`dropped_count`** (`integer >= 0`): Reports lost since the last accepted delivery.

Unit tests (`tests/unit/test_contracts.py` and `packages/core/tests/unit/test_api_contract_models.py`) enforce that `contracts/fleet-report/schema.json`, `silvasonic.core.schemas.api.StationStatus`, and `docs/api/openapi.yaml` stay identical on their shared status structures.

## 2. Compatibility & Connectivity Rules (Normative)

Because stations and the fleet server upgrade independently in the field, five rules govern every change:

1.  **Server accepts current and previous protocol versions (`N` and `N - 1`).** When a breaking change requires bumping `protocol_version` from `N - 1` to `N`, the fleet server must continue accepting reports with `protocol_version == N - 1` (and omitted, for version `1`) alongside `N` until all stations have migrated. Readers refuse only a higher major `protocol_version` than they support (B-2).
2.  **Tolerant reading within a major version (B-2).** Readers in both Python and Rust ignore unknown fields at every level (`StationReport` and every embedded Station API document). Both languages validate `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`.
3.  **Additions are optional fields.** Within a major `protocol_version`, every new field in the envelope or any embedded Station API document must be optional or carry a default. Adding a required field breaks older stations (`422`) and is caught by frozen station report replay tests (`services/fleet/tests/fixtures/reports/`).
4.  **Nothing is removed within a major version.** Fields are neither deleted nor narrowed in type or closed-enum values within a major version. Servers upgrade ahead of stations so newer open-enum values and optional fields are tolerated.
5.  **Outbound-only connectivity.** A station **only ever connects outwards** to the fleet server (`POST /api/v1/reports` over HTTPS with a station-bound `sft_` bearer token; [ADR-0047 §2.2–§2.3](../../adr/0047-fleet-stage-1-status-reports.md)). The fleet server never initiates a connection to a station and `POST /reports` returns `204 No Content` with no control payload.

## 3. Bounds Enforced by the Fleet Server (AS-IS)

As defined in `silvasonic.core.schemas.fleet` and `docs/api/fleet-openapi.yaml`: maximum body size 256 KiB (`MAX_REPORT_BYTES`), timestamps within years 1970–2200 (`REPORT_YEARS`), maximum JSON nesting depth 64 (`MAX_REPORT_DEPTH`), no non-finite numbers (`NaN`/`Infinity`), and at most 32 enrolled enabled microphones judged per report (`JUDGED_MICROPHONES`).
