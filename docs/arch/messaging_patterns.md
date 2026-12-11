# Messaging Patterns & Protocols

> **Status:** Normative (Mandatory) · **Implemented:** Partial (since v0.1.0) — Critical Path (§1.1) is AS-IS; Redis / Interactive Path (§1.2, §3–§6) is AS-IS (since v0.2.0)
> **Scope:** System-wide inter-service communication

This document defines the communication standards within Silvasonic — how services discover work, exchange status, and receive commands.

---

## 1. Architectural Decision: Hybrid Communication

To satisfy **Data Capture Integrity**, the system employs a **Hybrid Architecture** that separates the critical recording/analysis path from the interactive UI path.

### 1.1. The Critical Path (Polling)

**Philosophy:** The Filesystem and Database are the Source of Truth. No message broker dependency.

*   **Recorder → Processor:** **Filesystem Polling.** The Processor watches the Recorder's workspace directories for new audio files and indexes them into the `recordings` table.
*   **Processor → Workers:** **Database Polling.** Workers (BirdNET, Bats) independently poll the `recordings` table for unanalyzed files using a short claim (`UPDATE … RETURNING` with a lease, ADR-0037). See [ADR-0018](../adr/0018-worker-pull-orchestration.md).

> [!TIP]
> The critical path has **zero dependency on Redis**. If Redis goes down, recording, ingestion, and analysis continue uninterrupted.

### 1.2. The Interactive Path (Redis, v0.2.0+)

**Philosophy:** Responsiveness for the User Interface. Best-effort, but reliable in practice (Redis is as stable as the database on this hardware).

*   **Service Heartbeats → UI Service:** Every service publishes periodic heartbeats to Redis. The development mock `web-mock` read them with the **Read + Subscribe Pattern** until it was retired on 2026-12-07; AS-IS the API reads each service's latest status (ADR-0041), and TO-BE it is the subscriber and clients get the status from it (see §4).
*   **Service Control → DB + Nudge:** The UI Service writes desired state changes to the database (e.g., `enabled=false`). A simple `PUBLISH silvasonic:nudge "reconcile"` wakes the Controller to act immediately. See [ADR-0017](../adr/0017-service-state-management.md).

> [!IMPORTANT]
> The interactive path is **best-effort**. If Redis is unavailable, the UI loses real-time status, but all critical operations (recording, analysis, upload) continue via the filesystem/DB path.

---

## 2. Service State: Desired vs. Actual

See [ADR-0017](../adr/0017-service-state-management.md) for the full decision.

| Dimension                  | Storage                                    | Written By                        | Read By       |
| -------------------------- | ------------------------------------------ | --------------------------------- | ------------- |
| **Desired State** (config) | `modules` table (DB)              | Admin / Web-Interface             | Controller    |
| **Actual State** (runtime) | Status file `<runtime>/<instance_id>/status.json` (§2.1), and Redis: `SET` with TTL + `PUBLISH` (see §3) | Each service (via `SilvaService`) | API from the files (ADR-0032), Controller watchdog from Redis |

### 2.1. Status Files (ADR-0041 §5, first stage)

> **Status:** AS-IS since the first stage of ADR-0041; the watchdog moves onto them in the second.

*   **Writer:** `silvasonic.core.heartbeat` writes each heartbeat to `<runtime>/<instance_id>/status.json` before the Redis `SET`, by a rename onto the name, so a reader never sees half a file. The write is best-effort: a failure is logged once and costs neither the service nor its Redis heartbeat. Instance ids are those of §3.
*   **Directory:** `SILVASONIC_RUNTIME_PATH`, a tmpfs (`/run/silvasonic` on a station, with automatic dev fallback to `$XDG_RUNTIME_DIR/silvasonic` when unset; `/run/silvasonic` in a container; [Filesystem Governance](filesystem_governance.md) §1). Without it nothing is written or read, and status stays in Redis alone.
*   **Readers:** `silvasonic.core.runtime_status` lists the directory and judges each file by when it last changed (`Freshness`): its modification time, bounded by the reader's own monotonic clock (never negative; a change since the last look no older than that look); a status unchanged for three of its writer's intervals (`interval_s` in the payload, at least 30 s) counts as gone. The API reads status this way.

---

## 3. Redis Usage — Minimal and Unified

> **Status:** Implemented (since v0.2.0)

Redis serves exactly **four purposes** for Silvasonic:

| Mechanism                     | Redis Command                             | Purpose                                                     |
| :---------------------------- | :---------------------------------------- | :---------------------------------------------------------- |
| **Current Status** (snapshot) | `SET silvasonic:status:<id> <json> EX <TTL>` | Readable anytime. TTL auto-expires key if service stops (`HEARTBEAT_TTL_MIN_S`, `HEARTBEAT_TTL_MULTIPLIER` in `silvasonic.core.schemas.status`) |
| **Live Updates** (push)       | `PUBLISH silvasonic:status <json>`        | Real-time notification for UI subscribers      |
| **Live Logs** (push)          | `PUBLISH silvasonic:logs <json>`          | Container log streaming for UI subscribers (ADR-0022)        |
| **State Reconciliation** (nudge)| `PUBLISH silvasonic:nudge "reconcile"` | Wake-up signal for the Controller (ADR-0017)                |

