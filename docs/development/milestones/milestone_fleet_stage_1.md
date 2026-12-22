# Milestone: Fleet Stage 1 — Overview and Alarm

> **Target:** Fleet stage 1 — stations report their status; a fleet server shows them and raises an alarm. The roadmap assigns the version.
>
> **Status:** 🧩 Begun — **AS-IS:** Phases 1 to 6c are built and tested: the fleet server accepts reports, serves them, judges silence/stalls/station critical alerts (with damping, push budgets, intake bounds and unified two-witness `recording.stalled`) and sends messages; the Fleet-Agent reports natively (`deploy/native/stage2/systemd/silvasonic-fleet-agent.service`); the Console station list, detail view, alert history, per-station token management and full Station-app shell standard (Phase 6c) are built in `web/` and carried in the server image; and `deploy/fleet/` is the stations-only deployment template. **TO-BE / Open:** Playwright against a live seeded fleet server (Phase 6), the release version number in `ROADMAP.md` (Phase 7), the station desk/acceptance check (Phase 7 — needs the station), and optional network fields in the station report (ADR-0048). Public users, OIDC sign-in and multi-organisation tenancy remain in Stage 2 ([ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)). Checked against the repository on 2026-12-22; the evidence of each ticked item is in brackets.
>
> **References:** [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [Fleet API contract](../../api/index.md#fleet-api), [Fleet server](../../services/fleet.md), [Fleet-Agent](../../services/fleet_agent.md), [Fleet Server Deployment](../../deployment/fleet_server.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** n/a

---

## Overview

Ten working days, one phase after the other. Every phase ends with tests that pass without hardware; the desk check with real stations is the last step.

**The alarm is complete after Phase 5.** The Console (Phase 6) can slip without losing it: messages are sent, and `GET /api/v1/stations` answers as JSON.

### Prerequisites

| Needed | From |
| --- | --- |
| ADR-0047 accepted (done on 2026-12-06), its remaining open questions answered | Kyell |
| `GET /station/status` and `recording.state` from the Recorder's heartbeat in the `api` service | Station API work (branch `claude/eager-panini-53f966`), merged |
| The Station app in `web/` with its generated client | Station app work (v0.11.0), merged, before Phase 6 |

Without `GET /station/status` the stage still works: `status` is `null` in every report, the stations show as `degraded`, and the clock is judged by the measured offset alone.

---

## Phase 1: Contract (day 1)

**Goal:** The shapes of the proposal become the shapes the services import.

### Tasks

- [x] `StationReport.status` is typed with `silvasonic.core.schemas.api.StationStatus`
- [x] One recorded report of the current station version becomes a fixture; later versions add theirs and none is removed
- [x] `docs/api/index.md` and the service documents lose "proposal" — ADR-0047 is accepted; `docs/api/index.md` changes together with the status of `docs/api/fleet-openapi.yaml`, a change to the contract file's description only (branch `claude/fleet-contract-accepted`; the generated `web/src/lib/api/fleet-schema.d.ts` is unchanged)

### Test

- [x] Unit: `packages/core/tests/unit/test_fleet_schemas.py` passes: the contract's example is a valid report on both sides, model and contract name the same fields, and the station's schemas are referenced, not copied (d0420207; green in gate run 20)
- [x] Integration, not unit, since it also stores the report and reads it back: every recorded fixture passes `StationReport` (`services/fleet/tests/integration/test_station_versions.py`, f66d13fb; green in gate run 20)

---

## Phase 2: Fleet Server — Accepting Reports (days 2–3)

**Goal:** A station with a token can deliver a report, and nobody else can.

### Tasks

- [x] Scaffold `services/fleet` following the [Service Blueprint](../service_blueprint.md); no Redis, no heartbeat
- [x] Database: stations, station tokens, the last report, history rows, counts per day, alerts; first migration in the file format of ADR-0039, applied by a loop in the package until `silvasonic.core` ships the migration run
- [x] Station tokens: create, list and revoke by command line (`python -m silvasonic.fleet token …`); only the hash is stored
- [x] `POST /reports`: token check, binding at the first report, repeated `id`, size limit, rate limit
- [x] `GET /info`, `GET /health`

### Test

- [x] Unit: token creation and hashing; the binding rule; the state rule of `FleetStationState` for each of its causes
- [x] Integration (a real database file): a report is accepted; the same `id` twice leaves one row; a token bound to another station gets `409`; an unknown and a revoked token get the same `401`; too large gets `413`; too fast gets `429`
- [x] Contract: every answer validates against `docs/api/fleet-openapi.yaml`, as the `api` service's answers do against its contract

---

## Phase 3: Fleet Server — Reading (day 4)

**Goal:** Everything the Console shows can be read.

### Tasks

- [x] `GET /stations`, `GET /stations/{station_id}`, `DELETE /stations/{station_id}`
- [x] `GET /stations/{station_id}/stats/detections/timeline` from the counts per day
- [x] `GET /alerts`
- [x] `GET` / `POST /station-tokens`, `DELETE /station-tokens/{token_id}`
- [x] The coverage test of the `api` service, for this contract: which operations exist is pinned
- [x] Two listeners: the public one serves `POST /reports`, `GET /info` and `GET /health` only; reading and administration are on a second one, bound to loopback unless configured (ADR-0047 §2.3)

### Test

- [x] Integration and contract for each operation, with no station, one and several
- [x] Integration: counts per day reported twice are stored once, and a later report corrects an earlier day
- [x] Integration: deleting a station leaves no row of it and revokes its tokens
- [x] Integration: no reading or administering operation exists on the public listener, for stations and tokens that exist; with both listeners on real sockets the second binds to loopback without a setting, and when one ends the other ends too

---

## Phase 4: Judgement and Messages (day 5)

**Goal:** A silent station and a silent microphone produce exactly one message each, and one when they are back.

### Tasks

- [x] The judgement as a function of the stored reports and a clock that tests can set
- [x] Alerts `station.silent` and `recording.stalled`: raised once, resolved once. Their codes come from the enumeration the station shares (`silvasonic.core.schemas.alerts`)
- [x] The waiting period after the server's own start; an alert raised before a restart holds through it
- [x] Messages through the configured channels (Apprise URLs), with a text catalogue in English and German; an empty configuration logs them
- [x] Daily deletion of history rows older than 90 days
- [x] `GET /health` answers `503` when the judgement has stopped running

### Test

- [x] Unit, with a set clock: not silent one second before the period, silent at it; a disabled or unenrolled microphone never stalls; a stalled microphone on a reporting station does; two microphones stall separately; nothing is judged silent before the waiting period has passed
- [x] Unit: the resolving message carries the duration and tells a station that kept running from one that restarted
- [x] Integration: silence → one alert → one message; a report → resolved → one message; a second pass of the judgement sends nothing
- [x] Integration: a restart of the server neither ends a silence nor tells it twice; a message no channel took leaves with a later pass, once
- [x] Integration: a message leaves through Apprise to an HTTP receiver of the test
- [x] Integration: the deletion removes rows past 90 days and keeps the counts per day and the alerts

---

## Phase 5: Fleet-Agent (days 6–7)

**Goal:** A station reports by itself, and nothing the agent does can reach recording.

### Tasks

- [x] Scaffold `services/fleet-agent` following the Service Blueprint
- [x] Build a report from the Station API; round the location; `null` for a part that cannot be read; the remembered `station`
- [x] The loop: interval with jitter, one attempt, drop and count, `Retry-After`, slow retry after `401`, refusal of `http://` outside the desk test
- [x] `compose.yml`: service under the profile `fleet` with `mem_limit`, `cpus` and `oom_score_adj`; `.env.example`; port in `docs/arch/port_allocation.md` *(historical container path; native stations run `deploy/native/stage2/systemd/silvasonic-fleet-agent.service` since v0.9.4, ADR-0042)*

### Test

- [x] Unit (`httpx.MockTransport`): each part becomes `null` when its request fails; the location leaves with two decimals and no elevation; `dropped_count` rises with failures and returns to zero; a `401` slows the loop; no failure ends it; one report is held, never a list
- [x] Integration: the agent, in front of a stand-in Station API, delivers to the fleet server's application in one process; the station appears with the right state
- [x] System: the stack with `api` and `fleet-agent` reports to a fleet server container; with the server unreachable the agent stays healthy and the existing recording system tests pass unchanged (`tests/system/test_fleet_reporting.py`; a test of the container era, ported in Stage 2b)
- [x] System: the agent's container has written no file after an hour of failed deliveries (`podman diff`): measured once by hand on 2026-12-05 over 61 minutes, beside a Recorder that wrote 359 segments per stream without an error; the automated test checks the same after one failed delivery (container era; a station's agent is a systemd unit since v0.9.4)

---

## Phase 6: Console (days 8–9)

**Goal:** One page shows all stations, a second one station, in the Station app's code.

### Tasks

- [x] A second generated client from `docs/api/fleet-openapi.yaml`, checked by the gate like the first (ef0826fa; `gen:api:check` in `pnpm run gate` compares `web/src/lib/api/fleet-schema.d.ts`)
- [x] The app asks `GET /info` at start and shows the Console's navigation when `capabilities` contains `fleet` (3136491c; `web/e2e/mode.spec.ts`)
- [x] Route `/stations`: one card per station with state, last contact, microphones recording, days until cleanup, recordings waiting for upload, clock, software version, detections today (`3e6bdd51`, completed in `ce996b3b`; `web/src/lib/fleet/StationCard.svelte`, `web/src/lib/fleet/stations.ts`, `web/src/lib/fleet/stations.test.ts`, `web/e2e/fleet.spec.ts`)
- [x] Route `/stations/[station_id]`: the same in full, the microphones, the daily timeline, the station's alerts; a way to create and revoke station tokens (`ce996b3b`, follow-ups `dcd84879`, `0e0c78bf`, `c634691e`, `39c2cb8b`; `web/src/routes/(fleet)/stations/[station_id]/+page.svelte`, `web/src/lib/fleet/TokensPanel.svelte`, `web/src/lib/fleet/tokens.test.ts`, `web/e2e/fleet.spec.ts`)
- [x] Interface text in the message catalogues (English, German) (`3e6bdd51`, `ce996b3b`; the `fleet_*` messages of `web/messages/en.json` and `de.json`, tested in `web/e2e/fleet.spec.ts`)
- [x] The static build is copied into the fleet server's image and served by it

### Test

- [x] `svelte-check` and the unit tests of the helpers that turn a `FleetStation` into what a card shows (`3e6bdd51`, `9f31ed40`, `ce996b3b`; `web/src/lib/fleet/stations.test.ts`, `tokens.test.ts`, `words.test.ts` in `pnpm run gate`)
- [ ] End-to-end (Playwright) against a fleet server seeded with one healthy and one silent station: the list shows both states; the detail page shows microphones, storage and timeline; the same on a phone viewport *(built in part — `web/e2e/fleet.spec.ts` covers the list, detail page, microphones, storage, timeline, alerts and tokens across desktop and phone viewports against recorded contract fixtures; missing: a Playwright spec in `web/e2e-stack/` running against a live seeded fleet server)*
- [x] End-to-end: the same build in front of a station still shows the Station app (`3136491c`; `web/e2e/mode.spec.ts`, `web/e2e/fleet.spec.ts`)

---

## Phase 6b: The Station's Critical Alerts (after Phase 5)

**Goal:** A station's own critical alert reaches a person as the fleet's own alerts do. Decided yes on 2026-12-09 (ADR-0047 §4).

**AS-IS:** built and tested in `d93d679c`, with resolve hold, push budgets, intake bounds and unified two-witness `recording.stalled` added in `61fdd710` (`wp/f1-fleet-alerts`).

### Tasks

- [x] `alerts` as an optional part of the report, with the Station API's `Alert` documents, in contract and schema (`d93d679c`; `docs/api/fleet-openapi.yaml`, `packages/core/src/silvasonic/core/schemas/fleet.py`, `packages/core/tests/unit/test_fleet_schemas.py`)
- [x] The Fleet-Agent reads `GET /alerts` and sends the list (`d93d679c`; `services/fleet-agent/src/silvasonic/fleet_agent/collect.py`, `services/fleet-agent/tests/unit/test_collect.py`, `services/fleet-agent/tests/integration/test_reports_reach_the_fleet.py`)
- [x] The judgement keeps a row per occurrence of a station alert with `severity: critical`, recognised across reports by `alert_id`; one message at its start and one at its end (`d93d679c`, `61fdd710`; `services/fleet/src/silvasonic/fleet/alerting.py`, `alert_bounds.py`, `watch.py`, `models.py`, `migrations/0002_station_alerts.sql`, `migrations/0003_alert_damping.sql`)

### Test

- [x] Unit: a critical alert in a report raises once and resolves when a report no longer carries it; a warning raises nothing; a code the server has never heard of is handled by its severity alone (`d93d679c`, `61fdd710`; `services/fleet/tests/unit/test_alerting.py`, `services/fleet/tests/unit/test_alert_bounds.py`)
- [x] Integration: two reports with the same critical alert send one message; the report without it sends the second; a report whose `alerts` is `null` decides nothing (`d93d679c`, `61fdd710`; `services/fleet/tests/integration/test_watch.py`)

---

## Phase 6c: The Console in the Station App's Standard (AS-IS)

**Goal:** The Console looks and works like the Station app: theme and language can be switched, and it is as clean on a phone as on a desktop. Added on 2026-12-15 after a review of the Console against [Web Interface — Shell](../../arch/web_interface_shell.md).

**AS-IS (2026-12-22):** Built and tested across desktop and phone viewports, light and dark schemes, and English and German.

### Tasks

- [x] Header of the wide shell as §2 of the shell specification where it applies to a fleet: logo, app name, language menu and theme button, from the same components as the Station app (`web/src/lib/fleet/ConsoleHeader.svelte`, `web/src/routes/(fleet)/+layout.svelte`, tested in `web/e2e/fleet.spec.ts`)
- [x] Phone head below the wide-shell width (§7): back where a page has a parent, page title, theme and language one tap away; no horizontal scroll at 360 px; touch targets of 44 px (`web/src/lib/fleet/ConsolePhoneHead.svelte`, `web/src/routes/(fleet)/+layout.svelte`, tested in `web/e2e/fleet.spec.ts`)
- [x] Desktop widths: the station list and the detail page use the width up to the Station app's content width (`web/src/routes/(fleet)/+layout.svelte` `max-w-[1280px]`, tested in `web/e2e/fleet.spec.ts`)
- [x] Keyboard access with visible focus; every state colour paired with words (§9) (`web/src/routes/(fleet)/+layout.svelte`, `web/src/lib/fleet/ConsoleHeader.svelte`, tested in `web/e2e/fleet.spec.ts`)
- [x] `docs/arch/frontend_design_system.md` (still the retired `db-viewer`'s) becomes a link to the shell specification; the specification gets a short Console section (`docs/arch/frontend_design_system.md`, `docs/arch/web_interface_shell.md` §10)

### Test

- [x] End-to-end: both Console pages at phone and desktop width, light and dark, German and English — no horizontal overflow, the header controls' names in both languages, the theme button switches the theme, the language menu switches the text (`web/e2e/fleet.spec.ts`, `Console shell across viewports, schemes and languages`)

---

## Phase 7: Deployment Example and Desk Check (day 10)

**Goal:** The stage can be run by someone who has not built it, and has been seen working with two real stations.

### Tasks

- [x] `deploy/fleet/`: compose file, Caddyfile, `.env.example` (424daf08; the admin listener's host names and the Console's origin in b0a04c4d)
- [x] `services/fleet/Containerfile`; the image serves the Console's build (0c5e8e41 and 0ec7ae6a, merged in gate run 18). Its resource limits are set where the container runs, since a Containerfile cannot hold them: `mem_limit: 256m` and `cpus: 0.5` in `deploy/fleet/compose.yml`
- [x] `services/fleet-agent/README.md`, and its planning document becomes a link-stub (the fleet server's are done)
- [ ] The documents ADR-0047 names under "On acceptance" — **built in part:** `docs/arch/port_allocation.md`, `compose.yml` (historical container path) and `.env.example` carry the Fleet-Agent and the `fleet` profile; native stations use `deploy/native/stage2/systemd/silvasonic-fleet-agent.service`. The status labels beside the links to ADR-0047, `VISION.md`, the glossary entries and the amendments to ADR-0034 and ADR-0038 are done. **Missing:** the release version number in `ROADMAP.md`, which the stage takes when it is released
- [ ] The desk check of [Fleet Server Deployment §4](../../deployment/fleet_server.md#4-checking-the-stage-without-a-server), with its results recorded here *(open — needs the station; stations now run natively since v0.9.4 while the fleet server runs as a container on its VM)*

### Test

- [x] System: fleet server and two simulated stations with periods of seconds — both appear, one stops and is reported, it resumes and the alert resolves (`tests/system/test_fleet_two_stations.py`: the fleet server's image with a 20-second silence period; the test posts both stations' reports, since the Fleet-Agent reports once a minute at most; both stations carry the same name and stay apart by their ids; only the silent one's alert is raised and resolved. The Fleet-Agent in front of the real Station API: `tests/system/test_fleet_reporting.py`)
- [ ] The desk check, step by step *(open — needs the station)*

---

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md) (§2.7). Not part of the 72-hour goal below.

- [ ] Station report: optional network fields (type, signal, link rate, connected since; no network name, no addresses); ADR-0047 and `docs/api/fleet-openapi.yaml` follow *(open — not yet in `docs/api/fleet-openapi.yaml` or `packages/core/src/silvasonic/core/schemas/fleet.py`)*

---

## Remaining Until a Station Reports for 72 Hours (TO-BE)

The goal of the roadmap: a station reports to a running fleet server for 72 hours, and a silence reaches a person (since 2026-12-17 proved with one station; the two-station behaviour stays covered by `tests/system/test_fleet_two_stations.py`). As of 2026-12-22:

**Code**

- Live seeded fleet-server Playwright run (Phase 6) — recorded browser coverage including Phase 6c exists across desktop and phone viewports (`web/e2e/fleet.spec.ts`).

**Operation**

- **Decided on 2026-12-09 (ADR-0047 §4):** station critical alerts are forwarded (Phase 6b, built) and the alarm channel is **`ntfy` (push) + e-mail** as Apprise URLs in the server's environment, outside every repository (still to be set on the live server per ROADMAP Stage 4).
- **Amended on 2026-12-11 ([ADR-0047 §2.7](../../adr/0047-fleet-stage-1-status-reports.md#27-server-and-console)):** stage 1 is live at `fleet.silvasonic.de` since 2026-12-13 with the first station reporting. Deployment details and accepted stage-1 risks live in [Fleet Server Deployment §2](../../deployment/fleet_server.md#2-what-the-server-has-to-provide).
- On native stations (v0.9.4), `SILVASONIC_FLEET_URL` lives in `/etc/silvasonic/fleet.env` and the station token in `/etc/silvasonic/credentials/fleet-token` (`LoadCredential=fleet-token` in `deploy/native/stage2/systemd/silvasonic-fleet-agent.service`, superseding `~/silvasonic/.env`).
- The desk/acceptance check with the station (Phase 7 — needs the station).

---

## Out of Scope (Deferred)

| Item | Target |
| --- | --- |
| The VM's own provisioning: Caddy, Tailscale, Quadlet, backups, outside watcher | The VM's infrastructure repository, outside this repository ([Fleet Server Deployment](../../deployment/fleet_server.md)) |
| Results, clips or audio on the fleet server | Fleet Stage 2 |
| Public user Console, OIDC login ("Arbo-ID"), three extensible roles & multi-organisation tenancy; closing the accepted stage-1 robustness points | Fleet Stage 2 ([ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)) and [Fleet Server Deployment §2](../../deployment/fleet_server.md#before-the-server-goes-to-a-public-address) |
| Reminders, acknowledging an alert, the history of reports as an API | Reserved in the contract (`planned`) |
| Changing a station from the Console, remote config with canary/fallback | Fleet Stage 2 (after v1.0, ADR-0044 §2.5) |

> **Note:** Should the build slip past 2027-01-01, a push monitor covers the silence alarm in the meantime: the station requests a check address every minute and the monitor tells when the requests stop (ADR-0047 §3). It shows no state and is removed when Phase 5 is done.
