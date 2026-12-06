# BSG-BAT Model Check 2026-12

> **Status:** Checked on the workstation, 2026-12-05; the activity trigger revised twice on 2026-12-06, after a quiet room at the first station ([Revision](#revision-quiet-room-2026-12-06)) and for dense calling ([Revision](#revision-dense-calling-2026-12-06)). The results are AS-IS; what still needs the Raspberry Pi is marked **Open**. Every proposal for Silvasonic is TO-BE until an ADR or a milestone document takes it up.

*Milestone [v0.15.0](../milestones/milestone_0_15_0.md), Phase 1. Scripts and raw results: [`prototypes/bat-model-check/`](https://github.com/kyellsen/silvasonic/blob/main/prototypes/bat-model-check/README.md). Worker: [`services/bats/`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/README.md).*

## Summary

| Question | Answer |
| --- | --- |
| Files, SHA-256, licence | The downloaded bytes are the ones the publishers list; CC BY 4.0. [The model and its files](#the-model-and-its-files) |
| ONNX against PyTorch | **Equal.** Largest logit difference 5.0 · 10⁻⁶ over 223 segments and six checkpoints; no decision differs |
| NumPy front end against the original | **Equal.** Largest difference 3.6 · 10⁻⁶ on a value range of 0 to 6, over 16 recordings and 3 synthetic signals |
| The worker against the authors' own output | Equal to the two decimals the authors published; no decision differs |
| One checkpoint or the ensemble | **One, `r1`.** Both name 8 of 11 known species; the ensemble reports fewer extra species, at six times the time and 2.3 times the memory |
| Cost, workstation, one thread | 24 ms per window; a 10 s recording with every window active takes 0.46 s (real-time factor 0.05); the worker's whole path peaks at about 370 MB |
| Cost on the Raspberry Pi | **Open** |
| Activity trigger on real recordings | Revised 2026-12-06: electronics in a quiet room made every window active, and the model named bats. The floor is now averaged over 40 ms where a bin repeats like a pulse train, and bounded elsewhere, so that dense calling stays activity; the threshold is 23 dB, provisional. The room's electronics leave 7 of 513 windows active, every bat recording still triggers. A review found pulse trains near 250 Hz and dropouts that still made every window active; both are background now. [Revision](#revision-quiet-room-2026-12-06), [dense calling](#revision-dense-calling-2026-12-06), [review](#review-of-rule-3-2026-12-06) |
| Golden fixtures | Front end and trigger in every test run; the model when its file is present |
| Which profiles record at 384 kHz | `ultramic_384_evo`, `pettersson_m500`, `audiomoth_usb`; `ultramic_192k` does not |
| Rust kernel (ADR-0045) | None: NumPy runs the loop natively |
| Service name | `bats`, decided 2026-12-05 |
| Species the model does not know | It names one of its own: *Myotis nattereri* became *M. daubentonii* (0.91). Proposal: the interface says which species the model knows |

## The model and its files

BSG-BAT v0.21 classifies 21 European bat species and a `Background` class from 384 kHz recordings. Its authors are the bsg-bat team of the Bird Sounds Global group at the University of Helsinki; code and weights are on Zenodo ([doi:10.5281/zenodo.15495676](https://doi.org/10.5281/zenodo.15495676), CC BY 4.0), the method in Meramo et al. (2025, *Methods in Ecology and Evolution*, [doi:10.1111/2041-210x.70220](https://doi.org/10.1111/2041-210x.70220)).

The network has six convolutional and three fully connected layers. Its input is a log-mel spectrogram of 512 frames by 128 mel bins (1.024 s), its output one logit per class; the classes are scored independently (sigmoid), and the authors report a class at a logit above 0, a probability above 0.5. They trained six checkpoints (`r1` to `r6`) independently and combine their logits for an ensemble.

Both sources are entries of the dataset catalogue (`~/code/infra/datasets`), fetched on 2026-12-05 and verified against their recorded SHA-256 lists:

- **The original**, `ZENODO/BSGBAT` (record 15495676): `bsgbat.zip`, 469,183,094 bytes, MD5 `2c61c47394941d6429600fd7089058b7` as the record states, SHA-256 `a7d7acf26dcefd6a32d44f7b261dfc3b460ac4e1ab3b1a58294c9440f5a7ec7d`. It holds the PyTorch checkpoints, the code (`data384.py`, `supervised.py`, `classify.py`) and three example recordings with the logits `classify.py` wrote for them.
- **The ONNX conversion**, `HUGGINGFACE/BSGBAT_ONNX` ([`tphakala/BSG-BAT`](https://huggingface.co/tphakala/BSG-BAT), CC BY 4.0, revision `1be47684af77f1d3e65d14e70bfb3377a93641bd`): six files of 83,101,506 bytes, input `spectrogram` `[batch, 1, 512, 128]`, output `logits` `[batch, 22]`. Each file's SHA-256 is the one in the repository's `SHA256SUMS` and its LFS pointer.

| Checkpoint | PyTorch `.pt` (Zenodo), SHA-256 | ONNX (Hugging Face), SHA-256 |
| --- | --- | --- |
| r1 | `c8d1813631d88a74f96a5e892de5891c01bcc3622e75b395413abe4e135bb91b` | `42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6` |
| r2 | `1d40ffcfb5bd3a70a1aa4f336d6225461eafe0fd8053bef91de122cce4ba9d9b` | `fd7f49af80a4f8cc929afb9fa03e791f730d1dc9912a008a17805b592124450c` |
| r3 | `5deab8d7a980f062611f698e6f3ffffb54d3a7c1a2cff44749f6aacf365f7a14` | `6f03a2a52f8ada8b01e5232ca8b8550d71fd85441955a7183f5a0fec2cd90249` |
| r4 | `cd810f20accb92cc5657a179b8e186f362bdc2e905c056f246310a7a0b7ac305` | `01d1ab49a85ae3e727fae2a0b0df55597648efeb0cce6cebb39c3b04483f22b6` |
| r5 | `662f5dcd733b1faaf0fa310a8d11f4999fca3a19e6ddba050cb1b20c7899cbb0` | `9c551100e64d1a5c6d0458a1f5b12ad3f2bc8cf4c2c9ed497dab71f411ad12af` |
| r6 | `cfba700160921243acb6c8bfc8da52fdf94344b047e6d2152d6fe604e6042b68` | `4b7972c181311ecbd7e4f34646d6a0f3e3361009ecc5476c4603b436eaf1120b` |

The Hugging Face repository also carries the authors' code unchanged; the check loads `data384.py` (SHA-256 `a1c810dd3990cbf79d167c1a805cea0e6ff9aeabf4adb715f7ad4f39168462e5`) and `supervised.py` (`2a3c21abb8f1303ac2813c584ebc631d70bd4a9c14e69b81ffbfe575be3cad27`) only when their hashes are these. The checkpoints are loaded with `weights_only=True`.

## The input: NumPy against the original

The original computes the spectrogram with librosa:

```python
S = librosa.feature.melspectrogram(
    y=y, sr=384000, n_fft=1024, hop_length=768, n_mels=128, fmin=9000, fmax=150000
).T
segment = normalize(np.log10(S[start : start + 512] + 1e-6))
```

`normalize` standardises the segment (mean and standard deviation over all of it), subtracts each mel bin's median over time and clips to 0…6.

The worker computes the same without librosa and so without numba and scipy ([`spectrogram.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/spectrogram.py)): a centred STFT with zero padding and a periodic Hann window, the FFT in double precision as librosa runs it, power, a Slaney mel filter bank with Slaney normalisation.

**Checked** (`check_frontend.py`, librosa 1.0.1, NumPy 2.5.5; the three examples of the authors, the 13 reference recordings and three synthetic signals; the two recordings at 256 kHz resampled by librosa for both sides, as the original does):

| Quantity | Largest difference |
| --- | --- |
| Mel filter bank | 4.7 · 10⁻¹⁰ |
| Mel frequencies against the authors' table `mel128_freq9k_150k.txt` | 0.05 Hz (the table is rounded to 0.1 Hz) |
| Mel power, relative to its peak | 1.5 · 10⁻⁷ |
| Normalised segment (values 0 to 6), 227 segments | 3.6 · 10⁻⁶ |

**The worker against the authors' own output** (`check_examples.py`): the worker's own path, from reading the file to the model's probability, gives the logits `classify.py` wrote for the three examples to within 0.005, which is the rounding of the published two decimals. No decision differs.

Three things the comparison brought up:

- **The original does not analyse the end of a recording.** It takes `max(ceil((frames - 512) / 250), 1)` windows, which leaves up to 250 frames (0.5 s) at the end unseen; the branch that would add the last window cannot be reached. The worker adds one window aligned to the recording's end, so a 10 s segment has 19 windows instead of 18, and each example 9 instead of 8.
- **Digital silence is NaN in the original** (a standard deviation of 0). The worker yields zeros.
- **The level of a recording matters near the floor of the logarithm.** The original adds 10⁻⁶ to the mel power. Background noise below that loses its texture, so a scene recorded 40 dB quieter is a different input. The worker keeps this as it is and does not rescale; how the station's microphones sit relative to that floor is **open** until recordings from them are analysed.

## ONNX against PyTorch

**Checked** (`check_onnx.py`, PyTorch 2.15.0, ONNX Runtime 1.32.0): each checkpoint in the authors' network and its ONNX file on the same 223 segments (the authors' examples, the reference recordings, random input).

| | |
| --- | --- |
| Largest logit difference, any checkpoint | 5.0 · 10⁻⁶ (logits range from −7.9 to 8.0) |
| Mean logit difference | 4.9 · 10⁻⁷ |
| Decisions (logit > 0) that differ | 0 of 29,436 |
| Top class that differs | 0 |
| Smallest logit magnitude seen | 0.002: no decision lay closer to the threshold than 400 times the largest difference |

The conversion is faithful. The worker runs the ONNX file.

## One checkpoint or the ensemble

**Checked** (`evaluate.py`): each checkpoint and the ensemble (mean logit) on the 13 reference recordings, threshold 0.5. The species are the recordists' identifications; 13 recordings show what the worker does and are no measure of the model's accuracy, which Meramo et al. report.

| Recording | r1 | Ensemble |
| --- | --- | --- |
| *P. pipistrellus* XC1195920 | ✓ 0.99 | ✓ 0.99 |
| *Barbastella barbastellus* XC1197924 | ✓ 0.94 | ✓ 0.95 |
| *Rhinolophus ferrumequinum* XC1195934 | ✓ 0.98 | ✓ 0.98 |
| *P. pygmaeus* 1635355 | ✓ 1.00 | ✓ 1.00 |
| *P. nathusii* 536286 | ✗ *P. pygmaeus*, *P. kuhlii* | ✗ the same |
| *Nyctalus noctula* 1457964 | ✓ 0.95, + *Tadarida teniotis* | ✓ 0.99, + *T. teniotis* |
| *Eptesicus serotinus* 1804852 | ✓ 0.99, + *T. teniotis* | ✓ 0.99 |
| *E. serotinus* 1804853 | ✗ *T. teniotis* 0.99 (see [below](#the-activity-trigger-on-real-recordings)) | ✗ the same |
| *Plecotus auritus* 1457952 | ✗ *T. teniotis* 0.58 | ✗ nothing |
| *N. leisleri* 1181344, 256 kHz | ✓ 1.00, + *Vespertilio murinus* | ✓ 0.98 |
| *Myotis daubentonii* 1210428, 256 kHz | ✓ 1.00, + three more species | ✓ 1.00, + *R. ferrumequinum* |
| *M. nattereri* 511173, not in the model | *M. daubentonii* 0.91 | nothing (top 0.43) |
| A grasshopper by day XC1156336 | nothing | nothing |

The two 256 kHz recordings were resampled for the evaluation; the worker skips them.

| | r1 | r2 to r6 | Ensemble |
| --- | --- | --- | --- |
| Known species named (of 11) | 8 | 8 or 9 | 8 |
| Recordings with an extra species (of 11) | 7 | 5 to 9 | 4 |
| The species it does not know named as another | yes | yes | no |
| Time per window | 24 ms | — | 145 ms |
| Peak memory, batch of 1 | 293 MB | — | 768 MB |

Every checkpoint finds the same species; the ensemble reports fewer that are not there. It pays for that with six inferences per window and 2.3 times the memory, on the Raspberry Pi that runs the Recorder, BirdNET and, later, BirdNET+ V3.0. **Decision: the worker runs `r1`.** The extra species are the price: a detection is a candidate a person confirms, and the recording is kept either way. Running the ensemble later is a change to the model wrapper and a higher memory limit; the provenance of a detection then names six files.

## Cost

**Checked** on the workstation (Intel Core Ultra 9 285H), one thread, `measure.py` for a 10 s recording with all 19 windows active:

| Configuration | Time per window | Per 10 s recording | Real-time factor | Peak memory |
| --- | --- | --- | --- | --- |
| Front end alone | — | 42 ms | — | 108 MB |
| r1, one window at a time | 24 ms | 0.46 s | 0.05 | 293 MB |
| r1, four windows at a time | 22 ms | 0.42 s | 0.046 | 332 MB |
| r1, nineteen windows at a time | 23 ms | — | — | 572 MB |
| Ensemble, one window at a time | 145 ms | 2.76 s | 0.28 | 768 MB |
| Ensemble, four windows at a time | 143 ms | 2.71 s | 0.28 | 1272 MB |

Batching hardly speeds the model up and costs memory, so the worker sends **four windows at a time** (`CHUNK_WINDOWS`); 32, as it first had, would have exceeded the 512 MB limit. The worker's whole path (reading the file, front end, trigger, model, the service's imports) peaks at about 370 MB for a 20.9 s recording with 41 active windows, which it analyses in 1.10 s. A recording without activity costs the front end and the trigger, about 25 ms per 10 s.

**Open:** everything on the Raspberry Pi 5 beside a running Recorder: real-time factor, peak memory, CPU. The worker's limits follow from that measurement (ADR-0020); 512 MB and one CPU are estimates until then.

## The activity trigger

The first stage of the worker, never of the Recorder ([`trigger.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/trigger.py)). It reads the mel power the model would get anyway. This section describes the first rule, as checked on 2026-12-05; the [revision](#revision-quiet-room-2026-12-06) changed the floor and the threshold:

- The noise floor of a mel bin is the lower quartile of its power over the recording. Calls are short, so a low quantile is the background, a steady carrier included. The lower quartile rather than the median, because a horseshoe bat calls more than half of the time.
- The level of a frame is the excess over the floor, in decibels, that at least two of its cells reach; the level of a window is the level that at least two of its frames reach.
- A window is active when its level reaches the threshold. The threshold is a comparison at the end: the level does not depend on it.

### What rests on it

The trigger started as a cost saver. Since 2026-12-05 it also decides what a station keeps (ADR-0040, proposed): the archive on the NAS holds 2 to 3 TB for three months and two stations, continuous ultrasound is 64 GB a day and microphone, so a 384 kHz recording is kept when the trigger fired, whether or not the model names a species in it. A later model can then analyse what today's misses. What the trigger drops is gone, so it errs towards letting through, and its result is recorded apart from the model's.

- **Per recording**, in the worker's `analysis_state` entry (`silvasonic.core.schemas.bats.BatsAnalysisState`): `ultrasonic_activity` (the trigger fired), `activity_db` (the level of the strongest window, which is the highest threshold at which the trigger would still have fired), `windows`, `windows_active`, `trigger_min_frequency_hz` (the band edge the recording was analysed with) and `trigger_rule` (the rule the level was computed with: 3 since the bounded floors, 2 for the averaged floor without bounds, 1 where the key is missing). The storage rule reads `ultrasonic_activity`. No column is needed; the keys sit in the JSON the entry already is.
- **Two settings**, section `bats`: `trigger_threshold_db` (default 16, 23 since the revision) and `trigger_min_frequency_hz` (default 9000, the lower edge of the model's band).
- **Countable per night.** A recording keeps its row after its audio is deleted. The trigger rate of a night is a `GROUP BY` over those rows, and `activity_db` tells how many recordings another threshold would have kept, without the audio. That is the number a cap on bush-cricket nights has to be argued from; the service README has the query.

### Checked on synthetic audio

| Signal | Result |
| --- | --- |
| White noise, 2000 recordings of 10 s | Level of the strongest window: median 14.7 dB, 99th percentile 15.7 dB, maximum 16.5 dB. 5 recordings (0.25 %) reach 16 dB, none 17 dB |
| 1/f noise, 50 recordings of 10 s | Median 14.7 dB, maximum 15.4 dB |
| A steady 60 kHz carrier in noise | Not active: it is its own floor |
| Sweeps of 5 ms at 5 and at 2 times the noise amplitude | Active |
| Tone bursts at 12 kHz with the band starting at 20 kHz | Not active; active with the band at 9 kHz |

At 16 dB, pure noise alone triggers about 22 of the 8640 recordings of a day: 0.17 GB a day and microphone before compression. At 17 dB none of the 2000 recordings triggered.

### The activity trigger on real recordings

**Checked** (`evaluate.py`, 204 windows of the 13 reference recordings). A window counts as positive when any checkpoint or the ensemble names a species in it; a positive window the trigger drops is one the model would never have seen.

| Threshold | Windows triggered | Positive windows dropped (of 146) |
| --- | --- | --- |
| 10 dB | 204 | 0 |
| 12 dB | 204 | 0 |
| 14 dB | 200 | 4 |
| **16 dB** | **177** | **24** |
| 18 dB | 174 | 25 |
| 20 dB | 172 | 25 |
| 25 dB | 162 | 32 |
| 30 dB | 139 | 46 |

All with the band from 9 kHz. Every recording triggers at 16 dB except sound 1804853; in the others the weakest positive window lies between 15 and 49 dB.

- **23 of the 24 dropped windows are one recording**, iNaturalist sound 1804853, the second sound of a serotine observation. The model names *Tadarida teniotis* in it with 0.99 and the serotine not at all. Its spectrum holds no call: a steady band between 13 and 18 kHz and no energy at 25 to 30 kHz, where a serotine calls. The trigger, which looks for energy above the recording's own floor, finds nothing (strongest window 15.9 dB). This is most likely no bat; it is not verified by ear. If so, the trigger kept the model from a false detection.
- **The 24th** is one window of the greater horseshoe bat XC1195934 at 15.4 dB; the recording itself triggers and is detected.
- **The grasshopper** XC1156336 triggers all 41 windows (strongest 46.9 dB) and no checkpoint names a species. The trigger alone will keep bush-cricket nights; the model rejects them.
- **The band edge.** From 17 kHz the trigger loses positive windows even at 10 dB, from 20 kHz it loses 24 at any threshold. An edge at 17 kHz, as WURB-2026 has it, would shut out the low-frequency end of the model's band (*Tadarida teniotis* calls at 10 to 14 kHz) and buy little against bush-crickets, which sing up to 40 kHz.

**The defaults stay: 16 dB from 9 kHz.** 12 dB would drop nothing here and would let most recordings of pure noise through (their median is 14.7 dB); 16 dB loses one horseshoe-bat window of a recording that is kept anyway. One season of station recordings decides more than 13 reference recordings can.

Two points of comparison, neither a rule for Silvasonic: WURB-2026 triggers on an FFT peak above 17 kHz and −50 dBFS and writes files of 5 s with 1 s of lead; AudioMoth applies an amplitude threshold or a Goertzel frequency trigger behind a band filter. Both thresholds are absolute levels; this trigger is relative to the recording's own noise floor, so it needs no calibration per microphone and gain, and a loud, steady background raises the floor with it.

- **A cap.** If bush-cricket nights exceed the archive's budget, the recorded levels and window counts of those nights say what a higher threshold or a share of active windows would have kept. That decision needs a season of numbers and is not taken here.
- **Level and band.** `activity_db` answers for another threshold only. A recording analysed with another band edge has a level for that band; the entry names the edge it was analysed with, so levels are compared within one band only.

### Revision: quiet room, 2026-12-06

**What happened.** The worker ran six minutes on the first station (b042f41) in a quiet room. Every window of every recording was active, and the model reported bats in nearly every recording. The 40 recordings of that evening (UltraMic 384 EVO) are the data of this revision; the results below come from the workstation with checkpoint r1 (`min_confidence` 0.5).

**Cause.** Electronics near the microphone, seen in the spectrograms and in the autocorrelation of each bin's power:

- Pulses of 2 to 6 ms at 36 to 40 kHz, repeated exactly 100 times a second, in two recordings 94 times.
- Weaker trains at 60, 120 and 240 Hz between 12 and 17 kHz and between 26 and 33 kHz, as displays emit.
- The plain floor, a quartile of the power, lies in the gaps between the pulses, so every pulse rose 20 to 25 dB above it. The model named the 37 kHz pulses *Pipistrellus kuhlii*.

Beside the electronics the room held real sound. Three recordings between 18:33 and 18:37 have clicks and typing between 10 and 20 kHz. Five of the ten later recordings have broadband clicks of 20 to 30 ms between 9 and 40 kHz, often in pairs, perhaps steps or a door; nobody listened to them.

**The rule now** ([`trigger.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/trigger.py), [service README](https://github.com/kyellsen/silvasonic/blob/main/services/bats/README.md#activity-trigger)):

- **Averaged floor.** The lower quartile of the bin's power averaged over 40 ms. A pulse train is as steady as a carrier at that scale. A bat calling up to about 15 times a second leaves more than a quarter of the blocks free.
- **Sustained excess.** A cell that stays above the plain floor for 16 ms counts against the plain floor. Without it, a horseshoe bat calling half of the time is its own averaged floor. No electronic pulse seen lasts that long.
- **Unchanged.** At least two cells per frame, two frames per window, the band from 9 kHz.
- **Threshold 23 dB**, from 16.

**Checked.** The old column is the plain floor at 16 dB, the new one the rule now at 23 dB.

| Data | Old | New |
| --- | --- | --- |
| Room, electronics only (27 recordings, 513 windows) | 509 windows active, in 27 recordings | 7 windows, in 1 recording. In that recording the 37 kHz train switches on and off. The others reach 17.9 to 20.9 dB |
| Room, clicks and typing (3 recordings, 57 windows) | 57 windows | 24 windows |
| Room, later evening (10 recordings, 190 windows) | 129 windows, in 10 recordings | 26 windows, in the 5 recordings with broadband clicks (33 to 41 dB) |
| Windows of the room in which r1 names a species, among those the trigger passes | 154, in 35 of 40 recordings | 17, in 4 recordings. 13 lie in the recording with typing (*Tadarida teniotis*, 10 to 20 kHz). 2 lie in the switching train (*P. kuhlii*, 23.5 and 24.7 dB). 1 lies on a click (*Hypsugo savii*), 1 near clicks (*P. kuhlii*, 24.2 dB) |
| References: positive windows dropped (55 windows, r1 at 0.5, sound 1804853 left out) | 1 | 2, both from the tail of the horseshoe bat XC1195934 (18.9 and 11.7 dB). Its recording still triggers. The weakest positive window elsewhere reaches 25.9 dB |
| Grasshopper XC1156336 (41 windows) | 41 active | 34 active |
| White noise, 50 recordings of 10 s | Median 14.7 dB (2000 recordings) | Strongest window median 10.2 dB, maximum 11.1 dB |
| Synthetic horseshoe bats, 81 kHz, calls of 30 to 60 ms half of the time, 20 dB above the noise | Active | All 19 windows active. With the averaged floor alone none |
| Synthetic passes of 5 to 6 ms calls through a whole recording, 20 dB above the noise, levels varying by ±6 dB | — | Up to 20 calls a second, every window active. At 30 a second, calls ending in a constant frequency like a pipistrelle's keep 13 of 19 windows: they raise the averaged floor themselves |

**Why 23 dB.** The strongest window of a recording with nothing but electronics reaches 20.9 dB. The weakest positive window of the references, apart from the horseshoe bat's tail, reaches 25.9 dB. 23 dB leaves about 2 dB to the first and 3 dB to the second. Requiring four frames per window instead of two kept the room as quiet at 22 dB, but it never let a single call through and needed a pair of calls 5 dB louder.

**What it costs.**

- **Sparse passes need to be louder.** Against the first rule at 16 dB, a pass of one to five short calls needs about 10 dB more to trigger (synthetic sweeps of 5 ms). Most of it is the threshold. The first rule stood 1.3 dB above the median of white noise, the rule now stands 13 dB above it. Real passes lost less: the weakest positive window of each reference recording fell by 0 to 4 dB.
- **Constant-frequency calls filling most of the time.** Synthetic calls at 81 kHz, 20 dB above the noise, stay active up to 70 % of the time. From 72 % on, the plain quartile finds no gaps, and their windows reach 12 to 16 dB. The first rule passed them at 16 dB on the edges of the calls, about 18 dB. The horseshoe recording XC1195934 calls densely for its first two seconds and is quiet for the rest, and it triggers. A dense train of short constant-frequency calls, 30 a second, keeps 13 of 19 windows (all under the first rule).
- **What the electronics leave sets the threshold.** Synthetic pulse trains fall to the level of noise (about 9 dB). The real ones in the room still reach 18 to 21 dB, perhaps because two trains beat against each other. A floor that removed that residue would allow a lower threshold. Nothing here says how much lower.
- **What passes the trigger and is no bat** is the model's to reject, as before: clicks, typing, a grasshopper. In the room r1 named *Tadarida teniotis* in typing at 10 to 20 kHz. That is a question of the model, not of the trigger.
- **Levels are not comparable.** An `activity_db` written by the first rule is on another scale than one written now. The entry names the rule it was computed with (`trigger_rule`).

### Revision: dense calling, 2026-12-06

**Why.** Rule 2, the averaged floor of the [first revision](#revision-quiet-room-2026-12-06), took as background whatever filled a bin, not only electronics. On synthetic audio at the levels of real recordings it lost every window of a crowd of bats calling 60 or 90 times a second, of a single bat calling regularly 20 to 45 times a second, and of constant-frequency calls filling 75 to 90 % of the time. Its claim that a bat calling up to about 15 times a second leaves the blocks free held; above that it did not. The rule may take as background only what is demonstrably the interferer: a steady tone or a pulse train.

**The rule now, rule 3** ([`trigger.py`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/trigger.py), [service README](https://github.com/kyellsen/silvasonic/blob/main/services/bats/README.md#activity-trigger)):

- **The averaged floor is bounded** to 8 dB above the plain floor, unless the bin's power repeats like a pulse train. A bin counts as periodic when the autocorrelation of its log power, clipped at the plain floor and less its 42 ms moving mean, has a peak of at least 0.5 at a lag of 4 to 20 ms (50 to 250 Hz). Only bins where the bound binds are checked.
- **The plain floor is bounded** to 12 dB above the bin's quietest 2 % of frames, its gaps. A constant-frequency call that fills nine tenths of the time otherwise is its own lower quartile.
- **Unchanged:** the sustained excess over the plain floor (16 ms), two cells per frame, two frames per window, the band from 9 kHz, the threshold of 23 dB.
- `trigger_rule` is 3.

**Where the bounds lie.**

| Ratio | Quiet room, 40 recordings | White noise | Crowd of bats, 60 to 90 calls a second |
| --- | --- | --- | --- |
| Averaged floor over plain floor | at most 7.3 dB | at most 4.9 dB | 15 to 45 dB |
| Plain floor over the gaps (quartile over 2 %) | at most 11.2 dB | up to 12.7 dB over 10 s in the narrowest bins | — |

In the room the averaged bound binds in no bin, so its 40 recordings come out window for window as under rule 2. On noise the gap bound lowers a floor by less than 1 dB.

**Checked.** Both rules at 23 dB; synthetic signals in noise of amplitude 0.0005, where the floors lie below the model's logarithm floor as in the room above 52 kHz, unless noted.

| Data | Rule 2 | Rule 3 |
| --- | --- | --- |
| Quiet room, 40 recordings | 7 of 513 electronics windows, 24 of 57 with typing, 26 of 190 later | The same windows |
| References: positive windows dropped (55) | 2 | The same 2, from the tail of XC1195934. Weakest other positive window 25.9 dB |
| Grasshopper XC1156336 (41 windows) | 34 active | 39 active |
| White noise of 0.01 and of 0.0005, 50 recordings of 10 s each | Strongest window median 10.2 and 3.4 dB, maximum 11.1 and 4.0 dB | The same |
| Crowd of bats: calls of 8 ms at random times, a sweep from 60 to 45 kHz ending in 3 ms at 45 kHz, levels ±6 dB, 30 to 90 a second, amplitude 0.003 to 0.3 | At 60 and 90 a second 0 to 18 of 19 windows | All 19 windows of every case |
| Crowd of 90 a second, amplitude 0.1, in noise of 0.01 | 0 of 19 | 19 of 19 (32.5 dB) |
| One bat calling regularly 20, 30 or 45 times a second | 0 of 19 | 19 of 19 (34 dB) |
| Constant-frequency calls at 81 kHz filling 75 to 90 % of 50 or 100 ms, amplitude 0.02 | 0 of 19 in most cases | 19 of 19 (32 to 35 dB) |
| Pulse trains of 50 to 240 Hz, pulses of 4 ms, amplitude 0.003 to 1, in noise of 0.0005 to 0.01 | No window | No window; strongest 16.1 dB. Shorter pulses near 240 Hz trigger: see the [review](#review-of-rule-3-2026-12-06) |
| Golden pipistrelle pass attenuated by 20, 22 and 25 dB | 2, 1 and 0 of 2 | The same |

**Where it stops.**

- **Constant-frequency calls** stay active up to 92 % of the time with a period of 50 ms (gaps of 4 ms) and up to 93 % with 100 ms (gaps of 7 ms). Shorter gaps are not resolved by frames 2 ms apart; at 95 % of 50 ms the call is its own floor.
- **Strictly regular calling of 50 to 250 a second** through a whole recording is a pulse train to the rule. With a jitter of ±20 %, 60 calls a second stay active. A bat calls that fast only in a feeding buzz, which lasts less than a second.
- **Above the logarithm floor**, in noise of 0.01, a call filling most of the time loses up to 12 dB to the gap bound: constant-frequency calls filling 90 % of 50 ms reach 20.1 dB at amplitude 0.1 and 29.6 dB at 0.3. In the room, bins between 15 and 52 kHz lie above that floor; horseshoe bats, the European bats that call like that, call at 80 to 115 kHz.

**The level is often an absolute one.** A floor below the model's logarithm floor (10⁻⁶ in power) is raised to it. There the level of a call is its power over 10⁻⁶, the same under all three rules, so the threshold of 23 dB costs 7 dB of sensitivity against the first rule at 16 dB. The golden pipistrelle pass, attenuated by 20 dB, triggers with 1.6 dB to spare. "Above the recording's own noise floor" holds for the bins above that floor only.

**The threshold stays 23 dB, provisional.** The numbers that set it are unchanged: the room's electronics reach 20.9 dB, 2.1 dB below it; the weakest positive window of the references 25.9 dB, 2.9 dB above. They come from 13 reference recordings and one quiet room, not from a station's nights outdoors. Until a station's recordings have measured it, no microphone opts into `sync.archive.release_silent`.

**Cost.** 9.4 ms per 10 s recording on the workstation (median of 10 room recordings), 10.3 ms for a crowd of 90 calls a second; rule 2 took 8.2 ms. The model takes 24 ms per window.

### Review of rule 3, 2026-12-06

An independent review confirmed that rule 3 is better than rule 2, its units, lags and cost, and found the cases below. Two of them changed the rule. `trigger_rule` stays 3: no station has written an entry under the rule as reviewed, and the real recordings come out the same, window for window.

**Changed.**

- **Pulse trains near 250 Hz.** The frames, 500 a second, sample such a train at their Nyquist rate. Where its period drifts against theirs, every frame holds part of a pulse for long stretches, as during a call, and the sustained excess over the plain floor counted those stretches. Trains of 230 to 270 Hz with pulses of 1 to 2 ms made every window active at a station's noise level (240 Hz, 2 ms: 19 of 19 windows, 29 dB); the tests had used 4 ms, nearly a steady tone at 240 Hz. Of 78 trains from 50 to 280 Hz with pulses of 1, 2 and 4 ms, 28 triggered. Now, in a bin that is a pulse train, the sustained excess is measured over the averaged floor too: the train is the background of a long cell as well. 372 trains from 200 to 300 Hz, pulses of 0.5 to 3 ms, amplitude 0.03 to 1, trigger no window; the strongest reaches 20.9 dB (230 Hz, 2 ms, full scale).
- **Digital silence.** Dropouts, zeros where the stream had no samples, are the quietest frames of a recording, and the gap bound took them for its gaps: 2.5 % of zeros in noise made every window active. Frames whose bins all hold less than 10⁻²⁰ in power are now no part of any floor. Noise at the least significant bit of 16 bits gives a frame 3·10⁻¹⁰ at least. Zeros of 0.5 to 5 %, at the start or in ten runs, in noise of 0.003 to 0.03, leave the strongest window at 9.9 to 10.2 dB, as without them.

**Kept as limits, now named and tested.**

- **Constant-frequency calls above the logarithm floor.** The gap bound of 12 dB costs a call filling four fifths of the time up to 12 dB: at ten times the noise's amplitude it reaches 22.8 dB (50 ms period) and 22.9 dB (100 ms) and is lost, at 1.5 times that 26.3 dB. The review found the test 0.08 dB from the threshold while its docstring said 3 dB; the tests now assert these levels and stay clear of the threshold. A gap bound of 8 dB would keep 4 dB more of such a call, but the side bins of a train near 230 Hz at full scale would then reach 24.9 dB, every window active.
- **Pulse trains slower than 50 Hz** trigger, as a bat calling at that rate does (10 to 45 Hz: every window, 44 to 54 dB; 48 Hz: none). Ultrasonic distance and motion sensors ping 10 to 40 times a second; the model has to reject them.
- **A pulse train through part of a recording** is activity where it runs. A 100 Hz train from 0 to 2 s of 10 s makes the windows that start before 2 s active; one through 8 s or more of the recording, in any place, is background. A device switching on or off within a segment makes that segment active.
- **A feeding buzz** lies in the range of rates the rule takes for a pulse train. Within a pass it raises no floor: a pass of search and approach calls with a buzz of 150 to 250 calls a second reads the same, window for window within 0.01 dB, as without it, and every window of the pass stays active. A buzz of half a second alone, at 30 dB above the noise or more, is activity in the windows it overlaps.

**Tests that hold the threshold.** A synthetic train modelled on the room's electronics reaches 21.5 dB, and a test turns red when the threshold falls by 2 dB; the golden pass attenuated by 20 dB turns another red when it rises by 2 dB. A fingerprint of six signals fails when the algorithm changes and `trigger_rule` does not. The bat model check's prototype carries the same trigger and is held to the worker's constants and levels.

**Unchanged.** The quiet room's 40 recordings, the references, white noise and the golden pass come out window for window as before (largest change 0.00 dB); the cost is about 10 ms per recording for both.

**What was written under earlier rules.** The worker claims pending recordings only, so an entry of rule 1 or 2 is not analysed again; its level and its detections stay as written, and the night query keeps one rule. The first station is cleared before it runs rule 3.

## Golden fixtures

The worker's tests hold a piece of a real recording and what the original code makes of it ([`services/bats/src/silvasonic/bats/golden/`](https://github.com/kyellsen/silvasonic/blob/main/services/bats/src/silvasonic/bats/golden/README.md), written by `make_golden.py`; the worker's self-test reads them at every start): the first 1.1 s of XC1195920 (*P. pipistrellus*, CC0), the segment of `data384.py`, the logits of checkpoint r1 in PyTorch. The expected values never come from the code under test, except the trigger levels, which the original does not have.

- **Every test run** compares the worker's front end with the original's segment (to 10⁻⁵) and the trigger levels with their recorded values.
- **With the model file** (`SILVASONIC_BATS_TEST_MODEL_DIR`) an integration test compares the worker's logits with PyTorch's (to 10⁻³) and runs the whole analysis of the excerpt: both windows active, one species, *P. pipistrellus*. Without the file it is skipped; the 83 MB file is not in the repository, so CI does not run it.

## Which microphones the worker analyses

The spectrogram is defined for 384 kHz; the worker does not resample. Of the profiles in `config/profiles/`, `ultramic_384_evo`, `pettersson_m500` and `audiomoth_usb` record at 384 kHz. `ultramic_192k` records at 192 kHz, which holds frequencies up to 96 kHz and not the model's band up to 150 kHz: its recordings are skipped with the reason `sample_rate_unsupported`, like those of every bird microphone.

## Rust kernel

None (ADR-0045). The spectrogram and the trigger are array operations NumPy runs natively; there is no loop in Python over samples or frames, and the model takes 90 % of a recording with activity. The second condition of the rule, a budget missed on the reference station, can only come from the Raspberry Pi measurement.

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

The check shows the second case: r1 names the Natterer's bat of iNaturalist sound 511173 a Daubenton's bat with 0.91. The ensemble names nothing (its best guess 0.43), which is one more argument for it once the Raspberry Pi can carry it.

- **The API serves each analyzer's model card:** name, version, SHA-256, licence, the label set, and the known gaps as a list of species. The worker already publishes the first four in its heartbeat.
- **The Bats page states it once, where the results are:** which species the model can report, and that no detection of a species is no finding of its absence. A species list or a statistic without that sentence invites the wrong conclusion.
- **Per detection:** the species name with the model's name beside it, not a bare species name.

## Reference recordings

Thirteen recordings with a free licence, chosen on 2026-12-05 and fetched through two catalogue entries, `XENOCANTO/BAT_REFERENCES` and `INATURALIST/BAT_REFERENCES`; `refs.json` lists them for `evaluate.py`. The species are the recordists' identifications, not verified by a second method.

| Species | Source | Licence |
| --- | --- | --- |
| *Pipistrellus pipistrellus* | xeno-canto XC1195920 (Philippe Grange) | CC0 |
| *P. pygmaeus* | iNaturalist sound 1635355 (Tom August) | CC0 |
| *P. nathusii* | iNaturalist sound 536286 (Tom August) | CC0 |
| *Nyctalus noctula* | iNaturalist sound 1457964 (Tom August) | CC0 |
| *Eptesicus serotinus* | iNaturalist sounds 1804852 and 1804853, one observation (Gilles San Martin) | CC BY 4.0 |
| *Plecotus auritus* | iNaturalist sound 1457952 (Tom August) | CC0 |
| *Barbastella barbastellus* | xeno-canto XC1197924 (Philippe Grange) | CC0 |
| *Rhinolophus ferrumequinum* | xeno-canto XC1195934 (Philippe Grange) | CC0 |
| *Myotis nattereri* (not in the model) | iNaturalist sound 511173 (Tom August) | CC0 |
| No bat: a grasshopper by day | xeno-canto XC1156336 (Gilles San Martin) | CC BY 4.0 |
| *Nyctalus leisleri*, 256 kHz | iNaturalist sound 1181344 (Somerset Bat Group) | CC BY 4.0 |
| *Myotis daubentonii*, 256 kHz | iNaturalist sound 1210428 (Somerset Bat Group) | CC BY 4.0 |

*Vespertilio murinus* has no candidate.

## Found on the way

- **Janitor and `skipped`.** The Janitor's Housekeeping mode deletes a recording when every entry in `analysis_state` is `done`. An entry `skipped` (every bird recording gets one from the bat worker) keeps a recording out of that mode until Defensive mode. And a recording BirdNET has finished counts as fully analysed before the bat worker has seen it. The condition should be: every enabled analyzer has an entry that is `done` or `skipped`.
- **Worker Pull reads the whole table.** No index covers "no entry of this analyzer", so the claim and the backlog count of each worker walk every recording when nothing is waiting. The bat worker runs its two extra statements every 30 s instead of every poll; a partial index per analyzer would make all of them cheap.
- **The API contract named the analyzer `batdetect`**; it is renamed on the Station API's branch (see above).
- **The Station API does not show the trigger's result.** Its `AnalysisState` has `state`, `reason` and the detection count. A recordings list that says "ultrasonic activity, no species named" needs `ultrasonic_activity` there.

## Not checked

- Nothing is measured on the Raspberry Pi; the worker's limits are estimates.
- No station recording outdoors: the threshold rests on references and one quiet room. In the room, every bin above about 52 kHz lies below the model's logarithm floor and the bins between 15 and 52 kHz above it; how a night outdoors sits is open.
- The species of the reference recordings are the recordists' identifications; sound 1804853 was not listened to.
- Thirteen recordings measure no accuracy.
