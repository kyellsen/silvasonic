# Milestone v0.15.0 — Bats

> **Target:** v0.15.0 — On-device bat classification with a permissive model, in the MVP
>
> **Status:** ⏳ Planned
>
> **References:** [ADR-0046](../../adr/0046-permissive-analysis-models.md), [ADR-0011](../../adr/0011-audio-recording-strategy.md), [ADR-0018](../../adr/0018-worker-pull-orchestration.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0045](../../adr/0045-rust-signal-kernels.md), [BatDetect service spec](../../services/batdetect.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [BatDetect Stories](../../user_stories/batdetect.md)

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

- [ ] The ONNX conversion of BSG-BAT ([tphakala/BSG-BAT](https://huggingface.co/tphakala/BSG-BAT), CC BY 4.0, six checkpoints of 83 MB): check it against the original PyTorch models on reference calls; record each file's SHA-256 and licence; decide one checkpoint or the ensemble
- [ ] The input: a log-mel spectrogram of 1.024 s of 384 kHz mono audio (9–150 kHz, 128 bins, 512 frames, steps of 0.5 s) as the original `data384.py` computes it with librosa. Reproduce it with NumPy, or with a Rust kernel by the rule of ADR-0045, and check it against the original. Which microphone profiles record at 384 kHz
- [ ] Measure on the Raspberry Pi 5 beside a running Recorder: real-time factor, peak memory, CPU, for one checkpoint and for the ensemble; set the worker's limits from that (ADR-0020)
- [ ] A model-neutral service name instead of `batdetect` (ADR-0010), since BatDetect2 is no longer the default
- [ ] How the interface says which species the model can report: it misses, among others, *Myotis myotis*, *M. nattereri*, *M. mystacinus*, *M. brandtii*, *M. bechsteinii*, *M. emarginatus* and *M. dasycneme*

---

## Phase 2: Bat Worker

**Goal:** Every ultrasonic recording is analysed for bats without ever slowing the Recorder.

### Tasks

- [ ] Tier 2 worker on the BirdNET worker's pattern: claim with a lease, results and rollups in one transaction, memory and CPU limits, expendable OOM score
- [ ] Activity trigger as the first stage in the worker, never in the Recorder; a recording without activity is marked analysed with no detections
- [ ] Recordings whose sample rate does not cover the model's band are skipped with a reason
- [ ] Every detection records model, version, SHA-256 and licence (ADR-0046)
- [ ] Golden test fixtures: reference calls with expected species, checked in CI
- [ ] BatDetect2 as an option the operator fetches; never part of an image Silvasonic ships

---

## Phase 3: Interface

**Goal:** Bats appear where the interface already expects them.

### Tasks

- [ ] Discover › Bats in the web interface shows bat detections ([Shell and Interaction Model](../../arch/web_interface_shell.md))
- [ ] Spectrogram of an ultrasonic detection, drawn on the station (first candidate of ADR-0045)
- [ ] Bats made audible for listening (heterodyne or time expansion), computed on the station

---

## Out of Scope (Deferred)

| Item                                               | Target Version |
| -------------------------------------------------- | -------------- |
| Fine-tuning for German species missing from the model | post-v1.0.0    |
| Live listening to bats                             | v1.1.0         |
| GUANO metadata in exported files                   | v1.4.0         |
