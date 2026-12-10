# Native Station Deployment (`deploy/native/`)

> **Status:** `partial` — **AS-IS:** release packaging (`scripts/build_release.py`), artefact fetcher (`scripts/fetch_release.py`), installer (`install.py`), acceptance check (`accept_recorder.py`), and Stage 1 hand-over (`handover.py`) are implemented and verified in unit tests against fabricated `--root` trees and fakes. **TO-BE:** execution of the CI release job on GitHub Actions and Stage 1 hand-over soak on a physical station (not yet run on a device).
> **Authority:** [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)

## Units, udev Rules, and tmpfiles

*(Maintained by the native Recorder unit package, WP-R2a.)*

---

## Release Package, Installer, Acceptance Check, and Stage 1 Hand-Over (AS-IS / TO-BE)

### Release Artefact and Local Bench Build (AS-IS)

CI builds the native Recorder release tarball in `.github/workflows/ci.yml` (`release` job, gated on `ci`, `web`, and `rust`) for `arm64` (`ubuntu-24.04-arm`) and `amd64` (`ubuntu-24.04`) inside a digest-pinned Debian 13 (`trixie`) Rust container:

* **Tarball name:** `silvasonic-<version>+<sha>-linux-<arch>.tar.zst` where `<version>` is the workspace version from `pyproject.toml` and `<sha>` is the first 8 lowercase hex characters of the tested Git commit.
* **Contents (unpacks to `/opt/silvasonic/releases/<version>+<sha>/`):**
  * `bin/silvasonic-recorder` (release build, `--locked`, stripped, compiled with `SILVASONIC_RELEASE_VERSION=<version>+<sha>`, verified against Debian 13 `DT_NEEDED` and symbol version bounds via `readelf`/`ldd`)
  * `deploy/native/**` (systemd units, slice, udev rule, tmpfiles entry, installer, acceptance check, hand-over script)
  * `manifest.json` conforming to [`contracts/release-manifest/schema.json`](../../contracts/release-manifest/schema.json) (no `min_schema_version` in Stage 1)

Build a local bench tarball for the host architecture (for example `amd64` on an `x86_64` workstation) without CI:

```bash
just release-local
```

Fetch and verify a green CI commit's release tarball into `.tmp/releases/`:

```bash
python3 scripts/fetch_release.py <commit> --arch arm64
```

`scripts/fetch_release.py` accepts only completed `success` `push` runs on `main` (refusing pull-request, non-`main`, non-`push`, failed, or in-progress runs as well as ambiguous short commit prefixes), and verifies `manifest.json` (including required fields, allowed artefact kinds, and requested architecture), commit identity, and every artefact's size and SHA-256 digest before placing the tarball in `.tmp/releases/`. On pull requests, CI still builds the tested checkout as build proof and labels it with the checked-out commit (`github.sha`); `scripts/build_release.py` refuses any `--commit` that does not match the checkout's `HEAD`.

---

### Installer (`deploy/native/install.py`) (AS-IS)

Single-file Python 3.11+ standard-library script run as `root` with the station's system Python (`/usr/bin/python3`). On Python `<3.14` (such as Debian 13's system Python 3.13), unpacking `.tar.zst` requires the `zstd` package (`sudo apt-get install -y zstd`).

Every path is scoped under `--root` (default `/`), and `systemctl`, `udevadm`, `systemd-tmpfiles`, and `runuser` are resolved on `PATH`. Every command is idempotent and converging (`install <tarball>` converges active Recorders onto that release; `rollback` points `current` at `previous`, leaves `previous` where it is, never moves forward, and reports `changed: false` once converged — moving forward is always `install <tarball>`), supports `--dry-run`, prints one JSON object to stdout, never touches recorded data, SQLite, or containers, never runs `udevadm trigger`, and never starts an inactive Recorder unit.

