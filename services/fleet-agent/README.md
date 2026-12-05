# silvasonic-fleet-agent

> **Status:** Partial (fleet stage 1; the roadmap assigns the version) · **Tier:** 1, optional (compose profile `fleet`) · **Instances:** Single · **Port:** 9300 (health, internal only)
>
> 📋 **User Stories:** n/a

**AS-IS:** Reads the Station API once a minute, wraps what it read into one status report and posts it to a fleet server with the station token ([ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md), *proposed*). Built and tested against the contract; it has not yet run in the stack with a fleet server container.
**Target:** The report carries the station's own alerts (`GET /alerts`) once that route is on `dev`. Plan and progress: [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md).

---

## 1. The Problem / The Gap

*   Nothing outside a station knows how it is doing. A station that has stopped recording says so only to someone who opens its own interface.
*   A station sits behind a router, so a server cannot ask it. The station has to speak first.

## 2. User Benefit

*   The owner of several stations sees all of them in one place and gets a message when one falls silent or a microphone stops recording.
*   A station without a fleet server does not run this service and pays nothing for it.

## 3. Core Responsibilities

### Inputs

*   The Station API on the internal network: `GET /api/v1/station`, `/station/status`, `/microphones` (every page), `/storage` and `/stats/detections/timeline` with `bucket=day` from the station's midnight seven days ago.
*   Its configuration from the environment: the fleet server's address and the station token.

### Processing

*   Each part of the report is the document the Station API served, checked against the shape the contract names for it. A part that cannot be read, or that does not have that shape, is `null`. Fields a newer Station API adds pass through unchanged.
*   The `station` document is remembered: when it cannot be read, the last one stands in, so a report always carries an identity. Before it has been read once, no report is built.
*   The location leaves with two decimals (about a kilometre) and without its elevation (ADR-0047 §2.5).
*   The daily timeline is read every 15 minutes, not every interval; a failed read is tried again at the next turn.
*   One attempt per interval, no queue. A report that does not arrive is dropped and counted; the next carries the count (`dropped_count`) and the count starts again at zero once one arrives.

### Outputs

*   `POST /api/v1/reports` to the fleet server ([Fleet API](../../docs/api/index.md#fleet-api)).
*   Its health endpoint, the heartbeat (`delivered_at`, `dropped_count`, `last_outcome`) and log lines. Nothing is written to disk or to the database.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                  |
| ---------------- | ----------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment; a change needs a restart)                     |
| **DB Access**    | No                                                                            |
| **Concurrency**  | Event Loop: one turn at a time, one request at a time                         |
| **State**        | In memory only: the last `station` document, the count of dropped reports     |
| **Privileges**   | Rootless; no Podman socket, no device, no volume                              |
| **Resources**    | Low: `128m`, `0.1` CPU                                                        |
| **QoS Priority** | `oom_score_adj=300`, as every container compose starts (ADR-0020): above the Recorder, below the analysis workers (`500`) the Controller starts |

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)

| Variable / Mount                       | Description                                                                 | Default / Example           |
| -------------------------------------- | --------------------------------------------------------------------------- | --------------------------- |
| `SILVASONIC_FLEET_URL`                 | Address of the fleet server. Without it `scripts/compose.py` leaves the profile `fleet` off and the service does not run | `https://fleet.example.org` |
| `SILVASONIC_FLEET_TOKEN`               | The station token (`sft_…`), created on the fleet server. **A secret**: never logged, never shown in an error | — |
| `SILVASONIC_FLEET_REPORT_INTERVAL_S`   | Seconds between reports, ±10 % jitter; at least 60                          | `60`                        |
| `SILVASONIC_FLEET_ALLOW_HTTP`          | Accept `http://` for a server in the station's own network: a loopback or private address, `localhost`, or a name without a dot: a home machine in the LAN, or a desk test | `false` |
| `SILVASONIC_FLEET_STATION_API_URL`     | The Station API as this container reaches it (pinned in `compose.yml`)      | `http://api:8000`           |
| `SILVASONIC_FLEET_AGENT_PORT`          | Port of the health endpoint (pinned in `compose.yml`)                       | `9300`                      |
| `SILVASONIC_REDIS_URL`                 | Redis for the heartbeat                                                     | `redis://redis:6379/0`      |

