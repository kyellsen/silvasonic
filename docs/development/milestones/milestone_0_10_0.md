# Milestone v0.10.0 — Station API

> **Target:** v0.10.0 — One versioned HTTP API as the only way any client reads or changes a station, with authentication and roles
>
> **Status:** 🔨 In Progress — the `api` service serves 57 of the contract's 95 operations, 17 writes among them (ten domain writes behind `SILVASONIC_API_WRITES_ENABLED`, plus `POST /setup` and six `/auth/*` writes active unconditionally via `app.state.auth_writers`); the eight network operations (ADR-0048) answer `503` until the network helper exists; service control is done; authentication (ADR-0034) was accepted on 2026-12-09 and Phase 3 is in progress (`POST /setup` and `/auth/*` served, `/users`, `/audit-log` and route enforcement pending); of ADR-0041 the status stage is decided for this milestone, the logs for v0.13.0. Checked on 2026-12-11 after `POST /setup` and the nine `/auth/*` operations were built; the counts include them, `PATCH /detections/{detection_id}`, `PATCH /settings/{section}`, `PATCH /microphones/{microphone_id}`, `PATCH /station` and the network operations
>
> **References:** [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0017](../../adr/0017-service-state-management.md), [ADR-0019](../../adr/0019-unified-service-infrastructure.md), [ADR-0022](../../adr/0022-live-log-streaming.md), [Station API contract](../../api/index.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [API Stories](../../user_stories/api.md)

---

## Overview

The Web-Interface (v0.11.0), scripts and a future fleet server all talk to the station through `/api/v1`, defined by the OpenAPI document in [`docs/api/`](../../api/index.md). No client reads the database directly any more. The API service authenticates every request itself; a station ships without credentials.

The API is also the new reader of service status and logs. ADR-0041 takes status off Redis in this milestone: one file per service in a tmpfs runtime directory, its freshness judged by each reader on its own monotonic clock. Logs keep Redis until v0.13.0, where they become size-bounded files beside the status (ADR-0041 §5, decided by Kyell on 2026-12-06). `web-mock`, the only other Redis reader, goes with v0.11.0.

### Prerequisites

| Milestone  | Feature                                     |
| ---------- | ------------------------------------------- |
| **v0.9.0** | Station Data Foundation (schema, migrations) |

---

## Phase 1: Decisions

### Tasks

- [x] Accept or reject ADR-0032 (API-first station contract); accepted on 2026-12-02
- [x] Accept or reject ADR-0034 (authentication and authorization) *(accepted on 2026-12-09 with three extensible roles `viewer`/`operator`/`admin` and Arbosphere-aligned hardening; Phase 3 open)*
- [x] ADR-0041: service status and logs without Redis *(decided by Kyell on 2026-12-06 in two stages, ADR-0041 §5: the status with this milestone, amending ADR-0017 and ADR-0019; the logs with v0.13.0, amending ADR-0022)*

---

## Phase 2: API Service

**Goal:** A Tier 1 `api` service that serves the contract and nothing else.

### Tasks

- [x] Scaffold the service following the [Service Blueprint](../service_blueprint.md) (630b1820)
- [ ] The OpenAPI document is the source of truth; contract tests check the service against it *(the document is kept by hand and comes first, ADR-0032 as amended on 2026-12-06. Contract tests cover the service: `test_contract_coverage.py` pins which operations it serves and their query parameters, `tests/integration/test_contract.py` validates responses against the document, `test_contract_settings_bounds.py` holds the settings schemas to the core models, and `test_contract_vocabulary.py` refuses stray keys, and `packages/core/tests/unit/test_api_contract_models.py` holds the station and fleet models to the documents field by field, today's differences listed as exceptions. Missing: closed schemas in the response check, and a gate step that refuses a change breaking compatibility with `main`)*
- [ ] Endpoints for the stories in [API Stories](../../user_stories/api.md) *(57 of 95 operations: the station's data reads (station, modules, microphones, recordings, detections, species, statistics, storage, sync), media, spectrograms, live status, logs with their stream, the detections export and the settings reads, plus five domain writes, `PATCH /modules/{module_id}`, `PATCH /station` (name, location, time zone), `PATCH /microphones/{microphone_id}` (name, switch, enrolment, a profile that changes only before the first recording), `PATCH /settings/{section}` and `PATCH /detections/{detection_id}` (review), the eight network operations of ADR-0048, five of them writes, and ten setup/auth operations (`POST /setup` and nine under `/auth/*`, seven of them writes). Still missing: 17 core operations (users, the audit log, events, and the writes on profiles, recordings and the sync target) and 21 planned ones; `services/api/tests/unit/test_contract_coverage.py` lists them)*
- [x] Gateway routes `/api/` to the service (2440ea8c)

---

## Phase 3: Authentication & Roles (ADR-0034)

**Goal:** Every request is authenticated and authorized; nothing ships with a default password.

### Tasks

In progress: schemas v4/v5, the HTTP security layer, `POST /setup`, and the nine `/auth/*` operations are served via `app.state.auth_writers` (independently of `SILVASONIC_API_WRITES_ENABLED`), and `AuthSeeder` / the seeded `admin` default were retired in `6ad2bba6` (migration `0004` removes legacy non-Argon2id rows). The five `/users` operations, `GET /audit-log`, route guards on existing domain routes, `GET /info` auth-method reporting, mounting the setup code file in `compose.yml` and the Gateway handover are still pending; until enforcement lands, existing domain routes remain behind the Gateway's `basic_auth`, and domain write routes remain behind `SILVASONIC_API_WRITES_ENABLED`.

- [ ] Server-side sessions in a cookie (`__Host-` on HTTPS) for browsers, revocable `sst_` API tokens (with optional `read_only` scope and expiry) for scripts and the station-owned `fleet-agent` token in tmpfs
- [ ] Three roles enforced declaratively per endpoint (`viewer` / `operator` / `admin` via `x-required-role`, extensible by design; confirmed by Kyell on 2026-12-09)
- [ ] Hardening aligned with Arbosphere FT-03: sliding-window login throttling with `silvasonic_device` cookie, `session_required` on user/role/password writes, dummy Argon2id check against account enumeration, `Cache-Control: no-store`, static crypto guard test and written OWASP ASVS 4.0 L1 V2/V3 review
- [ ] First-run setup (`setup_code`) creates the first administrator; the seeded user with password `1234` (`config/defaults.yml`) is removed
- [ ] Retire the Gateway's basic auth once the API authenticates

---

## Phase 4: Status without Redis (ADR-0041, first stage)

**Goal:** One failure mode less: no service depends on a broker for its status, and an outage of it cannot evict a Recorder.

Step 1 done: every heartbeat also goes to `<runtime>/<instance_id>/status.json`, and the API reads status from those files; the Controller's watchdog, the log forwarder and the nudge still use Redis. This phase moves the status in two steps, each reversible on its own (ADR-0041 §5); the logs and the `redis` container stay until v0.13.0.

### Tasks

- [x] Step 1, writer and readers: the core heartbeat writes a status file per service instance into the runtime directory, with a typed schema in core, beside the Redis key it writes today; it stays the only place services publish status. `compose.yml` and the Controller's container specifications mount the directory; the API reads status from the files. Tests show that a missing, stale or unreadable file stops no Recorder *(`services/controller/tests/unit/test_reconciler_status_files.py`; a runtime mount the Controller cannot make or Podman refuses is left out, so it never keeps a Recorder from starting)*
- [ ] Step 1 proven on the station before it is rolled out: the whole path from the Controller in its container to a Recorder it starts and on to the API cannot be shown in the gate, since such a Recorder needs a real microphone. The gate holds the parts: the host path split of a Controller in its container (`tests/unit/test_runtime_host_path_split.py`), a worker started by the Controller's reconcile with its mount, label and file (`tests/system/test_status_files.py`), and the API over `compose.yml`'s own mounts (`tests/smoke/test_runtime_status.py`). On the station, `/station/status` shows each Recorder from its file and its label `io.silvasonic.runtime_source` is the Controller's `SILVASONIC_RUNTIME_HOST_PATH`; the steps are in [the prototype station's README](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md#check-the-status-files)
- [ ] Step 2, the watchdog: the Controller's watchdog reads the status file with the same grace period as today and the freshness rule of ADR-0041 §2 as refined on 2026-12-06, judges a container by its file only if its label `io.silvasonic.runtime_source` is the Controller's current runtime directory, and judges nothing in a cycle in which it cannot read the directory; then the Redis status key, the `silvasonic:status` channel and the reconcile nudge are removed, and the reconciler's one-second loop picks up changes
- [ ] Integration, system and smoke tests move from Redis keys to status files; the health reconciliation test ages the file instead of deleting a key

Moved to [v0.13.0](milestone_0_13_0.md) with the second stage of ADR-0041: the log files beside the status, which the API reads, and the removal of the `redis` container, its port and the `SILVASONIC_REDIS_*` variables.

---

## Phase 5: Service Control

**Goal:** Tier 2 singletons are switched on and off through the API (carried over from the former v0.9.0 plan).

### Tasks

- [x] Seed the `modules` rows for Tier 2 singletons; Tier 1 and the Recorder are not seeded (`ModuleSeeder` in `services/controller/src/silvasonic/controller/seeder.py`: one row per `SYSTEM_WORKERS` entry, `birdnet` on and `bats` off, plus `cloud_sync` off. `batdetect` became `bats`; `weather` has no worker yet, so it has no row)
- [x] The API writes `enabled`; the reconciler applies it within its loop (`PATCH /modules/{module_id}`, f0829cc5 and bb2363d9, behind `SILVASONIC_API_WRITES_ENABLED`. `SystemWorkerEvaluator` reads the row in the reconciler's one-second loop, `RECONCILE_INTERVAL_S`. The API sends no nudge, and with that loop it needs none)
- [x] Unit: the seeder writes the expected rows; the reconciler stops a module with `enabled=false` (`test_seeder.py::test_seed_inserts_missing_modules`, `test_worker_evaluator.py::test_evaluate_enabled_workers_only`)
- [x] Integration: a fresh database contains the expected rows (`tests/integration/test_seeder.py::test_all_seeders_populate_db` asserts `{"birdnet": True, "bats": False, "cloud_sync": False}`; the write path in `services/api/tests/integration/test_module_writes.py`)

---

## Not in `dev` yet (2026-12-06)

**Needed before a station can be operated without the Gateway's basic auth:**

- ~~ADR-0034 accepted~~ (accepted on 2026-12-09).
- `POST /setup` is served and the seeded `admin`/`1234` default was retired (`6ad2bba6`, migration `0004`); mounting the setup code file in `compose.yml` remains pending.
- ~~Sessions: `POST /auth/login`, `POST /auth/logout`, `GET /auth/session`, `GET /auth/sessions`, `DELETE /auth/sessions/{id}`, `PUT /auth/password`~~ (served; enforcement on domain routes pending).
- ~~Revocable API tokens: `GET`/`POST /auth/tokens`, `DELETE /auth/tokens/{id}`~~ (served; enforcement on domain routes pending).
- Users and three roles enforced per endpoint: the five operations under `/users`.
- The audit log (`GET /audit-log`) for the writes.
- The Gateway's `basic_auth` retired.

**The rest:**

- Phase 4, step 2 of the status stage of ADR-0041: the watchdog still reads Redis, which also carries the logs and the nudge.
- Closed schemas in the response check and the compatibility check against `main` (ADR-0032).
- The remaining core writes: the profile writes, `DELETE /recordings/{id}` and `/sync/target` with its test. `GET /events` and its stream.
- The 21 planned operations.

Service control (Phase 5), including the `modules` seed, is done.

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md): Wi-Fi is part of the product, a station keeps known networks, and a password goes straight to NetworkManager. The host side, the network helper, is built with [v0.11.0](milestone_0_11_0.md); until it exists the routes answer `503`.

- [x] Contract: the eight network operations of ADR-0048 §2.8 in `docs/api/openapi.yaml`. It is a wagon of its own, announced to the Station app as a changed contract
- [x] `api`: routes for `/network` against the network helper's socket; `503 network_unavailable` without it; a password is never logged and never answered (`has_password`). The socket's messages are `silvasonic.core.schemas.network`, with golden examples the helper is built against
- [x] `api`: `409 last_uplink` without `confirm=true` when a change cuts the last uplink; the helper decides, the API passes `confirm` through
- [x] Tests: contract and route tests against a fake helper socket
- [ ] `GET /system/network` (planned, ADR-0035: host names and trusted certificates) stands beside `GET /network`; decide whether the host names move into `/network` before either is built further

---

## Carried over from v0.9.0

Tasks that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) and [v0.8.1](milestone_0_8_1.md) left open and that this milestone carries.

- [ ] Gate check: `__version__`, the root `pyproject.toml` and the ROADMAP status block name the same version, and exactly one milestone of the ROADMAP is in progress
- [x] Panic frees files the Indexer never booked: when its database pass runs out of recordings under Panic's rules and the disk stays at or above `emergency_percent`, the Janitor deletes the oldest finished segments by mtime down to below that threshold, books their rows at once and removes their clips (`no_deletable_rows`, ADR-0011 amended 2026-12-06). Closes the first known gap of the [v0.9.0 release notes](milestone_0_9_0.md#known-gaps). Not oldest-first across indexed and unindexed recordings: the database pass runs first
- [x] Disk use is a share of the writable space, `used / (used + free)` as `df` shows it, in the Janitor, `GET /storage` and the heartbeat (`silvasonic.core.disk`, ADR-0011 amended 2026-12-06). For operators: every retention mode now engages earlier by the root reserve's share (on a 5 % reserve Housekeeping at 66.5 %, Defensive at 76 %, Panic at 85.5 % of the total size), so a station between 85.5 % and 90 % of its total size enters Panic on the first Janitor cycle after the update and deletes its oldest recordings regardless of upload and analysis state. Check `GET /storage` before updating a station near 85 %, and expect a step of about the reserve's share in the fleet's `used_percent` history
- [ ] The API service reports a refused schema version in `/healthy`, as the other services do in their health component `database_schema`; today `/healthy` answers a plain ok and each request is refused with the 503 problem `database_schema_mismatch`

---

## Out of Scope (Deferred)

| Item                               | Target Version |
| ---------------------------------- | -------------- |
| Interface on top of the API        | v0.11.0        |
| HTTPS for the API                  | v0.12.0        |
| Fleet server consuming the API / public OIDC auth | post-v1.0.0 ([ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)) |
| Logs from journald instead of `podman logs` | v0.13.0 (ADR-0042) |

> **Note:** The marketing website that used to be planned as v0.10.0 is its own project, `kyellsen/silvasonic.de`; its former plan is in the history of this file.