| Command | Effect |
| --- | --- |
| `install.py init-env --data-root <dir> --runtime-path /run/silvasonic` | Writes `/etc/silvasonic/station.env` (`0640`) if absent; never overwrites. Refuses missing or root-owned data root. |
| `install.py install <tarball>` | Verifies manifest and checksums in memory before changing anything; refuses conflicting manifests for an already-installed release id; unpacks root-owned (`0755`/`0644`) into `/opt/silvasonic/releases/<ver>+<sha>/`; runs `bin/silvasonic-recorder --version` as the station user (refusing failure or version mismatch before touching `current` or `/etc`); switches `/opt/silvasonic/current` atomically; records the union of managed host files before writing and applies host files and drop-in (`User=`, `Group=`, `ProtectHome=`, `ReadWritePaths=`) via one shared function (removing newly written host files and reloading on failed upgrades or failed fresh installs, so a failed fresh install leaves no host file behind); restarts active `silvasonic-recorder@*.service` units one at a time (default check wait `30 s`), rolling back automatically on the first failure without touching later Recorders. |
| `install.py rollback` | Switches `current` back to `previous` while leaving `previous` in place, runs the exact same host-file apply function so `/etc` matches that release, and restarts only active Recorders not yet running it one at a time (repeating `rollback` converges with `changed: false` and never moves forward). |
| `install.py status` | Prints installed releases, `current`/`previous` targets, and active Recorder units with their `/proc/<MainPID>/exe` release. |
| `install.py uninstall` | Stops and disables Recorder units and removes host files `install` placed outside `/opt`; keeps `/opt/silvasonic/releases/` and all station data. |
| `install.py prune --keep N` | Removes older releases while never removing `current` or `previous`. |

Exit codes: `0` success, `1` operational error, `2` CLI usage, `3` precondition failure, `4` verification failure, `5` rolling restart check failed (automatic rollback executed when a previous release existed; `rolled_back: false` on a fresh install).

---

### Acceptance Check (`deploy/native/accept_recorder.py`) (AS-IS)

Single-file Python 3.11+ standard-library script run on the station as the station user. Never deletes any recording. Prints one JSON object with each named check and exits `0` (all pass) or `1` (any fail):

1. `unit_and_status`: every configured Recorder unit is `active`, its `status.json` is fresh with `recorder.state == "recording"`, `version` equals `current`, and `/proc/<MainPID>/exe` lies inside `current`.
2. `window_segments_and_journal`: over `--window` seconds (default `120`), every enabled stream gained segments; exact 1:1 match between daily UTC `journal/segments-YYYY-MM-DD.jsonl` lines and audio files with exact size and SHA-256; wall time matches recorded frames divided by sample rate plus `frames_lost_before` within one segment length (and consecutive segments match within contiguity tolerance across UTC midnight and recorded gaps).
3. `recorder_verify`: `silvasonic-recorder verify --config <file>` passes on the window's files.
4. `stability_and_memory`: `start_count` and `NRestarts` unchanged during the window, no OOM kill, `MemoryCurrent < MemoryHigh`.
5. `indexed`: every journal line older than `--index-grace` seconds (default `600`) has a `recordings` row, queried from `<data-root>/database/silvasonic.db` opened strictly read-only as the database file's owner (`?mode=ro` + `PRAGMA query_only = ON`, delegated via `runuser` if the caller is not the owner so a root process never opens the WAL database; optional `--api-url` override available).
6. `--fault sigkill`: kills `MainPID` once and verifies restart within `RestartUSec + 10 s`, then checks from the journal that (1) the segment open at the kill was rescued with a journal line and verified files (size and SHA-256), (2) the next journal line starts a new `run_id` with `sequence == 0` (keeping `frames_lost_before == 0` per `segment-journal` v1.0.0; no check requires `frames_lost_before > 0` at a run start), and (3) the cross-run audio gap from the end of the killed run's rescued segment (`started_at + frames / sample_rate_hz`) to `started_at` of the new run's first line is strictly positive, reported as `cross_run_gap_s`, and below `RestartUSec + 10 s`.
7. `--fault config-change` / `--fault config-remove`: exercises in-place config reload (`start_count` unchanged) and removal (open segment finalised to journal and `standby`/`no_config`, then `recording` after atomic restore) within `5 s` (overrideable via `--fault-timeout`), always restoring the original file.
8. `--soak HOURS`: repeats checks 1–5 on a 5-minute cadence (subtracting round window time from `--soak-interval` and tracking restarts across inter-round sleeps), emitting per-round results and cumulative `totals` (`segments`, `frames_lost`, `restarts`).