No mounts. The container gets these variables and no others: `compose.yml` names each one and takes its value from `.env`, so the station's keys and passwords there stay out of the one container that connects to the internet.

### Application Settings (Dynamic)

None. When the Station app can write settings, address and token move into a `fleet` settings section (ADR-0047 §2.4).

## 6. Technology Stack

*   **HTTP client:** `httpx`, one client for the Station API and one long-lived client for the fleet server.
*   **Shapes:** the parts of `StationReport` in `silvasonic.core.schemas.fleet` (AGENTS.md §8), used to check what the Station API served, never to rebuild it.
*   **Lifecycle:** `SilvaService` (ADR-0019): structured logging, health endpoint, heartbeat, graceful shutdown.

## 7. Out of Scope

*   **Does NOT** read the database, Redis (beyond its heartbeat) or the filesystem: it is a client of `/api/v1` (ADR-0032).
*   **Does NOT** send audio, clips, detections, species or log lines.
*   **Does NOT** accept anything from the fleet server: no commands, no settings, no updates.
*   **Does NOT** buffer reports on disk or in memory.
*   **Does NOT** upload recordings; that stays the Cloud-Sync-Worker of the Processor.

## 8. Implementation Details (Domain Specific)

*   **The answers of the fleet server.** `204` delivered. `401` and `409` (a token that is unknown, revoked or bound to another station) wait 15 minutes, since nothing changes before someone acts. `429` and `503` wait the `Retry-After` the server sends, but never less than the interval and at most 15 minutes: every turn reads the Station API, and a fault of the fleet must not make the station read its own API more often. Anything else, and no answer at all, waits the interval. Every one of them is a dropped report except `204`.
*   **Nothing ends the loop.** A turn that fails in any way is logged and the next one follows. A turn may take 50 seconds, reading and delivering included; one that takes longer is a lost report (`timeout`), so a server that answers a byte at a time cannot stop the loop. Of the server's answer only the first 64 KiB are read.
*   **Settings that do not do stop nothing.** With `SILVASONIC_FLEET_URL` set and the token missing or wrong, or a plain `http://` address that is not allowed, the service stays up, logs `fleet_agent.not_configured` once with the names of the refused settings (never a value), shows the same in the details of its health component `fleet`, and sends nothing. A container that exited would be restarted without pause. A failure is logged once when it starts (`fleet_agent.not_delivered`, with its reason and status) and once when it ends (`fleet_agent.delivering_again`, with the count of dropped reports); a Station API document likewise (`fleet_agent.read_failed`, `fleet_agent.read_recovered`).
*   **Health stays `ok` while the fleet server is unreachable.** The component `fleet` is not required: the agent is doing what it should, and the station has nothing to repair. Its details say why the last report did not arrive.
*   **Plain HTTP is refused** unless `ALLOW_HTTP` is set and the host is in the station's own network: the token would cross the internet readable.
*   **The jitter** of ±10 % keeps a fleet from answering a restart of its server in one wave.
*   **Before `GET /station/status` is on `dev`** (the Station API's own branch), `status` arrives as `null`, and the server judges the station from the rest.

## 9. References

*   [ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md) — Fleet Stage 1: Stations Report Their Status
*   [Fleet API contract](../../docs/api/index.md#fleet-api) · [`fleet-openapi.yaml`](../../docs/api/fleet-openapi.yaml)
*   [Fleet server](../fleet/README.md) — the service that receives the reports
*   [ADR-0020](../../docs/adr/0020-resource-limits-qos.md) — Resource Limits & QoS
*   [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md)
