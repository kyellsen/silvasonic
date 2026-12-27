# Native Station Deployment (`deploy/native/`)

> **Status:** `partial` — **AS-IS:** Recorder systemd unit, slices, udev rule, sysusers and tmpfiles entries, Stage 2 systemd units/Gateway/journald drop-ins (`deploy/native/stage2/`), release packaging (`scripts/build_release.py`), artefact fetcher (`scripts/fetch_release.py`), Stage 1/Stage 2 installer (`install.py`), Recorder and Stage 2 acceptance checks (`accept_recorder.py`, `accept_station.py`), and `deploy/prototype/station.yml` rollout integration are implemented and verified in unit tests against fabricated `--root` trees and fakes. **TO-BE:** execution of the CI release job on GitHub Actions and physical station rollout (not yet run on a device).
> **Authority:** [ADR-0042](../../docs/adr/0042-native-units-rust-first.md), [ADR-0056](../../docs/adr/0056-station-state-layout-for-ab-updates.md)

## Units, udev Rules, sysusers, and tmpfiles (AS-IS)

### File Inventory

| File | Purpose | Stage 1 Lifecycle |
| --- | --- | --- |
| `udev/90-silvasonic-recorder.rules` | Static udev rule invoking `silvasonic-recorder udev-identify` on initialized USB sound cards and activating `silvasonic-recorder@<id>.service` via `SYSTEMD_WANTS=`. | Final |
| `systemd/silvasonic-recorder@.service` | Hardened, network-isolated systemd template unit for native audio capture using raw `%i`, `Type=notify`, narrowed `WatchdogSec=60s`, `ExecStopPost=` (`record-stop`), `RequiresMountsFor=/var/lib/silvasonic` (no `/etc/silvasonic`), optional `EnvironmentFile=-/etc/silvasonic/station.env`, and ADR-0020 QoS limits. | Final (deviating hosts add `10-silvasonic-station.conf` adding `RequiresMountsFor=<data-root>` and overriding `User=`, `Group=`, `ReadWritePaths=`, `ProtectHome=`) |
| `systemd/silvasonic-capture.slice` | Capture cgroup slice (`CPUWeight=1000`, `IOWeight=1000`) holding `silvasonic-recorder@.service` instances inside `silvasonic.slice`. | Transitional (Stage 2 revisits slice layout after container exit) |
| `systemd/silvasonic.slice` | Top-level parent slice under `-.slice` (`CPUWeight=1000`, `IOWeight=1000`) so `silvasonic-capture.slice` competes directly with `user.slice` and `system.slice`. | Transitional (Stage 2 revisits slice weights once all services leave `user.slice`) |
| `sysusers/silvasonic.conf` | Declares system user and group `silvasonic` with fixed UID/GID `450`, home `/var/lib/silvasonic`, and shell `/usr/sbin/nologin` (ADR-0056 §2.6). Empty roots get UID/GID `450`; an existing `silvasonic` user keeps its number untouched. | Final (required in every bundle; manifest `kind: "config"` under v1.1.0) |
| `tmpfiles/silvasonic.conf` | Creates `/run/silvasonic` (plus Stage 2 static singleton subdirs) and `/run/silvasonic-network-helper` (`0750 root:silvasonic`) without `RuntimeDirectory=`, and creates `/var/lib/silvasonic` plus its ten subdirectories (`:0755 :silvasonic :silvasonic`, and `:0700 :root :root` for `network-helper`) using create-only `:` owner/mode semantics so existing directories keep their owner and mode (ADR-0056 §2.6). | Final (installed verbatim on standard hosts; deviating hosts substitute user/group, data root, and runtime path while keeping `root` on `network-helper`) |

### `silvasonic-recorder@.service`

- **Self-waiting lifecycle:** Declares no `ConditionPathExists=` and no `BindsTo=`. udev activates `silvasonic-recorder@<id>.service` on boot and USB hot-plug for every USB sound card whose id passes `udev-identify`; the binary waits in `standby` (`no_config`) without opening or probing the ALSA device until `<SILVASONIC_DATA_ROOT>/config/recorder/<id>.json` appears and validates. `deploy/prototype/station.yml` proves this udev start path on every run by sending a `change` trigger for each plugged USB capture card, checking `udevadm info` for `SYSTEMD_WANTS` and the `systemd` tag, and failing at the end of the play if udev does not want the unit.
- **Single optional environment file:** Reads `/etc/silvasonic/station.env` via `EnvironmentFile=-/etc/silvasonic/station.env` for `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH`, remaining valid standalone with ADR-0042 defaults (`/var/lib/silvasonic` and `/run/silvasonic`) when the file is absent.
- **Supervision & restarts:** `Type=notify`, `NotifyAccess=main`, `WatchdogSec=60s` upper bound (narrowed on entering `recording` via `WATCHDOG_USEC` to `2 * stall_timeout_s` and restored to `60s` in `standby`), `Restart=always`, `RestartSec=2s`, `RestartSteps=5`, `RestartMaxDelaySec=60s`, and `StartLimitIntervalSec=0`. Valid config edits reload in-process without restarting the unit.
- **End-state reporting:** `ExecStopPost=-/opt/silvasonic/current/bin/silvasonic-recorder record-stop --instance %i` records `state: stopped` from `$SERVICE_RESULT`, `$EXIT_CODE`, and `$EXIT_STATUS` whenever the main process could not write its own final status (e.g., `SIGKILL`, watchdog kill, or OOM), without overwriting a same-start `stopped` status written by the process itself.
- **Hardening & zero network:** `PrivateNetwork=yes`, `IPAddressDeny=any`, `RestrictAddressFamilies=AF_UNIX` (only `sd_notify`; device presence uses sysfs polling, not netlink uevents), `DevicePolicy=closed` with `DeviceAllow=char-alsa rw` and `DeviceAllow=/dev/urandom r`, `CapabilityBoundingSet=`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `InaccessiblePaths=/run/dbus/system_bus_socket -/run/silvasonic-network-helper -/var/lib/silvasonic/database`, and `ProtectClock=no` (read-only `adjtimex(2)` NTP check).
- **Pre-existing `ReadWritePaths=` & data mount:** Names `/run/silvasonic` and `/var/lib/silvasonic/recorder` (no leading `-`, never per-instance `%i` — dynamic hot-plug `%i` cannot be pre-created by `tmpfiles.d`, a per-instance `ReadWritePaths=` fails with `226/NAMESPACE` without `-` or leaves `/run/silvasonic` read-only with `-`, and `RuntimeDirectory=` is forbidden by ADR-0042 §2.4 and ignores deviating `SILVASONIC_RUNTIME_PATH`) together with `RequiresMountsFor=/var/lib/silvasonic` (and deliberately no `RequiresMountsFor=/etc/silvasonic`, ADR-0056 rule 3). `tmpfiles/silvasonic.conf` ensures both directories exist before startup.

### Slice Hierarchy (`silvasonic.slice` & `silvasonic-capture.slice`)

Per `systemd.slice(5)`, hyphens in slice names encode cgroup hierarchy from `-.slice`, so `silvasonic-capture.slice` is a child of `silvasonic.slice` (`systemd-analyze verify` rejects `Slice=-.slice` inside `silvasonic-capture.slice`). Shipping `silvasonic.slice` with `CPUWeight=1000` and `IOWeight=1000` beside `silvasonic-capture.slice` places those weights directly against `user.slice` (where rootless Podman containers run during Stage 1) and `system.slice`.

### Deviating-Host Drop-Ins (`10-silvasonic-station.conf`)

On a standard Stage 2 host (`silvasonic:silvasonic`, `/var/lib/silvasonic`, `/run/silvasonic`), `install.py` writes **no** `10-silvasonic-station.conf` drop-in for any unit and installs `tmpfiles/silvasonic.conf` verbatim (ADR-0056 §2.6). When the station user/group, data root, or runtime path deviates (for example Stage 1's workspace under `/home`, or a custom `SILVASONIC_DATA_ROOT` / `SILVASONIC_RUNTIME_PATH` in `/etc/silvasonic/station.env`), the installer writes `10-silvasonic-station.conf` drop-ins adding `[Unit] RequiresMountsFor=<data-root>` (when data root deviates), `User=`, `Group=` (keeping `root` on `silvasonic-network-helper.service` while overriding its socket group, allowed users, and state path), `ReadWritePaths=` (starting with an empty `ReadWritePaths=` reset line because systemd treats `ReadWritePaths=` as an additive list), additive `InaccessiblePaths=-<data-root>/...` entries matching any `/var/lib/silvasonic/...` paths hidden by the base unit (preserving the leading `-` without resetting the base unit's list, including on `silvasonic-recorder@.service`, `silvasonic-fleet-agent.service`, `silvasonic-network-helper.service`, `silvasonic-memory-class.service`, and `caddy.service`), and `ProtectHome=` (when the workspace lives under `/home`), and renders `tmpfiles/silvasonic.conf` with the deviating owner and paths so nothing is created under `/var/lib/silvasonic` or `/run/silvasonic`.

---

## Release Package, Installer, and Acceptance Check (AS-IS / TO-BE)

### Release Artefact and Local Bench Build (AS-IS)

CI builds the native Recorder release tarball in `.github/workflows/ci.yml` (`release` job, gated on `ci`, `web`, and `rust`) for `arm64` (`ubuntu-24.04-arm`) and `amd64` (`ubuntu-24.04`) inside a digest-pinned Debian 13 (`trixie`) Rust container:

* **Tarball name:** `silvasonic-<version>+<sha>-linux-<arch>.tar.zst` where `<version>` is the workspace version from `pyproject.toml` and `<sha>` is the first 8 lowercase hex characters of the tested Git commit.
* **Contents (unpacks to `/opt/silvasonic/releases/<version>+<sha>/`):**
  * `bin/silvasonic-recorder` (release build, `--locked`, stripped, compiled with `SILVASONIC_RELEASE_VERSION=<version>+<sha>`, verified against Debian 13 `DT_NEEDED` and symbol version bounds via `readelf`/`ldd`)
  * `deploy/native/**` (systemd units, slice, udev rule, tmpfiles entry, installer, acceptance check)
  * `manifest.json` conforming to [`contracts/release-manifest/schema.json`](../../contracts/release-manifest/schema.json) (no `min_schema_version` in Stage 1)

**Pre-compiled Python bytecode (AS-IS in `scripts/build_venv.py`, TO-BE in Stage 2 release tarballs):** The target Python environment (`python/` and `venv/`) ships pre-compiled PEP 552 `unchecked-hash` `.pyc` bytecode for both the bundled standard library and all installed packages. Because `/opt/silvasonic/releases/<version>+<sha>/` is root-owned and read-only to the unprivileged station user, services cannot populate `__pycache__` at runtime and would otherwise recompile every module on every start; hash-based bytecode ignores file modification times across deterministic tarball packing and `install.py` unpacking without editing `.py` files after compilation. Before finishing, `verify_release_venv` starts the release interpreter in isolated no-write mode (`-I -B -v --check-hash-based-pycs always`), imports `required_imports`, and fails the build if any in-release module is compiled from source at import time or lacks matching `unchecked-hash` bytecode (recorded under `bytecode_verification` in the build JSON summary).

Build a local bench tarball for the host architecture (for example `amd64` on an `x86_64` workstation) without CI:

```bash
just release-local
```

Fetch and verify a green CI commit's release tarball into `.tmp/releases/`:

```bash
python3 scripts/fetch_release.py <commit> --arch arm64
```

`scripts/fetch_release.py` accepts only completed `success` `push` runs on `main` (refusing pull-request, non-`main`, non-`push`, failed, or in-progress runs as well as ambiguous short commit prefixes), and verifies `manifest.json` (including required fields, allowed artefact kinds, and requested architecture), commit identity, and every artefact's size and SHA-256 digest before placing the tarball in `.tmp/releases/`. On pull requests, CI still builds the tested checkout as build proof and labels it with the checked-out commit (`github.sha`); `scripts/build_release.py` refuses any `--commit` that does not match the checkout's `HEAD`.

#### Stage 2 Station Bundle (`.github/workflows/stage2-bundle.yml`) (TO-BE first green run on GitHub)

