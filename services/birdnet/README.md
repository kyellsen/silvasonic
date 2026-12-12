# silvasonic-birdnet

> **Status:** implemented (since v0.8.0; native unit readiness in v0.13.0) · **Tier:** 2 (Application, Managed by Controller) · **Instances:** Single · **Port:** none (native systemd unit; legacy container `/healthy` port `9500` only while `SILVASONIC_HEALTH_HTTP_ENABLED=true`, Ruling E-5)
>
> 📋 **User Stories:** [birdnet.md](../../docs/user_stories/birdnet.md) · **Architecture:** [ADR-0042](../../docs/adr/0042-native-units-rust-first.md) (§2.4, §2.5, §2.6, §2.10)

**AS-IS:** Offline on-device inference service for avian species classification: BirdNET V2.4 on LiteRT by default, BirdNET+ V3.0 on ONNX Runtime (12K in FP32 or FP16, or BNL) when the `model` setting names it or `auto` chooses it (ADR-0046 §5). Automatically analyzes indexed recordings, writes detections and minimal `species` rows to SQLite, and extracts audio clips of detected bird calls. Supports native systemd readiness under ADR-0042: E-1 presence-only idle activation with lazy ML/numeric imports (about `86 MiB` idle RSS once bytecode is precompiled, meeting the `<= 100 MiB` bound; about `103–111 MiB` today when compiling without bytecode caches), native cgroup v2 `memory.max` hierarchy reading, `SILVASONIC_DATA_ROOT` path derivation (`<data_root>/models/birdnet`), `sd_notify` watchdog/readiness, zero listening TCP ports, and strictly offline execution (no `httpx` or `EnrichmentTask`; species portrait fetching lives solely in [`silvasonic-processor`](../processor/README.md)). Legacy container defaults remain active until Wave 7 (Ruling E-5).
**TO-BE:** Runs exclusively as `silvasonic-birdnet.service` (`Type=notify`, `WatchdogSec=180s`, `PrivateNetwork=yes`, `IPAddressDeny=any`, `SILVASONIC_WORKER_MARKER_REQUIRED=true`, zero TCP ports, no Redis) from a native release build shipping precompiled bytecode (added in a separate package so stations idle at `<= 100 MiB` from first boot) once Wave 7 retires containers and Redis from stations, plus custom model fine-tuning (v1.0.0+).

---

## 1. The Problem / The Gap

*   **Audible Analysis:** Identifying bird species from audio recordings requires automated classification — manual review of 24/7 field recordings is infeasible.
*   **Model Complexity:** BirdNET is a pipeline of an acoustic model, a range model, label tables and custom logic, requiring a dedicated service to encapsulate the inference workflow and memory management.
*   **Resource Constraints:** Running ML inference on an RPi 5 demands explicit memory management (`gc.collect()`, executor-bound I/O) to prevent OOM conditions during continuous operation.

## 2. User Benefit

*   **Biodiversity Insight:** Automatic species lists per recording session, location, and time period — no manual listening required. (US-B01)
*   **Location Awareness:** Species detection is restricted to regionally and seasonally occurring species using the model's range model and station coordinates. (US-B03)
*   **Tunable Accuracy:** Minimum confidence, sensitivity, overlap, and processing order are adjustable via database configuration. (US-B04, US-B07)
*   **Backlog Processing:** The worker autonomously processes accumulated recordings when enabled or re-enabled. (US-B06)
*   **Audio Evidence:** Each detection includes an extracted WAV clip with configurable padding for manual verification. (US-B01)

---

## 3. Core Responsibilities (AS-IS)

### Inputs

