# silvasonic-fleet

> **Status:** Partial (fleet stage 1; the roadmap assigns the version) · **Tier:** none: it runs on a server, not on a station · **Instances:** Single · **Ports:** 8000 (public), 8001 (reading and administration, loopback)
>
> 📋 **User Stories:** n/a

**AS-IS:** Accepts the status reports of stations, keeps what each last said, serves it under `/api/v1`, tracks station registration and lifecycle (`prepared`, `delivered`, `reporting`, `retired`), and sends a message when a reporting station falls silent, a microphone stops recording, two boards flip under one identity (`station.duplicate`), or a station reports a critical alert, and again when it is back ([ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md)). It runs as a container from [`deploy/fleet/`](../../deploy/fleet/compose.yml) on a VM or on a home machine such as `brain`, and the [Fleet-Agent](../fleet-agent/README.md) reports to it.
**AS-IS, the Console:** the image carries the static build of `web/` and the listener for reading and administration serves it (§8). The app reads `GET /info` at its start, knows the fleet server by the capability `fleet` and opens with the list of stations, the one most in need first; a station's own view and the station tokens are not built yet.
**Target:** The rest of the Console's views in that fleet mode. Plan and progress: [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md).

> [!WARNING]
> **AS-IS (by decision of ADR-0047 §2.3): no authentication of people.** The server checks station tokens on `POST /api/v1/reports` and nothing else. That route, `GET /api/v1/info` and `GET /api/v1/health` are all the public listener serves. Reading the fleet, deleting a station and the station tokens are on a second listener that answers whoever reaches its port; it binds to loopback unless `SILVASONIC_FLEET_SERVER_ADMIN_HOST` says otherwise. A login at the proxy in front of it, or a private network, keeps people out; what it must do is in [Fleet Server Deployment](../../docs/deployment/fleet_server.md). This holds until [ADR-0034](../../docs/adr/0034-authentication-and-authorization.md) is implemented.

---

## 1. The Problem / The Gap

*   Stations report; something has to listen, remember and notice when the reports stop.
*   A station that is down cannot say so. Only a watcher outside it can.
*   The Console needs one address that answers for all stations of an owner.

## 2. User Benefit

*   One request shows every station: last contact, microphones recording, days until the disk is cleaned, recordings waiting for upload, clock, software version, detections of the day.
*   A message arrives within about a quarter of an hour when a station is silent or a microphone records nothing, and again when it is back, saying how long it lasted and whether the station kept running.
*   The alerts stay after they end: they are the place to look up what was disturbed when. A station keeps no such history itself.

## 3. Core Responsibilities

### Inputs

*   `POST /api/v1/reports` from stations, each with its station token, on the public listener.
*   Requests of people, scripts and (later) the Console under `/api/v1`, on the listener for reading and administration. That listener answers only the host names in `SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES` (`400`, `invalid_host`), so a page that reaches it under a foreign name by DNS rebinding gets nothing. A request there that changes something carries `X-Silvasonic-Csrf: 1`, as the Console sends it, and comes from the same origin by `Sec-Fetch-Site` or, without it, `Origin`; otherwise it is refused with `403` (`csrf_rejected`): a browser sends the proxy's login with a foreign page's request too ([ADR-0034](../../docs/adr/0034-authentication-and-authorization.md)). `POST /api/v1/reports` carries a station token and is exempt from both.
*   Its own database file.

### Processing

