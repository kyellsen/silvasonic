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
| Cost | Front end **checked** on the workstation; model and Raspberry Pi **open** | 19 ms for a recording without activity |
| Which profiles record at 384 kHz | **Checked** | `ultramic_384_evo`, `pettersson_m500`, `audiomoth_usb`; `ultramic_192k` does not |
| Rust kernel (ADR-0045) | **Checked** | None: NumPy runs the loop natively |
| Service name | Proposal | `bats` |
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
| Activity trigger | 2 ms |
| 19 normalised segments | 16 ms |
| Peak memory without the model | 101 MB |

A recording without activity therefore costs about 19 ms plus reading the file; the segments are built only for windows the trigger lets through.

**Open:** time per window and memory with the model (`measure.py`), and everything on the Raspberry Pi 5 beside a running Recorder: real-time factor, peak memory, CPU. The worker's limits follow from that measurement (ADR-0020).

## The activity trigger

The first stage of the worker, never of the Recorder ([`trigger.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/trigger.py)). It reads the mel power the model would get anyway:

- The noise floor of a mel bin is the lower quartile of its power over the recording. Calls are short, so a low quantile is the background, a steady carrier included. The lower quartile rather than the median, because a horseshoe bat calls more than half of the time.
- A cell is hot when it exceeds its bin's floor by 16 dB, a frame active with two hot cells, a window active with two active frames.

**Checked** on synthetic audio: 200 recordings of 10 s of white noise gave 30 active frames in a million and no active window; 50 recordings of 1/f noise none; a steady 60 kHz carrier none. Sweeps of 5 ms at 5 and at 2 times the noise amplitude pass.

**Open:** what it drops on real recordings. `evaluate.py` counts the windows in which the model reports a species and the trigger would not have let it see. The trigger is a cost saver and must err towards letting through; its four constants are set from that count.

## Which microphones the worker analyses

The spectrogram is defined for 384 kHz; the worker does not resample. Of the profiles in `config/profiles/`, `ultramic_384_evo`, `pettersson_m500` and `audiomoth_usb` record at 384 kHz. `ultramic_192k` records at 192 kHz, which holds frequencies up to 96 kHz and not the model's band up to 150 kHz: its recordings are skipped with the reason `sample_rate_unsupported`, like those of every bird microphone.

## Rust kernel

None (ADR-0045). The spectrogram and the trigger are array operations NumPy runs natively; there is no loop in Python over samples or frames. The second condition of the rule, a budget missed on the reference station, can only come from the Raspberry Pi measurement.

## Proposal: the service is called `bats`

`batdetect` names BatDetect2, which ADR-0046 made an option the operator fetches. The service is built as `bats`: service and module id `bats`, package `silvasonic-bats`, import `silvasonic.bats`, container `silvasonic-bats`, settings section `bats`, analyzer key `bats` in `analysis_state` and `detections.analyzer`, workspace `bats/`. The name says what the service is about and survives a change of model, as `birdnet` does not; the model is named where it belongs, in the provenance of each detection.

What a rename touches outside the service, none of it changed here:

| Where | What |
| --- | --- |
| `docs/api/openapi.yaml` | `Analyzer`, `ModuleId` and `SettingsSectionName` list `batdetect`; schema `BatdetectSettings`, key `batdetect` in `Settings` |
| `services/api/tests` | three test files use `batdetect` as an analyzer value |
| `docs/` | 17 ADRs, glossary, port allocation, messaging patterns, frontend features, user stories, `VISION.md`, `mkdocs.yml`, service READMEs mention BatDetect as the service |
| `pyproject.toml` | `services/batdetect` in the workspace's exclude list |
| `services/web-mock` | templates and mock data |

The contract's `BatdetectSettings` has `min_confidence` and `window`. The worker's settings (`silvasonic.core.schemas.bats.BatsSettings`) are `min_confidence`, `clip_padding_s`, `thread_count` and `processing_order`. An analysis window is not built: the trigger makes a recording without bats cheap, and the BirdNET worker does not implement the contract's `window` either.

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
- **The API contract names the analyzer `batdetect`** (see above).

## Not checked

- No model file and no reference recording had been downloaded: nothing in this report rests on running the model.
- The front end is checked on synthetic signals only.
- Nothing is measured on the Raspberry Pi.
- The container image is written and not built.