To build a full Stage 2 station tarball (`silvasonic-<version>+<sha>-linux-arm64.tar.zst` containing both native Rust binaries `bin/silvasonic-recorder` and `bin/silvasonic-network-helper` — each verified against its own Debian 13 `DT_NEEDED` and symbol-version bounds — bundled CPython 3.14 + `venv/`, static `web/`, `share/`, Stage 2 host units, and `manifest.json` v1.1.0; Stage 1 tarballs remain Recorder-only), `.github/workflows/stage2-bundle.yml` runs on pushed `v*` tags and on manual `workflow_dispatch` (optional `ref` input defaulting to the branch or tag it is started on). On a Stage 2 station, `silvasonic-network-helper.service` runs `/opt/silvasonic/current/bin/silvasonic-network-helper` (`MemoryHigh=24M`, `MemoryMax=32M`, off by default behind `/etc/silvasonic/network-helper.enabled`); the Python network helper (`services/network-helper`) stays in the repository and in the release's `venv/` for one more release (started by no Stage 2 station unit) until the release after the exchange is proved on a station ([ADR-0059 §2.3](../../docs/adr/0059-station-services-to-rust.md)). Before uploading workflow artefact `silvasonic-stage2-<commit>-arm64` (30-day retention), the job unpacks the bundle in a fresh Debian 13 container and verifies manifest hashes, pre-compiled bytecode, unprivileged service entry-module imports, `bin/silvasonic-network-helper --version`, `deploy/native/install.py --root` checks without systemd (against Debian 13's real `/usr/bin/caddy`), and Debian 13 `caddy validate` on the installer-rendered `etc/caddy/Caddyfile`, then prints the tarball's SHA-256 in the GitHub Actions job summary.

Trigger a build for any branch, tag, or full commit SHA and download the artefact into `.tmp/releases/`:

```bash
gh workflow run stage2-bundle.yml -f ref=<ref>
gh run list --workflow stage2-bundle.yml --limit 5
gh run download <run-id> -n silvasonic-stage2-<commit>-arm64 -D .tmp/releases
sha256sum .tmp/releases/silvasonic-<version>+<sha8>-linux-arm64.tar.zst
```

**A station takes a Stage 2 bundle only after its `sha256sum` matches the SHA-256 printed in the completed green workflow run's job summary.** Stage the verified tarball under a root-only `0700` directory before running `install.py`.

---

### Installer (`deploy/native/install.py`) (AS-IS)

Single-file Python 3.11+ standard-library script run as `root` with the station's system Python (`/usr/bin/python3`). On Python `<3.14` (such as Debian 13's system Python 3.13), unpacking `.tar.zst` requires the `zstd` package (`sudo apt-get install -y zstd`).

Every path is scoped under `--root` (default `/`; `install.py` neither reads `<root>/proc/meminfo` nor renders `20-silvasonic-ram.conf` — worker memory limits are applied at boot and install by `silvasonic-memory-class.service`, ADR-0056 §2.7), and `systemctl`, `systemd-run`, `udevadm`, `systemd-sysusers`, `systemd-tmpfiles`, and `runuser` are resolved on `PATH`. `/etc/silvasonic/station.env` is optional (ADR-0056 §2.6): when absent or when it carries only operator keys, `SILVASONIC_DATA_ROOT` defaults to `/var/lib/silvasonic` and `SILVASONIC_RUNTIME_PATH` defaults to `/run/silvasonic`, and an existing `station.env` is never rewritten by `install` or `rollback`. Before needing the station user or any directory under the data root, `install` applies the release's `sysusers.d` (`systemd-sysusers`) and `tmpfiles.d` (`systemd-tmpfiles --create` for the release's files only), so a bare Debian 13 + Caddy root needs no hand-made user or directory while an existing user keeps its UID/GID and existing directories keep their owner and mode; the installer no longer derives directories from `ReadWritePaths=`. For Stage 2 releases (manifests containing a `python_env` artifact), preflight verifies that `/etc/silvasonic/gateway.env` exists as a regular file with a non-empty `SILVASONIC_GATEWAY_PASSWORD_HASH` (`accept_station.py` verifies `0600 root:root`) — refusing with exit `3` before creating any lock, user, directory, or host file and pointing the operator to `install.py set-gateway-login` — and probes the effective Caddy binary resolved by merging host and release `caddy.service.d/*.conf` drop-ins in systemd filename order (`/usr/bin/caddy` by default under `--root`, never `PATH`), refuses versions below **2.6.2** (quoting the found and minimum versions) or unparsable version output (quoting the first line), and renders `/etc/caddy/Caddyfile` with `basicauth` below `2.8.0` and `basic_auth` from `2.8.0`. Every command is idempotent and converging (`install <tarball>` converges active Recorders and Stage 2 services onto that release; `rollback` points `current` at `previous`, leaves `previous` where it is, never moves forward, and reports `changed: false` once converged — moving forward is always `install <tarball>`), supports `--dry-run`, prints one JSON object to stdout, never deletes recorded audio or the live database (backup pruning is owned by `silvasonic.core.database.migrate`, and older set-aside databases are pruned via `--prune-set-aside` in a transient unit only after an update whose verification passed — never after a rolled-back update), never runs `udevadm trigger`, and never starts an inactive Recorder unit. Stage 2 installs ensure `/etc/silvasonic/station-id` (`0644 root:root`, adopted from an existing database row when present) and `/etc/silvasonic/credentials/` (`0700 root:root`, tightening an existing loose directory without overwriting `encryption-key`), migrate an existing pre-P4 `silvasonic-network-helper.service` enablement link to `/etc/silvasonic/network-helper.enabled` (keeping the link until post-switch verification has passed so a failed verification rolls back with the link intact, and restoring the link on a later manual rollback to a pre-P4 release), run pre-switch SQLite migrations in a transient systemd unit (`systemd-run`) carrying the user, resource limits, and sandbox of `silvasonic-database-migrate.service` (with `SILVASONIC_RELEASE_VERSION=<release_id>` so `migration-journal.json` records the release), store installer records (`managed-host-files.json` with boot IDs on pending markers, `preserved-host-files/`, and `switch-in-progress.json`) in `/var/lib/silvasonic-install/` (`0700 root:root`) so `/opt/silvasonic/` holds releases only, move records back to `/opt/silvasonic/` before switching when rolling back to a pre-P2 release (leaving nothing in `/var/lib/silvasonic-install/`), and refuse a corrupt or unreadable `managed-host-files.json` with a named error (`ManagedHostStateError`) naming the path. All four identity writing functions (`init_identity`, `set_gateway_login`, `set_fleet`, `set_network_helper`) are also importable directly from `deploy/native/install.py` for offline image/partition provisioning without `systemctl` or workstation account lookups (using fixed UID/GID `450` from `deploy/native/sysusers/silvasonic.conf`).

| Command | Effect |
| --- | --- |
| `install.py init-env --data-root <dir> --runtime-path /run/silvasonic` | Writes `/etc/silvasonic/station.env` (`0640`) if absent; never overwrites. Optional on standard Stage 2 hosts (defaults apply without `station.env`); used on Stage 1 or hosts with deviating paths. Refuses missing or root-owned data root, and a path that differs from the effective one when an existing file does not carry its key. The data root is a real directory or a mount point: `install` refuses a symbolic link there. |
| `install.py init-identity [--station-id <uuid>] [--identity-dir <dir>]` | Ensures `/etc/silvasonic/station-id` (`0644 root:root`, adopted from an existing database row when present, otherwise `--station-id` or a fresh RFC 9562 UUIDv7; refuses changing an existing identifier, and refuses with exit `3` without changing anything when an existing `station-id` disagrees with the database's `settings.station.id` — naming both identifiers and noting that running services and the fleet report the database identifier, so the operator resolves it by re-attaching the matching data medium or replacing `/etc/silvasonic/station-id` before re-running — or when an existing database is damaged/unreadable or holds a non-UUID `settings.station.id`, while a missing, empty, or not-yet-migrated database is no mismatch and the read-only SQLite read leaves `silvasonic.db` and `-wal` byte-for-byte unchanged, though SQLite may create `-shm` in WAL mode — the read runs as the database owner on the live station and as the calling user with `--root` or `--identity-dir`) and `/etc/silvasonic/credentials/encryption-key` (`0600 root:root` inside `0700 root:root` `credentials/`, never overwriting). Works offline on `--root` or `--identity-dir <data>/identity` with no `systemctl` and no workstation account lookup (ADR-0056 §2.6, R8); refuses `--identity-dir` with exit `3` before creating anything if its parent directory does not exist (the data partition is probably not mounted), while creating a missing leaf directory itself (`--root` keeps its behaviour). |
| `install.py set-gateway-login [--user <name>] [--address <:port>] [--password-stdin] [--identity-dir <dir>]` | Reads the Gateway password from stdin or an interactive prompt (never from a CLI argument), hashes it with bcrypt `$2b$` via `libcrypt`, and atomically writes `/etc/silvasonic/gateway.env` (`0600 root:root`, preserving an existing `SILVASONIC_GATEWAY_USER` and `SILVASONIC_GATEWAY_ADDRESS` unless overridden). Refuses `--identity-dir` with exit `3` before creating anything if its parent directory does not exist (the data partition is probably not mounted). Restarts `caddy.service` only on a live host (`--root /`, no `--identity-dir`) when Caddy is already active. |
| `install.py set-fleet --url <url> [--report-interval <sec>] [--allow-http] [--token-stdin] [--identity-dir <dir>]` (or `--disable`) | Reads the `sft_…` fleet station token from stdin or an interactive prompt (never from a CLI argument) and atomically writes `credentials/fleet-token` (`0600 root:root`) before `fleet.env` (`0640 root:<station-gid>`, defaulting to fixed GID `450` from `deploy/native/sysusers/silvasonic.conf` in offline mode). Without `--report-interval`, preserves an existing valid `SILVASONIC_FLEET_REPORT_INTERVAL_S` line in `fleet.env` (with `--report-interval` the new value replaces it; if an existing value in `fleet.env` would be refused as an argument, exits `3`, writes nothing, and names `SILVASONIC_FLEET_REPORT_INTERVAL_S`, never the token — for both `--root` and `--identity-dir`). Refuses `--identity-dir` with exit `3` before creating anything if its parent directory does not exist (the data partition is probably not mounted). `--disable` removes `fleet.env` before `credentials/fleet-token`. Restarts/stops `silvasonic-fleet-agent.service` only on a live host when `silvasonic.target` is active. |
| `install.py set-network-helper on\|off [--identity-dir <dir>]` | Atomically creates or removes `/etc/silvasonic/network-helper.enabled` (`0644 root:root`), gating `silvasonic-network-helper.service` via `ConditionPathExists=`. Refuses `--identity-dir` with exit `3` before creating anything if its parent directory does not exist (the data partition is probably not mounted). Starts/stops the helper only on a live host when `silvasonic.target` is active (no `systemctl` in offline `--root` / `--identity-dir` mode). |
| `install.py install <tarball>` | Verifies manifest and checksums in memory before changing anything; on Stage 2 refuses missing/invalid `/etc/silvasonic/gateway.env` (exit `3`) and refuses a real `station-id` vs database `settings.station.id` mismatch (exit `3`, naming both identifiers and the remedy; when a valid `station-id` already exists on disk, an unreadable or damaged database does not block `install` from repairing a release or re-applying host files, and the result carries a warning naming the database and stating that the identifiers were not compared) before taking locks or mutating disk; refuses conflicting manifests for an already-installed release id; `--dry-run` writes nothing and lists in `actions` every move step the real run would take (writing `station-id`, writing `/etc/silvasonic/network-helper.enabled`, and removing the legacy enablement link), omitting them on a station that has already moved; applies the release's `sysusers.d` and `tmpfiles.d` (`systemd-sysusers`, `systemd-tmpfiles --create` for those files only) before needing the user or data directories; unpacks root-owned (`0755`/`0644`) into `/opt/silvasonic/releases/<ver>+<sha>/` (if `current` or `previous` points at a torn directory whose files fail manifest verification, repairs it atomically beside it via `renameat2(RENAME_EXCHANGE)` after verify + fsync — note that running `install` on a torn `previous` tarball also switches `current` to that release, i.e. a downgrade with its Recorder and database handling); fsyncs every unpacked file and directory before rename (and also fsyncs an existing verified release tree if reused on the fast path), fsyncs the release directory and `releases/` after rename, and fsyncs `/opt/silvasonic` after each symlink switch and `/var/lib/silvasonic-install` after every state/marker write; runs `bin/silvasonic-recorder --version` (plus `bin/silvasonic-network-helper --version` when the bundle's Stage 2 unit starts it — refusing a Stage 2 bundle without `bin/silvasonic-network-helper` when its unit starts the binary, while still accepting older bundles whose unit starts Python for rollback — and Stage 2 venv imports) as the station user before touching `current` or `/etc`; writes `switch-in-progress.json` and runs pre-switch SQLite migration in a transient `systemd-run` unit with the limits and sandbox of `silvasonic-database-migrate.service`; switches `/opt/silvasonic/current` atomically; applies host files (`systemd`, `udev`, `sysusers.d`, `tmpfiles.d`, and drop-ins on deviating hosts only; on upgrade from a pre-P6b release removes legacy `20-silvasonic-ram.conf` and its empty `.d/` directory while preserving any operator drop-in beside it and preserving the file in `preserved-host-files/` for rollback to a pre-P6b release) via one shared function; restarts `silvasonic-database-recover.service`, `silvasonic-database-migrate.service`, `silvasonic-memory-class.service`, `silvasonic.target` (and `caddy.service` when changed) and waits up to `--check-timeout` until `silvasonic.target` is `active` and no unit from the release's unit list is `failed`; restarts active `silvasonic-recorder@*.service` units one at a time (default `--check-timeout` floor `30 s`, raised automatically per Recorder when its config declares longer `segment_duration_s` / `heartbeat_interval_s`), rolling back automatically on the first failure without touching later Recorders; clears `switch-in-progress.json` and calls `--prune-set-aside` in the transient unit only after verification passes. If the database migration does not finish, a migration that ran into the time limit (or was interrupted) is stopped first; when it had already committed, the installer sets the migrated database aside as `silvasonic.db.rollback-*`, restores the backup and restarts the previous release's services, and when that restore fails it leaves `silvasonic.target` stopped and keeps `switch-in-progress.json`. |
| `install.py rollback` | Before changing anything when the live database is newer than `previous`, names the pre-migration backup time from `migration-journal.json` and what is lost ("Recordings are indexed again from their journals; reviews, settings, and detections written since the backup remain in the set-aside file only.") and requires `--restore-database` or `--keep-database` on a completed switch (`--keep-database` sets `hold: true` on the candidate journal entry, rolls back code and Recorders only, and leaves target Stage 2 services stopped). Moves installer records back to `/opt/silvasonic/` when rolling back to a pre-P2 release, stops `silvasonic.target` when database recovery is needed, switches `current` back to `previous` (fsyncing `/opt/silvasonic` afterwards) while leaving `previous` in place, runs the exact same host-file apply function so `/etc` matches that release (removing `/etc/sysusers.d/silvasonic.conf` when rolling back to a pre-P3 release while preserving the user's UID/GID and every line of an existing `station.env` — stations upgraded from pre-P3 keep their path keys so the predecessor release and its installer keep working, whereas an operator-only `station.env` without path keys applies to P3+ releases only; and restoring a pre-P6b release's `20-silvasonic-ram.conf` while clearing runtime `/run/systemd/system.control/` worker memory drop-ins when rolling back to a pre-P6b release), restarts `silvasonic-database-recover.service` -> `silvasonic-database-migrate.service` -> `silvasonic-memory-class.service` (when shipped) -> `silvasonic.target` (using in-installer backup restore only when `previous` lacks the recover unit), and restarts only active Recorders not yet running it one at a time (repeating `rollback` converges with `changed: false` and never moves forward). |
| `install.py status` | Prints installed releases, `current`/`previous` targets, and active Recorder units with their `/proc/<MainPID>/exe` release. |
| `install.py uninstall` | Stops and disables Recorder units and removes host files `install` placed outside `/opt`; keeps `/opt/silvasonic/releases/` and all station data. |
| `install.py prune --keep N` | Removes older releases while never removing `current` or `previous`. |