*   Checks the token, binds an unbound one to the station of its first report if the server does not know that station yet (a token for a known station is created with its id), refuses a body over 256 KiB, one slower than 15 seconds or a second report within ten seconds, and accepts a repeated report once. The token and its rate are checked before the body is read, a token sends one report at a time and one body in ten seconds, taken or refused, and every refusal closes the connection. The public listener parses with h11, takes 16 KiB of request line and headers per connection and serves 64 connections at once.
*   Replaces the station's last report, tracks reported board serial numbers on the station row (without writing to `alerts` at intake), advances a `delivered` station to `reporting` on its first field report, appends one row of numbers to the history and updates the counts per day (including per-category daily counts in `daily_category_counts` when a bucket carries `categories`, replacing vanishing groups and clearing stale groups if a day is re-reported without `categories`, and serving them on `GET /api/v1/stations/{station_id}/stats/detections/timeline`). Per-day category items are bounded at intake (`category` at most 64 UTF-8 characters without control characters, at most 32 distinct categories per day, non-negative counts up to 1,000,000,000, duplicates ignored) so offending items are dropped without harming daily totals or the rest of the report, counted per station and logged at most once an hour per station. Station-supplied alert items are checked against intake bounds (`code` at most 64 characters matching `[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+`, `params` at most 16 keys, keys at most 64 characters, scalar values only with strings at most 256 characters, compact ASCII-escaped JSON at most 2 KiB, `subject.type` at most 64 and `subject.id` at most 128 characters); offending items are dropped while the rest of the report is accepted, counted per station and logged at most once an hour per station.
*   Judges every station every 30 seconds and at once when a report arrives: silent (`reporting` stations only), a microphone stalled (from segment age or the station's own critical `recording.stalled` alert), duplicate board identity (`station.duplicate`, raised when two serials flip within 15 minutes and resolved after 15 minutes plus `ALERT_RESOLVE_HOLD_S`), or other critical station alerts. Critical conditions on `prepared` and `delivered` stations are stored and shown without sending push messages; `reporting` stations raise at once, resolve report-backed alerts after the hold time, and send one message for each change within the push budgets.
*   Once a day it deletes the history rows older than the configured history.

### Outputs

*   The answers of the [Fleet API](../../docs/api/index.md#fleet-api).
*   Messages through the configured channels; without a channel, a log line per message.
*   Rows in its own database. It writes nowhere else and calls no station.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                 |
| ---------------- | ---------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment)                                              |
| **DB Access**    | Its own SQLite file (WAL), read-write. Never a station's database            |
| **Concurrency**  | Event Loop (FastAPI / Uvicorn) with one background task, the watch           |
| **State**        | Stateful: the database file on a volume                                      |
| **Privileges**   | Rootless; one volume, no socket, no device                                   |
| **Resources**    | Low: `256m`, `0.5` CPU in the template, for a machine with other duties. Measured with two stations: about 81 MB and 0.2 % of one core (below) |
| **QoS Priority** | n/a on a server: no Recorder runs beside it. ADR-0020 governs stations       |

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)

Each period, the history, the channels and the language are questions ADR-0047 leaves to the operator; the defaults are its recommendations.

