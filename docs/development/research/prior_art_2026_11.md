# Prior-Art Survey 2026-11: Ideas and Building Blocks for Silvasonic

> **Status:** Reference — a snapshot of external projects, standards and guidance as of 2026-11-25. Facts about other projects are AS-IS at that date and age quickly. Every recommendation for Silvasonic is a TO-BE proposal; it becomes a decision only in an ADR or a milestone document.

*Method: 11 parallel web researches on 2026-11-25 — see [Method and limits](#method-and-limits).*

## Summary

No open project already covers Silvasonic's core, that is, continuous lossless ultrasonic recording with independent capture monitoring, OTA with rollback and a complete Station API. So there is no drop-in building block for the core. Most is gained by **adopting conventions rather than frameworks** and taking code only from permissively licensed sources. The 15 most valuable points:

1. **Switch the BirdNET worker to BirdNET+ V3.0.1** (`v0.9`, before `v1.0`). Use the MIT package [`birdnet`](https://github.com/birdnet-team/birdnet) ≥1.6 for this (ONNX, no TensorFlow, Python 3.14, ARM64). The [models (Zenodo 3.0.1, 2026-11-19)](https://zenodo.org/records/24362980) are released under Apache-2.0 with an Acceptable Use Policy. On WABAD the average precision is 0.552 instead of 0.272. In return the model costs about 2–3× more compute time (Analyzer example on M1: 62 s instead of 22 s per hour of audio) and ~0.7 GB RAM on the Pi 5 (third-party figures from preview conversions). V2.4 stays only as an optional model marked NC.
2. **Store embeddings once, reclassify later** (`v0.9`, `v1.4`). [Perch 2.0](https://arxiv.org/html/2508.04665) has 12 M parameters and maps 32 kHz/5 s to 1536 dimensions, according to third parties in ~0.3–0.44 s per window on a Pi 5. The store is split the way [perch-hoplite](https://github.com/google-research/perch-hoplite/blob/main/perch_hoplite/db/README.md) does it: SQLite for IDs, offsets and annotations, vectors in a separate file per model.
3. **Extend the data model before the schema freeze** (`v0.9`). The chain deployments → recordings → detections follows [Camtrap DP](https://github.com/tdwg/camtrap-dp), which the community is now extending for bioacoustics ([Safer & Sounder](https://www.vlaanderen.be/inbo/en-GB/projects/safer-sounder-extending-camtrap-dp-for-the-exchange-of-bioacoustics-data-evinbo), Dec 2026 – Nov 2027). Columns such as `clock_source`, `clock_error_ms`, `sha256`, `speech_state`, `model_sha256` and `frequency_low_hz`/`frequency_high_hz` are added. **Scores rather than decisions** are stored, with Prediction ⟂ Annotation and ModelRun provenance as in [soundevent](https://mbsantiago.github.io/soundevent/data_schemas/).
4. **Time provenance per segment** (`v0.8.1`). As in [birdsong](https://github.com/dburman/birdsong): timestamps from the sample counter, explicit gap events and drift per microphone (one ran 140 ppm slow there). Plus sync source and offset, Unix UTC as the single source of truth, and file names with the date first and a `Z`, following [Open Ecoacoustics](https://github.com/ecoacoustics/metadata-standard/blob/master/filenames.md).
5. **Retention that holds under load** (`v0.8.1`). A full disk is BirdNET-Go's most common field failure ([#502](https://github.com/tphakala/birdnet-go/issues/502)). The remedies are throttled, batched deletion with a time budget ([policy_drain.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/policy_drain.go)) and a free-space guard that sacrifices the Recorder last. Silvasonic adds the rule "never delete what has not been uploaded yet".
6. **Never block capture** (`v0.8.1`, `v0.13`). Every consumer gets a bounded inbox; if it is too slow, frames are dropped and counted ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)). The liveness rule is "no data for N s". The restart backoff is reset after a period of healthy running ([#4080](https://github.com/tphakala/birdnet-go/issues/4080)).
7. **Quadlets with `Notify=healthy`, `HealthOnFailure=kill` and `Restart=always`** (`v0.13`). This is the precondition for the rollback in [`podman auto-update`](https://docs.podman.io/en/latest/markdown/podman-auto-update.1.html). Recorders are updated only under orchestration: one after another and at a segment boundary (`v0.14`). Every migration gets a DB backup, because Podman rolls back images, not state.
8. **Privacy as a fail-closed worker** (`v0.9`–`v1.0`). Use a dedicated speech model for it, i.e. a YAMNet class, [Silero VAD](https://github.com/snakers4/silero-vad) (MIT) or ecoVAD (CC BY-NC-SA). BirdNET's Human class is not enough ([Sage](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge)). Without a speech score there is no upload, no playback and no stream; the raw recording stays untouched.
9. **Validation as a feature of the data model** (`v0.9`–`v0.11`). The basis is the [DDA/ADEBAR 2 Merkblatt (guidance sheet, 2026-01-26)](https://adebar.dda-web.de/downloads/Merkblatt_autonome_Audioaufzeichnungen.pdf): confidence values are not comparable across species. Thresholds are stored per species, as [HLNUG](https://hlnug.de/fileadmin/dokumente/naturschutz/Vogelschutzwarte/Forschung/2023/Akustisches_Vogelmonitoring_2023_Layout.pdf) does, and samples are drawn per confidence bin, as [TABMON](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf) does. The review queue is keyboard-driven and offers "find similar" via embeddings.
10. **GUANO everywhere** (`v0.9`, `v1.3`). [guano-py](https://github.com/riggsd/guano-py) (MIT) writes GUANO into every WAV; in FLAC, GUANO keys go in as Vorbis comments. With a dedicated `Silvasonic|` namespace the files are immediately compatible with Kaleidoscope, SonoBat and the BTO Pipeline.
11. **Model-agnostic bat worker on ONNX** (`v1.3`). The default becomes [BSG-BATS](https://zenodo.org/records/15495676) (21 European species, 384 kHz, CC BY 4.0, [ONNX](https://huggingface.co/tphakala/BSG-BAT)); BatDetect2 ONNX (CC BY-NC) is available as an opt-in. An ultrasonic activity trigger runs as the first stage in the worker, never in the Recorder.
12. **Sound level worker** (`v1.2`, `v1.4`). [phonometry](https://github.com/jmrplens/phonometry) (MIT) provides LAeq/LCeq/LZeq, Ln percentiles and third-octave band Leq, [scikit-maad](https://github.com/scikit-maad/scikit-maad) (BSD-3) the soundscape indices. The calibration data belongs in the microphone profile. A drift monitor reports a loss of ~5 dB: according to Turgeon et al., −5 dBV already costs 25% of the detection area.
13. **Heartbeat to a dead man's switch** (`v0.8.1`, `v1.0`). The station sends push messages to self-hosted [Healthchecks](https://healthchecks.io/docs/configuring_checks/) or [Uptime Kuma](https://github.com/louislam/uptime-kuma); alerts go through ntfy or Apprise. The time of receipt at the server serves as an independent drift check.
14. **Exports that others can read** (`v1.4`). The Parquet tables carry the names of the Camtrap DP resources and the fields of the EBV-ready table from [TABMON](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf) (model version, deployment ID, file name, data licence per row). In addition there are Raven tables, BirdNET CSV and AOEF. Nothing is **ever posted automatically** to iNaturalist, eBird and similar platforms.
15. **The Web-Interface shows the everyday view first** (`v0.11`, `v1.1`). The dashboard shows "today at this station" as a species × hour grid in the style of [BirdNET-Go](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/features/dashboard/components/DailySummaryCard.svelte), plus a strip showing recording continuity and the time until storage is full. In wavesurfer, `sampleRate` must always be set explicitly: the default of 8 kHz cuts the spectrogram off at 4 kHz. For live audio, Ogg Opus does not work reliably on iOS, and Opus ends at 48 kHz.

## Closest comparables

| Project (link) | What it is | Stack | Licence → compatibility with Silvasonic | What it does better | Where Silvasonic is ahead |
|---|---|---|---|---|---|
| [BirdNET-Go](https://github.com/tphakala/birdnet-go) | 24/7 bird station in a single process | Go, Svelte 5 frontend, ONNX Runtime | CC BY-NC-SA 4.0 → **yellow**: adaptable with attribution, stays NC-SA | Retention under load, filters against false alarms, privacy gate, review workflow, model catalogue with SHA-256, health checks and support bundle, USB identity, time-zone discipline | Raw-data archive at native rate and bit depth (BirdNET-Go keeps only S16 clips), isolated Recorder (there, an ONNX crash hits the whole process), store & forward (there, MQTT drops out when the broker fails), planned roles, Parquet export |
| [BirdNET-Pi (Nachtzuster)](https://github.com/Nachtzuster/BirdNET-Pi) | Maintained fork of the archived bird station, Pi 3B+–5 | Bash, Python, PHP UI behind Caddy, SQLite, TFLite BirdNET 2.4, Perch v2 option | CC BY-NC-SA 4.0 → **yellow** | Analysis via inotify, neighbour privacy mask, species lists, purge with a protected list, Apprise, BirdWeather upload, HA add-on | Security (there: empty default password, web terminal, DB admin, FTP), updates (there, `git pull` without rollback), container isolation |
| [Vesper Recorder](https://github.com/HaroldMills/Vesper/blob/master/vesper/recorder/README.md) | Pi recorder with FLAC and S3 uploaders as sidecars; plus the Vesper archive (Django) for clip review | Python, systemd | MIT → **green** | According to the research notes, the only maintained open Pi recorder in this field with built-in store & forward; the archive is designed entirely around clip review | Microphone profiles, dual stream up to 384 kHz, analysis workers in the same stack; Vesper rarely publishes releases (v0.4.14 from 2023, commits 2025–2026) |
| [acoupi](https://github.com/acoupi/acoupi) | Framework for Pi recorders with on-device classification (BirdNET, BatDetect2) | Python, Celery | GPL-3.0 → **red**: learn only | Domain model (Deployment/Recording/ModelOutput/Detection/Message/Metric/Heartbeat), filters separated into condition and saving, field metrics (expected versus actual recordings, backlog) | Capture runs outside any broker, Recorder without DB. With acoupi, the backlog on a Pi 4B was 1.83%, and the BatDetect2 DB grew to 5.67 GB in 30 days |
| [Bugg](https://docs.bugg.xyz/audio) (buggd) | Pi-based recorder with 4G and solar; TABMON's hardware | Pi Linux daemon | CC BY-NC-SA 4.0 → **yellow** | Factory test, time chain UTC/NTP/RTC, offline provisioning via `config.json`, realistic power figures (1–2 W, peaks of 5 W) | Bugg never shipped OTA and uses a shared default password; Silvasonic plans updates with rollback (`v0.14`) and per-device credentials (`v0.12`) |
| [AudioMoth](https://www.openacousticdevices.info/audiomoth) | Low-power standalone recorder; usable on the Pi up to 384 kHz with the [USB microphone firmware](https://www.openacousticdevices.info/usb-microphone) | Microcontroller firmware, desktop apps | MIT → **green** | [GPS-Sync](https://www.openacousticdevices.info/gps-sync) and `actualRecordingStartTime`, triggered recordings, configuration via `SETTINGS.TXT`, chime setup via an acoustic tone | Analysis, upload and remote access on the station itself; AudioMoth is better suited as a microphone profile for Silvasonic |
| [WURB-2026](https://github.com/cloudedbats/wurb_2026) (CloudedBats) | Bat recorder for the Pi with its own web server and remote control | Python | MIT ("even for commercial purposes") → **green** | List of microphone configurations (USB IDs, name substrings), schedule based on solar events, remote control via LoRa, practical experience with ultrasound | Dual stream with analysis workers and store & forward (not described for WURB in the research notes) |
| [TABMON](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf) | European network of 108 Bugg sensors in NO, NL, FR and ES | BirdNET 2.4 + AvesEcho filter, Parquet, DuckDB, FastAPI | Paper CC BY, pipeline without a named licence → **red**: learn only | Validation by confidence bin in the "Listening Lab", EBV-ready detection tables, uptime dashboard, operating a fleet | Processing and raw data stay on the station (TABMON uploads compressed 44.1 kHz audio files to the cloud over 4G/5G), plus ultrasound |

## Roadmap mapping: what belongs in which milestone

Effort (S/M/L) and priority are estimates from the research notes, not measurements. "Green/yellow/red" follows the [Licensing](#licensing) section.

| Milestone | Idea or building block | Source | Licence | Effort | Priority |
|---|---|---|---|---|---|
| `v0.8.1` | Throttled retention, free-space guard, "never delete what has not been uploaded" | [policy_drain.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/policy_drain.go) | yellow (idea) | M | high |
| `v0.8.1` | Timestamps from the sample counter, gap events, drift per microphone, "clock unsynced" marker | [birdsong](https://github.com/dburman/birdsong), [AudioMoth GPS-Sync](https://www.openacousticdevices.info/gps-sync) | green | M | high |
| `v0.8.1` | USB identity `vendor:product:serial` from sysfs; query the actual ALSA rate; profile for the AudioMoth USB microphone | [usbsysfs.go](https://github.com/tphakala/birdnet-go/blob/main/internal/usbsysfs/usbsysfs.go), [AudioMoth USB](https://www.openacousticdevices.info/usb-microphone) | yellow (idea) / green | S | high |
| `v0.8.1` | Bounded inboxes with drop-and-count, liveness rule "no data for N s" | [ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md) | yellow (idea) | M | high |
| `v0.8.1` | Pi 5 basics: rechargeable RTC cell (`rtc_bbat_vchg`), `POWER_OFF_ON_HALT=1`, `PSU_MAX_CURRENT` | Research notes (edge fleet operations) | – | S | medium |
| `v0.9` | `deployments` table, columns for time quality, hash, speech and model | [Camtrap DP](https://github.com/tdwg/camtrap-dp) | open standard | M | high |
| `v0.9` | Store scores above a low floor; Prediction ⟂ Annotation, ModelRun | [soundevent](https://mbsantiago.github.io/soundevent/data_schemas/) | schema idea | M | high |
| `v0.9` | Rules for migration and DB repair as an ADR (idempotent, fail closed, backup before the fix) | [datastore AGENTS.md](https://github.com/tphakala/birdnet-go/blob/main/internal/datastore/AGENTS.md) | yellow (idea) | S | high |
| `v0.9` | Growth budget for SQLite (retention, VACUUM) | [acoupi](https://github.com/acoupi/acoupi) | red (learn only) | S | high |
| `v0.9` | GUANO and Vorbis comments, file names with the date first and `Z` | [guano-py](https://github.com/riggsd/guano-py), [filenames.md](https://github.com/ecoacoustics/metadata-standard/blob/master/filenames.md) | green | S | high |
| `v0.9` | BirdNET+ V3.0.1 via `birdnet` | [birdnet](https://github.com/birdnet-team/birdnet), [Zenodo](https://zenodo.org/records/24362980) | green (Apache-2.0 + AUP) | M | high |
| `v0.9` | Split of the embedding store, Perch 2.0 as a worker | [perch-hoplite](https://github.com/google-research/perch-hoplite/blob/main/perch_hoplite/db/README.md) | green (weights: check on Kaggle) | M | medium |
| `v0.9` | `speech_state` column and speech worker | [Silero VAD](https://github.com/snakers4/silero-vad), [Sage](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge) | green / yellow (ecoVAD) | M | high |
| `v0.10` | Router per domain, ETag on settings, invalid bearer ⇒ 401, SSE with reconnect | [api/v2 README](https://github.com/tphakala/birdnet-go/blob/main/internal/api/v2/README.md) | yellow (idea) | M | medium |
| `v0.10` | Apply threshold, range filter and species lists only at query time | Research notes (bird station software) on Chirpity and whoBIRD | idea | M | high |
| `v0.10` | Audio excerpts with an upper limit (≤180 s spectrogram, ≤300 s audio) | [baw-server](https://github.com/QutEcoacoustics/baw-server/blob/master/config/settings/default.yml) | idea | M | medium |
| `v0.11` | "Today" dashboard, continuity strip, time until storage is full, grid in ECharts | [DailySummaryCard.svelte](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/features/dashboard/components/DailySummaryCard.svelte) | yellow (adaptable) | M | high |
| `v0.11` | Review queue with keyboard and auto-advance; verdicts as separate records with the reviewer | [verification-grid.ts](https://github.com/ecoacoustics/web-components/blob/main/src/components/verification-grid/verification-grid.ts) | green (MIT) | M | high |
| `v0.11` | wavesurfer: set `sampleRate` explicitly; check v8 against the 7.x from ADR-0021 | [8.0.0 notes](https://newreleases.io/project/github/katspaugh/wavesurfer.js/release/8.0.0) | green (BSD-3) | S | high |
| `v0.11` | Species images with author, licence and source; allow list via an ADR | [avicommons.go](https://github.com/tphakala/birdnet-go/blob/main/internal/imageprovider/avicommons.go) | mixed | M | medium |
| `v0.12` | Tagged Tailscale auth key; Caddy with a certificate from tailscaled for `*.ts.net` | [Tailscale: Caddy](https://tailscale.com/kb/1190/caddy-certificates) | – | S | high |
| `v0.13` | `Notify=healthy`, `HealthOnFailure=kill`, `Restart=always`; backoff with reset | [podman-systemd.unit](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html), [#4080](https://github.com/tphakala/birdnet-go/issues/4080) | – | S | high |
| `v0.13` | Rootless audio: `UserNS=keep-id`, `GroupAdd=keep-groups` | [Podman/README.md](https://github.com/tphakala/birdnet-go/blob/main/Podman/README.md) | yellow (idea) | S | high |
| `v0.13` | Layered watchdogs: bootloader, systemd `RuntimeWatchdogSec≈10s`, Recorder `WatchdogSec` only on proven audio progress | Research notes (edge fleet operations) | – | M | high |
| `v0.14` | Update orchestration: dry run, Recorders one at a time at the segment boundary, backup and migration | [podman-auto-update](https://docs.podman.io/en/latest/markdown/podman-auto-update.1.html) | – | M | high |
| `v0.14` | Release manifest with checksums and channels; model catalogue with SHA-256 and licence per model | [release-manifest.md](https://github.com/tphakala/birdnet-go/blob/main/docs/release-manifest.md), [model_catalog.go](https://github.com/tphakala/birdnet-go/blob/main/internal/classifier/model_catalog.go) | yellow (idea) | M | medium |
| `v0.14` | `rpi-image-gen` in CI plus cloud-init with a Tailscale key and a first Ansible run | Research notes (edge fleet operations) | – | M | medium |
| `v1.0` | DDA Merkblatt as the basis; legal review based on Lunk, Tolkmitt & Engler (2025) | [DDA](https://adebar.dda-web.de/downloads/Merkblatt_autonome_Audioaufzeichnungen.pdf) | – | S | high |
| `v1.0` | Self-test for microphone (no variance), RTC and storage; status visible with the enclosure closed | [Bugg troubleshooting](https://docs.bugg.xyz/troubleshooting) | yellow (idea) | M | high |
| `v1.0` | Offline provisioning via removable media; low-battery logic on an MCU (Witty Pi 5, BSD-3) | Research notes (acoustic recorders and frameworks; edge fleet operations) | green | M | medium |
| `v1.0` | Decide the disk layout (room for A/B slots and a data partition) | Research notes (edge fleet operations) on RAUC + tryboot and Mender | – | M | medium |
| `v1.1` | HLS (hls.js) or WebRTC via MediaMTX alongside Ogg; stream off by default; bats made audible via heterodyne or time expansion on the station | [hls-config.ts](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/components/ui/hls-config.ts), [WebKit 183852](https://bugs.webkit.org/show_bug.cgi?id=183852) | green (Apache-2.0/MIT) | M | medium |
| `v1.2` | Weather from the DWD (German Meteorological Service) via Bright Sky or wetterdienst | [brightsky](https://github.com/jdemaeyer/brightsky) | green (MIT; data CC BY 4.0) | S | medium |
| `v1.2` | Calibrated sound level worker, soundscape indices, drift monitor | [phonometry](https://github.com/jmrplens/phonometry), [scikit-maad](https://github.com/scikit-maad/scikit-maad) | green | M | high |
| `v1.3` | ONNX worker: BSG-BATS as the default, BatDetect2 as an opt-in marked NC; activity trigger; fallbacks to genus and call group | [BSG-BATS](https://zenodo.org/records/15495676), [BatDetect2 LICENSE](https://github.com/macaodha/batdetect2/blob/main/LICENSE.md) | green / yellow | M | high |
| `v1.3` | BatDetect2 2.0 beta needs Python <3.14: a separate 3.13 image or ONNX | [BatDetect2 LICENSE](https://github.com/macaodha/batdetect2/blob/main/LICENSE.md) | yellow | S | high |
| `v1.4` | Parquet following the Camtrap DP resources and TABMON fields; export as Raven, BirdNET CSV and AOEF | [TABMON](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf) | – | M | high |
| `v1.4` | GBIF via DwC-A/IPT and Zenodo, only for verified or aggregated data | Research notes (data standards and platforms) | – | L | low |
| `v1.5` | Dedicated LTE watchdog with escalation (reconnect, then power-cycle the modem); rclone with `--bwlimit` schedules plus `--max-transfer` and `--cutoff-mode=soft` | Research notes (edge fleet operations) | – | M | high |
| `v1.5` | LoRaWAN, Meshtastic or Iridium only for heartbeats and summaries; Starlink Mini only duty-cycled (15–40 W) | Research notes (edge fleet operations) | – | L | low |
| After v1.5 / ideas | Insects, amphibians and mammals via the non-bird labels of BirdNET+ V3, only after evaluation with ECOSoundSet | Research notes (multi-taxa, sound levels and arrays) | green | M | low |
| After v1.5 / ideas | Localization (≥4 synchronized receivers ~50 m apart) externally with OpenSoundscape (MIT, Python <3.14) | Research notes (multi-taxa, sound levels and arrays) | green | L | low |
| After v1.5 / ideas | MQTT and webhook events for Home Assistant; optional BirdWeather uplink (terms of service unclear) | [BirdWeather API](https://app.birdweather.com/api/v1) | – | M | medium |
| After v1.5 / ideas | Fine-tune for DACH bats (*Myotis myotis*, *M. emarginatus*, *M. dasycneme* are missing from both models) with permissively licensed data | Research notes (bats) | – | L | low |
| After v1.5 / ideas | Contacts: Jan O. Engler (AviCon), DDA/ADEBAR 2, MfN Tierstimmenarchiv (Animal Sound Archive), NMZB (National Monitoring Centre for Biodiversity) funding call, TABMON/NINA | [NMZB](https://www.monitoringzentrum.de/sites/default/files/2025-08/20250814-F%C3%B6rderleitlinien-NMZB-Final.pdf) | – | S | medium |

## Licensing

**Starting point.** Since 2026-02-16, Silvasonic has been licensed under **CC BY-NC-SA 4.0** according to `LICENCE`. The file lists BirdNET-Pi and the BirdNET models (each CC BY-NC-SA 4.0) as well as BatDetect2 (CC BY-NC 4.0 since the correction of 2026-12-02, see below) as incorporated components. The research notes read compatibility as follows; this is not legal advice:

- **Permissive** (MIT, BSD, Apache-2.0, ISC, CC0, CC BY 4.0): can be incorporated with attribution and a notice.
- **CC BY-NC-SA 4.0**: adaptable with attribution; the result stays NC-SA.
- **CC BY-NC 4.0**: usable, but keeps Silvasonic non-commercial.
- **CC BY-SA 4.0**: cannot be relicensed into a BY-NC-SA work.
- **GPL/AGPL**: no code reuse; at most as an unmodified separate program.
- **LGPL**: only as a dynamically linked library.
- **No licence file**: learn only.

Model licences also carry over to deployments ([acoupi docs](https://acoupi.github.io/acoupi/)).

**Traffic light for the most important building blocks**

- 🟢 **Green (permissive):**
  - Models and inference: `birdnet` and BirdNET-Analyzer (MIT) with the BirdNET+ V3.0.1 models (Apache-2.0 + AUP); Perch and perch-hoplite (Apache-2.0; the licence of the Perch 2.0 weights is documented only by community model cards); BSG-BATS (CC BY 4.0, including the ONNX conversion); `birda`/`birdnet-onnx` (MIT, but take care with the models they load); Silero VAD (MIT).
  - Audio and metadata: guano-py, phonometry, Vesper/Vesper Recorder, AudioMoth firmware and apps, WURB-2026 (all MIT); scikit-maad (BSD-3).
  - Frontend: wavesurfer.js (BSD-3); ECharts and hls.js (Apache-2.0); MediaMTX and the QUT web components (MIT).
  - Other: Apprise (BSD-2); Bright Sky and wetterdienst (MIT, DWD data CC BY 4.0); OpenSoundscape (MIT).
- 🟡 **Yellow (NC/NC-SA):**
  - CC BY-NC-SA 4.0: BirdNET-Go, BirdNET-Pi, Chirpity, buggd and ecoVAD, all adaptable with attribution (note them in `LICENCE`); BirdNET V2.4 and older.
  - CC BY-NC 4.0 or NC: BatDetect2 (code and model, according to the research), Nighthawk, BattyBirdNET.
  - 66.5% of the Avicommons images (CC BY-NC); Open-Meteo's free API (non-commercial only).
- 🔴 **Red (GPL/AGPL/no licence):**
  - GPL-3.0: acoupi and `acoupi_birdnet`, Whombat, whoBIRD, Koogu, ANIMAL-SPOT, Nature40 BatRack/pimod, CamillaDSP, sonogram.
  - Other GPL and AGPL projects: Tadarida-C, DNMS and NoiseCapture, Solo (GPL-2.0), orcanode and audioMotion (AGPL), openBalena (AGPL), the Netdata agent (GPL, dashboard proprietary).
  - CC BY-SA: BirdNET preview weights from 2025 and conversions derived from them.
  - No licence: BirdCAGE, Zwitscherkasten, Bird@Edge, TABMON pipeline.

**BatDetect2 line in `LICENCE`.** `LICENCE` listed BatDetect2 as "CC BY 4.0". The research, however, found code and model under **CC BY-NC 4.0** ([LICENSE.md](https://github.com/macaodha/batdetect2/blob/main/LICENSE.md)); the GitHub API reports `NOASSERTION`. As long as Silvasonic stays NC, the use is compatible; only the entry was wrong. The line was corrected to CC BY-NC 4.0 on 2026-12-02.

**Creative Commons itself advises against** using CC licences for software ([CC FAQ](https://creativecommons.org/faq/#can-i-apply-a-creative-commons-license-to-software)).

**Decision point: licence review in `v1.0`.** This is a decision for the maintainer, not a recommendation of this report:

- **Stay with CC BY-NC-SA 4.0:** Code from BirdNET-Go, BirdNET-Pi, Chirpity, buggd and ecoVAD stays adaptable. NC models such as BirdNET 2.4 and BatDetect2 may still be shipped. Commercial use stays excluded, GPL code stays off-limits, and CC's advice on software still applies.
- **Switch to a software licence** (permissive or GPL): Depending on the choice, this opens up the GPL or the permissive ecosystem and allows commercial use. It ends the reuse of NC-SA code; NC models would then only be possible as an optional download that users fetch themselves. The model core would already be permissive today: BirdNET+ V3, BSG-BATS and Perch.
- **Independently of this:** a licence for the station data (the research notes propose CC BY 4.0, `v0.9`) and the open question of which licence applies to the output data of NC models.

## Contents

1. [Bird stations and the BirdNET ecosystem](#1-bird-stations-and-the-birdnet-ecosystem)
2. [Bats, recorder hardware and extensions](#2-bats-recorder-hardware-and-extensions)
3. [Software building blocks: Python ML, Rust and the web interface](#3-software-building-blocks-python-ml-rust-and-the-web-interface)
4. [Data, operations and the German and European context](#4-data-operations-and-the-german-and-european-context)
5. [Catalogue of all projects](#5-catalogue-of-all-projects)
6. [Pitfalls, open questions and own measurements](#6-pitfalls-open-questions-and-own-measurements)


## 1. Bird stations and the BirdNET ecosystem

No field lies as close to Silvasonic as the BirdNET stations: Raspberry Pi, USB microphone, round-the-clock operation, detections in a web interface. This chapter dissects the market leader BirdNET-Go, places BirdNET-Pi and related stations in context, assesses the models and packages for the BirdNET worker, and touches on nocmig tools, station networks, accelerators and the privacy of human speech.

**Licence framework.** Silvasonic has been licensed under CC BY-NC-SA 4.0 since 2026-02-16 and already names BirdNET-Pi and the BirdNET models as incorporated components. Several research reports still assumed "no licence" and therefore advised against any code reuse; this is reassessed here. A general reading, not legal advice:

- CC BY-NC-SA 4.0 (BirdNET-Go, BirdNET-Pi, Chirpity, BattyBirdNET): adaptation with attribution is possible; the result remains NC-SA.
- Permissive (MIT, BSD, Apache-2.0, CC BY 4.0): inclusion with an attribution notice or NOTICE.
- CC BY-SA 4.0 (BirdNET V3.0 previews): cannot be incorporated into a BY-NC-SA work.
- GPL (whoBIRD, acoupi): no code reuse, at most as an unmodified separate program. No licence (BirdCAGE, Zwitscherkasten): learn only.

**In brief.**

- BirdNET-Go is the best map of the problems of a 24/7 Pi station. Its patterns are worth more than its Go code.
- For the BirdNET worker, the official package `birdnet` (MIT) and BirdNET+ V3.0.1 (Apache-2.0) are the strongest candidates; V2.4 remains licence-compatible and is faster.
- Silvasonic is structurally ahead with its continuous raw data archive and its process isolation. It has to catch up on retention under load, the filter catalogue, the review workflow and field diagnostics.

### 1.1 BirdNET-Go in detail

**Fact sheet**

- **What:** a complete bird and bat station as a single static Go binary, with the Svelte interface and the BirdNET v2.4 model embedded ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)).
- **Stack:** Go (about 25.5 MB of code), TypeScript and Svelte 5; SQLite or MySQL/MariaDB via GORM; malgo/miniaudio for sound cards, FFmpeg for network streams ([repo API](https://api.github.com/repos/tphakala/birdnet-go)).
- **Licence:** CC BY-NC-SA 4.0 ([README](https://github.com/tphakala/birdnet-go/blob/main/README.md)); GitHub detects `NOASSERTION`. Same licence as Silvasonic, so it can be adapted with attribution. Exceptions are embedded third-party parts under their own licences: a SoX-derived spectrogram palette (LGPL-2.1+), the eBird/Clements taxonomy (non-commercial only), Eclipse Paho (EPL-2.0), the MySQL driver (MPL-2.0) ([LICENSES.md](https://github.com/tphakala/birdnet-go/blob/main/LICENSES.md)). In practice this means porting Go → Python; at most Svelte components, translation strings and Quadlet files could be adapted directly. Every NC-SA adoption ties Silvasonic more firmly to NC-SA (own conclusion).
- **Pi suitability:** about 400 MB baseline; on the Pi 5, 2 GB is enough, 4 GB is recommended for multiple models; a 64-bit OS is required, Pi 3 and Zero are no longer supported ([hardware.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/hardware.md)).
- **Maintenance:** 2,478 stars, release 20261122, last push 2026-11-25; 6,312 commits by the main author, heavily AI-assisted (AGENTS.md, `.claude/` in the repo) – in effect a one-person project ([repo API](https://api.github.com/repos/tphakala/birdnet-go)).
- **Stance:** "Defaults favour a working setup over tuning knobs" ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)). It stores only detection clips, no continuous recording – the fundamental difference from Silvasonic.
- **Recommendation:** **Learn**; selective adaptation is possible under the licence.

#### Audio pipeline and decoupling

- **Bit depth:** S24/S32/F32 are reduced to 16 bit at capture ([detection-pipeline.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/detection-pipeline.md)). That is enough for a detector, but not for a research archive.
- **Router:** Every consumer gets a bounded inbox (a channel with capacity 64); "a slow consumer drops frames rather than stalling capture", and losses are counted and reported ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)).
- **Windows:** a ring buffer per source and model; a monitor checks every 100 ms. Windows of 3 s (BirdNET v2.4), 5 s (BirdNET+ v3.0, Perch) and 1.02 s (BSG-BAT); sample rates of 48, 32 and 384 kHz respectively. On overlap, ARCHITECTURE.md ("default none") and [config.yaml](https://github.com/tphakala/birdnet-go/blob/main/internal/conf/config.yaml) (`overlap: 1.5`) contradict each other.
- **Clips:** A 120 s pre-roll ring is used only for cutting clips. Encoding is done natively in Go (WAV, FLAC, AAC, Opus, MP3), ultrasound losslessly at full rate.
- **Keeping up:** A keep-up assessor measures lost bytes in one-minute windows with hysteresis ([keepup.go](https://github.com/tphakala/birdnet-go/blob/main/internal/analysis/keepup.go)). A cadence planner derives the step size from measured inference latencies and keeps a quarter of the compute time free for capture, spectrograms and the UI ([cadence_plan.go](https://github.com/tphakala/birdnet-go/blob/main/internal/analysis/cadence_plan.go)).
- **Liveness:** A watchdog restarts silent sources; health is tracked per stream (RTSP: `healthydatathreshold: 60` s, checked every 30 s). On Linux, the spectrogram thread runs with its own `nice` value ([priority_linux.go](https://github.com/tphakala/birdnet-go/blob/main/internal/spectrogram/priority_linux.go)).
- **Levels:** 1/3-octave levels in uncalibrated dBFS (min/max/mean per interval), off by default. Prometheus series carry the source ID instead of the display name, "because the metrics listener has no authentication" ([processor.go](https://github.com/tphakala/birdnet-go/blob/main/internal/audiocore/soundlevel/processor.go)).
- **Bats:** The "slow-down trick" feeds 256 kHz audio as 48 kHz into BirdNET embeddings with a regional head (BattyBirdNET). BSG-BAT works natively at 384 kHz. A cheap ultrasonic post-filter discards broadband interference such as rain and clicks ([detection-pipeline.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/detection-pipeline.md)).
- **Live listening:** HLS with tokenized playlists, 128 kbps, 2 s segments – no Icecast.

Silvasonic does not need the pre-roll ring: clips can be cut from the stored 48 kHz segments, which BirdNET-Go cannot do for lack of an archive.

#### Detection quality and filters

- **Defaults:** threshold 0.7, sensitivity 1.0; alternative predictions from 0.1 upwards are stored ([config.yaml](https://github.com/tphakala/birdnet-go/blob/main/internal/conf/config.yaml)).
- **Dynamic threshold:** on by default; trigger 0.90, minimum 0.20, validity 24 h. Three levels lower the base threshold by 25/50/75%. The state applies per species (not per model), is persisted and learns only from confirmed detections ([dynamic_threshold.go](https://github.com/tphakala/birdnet-go/blob/main/internal/analysis/processor/dynamic_threshold.go)).
- **Deep Detection:** repeated confirmation within a pending window (default 12 s), filter levels 0–5. Hits from all models are summed, and per-model contributions are stored, including zero-hit rows ([false_positive_filter.go](https://github.com/tphakala/birdnet-go/blob/main/internal/analysis/processor/false_positive_filter.go)). An optional consensus filter requires several models.
- **Range filter:** BirdNET geomodel (threshold 0.01, recomputed daily). Without coordinates, according to the [FAQ](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/faq.md), everything counts as "very rare" and out-of-range species slip through.
- **Discard filters:** speech (privacy), dog barking, nocturnal taxa during the day (default `Strigiformes`).
- **No EQ before the model:** The FAQ advises against aggressive EQ – only a 50/60 Hz notch or a gentle high-pass below about 200 Hz is said to be safe. Important for Silvasonic's microphone profiles.
- **Review:** `correct`/`false_positive`, a lock against modification and deletion, comments, `OriginalLabelID` on the first species change ([detection_review.go](https://github.com/tphakala/birdnet-go/blob/main/internal/datastore/v2/entities/detection_review.go), [detection.go](https://github.com/tphakala/birdnet-go/blob/main/internal/datastore/v2/entities/detection.go)). Whether reviews feed into learning is an open question ([#1155](https://github.com/tphakala/birdnet-go/issues/1155)).
- **Model gallery:** downloads from Hugging Face with SHA-256 verification and a mirror; licence documents that must be accepted before installation; int8 ARM variants (Perch v2: 409 → 131 MB, BirdNET v2.4: 54 → 38.7 MB) ([model_catalog.go](https://github.com/tphakala/birdnet-go/blob/main/internal/classifier/model_catalog.go)).
- **Throughput** (project's own figure, BirdNET 2.4): Pi 4B about 6, Pi 5 about 11 inferences/s ([FAQ](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/faq.md)).

BirdNET-Go discards at ingest because it has no raw data archive. Silvasonic should instead keep the evidence and apply filters as a view.

#### Data, retention and migrations

- **Schema and migration:** A normalized v2 schema replaces a flat legacy table `notes` – via a user-triggered state machine ("initializing, dual write, migrating, validating, cutover, completed") and with knock-on bugs ([#4989](https://github.com/tphakala/birdnet-go/issues/4989)). This gave rise to hard rules ([datastore/AGENTS.md](https://github.com/tphakala/birdnet-go/blob/main/internal/datastore/AGENTS.md)): repair where safe; fail closed; idempotent; one visible log line with row counts; delete only regenerable tables; a backup before every `--fix` of the "Database Doctor".
- **Time model:** `DetectedAt` as Unix time is the single source of truth, start and end in ms. Legacy burden: file names with a "Z" suffix in local time ([policy_age.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/policy_age.go)).
- **Retention:** default `usage` with 80%, 30 days, at least 10 clips per species. Deletion takes the oldest first, then the most frequent species, then the lowest confidence; locked clips are kept ([policy_usage.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/policy_usage.go)). Deletion is paced, with a time budget and pauses for the file system journal ([policy_drain.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/policy_drain.go)). The DB↔file reconciliation only corrects references and "never deletes files" ([clip_reconcile.go](https://github.com/tphakala/birdnet-go/blob/main/internal/diskmanager/clip_reconcile.go)).
- **Backup:** `.tar.gz` with a DB dump, `metadata.json` and a sanitized configuration, optionally AES-256-GCM; five targets of its own, from local to Google Drive ([backup/README.md](https://github.com/tphakala/birdnet-go/blob/main/internal/backup/README.md)). A boot journal even survives the loss of the database.
- **Export:** only analytics CSVs and a BirdNET-Pi import, no scientific bulk export.

#### API and user interface

- **API v2:** one Echo instance; one Go subpackage per domain on top of a shared core. Imports run in one direction only, and a test enforces this; v1 has been removed ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)).
- **Settings:** `ETag` on `GET`/`PUT`/`PATCH /settings` for optimistic concurrency ([API README](https://github.com/tphakala/birdnet-go/blob/main/internal/api/v2/README.md)).
- **Authentication:** deliberately binary, "There are no roles". API keys are declared but not implemented; an invalid bearer token yields 401 immediately, without falling back to the session. Many read accesses are public, with source names anonymized; a "Private mode" locks the whole API.
- **Real time:** SSE for all live data, with auto-reconnect; WebSocket only for the optional browser terminal.
- **Frontend:** a Svelte 5 SPA ("not SvelteKit") with Tailwind v4, Vite, Vitest, Playwright; desktop and tablet only ([package.json](https://github.com/tphakala/birdnet-go/blob/main/frontend/package.json)). 16 UI languages including German, as ICU JSON ([messages](https://github.com/tphakala/birdnet-go/tree/main/frontend/static/messages)); species names come from the backend as a separate dictionary per language.
- **Research-oriented analyses:** species accumulation, phenology, seasonal heatmap, acoustic succession, year-on-year comparison, confidence distribution per species. Plus helpers such as an EQ preview, a stream test and time-expanded bat clips.

Silvasonic's committed ADR-0021 relies on Tailwind, DaisyUI 5.x, ECharts and wavesurfer.js 7.x (v8 exists). BirdNET-Go components would therefore have to be rebuilt anyway; what can be taken over is mainly the views, as ideas.

#### Integrations and operations

- **Action layer:** DB save, MQTT and SSE run as a single unit. A retry happens only as long as nothing has demonstrably been stored – "A failure whose commit outcome is unknown is not retried"; never two attempts at the same time ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)).
- **Forwarding weaknesses:** MQTT discards messages while the broker is absent ([mqtt/README.md](https://github.com/tphakala/birdnet-go/blob/main/internal/mqtt/README.md)). BirdWeather tries three times, normalizes FLAC to EBU R128 and fuzzes the location by 500 m ([birdweather/README.md](https://github.com/tphakala/birdnet-go/blob/main/internal/birdweather/README.md)).
- **Notifications and weather:** shoutrrr (MIT) with rate limits and circuit breakers; alert rules for CPU, RAM and disks as well. Weather from Yr.no by default, without a key; linking it to detections is prone to time zone errors ([#3827](https://github.com/tphakala/birdnet-go/issues/3827), [#5180](https://github.com/tphakala/birdnet-go/issues/5180)).
- **Diagnostics:** a health check catalogue ([health/checks](https://github.com/tphakala/birdnet-go/tree/main/internal/health/checks)), an inference snapshot, a support bundle. Sentry only after opt-in and with scrubbing ([telemetry-privacy.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/telemetry-privacy.md)).
- **Updates:** `install.sh` starts the Docker image under systemd. An update pulls the image and restarts, with a config backup and version history for rollback ([install.sh](https://github.com/tphakala/birdnet-go/blob/main/install.sh)). There is no in-app updater, only a CI manifest with checksums and stable/nightly/beta channels ([release-manifest.md](https://github.com/tphakala/birdnet-go/blob/main/docs/release-manifest.md)).
- **Shutdown:** a 9 s budget, network layer first, database (WAL checkpoint) last.
- **Resources:** Memory is dominated by model weights; an arena cap and `GOMEMLIMIT` barely help ([mempolicy.go](https://github.com/tphakala/birdnet-go/blob/main/internal/mempolicy/mempolicy.go)). The only acceleration is OpenVINO on Intel; Coral is not supported ([accelerator.go](https://github.com/tphakala/birdnet-go/blob/main/internal/hwprofile/accelerator.go), [guide.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/guide.md)).

**Podman/Quadlet recipe** – directly relevant to v0.13 ([Podman/README.md](https://github.com/tphakala/birdnet-go/blob/main/Podman/README.md)):

| Aspect | BirdNET-Go solution |
|---|---|
| Units | `birdnet-go.container`, `birdnet-go-autotls.container`, `birdnet-go.network`; `podman-install.sh` for Debian 13+ and Ubuntu 25.04+ |
| Rootless audio | `/dev/snd` appears as `nobody:nogroup`; recording needs `--userns=keep-id --group-add keep-groups`, and the host user must be in `audio` |
| Runtime | `keep-groups` "requires the `crun` OCI runtime"; runc ignores the annotation |
| Pitfalls | a `gosu` privilege drop removes the `audio` group; after switching to keep-id, existing volumes need `podman unshare chown -R 0:0` |
| mDNS | Avahi mount via an `ExecStartPre` symlink for `.local` |

Silvasonic's ADR-0007 (root in the container, no `USER`) should be checked against this recipe. The main open question is whether `keep-id` fits the root-in-container model – not verified.

#### Field lessons from issues

The recurring failures are full disks, time zones, USB numbering, inference runtime errors and full queues – not audio xruns. A search for "xrun" found nothing, though that may be down to the search wording.

| Problem | Evidence | Lesson for Silvasonic |
|---|---|---|
| Retention does not keep up | [#502](https://github.com/tphakala/birdnet-go/issues/502): disk at 97.5%, cleanup deleted only 1000 clips per run | delete continuously at a paced rate, with a time budget; a run report with `stop_reason` |
| A full disk brings everything to a halt | [#2844](https://github.com/tphakala/birdnet-go/issues/2844), [#2204](https://github.com/tphakala/birdnet-go/issues/2204): cascading failures, no upfront check | a free-space guard with a fixed shedding order; the Recorder last |
| Queue full | [#4704](https://github.com/tphakala/birdnet-go/issues/4704): 1848 drops in 15 min | measure and report the backlog |
| Runtime errors | [#4626](https://github.com/tphakala/birdnet-go/issues/4626): ORT memory growth ~2 GB/h; [#4667](https://github.com/tphakala/birdnet-go/issues/4667): SIGABRT on Pi 3B+ | pin and test the runtime version; Silvasonic's separate worker contains this structurally |
| Time zone | [#3950](https://github.com/tphakala/birdnet-go/issues/3950): an update silently sets TZ to UTC | UTC everywhere, an explicit station TZ, DST tests (cf. [wallclock](https://github.com/tphakala/birdnet-go/blob/main/internal/wallclock/doc.go)) |
| USB numbering | [FAQ](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/faq.md), [usbsysfs.go](https://github.com/tphakala/birdnet-go/blob/main/internal/usbsysfs/usbsysfs.go) | identity via bus path or `vendor:product:serial` |
| Backoff without reset | [#4080](https://github.com/tphakala/birdnet-go/issues/4080): about 5× more downtime than the fault itself | reset the backoff after a healthy run |
| Config corruption | [#2679](https://github.com/tphakala/birdnet-go/issues/2679): switching sources in the UI destroys the config | validate and test the settings write path |

Database start-up errors are typed; their text "is built from constants only", so that no user names or addresses end up in logs ([dbfailure.go](https://github.com/tphakala/birdnet-go/blob/main/internal/datastore/dbfailure/dbfailure.go)).

**For Silvasonic:**

- **Processor, v0.8.1:** paced retention with a time budget, run reports, locks and reference-only reconciliation; a free-space guard with a shedding order (analysis → clips/spectrograms → uploaded data → only then the Recorder). This is more urgent than for BirdNET-Go, because continuous recording fills disks faster.
- **Recorder, v0.8.1/v0.13:** Every fan-out in the Recorder (raw, 48 kHz, later Icecast) follows "never block, count losses". Liveness via "no data for N s", restart backoff with reset.
- **Controller, v0.8.1:** stable USB identity from sysfs for matching microphone profiles.
- **BirdNET worker:** keep-up with hysteresis, cadence from measured latency with a compute-time cap, as a complement to ADR-0020.
- **v0.9 schema:** window scores above a low floor, events with model contributions, an `unlikely` flag, review/lock/comment/original label plus reviewer identity. Numbered migrations from day 1 and the datastore rules as an ADR; Unix time in UTC.
- **v0.10:** a router per domain with enforced import directions, ETag on settings, invalid bearer = 401, metrics by ID instead of name.
- **v0.11:** detection detail, batch review, analysis catalogue, system health.
- **v0.13/v0.14:** check the Quadlet recipe; an update manifest with checksums and channels; pre-update snapshots.
- **Upload state machine:** "unknown commit outcome ⇒ no retry" and "never two attempts at the same time".

### 1.2 BirdNET-Pi and related stations

**BirdNET-Pi fact sheet** ([Nachtzuster fork](https://github.com/Nachtzuster/BirdNET-Pi))

- **What:** the classic Pi appliance: recording, analysis, clip extraction, web UI, SQLite.
- **Stack:** Bash, Python, PHP behind Caddy, TFLite.
- **Licence:** CC BY-NC-SA 4.0 ([LICENSE](https://github.com/mcguirepr89/BirdNET-Pi/blob/main/LICENSE)); according to the README, not for developing commercial products. Already listed in Silvasonic's LICENCE; small Python parts can be adapted with attribution.
- **Pi suitability:** Pi 5, 4B, 400, 3B+ and Zero 2 W (64-bit), x86_64 experimental.
- **Maintenance:** The original ([mcguirepr89](https://api.github.com/repos/mcguirepr89/BirdNET-Pi)) is archived, last push 2025-08-17. The fork has 1,162 stars, release v0.11 (2025-11-23) and its last commit on 2026-02-28.
- **Recommendation:** **Learn**.

**Recording.** `arecord` writes 15 s WAVs (S16_LE, 48 kHz). RTSP runs through `ffmpeg -f segment -strftime 1` with a 10 s timeout in a `while true` loop ([birdnet_recording.sh](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/birdnet_recording.sh)). Analysis is triggered by inotify `IN_CLOSE_WRITE`, after which the recording is deleted ([birdnet_analysis.py](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/birdnet_analysis.py)). There are no integrity checks; the behaviour after a USB disconnect is untested.

**Filters.** Sensitivity, the species occurrence filter `SF_THRESH` with a meta model (`set_meta_data(lat, lon, week)`), include, exclude and whitelist files ([utils/analysis.py](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/utils/analysis.py)). The available classifiers are BirdNET 6K, V2.4 FP16, `Perch_v2` and a BirdNET-Go classifier ([utils/models.py](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/utils/models.py)).

**Data.** At 95%, `disk_check.sh` deletes the oldest data under `By_Date/`, except protected files ([disk_check.sh](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/disk_check.sh)). Notifications go through Apprise; the BirdWeather upload goes out as a FLAC soundscape, followed by one detection per hit with `soundscapeId` ([reporting.py](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/utils/reporting.py)). Home Assistant runs through community add-ons ([HA forum](https://community.home-assistant.io/t/birdnet-pi/444654)).

**Anti-patterns.** Basic Auth with user `birdnet` and an empty default password, a web terminal (GoTTY), a file manager, Adminer, FTP ([README](https://github.com/Nachtzuster/BirdNET-Pi)). The update runs `git reset --hard` without rollback ([update_birdnet.sh](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/update_birdnet.sh)).

**Related projects at a glance:**

- **[BirdCAGE](https://github.com/mmcc-xx/BirdCAGE)** (no licence, last push 2024-08): RTSP from surveillance cameras, Celery and Redis. Retained MQTT with an occurrence score; but it does not report when a camera is offline, and it had SQLite "database lock problems". A warning for v0.9: one writer, WAL or a queue in front of the DB.
- **[acoupi](https://github.com/acoupi/acoupi)** (GPL-3.0, Python < 3.12): programs → tasks (incl. heartbeat) → interchangeable components → standard objects Recording/Detection/Message, a CLI and pre-deployment checks ([arXiv 2501.17841](https://arxiv.org/html/2501.17841v1)). Stores on the "delete-by-default" principle. In the 30-day test, a software bug left 1,203 recordings unprocessed. Learn only.
- **[Zwitscherkasten](https://github.com/cvims/zwitscherkasten)** (no licence): A TFLite activity detector of about 12 KB (~5 ms on the Pi 5, project's own figure) switches on the expensive classifier for 256 German species only when birds are audible ([arXiv 2602.13330](https://arxiv.org/html/2602.13330v1)).

**For Silvasonic:**

- **Processor:** inotify `IN_CLOSE_WRITE` as the "segment complete" signal; the concept of protected recordings as a UI element for v0.11. Stricter than BirdNET-Pi: never delete anything that has not been uploaded.
- **Recorder/Controller (later):** the FFmpeg segment pattern with a network timeout for RTSP microphones.
- **v0.12:** deliberately avoid BirdNET-Pi's security defaults. **v0.14:** rollback is where Silvasonic is ahead.
- **v0.13:** heartbeat records per service (acoupi). **BirdNET worker:** an optional activity gate on silent segments, never in the Recorder path.

### 1.3 BirdNET models and packages

**`birdnet` fact sheet** ([GitHub](https://github.com/birdnet-team/birdnet), [PyPI](https://pypi.org/project/birdnet/))

- **What:** the BirdNET team's official inference package, v1.6.0 of 2026-11-24. Contains BirdNET 2.4 (6,522 classes) and 3.0 (11,725 acoustic classes, a geomodel with 14,082 species).
- **Stack:** ONNX Runtime and LiteRT in the base installation, TensorFlow and PyTorch as extras. Under Python 3.14, 3.0 runs via ONNX and 2.4 via LiteRT (after `pip install ai-edge-litert`). Pure TensorFlow paths, Perch among them, raise errors. ARM64 Linux is supported.
- **Features:** `encode()` returns embeddings, `load_custom` loads custom classifiers from BirdNET-Analyzer.
- **Licence:** code MIT, can be included.
- **Notable:** The README warns that SavedModel and ONNX exports return NaN on zero-variance input (digital silence). According to [Zenodo](https://zenodo.org/records/24362980), 3.0.1 fixes this; the README probably describes 3.0.0, not verified.
- **Recommendation:** **Reuse** in the BirdNET worker; keep the NaN guard until 3.0.1 is confirmed in the package.

**BirdNET+ V3.0.1 fact sheet** ([Zenodo 24362980](https://zenodo.org/records/24362980))

- **What:** 11,709 species (9,788 of them birds, 802 insects, 649 amphibians, 419 mammals incl. humans) plus 16 non-animal classes (e.g. gunshots, chainsaws, sirens). Input mono 32 kHz, output scores and an embedding. Formats: TorchScript, ONNX, LiteRT (FP32, FP16, FP16-pruned ≈ 68 MB), SavedModel, Core ML; no INT8. Geomodel and taxonomy with names in 36 languages.
- **Quality:** On the WABAD benchmark, V3.0 reaches an average precision of 0.552, V2.4 only 0.272 (shared species only).
- **Licence:** Apache-2.0 with an Acceptable Use Policy; it rules out poaching, for example, and asks for privacy to be respected with autonomous recorders ([ACCEPTABLE_USE.md](https://github.com/birdnet-team/model-converter/blob/main/ACCEPTABLE_USE.md)). Can be included with a NOTICE; the AUP belongs in Silvasonic's documentation.
- **Cost:** larger and slower ([PR #1077](https://github.com/birdnet-team/BirdNET-Analyzer/pull/1077)). One hour of audio on a MacBook Air M1: 62 s with 3.0, 22 s with `--birdnet 2.4`.
- **Recommendation:** **Reuse** as the default candidate, after Silvasonic's own measurement.

| Model | Licence | Compatible with CC BY-NC-SA 4.0 | Note |
|---|---|---|---|
| BirdNET V2.4 and older | CC BY-NC-SA 4.0 ([BirdNET-Analyzer](https://github.com/birdnet-team/BirdNET-Analyzer)) | yes (already included) | faster, weaker; for comparison and as a fallback |
| BirdNET+ V3.0.1 + geomodel | Apache-2.0 + AUP | yes, with NOTICE | keeps later licensing options open |
| V3.0 developer previews (2025) and conversions derived from them | CC BY-SA 4.0 ([HF](https://huggingface.co/tphakala/BirdNET-v3.0-Models), [Zenodo preview](https://zenodo.org/api/records/17571190)) | no | **Avoid**; use release files only |

Mirror metadata goes stale: BirdNET-Go's catalogue still lists the geomodel as CC BY-SA 4.0, the HF repo as Apache-2.0 ([model_catalog.go](https://github.com/tphakala/birdnet-go/blob/main/internal/classifier/model_catalog.go)). The licence should be recorded per model version from the upstream source. Should Silvasonic ever be used commercially, the NC building blocks (V2.4, the BirdNET-Pi parts) are the bottleneck; V3.0.1 is not.

**Pi 5 figures – third parties or preview only.** The BirdNET-Go author's conversions of the V3.0 *preview* measure as follows on the Pi 5 with ONNX Runtime (4 threads):

- 363 ms per 5 s window and 685 MB peak RAM for the full model;
- 253 ms and 229 MB with a regional species selection;
- 168 ms with OpenVINO; 874 ms on the Pi 4B ([HF model card](https://huggingface.co/tphakala/BirdNET-v3.0-Models)).

For Perch v2, BirdNET-Go release notes report an improvement from 630 to 270 ms per inference on the Pi 5 ([newreleases.io](https://newreleases.io/project/github/tphakala/birdnet-go/release/nightly-20260515)). There is no measurement for the published 3.0.1 files: **Silvasonic has to measure the real-time factor on its own hardware.**

**Further building blocks at a glance:**

- **[BirdNET-Analyzer](https://github.com/birdnet-team/BirdNET-Analyzer)** (MIT, v2.4.0, 3.0 is the new default): a tool for training custom classifiers for `load_custom` – **Reuse** as an offline tool.
- **[birdnetlib](https://github.com/joeweiss/birdnetlib)** (Apache-2.0, 0.18.1): a wrapper with TFLite, librosa and ffmpeg, superseded by the official package – **Avoid** for new work.
- **[Perch 2.0](https://github.com/google-research/perch)** (EfficientNet-B3, 14,597 species incl. mammals and amphibians, [arXiv 2508.04665](https://arxiv.org/abs/2508.04665)): code Apache-2.0; the model licence on Kaggle is documented only via mirrors. Under Python 3.14 usable only via ONNX conversions – **Watch**.
- **[perch-hoplite](https://github.com/google-research/perch-hoplite)** (Apache-2.0): agile modelling on embedding databases – **Watch** for custom classifiers.

**For Silvasonic:**

- **BirdNET worker:** measure `birdnet` (ONNX, Python 3.14, ARM64) with V3.0.1 against V2.4 on the Pi 5. The worker does the resampling to 32 kHz; the Recorder stays unchanged. Set the ADR-0020 limits after the measurement; the levers are a regional species selection and OpenVINO.
- **v0.9:** store scores with the model and geomodel version; store embeddings (`encode()`) for a later similarity search, carried in the v1.4 Parquet export.
- **v0.14/v1.0:** record the licence per model version in the image build; ship the AUP and NOTICE; exclude preview files.

### 1.4 Nocmig and specialist tools

**Vesper and Vesper Recorder fact sheet** ([repo](https://github.com/HaroldMills/Vesper), [docs](https://vesper.readthedocs.io/en/latest/))

- **What:** an archive-centred web app (server plus browser client, Django) for reviewing nocturnal flight calls (NFC). At MPG Ranch it processed tens of thousands of hours from more than 50 stations; it describes itself as "not yet ready for widespread use".
- **Licence:** MIT, can be included.
- **Maintenance:** last release v0.4.14 (2023), commits up to 2026-11-19.
- **Vesper Recorder** ([README](https://github.com/HaroldMills/Vesper/blob/master/vesper/recorder/README.md)): a Pi recorder (64-bit OS, Python 3.11, `python-sounddevice`, `h5py`) with YAML configuration, a processor graph, a resampler, a level meter, an HTTP status page on port 8000 and a systemd unit. Decoupled sidecars handle WAVE→FLAC and S3 upload. Apart from Silvasonic, it is the only recorder in the research notes that archives continuously.
- **Recommendation:** **Learn**. The recorder is the open reference for Silvasonic's separation of Recorder and Processor; individual parts could be reused with an attribution notice.

**Chirpity fact sheet** ([chirpity.net](https://chirpity.net), [repo](https://github.com/Mattk70/Chirpity-Electron))

- **What:** an Electron desktop app for nocmig review, v6.3.1 (2026-11-05), CC BY-NC-SA 4.0 ([license.txt](https://github.com/Mattk70/Chirpity-Electron/blob/master/license.txt)) – licence-compatible, but JavaScript. The licence of the nocmig weights is not verified.
- **Workflow:** night lists, automatically computed twilight boundaries, thresholds adjustable after the fact, vector search (for members).
- **Export:** Audacity labels, Raven selection tables, eBird format and CSV.
- **Models:** Its own model covered about 320 European species in 2024 ([xeno-canto 287](https://xeno-canto.org/article/287)); corrections do not train the model.
- **Recommendation:** **Learn**; the workflow is where the value lies.

**At a glance:**

- **[Nighthawk](https://github.com/bmvandoren/Nighthawk)** (CC BY-NC 4.0, TensorFlow, Python 3.10): trained on American flight calls (AP > 0.80 for 50 species, [paper](https://knowledge.uchicago.edu/record/14060)), runs in Vesper via a plugin. Usable in licensing terms (keeps Silvasonic NC), weak on substance for Germany – **Watch**.
- **[BirdVoxDetect](https://github.com/BirdVox/birdvoxdetect)** (MIT, Python 3.6–3.8, release 1.0 from 2022): orphaned. **Learn** from its PCEN front end for noisy night recordings.
- **[BTO Acoustic Pipeline NFC Europe v2.1](https://www.bto.org/sites/default/files/acoustic_pipeline_classifier_technical_spec_nocturnalflightcallseurope.pdf):** 53 nocturnal migrants, but a closed service – **Watch** as a European reference.
- **[whoBIRD](https://github.com/woheller69/whoBIRD)** (GPL-3.0, Android, BirdNET 3.0 on the device): The "Weighted Meta Model" combines the current week with the maximum over all weeks at the location – useful for early and late passage migrants. **Learn**, no code.

**For Silvasonic:**

- **v0.11 SPA:** nocmig as a view of its own with twilight boundaries, a night species list, spectrogram review and an after-the-fact threshold; clip albums with keyboard shortcuts (Vesper).
- **v1.4:** Raven and Audacity exports alongside Parquet.
- **BirdNET worker:** There is no open, maintained European NFC detector. The way forward runs through embeddings (BirdNET 3.0 or Perch 2.0) and small custom classifiers.
- **Geo filter:** the whoBIRD variant "maximum over all weeks" as an option.

### 1.5 Station networks: BirdWeather and Haikubox

**BirdWeather** brings together three station types ([station types](https://www.birdweather.com/about/stations)): PUC recorders that are collected and analysed afterwards; "Fixed" stations, mostly Pis with local BirdNET; live streams.

- **API:** REST v1 ([API v1](https://app.birdweather.com/api/v1)). `POST /stations/{token}/soundscapes` accepts the raw audio file and returns an `id`; detections reference it with start and end times. The token is part of the URL path. In addition there are GraphQL ([API](https://app.birdweather.com/api/)) and the R package [birdweatheR](https://brentpease1.github.io/birdweatheR/).
- **Station configuration:** contains `minHumanConfidence` and `locationPrivacy`.
- **Open points:** The documentation mentions neither rate limits nor a data licence. The terms-of-service URL returned 404, so it is unclear what rights arise in uploaded audio ([privacy policy](https://www.birdweather.com/privacy)). Whether BirdNET runs on the PUC or in the cloud is documented inconsistently ([NHBS](https://www.nhbs.com/birdweather-puc), [birdweather.com](https://www.birdweather.com)).
- **Recommendation:** **Watch**.

**Haikubox** is commercial: a proprietary neural network, "BirdNET for Haikubox", developed together with the Cornell BirdNET team; the Haikubox+ subscription ($59/year) unlocks notifications about new and favourite species ([review](https://the-gadgeteer.com/2024/05/20/haikubox-smart-bird-call-identifier-review-it-listens-and-tells-you-what-birds-are-in-your-yard/), [Haikubox](https://haikubox.com/pages/listen-learn-contribute)). **Learn**: this notification UX.

**For Silvasonic:**

- **Processor (after v1.0, opt-in):** a BirdWeather uplink following the pattern soundscape → `soundscapeId` → detections. Only after reading the terms of service, with location fuzzing and speech redaction beforehand.
- **v0.11/v0.10:** "new species" and "favourite species" notifications; delivery via [Apprise](https://api.github.com/repos/caronc/apprise) (BSD-2-Clause, **Reuse**).

### 1.6 Accelerators: Hailo and Coral

- **No BirdNET port:** None was found for the Raspberry Pi AI HAT+ (Hailo) or Coral; known projects are camera-based ([Coral Smart Bird Feeder](https://coral.ai/projects/bird-feeder)).
- **Hailo:** One user failed to accelerate YAMNet on Hailo-8 ([Hailo forum](https://community.hailo.ai/t/raspberry-pi-ai-hat-disappointment/18099)). Hailo staff consider audio models compilable in principle ([Hailo forum](https://community.hailo.ai/t/audio-classification-model/13498)), as does the [AI HAT+ documentation](https://raspberrypi.com/documentation/accessories/ai-hat-plus.html), via the Dataflow Compiler.
- **Coral:** BirdNET-Go calls Coral incompatible because of the BirdNET TFLite model ([guide.md](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/guide.md)).
- **Specialised models:** A 2025 paper reports its own model, which is more than 16× more energy-efficient than BirdNET on the Pi 3B+ ([arXiv 2509.20103](https://arxiv.org/html/2509.20103v1)).

**For Silvasonic:**

- **Up to v1.0:** CPU with ONNX Runtime on the Pi 5. Later levers are OpenVINO (a third-party preview measurement), a regional species selection and an activity gate.
- **Hailo/Coral:** **Watch** until the vendors publish audio models.

### 1.7 Data protection for human speech

- **BirdNET-Go:** The privacy filter is on by default (confidence 0.05) and discards detections whose clip contains speech. Silero VAD can be added as an option (ONNX, MIT according to [LICENSES.md](https://github.com/tphakala/birdnet-go/blob/main/LICENSES.md)). The [FAQ](https://github.com/tphakala/birdnet-go/blob/main/doc/wiki/faq.md) concedes that BirdNET detects speech poorly.
- **BirdNET-Pi:** If "Human" is among the top N, a 3 s chunk and its neighbours are masked ([utils/analysis.py](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/utils/analysis.py)).
- **Sage** ([Speech Redaction at the Edge](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge)): BirdNET's human classes "do not reliably detect real speech". The project therefore uses YAMNet with hysteresis, 1.5 s pre-roll and 0.75 s post-roll, and redacts in memory before writing. Fail-safe: if the gate fails, the whole buffer is zeroed.
- **acoupi** names "no human speech detection" as a limitation. BirdWeather has `minHumanConfidence`; the V3.0 AUP asks for privacy to be respected.

Silvasonic records continuously in Germany – the problem is bigger than for clip stations. Under the core directive, the raw recording stays untouched; it is the derived paths that must be protected (own conclusion, not legal advice).

**For Silvasonic:**

- **BirdNET worker or a dedicated Tier 2 worker:** a speech flag per segment from BirdNET's human classes plus Silero VAD (**Reuse**); evaluate a YAMNet-like model as an expendable worker (licence open).
- **Processor:** hold back the upload or shorten retention when the flag is set. Fail-closed: no speech score, no upload.
- **Station API v0.10, Icecast v1.1, clip export:** the same rule for playback and stream.
- **v0.9 schema:** speech flag and statistics (cf. BirdNET-Go's `privacy_filter_hourly`) as fields of their own.

### 1.8 Positioning: where Silvasonic is ahead – and where it is not

**Ahead:**

- **Raw data archive:** Silvasonic archives continuously at native rate and bit depth, up to 384 kHz. BirdNET-Go stores only S16 clips, BirdNET-Pi deletes recordings after analysis, acoupi discards by default; only the Vesper Recorder archives in a similar way.
- **Isolation:** The Recorder is separate from analysis. In BirdNET-Go, an ONNX Runtime crash or leak hits the whole process ([#4626](https://github.com/tphakala/birdnet-go/issues/4626)).
- **Store & Forward:** durable. BirdNET-Go's MQTT discards during a broker outage, BirdWeather tries only three times.
- **Planned:** roles (BirdNET-Go has none), Parquet export (BirdNET-Go has no bulk export), updates with backup, migration and rollback (BirdNET-Pi: `git reset --hard`).

**To catch up:** retention under load, filter catalogue, speech protection, review workflow, model gallery with licence documents, diagnostics UX, USB identity and time zone discipline.

**For Silvasonic:**

- **Keep the differentiators:** raw data, isolation, Store & Forward.
- **Close the gap by v1.0:** in the order full disk (v0.8.1) → schema with evidence instead of decisions (v0.9) → speech protection → review and diagnostics (v0.10/v0.11).
- **Use the licensing position:** NC-SA ideas and code can be adapted; Apache-2.0 models keep future options open.


## 2. Bats, recorder hardware and extensions

This chapter covers three fields: bat analysis (the basis for the planned BatDetect worker, v1.3), the open field recorders and their device software, which have gone before Silvasonic in field operation, and the extensions beyond birds and bats, that is multi-taxa, sound level and localization. There is little ready-made code to reuse here. The greatest value lies in **conventions** (GUANO, timestamps, self-test, microphone profiles) and in a few permissively licensed building blocks: BSG-BATS, guano-py, AudioMoth firmware, WURB-2026, phonometry and BirdNET+ V3.0. Throughout, licences are checked against Silvasonic's own licence. That is **CC BY-NC-SA 4.0**, and by the common reading (not legal advice): permissive material can go in with attribution, NC and NC-SA material remains usable, GPL code does not.

### 2.1 Bat classifiers

**State of play.** No open classifier both covers all of Germany's roughly 25 species and is validated for them. [NABU](https://www.nabu.de/tiere-und-pflanzen/saeugetiere/fledermaeuse/18829.html) (Nature and Biodiversity Conservation Union) lists 25 species; the [LfU Bayern](https://www.lfu.bayern.de/natur/fledermausschutz/index.htm) (Bavarian State Office for the Environment) lists 27 for Germany, vagrants included. Two models complement each other: BSG-BATS (21 European species, CC BY 4.0) and BatDetect2 (UK model, CC BY-NC 4.0). All serious sources say the same: an automatic identification is a **suggestion** that a human has to check, especially for *Myotis*.

#### Profile: BSG-BATS

- **What:** CNN classifier for 21 European species plus background (SLU Uppsala, University of Helsinki, University of Jyväskylä), trained on "over 4000 annotated recordings". Paper: Meramo et al., *Methods in Ecology and Evolution* 17(3), 2026 ([JYX copy](https://jyx.jyu.fi/bitstreams/6b504bb2-78f9-49ab-b342-c1c418fe1417/download), [Methods blog](https://methodsblog.com/2025/12/11/teaching-models-to-listen-to-bats-the-story-behind-bsg-bats/)).
- **Stack:** PyTorch package `bsgbat.zip` (469 MB, v0.21, 2025-06) on [Zenodo 15495676](https://zenodo.org/records/15495676). There is also an ONNX conversion by tphakala ([HF card](https://huggingface.co/tphakala/BSG-BAT)): input 384 kHz mono, lossless, log-mel 9–150 kHz, window ≈1.024 s with a 0.5 s hop, six FP32 checkpoints of ~83 MB each as an ensemble, 22 sigmoid outputs.
- **Licence:** Code and weights are under **CC BY 4.0** (Zenodo record), as is the ONNX conversion. That is compatible with CC BY-NC-SA 4.0: reuse with attribution. Not to be confused with the **BSG model for Finnish birds**, whose "BSG-NC-1.0" licence applies only to the bird model ([birda models.md](https://github.com/tphakala/birda/blob/main/docs/models.md)). The training recordings are to appear on xeno-canto under individual licences. A fine-tune on these recordings inherits their licences.
- **Pi suitability:** There are no independent Pi 5 measurements. BirdNET-Go states a measured peak of 203–242 MB RSS for *one* checkpoint and claims real time on a Pi 5. That is the project's own figure, not verified by us ([model_catalog.go](https://github.com/tphakala/birdnet-go/blob/main/internal/classifier/model_catalog.go)). In the paper, BSG-BATS needs ~2 min on 4 laptop cores for 1,984 test files, BatDetect2 10 min.
- **Notable:** In the paper's benchmark, BSG-BATS achieves the highest AUC averaged over species. The authors themselves warn that the values may be "optimistic" because training and test data are similar.
- **For Silvasonic:** **Reuse** as the default model of the BatDetect worker via `onnxruntime` (v1.3). Measure on our own Pi 5 whether one checkpoint is enough or the ensemble is needed.

#### Profile: BatDetect2

- **What:** Call-level CNN detector and classifier (Mac Aodha Lab) ([repo](https://github.com/macaodha/batdetect2), [paper](https://www.biorxiv.org/content/10.1101/2022.12.14.520490v1)). For each call it returns a time-frequency box, a **detection score**, a separate **class score vector** and an embedding. Training, fine-tuning and evaluation run through a documented CLI.
- **Stack:** Python with PyTorch, librosa, pandas and scikit-learn; Python 3.14 is supported (`<3.15`). The model resamples everything to **256 kHz** and cuts off at **120 kHz**; this limit is built into the checkpoint ([Issue #78](https://github.com/macaodha/batdetect2/issues/78)). An ONNX export of the UK detector is a single file of ~7.6 MB ([Issue #79](https://github.com/macaodha/batdetect2/issues/79), [#81](https://github.com/macaodha/batdetect2/issues/81)), still open as of November 2026.
- **Licence:** The [LICENSE file](https://github.com/macaodha/batdetect2/blob/main/LICENSE) is **CC BY-NC 4.0**, as is the model; the [FAQ](https://github.com/macaodha/batdetect2/blob/main/docs/source/faq.md) rules out commercial use. Silvasonic is NC anyway and can use the model, but this keeps it permanently non-commercial. **Silvasonic's `LICENCE` listed BatDetect2 as "CC BY 4.0"; it was corrected to CC BY-NC 4.0 on 2026-12-02.** The authors also asked Wildlife Network Studio not to host the model; there, every user exports the ONNX file themselves ([wlnw-studio](https://github.com/wlnw-org/wlnw-studio)). Whether Silvasonic may package the weights in an image would therefore have to be clarified with the authors.
- **Pi suitability:** acoupi ran it for 30 days on a Pi 4B (3 s every 10 s, 250 kHz). 1.83% of the recordings remained unprocessed; the paper gives no runtime or RAM figures ([arXiv 2501.17841](https://arxiv.org/html/2501.17841v1)). The only ONNX figure comes from a third party on an **Apple M3**: 0.16–0.20 CPU-s per second of audio. This has not been measured on the Pi 5.
- **Notable:** The UK model covers the **woodland *Myotis*** (*bechsteinii, brandtii, mystacinus, nattereri, daubentonii, alcathoe*) that BSG-BATS lacks. According to [Issue #54](https://github.com/macaodha/batdetect2/issues/54), BatDetect2 is used in large-scale forest monitoring in Germany.
- **For Silvasonic:** **Reuse** as an optional second model with an NC label. The output model (detection score separate from class score) belongs in the `detections` schema. Watch the ONNX issues #79/#81.

**Coverage of German species.** The table follows the class lists from the research notes; the BatDetect2 list may have been truncated in the excerpt that was read.

| Species group | BatDetect2 (UK) | BSG-BATS |
|---|---|---|
| Woodland *Myotis* (*bechsteinii, brandtii, mystacinus, nattereri*) | yes | no (only *alcathoe, crypticus, daubentonii*) |
| *Eptesicus nilssonii, Vespertilio murinus, Pipistrellus kuhlii, Hypsugo savii* | no | yes |
| *Rhinolophus hipposideros* (~110 kHz) | unconfirmed; cut-off at 120 kHz | yes (9–150 kHz, needs ≥300 kHz sampling) |
| *Myotis myotis* (Habitats Directive Annex II), *M. emarginatus, M. dasycneme* | no | no |

**Further classifiers, in brief:**

- **[BattyBirdNET](https://github.com/rdz-oss/BattyBirdNET-Analyzer)** (rdz-oss, Germany): linear classifiers on BirdNET embeddings, TFLite, 256–384 kHz, including a Bavaria classifier. There are two types: noise-robust for continuous operation, and more accurate for files that already contain bats. Easily confused species (*M. mystacinus/brandtii*, *Plecotus auritus/austriacus*) are merged. The licence, CC BY-NC-SA 4.0, is compatible with Silvasonic; adaptations remain NC-SA. The [Pi edition](https://github.com/rdz-oss/BattyBirdNET-Pi) itself states "Wrong 3% for every bat species flying plus 8% on noise". **Learn.** The Bavaria classifier serves as a comparison model.
- **[Tadarida](https://github.com/YvesBas/Tadarida-D)** (MNHN, Vigie-Chiro): Tadarida-D finds events with a hysteresis detector and computes 269 features in C++, faster than real time at ~150 MB per thread; Tadarida-C classifies in R with a random forest ([JORS](https://openresearchsoftware.metajnl.com/articles/10.5334/jors.154)). Tadarida-C is GPL-3.0, so no code reuse. Tadarida-D is LGPL-3.0, so it would only be an option as a dynamically linked library; there has been no release since 2016. **Learn** for Silvasonic's own trigger stage (§2.3).
- **[Wildlife Network Studio](https://github.com/wlnw-org/wlnw-studio):** desktop app (Apache-2.0) that runs BatDetect2 via ONNX Runtime; spectrogram and decoding are reimplemented in Rust, and the constants are provided as JSON. The NC part is isolated in `crates/batdetect2`. **Learn:** this pattern makes a worker with little Python possible.
- **[ChiroEcho](https://arxiv.org/abs/2608.18191)** (preprint 2026-08): predicts species and genus jointly and combines them with distribution data, which raises coverage to 41 of 48 European species. Whether code and weights will be released is open. **Watch.** The idea of a genus fallback with a range map is useful already.
- **References without reuse:** The [BTO Acoustic Pipeline](https://www.bto.org/data/tools-products/acoustic-pipeline) is proprietary and covers 69 species; it recommends 5-s WAVs. [NABat ML](https://www.usgs.gov/software/north-american-bat-monitoring-program-nabat-acoustic-ml-version-200) covers North America only. [BatClassify_RPi](https://github.com/FloMee/BatClassify_RPi) has no licence and is orphaned: **Avoid**. An independent comparison of the commercial tools arrives at 31–77% correct species identifications ([Brabant et al. 2018](https://belgianjournalofzoology.eu/index.php/BJZ/article/view/21)).

**Validation practice.** The [LfU Bayern](https://www.lfu.bayern.de/natur/fledermausschutz/lautaufzeichnungen/index.htm) has its own identification criteria, with *Myotis* in a separate part. Only records confirmed at species level, or at least at genus level, enter the Artenschutzkartierung (Bavaria's species conservation database). BatDetect2 recommends calibrating thresholds on locally verified data and documenting the chosen threshold together with its rationale ([validation docs](https://github.com/macaodha/batdetect2/blob/main/docs/source/explanation/model-output-and-validation.md)).

**What this means for the BatDetect plan** ([`docs/services/batdetect.md`](https://github.com/kyellsen/silvasonic/blob/main/docs/services/batdetect.md)):

1. According to the plan, BatDetect2 is "trained on European full-spectrum ultrasonic recordings". In fact, the bundled model is the **UK model**.
2. "No TFLite variant / no lightweight alternative" and "Python 3.13" are outdated. BSG-BATS is available as ONNX, an ONNX export for BatDetect2 is in progress, and Python 3.14 is supported.
3. The budgets "PyTorch ~500 MB, peaks 600–900 MB, 8 GB RAM" apply to PyTorch. An ONNX worker is likely to be well below that. The ADR-0020 limits should only be set after our own measurement.
4. `min_sample_rate_hz = 192000` gives BatDetect2 a Nyquist frequency of 96 kHz; that is enough for most species, but not for rhinolophids. BSG-BATS needs ≥300 kHz for its full band. Which models are permitted should depend on the **measured** rate of the microphone profile.
5. "Evaluate BSG-BATS" becomes a decision: BSG-BATS is the default model, BatDetect2 optional.

**For Silvasonic:**
- Build the BatDetect worker model-agnostic on ONNX Runtime, with BSG-BATS as the default and BatDetect2 as an optional NC model (v1.3).
- Store detection score and class score separately. Add genus or call-group fallbacks, per-species thresholds and a "manually verified" status (v0.9 schema, review in the Web-Interface in v0.11).
- `LICENCE` listed BatDetect2 as CC BY 4.0 and was corrected to CC BY-NC 4.0 on 2026-12-02; clarify the distribution of the weights with the authors (v1.0 licensing review).
- Close the DACH gap (*M. myotis, emarginatus, dasycneme*) in the long term with our own verified data. ChiroVox and the BattyBirdNET data are NC and NC-SA respectively; that fits Silvasonic but rules out a later permissive licence.

### 2.2 Ultrasonic recording, microphones and pitfalls

Three microphones have been tried on a Pi in published projects:

- **AudioMoth with [USB microphone firmware](https://github.com/OpenAcousticDevices/AudioMoth-USB-Microphone)**: MIT, v1.3.3 (2026-09-28), up to 384 kHz, powered over USB, explicitly for "a computer or Raspberry Pi". Configurable headless with `AudioMoth-USB-Microphone-Cmd`. Used in acoupi and BattyBirdNET-Pi.
- **Dodotronic UltraMic 250K**: in use with acoupi on a Pi 4B at 250 kHz ([acoupi_batdetect2](https://github.com/acoupi/acoupi_batdetect2)).
- **Wildlife Acoustics Echo Meter Touch 2/Pro**: tested by [BattyBirdNET-Pi](https://github.com/rdz-oss/BattyBirdNET-Pi).

For the **UltraMic 384K** and the **Pettersson M500-384**, there are only dealer and user reports that they run under Linux without drivers (USB 2.0 full speed) ([Ultramic manual](https://media.nhbs.com/equipment/Ultramic384BLK%20User%20Guide.pdf), [NHBS](https://www.nhbs.com/pettersson-m500-384-usb-ultrasound-microphone)). No source shows them at 384 kHz on a Pi. WURB-2026 ships a udev rule for the M500. According to an unverified search result, the M500 and M500-384 had problems when they were plugged directly into a Pi 4 at boot ([WURB-2020](https://github.com/cloudedbats/cloudedbats_wurb_2020)).

**Pitfalls:**

- **Ultrasound from the station's own power supply:** According to BattyBirdNET-Pi, the Pi power supply produces "a lot of ultrasound noise that triggers the classifier". Remedies are a linear or separate power supply and distance between microphone and Pi.
- **Clipping:** Too much AudioMoth gain leads to overload; a moderate gain is recommended.
- **Aliasing:** At 256 kHz, *Myotis* calls above 128 kHz are mirrored. High *Myotis* calls and *R. hipposideros* need 320–384 kHz.
- **Wrong rate:** Whether the device really reports 384 kHz via ALSA has to be checked; a sound server can silently resample to 48 kHz. A third-party script therefore checks the 384 kHz capability before each recording ([jgers32/ultramic](https://github.com/jgers32/ultramic)).
- **Changing card numbers:** Numeric ALSA card numbers "can change on reboots"; Orcasound therefore uses logical names ([orcanode](https://github.com/orcasound/orcanode)).
- **Open questions:** No reports on USB bandwidth limits are known for several 384 kHz microphones on one Pi 5.

**For Silvasonic:**
- The Controller determines the real hardware rate (`/proc/asound/cardN/stream0` or opening `hw:` at the target rate) and stores it as a fact in the profile. The worker's filter uses this value, not the nominal one.
- Record only via `hw:` (or `plughw:` without rate conversion), never via PipeWire or Pulse defaults. Identify microphones by USB IDs, serial number and logical ALSA names.
- Store the usable band per profile, so that a 250 kHz UltraMic is not admitted for 150 kHz models.
- Create an **AudioMoth USB microphone profile** as an inexpensive reference (MIT firmware). Power-supply noise and gain belong in the v1.3 documentation.

### 2.3 Triggered vs. continuous recording and storage needs

In the field, detection is separated from classification. Tadarida-D finds events and Tadarida-C classifies them. acoupi records 3 s every 10 s, keeps the audio in RAM and saves only recordings with a detection score ≥0.4. BattyBirdNET-Pi scans continuously and keeps only bat clips. For woodland studies, the Bat Conservation Trust sets AudioMoths to what is effectively continuous recording: 384 kHz, trigger off, 300-s files with a 5 s pause ([BCT guidelines](https://www.bats.org.uk/our-work/science-research/passive-acoustic-surveys/guidelines-for-passive-acoustic-surveys-of-bats-in-woodland)). Practitioners report that AudioMoth triggers can miss quiet or low-frequency species ([WILDLABS](https://wildlabs.net/node/14030)).

**Storage needs (mono, S16LE, own calculation):**

| Rate | per hour | 12-h night | 24 h |
|---|---|---|---|
| 384 kHz | ≈2.76 GB | ≈33 GB | ≈66 GB |
| 256 kHz | ≈1.84 GB | ≈22 GB | ≈44 GB |

A 1 TB NVMe therefore holds about 30 nights of raw data at 384 kHz. Vigie-Chiro reckons with ~25 GB per night and allows one night for the transfer ([Vigie-Nature guide](https://depot.vigienature-ecole.fr/ressources/livrets_profs/Mode_emploi_envoi_des_donnees.pdf)). No source has put a figure on how well FLAC compresses largely silent ultrasonic recordings; Silvasonic has to measure that itself. The metadata grow too: acoupi's SQLite database reached **5.67 GB** in 30 days with BatDetect2 ([arXiv](https://arxiv.org/html/2501.17841v1)).

**Three stages fit Silvasonic's tiers:**

1. **Recorder:** writes raw segments as before and decides nothing. That is the protected path.
2. **Trigger stage (expendable):** a cheap band-energy or hysteresis detector modeled on Tadarida-D marks segments with ultrasonic activity.
3. **Classifier (expendable):** BSG-BATS or BatDetect2 runs only on marked segments. The Processor's retention deletes unmarked raw data early.

AudioMoth, batcorder and Song Meter trigger in hardware because they have to save battery. In Silvasonic, a trigger in the Recorder would make recording depend on detection logic, a violation of the Prime Directive. A backlog ("processing backlogs", in acoupi's words) may only delay analysis, never recording. acoupi-style snapshots lose activity measures such as bat passes per night.

**For Silvasonic:**
- Introduce a trigger stage as the first worker stage (v1.3) and measure its CPU cost at 384 kHz on the Pi 5; third-party data on this are missing.
- Put storage rules (acoupi-style "saving filters") into the Processor's retention: keep marked segments and clips, delete unmarked raw data early. The dusk window remains as a coarse gate.
- Upload clips and summaries instead of whole raw nights (rclone, v1.5 Metered Uplinks).
- Budget database growth per detection in v0.9 (retention, vacuum).
- Report the worker's backlog as a health metric.

### 2.4 Metadata (GUANO) and formats for bat software

**[GUANO](https://github.com/riggsd/guano-spec)** is the de facto standard for metadata in full-spectrum WAVs. It consists of UTF-8 lines `key: value` in a dedicated RIFF chunk `guan`, which may also sit after the audio at the end of the file. That suits FFmpeg, which writes the file first. Spec 1.0 dates from 2017. The mandatory field is `Timestamp` (ISO 8601, UTC offset strongly recommended). Important fields are `Make`, `Model`, `Serial`, `Firmware Version`, `Samplerate`, `TE`, `Loc Position`, `Species Auto ID` and `Species Manual ID`. There are namespaces for manufacturers (`OAD`, `WA`, `PET`, `ecoObs`, `SB` and others). AudioMoth, Song Meter, acoupi and BattyBirdNET-Pi write GUANO. AudioMoth records the **actual** start time (`actualRecordingStartTime`) and the source of the position (`OAD|Loc Source`) ([main.c](https://github.com/OpenAcousticDevices/AudioMoth-Firmware-Basic/blob/master/src/main.c)).

#### Profile: guano-py

- **What:** Python reference implementation of GUANO with CLI tools ([guano-py](https://github.com/riggsd/guano-py), PyPI `guano` 1.0.16).
- **Licence:** MIT, so reusable with a notice. The spec itself has no licence file.
- **Maintenance:** last push 2025-03. The README names Python 3.6+; whether the library runs under Python 3.14 remains to be checked. acoupi uses it in production.
- **For Silvasonic:** **Reuse** in the Processor or the clip exporter (v0.9, v1.3): microphone from the profile, rate, timestamp, location, `Species Auto ID` from the worker and an empty `Species Manual ID` for review by experts. In addition, register a namespace of our own, `SILVASONIC|…` (station, segment, time quality).

**Formats and names:**

- **No time expansion:** Record in real time, write `TE: 1` and set `Samplerate` equal to the WAV rate. An earlier BatDetect2 bug-fix branch ("time-expansion-is-not-read") shows that real bugs arise here.
- **Names:** AudioMoth names files `YYYYMMDD_HHMMSS`, in UTC by default, with an optional device prefix and daily folders. WURB-2026 writes local time with offset into the name; Silvasonic should not copy that. A good candidate is `<station>_<mic>_YYYYMMDDTHHMMSSZ` with the global IDs from ADR-0033.
- **Export:** For Vigie-Chiro (prefix `CarXXXXXX-…`, as of ~2021) and the BTO Pipeline (5-s WAVs, naming rules), files are renamed on export. The Recorder's naming scheme is not affected.
- **Codecs:** Bugg compresses exclusively to MP3, which is unsuitable for ultrasound ([Bugg docs](https://docs.bugg.xyz/audio)). For bat audio, therefore, never MP3 or Opus, but FLAC. There is no standard mapping of GUANO to FLAC (Vorbis comments); Silvasonic has to define it itself. For bat tools, the WAV with a `guan` chunk remains the hand-over format.
- **Self-describing storage:** Song Meter puts `[NAME]_Summary.txt` and `.minidiags` on every card ([summary file](https://www.wildlifeacoustics.com/uploads/user-guides/html/Mini2_UserGuide/en/oxy_ex-1/topics/8305_summary_file.html)). CARACAL builds an inventory from `syslog.txt` ([caracal-python](https://github.com/acmarkham/caracal-python), MIT). Bugg copies its configuration along.

**For Silvasonic:**
- Tag every retained bat WAV and every clip with GUANO. That makes the data readable for Kaleidoscope, SonoBat and the BTO Pipeline without dedicated exporters (v1.3).
- Use sortable UTC file names with global IDs and define a GUANO-to-Vorbis mapping for FLAC uploads (v0.9).
- Add a daily summary, a health log and a configuration snapshot to every upload package (Processor, v0.9/v1.0; basis for the Parquet export in v1.4).

### 2.5 Open recorders compared

The open field consists of microcontroller recorders with mature MIT firmware (AudioMoth), Pi recorders that record, compress and upload (Bugg, Solo, Orcasound), and Pi bat recorders with a level trigger and web UI (WURB-2026, BatRack). **No** open project combines continuous, lossless high-rate recording with the rule that recording never depends on the rest of the stack. This niche is unoccupied.

| Project | Platform | Licence → compatibility with CC BY-NC-SA | Maintenance | Key lesson |
|---|---|---|---|---|
| [AudioMoth](https://github.com/OpenAcousticDevices) | EFM32 MCU | MIT → reusable | very active (2026-11) | UTC names, GUANO, sync CSV, USB microphone |
| [Bugg](https://github.com/bugg-resources/buggd) | Pi CM4 | CC BY-NC-SA → adaptable | daemon dormant since 2024-11 | factory self-test, configuration on the card, realistic power figures |
| [Solo](https://github.com/solo-system/amon) | Pi | GPL-2.0 → no code | orphaned (2019/2022) | profile presets, calendar scripts, Witty Pi warning |
| [CARACAL](https://github.com/acmarkham/caracal-python) | custom HW, 4 microphones, GPS | tool: MIT | tool: 2026-01 | GPS time log per file, offline inventory |
| [WURB-2026](https://github.com/cloudedbats/wurb_2026) | Pi | MIT → reusable | active (2026-10) | microphone quirks, GPS reader, sun scheduler |
| [RFCx Guardian](https://github.com/rfcx/guardian-software) | Android, solar | Apache-2.0 → reusable | dormant (2023-11) | detections over thin links, audio over cheap ones |
| [ecoPi:Bird](https://oekofor.netlify.app/en/portfolio/ecopi-bird2d_en) | Pi (proprietary) | — | 100 devices 2019/20 | closest German competitor |
| [Song Meter Mini 2](https://www.wildlifeacoustics.com/uploads/user-guides/html/Mini2_UserGuide/en/oxy_ex-1/topics/8239_guano_metadata_fields.html) | proprietary | — | active | summary and diagnostics files, solar-time schedules |
| [orcanode](https://github.com/orcasound/orcanode) | Pi 3B + HAT | AGPL-3.0 → no code | active | FFmpeg: FLAC archive alongside HLS |
| [BatRack](https://github.com/Nature40/BatRackOS) | Pi | GPL-3.0 / no licence | dormant (2022) | ultrasound + VHF + video (Marburg) |

#### Profile: CloudedBats WURB-2026

- **What:** Pi bat recorder with its own web server, fully remote-controllable ([README](https://github.com/cloudedbats/wurb_2026)), fourth generation since 2017.
- **Stack:** Python with FastAPI, uvicorn, Jinja2, `sounddevice`, numpy, scipy and psutil. It runs as a systemd unit with `Restart=always`, ships udev rules (Pettersson M500: `idVendor 287d`, `idProduct 0146`) and mounts USB sticks automatically.
- **Licence:** MIT, "even for commercial purposes". Reusable with a notice.
- **Pi suitability/maintenance:** built for the Pi, about 5 W; last push 2026-10-23.
- **Notable:** Microphones are recognized by a name substring (`Pettersson`, `UltraMic`, `AudioMoth` with `sampling_freq_hz: 384000` …) ([configuration](https://github.com/cloudedbats/wurb_2026/blob/main/wurb_config_default.yaml)). On top of that come a GPS NMEA reader, schedules based on solar events (`on-sunset`, `on-dusk` …) and `free_disk_limit`.
- **For Silvasonic:** **Reuse** as a source for microphone quirks, udev rules, the GPS reader and the sun scheduler (Controller; Processor windows). Do not copy: the level trigger in recording and the local time in the file name.

#### Profile: AudioMoth ecosystem (Open Acoustic Devices)

- **What:** Microcontroller recorder from 8 to 384 kHz with an RTC in UTC ([OAD](https://www.openacousticdevices.info/audiomoth)), plus Electron apps and C command-line tools (`AudioMoth-Live`, `AudioMoth-USB-Microphone-Cmd`).
- **Licence:** Firmware and apps are under MIT. According to GitHub, `AudioMoth-GPS-Sync` has no licence, but the README names MIT.
- **Maintenance:** very active; firmware 1.12.2 (2026-09-26), apps 2026-11-19.
- **Notable:** The [Application Notes](https://github.com/OpenAcousticDevices/Application-Notes) collect published field knowledge on SD card energy use, temperature, triggers, enclosures and GPS accuracy. Triggered files are named `T.WAV`.
- **For Silvasonic:** **Reuse** as a microphone (USB firmware) and as a model for conventions (names, GUANO, sync sidecar). Recorder, Processor and Controller from v0.8.1.

**Bugg** (Imperial College) is the best teaching case for field operation ([buggd](https://github.com/bugg-resources/buggd), [docs](https://docs.bugg.xyz/power)): continuous recording in 300-s files, factory self-test via "magic files", `config.json` on the card, fallback to the eMMC, daily reboot. CC BY-NC-SA 4.0 would be compatible, but the code has been dormant since the end of 2024 and uses MP3 and root: **Learn**. **Solo** shows an early form of microphone profiles with `boot/audioconf/` and itself warns that Witty Pi power control is "unreliable" ([amon.conf](https://github.com/solo-system/amon/blob/master/boot/amon.conf)). **Nature40** (Marburg) actively maintains `pimod`, an image builder for Raspberry Pi (GPL-3.0, push 2026-11-13) ([Nature40](https://github.com/Nature40)). As it is a pure build tool, its GPL does not bind Silvasonic's code.

**For Silvasonic:**
- Use MIT building blocks from WURB-2026 and AudioMoth directly (Controller, Processor).
- Use ecoPi:Bird as a benchmark in the v1.0 field trial; no open code was found.
- Evaluate `pimod` as a candidate for reproducible station images (v0.14).

### 2.6 Device software frameworks: acoupi

#### Profile: acoupi

- **What:** "an open-source Python package that streamlines bioacoustic classifier deployment on edge devices like the Raspberry Pi", that is recording → classification → messaging ([docs](https://acoupi.github.io/acoupi/), [repo](https://github.com/acoupi/acoupi)). Models come as plugins (`acoupi_birdnet`, `acoupi_batdetect2`).
- **Stack:** Python `>=3.10,<3.15` with pydantic, Celery, RabbitMQ, paho-mqtt, astral and guano, built with hatchling, ruff and ty, so with almost the same toolchain as Silvasonic ([pyproject.toml](https://github.com/acoupi/acoupi/blob/main/pyproject.toml)).
- **Licence:** **GPL-3.0**, hence no code reuse, at most as an unmodified separate program. Rebuilding names and concepts is not copying code. acoupi programs "inherit the corresponding model licenses".
- **Pi/maintenance:** built for the Pi 4B; v0.8.0 (2026-08-17), active. In the field trial it achieved 99.88% (BirdNET) and 99.21% (BatDetect2) of the expected recordings, and none of the messages was lost.
- **What to mirror:**
  - the **domain model** `Deployment`, `Recording` (with `time_expansion`), `ModelOutput`, `Detection`, `Message`, `Metric(name, value, captured_on, unit)` and `Heartbeat` ([data.py](https://github.com/acoupi/acoupi/blob/main/src/acoupi/data.py)) in `packages/core` (v0.9);
  - the separation of **conditions** (whether something should happen now: interval, dusk via `astral`, `HasSufficientSpace`) and **saving filters** (whether a recording is kept: threshold, tags, time window), in the Processor's retention and upload prioritization;
  - **`Messenger` + persistent `MessageStore`** as store-and-forward for telemetry (Station API v0.10, later MQTT);
  - the field metrics: expected vs. actual recordings, unprocessed backlog and message failures.
- **What not to mirror:** the runtime. Recording is a Celery task every N seconds behind RabbitMQ (clips in `/run/shm`): without a healthy broker there is no recording, and gaps are planned in. That contradicts continuous FFmpeg recording and the systemd supervision from v0.13.

**For Silvasonic:**
- Rebuild the domain model and the heartbeat schema (v0.9/v0.10). Exporting detections in the shape of acoupi's `ModelOutput` would bring interoperability without sharing code.
- Take conditions and saving filters into the Processor, never into the capture path.
- Avoid Celery and RabbitMQ.

### 2.7 Time, power and field robustness of recorders

**Time.** The same lesson holds everywhere: write UTC, write the actual start time and store evidence of synchronization next to the audio instead of intervening in the recording. AudioMoth GPS-Sync writes unsynchronized WAVs plus a CSV with sync information and aligns them afterwards on the desktop. The accuracy "better than 1 microsecond" is a manufacturer's figure ([OAD GPS Sync](https://www.openacousticdevices.info/gps-sync)). Bugg synchronizes via NTP on every upload and runs offline on an RTC with a coin cell. The symptom "all files show the same day" means a flat coin cell ([Bugg docs](https://docs.bugg.xyz/time)).

**Power.** Pi recorders effectively run non-stop, because a Pi draws a lot even when idle. Bugg needs 1–2 W with peaks of up to 5 W and recommends 50–100 W of solar power with a 24 Ah battery (12 V) in the UK ([Bugg docs](https://docs.bugg.xyz/power)). WURB-2026 reckons with ~5 W. Soft switching of the supply (Witty Pi) was unreliable in Solo. In 2018, Sethi et al. solved undervoltage in the power supply: shut down and restart later ([bioRxiv](https://www.biorxiv.org/content/10.1101/236075.full.pdf)). No data on Pi 5 + NVMe in the field were found.

**Robustness.** The published failures are mundane:

- **Power:** an undersized solar installation (shutdown overnight), car batteries, a device blown over by the wind (acoupi).
- **Microphones:** a dead microphone on delivery, water ingress through the ePTFE membrane, self-noise of external microphones ([Bugg notes](https://github.com/bugg-resources/bugg-notes/blob/main/Dead%20microphones.md)).
- **Storage:** cheap SD cards.
- **Visibility and operation:** with the enclosure closed, there is no telling whether the device is running ([Bugg errata](https://github.com/bugg-resources/bugg-notes/blob/main/Bugg%20r5%20Errata.md)). Bugg also lists as open items a default password shared by all devices and an OTA update that was never implemented ([Bugg TODO](https://github.com/bugg-resources/bugg-notes/blob/main/Bugg%20TODO%20Long-Term%20Software.md)).

On the positive side, WURB points out that the Pi's waste heat can keep the microphone in the same enclosure dry.

**For Silvasonic:**
- Store the true start time and a time-quality record per segment (source, offset/stratum, "RTC only" flag). Correct afterwards, never during recording. Report implausible clocks at boot (v0.8.1).
- Introduce a self-test at boot and during operation: variance or RMS per stream ("dead microphone"), RTC, writable storage, NVMe SMART, enclosure temperature. The result appears in the heartbeat and in the SPA, plus an indicator that is visible even with the enclosure closed (v1.0, v0.11).
- Measure and publish a power budget in the v1.0 field trial. Undervoltage protection belongs in hardware.
- Allow offline configuration via a file on removable media (Bugg, Solo, AudioMoth `SETTINGS.TXT`) and issue credentials per device (v1.0, v0.12).

### 2.8 Multi-taxa: insects, amphibians, mammals

The two big models now cover far more than birds.

#### Profile: BirdNET+ V3.0.1

- **What:** 11,709 animal species, of which 9,788 are birds, 802 insects, 649 amphibians and 419 mammals (incl. humans), plus 16 non-species classes ([Zenodo, latest version](https://zenodo.org/records/17571190/latest), 2026-11-19). V3.0.1 re-exports the V3.0 models with conversion fixes.
- **Stack:** TorchScript, ONNX (FP32/FP16), TFLite (FP32/FP16), Core ML; 32 kHz mono instead of 48 kHz in V2.4, variable input length. The Python package [birdnet](https://github.com/birdnet-team/birdnet) (MIT) loads the 3.0 model via ONNX; this statement comes from a search result.
- **Licence:** Weights under **Apache-2.0** with an **Acceptable Use Policy**. They can be reused with a notice; the policy must be read before shipping. **V2.4 and older remain CC BY-NC-SA 4.0.**
- **Pi suitability:** FP16 exports exist; the runtime on the Pi 5 is unmeasured. The pruned models (~68–72 MB) use only one of three classifier heads and cover fewer classes.
- **Notable:** On WABAD, the developers report an AP of 0.552 versus 0.272 for V2.4, computed over shared species only. That is a self-reported figure.
- **For Silvasonic:** **Reuse** as a multi-taxa upgrade of the existing BirdNET worker (resample 48 kHz segments to 32 kHz). Measure the Pi 5 runtime first. Enable non-bird labels only once their accuracy for European species is established. How many of the 802 insects are European is unknown.

**Perch 2.0** (Google DeepMind) knows 14,597 species (birds, mammals, amphibians, insects) plus 198 general sound classes from FSD50K; bat recordings were removed from training ([arXiv 2508.04665](https://arxiv.org/abs/2508.04665)). The licence of the weights was not checked in these research notes, hence **Watch** here. The sound classes could mark rain, wind and traffic as quality variables.

**Insects:** [ECOSoundSet](https://arxiv.org/abs/2504.20776) covers 200 orthopteran and 24 cicada species from Northern, Central and Western Europe, explicitly including Germany. The audio is licensed per recording. **Learn** as an evaluation set. [InsectSet459](https://arxiv.org/abs/2503.15074) has a repo without a licence. [EarthChirp](https://ecoevorxiv.org/repository/view/13579/) is a training-free recognizer on frozen Perch 2.0 embeddings, without a GPU, but only as a preprint and with an unknown licence: **Watch**.

**Amphibians:** No deep-learning classifier was found for the common European *Rana*, *Hyla* and *Bufo* choruses. A detector for the European green toad rests on only 34 call sequences ([DOAJ](https://doaj.org/article/3d4feffc41944712a5c7a7d1f94f30c0)). AnuraSet is Neotropical and archived.

**For Silvasonic:**
- Evaluate BirdNET+ V3.0.1 as the cheapest multi-taxa step and check its insect labels against ECOSoundSet (worker upgrade in the v1.3 window).
- Keep the "embeddings once, many heads" architecture open (EarthChirp pattern).
- Until an insect head is available, use a nightly band level in the orthopteran bands from the sound level worker (§2.9) as an activity index. Rain and wind distort it, so it needs the weather data from v1.2.

### 2.9 Sound level and microphone calibration

#### Profile: phonometry

- **What:** Sound level library, formerly PyOctaveBand ([GitHub](https://github.com/jmrplens/phonometry)). It provides A, C and Z weighting, the Fast, Slow and Impulse time weightings, 1/1 and 1/3 octave bands, Leq, SEL, L10/L50/L90 and an SPL calibration with dBFS modes.
- **Stack:** Python ≥3.12 with separate minimum versions for 3.13 and 3.14; the only basis is NumPy and SciPy, without pandas.
- **Licence:** MIT (`MIT AND LicenseRef-EASA-ANP` because of bundled aircraft noise data), so reusable with a notice.
- **Maintenance:** v4.0.1 (2026-11-20), shortly after the rename with v4.0.0. Pin an exact version.
- **Notable:** The README claims Class 1 under IEC 61672-1:2013 and IEC 61260-1:2014 and cites 1,899 conformance tests in CI. This is read from the README only; the test report was not inspected.
- **For Silvasonic:** **Reuse** for a new, expendable `soundlevel` worker. Per segment, it stores LAeq, LCeq, LZeq, LAFmax/min, Ln percentiles and 1/3-octave Leq from the 48 kHz segments in the database. That yields a physical baseline for weather (v1.2) and Parquet (v1.4). LCeq − LAeq is a cheap indicator of low frequencies.

**The scientific value comes from calibration, not from the code.** Class 1 applies only to the DSP chain. Without a calibrated microphone, the values are "dBFS-relative, A-weighted" and must be labeled as such. The conversion is SPL = L_dBFS − S_dBFS + 94 dB. Datasheets give the digital sensitivity as **peak** dBFS: −26 dBFS peak corresponds to −29 dBFS RMS. If the convention is not fixed once, levels shift by ~3 dB ([Analog Dialogue](https://www.analog.com/en/resources/analog-dialogue/articles/understanding-microphone-sensitivity.html)). Wildlife Acoustics tests microphones with a calibrator (94 dB SPL at 1 kHz): above −16 dB, the microphone counts as passed. For ultrasound there is a 40 kHz calibrator with CAL and CHIRP modes ([Mini 2](https://www.wildlifeacoustics.com/uploads/user-guides/html/Mini2_UserGuide/en/oxy_ex-1/topics/411_testing_microphone_sensitivity.html), [Ultrasonic Calibrator](https://www.wildlifeacoustics.com/uploads/user-guides/Ultrasonic-Calibrator.pdf)). According to SONYC, calibrated MEMS microphones reach the accuracy of IEC 61672-1 **Type 2** ([arXiv 1605.08450](https://arxiv.org/abs/1605.08450)). The most that can honestly be claimed is therefore "Type 2-like, not certified".

**Drift is measurably costly.** According to Turgeon et al., the effective detection area shrinks by ~25% at a −5 dBV loss of sensitivity and by ~66% at −20 dBV ([DOAJ](https://doaj.org/article/40af57fadf1b4e0896017b9c7ef95c65)). Without drift control, detection counts are not comparable across seasons.

**In brief:** [DNMS](https://github.com/hbitter/DNMS) (sensor.community, GPL-3.0) shows LAeq/LAmin/LAmax per interval and how to mount an ICS-43434 in a resin-filled tube: **Learn**. [python-acoustics](https://github.com/python-acoustics/python-acoustics) is archived: **Avoid**.

**For Silvasonic:**
- Add calibration fields to the microphone profile (v0.9 schema in `packages/core`, before the v1.0 field trial): `sensitivity_dbfs_at_94db_spl` at a stated gain, date, method, calibrator ID, optionally frequency response and self-noise. Fix the dBFS convention once.
- Offer a calibration procedure without new station hardware: put a 94 dB calibrator on for ~10 s, the worker detects the 1 kHz tone and writes the measured sensitivity into the profile.
- Introduce a drift monitor: compare the nightly L90 per microphone against the first weeks of deployment and alert at a loss of ~5 dB (Controller health).

### 2.10 Multiple microphones and localization

TDOA localization makes hard demands:

- **Receivers:** at least n+2 time-synchronized receivers, so 4 in 2D, with positions accurate to the decimeter. A handheld GPS is not enough.
- **Spacing:** The Kitzes Lab deploys AudioMoth GPS grids with ~50 m spacing ([WILDLABS](https://wildlabs.net/node/20819)).
- **Accuracy achieved:** GPS-synchronized recorders reached 1.87 ± 0.13 m ([Mennill et al. 2012](https://www.cs.mun.ca/~dwilson/download/mennill-et-al-2012%20(1).pdf)), and 27 ± 21.8 m at 500 m spacing ([PMC9077731](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC9077731/)).
- **Time budget (own calculation):** 1 ms of timing error gives ~0.34 m of error in the arrival-time difference. Meter-level accuracy needs ~0.1 ms or better.

The Pi 5's system clock can be disciplined via GPS PPS or PTP; its network interface offers hardware timestamps (`/dev/ptp0`), though the experience reports on this are anecdotal ([austinsnerdythings](https://austinsnerdythings.com/tag/ptp/)). **The unsolved problem is the sample clock:** USB microphones run on their own crystal, so start times taken from the host clock carry buffer jitter and ppm drift. Proven approaches are GPS-synchronized recorders or a PPS pulse in a spare audio channel. Neither fits Silvasonic's setup with one USB microphone per input.

**Tools, in brief:** [OpenSoundscape](https://github.com/kitzeslab/opensoundscape) (MIT, v0.13.2) offers `SynchronizedRecorderArray` with GCC-PHAT and the gillette, soundfinder and least squares algorithms ([tutorial](https://opensoundscape.readthedocs.io/en/latest/tutorials/acoustic_localization.html)). But it pins Python `<3.14` and pulls in torch and pandas, so only **Learn**, as an offline tool in its own environment. [pyroomacoustics](https://github.com/LCAV/pyroomacoustics) and [ODAS](https://github.com/introlab/odas) (both MIT) could estimate directions with a multichannel USB array at one station, without synchronization between nodes: **Watch**. [Bird@Edge](https://github.com/umr-ds/BirdEdge) shows ESP32 nodes at ~0.5 W that stream over Wi-Fi to a hub. That extends coverage but does not enable localization; the repo has no licence, so only **Learn**.

**For Silvasonic:**
- Localization does not belong in v1.x.
- But prepare the schema now: `clock_source` (ntp | gps_pps | ptp), measured offset, station coordinates with accuracy (v0.9). Later TDOA analyses on v1.4 exports then need no migration.
- Evaluate an AudioMoth-style sync sidecar (timestamp ↔ sample counter) as Controller or Recorder metadata, not as a new service.
- Allow network audio sources only with a local buffer per node; that protects Data Capture Integrity. Single-station DOA only after v1.3, and only if a research partner needs it.


## 3. Software building blocks: Python ML, Rust and the web interface

This chapter collects the building blocks from which Silvasonic can build its analysis workers, its data model and its Web-Interface. Three findings carry the chapter:

- **Python 3.14 on aarch64 decides what runs on the station.** ONNX Runtime and LiteRT run there, TensorFlow and several well-known bioacoustics frameworks do not.
- **Rust does not make the Recorder more robust.** The best Rust projects confirm Silvasonic's FFmpeg approach. What is worth reusing is their ideas, not a change of language.
- **The Web-Interface first shows what was heard today**, and diagnostics on a page of their own. At 384 kHz, the spectrogram in the browser hits hard limits.

All licence verdicts are measured against Silvasonic's own licence, **CC BY-NC-SA 4.0**. This follows the general reading of this report and is not legal advice: permissive licences (MIT, BSD, Apache-2.0, ISC, CC0, CC BY 4.0) can be incorporated with a notice. CC BY-NC-SA can be adapted with attribution and stays NC-SA. CC BY-NC is usable but keeps Silvasonic non-commercial. CC BY-SA cannot be relicensed into a BY-NC-SA work. GPL or AGPL code is not taken over, at most run as an unmodified, separate program. LGPL works only as a dynamically linked library. Without a licence file, the rule is: learn only. Some research notes still assumed "Silvasonic has no licence". Their recommendations are reassessed here.

### 3.1 Python 3.14 on aarch64 as a hard limit

Silvasonic's services run on Python 3.14 on the Pi 5. The wheel situation on PyPI on 2026-11-25 therefore decides more than any model quality:

| Package (version, date) | cp314 wheel for Linux aarch64? | Consequence |
|---|---|---|
| [`onnxruntime`](https://pypi.org/project/onnxruntime/) 1.32.0 (2026-11-13), MIT | yes | default runtime for workers |
| [`ai-edge-litert`](https://pypi.org/project/ai-edge-litert/) 2.4.0 (2026-11-20) | yes | second default runtime |
| [`torch`](https://pypi.org/project/torch/) 2.15.0 (2026-10-28) | yes | possible, but heavy |
| [`tensorflow`](https://pypi.org/project/tensorflow/) 2.21.0 (2026-03-06) | **no** | not in station images |
| [`tflite-runtime`](https://pypi.org/project/tflite-runtime/) 2.14.0 (2023-10-03) | **no** | effectively dead |
| [`usearch`](https://pypi.org/project/usearch/), [`sqlite-vec`](https://pypi.org/project/sqlite-vec/), [`lancedb`](https://pypi.org/project/lancedb/) | yes (cp314, `py3-none` or `abi3`) | vector index possible |

Pure Python and compatible with 3.14 are [`perch-hoplite`](https://pypi.org/project/perch-hoplite/) 1.0.2 (`<3.15`), [`soundevent`](https://pypi.org/project/soundevent/) 2.10.0, [`birdnet`](https://pypi.org/project/birdnet/) 1.6.0, `scikit-maad` 1.5.2, `silero-vad` 6.3 and `whombat` 0.9.0.

**Python 3.14 is excluded by:** [`opensoundscape`](https://pypi.org/project/opensoundscape/) 0.13.2, [`bioacoustics-model-zoo`](https://pypi.org/project/bioacoustics-model-zoo/) 0.13.4 and BatDetect2 2.0.0b3 on GitHub (`<3.14`). The stable [`batdetect2`](https://pypi.org/project/batdetect2/) 1.3.1 on PyPI allows `<3.15`.

One detail shows how quickly this changes. The [`birdnet` pyproject](https://github.com/birdnet-team/birdnet/blob/main/pyproject.toml) still guards `ai-edge-litert` with `python_version <= '3.13'` (comment of 2026-05-12). Since the cp314 wheel of 2026-11-20, this guard is obsolete.

A worker container could pin its own interpreter, for instance 3.13. That fits the immutable Tier 2 images (ADR-0013) but splits the toolchain.

**For Silvasonic:**
- Analysis workers build on ONNX Runtime or LiteRT. TensorFlow goes into no station image.
- A 3.13 worker image remains a justified exception (candidate: BatDetect2 2.0 in v1.3) and is recorded in an ADR.
- Before any model choice, check the cp314 aarch64 wheels of the dependencies. They are the first exclusion criterion.

### 3.2 Models and embeddings

#### Profile: Google Perch 2.0

- **What:** a classification and embedding model for many taxa ([arXiv 2508.04665](https://arxiv.org/abs/2508.04665)). It has an EfficientNet-B3 backbone with 12 M parameters. The input is 5 s windows at 32 kHz mono, the output a 1536-dimensional embedding. It knows 14,795 classes, including 198 FSD50K sound classes.
- **Training data:** 1,542,778 recordings, including **33,859 from the Tierstimmenarchiv (Animal Sound Archive)** ([arXiv HTML](https://arxiv.org/html/2508.04665)). This points to good European coverage, but it is only an inference from the data.
- **Benchmarks:** compared with Perch 1.0, the BirdSet AUROC rises from 0.839 to 0.908 and the BEANS accuracy from 0.809 to 0.840. The paper contains no comparison with BirdNET.
- **Stack:** The [Google repo](https://github.com/google-research/perch) itself warns that `pip install` probably does not work, and points to perch-hoplite. Usable exports come from third parties:
  - a community LiteRT version ([HF ernensbjorn/perch-v2-int8-tflite](https://huggingface.co/ernensbjorn/perch-v2-int8-tflite))
  - an ONNX conversion ([HF justinchuby/Perch-onnx](https://huggingface.co/justinchuby/Perch-onnx))
  - wrappers in the bioacoustics-model-zoo
  - ESP's FastAPI server [`perch2-server`](https://github.com/earthspecies/perch2-server) (Apache-2.0)
- **Licence:** The code is Apache-2.0. For the weights, only the community card states Apache-2.0. The Kaggle page could not be read, so the weights licence is **unconfirmed**. If Apache-2.0 holds, the weights can be incorporated with a notice.
- **Pi suitability (third-party benchmark of the community conversion, not by Google):** measured on a Pi 5 with 8 GB and 4 threads.

  | Variant | Size | p50 per 5 s window | p95 |
  |---|---|---|---|
  | Original | 409 MB | 435 ms | 534 ms |
  | fp16 | 205 MB | 384 ms | 477 ms |
  | int8 | 105 MB | 299 ms | 405 ms |

  The RAM values are only estimates for an RPi 4. Values for a single thread are missing. It is also open whether the TFLite version needs the Flex delegate: a [CEUR paper](https://ceur-ws.org/Vol-4283/paper321.pdf) claims so, the HF card does not.
- **Notable:** The authors stress that embeddings can be "computed once and reused".
- **Recommendation: Reuse** as a second analysis worker ("Embedder") next to BirdNET, via LiteRT or ONNX. This concerns the analysis workers, v0.9 (embedding storage), and v1.3 and v1.4 (reclassification, export).

An estimate from the third-party figures, not measured: one microphone yields 17,280 non-overlapping 5 s windows per day. At 0.30–0.44 s per window, Perch 2.0 needs about 1.4–2.1 h of 4-thread compute time per day, roughly 6–9% of the Pi 5 CPU. A float32 embedding takes 6,144 bytes. That comes to about 106 MB per day and microphone, roughly 39 GB per year. With float16 this halves.

#### Profile: the official `birdnet` package

- **What:** the BirdNET team's inference package ([birdnet](https://github.com/birdnet-team/birdnet)), MIT, v1.6.0 of 2026-11-24. By default it runs the 3.0 models via ONNX, without any TensorFlow. `onnxruntime` is a base dependency; TF and LiteRT are optional.
- **Licence:**
  - The acoustic model V3.0 (BirdNET+ V3.0, Zenodo v3.0.1 of 2026-11-19) is under **Apache-2.0 with an [Acceptable Use Policy](https://github.com/birdnet-team/model-converter/blob/main/ACCEPTABLE_USE.md)** ([MODEL_LICENSE](https://github.com/birdnet-team/model-converter/blob/main/MODEL_LICENSE.md)).
  - V2.4 and older models remain CC BY-NC-SA 4.0. They are already listed in Silvasonic's `LICENCE`.
  - The 2025 developer previews had different terms (CC BY-SA).
- **Pi suitability:** 3.14-capable, ONNX backend. Silvasonic's own Pi 5 latencies under worker limits are missing.
- **Recommendation: Reuse** for the existing BirdNET worker, right away. Switching to V3.0 via ONNX removes the TF dependency. The maintainer should read the AUP text, and `LICENCE` gets an entry for V3.0. According to [birdnet-onnx](https://github.com/tphakala/rust-birdnet-onnx), V3.0 yields 1280-dimensional embeddings. That makes it an embedder itself.

#### In brief: further models and frameworks

- **[OpenSoundscape](https://github.com/kitzeslab/opensoundscape) and [bioacoustics-model-zoo](https://github.com/kitzeslab/bioacoustics-model-zoo)** (MIT, Kitzes Lab): The zoo wraps HawkEars, Perch V1/V2, BirdNET, BatDetect2, BirdSet models, YAMNet and others behind a uniform `predict`/`embed`/`train` API. Both exclude 3.14 and pull in TF or torch. **Learn:** The API is a good model for a `ModelAdapter` protocol in Silvasonic.
- **[BatDetect2](https://github.com/macaodha/batdetect2)** (v1.3): It detects and classifies echolocation calls with bounding boxes. 2.0.0b3 (2026-08-08) depends on `soundevent`, `torch` and `torchaudio` and requires `<3.14`.
  - According to [LICENSE.md](https://github.com/macaodha/batdetect2/blob/main/LICENSE.md), the licence is **CC BY-NC 4.0** for code and weights.
  - **Silvasonic's `LICENCE` listed BatDetect2 as CC BY 4.0 and was corrected to CC BY-NC 4.0 on 2026-12-02.**
  - Under CC BY-NC-SA, BatDetect2 is usable but keeps Silvasonic non-commercial. That is the case anyway.
  - **Reuse** in v1.3, with a 3.13 worker image or the 1.3.1 line.
- **Earth Species Project:** [NatureLM-audio](https://huggingface.co/EarthSpeciesProject/NatureLM-audio) builds on Llama-3.1-8B and is not fit for the Pi. All `esp-aves2` checkpoints of [AVEX](https://github.com/earthspecies/avex) are CC BY-NC-SA 4.0. Licence-wise this fits Silvasonic, technically it does not: the `avex` library targets Python 3.11–3.13. **Learn:** benchmarks and the "model as a FastAPI service" pattern (`perch2-server`, `birdnet-server`).
- **[BirdSet](https://github.com/DBD-research-group/BirdSet)** (code BSD-3, [HF dataset](https://huggingface.co/datasets/DBD-research-group/BirdSet) CC BY-NC 4.0), **[bacpipe](https://github.com/bioacoustic-ai/bacpipe)** (Apache-2.0, embedder comparison) and [BEANS-Next](https://github.com/earthspecies/beans-next) (Apache-2.0): **Learn**, for model selection on the workstation.
- **[Koogu](https://github.com/shyamblast/Koogu) and [ANIMAL-SPOT](https://github.com/ChristianBergler/ANIMAL-SPOT)** (both GPL-3.0): barely maintained, last Koogu release 2023-08. **Avoid.** ketos could not be found on GitHub.

#### Model licences against CC BY-NC-SA 4.0

| Model | Licence | Consequence for Silvasonic |
|---|---|---|
| BirdNET+ V3.0 | Apache-2.0 + AUP | can be incorporated with a notice; check the AUP |
| BirdNET V2.4 and older | CC BY-NC-SA 4.0 | adaptable with attribution, stays NC-SA |
| Perch 2.0 | Apache-2.0 (community card, unconfirmed) | can be incorporated; verify on Kaggle |
| BatDetect2 | CC BY-NC 4.0 | usable, keeps Silvasonic non-commercial; `LICENCE` listed it as CC BY 4.0 and was corrected to CC BY-NC 4.0 on 2026-12-02 |
| BSG-BATS (in BirdNET-Go) | CC BY 4.0 (code and weights, also tphakala's ONNX conversion) | can be incorporated with attribution |
| BSG Finnish Birds | BSG-NC-1.0 | its own NC licence; check the text |
| BattyBirdNET | CC BY-NC-SA 4.0 (according to [birda](https://github.com/tphakala/birda)) | like BirdNET V2.4 |
| BirdNET geomodel v3.0.2 | CC BY-SA 4.0 (according to [birda](https://github.com/tphakala/birda)) | cannot be relicensed into a BY-NC-SA work |
| ESP AVES2, NatureLM-audio | CC BY-NC-SA 4.0 | fits licence-wise, technically unsuitable |
| BirdSet data | CC BY-NC 4.0 | usable offline, keeps NC |

**For Silvasonic:**
- Switch the BirdNET worker to `birdnet` ≥1.6 with the V3.0 model via ONNX now (analysis workers).
- Benchmark a Perch 2.0 embedder on LiteRT or ONNX as a candidate, on Silvasonic's own hardware under the real limits (ADR-0020).
- `LICENCE` listed BatDetect2 as CC BY 4.0 and was corrected to CC BY-NC 4.0 on 2026-12-02. Add V3.0 (Apache-2.0 + AUP) to it.
- Do not bundle the geomodel (CC BY-SA 4.0) without checking it.

### 3.3 Data model precedents for v0.9 and v0.11: perch-hoplite, soundevent, Whombat

#### Profile: perch-hoplite

- **What:** "a system for storing large volumes of embeddings" with vector search and active learning ([README](https://github.com/google-research/perch-hoplite)). Its modules are `db`, `agile`, `zoo`, `taxonomy` and `geofence`.
- **Stack:** Python `>=3.10,<3.15`, `numpy>=2.0`, `usearch>=2.17`. TF and JAX are optional extras.
- **Licence:** Apache-2.0, so it can be incorporated.
- **Maintenance:** v1.0.2 (2026-06-24), main 1.0.4, push on 2026-11-25.
- **Notable** ([db README](https://github.com/google-research/perch-hoplite/blob/main/perch_hoplite/db/README.md), [datatypes.py](https://github.com/google-research/perch-hoplite/blob/main/perch_hoplite/db/datatypes.py)):
  - SQLite holds only IDs; the vectors live in a USearch index.
  - The tables are `deployments`, `recordings`, `windows`, `annotations` and `hoplite_metadata`. The latter states which model produced the vectors.
  - Labels are `POSITIVE`, `NEGATIVE` or `UNCERTAIN`, plus a `provenance` string (annotator or model ID).
  - Exact brute-force search suffices up to about 1 million embeddings. Inner product is recommended because it handles overlapping calls better.
  - The accompanying agile modelling paper builds new recognizers "in under an hour" ([arXiv 2505.03071](https://arxiv.org/abs/2505.03071)).
- **Pi suitability:** The database side is pure Python. The TF-based training needs ≤3.13 and belongs on the workstation.
- **Recommendation: Learn** (schema); use the library offline only. This concerns v0.9 (schema) and v0.11 ("find similar").

#### Profile: soundevent

- **What:** a pydantic v2 data model for bioacoustic annotations ([Data Schemas](https://mbsantiago.github.io/soundevent/data_schemas/)). It is built in layers:
  - descriptors: User, Term, Tag, Feature, Note
  - audio: Recording, Dataset
  - acoustic objects: Geometry, SoundEvent, Sequence, Clip
  - annotation: including AnnotationTask and AnnotationProject
  - prediction: including `ModelRun`
  - evaluation
- **Stack:** Python ≥3.10, dependencies `pydantic>=2.0` and `email-validator` ([pyproject](https://github.com/mbsantiago/soundevent/blob/main/pyproject.toml)). That matches Silvasonic's stack exactly.
- **Licence:** MIT, can be incorporated.
- **Maintenance:** v2.10.0 of 2025-12-08. The docs warn "under active development, use with caution".
- **Notable:** Every object carries a 128-bit UUID. Data from several sources can thus be merged without duplicates. BatDetect2 2.0 builds on soundevent.
- **Recommendation: Reuse** at the API and export boundary, for example as an AOEF export. The core schemas in `silvasonic.core.schemas` adopt the terms but do not depend on the library (AGENTS.md §8).

#### Profile: Whombat

- **What:** a browser tool for managing recordings and annotation projects and for **reviewing ML predictions** ([Paper, MEE 2025](https://discovery.ucl.ac.uk/id/eprint/10202760/1/BalvaneraWhombat.pdf)). The case studies are British bats and birds of the Pacific Northwest.
- **Stack:** the same backend as Silvasonic ([back/pyproject.toml](https://github.com/mbsantiago/whombat/blob/main/back/pyproject.toml)): FastAPI, `fastapi-users[sqlalchemy]`, Alembic, `aiosqlite` and `soundevent[all]`. The frontend is Next.js.
- **Licence:** **GPL-3.0**. No code is taken over; at most, Whombat is run unmodified as a separate program.
- **Maintenance:** v0.9.0 (2026-05-13), push on 2026-11-24.
- **Recommendation: Learn.** The ORM is a working SQLAlchemy mapping of soundevent onto SQLite and is worth reading. Silvasonic exchanges data via soundevent files.

#### Proposal for v0.9 (derived from the research notes, not a sourced design)

| Table | Content |
|---|---|
| `model` | Name, version, SHA-256 of the weights, SPDX licence, input rate, window and hop, embedding dimension, version of the label set |
| `analysis_run` | UUID, model, the worker's image digest, config hash, start and end, status (corresponds to soundevent's `ModelRun`) |
| `window` | UUID, recording, start and end offset |
| `embedding_ref` | Window, model, file and row index in one vector file per model |
| `prediction` | Geometry (time interval or bounding box), taxon tag, score, run |
| `annotation` | `label_type` positive/negative/uncertain, provenance (user or run UUID), timestamp |

The vectors stay **outside the station's SQLite file** (ADR-0037). They go into an append-only file per recording day and model, for instance float16 `.npy` or Parquet, plus an optional USearch index rebuilt offline. That way a worker crash never damages the database, and the Parquet export in v1.4 can take embeddings along. [USearch](https://github.com/unum-cloud/usearch), [sqlite-vec](https://github.com/asg017/sqlite-vec) (still alpha) and [LanceDB](https://github.com/lancedb/lancedb) have aarch64 wheels. There is no Pi comparison. Silvasonic's own measurement decides here.

**For Silvasonic:**
- Separate prediction and annotation: a review verdict never overwrites the machine output (v0.9).
- Every object gets a UUID. That fits the global identifiers from ADR-0033.
- Store model and run provenance with every result. Any later model then becomes a cheap re-scoring of stored embeddings, without new audio analysis.
- Offer an AOEF or soundevent export (v1.4). Whoever wants to can then continue reviewing in Whombat or train BatDetect2, without Silvasonic linking GPL code.

### 3.4 Privacy and noise filters

The most instructive field report is a 2026 one from [Sage Continuum](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge):

- YAMNet runs via `ai_edge_litert` on an aarch64 CPU (Jetson AGX Thor), without a GPU.
- A `RedactionGate` works with hysteresis, 1.5 s of pre-roll and 0.75 s of post-roll. About 1 s of protection after an utterance is recommended.
- The default errs on the side of redacting too much rather than too little. Speech windows are **zeroed before storage**. Sage rejects comfort noise because it distorts the bioacoustic findings. Every redaction is logged as an `audio.redacted` event.
- According to Sage, BirdNET's own Human classes do not reliably detect real speech.
- The report states neither precision nor recall; the tuning set comprised three clips.

Further evidence:

- **Kirigami** ([CMU](https://hcii.cmu.edu/news/kirigami-protecting-audio-privacy)), a binary on-device speech filter, suppresses speech recognition (101.40% WER) and keeps activity recognition at 76.0%. Its aggressive setting, however, also cuts off non-speech.
- A band-stop from about 80 Hz to 3 kHz destroys other information. And speech made unintelligible does not guarantee that no speech information can be extracted any more ([arXiv 2308.04960](https://arxiv.org/abs/2308.04960)).
- **[Silero VAD](https://github.com/snakers4/silero-vad)** (MIT, v6.3 of 2026-11-23) has a JIT model of about 2 MB, works at 8 or 16 kHz and, according to the project, needs under 1 ms per 30 ms chunk on one thread. ONNX runs via `onnxruntime`. A README badge contradictorily states CC BY-NC 4.0; the LICENSE file says MIT.
- **[YAMNet](https://github.com/tensorflow/models/tree/master/research/audioset/yamnet)** is under Apache-2.0 according to TF models (to be verified) and is also available compiled for Hailo.
- **[birdsong](https://github.com/dburman/birdsong/blob/main/docs/DECISIONS.md)** discards windows with a human voice together with the neighbouring windows, following BirdNET-Pi's rank rule.
- **Rain and wind:** A random forest on acoustic indices and MFCCs reaches AUC 0.9881 ([arXiv 1804.05502](https://arxiv.org/abs/1804.05502)). Rain and wind models have also been trained with MERRA-2 reanalyses as weak labels ([arXiv 2309.16867](https://arxiv.org/abs/2309.16867)). No precision or recall values for YAMNet or Silero in the field were found.

What follows for Silvasonic: the Recorder must never block. Redaction is therefore a downstream, expendable worker. It zeroes speech spans in the *derived* 48 kHz segments and writes a `redaction` row with span, model, threshold and run. What happens to the raw file at the native rate is a policy and legal question. A retention rule such as "delete raw files with a speech flag first" would leave the Recorder untouched.

**For Silvasonic:**
- Build a privacy worker with two independent gates: YAMNet "Speech" via LiteRT and Silero VAD. With hysteresis, a default of "better to redact too much", and every redaction logged.
- Do not rely on BirdNET's Human class.
- Decide the raw file policy (zeroed, deleted or deleted first) in an ADR. This is part of the data protection question of the field test before v1.0.
- Use the weather data from v1.2 as weak labels for a rain and wind classifier. Down-weight detections during rain instead of discarding them.

### 3.5 Acoustic indices with scikit-maad and their explanatory power

[scikit-maad](https://github.com/scikit-maad/scikit-maad) (BSD-3, v1.5.2 of 2026-02-13, pure Python) provides the usual indices:

- ACI, ADI, AEI, BI and NDSI
- spectral and temporal entropy
- batch functions such as `all_spectral_alpha_indices` ([Features](https://scikit-maad.github.io/features.html))
- level functions such as `wav2leq` with the calibration parameters `gain`, `sensitivity`, `Vadc` and `dBref` ([SPL](https://scikit-maad.github.io/spl.html))

The runtime on the Pi 5 is unmeasured.

What such indices can express is limited:

- The meta-analysis by Alcocer et al. 2022 (364 effect sizes from 34 studies) confirms that indices capture alpha diversity only to a limited degree. It warns in particular against using them as a single predictor ([PubMed](https://pubmed.ncbi.nlm.nih.gov/35978471/)).
- A later meta-analysis on latitude reports r = 0.32 ([XJTLU](https://scholar.xjtlu.edu.cn:443/en/publications/the-effect-of-latitude-on-the-efficacy-of-acoustic-indices-to-pre)). It is known only from a search summary.
- Bradfer-Lawrence et al. 2019 recommend at least 120 h of continuous recording per site and a selection of several indices ([Durham](https://durham-repository.worktribe.com/output/1289808)). Silvasonic records continuously and meets this automatically.

Of interest for the Web-Interface are **Long-Duration False-Colour spectrograms** (LDFC, [Towsey et al. 2018](https://www.wildlifeacoustics.com/uploads/backgrounds/Towsey-et-al-2018-Long-duration-false-colour-spectrograms.pdf)). Three indices per minute are mapped to red, green and blue, so 24 h fit into one screen width. QUT's C# implementation [audio-analysis](https://github.com/QutEcoacoustics/audio-analysis) (Apache-2.0) has been dormant since 2023. There is a [Python reimplementation](https://github.com/sarabsethi/false_colour_index_spectrogram).

**For Silvasonic:**
- Build an expendable index worker with scikit-maad (**Reuse**). Per minute, it computes Leq as well as ACI, ADI, AEI, BI, NDSI and entropy from the 48 kHz stream.
- Label the values as soundscape descriptors, never as a biodiversity measure.
- Store the parameters with every value (FFT size, bands, version of scikit-maad), plus a calibration flag: dBFS or calibrated dB SPL.
- The indices serve v1.2 (weather correlation) and v1.4 (Parquet) at the same time, and act as features for rain and wind filters. They also produce the LDFC day image for the Web-Interface (§ 3.9).

### 3.6 Edge runtimes and accelerators

- **[LiteRT](https://github.com/google-ai-edge/LiteRT)** is the successor of TensorFlow Lite, Apache-2.0 and very active. `ai-edge-litert` 2.4.0 has cp314 aarch64 wheels.
- **ONNX Runtime** 1.32.0 (MIT) also has cp314 aarch64 wheels and is the default backend of BirdNET 3.0.
- **[Raspberry Pi AI HAT+ 2](https://www.raspberrypi.com/news/introducing-the-raspberry-pi-ai-hat-plus-2-generative-ai-on-raspberry-pi-5/)** (2026-01-15): Hailo-10H with 40 TOPS (INT4) and 8 GB RAM, $130, only for the Pi 5. For vision it is roughly on a par with its 26 TOPS predecessor; existing models must be recompiled.
- **[Hailo Model Zoo](https://github.com/hailo-ai/hailo_model_zoo/blob/master/docs/public_models/HAILO8L/HAILO8L_audio_classification.rst):** There, YAMNet reaches 13,405 FPS (batch 1) on the Hailo-8L. That is a **vendor figure, measured on an Intel i5 host over PCIe Gen3 x4, not on the Pi**. A forum user reports that the AI HAT rejected YAMNet because its inputs are restricted to images ([Hailo forum](https://community.hailo.ai/t/raspberry-pi-ai-hat-disappointment/18099/8)). The zoo's mel patch (96×64×1) is exactly the workaround: the spectrogram is computed on the CPU.
- **Licences at Hailo:** `libhailort` and `pyhailort` are MIT. The GStreamer plugin `hailonet` is LGPL-2.1+ and may only be linked dynamically ([hailort](https://github.com/hailo-ai/hailort)).

The third-party figures imply: Perch already runs faster than 10× real time on the CPU. An NPU only pays off with many channels or heavy SED models, and for those there is no audio zoo.

**For Silvasonic:**
- CPU inference with ONNX Runtime or LiteRT is the default (**Reuse**).
- Hailo stays at **Watch**: re-check only with many microphones or heavy models.
- Measure latency, RAM and the Flex question for Perch 2.0 and BirdNET 3.0 on Silvasonic's own Pi 5, under the real limits (`cpus`, `memory`, `oom_score_adj`), before a worker is locked in.

### 3.7 Rust: building blocks, bioacoustics projects and when Rust pays off

#### Building blocks at a glance

| Building block | Licence | Status and finding | Verdict |
|---|---|---|---|
| [cpal](https://github.com/RustAudio/cpal) | Apache-2.0 | See the explanation below the table | **Avoid** for the Recorder |
| [alsa-rs](https://github.com/diwic/alsa-rs) | Apache-2.0/MIT | 0.12.1 (2026-07-31); basis of cpal and CamillaDSP | Watch (shadow experiment only) |
| [flacenc](https://github.com/yotarok/flacenc-rs) | Apache-2.0 | 0.5.1, 42 stars; real SIMD only on nightly; the project's own benchmark with music on an unknown machine | Avoid (archive path) |
| [opus](https://github.com/SpaceManiac/opus-rs) | MIT/Apache-2.0 | binds libopus, the same library as FFmpeg; no pure Rust encoder found | Avoid (no gain) |
| [rustfft](https://github.com/ejmahler/RustFFT), [realfft](https://github.com/HEnquist/realfft), [rubato](https://github.com/HEnquist/rubato) | MIT/Apache-2.0 | mature (38.7 / 21.7 / 16.6 million downloads) | Watch (for PyO3) |
| [ort](https://github.com/pykeio/ort) | MIT/Apache-2.0 | 2.0.0-rc.15, still a release candidate; a static ONNX Runtime costs about 50 MB | Watch |
| [tract](https://github.com/sonos/tract) | MIT/Apache-2.0 | pure Rust; does not load the standard BirdNET `.tflite`; the ONNX version of BirdNET V3.0 uses STFT, which tract cannot execute | Watch |
| [PyO3](https://github.com/PyO3/pyo3) + [maturin](https://github.com/PyO3/maturin) | MIT/Apache-2.0 | 0.30.1; CPython ≥3.9 including 3.14t, abi3t wheels | Watch |
| [spectrograms](https://github.com/jmg049/Spectrograms) | MIT | Rust with Python bindings, GIL-free, streaming; 19 stars | Watch |
| [sd-notify](https://github.com/lnicola/sd-notify) | MIT/Apache-2.0 | the `NOTIFY_SOCKET` protocol is trivial from Python too | Avoid (unnecessary) |

On cpal: v0.18.2 appeared on 2026-08-16. Only 0.18.0 fixed hangs on overruns, timestamps running backwards after xrun recovery and an overflow of the poll timeout after about 24 days ([CHANGELOG](https://github.com/RustAudio/cpal/blob/master/CHANGELOG.md)). Since that version, cpal prefers PipeWire, then PulseAudio, then ALSA. The ARM sample rate bug [#422](https://github.com/RustAudio/cpal/issues/422) has been open since 2020.

Copyleft traps: [sonogram](https://github.com/psiphi75/sonogram) (GPL-3.0+) and [CamillaDSP](https://github.com/HEnquist/camilladsp) (GPL-3.0) are not code sources. The `systemd` crate (LGPL-2.1+) would only be an option if linked dynamically. There is also a kernel detail: ALSA has known the rates 352.8 and 384 kHz only since a [patch from 2019](https://lkml.indiana.edu/hypermail/linux/kernel/1908.3/03967.html). Drivers without these flags reject 384 kHz.

#### Profile: dburman/birdsong, the closest design relative

- **What:** a single Rust binary for a Pi and a USB microphone that needs only `ffmpeg` and the models ([birdsong](https://github.com/dburman/birdsong)). Inference runs in tract, `unsafe` is forbidden, and there is no FFI at all.
- **Licence:** MIT, so it can be incorporated. Its value, however, lies in the ideas, not in the Rust code.
- **Maintenance:** v0.2.0 of 2026-11-06, 0 stars. The project is new and untried, but documented in exemplary fashion.
- **Notable** (from the [DECISIONS.md](https://github.com/dburman/birdsong/blob/main/docs/DECISIONS.md)):
  - **Time model:** The first USB microphone ran 140 ppm too slow, about 12 s per day. Frames are therefore stamped by **sample count from an anchor**, not by read time. Re-anchoring happens only once the drift reaches 2 s. An offset of more than 1 s becomes an explicit `Gap` event.
  - **Capture:** All inputs run through an `FfmpegSource`. cpal was rejected.
  - **Backpressure:** an inference queue of 4 chunks. When it is full, live sources drop the oldest chunk, counted and logged. Control markers are never dropped.
  - **Golden tests:** The logit tolerance is below 0.05 with an identical top-1, and a 15 s fixture is checked in. On 317 clips from a BirdNET-Pi station, birdsong reported the same species every time (median confidence difference 0.0004).
- **Pi suitability (the project's own measurements, Pi 4, one core, tract):** BirdNET V2.4 needs 224 ms per 3 s window (209 MiB). Perch v2 regional needs 1.7 s per 5 s (245 MiB), Perch v2 full 2.7 s per 5 s (1.1 GiB).
- **Recommendation: Learn.** The time model belongs in the Recorder and the Processor's index, the golden tests in the BirdNET worker.

#### Profile: tphakala/birda and birdnet-onnx

- **What:** [`birdnet-onnx`](https://github.com/tphakala/rust-birdnet-onnx) (MIT, 2.0.0-rc.19 of 2026-11-24) is an ort-based library for BirdNET v2.4, BirdNET v3.0, Perch v2 and BSG Finland. It recognizes the model by its tensor shapes and calibrates regional Perch logits. [`birda`](https://github.com/tphakala/birda) (MIT, v1.8.1, 43 stars) is the CLI on top of it. It additionally handles BattyBirdNET at 256 kHz with 0.5625 s windows and filters by geomodel.
- **Outputs:** CSV, **Parquet**, Raven, Audacity, Kaleidoscope, JSON and streaming NDJSON for automation.
- **Licence:** The code is MIT and can be incorporated. The models keep their own licences (table in § 3.2).
- **Recommendation: Watch.** birda can be called as a subprocess for a batch re-analysis, and polars reads the results as Parquet. That would need no Rust code in the repository. This is of interest for BattyBirdNET (v1.3) and as a Parquet schema for comparison (v1.4).

#### In brief: further Rust and Go stations

- **[BirdNet-Behavior](https://github.com/tomtom215/BirdNet-Behavior)** (CC BY-NC-SA 4.0, v0.19.0) is a Rust rewrite of BirdNET-Pi.
  - Licence-wise, the code could be adapted with attribution. For Silvasonic's Python stack, however, only the ideas count.
  - It records via `arecord` as a subprocess and warns that a `plughw:` microphone is an **exclusive** device.
  - It measures third-octave band levels per ISO 266, applies A-weighting per IEC 61672, makes encrypted backups to S3 or SFTP and ships SLSA provenance together with a CycloneDX SBOM.
  - The binary is about 100 MB and needs glibc ≥ 2.39.
  - **Learn.**
- **BirdNET-Go**, by contrast, records in-process, via a *patched fork* of malgo/miniaudio. Its router gives every consumer a bounded inbox: a slow consumer loses frames instead of slowing down the recording, and the losses are counted and reported ([ARCHITECTURE.md](https://github.com/tphakala/birdnet-go/blob/main/ARCHITECTURE.md)). **Learn.**
- **CamillaDSP** (GPL-3.0) shows that Rust with `alsa` handles 192 kHz on the Pi: according to its README, FIR filters on 8 channels on a Pi 4. Worth learning from is its "Rate Adjust" against clock drift. No code.
- **Gaps:** The research found no Rust port of BatDetect2, no Rust library for acoustic indices and no mature Rust bat detector.

#### When Rust pays off and when it does not

- **Not in the Recorder.** Two independent Rust stations deliberately record via FFmpeg or `arecord`, and cpal has been credible for 24/7 operation only since 0.18.0. A Rust capture would put new code on the most protected path.
- **Not for codecs, watchdog, MQTT or Parquet.** The codecs are either the same C libraries as in FFmpeg or young code. For the rest, Python, systemd and polars suffice.
- **Perhaps for v0.11 spectrograms:** a small PyO3 crate on realfft, but only once the CPU contention alongside the Recorder has been measured. NumPy first.
- **The costs:** a second toolchain in the Copier template, in the `just` gate and in CI (aarch64 cross-builds). On top of that, FFI with C++ (ort, still RC) and two ecosystems in a one-person project. The maintainer's scope rule argues against Rust as long as there is no measured bottleneck.
- **Should experiments happen after all:** as a shadow capture on a lab station, with `alsa` directly and an explicit ALSA host. The 384 kHz negotiation is tested on the real USB microphones, and xruns, gaps and drift are compared over weeks.

**For Silvasonic:**
- FFmpeg stays in the Recorder. No Rust capture daemon in the production path.
- Adopt birdsong's time model in Python: timestamps by sample count, explicit gap records and a drift metric per microphone in the index (Recorder, Processor, v1.4).
- Adopt BirdNET-Go's routing rule: bounded queues that drop instead of blocking, for worker access and the live tap in v1.1.
- Create golden test fixtures for the BirdNET worker and later for BatDetect.
- Use Rust only indirectly, via Python packages with a Rust core (polars today, possibly `spectrograms`).

### 3.8 Web interface: everyday view before diagnostics

All comparable products start with "what was heard today":

- **BirdWeather** shows species lists with counts and a soundscape clip per detection ([API](https://app.birdweather.com/api/v1)).
- **Haikubox** has a feed per species, "low/medium/high" confidence filters and push notifications for new species ([App Store](https://apps.apple.com/us/app/haikubox/id1598139196)).
- **Merlin** shows a live list with photos and, when tapped, jumps to the spot in the recording. Cornell itself calls the suggestions a starting point for checking ([All About Birds](https://www.allaboutbirds.org/news/whats-that-bird-song-merlin-bird-id-can-tell-you/)).
- **Arbimon** separates exploring (Visualizer) from validating ([Help](https://help.rfcx.org/arbimon/explore/visualize-recordings-as-spectrograms/)).

#### Profile: BirdNET-Go's Svelte 5 frontend

- **What:** the interface of the most active bird station. It covers dashboard, detections, review, analytics, an HLS live stream with a live spectrogram, settings, system health, PWA and 16 UI languages. The old HTMX interface has been removed ([Releases](https://github.com/tphakala/birdnet-go/releases)).
- **Stack:** Svelte 5.57, Tailwind 4, Vite 8, d3 7, hls.js 1.7, MapLibre, xterm, Vitest and Playwright with axe-core ([package.json](https://github.com/tphakala/birdnet-go/blob/main/frontend/package.json)).
- **Licence:** CC BY-NC-SA 4.0 (GitHub shows NOASSERTION), so **the same licence as Silvasonic**. Adaptation is possible with attribution and a note of changes. Every file taken over names its origin, and the component list in `LICENCE` grows with it.
- **Maintenance:** push on 2026-11-25, release 20261122, about 2.5k stars.
- **Notable:**
  - The [`DailySummaryCard`](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/features/dashboard/components/DailySummaryCard.svelte) is a heatmap of species × hours with a daylight row for sunrise and sunset. It has a "Less → More" legend, a fixed saturation (`MAX_HEAT_COUNT: 50`, 9 levels) and clickable cells. The columns collapse responsively: hourly from 1024 px, two-hourly from 480 px, six-hourly below that.
  - Diagnostics live in views of their own ([Views](https://github.com/tphakala/birdnet-go/tree/main/frontend/src/lib/desktop/views)): `SystemHealth`, `System`, terminal, notifications. The review sits in a "Quality" tab of its own.
  - The live input level meter, by contrast, is on the everyday screen.
- **Recommendation: Learn**, adapt selectively, for the v0.11 dashboard, Birds, the review and Livesound in v1.1. The Tailwind 4 classes have to be adapted to Silvasonic's themes. Do not adopt the `DashboardEditMode` (freely arrangeable dashboards): it contradicts the principle "good defaults, no modes".

Home Assistant supplies a warning sign. There, users build their own dashboards from `/api/v2/analytics/species/daily`, and one reported that the daily summary had not been working for weeks ([HA forum](https://community.home-assistant.io/t/displaying-birdnet-go-detections/713611/56)). Aggregate endpoints need tests.

**For Silvasonic:**
- The dashboard `/` becomes the "today at this station" page. It shows:
  1. a **continuity strip per Recorder** over 24 h (recorded, gap, restart). No consumer product shows this, but it is the number an operator acts on.
  2. the day grid of species × hour with fixed saturation and a legend
  3. the latest detections with a play button
  4. new or first-of-the-year species
  5. the **time until storage is full** ("N more days at the current rate")
- CPU, RAM, SSD and uptime move to a System page. The footer with the status strip links there.

### 3.9 Spectrograms: client or server, and the limit at 384 kHz

**Archives and annotation tools render on the server**, namely as PNG for an explicit time window, with a cache and hard length limits:

- **BirdNET-Go** renders clips natively in Go. Beforehand, it checks whether the file is complete and decodable. Images are kept even when retention deletes the audio ([spectrogram_retained.go](https://github.com/tphakala/birdnet-go/blob/main/internal/api/v2/media/spectrogram_retained.go)).
  - Its pre-renderer is a worker pool that does not block detection ([prerenderer.go](https://github.com/tphakala/birdnet-go/blob/main/internal/spectrogram/prerenderer.go)). A job holds about 4 MB of PCM. If the queue is full, the job is dropped and the image is generated later on demand.
  - The render threads run at a raised nice value. Parallel renders are limited by a **byte budget**, not by a job count ([native_budget.go](https://github.com/tphakala/birdnet-go/blob/main/internal/spectrogram/native_budget.go)).
  - For the dynamic range there are three presets of 80, 100 and 120 dB.
- **Whombat** serves PNG per `start_time`/`end_time` and computes only visible sections ([Guide](https://github.com/mbsantiago/whombat/blob/main/back/docs/user_guide/guides/spectrogram_display.md)).
- **[baw-server](https://github.com/QutEcoacoustics/baw-server/blob/master/config/settings/default.yml)** (Ecosounds, Apache-2.0) caches spectrograms and audio excerpts. Spectrograms are limited to 180 s, audio excerpts to 300 s.

**On the client**, drawing is done by [wavesurfer.js](https://github.com/katspaugh/wavesurfer.js) (BSD-3-Clause):

- It decodes the whole file as an `AudioBuffer`, by default with `sampleRate` **8000** ([wavesurfer.ts](https://github.com/katspaugh/wavesurfer.js/blob/main/src/wavesurfer.ts)). The spectrogram then ends at 4 kHz, which is useless even for birds.
- Version 8 is current: 8.0.0 of 2026-09-23, 8.1.1 of 2026-11-24. It brings `rendering: 'windowed'` with a 256 MB segment cache, an FFT in a Web Worker and a `destroy()` that frees the AudioBuffer. Superseded loads end with `AbortError` ([8.0.0 notes](https://newreleases.io/project/github/katspaugh/wavesurfer.js/release/8.0.0)).
- Silvasonic's committed ADR-0021 still names 7.x.

**The browser's limits:**

- The Web Audio specification guarantees only 8–96 kHz ([Issue #2649](https://github.com/WebAudio/web-audio-api/issues/2649)). In its source code, Chromium accepts up to 768 kHz ([audio_utilities.cc](https://github.com/chromium/chromium/blob/main/third_party/blink/renderer/platform/audio/audio_utilities.cc)), and so does Gecko ([WebAudioUtils.h](https://github.com/mozilla/gecko-dev/blob/master/dom/media/webaudio/WebAudioUtils.h)). No value was found for WebKit.
- A calculation from the research notes: 384 kHz × 4 bytes × 60 s is about 92 MB per minute. A 10 min ultrasonic segment would need roughly 0.9 GB in the browser, which no phone manages.

The committed ADR-0036 (Proposed) specifies that the station renders no spectrograms for ordinary recordings. For short excerpts, that holds. For long and ultrasonic recordings, the research notes propose a hybrid:

- The Station API delivers **audio excerpts instead of images**, at the native rate and length-limited as in baw-server (proposal: ≤ 30 s at 384 kHz, ≤ 180 s at 48 kHz). The browser draws them with wavesurfer v8 in windowed mode.
- For navigation across whole segments, the Processor computes peaks plus a coarse overview or an LDFC or index image while indexing. For that, ADR-0036 would need a sentence that allows "overview images of long and ultrasonic recordings".
- If the station renders anything, it follows BirdNET-Go's pattern, which fits ADR-0020: an expendable Tier 2 worker with a nice value, a byte budget and a bounded queue that drops. Recording never waits for an image.

**For Silvasonic:**
- Raise ADR-0021/0036 to wavesurfer 8.x and always set `sampleRate` explicitly: 48 kHz for birds, the native rate for bats (v0.11).
- Plan a family of endpoints for length-limited audio excerpts in v0.10.
- Word the "overview images" exception for ADR-0036. For kept or locked detections, retain a small evidence image after the audio is deleted.
- Offer display presets (dynamic range 80/100/120 dB, palette, linear or mel) instead of raw FFT parameters. The FFT values stay visible in the Inspector.
- Schedule a half-hour spike beforehand: `AudioContext` at 384 kHz on iPhone Safari, Android Chrome and Firefox.

### 3.10 Review workflow

Two patterns dominate:

- **Single review in the detail panel.** BirdNET-Go's [`ReviewModal`](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/components/modals/ReviewModal.svelte) offers the verdicts "correct" and "false_positive", `lockDetection` (protection from retention), `ignoreSpecies` and a comment. It can also be reached via the context menu and inline buttons in search.
- **Verification grid.** QUT's [`<oe-verification-grid>`](https://github.com/ecoacoustics/web-components/blob/main/src/components/verification-grid/verification-grid.ts) (MIT, Lit) shows many short spectrogram tiles. Shift or Ctrl selects several; a single-decision mode advances automatically (`autoPageTimeout` 0.3 s). Keyboard shortcuts are assigned per decision button, and help for the shortcuts is generated. Arbimon likewise validates as a grid and exports to CSV ([Arbimon](https://help.rfcx.org/arbimon/analyze/pattern-matching/what-is-pattern-matching/)).

Whombat binds single keys: `a` draw, `s` select, `space` play, `z` zoom, `b` back, plus a `ShortcutHelper` ([Hotkeys](https://github.com/mbsantiago/whombat/blob/main/front/src/app/hooks/hotkeys/useAnnotationHotkeys.ts)). The QUT components bring Shoelace and their own styling. Only a prototype will show whether that goes with Silvasonic's themes.

**For Silvasonic:**
- In Birds/Bats → Analyzer, set up a **review queue** as a filter preset with its own layout, not a mode of its own (v0.11). It shows unreviewed detections of one species, lowest confidence first, as a grid of 3 s tiles.
  - keys: `space`, arrows, `1` correct, `2` wrong, `3` uncertain, `L` lock, `?` for help
  - automatic advance and a progress indicator
- Every verdict is a record of its own with detection, verdict, reviewer, time and model version. The prediction is never overwritten (§ 3.3).
- "Find similar" via embeddings, following perch-hoplite, closes the agile modelling loop (v0.9 + v0.11).
- Show confidence as a raw score with model name and version, never as a "probability". Buckets such as low, medium and high exist only as a filter shortcut with visible bounds.
- Species thresholds and "ignore species" belong under Settings → Modules. The review only links there.

### 3.11 Species images and species names with licences

BirdNET-Go pulls images from [Avicommons](https://avicommons.org/) and Wikipedia or Commons ([`internal/imageprovider/`](https://github.com/tphakala/birdnet-go/blob/main/internal/imageprovider/avicommons.go)). It caches them locally, validates CC licence strings and builds deed URLs. It also understands jurisdiction ports such as "CC BY-NC 3.0-de".

**Avicommons** indexes 11,167 species, and for 10,185 of them (91.2%) there are images: 320 px JPEGs with photographer and licence. It is maintained by a single person. The repository has no recognizable licence; the images each carry their own. Bats are missing. The licence mix:

| Licence | Images | Share |
|---|---|---|
| CC BY-NC | 7,422 | 66.5% |
| CC BY | 933 | 8.4% |
| CC BY-SA | 881 | 7.9% |
| CC0 | 806 | 7.2% |
| CC BY-NC-SA | 143 | 1.3% |

Further sources:

- **[iNaturalist](https://pyinaturalist.readthedocs.io/en/main/modules/pyinaturalist.v1.taxa.html)** provides `default_photo` with `attribution`, `license_code` and `url`. The default licence there is CC BY-NC.
- **Commons** returns Artist, Attribution, LicenseShortName and LicenseUrl through `extmetadata` ([CommonsMetadata](https://www.mediawiki.org/wiki/Extension:CommonsMetadata/en)). The HTML has to be cleaned, and multiple licences are unreliable.
- **Macaulay images** are protected by copyright ([BirdNET+ taxonomy](https://birdnet.cornell.edu/taxonomy/about)).

**Species names:** BirdNET-Go embeds the BirdNET V2.4 label files in 42 languages ([Labels](https://github.com/tphakala/birdnet-go/tree/main/internal/classifier/data/labels/V2.4)). The source and licence of these translations could not be traced.

Only about 26% of the Avicommons species with images have a CC0, CC BY or CC BY-SA image (calculated from the figures). Without NC images, most species would therefore have no image. NC images fit Silvasonic's NC licence. CC BY-SA images cannot be relicensed into Silvasonic's BY-NC-SA work. They would have to be shipped as independent works with their own licence and attribution, and that needs a legal check.

**For Silvasonic:**
- Create a media table with one entry per image (v0.11): `species_id`, source, file, author, `license_code`, `license_url`, `source_url`, `retrieved_at`.
- Fetch images once or bundle a pinned subset into the container image, and serve them from the station. That works offline, needs no third-party requests from the browser (privacy) and keeps the attribution stable.
- Show "© author, licence" under every image.
- Set the allow list of licences in an ADR. Never Macaulay or all-rights-reserved images.
- For bats, use Commons and iNaturalist and check the coverage of European species.
- Names stay JSONB dictionaries (AGENTS.md §2). The scientific name always stands next to them, and if a translation is missing, the display falls back to it, not to English.

### 3.12 Live audio: Icecast, HLS, WebRTC and audible bats

Two stations show the ways:

- **BirdNET-Pi** streams to Icecast with ffmpeg via `libmp3lame` (320 kbit/s). Optionally, `rubberband` shifts the pitch of the live stream on the server ([livestream.sh](https://github.com/Nachtzuster/BirdNET-Pi/blob/main/scripts/livestream.sh)).
- **BirdNET-Go** uses HLS with an in-process muxer: 2 s segments, 16–320 kbit/s, mono ([audio_hls.go](https://github.com/tphakala/birdnet-go/blob/main/internal/api/v2/audio/audio_hls.go)). hls.js is tuned for audio ([hls-config.ts](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/components/ui/hls-config.ts)). The live spectrogram hangs off the media element via an `AnalyserNode`, with separate gains for display and output. Muting therefore leaves the picture running ([useSpectrogramAnalyser](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/utils/useSpectrogramAnalyser.svelte.ts)).

Silvasonic's plan for v1.1, Opus over Icecast, faces three hurdles:

- **Safari:** According to [WebKit bug 183852](https://bugs.webkit.org/show_bug.cgi?id=183852), Safari has played WebM Opus consistently only since 17.4. For **Ogg** Opus, Icecast's usual container, nobody confirms this. [icecast-metadata-player](https://unpkg.com/icecast-metadata-player@1.17.12/README.md) plays Opus via MSE and Web Audio, but its licence is unchecked. Icecast operators fall back on a second AAC stream for iOS.
- **Ultrasound:** Opus works at 8–48 kHz and carries at most 20 kHz of audio bandwidth ([RFC 6716](https://www.rfc-editor.org/rfc/rfc6716)). Ultrasound is therefore already gone from the stream; a heterodyne in the browser can no longer make anything of it. No browser implementation was found anyway.
- **Making bats audible:** BirdNET-Go time-stretches ultrasonic calls on the server by factors of 5, 10, 16 or 20 ([AudibleBatsButton](https://github.com/tphakala/birdnet-go/blob/main/frontend/src/lib/desktop/features/dashboard/components/AudibleBatsButton.svelte)).

For low latency, WebRTC via [MediaMTX](https://github.com/bluenviron/mediamtx) (MIT, about 20.7k stars) is the established route. [audioMotion-analyzer](https://github.com/hvianna/audioMotion-analyzer) is under AGPL-3.0: **Avoid**. An `AnalyserNode` with a canvas is enough.

**For Silvasonic:**
- Before building the Icecast container (v1.1), decide in an ADR how iOS is served. The options are:
  - WebM Opus or AAC next to Ogg
  - HLS via hls.js with an estimated 4–6 s of latency
  - WebRTC via MediaMTX for less than 1 s of latency
- Attach the live tap to a bounded, dropping queue, never to the Recorder path.
- Making bats audible live needs heterodyning or frequency division **on the station before encoding**, for instance as an ffmpeg filter on a mount point of its own, `/<mic>-bat` (pattern: BirdNET-Pi's pitch shift). For stored recordings there is time expansion, classically ×10 (v1.1 and v1.3).
- An unsourced idea: for a live ultrasonic spectrogram, stream FFT columns instead of audio, for instance 256 bins × 20 columns/s ≈ 5 kB/s over SSE or WebSocket.

### 3.13 Components, licences and open frontend questions

**What is committed:** ADR-0021 names Tailwind, DaisyUI 5.x, ECharts and wavesurfer.js 7.x. ADR-0036 (Proposed) keeps this design system, with the themes `silvadark` and `silvalight`. Drafts from another session brought up shadcn-svelte, Paraglide JS and uPlot. None of this is in the repository. These are **open questions, not decisions**.

| Component | Licence | Verdict |
|---|---|---|
| [wavesurfer.js](https://github.com/katspaugh/wavesurfer.js) 8.x | BSD-3-Clause | **Reuse**: Inspector, Recorder preview, regions |
| [Apache ECharts](https://github.com/apache/echarts) | Apache-2.0 | **Reuse**: day grid, [calendar heatmap](https://apache.googlesource.com/echarts-examples/+/5743f814891088758e986038e655e9207c4c31cf/public/examples/ts/calendar-heatmap.ts) for the "bird calendar", diel pattern |
| [QUT web-components](https://github.com/ecoacoustics/web-components) | MIT | **Learn**: verification grid, vocabulary of the spectrogram settings; prototype before any adoption |
| [hls.js](https://github.com/video-dev/hls.js), [MediaMTX](https://github.com/bluenviron/mediamtx) | Apache-2.0, MIT | **Watch** for v1.1 |
| [Chirpity](https://github.com/Mattk70/Chirpity-Electron) | CC BY-NC-SA 4.0 | **Learn**: shows with wavesurfer 8.0.5 that v8 is enough for a serious review tool; `suncalc` for daylight bands |
| [audioMotion-analyzer](https://github.com/hvianna/audioMotion-analyzer) | AGPL-3.0 | **Avoid** |

Cross-cutting topics:

- **PWA:** BirdNET-Go's service worker is deliberately minimal and caches nothing offline ([sw.js](https://github.com/tphakala/birdnet-go/blob/main/frontend/static/sw.js)).
- **Accessibility:** BirdNET-Go tests with axe-core in Playwright and ships a high-contrast spectrogram palette.
- **Licence question:** Creative Commons itself advises against putting software under CC licences ([CC FAQ](https://creativecommons.org/faq/#can-i-apply-a-creative-commons-license-to-software)). That is a long-term question for Silvasonic's own licence and belongs in the licence review before v1.0.

**For Silvasonic:**
- Update ADR-0021 to wavesurfer 8.x. Keep the question of the component kit (DaisyUI or another) and of the i18n tool explicitly marked as open until an ADR decides it.
- Aggregate on the server for ECharts: the API delivers counts per species, hour and day, not raw detections.
- Add axe-core to the Playwright suite from v0.11.
- Provide text equivalents: `aria-label` for heatmap cells and a numeric readout of time, frequency and dB when hovering in the spectrogram.
- Build the PWA with a cached app shell and species images, but never with stale API data.
- Every file adapted from BirdNET-Go, BirdNET-Pi or Chirpity names its origin and is added to `LICENCE`.


## 4. Data, operations and the German and European context

This chapter covers everything besides recording and detection that decides whether a station is fit for long-term use: the data model and its standards, the platforms that accept station data, data protection, updates, watchdogs, power, time, uplinks, weather and the German and European context. Every reuse recommendation has been checked against Silvasonic's licence: CC BY-NC-SA 4.0 since 2026-02-16. Permissive licences (MIT, BSD, Apache-2.0, CC BY 4.0) can be included with a notice. CC BY-NC-SA can be adapted with attribution and stays NC-SA. GPL/AGPL code is not adopted; at most it is used as an unmodified, standalone service. Repositories without a licence file serve only as a model. This is a general reading, not legal advice; the questions belong in the licensing and legal review of v1.0.

### 4.1 Data model and standards

**Key point:** Silvasonic should keep the ADR-0033 names (snake_case, unit suffixes, UUIDv7) internally and lay out every table so that an unambiguous mapping (crosswalk) onto Camtrap DP's **deployments → media → observations** model is possible ([ADR-0033](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0033-unified-naming-and-global-identifiers.md)). The one structural gap is a **Deployment** entity (station + microphone + position + time span). Without it, neither sampling effort nor absence can be expressed, and no GBIF or Camtrap export is possible.

**Profile: Camtrap DP and its acoustic extension**
- *What:* TDWG data standard for camera traps, as a Frictionless profile with Table Schemas; a 2024 paper in *Remote Sensing in Ecology and Conservation* ([GitHub](https://github.com/tdwg/camtrap-dp), [DOAJ](https://doaj.org/article/6c197198f4a745c6846b1fd4684f5199)). GBIF maintains a publishing guide for it ([GBIF guide](https://docs.gbif.org/camera-trap-guide/)).
- *Acoustics:* The "Safe and Sound" pilot found Camtrap DP well suited to bioacoustics and a separate standard unnecessary. The proposed changes are filed as issues in Milestone 4 ([Milestone 4](https://github.com/tdwg/camtrap-dp/milestone/4)), tested in `camera-traps/bioacoustics` (MIT) ([README](https://github.com/camera-traps/bioacoustics)). The INBO project "Safer & Sounder" is to deliver a **Camtrap DP v2 with bioacoustics** between 2026-12-01 and 2027-11-30, along with updates to the R package camtrapdp and to GBIF IPT ([INBO](https://www.vlaanderen.be/inbo/en-GB/projects/safer-sounder-extending-camtrap-dp-for-the-exchange-of-bioacoustics-data-evinbo)).
- *Test profile 1.0.2:* deployments with `deviceID`, `deviceModel`, `recordingSchedule`; media with `duration`, `samplingFrequency`, `bitDepth`, `gain`, `channels`, `fileMediatype`; observations with `frequencyLow`/`frequencyHigh`; `captureMethod` = `activityDetection` | `continuous` | `recordingSchedule` ([R2camtrapdp vignette](https://cloud.r-project.org/web/packages/R2camtrapdp/vignettes/Vignette_R2camtrapdp_Audio.html)).
- *Classification:* `classificationMethod` (`human` | `machine`), `classifiedBy`, `classificationTimestamp`, `classificationProbability` (0–1); timestamps MUST be ISO 8601 with a time zone ([Camtrap DP data](https://camtrap-dp.tdwg.org/data/)).
- *Licence:* MIT → **Reuse** (model, table names, field semantics). *Maturity:* core stable, acoustic profile a test version; whether v2 will be ready before Silvasonic v1.4 is open.

**Darwin Core, Audiovisual Core, Humboldt (in brief)**
- GBIF requires `occurrenceID` and `basisOfRecord` ([GBIF requirements](https://tools.gbif.org/data-quality-requirements-occurrences)); station data are `MachineObservation` ([TDWG](https://terms.tdwg.org/wiki/dwc:MachineObservation)). For soundscapes there is **no best-practice guide**; Peter Desmet recommended either Event Core + Occurrence + Audiovisual Core (drawback: GBIF does not display media attached only to the event) or Occurrence Core + Audiovisual Core with a shared `eventID`. SanctSound aggregated to one detection per species and day ([GBIF forum](https://discourse.gbif.org/t/best-practices-to-publish-soundscapes-in-gbif/4253)).
- **Audiovisual Core** (formerly Audubon Core; term list 2026-02-24; repo CC BY 4.0): `ac:freqLow`/`ac:freqHigh` in Hz, `ac:startTime`/`ac:endTime` in seconds, `ac:hashFunction`/`ac:hashValue`, regions of interest; the sample rate is `mo:sample_rate` ([AC term list](https://ac.tdwg.org/termlist/)).
- **Humboldt Extension** (ratified 2024-02-28; term list 2026-05-26): effort terms such as `eco:samplingEffortValue`/`Unit`, `eco:isAbsenceReported`, `eco:targetTaxonomicScope` ([eco.tdwg.org](https://eco.tdwg.org/list/)). According to a list snippet that was not opened, it is enabled in production IPTs.
- **Open Ecoacoustics metadata-standard** (QUT and others, draft, CC BY-SA 4.0): SI units without prefixes, ISO 8601 dates with offset, WGS84 ([units.md](https://github.com/ecoacoustics/metadata-standard/blob/master/units.md)). *Licence note:* The conventions are adopted, the text is not copied, because CC BY-SA cannot be relicensed into a BY-NC-SA work; link instead of quoting.

**Proposed field list** (Silvasonic → Camtrap DP → DwC/AC; **new** = missing today)

| Silvasonic field (Recording = media) | Camtrap DP | DwC / AC |
|---|---|---|
| `id` (UUIDv7) | `mediaID` | `dcterms:identifier` |
| `deployment_id` **new** | `deploymentID` | `eventID` / `parentEventID` |
| `started_at` (UTC, µs) + `utc_offset_s` **new** + station `timezone` | `timestamp` | `ac:startTimestamp`, `dwc:eventDate` |
| `duration_s` | `duration` | `ac:mediaDuration` |
| `sample_rate_hz`, `file_sample_rate_hz`, `channels`, `bit_depth` **new**, `gain_db` **new** | `samplingFrequency`, `channels`, `bitDepth`, `gain` | `mo:sample_rate` |
| `latitude`, `longitude`, `coordinate_uncertainty_m` **new**, `elevation_m` | Deployment position | `dwc:decimalLatitude`, `dwc:coordinateUncertaintyInMeters` |
| `clock_synced`, `clock_source` **new** (`ntp`/`gps`/`rtc`), `clock_error_ms` **new** | – | – |
| `capture_method` (`continuous`/`recordingSchedule`) | `captureMethod` | `dwc:samplingProtocol` |
| `software_version`, `recorder_version`, `ffmpeg_version`, `os_image` | – | `ac:resourceCreationTechnique` |
| `format`, `size_bytes`, `sha256` **new** | `fileMediatype` | `ac:hashFunction` = SHA-256, `ac:hashValue` |
| `license`, `rights_holder` **new**, `speech_state` **new** | – | – |

| Silvasonic field (Detection = observation) | Camtrap DP | DwC / AC |
|---|---|---|
| `id` | `observationID` | `occurrenceID` (`urn:uuid:<id>`) |
| `recording_id` | `mediaID` | `eventID` |
| `started_at`/`ended_at` + `start_offset_s`/`end_offset_s` **new** | `eventStart`/`eventEnd` | `ac:startTime`/`ac:endTime` |
| `frequency_low_hz`/`frequency_high_hz` **new** | `frequencyLow`/`frequencyHigh` | `ac:freqLow`/`ac:freqHigh` |
| `analyzer`, `analyzer_version`, `model_id`, `model_sha256`, `label_set` **new** | `classificationMethod` = `machine`, `classifiedBy` | `dwc:identifiedBy` |
| `label` (raw, verbatim) | – | `dwc:verbatimIdentification` |
| `confidence` (0–1) | `classificationProbability` | `dwc:identificationRemarks` (DwC has no confidence term) |
| `species_id`, `scientific_name`, `taxon_rank`, `taxonomy_source` **new** | `scientificName` | `dwc:scientificName`, `dwc:nameAccordingTo` |
| `review_state`, `reviewed_by`, `reviewed_at`, `corrected_species_id` | – | `dwc:identificationVerificationStatus` |
| Run parameters (`min_confidence`, `overlap_s`, species filter) | – | `eco:protocolDescriptions` |
| Generalization flag | – | `dwc:dataGeneralizations`, `dwc:informationWithheld` |

The `deployments` table (v0.9) needs `id`, `station_id`, `microphone_id`, `started_at`, `ended_at`, position + uncertainty, `height_m`, `habitat`, `target_taxa`, `schedule`. Continuous recording yields unusually good effort data (seconds per day and deployment → `eco:samplingEffortValue`); these should not be lost. Additions from the German context are in 4.3 and 4.8.

**File names and embedded metadata**
- *File name:* Open Ecoacoustics recommends `{Datestamp}[_{SiteName}]….{Extension}`; Ecosounds and EMU (MIT) produce and read it; `* ? [ ] { } \ / |` are forbidden ([filenames.md](https://github.com/ecoacoustics/metadata-standard/blob/master/filenames.md)). The Acoustic Workbench rejects files without a UTC offset ([OE002](https://github.com/ecoacoustics/known-problems/blob/main/open_ecoacoustics/OE002.md)). Proposal from the research notes: `20261125T215300Z_<station>_<mic>_<stream>.flac` with `stream` = `raw` or `48k`.
- *GUANO* v1.0 (stable since 2017): `guan` chunk in WAV, lines `Namespace|Key: Value`, required field `Timestamp` (UTC offset strongly recommended), plus `Loc Position`, `Samplerate`, `Make`, `Model`, `Serial`, `Firmware Version`; unknown fields must be preserved when editing. Filter fields are given in **kHz**. No licence stated, FLAC not mentioned ([specification](https://github.com/riggsd/guano-spec/blob/master/guano_specification.md)). Reference library `guano-py`: MIT, stable, not very active ([guano-py](https://github.com/riggsd/guano-py)). The Batcorder manufacturer ecoObs has a registered namespace.
- *FLAC:* There is no standard for GUANO in FLAC. `flac --keep-foreign-metadata` stores RIFF chunks byte-exact in APPLICATION blocks but cannot carry them over into Vorbis comments ([flac(1)](https://manpages.debian.org/unstable/flac/flac.1.en.html)); for FFmpeg there has long been only an open ticket for this ([#1158](https://fftrac-bg.ffmpeg.org/ticket/1158)). Proposal (inference, unverified): write GUANO keys verbatim as Vorbis comments and register a dedicated `Silvasonic|` namespace.
- *Checksum:* SHA-256 belongs in the database, the upload manifest and Parquet, not in the file. BWF `bext` adds little (date without time zone) → leave it out.

**Taxonomy**
- **AviList v2025** (11,131 species, annual, freely downloadable) unifies the world lists ([USGS](https://pubs.usgs.gov/publication/70274495)); **IOC 15.2 is the last IOC edition**, and eBird/Clements is ~99% aligned ([AviList About](https://www.avilist.org/?p=6), [Clements 2025](https://www.birds.cornell.edu/clementschecklist/updates-and-corrections-october-2025/)).
- GBIF now uses the **Catalogue of Life eXtended Release**; the old backbone is no longer updated ([GBIF blog](https://data-blog.gbif.org/post/catalogue-of-life-taxonomic-backbone/)). In Wikidata, P846 is now called "GBIF-species-ID (before 2026 update)", and its successor is **P14607**; P3444 (eBird), P2426 (xeno-canto) and P2026 (Avibase) still link ([Wikidata API](https://www.wikidata.org/w/api.php?action=wbgetentities&ids=P3444%7CP2426%7CP2026%7CP846%7CP5257&props=labels%7Cdescriptions&languages=en&format=json)). Wikidata QIDs provide multilingual names for Silvasonic's JSONB i18n.
- **Model licence (corrected):** BirdNET V2.4 and older are CC BY-NC-SA 4.0 (code MIT) ([README](https://raw.githubusercontent.com/birdnet-team/BirdNET-Analyzer/main/README.md)); **BirdNET+ V3.0** (Zenodo v3.0.1, 2026-11-19) is under Apache-2.0 with an Acceptable Use Policy. That is why `model_id` and `model_sha256` belong on every detection. No source answered whether NC-SA terms also apply to detections.

**For Silvasonic:**
- v0.9: the `deployments` table and the new fields above before the schema freeze; a written crosswalk to Camtrap DP/DwC/AC/GUANO (**Reuse**).
- Recorder/Indexer: file names in the Open Ecoacoustics format with UTC `Z`; FLAC with GUANO Vorbis comments; `guan` chunk via guano-py for WAV and bat exports (v1.3).
- Key species by scientific name; store the raw label, `label_set` and `taxonomy_source` (AviList/Clements v2025+); map QID and P14607.
- v1.4: Parquet tables `deployments`, `media`, `observations` (+ `weather_observations`) with `datapackage.json`; **watch** Camtrap DP v2 and convert only after that.

### 4.2 Platforms and APIs

Only a few platforms are built for **unattended** stations; the citizen-science portals expect observations checked by humans.

| Platform | Accepts | Licence / terms | Rating |
|---|---|---|---|
| [BirdWeather](https://app.birdweather.com/api/v1) | REST per station token: soundscape POST + detections (`timestamp`, `scientificName`, `confidence`, `soundscapeStartTime`) | no data licence found; data public on the map; "Location Privacy" switch ([FAQ](https://www.birdweather.com/faqs)) | **Reuse** as an opt-in target |
| [Acoustic Workbench](https://github.com/QutEcoacoustics/baw-server) / Ecosounds / [A2O](https://acousticobservatory.org/find-data/) | Harvest API with a "streaming" mode for sensors ([wiki mirror](https://github-wiki-see.page/m/QutEcoacoustics/baw-server/wiki/Harvest-Workflows)) | Server Apache-2.0; A2O data CC BY 4.0 (one registry says 3.0) | **Learn** (export format), **Watch** (fleet server) |
| [Arbimon](https://help.rfcx.org/arbimon/import/using-the-arbimon-uploader-app/) | Uploader app | Open-source status contradictory (`rfcx/arbimon` 404) | **Watch** |
| [WildTrax](https://abbiodiversity.github.io/wildtrax-guide) | WAC, WAV, MP3, FLAC | Licence not found | **Watch** |
| [GBIF IPT](https://github.com/gbif/ipt) | Darwin Core Archive, later Camtrap DP | only **CC0, CC BY, CC BY-NC** per dataset ([GBIF](https://www.gbif.org/news/82868/gbiforg-implements-licensing-changes-updates-terms-of-service)) | **Watch** (via a partner institution) |
| [Zenodo](https://developers.zenodo.org/) | REST API, 50 GB and max. 100 files per record ([Limits](https://support.zenodo.org/help/en-gb/1-upload-deposit/80-what-are-the-size-limitations-of-zenodo)) | Licence not checked | **Reuse** for snapshots |
| iNaturalist, eBird, xeno-canto, observation.org | human observations | see below | **Avoid** (auto-upload) |

- *BirdWeather* fits Silvasonic's shape 1:1 (FLAC soundscape + detections with offsets). Caveat: soundscapes become public; formats, limits and licence are not documented ([llms.txt](https://app.birdweather.com/llms.txt)). With § 201 StGB (German Criminal Code, confidentiality of the spoken word) in mind, enable it only after the speech gate (4.3).
- *GBIF:* A single station cannot publish on its own; it needs an endorsed publisher and an IPT (e.g. GBIF Deutschland or a host institution). Birda as a model: records that the automatic check marks as "unconfirmed" go to GBIF only after expert review ([Birda IPT](https://gbif.birda.org/resource?r=birda)). *Licence consequence:* An SA or ND licence on station data would block GBIF. The station's data licence is therefore a field of its own (the research notes propose CC BY 4.0), separate from the software licence CC BY-NC-SA 4.0.
- *iNaturalist*, according to its moderators, forbids machine-generated observations without human checking ([Forum](https://forum.inaturalist.org/t/upload-list-of-birds-detected-by-sound/60604)); the policy page itself could not be retrieved (unverified). *eBird*, according to a snippet, warns against reports based solely on automatic detection ([eBird](https://support.ebird.org/support/solutions/articles/48000825713-uploading-media)). *xeno-canto* API v3 has required a key since 2025-10-10, according to a client package ([PyPI](https://pypi.org/project/xenocanto-api/)). *observation.org* passes reviewed observations on to GBIF; no API documentation was found.

**For Silvasonic:**
- v1.x uploader: BirdWeather as the first opt-in target, location privacy on, no segments flagged for speech.
- v1.4: an annual snapshot on Zenodo of detections, metadata, weather and curated clips (no continuous raw data; bundle daily partitions because of the 100-file limit).
- Fleet: GBIF only for reviewed or aggregated data (per species, day and deployment), through a partner.
- Never post automatically to iNaturalist, eBird, xeno-canto or observation.org; at most "export reviewed clip with metadata".
- v0.9: a `license` field per station, compatible with CC0/CC BY/CC BY-NC.

### 4.3 Data protection and sensitive species

**Human speech.** § 201 StGB punishes anyone who, "without authorization", records the non-publicly spoken word on a sound carrier, or uses such a recording or makes it accessible to third parties ([§ 201 StGB](https://www.gesetze-im-internet.de/stgb/__201.html)). The DSK's Orientierungshilfe Videoüberwachung (2020; video surveillance guidance of the Datenschutzkonferenz, the conference of German data protection authorities) requires a camera's audio function to be "irreversibly deactivated", calls sound recordings "as a rule not permissible" and considers 72 h of storage appropriate for video ([DSK](https://datenschutzkonferenz-online.de/media/oh/20200903_oh_vü_dsk.pdf)). The DDA's Merkblatt (guidance sheet of the umbrella association of German avifaunists) applies this to bird recorders, based on Lunk, Tolkmitt & Engler (2025, *Vogelwelt* 142) ([DDA-Merkblatt](https://adebar.dda-web.de/downloads/Merkblatt_autonome_Audioaufzeichnungen.pdf)):
- Filtering out voices **before storage** would be "unproblematic under data protection and criminal law", but classifiers such as the Human class in BirdNET-Pi are "currently not yet sufficiently" reliable.
- Whoever records in settlements "knowingly accepts the recording of human voices"; sufficient distance is unproblematic "as a rule", but not with certainty; consent of those affected rules out the risk; fixed installations need the owner's consent.

This is not legal advice. The source of the legal analysis (Lunk et al. 2025) was not read; it belongs in the v1.0 legal review. No statement by a German data protection authority specifically on bioacoustic recorders was found.

**Conflict with the core principle:** "Filtering before storing" would touch the Recorder and thus contradicts Data Capture Integrity. The remedy must sit **downstream** in an expendable Tier 2 worker. In 2026, Sage Continuum built such a gate with **YAMNet**, because BirdNET's Human classes do not reliably detect real speech; their default is fail-safe, i.e. redact until speech is classified as absent ([Sage Continuum](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge)). An energy-based WebRTC VAD produced many false alarms ([arXiv 2210.07685](https://arxiv.org/pdf/2210.07685)). Uni Potsdam informs the public that loud voices are automatically detected and deleted ([Uni Potsdam](https://www.uni-potsdam.de/en/ibb-macroecology/research/audiomonitoring)). TABMON keeps raw audio closed for data protection reasons.

**Profile: ecoVAD** (Cretois, Rosten & Sethi 2022)
- *What:* VAD models for anonymizing ecoacoustic data; speech was reliably detected up to about 10 m, i.e. as far as it is intelligible; speech counts followed the bus timetable (a disturbance proxy) ([NINA Brage](https://brage.nina.no/nina-xmlui/handle/11250/3033728)). Distilled models for compact devices followed ([arXiv 2312.09269](https://arxiv.org/html/2312.09269v1)).
- *Licence:* the README states **CC BY-NC-SA 4.0**, GitHub detects no licence → can be combined with attribution, stays NC-SA → **Reuse**.
- *Maturity:* 0 stars, last push 2023-08-10 ([Repo](https://github.com/LeonardoViotti/ecoVAD)); Pi 5 runtime unverified.
- *For Silvasonic:* candidate for a speech worker that sets `speech_state` (benchmark against YAMNet).

**Sensitive species.** The GBIF guide (Chapman 2020, CC BY-SA 4.0) says: generalize only the **distributed copy**, document the reasons and the review date ([GBIF](https://docs.gbif.org/sensitive-species-best-practices/master/en/)). In practice: eBird hides the locations of 325 sensitive taxa ([Audubon](https://www.audubon.org/magazine/ebird-now-censoring-sightings-325-risk-species)); xeno-canto, according to a possibly outdated forum post, blocks around 200 species from streaming and download ([Forum](https://www.xeno-canto.org/forum/topic/25284)); iNaturalist randomly moves points within a 0.2 × 0.2 degree rectangle ([iNat help](https://help.inaturalist.org/en/support/solutions/articles/151000233080-how-does-inaturalist-protect-the-locations-of-sensitive-species-)); Birda hides entire records ([Birda](https://support.birda.org/en/articles/7436178-sensitive-sightings-on-birda)); ornitho.de offers "Geschützte Beobachtung" (protected observation, 4.8). No machine-readable German register of sensitive species was found.

**For Silvasonic:**
- v0.9: `speech_state` (`not_checked` | `absent` | `present` | `redacted`), deletion log; deployment fields for site class (settlement, garden, path nearby, remote), distance to paths and buildings, owner and neighbour consent, purpose; the UI warns about a garden without consent.
- Speech worker (ecoVAD or a YAMNet class), parallel to and separate from the Recorder; `present` stays local, is not uploaded, streamed or exported, and is deleted or masked after a short, documented period.
- v1.1 Icecast live stream: legally the riskiest feature ("eavesdropping"); off by default, only for authenticated owners (v0.12).
- `species.sensitivity` (`none` | `generalize_10km` | `withhold`); exact coordinates only in the station database; generalization in the v0.10 Station API and the v1.4 export with `dwc:dataGeneralizations`; generalize the station location by default (a private garden = personal data, inference).
- Never publish raw audio (TABMON precedent).

### 4.4 Updates and rollback

**Profile: Podman auto-update + Quadlet**
- *What:* `podman auto-update` rolls back by default (`--rollback` = true) if the unit fails to restart after an image update. This is reliable only if the container reports READY via sd_notify ([podman-auto-update(1)](https://docs.podman.io/en/latest/markdown/podman-auto-update.1.html)). Quadlet: `AutoUpdate=registry|local`, `Notify=healthy` (delays the start notification until `HealthCmd` is green), `HealthOnFailure=kill`, `[Service]` options go straight to systemd ([podman-systemd.unit(5)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)).
- *Licence:* Apache-2.0 → **Reuse**. *Maturity:* v6.2.1 (2026-11-24). Only third-party blog tutorials from 2026 describe the combination of `HealthCmd`, `Notify=healthy` and `TimeoutStartSec` as a rollback trigger ([oneuptime](https://oneuptime.com/blog/post/2026-03-17-configure-auto-update-rollback-podman/view)); field reports from Pi fleets were not found.
- *What Silvasonic should take:* every Quadlet unit with `Notify=healthy`, a meaningful `HealthCmd` (Recorder: "segment written in the last N s", not "process alive"), `HealthOnFailure=kill`, `Restart=always`, a generous `TimeoutStartSec`.

**Avoid (core principle):** putting the Recorder on the default `podman-auto-update.timer`. Every image update restarts the unit and tears a gap in the recording. Better: an orchestrator of Silvasonic's own (v0.14) runs `--dry-run`, pulls images, restarts Recorders one at a time at segment boundaries and checks the health check before the next one. Workers may use the timer.

**What Podman does not cover:** Rollback concerns the image, not the state. A migration of the SQLite database needs a consistent backup beforehand (SQLite Online Backup, optionally copied elsewhere with restic or rclone), migrations that the old image can still read (expand/contract), or a restore step in the rollback path.

**OS level**

| Option | Licence | Pi 5 status | Rating |
|---|---|---|---|
| Raspberry Pi OS on NVMe, OS updates rare and pinned | – | NVMe boot, RTC, PCIe supported | **Reuse** (now) |
| [RAUC](https://bootlin.com/?p=19769) with tryboot | LGPL-2.1 (standalone program) | Bootlin: A/B on the Pi 5 only via the Pi firmware, because U-Boot has no PCIe for BCM2712; Home Assistant OS uses it in a large fleet ([HAOS](https://developers.home-assistant.io/docs/operating-system/update-system)) | **Watch** |
| [Mender](https://docs.mender.io/downloads/disk-images) | Client Apache-2.0 "unless indicated otherwise" | pre-converted Pi 5 image (Trixie Lite 2025-10-01); problems on CM5 eMMC | **Watch** |
| bootc / Fedora IoT + greenboot-rs | MIT OR Apache-2.0 / BSD-3-Clause | Fedora on the Pi 5: a spare-time project, microSD only, no NVMe root, rev-d0 SoCs crash ([Fedora forum](https://discussion.fedoraproject.org/t/initial-minimal-fedora-image-for-raspberry-pi-5/163809)) | **Learn** (pattern), **Watch** |
| SWUpdate | GPL-2.0 | A/B discussion exists | only as a standalone program |
| balenaOS / openBalena | Server AGPL-3.0 | Parallel platform to Podman/Ansible | **Avoid** |

- The HAOS docs warn: on the Pi 5 with tryboot, a simple reboot does not switch the slot. Mender Hub shows how hard it is to convert deployed Pis to A/B after the fact ([Thread](https://hub.mender.io/t/is-it-possible-to-migrate-already-deployed-raspberry-pi-devices-to-a-b-os-updates-remotely/8182)). The partition layout (A/B slots + a separate data partition) must therefore be settled **before v1.0**.
- greenboot pattern: `required.d` checks trigger a rollback, `wanted.d` only logs, `red.d` scripts on failure, a boot counter; a hardware watchdog reboot within the 24 h grace period marks the boot red but does not roll back ([Red Hat](https://developers.redhat.com/index%2Ephp/articles/2024/08/12/greenboot-automate-rollbacks-atomically-updated-systems)).
- Installation: Raspberry Pi OS Trixie configures the first boot via cloud-init (`user-data` on the boot partition) ([Raspberry Pi](https://raspberrypi.com/news/cloud-init-on-raspberry-pi-os)); `rpi-image-gen` (BSD-3-Clause, v2.9.0) and `rpi-sb-provisioner` (Apache-2.0) are actively maintained.

**For Silvasonic:**
- v0.13: Quadlets with `Notify=healthy`, `HealthCmd`, `HealthOnFailure=kill`, `Restart=always`.
- v0.14: an update orchestrator for Recorders (segment boundary, one at a time, health check), the timer only for workers; database backup and expand/contract migration before every migrating update; a post-update check following the greenboot pattern (required vs. wanted checks).
- v0.14/fleet: station image via `rpi-image-gen` in CI, cloud-init `user-data` with hostname, Tailscale key and the first Ansible run (zero-touch bootstrap).
- Before v1.0: fix the partition layout with room for A/B; RAUC or Mender only once atomic OS updates become necessary; watch Fedora bootc on the Pi 5.

### 4.5 Supervision, power and time

**Watchdog levels**
1. Bootloader: `BOOT_WATCHDOG_TIMEOUT` resets the board if the OS does not start in time; after that it monitors nothing ([Raspberry Pi docs](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html)).
2. systemd hardware watchdog: `RuntimeWatchdogSec=10s`; according to the community, the Pi's upper limit is about 15 s (no official figure) ([PiMyLifeUp](https://pimylifeup.com/raspberry-pi-watchdog/)). A DietPi forum report describes a hang at reboot on the Pi 5 after enabling it → test on real hardware ([DietPi](https://dietpi.com/forum/t/enabling-watchdog-causes-systemd-to-hang-at-reboot-on-rpi5/23777.md)).
3. Service watchdog: `WatchdogSec=` with sd_notify `WATCHDOG=1`; expiry → SIGABRT and a restart with `Restart=always` ([systemd.service(5)](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)). The Recorder supervisor should send `WATCHDOG=1` only after **verified new audio bytes**. `StartLimitAction=reboot` is documented in systemd.unit(5) and was not checked.

**OOM order (v0.8.1):** In rootless mode, `--oom-score-adj` cannot go below the value of the calling process; the value is clamped ([Podman docs](https://sources.debian.org/src/podman/5.4.2%2Bds1-2/docs/source/markdown/options/oom-score-adj.md)). The order can therefore only be achieved by raising the workers' scores **above** the Recorder's. Whether a system unit that sets `OOMScoreAdjust=` and then switches to the station user fits the rootless Quadlet layout is unverified.

**Power**
- Power supply: A 5 A supply raises the USB limit to 1.6 A, a 3 A supply limits USB to 600 mA; `PSU_MAX_CURRENT` skips the USB PD negotiation ([Raspberry Pi docs](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html)). A 12 V solar system with a step-down converter does not negotiate PD → set `PSU_MAX_CURRENT=5000` only if the converter really delivers 5 A, otherwise the USB microphone runs within the 600 mA limit.
- Off state: `POWER_OFF_ON_HALT=1` + `WAKE_ON_GPIO=0` lowers the "off" power draw from about 1–1.4 W to about 0.01 W; RTC wake alarm via `/sys/class/rtc/rtc0/wakealarm` ([Jeff Geerling](https://www.jeffgeerling.com/blog/2023/reducing-raspberry-pi-5s-power-consumption-140x/)). Whether this holds with an NVMe HAT is open (an unconfirmed report gives 130–165 mA).
- **Witty Pi 5 HAT+** (UUGear, 2026): HAT+ compliant, up to 5 A, an RP2350 schedules **on the board**, because software-controlled schedules fail when the OS has crashed; triggers by time, temperature and voltage; €39 net ([UUGear](https://www.uugear.com/product/witty-pi-5/), [CNX](https://www.cnx-software.com/2026/01/19/witty-pi-5-hat-a-raspberry-pi-rp2350-based-power-scheduler-with-time-temperature-and-voltage-based-triggers/)). Firmware/software BSD-3-Clause → **Watch** as undervoltage protection. PiJuice has been discontinued at retailers and its software is outdated → **Avoid**. Alternatives with a state-of-charge display: Waveshare UPS HAT (E), Geekworm X1202, SunFounder PiPower 5, AQEX qUPS.
- Solar: The Pi station of Sethi et al. ran without interruption in Borneo for at most 1,152 h (48 days), after which it failed at night ([bioRxiv](https://www.biorxiv.org/content/10.1101/236075.full.pdf)); Bugg brings the Norwegian stations in for the winter.

**Power-failure resilience**
- The raspi-config overlay is the wrong tool: on Bookworm, according to one issue, all partitions except /boot became read-only; another Pi 5 user saw the opposite ([bookworm-feedback #137](https://github.com/raspberrypi/bookworm-feedback/issues/137)). Better: ext4 with a separate data partition, short, closed and fsync'ed segments, later an image-based root.
- journald: `SystemMaxUse=` defaults to 10% (max. 4G), `SyncIntervalSec=` to 5 min; CRIT, ALERT and EMERG are written immediately ([journald.conf(5)](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html)).

**Time**
- Pi 5 RTC: The charger for the rechargeable cell is off from the factory and is enabled with `dtparam=rtc_bbat_vchg=3000000`; never with a non-rechargeable cell. A flat RTC battery produces timestamps like `20000101` that can only be repaired with a known start time ([storage.md](https://github.com/ecoacoustics/metadata-standard/blob/master/storage.md)).
- chrony (GPL-2.0, unproblematic as a system service): mark recordings as "clock unsynced" until `chronyc tracking` or `NTPSynchronized` reports sync. GPS PPS on the Pi 5 (RP1 PPS overlay, GPIO 18) reaches offsets of around 684 ns according to user reports; for one user, PPS broke after an OS update ([Austin's Nerdy Things](https://austinsnerdythings.com/2025/02/14/revisiting-microsecond-accurate-ntp-for-raspberry-pi-with-gps-pps-in-2025/)) → only for multi-station localization.

**For Silvasonic:**
- v0.8.1: clock-sync marker from the chrony status; store `clock_source`/`clock_error_ms`; `rtc_bbat_vchg` with a rechargeable cell; journald with an explicit `SystemMaxUse=` and Recorder fatal errors at CRIT; OOM order via higher worker scores.
- v0.13: three watchdog levels, Recorder `WatchdogSec` only on audio progress; test reboot behaviour on real hardware.
- Field operation: `PSU_MAX_CURRENT` with non-PD converters; undervoltage protection via an MCU (Witty Pi 5 or a UPS HAT), not via Linux cron; sleep cycles only as a degraded mode; v1.0 field trial with a documented "winter mode" (solar for December, snow).

### 4.6 Connectivity and health reporting

**Heartbeat instead of polling.** Long-lived networks keep the device protocol trivial: sensor.community devices send one HTTP POST per measurement, and the server sets the timestamp ([Kotori docs](https://kotori.readthedocs.io/integration/airrohr.html)). For Silvasonic this means: a small, versioned JSON heartbeat (schema in `silvasonic.core.schemas`) with the Recorder state per microphone, seconds since the last closed segment, free storage, upload backlog (files, bytes, age of the oldest), clock sync and offset, uptime, battery voltage where present, and software and image version.
- Target: **Healthchecks** (BSD-3-Clause, self-hostable, v5.0.3) with a period and a grace period; schedules also as cron or systemd OnCalendar ([docs](https://healthchecks.io/docs/configuring_checks/)), or a push monitor in Uptime Kuma (MIT) → **Reuse**. Alerts via **ntfy** (Apache-2.0) or **Apprise** (BSD-2-Clause).
- Comparing the receive time at the server with the device timestamp reveals clock drift remotely.
- Metrics: `node_exporter` with the textfile collector and `smartctl_exporter` (both Apache-2.0) for host and NVMe health, scraped only over Tailscale. **Avoid:** Netdata, because the v2 dashboard is under the proprietary NCUL1, requires cloud SSO and is limited to 5 nodes locally ([LicenseDB](https://scancode-licensedb.aboutcode.org/netdata-ncul1.html)).

**Remote access and HTTPS (v0.12).** Tailscale devices registered with a tagged auth key have no node key expiry; the keys themselves expire after 90 days at most, and connected devices stay connected ([Tailscale](https://tailscale.com/kb/1085/auth-keys/)). Since Caddy 2.5, Caddy fetches `*.ts.net` certificates from the local tailscaled; without root it needs `TS_PERMIT_CERT_UID` ([Tailscale/Caddy](https://tailscale.com/kb/1190/caddy-certificates)). In a rootless container the tailscaled socket must be mounted; this is not documented for rootless Podman and must be tested. The LAN name `.local` still needs Caddy's internal CA.

**LTE (v1.5).** ModemManager does not handle reconnecting, and NetworkManager gives up after a configurable number of failed attempts. Field reports: a SIM7600 did not reconnect until the next reboot (2025); balena recommends a sidecar that escalates up to a modem power cycle via GPIO; one user found brownouts caused by a long, thin USB cable ([modemmanager-devel](https://lists.freedesktop.org/archives/modemmanager-devel/2025-July/010065.html), [balena](https://forums.balena.io/t/cellular-connection-reset-watchdog/190936)). All forum evidence, no field study.

**Uploads over flaky links.** rclone (MIT) remains the tool: `--bwlimit` with a timetable (`WEEKDAY-HH:MM,BANDWIDTH`), `--max-transfer` with `--cutoff-mode=soft` (finish the current file, start no new one) ([rclone](https://rclone.org/docs/)). Syncthing is bidirectional and chatty; restic (BSD-2-Clause) suits database and config backups, not audio.

**Satellite and LoRa for heartbeats only**

| Uplink | Limit according to sources | Suitability |
|---|---|---|
| LoRaWAN (TTN) | 30 s airtime and 10 downlinks per day ([TTN](https://www.thethingsnetwork.org/forum/t/fair-use-policy-explained/1300)) | a few bytes of status |
| Meshtastic (`meshtasticd`, GPL-3.0) | Pi SPI HATs, MQTT bridge ([docs](https://meshtastic.org/docs/meshtasticd/)) | Heartbeat, only as a standalone program |
| Iridium IMT (RockBLOCK 9704) | Messages up to 100 kB instead of 340/270 bytes with SBD ([Ground Control](https://www.groundcontrol.com/product/rockblock-9704)) | Status + mini detection summary |
| Starlink Mini | 20–40 W on average, about 15 W idle ([Starlink](https://www.starlink.com/support/article/a7fe6525-5356-a837-48e6-33df176cdbc5)) | Audio only in short upload windows from a large battery |

A warning from practice: RFCx relied on Swarm, which SpaceX shut down in 2024/2025 ([Hackster](https://hackster.io/news/death-of-a-satellite-swarm-b5f6d52a1825)); Astrocast had to delist from the stock exchange. No dependency on a single satellite provider.

**For Silvasonic:**
- v0.8.1/v1.0: a versioned heartbeat in the core schema, push to a self-hosted Healthchecks (heartbeat grace period), alerts via ntfy/Apprise, drift check via the server's receive time.
- v0.12: Tailscale with a tagged, reusable key in cloud-init; key rotation in the provisioning pipeline; Caddy with the tailscaled certificate, test the socket mount.
- v1.5 (ADR-0038): rclone limits per connection class; a separate, expendable LTE watchdog (reconnect → ModemManager restart → modem power cycle) that never restarts the Recorder or reboots the station; satellite/LoRa only for status.

### 4.7 Weather and environmental sensors

**Profile: DWD Open Data with wetterdienst and Bright Sky**
- *What:* The CDC open data of the DWD (Germany's national weather service) are under CC BY 4.0 (document of May 2024) ([Terms of use](https://opendata.dwd.de/climate_environment/CDC/Terms_of_use.pdf)). **wetterdienst** (MIT, v0.199.0 on 2026-11-25, very frequent releases) gives access to station and MOSMIX data, polars-friendly ([GitHub](https://github.com/earthobservations/wetterdienst)). **Bright Sky** (MIT) is a JSON API over DWD data, on PyPI and self-hostable; only a third-party client states that the public instance is free for all purposes without an API key ([GitHub](https://github.com/jdemaeyer/brightsky)).
- *Licence:* data CC BY 4.0 (attribution), code MIT → **Reuse**. *For Silvasonic:* v1.2 as a Processor or worker job that tolerates offline periods; source attribution in export and UI.

**Open-Meteo** is technically strong, but the free API is for non-commercial use only (under 10,000 calls/day, 5,000/h, 600/min); the data are under CC BY 4.0, the server under AGPL-3.0; users report 429 errors below the limit ([Terms](https://open-meteo.com/en/terms), [Issue #438](https://github.com/open-meteo/open-meteo/issues/438)). That fits Silvasonic's NC framework as long as nobody runs stations commercially; self-hosting would mean running the AGPL server as a standalone service → **Watch** (optional).

**Sensor drivers (in brief)**
- Unproblematic: Adafruit CircuitPython BME680 and TSL2591 with Blinka (MIT; Pi 5 GPIO backend unverified, I2C via `/dev/i2c-1` unaffected), pimoroni bme680-python (MIT), Bosch BME68x Sensor API (BSD-3-Clause, not very active), Sensirion `python-i2c-sps30` (BSD-3-Clause, maintained by the manufacturer), `smbus2` (MIT) → **Reuse**, pin versions in the image.
- AS3935 (lightning): Python options outdated or not permissive (pcfens "Other", 2021; ironsheep GPL-3.0) → write a small in-house driver.
- **Bosch BSEC2** (IAQ index for BME680/688): "All rights reserved"; Bosch licences forbid redistribution and reverse engineering ([BSEC licence](https://www.bosch-sensortec.com/media/boschsensortec/downloads/software/bme688_development_software/2023_04/license_terms_bme688_bme680_bsec.pdf)) → **Avoid** in the image; the raw gas resistance value is the scientific measurand.
- WeeWX and Smart Citizen Kit (GPL-3.0) only as patterns; sensor.community firmware without a recognizable licence. openSenseMap requires one URL per sensor, which complicates bridges ([revspace](https://revspace.nl/Sensor-data-bridge)).

**For Silvasonic:**
- v1.2: DWD via wetterdienst (history, MOSMIX) or Bright Sky (hourly JSON), Open-Meteo only as an option with attribution.
- Environmental sensors in a separate, expendable Tier 2 worker with low QoS, never in the Recorder process; results in `weather_observations` (v1.4 Parquet).
- Document BSEC2 at most as a separately installed option; do not ship it.

### 4.8 Germany and Europe

**Profile: DDA/ADEBAR 2 Merkblatt "autonome Audioaufnahmen" (26.01.2026)** ([PDF](https://adebar.dda-web.de/downloads/Merkblatt_autonome_Audioaufzeichnungen.pdf))
- *What:* the German baseline, building on the chapter "Passive akustische Erfassung" (passive acoustic survey; Singer, Engler & Wehrmann 2025) of the Methodenstandards zur Brutvogelerfassung (standard methods for breeding-bird surveys; the chapter was not read). Method: stationary, time-programmed recording → (semi-)automatic AI detection → validation; a supplement to the standard methods, not a replacement.
- *Rules:* a generous schedule around sunrise and sunset (about ±1 h), ideally adjusted automatically; archive audio **with metadata**; confidence is not a measure of correctness across species; check a sample per species and site by hand; when in doubt, discard rare or easily confused species; the owner's consent. Repeated recordings can yield breeding code B4; a targeted search without a find can be reported as a "null report".
- *ornitho.de:* notable records as a single report with the detail "Autonome Audioaufnahme" (autonomous audio recording) at the recorder site; all species as an "unvollständige Beobachtungsliste" (incomplete observation list) per day (count "x"; lists across midnight impossible); a list remark with purpose, recorder model and AI; "Geschützte Beobachtung" for fixed or sensitive sites. No public upload API was found.
- *Rating:* **Reuse** as the professional standard.

**Further reporting and method rules (in brief)**
- **HGON NocMig V1.1** (2023): a window from civil dusk to civil dawn; only calls identified to at least genus; individuals from separable call series; two lists per night (until 23:59, from 00:00) under the project code "NocMig"; rarities with audio **and** sonogram ([PDF](https://hgon.de/fileadmin/HGONContent/03-Beobachten/07-NocMig/NocMig_Methodenstandardisierung_V1.1.pdf)).
- **Trektellen**: a NocMig data type since 2018; in 2019, 111 listening stations delivered 14,472 mostly hourly lists; minimum data: fixed site, start/end, count type, calls and birds per species ([Troost & Boele 2019](https://www.trektellen.nl/static/doc/3-Troost-_32-1-2-1.pdf)). Licence terms not found.
- **Sovon (NL)**: enter app results only if the observer knows the species themselves; when in doubt, do not ([Sovon-Nieuws](https://pub.sovon.nl/static/publicaties/SN2024-04-Richtlijnen-audiomonitoring_LR.pdf)).
- **LfU Bayern (bats)**: automatic recording is standard, treat software suggestions critically; only confirmed records (species or genus) go via the coordination offices into the Artenschutzkartierung (Bavarian species conservation records); a two-part identification guide (part 2: *Myotis*) ([LfU](https://www.lfu.bayern.de/natur/fledermausschutz/lautaufzeichnungen/index.htm)).

**Profile: HLNUG pilot Hesse 2023** ([final report](https://hlnug.de/fileadmin/dokumente/naturschutz/Vogelschutzwarte/Forschung/2023/Akustisches_Vogelmonitoring_2023_Layout.pdf))
- *What:* Jan O. Engler (AviCon) for the Staatliche Vogelschutzwarte (state bird conservation centre); 15 of the 38 Hessian air monitoring stations carried "listening boxes" (ecoSNOOPER outdoor smartphone) from April to October, with mains power, status reports and remote configuration over the mobile network.
- *Results:* the first 10 min of every hour around the clock, 99.46% data coverage, 118 species from over 15,000 expert validations; BirdNET 2.3, sensitivity 1.4, confidence 0.3; **precision and thresholds per species** for later (partial) automation.
- *Rating:* **Learn**: use existing power infrastructure with remote status (Silvasonic's own case); thresholds per species instead of a single global threshold.

**Profile: TABMON** (Cretois et al., *Methods Ecol. Evol.* 2026, CC BY) ([PDF](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf))
- *What:* 108 Bugg sensors in Norway, the Netherlands, France and Spain, funded by Biodiversa+ among others; 5-min mono files at 44.1 kHz around the clock, compressed and sent over 4G/5G to Google Cloud and on into a NIRD bucket.
- *Analysis:* BirdNET v2.4, filtered with AvesEcho (6,522 → 480 classes); results as **Parquet, queried with DuckDB behind FastAPI**; a dashboard for sensor uptime; "Listening Lab": ornithologists confirm or correct clips, **drawn per confidence class** (0.1–0.2, 0.2–0.3, …).
- *Output:* "EBV-usable" tables with detection, confidence, timestamp, deployment, file name, licence and expert annotation; detections open on Zenodo, raw audio closed.
- *Licence:* paper CC BY; pipeline repo **without a licence** → **Learn** only; align the data model.

**Projects and programmes (in brief)**
- **Nature 4.0 / Bird@Edge** (Marburg): ESP32 microphone nodes stream to a Jetson Nano station (EfficientNet-B3, 82 species; up to 95.2% mAP according to the authors) ([NVIDIA](https://developer.nvidia.com/embedded/community/jetson-projects/bird_at_edge)). The BirdEdge repos have **no licence file** → Learn only, ask the authors. tRackIT-OS, BatRack, pyradiotracking (GPL-3.0) and yolobat (AGPL-3.0) → no code; yolobat at most as a design reference for v1.3. esp32_SoundRecorder, pysensorproxy (MIT) and Sensorboxes-Bat-Cave (BSD-3-Clause) can be used with a notice.
- **AMMOD** (LIB Bonn, MfN; running 2019-11 to 2023-05 according to TUHH): multisensor stations, an acoustic module under K.-H. Frommolt with four-channel recordings for source separation and abundance estimation, including ultrasound (snippets) ([MfN](https://www.museumfuernaturkunde.berlin/en/science/automated-multisensor-station-monitoring-species-diversity-ammod)). Project apparently finished → Learn for later multichannel variants.
- **ecoPi** (OekoFor, Freiburg): solar recorder with a 12 V lead-gel battery, variants Bird, Bird2D (stereo), Bug, Bleep; a rental device for about €400–500 per device and season (snippet) ([OekoFor](https://oekofor.netlify.app/en/portfolio/ecopi-bird_en)) → comparison device in the v1.0 field trial.
- **Tierstimmenarchiv** (animal sound archive; MfN, founded 1951): around 130,000 recordings by its own account, 34,258 on GBIF, dataset CC BY 4.0 with licences per recording ([GBIF](https://api.gbif.org/v1/dataset/b7ec1bf8-819b-11e2-bad2-00145eb45e9a)); entries in the DDB (German Digital Library) often carry CC BY-NC-SA 4.0 (snippet). Both are compatible with Silvasonic → **Reuse** as reference clips in the review UI, check the licence per recording.
- **NMZB** (national biodiversity monitoring centre; BfN): funding call "Zukunftsfähiges Biodiversitätsmonitoring" (future-proof biodiversity monitoring; 14.08.2025) with the focus areas 2.1 new technologies incl. "standards and guidelines", 2.2 citizen science, 2.3 "standardized, machine-readable metadata models"; projects usually run two years ([Förderleitlinien](https://www.monitoringzentrum.de/sites/default/files/2025-08/20250814-F%C3%B6rderleitlinien-NMZB-Final.pdf)).
- **BiodivKI** (BMFTR/PtJ): nine projects since May 2025, among them BioIntAkt (acoustic sensors), Bio-O-Ton and AI4WildLIVE (analysis portal for citizen-science and sensor data) ([PtJ](https://www.ptj.de/veroeffentlichungen/aktuelles/kuenstliche-itelligenz-fuer-die-artenvielfalt-gefoerderte-forschungsprojekte-starten)); BioIntAkt-2 runs 2025–2027 under TU Clausthal ([TUHH](https://www.sensors.tuhh.de/Research/BioDivKI2/)).
- **Europe:** According to Eurac, the Biodiversa+ pilot ABMS (since 2024, 15 partners, birds and bats acoustically) finds that there are still "no uniform standards" (snippet) ([Eurac](https://biodiversity.eurac.edu/use-of-automated-visual-and-acoustic-systems-to-detect-invasive-alien-species-and-for-biodiversity-surveys-biodiversa-pilot-studies-ias-and-abms/)); MAMBO (Horizon Europe) is building sound recognition models. Smaller German pilots: Thünen AkWamo (forest), Uni Potsdam (Sanssouci, Gülpe), ERBA-SOUND (Bamberg), CoBiS (Oldenburg).
- **Contacts:** Jan O. Engler (HLNUG report, methods chapter, legal article), DDA/ADEBAR 2, MfN Tierstimmenarchiv (Frommolt), NMZB, AI4WildLIVE/BioIntAkt, TABMON/NINA (B. Cretois).

**For Silvasonic:**
- v0.9: tables `analysis_runs` (model and version, sensitivity, overlap, threshold, geo filter), `validations` (reviewer, verdict confirm/reject/correct, corrected species, time) and thresholds per species and site; twilight window (civil) per segment or computed.
- v0.10/v0.11: samples for validation per confidence class and a "Listening Lab" review view with spectrogram and reference clips; reports in the format of ornitho.de (daily list, "Autonome Audioaufnahme", "Geschützte Beobachtung" on by default, list remark from station metadata), NocMig (midnight split) and Trektellen (hourly) for manual entry; report only target or notable species.
- v1.3: bat labels "unverified" until reviewed, LfU criteria, export only at species or genus level.
- v1.4: Parquet columns TABMON-compatible plus a data licence per row.
- v1.0: licence register (BirdNET V2.4 vs. BirdNET+ V3.0, ecoVAD, Tierstimmenarchiv per recording, excluded GPL/AGPL code, unlicensed repos as "do not copy"); the NMZB call or partners (DDA, MfN, Vogelschutzwarte) as a possible way to bring Silvasonic into a funded project as an open station; keep schemas versioned, because EU and federal standards are only now emerging.


## 5. Catalogue of all projects

All projects, standards and building blocks assessed in chapters 1–4, in one table (duplicates merged: the first entry in chapter order counts). **Reuse** = reuse code, model, data or standard · **Learn** = adopt the idea or pattern · **Watch** = watch list · **Avoid** = do not use (reason in the chapter). Licence verdicts refer to Silvasonic's CC BY-NC-SA 4.0; maintenance as of 2026-11-25.

| Project | Category | Language/stack | Licence | Pi suitability | Maintenance (as of) | Recommendation | Milestone/service |
|---|---|---|---|---|---|---|---|
| [BirdNET-Go](https://github.com/tphakala/birdnet-go) | Bird station (complete system) | Go, Svelte 5/TS, SQLite/MySQL | CC BY-NC-SA 4.0 | Pi 4B/5, 64-bit, from 2 GB RAM | very active, release 20261122, one main maintainer | Learn | All services, v0.8.1 to v0.14 |
| [tphakala Go building blocks (go-audio-dsp, go-flac, go-hls, birdnet-go-remote-mic)](https://github.com/tphakala/go-audio-dsp) | Audio libraries, remote microphone | Go | Apache-2.0, MIT, Unlicense | not checked | not stated | Watch | Only with a Go sidecar; remote mic: Controller |
| [Silero VAD](https://github.com/tphakala/birdnet-go/blob/main/LICENSES.md) | Speech detector (VAD) | ONNX model | MIT (according to BirdNET-Go LICENSES.md) | CPU, ONNX Runtime | not stated | Reuse | BirdNET worker, Processor (data protection) |
| [BirdNET-Pi (Nachtzuster fork)](https://github.com/Nachtzuster/BirdNET-Pi) | Bird station (Pi appliance) | Bash, Python, PHP, SQLite, Caddy | CC BY-NC-SA 4.0 | Pi 3B+ to 5, Zero 2 W (64-bit) | v0.11 (2025-11-23), last commit 2026-02-28; original archived | Learn | Processor, BirdNET worker, v0.11, v0.12 |
| [BirdCAGE](https://github.com/mmcc-xx/BirdCAGE) | Bird station (RTSP cameras) | Python, Celery, Redis | no licence | not checked | outdated, push 2024-08-02 | Learn | v0.9 (SQLite), events after v0.10 |
| [acoupi](https://github.com/acoupi/acoupi) | Edge framework (BirdNET, BatDetect2) | Python 3.8 to 3.11, Celery | GPL-3.0 | Edge devices, 30-day field test | push 2026-08-17 | Learn | v0.13 heartbeat, core schemas |
| [Zwitscherkasten](https://github.com/cvims/zwitscherkasten) | Research prototype, audio + camera | TFLite, PaSST, EfficientNet, MobileNetV3 | no licence | Pi 5, Rubik Pi | paper 2026, 1 star | Learn | BirdNET worker (activity gate) |
| [birdnet (PyPI)](https://github.com/birdnet-team/birdnet) | Inference package | Python, ONNX Runtime, LiteRT | MIT (code) | ARM64; Python 3.14 via ONNX | v1.6.0 (2026-11-24) | Reuse | BirdNET worker |
| [BirdNET-Analyzer](https://github.com/birdnet-team/BirdNET-Analyzer) | Analysis tool, training of custom classifiers | Python | MIT (code) | not checked | v2.4.0 (2025-11-07), main active | Reuse | BirdNET worker (custom classifier, offline) |
| [BirdNET+ V3.0.1 models](https://zenodo.org/records/24362980) | Model, acoustic + geo | ONNX, LiteRT, TorchScript, Core ML | Apache-2.0 + AUP | Pi 5: third-party preview measurements only | v3.0.1 (2026-11-19) | Reuse | BirdNET worker, licence review v1.0 |
| [BirdNET V2.4](https://github.com/birdnet-team/BirdNET-Analyzer) | Model, acoustic + meta | TFLite, ONNX | CC BY-NC-SA 4.0 | Pi 5 approx. 11 inferences/s (BirdNET-Go FAQ) | predecessor, 3.0 is the new default | Reuse | BirdNET worker (existing, comparison) |
| [BirdNET V3.0 previews (tphakala/BirdNET-v3.0-Models)](https://huggingface.co/tphakala/BirdNET-v3.0-Models) | Model preview, conversion | ONNX | CC BY-SA 4.0 | Pi 5 measurements (preview, third parties) | superseded by 3.0.1 | Avoid | BirdNET worker |
| [birdnetlib](https://github.com/joeweiss/birdnetlib) | Wrapper around BirdNET-Analyzer/Lite | Python, TFLite, librosa, ffmpeg | Apache-2.0 | not checked | 0.18.1 (2026-04-29) | Avoid | BirdNET worker (replace with birdnet) |
| [Perch 2.0](https://github.com/google-research/perch) | Model, multi-taxa, embeddings | TensorFlow, ONNX conversions | Apache-2.0 (code; model according to mirrors) | Pi 5 approx. 270 ms (third parties) | push 2026-11-13 | Watch | BirdNET worker, embeddings |
| [perch-hoplite](https://github.com/google-research/perch-hoplite) | Agile modelling on embeddings | Python | Apache-2.0 | not checked | push 2026-11-25 | Watch | Custom classifiers, v1.4 |
| [BattyBirdNET-Analyzer](https://github.com/rdz-oss/BattyBirdNET-Analyzer) | Bat classifier | Python, BirdNET embeddings | CC BY-NC-SA 4.0 | not checked | push 2026-05-07 | Watch | v1.3 |
| [BSG-BATS](https://zenodo.org/api/records/15495676) | Bat model (21 EU species) | ONNX (conversion by tphakala) | CC BY 4.0 | 384 kHz native, Pi not checked | Zenodo 2025-06-01 | Reuse | v1.3 |
| [Vesper](https://github.com/HaroldMills/Vesper) | Archive + clip review (NFC) | Python/Django, browser client | MIT | Server; recorder separate | v0.4.14 (2023), commits 2026-11-19 | Learn | v0.11 review, v1.4 |
| [Vesper Recorder](https://github.com/HaroldMills/Vesper/blob/master/vesper/recorder/README.md) | Pi recorder with sidecars | Python 3.11, sounddevice, h5py, systemd | MIT | Pi, 64-bit OS | commits Jul to Aug 2025 | Learn | Recorder, Processor, v0.13 |
| [Chirpity](https://github.com/Mattk70/Chirpity-Electron) | Desktop review (nocmig) | Electron, tfjs-node, onnxruntime-node | CC BY-NC-SA 4.0 | Desktop, not Pi | v6.3.1 (2026-11-05) | Learn | v0.11 SPA, export v1.4 |
| [Nighthawk](https://github.com/bmvandoren/Nighthawk) | NFC detector (America) | Python 3.10, TensorFlow | CC BY-NC 4.0 | not checked | v0.3.1 (2025-04-29) | Watch | BirdNET worker (optional) |
| [BirdVoxDetect](https://github.com/BirdVox/birdvoxdetect) | NFC detector | Python 3.6 to 3.8, TensorFlow 2.2+ | MIT | outdated | release 1.0 (2022-12), orphaned | Learn | BirdNET worker (PCEN idea) |
| [BTO Acoustic Pipeline NFC Europe](https://www.bto.org/sites/default/files/acoustic_pipeline_classifier_technical_spec_nocturnalflightcallseurope.pdf) | NFC classifier, Europe (service) | closed service | not open | n/a | v2.1 | Watch | Reference for nocmig |
| [whoBIRD](https://github.com/woheller69/whoBIRD) | Android app | Java/Android, BirdNET 3.0 | GPL-3.0 | n/a (Android) | B5.5 (2026-11-16) | Learn | BirdNET worker (geo filter) |
| [BirdWeather](https://app.birdweather.com/api/v1) | Station network + API, PUC hardware | REST v1, GraphQL | proprietary, terms of service not readable | Fixed stations mostly Pi | not stated | Watch | Processor (opt-in uplink) |
| [Haikubox](https://haikubox.com/pages/listen-learn-contribute) | Commercial station | proprietary | proprietary | n/a | not stated | Learn | v0.11 notifications |
| [Apprise](https://api.github.com/repos/caronc/apprise) | Notification library | Python | BSD-2-Clause | yes (Python) | push 2026-11-25 | Reuse | Station API, notifications |
| [Raspberry Pi AI HAT+ (Hailo) and Coral](https://raspberrypi.com/documentation/accessories/ai-hat-plus.html) | Accelerators | HEF via Dataflow Compiler, Edge TPU | not stated | Pi 5 (AI HAT+) | no BirdNET port found | Watch | BirdNET worker (later) |
| [Sage Speech Redaction](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge) | Data protection pattern | YAMNet, LiteRT | not stated | ARM (Jetson AGX Thor) | article 2026 | Learn | Processor, Station API, v1.1 |
| [BatDetect2](https://github.com/macaodha/batdetect2) | Bat detector/classifier (UK model) | Python, PyTorch; ONNX export open (#79/#81) | CC BY-NC 4.0 (code + model); `LICENCE` listed BatDetect2 as CC BY 4.0, corrected to CC BY-NC 4.0 on 2026-12-02 | Pi 4B in the field (acoupi); Pi 5 unmeasured | v1.3.1 (2026-03), v2.0.0b3 (2026-08), active | Reuse | BatDetect v1.3 (optional second model) |
| [Wildlife Network Studio](https://github.com/wlnw-org/wlnw-studio) | Desktop app, BatDetect2 via ONNX | Rust, ONNX Runtime | Apache-2.0; crates/batdetect2 CC BY-NC 4.0 | desktop x64, not Pi | v0.1.22 (2026-11-23), new | Learn | BatDetect v1.3 (ONNX worker pattern) |
| [BattyBirdNET-Pi / -Analyzer](https://github.com/rdz-oss/BattyBirdNET-Pi) | Bat station, BirdNET transfer classifiers | Python, TFLite | CC BY-NC-SA 4.0 (compatible, stays NC-SA) | Pi 4/5, ≥4 GB, 8 GB for 384 kHz continuous operation | active (2026-05 / 2026-09) | Learn | BatDetect v1.3, microphone profiles |
| [Tadarida-D/-L/-C](https://github.com/YvesBas/Tadarida-D) | Event detection + random forest classifier | C++/Qt, R | D/L LGPL-3.0, C GPL-3.0 | faster than real time, ~150 MB/thread | D 2021, L 2019, C 2024 (dormant) | Learn | BatDetect v1.3 (trigger stage) |
| [acoupi_batdetect2](https://github.com/acoupi/acoupi_batdetect2) | BatDetect2 program for acoupi | Python <3.12 | CC BY-NC 4.0 | Pi 4B | v0.3.0 (2024-12), outdated | Learn | BatDetect v1.3 (default values) |
| [ChiroEcho](https://arxiv.org/abs/2608.18191) | Species + genus + distribution (41/48 European species) | not stated | code/weights not stated | unknown | preprint 2026-08 | Watch | BatDetect v1.3 (genus fallback) |
| [BTO Acoustic Pipeline](https://www.bto.org/data/tools-products/acoustic-pipeline) | Hosted classification service, 69 species | cloud | proprietary, free under fair use/data sharing | cloud upload | active | Learn | export step v1.3/v1.4 |
| [NABat ML](https://www.usgs.gov/software/north-american-bat-monitoring-program-nabat-acoustic-ml-version-200) | Bat classifier, North America | deep learning | not found | not stated | v2.0.0 (USGS) | Learn | reference (method) |
| [BatClassify_RPi](https://github.com/FloMee/BatClassify_RPi) | Pi port of a UK classifier | not stated | no licence | Pi port | 2023-10, orphaned | Avoid | — |
| [soundevent](https://github.com/mbsantiago/soundevent) | Data model for sound events | Python | MIT | library | v2.10.0 (2025-12) | Learn | core schemas v0.9 (detections) |
| [Whombat](https://github.com/mbsantiago/whombat) | Annotation tool | Python | GPL-3.0 (only as a separate program) | desktop/server | v0.9.0 (2026-05), active | Learn | DACH training data after v1.3 |
| [ChiroVox](https://peerj.com/articles/12445) | Open bat call library | dataset | commercial use prohibited (NC) | — | paper 2022 | Learn | validation data v1.3 |
| [GUANO / guano-py](https://github.com/riggsd/guano-py) | Metadata standard + Python library | Python | MIT (lib); spec without licence file | pure Python; check 3.14 | guano-py 1.0.16 (push 2025-03) | Reuse | Processor/clip export v0.9, v1.3 |
| [Teensy-Bat-Detector](https://github.com/DD4WH/Teensy-Bat-Detector) | Handheld detector (heterodyne, time expansion) | C++ (Teensy) | MIT | not Pi | 2016, orphaned | Learn | Web-Interface "listen in" after v1.1 |
| [AudioMoth-USB-Microphone](https://github.com/OpenAcousticDevices/AudioMoth-USB-Microphone) | Firmware: AudioMoth as a USB microphone ≤384 kHz | C (EFM32) | MIT | proven on the Pi (acoupi, BattyBirdNET-Pi) | v1.3.3 (2026-09-28) | Reuse | Controller (microphone profile) |
| [Dodotronic UltraMic 384K](https://media.nhbs.com/equipment/Ultramic384BLK%20User%20Guide.pdf) | Ultrasonic USB microphone | hardware, USB 2.0 full speed | proprietary | driverless according to users; 384 kHz on the Pi unproven | commercial product | Watch | Controller (profile after measurement) |
| [Pettersson M500-384](https://www.nhbs.com/pettersson-m500-384-usb-ultrasound-microphone) | Ultrasonic USB microphone | hardware, USB 2.0 full speed | proprietary | driverless according to the dealer; boot problem on the Pi 4 (unconfirmed) | commercial product | Watch | Controller (profile with quirks) |
| [AudioMoth-Firmware-Basic](https://github.com/OpenAcousticDevices/AudioMoth-Firmware-Basic) | Recorder firmware (names, GUANO, T.WAV) | C (EFM32) | MIT | MCU, not Pi | 1.12.2 (2026-09-26), very active | Learn | Processor (names, GUANO) v0.8.1–v0.9 |
| [AudioMoth-GPS-Sync](https://github.com/OpenAcousticDevices/AudioMoth-GPS-Sync) | GPS time: WAV + sync CSV, aligned offline | C firmware + app | GitHub detects none; README names MIT | MCU | push 2026-09-28 | Learn | Recorder/Processor v0.8.1 (time quality) |
| [Bugg / buggd](https://github.com/bugg-resources/buggd) | CM4 recorder + recording/upload daemon | Python, systemd, FFmpeg (MP3) | CC BY-NC-SA 4.0 (compatible) | CM4 | buggd 2024-11 (dormant), docs 2026-08 | Learn | Controller self-test, provisioning v1.0 |
| [Solo / amon](https://github.com/solo-system/amon) | Pi recorder with calendar scripts | Shell/Python | GPL-2.0 | Pi | 2019 / 2022, orphaned | Learn | Controller (profiles), v1.0 |
| [CloudedBats WURB-2026](https://github.com/cloudedbats/wurb_2026) | Pi bat recorder with web UI | Python, FastAPI, sounddevice | MIT | Pi, ~5 W | push 2026-10-23, active | Reuse | Controller (quirks, udev), GPS, sun scheduler |
| [CARACAL / caracal-python](https://github.com/acmarkham/caracal-python) | GPS-synchronized 4-channel logger + inventory tool | Python | MIT (tool) | not Pi (as far as known) | push 2026-01-07 | Learn | Processor (self-describing offload) |
| [RFCx Guardian](https://github.com/rfcx/guardian-software) | Solar edge recorder, GSM/satellite | Android | Apache-2.0 | not Pi | 2023-11 (dormant); Companion 2026-09 | Learn | v1.5 Metered Uplinks |
| [ecoPi:Bird (OekoFor)](https://oekofor.netlify.app/en/portfolio/ecopi-bird2d_en) | Proprietary Pi bird recorder (Freiburg) | Raspberry Pi, details unknown | proprietary | Pi | 100 devices 2019/2020 | Watch | v1.0 field trial (comparison) |
| [Song Meter Mini 2](https://www.wildlifeacoustics.com/uploads/user-guides/html/Mini2_UserGuide/en/oxy_ex-1/topics/8239_guano_metadata_fields.html) | Commercial ARU (reference) | proprietary | proprietary | — | active | Learn | Processor (summary/diagnostics), calibration check |
| [Orcasound orcanode](https://github.com/orcasound/orcanode) | Hydrophone streaming node | Docker, ALSA, FFmpeg | AGPL-3.0 | Pi 3B | push 2026-11-25, active | Learn | v1.1 Live Stream, Controller (ALSA names) |
| [Nature40 BatRack / pimod](https://github.com/Nature40) | Multi-sensor unit / Pi image builder | Python, Pi | GPL-3.0 | Pi only | BatRack 2022 (dormant), pimod 2026-11 | Learn | v0.14 Rollout (images) |
| [phonometry](https://github.com/jmrplens/phonometry) | Sound level (IEC 61672/61260), calibration | Python ≥3.12, NumPy, SciPy | MIT (+ EASA-ANP data) | yes, pure NumPy/SciPy | v4.0.1 (2026-11-20), active | Reuse | new soundlevel worker; microphone profile v0.9/v1.0 |
| [python-acoustics](https://github.com/python-acoustics/python-acoustics) | Classic acoustics library | Python | BSD-3-Clause | yes | archived 2023-12 | Avoid | — |
| [DNMS](https://github.com/hbitter/DNMS) | Noise sensor, sensor.community (LAeq, third-octave bands) | C++ (Teensy 4.0), ICS-43434 | GPL-3.0 | own MCU | push 2026-10-07 | Learn | soundlevel worker (metrics, mounting) |
| [BirdNET+ V3.0.1](https://zenodo.org/records/17571190/latest) | Multi-taxa classifier (11,709 species) | ONNX, TFLite, TorchScript; 32 kHz | weights Apache-2.0 + Acceptable Use Policy | FP16 exports available; Pi 5 runtime unmeasured | v3.0.1 (2026-11-19) | Reuse | BirdNET worker (multi-taxa upgrade) |
| [ECOSoundSet](https://arxiv.org/abs/2504.20776) | Dataset of European orthopterans/cicadas incl. DE | dataset (Zenodo) | paper CC BY 4.0; audio per recording | — | preprint 2025 | Learn | evaluation of insect labels |
| [EarthChirp](https://ecoevorxiv.org/repository/view/13579/) | Training-free insect recognizer on Perch 2.0 | Python lib + classifier head | not found | without GPU (according to the preprint) | preprint | Watch | insect head after v1.3 |
| [OpenSoundscape](https://github.com/kitzeslab/opensoundscape) | Recognition + TDOA localization | Python, PyTorch, pandas | MIT | heavy; Python <3.14 | v0.13.2 (2026-06-30) | Learn | offline tool for v1.4 exports |
| [pyroomacoustics / ODAS](https://github.com/LCAV/pyroomacoustics) | Direction estimation (DOA), beamforming | Python / C | MIT | probably; unmeasured | push 2026-11-21 / 2026-10-26 | Watch | single-station DOA after v1.3 |
| [Bird@Edge](https://github.com/umr-ds/BirdEdge) | ESP32 Wi-Fi microphone nodes → hub | C / Python | no licence | hub pattern fits | 2023-03, dormant | Learn | network audio sources (after v1.3) |
| [birdnet](https://github.com/birdnet-team/birdnet) | Inference package | Python, ONNX Runtime | Code MIT; model V3.0 Apache-2.0 + AUP; older models CC BY-NC-SA 4.0 | 3.14 ok, without TensorFlow | active (v1.6.0, 2026-11-24) | Reuse | BirdNET worker (now) |
| [scikit-maad](https://github.com/scikit-maad/scikit-maad) | Acoustic indices, sound levels | Python | BSD-3-Clause | pure Python; Pi runtime unmeasured | v1.5.2 (2026-02) | Reuse | Index worker; v1.2; v1.4 |
| [YAMNet](https://github.com/tensorflow/models/tree/master/research/audioset/yamnet) | Sound event classifier (speech, noise) | TF; LiteRT; Hailo HEF | Apache-2.0 according to TF models (check) | CPU via LiteRT; Hailo-8L 13,405 FPS (vendor figure, x86 host) | Upstream in tensorflow/models | Reuse | Privacy and noise worker |
| [Sage Continuum Speech Redaction](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge) | Pattern: speech redaction at the edge | YAMNet via ai_edge_litert | – (technical article) | aarch64 CPU (Jetson), not measured on a Pi | 2026 | Learn | Privacy worker; retention |
| [NatureLM-audio](https://huggingface.co/EarthSpeciesProject/NatureLM-audio) / [AVEX](https://github.com/earthspecies/avex) | Foundation models (ESP) | PyTorch, BEATs, Llama-3.1-8B | Code MIT; weights CC BY-NC-SA 4.0 | NatureLM no; AVEX only Python 3.11–3.13 | active (2026-11) | Learn | Offline evaluation |
| [BirdSet](https://github.com/DBD-research-group/BirdSet) / [bacpipe](https://github.com/bioacoustic-ai/bacpipe) | Benchmark, embedder comparison | Python | BirdSet: code BSD-3, data CC BY-NC 4.0; bacpipe: Apache-2.0 | offline, not on the station | Push 2026-05 / v1.3.6 (2026-11) | Learn | Model selection on the workstation |
| [Koogu](https://github.com/shyamblast/Koogu) / [ANIMAL-SPOT](https://github.com/ChristianBergler/ANIMAL-SPOT) | Training frameworks | Python | GPL-3.0 | – | little activity (release 2023-08 / push 2024-04) | Avoid | – (GPL, barely maintained) |
| [LiteRT](https://github.com/google-ai-edge/LiteRT) | Edge runtime | C++, Python (ai-edge-litert) | Apache-2.0 | cp314 aarch64 wheel (2.4.0, 2026-11-20) | very active | Reuse | Analysis workers |
| [ONNX Runtime](https://pypi.org/project/onnxruntime/) | Edge runtime | C++, Python | MIT | cp314 aarch64 wheel (1.32.0, 2026-11-13) | active | Reuse | Analysis workers |
| [TensorFlow](https://pypi.org/project/tensorflow/) / [tflite-runtime](https://pypi.org/project/tflite-runtime/) | ML runtime | C++, Python | not surveyed | no cp314 wheels | tflite-runtime last 2023-10 | Avoid | – (blocks Python 3.14) |
| [Hailo AI HAT+ 2](https://www.raspberrypi.com/news/introducing-the-raspberry-pi-ai-hat-plus-2-generative-ai-on-raspberry-pi-5/) / [Hailo Model Zoo](https://github.com/hailo-ai/hailo_model_zoo) | NPU accelerator | Hailo-10H, HailoRT, Dataflow Compiler | Zoo and libhailort MIT; hailonet LGPL-2.1+ | Pi 5 via PCIe; oversized for audio | active (HailoRT 5.5.0, 2026-10) | Watch | only with many channels |
| [USearch](https://github.com/unum-cloud/usearch) / [sqlite-vec](https://github.com/asg017/sqlite-vec) / [LanceDB](https://github.com/lancedb/lancedb) | Vector index | Python wheels | Apache-2.0 / MIT or Apache-2.0 / Apache-2.0 | aarch64 wheels available | active; sqlite-vec still alpha | Watch | v0.9 embedding storage (measure first) |
| [cpal](https://github.com/RustAudio/cpal) | Audio I/O | Rust | Apache-2.0 | ALSA fixes only in 0.18.0; ARM rate bug #422 open | active (v0.18.2, 2026-08) | Avoid | Recorder stays with FFmpeg |
| [alsa-rs](https://github.com/diwic/alsa-rs) | ALSA binding | Rust | Apache-2.0/MIT | Basis of CamillaDSP on the Pi | active (0.12.1, 2026-07) | Watch | shadow experiment only |
| [flacenc](https://github.com/yotarok/flacenc-rs) / [opus](https://github.com/SpaceManiac/opus-rs) / [sd-notify](https://github.com/lnicola/sd-notify) | Codecs, systemd notify | Rust | Apache-2.0 / MIT or Apache-2.0 / MIT or Apache-2.0 | – | flacenc young (42 stars, SIMD only on nightly) | Avoid | no gain over FFmpeg and Python |
| [ort](https://github.com/pykeio/ort) / [tract](https://github.com/sonos/tract) | Rust inference | Rust (ONNX Runtime or pure) | MIT or Apache-2.0 | ort proven on aarch64; tract with op gaps | ort 2.0.0-rc.15; tract 0.23.10 (2026-11) | Watch | only if a Rust worker is ever built |
| [rustfft](https://github.com/ejmahler/RustFFT) / [realfft](https://github.com/HEnquist/realfft) / [rubato](https://github.com/HEnquist/rubato) | Basic DSP building blocks | Rust | MIT or Apache-2.0 (realfft MIT) | mature, platform-neutral | active (2025–2026) | Watch | v0.11 renderer, only via PyO3 |
| [PyO3](https://github.com/PyO3/pyo3) / [maturin](https://github.com/PyO3/maturin) | Rust-Python bridge | Rust | MIT or Apache-2.0 | abi3/abi3t, also 3.14t | active (0.30.1 / 1.16.0) | Watch | only with a measured bottleneck |
| [spectrograms](https://github.com/jmg049/Spectrograms) | Spectrogram library | Rust with Python bindings | MIT | GIL-free, streaming; unmeasured on a Pi | young (19 stars, 2.2.0 2026-11-25) | Watch | v0.11 overview images |
| [birdsong](https://github.com/dburman/birdsong) | 24/7 bird station | Rust, tract, FFmpeg | MIT | Measured on a Pi 4 (project's figures) | new (v0.2.0, 2026-11; 0 stars) | Learn | Recorder/Processor timing; golden tests |
| [birda](https://github.com/tphakala/birda) / [birdnet-onnx](https://github.com/tphakala/rust-birdnet-onnx) | CLI and Rust library | Rust, ort | MIT (models with their own licences) | aarch64 via ort | active (v1.8.1 / 2.0.0-rc.19) | Watch | optional batch re-analysis |
| [BirdNet-Behavior](https://github.com/tomtom215/BirdNet-Behavior) | Station (BirdNET-Pi in Rust) | Rust, ort, DuckDB | CC BY-NC-SA 4.0 | 2 GB Pi according to the project; glibc ≥2.39 | active (v0.19.0, 2026-11) | Learn | Capture pattern; levels; backups |
| [CamillaDSP](https://github.com/HEnquist/camilladsp) | DSP engine | Rust, alsa, rubato | GPL-3.0 | Pi binaries; 192 kHz on a Pi 4 (project's figure) | active (v4.1.3, 2026-04) | Learn | Rate Adjust idea; no code |
| [sonogram](https://github.com/psiphi75/sonogram) / [audioMotion-analyzer](https://github.com/hvianna/audioMotion-analyzer) | Spectrogram, spectrum analysis | Rust / JavaScript | GPL-3.0+ / AGPL-3.0 | – | 2025-08 / 2026-07 | Avoid | – (copyleft) |
| [BirdNET-Pi](https://github.com/Nachtzuster/BirdNET-Pi) / [Chirpity](https://github.com/Mattk70/Chirpity-Electron) | Station / desktop analyser | PHP, Python, Icecast / Electron, wavesurfer 8 | CC BY-NC-SA 4.0 | Pi / desktop | Fork slowed down (2026-02) / active (v6.3.1) | Learn | v1.1 pitch shift; daylight bands |
| [wavesurfer.js](https://github.com/katspaugh/wavesurfer.js) | Waveform and spectrogram in the browser | TypeScript | BSD-3-Clause | Browser; decodes at 8 kHz by default | very active (8.1.1, 2026-11-24) | Reuse | v0.11 Inspector; ADR-0021 to 8.x |
| [Apache ECharts](https://github.com/apache/echarts) | Charts, heatmaps, calendars | TypeScript | Apache-2.0 | Browser | active (push 2026-11-25) | Reuse | v0.11 day grid and statistics |
| [QUT web-components](https://github.com/ecoacoustics/web-components) | Verification grid, spectrogram element | Lit, Shoelace | MIT | Browser | active (v7.1.0; push 2026-11-02) | Learn | v0.11 review queue (prototype first) |
| [baw-server](https://github.com/QutEcoacoustics/baw-server) / [audio-analysis](https://github.com/QutEcoacoustics/audio-analysis) | Media API with cache; LDFC spectrograms | Ruby on Rails / C# | Apache-2.0 | Server | active / dormant (release 2023-09) | Learn | v0.10 audio excerpts; Processor overviews |
| [Arbimon](https://help.rfcx.org/arbimon/analyze/pattern-matching/what-is-pattern-matching/) / [BirdWeather](https://www.birdweather.com/) / [Haikubox](https://apps.apple.com/us/app/haikubox/id1598139196) / [Merlin](https://www.allaboutbirds.org/news/whats-that-bird-song-merlin-bird-id-can-tell-you/) | Platforms and apps | SaaS, apps | proprietary | – | active | Learn | v0.11 everyday view and validation |
| [hls.js](https://github.com/video-dev/hls.js) / [MediaMTX](https://github.com/bluenviron/mediamtx) / [icecast-metadata-player](https://github.com/eshaz/icecast-metadata-js) | Live audio playback and server | TypeScript / Go / JavaScript | Apache-2.0 / MIT / unchecked | Browser or station | active (2026-11) | Watch | v1.1 Livesound |
| [Avicommons](https://avicommons.org/) / [Wikimedia Commons](https://commons.wikimedia.org/wiki/Commons:Machine-readable_data) / [iNaturalist](https://pyinaturalist.readthedocs.io/en/main/modules/pyinaturalist.v1.taxa.html) | Sources for species images | Dataset, APIs | Licence per image (Avicommons 66.5% CC BY-NC); Avicommons repo without a licence | fetch once, cache locally | Avicommons: one person (push 2026-08) | Reuse | v0.11 species images with attribution |
| [Camtrap DP (incl. acoustic test profile 1.0.2)](https://github.com/tdwg/camtrap-dp) | Data standard | Frictionless Data Package, Table Schemas | MIT | n/a | active (push 2026-09-28); acoustic v2 planned 2026-12 to 2027-11 | Reuse | v0.9 schema (deployments), v1.4 Parquet |
| [Audiovisual Core](https://ac.tdwg.org/termlist/) | Data standard (TDWG) | Term list | CC BY 4.0 (repo) | n/a | Term list 2026-02-24 | Reuse | v0.9 fields, v1.4 export |
| [Humboldt Extension](https://eco.tdwg.org/list/) | Data standard (DwC extension) | Term list | not stated | n/a | ratified 2024-02-28; term list 2026-05-26 | Reuse | v0.9 deployments (effort), v1.4 export |
| [Open Ecoacoustics metadata-standard](https://github.com/ecoacoustics/metadata-standard) | Convention (draft) | Markdown specification | CC BY-SA 4.0 (text) | n/a | Draft, push 2026-07-01 | Reuse | Recorder/Processor (file names, units) |
| [GUANO](https://github.com/riggsd/guano-spec/blob/master/guano_specification.md) | Metadata format | RIFF chunk guan, UTF-8 | none stated | n/a | v1.0 stable since 2017 | Reuse | Processor (FLAC tags), v1.3 WAV export |
| [guano-py](https://github.com/riggsd/guano-py) | Library | Python | MIT | yes | stable, little activity (push 2025-03-09) | Reuse | v1.3 BatDetect (WAV export) |
| [AviList](https://www.avilist.org/?p=6) | Taxonomy (birds) | Checklist, annual | freely downloadable, licence not stated | n/a | v2025 (11,131 species) | Reuse | v0.9 species |
| [Wikidata taxon IDs (P14607 instead of P846)](https://www.wikidata.org/w/api.php?action=wbgetentities&ids=P3444%7CP2426%7CP2026%7CP846%7CP5257&props=labels%7Cdescriptions&languages=en&format=json) | Taxonomy, multilingualism | Wikidata properties | not stated | n/a | P846 legacy since 2026 | Reuse | v0.9 species (i18n JSONB) |
| [BirdWeather API v1](https://app.birdweather.com/api/v1) | Platform/API | REST (station token), GraphQL | no data or usage licence found | n/a | active | Reuse | v1.x uploader (opt-in, only after the speech gate) |
| [Acoustic Workbench (baw-server) / A2O](https://github.com/QutEcoacoustics/baw-server) | Platform/server | Rails REST API | Apache-2.0; A2O data CC BY 4.0 | Server, not station | very active (push 2026-11-20) | Watch | Fleet server, export compatibility |
| [GBIF IPT (Darwin Core Archive)](https://github.com/gbif/ipt) | Publication route | Server | Apache-2.0; datasets only CC0, CC BY, CC BY-NC | Server (partner institution) | very active (push 2026-11-25) | Watch | v1.4+ and fleet (reviewed data only) |
| [Zenodo](https://developers.zenodo.org/) | Data repository | REST API | not stated | n/a | 50 GB and 100 files per record | Reuse | v1.4 annual snapshot |
| [iNaturalist](https://forum.inaturalist.org/t/upload-list-of-birds-detected-by-sound/60604) | Citizen-science platform | API v1 (sounds) | Sound licences incl. CC BY, CC BY-NC | n/a | – | Avoid | no auto-upload; only manual export of reviewed clips |
| [ecoVAD](https://github.com/LeonardoViotti/ecoVAD) | Speech detector (VAD) | not stated | CC BY-NC-SA 4.0 (README) | unverified; compact models published | inactive (push 2023-08-10) | Reuse | Speech worker, v0.9 speech_state |
| [GBIF guide on sensitive species](https://docs.gbif.org/sensitive-species-best-practices/master/en/) | Guide | – | CC BY-SA 4.0 | n/a | 2020 | Learn | v0.9 species.sensitivity, v0.10 Station API, v1.4 export |
| [Podman auto-update + Quadlet](https://docs.podman.io/en/latest/markdown/podman-auto-update.1.html) | Update and rollback (app) | Podman, systemd | Apache-2.0 | yes | very active (v6.2.1, 2026-11-24) | Reuse | v0.13 Quadlets, v0.14 updates |
| [greenboot-rs](https://github.com/fedora-iot/greenboot-rs) | Health check and rollback | Rust | BSD-3-Clause | pattern only (Fedora on the Pi 5 immature) | active (v0.16.7, 2026-11-24) | Learn | v0.14 post-update check |
| [RAUC](https://github.com/rauc/rauc) | OS A/B update | tryboot backend | LGPL-2.1 | Pi 5 documented (Bootlin, HAOS) | active (v1.15.2, 2026-03-27) | Watch | Partition layout before v1.0, fleet |
| [openBalena](https://github.com/balena-io/open-balena) | Fleet platform | Server | AGPL-3.0 | – | active (v5.0.0, 2026-11-16) | Avoid | – |
| [rpi-image-gen](https://github.com/raspberrypi/rpi-image-gen) | Image builder | Raspberry Pi tooling | BSD-3-Clause | yes | active (v2.9.0, 2026-10-23) | Reuse | v0.14 installation, fleet |
| [Witty Pi 5 HAT+](https://www.uugear.com/product/witty-pi-5/) | Power HAT | RP2350 firmware | BSD-3-Clause (firmware, software) | yes (HAT+, up to 5 A) | new (push 2026-11-16) | Watch | Solar and battery stations (undervoltage) |
| [chrony](https://github.com/mlichvar/chrony) | Time synchronization | System service | GPL-2.0 (only as a standalone service) | yes | active (push 2026-11-19) | Reuse | v0.8.1 clock-sync marker |
| [Tailscale (Caddy certificates)](https://tailscale.com/kb/1190/caddy-certificates) | VPN, remote access | tailscaled + Caddy | BSD-3-Clause | yes | very active (v1.104.7, 2026-11-12) | Reuse | v0.12 Secure Access |
| [Healthchecks](https://github.com/healthchecks/healthchecks) | Dead man's switch | Server, self-hosted | BSD-3-Clause | Server | active (v5.0.3, 2026-10-27) | Reuse | v0.8.1 heartbeat, v1.0 |
| [ntfy](https://github.com/binwiederhier/ntfy) | Notification | Push service | Apache-2.0 | yes | very active (v2.38.2, 2026-11-24) | Reuse | v1.0 alerts |
| [Netdata](https://github.com/netdata/netdata) | Monitoring | Agent + dashboard | GPL-3.0; dashboard proprietary (NCUL1) | – | very active | Avoid | – |
| [DWD Open Data](https://opendata.dwd.de/climate_environment/CDC/Terms_of_use.pdf) | Weather data | – | CC BY 4.0 | n/a | – | Reuse | v1.2 Weather |
| [wetterdienst](https://github.com/earthobservations/wetterdienst) | Weather data library | Python, polars-friendly | MIT | yes | very active (v0.199.0, 2026-11-25) | Reuse | v1.2 Weather (Processor or worker) |
| [Bright Sky](https://github.com/jdemaeyer/brightsky) | Weather API over DWD | Python (PyPI), JSON | MIT | yes (self-hostable) | Push 2026-10-20, no GitHub releases | Reuse | v1.2 Weather |
| [Open-Meteo](https://open-meteo.com/en/terms) | Weather API | – | Data CC BY 4.0; server AGPL-3.0; free API non-commercial only | n/a | very active (1.8.0, 2026-11-03) | Watch | v1.2 optional |
| [Adafruit CircuitPython BME680](https://github.com/adafruit/Adafruit_CircuitPython_BME680) | Sensor driver | Python, Blinka | MIT | yes (Pi 5 GPIO backend unverified) | active (3.7.16, 2026-04) | Reuse | v1.2 sensor worker |
| [Bosch BSEC2](https://github.com/boschsensortec/Bosch-BSEC2-Library) | IAQ library | Binary library | proprietary | – | 1.10.2610 (2025-05) | Avoid | not in the image |
| [DDA-Merkblatt autonome Audioaufnahmen (ornitho.de, ADEBAR 2)](https://adebar.dda-web.de/downloads/Merkblatt_autonome_Audioaufzeichnungen.pdf) | Guide and reporting route (DE) | – | – | n/a | As of 26.01.2026 | Reuse | v0.9 validation, v0.10 Station API, v0.11 export |
| [HGON NocMig standard V1.1](https://hgon.de/fileadmin/HGONContent/03-Beobachten/07-NocMig/NocMig_Methodenstandardisierung_V1.1.pdf) | Method standard (DE) | – | – | n/a | V1.1 (10/2023) | Reuse | v0.9 twilight window, v0.11 export |
| [Trektellen (NocMig)](https://www.trektellen.nl/static/doc/3-Troost-_32-1-2-1.pdf) | Reporting platform | – | Terms of use not found | n/a | NocMig data type since 2018 | Learn | v0.10 and v0.11 export (hourly) |
| [TABMON](https://repository.naturalis.nl/pub/802006/Cretois-2025-TABMON-A.pdf) | European PAM network | Bugg, BirdNET 2.4, Parquet, DuckDB, FastAPI | Paper CC BY; pipeline without a licence | n/a | Pipeline push 2026-03-10 | Learn | v1.4 Parquet, v0.11 review |
| [HLNUG pilot Akustisches Vogelmonitoring 2023](https://hlnug.de/fileadmin/dokumente/naturschutz/Vogelschutzwarte/Forschung/2023/Akustisches_Vogelmonitoring_2023_Layout.pdf) | State pilot (DE) | Android listening box, BirdNET 2.3 | – | n/a | Final report 18.01.2024 | Learn | v0.9 thresholds per species |
| [Tierstimmenarchiv (MfN)](https://gbif.org/dataset/b7ec1bf8-819b-11e2-bad2-00145eb45e9a) | Reference archive | GBIF dataset (ABCD 2.06) | CC BY 4.0 (dataset), differing per recording | n/a | 34,258 records on GBIF | Reuse | v0.11 reference clips (check licence per recording) |
| [LfU Bayern: acoustic bat records](https://www.lfu.bayern.de/natur/fledermausschutz/lautaufzeichnungen/index.htm) | Guide (DE) | – | – | n/a | – | Reuse | v1.3 BatDetect |
| [Bird@Edge (Nature 4.0, Marburg)](https://developer.nvidia.com/embedded/community/jetson-projects/bird_at_edge) | Research system | ESP32 microphones, Jetson Nano | no licence file | no (Jetson) | Push 2023-03-16 | Learn | later: multi-node station |


## 6. Pitfalls, open questions and own measurements

### Pitfalls

What Silvasonic should not do, and why:

- **Pulling GPL/AGPL code into the codebase.** This concerns acoupi, Whombat, whoBIRD, Tadarida-C, orcanode and CamillaDSP. GPL is not compatible with CC BY-NC-SA 4.0. Ideas may be adopted; programs may only be run unmodified and separately (e.g. Whombat as an external review tool). Licence matrix: [acoupi](https://github.com/acoupi/acoupi), research notes (acoustic recorders and frameworks).
- **Using BirdNET preview weights or preview conversions.** The 2025 previews were under different terms (CC BY-SA), and these cannot be relicensed. Use only the release files ([Zenodo 3.0.1](https://zenodo.org/records/24362980)).
- **Bundling NC species images into the container image.** 66.5% of the Avicommons images are CC BY-NC. It is better to fetch them at runtime, cache them and store author, licence and source; an ADR decides on an allow list ([avicommons.go](https://github.com/tphakala/birdnet-go/blob/main/internal/imageprovider/avicommons.go)). A filter that admits only permissive images would leave about three quarters of the species without an image.
- **Hard-wiring Open-Meteo's free API as the weather source.** It is free only for non-commercial use and limited to 10,000 calls per day. Users report 429 errors even below that limit, and the server is under AGPL ([Terms](https://open-meteo.com/en/terms), [#438](https://github.com/open-meteo/open-meteo/issues/438)). For Germany, the DWD via Bright Sky or wetterdienst is the better route.
- **Introducing balena/openBalena or Netdata.** openBalena is AGPL and a parallel platform. With Netdata, the dashboard is proprietary ([NCUL1](https://scancode-licensedb.aboutcode.org/netdata-ncul1.html)), the local dashboard is limited to 5 nodes ([Forum](https://community.netdata.cloud/t/suddenly-local-dashboard-is-limited-to-5-nodes/7111)), and Netdata announced Netdata Cloud as SSO for access to the agent dashboard.
- **Using the overlay file system from raspi-config with NVMe.** Under Bookworm it made all mounts except `/boot` read-only ([bookworm-feedback #137](https://github.com/raspberrypi/bookworm-feedback/issues/137)), but the data partition must stay writable. Better: ext4 with a separate data partition, short segments with fsync, later an A/B root.
- **Using BirdNET's Human classes as a privacy filter.** They are unreliable for that ([Sage](https://sagecontinuum.org/science/2026/speech-redaction-at-the-edge)). What is needed is a dedicated speech model with hysteresis that works fail-closed. § 201 StGB makes the unauthorized recording of privately spoken words a criminal offence (research notes on German and European initiatives).
- **Automatically uploading unverified detections to iNaturalist, eBird, xeno-canto or observation.org.** These platforms expect observations verified by humans, and iNaturalist prohibits machine-generated content without moderation ([iNat forum](https://forum.inaturalist.org/t/upload-list-of-birds-detected-by-sound/60604)). At most, offer "export verified clip".
- **Building a restart backoff that is never reset.** In BirdNET-Go it escalated across widely spaced faults and caused about five times more downtime than the fault itself ([#4080](https://github.com/tphakala/birdnet-go/issues/4080)).
- **Updating the Recorder mid-segment or hooking it to the default `podman-auto-update.timer`.** Every image update restarts the unit and so tears a gap in the recording. A rollback resets only images, not a DB migration ([podman-auto-update](https://docs.podman.io/en/latest/markdown/podman-auto-update.1.html)).
- **Putting the ultrasonic trigger into the Recorder.** The Recorder always records; trigger and classification belong in the expendable worker (research notes on bats).
- **Putting ultrasound into the live stream.** Opus ends at 48 kHz ([RFC 6716](https://www.rfc-editor.org/rfc/rfc6716)), and Ogg Opus does not play reliably on iOS ([WebKit 183852](https://bugs.webkit.org/show_bug.cgi?id=183852)).
- **Training a permissive model on NC training data.** ChiroVox and the BattyBirdNET sets are NC and NC-SA respectively and would "infect" a permissive model. For a fine-tune for rhinolophids, there is also BatDetect2's hard-coded upper limit of 120 kHz ([Issue #78](https://github.com/macaodha/batdetect2/issues/78)).
- **Relying on a single satellite provider** (Swarm was discontinued, Astrocast has financial problems) or using PiJuice (discontinued, outdated). Source: research notes (edge fleet operations).

### Open questions

The research could not close these gaps:

- **No independent benchmarks on the Pi 5.** There are no official figures for the published BirdNET 3.0.1 models. The figures for Perch v2 (630 → 270 ms per inference) come from BirdNET-Go release notes, those for BSG-BATS and BatDetect2 from runs on laptops or an Apple M3. Nor is there a comparison between BirdNET-Go's single Go process and a Python design with several containers.
- **Licence details.** The licence of the Perch 2.0 weights has not been verified on Kaggle. Whether the `LICENSE` in `bsgbat.zip` (469.2 MB, not downloaded) differs from the Zenodo record is open. The BSG-BATS training recordings are subject to the licences of the individual xeno-canto recordings; no licence was found for the portal annotations. According to `LICENSE.md`, BatDetect2 is under CC BY-NC 4.0; the GitHub API reports `NOASSERTION`. Bird@Edge and the TABMON pipeline name no licence; here the authors would have to be asked.
- **Data from NC models.** Which licence applies to detections from NC models must be clarified before any commercial or fleet use.
- **BirdWeather.** The terms-of-service URL returned 404. So the rights to uploaded soundscapes are unclear, as is the operator.
- **Legal situation.** § 201 StGB and the GDPR need a legal review; Lunk, Tolkmitt & Engler (2025, Vogelwelt 142:197–209) provide the basis for it.
- **Commercial reference tools.** The 2026 state of BatExplorer, bcAdmin/batIdent, Kaleidoscope Pro and SonoBat (features, import formats) was not researched.
- **Field reports on the Pi 5.** None were found on power draw, thermals or NVMe lifetime; the reported hang when rebooting the Pi 5 under a watchdog is unverified.
- **Browsers.** How browsers accept an `AudioContext` at 384 kHz and how wavesurfer v8 behaves at ultrasonic rates is untested.
- **Species gaps.** There is no open, maintained detector for European nocturnal flight calls (NFC). For German bats, *Myotis myotis*, *M. emarginatus* and *M. dasycneme* are missing from both models.
- **Standards in flux.** Camtrap DP for acoustics will only be developed from Dec 2026 to Nov 2027. Biodiversa+ ABMS states that there are no uniform standards for automated monitoring yet, and the NMZB funds the development of standards and metadata models.
- **Fedora IoT bootc with greenboot** is not yet ready on the Pi 5 (microSD only, no rev. d0) and remains a watch item.

### Measurement plan for the reference hardware

All third-party figures in this report are indicative values. What counts are measurements on the Pi 5 reference station under the real limits from ADR-0020 (`cpus`, `memory`, `oom_score_adj`), while the Recorder runs in parallel.

| Measurement | Procedure | Decides on | Milestone |
|---|---|---|---|
| BirdNET 3.0.1 versus 2.4 | Real-time factor, peak RSS and CPU per hour of audio, with and without a regional species list (indicative values: ~0.7 GB RAM according to third parties from preview conversions, 2–3× compute time according to the Analyzer example on M1) | Default model, worker limits | `v0.9` / `v1.0` |
| Perch 2.0 (LiteRT/ONNX, int8) | Latency per 5 s window at 1–4 threads, RAM, the question of the Flex delegate (third-party indicative value: 0.3–0.44 s) | Embedding worker yes or no | `v0.9` |
| BSG-BATS and BatDetect2 ONNX | One checkpoint versus the ensemble of six models, on real 384 kHz segments: real-time factor and RAM (third-party indicative values: one BSG-BAT checkpoint with 203–242 MB peak RSS according to BirdNET-Go; BatDetect2 ONNX with 0.18 CPU-s per second of audio on Apple M3) | v1.3 limits; the plan's figure of "≥600 MB" is probably too high | `v1.3` |
| Stability of 384 kHz recording over weeks | Gaps, xruns and drift in ppm per microphone, plus the negotiated rate, under full worker load and heat | Prime Directive, microphone profiles | `v0.8.1` / `v1.0` |
| Recorder under faults | Deliberately drive workers into OOM or a crash, fill the disk up to the free-space guard | Evidence for isolation and retention | `v0.8.1` |
| Sound level worker | phonometry against a 94 dB SPL calibrator per microphone profile; noise-floor baseline, drift over nights | Calibration metadata, drift alarm | `v1.2` |
| wavesurfer at high rates | 30-min spike on phone and laptop: v8 at 384 kHz, supported `AudioContext` rates; Ogg Opus versus HLS on iOS | ADR-0021/0036, codec for the live stream | `v0.11` / `v1.1` |
| Rollback with `podman auto-update` | Deliberately broken image with `Notify=healthy`; migration with backup; length of the gap when the Recorder restarts at the segment boundary | Update orchestration | `v0.13` / `v0.14` |
| Watchdog chain | Simulate a kernel hang and a Recorder stall; reproduce the reported Pi 5 reboot hang | Watchdog configuration | `v0.13` |
| LTE watchdog | Disconnect the modem, observe the escalation from reconnect to power cycle; rclone with `--bwlimit` and `--max-transfer` | Uplink policies | `v1.5` |
| Power draw | Idle, recording, recording plus analysis; off state with `POWER_OFF_ON_HALT=1` (indicative value ≈0.01 W) | Sizing of solar and UPS | `v1.0` |
| Speech gate | Recall and false alarms of YAMNet, Silero VAD and ecoVAD on German speech in field recordings | Allowing upload and stream | `v1.0` |
| SQLite growth | Detections per day with all scores above the floor, size after 30 days, cost of VACUUM | DB retention | `v0.9` |

### Method and limits

Eleven web researches ran in parallel on 2026-11-25 between 22:53 and 23:24 CET. Two of them were added in a second round: German and European initiatives, and multi-taxa, sound levels and arrays. The sources are mostly GitHub repositories, project documentation, papers and facts from `gh api` (licences, stars, last pushes). No code was run and no repository was cloned. Performance figures come exclusively from third parties, often from preview conversions or from other hardware. Missing hits only show that these searches found nothing, not that nothing exists. Licence statements are a technical reading, not legal advice. The underlying research notes with all evidence (English, one file per topic) are kept outside the repository and are not published.