Root-only USB unbind fault testing uses `--fault-usb-unbind <usb-dev>`, which refuses to run without root privileges; when run as `root`, `accept_recorder.py` requires the script itself (and any `--config` outside `<data-root>/config/recorder/`) to be root-only writable, while accepting a live non-symlink `--config` directly inside `<data-root>/config/recorder/` owned by `root` or the data root owner.

---

### Stage 1 Hand-Over (`deploy/native/handover.py`) (TO-BE on device — transitional, retired in Stage 2)

> **Important:** Stage 1 hand-over has **not** run on a physical station yet. It does not modify the Controller, `compose.yml`, or the Python container Recorder. The switched microphone shows as off in the web app while the native Recorder writes `.flac` segments and journals into the existing workspace; Indexer, analysis, and upload continue reading the workspace directory.

#### Example Hand-Written `recorder-config` File (Invented Values)

Write a configuration file (for example `/tmp/0869-0389-00000000CAFE.json`) matching the microphone's profile and [`contracts/recorder-config/schema.json`](../../contracts/recorder-config/schema.json):

```json
{
  "contract_version": 1,
  "revision": 1,
  "instance_id": "0869-0389-00000000CAFE",
  "profile_slug": "ultramic_384_evo",
  "workspace_name": "ultramic-384-evo-cafe",
  "device": {
    "kind": "usb_serial",
    "usb_vendor_id": "0869",
    "usb_product_id": "0389",
    "usb_serial": "00000000CAFE",
    "alsa_subdevice": 0
  },
  "audio": {
    "sample_rate_hz": 384000,
    "channels": 1,
    "sample_format": "S16LE"
  },
  "processing": {
    "gain_db": 12.0
  },
  "stream": {
    "raw_enabled": true,
    "processed_enabled": true,
    "segment_duration_s": 10
  },
  "output_format": "flac",
  "flac_compression_level": 5,
  "heartbeat_interval_s": 10.0,
  "ring_buffer_s": 25,
  "stall_timeout_s": 10.0
}
```

#### Operator Commands (Workstation and Station)

1. **Fetch the verified `arm64` release tarball on the workstation:**

   ```bash
   python3 scripts/fetch_release.py <commit> --arch arm64
   ```