| Variable / Mount                          | Description                                                                 | Default / Example           |
| ----------------------------------------- | --------------------------------------------------------------------------- | --------------------------- |
| `SILVASONIC_FLEET_SERVER_HOST`            | Address of the public listener: `POST /api/v1/reports`, `GET /api/v1/info`, `GET /api/v1/health`, nothing else | `0.0.0.0`  |
| `SILVASONIC_FLEET_SERVER_PORT`            | Port of the public listener                                                 | `8000`                      |
| `SILVASONIC_FLEET_SERVER_ADMIN_HOST`      | Address of the listener for reading and administration. Loopback unless set; a private address such as the tailnet's at most, never a public one | `127.0.0.1` |
| `SILVASONIC_FLEET_SERVER_ADMIN_PORT`      | Port of the listener for reading and administration                         | `8001`                      |
| `SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES` | Host names that listener answers to, comma-separated; any other `Host` is refused. Add the proxy's name or the tailnet name people use; a list replaces the default. Checked at start: an empty entry, `*`, a URL, a port or a path stops the server; IPv6 with or without brackets | `localhost,127.0.0.1,[::1]` |
| `SILVASONIC_FLEET_SERVER_FORWARDED_ALLOW_IPS` | The proxy whose `X-Forwarded-For` names the client in the access log when enabled; anyone else's is ignored | `127.0.0.1` |
| `SILVASONIC_FLEET_ACCESS_LOG`             | Emit Uvicorn's HTTP access log (records client IP addresses; structured `fleet.report_accepted` / `fleet.report_refused` lines without addresses stay on regardless) | `false` |
| `SILVASONIC_FLEET_SERVER_DB_PATH`         | The database file; its directory must exist                                 | `/data/fleet/fleet.db`      |
| `SILVASONIC_FLEET_SERVER_CONSOLE_DIR`     | The Console's static build, which the image carries. Without an `index.html` in it at start, the admin listener serves the API alone | `/srv/console` |
| `SILVASONIC_FLEET_SERVER_SILENT_AFTER_S`  | Seconds without a report until a station is silent                          | `900`                       |
| `SILVASONIC_FLEET_SERVER_STALLED_AFTER_S` | Seconds without a segment, by the station's clock, until a microphone is stalled | `900`                  |
| `SILVASONIC_FLEET_SERVER_ALERT_RESOLVE_HOLD_S` | Seconds a condition opened from a station's report must stay absent before its alert resolves (`0` resolves immediately) | `600` |
| `SILVASONIC_FLEET_SERVER_ALERT_CODE_BUDGET_PER_HOUR` | Raise push messages allowed per station and alert code within an hour (`station.silent` is never held back); excess alerts stay stored and shown up to the hourly row ceilings | `4` |
| `SILVASONIC_FLEET_SERVER_HISTORY_DAYS`    | Days the row of numbers of a report is kept                                 | `90`                        |
| `SILVASONIC_FLEET_SERVER_NOTIFY_URLS`     | Channels for messages: [Apprise URLs](https://github.com/caronc/apprise/wiki), separated by spaces or line breaks. Empty: messages go to the log only. **Each URL holds its channel's secret** | `ntfys://<token>@ntfy.example.org/<topic>` |
| `SILVASONIC_FLEET_SERVER_PUBLIC_URL`      | Address of the Console, the last line of every message                      | `https://fleet.example.org` |
| `SILVASONIC_FLEET_SERVER_LANGUAGE`        | Language of the messages (`en`, `de`)                                       | `en`                        |
| `<volume>:/data/fleet:z`                  | Holds the database file                                                     | —                           |

The server terminates no TLS and opens no connection but those to its channels; it needs no public address and no internet to accept and judge. A URL in `NOTIFY_URLS` that Apprise does not know stops the start: an alarm that cannot leave is worse than none.

### Application Settings (Dynamic)

None. The server has no settings table; everything is in the variables above.

## 6. Technology Stack

*   **Framework:** `fastapi` on Uvicorn, with the HTTP pieces it shares with the Station API (problem documents, request ids, paging, parameters) from the `silvasonic-apikit` package (`packages/apikit`). It imports no module of the `api` service.
*   **Database:** `sqlalchemy` async with `aiosqlite`; migrations are numbered SQL files in the format of [ADR-0039](../../docs/adr/0039-schema-migrations.md).
*   **Shapes:** `silvasonic.core.schemas.fleet`, and the alert codes of `silvasonic.core.schemas.alerts`, which the station shares (AGENTS.md §8).
*   **Messages:** `apprise` (BSD-2-Clause, pure Python): ntfy, e-mail, webhooks and the rest of its list, each configured as a URL.
*   **Contract tests:** `jsonschema` checks every answer against `docs/api/fleet-openapi.yaml`.
*   **No Redis:** logging from `silvasonic.core`, no heartbeat.

## 7. Out of Scope

*   **Does NOT** store audio, clips, detections or species, and does not relay audio ([ADR-0038](../../docs/adr/0038-connection-classes-and-upload-path.md)).
*   **Does NOT** call, configure or update a station.
*   **Does NOT** terminate TLS or authenticate people (stage 1).
*   **Does NOT** send a message for non-critical station conditions (warnings such as `microphone.missing`, info, an unsynchronised clock, a clock offset, `microphone_not_connected`, or a missing report part): those show in the station's `state` and `degraded_reasons`. Critical station alerts (such as `storage.critical` and `recording.stalled`) are forwarded.
*   **Does NOT** remind while an alert stays active, and alerts cannot be acknowledged (reserved in the contract).
*   **Does NOT** run on a station.

## 8. Implementation Details (Domain Specific)

*   **Running it.** `python -m silvasonic.fleet` serves the API on both listeners, two Uvicorn servers in one event loop over one database and one watch; when one ends, so does the other. `create_app()` is the whole API as one application, for tests and for trying the server on a workstation. `python -m silvasonic.fleet token create --name <station>` prints a station token once; `token list` and `token revoke <id>` manage them. The token commands open the database file directly, so they work beside a running server and before its first start.
*   **The Console is served after every route.** It is the router's default on the admin listener, not a mount at `/`, which would take a path before a route's `405`. A page address gets `index.html`; a path whose first segment is `api` or `healthy` never does, decided on the normalised path in any case (`//api/…`, `/API/…`, `/a/../api/…`), so an unknown API path stays a problem document. Every file carries `X-Content-Type-Options: nosniff` and `X-Frame-Options: DENY`. Files under `/_app/immutable/` carry a content hash and are kept a year; `index.html` and the rest are asked for again (`no-cache`), as the Gateway does for the Station app. The public listener serves none of it. The build comes from a Node stage in the Containerfile, the Gateway's, which `tests/unit/test_base_images.py` keeps at the same Node and pnpm.
*   **Which operations exist** is pinned by `tests/unit/test_contract_coverage.py`, as in the `api` service.
*   **Two connections to one file.** Reports are written through a writer that takes the write lock at `BEGIN`; everything else reads through a `query_only` reader. A report never waits for a reader.
*   **The last report is served as it arrived.** Fields a newer station sends and this server does not know pass through to the reader unchanged.
*   **Migrations** are applied at start by the runner of `silvasonic.core.database.schema`, the station's, with the files of this package. Before migrating an existing database, the server checks free space and writes a dated `VACUUM INTO` copy beside it (`<db>.pre-migration-<YYYYMMDDTHHMMSSZ>`, one file per migration, never overwritten; the fleet server keeps all backups) using the station's backup helper (`silvasonic.core.database.migrate.write_backup`). Building version 1 marks the file with `PRAGMA application_id` "SVFL"; the server refuses a file without it, so a station database put in its place is neither migrated nor opened.
*   **Station registration and lifecycle (AS-IS).** A station can be registered on the admin listener before its first boot with `PUT /api/v1/stations/{station_id}` (`name` and optional `group`, default `default`, matching `^[a-z0-9-]{1,40}$`; requires `X-Silvasonic-Csrf: 1`; `404` on the public listener). It answers `201` for a new station, `200` for the same `name` and `group` on an unreported `prepared` or `delivered` station, and `409` if the identifier has already reported, is `retired`, carries another name or group, or if another station was registered with or last reported that name. Once registered, `POST /api/v1/station-tokens` with `station_id` mints a bound token before the first report. A station created directly by `POST /api/v1/reports` starts in `reporting`. `GET /api/v1/stations` without `lifecycle` returns only stations that have reported so readers of the initial contract never see a `null` report; `?lifecycle=` selects stations in `prepared`, `delivered`, `reporting` or `retired` (unreported stations have `state: "pending"` and `null` report fields). `PATCH /api/v1/stations/{station_id}` advances a station along the allowed transitions only:
    *   `prepared` → `delivered`: refused (`409`) if the station reported within the last five minutes (it is still switched on at the bench).
    *   `delivered` → `reporting`: triggered automatically by the first report after delivery (not settable via `PATCH`).
    *   `prepared` / `delivered` / `reporting` → `retired`: final; revokes every token bound to the station in the same database transaction. Any later `PUT`, `POST /station-tokens` (`409`) or `POST /reports` (`401` with a revoked token) is refused, and its name stays reserved until `DELETE /api/v1/stations/{station_id}` forgets the station.
    *   `prepared` and `delivered` stations never raise `station.silent`; critical conditions raised while in those states are recorded and shown in `GET /api/v1/alerts` and `FleetStation.alerts` with pushes suppressed (`suppress_push`) so no message leaves while the station is not `reporting` (nor if the condition has cleared or is unknown when the station enters `reporting`). If the condition is still positively reported once the station is `reporting`, the judging pass clears `suppress_push` and sends the alert as usual.
*   **Duplicate identity and replaced boards (AS-IS).** Report intake records `board_serial`, `previous_board_serial`, `board_serial_changed_at` and `duplicate_seen_at` on the `stations` row only; a report without `station.hardware.serial_number` changes nothing. A serial that changes once and stays is a replaced board: `FleetStation` exposes `previous_board_serial` and `board_serial_changed_at` so it is shown without raising or sending an alarm. If a report brings back the previous serial within 15 minutes of a change (a flip), `duplicate_seen_at` is noted and the alerting pass raises `station.duplicate` (critical, naming both serials), resolving it once 15 minutes plus `ALERT_RESOLVE_HOLD_S` have passed without another flip. A duplicate seen only on the bench (before the station's first report from the field, `reporting_since`) is raised and shown with pushes suppressed and is sent out only if seen again after entering `reporting`.
*   **Lost or replaced station (AS-IS operator procedure).**
    *   *Lost station or storage medium:* call `PATCH /api/v1/stations/{station_id}` with `{"lifecycle": "retired"}` (with `X-Silvasonic-Csrf: 1` on the admin listener). All station tokens for that station are revoked atomically, active alerts resolve without sending push messages, and history stays readable while the station's name remains reserved until `DELETE /api/v1/stations/{station_id}` removes it. Also rotate any Wi-Fi key or archive credential that was stored on the lost medium.
    *   *Replaced storage medium (same station):* mint a replacement token bound to the existing `station_id` (`POST /api/v1/station-tokens` with `station_id`, or `python -m silvasonic.fleet token create --name <label> --station <station_id>`), write it to the replacement medium, and revoke the old token (`DELETE /api/v1/station-tokens/{token_id}`). Reports from the old medium then answer `401`, while history, daily counts and alerts continue under the same station identifier.
    *   *Replaced board (same storage medium):* boot with the existing medium; the first report records the new board serial and shows `previous_board_serial` and `board_serial_changed_at` without raising an alarm. Make sure the old board is switched off so both boards never report under the same token and trigger `station.duplicate`.
*   **Silence has three answers.** A station is silent when its last report is older than the period, not silent when it is newer, and *cannot be told* while the server itself has listened for less than one period. In that third case nothing is raised and nothing is resolved: a `station.silent` alert from before a restart stays active and the station stays `silent`, until the station reports or the server has listened long enough to judge again. A restart therefore neither ends a silence nor announces it twice.
*   **A stall has two witnesses.** The fleet server judges segment age from the last report (`sent_at - last_segment_at >= STALLED_AFTER_S`, by the station's clock, standing while the station is silent), and also forwards the station's own critical `recording.stalled` alert (including for an expected microphone that has never written a segment). Both witnesses map to one condition per microphone: whichever sees it first opens one alert row and sends one raise message, and it resolves only when neither sees it any more for `ALERT_RESOLVE_HOLD_S`. A report without its `microphones`, or a stored report this version can no longer read, leaves stalls untouched; any stall witnessed by the station (carrying `source_alert_id`) is likewise left untouched while `alerts` is `null`.
*   **Missing microphones degrade without a push.** When a report carries `status.recording.missing_count > 0`, the fleet server calls the shared core rule `judge_missing_microphones` (`silvasonic.core.schemas.microphone_judgement`), marks the station `degraded` (outranked by `error`) and lists `microphone_missing` in `FleetStation.degraded_reasons`. Older stations that omit `missing_count` are judged as before. Because `microphone.missing` is a `warning` alert, it triggers no fleet push notification.
*   **An alert is one occurrence.** Each raise is a new row with its own id, and the row stays after it is resolved, with what ended it (`params.resolution`: `reported`, `recording`, `not_expected`, `cleared`, `retired`), how long it lasted (excluding the resolve hold) and, for a silence, the station's uptime and `dropped_count` at its return. A station's own alerts are identified by their condition instead; the two are not the same id. An index allows one active alert per station, code and subject.
*   **Messages are sent from the alert rows.** An alert remembers when the message of its raise and of its end left. A message is built from the row alone, so one that could not leave is the same message a pass later. An alert opened from a station's report resolves only after its condition stays absent for `ALERT_RESOLVE_HOLD_S` (default 600 s); if it reappears within the hold, the same row continues without another message. Raise pushes (other than `station.silent`) obey both a per-station-and-code hourly budget (`ALERT_CODE_BUDGET_PER_HOUR`, default 4) and a per-station hourly budget (32): an alert over push budget stays stored and shown with `push_held` set (up to the hourly row-creation safety ceilings of 12 `recording.stalled` rows and 128 other station alert rows per station, beyond which new rows wait for the next hour), leaves once if still active when the budget allows, and is never pushed if it resolves while held. Held warnings (`fleet.stalls_held`, `fleet.station_alert_rows_held`, `fleet.station_alerts_held`) are logged once per held episode. An alert whose raise failed on a down channel and ended meanwhile gets one message, the one that says it is over. The database is never written while a message travels.
*   **One channel that takes a message is enough.** A second channel is there for the day the first is down; trying a message again would repeat it where it arrived. When no channel takes it, it stays due and the next pass tries again.
*   **The words** are in `messages.py`, in English and German, chosen by `LANGUAGE`. Times are in the station's time zone. A returning station is said to have kept running when it has been up for longer than it was silent, and to have restarted otherwise.
*   **A watch that stopped is told.** `GET /api/v1/health` answers `503` (`watch_stalled`) when no pass has finished for five minutes. Whatever polls the server from outside then learns that nobody is judging silence.

### Measured at rest

On 2026-12-05, the image from `deploy/fleet/` on the x86-64 workstation, two stations (the Fleet-Agent in front of a stand-in Station API) reporting every 60 seconds, no channel, ten minutes after the first reports: **81 MB** of memory, steady; **1.3 s of CPU in 581 s**, 0.23 % of one core, read from the container's own cgroup. The peak, 154 MB, came from two `token create` commands run inside the container. All 22 reports were taken. The arm64 image was built from the same Containerfile under emulation; a Raspberry Pi 5 core is slower than the workstation's, and even several times the share leaves `0.5` CPU and `256m` far from reached. Measure again on `brain` before relying on the numbers there.

### Building the image

On 2026-12-06, on the x86-64 workstation (16 threads), in a Podman store of its own: **38.7 s** cold (`--no-cache`, the Python and Node bases present; pulling `node:26-alpine` took another 2.6 s), **4.8 s** warm with nothing changed. The Console adds 3.6 MB to the image (479 MB). A change to `web/` rebuilds only the Node stage and the layers after the Console's `COPY`; a change to the Python packages leaves the Node stage cached.

### Moving to another machine

Everything the server keeps is in the directory of [`deploy/fleet/`](../../deploy/fleet/compose.yml): the database with the station tokens in `data/`, the settings in `.env`, and with the proxy the `Caddyfile` and the certificates in `caddy/`. A VM and `brain` run the same template; only `.env` and the profile differ.

1.  Stop the server on the old machine: `podman-compose down`. Stations go on reporting into the void and count what is lost.
2.  Copy the whole directory while it is stopped: `rsync -a <dir>/ <new machine>:<dir>/`. A clean stop leaves `data/fleet.db` alone; a `-wal` file beside it, after a crash, belongs to it and goes along.
3.  On the new machine, build the image for its architecture from the same tag, adjust `.env` to the place (listener address, profile `proxy` or not) and start it: `podman-compose up -d`.
4.  The stations' tokens are valid as they are. If the address the stations report to changes, set `SILVASONIC_FLEET_URL` on each station and restart its `fleet-agent`; a name that moves with the server spares this.

The new server waits one silence period after its start before it judges anyone, so the move raises no alarm by itself; the stations' first reports carry the `dropped_count` of the gap.

Tried on 2026-12-05 in a clone, from the x86-64 image to the arm64 image (under emulation, as a VM to `brain` move): the copied directory held `data/fleet.db` alone, the arm64 server answered `/health` after 30 seconds, both stations reported with their old tokens and ids and were taken (`204`), and no alert was raised.

## 9. References

*   [ADR-0047](../../docs/adr/0047-fleet-stage-1-status-reports.md) — Fleet Stage 1: Stations Report Their Status
*   [Fleet API contract](../../docs/api/index.md#fleet-api) · [`fleet-openapi.yaml`](../../docs/api/fleet-openapi.yaml)
*   [Fleet Server Deployment](../../docs/deployment/fleet_server.md) — what a server has to provide, on a VM or a home machine
*   [`deploy/fleet/`](../../deploy/fleet/compose.yml) — the template
*   [Fleet-Agent](../fleet-agent/README.md) — the service that reports
*   [Milestone: Fleet Stage 1](../../docs/development/milestones/milestone_fleet_stage_1.md)
