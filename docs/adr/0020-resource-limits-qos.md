# ADR-0020: Resource Limits & QoS — Protecting Data Capture Integrity

> **Status:** Amended by [ADR-0042](0042-native-units-rust-first.md) • **Date:** 2026-02-21
>
> The 4 GB Raspberry Pi 5 memory budget and OOM priority hierarchy remain in force, moving from Podman container flags to systemd unit directives (`MemoryHigh`, `MemoryMax`, `CPUWeight`, `IOWeight`, `OOMScoreAdjust`, `Nice`) with real negative `OOMScoreAdjust=-999` under [ADR-0042](0042-native-units-rust-first.md).

## 1. Context & Problem

Silvasonic runs on a Raspberry Pi 5 with **4–8 GB RAM**. When Tier 2 analysis workers (BirdNET, BatDetect) perform TensorFlow/TFLite inference concurrently with the Recorder, they can exhaust system memory. The Linux **OOM Killer** then terminates processes to free memory — but it selects victims semi-randomly. In the worst case, it kills the **Recorder**, violating the paramount directive: **Data Capture Integrity**.

This is not a theoretical risk — it is the **expected failure mode** on a memory-constrained edge device running ML workloads.

## 2. Decision

**We chose:** Mandatory Podman resource limits on every Tier 2 container, combined with `oom_score_adj` to establish a QoS priority hierarchy.

### 2.1. Resource Budget

> **Amended 2026-12-06:** the values live in one place per tier, not in this ADR. Its first version listed defaults here that had drifted from what ran (BirdNET `1g` here, `1024m` in `compose.yml`, `512m` in force), named a Weather service that does not exist, and left Controller, Processor and Gateway without any limit.

**AS-IS:** every remaining container sets `memory_limit` and `cpu_limit` (Tier 2 workers) or `mem_limit` and `cpus` (Tier 1), while the native Rust Recorder runs as a systemd template unit (`deploy/native/systemd/silvasonic-recorder@.service`) with cgroup v2 directives (`MemoryLow=64M`, `MemoryHigh=192M`, `MemoryMax=256M`, `CPUWeight=1000`, `IOWeight=1000`, `Nice=-10`, `OOMScoreAdjust=-999`). The Controller passes each Tier 2 worker spec's limits to `podman.containers.create()` before `start()` ([ADR-0013](0013-tier2-container-management.md)); it makes no Podman calls for Recorders.

*   **Tier 2, where the values live:** the Controller's `SYSTEM_WORKERS` (`services/controller/src/silvasonic/controller/worker_registry.py`) for the analysis workers, and `deploy/native/systemd/silvasonic-recorder@.service` for the native Recorder (the former container `RecorderEnvConfig`, `SILVASONIC_RECORDER_MEMORY_LIMIT`, and `SILVASONIC_RECORDER_CPU_LIMIT` were deleted on 2026-12-11 with the container Recorder under [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)). The BirdNET worker's memory limit follows its model (below); the other workers' values are constants.
*   **Tier 1, where the values live:** `compose.yml`. The station play's migrate step repeats the migrate service's, and `tests/unit/test_compose_limits.py` holds the two equal.
*   **The `managed` blocks** of `compose.yml` are templates for containerized analysis workers. `tests/unit/test_compose_limits.py` holds them equal to the Controller's values, verifies the native Recorder unit's `MemoryMax=256M` and `OOMScoreAdjust=-999`, and fails for a service without limits.
*   **How a value is chosen:** the largest private memory measured on the Raspberry Pi 5 with `scripts/measure_station.py`, times about 1.5, rounded up. A container's page cache counts against its limit too and is reclaimed inside it, so a limit near the private peak costs cache, not data. Where a load was not part of the measurement, the source line says so and what it adds.
*   **The Tier 2 CPU quota is passed, but not in force on the station.** The Controller sends it without a period, and Podman 5.4.2 with crun 1.21 drops such a quota silently (rc.2, 2026-12-06: `cpu.max` `max 100000` for the Recorder and BirdNET), so on the station Tier 2 containers run without a CPU limit. The follow-up branch `claude/recorder-cpu-priority` sends the period with the quota. Tier 1's `cpus` reaches Podman as `--cpus`, which sets quota and period together.

