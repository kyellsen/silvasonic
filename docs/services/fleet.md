# Fleet Server

> **Status:** partial — reports are accepted and can be read ([`services/fleet`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md)); judgement, messages, image and Console are not built · **Tier:** none: it runs on a server, not on a station · **Instances:** Single

> [!WARNING]
> **Docs-as-Code Trap:**
> This is a temporary **Planning Document**. When the service is implemented, do **NOT** copy this file into the source code as its `README.md`!
> Instead, strictly follow the format in `../../services/_template_readme.md` and the rules in `docs/STRUCTURE.md`. Once implemented, this file must be replaced by an abstract link-stub.

**TO-BE:** Receives the status reports of stations, keeps what they last said, serves it to the Console and sends a message when a station falls silent or a microphone stops recording ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md)).

---

## 1. The Problem / The Gap

*   Stations report ([Fleet-Agent](fleet_agent.md)); something has to listen, remember and notice when the reports stop.
*   The Console needs one address that answers for all stations of an owner.

## 2. User Benefit

*   One page shows every station: last contact, microphones recording, days until the disk is cleaned, recordings waiting for upload, clock, software version, detections of the day.
*   A message arrives within about a quarter of an hour when a station is silent or a microphone records nothing, and again when it is back.

## 3. Core Responsibilities

### Inputs

*   `POST /api/v1/reports` from stations, each with its station token.
*   Requests of the Console and of scripts under `/api/v1`.
*   Its own database file.

### Processing

*   Checks the token, binds it to the station of its first report, refuses a body that is too large or arrives too often, and accepts a repeated report once.
*   Replaces the station's last report, appends one row of numbers to the history and updates the counts per day.
*   Every 30 seconds it judges each station: silent, a microphone stalled, or neither. It raises and resolves alerts and sends one message for each change. After its own start it waits one silence period before it judges silence.
*   Once a day it deletes history rows older than 90 days.

### Outputs

*   The answers of the [Fleet API](../api/index.md#fleet-api), and the static files of the Console.
*   Messages through the configured channels.
*   Rows in its own database. It writes nowhere else and calls no station.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                 |
| ---------------- | ---------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment)                                              |
| **DB Access**    | Its own SQLite file (WAL), read-write. Never a station's database            |
| **Concurrency**  | Event Loop (FastAPI / Uvicorn) with one background task for the judgement    |
| **State**        | Stateful: the database file on a volume                                      |
| **Privileges**   | Rootless; one volume, no socket, no device                                   |
| **Resources**    | Low: `256m`, `0.5` CPU for a few dozen stations                              |
| **QoS Priority** | n/a on a server: no Recorder runs beside it. ADR-0020 governs stations       |

## 5. Configuration & Environment

| Variable / Mount                          | Description                                                             | Default / Example            |
| ----------------------------------------- | ----------------------------------------------------------------------- | ---------------------------- |
| `SILVASONIC_FLEET_SERVER_PORT`            | Port of the API and the Console inside the container                    | `8000`                       |
| `SILVASONIC_FLEET_SERVER_DB_PATH`         | The database file                                                       | `/data/fleet/fleet.db`       |
| `SILVASONIC_FLEET_SERVER_SILENT_AFTER_S`  | Seconds without a report until a station is silent                      | `900`                        |
| `SILVASONIC_FLEET_SERVER_STALLED_AFTER_S` | Seconds without a segment until a microphone is stalled                 | `900`                        |
| `SILVASONIC_FLEET_SERVER_NOTIFY_URLS`     | Channels for messages, one URL each; empty logs the message only        | —                            |
| `SILVASONIC_FLEET_SERVER_PUBLIC_URL`      | Address of the Console, for the link in a message                       | `https://fleet.example.org`  |
| `SILVASONIC_FLEET_SERVER_LANGUAGE`        | Language of the messages (`en`, `de`)                                   | `en`                         |
| `<volume>:/data/fleet:z`                  | Holds the database file                                                 | —                            |

The server terminates no TLS and asks no person for a password. A reverse proxy in front of it does both; what it has to do is in [Fleet Server Deployment](../deployment/fleet_server.md).

## 6. Technology Stack

*   **Framework:** `fastapi` on Uvicorn, with the HTTP plumbing of the `api` service (problem documents, request ids, paging). The server depends on the `silvasonic-api` package for it; in stage 2 it serves station resources with that package's routes.
*   **Database:** `sqlalchemy` async with `aiosqlite` through `silvasonic.core.database`, migrations as numbered SQL files ([ADR-0039](../adr/0039-schema-migrations.md)).
*   **Shapes:** `silvasonic.core.schemas.fleet` (AGENTS.md §8).
*   **Messages:** Apprise, one library for ntfy, e-mail and webhooks, each configured as a URL. The build confirms its licence and footprint first; the fallback is two senders of our own (ntfy over `httpx`, e-mail over the standard library).
*   **Console:** the static build of `web/`, copied into the image and served as files.
*   **No Redis:** logging and health from `silvasonic.core`, no heartbeat.

## 7. Open Questions & Future Ideas

*   Sessions, accounts and roles for people arrive with [ADR-0034](../adr/0034-authentication-and-authorization.md); until then one login at the reverse proxy holds every role.
*   Reminders while an alert stays active, and acknowledging one (reserved in the contract).
*   The history of reports as an API (reserved in the contract) and a live stream for the Console.
*   The engine for stage 2, when results arrive ([ADR-0037](../adr/0037-sqlite-station-database.md) names TimescaleDB as a fit).
*   How the image reaches a server: built there from a tagged checkout until CI publishes images (v0.14.0).

## 8. Out of Scope

*   **Does NOT** store audio, clips, detections or species, and does not relay audio ([ADR-0038](../adr/0038-connection-classes-and-upload-path.md)).
*   **Does NOT** call, configure or update a station.
*   **Does NOT** terminate TLS or authenticate people in stage 1.
*   **Does NOT** run on a station.

## 9. References

*   [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md) — Fleet Stage 1: Stations Report Their Status
*   [Fleet API contract](../api/index.md#fleet-api) · [`fleet-openapi.yaml`](../api/fleet-openapi.yaml)
*   [Fleet Server Deployment](../deployment/fleet_server.md) — what a server has to provide
*   [Fleet-Agent](fleet_agent.md) — the service that reports
*   [Milestone: Fleet Stage 1](../development/milestones/milestone_fleet_stage_1.md)
