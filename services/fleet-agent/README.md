# silvasonic-fleet-agent

> **Status:** partial (fleet stage 1; native systemd support ready under ADR-0042) · **Tier:** 1, optional (`silvasonic-fleet-agent.service` / compose profile `fleet`) · **Instances:** Single · **Port:** none (native unit with `SILVASONIC_HEALTH_HTTP_ENABLED=false`; legacy container fallback `9300`)
>
> 📋 **User Stories:** n/a

**AS-IS:** Reads the Station API once a minute (optionally authenticating with a read-only `Authorization: Bearer` token from `SILVASONIC_FLEET_STATION_TOKEN_PATH`, [ADR-0034 §5.2](../../docs/adr/0034-authentication-and-authorization.md)), wraps what it read into one status report and posts it to a fleet server with the fleet station token (`sft_…`, loaded from systemd `$CREDENTIALS_DIRECTORY/fleet-token` via `LoadCredential=fleet-token` or `SILVASONIC_FLEET_TOKEN`, [ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md), [ADR-0042 §2.4 & §2.10](../../docs/adr/0042-native-units-rust-first.md)). Supports native systemd operation with zero listening TCP ports (`SILVASONIC_HEALTH_HTTP_ENABLED=false`), no Redis (`SILVASONIC_REDIS_URL=""`), atomic `status.json` heartbeats with `version`, and `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`), while keeping container env defaults working under Ruling E-5.
**TO-BE:** See [§5 Configuration & Environment](#5-configuration--environment) for Stage 2 native unit wiring (`silvasonic-fleet-agent.service` and `LoadCredential=fleet-token:<path>`). Stage 4 adopts explicit `protocol_version: 1` emission on `fleet-report` (ADR-0042 §5 Open Point 9). Plan and progress: [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md).

---

## 1. The Problem / The Gap

*   Nothing outside a station knows how it is doing. A station that has stopped recording says so only to someone who opens its own interface.
*   A station sits behind a router, so a server cannot ask it. The station has to speak first.

## 2. User Benefit

*   The owner of several stations sees all of them in one place and gets a message when one falls silent or a microphone stops recording.
*   A station without a fleet server does not run this service and pays nothing for it.

## 3. Core Responsibilities

### Inputs

*   The Station API on the internal network: `GET /api/v1/station`, `/station/status`, `/microphones` (every page), `/storage`, `/stats/detections/timeline` with `bucket=day` and `include_categories=true` from the station's midnight seven days ago, and `/alerts` (every page).
*   Its configuration from the environment: the fleet server's address, the fleet station token, and optionally `SILVASONIC_FLEET_STATION_TOKEN_PATH` for the station-owned Station API Bearer token file (ADR-0034 §5.2).

### Processing

*   Each part of the report is the document the Station API served, checked against the shape the contract names for it. A part that cannot be read, or that does not have that shape, is `null`. Fields a newer Station API adds pass through unchanged.
*   The `station` document is remembered: when it cannot be read, the last one stands in, so a report always carries an identity. Before it has been read once, no report is built.
*   The location leaves with two decimals (about a kilometre) and without its elevation (ADR-0047 §2.5).
*   The daily timeline is read every 15 minutes, not every interval; a failed read is tried again at the next turn. Its `from` timestamp is ceiled to the next whole UTC hour (from midnight seven days ago in the station's time zone) and every daily timeline request asks for per-category counts (`include_categories=true`), while hourly active-model probes do not. While two models of one analyzer are in the 7-day window, the timeline holds the active (most recently producing) model of each conflicting analyzer combined with the other analyzers' counts and per-category counts in that window, without adding up two models of the same analyzer (if any contributing document lacks `categories` on a day, the merged day omits `categories` rather than showing half). A station whose time zone is not a whole number of hours from UTC gets no day timeline yet.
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

### Infrastructure (Native systemd Credentials & Environment Variables)

| Variable / Credential                  | Description                                                                 | Default / Example           |
| -------------------------------------- | --------------------------------------------------------------------------- | --------------------------- |
| `LoadCredential=fleet-token` (`$CREDENTIALS_DIRECTORY/fleet-token`) | **Native systemd secret delivery (ADR-0042 §2.4, §2.10, Ruling E-4):** read-only credential file delivered by systemd into `$CREDENTIALS_DIRECTORY/fleet-token` (copied from the host's root-only mode-`0600` source file) containing the fleet server station token (`sft_…`, trailing whitespace/newline stripped). Takes precedence over `SILVASONIC_FLEET_TOKEN` when present; unreadable or invalid credentials never fall back to the environment and never leak secret bytes, keeping the service alive in degraded state reporting the reason in `status.json` | `$CREDENTIALS_DIRECTORY/fleet-token` (bridged by unit `LoadCredential=fleet-token:<path>`) |
| `SILVASONIC_FLEET_URL`                 | Address of the fleet server (`/etc/silvasonic/fleet.env` on native stations; without it in compose, `scripts/compose.py` leaves profile `fleet` off) | `https://fleet.example.org` |
| `SILVASONIC_FLEET_TOKEN`               | Fallback environment variable for the fleet server station token (`sft_…`) used by container tests and local dev under Ruling E-5 (never stored in `/etc/silvasonic/station.env`). **A secret**: never logged, never shown in an error | — |
| `SILVASONIC_FLEET_REPORT_INTERVAL_S`   | Seconds between reports, ±10 % jitter; at least 60                          | `60`                        |
| `SILVASONIC_FLEET_ALLOW_HTTP`          | Accept `http://` for a server in the station's own network: a loopback or private address, `localhost`, or a name without a dot: a home machine in the LAN, or a desk test | `false` |
| `SILVASONIC_FLEET_STATION_API_URL`     | Station API base URL. Native systemd units poll loopback `http://127.0.0.1:8000` (with outbound proxy env ignored); container default remains `http://api:8000` until cut-over (Ruling E-5) | `http://api:8000` (native unit: `http://127.0.0.1:8000`) |
| `SILVASONIC_FLEET_STATION_TOKEN_PATH`  | Path to the station-owned read-only Station API `viewer` token file (`sst_…`, [ADR-0034 §5.2](../../docs/adr/0034-authentication-and-authorization.md)) written and atomically rotated by `services/api` at `SILVASONIC_API_FLEET_TOKEN_PATH` (mode `0600`, trailing `\n`). Empty or whitespace-only values are treated as unset, and the agent omits `Authorization` | Unset (`None`; e.g. `/run/silvasonic/api/fleet-agent.token`) |
| `SILVASONIC_HEALTH_HTTP_ENABLED`       | Set `false` on native systemd units so `fleet-agent` binds **zero** listening TCP ports and reports health exclusively via `status.json` and `sd_notify` (`Type=notify`, `WatchdogSec=120s`) | `true` (native unit: `false`) |
| `SILVASONIC_FLEET_AGENT_PORT`          | Legacy HTTP `/healthy` port (used only while `SILVASONIC_HEALTH_HTTP_ENABLED=true`) | `9300`                      |
| `SILVASONIC_REDIS_URL`                 | Redis for legacy heartbeats; set to `""` on native systemd units to disable Redis completely | `redis://localhost:6379/0` (native unit: `""`) |
| `SILVASONIC_RUNTIME_PATH`              | Runtime directory holding atomic `/run/silvasonic/fleet-agent/status.json` (when unset, no `status.json` is written) | Unset (`None`; native unit: `/run/silvasonic`) |
| `SILVASONIC_RELEASE_VERSION`           | Optional canonical release identifier (`<version>+<short_sha>`) emitted as top-level `version` in `status.json` | Unset (`None`) |

**AS-IS:** Both secret-file readers (`$CREDENTIALS_DIRECTORY/fleet-token` for the fleet server `sft_…` token in `settings.py`, and `SILVASONIC_FLEET_STATION_TOKEN_PATH` for the local Station API `sst_…` token in `collect.py`) accept the mode-`0600`, single-line + trailing-`\n` file format produced by the API's secret writer (`services/api/src/silvasonic/api/auth/tokens.py`), while keeping prefixes strictly separated (`sft_` for the fleet server vs `sst_` for the local Station API so a local API token is never accepted as a fleet server credential). Container defaults (`SILVASONIC_FLEET_TOKEN`, `http://api:8000`, HTTP health on `9300`) remain active under Ruling E-5 until cut-over.
**TO-BE:** On a native station (ADR-0042 §2.4, §2.10), `silvasonic-fleet-agent.service` runs as `User=silvasonic` with `Type=notify`, `WatchdogSec=120s` (turn timeout `50 s` stays safely below the `60 s` liveness window), `SILVASONIC_HEALTH_HTTP_ENABLED=false`, `SILVASONIC_REDIS_URL=""`, and `SILVASONIC_FLEET_STATION_API_URL=http://127.0.0.1:8000`. The unit's `LoadCredential=fleet-token:<path>` bridges the root-only `0600` fleet-server token file (`sft_…`, e.g. `/etc/silvasonic/fleet-token`) into `$CREDENTIALS_DIRECTORY/fleet-token` without putting secrets in `/etc/silvasonic/station.env` or `/etc/silvasonic/fleet.env`; separately, for local Station API authentication, the Station API writes its rotating `sst_…` viewer token to `SILVASONIC_API_FLEET_TOKEN_PATH` (e.g. `/run/silvasonic/api/fleet-agent.token`) and the unit points `SILVASONIC_FLEET_STATION_TOKEN_PATH` at that path so `Collector` picks up atomic rotations on HTTP `401` (whereas `LoadCredential=` snapshots a static file once at unit start).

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
    *   **TO-BE:** See [§5 Configuration & Environment](#5-configuration--environment) for Stage 2 native unit token provisioning and rotation.
*   **The answers of the fleet server.** `204` delivered. `401` and `409` (a token that is unknown, revoked or bound to another station) wait 15 minutes, since nothing changes before someone acts. `429` and `503` wait the `Retry-After` the server sends, but never less than the interval and at most 15 minutes: every turn reads the Station API, and a fault of the fleet must not make the station read its own API more often. Anything else, and no answer at all, waits the interval. Every one of them is a dropped report except `204`.
*   **Nothing ends the loop.** A turn that fails in any way is logged and the next one follows. A turn may take 50 seconds, reading and delivering included; one that takes longer is a lost report (`timeout`), so a server that answers a byte at a time cannot stop the loop. Of the server's answer only the first 64 KiB are read.
*   **Settings that do not do stop nothing.** With `SILVASONIC_FLEET_URL` set and the token missing or wrong, or a plain `http://` address that is not allowed, the service stays up, logs `fleet_agent.not_configured` once with the names of the refused settings (never a value), shows the same in the details of its health component `fleet`, and sends nothing. A container that exited would be restarted without pause. A failure is logged once when it starts (`fleet_agent.not_delivered`, with its reason and status) and once when it ends (`fleet_agent.delivering_again`, with the count of dropped reports); a Station API `5xx` or connection error likewise (`fleet_agent.read_failed`, `fleet_agent.read_recovered`), while any `4xx` from the Station API is logged once per cycle with its HTTP `status` and response `detail` (truncated to 300 characters).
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