*   **Audio Files:** Processed recordings (48 kHz) from the Recorder workspace, or the raw file of a raw-only microphone, which is 48 kHz by profile rule (ADR-0011). Mounted **read-only** (Consumer Principle, ADR-0009). A file at another rate is not analysed and its `analysis_state` entry becomes `skipped` with reason `sample_rate_unsupported`. A model that takes another rate (V3.0: 32 kHz) gets the 48 kHz audio resampled by the worker; the Recorder is not touched. The check reads the file itself, not `recordings.sample_rate_hz`, which holds the microphone's native rate.
*   **Database Queue:** Polls for unanalyzed files via the Worker Pull Pattern (ADR-0018).
*   **Database Configuration:** Reads the `birdnet` and `station` sections of the `settings` table via Snapshot Refresh (ADR-0031): `model`, `min_confidence`, `sensitivity`, `overlap_s`, `clip_padding_s`, `thread_count`, `processing_order`, and the station's `latitude`/`longitude`.
*   **Activation Marker (E-1):** When `SILVASONIC_WORKER_MARKER_REQUIRED=true`, watches presence only of `<data_root>/config/modules/birdnet.enabled` (polled every `2.0 s`; file contents are never parsed). Absent means healthy `idle` with zero ML/numeric libraries imported.

### Processing

*   **Model Choice:** The `model` setting names a model or `auto`: `birdnet-plus-3.0-12k` (FP32, 11 725 classes, the model of V3.0's published quality figure), `birdnet-plus-3.0-12k-fp16` (the same at half the size), `birdnet-plus-3.0-10k-bnl` (pruned, FP16, 10 064 classes), or `birdnet-2.4`, the default until the measurement on the Pi. Each model is a row in `analysis_models` and a set of files checked against their SHA-256 before loading.
    *   **The Controller chooses, the worker follows** (ADR-0020 §2.1). The Controller resolves the setting, sets the worker's memory limit with the model and names it in `SILVASONIC_BIRDNET_MODEL`; another choice recreates the worker, so the worker does not switch models itself. `auto` takes the best of 12K, 12K FP16 and BNL whose limit fits what the default station's budget leaves on the host, V2.4 where none fits; with today's limits that is the 12K model on a 4 GB Pi without the bat worker (1120 MiB left, 1088 taken), V2.4 with it (608 MiB left), the 12K model on an 8 GB Pi. **The limits are estimates** (1.5 times a peak measured on x86_64; V2.4's alone is measured on the Pi): V2.4 512 MiB, BNL 768, 12K and 12K FP16 1088 (`silvasonic.core.schemas.birdnet_models`); so are the thresholds that follow from them, until `scripts/measure_birdnet_models.py` measures them on the Pi. FP16 gets FP32's numbers: on x86_64 ONNX Runtime widens it and it peaked higher (663 against 647 MiB).
    *   **A model that does not fit or does not load** gives way to the next smaller one, 12K, 12K FP16, BNL, V2.4. The worker compares each model's peak with its effective cgroup v2 `memory.max` first (resolved from `/proc/self/cgroup` `0::<rel_path>` walking up to `/sys/fs/cgroup/memory.max`, so native systemd unit `MemoryMax=` drop-ins and parent slice caps apply alongside container limits — see [Native Cgroup v2 Memory Limit Reading](#native-cgroup-v2-memory-limit-reading-as-is)): a model above it is not loaded at all (`birdnet.model_too_large`, an error where the model was asked for by name). A model that fails to load (files missing, a row in `analysis_models` that differs) is logged once as `birdnet.model_fallback` with the model that runs instead. When no model of the chain fits or loads, the worker holds: it stays up, reports `birdnet` unhealthy with the reason and claims nothing until it is stopped (`SilvaService.hold_unhealthy`) or its E-1 activation marker is removed. Ending instead would let the Controller or systemd restart it into the same failure within seconds, and every start reads and hashes the model files; a worker whose heartbeat reports the error is kept.
    *   **A worker started without the Controller's variable** (by hand, or by a Controller from before the variable) runs the setting itself, `auto` as the best model whose limit fits its `memory.max`, and loads another model when the setting changes, at the next refresh. The model in use is released first, so only one is in memory. If the new one does not load, the worker steps down its chain (`birdnet.model_change_failed` where none loads, and the worker ends for a fresh process), and the failed value is not tried again until the setting changes.
    *   **A database that cannot take the model's row** (locked, unavailable) says nothing about the model: the worker reports `database_unavailable` and registers the row again after `DB_RETRY_INTERVAL_S` (`birdnet.model_registration_retry`), without failing the model or falling back. Only a row that describes the model differently (`AnalysisModelConflictError`) counts as a model that cannot be loaded.
    *   Which model becomes the Pi's default is decided by a measurement there (milestone v0.9.0).
