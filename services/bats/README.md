# silvasonic-bats

> **Status:** partial (since v0.15.0; native unit readiness in v0.13.0) · **Tier:** 2 (Application, Managed by Controller) · **Instances:** Single · **Port:** none (native systemd unit; legacy container `/healthy` port `9500` only while `SILVASONIC_HEALTH_HTTP_ENABLED=true`, Ruling E-5)
>
> 📋 **Milestone:** [v0.15.0](../../docs/development/milestones/milestone_0_15_0.md) · **Architecture:** [ADR-0042](../../docs/adr/0042-native-units-rust-first.md) (§2.4, §2.5, §2.10)

**AS-IS:** Offline worker that classifies bat calls in the 384 kHz Raw recordings of ultrasonic microphones with BSG-BAT v0.21 on ONNX Runtime. It looks for ultrasonic activity first, records for every recording whether there was any, runs the model only on windows that hold some, and stores one detection per bat pass with its clip and minimal `species` row, under the model's row in `analysis_models`. Supports native systemd readiness under ADR-0042: E-1 presence-only idle activation with lazy ML/numeric imports via `AnalysisWorker` (about `86 MiB` idle RSS once bytecode is precompiled, meeting the `<= 100 MiB` bound; about `103–111 MiB` today when compiling without bytecode caches), `SILVASONIC_DATA_ROOT` path derivation (`<data_root>/models/bats`), `sd_notify` watchdog/readiness, zero listening TCP ports, and strictly offline execution (no `httpx` or `EnrichmentTask`; species portrait fetching lives solely in [`silvasonic-processor`](../processor/README.md)). Legacy container defaults remain active until Wave 7 (Ruling E-5). Unit and integration tests cover it. The module `bats` remains switched off by default on stations until outdoor bat-night trigger calibration and Pi 5 limits are measured ([What is missing](#what-is-missing)).
**TO-BE:** Runs exclusively as `silvasonic-bats.service` (`Type=notify`, `WatchdogSec=180s`, `PrivateNetwork=yes`, `IPAddressDeny=any`, `SILVASONIC_WORKER_MARKER_REQUIRED=true`, zero TCP ports, no Redis) from a native release build shipping precompiled bytecode (added in a separate package so stations idle at `<= 100 MiB` from first boot) once Wave 7 retires containers and Redis from stations, measured on the reference station.

---

## 1. The Problem / The Gap

*   **Ultrasonic recordings are mostly empty.** A station with an ultrasonic microphone writes 7.7 MB every ten seconds, through the night and the day; a bat is in a small part of it. Nobody listens to that.
*   **BirdNET cannot hear bats.** It analyses the 48 kHz Processed stream; bat calls lie between 9 and 150 kHz.
*   **A result must say where it comes from.** Bat models differ in species coverage and licence. A detection without model, version and weights cannot be compared with one from another station or another year ([ADR-0046](../../docs/adr/0046-permissive-analysis-models.md)).

## 2. User Benefit

*   **Bat activity per species, hour and microphone**, in the same tables and statistics as the birds.
*   **Evidence for every detection:** a clip cut from the raw recording without resampling, to check the call on its spectrogram.
*   **No setting needed to start:** the defaults are the model's own.

---

## 3. Core Responsibilities (AS-IS)

### Inputs

*   **Audio files:** Raw recordings at 384 kHz from the Recorder workspace, mounted **read-only** (Consumer Principle, ADR-0009). The worker never reads the 48 kHz Processed stream and never resamples.
*   **Database queue:** Recordings without a `bats` entry in `analysis_state`, by Worker Pull (ADR-0018).
*   **Database configuration:** The `bats` section of the `settings` table (`silvasonic.core.schemas.bats.BatsSettings`), by Snapshot Refresh (ADR-0031): `min_confidence`, `clip_padding_s`, `thread_count`, `processing_order`, `trigger_threshold_db`, `trigger_min_frequency_hz`. A station without that section runs on the defaults. A stored value the model rejects costs only its own field, which keeps its value in use; the worker logs `bats.settings_invalid` with every field at fault, and leaves the row as it is.
*   **Activation marker (E-1):** When `SILVASONIC_WORKER_MARKER_REQUIRED=true`, `AnalysisWorker` watches presence only of `<data_root>/config/modules/bats.enabled` (polled every `2.0 s`; file contents are never parsed). Absent means healthy `idle` with zero ML/numeric libraries imported.

### Processing

