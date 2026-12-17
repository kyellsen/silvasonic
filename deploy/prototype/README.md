# Prototype Station

> **Status:** AS-IS — the flash script, the playbook and the measurement script exist and pass their checks. The flash script installed the [measurement device](https://github.com/kyellsen/silvasonic/blob/main/docs/hardware.md#measurement-device) on 2026-12-05; the playbook and the measurement script first ran on it the same day.

Installs one git ref of this repository on a Raspberry Pi and measures what it costs the device. It serves Stage 1 (desk test Pi) and Stage 2 (station run) of the [4-stage rollout model](../../docs/development/release_checklist.md#rollout-stages-4-stage-model) and the hardware measurements of [v0.8.1](../../docs/development/milestones/milestone_0_8_1.md) and [v0.9.0](../../docs/development/milestones/milestone_0_9_0.md). It is not the installation procedure of a released station; that is [v0.14.0](../../docs/development/milestones/milestone_0_14_0.md).

## Before You Start

*   **Operating system:** `scripts/flash_station.py` writes *Raspberry Pi OS Lite (64-bit)*, the Debian 13 release, to a Raspberry Pi 5's NVMe over USB and gives the device a hostname, a user and your SSH public key. Its docstring lists the steps; it needs `rpiboot` on the control machine and no SD card. For a station that boots from a card, flash the card with Raspberry Pi Imager and enter the same three settings there.
*   **Control machine:** this checkout, Ansible, Podman with arm64 emulation (`qemu-user-static`), and SSH access to the station with that key. Key, port and host aliases come from the control machine's `~/.ssh/config`; the playbook's own `git push` and image transfer call `ssh` directly.
*   **Inventory:** copy `inventory.example.yml` to `inventory.yml` and enter the station's address and user, and the country it runs in for Wi-Fi.

## Install a Ref

> **Never pass `--diff` when running `station.yml` against a station.** Tasks that write `~/silvasonic/.env` set `no_log: true` and `diff: false`, and tasks that inspect `.env` or manage `/etc/silvasonic/station.env` set `no_log: true`; keeping `--diff` off avoids leaking any other host configuration into terminal logs.

For any ref that carries `deploy/native/install.py` (every commit from the native Recorder cut-over onward), fetch and verify the matching arm64 release tarball from a green `push` run on `main` on the control machine first (pull-request or non-`main` commits have no release tarball accepted by `scripts/fetch_release.py`), then pass its path in `silvasonic_release_tarball`:

```bash
python3 scripts/fetch_release.py <commit> --arch arm64
ansible-playbook -i inventory.yml station.yml \
  -e silvasonic_ref=<commit> \
  -e silvasonic_release_tarball=.tmp/releases/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
  -e silvasonic_image_source=ghcr
```

To build images under QEMU on the control machine instead of pulling from GHCR, omit `-e silvasonic_image_source=ghcr` (the default is `local`). For an older pre-cut-over ref without `deploy/native/install.py` (such as `v0.9.3`), omit `silvasonic_release_tarball`:

```bash
ansible-playbook -i inventory.yml station.yml -e silvasonic_ref=v0.9.3
```

By default, `silvasonic_image_source=ghcr` pulls `ghcr.io/<silvasonic_ghcr_owner>/silvasonic-<service>:sha-<commit>-arm64` (default owner: `kyellsen`; override with `-e silvasonic_ghcr_tag=main-arm64` or `-e silvasonic_ghcr_tag=v0.9.3-arm64` as needed) one image at a time under `ionice -c 3 nice -n 19` and tags each with the local commit tag so DB preflight migrations and 0-gap rollout checks run unchanged.

The ref is resolved to a commit and pushed from this checkout straight to the station, so it need not exist on GitHub. The playbook then follows the README's quick start, `just setup` and `just start`, with one difference: the images are not built on the device.

The playbook also installs the user unit `silvasonic.service`, which runs `just start` when the station boots and `just stop` when it shuts down; a start that fails is tried again every 30 s, ten times at most. Rootless Podman starts no container at boot by itself, so without the unit a station that lost power would record nothing until someone started it. The unit waits for no network. The Raspberry Pi 5's clock has no backup battery: a station that boots without a network continues from the time it last saved, so its timestamps fall behind by as long as it had no power, and the Recorder marks those segments `_unsynced` until the clock is synchronised. Note when a station was unplugged and plugged in again, and the offset can be named afterwards. The unit is a bridge until systemd runs every service itself ([milestone v0.13.0](../../docs/development/milestones/milestone_0_13_0.md), ADR-0042).

Instead the control machine builds them for `linux/arm64` under emulation and sends them to the station one at a time (`transfer_image.sh`). On the laptop all images of `884a607` build in a few minutes; a Pi 4 with 4 GB would take much longer and risk swapping, and the build would write to the card under test beyond the images themselves. Everything of the build lives in `/var/tmp/silvasonic-pi4/` on the control machine: the commit's tree under `src/`, the log `build-<commit>.log`, and a Podman storage of its own, so the `localhost/silvasonic_*` images that every checkout there shares stay untouched. The storage holds files owned by sub-UIDs; remove it with `podman unshare rm -rf /var/tmp/silvasonic-pi4/storage`.

The transfer is built around the Recorders, which keep writing while it runs. On 2026-12-05 one `podman load` of all nine images wrote about 9 GB to the measurement device's SD card in three and a half minutes, and the two Recorders lost 16 s and 45 s of audio ([hardware](https://github.com/kyellsen/silvasonic/blob/main/docs/hardware.md#runs-from-an-sd-card)). Now each image is loaded by itself, the copies `podman load` keeps of its input lie in RAM (`/dev/shm/silvasonic-load`; twice the largest image plus 512 MB must be available, about 2 GB for the images of 2026-12), the load is the first process the kernel would kill if memory ran out, and the next image waits until the kernel has written the dirty pages back; the play shows how long each wait took. The load also runs at idle I/O priority, which has little effect on the layers themselves, because they are buffered writes. The unpacking itself is not throttled. Whether that is enough is not measured: the play's last task counts it on every run.

Every image is tagged with its commit, and `latest` is pointed at it on the station. A second run of the same ref finds the images there and neither builds nor transfers anything. When a new commit only changes a subset of services (for example the Station app in `gateway` or the Station API in `api`), the play compares each built image's content-addressed Podman image ID (`.Id`) against the digests already stored on the station before running `transfer_image.sh`. Unchanged large images (`processor`, `birdnet`, `bats`, and any other unmodified service) are retagged directly on the station without saving, streaming over SSH, loading to disk, or waiting for dirty pages to settle. When `silvasonic_fresh_database` is false, no stale `^silvasonic-recorder` image or legacy FFmpeg Recorder container is present, and the station checkout supports `--keep-tier2`, the play preserves running Tier 2 containers with `scripts/stop.py --keep-tier2` (ADR-0013 §2.4). The native Rust Recorder runs outside Podman as `silvasonic-recorder@<id>.service` (deployed by `station.yml` via `deploy/native/install.py`), so container stops never interrupt an already-installed native Recorder.

## Fast Single-Service Deploy (Stage 1: Desk Test Pi)

For rapid UI or API iteration on a desk test Pi (~1–2 min, **0 s recording gap**, no GitHub push or release tag required):

```bash
just deploy-dev gateway
just deploy-dev api
```

`just deploy-dev <service>` (`scripts/deploy_dev.py`) reads the target Pi from `deploy/prototype/inventory.yml` (or `--host user@host` / `SILVASONIC_DEV_PI_HOST`), builds **only** that service for `linux/arm64` from your current working tree using the shared `/var/tmp/silvasonic-pi4` Podman cache (`services/gateway/Containerfile` builds the Svelte app natively via `$BUILDPLATFORM` without QEMU), transfers **only** that image via `transfer_image.sh` (with content-digest skip and tmpfs RAM load), preflights `scripts/compose.py` (`build_recreate_plan` / `recreate_service`) before moving `:latest`, updates `:latest` for that service alone, and recreates **only** that container via `recreate_service()` (plain Podman, touching no other container; refuses services with active dependents before `:latest` moves — such as `api` when `fleet-agent` is enrolled or `controller`, which `api` and `processor` depend on — use `station.yml` for those). Native Recorders run outside Podman and are never stopped by a Tier 1 container recreate.

Safety guards (Data Capture Integrity):

*   **Allowed by default:** `gateway`, `api` (on stations without an active `fleet-agent`; refused before moving `:latest` when `fleet-agent` is enrolled), `fleet-agent`, `db-viewer`.
*   **Refused unless `--allow-disruptive` is passed:** `processor` (and `controller` locally, though `recreate` refuses `controller` remotely because `api` and `processor` depend on it — use `station.yml`), and any run where `packages/core/src/silvasonic/core/database/migrations/` or `schema.py` changed relative to the station's deployed commit (fast deploy never runs DB migrations).
*   **Always refused:** `database-migrate`, `recorder`, `birdnet`, `bats`, `redis` — use the full `station.yml` play for schema migrations or Tier 2 changes.
*   Use `--dry-run` to inspect the exact build, transfer, and remote restart commands without executing them. Note that `services/gateway/Caddyfile` is bind-mounted from `~/silvasonic` on the Pi; `Caddyfile` edits still go through `station.yml`.

A station keeps settings of its own in `~/silvasonic/.env`: the play creates that file only once and sets only its own keys (including `SILVASONIC_RUNTIME_PATH=/run/silvasonic`, matching `/etc/silvasonic/station.env` and `deploy/native/tmpfiles/silvasonic.conf` so the container stack and native Recorders share one runtime directory while keeping the existing `~/silvasonic-data` workspace so earlier WAV recordings stay beside new FLAC segments), so a line added there stays across runs. The native Recorder's resource limits live in `deploy/native/systemd/silvasonic-recorder@.service` (`MemoryMax=256M`, `OOMScoreAdjust=-999`; [ADR-0020 §2.1](../../docs/adr/0020-resource-limits-qos.md)); overriding a station's Recorder memory cap is a systemd drop-in rather than `.env` (the former container `SILVASONIC_RECORDER_MEMORY_LIMIT` setting was removed on 2026-12-11 with the container Recorder).

`just setup` prints the Gateway password once. The station keeps it in `~/silvasonic-setup.log`, readable by the station user only.

The play ends by printing the running containers, each native Recorder unit and its state from `/run/silvasonic/<id>/status.json` (`recording` with version, config revision, and promoted segments, or `standby` with its reason), and one line per Recorder stream read from the segments written since the play began:

```text
Stream ultramic-384-evo-034f/raw: 0.00 s of audio lost in 0 short and 0 missing segments · 0.0 s without audio across 0 restarts · 37 segments
```

Audio lost in short and missing segments is what the rollout cost while the Recorders ran: the time each run took minus the audio its files hold, exact to the sample while segments follow each other on the ten-second grid. Two more clauses appear when they apply. Files without samples, such as the empty ones a power loss leaves for the last half minute before it, are named `unreadable` and count as empty. Segments a clock step split off, such as the tiny ones the Recorder writes when the time server corrects the clock after a boot, are named `fragments`: their audio adds up to the time they took, so they lose nothing, and the clause gives the difference. The stop the rollout had to make is not in that line yet: a segment shows once its successor exists, about twenty seconds after a Recorder started. The play prints the command that shows it a minute later, `measure_station.py --audio-loss-since <Unix time>`, which works for any moment.

To measure another ref, run the playbook again with that ref. Recordings in `~/silvasonic-data` stay. The rollout order protects the running recording at every step:

1.  **Control-machine preflight (before anything changes on the station):** for a ref carrying `deploy/native/install.py`, the play checks that `silvasonic_release_tarball` is set, the file exists, its manifest and SHA-256 checksums are valid, its `target_arch` matches the station's architecture, and its `commit` matches the commit being played. Any mismatch stops the play before touching the host.
2.  **Images arrive while the old stack records:** the new ref's container images are built and transferred (or pulled from GHCR). Nothing uses them yet.
3.  **Native Recorder install while the old stack records:** the play stages the verified tarball and `deploy/native/install.py` under root-only `/root/silvasonic-release`, runs `install.py init-env` (using `~/silvasonic-data` and `/run/silvasonic`) and `install.py install` as root, and removes the staged tarball afterwards. Installing before migrating the database or stopping the old stack means a verification, ABI, lock, or systemd failure aborts without touching the database schema or interrupting the running container Recorder; a newly installed native unit without a config file stands by in `no_config` without opening ALSA. On a second play of the same converged commit, staging and `install.py` are skipped completely (no tarball reinstall, no Recorder restart, no config rewrite); an upgrade to a newer commit runs through `install.py`'s own rolling restart and rollback logic.
4.  **Preflight DB migration while the old stack records:** only once the native install has succeeded does the new ref's migration step run against the station database, from the new image, taking the write lock and writing its own dated backup beside the database ([ADR-0039](../../docs/adr/0039-schema-migrations.md)). Any non-zero exit code aborts the play while the old stack keeps recording (any newly installed native release without a config stands by).
5.  **Stop the old stack and clear legacy Recorder containers:** only once steps 1–4 succeed does the play stop the old stack (`just stop` whenever a legacy FFmpeg Recorder container is present). After the stop and before the new stack starts, the play force-removes any surviving legacy Recorder container (`io.silvasonic.service=recorder` or `silvasonic-recorder*`) and fails the play if one still survives — a surviving container would hold the ALSA sound card and block the native Recorder in `standby (device_busy)`.
6.  **Check out, start the new stack, activate and prove recording, and clean up retired images:** the play checks out the ref, updates `.env` (`SILVASONIC_RUNTIME_PATH=/run/silvasonic`), runs `just setup` when needed, points `latest` at the commit's images, runs `just start`, activates native Recorder units for plugged USB capture microphones and verifies that every plugged microphone reaches `recording`, and only then removes all tags of the retired FFmpeg Recorder images from Podman's store without removing any host apt packages.

A ref from before ADR-0039 has no migration step; the playbook skips step 4 for it. A ref from before the native Recorder cut-over has no `deploy/native/install.py`; the playbook skips steps 1, 3, legacy Recorder cleanup, native activation/proof, and retired Recorder image cleanup for it.

There is no downgrade. To go back to a ref from before a migration, such as one from before `0002`, stop the stack and put the newest dated backup `silvasonic.db.pre-migration-<YYYYMMDDTHHMMSSZ>` (or the exact path logged in the step's `migrate.backup_written` line) in place of the database, delete its `-wal` and `-shm` files, then run the playbook with that ref ([`services/database/README.md`](../../services/database/README.md)). An undated `silvasonic.db.pre-migration` file beside the database is a leftover from an earlier release, not the latest migration's backup.

The play stops the stack only when the station's checkout is not at the ref, or a running container runs an image other than the ref's image for its service. A run that was stopped part-way is therefore finished by running the same command again, and a run against a station that already runs the ref completely leaves the Recorders alone. A container of the development mock `web-mock`, retired on 2026-12-07, is removed by name before the new stack starts, whatever stopped or failed to stop it, together with an old Gateway that still depends on it. A host updated without the play (`just update` or `just restart` at a ref after v0.9.1, a developer's stack included) keeps it running orphaned, since `compose down` of the new file does not know it; remove it once by hand with `podman rm --force --depend silvasonic-web-mock`, then `just start` if that took the Gateway with it.

If the play fails after it has stopped the old stack, the station records nothing until the play has run again: fix the cause and run the same command. What can fail without the stack is checked before the stop (images present, native release installed, database migrated, commit fetched); `just setup` of the new ref, which needs the network and free space, is not.

### Start With an Empty Database

A database the new ref cannot migrate, such as one a development version wrote before the schema baseline, makes step 4 fail with exit code 6 (exit code 4 is a database newer than the ref). To start the ref with an empty database instead:

```bash
ansible-playbook -i inventory.yml station.yml -e silvasonic_ref=<ref> -e silvasonic_fresh_database=true
```

The stack is stopped, the database file and its `-wal` and `-shm` files are renamed to `silvasonic-replaced-<UTC time>.db…` in the same directory, and the new stack creates an empty database. The playbook never moves a database file without this switch. The recordings stay on disk, but the new database does not know them.

### Wi-Fi

Wi-Fi is the station's network by default. The playbook switches the radio on, keeps the country of `silvasonic_wifi_country` on the kernel's command line and sets it in the running kernel, and leaves the Wi-Fi device to NetworkManager; it refuses to run without a country, because the channels a station may use depend on it. `silvasonic_wifi: false` switches the radio off instead, and the playbook refuses that while its own connection to the station runs over Wi-Fi. None of this stops a service or touches the wired connection. The steps need NetworkManager, which Raspberry Pi OS brings. Switching the radio on from off has not run on a device yet; the measurement device's radio was switched on by hand before.

The network itself is the operator's: the playbook takes no network name or password and creates no profile, so the password never passes through the control machine or this repository. Once, on the station:

```bash
sudo nmcli --ask device wifi connect <network> ifname wlan0
```

`--ask` asks for the password without echoing it. The profile is saved system-wide under `/etc/NetworkManager/system-connections/`, readable by root only, and connects after every boot without a login. The playbook's last lines say whether the radio is on, which country is set and whether a Wi-Fi profile exists and is connected, and repeat the command while there is none. Recording never depends on a network: a station without one records with the clock it kept.

The host network helper daemon (`silvasonic-network-helper.service`, [ADR-0048](../../docs/adr/0048-network-setup-wifi.md)) is opt-in (`silvasonic_network_helper: false` by default) because it manages host network configuration via NetworkManager D-Bus. With the default `false` (or when downgrading to a ref that does not ship the unit), the playbook ensures any installed unit and drop-in directory are stopped, disabled, and removed, while leaving stations without it untouched; pass `-e silvasonic_network_helper=true` to install, enable, and manage it.

#### Wi-Fi Reconnect Watchdog

**AS-IS.** By default (`silvasonic_wifi_watchdog: true`), the playbook installs a standalone host watchdog (`deploy/wifi-watchdog/`: `/usr/local/sbin/silvasonic-wifi-watchdog.py`, `silvasonic-wifi-watchdog.service`, and `silvasonic-wifi-watchdog.timer`) that runs independently of the network helper and has no dependency on any Silvasonic service or container.

*   **What it does:** On each timer tick, it queries NetworkManager through `nmcli` and runs `nmcli --wait 45 connection up uuid <uuid> ifname <dev>` for saved `infrastructure` Wi-Fi profiles in descending `autoconnect-priority` order (up to three profiles per round — always trying the highest-priority profile first and rotating the remaining slots across any other eligible profiles on subsequent rounds; if slow failures exhaust a tick's time budget before that round's candidates are tried, the remaining untried profiles of that round resume on the next tick without backing off). It never passes passwords, edits profiles, restarts NetworkManager, toggles the radio, activates access-point or ad-hoc profiles, or touches wired or VPN connections.
*   **When it acts:** The timer fires 3 minutes after boot and every 2 minutes thereafter (`AccuracySec=30s`). For each managed Wi-Fi device, the watchdog acts only when the Wi-Fi radio is enabled, at least one saved `infrastructure` profile has `autoconnect` set to `yes`, and the device has been continuously `disconnected` for at least 3 minutes (180 s; the first tick down only records the time). After a round in which every attempt fails, it backs off for 2, 4, 8, 16, and then 30 minutes without giving up; a successful reconnect resets the outage and back-off state. Its state file lives in tmpfs (`/run/silvasonic-wifi-watchdog/state.json`), so a reboot starts fresh.
*   **How to switch it off:** Switch the Wi-Fi **radio** off (`silvasonic_wifi: false` in the playbook, or `nmcli radio wifi off` on the station) — the watchdog makes no reconnect attempt while the radio is off. A device-level disconnect (such as `nmcli device disconnect wlan0` or disconnecting a profile by hand) is **reconnected on purpose** after about 4 to 7 minutes (the first timer tick records the disconnect, and the first tick once the 3-minute grace window has elapsed reconnects) unless:
    *   the Wi-Fi radio is off (`silvasonic_wifi: false` or `nmcli radio wifi off`),
    *   autoconnect is disabled for that network (`sudo nmcli connection modify uuid <uuid> connection.autoconnect no`), or
    *   the watchdog is stopped, disabled, and removed altogether by passing `-e silvasonic_wifi_watchdog=false` on every playbook run (or via an extra-vars file such as `-e @extra-vars.yml`; setting it in `inventory.yml` has no effect because the play's own `vars:` override inventory variables).
*   **Log:** `journalctl -u silvasonic-wifi-watchdog`. It writes one line per state-changing decision (seen down, attempt, success, failure with exit code and truncated stderr, back-off until) using profile UUIDs only — never network names or passwords.
*   **Limit:** The watchdog limits outages after a transient handshake or band-steering failure to minutes; it does **not** prevent a Wi-Fi drop from occurring.

### Journal

Raspberry Pi OS keeps the journal in RAM (`Storage=volatile`, a drop-in of the package `raspberrypi-sys-mods`), so after a power loss nothing logged before it is left, the containers' lines included: they log to journald. The playbook adds `/etc/systemd/journald.conf.d/60-silvasonic-persistent.conf`, which keeps the journal under `/var/log/journal/`, and restarts journald once so that the setting applies at once. The restart keeps the services' log streams and leaves the Recorders alone; on 2026-12-06 neither lost a sample across it.

*   `SystemMaxUse=500M`: on 2026-12-06 the measurement device logged about 35 MB an hour, counted in journalctl's export format, which is larger than the compressed files; most of it is the Podman API's access log of the Controller's polling. 500 MB hold at least 14 hours. That is under half a percent of a 128 GB card, which the Janitor counts as used like anything else on it; journald's own default would be 10 % of the file system, up to 4 GB.
*   `SyncIntervalSec=30s`: journald writes its files to disk every 30 s instead of every 5 min, so a power loss costs at most the last 30 s of log. The kernel writes dirty pages back after 30 s anyway, so the shorter interval adds little beyond the sync itself.

`journalctl -b -1` shows the boot before the current one, `journalctl --list-boots` every boot kept, and `journalctl --disk-usage` the space it takes; the play's last line repeats that.

## Measure

On the station, from the checkout so that the script finds `.env`:

```bash
cd ~/silvasonic && ~/measure_station.py --duration 1800 --label recording-only
```

The script prints a summary and writes every sample to a JSON file in the current directory. `--help` lists its options, and its module docstring says what each number means.

Measure each ref twice: recording only, and recording with BirdNET analysing.

## Check the Status Files

On a station running the native Recorder (`silvasonic-recorder@<id>.service`) and Compose stack, both sides default to `SILVASONIC_RUNTIME_PATH=/run/silvasonic` (`deploy/native/tmpfiles/silvasonic.conf` and `scripts/compose.py`; on a dev machine without `/run/silvasonic`, `scripts/compose.py` falls back to `$XDG_RUNTIME_DIR/silvasonic`). With every microphone plugged in and a `viewer` API token exported in `SILVASONIC_API_TOKEN` (`/api/v1/station/status` requires at least the `viewer` role; alternatively check **Station › Diagnostics** in the signed-in web UI):

```bash
cd ~/silvasonic && H=$(podman inspect silvasonic-controller --format '{{range .Config.Env}}{{println .}}{{end}}' | sed -n 's/^SILVASONIC_RUNTIME_HOST_PATH=//p') && echo "runtime directory: $H" && ls -l "$H"/*/status.json && curl -fsS -H "Authorization: Bearer $SILVASONIC_API_TOKEN" "http://127.0.0.1:${SILVASONIC_API_PORT:-8000}/api/v1/station/status" | python3 -c 'import json, sys; raw = sys.stdin.read(); d = json.loads(raw) if raw.strip() else sys.exit(1); [print(c["id"], c["state"], c.get("message")) for c in d.get("components", []) if c["kind"] == "capture"]'
```

It passes when, for every Recorder:

*   `<runtime>/<instance_id>/status.json` exists under the printed runtime directory (`/run/silvasonic` on a station) and its age is below 30 s (written every 10 s);
*   its `capture:` line is not `failed` or `unknown`, and its message is not `no_heartbeat`.

The Controller and the API read Recorder status strictly from `<runtime>/<instance_id>/status.json` (never Redis). For full native Recorder acceptance checks on a station, see `deploy/native/accept_recorder.py` in [`deploy/native/README.md`](../native/README.md).

## What It Leaves Out

*   Supervision by systemd units (v0.13.0), updates and rollback: the stack runs under `podman-compose`, as in development.
*   Anything that needs `sudo` after the first run. The packages, the `audio` group, the memory controller of cgroups (`cgroup_enable=memory` on the kernel command line) and lingering are set once; the group change and the command line reboot the station.

## Native Recorder Release Bundle and Tools (AS-IS)

The native Rust Recorder release bundle (`silvasonic-<version>+<sha>-linux-arm64.tar.zst`), station installer (`deploy/native/install.py`), acceptance check (`deploy/native/accept_recorder.py`), and first-rollout runbook live under [`deploy/native/README.md`](../native/README.md). `station.yml` deploys the release bundle via `deploy/native/install.py`; the first live cut-over on a physical Raspberry Pi 5 follows the runbook in [`deploy/native/README.md`](../native/README.md#first-rollout-on-a-station-to-be).
