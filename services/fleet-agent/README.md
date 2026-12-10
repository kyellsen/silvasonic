# silvasonic-fleet-agent

> **Status:** Partial (fleet stage 1; the roadmap assigns the version) · **Tier:** 1, optional (compose profile `fleet`) · **Instances:** Single · **Port:** 9300 (health, internal only)
>
> 📋 **User Stories:** n/a

**AS-IS:** Reads the Station API once a minute (optionally authenticating with a read-only `Authorization: Bearer` token from `SILVASONIC_FLEET_STATION_TOKEN_PATH`, [ADR-0034 §5.2](../../docs/adr/0034-authentication-and-authorization.md)), wraps what it read into one status report and posts it to a fleet server with the fleet station token ([ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md)). Built and tested against the contract, and in the system tests with the Station API's image in front of a fleet server container (`tests/system/test_fleet_reporting.py`).
**TO-BE:** Once Station API authentication enforcement and the Stage 2 native service units are deployed, the Station API issues and atomically rotates its station-owned `viewer` token file and the fleet-agent unit points `SILVASONIC_FLEET_STATION_TOKEN_PATH` at it (ADR-0034 §5.2). Plan and progress: [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md).

---

## 1. The Problem / The Gap

*   Nothing outside a station knows how it is doing. A station that has stopped recording says so only to someone who opens its own interface.
*   A station sits behind a router, so a server cannot ask it. The station has to speak first.

## 2. User Benefit

*   The owner of several stations sees all of them in one place and gets a message when one falls silent or a microphone stops recording.
*   A station without a fleet server does not run this service and pays nothing for it.

## 3. Core Responsibilities

### Inputs

