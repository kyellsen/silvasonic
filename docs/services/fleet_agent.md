# Fleet-Agent

> **Status:** planned - Not implemented · **Tier:** 1 · **Instances:** Single, optional (compose profile `fleet`)

> [!WARNING]
> **Docs-as-Code Trap:**
> This is a temporary **Planning Document**. When the service is implemented, do **NOT** copy this file into the source code as its `README.md`!
> Instead, strictly follow the format in `../../services/_template_readme.md` and the rules in `docs/STRUCTURE.md`. Once implemented, this file must be replaced by an abstract link-stub.

**TO-BE:** Reports the station's status to a fleet server once a minute, so that a station that falls silent or stops recording is noticed from outside ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md)).

---

## 1. The Problem / The Gap

*   Nothing outside a station knows how it is doing. A station that has stopped recording says so only to someone who opens its own interface.
*   A station sits behind a router, so a server cannot ask it. The station has to speak first.

## 2. User Benefit

*   The owner of several stations sees all of them in one place and gets a message when one needs attention.
*   A station without a fleet server does not run this service and pays nothing for it.

## 3. Core Responsibilities

### Inputs

*   The Station API on the internal network: `GET /station`, `/station/status`, `/microphones`, `/storage` and `/stats/detections/timeline` with `bucket=day`.
*   Its configuration from the environment: the fleet server's address and the station token.

### Processing

*   Every interval it reads those documents, rounds the location (ADR-0047 §2.5), wraps them into one `StationReport` (`silvasonic.core.schemas.fleet`) and sends it. The daily timeline is read again every 15 minutes, not every interval.
*   A document it cannot read becomes `null` in the report. It keeps the last `station` document in memory, so a report always carries an identity.
*   It makes one attempt per interval and keeps no queue. A report it cannot deliver is dropped and counted; the next report carries the count (`dropped_count`).
*   It obeys `Retry-After`, retries every 15 minutes after `401`, and never exits on its own.

### Outputs

*   `POST /api/v1/reports` to the fleet server ([Fleet API](../api/index.md#fleet-api)).
*   Its health endpoint and log lines. Nothing is written to disk and nothing to the database.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                              |
| ---------------- | ------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment; a change needs a restart)                 |
| **DB Access**    | No                                                                        |
| **Concurrency**  | Event Loop (one timer, one request at a time)                             |
| **State**        | In memory only: the last `station` document and the count of dropped reports |
| **Privileges**   | Rootless; no Podman socket, no device access, no volume                   |
| **Resources**    | Low: `128m`, `0.1` CPU                                                    |
| **QoS Priority** | `oom_score_adj=500` — expendable (ADR-0020); recording never depends on it |

## 5. Configuration & Environment

| Variable / Mount                       | Description                                                                 | Default / Example           |
| -------------------------------------- | --------------------------------------------------------------------------- | --------------------------- |
| `SILVASONIC_FLEET_URL`                 | Address of the fleet server. Without it the service does not start          | `https://fleet.example.org` |
| `SILVASONIC_FLEET_TOKEN`               | The station token (`sft_…`), created on the fleet server                    | —                           |
| `SILVASONIC_FLEET_REPORT_INTERVAL_S`   | Seconds between reports, ±10 % jitter; at least 60                          | `60`                        |
| `SILVASONIC_FLEET_ALLOW_HTTP`          | Accept `http://` for a loopback or private address (desk test only)         | `false`                     |
| `SILVASONIC_FLEET_STATION_API_URL`     | The Station API as this container reaches it                                | `http://api:8000`           |
| `SILVASONIC_FLEET_AGENT_PORT`          | Health endpoint port                                                        | `9300`                      |

No mounts.

## 6. Technology Stack

*   **HTTP client:** `httpx` (already the repository's client), one long-lived connection to the fleet server.
*   **Shapes:** `silvasonic.core.schemas.fleet` and the station shapes in `silvasonic.core.schemas.api` (AGENTS.md §8).
*   **Lifecycle:** `SilvaService` (ADR-0019), like every Python service.

## 7. Open Questions & Future Ideas

*   When the Station API authenticates ([ADR-0034](../adr/0034-authentication-and-authorization.md)), this service needs a `viewer` token that no person created.
*   When the Station app can write settings, address and token move into a `fleet` settings section and the service becomes a module the Controller manages (ADR-0013).
*   The report interval follows the connection class once [ADR-0038](../adr/0038-connection-classes-and-upload-path.md) is built; request compression arrives with it.
*   Stage 2 sends results through the same service.

## 8. Out of Scope

*   **Does NOT** read the database, Redis or the filesystem: it is a client of `/api/v1` (ADR-0032).
*   **Does NOT** send audio, clips, detections, species or log lines.
*   **Does NOT** accept anything from the fleet server: no commands, no settings, no updates.
*   **Does NOT** buffer reports on disk.
*   **Does NOT** upload recordings; that stays the Cloud-Sync-Worker of the Processor.

## 9. References

*   [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md) — Fleet Stage 1: Stations Report Their Status
*   [Fleet API contract](../api/index.md#fleet-api) · [`fleet-openapi.yaml`](../api/fleet-openapi.yaml)
*   [Fleet server](fleet.md) — the service that receives the reports
*   [Milestone: Fleet Stage 1](../development/milestones/milestone_fleet_stage_1.md)
