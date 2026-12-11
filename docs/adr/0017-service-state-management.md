# ADR-0017: Service State Management — Desired vs. Actual State

> **Status:** Accepted (amended for status files by [ADR-0041](0041-service-status-and-logs-without-redis.md) and for the native Recorder by [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)) • **Date:** 2026-02-18 • **Updated:** 2026-12-11

## 1. Context & Problem

The `modules` table tracks Tier-2 singleton containers whose lifecycle is orchestrated by the Controller via Podman. Without a clear split between desired and actual state, the system conflates configuration with observation, making it impossible to detect drift (e.g., a service *should* be active but has crashed).

Additionally, the Web-Interface needs real-time visibility into service health. Polling the database for runtime state introduces latency, couples the UI to the DB, and forces every service to write frequent status updates into a transactional store — a poor fit for ephemeral heartbeat data.

## 2. Decision

**We chose:** A strict separation of Desired State (database) and Actual State (Redis), with a **unified heartbeat pattern** for all services.

**Reasoning:**

### Desired State → Database

Desired state is persisted in the **database**, not in Redis. The Controller reads it on every reconciliation cycle to determine what *should* be running. There are two sources of desired state, depending on the service type:

*   **Tier-2 singletons** (BirdNET, BatDetect, Weather): `modules` table — see [ADR-0029](0029-system-worker-orchestration.md) for schema and rationale.
*   **Recorder** (multi-instance): Derived from `microphones` + `microphone_profiles` (one Recorder per enrolled microphone).

Tier 1 services (Processor, Controller, Web-Interface) are managed externally via Compose and are **not** tracked in any desired-state table.

> **Note:** Upload desired state is the `cloud_sync` row of the `modules` table; its tuning (polling, bandwidth, window, remote target) is the `settings` section `sync`.

### Actual State → Redis (v0.2.0)

Runtime health and activity is **ephemeral** and stored in Redis via two complementary mechanisms:

1.  **`SET silvasonic:status:<instance_id>`** with TTL — current status snapshot, readable anytime (TTL: see `DEFAULT_HEARTBEAT_TTL_S` in `heartbeat.py`).
2.  **`PUBLISH silvasonic:status`** — live updates for subscribers (Web-Interface).

This is the **Read + Subscribe Pattern:** The Web-Interface reads all `silvasonic:status:*` keys on page load for the initial state, then subscribes to `silvasonic:status` for live updates. No missed heartbeats, no polling.

### Unified Heartbeat — All Services, Including Recorder

> [!NOTE]
> **Amended 2026-12-11 (AS-IS):** The native Rust Recorder has no Redis access and writes its typed status exclusively to `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` ([ADR-0041](0041-service-status-and-logs-without-redis.md), [ADR-0042](0042-native-units-rust-first.md), [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)). The Controller and API read Recorder state from that file only. Redis heartbeats remain in force for Tier 1 services and containerized Tier 2 analysis workers.

**Originally (v0.2.0):** **Every** Python service published its own heartbeat to Redis via the `SilvaService` base class (see [ADR-0019](0019-unified-service-infrastructure.md)). This included the former container Recorder.

*   The heartbeat runs in an isolated `asyncio.Task`, completely decoupled from the service's core logic.
*   `PUBLISH` and `SET` operations are fire-and-forget with a 50ms timeout.
*   Any Redis failure is silently caught — the service continues without interruption.
*   The recording loop has **zero coupling** to the heartbeat task.

> [!IMPORTANT]
> Redis is as stable as TimescaleDB on this hardware (same host, NVMe, no network). The fire-and-forget pattern is not motivated by distrust of Redis — it reflects the principle that a service's core function should never be blocked by a non-essential operation.

### Control via DB + Reconcile-Nudge (State Reconciliation Pattern)

Control flows through the **Database** (desired state), not through HTTP API or Redis commands:

1.  The Web-Interface writes the desired state to the database (e.g., `enabled=false` in `modules`).
2.  A simple `PUBLISH silvasonic:nudge "reconcile"` wakes the Controller immediately (instead of waiting for the reconciliation timer).
3.  The Controller reads the DB, compares desired vs. actual state, and acts via `podman-py`.

