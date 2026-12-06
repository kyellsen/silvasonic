# ADR-0020: Resource Limits & QoS — Protecting Data Capture Integrity

> **Status:** Accepted • **Date:** 2026-02-21

## 1. Context & Problem

Silvasonic runs on a Raspberry Pi 5 with **4–8 GB RAM**. When Tier 2 analysis workers (BirdNET, BatDetect) perform TensorFlow/TFLite inference concurrently with the Recorder, they can exhaust system memory. The Linux **OOM Killer** then terminates processes to free memory — but it selects victims semi-randomly. In the worst case, it kills the **Recorder**, violating the paramount directive: **Data Capture Integrity**.

This is not a theoretical risk — it is the **expected failure mode** on a memory-constrained edge device running ML workloads.

## 2. Decision

**We chose:** Mandatory Podman resource limits on every Tier 2 container, combined with `oom_score_adj` to establish a QoS priority hierarchy.

### 2.1. Resource Budget

> **Amended 2026-12-06:** the values live in one place per tier, not in this ADR. Its first version listed defaults here that had drifted from what ran (BirdNET `1g` here, `1024m` in `compose.yml`, `512m` in force), named a Weather service that does not exist, and left Controller, Processor and Gateway without any limit.

Every container sets `memory_limit` and `cpu_limit` (Tier 2) or `mem_limit` and `cpus` (Tier 1). The Controller passes a Tier 2 spec's limits to `podman.containers.create()` before `start()` ([ADR-0013](0013-tier2-container-management.md)).

*   **Tier 2, where the values live:** the Controller's `SYSTEM_WORKERS` (`services/controller/src/silvasonic/controller/worker_registry.py`) for the analysis workers, `RecorderEnvConfig` (`container_spec.py`) for the Recorder. Only the Recorder's two values can be overridden, by `SILVASONIC_RECORDER_MEMORY_LIMIT` and `SILVASONIC_RECORDER_CPU_LIMIT`; the workers' are constants.
*   **Tier 1, where the values live:** `compose.yml`.
*   **The `managed` blocks** of `compose.yml` are templates. `tests/unit/test_compose_limits.py` holds them equal to the Controller's values and fails for a service without both limits.
*   **How a value is chosen:** the largest private memory measured on the Raspberry Pi 5 with `scripts/measure_station.py`, times about 1.5, rounded up. A container's page cache counts against its limit too and is reclaimed inside it, so a limit near the private peak costs cache, not data. Where a load was not part of the measurement, the source line says so and what it adds.

**Budget of the default station (amended 2026-12-06).** Kyell set the default board on 2026-12-06: a Raspberry Pi 5 with 4 GB and a 256 GB card; a Pi 5 with 8 GB and an NVMe serves testing and the prototype. The limits of a default station, two Recorders and every analysis worker, add up to at most 2560 MiB. That leaves about 1.4 GiB of the board's roughly 4030 MiB for the kernel, systemd, the Podman service and the page cache. `tests/unit/test_compose_limits.py` adds them up and fails above that, and its message names the parts. Limits are ceilings, not reservations: the stack measured on 2026-12-05 used about 700 MiB of private memory. A third microphone adds one Recorder limit; a model that needs more than its worker's limit does not fit until a measurement makes room.

*   **The budget in numbers.** It assumes a 4 GB Pi 5 with two microphones (one at 48 kHz, one ultrasonic) and both analysis workers: Tier 1 928 MiB (Gateway 64, Controller 160, Processor 192, Redis 128, API 256, fleet agent 128), two Recorders 2 × 256 MiB, two workers 2 × 512 MiB, together 2464 of 2560 MiB. Recorders at 512 MiB would bring it to 2976 MiB and leave about 1 GiB for the kernel, systemd, Podman and the page cache; that alternative was rejected on 2026-12-06.
*   **The Recorder's 256 MiB are derived, and the station's proof is still open.** Not reclaimable in the worst case are about 118 MiB: anonymous memory of 67 MiB at rest, 81 MiB at a 19 s write stall (Pi 5, 2026-12-06), about 84 MiB at the queue's 20 s ceiling, plus at most about 34 MiB of dirty pages at this limit (the memory cgroup's `dirty_ratio` of 20 %). The rest is page cache, reclaimed inside the limit. Gate run 42 measured a peak of 64 MiB across 15 Recorder containers at 256 MiB. A station proves it in the first step of the rollout that brings this limit: each Recorder recreated with 256 MiB, write stalls of up to 19 s, and as acceptance criteria the anonymous peak, `memory.events` with `max`, `oom` and `oom_kill` at 0, and no audio lost. Until then the stations run 512 MiB, the value of their tag.
*   **The way back is one line** in the station's `.env`, `SILVASONIC_RECORDER_MEMORY_LIMIT=512m` ([deploy/prototype/README.md](../../deploy/prototype/README.md)). The budget judges the default, not a station's override (`tests/unit/test_compose_limits.py`).