**What `install.py` syncs and when (AS-IS):**

- Before renaming a staged release directory into `/opt/silvasonic/releases/<id>/` (and before any `current`/`previous` switch or Recorder stop): every written file is flushed, mode/owner-set, and `fsync`ed, and every directory in the staged tree is `fsync`ed bottom-up. If an already-unpacked release directory verifies against the incoming manifest and is reused on the fast path, its files, directories, and `/opt/silvasonic/releases` are also `fsync`ed before any symlink switch.
- Immediately after renaming or atomically exchanging (`renameat2(RENAME_EXCHANGE)`) the release directory into place: both the release directory and its parent (`/opt/silvasonic/releases`) are `fsync`ed.
- Immediately after every `previous`/`current` symlink switch or removal (on both `install` and `rollback`): `/opt/silvasonic` is `fsync`ed.
- Every persistent installer state/marker/host file (`/var/lib/silvasonic-install/managed-host-files.json` pending and final states, `/var/lib/silvasonic-install/switch-in-progress.json`, rendered host files, `station.env`, `encryption-key`, preserved host files under `/var/lib/silvasonic-install/preserved-host-files/`) is written to a sibling temp file, flushed, `fsync`ed, atomically renamed, and followed by an `fsync` of its parent directory.

**What "recording again" means and what triggers an automatic rollback (AS-IS):**

- Both `deploy/native/install.py` and `deploy/native/migrate_station.py` share one definition in `deploy/native/recorder_check.py` (shipped beside them in every release bundle; when `install.py` is staged standalone, it resolves the helper from the unpacked target release, `current`, or the release being rolled back from — and caches it before switching `current` so rolling back to a pre-helper release succeeds cleanly). A restarted Recorder passes only when its unit is `active`, `/proc/<MainPID>/exe` lies inside the target release, its `status.json` is freshly written after the restart with `version == release_id`, and either:
  - `recorder.state == "recording"` with `segments_promoted >= 1` and a UTC `last_segment_at` timestamp at or after the switch (`>= floor(switch_wall_s)`), **or**
  - the Recorder was already in `standby` with a non-empty `reason` before the switch (for example `device_missing` or `no_config`) and stays in `standby` with the **exact same** `reason` (or transitions to `recording`).
- **Wait budget (`--check-timeout`):** Because `segments_promoted` and `last_segment_at` advance only after one full segment rotation and `status.json` refreshes at most every `heartbeat_interval_s`, `--check-timeout` (default `30 s`) acts as a floor: whenever `<data_root>/config/recorder/<instance_id>.json` declares `stream.segment_duration_s` or `heartbeat_interval_s`, both `install.py` and `migrate_station.py` automatically wait at least `segment_duration_s + heartbeat_interval_s + 10 s` for that Recorder (e.g. `30 s` for the default 10 s / 10 s config, `50 s` for 30 s segments, `80 s` for a 60 s heartbeat).
- **Automatic rollback triggers (exit code `5`):**
  1. After `systemctl restart/start silvasonic.target`, `silvasonic.target` does not reach `active` or any non-template `.service` unit shipped in the release's `deploy/native/stage2/systemd/` directory (plus `caddy.service` when restarted) enters `failed` within `--check-timeout` — rolls back to `previous` (before touching any Recorder) and names `failed_unit` and `failed_check` in the result JSON. This is a settled-state check with no post-`READY` dwell (soak stability is checked by `accept_station.py --window`); disabled/condition-skipped optional units (`silvasonic-fleet-agent.service`, `silvasonic-network-helper.service`) are `inactive` and pass, while a previously `failed` opt-in `silvasonic-network-helper.service` must be cleared (`systemctl reset-failed`) before installing.
  2. Any restarted Recorder fails the shared "recording again" check within its effective wait (including landing in `standby` after recording before, changing standby `reason`, missing/stale segment timestamp, `stopped`, version mismatch, wrong executable, or stale `status.json`) — rolls back to `previous` without touching later Recorders and names `failed_unit`, `failed_check`, and `failed_recorder_state` in the result JSON.

Exit codes: `0` success, `1` operational error, `2` CLI usage, `3` precondition failure, `4` verification failure, `5` post-switch acceptance check failed (Stage 2 target/unit check or rolling Recorder check; automatic rollback executed when a previous release existed; `rolled_back: false` on a fresh install).

---

### Acceptance Check (`deploy/native/accept_recorder.py`) (AS-IS)

Single-file Python 3.11+ standard-library script run on the station as the station user. Treats `/etc/silvasonic/station.env` (and its `SILVASONIC_DATA_ROOT` / `SILVASONIC_RUNTIME_PATH` keys) as optional (ADR-0056 §2.6, defaulting to `/var/lib/silvasonic` and `/run/silvasonic` when absent or omitted; explicit `--env-file` must still exist). Never deletes any recording. Prints one JSON object with each named check and exits `0` (all pass) or `1` (any fail):

1. `unit_and_status`: every configured Recorder unit is `active`, its `status.json` is fresh with `recorder.state == "recording"`, `version` equals `current`, and `/proc/<MainPID>/exe` lies inside `current`.
2. `window_segments_and_journal`: over `--window` seconds (default `120`), every enabled stream gained segments; exact 1:1 match between daily UTC `journal/segments-YYYY-MM-DD.jsonl` lines and audio files with exact size and SHA-256; wall time matches recorded frames divided by sample rate plus `frames_lost_before` within one segment length (and consecutive segments match within contiguity tolerance across UTC midnight and recorded gaps).
3. `recorder_verify`: `silvasonic-recorder verify --config <file>` passes on the window's files.
4. `stability_and_memory`: `start_count` and `NRestarts` unchanged during the window, no OOM kill (neither systemd `Result`/`OOMKills` nor a rise in cgroup `memory.events` `oom_kill`), and non-clean-cache cgroup memory (`memory.current - max(0, inactive_file + active_file - file_dirty - file_writeback)`) below 80 % of `MemoryHigh` (reporting `anon`, `file`, `active_file`, `inactive_file`, `file_dirty`, `file_writeback`, `shmem`, and the `memory.events` `high` rise without failing on clean page cache or `high` alone); if the unit's cgroup v2 files are unreadable or lack any required key (`memory.current`, `file`, `active_file`, `inactive_file`, `file_dirty`, `file_writeback`, `shmem`, `oom_kill`), falls back to `MemoryCurrent < MemoryHigh` and records the reason in `memory_fallback_reason`.
5. `indexed`: every journal line older than `--index-grace` seconds (default `600`) has a `recordings` row, queried from `<data-root>/database/silvasonic.db` opened strictly read-only as the database file's owner (`?mode=ro` + `PRAGMA query_only = ON`, delegated via `runuser` if the caller is not the owner so a root process never opens the WAL database; optional `--api-url` override available).
6. `--fault sigkill`: kills `MainPID` once and verifies restart within `RestartUSec + 10 s`, then checks from the journal that (1) the segment open at the kill was rescued with a journal line and verified files (size and SHA-256), (2) the next journal line starts a new `run_id` with `sequence == 0` (keeping `frames_lost_before == 0` per `segment-journal` v1.0.0; no check requires `frames_lost_before > 0` at a run start), and (3) the cross-run audio gap from the end of the killed run's rescued segment (`started_at + frames / sample_rate_hz`) to `started_at` of the new run's first line is strictly positive, reported as `cross_run_gap_s`, and below `RestartUSec + 10 s`.
7. `--fault config-change` / `--fault config-remove`: exercises in-place config reload (`start_count` unchanged) and removal (open segment finalised to journal and `standby`/`no_config`, then `recording` after atomic restore) within `5 s` (overrideable via `--fault-timeout`), always restoring the original file (even on `SIGTERM`/`SIGINT`/`SIGHUP`). With a running Controller, `--fault config-remove` fails fast when the Controller rewrites the file before the Recorder reports `standby` (deleting the temporary aside file and naming the fix: `stop the Controller before running --fault config-remove`), and may pass when the Recorder reports `standby` first; in both cases the Controller's file is kept.
8. `--soak HOURS`: repeats checks 1–5 on a 5-minute cadence (subtracting round window time from `--soak-interval` and tracking restarts across inter-round sleeps), emitting per-round results and cumulative `totals` (`segments`, `frames_lost`, `restarts`).

Root-only USB unbind fault testing uses `--fault-usb-unbind <usb-dev>`, which refuses to run without root privileges; when run as `root`, `accept_recorder.py` requires the script itself (and any `--config` outside `<data-root>/config/recorder/`) to be root-only writable, while accepting a live non-symlink `--config` directly inside `<data-root>/config/recorder/` owned by `root` or the data root owner.

---

### Stage 2 acceptance check (`deploy/native/accept_station.py`) (AS-IS; TO-BE on device)

Strictly read-only Python 3.11+ standard-library script for verifying a full Stage 2 native station stack after an install or migration (verified in unit tests against fabricated `--root` trees and fakes; not yet run on a physical station). Prints one JSON object (`{ok, release_id, stage, checks, totals}`) on stdout with every secret scrubbed from stdout and stderr (including the fallback serializer if primary redaction fails); `--help` prints plain-text `argparse` usage (exit `0`), not JSON. `SILVASONIC_GATEWAY_ADDRESS` from `/etc/silvasonic/gateway.env` is exempted from redaction and may be printed (for example in `listeners` diagnostics) because the Gateway listen address is a non-secret network endpoint already visible in `ss -tlnp`, whereas Gateway password hashes, encryption keys, and fleet tokens are never printed.

