# ADR-0046: Analysis Models — Permissive by Default, BirdNET+ V3.0 for Birds and BSG-BAT for Bats

> **Status:** Accepted • **Date:** 2026-12-02 (accepted by Kyell on 2026-12-02; amended 2026-12-07 and 2026-12-28, §5 and §6; the rule §6 left open is designed in [ADR-0060](0060-several-models-on-one-recording.md), proposed) • **Amends:** [ADR-0027](0027-birdnet-inference-engine.md) (model and library)

## 1. Context & Problem

The station's only analysis model is BirdNET V2.4, run through LiteRT ([ADR-0027](0027-birdnet-inference-engine.md)). Its licence, CC BY-NC-SA 4.0, is one reason Silvasonic itself is non-commercial (`LICENCE`), and milestone v1.0.0 carries the open question of how a sold station could ship a model at all. Bats were planned for v1.3.0, after the MVP, with BatDetect2 on PyTorch ([BatDetect service spec](../services/batdetect.md)), whose licence is CC BY-NC 4.0.

The prior-art survey of 2026-11 ([prior_art_2026_11.md](../development/research/prior_art_2026_11.md) §3.2 and §2.1) found permissive successors. Checked on the primary pages on 2026-12-02:

| Model or package | Source | Licence | Facts on the page |
| --- | --- | --- | --- |
| BirdNET+ V3.0 model files, version 3.0.1 | [Zenodo 24362980](https://zenodo.org/records/24362980), published 2026-11-19 | Apache License 2.0, with an Acceptable Use Policy that the licence calls guidance which "does not add conditions" | 11,709 animal species and 16 non-animal classes (V2.4: 6,522); ONNX and LiteRT among the formats |
| `birdnet` 1.6.0 | [PyPI](https://pypi.org/project/birdnet/), released 2026-11-24 | MIT (code); the V3.0 acoustic model Apache-2.0, "the other models" CC BY-NC-SA 4.0 | runs V3.0 on ONNX Runtime or LiteRT without TensorFlow; classifiers list Python 3.14 |
| BSG-BAT | [Zenodo 15495676](https://zenodo.org/records/15495676), 2025-06-01; ONNX conversion [tphakala/BSG-BAT](https://huggingface.co/tphakala/BSG-BAT) | CC BY 4.0, the conversion too | 21 European bat species plus a background class; an ensemble of six checkpoints of 83 MB each (one works alone); input a log-mel spectrogram of 1.024 s of 384 kHz mono audio, 9–150 kHz, computed as the original `data384.py` does |
| BatDetect2 | [LICENSE.md](https://github.com/macaodha/batdetect2/blob/main/LICENSE.md) | CC BY-NC 4.0 | — |

Not checked: the detection quality of V3.0 against V2.4 (the survey quotes a mean average precision of 0.552 against 0.272 on the WABAD benchmark; checked on the sources on 2026-12-07, §5), its cost on the Pi (two to three times the compute per hour of audio and about 0.7 GB of memory, according to third parties), and BSG-BAT's quality and cost on German recordings.

The Acceptable Use Policy (read on 2026-12-02) asks users not to harm wildlife, ecosystems or people with the model: no help to poaching, no locating of endangered or sensitive species for harmful purposes, no military targeting, no covert surveillance of people. It asks to treat outputs as probabilistic, to weigh the risk of publishing where sensitive species are, and to keep predictions apart from verified observations. Derivative applications should use their own name and branding and not imply the BirdNET team's endorsement. It says nothing about commercial use or sold devices. The Apache licence itself asks for a copy of the licence and the notices wherever the weights are passed on.

BSG-BAT covers 21 species. Of the German bats it lacks, among others, *Myotis myotis*, *M. nattereri*, *M. mystacinus*, *M. brandtii*, *M. bechsteinii*, *M. emarginatus* and *M. dasycneme*.

Kyell, 2026-12-02 (translated): freer is better; where the new models perform better, take them; and bats, with their models, must be thought of early and must be in.

## 2. Decision

**We chose:** permissive models and code by default; BirdNET+ V3.0 as the bird model; a bat worker in the MVP with BSG-BAT as its default model.

*   **Birds.** The BirdNET worker runs BirdNET+ V3.0, through the `birdnet` package (≥ 1.6) on ONNX Runtime. ADR-0027's reasons stay the yardstick: no TensorFlow, no plotting or audio libraries the worker does not use, a small image. If the package's base install brings any of these, the worker loads the ONNX file with ONNX Runtime directly, as ADR-0027 did with LiteRT.
    *   V2.4 stays selectable by a setting until V3.0 has run on the Raspberry Pi 5 beside the Recorder, so the two can be compared on the same recordings. After that it leaves the default image and becomes a model the operator fetches, marked non-commercial.
    *   The station follows the Acceptable Use Policy: it ships the licence with the weights, names the model it runs without using BirdNET's branding as its own, and keeps predictions apart from reviewed detections. Where the Atlas later publishes locations, the policy's point on sensitive species applies.
*   **Bats, in the MVP.** A bat worker is built before v1.0.0 (milestone [v0.15.0](../development/milestones/milestone_0_15_0.md)). Its default model is BSG-BAT (CC BY 4.0), run on ONNX Runtime. BatDetect2 (CC BY-NC 4.0) is an option the operator fetches, never part of an image Silvasonic ships.
    *   The ultrasonic activity trigger runs in the worker, never in the Recorder (Data Capture Integrity).
    *   The worker analyses only recordings whose sample rate covers the model's band, and records why it skipped the others.
    *   The data model, the API and the web interface treat bats as a taxon group from their first version (v0.9.0 to v0.11.0), not as a later addition.
*   **Provenance with every result.** Each detection records the model, its version, the SHA-256 of its weights and its licence, so results of different models can be told apart and re-scored. This belongs in the schema before the v0.9.0 baseline.
*   **Licence direction.** Components, models and adopted code are permissive by default (MIT, BSD, Apache-2.0, ISC, CC0, CC BY). A part under a non-commercial licence is an opt-in the operator fetches. Code from projects under CC BY-NC-SA (BirdNET-Go, BirdNET-Pi) is not copied; their ideas may be.
    *   Silvasonic's own licence is decided in the licensing review of v1.0.0 with this direction.
    *   A search of the repository on 2026-12-02 found no code taken from BirdNET-Pi, which `LICENCE` lists as an incorporated component; that review checks the line.

## 3. Options Considered

*   **Keep BirdNET V2.4 as the default:** Rejected. Fewer classes, a non-commercial licence, and no further development.
*   **BatDetect2 as the default bat model:** Rejected. Its licence keeps every station that ships it non-commercial, its 2.0 release requires Python below 3.14, and the spec's own estimate puts its PyTorch runtime at 600–900 MB.
*   **Bats after v1.0.0, as planned:** Rejected. The web interface (v0.11.0) already has a Bats tab, and a data model frozen without bats would need a migration for them.
*   **Perch 2.0 as the bird model:** Not now. It is a candidate for embeddings and re-scoring later; the licence of its weights is not confirmed.

## 4. Consequences

*   **Positive:**
    *   The default model stack is permissive, so a station can later be given or sold with what it ships.
    *   Nearly twice as many classes, non-bird animals among them.
    *   Bats arrive in the product while its data model, API and interface are still being shaped.
*   **Negative:**
    *   More compute and memory per hour of audio. The BirdNET worker's limit (512 MB in `worker_registry.py`; [ADR-0020](0020-resource-limits-qos.md) names 1 GB) is set again from the Pi 5 measurement.
    *   Species identifiers and labels change with the model. The species table and the hourly rollups need the model or label-set version, and V3.0's non-bird classes need a category of their own (finding X-09 of the 2026-11-25 bug hunt).
    *   Two model families to package, to test with golden fixtures and to keep up to date.
    *   BSG-BAT's input is a spectrogram the original code builds with librosa. The worker must reproduce it exactly, without librosa's numba dependency if that lacks wheels for the station's Python; the result is checked against the original on reference calls.
    *   BSG-BAT misses several German *Myotis* species. The interface has to say which species the model can report, so an absence is not read as a finding.
*   **On acceptance these documents change:** ADR-0027 (status), the [BatDetect service spec](../services/batdetect.md) (model and runtime), the milestones v0.9.0, v0.15.0 (new) and v1.0.0, and `ROADMAP.md`. `LICENCE` changes when V2.4 leaves the default image.

## 5. Amendment 2026-12-07: V3.0 in the image, the model chosen by memory

Kyell, 2026-12-07 (translated): why does V2.4 run when newer, better models exist; the full V3.0 gives better results; choose among the sizes by the memory there is, but quality matters more than resources.

**What the sources say about quality** (read on 2026-12-07):

| Claim | Source |
| --- | --- |
| Mean average precision over all 3 s windows of the WABAD benchmark: V3.0 0.552, V2.4 0.272 | the description of [Zenodo 24362980](https://zenodo.org/records/24362980) |
| The model evaluated is the "global release, about 12,000 species", the full 12K model; FP16 or FP32 is not said | [birdnet-team/birdnet-V3.0-dev](https://github.com/birdnet-team/birdnet-V3.0-dev), `docs/wabad.md`, section "Models" |
| FP16 differs from FP32 by at most 0.005 on the example soundscape; the pruned models, one of three heads kept (BNL among them), differ from the full model by up to about 0.14, for use "where size matters more than the last bit of accuracy" | the same repository, `README.md`, section "Precision and size" |

No figure is published for BNL or another pruned model.  The quality figure is the full model's; FP16 and FP32 are practically the same; BNL is a reduced model with noticeably different scores and an unknown precision.

**Decision (stage 1).**

*   The image carries every V3.0 build a station may run, each file checked against its pin at build time: 12K in FP32 and in FP16, its range model, BNL; V2.4 stays in it until the comparison on the Pi.  The dependencies install from `uv.lock`.
*   The `model` setting takes a model or `auto`; its default stays V2.4 until the Pi measurement.  The Controller resolves it and sets the worker's memory limit with it ([ADR-0020](0020-resource-limits-qos.md)): `auto` takes the best model, in the order 12K FP32, 12K FP16, BNL, whose limit fits what the default station's budget leaves on the host; V2.4 where none does.  The limits are 1.5 times an estimated peak until the Pi measures them (`silvasonic.core.schemas.birdnet_models`).
*   A model that does not fit the worker's limit or does not load gives way to the next smaller one; where none loads, the worker holds (`hold_unhealthy`).
*   Species rows are matched by the scientific name's slug across models, so V2.4's rows gain V3.0's languages.  Where V3.0 names a species differently (Habicht, Dohle, Zaunkönig and four more of the species heard in Germany), the species gets a second row and its time series breaks at the change; a synonym table is a later decision.

**Measured on x86_64, 2026-12-07** (one process as the worker loads a model and its range model, 30 windows, one thread): peak 276 MiB for V2.4, 431 for BNL, 647 for 12K FP32 and 663 for 12K FP16, which ONNX Runtime widens to FP32 on the CPU and runs slower (about 95 against 82 ms a window).  On x86_64, FP16 saves no memory; the Pi measurement decides whether ARM's FP16 kernels change that.

## 6. Amendment 2026-12-28: V2.4 goes, several models may read one recording

Kyell, 2026-12-28 (translated): BirdNET 2.4 goes out; where the full V3.0 is too large for the memory, a smaller version of it runs, and the code is tidied up with that; every group of animals and sounds V3.0 recognises is properly in place in the backend and the interface before v1.0.0; in future one file can be analysed by several models, for example by BirdNET 3.0 and beside it by a special model for one group such as bats or birds.

**Why nothing speaks for V2.4 any more.** On the one benchmark both have a figure for, V3.0 has twice V2.4's precision (§5). V2.4 knows 6,522 classes against 11,725 and is the only part of the release under a non-commercial licence. What it has over V3.0 is its size: 180 MiB at peak on the Pi against 479 MiB estimated for the smallest V3.0 build. The first station has run the full V3.0 beside its Recorder since 2026-12-17: in the 24 hours read on 2026-12-28 no recording waited for its analysis, the worker had not restarted, and its unit's memory had peaked at 1.075 GB, close to its limit of 1088 MiB.

**Decision.**

*   **V2.4 leaves Silvasonic**, not only the default installation: its weights, label files, names, taxonomy table, notices, its place in the fallback chain and the `model` setting. It is no option an operator fetches either; this replaces §2's sentence on that.
*   **The default is `auto`:** the best V3.0 build the station's memory holds. The full 12K model comes first, BNL is the smallest. Where BNL does not fit or does not load, the worker holds and says so (`hold_unhealthy`); recording is not affected. The FP16 build stays only if the measurement on the Pi shows that it needs less memory than FP32, which it does not on x86_64.
*   **A station that has `birdnet-2.4` stored** gets `auto` by a migration. Detections made with V2.4 stay as they are, with their model on record.
*   **Several models may analyse one recording.** The base exists: each analyzer has its own state per recording ([ADR-0018](0018-worker-pull-orchestration.md)) and every detection names its model (§2). A model's detections are never merged with another's or overwritten by them.
*   **What is missing is the rule for one species heard by two models.** Today the station's statistics add up the detections of two analyzers and refuse a time range that holds two models of one analyzer. V3.0 names some thirty species of bats, so the case arises as soon as the bat worker runs beside it. The rule is designed and built in [milestone v0.16.0](../development/milestones/milestone_0_16_0.md) before v1.0.0; further special models follow after it.
    *   **Link added 2026-12-29:** the design is [ADR-0060](0060-several-models-on-one-recording.md) (proposed). It also proposes the synonym table that §5 left for later (its §2.4).

**Not measured:** the smaller builds on the Pi. No precision is published for BNL (§5), so a station that falls back to it is expected to be worse than one with the full model, by an unknown amount.
