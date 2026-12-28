# Milestone v0.15.0 — Bats

> **Target:** v0.15.0 — On-device bat classification with a permissive model, in the MVP
>
> **Status:** 🧩 Begun (the bat worker `bats` is on `main` and runs as a native systemd unit since v0.9.4; rule-3 trigger with migration `0003_bats_trigger_defaults.sql`, pure-Rust `crates/silvasonic-dsp/` kernels, and BirdNET taxonomy categories are built; the module is seeded switched off and stays off on every station until the remaining points of [Before bats is switched on](#before-bats-is-switched-on) are settled; audited on 2026-12-22)
>
> **References:** [ADR-0046](../../adr/0046-permissive-analysis-models.md), [ADR-0011](../../adr/0011-audio-recording-strategy.md), [ADR-0018](../../adr/0018-worker-pull-orchestration.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0045](../../adr/0045-rust-signal-kernels.md), [Bats service spec](../../services/bats.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [Bats Stories](../../user_stories/bats.md)

---

## Overview

Moved forward from v1.3.0 on 2026-12-02 (ADR-0046): bats are part of the MVP. The bat worker follows the BirdNET worker's pattern (worker pull, ADR-0018) and reads the Raw stream of ultrasonic microphones. Its default model is BSG-BAT (CC BY 4.0, 21 European species) on ONNX Runtime; BatDetect2 (CC BY-NC 4.0) is an option the operator fetches.

The milestone needs v0.9.0 (data model with taxon groups and model provenance) and v0.10.0 (the API serves bat detections). It does not depend on v0.12.0 to v0.14.0 and can be built beside them.

### Prerequisites

| Milestone   | Feature                                            |
| ----------- | -------------------------------------------------- |
| **v0.9.0**  | Data model: taxon groups, model provenance (ADR-0046) |
| **v0.10.0** | Station API serves detections by taxon group        |

---

## Phase 1: Decisions and Measurements

**Goal:** The model, its input and its cost are known before the worker is built.

### Tasks

- [x] The ONNX conversion of BSG-BAT ([tphakala/BSG-BAT](https://huggingface.co/tphakala/BSG-BAT), CC BY 4.0, six checkpoints of 83 MB): check it against the original PyTorch models on reference calls; record each file's SHA-256 and licence; decide one checkpoint or the ensemble (done 2026-12-05: the six ONNX files give the PyTorch logits within 5.0 · 10⁻⁶ over 223 segments and no decision differs; every file's SHA-256 and licence are in the report and the dataset catalogue; the worker runs checkpoint `r1`. [Model check](../research/bsg_bat_check_2026_12.md), `fb5e74b8`)
- [x] The input: a log-mel spectrogram of 1.024 s of 384 kHz mono audio (9–150 kHz, 128 bins, 512 frames, steps of 0.5 s) as the original `data384.py` computes it with librosa. Reproduce it with NumPy, or with a Rust kernel by the rule of ADR-0045, and check it against the original. Which microphone profiles record at 384 kHz (NumPy, within 3.6 · 10⁻⁶ of the original over 16 recordings and 3 synthetic signals, [model check](../research/bsg_bat_check_2026_12.md); no Rust kernel needed. At 384 kHz: the profiles `ultramic_384_evo`, `audiomoth_usb` and `pettersson_m500` in `config/profiles/`; `ultramic_192k` and the 48 kHz profiles are skipped)
- [ ] Measure on the Raspberry Pi 5 beside a running Recorder: real-time factor, peak memory, CPU, for one checkpoint ~~and for the ensemble~~ (dropped with the choice of `r1`); set the worker's limits from that (ADR-0020). Measured once, for seven minutes on the measurement device booted from an SD card ([hardware](../../hardware.md#runs-from-an-sd-card), `c80b25ed`): 358 MiB at peak inside the 512 MiB limit, 2.7 to 3.0 s per 10 s recording on one core with every window active, both Recorders 29 of 29 segments. *(open — hours-long measurement on the native Pi 5 stack with rule-3 trigger needs the station; native unit limits live in `deploy/native/stage2/systemd/silvasonic-bats.service` and `deploy/native/ram_dropin.py`, superseding the historical container `worker_registry.py`)*
- [x] A model-neutral service name instead of `batdetect` (ADR-0010), since BatDetect2 is no longer the default (`bats` for service, package, unit and analyzer key; `24b7e8c7`, [forwarding page](../../services/batdetect.md)). The Station app still labels the analyzer "BatDetect" (`web/src/lib/labels.ts`)
- [ ] How the interface says which species the model can report: it misses, among others, *Myotis myotis*, *M. nattereri*, *M. mystacinus*, *M. brandtii*, *M. bechsteinii*, *M. emarginatus* and *M. dasycneme*. *(open — not built. The model check shows the cost (*M. nattereri* reported as *M. daubentonii* at 0.91). A bat species gets its row only when the worker first detects it, so the API holds no list of the model's 21 labels to serve yet)*

---

## Phase 2: Bat Worker

**Goal:** Every ultrasonic recording is analysed for bats without ever slowing the Recorder.

### Tasks

- [x] Tier 2 worker on the BirdNET worker's pattern: claim with a lease, results and rollups in one transaction, memory and CPU limits, expendable OOM score (`5296a5b7`, merged as `c5896c6e`; historically registered in `worker_registry.py` and now run natively via `deploy/native/stage2/systemd/silvasonic-bats.service` + `deploy/native/ram_dropin.py` with module seeded off, `3e819101`; a result and its rollups are stored only under the worker's own claim, `e09d56d3`, gate run 15, `packages/core/tests/integration/test_pull_takeover.py`). The memory limit stays an estimate until Phase 1 measures it on the native station
- [x] Activity trigger as the first stage in the worker, never in the Recorder; a recording without activity is marked analysed with no detections (`34fd4797`, level floor `b638434b`; rule-3 pulse-train-resistant trigger in `services/bats/src/silvasonic/bats/trigger.py` and `crates/silvasonic-dsp/src/trigger.rs`, tested in `services/bats/tests/unit/test_trigger.py` and `crates/silvasonic-dsp/tests/trigger_golden.rs`, with default threshold migrated to 23 dB in `packages/core/src/silvasonic/core/database/migrations/0003_bats_trigger_defaults.sql`)
- [x] Recordings whose sample rate does not cover the model's band are skipped with a reason (`sample_rate_unsupported` for every recording not at 384 kHz, `5296a5b7`; `tests/system/test_bats_full_pipeline.py`, a 48 kHz recording)
- [x] Every detection records model, version, SHA-256 and licence (ADR-0046) (the model's row `bsg-bat-0-21-42f209d0` in `analysis_models`, named by `detections.model_id`, `2784566c`; build and worker refuse weights with another SHA-256; `tests/system/test_bats_real_inference.py`)
- [ ] Golden test fixtures: reference calls with expected species, checked in CI *(built in part — one reference call, the first 1.1 s of XC1195920 (*P. pipistrellus*), is committed with `r1` logits (`70e2d8a9`); front end and trigger are checked in every Python and Rust test run (`services/bats/tests/unit/test_golden.py`, `crates/silvasonic-dsp/tests/spectrogram_golden.rs`, `trigger_golden.rs`), and the worker self-tests on startup (`81a9024a`). Missing: the four model tests in `services/bats/tests/integration/test_golden_model.py` still skip when `SILVASONIC_BATS_TEST_MODEL_DIR` is unset, and the 13 reference recordings in `prototypes/bat-model-check/` are not run as tests)*
- [ ] BatDetect2 as an option the operator fetches; never part of a release bundle or image Silvasonic ships *(open — not built; not needed to switch bats on)*

---

## Phase 3: Interface

**Goal:** Bats appear where the interface already expects them.

### Tasks

- [x] Discover › Bats in the web interface shows bat detections ([Shell and Interaction Model](../../arch/web_interface_shell.md)) (the group switch All · Birds · Bats filters by taxon group, `10deb1ab`, `web/src/lib/discover/filters.test.ts`; Timeline marks and filters recordings with ultrasonic activity, `b9707aa0`, `9ce3fe92`)
- [ ] Spectrogram of an ultrasonic detection, drawn on the station (first candidate of ADR-0045) *(built in part — the station draws a recording's spectrogram from the Raw stream up to 150 kHz in NumPy (`GET /recordings/{id}/spectrogram`, `b46db726`) with a frequency-band selector in Timeline and the recording inspector (`271a0508`, `web/e2e/spectrogram-band.spec.ts`), and pure-Rust 384 kHz log-mel spectrogram and trigger kernels exist in `crates/silvasonic-dsp/src/spectrogram.rs` and `trigger.rs`. Missing: a detection's inspector plays the clip but shows no spectrogram of it, and `crates/silvasonic-dsp/` is not yet bound into `services/bats` via PyO3)*
- [x] Bats made audible for listening by time expansion, in the app: the raw samples played at a tenth of their rate, for clips and short windows (decided 2026-12-06 after a probe in Chromium and Firefox, [Listening to bats](../../arch/frontend_features.md#listening-to-bats-time-expansion)). Built in `web/src/lib/audio/` (`wav.ts`, `flac.ts`, `time-expansion.ts`, `TimeExpansionPlayer.svelte`) for detection and recording inspectors above 96 kHz, with HTTP `Range` windowing (`<= 10 s`, `< 60 MB`), unit tests (`web/src/lib/audio/time-expansion.test.ts`), and desktop/phone browser specs (`web/e2e/time-expansion.spec.ts`)

---

## Before bats is switched on

> **Status:** TO-BE — audited on 2026-12-22. The module `bats` stays off on every station until the remaining points below are settled. It ran on the test station from 2026-12-06 to 2026-12-10, before the raised trigger threshold: 8,009 detections, most of them false hits of one species (*Tadarida teniotis*).

In this order, because each point changes what the next one measures:

1.  **A trigger that stays quiet in a quiet room.** **AS-IS:** Rule-3 trigger (`services/bats/src/silvasonic/bats/trigger.py`, `crates/silvasonic-dsp/src/trigger.rs`) and migration `0003_bats_trigger_defaults.sql` (raising the seeded `bats.trigger_threshold_db` from 16 to 23 dB) are on `main`; **TO-BE:** wire `crates/silvasonic-dsp/` into `services/bats` via PyO3 and verify quiet-room behaviour on the native station (needs the station).
2.  **A budget for clips.** **Open:** The seven-minute run wrote 586 MB of clips, and the Janitor (`services/processor/src/silvasonic/processor/janitor.py`) removes clips only together with their recording ([ADR-0040](../../adr/0040-storage-classes.md) §2.1). A clip cap that Panic deletes first, and a sweep of orphan clips no detection names, are not yet built.
3.  **The model on the station, from a current release bundle.** **Needs the station:** Verify `bats.self_test_passed` with the BLAS kernel on the native station bundle (previously proved in container `b042f41`).
4.  **A measurement beside running Recorders.** **Needs the station:** A run of hours, best one night, on the native Pi 5 station with points 1 to 3 in place: both Recorders' segment counts, the worker's peak memory and CPU, BirdNET beside it, the clip rate.
5.  **The limits after ADR-0020.** **Needs the station:** Set `MemoryHigh=` / `MemoryMax=` / `CPUQuota=` in `deploy/native/stage2/systemd/silvasonic-bats.service` and `deploy/native/ram_dropin.py` from point 4 (replacing the historical container `worker_registry.py` estimates).
6.  **The skipped golden-model tests.** Independent of points 1 to 5 and no blocker for the station, where the self-test runs the same excerpt at every start: provide the model file via `SILVASONIC_BATS_TEST_MODEL_DIR` so the four tests in `services/bats/tests/integration/test_golden_model.py` stop skipping.

---

## Carried over from v0.9.0

The bird model's tasks that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open. They share ADR-0046 and the measurement beside running Recorders with the bat worker. What is built is recorded in [v0.9.0, Phase 5](milestone_0_9_0.md#phase-5-analysis-models-adr-0046).

- [x] BirdNET installs from `uv.lock` and fetches the BirdNET+ V3.0 files (12K FP32 and FP16, BNL) against the pins in `silvasonic.birdnet.models` (stage 1, 2026-12-07; historically in the BirdNET container image, now built into the native release venv in `.github/workflows/stage2-bundle.yml`). The `model` setting takes every model or `auto`; the Controller chooses the model from the station's memory limit, and the worker steps down a chain 12K, 12K FP16, BNL, V2.4 (ADR-0046 §5, ADR-0020 §2.1)
- [x] **BirdNET V2.4 is removed and `auto` becomes the default** (done 2026-12-28, [ADR-0046 §6](../../adr/0046-permissive-analysis-models.md#6-amendment-2026-12-28-v24-goes-several-models-may-read-one-recording)): weights, label files, names, taxonomy table, LiteRT runtime and notices removed; fallback chain ends at BNL with `hold_unhealthy` below it; `birdnet-2.4` removed from `BirdnetSettings.model` and API contract; migration `0008_birdnet_auto_default.sql` turns stored `birdnet-2.4` into `auto`; release bundle, slot image examples, web app, `LICENCE` and docs updated. Historical V2.4 detections and species rows remain readable.
- [ ] Measure the V3.0 builds on the Raspberry Pi 5 beside a running Recorder (real-time factor, peak memory, CPU): 12K FP32, 12K FP16 and BNL, also for the station with 4 GB RAM; the result replaces the estimated limits (ADR-0020), decides which build `auto` takes at which memory, and whether FP16 stays. The full model has run on the first station since 2026-12-17 without a backlog; its unit peaked at 1.075 GB on 2026-12-28, close to the limit of 1088 MiB, so that limit is looked at first. Script and evaluation: `scripts/measure_birdnet_models.py`. On x86_64 the 12K build peaked at 647 MiB in FP32 and 663 in FP16 (2026-12-07) *(open — needs the station)*
- [x] Species categories from the model's taxonomy instead of comparing the two halves of a label (bug hunt X-09) (`services/birdnet/src/silvasonic/birdnet/species.py`, `labels.py`, `taxonomy/birdnet_2_4.csv`, tested in `services/birdnet/tests/unit/test_species.py` and `test_labels.py`)

---

## Out of Scope (Deferred)

| Item                                               | Target Version |
| -------------------------------------------------- | -------------- |
| Fine-tuning for German species missing from the model | post-v1.0.0    |
| Live listening to bats                             | v1.1.0         |
| GUANO metadata in exported files                   | v1.4.0         |
