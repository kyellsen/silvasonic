# Milestone v0.10.0 — Station API

> **Target:** v0.10.0 — One versioned HTTP API as the only way any client reads or changes a station, with authentication and roles
>
> **Status:** 🔨 In Progress — the `api` service serves 65 of the contract's 95 operations, 20 writes among them (ten domain writes behind `SILVASONIC_API_WRITES_ENABLED`, plus `POST /setup`, six `/auth/*` writes and three `/users` writes active unconditionally via `app.state.auth_writers`); the eight network operations (ADR-0048) talk to the native network helper socket (`503` without it); service control is done; authentication (ADR-0034) was accepted on 2026-12-09 and every sign-in, user-governance and audit-log route is served while enforcement on existing domain routes, `GET /info`, setup-code provisioning, the station-owned `fleet-agent` token file and Gateway handover remain open; native stations run without Redis since v0.9.4 (ADR-0042), reading status from `/run/silvasonic/*/status.json` and logs from `systemd-journald`. Checked against the repository on 2026-12-22
>
> **References:** [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0017](../../adr/0017-service-state-management.md), [ADR-0019](../../adr/0019-unified-service-infrastructure.md), [ADR-0022](../../adr/0022-live-log-streaming.md), [Station API contract](../../api/index.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [API Stories](../../user_stories/api.md)

---

## Overview

The Web-Interface (v0.11.0), scripts and a future fleet server all talk to the station through `/api/v1`, defined by the OpenAPI document in [`docs/api/`](../../api/index.md). No client reads the database directly any more. The API service authenticates every request itself; a station ships without credentials.

The API is also the reader of service status and logs. ADR-0041 moved status off Redis to one file per service in a tmpfs runtime directory (`/run/silvasonic/*/status.json`), its freshness judged by each reader on its own monotonic clock. Under [ADR-0042](../../adr/0042-native-units-rust-first.md) (v0.9.4), native stations run without Redis and the API reads live logs from `systemd-journald` (`services/api/src/silvasonic/api/logs_journald.py`); the legacy Redis path stays in the tree only until Stage 2b removes the container stack. `web-mock` was retired on 2026-12-07.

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
- [ ] The OpenAPI document is the source of truth; contract tests check the service against it *(built in part — the document is kept by hand and comes first, ADR-0032 as amended on 2026-12-06. Contract tests cover the service: `services/api/tests/unit/test_contract_coverage.py` pins which operations it serves and their query parameters, `services/api/tests/integration/test_contract.py` validates responses against the document, `services/api/tests/unit/test_contract_settings_bounds.py` holds the settings schemas to the core models, `services/api/tests/unit/test_contract_vocabulary.py` refuses stray keys, and `packages/core/tests/unit/test_api_contract_models.py` holds the station and fleet models to the documents field by field, today's differences listed as exceptions. Missing: closed schemas in the response check, and a CI gate step that refuses a change breaking compatibility with `main` — tracked in ROADMAP Stage 3c)*
- [ ] Endpoints for the stories in [API Stories](../../user_stories/api.md) *(65 of 95 operations: built in part — the station's data reads (station, modules, microphones, recordings, detections, species, statistics, storage, sync), media, spectrograms, live status, logs with their stream, the detections export, the settings reads and the two environmental read operations (`GET /environment/current`, `GET /environment/observations`, switched by the `weather` module; ADR-0053), plus five domain writes (`PATCH /modules/{module_id}`, `PATCH /station`, `PATCH /microphones/{microphone_id}`, `PATCH /settings/{section}`, `PATCH /detections/{detection_id}`), the eight network operations of ADR-0048 (five writes), and sixteen setup/auth/governance operations (`POST /setup`, nine under `/auth/*`, five under `/users`, and `GET /audit-log`, ten writes). Missing: 11 core operations (`/events`, `/events/stream`, the writes on `/microphone-profiles`, `DELETE /recordings/{recording_id}`, and `/sync/target` with its test) and 19 planned ones; `services/api/tests/unit/test_contract_coverage.py` lists them)*
- [x] Gateway routes `/api/` to the service (2440ea8c)

---

## Phase 3: Authentication & Roles (ADR-0034)

**Goal:** Every request is authenticated and authorized; nothing ships with a default password.

### Tasks

**AS-IS (2026-12-22):** Every route and rule of sign-in is built and served on `main` via `app.state.auth_writers` (independently of `SILVASONIC_API_WRITES_ENABLED`): schemas v4/v5, the HTTP security layer, Argon2id credentials, throttling and trusted devices, offline-safe retention, `POST /setup` and `python -m silvasonic.api.setup_code` (`services/api/src/silvasonic/api/setup_code.py`), the nine `/auth/*` routes, the five `/users` CRUD routes (protecting the last active administrator and refusing deletion of accounts with reviewed detections), and `GET /audit-log`. The Controller's `AuthSeeder` and seeded default admin were retired in `6ad2bba6` (and migration `0004`/`0005` clears legacy non-Argon2id rows). None of sign-in is enforced on existing domain routes yet (`require_role` is only attached in `routes/auth.py`, `routes/users.py`, and `routes/audit_log.py`), and `GET /info` (`services/api/src/silvasonic/api/routes/meta.py`) still answers `setup_required: false`, `auth_methods: []`; existing domain routes stay behind system Caddy's `basic_auth` (`deploy/native/stage2/caddy/Caddyfile`) and domain writes stay behind `SILVASONIC_API_WRITES_ENABLED`.

**TO-BE (Stage 3):** Provisioning and reading the per-station setup code in `deploy/native/`, wiring `SILVASONIC_API_FLEET_TOKEN_PATH` into `deploy/native/stage2/systemd/silvasonic-api.service` and `silvasonic-fleet-agent.service`, enforcing `require_role` on existing domain routes and updating `GET /info`, completing the written OWASP ASVS 4.0 L1 V2/V3 review, and retiring Caddy's `basic_auth`.

- [x] Server-side sessions in a cookie (`__Host-Http-silvasonic_session` on HTTPS, `silvasonic_session` on plain HTTP per ADR-0034 §5.3) for browsers and revocable `sst_` API tokens (with optional `["read"]` scope and expiry) for scripts (`services/api/src/silvasonic/api/routes/auth.py`, `services/api/src/silvasonic/api/app.py`, tested in `services/api/tests/integration/test_auth_routes.py`); **TO-BE (Stage 3):** wire `SILVASONIC_API_FLEET_TOKEN_PATH` into `deploy/native/stage2/systemd/silvasonic-api.service` and `silvasonic-fleet-agent.service`
- [ ] Hardening aligned with Arbosphere FT-03 — **built in part:** sliding-window login throttling with server-verified `trusted_devices` (`silvasonic_device` cookie), `session_required` on user/role/password/token writes, dummy Argon2id check against account enumeration, `Cache-Control: no-store`, static crypto guard test (`services/api/tests/unit/test_crypto_guard.py`), `/users` CRUD with last-admin and reviewer-deletion guards, and `GET /audit-log` (`services/api/tests/integration/test_users_audit_routes.py`); **missing:** written review against OWASP ASVS 4.0 L1 V2/V3 (ADR-0034; required before Phase 3 closes)
- [x] Controller's `AuthSeeder` and default seeded user removed (`6ad2bba6`), and `POST /setup` + `python -m silvasonic.api.setup_code` served (`services/api/src/silvasonic/api/routes/setup.py`, `services/api/src/silvasonic/api/setup_code.py`, tested in `services/api/tests/integration/test_auth_setup.py`, `services/api/tests/unit/test_setup_code.py`); **TO-BE (Stage 3):** native installer/unit provisions and wires `SILVASONIC_API_SETUP_CODE_PATH`
- [ ] Enforce the three roles (`viewer` / `operator` / `admin` via `x-required-role`, extensible by design; confirmed on 2026-12-09) on existing domain routes and report sign-in state in `GET /info` *(open — `require_role` is not yet attached to domain routes and `services/api/src/silvasonic/api/routes/meta.py` still returns `setup_required=False, auth_methods=[]`)*
- [ ] Retire the Gateway's `basic_auth` once sign-in enforcement is active on the native stack *(open — `deploy/native/stage2/caddy/Caddyfile` still defines `basic_auth /*`; retire after a soak)*

---

## Phase 4: Status without Redis (ADR-0041, first stage)

**Goal:** One failure mode less: no service depends on a broker for its status, and an outage of it cannot evict a Recorder.

**AS-IS (2026-12-22):** Native stations left containers and Redis in v0.9.4 ([ADR-0042](../../adr/0042-native-units-rust-first.md)): every service writes `<runtime>/<instance_id>/status.json` under `/run/silvasonic/`, `services/api/src/silvasonic/api/heartbeats.py` (`FileStatusSource`) and `services/controller/src/silvasonic/controller/native_reconciler.py` / `recorder_health.py` read those files without Redis, and systemd `WatchdogSec=` supervises services directly. The container-era Step 1/Step 2 split below is preserved as history; removing the legacy Redis code and container tests from the repository is tracked in ROADMAP Stage 2b.

### Tasks

- [x] Step 1, writer and readers: the core heartbeat writes a status file per service instance into the runtime directory, with a typed schema in core, beside the legacy Redis key; it stays the only place services publish status. The API reads status from the files (`services/api/src/silvasonic/api/heartbeats.py::FileStatusSource`, `services/api/tests/unit/test_file_status_source.py`). *(Historical container path mounted the directory via `compose.yml` and `services/controller/src/silvasonic/controller/container_spec.py`; native units use `/run/silvasonic/` via `deploy/native/tmpfiles/silvasonic.conf` since v0.9.4, ADR-0042)*
- [ ] ~~Step 1 proven on the station before it is rolled out: the whole path from the Controller in its container to a Recorder it starts and on to the API cannot be shown in the gate, since such a Recorder needs a real microphone. The gate holds the parts: the host path split of a Controller in its container (`tests/unit/test_runtime_host_path_split.py`), a worker started by the Controller's reconcile with its mount, label and file (`tests/system/test_status_files.py`), and the API over `compose.yml`'s own mounts (`tests/smoke/test_runtime_status.py`). On the station, `/station/status` shows each Recorder from its file and its label `io.silvasonic.runtime_source` is the Controller's `SILVASONIC_RUNTIME_HOST_PATH`; the steps are in [the prototype station's README](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md#check-the-status-files)~~ *(moot under [ADR-0042](../../adr/0042-native-units-rust-first.md) / v0.9.4: stations run native systemd units without container Recorders or `io.silvasonic.runtime_source`)*
- [ ] ~~Step 2, the watchdog: the Controller's watchdog reads the status file with the same grace period as today and the freshness rule of ADR-0041 §2 as refined on 2026-12-06, judges a container by its file only if its label `io.silvasonic.runtime_source` is the Controller's current runtime directory, and judges nothing in a cycle in which it cannot read the directory;~~ then the Redis status key, the `silvasonic:status` channel and the reconcile nudge are removed, and the reconciler's one-second loop picks up changes *(built in part / partly moot — the container watchdog half is moot under [ADR-0042](../../adr/0042-native-units-rust-first.md) because systemd `WatchdogSec=` supervises native services and `services/controller/src/silvasonic/controller/native_reconciler.py` is read-only over `/run/silvasonic/*/status.json`; removing the legacy Redis status key, channel and nudge code (`packages/core/src/silvasonic/core/redis.py`, `services/controller/src/silvasonic/controller/nudge_subscriber.py`) remains open in ROADMAP Stage 2b)*
- [ ] ~~Integration, system and smoke tests move from Redis keys to status files; the health reconciliation test ages the file instead of deleting a key~~ *(moot for container tests under [ADR-0042](../../adr/0042-native-units-rust-first.md) / ROADMAP Stage 2b: native smoke tests in `tests/smoke/test_native_health.py`, `test_native_api.py`, `test_native_bats.py`, and `test_native_station_etag.py` run without Redis, and the container-era system/smoke tests are scheduled for removal in Stage 2b)*

Logs moved to `systemd-journald` in [v0.13.0](milestone_0_13_0.md) (`services/api/src/silvasonic/api/logs_journald.py`); removing the legacy `redis` container, its port and `SILVASONIC_REDIS_*` variables from the repository is tracked in ROADMAP Stage 2b.

---

## Phase 5: Service Control

**Goal:** Tier 2 singletons are switched on and off through the API (carried over from the former v0.9.0 plan).

### Tasks

- [x] Seed the `modules` rows for Tier 2 singletons; Tier 1 and the Recorder are not seeded (`ModuleSeeder` in `services/controller/src/silvasonic/controller/seeder.py`: one row per `SYSTEM_WORKERS` entry, `birdnet` on and `bats` off, plus `cloud_sync` off. `batdetect` became `bats`; `weather` has no worker yet, so it has no row)
- [x] The API writes `enabled`; the reconciler applies it within its loop (`PATCH /modules/{module_id}`, f0829cc5 and bb2363d9, behind `SILVASONIC_API_WRITES_ENABLED`. `SystemWorkerEvaluator` reads the row in the reconciler's one-second loop, `RECONCILE_INTERVAL_S`. The API sends no nudge, and with that loop it needs none)
- [x] Unit: the seeder writes the expected rows; the reconciler stops a module with `enabled=false` (`test_seeder.py::test_seed_inserts_missing_modules`, `test_worker_evaluator.py::test_evaluate_enabled_workers_only`)
- [x] Integration: a fresh database contains the expected rows (`tests/integration/test_seeder.py::test_all_seeders_populate_db` asserts `{"birdnet": True, "bats": False, "cloud_sync": False}`; the write path in `services/api/tests/integration/test_module_writes.py`)

---

## Still Open (2026-12-22)

**Needed before a station can be operated without the Gateway's basic auth:**

- ~~ADR-0034 accepted~~ (accepted on 2026-12-09).
- ~~First-boot setup (`POST /setup`), retirement of `AuthSeeder` (`6ad2bba6`), sessions (`/auth/*`), revocable API tokens (`/auth/tokens`), user management (`/users`) and the audit log (`GET /audit-log`)~~ (**AS-IS:** all 16 routes and their rules are served on `main`).
- **TO-BE (Stage 3 & Phase 3 sign-off):** per-station setup code provisioning wired into `deploy/native/`, the `fleet-agent` token file wired into `deploy/native/stage2/systemd/`, route enforcement (`require_role`) on existing domain routes and `GET /info` auth-method reporting, the written OWASP ASVS 4.0 L1 V2/V3 review (ADR-0034), and retiring system Caddy's `basic_auth` (after a soak).

**The rest:**

- Removing legacy container-era Redis code and tests (native stations already run without Redis since v0.9.4, ADR-0042; tracked in ROADMAP Stage 2b).
- Closed schemas in the response check and the compatibility check against `main` (ADR-0032; tracked in ROADMAP Stage 3c).
- The remaining 11 core operations: `/events`, `/events/stream`, the profile writes, `DELETE /recordings/{recording_id}`, and `/sync/target` with its test.
- The 19 planned operations, the `/system/network` vs `/network` decision, and reporting schema mismatches in `/healthy`.

Service control (Phase 5), including the `modules` seed, is done.

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md): Wi-Fi is part of the product, a station keeps known networks, and a password goes straight to NetworkManager. The host side, the network helper, is built with [v0.11.0](milestone_0_11_0.md); until it exists the routes answer `503`.

- [x] Contract: the eight network operations of ADR-0048 §2.8 in `docs/api/openapi.yaml`. It is a wagon of its own, announced to the Station app as a changed contract
- [x] `api`: routes for `/network` against the network helper's socket; `503 network_unavailable` without it; a password is never logged and never answered (`has_password`). The socket's messages are `silvasonic.core.schemas.network`, with golden examples the helper is built against
- [x] `api`: `409 last_uplink` without `confirm=true` when a change cuts the last uplink; the helper decides, the API passes `confirm` through
- [x] Tests: contract and route tests against a fake helper socket
- [ ] `GET /system/network` (planned, ADR-0035: host names and trusted certificates) stands beside `GET /network`; decide whether the host names move into `/network` before either is built further *(open — `docs/api/openapi.yaml` still defines `/system/network` as planned beside `/network`)*

---

## Carried over from v0.9.0

Tasks that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) and [v0.8.1](milestone_0_8_1.md) left open and that this milestone carries.

- [x] Gate check: `__version__`, the root `pyproject.toml` and the ROADMAP status block name the same version, and exactly one milestone of the ROADMAP is the current one *(built differently: `scripts/check.py::check_release_consistency` checks `__version__`, `pyproject.toml`, `uv.lock`, `README.md`, `ROADMAP.md` and the milestone documents, enforcing one `✅ Current` row while allowing multiple `🔨 In Progress` rows side by side; tested in `tests/unit/test_scripts_check.py::TestReleaseConsistency`)*
- [x] Panic frees files the Indexer never booked: when its database pass runs out of recordings under Panic's rules and the disk stays at or above `emergency_percent`, the Janitor deletes the oldest finished segments by mtime down to below that threshold, books their rows at once and removes their clips (`no_deletable_rows`, ADR-0011 amended 2026-12-06). Closes the first known gap of the [v0.9.0 release notes](milestone_0_9_0.md#known-gaps). Not oldest-first across indexed and unindexed recordings: the database pass runs first
- [x] Disk use is a share of the writable space, `used / (used + free)` as `df` shows it, in the Janitor, `GET /storage` and the heartbeat (`silvasonic.core.disk`, ADR-0011 amended 2026-12-06). For operators: every retention mode now engages earlier by the root reserve's share (on a 5 % reserve Housekeeping at 66.5 %, Defensive at 76 %, Panic at 85.5 % of the total size), so a station between 85.5 % and 90 % of its total size enters Panic on the first Janitor cycle after the update and deletes its oldest recordings regardless of upload and analysis state. Check `GET /storage` before updating a station near 85 %, and expect a step of about the reserve's share in the fleet's `used_percent` history
- [ ] The API service reports a refused schema version in `/healthy`, as the other services do in their health component `database_schema`; today `/healthy` answers a plain ok and each request is refused with the 503 problem `database_schema_mismatch` *(open — `services/api/src/silvasonic/api/app.py::healthy` still returns `{"status": "ok", "service": SERVICE_NAME}`)*

---

## Out of Scope (Deferred)

| Item                               | Target Version |
| ---------------------------------- | -------------- |
| Interface on top of the API        | v0.11.0        |
| HTTPS for the API                  | v0.12.0        |
| Fleet server consuming the API / public OIDC auth | post-v1.0.0 ([ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)) |
| Logs from journald instead of `podman logs` | v0.13.0 (ADR-0042) |

> **Note:** The marketing website that used to be planned as v0.10.0 is its own project, `kyellsen/silvasonic.de`; its former plan is in the history of this file.