No Redis Streams, no Consumer Groups, and no other channels beyond these four.

### Instance ID Convention

Services are identified by a combination of `service` (type) and `instance_id` (unique instance):

| Service Type              | `instance_id`            | Key Example                        |
| ------------------------- | ------------------------ | ---------------------------------- |
| Tier 1 Singletons         | `= service name`         | `silvasonic:status:controller`     |
| Recorder (multi-instance) | `= microphones.hardware_id`         | `silvasonic:status:ultramic-01`    |
| ~~Uploader~~ (archived) | — | Upload is now handled by the Processor's Cloud-Sync-Worker (v0.6.0) |
| Tier 2 Singletons         | `= service name`         | `silvasonic:status:birdnet`        |

---

## 4. Read + Subscribe Pattern

The subscriber uses a two-step pattern to ensure no heartbeats are missed. **AS-IS**, nothing subscribes: the subscriber was `web-mock`, retired on 2026-12-07. **TO-BE**, it is the API ([ADR-0032](../adr/0032-api-first-station-contract.md)): it reads and subscribes on the station and passes status on to its clients as Server-Sent Events; no client reads Redis itself.

```
1. On page load:   KEYS silvasonic:status:*  →  read all current statuses
2. Then:           SUBSCRIBE silvasonic:status  →  receive live updates
```

This solves the inherent problem of Pub/Sub (fire-and-forget): if the UI subscribes *after* a heartbeat was published, it would miss the latest status. The `SET` with TTL ensures the current snapshot is always available.

---

## 5. Heartbeat Payload Schema

> **Status:** Implemented (since v0.2.0)

**Every** service uses the same JSON schema, published by the `SilvaService` base class. The canonical schema definition is in [ADR-0019 §2.4](../adr/0019-unified-service-infrastructure.md); the model is `HeartbeatPayload` in `silvasonic.core.schemas.status`, which adds `interval_s`, the seconds until the next heartbeat, for a reader to judge freshness by. All payloads **MUST** be valid JSON and validated via Pydantic models ([ADR-0012](../adr/0012-use-pydantic.md)).

---

## 6. Control Flow — State Reconciliation Pattern

Control is **declarative** (DB desired state), not imperative (HTTP commands). This follows the Kubernetes Operator Pattern:

```
┌──────────────────────────────────────────────────────────────────┐
│  State Reconciliation (DB + Nudge)                               │
│                                                                  │
│  1. UI Service ──[DB Write]──► Database (desired state)            │
│  2. UI Service ──[PUBLISH silvasonic:nudge]──► Redis               │
│  3. Controller ──[wakes up, reads DB]──► reconcile()              │
│  4. Controller ──[podman-py]──► Podman ──► start/stop containers │
└──────────────────────────────────────────────────────────────────┘
```

The nudge is a simple wake-up signal — not a command. If the nudge is lost (Controller restarting), the reconciliation timer catches up. The DB desired state is never lost.

> [!NOTE]
> Recorder services are fully immutable — configuration changes require a container restart via the Controller. Background workers (BirdNET, Processor) support runtime tuning of domain parameters via DB Snapshot Refresh at safe loop boundaries — see [Lifecycle & Configuration](lifecycle-configuration.md) and [ADR-0031](../adr/0031-runtime-tuning-snapshot-refresh.md).

---

## 7. Communication Flow Overview

```
┌─────────────────────────────────────────────────────────────┐
│ CRITICAL PATH (Filesystem + DB — no Redis dependency)       │
│                                                             │
│  Recorder ──[WAV files]──► Processor ──[DB INSERT]──► DB    │
│                                                             │
│  BirdNET ──[UPDATE … RETURNING claim]──► DB                 │
│  Bats ──[UPDATE … RETURNING claim]──► DB                    │
└─────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────┐
│ INTERACTIVE PATH (Redis + DB, v0.2.0+)                      │
│                                                             │
│  All Services ──[heartbeat]──► Redis ──► API                │
│  UI Service ──[DB write + nudge]──► Controller ──► Podman       │
└─────────────────────────────────────────────────────────────┘
```

---

## See Also

*   [ADR-0017: Service State Management](../adr/0017-service-state-management.md)
*   [ADR-0018: Worker Pull Orchestration](../adr/0018-worker-pull-orchestration.md)
*   [ADR-0019: Unified Service Infrastructure](../adr/0019-unified-service-infrastructure.md)
*   [ADR-0022: Live Log Streaming](../adr/0022-live-log-streaming.md)
*   [ADR-0013: Tier 2 Container Management](../adr/0013-tier2-container-management.md)
*   [ADR-0031: Runtime Tuning via DB Snapshot Refresh](../adr/0031-runtime-tuning-snapshot-refresh.md)
*   [ADR-0011: Audio Recording Strategy](../adr/0011-audio-recording-strategy.md)
*   [Lifecycle & Configuration](lifecycle-configuration.md)
*   [Filesystem Governance](filesystem_governance.md)