Run on a Stage 2 station (needs `root` to inspect `0600` `gateway.env`, `0700` `/etc/silvasonic/credentials/`, and `ss -H -tlnp` process ownership; SQLite reads always delegate to the database file's owner via `runuser`):

```bash
sudo python3 -I /opt/silvasonic/current/deploy/native/accept_station.py
```

Options: `--root` (default `/`), `--window` seconds (default `120`), `--index-grace` seconds (default `600`), `--api-url` (default `http://127.0.0.1:8000`), `--gateway-url` (default derived from `SILVASONIC_GATEWAY_ADDRESS` in `gateway.env`, else `http://127.0.0.1:80`), and `--skip-recorder` (omits the `recorder` check on a station with no microphone, reporting it explicitly as `skipped`).

Checks run (after verifying `/opt/silvasonic/current` points to a Stage 2 release whose manifest contains a `python_env` artifact):

1. `units`: `silvasonic.target` is enabled and active, `stage2_start_pending` in `/var/lib/silvasonic-install/managed-host-files.json` is `false` for the current boot ID (a marker recorded under an earlier boot ID is treated as satisfied; an unreadable, truncated, or malformed state file fails `units` with a named error naming the path without aborting the other 9 checks), every unit in `silvasonic.target`'s `Wants=` is active (except `silvasonic-fleet-agent.service` when `/etc/silvasonic/fleet.env` is absent and `silvasonic-network-helper.service` when `/etc/silvasonic/network-helper.enabled` is absent, both of which must be inactive), `silvasonic-database-recover.service` (when shipped by the current release) and `silvasonic-database-migrate.service` finished with `Result=success`, `silvasonic-memory-class.service` (when shipped) is not `failed` and reports `Result=success` (`active` on `> 4096 MiB` hosts, condition-skipped `inactive` on `<= 4096 MiB` hosts), `caddy.service` is active, every active Silvasonic unit runs from `current`, and `NRestarts` is unchanged across `--window` (a Recorder plugged in during `--window` emits a warning naming the unit rather than failing `units` when its `NRestarts` is `0`, while unreadable or non-zero `NRestarts` and any Recorder active at start and gone at end fail `units`).
2. `status_files`: every status-writing service (`controller`, `processor`, `api`, `birdnet`, `bats`, `fleet-agent` when `fleet.env` is present, and every active Recorder — even when `--skip-recorder` is passed; a Recorder plugged in during `--window` whose `status.json` is not yet written or fresh emits a warning naming the unit rather than failing) has a fresh `/run/silvasonic/<id>/status.json` whose `version` equals `current` (`caddy.service`, `silvasonic-network-helper.service`, `silvasonic-memory-class.service`, `silvasonic-database-recover.service`, and `silvasonic-database-migrate.service` write none and are exempt).
3. `listeners` (from `ss -H -tlnp`): the Station API listens on `127.0.0.1:8000` only, Caddy listens on the Gateway address, no Silvasonic unit listens on a non-loopback address, and nothing listens on ports `6379`, `9100`, `9200`, or `9500`.
4. `resources`: every active Recorder has `OOMScoreAdjust=-999`, `Nice=-10`, `CPUWeight=1000`, `IOWeight=1000`; every active Silvasonic unit with `MemoryHigh` has `MemoryCurrent` below it; each worker (`birdnet`, `bats`) without `<data-root>/config/modules/<worker>.enabled` is active and `idle` with main-process `VmRSS <= 100 MiB`; and both workers' effective `MemoryHigh` and `MemoryMax` properties in force (read from `systemctl show`, not from any file in `/etc`) match the host's memory class determined from `<root>/proc/meminfo` capped by `<root>/sys/fs/cgroup/memory.max` (`<= 4096 MiB` -> BirdNET `448M/512M`, Bats `448M/512M`; `> 4096 MiB` -> BirdNET `1024M/1152M`, Bats `512M/640M`).
5. `host_files`: `/etc/silvasonic` holds identity and operator settings only (`station.env`, `station-id`, `gateway.env`, `fleet.env`, `network-helper.enabled`, `credentials/{encryption-key,fleet-token}`, and the transitional `stage2-migration/` cut-over directory; a pre-cutover Stage 1 `/etc/silvasonic/recorder/` directory emits a warning rather than failing and may be removed once Stage 1 rollback is no longer needed; any other stray entry fails `host_files`, and re-running the corresponding identity command sweeps any dead-PID `.tmp` leftover from a killed write); `/etc/silvasonic/station.env` is optional (ADR-0056 §2.6); when present (`0640 root:<data-root-group>`), `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH` are optional (defaulting to `/var/lib/silvasonic` and `/run/silvasonic`, validated as clean absolute POSIX paths when set) with no `SILVASONIC_REDIS_URL` and no `*_KEY`/`*_PASS`/`*_PASSWORD`/`*_TOKEN`/`*_SECRET`/`*_HASH` keys; `station-id` (`0644 root:root`, valid UUID) is verified when present; `gateway.env` (`0600 root:root`) holds a non-empty unquoted `SILVASONIC_GATEWAY_PASSWORD_HASH` (reported as booleans only); `/etc/silvasonic/credentials/` (`0700 root:root`) holds `encryption-key` (`0600 root:root`) and, when `fleet.env` is present, `fleet-token` (`0600 root:root`); `/var/lib/silvasonic-install/` (`0700 root:root`, when present) holds installer records and `/opt/silvasonic/` holds releases only (`releases`, `current`, `previous`) on P2+ releases; the data root is non-root and matches the units' `User=`.
6. `recorder`: invokes sibling `accept_recorder.py` with `--root`, `--window`, `--index-grace`, and `--api-url` and embeds its JSON (skipped explicitly when `--skip-recorder` is passed).
7. `api`: plain loopback HTTP without proxies or credentials: `GET /api/v1/health` returns `200` with explicit JSON `"status": "ok"`; `GET /api/v1/station/status` returns `200` with `recording.recording_count` at least the number of `config/recorder/<id>.json` files (at least `1` unless `--skip-recorder`; `expected_count > recording_count` emits a warning without failing); `GET /api/v1/logs` returns `200` with at least one line newer than `silvasonic-api.service` unit start.
8. `gateway`: unauthenticated `GET /` and `GET /api/v1/health` on the Gateway both return `401` (`200` fails the check).
9. `database`: `PRAGMA user_version` (read strictly read-only as the database file owner by opening with `mode=ro&immutable=1` and scanning committed `-wal` frames directly so no `-wal` or `-shm` sidecar can be created in any file state; a root-owned database fails cleanly) equals the release manifest's `min_schema_version` head when an integer is declared (neither lower nor higher is accepted; `min_schema_version: null` or omitted is accepted as contract-valid while still verifying database readability and ownership).
10. `station_id`: when `/etc/silvasonic/station-id` is present, compares its UUID against `settings.station.id` in `<data-root>/database/silvasonic.db` (read read-only as the database owner through `install.py`'s SQLite child helper, leaving `silvasonic.db` and `-wal` byte-for-byte unchanged; SQLite may create `-shm` in WAL mode as the database owner), failing and naming both identifiers and the remedy when they disagree; a database that is missing, empty, or not yet migrated is no mismatch.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | All checks passed (`ok: true`). |
| `1` | One or more checks failed, or an unexpected internal error reached the outermost JSON boundary (completed checks returned on stdout; traceback on stderr). |
| `2` | CLI usage error (one JSON object on stdout). |
| `3` | Not a Stage 2 station (no `current` release or its manifest has no `python_env` artifact; runs no check). |

What it does not do: it writes nothing under the data root, `/etc`, `/opt`, or `/run`; creates no `-wal` or `-shm` files; sends no signals; starts, stops, or restarts no unit; has no `--fault` mode (fault injection stays in `accept_recorder.py`); and never authenticates anywhere or accepts a password or token option.

---

### Example `recorder-config` File (Invented Values)

Configuration files under `<data-root>/config/recorder/<instance-id>.json` follow [`contracts/recorder-config/schema.json`](../../contracts/recorder-config/schema.json):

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

### Root-Only Staging Before Running `install.py` (TO-BE on device)

Before invoking `install.py` or `migrate_station.py` as `root`, stage every operator-run native script (`install.py`, `migrate_station.py`, `recorder_check.py` — the canonical `OPERATOR_STAGED_FILES` list in `deploy/native/install.py`) together with the verified release tarball in a `0700` root-owned directory (when running as `root`, `install.py` refuses any script, sibling module, or tarball writable by anyone other than `root`, including any ancestor directory):

```bash
sudo install -d -m 0700 /root/silvasonic-release
for f in install.py migrate_station.py recorder_check.py; do
  sudo install -m 0644 "/tmp/$f" "/root/silvasonic-release/$f"
done
sudo install -m 0644 /tmp/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
  /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst
```

After installation, run the acceptance check as the station user:

```bash
python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --soak 2
```

---

### Fresh Station Provisioning from a Bundle Alone (AS-IS; ADR-0056 §2.6, P4)

A fresh Debian 13 station with Caddy (`>= 2.6.2`) needs no Stage 1 checkout and no cut-over tool. Stage `install.py` and `recorder_check.py` together with the verified release tarball in `/root/silvasonic-release/` (`0700 root:root`), then provision identity and install the release:

```bash
# 1. Generate station-id (UUIDv7) and credentials/encryption-key
sudo python3 -I /root/silvasonic-release/install.py init-identity

# 2. Set the Gateway Basic-Auth login (prompts interactively, or use --password-stdin)
sudo python3 -I /root/silvasonic-release/install.py set-gateway-login --user admin

# 3. Optional: enable fleet reporting (prompts for sft_... token, or use --token-stdin)
sudo python3 -I /root/silvasonic-release/install.py set-fleet --url https://fleet.example.org

# 4. Optional: opt in to the Wi-Fi network helper (writes /etc/silvasonic/network-helper.enabled)
sudo python3 -I /root/silvasonic-release/install.py set-network-helper on

# 5. Install the release (creates user 450, data/runtime dirs, units, and starts services)
sudo python3 -I /root/silvasonic-release/install.py install \
  /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst
```

On a fresh station domain writes are **off** by default (`writes_enabled: false`, `403 writes_disabled`) until the operator writes `SILVASONIC_API_WRITES_ENABLED=true` into `/etc/silvasonic/station.env` (`0640 root:silvasonic`) and restarts `silvasonic-api.service`.

To provision an offline medium at a workstation (for example a mounted `data` partition whose `identity/` directory binds at `/etc/silvasonic` per `deploy/image/persistence.tsv`), pass `--identity-dir <mount>/identity` (or `--root <mount>` for a tarball root) with `sudo` so the exact `root:root` and `root:450` owners are applied (running without `sudo` refuses with exit `3` unless `--allow-unprivileged` is passed for unowned test trees). All four identity commands refuse `--identity-dir` with exit `3` before creating anything if its parent directory (`<mount>`) does not exist — indicating that the data partition is probably not mounted — while creating a missing `identity/` leaf directory itself (`--root` keeps its behaviour). No `systemctl` and no workstation account lookup runs (fixed UID/GID `450` from `deploy/native/sysusers/silvasonic.conf`). When `--identity-dir <mount>/identity` sits beside an existing `<mount>/silvasonic/database/silvasonic.db` (or when `--database <path>` is passed), `init-identity` automatically adopts its station identifier instead of generating a new one — and refuses with exit `3` without changing anything if an existing `station-id` file and the database disagree:

```bash
sudo python3 -I deploy/native/install.py init-identity --identity-dir /mnt/data/identity --station-id <uuid>
sudo python3 -I deploy/native/install.py set-gateway-login --identity-dir /mnt/data/identity --user admin --password-stdin < pw.txt
sudo python3 -I deploy/native/install.py set-fleet --identity-dir /mnt/data/identity --url https://fleet.example.org --token-stdin < token.txt
sudo python3 -I deploy/native/install.py set-network-helper on --identity-dir /mnt/data/identity
```

---

## First Rollout on a Station (TO-BE)

Runbook for cutting a Raspberry Pi 5 station (Debian 13, arm64, systemd 257) over from the containerized FFmpeg Recorder (`v0.9.3`) to the native Rust Recorder (`silvasonic-recorder@<id>.service`). Examples below use invented identifiers (`station@station-bench-01.local`, `0869-0389-00000000CAFE`, `ultramic-384-evo-cafe`). The station play is executed with `ansible-core` 2.22, and `tests/unit/test_station_playbook_exec.py` runs its preflight and native Recorder logic against the `ansible-playbook` engine on `PATH`.

> **Never pass `--diff` when running `ansible-playbook` against a station.** Tasks in `station.yml` that write `~/silvasonic/.env` set `no_log: true` and `diff: false`, and tasks that inspect `.env` or manage `/etc/silvasonic/station.env` set `no_log: true`; omitting `--diff` ensures no other station configuration leaks into terminal logs.

### 1. Commands in Order

**Step 1 — Control machine: fetch and verify the arm64 release tarball** for the exact commit you are about to roll out (refuses non-`main`, non-`push`, failed, or mismatched-checksum runs):

```bash
COMMIT=$(git rev-parse <ref>)
python3 scripts/fetch_release.py "$COMMIT" --arch arm64
```

Note the printed path under `.tmp/releases/silvasonic-<version>+<sha8>-linux-arm64.tar.zst`.

**Step 2 — Control machine: run `deploy/prototype/station.yml` (never `--diff`)**:

```bash
ansible-playbook -i deploy/prototype/inventory.yml deploy/prototype/station.yml \
  -e silvasonic_ref="$COMMIT" \
  -e silvasonic_release_tarball=.tmp/releases/silvasonic-<version>+<sha8>-linux-arm64.tar.zst \
  -e silvasonic_image_source=ghcr
```

Omit `-e silvasonic_image_source=ghcr` to build container images locally under QEMU instead of pulling from GHCR. Before changing anything on the station, the play verifies that the tarball exists, its checksums and `target_arch` match the station, and its manifest `commit` matches `$COMMIT`. It then installs the native release while the old stack still records, migrates the station database only once the native install succeeds, stops the old stack, removes and verifies zero surviving legacy Recorder containers, checks out the ref and runs `just setup` when needed (the recording gap of the first cut-over includes checkout and `just setup`), starts the new stack, activates native Recorder units for plugged USB capture microphones and verifies that every plugged microphone reaches `recording`, removes retired FFmpeg Recorder images from Podman only after recording is proven, and prints the unit summary.

Optional idempotency check: running the exact same `ansible-playbook` command a second time skips tarball staging, `init-env`, and `install` (`converged: true`), still sends a `change` trigger and checks `udevadm info` for each plugged USB capture card (reporting `changed: false`), leaves all Recorder units running without restarting them, and rewrites no config file.

**Step 3 — What to read right afterwards** (on the station, e.g. `ssh station@station-bench-01.local`):

1. **End of play output:** check that `Show what runs` lists no `silvasonic-recorder*` container, `Show the native Recorders` prints every plugged microphone as `active  recording (version=..., rev=..., segments=...)`, and note the printed `--audio-loss-since <unix_ts>` command.
2. **Installer view of `current` and active Recorders:**

   ```bash
   sudo python3 -I /opt/silvasonic/current/deploy/native/install.py status
   ```

3. **Units beside Controller config files and zero legacy Recorder containers:**

   ```bash
   systemctl list-units --all --no-legend --plain 'silvasonic-recorder@*.service'
   ls -la ~/silvasonic-data/config/recorder/
   podman ps -a --format '{{.Names}}\t{{.Status}}\t{{.Label "io.silvasonic.service"}}' | grep -i recorder || true
   ```

4. **Recorder journal logs** (native Recorders log to journald, not Podman; the Station API's container log view does not show them yet):

   ```bash
   journalctl -u 'silvasonic-recorder@*' -n 50 --no-pager
   ```

5. **Rollout switch gap** (wait ~60 s after the play finishes so the first post-switch segment has a successor, then run the exact command printed at the end of the play):

   ```bash
   python3 ~/measure_station.py --workspace ~/silvasonic-data --audio-loss-since <rollout_unix_ts>
   ```

6. **Read-only baseline acceptance check (no fault injected, 0 s audio cost):**

   ```bash
   python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --window 120
   ```

---

### 2. What a Good First Hour and First 24 Hours Look Like

#### First Hour Checks (One Command per Risk)

| Check | Good Result | Command on Station |
| --- | --- | --- |
| **Switch gap** (last WAV to first FLAC) | `< 60 s` gap at the switch; `frames_lost_before == 0` on steady segments afterwards | `ls -lt ~/silvasonic-data/recorder/<workspace>/data/raw/ \| head -n 10` and `python3 ~/measure_station.py --workspace ~/silvasonic-data --audio-loss-since <rollout_unix_ts>` |
| **No two owners of one card** (`device_busy`) | Zero legacy Recorder containers; every unit in `recording` (never `standby` / `device_busy`) | `podman ps -a --filter label=io.silvasonic.service=recorder` (must be empty) and `python3 -c 'import glob,json; [print(p, r["state"], r.get("reason")) for p in sorted(glob.glob("/run/silvasonic/*/status.json")) if isinstance((r := json.load(open(p)).get("recorder")), dict)]'` |
| **udev vs Controller ID match** | Every `silvasonic-recorder@<id>.service` has a matching `<id>.json` and none sits in `standby (no_config)` | `systemctl list-units --no-legend --plain 'silvasonic-recorder@*.service'` and `ls -1 ~/silvasonic-data/config/recorder/` |
| **Sandbox & `/home` drop-in** (`ProtectHome`, `ReadWritePaths`) | Zero `226/NAMESPACE` or `EACCES` errors; `NRestarts=0` and `start_count` = `1` | `systemctl show -p ActiveState,SubState,NRestarts,Result 'silvasonic-recorder@*.service'`, `head -n 1 /run/silvasonic/*/start_count`, and `journalctl -u 'silvasonic-recorder@*' --since '1 hour ago' \| grep -E '226/NAMESPACE\|EACCES\|Permission denied' \|\| true` |
| **Debian 13 runtime ABI** | Binary starts cleanly, matches `current`, and has zero `not found` libraries (`install.py` already checked `--version` before switching `current`) | `/opt/silvasonic/current/bin/silvasonic-recorder --version && ldd /opt/silvasonic/current/bin/silvasonic-recorder` |
| **SD-card write stalls** | `oldest_awaiting_promotion_s` is `null` or small (`< 10 s`), `failed_syncs == 0`, zero `recorder.inter_run_gap` events after the switch | `python3 -c 'import glob,json; [print(p, {k: r[k] for k in ("oldest_awaiting_promotion_s","failed_syncs","ring_fill_pct","ring_overruns")}) for p in sorted(glob.glob("/run/silvasonic/*/status.json")) if isinstance((r := (json.load(open(p)).get("meta") or {}).get("recording")), dict)]'` and `journalctl -u 'silvasonic-recorder@*' --since '1 hour ago' \| grep 'inter_run_gap' \|\| true` |
| **CPU & memory at 384 kHz** (FLAC + soxr) | `frames_dropped == 0`, `MemoryPeak` well below `MemoryHigh`/`MemoryMax` (`256M`), steady CPU | `systemctl show -p MemoryCurrent,MemoryPeak,MemoryHigh,MemoryMax,CPUUsageNSec 'silvasonic-recorder@*.service'` and `python3 -c 'import glob,json; [print(p, "frames_dropped=", r["frames_dropped"]) for p in sorted(glob.glob("/run/silvasonic/*/status.json")) if isinstance((r := json.load(open(p)).get("recorder")), dict)]'` |
| **FLAC indexing & API readers** | `accept_recorder.py` check `indexed.ok == true` (needs no login); Station API reports `capture` healthy (never `no_heartbeat`; the internal port `127.0.0.1:8000` has no sign-in today and listens on loopback only while the Gateway authenticates external requests — the `Bearer` header below is ignored today until ADR-0034 route enforcement lands — or check **Station › Diagnostics** in the signed-in web UI) | `python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --window 120` and `curl -fsS -H "Authorization: Bearer $SILVASONIC_API_TOKEN" http://127.0.0.1:8000/api/v1/station/status \| python3 -c 'import json,sys; raw=sys.stdin.read(); d=json.loads(raw) if raw.strip() else sys.exit(1); [print(c["id"], c["state"], c.get("message")) for c in d.get("components", []) if c["kind"]=="capture"]'` |
| **Ops measurement script visibility** | `measure_station.py` counts FLAC segments and reports `0.00 s` lost after the switch | `cd ~/silvasonic && python3 ~/measure_station.py --workspace ~/silvasonic-data --audio-loss-since "$(date -d '1 hour ago' +%s)"` |

#### First 24 Hours Targets (10 s Segments)

Run a 24-hour read-only soak or inspect the station after 24 hours:

```bash
python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --soak 24
```

| 24 h Target | Command on Station |
| --- | --- |
| **8,640 journal lines and FLAC files per full UTC day per enabled stream** | `DAY=$(date -u -d yesterday +%Y-%m-%d); wc -l ~/silvasonic-data/recorder/<workspace>/journal/segments-${DAY}.jsonl && find ~/silvasonic-data/recorder/<workspace>/data/raw -name "${DAY}T*.flac" \| wc -l` |
| **0 short or missing segments** (except planned restarts) | `python3 ~/measure_station.py --workspace ~/silvasonic-data --audio-loss-since "$(date -d '24 hours ago' +%s)"` |
| **No stale files in `.buffer/` and `data/recovered/` empty** (while recording, `.buffer/<stream>/` always holds the current open `.part.flac` — never delete `.buffer/` on a live station) | `find ~/silvasonic-data/recorder \( -path '*/.buffer/*' -type f -mmin +2 \) -o \( -path '*/data/recovered/*' -type f \)` (must print nothing) |
| **`verify --config` exits 0** (pre-cut-over WAV files are reported as `unjournaled_files`, not errors) | `/opt/silvasonic/current/bin/silvasonic-recorder verify --config ~/silvasonic-data/config/recorder/0869-0389-00000000CAFE.json ~/silvasonic-data/recorder/ultramic-384-evo-cafe` |
| **0 restarts** (`NRestarts=0`, unchanged `start_count`) | `systemctl show -p NRestarts 'silvasonic-recorder@*.service' && head -n 1 /run/silvasonic/*/start_count` |
| **`recordings` DB rows match journal lines** after the 10-minute index grace | `python3 -I /opt/silvasonic/current/deploy/native/accept_recorder.py --window 120` (`indexed.ok == true`) |
| **Disk growth well below WAV** (384 kHz 16-bit mono WAV is ~2.76 GB/h, ~66 GB/24 h) | `du -sh ~/silvasonic-data/recorder/*` and `df -h ~/silvasonic-data` |

---

### 3. `accept_recorder.py` Faults on a Recording Station

| Mode / Fault | Safe on a Recording Station? | Audio Cost | Notes |
| --- | --- | --- | --- |
| Default (`--window 120`) or `--soak <H>` | **Yes** (read-only) | **0 s** | Never stops or restarts units, never edits configs or deletes recordings. |
| `--fault config-change` | **Yes** (planned brief reload gaps) | **Two in-process session reloads** (two short segments plus two ALSA device-reopen gaps; potentially a third reload if a running Controller rewrites the revision in between) | Bumps `revision` atomically and restores the original file; Recorder reloads in-process without restarting (`start_count` unchanged), ending the current capture session and reopening ALSA on each hash change. |
| `--fault config-remove` | **Only on a bench window, with Controller stopped first** | **~2–6 s** (1 short segment finalised cleanly + standby pause until restore; with a running Controller, fails fast if the Controller rewrites first or may pass if `standby` lands first — keeping the Controller's file in both cases) | With a running Controller, `--fault config-remove` fails fast when the Controller rewrites `<id>.json` before the Recorder reports `standby` (telling you to stop the Controller first and removing the temporary aside file), and may pass when the Recorder reports `standby` first; in both cases the Controller's file is kept. Run `podman stop silvasonic-controller`, run `accept_recorder.py --fault config-remove`, then `podman start silvasonic-controller`. |
| `--fault sigkill` | **Bench only** (planned gap) | **~2–5 s** (`RestartSec=2s` + open segment rescued to journal before restart) | Kills `MainPID` once and verifies rescue + cross-run gap. |
| `--fault-usb-unbind <usb-dev>` | **Bench only, root only** | **~5–15 s** (full USB device detach and re-enumeration) | Requires `sudo` with root-only staged script; unbinds the USB device at sysfs level and rebinds it. |

---

### 4. Manual Way Back to `v0.9.3` (No Automation)

Use this manual procedure if the first rollout must return to `v0.9.3` (containerized FFmpeg Recorder). Recordings on disk (both older `.wav` and new `.flac` files) are never deleted.

1. **On the station — stop the stack and uninstall the native Recorder host files** (keeps `/opt/silvasonic/releases/` and all audio data):

   ```bash
   cd ~/silvasonic && just stop
   sudo python3 -I /opt/silvasonic/current/deploy/native/install.py uninstall
   rm -rf ~/silvasonic-data/config/recorder
   ```

2. **On the station — set the schema-5 database aside with its WAL/SHM files and restore the schema-4 backup:** `main` is schema 5 while `v0.9.3` is schema 4, and there is no automatic downgrade of SQLite migrations. Move `silvasonic.db`, `silvasonic.db-wal`, and `silvasonic.db-shm` **together** to the dated name (delete nothing, so any un-checkpointed WAL writes stay intact in the set-aside copy), then copy the dated pre-migration backup written by `station.yml`'s preflight database migration task (`silvasonic.db.pre-migration-<YYYYMMDDTHHMMSSZ>`, logged in `migrate.backup_written`) into place:

   ```bash
   ls -lt ~/silvasonic-data/database/silvasonic.db*
   STAMP=$(date -u +%Y%m%dT%H%M%SZ)
   for suffix in "" -wal -shm; do
     if [ -e ~/silvasonic-data/database/silvasonic.db${suffix} ]; then
       mv ~/silvasonic-data/database/silvasonic.db${suffix} ~/silvasonic-data/database/silvasonic-schema5-${STAMP}.db${suffix}
     fi
   done
   cp -a ~/silvasonic-data/database/silvasonic.db.pre-migration-<YYYYMMDDTHHMMSSZ> ~/silvasonic-data/database/silvasonic.db
   ```

   *(FLAC files recorded during the test stay safely on disk under `~/silvasonic-data/recorder/<workspace>/data/raw/`; `v0.9.3` simply ignores them and resumes recording WAV.)*

3. **On the station — clear `SILVASONIC_RUNTIME_PATH=/run/silvasonic` from `~/silvasonic/.env`:** `install.py uninstall` removes `/etc/tmpfiles.d/silvasonic.conf`, so `/run/silvasonic` will not be recreated after the next reboot, whereas `~/silvasonic/.env` still names `SILVASONIC_RUNTIME_PATH=/run/silvasonic` (which `v0.9.3`'s unprivileged `scripts/compose.py` cannot create under `/run`). Remove that line so `v0.9.3` uses its default per-user `$XDG_RUNTIME_DIR/silvasonic` (`/run/user/<uid>/silvasonic`):

   ```bash
   sed -i '/^SILVASONIC_RUNTIME_PATH=/d' ~/silvasonic/.env
   ```

   *(If you run Step 4 using a post-cut-over checkout's `deploy/prototype/station.yml` instead of `v0.9.3`'s own playbook, pass `-e silvasonic_runtime_path=/run/user/<station_uid>/silvasonic` or remove the `SILVASONIC_RUNTIME_PATH=` line again afterwards, because the newer playbook writes `silvasonic_runtime_path` into `.env`.)*

4. **On the control machine — restore the FFmpeg Recorder image and replay `v0.9.3`:** Step 2's post-proof cleanup (R4) removed all tags of the retired FFmpeg Recorder image from Podman's store on the station, so returning to `v0.9.3` needs that image back in the store. Omit `silvasonic_release_tarball` (`v0.9.3` does not carry `deploy/native/install.py`) and never pass `--diff`.
   * **Local build (works without any registry tag):** run with the default `silvasonic_image_source=local`, which builds every image `v0.9.3`'s `compose.yml` declares (including `recorder`) under QEMU on the control machine and transfers the missing ones to the station:

     ```bash
     ansible-playbook -i deploy/prototype/inventory.yml deploy/prototype/station.yml \
       -e silvasonic_ref=v0.9.3 \
       -e silvasonic_runtime_path=/run/user/<station_uid>/silvasonic
     ```

   * **Pull from GHCR:** pass `-e silvasonic_image_source=ghcr -e silvasonic_ghcr_tag=<prior_tag>`, where `<prior_tag>` is the tag the station ran before (read it from the surviving non-Recorder images on the station with `podman images --format '{{.Repository}}:{{.Tag}}' | grep 'ghcr.io/.*/silvasonic-'`, from your prior rollout command/log, or omit `-e silvasonic_ghcr_tag` to use `station.yml`'s default `sha-<commit>-arm64` tag for `git rev-parse v0.9.3`):

     ```bash
     ansible-playbook -i deploy/prototype/inventory.yml deploy/prototype/station.yml \
       -e silvasonic_ref=v0.9.3 \
       -e silvasonic_image_source=ghcr \
       -e silvasonic_ghcr_tag=<prior_tag> \
       -e silvasonic_runtime_path=/run/user/<station_uid>/silvasonic
     ```

---

## Stage 2 Native Units, Gateway, and Host Drop-Ins (AS-IS)

> **Status:** `implemented` — **AS-IS:** staged under `deploy/native/stage2/`, installed by `deploy/native/install.py` for Stage 2 releases (manifests containing a `python_env` artifact; Stage 1 releases continue reading only `deploy/native/{systemd,udev,tmpfiles,sysusers}/`), verified by static unit tests ([`tests/unit/test_native_units.py`](../../tests/unit/test_native_units.py), which also invokes offline `systemd-analyze verify` and `systemd-analyze condition` where available) and installer/acceptance unit tests (`test_stage2_installer.py`, `test_accept_station.py`), and running live on a physical Raspberry Pi 5 station (Debian 13, `aarch64`, systemd 257) since 2026-12-17.

### Stage 2 File Inventory (AS-IS)

| File | Purpose | Status |
| --- | --- | --- |
| `stage2/systemd/silvasonic.target` | Umbrella station target (`WantedBy=multi-user.target`) pulling in Tier 1 services, condition-gated Fleet-Agent (`/etc/silvasonic/fleet.env`), condition-gated Network Helper (`/etc/silvasonic/network-helper.enabled`), and E-1 marker-gated analysis workers (`PartOf=silvasonic.target`); never references or blocks `silvasonic-recorder@*`. | `implemented` |
| `stage2/systemd/silvasonic-memory-class.service` | Boot-time `Type=oneshot` (`RemainAfterExit=yes`, `User=root`, `ConditionMemory=>4096M`, `Before=silvasonic-birdnet.service silvasonic-bats.service`, no `[Install]`: both workers pull it in with `Wants=`; plain `/usr/bin/systemctl set-property --runtime` calls with no Python) applying the large-RAM worker limits (`1024M/1152M` BirdNET, `512M/640M` Bats) in `/run/systemd/system.control/` on `> 4096 MiB` boards without touching `/etc` (ADR-0056 §2.7). Never ordered before the Recorder or any other unit. | `implemented` |
| `stage2/systemd/silvasonic-database-migrate.service` | Unprivileged `Type=oneshot` (`User=silvasonic`, `RemainAfterExit=yes`) schema migration ordered `Before=` all five SQLite DB-client services (`192M/256M`, offline). | `implemented` |
| `stage2/systemd/silvasonic-controller.service` | Native Station Controller (`User=silvasonic`, `SupplementaryGroups=audio`, `Type=notify`, `WatchdogSec=60s`, `128M/160M`, offline, `LoadCredential=encryption-key`). | `implemented` |
| `stage2/systemd/silvasonic-processor.service` | Data Processor — Indexer, Janitor, Cloud-Sync uploader, and sole species portrait fetcher (`User=silvasonic`, `Type=notify`, `WatchdogSec=120s`, `240M/288M`, outbound network, `LoadCredential=encryption-key`, `MemoryDenyWriteExecute=no` for `soundfile`/`cffi`). | `implemented` |
| `stage2/systemd/silvasonic-api.service` | Station API on loopback `127.0.0.1:8000` (`User=silvasonic`, `SupplementaryGroups=systemd-journal`, `Type=notify`, `WatchdogSec=60s`, `192M/256M`, `IPAddressAllow=localhost`, `ProtectClock=no` for read-only `adjtimex(2)` auth retention with empty `CapabilityBoundingSet=`, `SILVASONIC_LOG_SOURCE=journald`, `SILVASONIC_API_TRUSTED_PROXIES=127.0.0.1,::1`, uses core `DEFAULT_SOCKET`). | `implemented` |
| `stage2/systemd/silvasonic-birdnet.service` | Offline BirdNET worker (`User=silvasonic`, `Type=notify`, `WatchdogSec=180s`, B-9 backoff/start limit, E-1 marker-gated, `448M/512M` 4 GB base raised at boot on `> 4096 MiB` hosts via `Wants=silvasonic-memory-class.service`, `OOMScoreAdjust=500`, `MemoryDenyWriteExecute=no`). | `implemented` |
| `stage2/systemd/silvasonic-bats.service` | Offline Bats ultrasonic worker (`User=silvasonic`, `Type=notify`, `WatchdogSec=180s`, B-9 backoff/start limit, E-1 marker-gated, `OPENBLAS_NUM_THREADS=1`, `448M/512M` 4 GB base raised at boot on `> 4096 MiB` hosts via `Wants=silvasonic-memory-class.service`, `OOMScoreAdjust=500`, `MemoryDenyWriteExecute=no`). | `implemented` |
| `stage2/systemd/silvasonic-fleet-agent.service` | Optional outbound Fleet status agent gated by `ConditionPathExists=/etc/silvasonic/fleet.env` (`User=silvasonic`, `Type=notify`, `WatchdogSec=120s`, `96M/128M`, `LoadCredential=fleet-token`, hides `-/run/silvasonic-network-helper` and `-/var/lib/silvasonic/{database,recorder,birdnet,bats,config}`). | `implemented` |
| `stage2/systemd/silvasonic-network-helper.service` | Stage 2 opt-in root host daemon running the native Rust binary (`/opt/silvasonic/current/bin/silvasonic-network-helper`, ADR-0059 §2.3 step 1; `ConditionPathExists=/etc/silvasonic/network-helper.enabled`, `PartOf=silvasonic.target`, pulled in by `silvasonic.target` `Wants=`, no `[Install]`, `RequiresMountsFor=/var/lib/silvasonic /etc/silvasonic`, no `StateDirectory=` — directory created by `tmpfiles/silvasonic.conf`) installed by Stage 2 `install.py` (`Type=notify`, `24M/32M`, `OOMScoreAdjust=900`, `AF_UNIX AF_NETLINK`, `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS=silvasonic`, hides `-/var/lib/silvasonic/database`). `deploy/network-helper/silvasonic-network-helper.service` remains untouched for the Stage 1 prototype playbook (Stage 1 `install.py` ignores `stage2/`), and unit tests enforce socket/state/timeout parity between the two files. | `implemented` |
| `stage2/caddy/Caddyfile` | Native Station Gateway configuration for the distribution's Caddy package (requires **Caddy >= 2.6.2**; `install.py` renders `basicauth` below `2.8.0` and `basic_auth` from `2.8.0`): `auto_https off`, `admin unix//run/caddy/admin.sock` (no loopback TCP `:2019`), single configurable listen address (`{$SILVASONIC_GATEWAY_ADDRESS::80}`), auth block, access logs to `stderr` (journald), `/api/*` reverse proxy to `127.0.0.1:8000` forwarding `X-Forwarded-Proto` (`{scheme}`) and `X-Forwarded-Host` (`{hostport}`), and static SPA root `/opt/silvasonic/current/web`. | `implemented` |
| `stage2/caddy/caddy.service.d/silvasonic.conf` | Hardening and resource drop-in for the distribution's packaged `caddy.service` (`RequiresMountsFor=/etc/silvasonic`, `48M/64M`, `OOMScoreAdjust=300`, `EnvironmentFile=-/etc/silvasonic/gateway.env`, `RuntimeDirectory=caddy` with `RuntimeDirectoryMode=0700` for the Unix admin socket, overrides `ExecStart=` to `/usr/bin/caddy run --config /etc/caddy/Caddyfile` without `--environ`, `ProtectSystem=strict`, `ReadWritePaths=/var/lib/caddy`, `ProtectHome=yes`, `InaccessiblePaths=/run/dbus/system_bus_socket -/run/silvasonic-network-helper -/var/lib/silvasonic/database`, resets `AmbientCapabilities=` / `CapabilityBoundingSet=` to `CAP_NET_BIND_SERVICE` only — dropping `CAP_NET_ADMIN` where upstream packages grant it; no file-based log directory). | `implemented` |
| `stage2/journald/50-silvasonic.conf` | `systemd-journald` drop-in (`Storage=persistent`, `SystemMaxUse=500M`, `SyncIntervalSec=30s`) bounding SD-card log storage and sync cadence. | `implemented` |
| `sysusers/silvasonic.conf` | Fixed system user and group `silvasonic` (UID/GID `450`, home `/var/lib/silvasonic`, shell `/usr/sbin/nologin`; existing users keep their UID/GID, ADR-0056 §2.6). | `implemented` |
| `tmpfiles/silvasonic.conf` | Declares `/run/silvasonic` + the six static singleton subdirectories (`/run/silvasonic/{controller,processor,api,birdnet,bats,fleet-agent}`), `/run/silvasonic-network-helper` (`0750 root:silvasonic`), and the persistent data root `/var/lib/silvasonic` + its ten subdirectories (`:0755 :silvasonic :silvasonic`, and `:0700 :root :root` for `network-helper`) with create-only `:` owner/mode semantics; installed verbatim on standard hosts and rewritten for deviating user/group, data root, or runtime path. | `implemented` |
| `recorder_check.py` | Shared stdlib module imported by both `install.py` and `migrate_station.py` (bundled automatically under `deploy/native/`) defining "recording again" after a release switch (`state == "recording"` with `segments_promoted >= 1` and `last_segment_at >= floor(switch_wall_s)`, or unchanged pre-switch `standby` reason). | `implemented` |

### Gateway, Host Drop-Ins, and Resource Limits (AS-IS)

- **Gateway (`stage2/caddy/Caddyfile` & `stage2/caddy/caddy.service.d/silvasonic.conf`):** Uses the distribution's Caddy package (no Caddy binary ships in releases); requires **Caddy >= 2.6.2** (Debian 13 ships `2.6.2`). `install.py` probes the exact binary named by the drop-in's `ExecStart=` (`/usr/bin/caddy`) and renders `basicauth` below `2.8.0` and `basic_auth` from `2.8.0`. Serves plain HTTP today (`auto_https off`) from a single site address (`{$SILVASONIC_GATEWAY_ADDRESS::80}`) with no hardcoded scheme in redirects or headers, forwarding `X-Forwarded-Proto` (`{scheme}`) and `X-Forwarded-Host` (`{hostport}`) to `127.0.0.1:8000` so enabling HTTPS later needs no web rebuild. The admin API binds `unix//run/caddy/admin.sock` inside `RuntimeDirectory=caddy` (`0700 caddy:caddy`) instead of loopback TCP `localhost:2019` so local services cannot read the adapted config or reload Gateway rules while Debian's `ExecReload` keeps working. Gateway credentials live exclusively in `/etc/silvasonic/gateway.env` (`0600 root:root`), the drop-in clears upstream `ExecStart=` so Caddy runs without `--environ` and resets `AmbientCapabilities=` / `CapabilityBoundingSet=` to `CAP_NET_BIND_SERVICE` (dropping `CAP_NET_ADMIN` wherever upstream packages grant it), `/var/lib/caddy` stays explicitly writable under `ProtectSystem=strict`, and access logs go to `stderr` for `systemd-journald`.
- **Slice placement (design choice):** Only `silvasonic-recorder@.service` sits in `silvasonic-capture.slice` (under `silvasonic.slice`, preserving Stage 1's `CPUWeight=1000` / `IOWeight=1000` 10:1 precedence for capture). ADR-0042 names no custom slice for Stage 2 units; by design choice under the Stage 2 brief's slice rule (not an ADR mandate), all Stage 2 service units and the Caddy drop-in stay in systemd's default `system.slice` so analysis workers never inherit `silvasonic.slice`'s transitional `1000` weights over `journald`, `sshd`, or `NetworkManager`.
- **Boot-time worker memory class (`silvasonic-memory-class.service`, ADR-0056 §2.7):** Both worker units ship the 4 GB class defaults (`448M/512M`) and `Wants=`/`After=` `silvasonic-memory-class.service` (never `Requires=`, so a worker starts on the safe 4 GB class if the oneshot fails or is absent). On hosts above 4096 MiB (`ConditionMemory=>4096M`, matching a real 8 GB Pi 5 at ~8062 MiB while skipping a real 4 GB Pi 5 at ~4030 MiB and exact 4096 MiB), the oneshot runs `/usr/bin/systemctl set-property --runtime` before the workers start (and `install.py` restarts it before `silvasonic.target` so no reboot is needed) to raise BirdNET to `1024M/1152M` and Bats to `512M/640M` in `/run/systemd/system.control/`. Runtime properties win over drop-ins in `/etc`: above 4096 MiB an operator's own `MemoryHigh=` or `MemoryMax=` for these two workers has no effect. On the one upgrade that removes the old drop-in, a running worker has the 4 GB limits for the seconds until it is restarted and may be killed for memory. `ram_dropin.py` and `20-silvasonic-ram.conf` rendering are removed; upgrades clean up legacy `20-silvasonic-ram.conf` files while preserving them for rollback to pre-P6b releases.
- **4 GB Pi 5 budget & OOM hierarchy:** Enforced directly from the unit files by [`tests/unit/test_native_units.py`](../../tests/unit/test_native_units.py) against [ADR-0020](../../docs/adr/0020-resource-limits-qos.md) and [ADR-0042 §2.10](../../docs/adr/0042-native-units-rust-first.md) (`2464 / 2560 MiB`, 96 MiB remaining headroom after switching `silvasonic-network-helper.service` to the native Rust binary at `24M/32M` on 2026-12-27 under [ADR-0059 §2.3](../../docs/adr/0059-station-services-to-rust.md)).
- **Per-unit path isolation and its limit (AS-IS):** [`tests/unit/test_native_units.py`](../../tests/unit/test_native_units.py) (and [`crates/silvasonic-recorder/tests/native_units.rs`](../../crates/silvasonic-recorder/tests/native_units.rs) for the Recorder) enforces one exact access table over every `*.service` under `deploy/native/` and `caddy.service.d/silvasonic.conf` against [ADR-0042 §2.10](../../docs/adr/0042-native-units-rust-first.md): exact `ReadWritePaths=` (including `/run` paths and the Recorder), `InaccessiblePaths=-/run/silvasonic-network-helper` on every unit except `silvasonic-api.service` and `silvasonic-network-helper.service` (the Wi-Fi watchdog runs as `root` for `nmcli` and is outside `deploy/native/`), `InaccessiblePaths=-/var/lib/silvasonic/database` on DB-free units (`silvasonic-recorder@.service`, `silvasonic-fleet-agent.service`, `silvasonic-network-helper.service`, `silvasonic-memory-class.service`, and `caddy.service.d/silvasonic.conf`), and `InaccessiblePaths=-/var/lib/silvasonic/{recorder,birdnet,bats,config}` on `silvasonic-fleet-agent.service`. Every optional hidden path carries a leading `-` so a missing directory never stops a unit, least of all the Recorder; on hosts with a deviating `SILVASONIC_DATA_ROOT`, `install.py` adds the matching `InaccessiblePaths=-<data-root>/...` entries via `10-silvasonic-station.conf`. Neither `/run` nor `/etc/silvasonic` is hidden as a whole so `LoadCredential=` and `/data/identity -> /etc/silvasonic` stay unaffected. Because all non-root station services share system user `silvasonic` (UID 450), these mount-namespace limits guard against **mistakes and accidental cross-boundary access**, not against hostile code running under the same user.
- **Reading cgroup v2 memory before raising a limit (AS-IS):** `memory.current` includes reclaimable file page cache alongside private anonymous memory. After a cold boot on a physical station, `silvasonic-api.service` sat at ~187 MiB against `MemoryHigh=192M` (~82 MiB `anon` + ~80 MiB `file`, with `high` events and `0` `max`/`oom`) and `silvasonic-birdnet.service` sat at ~1011 MiB against `MemoryHigh=1024M` (~511 MiB `anon` + ~497 MiB `file` page cache from the model file, `0` `max`/`oom`). Before calling a unit's limit too small, inspect both `/sys/fs/cgroup/system.slice/<unit>/memory.events` (`high`, `max`, `oom`, `oom_kill`) and `/sys/fs/cgroup/system.slice/<unit>/memory.stat` (`anon` against `file`): `high` reclaims with `max = 0` and `oom = 0` where roughly half of `memory.current` is `file` page cache are normal kernel reclaim and do **not** call for raising the limit (do not raise `silvasonic-api` or `silvasonic-birdnet` for page-cache reclaim). A limit is genuinely tight when `anon` itself approaches `MemoryHigh` or when `max`/`oom` events occur.

---

## Moving a Stage 1 station to Stage 2 (AS-IS)

> **Status:** `implemented` — `deploy/native/migrate_station.py` is verified in unit tests (`tests/unit/test_migrate_station.py`) and has completed a live cut-over on a physical Raspberry Pi 5 station (2026-12-17): all cut-over steps completed with exit `0`, a recording gap of about **15 s** across the single Recorder restart (no frames lost while recording), and `accept_station.py` passed **9 of 9** checks. Subsequent controlled reboot and hard power-cut tests on the same Stage 2 station both recovered automatically (9 of 9 checks, zero manual starts). `rollback` is verified in unit tests against fabricated `--root` trees and fake tools and has not yet been exercised live on a physical station (**TO-BE**).

`deploy/native/migrate_station.py` performs the one-time cut-over of a running Stage 1 station (Podman user-session containers + native Rust Recorder + workspace in the login user's home directory) to Stage 2 (native systemd system units under `silvasonic.target`, system Caddy, `/var/lib/silvasonic`, and system user `silvasonic`), and provides the matching `rollback` path back to Stage 1. It uses the Python 3.11+ standard library only, prints one redacted JSON object on stdout per run, and delegates every release installation and host-file action to the sibling `deploy/native/install.py`.

### What the Tool Does and Does Not Do

**What it does:**

- Runs read-only preflight checks (`check`) covering the Stage 1 `current` release and `station.env`, the Stage 2 tarball manifest, Caddy >= 2.6.2 and port conflicts, same-filesystem target path (`/var/lib/silvasonic`), free disk space (`>= 2 × DB size + 1 GiB`, plus space for any missing manifest models to download and install), `.env` secrets (`SILVASONIC_GATEWAY_PASSWORD_HASH`, `SILVASONIC_ENCRYPTION_KEY`) and existing credential consistency, local model hash verification (reporting any missing assets and their total size as a warning rather than failing, so `forward` fetches them safely before stopping Recorders), read-only SQLite `PRAGMA user_version` via `runuser`, active Recorder health, system user / `audio` group presence, Stage 1 Podman images (`stage1_images`, derived from running containers, `compose.yml`, or the local image store), leftovers, and `rclone` availability.
- Note on `rclone`: when `rclone` is not found on `PATH`, `check` and `forward` emit a non-fatal warning. On a station with Cloud-Sync turned off, that warning is expected and safe to ignore; install `rclone` only if Cloud-Sync uploads are enabled.
- Runs a dedicated pre-stop model fetch step (`fetch_models`, Step 2 — before stopping the Stage 1 container stack or Recorders) that downloads and SHA-256-verifies any missing manifest assets into the local cache directory (`--models-cache`, or `/etc/silvasonic/stage2-migration/models-cache` by default, which is cleaned up automatically once Step 14 `verify_stage2` succeeds), resumable via HTTP `Range` requests. A failed or interrupted fetch exits `1` with the full Stage 1 stack still running and recording and nothing to roll back.
- Disables and stops the login user's container stack (Step 3: `systemctl --user disable --now silvasonic.service` and `podman stop` on any remaining running `silvasonic-*` containers, strictly via `runuser`). Disabling `silvasonic.service` runs its `ExecStop=/usr/bin/just stop`, which removes the Stage 1 containers while leaving the local Podman images intact.
- Takes a `VACUUM INTO` snapshot of `silvasonic.db` as the database owner beside (not inside) the Stage 1 data directory while Recorders continue capturing audio (Step 4).
- Moves Stage 1 prototype leftovers (`/etc/systemd/journald.conf.d/60-silvasonic-persistent.conf` and `/etc/systemd/system/silvasonic-network-helper.service.d/10-prototype.conf`) into its state directory `/etc/silvasonic/stage2-migration/` (`0700 root:root`).
- Creates the `silvasonic` system user and group when absent (or leaves an existing station user untouched; Step 9 skips ownership changes only when the existing station user already owns the Stage 1 data directory).
- Writes `/etc/silvasonic/credentials/encryption-key` (`0600 root:root`), `/etc/silvasonic/gateway.env` (`0600 root:root`), and — only when `SILVASONIC_FLEET_URL` is configured in `.env` — `/etc/silvasonic/fleet.env` (`0640 root:<station-group>`) and `/etc/silvasonic/credentials/fleet-token` (`0600 root:root`) before invoking `install.py`.
- Stops active Recorders (Step 8), atomically renames the Stage 1 workspace to `/var/lib/silvasonic` (preserving any existing `network-helper/` directory as `0700 root:root`), updates ownership without following symlinks, writes `/etc/silvasonic/station.env` via `install.py init-env` plus allowlisted non-secret keys (`SILVASONIC_API_WRITES_ENABLED`, `SILVASONIC_ARCHIVE_BUDGET_*`), installs the Stage 2 tarball offline (`install.py install --no-start-target --containers-stopped --offline-models --models-cache <cache>` — failing rather than downloading if anything is missing), restarts and verifies Recorders on the new release while measuring `recording_gap_s`, then runs a second `install.py install --containers-stopped --offline-models` to enable `silvasonic.target` and restart `silvasonic-database-migrate.service`, `silvasonic.target`, and `caddy.service` (while `migrate_station.py` itself enables `caddy.service` if it was not enabled before, and reenables/restarts `silvasonic-network-helper.service` if it was enabled before).
- Verifies `silvasonic.target`, `caddy.service`, `GET http://127.0.0.1:8000/api/v1/health` (`200`), the Controller's first reconcile cycle and pre-existing `config/recorder/<id>.json` files, active Recorders still reporting `recording`, and a cleared installer pending marker. Once `verify_stage2` succeeds, if systemd user lingering was enabled for the old Stage 1 container user and `systemctl --user list-unit-files --state=enabled` reports no other enabled user unit for that user, `forward` switches lingering off (`loginctl disable-linger`); on live `rollback`, lingering is re-enabled (`loginctl enable-linger`) and `migrate_station.py` waits for the user manager bus before inspecting Stage 1 Podman images (reverting lingering back off if preflight refuses). *(Note on `RemoveIPC=yes`: system users with UID `< 1000` are exempt from `systemd-logind`'s default `RemoveIPC=yes`, whereas a migrated station that reuses a regular-UID login user `>= 1000` as `--station-user` will have System V / POSIX IPC objects for that UID cleaned up when the last login session exits without lingering; current Stage 2 services use no System V / POSIX IPC, and any future service that does should isolate IPC or keep lingering on.)*
- Persists progress atomically to `/etc/silvasonic/stage2-migration/state.json` (`0600 root:root`, zero secrets, including `stage1_images`) so an interrupted `forward` resumes without repeating completed steps, ignores `SIGHUP` while `forward` runs, and rolls back automatically if steps 8–12 (while no Recorder runs) fail or receive `SIGINT`/`SIGTERM`.

**What it does not do:**

- Never reboots the host and never modifies the kernel command line, boot order, or network configuration.
- Never removes Podman images, named Podman volumes, or the Stage 1 repository checkout (note: disabling the user unit `silvasonic.service` runs `ExecStop=/usr/bin/just stop`, which removes the Stage 1 containers; see *What Stays on the Host* below).
- Never downloads model files while Recorders are stopped (`install.py` is always invoked with `--offline-models`).
- Never deletes any recorded audio, database file, database row, or system user/group; superseded host files are moved into `/etc/silvasonic/stage2-migration/` rather than deleted.
- Never writes secrets to stdout, stderr, `state.json`, or any child process argument list.

### Gateway Address After the Move

After `forward` completes, the Station Gateway moves from the Stage 1 container port (typically `:8080`, which no longer answers) to system `caddy.service` on **`:80` by default** (plain HTTP, using the same Basic authentication login as before). Pass `--gateway-address :<port>` only if you explicitly want Caddy on another port (written to `/etc/silvasonic/gateway.env` as `SILVASONIC_GATEWAY_ADDRESS`); Stage 1's `SILVASONIC_GATEWAY_HTTP_PORT` is **not** carried over automatically.

### Pre-Filling the Model Cache from Files on the Operator's Machine

`forward` fetches any missing manifest model assets before stopping Recorders, so a slow station link never extends the recording gap. To avoid waiting on a slow station uplink altogether, pre-fill a `0700` root-owned cache directory on the station (e.g. `/root/silvasonic-models`) from files already on the operator's workstation:

1. Read `manifest.json` from the verified Stage 2 tarball to obtain each model entry's `path`, `sha256`, and (for archive-backed assets) `archive_url` filename and `archive_sha256`.
2. Match existing local files on the workstation strictly by **SHA-256** — entries **without** `archive_url` (direct `.onnx` / `.csv` / `.txt` files) by `sha256`, and entries **with** `archive_url` by their `.zip` / `.whl` archive's `archive_sha256` (never an already-extracted member file, because offline `install.py` extracts archive-backed entries from the verified archive). Copy them to the station into `/root/silvasonic-models` (under their manifest `path` or basename for direct entries, and under their archive filename for archive-backed entries), and verify every SHA-256 on the station before running `check`.
3. Pass `--models-cache /root/silvasonic-models` to `check` and `forward`. Any remaining asset not present locally is reported with its size by `check` and fetched by `forward` in Step 2 (writing downloaded assets and temporary `.part` files into the given `--models-cache` directory) while the full Stage 1 stack continues running and recording. `migrate_station.py` does not delete an operator-supplied `--models-cache` directory on completion, and the operator may delete it safely once `forward` exits `0` (all models are then staged in `/var/lib/silvasonic/models/`, and `rollback` does not use Stage 2 models).

### Operator Command Sequence (AS-IS)

Stage `install.py`, `migrate_station.py`, `recorder_check.py` (the `OPERATOR_STAGED_FILES` list in `deploy/native/install.py`), and the verified Stage 2 tarball in a `0700` root-owned directory (e.g. `/root/silvasonic-release/`) first, then run as `root`.

A station has **no `tmux` installed by default**. Over SSH, launch `forward` in a disconnect-safe session using either `systemd-run --wait --collect` or `setsid -f nohup` with stdout and stderr redirected to files in the root-owned staging directory, and **record the exit code** in a sibling file so neither the JSON result nor the exit code is lost if SSH drops (`forward` also ignores `SIGHUP`, and `--install-timeout` raises the default `900` s cap on each `install.py` child call):

```bash
# 1. Read-only preflight check (zero bytes modified; warns on missing models + total size)
sudo python3 -I /root/silvasonic-release/migrate_station.py \
  --old-repo /home/station/silvasonic \
  check \
  --tarball /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
  --models-cache /root/silvasonic-models

# 2. Optional dry-run preview of forward (zero bytes modified; shows the pre-stop fetch step)
sudo python3 -I /root/silvasonic-release/migrate_station.py \
  --old-repo /home/station/silvasonic \
  forward --dry-run \
  --tarball /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
  --models-cache /root/silvasonic-models

# 3a. Execute the cut-over disconnect-safely via systemd-run (keeps JSON output and exit code)
sudo systemd-run --wait --collect --unit silvasonic-stage2-cutover -- \
  /bin/sh -c 'python3 -I /root/silvasonic-release/migrate_station.py \
    --old-repo /home/station/silvasonic \
    forward \
    --tarball /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
    --models-cache /root/silvasonic-models \
    > /root/silvasonic-release/forward.json 2> /root/silvasonic-release/forward.err; \
    rc=$?; printf "%d\n" "$rc" > /root/silvasonic-release/forward.exit; exit "$rc"'

# 3b. Alternative without systemd-run: detached setsid + nohup saving stdout, stderr, and exit code
sudo setsid -f nohup /bin/sh -c 'python3 -I /root/silvasonic-release/migrate_station.py \
  --old-repo /home/station/silvasonic \
  forward \
  --tarball /root/silvasonic-release/silvasonic-<version>+<sha>-linux-arm64.tar.zst \
  --models-cache /root/silvasonic-models \
  > /root/silvasonic-release/forward.json 2> /root/silvasonic-release/forward.err; \
  printf "%d\n" "$?" > /root/silvasonic-release/forward.exit' < /dev/null > /dev/null 2>&1

# 4. Roll back to Stage 1 from state.json if needed (safe to run twice)
sudo python3 -I /root/silvasonic-release/migrate_station.py rollback
```

### Exit Codes

| Exit Code | Meaning |
| --- | --- |
| `0` | Success (including `check` when already migrated, or repeated `rollback`). |
| `1` | A step failed and nothing was rolled back (Step 2 `fetch_models` while the full Stage 1 stack is still running and recording, steps 3–7 while Stage 1 Recorders still run, steps 13–14 while Stage 2 Recorders run, steps 8–12 with `--no-auto-rollback`, or an unhandled exception at the JSON boundary). |
| `2` | CLI usage error (printed as JSON on stdout). |
| `3` | Precondition or refusal check failed; this run made no new changes (`check` or fresh `forward` Step 1 failure leaves the host unchanged; on a refused `forward` resume — e.g. mismatched `--tarball`, changed `--station-user` or post-Step-7 `--gateway-address`, or after an incomplete exit-`6` rollback — earlier steps remain on disk and `"recording"` reports the live Recorder state; `rollback` refuses before stopping Recorders on missing `state.json`, closed fallback window, conflicting data directories, missing/invalid required database snapshot, missing/mismatched Stage 1 `.env` key, missing Stage 1 checkout/`.env`, or any missing required Stage 1 Podman image recorded in `state.json`). |
| `5` | `forward` failed during steps 8–12 (while no Recorder was running) and rolled back automatically to Stage 1 with Recorders recording again. |
| `6` | `forward` failed during steps 8–12 and automatic rollback failed too. `"recording"` reports the live Recorder state (`false` with a plain `CRITICAL` line on stderr when the station is not recording, or `true` with a plain `WARNING` line on stderr when Recorders are still or again recording while another rollback step failed). Fix the underlying cause and run `rollback` first to recover Stage 1 (`forward` refuses with exit `3` until `rollback` completes). |

### What Stays on the Host and How Long the Way Back Stays Open

To keep `rollback` self-contained and non-destructive (per [ADR-0042 §2.8](../../docs/adr/0042-native-units-rust-first.md)), the following **stay** on the host after a successful `forward`:

- The **Stage 1 Podman images** in the container user's local image store (recorded in `state.json` under `stage1_images`) and the named Podman volumes (`redis-data`, `caddy_data`, `caddy_config`).
- The **old Stage 1 repository checkout** (`--old-repo`, including `justfile`, `compose.yml`, and `scripts/`) and its **`.env`**.
- The **disabled user unit file** (`~/.config/systemd/user/silvasonic.service`).
- The **pre-migration SQLite snapshot** (`silvasonic-stage1-snapshot-<YYYYMMDDTHHMMSSZ>.db`) beside the former workspace path.
- The **migration state directory** (`/etc/silvasonic/stage2-migration/`, containing `state.json`, moved leftovers, pre-Step-11 Recorder drop-in backups, and Stage 1 `station.env`; the temporary default `models-cache/` subdirectory is removed automatically once `verify_stage2` succeeds so ~800 MB of downloaded models do not remain on the root filesystem).

What **does not stay**:

- The **Stage 1 containers** (`podman ps -a` is empty after `forward`) and the `silvasonic-net` bridge network. Disabling `~/.config/systemd/user/silvasonic.service` runs its `ExecStop=/usr/bin/just stop`, which removes managed Tier 2 containers (`podman rm -f`) and runs `podman-compose down`. On `rollback`, `migrate_station.py` first verifies (before stopping anything on Stage 2) that the old checkout, its `.env`, and every Podman image recorded in `stage1_images` are still present, refusing with exit `3` if any is missing; when all are present, `systemctl --user enable --now silvasonic.service` runs `ExecStart=/usr/bin/just start` (`podman-compose up -d`) and recreates the containers from those local images.

**Fallback window:** `rollback` remains open **only until the next Stage 2 release is installed** via `install.py install` (and only while the Stage 1 Podman images, old checkout, `.env`, and required snapshot remain intact). Once a later Stage 2 release moves `/opt/silvasonic/previous` away from the recorded Stage 1 release id, `migrate_station.py rollback` refuses with exit code `3` and changes nothing. Recordings captured while Stage 2 ran are always kept on disk during a rollback; if the database schema version rose under Stage 2, the Stage 2 `silvasonic.db` (together with `-wal` and `-shm`) is moved aside under a dated name (`silvasonic.db.stage2-set-aside-<stamp>`) in the same `database/` directory and replaced by a copy of the pre-migration snapshot while keeping the snapshot file itself. Because the snapshot predates Stage 2, the restored Stage 1 database does **not** contain database rows or index entries for recordings captured while Stage 2 ran — the audio files stay on disk and their Stage 2 database rows remain preserved inside the set-aside Stage 2 database file.

### Boot, Reboot, and Power-Cut Behaviour on a Physical Station (AS-IS)

Verified on a physical Raspberry Pi 5 Stage 2 station across both a controlled reboot and a hard power cut: both times every service, Caddy, the Recorder, and the Wi-Fi watchdog timer came back on their own with zero manual intervention and `accept_station.py` passed 9 of 9.

- **Services are `disabled` individually and start via `silvasonic.target` (by design):** `systemctl is-enabled` reports `disabled` for each of the six Stage 2 service units (`silvasonic-controller`, `silvasonic-processor`, `silvasonic-api`, `silvasonic-birdnet`, `silvasonic-bats`, `silvasonic-fleet-agent`). They are pulled in at boot through the enabled `silvasonic.target` (`Wants=`) rather than individually under `multi-user.target`; `caddy.service` and `silvasonic-wifi-watchdog.timer` are enabled directly, and `silvasonic-network-helper.service` stays inactive unless opted in.
- **udev starts the Recorder before clock synchronisation:** `silvasonic-recorder@.service` (`static`) is started by `/etc/udev/rules.d/90-silvasonic-recorder.rules` as soon as the USB sound card appears and records before `systemd-timesyncd` reaches NTP. Segments written before synchronisation are marked `clock_synced: false` with the `_unsynced` filename suffix and indexed normally; once NTP syncs, the Recorder logs `clock.reanchored` and subsequent segments carry `clock_synced: true` without the suffix.
- **In-flight segment on a hard power cut:** a controlled reboot rescues the segment currently being recorded as a short segment; a hard power cut loses the single in-flight segment (its empty `.part.flac` is removed on the next start), while completed segments and the SQLite database remain intact.
- **Pi without an RTC battery:** on a Raspberry Pi 5 without an RTC backup battery, the clock boots at the last timestamp saved by `systemd-timesyncd` until NTP synchronises. Segments captured during that pre-NTP window keep their pre-sync timestamps (flagged `_unsynced` / `clock_synced: false`) in the database even after `clock.reanchored`.