**Budget of the default station (amended 2026-12-06).** Kyell set the default board on 2026-12-06: a Raspberry Pi 5 with 4 GB and a 256 GB card; a Pi 5 with 8 GB and an NVMe serves testing and the prototype. The limits of a default station, two Recorders and every analysis worker, add up to at most 2560 MiB. That leaves about 1.4 GiB of the board's roughly 4030 MiB for the kernel, systemd, the Podman service and the page cache. `tests/unit/test_compose_limits.py` adds them up, takes the services a station runs from their `profiles` key, and fails above that; its message names the parts. Limits are ceilings, not reservations: the stack measured on 2026-12-05 used about 700 MiB of private memory. A third microphone adds one Recorder limit; a model that needs more than its worker's limit does not fit until a measurement makes room.

*   **The budget in numbers, as of 2026-12-06** (the test names the current parts when it fails). It assumes a 4 GB Pi 5 with two microphones (one at 48 kHz, one ultrasonic) and both analysis workers: Tier 1 928 MiB (Gateway 64, Controller 160, Processor 192, Redis 128, API 256, fleet agent 128), two Recorders 2 × 256 MiB, two workers 2 × 512 MiB, together 2464 MiB as shipped today, of 2560 MiB. The development mock `web-mock` ran on every station until R11 retired it (2026-12-07); its 128 MiB are no longer part of the sum. The developer database viewer is off on a station (its own profile). The migrate step is a one-shot: on a fresh start it ends before the services start, but on an update or a rollout it runs beside the old stack (`just update`, the station play), so for that moment the limits add up to 2720 MiB (the first rollout off v0.9.1 runs it beside that ref's stack, web-mock and Recorders at 512 MiB included, so more for that once). Recorders at 512 MiB would have brought the sum to 2976 MiB and left about 1 GiB for the kernel, systemd, Podman and the page cache; that alternative was rejected on 2026-12-06.
*   **Recorder memory override (native unit, 2026-12-11):** Raising a station's Recorder cap above the default 256 MiB is now a systemd drop-in for `silvasonic-recorder@.service` (e.g., `MemoryMax=512M`); the former `.env` variable `SILVASONIC_RECORDER_MEMORY_LIMIT` was deleted with the container Recorder. The budget test (`tests/unit/test_compose_limits.py`) still checks the shipped 256 MiB unit default.
*   **Stage 2 Processor ceiling (2026-12-17):** *Measured* on a physical Raspberry Pi 5 (~90,000 recordings on disk): after cut-over `silvasonic-processor.service` held 199–201 MiB cgroup memory against `208M/256M` (103 `memory.high` events during startup and the first half hour, 0 `max`/`oom`), and after a subsequent cold boot it held 206 MiB total (197 MiB anonymous, 223 `memory.high` events, 0 `max`/`oom`). *Inferred* from code reading and a synthetic x86_64 probe (not profiled on the Pi 5): the footprint combines a ~110 MiB Python/dependency baseline, O(N) resident filename sets in `IndexerState._StreamDirectory.known` (~26 MiB at 90,000 dual-stream recordings on x86_64), a transient O(N) `paths` dict during startup reconciliation (~35 MiB on x86_64), and SQLite page cache — extrapolating that x86_64 rate, the ~200 MiB measured footprint would reach `240M` again after roughly ~140,000 more recordings (~230,000 dual-stream recordings in total, reachable on a larger NVMe drive before retention trims). Its Stage 2 unit (`deploy/native/stage2/systemd/silvasonic-processor.service`) was raised by the remaining 32 MiB of 4 GB headroom to `MemoryHigh=240M` / `MemoryMax=288M`, bringing the Stage 2 4 GB steady-state sum (`tests/unit/test_native_units.py`) to `2560 / 2560 MiB` at that time (0 MiB remaining headroom until the Network Helper switch below).
*   **Stage 2 Network Helper ceiling (2026-12-27, [ADR-0059](0059-station-services-to-rust.md) §2.3 step 1):** Switching `deploy/native/stage2/systemd/silvasonic-network-helper.service` to the native Rust binary (which peaked at 2 MB in a virtual station) lowered its limit from `96M/128M` to `24M/32M`, freeing 96 MiB and bringing the Stage 2 4 GB steady-state sum (`tests/unit/test_native_units.py`) to `2464 / 2560 MiB` (Caddy 64, Controller 160, Processor 288, API 256, Fleet-Agent 128, Network-Helper 32, 2 × 256 Recorder (512), BirdNET 512, Bats 512) — **96 MiB remaining headroom**.
*   **BirdNET's limit follows its model (2026-12-07, [ADR-0046](0046-permissive-analysis-models.md) §5).** The Controller resolves the `model` setting and sets the limit with it, from a table of each model's peak and limit (`silvasonic.core.schemas.birdnet_models`; only V2.4's peak is measured on the Pi, the others are estimates from x86_64): V2.4 512 MiB, BNL 768, 12K in FP32 or FP16 1088. `auto` takes the best model whose limit fits what this budget leaves on the host: the host's memory less 1470 MiB reserve, Tier 1's 928, two Recorders and the other workers switched on (`controller/birdnet_model.py`; `tests/unit/test_compose_limits.py` holds its numbers equal to these). On a 4 GB Pi that is 1120 MiB without the bat worker (the 12K model at 1088) and 608 MiB with it (V2.4 at 512; BNL's 768 do not fit); every choice stays within the 2560 MiB. On an 8 GB Pi it is the 12K model. These thresholds rest on estimated limits and move with the Pi's measurement. `SILVASONIC_BIRDNET_MEMORY_LIMIT` replaces the limit, whole MiB or GiB from 256m to 4096m; with it `auto` fits the best model's limit into the override. The worker checks its `memory.max` against the model's peak once more and steps down to the next smaller model where it is above. The budget test still counts the default model's 512 MiB.
*   **BirdNET V2.4 retired and 4 GB native BirdNET ceiling raised to 768M (2026-12-29, [ADR-0046](0046-permissive-analysis-models.md) §6):** BirdNET+ V3.0 is now the only bird model (`12K` 1088 MiB, `12K FP16` 1088 MiB, `BNL` 768 MiB) and `auto` is the default, with the fallback chain ending at `BNL`. Because a 4 GB Pi 5 is the default station ([ADR-0049](0049-reference-hardware-media-and-platforms.md)), `deploy/native/stage2/systemd/silvasonic-birdnet.service` ships with `MemoryHigh=640M` / `MemoryMax=768M` on `<= 4096 MiB` hosts (raised to `1024M/1152M` on `> 4096 MiB` hosts by `silvasonic-memory-class.service`; Bats stays `448M/512M` on 4 GB): `auto` runs `BNL` on a 4 GB station (with or without Bats) and `12K` above 4 GB, and both the Controller (`NativeReconciliationLoop`) and the worker apply the same rule against the native unit ceiling (`auto` by build limit, a named build by peak across its fallback chain; `SILVASONIC_BIRDNET_MEMORY_LIMIT` is removed — a systemd drop-in is the way to another limit). Raising BirdNET from `512M` to `768M` raises the Stage 2 4 GB steady-state cap from `2560 MiB` to **`2720 MiB`**, and the shipped sum (`tests/unit/test_native_units.py`) is **`2720 / 2720 MiB`** (`2464 - 512 + 768`, **0 MiB headroom** — any further service must make room). Why `2720 MiB` fits a 4 GB native board: the earlier `2560 MiB` cap left room for the Podman service and `conmon`, which a native station does not run; about `1.3 GiB` of the board's roughly `4030 MiB` remain for the kernel, systemd, and page cache; limits are ceilings, not reservations; and both analysis workers are the first processes the OOM killer terminates (`OOMScoreAdjust=500`), while the Recorder remains last (`OOMScoreAdjust=-999`). BNL's memory figures (`479 MiB` peak / `768 MiB` limit) are estimates from x86_64 and measurement on a physical 4 GB Pi 5 remains open. Where a restrictive drop-in or load failure leaves even BNL unable to fit or load, the Controller logs `birdnet.no_model_fits` and marks optional `birdnet` health failed while the worker holds unhealthy (`hold_unhealthy`) naming both the memory it has and the memory it needs instead of risking audio capture.

**TO-BE: the station's proof of the Recorder's 256 MiB.** The limit is derived; the station proof for the native Rust Recorder is still open (tracked in [ADR-0051](0051-rust-recorder-and-flac-first-storage.md) and `deploy/native/accept_recorder.py`). For historical reference, the former containerized Recorder measured anonymous memory of 67 MiB at rest, 81 MiB at a 19 s write stall (Pi 5, 2026-12-06), about 84 MiB at the 20 s queue ceiling, and a peak of 64 MiB across 15 instances in gate run 42 (page cache included; gate run 36: 57 of 65 MiB anonymous). The native unit ships with `MemoryMax=256M` (`deploy/native/systemd/silvasonic-recorder@.service`) and is proved on the station via `accept_recorder.py --soak` with `memory.events` (`oom`, `oom_kill` at 0) and zero lost audio.

### 2.2. OOM Priority Hierarchy

The `oom_score_adj` parameter tells the Linux kernel which processes to kill first when memory is exhausted. Range: -1000 (never kill) to +1000 (kill first).

| OOM Priority     | `oom_score_adj` | Services                    | Rationale                                             |
| ---------------- | --------------- | --------------------------- | ----------------------------------------------------- |
| **Protected**    | `-999`          | Recorder                    | Data Capture Integrity is paramount. Never kill.      |
| **Infrastructure** | `300`         | Tier 1 infrastructure       | Restartable; must sit above the Recorder (§2.3).      |
| **Expendable**   | `500`           | BirdNET, bats               | Optional features — safe to kill and restart.         |

> [!IMPORTANT]
> The Recorder MUST always set `oom_score_adj=-999`. This is the **last line of defense** for Data Capture Integrity. Even if resource limits are misconfigured or a bug causes a memory leak, the kernel will kill every other container before touching the Recorder.

### 2.3. Rootless Podman Clamps the Recorder

**AS-IS:** Lowering `oom_score_adj` below the value of the process that starts the container needs `CAP_SYS_RESOURCE`, which rootless Podman lacks. It clamps the request silently: the Recorder asks for `-999` and runs with the user session's own value, `200` under a desktop or systemd user session, `0` under SSH (measured with Podman 5.8). Raising is always allowed, so the hierarchy holds by keeping every other container *above* that floor:

*   **Tier 1** containers start with `300`. podman-compose (1.6) ignores the compose key `oom_score_adj`, so `scripts/compose.py` passes `--podman-run-args=--oom-score-adj=300` to every compose run. Quadlets (v1.0.0) can pass the same flag with `PodmanArgs=`.
*   **Analysis workers** keep `500`, set by the Controller.
*   The native **Recorder** runs as a systemd system unit (`silvasonic-recorder@.service`) and receives true kernel `OOMScoreAdjust=-999`, `CPUWeight=1000`, `IOWeight=1000`, and `Nice=-10` without rootless Podman clamping ([ADR-0042](0042-native-units-rust-first.md), [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)). Remaining Tier 1 containers stay at `300` and analysis worker containers at `500`, strictly above the Recorder.

With the Recorder moved to a native systemd unit at `OOMScoreAdjust=-999`, it sits below both host user processes and every remaining container (Tier 1 at `300`, analysis workers at `500`).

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