### 2.2. OOM Priority Hierarchy

The `oom_score_adj` parameter tells the Linux kernel which processes to kill first when memory is exhausted. Range: -1000 (never kill) to +1000 (kill first).

| OOM Priority     | `oom_score_adj` | Services                    | Rationale                                             |
| ---------------- | --------------- | --------------------------- | ----------------------------------------------------- |
| **Protected**    | `-999`          | Recorder                    | Data Capture Integrity is paramount. Never kill.      |
| **Infrastructure** | `300`         | Tier 1 infrastructure       | Restartable; must sit above the Recorder (§2.3).      |
| **Expendable**   | `500`           | BirdNET, BatDetect, Weather | Optional features — safe to kill and restart.         |

> [!IMPORTANT]
> The Recorder MUST always set `oom_score_adj=-999`. This is the **last line of defense** for Data Capture Integrity. Even if resource limits are misconfigured or a bug causes a memory leak, the kernel will kill every other container before touching the Recorder.

### 2.3. Rootless Podman Clamps the Recorder

**AS-IS:** Lowering `oom_score_adj` below the value of the process that starts the container needs `CAP_SYS_RESOURCE`, which rootless Podman lacks. It clamps the request silently: the Recorder asks for `-999` and runs with the user session's own value, `200` under a desktop or systemd user session, `0` under SSH (measured with Podman 5.8). Raising is always allowed, so the hierarchy holds by keeping every other container *above* that floor:

*   **Tier 1** containers start with `300`. podman-compose (1.6) ignores the compose key `oom_score_adj`, so `scripts/compose.py` passes `--podman-run-args=--oom-score-adj=300` to every compose run. Quadlets (v1.0.0) can pass the same flag with `PodmanArgs=`.
*   **Analysis workers** keep `500`, set by the Controller.
*   The **Recorder** still requests `-999`, which takes full effect under rootful Podman. It logs the value the kernel applies (`recorder.oom_score_adj`) and reports it in its heartbeat (`meta.recording.oom_score_adj`), so the protection is observed, not assumed.

Rootless, the Recorder is therefore killed last among Silvasonic's containers, but no earlier than other host processes at the same floor.

## 3. Options Considered

*   **No limits (trust the workloads):** Rejected. ML workloads are unpredictable; a single inference batch can exhaust available RAM.
*   **Systemd-level cgroup limits (per-user slice):** Rejected. Podman already uses cgroups v2 under the hood. Per-container limits via `podman run` are more granular and auditable.
*   **Memory limits only (no `oom_score_adj`):** Rejected. Limits alone don't protect the Recorder if *total* system memory is exhausted. `oom_score_adj` is the defense-in-depth layer.
*   **`oom_score_adj=-1000` for Recorder:** Rejected. `-1000` is "unkillable" — the kernel will deadlock rather than free memory. `-999` provides near-maximum protection while permitting the kernel to function correctly.

## 4. Consequences

*   **Positive:**
    *   **Data Capture Integrity guaranteed:** The Recorder is the last container the OOM Killer targets.
    *   **Predictable behavior:** Each container has a known memory ceiling.
    *   **Defense in depth:** Two independent mechanisms — resource limits + OOM priority.
    *   **Scalable to hardware variants:** Resource budgets are configurable per device class.
*   **Negative:**
    *   Analysis workers **will be killed** if they exceed their memory limit.
    *   CPU limits may slow inference on a 4-core RPi 5.
    *   Resource budgets must be monitored and tuned in production.

## 5. References

*   [ADR-0013: Tier 2 Container Management](0013-tier2-container-management.md) — Container lifecycle, `Tier2ServiceSpec`
*   [VISION.md §Design Principles](https://github.com/kyellsen/silvasonic/blob/main/VISION.md) — Resource Isolation principle
