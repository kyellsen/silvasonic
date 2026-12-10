# Contract: `service-status`

> **Status:** Normative (**AS-IS** writer & API reader; **TO-BE** Controller watchdog & Redis removal) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.status.HeartbeatPayload`
> **JSON Schema:** [`contracts/service-status/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/service-status/schema.json)
> **Authority:** [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-4, D-5, D-8)

## 1. Purpose

Every Silvasonic station service periodically writes a single JSON document describing its health, activity, and resource telemetry. This replaces Redis status keys and container HTTP `/healthy` probes while keeping one identical format across Python and Rust services.

## 2. File Location, Ownership & Transport

*   **AS-IS (containers):** Written to `$XDG_RUNTIME_DIR/silvasonic/<instance_id>/status.json` (mounted at `/run/silvasonic` in containers) alongside legacy Redis `SET`/`PUBLISH`.
*   **TO-BE (native units, [ADR-0042](../../adr/0042-native-units-rust-first.md)):** Written to `/run/silvasonic/<instance_id>/status.json` (tmpfs). `/run/silvasonic` is created and owned exclusively by one `systemd-tmpfiles` rule (`silvasonic:silvasonic`, `0755`); no service unit declares `RuntimeDirectory=silvasonic`. Redis is removed.
*   **Atomic replace:** Writers write to `.status.json.tmp` in the instance's subdirectory and call `rename(2)` onto `status.json`. Readers never observe a partial document.
*   **Safety limits:** Readers open files with `O_NOFOLLOW | O_NONBLOCK`, require a regular file, and ignore any document larger than **64 KiB** (`MAX_STATUS_BYTES`).
*   **Best-effort:** A status write failure is logged once until recovery and never interrupts audio capture.

## 3. Freshness & Liveness Semantics (AS-IS)

Readers never rely on comparing `timestamp` against the wall clock, because a station without an RTC jumps when NTP first synchronises ([ADR-0041 §2](../../adr/0041-service-status-and-logs-without-redis.md)):

*   Each reader tracks file modification times (`mtime_ns`) against its own monotonic clock (`silvasonic.core.runtime_status.Freshness`).
*   A status file counts as stale (absent) once unchanged for `max(30.0, 3 * interval_s)` seconds (`interval_s` defaults to `10.0` when omitted or `null`).
*   `instance_id` inside the JSON document must match its parent directory name; mismatches are ignored by readers.

## 4. Payload Conventions

Required fields are `service`, `instance_id`, `timestamp`, `health`, `activity`, and `meta`; `interval_s` is optional (`> 0` when present).

*   **`health`** (open object): Conventionally `{"status": "ok" | "degraded" | "error", "components": {<name>: {"healthy": bool, "details": str}}}`. Kept open for backward compatibility with minimal writers.
*   **`meta`** (open object): Conventionally includes:
    *   `resources`: per-process CPU, memory, and thread counts (`cpu_percent`, `memory_mb`, `num_threads`).
    *   `host_resources` (Controller only): host-wide CPU, RAM, and disk metrics read by the Station API.
    *   `recording` (Recorder only): `oom_score_adj`, `segment_count`, `restart_count`, `config_revision`.

## 5. Compatibility

`service-status` is frozen at the structure already emitted by Python (`HeartbeatPublisher`) and Rust (`health.rs`). Additions within major version `1` are optional fields or new keys inside `meta`; existing required keys and types never change.