This follows the **Kubernetes Operator Pattern** (State Reconciliation) adapted for a single-node system:

*   **DB is the Single Source of Truth** — commands are never lost. If the Controller restarts, it reads the DB and applies the desired state automatically.
*   **The Controller has no HTTP API** (beyond the `/healthy` health endpoint). It is a pure **Listener + Actor**: subscribe to nudge, read DB, act via Podman.
*   **Recorder services** are fully immutable — they do not process runtime commands and are stopped and restarted with new configuration by the Controller.  Background workers (BirdNET, Processor) support runtime tuning of domain parameters (thresholds, sensitivity) via DB Snapshot Refresh at safe loop boundaries — see [ADR-0031](0031-runtime-tuning-snapshot-refresh.md).  Operational parameters (threads, model path) still require a restart.

For details see [controller.md](../services/controller.md) and [Messaging Patterns](../arch/messaging_patterns.md).

### Monitoring: Distributed, Not Centralized

*   **Each Service** → Publishes its own heartbeat to Redis (via `SilvaService`).
*   **Controller** → Additionally publishes Tier 2 container status based on its `podman-py` reconciliation loop (for containers that may not have Redis connectivity yet during startup).
*   **Web-Interface** → Subscribes to Redis, displays live dashboard.
*   **Podman** → Restart policy (`on-failure`) as the last safety net.

> [!NOTE]
> **Amended 2026-12-11 (AS-IS):** Native Recorders are supervised and restarted by systemd (`silvasonic-recorder@.service`, `Restart=always`); the Controller configures them solely through atomic files at `<data_root>/config/recorder/<instance_id>.json` and never calls Podman for Recorders. Analysis workers have Podman restart policy `no` and are restarted by the Controller's reconciler alone ([ADR-0013](0013-tier2-container-management.md) §2.4).

A dedicated Monitor service was rejected as over-engineering for a single-node edge device. External alerting (e-mail on failure) can be a future Web-Interface feature.

## 3. Options Considered

*   **Database-only (connection_state + last_seen_at column):** Rejected. Requires DB polling for UI, adds write load for heartbeats, and mixes ephemeral runtime data with persistent configuration.
*   **Redis-only (remove modules):** Rejected. Desired state must survive Redis restarts. DB is the right home for configuration.
*   **Separate Monitor service:** Rejected. Adds complexity without proportional value on a single-node device.
*   **Redis Streams for lifecycle/control/audit:** Rejected. Lifecycle events are derivable from heartbeats, control flows through DB + Nudge, and business events (recording finished, upload completed) are already tracked in the DB. Four separate channels add complexity without proportional value — one Pub/Sub channel + key-value pattern + nudge covers all needs.
*   **Controller HTTP API for control commands:** Rejected. Imperative commands ("stop now!") can be lost if the Controller restarts. The State Reconciliation pattern (DB write + nudge) is more robust: desired state is always persisted, and reconciliation is idempotent.
*   **Recorder without Redis:** Rejected. Creates a non-uniform pattern where the Controller must proxy Recorder status. With fire-and-forget heartbeats, the Recorder's core function is completely unaffected, and the Web-Interface gets direct, real-time status from all services.

## 4. Consequences

*   **Positive:**
    *   Clear semantic split: DB = "what should be", Redis = "what is".
    *   **Unified pattern:** Every service uses the same `SilvaService` heartbeat — no special cases.
    *   Web-Interface gets real-time status from day one (v0.9.0) via Read + Subscribe — no DB polling, no missed heartbeats.
    *   No separate Monitor service — fewer containers, less complexity.
    *   `modules` table provides a clean, strictly-typed schema for Tier-2 lifecycle orchestration.
    *   Minimal Redis footprint: one Pub/Sub channel + N keys with TTL. No Streams, no Consumer Groups.
*   **Negative:**
    *   Redis becomes a dependency for live status visibility (but not for recording, analysis, or data integrity).
    *   If Redis is down, the Web-Interface loses real-time status. Desired state from DB remains accessible.
    *   No persistent history of runtime state (heartbeats are ephemeral). If needed later, an audit trail can be added to the DB.
    *   `redis-py` becomes a dependency for all services (including Recorder). The library is ~60 KB pure Python with zero C dependencies.