*   **Native Inference:** Loads the model once (resident in memory) through its runtime: V2.4 on `ai-edge-litert`, whose output is logits; V3.0 on `onnxruntime`, whose graph ends in the sigmoid. `engine.py` hides the difference behind one interface, and the `sensitivity` setting acts on both as the same slope on the logit. Splits processed recordings into 3-second audio windows and runs inference per chunk on a background thread; for V3.0 the recording is resampled to 32 kHz once (`soxr`, high quality), not per window. When the windows do not divide the recording evenly, one extra window is aligned to its end, so every sample is analysed (a 10 s segment without overlap gets windows at 0, 3, 6 and 7 s). No CLI subprocess, no CSV intermediaries, no `birdnetlib` wrapper (ADR-0027).
*   **Segment Boundaries:** The Recorder splits audio into segments, which can cut a call in two. When the previous segment of the same microphone ends where the current one starts (within 1 s) and is still on disk, its last 1.5 s are prepended and one extra *seam window* spans the boundary. Its detections belong to the current recording and start up to 1.5 s before it. A gap (Recorder restart, device unplugged) or a deleted predecessor skips the seam window. Cost: one more inference per segment.
*   **Location Filtering:** Runs the range model of the model in use with station coordinates + week-of-year to generate a species mask, at BirdNET's threshold of 0.03. A class the range model does not know (a V3.0 sound class) is never filtered. Species outside the geographic/seasonal range are excluded from results. The week (BirdNET's 48-week year, four per month) comes from each recording's own timestamp, so a backlog is filtered by the season it was recorded in; masks are cached per week and dropped when the location changes. The range model is loaded for each new week and released once its mask is built, so it holds no memory between weeks.
*   **Clip Extraction:** Extracts WAV audio clips for each detection (detection time range ± configurable padding).
*   **Offline Species Registration:** Registers detected labels into `species` (`ON CONFLICT DO NOTHING`) and fills missing model common names locally without any network call. Outbound Wikipedia/Wikimedia portrait enrichment is no longer run by BirdNET — it lives solely in [`silvasonic-processor`](../processor/README.md) so analysis workers run strictly offline under `PrivateNetwork=yes` and `IPAddressDeny=any` (ADR-0042 §2.10).

### Outputs

*   **Database Rows:** Inserts classification results, hourly rollups, and minimal `species` rows into SQLite.
*   **Audio Clips:** Saves WAV clips to the BirdNET workspace (`clips/`), linking the relative file path to the detection record.
*   **Runtime Status, Watchdog & Optional Redis Heartbeats:** Writes atomic `<runtime_path>/birdnet/status.json` (`activity` `"idle"` or `"running"`, `version` from `SILVASONIC_RELEASE_VERSION`, backlog/counter metadata) and emits systemd `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`). Optional Redis heartbeats are sent only when `SILVASONIC_REDIS_URL` is non-empty (ADR-0019, ADR-0042).

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                           |
| ---------------- | -------------------------------------------------------------------------------------- |
| **Immutable**    | Yes — config at startup + Snapshot Refresh per cycle, restart to reconfigure (ADR-0019) |
| **DB Access**    | Yes — reads `recordings` + `settings`, writes `detections` + `detection_rollups` + `species` |
| **Concurrency**  | Queue Worker — blocking inference delegated to `run_in_executor` thread; model loads serialized via a lock |
| **Network**      | Offline — `PrivateNetwork=yes`, `IPAddressDeny=any`; zero outbound HTTP and zero listening TCP ports when `SILVASONIC_HEALTH_HTTP_ENABLED=false` |
| **State**        | Stateless (clips are output artifacts, not internal state)                             |
| **Privileges**   | Rootless                                                                               |
| **Resources**    | High — CPU-intensive inference; memory limit per model, chosen by the Controller with the model (see Model Choice). Peak resident on x86_64, one thread: V2.4 about 280 MiB, V3.0 BNL about 430 MiB, V3.0 12K about 650 MiB |
| **QoS Priority** | `oom_score_adj=+500` — **Expendable**. OOM Killer targets this before Recorder.        |

