# Station API

> **Status:** TO-BE — the draft of the contract that [ADR-0032](../adr/0032-api-first-station-contract.md) (*accepted on 2026-12-02*) makes binding. **AS-IS:** the [API service](../services/api.md) implements a read-only slice of it; which operations, is pinned in `services/api/tests/unit/test_contract_coverage.py`.

The Station API is the one contract through which the dashboard, a fleet server and any other client read and change a station.

*   **The contract:** [`openapi.yaml`](openapi.yaml) (OpenAPI 3.1). Its description states the conventions — naming, identifiers, time, paging, errors, concurrency, authentication, compatibility.
*   **Why it exists and what follows from it:** [ADR-0032](../adr/0032-api-first-station-contract.md).
*   **Names and identifiers:** [ADR-0033](../adr/0033-unified-naming-and-global-identifiers.md).
*   **Sessions, tokens and roles:** [ADR-0034](../adr/0034-authentication-and-authorization.md).
*   **The service that implements it:** [API service](../services/api.md) (a read-only slice so far).

## Reading the draft

Each operation carries two markers:

| Marker | Values | Meaning |
| --- | --- | --- |
| `x-maturity` | `core`, `planned` | `core` is the first implementation, what the local dashboard needs. `planned` reserves the name and shape of a feature whose backend does not exist yet. |
| `x-required-role` | `public`, `viewer`, `operator`, `admin` | The lowest role the operation accepts. |

## Keeping it honest

The file is written by hand only while the `api` service implements a part of it; its contract tests validate every implemented response against this file. Once the service implements the contract, the file becomes generated output: the service produces the document, the repository holds a committed copy, and the gate fails when the two differ or when a change breaks compatibility with `main`.

Pre-v1.0.0 declared narrowings (advisory under [ADR-0032](../adr/0032-api-first-station-contract.md)):

*   **2026-12-28 ([ADR-0046](../adr/0046-permissive-analysis-models.md) §6):** `BirdnetSettings.model` removed the retired `birdnet-2.4` enum value and changed its default to `auto` (`PATCH /settings/birdnet` answers `422 validation_failed` for `birdnet-2.4`).

## Fleet API

> **Status:** partial — the contract of [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md) (*accepted* on 2026-12-06). **AS-IS:** the fleet server implements its `core` operations, raises and resolves the alerts and sends their messages; which operations, is pinned in `central/fleet/tests/unit/test_contract_coverage.py`. The Fleet-Agent delivers to it in tests; no station reports yet.

The Fleet API is the contract of the fleet server: stations deliver their status reports to it, and the Console reads them from it.

*   **The contract:** [`fleet-openapi.yaml`](fleet-openapi.yaml) (OpenAPI 3.1). A report carries documents of the Station API; the file refers to their schemas in `openapi.yaml` and defines none of them again.
*   **Why it exists and what follows from it:** [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md).
*   **The services it describes:** [Fleet server](../services/fleet.md), built, its image serving the Console's build, and [Fleet-Agent](../services/fleet_agent.md), built; the fleet agent runs in the system tests.
*   **The shapes:** `silvasonic.core.schemas.fleet`. `packages/core/tests/unit/test_fleet_schemas.py` fails when the shapes and the contract name different fields, or when the contract's example is not a valid report. The fleet server's integration tests validate every answer against the file.

Its operations carry the two markers above. `x-required-role` has one more value, `station`: the role of a station token, which may deliver reports and nothing else.

## Station API reference

<swagger-ui src="openapi.yaml"/>