*   The Station API on the internal network: `GET /api/v1/station`, `/station/status`, `/microphones` (every page), `/storage`, `/stats/detections/timeline` with `bucket=day` from the station's midnight seven days ago, and `/alerts` (every page).
*   Its configuration from the environment: the fleet server's address, the fleet station token, and optionally `SILVASONIC_FLEET_STATION_TOKEN_PATH` for the station-owned Station API Bearer token file (ADR-0034 §5.2).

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
| **State**        | In memory only: the last `station` document, the cached Station API Bearer token (when configured), the count of dropped reports |
| **Privileges**   | Rootless; no Podman socket, no device (**TO-BE:** read-only access to the Station API's station-owned token file only) |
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
| `SILVASONIC_FLEET_STATION_TOKEN_PATH`  | Path to the station-owned read-only Station API token file (`sst_…`, [ADR-0034 §5.2](../../docs/adr/0034-authentication-and-authorization.md)). Empty or whitespace-only values are treated as unset, and the agent omits `Authorization`. Because the path is a setting, the Stage 2 native unit can point it at its own runtime path | Unset (`None`; e.g. `/run/silvasonic/api/fleet-agent.token`) |
| `SILVASONIC_FLEET_AGENT_PORT`          | Port of the health endpoint (pinned in `compose.yml`)                       | `9300`                      |
| `SILVASONIC_REDIS_URL`                 | Redis for the heartbeat                                                     | `redis://redis:6379/0`      |

**AS-IS:** No volumes are mounted in `compose.yml` yet, and `SILVASONIC_FLEET_STATION_TOKEN_PATH` defaults to unset so existing unauthenticated stacks stay green. The container gets the variables named in `compose.yml` and no others, so the station's keys and passwords stay out of the one service that connects to the internet.
**TO-BE:** Once Station API authentication is enforced (Half B / Stage 2 native units), the fleet-agent unit sets `SILVASONIC_FLEET_STATION_TOKEN_PATH` to the read-only token file written by the Station API (ADR-0034 §5.2).

### Application Settings (Dynamic)

None. When the Station app can write settings, address and token move into a `fleet` settings section (ADR-0047 §2.4).

## 6. Technology Stack

*   **HTTP client:** `httpx`, one client for the Station API and one long-lived client for the fleet server.
*   **Shapes:** the parts of `StationReport` in `silvasonic.core.schemas.fleet` (AGENTS.md §8), used to check what the Station API served, never to rebuild it.
*   **Lifecycle:** `SilvaService` (ADR-0019): structured logging, health endpoint, heartbeat, graceful shutdown.

## 7. Out of Scope

*   **Does NOT** read the database, Redis (beyond its heartbeat) or station data on the filesystem (apart from the optional read-only Station API token file named by `SILVASONIC_FLEET_STATION_TOKEN_PATH`): it is a client of `/api/v1` (ADR-0032, ADR-0034 §5.2).
*   **Does NOT** send audio, clips, detections, species or log lines.
*   **Does NOT** accept anything from the fleet server: no commands, no settings, no updates.
*   **Does NOT** buffer reports on disk or in memory.
*   **Does NOT** upload recordings; that stays the Cloud-Sync-Worker of the Processor.

## 8. Implementation Details (Domain Specific)

*   **Station API Bearer authentication & one-shot `401` re-read (AS-IS / TO-BE).**
    *   **AS-IS:** When `SILVASONIC_FLEET_STATION_TOKEN_PATH` is set, the collector opens the file with `O_RDONLY | O_NONBLOCK | O_NOFOLLOW`, checks `S_ISREG`, reads at most 4096 bytes, decodes UTF-8, strips surrounding whitespace, caches the token in memory, and sends `Authorization: Bearer <token>` on every Station API `GET` request. If the setting is unset or the file is missing, empty, symlinked, non-regular, oversized, malformed, or unreadable, the collector omits `Authorization` cleanly and (when a path was configured) logs `fleet_agent.station_token_unavailable` with the path and error reason — never logging token contents or prefixes. When any Station API `GET` returns HTTP `401` and `SILVASONIC_FLEET_STATION_TOKEN_PATH` is configured, the collector re-reads the path from disk (picking up a new inode written via `os.replace()` when the API rotates its token on restart) and, if a non-empty token is read, retries that request **exactly once** with the refreshed Bearer header. If the retry also returns `401` or the file is unavailable, it stops retrying and surfaces the failure through `fleet_agent.read_failed` without logging any token value.
    *   **TO-BE:** When Station API authentication is enforced and Stage 2 native service units are in place, the Station API writes and rotates the token file on every start and the fleet-agent unit configures `SILVASONIC_FLEET_STATION_TOKEN_PATH` to point at it (ADR-0034 §5.2).
*   **The answers of the fleet server.** `204` delivered. `401` and `409` (a token that is unknown, revoked or bound to another station) wait 15 minutes, since nothing changes before someone acts. `429` and `503` wait the `Retry-After` the server sends, but never less than the interval and at most 15 minutes: every turn reads the Station API, and a fault of the fleet must not make the station read its own API more often. Anything else, and no answer at all, waits the interval. Every one of them is a dropped report except `204`.
*   **Nothing ends the loop.** A turn that fails in any way is logged and the next one follows. A turn may take 50 seconds, reading and delivering included; one that takes longer is a lost report (`timeout`), so a server that answers a byte at a time cannot stop the loop. Of the server's answer only the first 64 KiB are read.
*   **Settings that do not do stop nothing.** With `SILVASONIC_FLEET_URL` set and the token missing or wrong, or a plain `http://` address that is not allowed, the service stays up, logs `fleet_agent.not_configured` once with the names of the refused settings (never a value), shows the same in the details of its health component `fleet`, and sends nothing. A container that exited would be restarted without pause. A failure is logged once when it starts (`fleet_agent.not_delivered`, with its reason and status) and once when it ends (`fleet_agent.delivering_again`, with the count of dropped reports); a Station API document likewise (`fleet_agent.read_failed`, `fleet_agent.read_recovered`).
*   **Health stays `ok` while the fleet server is unreachable.** The component `fleet` is not required: the agent is doing what it should, and the station has nothing to repair. Its details say why the last report did not arrive.
*   **Plain HTTP is refused** unless `ALLOW_HTTP` is set and the host is in the station's own network: the token would cross the internet readable.
*   **The jitter** of ±10 % keeps a fleet from answering a restart of its server in one wave.

## 9. References

*   [ADR-0034](../../docs/adr/0034-authentication-and-authorization.md) — Authentication and Authorization (§5.2: station-owned fleet-agent token)
*   [ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md) — Fleet Stage 1: Stations Report Their Status
*   [Fleet API contract](../../docs/api/index.md#fleet-api) · [`fleet-openapi.yaml`](../../docs/api/fleet-openapi.yaml)
*   [Fleet server](../fleet/README.md) — the service that receives the reports
*   [ADR-0020](../../docs/adr/0020-resource-limits-qos.md) — Resource Limits & QoS
*   [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md)