> [!IMPORTANT]
> BirdNET is an **expendable** analysis worker. If the system is under memory pressure, the OOM Killer will terminate BirdNET before the Recorder (`oom_score_adj=-999`). This is by design — Data Capture Integrity is paramount (ADR-0020).

---

## 5. Configuration & Environment (AS-IS / TO-BE)

### Infrastructure (Native `station.env` & Legacy Container Variables)
*(Only list variables/mounts required before the service starts. Never list dynamic DB tuning parameters here. Paths resolve via `silvasonic.core.paths`: explicit override > `<SILVASONIC_DATA_ROOT>/<subpath>` > legacy `/data/...` or `/app/models` default under Ruling E-5.)*

| Variable / Mount                               | Description                                                                                         | Default / Native Unit Value                        |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| `SILVASONIC_DATA_ROOT`                         | Single station persistent data root (ADR-0042 §2.4); unset keeps `/data/...` and `/app/models`      | unset (native: `/var/lib/silvasonic`)              |
| `SILVASONIC_RUNTIME_PATH`                      | Volatile tmpfs root for atomic `<instance_id>/status.json`                                          | unset (native unit: `/run/silvasonic`)             |
| `SILVASONIC_HEALTH_HTTP_ENABLED`               | Toggle legacy HTTP `/healthy` listener (`false` = zero TCP ports)                                   | `true` (native unit: `false`)                      |
| `SILVASONIC_REDIS_URL`                         | Optional Redis heartbeat URL (`""` disables Redis cleanly)                                          | `redis://localhost:6379/0` (native unit: `""`)     |
| `SILVASONIC_RELEASE_VERSION`                   | Station release string reported in `status.json`                                                    | package version (native: release env)              |
| `SILVASONIC_INSTANCE_ID`                       | Service instance identifier                                                                         | `birdnet`                                          |
| `SILVASONIC_WORKSPACE_DIR`                     | BirdNET workspace (clips, read-write)                                                               | `<data_root>/birdnet` or `/data/birdnet`           |
| `SILVASONIC_RECORDINGS_DIR`                    | Recorder workspaces (read-only)                                                                     | `<data_root>/recorder` or `/data/recorder`         |
| `SILVASONIC_BIRDNET_MODEL_DIR`                 | Model directory (weights, labels, licences of every pinned model; also respects `SILVASONIC_MODELS_DIR/birdnet`) | `<data_root>/models/birdnet` or `/app/models`      |
| `SILVASONIC_BIRDNET_MODEL`                     | Optional pinned model override; unset lets the DB `model` setting + cgroup `memory.max` decide      | unset                                              |
| `SILVASONIC_WORKER_MARKER_REQUIRED`            | Gate active inference on presence of `<data_root>/config/modules/birdnet.enabled` (Ruling E-1)      | `false` until Wave 7 (native unit: `true`)         |
| `SILVASONIC_MARKER_POLL_INTERVAL_S`            | Poll cadence (seconds) for the presence-only activation marker                                      | `2.0`                                              |
| `SILVASONIC_WORKER_MARKERS_DIR`                | Override directory holding `{analyzer}.enabled` marker files                                        | `<data_root>/config/modules`                       |
| `NOTIFY_SOCKET`, `WATCHDOG_USEC`               | Provided by systemd (`Type=notify`, `WatchdogSec=180s`) for `sd_notify`                             | unset outside systemd (no-op)                      |
| `${WORKSPACE}/recorder:ro,z`                   | Legacy container mount: all recorder workspaces (read-only)                                         | —                                                  |
| `${WORKSPACE}/birdnet:z`                       | Legacy container mount: BirdNET workspace (clips, read-write)                                       | —                                                  |

**TO-BE (Wave 7):** Container defaults (`/data/...`, `/app/models`, `SILVASONIC_HEALTH_HTTP_ENABLED=true`, `SILVASONIC_REDIS_URL=redis://...`, `SILVASONIC_WORKER_MARKER_REQUIRED=false`) are retired once native systemd units are the sole station runtime (ADR-0042 §2.10).

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