*   **Sample rate first.** The model's spectrogram is defined for 384 kHz. A recording whose microphone records at another rate is not analysed: it gets the state `skipped` with the reason `sample_rate_unsupported`, in batches, without opening the file. Should a file be at another rate than its database row says, it is skipped the same way when it is read.
*   **Spectrogram.** A log-mel spectrogram, 9–150 kHz in 128 mel bins, one frame every 2 ms, computed with NumPy alone to the numbers of the model's own `data384.py` ([`spectrogram.py`](src/silvasonic/bats/spectrogram.py)). The recording is read about a second at a time and never held whole, so memory grows with the spectrogram (0.26 MB per second of audio), not with the samples (1.5 MB per second as float32).
*   **Activity trigger.** The first stage, in the worker and never in the Recorder. Every window gets a level: by how many decibels it rises above the background of each mel bin. A window is active from `trigger_threshold_db` on, and only active windows reach the model; a recording without one is `done` with no detection and no inference. What the trigger found is stored with the recording, apart from what the model made of it ([Activity trigger](#activity-trigger), [`trigger.py`](src/silvasonic/bats/trigger.py)).
*   **Model.** Windows of 1.024 s that advance by 0.5 s, plus one aligned to the recording's end so that every frame is analysed. The model answers each window with a probability per species; a species is reported in a window from `min_confidence` on.
*   **Passes.** Windows of one species that overlap or touch are merged into one detection, a *pass*: from the first window's start to the last window's end, with the highest probability among them. A bat that calls for three seconds is one detection, not six. A pass never crosses a recording.
*   **Clips.** The clip of a pass is its strongest window (1.024 s) with `clip_padding_s` before and after it, cut out of the raw recording: same sample rate, same sample format, no sample changed. Not the whole pass: a bat hunting through a 10 s segment would make every clip as long as the recording, once per species. The detection keeps the span of the whole pass (`started_at`, `ended_at`); its clip is an excerpt of that span, and `details` names where the clip lies in the recording (`clip_start_s`, `clip_end_s`, seconds from the recording's start; both `null` when no clip was written). A row written before 2026-12-06 has neither key; its clip, if it has one, is the whole pass with the padding of that time.

### Outputs

*   **Database rows:** `detections` (`analyzer = "bats"`), their hourly counts in `detection_rollups`, a minimal `species` row the first time a species is detected (`category = "bat"`, enriched offline-safely by [`silvasonic-processor`](../processor/README.md)), and the recording's `analysis_state` entry, which says whether the recording holds ultrasonic activity (`ultrasonic_activity`, read by the storage rule).
*   **Audio clips:** WAV files in the worker's workspace under `clips/`, linked from the detection.
*   **Runtime status, watchdog & optional Redis heartbeats:** Writes atomic `<runtime_path>/bats/status.json` (`activity` `"idle"` or `"running"`, `version` from `SILVASONIC_RELEASE_VERSION`, backlog, analysis counters, and model provenance) and emits systemd `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`). Optional Redis heartbeats are sent only when `SILVASONIC_REDIS_URL` is non-empty (ADR-0019, ADR-0042).

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                                  |
| ---------------- | --------------------------------------------------------------------------------------------- |
| **Immutable**    | Yes — config at startup + Snapshot Refresh per cycle; `thread_count` takes effect at the worker's next start |
| **DB Access**    | Yes — reads `recordings` + `settings`, writes `detections` + `detection_rollups` + `species` + its own `analysis_state` entry |
| **Concurrency**  | Queue Worker — spectrogram, trigger, inference and clip writing run in a thread (`run_in_executor`); model loads serialized via a lock |
| **Network**      | Offline — `PrivateNetwork=yes`, `IPAddressDeny=any`; zero outbound HTTP and zero listening TCP ports when `SILVASONIC_HEALTH_HTTP_ENABLED=false` |
| **State**        | Stateless (clips are output artifacts, not internal state)                                    |
| **Privileges**   | Rootless                                                                                      |
| **Resources**    | High — one inference thread; 512 MB and one CPU. About 370 MB at peak and a real-time factor of 0.05 on the workstation; the reference station is not measured |
| **QoS Priority** | `oom_score_adj=+500` — **Expendable**. OOM Killer targets this before Recorder.               |

> [!IMPORTANT]
> The worker is **expendable** (ADR-0020). It reads recordings the Recorder has finished, holds no database transaction while the model runs, uses one inference thread that does not spin while idle, and is the first to go under memory pressure. The image keeps the spectrogram's matrix product on one thread as well (`OPENBLAS_NUM_THREADS=1`): numpy's OpenBLAS would otherwise start one per core of the host, four on the Pi, inside the one CPU of the limit. Limits and `oom_score_adj` are set by the Controller's worker registry (`worker_registry.py`): 512 MB, one CPU, `oom_score_adj=500`. On the workstation the worker's whole path peaks at about 370 MB with one checkpoint and four windows per inference, and a 10 s recording with every window active takes 0.46 s on one thread ([model check](../../docs/development/research/bsg_bat_check_2026_12.md#cost)). The limit stays an estimate until the same is measured on the reference station. The 370 MB were measured while the worker still read a recording whole; read block by block, reading and the spectrogram peak at about 15 MB for a 10 s recording instead of 44 MB, and at 33 MB for 60 s instead of 210 MB.

---

## 5. Configuration & Environment (AS-IS / TO-BE)

### Infrastructure (Native `station.env` & Legacy Container Variables)
*(Paths resolve via `silvasonic.core.paths`: explicit override > `<SILVASONIC_DATA_ROOT>/<subpath>` > legacy `/data/...` or `/app/models` default under Ruling E-5.)*

| Variable / Mount                    | Description                                                                                 | Default / Native Unit Value                    |
| ----------------------------------- | ------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| `SILVASONIC_DATA_ROOT`              | Single station persistent data root (ADR-0042 §2.4); unset keeps `/data/...` and `/app/models` | unset (native: `/var/lib/silvasonic`)          |
| `SILVASONIC_RUNTIME_PATH`           | Volatile tmpfs root for atomic `<instance_id>/status.json`                                  | unset (native unit: `/run/silvasonic`)         |
| `SILVASONIC_HEALTH_HTTP_ENABLED`    | Toggle legacy HTTP `/healthy` listener (`false` = zero TCP ports)                           | `true` (native unit: `false`)                  |
| `SILVASONIC_REDIS_URL`              | Optional Redis heartbeat URL (`""` disables Redis cleanly)                                  | `redis://localhost:6379/0` (native unit: `""`) |
| `SILVASONIC_RELEASE_VERSION`        | Station release string reported in `status.json`                                            | package version (native: release env)          |
| `SILVASONIC_INSTANCE_ID`            | Service instance identifier                                                                 | `bats`                                         |
| `SILVASONIC_WORKSPACE_DIR`          | The worker's workspace (clips, read-write)                                                  | `<data_root>/bats` or `/data/bats`             |
| `SILVASONIC_RECORDINGS_DIR`         | Recorder workspaces (read-only)                                                             | `<data_root>/recorder` or `/data/recorder`     |
| `SILVASONIC_BATS_MODEL_DIR`         | Directory with the model's weights (also respects `SILVASONIC_MODELS_DIR/bats`)             | `<data_root>/models/bats` or `/app/models`     |
| `SILVASONIC_WORKER_MARKER_REQUIRED` | Gate active inference on presence of `<data_root>/config/modules/bats.enabled` (Ruling E-1) | `false` until Wave 7 (native unit: `true`)     |
| `SILVASONIC_MARKER_POLL_INTERVAL_S` | Poll cadence (seconds) for the presence-only activation marker                              | `2.0`                                          |
| `SILVASONIC_WORKER_MARKERS_DIR`     | Override directory holding `{analyzer}.enabled` marker files                                | `<data_root>/config/modules`                   |
| `SILVASONIC_POLLING_INTERVAL_S`     | Pause when no recording is waiting                                                          | `2.0`                                          |
| `SILVASONIC_DB_RETRY_INTERVAL_S`    | Pause after a database error                                                                | `5.0`                                          |
| `NOTIFY_SOCKET`, `WATCHDOG_USEC`    | Provided by systemd (`Type=notify`, `WatchdogSec=180s`) for `sd_notify`                     | unset outside systemd (no-op)                  |
| `${WORKSPACE}/recorder:ro,z`        | Legacy container mount: all recorder workspaces (read-only)                                 | —                                              |
| `${WORKSPACE}/bats:z`               | Legacy container mount: the worker's workspace (clips, read-write)                          | —                                              |

**TO-BE (Wave 7):** Container defaults (`/data/...`, `/app/models`, `SILVASONIC_HEALTH_HTTP_ENABLED=true`, `SILVASONIC_REDIS_URL=redis://...`, `SILVASONIC_WORKER_MARKER_REQUIRED=false`) are retired once native systemd units are the sole station runtime (ADR-0042 §2.10).

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

| Setting            | Default        | Meaning                                                              |
| ------------------ | -------------- | -------------------------------------------------------------------- |
| `min_confidence`   | `0.5`          | Probability a species must reach in a window; 0.5 is the model's own threshold |
| `clip_padding_s`   | `0.25`         | Audio kept before and after the pass's strongest window in its clip  |
| `thread_count`     | `1`            | Inference threads (1 to 4), read when the model is opened: a change takes effect at the worker's next start. Above the worker's CPU limit (one CPU) more threads are only throttled |
| `processing_order` | `oldest_first` | Which waiting recording is analysed next                             |
| `trigger_threshold_db` | `23.0`     | Level in dB above each mel bin's background (at least the model's log offset) from which a window is active (3 to 60). Lower sends more windows to the model. Provisional: measured on references, a quiet room and an outdoor winter replay, not yet on active bat nights |
| `trigger_min_frequency_hz` | `15000.0` | Lower edge of the band the trigger listens in (9 to 100 kHz). Sound below it neither reaches the model nor counts as activity |

---

## 6. Technology Stack

*   **ML runtime:** `onnxruntime` (CPU), one session, no spinning between runs — imported lazily only after marker activation.
*   **Signal processing:** `numpy` (STFT, mel filter bank, normalisation, trigger). No `librosa`, no `scipy`, no Rust kernel: NumPy's FFT runs the loop natively (ADR-0045) — imported lazily when active.
*   **Audio I/O:** `soundfile` (read recordings, cut clips) — imported lazily when active.
*   **Python:** `silvasonic-core` (lifecycle, health, `worker_marker`, `sd_notify`, heartbeats, two-phase logging, database), `silvasonic-analysis` (the marker-gated loop the analysis workers share). Zero outbound HTTP dependencies (`httpx` is never imported).
*   **Model:** BSG-BAT v0.21, checkpoint `r1`, in the ONNX conversion [`tphakala/BSG-BAT`](https://huggingface.co/tphakala/BSG-BAT) — see [Model](#model).
*   **Base image:** `python:3.14-slim-trixie` (Containerfile).

---

## 7. Out of Scope

*   **Does NOT** record audio or touch the Recorder (Recorder's job); the activity trigger runs here, after the recording is finished.
*   **Does NOT** classify birds (BirdNET's job).
*   **Does NOT** resample: a microphone below 384 kHz is not analysed.
*   **Does NOT** run models under a non-commercial licence (BatDetect2 is opt-in and not built, ADR-0046).
*   **Does NOT** delete recordings or clips (Janitor's job).
*   **Does NOT** fetch species portraits or perform outbound HTTP (Processor's job; Bats runs offline under `PrivateNetwork=yes`).
*   **Does NOT** manage its own container lifecycle (Controller's job).
*   **Does NOT** provide a UI (Station API and Station app).

---

## 8. Implementation Details (Domain Specific)

### Model

| | |
| --- | --- |
| **Model** | BSG-BAT v0.21 (bsg-bat team, University of Helsinki), [doi:10.5281/zenodo.15495676](https://doi.org/10.5281/zenodo.15495676) |
| **Licence** | CC BY 4.0 — stored with every detection as `CC-BY-4.0` |
| **File** | `bsgbat_v0.21_r1.onnx`, 83 MB, SHA-256 `42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6` |
| **Input** | Log-mel spectrogram, 512 frames × 128 mel bins (1.024 s at 384 kHz) |
| **Output** | 21 European bat species and `Background`, each with its own probability |

The weights are not in the repository. The image fetches the file at build time and checks its SHA-256; the worker checks it again when it opens the model and refuses any other file (`ModelFileError`). At start the worker registers the file as its row in `analysis_models` (`bsg-bat-0-21-42f209d0`: name, version, SHA-256 and size of the weights, licence, source); a station whose row describes the model otherwise stops the worker before it claims a recording (`AnalysisModelConflictError`). The row a detection names is therefore the file that produced it. The [model check](../../docs/development/research/bsg_bat_check_2026_12.md) found the ONNX file equal to the authors' PyTorch checkpoint (largest logit difference 5 · 10⁻⁶, no decision changed) and the worker's own path equal to the logits the authors published for their examples; it also says why the worker runs one of the six checkpoints and not their ensemble. Golden values keep it so ([`golden/`](src/silvasonic/bats/golden/README.md)).

The hash proves the file, not the arithmetic that runs it: under arm64 emulation a BLAS kernel chosen for the emulated CPU returned NaN from the spectrogram's matrix product, and the worker found another species without any error. After opening the weights the worker therefore runs a self-test ([`selftest.py`](src/silvasonic/bats/selftest.py)): the golden excerpt (1.1 s, 350 KB with its values, in the package and so in the image) goes through spectrogram and model, the segment must match the original's within 10⁻⁴ and the logits within 10⁻³. It takes about 0.2 s on the workstation. A miss (`SelfTestError`) stops the worker as wrong weights do, before it registers its model row or claims a recording; the log line `bats.self_test_passed` names the deviations found and the kernel OpenBLAS chose for the CPU (`blas_core`, e.g. `Haswell`; `OPENBLAS_CORETYPE` overrides the choice), and a failure's message names that kernel too.

**Species the model knows:** *Barbastella barbastellus*, *Eptesicus nilssonii*, *E. serotinus*, *Hypsugo savii*, *Miniopterus schreibersii*, *Myotis alcathoe*, *M. crypticus*, *M. daubentonii*, *Nyctalus leisleri*, *N. noctula*, *Pipistrellus kuhlii*, *P. nathusii*, *P. pipistrellus*, *P. pygmaeus*, *Plecotus auritus*, *P. austriacus*, *Rhinolophus euryale*, *R. ferrumequinum*, *R. hipposideros*, *Tadarida teniotis*, *Vespertilio murinus*.

**Species it does not know** are never reported, whatever flies past: among those that occur in Germany *Myotis myotis*, *M. nattereri*, *M. mystacinus*, *M. brandtii*, *M. bechsteinii*, *M. emarginatus* and *M. dasycneme*. Such a bat is either missed or reported as a species the model does know. No detection of a species is therefore no finding of its absence, and an interface that shows bat results has to say so.

### Worker Pull

The statements are in core, [`silvasonic.core.database.pull`](../../packages/core/src/silvasonic/core/database/pull.py), written for any analyzer key. The loop around them is the analysis workers' shared skeleton, [`silvasonic.analysis`](../../packages/analysis/README.md): claiming, giving up, the check for a missing file, storing under the claim, giving the claim back, the soft fail. Its policy module decides the entry of every recording that ends without a result (the table below). The worker adds what is its own: the model, the 384 kHz condition, the Raw path, the analysis and the housekeeping.

1. **Claim:** the next 384 kHz recording on disk without a `bats` entry is looked for in a snapshot, without the write lock, so an idle poll writes nothing. One `UPDATE … RETURNING` then writes a claim (`{"state": "running", "claimed_at": …}`) into its entry, by its id and under the same condition, and commits; a recording claimed since the snapshot is left, and the next one is looked for. A claim older than ten minutes belongs to a worker that died and is taken over. The claim counts its attempts (`"attempt": 2` after one takeover); the claim after the third takeover writes `failed` with `attempts_exhausted` instead of analysing, so a recording a worker keeps dying on (killed for memory, a crash in native code) is given up and not taken up every ten minutes for ever. The bat worker runs one model, so what it gave up stays given up; the BirdNET worker, which can change its model, lets the new one try again (`release_exhausted`), and a second bat model would do the same.
2. **Analyse:** no transaction is open while spectrogram, trigger and model run. They run in a thread in short steps: one block of about a second, the trigger, one batch of four windows for the model, one clip. Before each step the event loop touches the liveness watchdog, so a long recording does not make the Controller take the worker for hung.
3. **Finish:** the detections, their hourly counts and the recording's state are written in one transaction (`store_detections`): `done` with the number of detections and the trigger's result, `failed` with `file_missing` or `error`, or `skipped` with `sample_rate_unsupported`.

Marking the recordings of other sample rates and counting the backlog both read every recording without a `bats` entry, so they run every 30 s, not in every poll. Both read in a snapshot as well, as does the settings read of every loop; marking writes only a batch that found some.

**What a failure leaves behind.** The Janitor and the station's alarm on a failing analyzer read these entries:

| Case | Entry | Then |
| --- | --- | --- |
| The recording's file is not where its row says, or is deleted while it is read | `failed`, `file_missing` | Final: never claimed again |
| The analysis raises | `failed`, `error` | Final |
| The file is there but holds no audio (0 bytes, no header: what a power cut leaves of a segment) | `failed`, `error` | Final (`AudioUnreadableError`). The skeleton's policy names the case apart, so a change to it is made in one place |
| The spectrogram or the model output holds NaN or infinity (a float file with NaN samples, wrong arithmetic) | `failed`, `error` | Final. Never `done`: a NaN level would read as silent, a NaN probability as a detection (`NonFiniteValuesError`) |
| The file is not at 384 kHz although its row says so | `skipped`, `sample_rate_unsupported` | Final |
| The worker dies in the middle of a recording | The `running` claim stays, with its `attempt` | Claimed again after ten minutes; after the third takeover `failed`, `attempts_exhausted` (final) |
| A second worker took the recording over after the claim ran out, and this one finishes late (not with one worker container, as deployed) | The other worker's | Nothing is written (`bats.claim_lost`): no detections, counts or statistics. The clips stay, under the names the other worker writes for the same passes |
| The model cannot be opened (file missing, another SHA-256), misses the golden values in the self-test, or its row in `analysis_models` describes it differently | None | The worker holds until it is stopped (`hold_unhealthy` in core, `bats.init_failed`): its health endpoint answers 503 with the reason, its heartbeats go on and report the error, and the Controller keeps it instead of starting it again and again. It lets go of the model first, so a held worker keeps no ONNX session in its memory limit. A hold lasts until the container starts again; once the cause is fixed, an update, a restart of the station or switching the module `bats` off and on starts it. No recording is marked and the backlog grows |
| Opening or registering the model fails otherwise (a read error of the weights, an error of ONNX Runtime) | None | Tried again every 5 minutes (`INIT_RETRY_INTERVAL_S`, `bats.init_retry`); meanwhile the health endpoint answers 503 with the error, and the worker lets go of the model as above. A passing error ends by itself, without a restart; one that stays shows in every heartbeat |
| An orderly stop in the middle of a recording (a deploy, `SIGTERM`) | The claim is given back (`pull.release` in core) | Claimed again at once. The first release of a recording does not count as an attempt, every later one does; a worker killed hard cannot release, and its claim runs out and counts |
| The database cannot be reached, also while the model's row is registered at the start | None | The loop retries; health state `database_unavailable` |
| The database refuses the result (locked beyond its busy timeout, disk full) | The `running` claim stays, with its `attempt` | The loop retries as above; the recording is analysed again after ten minutes, and that counts as an attempt. The clips of the same passes are written again under the same names; a clip of another pass (the settings changed meanwhile) stays without a row ([Clips without a row](#clips-without-a-row)) |

A recording whose audio the Janitor has deleted is never claimed, so a deletion does not produce `failed` entries. The last three cases, and a worker dying on one recording until its third takeover, write neither `failed` nor `done` meanwhile: a check that counts `failed` entries does not see them. The station's alarm on an analyzer that writes no end state for 30 minutes while recordings wait does.

### Activity trigger

The trigger works on the mel power the model's spectrogram is built from, in three steps:

1. **Background.** Each mel bin has a floor, the background its cells are measured against (below). A cell's excess is its power over that floor or, where the cell stays above the bin's plain floor for 16 ms, its power over the plain floor, whichever is larger. In a bin that is a pulse train, the train is the floor of such cells too: near 250 Hz the frames, 500 a second, sample a train at their Nyquist rate, and for long stretches every frame holds part of a pulse, as during a call. Frames of digital silence, zeros where the stream had no samples, are no part of any floor.
2. **Frame level.** The excess, in decibels, that at least two cells of the frame reach. One loud cell does not count. The mel filters overlap, so a pure tone lights two bins.
3. **Window level.** The level that at least two frames of the window reach.

Only two kinds of sound that are there all the time may become a bin's background, because only they are demonstrably no bat:

- **A steady tone** is its own floor.
- **Electronics.** Switching power supplies, LED drivers and displays repeat pulses of a few milliseconds 50 to 250 times a second, 100 times from the mains. In a quiet room beside the first station, such a train at 37 kHz made every window active, and the model named it *Pipistrellus kuhlii* (2026-12-05).

Two floors and two bounds keep everything else, bats above all, from becoming background:

- **Plain floor.** The lower quartile of the bin's power over the recording, at most 12 dB above its quietest 2 % (the gaps between calls). Calls are short, so the quartile lies between them, and a steady tone, which leaves no gaps, stays its own floor. The bound keeps a horseshoe bat's constant-frequency call, which can fill nine tenths of the time, from becoming its own floor.
- **Averaged floor.** The lower quartile after the power is averaged over 40 ms: at that scale a pulse train is as steady as a tone. It lies at most 8 dB above the plain floor, unless the bin's power repeats with a period of 4 to 20 ms like a pulse train. Noise lies about 5 dB above the plain floor, the room's electronics at most 7.3 dB; a crowd of bats calling 60 to 90 times a second raises the averaged floor by its own level, 15 dB and more, and so stays activity.

What it cannot see:

- **Gaps shorter than about 4 ms.** The frames, 2 ms apart, do not resolve them. A constant-frequency call that leaves only such gaps is its own floor: at a period of 50 ms, a call filling more than about 92 % of the time.
- **Calls at a fixed rate of 50 to 250 a second** through most of a recording are a pulse train to it. A bat does that only in a feeding buzz, which lasts less than a second: a buzz inside a pass raises no floor, and the pass stays active. With a jitter of ±20 %, 60 calls a second stay active.
- **A long call in a bin a pulse train fills** counts only by how far it rises above the train.

What it lets through, for the model to reject as `Background`:

- **Pulse trains slower than 50 a second.** A bat calls at that rate. Ultrasonic distance and motion sensors ping 10 to 40 times a second.
- **A pulse train that runs for less than about three quarters of a recording.** It is not the background of a recording it is mostly absent from: a device that switches on or off within a segment makes that segment active.

**The level is often an absolute one.** A floor below the model's log offset (a power of 10⁻⁶, which the model adds before the logarithm) is raised to it. In the 40 recordings of the quiet room, every bin above about 52 kHz lies there; the bins between 15 and 52 kHz lie above it. Where a bin lies there, the level is the power over 10⁻⁶: it follows the microphone's gain, and a threshold raised by some decibels costs as many decibels of sensitivity. Where it lies above, a call filling most of the time loses up to 12 dB to the plain floor's bound: a constant-frequency call filling four fifths of the time at ten times the noise's amplitude reaches 22.8 dB, three times louder 32.3 dB. The European bats that call like that, horseshoe bats, call at 80 to 115 kHz, where the quiet room's bins lie below the offset; how far wind and rain raise them outdoors is not measured yet.

A window is active when its level reaches `trigger_threshold_db`. The band starts at `trigger_min_frequency_hz`: mel bins centred below it are not looked at.

A `done` entry of this worker in `recordings.analysis_state` follows `silvasonic.core.schemas.bats.BatsAnalysisState`, the general entry with six more keys:

```json
{"bats": {"state": "done", "reason": null, "finished_at": "2027-05-02T21:14:09Z",
          "detection_count": 0,
          "ultrasonic_activity": true, "activity_db": 27.3,
          "windows": 19, "windows_active": 4,
          "trigger_min_frequency_hz": 15000.0, "trigger_rule": 3}}
```

| Key | Meaning |
| --- | --- |
| `ultrasonic_activity` | The trigger fired on at least one window. With `detection_count` the input of the storage rule `sync.archive.release_silent` (ADR-0040, with the storage work): a microphone that opts in leaves out of the archive the Raw files that both the trigger and the model found silent, and archives a file with activity whether or not the model names a species in it, so that a later model can analyse what today's misses. The Janitor does not read it. Every `done` entry carries it and `detection_count`, 0 included |
| `activity_db` | Level of the recording's strongest window: the highest threshold at which the trigger would still have fired. It does not depend on the threshold in force |
| `windows`, `windows_active` | Analysis windows of the recording, and how many of them were active |
| `trigger_min_frequency_hz` | The band edge in force when the recording was analysed. `activity_db` is a level in that band |
| `trigger_rule` | The rule the trigger computed `activity_db` with (`TRIGGER_RULE` in the schema). 3 is the bounded floors above, since 2026-12-06. 2 was the averaged floor without the bounds (2026-12-06). An entry without the key is rule 1, the plain floor alone |

The model sees active windows only, so a recording with a detection always has `ultrasonic_activity = true`. A `failed` or `skipped` entry has none of the six keys.

**Counting a night.** Recordings keep their row after the audio is deleted, so the trigger rate of every night stays countable, and `activity_db` tells what another threshold would have kept, without the audio:

```sql
SELECT date(started_at, '-12 hours') AS night,
       count(*) AS analysed,
       sum(json_extract(analysis_state, '$.bats.ultrasonic_activity')) AS triggered,
       sum(json_extract(analysis_state, '$.bats.activity_db') >= 20.0) AS triggered_at_20_db,
       sum(json_extract(analysis_state, '$.bats.windows_active')) AS windows_active
FROM recordings
WHERE json_extract(analysis_state, '$.bats.state') = 'done'
  AND coalesce(json_extract(analysis_state, '$.bats.trigger_rule'), 1) = 3
GROUP BY night;
```

`activity_db` answers for the threshold only. A recording analysed with another `trigger_min_frequency_hz` has a level for that band, so the entry names its band edge: compare levels only between recordings with the same edge, and group by it once the setting has been changed. The threshold in force is not stored, because the level does not depend on it. Levels of one rule compare with none of another (rule 1 before 2026-12-06, plain floor alone; rule 2 without the bounds), so the query keeps one rule. Entries of an earlier rule are not analysed again: the worker claims pending recordings only, so their levels and their detections stay as they were written.

> [!NOTE]
> The defaults are measured on 13 reference recordings and on 40 recordings of a quiet room at the first station ([model check](../../docs/development/research/bsg_bat_check_2026_12.md#revision-dense-calling-2026-12-06), [review](../../docs/development/research/bsg_bat_check_2026_12.md#review-of-rule-3-2026-12-06)).
>
> - **23 dB, provisional.** The weakest bat window of the references reaches 25.9 dB, apart from the tail of one horseshoe-bat recording that triggers anyway. The quiet room's electronics alone reach 17.9 to 20.9 dB. In 26 of its 27 recordings with nothing else in them no window is active; under the plain floor every window was. A synthetic train modelled on them reaches 21.5 dB and holds the threshold in the tests from below; the golden pass attenuated by 20 dB holds it from above. White noise reaches 11 dB. The margins are 2 to 3 dB, measured on references and one room, not on a station's nights outdoors. Until it is measured there, no microphone opts into `sync.archive.release_silent`.
> - **What 23 dB costs.** Where the level is absolute, a call needs 7 dB more power than under the plain floor at 16 dB: the pipistrelle pass of the golden fixtures still triggers attenuated by 20 dB, with 1.6 dB to spare; under the plain floor at 16 dB it did down to 28 dB. The weakest window of a real reference pass lost 0 to 4 dB of level.
> - **15 kHz.** Keeps bird song, wind and other audible sound below 15 kHz out of the trigger while keeping the bat band; the model itself listens from 9 kHz on, and an edge from 17 kHz on lost bat windows at any threshold.
> - **Outdoor winter replay (`trigger_rule = 3`, `23.0 dB` / `15000 Hz`).** Replayed offline with the shipping trigger across 798 outdoor 384 kHz raw segments from December (15,149 windows total: 496 segments / 9,424 windows that had detections when analysed on the station under rule 1 at `16.0 dB` / `9000 Hz`, plus 302 segments / 5,725 windows sampled proportionally per UTC hour without detections):
>   - **Rule 3 at `23.0 dB` / `15000 Hz` (default):** 190 / 798 segments triggered (23.81 %), 722 / 15,149 active windows (4.77 %); detection group 176 / 496 (35.48 %, 689 / 9,424 windows), no-detection sample 14 / 302 (4.64 %, 33 / 5,725 windows).
>   - **Rule 3 at `23.0 dB` / `9000 Hz`:** 221 / 798 segments triggered (27.69 %), 880 / 15,149 active windows (5.81 %); detection group 203 / 496 (40.93 %), no-detection sample 18 / 302 (5.96 %).
>   - **Rule 3 at `16.0 dB` / `9000 Hz`:** 458 / 798 segments triggered (57.39 %), 2,708 / 15,149 active windows (17.88 %); detection group 393 / 496 (79.23 %), no-detection sample 65 / 302 (21.52 %). (For comparison, the station under rule 1 at `16.0 dB` / `9000 Hz` fired on 769 / 798 segments [96.37 %], 5,740 / 15,149 active windows, including 273 / 302 [90.40 %] of the no-detection sample.)
>   - Because this December dataset consists of winter ambient sound and unverified detections (no confirmed summer bat passes), outdoor bat-pass recall remains unmeasured and `23.0 dB` / `15000 Hz` stays provisional until measured on active bat nights.
> - **What gets through.** The trigger is no classifier: clicks, steps and typing in the room trigger, as do a grasshopper and, from July to October, bush-crickets between 10 and 40 kHz. The model is left to reject them.

### Detections & Provenance

A detection stores `analyzer = "bats"`, `model_id` (the model's row in `analysis_models`, `bsg-bat-0-21-42f209d0`), the label as the model reports it (the scientific name), `species_id` (its slug, ADR-0033), `confidence` (the highest window probability of the pass) and `details` under the contract `silvasonic.core.schemas.bats.BatsDetectionDetails`:

```json
{"min_confidence": 0.5, "window_count": 6, "mean_confidence": 0.83}
```

What ADR-0046 asks for with every result (model, version, SHA-256 of the weights, licence) is in the model's row, not repeated in `details`. A species the worker meets for the first time gets a `species` row of the label set `bsg-bat-0-21`, category `bat`; an existing row is never touched (`Background` forms no pass and is never registered).

Species portrait and Wikipedia description enrichment runs exclusively in [`silvasonic-processor`](../processor/README.md) (`silvasonic-processor.service`), which polls un-enriched `species` rows for both `birdnet` and `bats` and writes portraits to `<data_root>/bats/wiki/img/`. Bats itself imports neither `httpx` nor `EnrichmentTask` and makes zero outbound network calls.

### E-1 Presence-Only Idle Mode & Lazy Imports (AS-IS)

Under native systemd (ADR-0042 §2.5, Ruling E-1), `silvasonic-bats.service` stays started under `silvasonic.target` while remaining switched off by default on stations until calibrated. `BatsService` inherits `AnalysisWorker`'s marker-gated idle loop (`silvasonic.analysis.worker`, backed by `silvasonic.core.worker_marker`):

*   **Presence-only activation:** When `SILVASONIC_WORKER_MARKER_REQUIRED=true`, the worker checks existence only of `<data_root>/config/modules/bats.enabled` every `2.0 s` (`SILVASONIC_MARKER_POLL_INTERVAL_S`). Marker contents are never read or parsed. While `SILVASONIC_WORKER_MARKER_REQUIRED=false` (default until Wave 7 for E-5), Bats loads its model immediately as before.
*   **Zero ML/numeric imports & idle RSS (`<= 100 MiB` with bytecode caches):** `bats/{__main__.py,service.py}` defer imports of `numpy`, `soundfile`, `onnxruntime`, `scipy`, `soxr`, `ai_edge_litert`, and `torch` until active analysis begins (`constants.py` supplies pure-Python `SAMPLE_RATE` and `CLIPS_DIR`). While idle without the marker, none of those modules appears in `sys.modules`, `<runtime_path>/bats/status.json` is written atomically with `activity: "idle"` and `version` from `SILVASONIC_RELEASE_VERSION`, `sd_notify` emits `READY=1` and periodic `WATCHDOG=1`, and no TCP socket is bound when `SILVASONIC_HEALTH_HTTP_ENABLED=false`. Resident memory (`VmRSS`) is about `86 MiB` (within the `<= 100 MiB` E-1 bound) when precompiled `.pyc` bytecode caches are present, versus about `103 MiB` compile-only (`~111 MiB` when also writing `.pyc` files) when the interpreter has to compile every imported module at startup because compilation arenas stay resident. Because current release builds do not yet precompile bytecode, fresh installs without `.pyc` caches idle at about `103–111 MiB` today (**TO-BE:** a separate package updates the native release build to ship precompiled bytecode so stations meet the `<= 100 MiB` idle bound from first boot).
*   **Clean deactivation & model drop:** Removing `bats.enabled` while a recording is being analysed lets that recording finish and commit cleanly (never corrupting a DB claim). Once it finishes, `AnalysisWorker` calls `BatsService.release_model()` (clearing `_model` and `_provenance`), runs `gc.collect()`, and returns to healthy `idle`. Removing the marker during model-load retries or `hold_unhealthy` likewise returns Bats to healthy `idle`.
*   **Watchdog discipline (`WatchdogSec=180s`):** `health.touch()` is called during marker polling, before `BsgBatModel` weight verification/load and `self_test`, throughout `INIT_RETRY_INTERVAL_S=300s` retry waits (`_wait_or_stop`), and before every analysis step and clip write so `ServiceContext`'s `WATCHDOG=1` stays well inside `WatchdogSec=180s`.

### Workspace & Path Structure

**Native layout** (`SILVASONIC_DATA_ROOT=/var/lib/silvasonic`; legacy container mounts use `/data/bats`, `/data/recorder`, `/app/models`):
```
<data_root>/
├── bats/                            # own workspace, read-write
│   ├── clips/
│   │   └── {recording_id}_{start_ms}_{end_ms}_{Species}.wav
│   └── wiki/img/                    # written by silvasonic-processor.service
├── models/bats/                     # pinned bsgbat_v0.21_r1.onnx weights (RO)
├── config/modules/
│   └── bats.enabled                 # E-1 presence-only activation marker
└── recorder/                        # read-only
    └── {workspace_dir}/data/raw/*.flac | *.wav   # input: 384 kHz
```

A clip at 384 kHz and 16 bit is 0.77 MB per second: 1.2 MB with the default padding, however long the pass. When a bat hunts through a whole 10 s segment (7.7 MB), its clip takes about 15 % of the recording; a clip of the whole pass took about 105 %, and as much again for a second species in the same segment.

#### Clips without a row

A clip is written under a temporary name (`.<name>.part.wav`) and renamed when complete; a worker killed in between leaves that file. At every start, before the first claim, the worker removes these temporary files in `clips/` when they are older than the claim lease (ten minutes), since a younger one may be another worker's write in progress. A failed cleanup is logged (`bats.partial_clip_cleanup_failed`) and leaves the files to the next start.

A finished clip that no detection names stays: the database refused the result and the next attempt found other passes, or the recording was given up (`attempts_exhausted`). Who deletes a clip and when is the Janitor's, by the storage rule (ADR-0040), clips no detection names included. The worker removes none: started beside a workspace whose database was set aside, it would otherwise remove every clip of that database.

### Two-Phase Logging & Soft-Fail

Verbose per recording during the startup phase, then periodic summaries with delta counters (analysed, silent, skipped, detections, errors) (ADR-0028). A database error does not end the worker: it is logged, the health state becomes `database_unavailable`, and the loop retries after `SILVASONIC_DB_RETRY_INTERVAL_S`.

### What is missing

The module `bats` is seeded switched off. Before a station switches it on for continuous operation, each of these must hold:

1.  **The model is checked.** Holds since 2026-12-05: the ONNX file gives the results of the authors' PyTorch checkpoint, and the trigger's defaults are measured on 13 reference recordings ([model check](../../docs/development/research/bsg_bat_check_2026_12.md)). Golden fixtures keep the front end and the trigger in every test run, the model when its file is present.
2.  **The image is built and a system test runs it.** The build fetches the model at a pinned revision and refuses another SHA-256. Holds on the workstation since 2026-12-05 (459 MB, x86-64): system tests run the model inside the image against the golden values and the whole path from the Processor's index to a detection with its clip (`tests/system/test_bats_*.py`); native Controller marker activation is covered by `services/controller/tests/integration/test_native_recorder_config_flow.py` and `services/bats/tests/unit/test_idle_activation.py`. Built for arm64 under emulation on 2026-12-05: with OpenBLAS's Cortex-A76 kernel (the Pi 5's) the golden logits match within 6.5 · 10⁻⁶; with the kernel it picks for the emulated CPU (SVE/SME) the spectrogram turns NaN, which the self-test refuses. A golden check on the reference station itself is still to come.
3.  **The limits are measured.** 512 MB and one CPU are estimates; the workstation needs about 370 MB. Real-time factor, peak memory and CPU are measured on the reference station beside the running Recorder, and the limits in the Controller's worker registry are set from that measurement.
4.  **The Janitor counts enabled analyzers.** The rule this worker was written against treats a recording as fully analysed when every entry in `analysis_state` is `done`. With `bats` switched on, a `skipped` entry (every recording that is not at 384 kHz gets one) then keeps a recording out of Housekeeping deletion, and a recording BirdNET has finished may be deleted before this worker has seen it. The station's version must hold the rule that every enabled analyzer has reached an end state (with the storage rule, ADR-0040, proposed).

Not a condition, each in another one's hands:

*   **Station API:** its container mounts this worker's workspace read-only at `/data/bats`; serving the clips and showing the trigger's result are its part.

---

## 9. References

- [ADR-0046: Permissive Analysis Models](../../docs/adr/0046-permissive-analysis-models.md) — freely licensed default, provenance with every detection
- [ADR-0045: Rust Signal Kernels](../../docs/adr/0045-rust-signal-kernels.md) — why the spectrogram is NumPy
- [ADR-0018: Worker Pull Orchestration](../../docs/adr/0018-worker-pull-orchestration.md) — DB-based work claiming
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md) — `oom_score_adj=+500` (expendable)
- [ADR-0030: Database Runtime Resilience](../../docs/adr/0030-database-resilience.md) — Soft-Fail Loops
- [ADR-0031: Runtime Tuning via DB Snapshot Refresh](../../docs/adr/0031-runtime-tuning-snapshot-refresh.md) — Snapshot Refresh
- [ADR-0037: SQLite as the Station Database](../../docs/adr/0037-sqlite-station-database.md) — short transactions, rollups in the detection's transaction
- [ADR-0042: Native systemd Units & Rust-First Architecture](../../docs/adr/0042-native-units-rust-first.md) — E-1 idle activation, offline workers, `SILVASONIC_DATA_ROOT`
- [Model check, December 2026](../../docs/development/research/bsg_bat_check_2026_12.md) — ONNX against PyTorch, NumPy against librosa, one checkpoint or six
- [Milestone v0.15.0](../../docs/development/milestones/milestone_0_15_0.md)