2. **Copy the tarball, scripts, and hand-written config file to the station, then stage them in a root-owned directory:**

   ```bash
   scp .tmp/releases/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
       deploy/native/install.py \
       deploy/native/handover.py \
       /tmp/<instance-id>.json \
       <station-user>@<station-host>:/tmp/
   ```

   On the station, move the scripts and configuration into a `0700` root-owned directory before running anything as `root` (running as `root`, each tool refuses to execute if its file, `--install-script`, `--config`, or holding directory is writable by anyone other than `root`; Step 8 runs the installed release's world-readable, root-owned `/opt/silvasonic/releases/<version>+<sha>/deploy/native/accept_recorder.py` as `<station-user>`):

   ```bash
   sudo install -d -m 0700 /root/silvasonic-stage1
   sudo install -m 0644 /tmp/install.py /root/silvasonic-stage1/install.py
   sudo install -m 0644 /tmp/handover.py /root/silvasonic-stage1/handover.py
   sudo install -m 0644 /tmp/<instance-id>.json /root/silvasonic-stage1/<instance-id>.json
   sudo install -m 0644 /tmp/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
     /root/silvasonic-stage1/silvasonic-<version>+<sha>-linux-arm64.tar.zst
   ```

3. **On the station, check preconditions (changes nothing):**

   ```bash
   sudo python3 -I /root/silvasonic-stage1/handover.py \
     --api-url http://127.0.0.1:8000 \
     --data-root /home/<station-user>/silvasonic-data \
     check --microphone <instance-id> --config /root/silvasonic-stage1/<instance-id>.json
   ```

   If `check` exits `6` (`api_auth_required: true`), every decidable check (`flac_support`, `free_space`, `station_env`) passed and only `microphones_recording` is undecided behind Station API authentication; in that case switch `<instance-id>` off manually in the web app and pass `--microphone-is-off` to `forward` below. If any decidable check (`flac_support`, `free_space`) fails even when the Station API requires authentication, `check` (and `forward`) exits `3` (while still reporting `api_auth_required: true` and every check result) so you resolve those preconditions before switching the live microphone off. Read-only fallback queries against `silvasonic.db` always execute as the database file's owner via `runuser` (never as `root`).

4. **Switch one microphone forward to the native Recorder:**

   ```bash
   sudo python3 -I /root/silvasonic-stage1/handover.py \
     --api-url http://127.0.0.1:8000 \
     --data-root /home/<station-user>/silvasonic-data \
     forward /root/silvasonic-stage1/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
     --microphone <instance-id> \
     --config /root/silvasonic-stage1/<instance-id>.json
   ```

   *(If Station API requires authentication, add `--microphone-is-off` after switching the microphone off in the web app.)*

   If no `recordings` row appears for a segment recorded natively during this hand-over within `--abort-after` seconds (default `600 s`) of the first native segment, `forward` automatically executes `back` and exits `4`.

5. **Run an extended soak check as the station user (optional):**

   ```bash
   python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --soak 2
   ```

6. **Switch the microphone back to the container Recorder:**

   ```bash
   sudo python3 -I /root/silvasonic-stage1/handover.py \
     --api-url http://127.0.0.1:8000 \
     --data-root /home/<station-user>/silvasonic-data \
     back --microphone <instance-id>
   ```

   *(If Station API requires authentication, `back` moves the config aside, stops the native unit, and instructs you to re-enable the microphone in the web app; afterwards run:)*

   ```bash
   sudo python3 -I /root/silvasonic-stage1/handover.py \
     --api-url http://127.0.0.1:8000 \
     --data-root /home/<station-user>/silvasonic-data \
     back --microphone <instance-id> --wait-recording
   ```

#### What the Operator Verifies on the Device (TO-BE)

Verify every item below during the first Stage 1 soak on a physical station:

- [ ] **ARM64 binary `--version` as the station user:** `runuser -u <station-user> -- /opt/silvasonic/current/bin/silvasonic-recorder --version` exits `0`, prints `<version>+<sha>`, and names the loaded system libraries (`libasound`, `libFLAC`, `libsoxr`).
- [ ] **`.flac` precondition against the running containers:** `handover.py check` probes the running `silvasonic-processor`, `silvasonic-api`, and active analysis worker containers directly (not the checkout) and reports `flac_support.ok: true`.
- [ ] **Microphone shown as off in the web app:** during the soak, the switched microphone displays as disabled/off in the Station web app while native capture runs.
- [ ] **Container Recorder gone and capture device free before config placement:** `podman ps` shows no container Recorder for `<instance-id>` and `/proc/asound/card*/pcm*c/sub*/status` reports `closed` before `<data-root>/config/recorder/<instance-id>.json` is written.
- [ ] **First ten minutes of native capture, journal, and indexing:** `.flac` segments exist in `data/raw/` (and `data/processed/` when enabled), matching lines exist in `journal/segments-YYYY-MM-DD.jsonl` with verified sizes and SHA-256 digests, and corresponding `recordings` rows exist in `silvasonic.db`.
- [ ] **Switch gap in both directions:** record `switch_gap_s` printed at the end of `forward` and `back` (measured from the last segment before and first segment after each switch).
- [ ] **Second microphone unaffected:** when a second microphone is attached, its container Recorder continues recording without interruption throughout `forward`, soak, and `back`.
- [ ] **Clean return after `back`:** the container Recorder resumes recording for `<instance-id>`, the native config file is set aside under `<instance-id>.json.disabled-<timestamp>` (not deleted), and every natively recorded `.flac` segment and journal file remains intact on disk.