---

## 6. Technology Stack

*   **ML Runtimes:** `ai-edge-litert` (Google's TFLite successor) for V2.4, `onnxruntime` for V3.0 — no TensorFlow, no `birdnet` package (it brings `pandas`). `soxr` resamples. All ML/numeric/audio libraries are imported lazily only after activation.
*   **Audio I/O:** `soundfile` (WAV/FLAC read and clip extraction), `numpy` (chunk splitting and masking) — imported lazily when active.
*   **Python:** `silvasonic-core` (core lifecycle infrastructure, health monitoring, `worker_marker`, `sd_notify`, two-phase logging, heartbeats), `structlog` (JSON logging). Zero outbound HTTP dependencies (`httpx` is never imported).
*   **Models:** BirdNET Global 6K V2.4 — FP32 classifier (~30 MB) + FP16 meta-model (~10 MB) + labels file. Models are downloaded at container build time from the `birdnetlib` PyPI wheel. V2.4's common names in 37 more languages (9.5 MB) are the label files of BirdNET-Analyzer v2.4.0, fetched at build time from commit `63871af6` and checked against `v24_common_names.sha256`; a file that differs fails the build. They come with the models and are under the models' licence, CC BY-NC-SA 4.0 (the Analyzer's code is MIT); `BirdNET_GLOBAL_6K_V2.4_NOTICE.txt` in the model directory carries the attribution and the licence, V3.0's `MODEL_LICENSE.txt` its own. The V2.4 wheel is pinned (`birdnetlib` 0.18.1). BirdNET+ V3.0 (Zenodo record 24362980, Apache-2.0) — 12K FP32 (345 MB) and FP16 (174 MB) with the 14K range model, and BNL FP16 (68 MB) with its own range model; pinned in `silvasonic.birdnet.models`. The Containerfile fetches them from Zenodo against `v3_downloads.sha256`, keeps from the two archives the files in `v3_unpacked.sha256`, and checks every pinned model's files before the image is done; a unit test holds the lists equal to the pins. The image grows by about 630 MB. Building the image therefore needs `raw.githubusercontent.com` and `zenodo.org` beside PyPI; a fetch that fails or stalls (V2.4's names: two minutes per file; V3.0: under 10 kB/s for a minute; each retried) fails the BirdNET image build. The dependencies install from `uv.lock` (`uv sync --frozen`).
*   **Base Image:** `python:3.14-slim-trixie` (Containerfile).

---

## 7. Out of Scope

*   **Does NOT** record audio (Recorder's job).
*   **Does NOT** classify bats (the job of the Bats service).
*   **Does NOT** persist raw recordings or manage file lifecycle (Processor's job).
*   **Does NOT** manage its own container lifecycle (Controller's job).
*   **Does NOT** compress or upload files or fetch species portraits (Processor's job; BirdNET runs offline under `PrivateNetwork=yes`).
*   **Does NOT** provide a UI (Web-Interface's job — v0.9.0).

---

## 8. Implementation Details (Domain Specific)

### Worker Pull Pattern

BirdNET implements the Worker Pull Orchestration pattern (ADR-0018):
1. Polls the database for files that have not yet been analyzed by this service.
2. Claims a single recording atomically.
3. After successful inference, writes its `analysis_state` entry (`silvasonic.core.schemas.analysis.AnalysisState`): `{"state": "done", "reason": null, "finished_at": "<RFC 3339 UTC>", "detection_count": <n>}`.
4. On failure it writes `failed` with a short reason code (`file_missing`, `error`), or `skipped` with `sample_rate_unsupported`, so the recording is not claimed again. The error text goes to the log, not the database. Scores that are NaN or infinite are a fault of the run, not of the recording: it is neither `done` nor `failed`, its claim stays `running` and is taken over after the claim lease (`birdnet.inference_error` in the log).
5. Every claim counts as an attempt (`attempt` in the claim; the statements are `silvasonic.core.database.pull`, shared with the Bats worker). A recording that never finishes, because its scores are never finite or because a worker dies on it, is given up on the claim after the third: `failed` with `attempts_exhausted` (`birdnet.attempts_exhausted` in the log), so it costs at most three runs, one claim lease apart. An orderly stop in the middle of an analysis (a deploy, `SIGTERM`) gives the claim back (`silvasonic.core.database.pull.release`): uncounted the first time, counted every later time (`released` in the claim). A recording whose inference never returns lets the liveness watchdog lapse, which is touched before every step of an analysis, not only between recordings; the Controller then stops the stuck worker, and after the third counted attempt the recording is given up like any other. A hard kill (OOM) cannot release, and counts. A result or a release is written only under the worker's own claim: a worker whose claim another took over after the lease writes nothing (`birdnet.claim_lost`), and the other's result stands. A recording given up names the model that gave up (`model` in the entry); at its start and after each change of model the worker removes the entries another model gave up (`silvasonic.core.database.pull.release_exhausted`, `birdnet.exhausted_released` in the log), so the model now loaded gets three attempts of its own, while a restart without a change releases nothing. Entries from before the model was recorded count as V2.4's. The table is walked in steps of 5,000 recordings through the Worker Pull index; each step reads without the write lock, and only a step that finds such entries writes, in a short transaction of its own, so a start without a change of model writes nothing and holds up no other service.

### Detections & Species

Each detection stores `analyzer = "birdnet"`, `started_at`/`ended_at`, the label as BirdNET reported it (`"Turdus merula_Eurasian Blackbird"`) and `species_id`, the slug of the scientific name (`turdus-merula`, ADR-0033). The first time a label is detected, BirdNET inserts a minimal `species` row (`ON CONFLICT DO NOTHING`): `id`, `analyzer`, `label`, `scientific_name`, `common_names` (V3.0: up to 36 languages from its label table, keyed by language tag such as `de` or `pt-PT`; V2.4: English from its label file and up to 37 more languages from BirdNET-Analyzer's, `de` for 6374 of its 6522 classes; a name a file repeats in English, where the language has none, is left out), empty `descriptions`, `category` from the class's taxon group (V3.0's *Homo sapiens* is `human`), and `record_type`, `species` or `sound_class` (V3.0 states it or its taxon group implies it; V2.4 derives it from the category). Existing rows are never changed, with one exception: each time a model is loaded, the BirdNET rows of its classes gain the common names of languages they lack (`add_missing_common_names`), matched by `species_id`, whatever label set made the row: V2.4's rows gain V3.0's languages. A species whose scientific name differs between the models (V2.4's *Troglodytes troglodytes*, V3.0's *Nannus troglodytes*) has two rows, one per name; a synonym table is not built yet. The rows are read without the write lock; only the rows that gain a name are written, 250 to a transaction, and the merge runs in SQL (`json_patch`), so a name a row has stays, curated or written since the read, and nothing else of the row is written. A load with nothing to add takes no write lock at all. A station's rows from before V2.4 had its names in more languages thus get them on the worker's next start, without a migration. A failure is logged (`birdnet.common_names_not_added`) and costs only the names. A language file that is missing, differs from its pin or does not fit the model's classes (line count, a scientific name out of place) is left out and logged (`birdnet.common_names_missing`, `birdnet.common_names_skipped`); the model loads all the same. The insert runs in its own short transaction, apart from the detections.

The detections of a recording, their hourly counts in `detection_rollups` and the recording's `analysis_state` entry are written in one transaction (`silvasonic.core.database.rollups.store_detections`): either all three are stored or none. The table is described in the [Database README](../database/README.md).

Species portrait and Wikipedia description enrichment runs exclusively in [`silvasonic-processor`](../processor/README.md) (`silvasonic-processor.service`), which polls un-enriched `species` rows for both `birdnet` and `bats` and writes portraits to `<data_root>/birdnet/wiki/img/`. BirdNET itself imports neither `httpx` nor `EnrichmentTask` and makes zero outbound network calls.

### E-1 Presence-Only Idle Mode & Lazy Imports (AS-IS)

Under native systemd (ADR-0042 §2.5, Ruling E-1), `silvasonic-birdnet.service` stays started under `silvasonic.target` even when the `birdnet` module is toggled off. `BirdNETService` subclasses `SilvaService` directly and uses `silvasonic.core.worker_marker` without adding a `silvasonic-analysis` dependency:

*   **Presence-only activation:** When `SILVASONIC_WORKER_MARKER_REQUIRED=true`, the worker checks existence only of `<data_root>/config/modules/birdnet.enabled` every `2.0 s` (`SILVASONIC_MARKER_POLL_INTERVAL_S`). Marker contents are never read or parsed. While `SILVASONIC_WORKER_MARKER_REQUIRED=false` (default until Wave 7 for E-5), BirdNET loads its model immediately as before.
*   **Zero ML/numeric imports & idle RSS (`<= 100 MiB` with bytecode caches):** `birdnet/{__main__.py,service.py}` defer imports of `numpy`, `soundfile`, `soxr`, `onnxruntime`, `ai_edge_litert`, `scipy`, and `torch` until active inference begins. While idle without the marker, none of those modules appears in `sys.modules`, `<runtime_path>/birdnet/status.json` is written atomically with `activity: "idle"` and `version` from `SILVASONIC_RELEASE_VERSION`, `sd_notify` emits `READY=1` and periodic `WATCHDOG=1`, and no TCP socket is bound when `SILVASONIC_HEALTH_HTTP_ENABLED=false`. Resident memory (`VmRSS`) is about `86 MiB` (within the `<= 100 MiB` E-1 bound) when precompiled `.pyc` bytecode caches are present, versus about `103 MiB` compile-only (`~111 MiB` when also writing `.pyc` files) when the interpreter has to compile every imported module at startup because compilation arenas stay resident. Because current release builds do not yet precompile bytecode, fresh installs without `.pyc` caches idle at about `103–111 MiB` today (**TO-BE:** a separate package updates the native release build to ship precompiled bytecode so stations meet the `<= 100 MiB` idle bound from first boot).
*   **Clean deactivation & model drop:** Removing `birdnet.enabled` while a recording is being analysed lets that recording finish and commit cleanly (never corrupting a DB claim). Once it finishes, BirdNET releases its acoustic engine, label table, range model, and cached species masks, calls `gc.collect()`, and returns to healthy `idle`. Removing the marker while held on a model-load failure likewise interrupts the hold and restores healthy `idle`.
*   **Watchdog discipline (`WatchdogSec=180s`):** `health.touch()` is called during marker polling, before model hash verification and runtime load, during DB retry waits, and before every inference step so `ServiceContext`'s `WATCHDOG=1` stays well inside `WatchdogSec=180s`.

### Native Cgroup v2 Memory Limit Reading (AS-IS)

`memory_max_mib()` in `silvasonic.birdnet.service` reads `/proc/self/cgroup`, extracts the unified cgroup v2 entry (`0::<rel_path>`), and walks from `/sys/fs/cgroup/<rel_path>/memory.max` up through every ancestor slice to `/sys/fs/cgroup/memory.max`, returning the minimum finite integer limit in MiB (or `None` when every ancestor is `max` or unreadable). This works identically for native systemd units (e.g. `/system.slice/silvasonic-birdnet.service` with a 4 GB or 8 GB `MemoryMax=` drop-in), tighter parent slices, and container cgroup namespaces (`0::/`), feeding `best_fitting()` and `fallback_chain()` directly.

### Workspace & Path Structure

**Native layout** (`SILVASONIC_DATA_ROOT=/var/lib/silvasonic`; legacy container mounts use `/data/birdnet`, `/data/recorder`, `/app/models`):
```
<data_root>/
├── birdnet/                         # own workspace, read-write
│   ├── clips/
│   │   └── {recording_id}_{start_ms}_{end_ms}_{label}.wav
│   └── wiki/img/                    # written by silvasonic-processor.service
├── models/birdnet/                  # pinned V2.4 & V3.0 weights and labels (RO)
├── config/modules/
│   └── birdnet.enabled              # E-1 presence-only activation marker
└── recorder/                        # read-only
    └── {workspace_dir}/
        └── data/processed/
            └── *.flac / *.wav       # input for inference
```

### Snapshot Refresh (ADR-0031)

BirdNET uses the Snapshot Refresh pattern to dynamically react to configuration changes without requiring a full container restart:
- Reads configuration values every poll cycle.
- If latitude/longitude changed, the species mask is recomputed from the range model.
- If `model` changed and the Controller named no model, the other model is loaded and every species mask is dropped; under the Controller, the change recreates the worker.
- Tuning parameters (`min_confidence`, `sensitivity`, `overlap_s`) take effect on the next recording.
- A stored value the settings model rejects (`min_confidence: 0.0`, or a value stored before its bound: a `thread_count` above 4, a `sensitivity` outside 0.5–1.5, a `clip_padding_s` above 10) does not stop the worker and costs only its own field: that field takes its value in use, or its default if the worker has none yet, while the other stored values apply. The worker logs `birdnet.settings_invalid` with every field at fault (`replaced: fields`); only where the rest still breaks a rule across fields does the whole section fall back (`replaced: section`). Correct the row; the next refresh reads it. A database that cannot be read at the start is the same case: `birdnet.settings_unavailable`, then the defaults until the first refresh.

### Two-Phase Logging

BirdNET uses the Two-Phase Logging pattern (ADR-0028):
- **Startup Phase:** Verbose per-recording log output for debugging.
- **Steady State:** Periodic summary logs with delta counters (analyzed, detections, errors) to prevent log spam.

### Soft-Fail Resilience (ADR-0030)

Database outages do not crash the worker. Transient DB errors are caught, logged, and retried after a configurable interval. Health status is degraded to `database_unavailable` until reconnection.

A database error in the middle of an analysis (reading the previous segment, registering the species, storing the result) is the database's, not the recording's: it goes to the same soft fail (`birdnet.db_cycle_failed`) and stores nothing, so the claim stays `running` and is taken over after the claim lease, as in the Bats worker. It is not counted as an analysis error and never stores `failed` for a recording that has nothing wrong with it. Each such takeover counts as an attempt, so a database that fails on the same recording three times in a row gives it up (`attempts_exhausted`) like any other.

---

## 9. References

- [ADR-0009: Zero-Trust Data Sharing](../../docs/adr/0009-zero-trust-data-sharing.md) — Consumer Principle (read-only mounts)
- [ADR-0018: Worker Pull Orchestration](../../docs/adr/0018-worker-pull-orchestration.md) — DB-based work claiming
- [ADR-0019: Unified Service Infrastructure](../../docs/adr/0019-unified-service-infrastructure.md) — SilvaService lifecycle, heartbeats
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md) — `oom_score_adj=+500` (expendable)
- [ADR-0023: Configuration Management](../../docs/adr/0023-configuration-management.md) — `settings` sections
- [ADR-0027: BirdNET Inference Engine](../../docs/adr/0027-birdnet-inference-engine.md) — Native TFLite, no CLI wrapper
- [ADR-0029: System Worker Orchestration](../../docs/adr/0029-system-worker-orchestration.md) — `modules` lifecycle toggle
- [ADR-0030: Database Runtime Resilience](../../docs/adr/0030-database-resilience.md) — Soft-Fail Loops
- [ADR-0031: Runtime Tuning via DB Snapshot Refresh](../../docs/adr/0031-runtime-tuning-snapshot-refresh.md) — Snapshot Refresh
- [ADR-0037: SQLite as the Station Database](../../docs/adr/0037-sqlite-station-database.md) — short transactions, none across a network call
- [ADR-0042: Native systemd Units & Rust-First Architecture](../../docs/adr/0042-native-units-rust-first.md) — E-1 idle activation, cgroup v2 limits, offline workers, `SILVASONIC_DATA_ROOT`
- [Glossary](../../docs/glossary.md) — BirdNET, Worker Pull, Detection definitions
- [User Stories — BirdNET](../../docs/user_stories/birdnet.md) — US-B01 through US-B08
- [ROADMAP.md](../../ROADMAP.md) — v0.8.0 milestone
