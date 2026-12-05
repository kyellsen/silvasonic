# BSG-BAT Model Check 2026-12

> **Status:** In progress — interim state of 2026-12-05. The parts marked **Checked** are AS-IS results; the parts marked **Open** wait for the model files and the reference recordings, which had not been downloaded when this was written. Every proposal for Silvasonic is TO-BE until an ADR or a milestone document takes it up.

*Milestone [v0.15.0](../milestones/milestone_0_15_0.md), Phase 1. Scripts: [`prototypes/bat-model-check/`](https://github.com/kyellsen/silvasonic/blob/main/prototypes/bat-model-check/README.md). Worker: [`services/bats/`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/README.md).*

## Summary

| Question | State | Answer |
| --- | --- | --- |
| Files, SHA-256, licence | Checked against the publishers' own lists; the bytes are **open** | [The model and its files](#the-model-and-its-files) |
| NumPy front end against the original | **Checked** on synthetic signals, **open** on recordings | Equal to the original within 2 · 10⁻⁶ on a value range of 0 to 6 |
| ONNX against PyTorch | **Open** | — |
| One checkpoint or the ensemble | **Open**; the worker is built for one (`r1`) | The ensemble costs six times the inference and about 0.5 GB more memory |
| Cost | Front end **checked** on the workstation; model and Raspberry Pi **open** | 20 ms for a recording without activity |
| Activity trigger | **Checked** on synthetic audio; threshold and band edge **open** on recordings | Recorded with every recording, apart from the model's result; 16 dB keeps 0.25 % of pure noise |
| Which profiles record at 384 kHz | **Checked** | `ultramic_384_evo`, `pettersson_m500`, `audiomoth_usb`; `ultramic_192k` does not |
| Rust kernel (ADR-0045) | **Checked** | None: NumPy runs the loop natively |
| Service name | Decided 2026-12-05 | `bats` |
| Species the model does not know | Proposal | The interface names them where it shows bat results |

## The model and its files

BSG-BAT v0.21 classifies 21 European bat species and a `Background` class from 384 kHz recordings. Its authors are the bsg-bat team of the Bird Sounds Global group at the University of Helsinki; code and weights are on Zenodo ([doi:10.5281/zenodo.15495676](https://doi.org/10.5281/zenodo.15495676), CC BY 4.0), the method in Meramo et al. (2025, *Methods in Ecology and Evolution*, [doi:10.1111/2041-210x.70220](https://doi.org/10.1111/2041-210x.70220)).

The network has six convolutional and three fully connected layers. Its input is a log-mel spectrogram of 512 frames by 128 mel bins (1.024 s), its output one logit per class; the classes are scored independently (sigmoid), and the authors report a class at a logit above 0, a probability above 0.5. They trained six checkpoints (`r1` to `r6`) independently and combine their logits for an ensemble.

**The original** (Zenodo record 15495676): `bsgbat.zip`, 469,183,094 bytes, MD5 `2c61c47394941d6429600fd7089058b7` as the record states. It holds the PyTorch checkpoints `model_v0.21_r1.pt` to `r6.pt`, the code (`data384.py`, `supervised.py`, `classify.py`) and three example recordings with their logits.

**The ONNX conversion** ([`tphakala/BSG-BAT`](https://huggingface.co/tphakala/BSG-BAT), CC BY 4.0, revision `1be47684af77f1d3e65d14e70bfb3377a93641bd`): six files of 83,101,506 bytes, input `spectrogram` `[batch, 1, 512, 128]`, output `logits` `[batch, 22]`. SHA-256 as the repository's `SHA256SUMS` and its LFS pointers state:

| File | SHA-256 |
| --- | --- |
| `bsgbat_v0.21_r1.onnx` | `42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6` |
| `bsgbat_v0.21_r2.onnx` | `fd7f49af80a4f8cc929afb9fa03e791f730d1dc9912a008a17805b592124450c` |
| `bsgbat_v0.21_r3.onnx` | `6f03a2a52f8ada8b01e5232ca8b8550d71fd85441955a7183f5a0fec2cd90249` |
| `bsgbat_v0.21_r4.onnx` | `01d1ab49a85ae3e727fae2a0b0df55597648efeb0cce6cebb39c3b04483f22b6` |
| `bsgbat_v0.21_r5.onnx` | `9c551100e64d1a5c6d0458a1f5b12ad3f2bc8cf4c2c9ed497dab71f411ad12af` |
| `bsgbat_v0.21_r6.onnx` | `4b7972c181311ecbd7e4f34646d6a0f3e3361009ecc5476c4603b436eaf1120b` |

The repository also carries the authors' code unchanged; the two files the check loads are `data384.py` (SHA-256 `a1c810dd3990cbf79d167c1a805cea0e6ff9aeabf4adb715f7ad4f39168462e5`) and `supervised.py` (`2a3c21abb8f1303ac2813c584ebc631d70bd4a9c14e69b81ffbfe575be3cad27`).

**Open:** the hashes of the downloaded bytes, and the SHA-256 of the `.pt` files.

## The input: NumPy against the original

The original computes the spectrogram with librosa:

```python
S = librosa.feature.melspectrogram(y=y, sr=384000, n_fft=1024, hop_length=768,
                                   n_mels=128, fmin=9000, fmax=150000).T
segment = normalize(np.log10(S[start:start + 512] + 1e-6))
```

`normalize` standardises the segment (mean and standard deviation over all of it), subtracts each mel bin's median over time and clips to 0…6.

The worker computes the same without librosa and so without numba and scipy ([`spectrogram.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/spectrogram.py)): a centred STFT with zero padding and a periodic Hann window, the FFT in double precision as librosa runs it, power, a Slaney mel filter bank with Slaney normalisation.

**Checked** (`check_frontend.py`, librosa 1.0.1, NumPy 2.5.5, three synthetic signals of 3 s: noise, noise with sweeps, silence with a click):

| Quantity | Largest difference |
| --- | --- |
| Mel filter bank | 4.7 · 10⁻¹⁰ |
| Mel frequencies against the authors' table `mel128_freq9k_150k.txt` | 0.05 Hz (the table is rounded to 0.1 Hz) |
| Mel power, relative to its peak | 1.5 · 10⁻⁷ |
| Normalised segment (values 0 to 6) | 2.1 · 10⁻⁶, mean 5 · 10⁻⁸ |

**Open:** the same comparison on recordings of bats.

Three things the comparison brought up:

- **The original does not analyse the end of a recording.** It takes `max(ceil((frames - 512) / 250), 1)` windows, which leaves up to 250 frames (0.5 s) at the end unseen; the branch that would add the last window cannot be reached. The worker adds one window aligned to the recording's end, so a 10 s segment has 19 windows instead of 18.
- **Digital silence is NaN in the original** (a standard deviation of 0). The worker yields zeros.
- **The level of a recording matters near the floor of the logarithm.** The original adds 10⁻⁶ to the mel power. Background noise below that loses its texture, so a scene recorded 40 dB quieter is a different input. The worker keeps this as it is and does not rescale; how the station's microphones sit relative to that floor is **open** until recordings from them are analysed.

## ONNX against PyTorch

**Open.** `check_onnx.py` loads each `.pt` checkpoint into the authors' network (`weights_only=True`), runs it and the ONNX file on the same segments and reports the largest logit difference and every changed decision.

## One checkpoint or the ensemble

**Open** on accuracy: `evaluate.py` runs each checkpoint and the ensemble (mean logit) on recordings of known species.

On cost the ensemble is six inferences per window instead of one. The publisher of the ONNX files gives 200–240 MB resident memory for one session and 700–730 MB for six. The worker is therefore built for one checkpoint, `r1`; the BirdNET worker's limit is 512 MB, and BirdNET+ V3.0 will need its share of the same Raspberry Pi. The evaluation decides whether that holds.

## Cost

**Checked** on the workstation, one thread, for a 10 s recording (3.84 million samples):

| Step | Time |
| --- | --- |
| Mel power | 17 ms |
| Activity trigger | 2.4 ms |
| 19 normalised segments | 16 ms |
| Peak memory without the model | 101 MB |

A recording without activity therefore costs about 20 ms plus reading the file; the segments are built only for windows the trigger lets through.

**Open:** time per window and memory with the model (`measure.py`), and everything on the Raspberry Pi 5 beside a running Recorder: real-time factor, peak memory, CPU. The worker's limits follow from that measurement (ADR-0020).

## The activity trigger

The first stage of the worker, never of the Recorder ([`trigger.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/trigger.py)). It reads the mel power the model would get anyway:

- The noise floor of a mel bin is the lower quartile of its power over the recording. Calls are short, so a low quantile is the background, a steady carrier included. The lower quartile rather than the median, because a horseshoe bat calls more than half of the time.
- The level of a frame is the excess over the floor, in decibels, that at least two of its cells reach; the level of a window is the level that at least two of its frames reach.
- A window is active when its level reaches the threshold. The threshold is a comparison at the end: the level does not depend on it.

### What rests on it

The trigger started as a cost saver. Since 2026-12-05 it also decides what a station keeps (ADR-0040, proposed): the archive on the NAS holds 2 to 3 TB for three months and two stations, continuous ultrasound is 64 GB a day and microphone, so a 384 kHz recording is kept when the trigger fired, whether or not the model names a species in it. A later model can then analyse what today's misses. What the trigger drops is gone, so it errs towards letting through, and its result is recorded apart from the model's.

- **Per recording**, in the worker's `analysis_state` entry (`silvasonic.core.schemas.bats.BatsAnalysisState`): `ultrasonic_activity` (the trigger fired), `activity_db` (the level of the strongest window, which is the highest threshold at which the trigger would still have fired), `windows`, `windows_active` and `trigger_min_frequency_hz` (the band edge the recording was analysed with). The storage rule reads `ultrasonic_activity`. No column is needed; the keys sit in the JSON the entry already is.
- **Two settings**, section `bats`: `trigger_threshold_db` (default 16) and `trigger_min_frequency_hz` (default 9000, the lower edge of the model's band).
- **Countable per night.** A recording keeps its row after its audio is deleted. The trigger rate of a night is a `GROUP BY` over those rows, and `activity_db` tells how many recordings another threshold would have kept, without the audio. That is the number a cap on bush-cricket nights has to be argued from; the service README has the query.

### Checked on synthetic audio

| Signal | Result |
| --- | --- |
| White noise, 2000 recordings of 10 s | Level of the strongest window: median 14.7 dB, 99th percentile 15.7 dB, maximum 16.5 dB. 5 recordings (0.25 %) reach 16 dB, none 17 dB |
| 1/f noise, 50 recordings of 10 s | Median 14.7 dB, maximum 15.4 dB |
| A steady 60 kHz carrier in noise | Not active: it is its own floor |
| Sweeps of 5 ms at 5 and at 2 times the noise amplitude | Active |
| Tone bursts at 12 kHz with the band starting at 20 kHz | Not active; active with the band at 9 kHz |

At 16 dB, pure noise alone triggers about 22 of the 8640 recordings of a day: 0.17 GB a day and microphone before compression. That is the price of one decibel: at 17 dB none of the 2000 recordings triggered. It is paid on purpose until real calls say how faint a call the lower threshold saves. The trigger costs 2.4 ms for a recording of 10 s.

### Open: threshold and band edge on real recordings

Both defaults are set without a bat call. `evaluate.py` measures them once the reference recordings are there: for thresholds from 10 to 30 dB and band edges of 9, 12, 15, 17 and 20 kHz it counts the windows that would trigger and the windows in which a checkpoint reports a species and the trigger would not have let it see, and it reports the level of each recording's weakest window with a species.

Two points of comparison, neither a rule for Silvasonic: WURB-2026 triggers on an FFT peak above 17 kHz and −50 dBFS and writes files of 5 s with 1 s of lead; AudioMoth applies an amplitude threshold or a Goertzel frequency trigger behind a band filter. Both thresholds are absolute levels; this trigger is relative to the recording's own noise floor, so it needs no calibration per microphone and gain, and a loud, steady background raises the floor with it.

- **Band edge.** Bush-crickets sing from July to October between 10 and 40 kHz, for minutes at a time; they will trigger in masses. An edge at 17 kHz, as WURB-2026 has it, shuts out most of the great green bush-cricket's song and with it *Tadarida teniotis* (10 to 14 kHz, not in northern Germany) and the social calls of several species. The model's band starts at 9 kHz, so the default drops nothing the model could see.
- **A cap.** If bush-cricket nights exceed the archive's budget, the recorded levels and window counts of those nights say what a higher threshold or a share of active windows would have kept. That decision needs a season of numbers and is not taken here.
- **Level and band.** `activity_db` answers for another threshold only. A recording analysed with another band edge has a level for that band; the entry names the edge it was analysed with, so levels are compared within one band only.

## Which microphones the worker analyses

The spectrogram is defined for 384 kHz; the worker does not resample. Of the profiles in `config/profiles/`, `ultramic_384_evo`, `pettersson_m500` and `audiomoth_usb` record at 384 kHz. `ultramic_192k` records at 192 kHz, which holds frequencies up to 96 kHz and not the model's band up to 150 kHz: its recordings are skipped with the reason `sample_rate_unsupported`, like those of every bird microphone.

## Rust kernel

None (ADR-0045). The spectrogram and the trigger are array operations NumPy runs natively; there is no loop in Python over samples or frames. The second condition of the rule, a budget missed on the reference station, can only come from the Raspberry Pi measurement.

## The service is called `bats`

`batdetect` named BatDetect2, which ADR-0046 made an option the operator fetches. The service is `bats`: service and module id `bats`, package `silvasonic-bats`, import `silvasonic.bats`, container `silvasonic-bats`, settings section `bats`, analyzer key `bats` in `analysis_state` and `detections.analyzer`, workspace `bats/`. The name says what the service is about and survives a change of model, as `birdnet` does not; the model is named where it belongs, in the provenance of each detection. Proposed here and decided on 2026-12-05; the documents follow it.

Where the old name still stands:

| Where | Why |
| --- | --- |
| Accepted ADRs | Records of their date. The glossary says that "BatDetect" there is this service |
| `docs/services/batdetect.md` | A forwarding page to `bats.md`: ADR-0046 links to it |
| `docs/development/milestones/`, `ROADMAP.md` | Rewritten with the roadmap |
| `docs/api/openapi.yaml`, `services/api/tests` | Renamed with the Station API contract, on its branch |
| `services/web-mock`, `prototypes/` | Development tools on their way out |
| `docs/development/research/prior_art_2026_11.md` | A dated survey |

The worker's settings (`silvasonic.core.schemas.bats.BatsSettings`) are `min_confidence`, `clip_padding_s`, `thread_count`, `processing_order`, `trigger_threshold_db` and `trigger_min_frequency_hz`; the contract's section follows them. The analysis time window the contract once had is not built: the trigger makes a recording without bats cheap, and the BirdNET worker implements none either.

## Proposal: saying what the model does not know

The model reports 21 species. A bat of another species is either missed or reported as one of the 21. Among the species that occur in Germany it does not know *Myotis myotis*, *M. nattereri*, *M. mystacinus*, *M. brandtii*, *M. bechsteinii*, *M. emarginatus* and *M. dasycneme*.

- **The API serves each analyzer's model card:** name, version, SHA-256, licence, the label set, and the known gaps as a list of species. The worker already publishes the first four in its heartbeat.
- **The Bats page states it once, where the results are:** which species the model can report, and that no detection of a species is no finding of its absence. A species list or a statistic without that sentence invites the wrong conclusion.
- **Per detection:** the species name with the model's name beside it, not a bare species name.
- **Open:** what the model reports for a *Myotis* it does not know. A reference recording of *M. nattereri* is in the test set for that.

## Reference recordings

Candidates with a free licence, found on 2026-12-05; none downloaded yet. The species are the recordists' identifications, not verified by a second method.

| Species | Source | Licence |
| --- | --- | --- |
| *Pipistrellus pipistrellus* | xeno-canto XC1195920 (Philippe Grange) | CC0 |
| *P. pygmaeus* | iNaturalist sound 1635355 (Tom August) | CC0 |
| *P. nathusii* | iNaturalist sound 536286 (Tom August) | CC0 |
| *Nyctalus noctula* | iNaturalist sound 1457964 (Tom August) | CC0 |
| *Eptesicus serotinus* | iNaturalist sound 1804852 (Gilles San Martin) | CC BY |
| *Plecotus auritus* | iNaturalist sound 1457952 (Tom August) | CC0 |
| *Barbastella barbastellus* | xeno-canto XC1197924 (Philippe Grange) | CC0 |
| *Rhinolophus ferrumequinum* | xeno-canto XC1195934 (Philippe Grange) | CC0 |
| *Myotis nattereri* (not in the model) | iNaturalist sound 511173 (Tom August) | CC0 |
| No bat: a grasshopper by day | xeno-canto XC1156336 (Gilles San Martin) | CC BY 4.0 |
| *Nyctalus leisleri*, 256 kHz | iNaturalist sound 1181344 (Somerset Bat Group) | CC BY |
| *Myotis daubentonii*, 256 kHz | iNaturalist sound 1210428 (Somerset Bat Group) | CC BY |

The two recordings at 256 kHz show what the worker does with another sample rate. *Vespertilio murinus* has no candidate.

## Found on the way

- **Janitor and `skipped`.** The Janitor's Housekeeping mode deletes a recording when every entry in `analysis_state` is `done`. An entry `skipped` (every bird recording gets one from the bat worker) keeps a recording out of that mode until Defensive mode. And a recording BirdNET has finished counts as fully analysed before the bat worker has seen it. The condition should be: every enabled analyzer has an entry that is `done` or `skipped`.
- **Worker Pull reads the whole table.** No index covers "no entry of this analyzer", so the claim and the backlog count of each worker walk every recording when nothing is waiting. The bat worker runs its two extra statements every 30 s instead of every poll; a partial index per analyzer would make all of them cheap.
- **The API contract named the analyzer `batdetect`**; it is renamed on the Station API's branch (see above).
- **The Station API does not show the trigger's result.** Its `AnalysisState` has `state`, `reason` and the detection count. A recordings list that says "ultrasonic activity, no species named" needs `ultrasonic_activity` there.

## Not checked

- No model file and no reference recording had been downloaded: nothing in this report rests on running the model.
- The front end is checked on synthetic signals only.
- Nothing is measured on the Raspberry Pi.
- The container image is written and not built.
