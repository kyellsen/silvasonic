# silvasonic-api

> **Status:** Partial (since v0.10.0) · **Tier:** 1 · **Instances:** Single · **Port:** 8000
>
> 📋 **User Stories:** [api.md](../../docs/user_stories/api.md)

**AS-IS:** Serves a read-only slice of the [Station API contract](../../docs/api/index.md) under `/api/v1`: meta, station identity, microphones, recordings, detections, species, statistics and storage, as JSON read from the station database. No media, no writes, no event streams, no sign-in.
**Target:** The whole contract of [ADR-0032](../../docs/adr/0032-api-first-station-contract.md): writes to desired state, media, Server-Sent Events, and authentication with roles ([ADR-0034](../../docs/adr/0034-authentication-and-authorization.md)). Milestone: [v0.10.0](../../docs/development/milestones/milestone_0_10_0.md).

> [!WARNING]
> **AS-IS (temporary): no authentication of its own.** The API publishes its port only on `SILVASONIC_INTERNAL_BIND_ADDRESS` (default `127.0.0.1`) and is reached from the network only through the Gateway, behind the Gateway's basic auth like every other web route. This holds until ADR-0034 is implemented; do not expose the port otherwise.

---

## 1. The Problem / The Gap

*   Every interface so far read the database, Redis and the filesystem directly, and broke when they changed.
*   A dashboard, a fleet server or a script had no stable way to read a station.

## 2. User Benefit

*   One address answers the questions about the station's data, for people and programs alike, in the domain terms of the contract (recording, detection, species, microphone), never tables or paths.
*   The dashboard (v0.11.0) can be built against the contract while the core behind it changes.

## 3. Core Responsibilities

### Inputs

*   HTTP requests under `/api/v1`, routed by the Gateway (`/api/`).
*   The station database, read-only (SQLite, ADR-0037).
*   The filesystem of the Recorder workspace, read-only, for its disk usage.

### Processing

*   Translates rows into the resources of the contract; storage paths become URLs.
*   Computes the defined aggregations: species statistics, summary, detection timeline and heatmap (from the hourly rollups), storage forecast.
*   Answers every error as an RFC 9457 problem document with a stable `code`; every response carries `X-Request-Id`.

### Outputs

*   JSON responses. Nothing is written: not to the database, not to Redis beyond the service's own heartbeat, not to disk.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                 |
| ---------------- | ---------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment; settings rows are read per request)          |
| **DB Access**    | Read-Only (`query_only`, lock-free WAL snapshots)                            |
| **Concurrency**  | Event Loop (FastAPI / Uvicorn)                                               |
| **State**        | Stateless                                                                    |
| **Privileges**   | Rootless; no Podman socket, no device access                                 |
| **Resources**    | Low                                                                          |
| **QoS Priority** | `oom_score_adj=300` — Tier 1, above the Recorder (ADR-0020 §2.3); recording never depends on the API |

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)

| Variable / Mount                                 | Description                                                    | Default / Example              |
| ------------------------------------------------ | -------------------------------------------------------------- | ------------------------------ |
| `SILVASONIC_API_PORT`                            | Host port; `compose.yml` pins the container port to `8000`     | `8000`                         |
| `SILVASONIC_DB_PATH`                             | Station database file (SQLite)                                 | `/data/database/silvasonic.db` |
| `SILVASONIC_API_STORAGE_PATH`                    | A path on the recordings' filesystem, measured for storage use | `/data/recorder`               |
| `SILVASONIC_REDIS_URL`                           | Redis for the heartbeat                                        | `redis://redis:6379/0`         |
| `${SILVASONIC_WORKSPACE_PATH}/database`          | Database directory (read-write mount: SQLite keeps its WAL there) | `/data/database`            |
| `${SILVASONIC_WORKSPACE_PATH}/recorder:ro`       | Recorder workspace, read-only (Consumer Principle)             | `/data/recorder`               |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

## 6. Technology Stack

*   **Framework:** `fastapi` on Uvicorn, with the `ServiceContext` lifespan (ADR-0019) for logging, heartbeat and resource metrics.
*   **Database:** `sqlalchemy` async with `aiosqlite`, through `silvasonic.core.database` (read-only engine).
*   **Shapes:** the response models in `silvasonic.core.schemas.api` (AGENTS.md §8).
*   **Contract tests:** `jsonschema` checks every implemented response against `docs/api/openapi.yaml`.

## 7. Out of Scope

*   **Does NOT** authenticate or authorise (yet; ADR-0034).
*   **Does NOT** write: no desired state, no review of detections, no settings.
*   **Does NOT** serve media yet; the URLs in its responses name where media will be served.
*   **Does NOT** start, stop or inspect containers (Controller's job), render HTML or terminate TLS (Gateway's job).
*   **Does NOT** touch audio capture; recording continues when the API is down.

## 8. Implementation Details (Domain Specific)

*   **Which operations exist** is pinned by `tests/unit/test_contract_coverage.py`: adding or removing one fails that test until its list is updated, so the gap to the contract stays visible.
*   **Statistics from rollups.** The detection timeline, the heatmap and the summary's detection counts read `detection_rollups` (ADR-0037), which survive detection retention. An hourly counter cannot answer a `min_confidence` filter, a `from`/`to` inside an hour, or a time zone whose offset is not whole hours; those requests are refused with `422` (`not_supported`, `not_on_hour`) instead of approximated. The rollups count detections later rejected in review.
*   **Species statistics from detections.** They need exact times, confidence and the review, so they come from `detections` and cover only the detections retention has kept.
*   **Answered from the database alone.** A microphone's recording state is `stopped` when the database says so (switched off, not enrolled, disconnected) and `unknown` otherwise; live status from the heartbeats is a later step. The station's time zone is UTC and its language English until they become settings.
*   **Paging** is by cursor (keyset): stable while new rows arrive, cost independent of the page.

## 9. References

*   [Station API contract](../../docs/api/index.md) · [`openapi.yaml`](../../docs/api/openapi.yaml)
*   [ADR-0032](../../docs/adr/0032-api-first-station-contract.md) — API-First Station Contract
*   [ADR-0033](../../docs/adr/0033-unified-naming-and-global-identifiers.md) — Unified Naming and Global Identifiers
*   [ADR-0037](../../docs/adr/0037-sqlite-station-database.md) — SQLite station database
*   [Port Allocation](../../docs/arch/port_allocation.md)
