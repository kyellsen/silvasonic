# Contract: `release-manifest`

> **Status:** Normative (**TO-BE**, Stage 1–2) · **Version:** `1.1.0`
> **Source Model:** `silvasonic.core.schemas.release.ReleaseManifest`
> **JSON Schema:** [`contracts/release-manifest/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/release-manifest/schema.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-4, D-8, D-9, B-1, B-2, B-5a, B-8), [ADR-0044](../../adr/0044-rollout-and-updates.md)

## 1. Purpose

**AS-IS:** Station deployments push Git refs over SSH, build or pull multiple OCI container images per service, and run `just setup` on the station to install a development virtualenv.

**TO-BE:** CI builds one immutable, checksummed release tarball per tested commit and target architecture (`aarch64` in Debian 13 userland, `x86_64`). Each release unpacks into `/opt/silvasonic/releases/<version>+<sha>/` and carries **`manifest.json`** at the release root (B-8), describing exact commit provenance, every shipped file's SHA-256 digest (including the CI-built target Python venv in Stage 2 — stations never run `uv sync` or `pip`), optional pinned ML model assets, optional minimum database schema version, and supported contract versions.

## 2. File Location & Verification Flow (TO-BE, B-1, B-8)

*   **Release directory:** `/opt/silvasonic/releases/<version>+<sha>/` (B-8).
*   **Manifest path:** `/opt/silvasonic/releases/<version>+<sha>/manifest.json` (B-8).
*   **Install & rollback flow:**
    1.  The station installer parses and validates `manifest.json` against `release-manifest` (refusing `contract_version > 1` while ignoring unknown fields within major version `1`, B-2).
    2.  **FLAC pre-flight guard (B-1):** If installing a native Recorder onto a station whose other services (Indexer, Janitor, Station API media route, analysis workers) do not yet understand `.flac`, the installer aborts before changing anything.
    3.  It checks `target_arch` against the host architecture (`uname -m`), verifies every entry in `artifacts` exists at its relative path (no absolute paths, no `.` / `..` traversal), matches `size_bytes`, and matches `sha256`, and invokes `--version` on shipped binaries (in particular `bin/silvasonic-recorder`) — **refusing any binary that names another release** (anything other than the canonical release identifier `<manifest.version>+<manifest.commit[:8]>` compiled in from `SILVASONIC_RELEASE_VERSION`, including `-dev` builds, B-5a).
    4.  For each entry in `models`, if `<data_root>/models/<path>` is missing or fails checksum verification, the installer checks `archive_url`: when `archive_url` is absent or `null`, it fetches `source_url` directly over HTTPS; when `archive_url` is set, it fetches the `.zip`/`.whl` archive (where `source_url` holds the same HTTPS URL), verifies `archive_sha256` when present, and extracts the exact `archive_member` relative POSIX path. In both modes it verifies `size_bytes` (when present) and `sha256` on a temporary file before renaming atomically into place.
    5.  When `min_schema_version` is set (Stage 2+), it records the previous `/opt/silvasonic/current` target and pre-migration SQLite `PRAGMA user_version`, then invokes the **new** release's migration **strictly as `User=silvasonic`** via a systemd oneshot unit (`User=silvasonic`, `Group=silvasonic`, `EnvironmentFile=/etc/silvasonic/station.env`, passing `--database "${SILVASONIC_DATA_ROOT}/database/silvasonic.db"` explicitly to `/opt/silvasonic/releases/<version>+<sha>/venv/bin/python -m silvasonic.core.database.migrate`). That step writes a dated `VACUUM INTO` backup beside `silvasonic.db` (owned `silvasonic:silvasonic`) before applying pending SQL migrations ([ADR-0039](../../adr/0039-schema-migrations.md)); a non-zero exit aborts with the previous release untouched.
    6.  It switches `/opt/silvasonic/current` atomically and calls the **one shared host-file apply function** (used identically by `install` and `rollback`, B-8): install the release's host files (systemd units, udev rule, tmpfiles entry, journald/Caddy/worker-RAM drop-ins) from `current`, then reload systemd (`systemctl daemon-reload`), udev (`udevadm control --reload-rules`), and `systemd-tmpfiles --create`.
    7.  It restarts `silvasonic-database-migrate.service`, `silvasonic.target`, active workers, reloads/restarts `caddy.service` when Gateway or web files changed, and restarts active `silvasonic-recorder@*.service` instances **one at a time**, verifying each before moving to the next (status fresh, `status.version` equals the canonical release identifier `<manifest.version>+<manifest.commit[:8]>` matching `SILVASONIC_RELEASE_VERSION`, and main process runs from the new release directory — never two microphones down at once, B-5a, B-8).
    8.  It runs a strictly local automated acceptance check proving the **new binary** (not merely that a unit is active); on failure, it flips `/opt/silvasonic/current` back to the previous release, invokes the same shared host-file apply function, restores the pre-migration database backup non-destructively when `PRAGMA user_version` increased (setting current `silvasonic.db`, `-wal`, `-shm` aside under a dated name and copying the dated backup into place preserving `silvasonic:silvasonic` owner and `0644` mode), restarts units, reloads `caddy.service` when its files changed, and restarts active Recorders one at a time.

## 3. Semantics of Key Fields (B-2, B-8)

*   **`contract_version`** (optional integer `>= 1`, default `1`): Contract major version (absent means `1`).
*   **`version`**: Semantic Version 2.0.0 string of the release with **`+build` metadata forbidden** by schema (`RELEASE_VERSION_PATTERN`, e.g., `"0.13.0"`, `"0.13.0-rc.1"` — values carrying `+...` are rejected by both JSON Schema and Pydantic). Combined with the first 8 hex characters of `commit`, it defines the canonical **release identifier** `<manifest.version>+<manifest.commit[:8]>` (e.g., `"0.13.0+01234567"`, `"0.13.0-rc.1+abcdef01"`), used identically for the release directory `/opt/silvasonic/releases/<version>+<sha>/`, the `SILVASONIC_RELEASE_VERSION` build-time variable, binary `--version`, and `status.json` `version` (B-5a, B-8).
*   **`commit`**: Exact 40-character lowercase Git commit SHA tested by CI.
*   **`built_at`**: UTC RFC 3339 build timestamp.
*   **`target_arch`** (`"aarch64"` | `"x86_64"`) and **`target_os`** (default `"debian-13"`): Prevents installing binaries or pre-built venvs compiled against an incompatible CPU or userland baseline.
*   **`min_schema_version`** (optional integer `>= 1`, B-8): Minimum SQLite `PRAGMA user_version` required by services in this release; omitted or `null` for releases that ship no database-accessing services (such as Stage 1's Recorder-only release).
*   **`contracts`**: Non-empty map of `<contract-name> -> <semver>` recording the exact contract versions supported by this release.
*   **`artifacts`**: Non-empty list of shipped files (`path`, `kind`, `size_bytes`, `sha256`, optional `executable`). `kind` values: `binary`, `python_env`, `web_bundle`, `systemd_unit`, `udev_rule`, `tmpfiles_conf`, `migration`, `config`, `contract`, `other` (no `polkit_rule`, B-8). Paths are strictly relative POSIX paths without `.` or `..` traversal.
*   **`models`** (optional, default `[]`): Pinned external ML assets (`id`, `path` relative to `<data_root>/models/`, required HTTPS `source_url`, optional `size_bytes` when byte size is pinned, required `sha256`, SPDX `license` per [ADR-0046](../../adr/0046-permissive-analysis-models.md), and optional archive extraction fields `archive_url`, `archive_sha256`, and `archive_member` — an exact relative POSIX path inside a `.zip`/`.whl` archive without `.` or `..` traversal; `archive_url` and `archive_member` must be set together, and `archive_sha256` requires both; for archive-extracted assets `source_url` equals `archive_url`, and consumers select direct vs archive extraction strictly by `archive_url is None`).

## 4. Compatibility (B-2)

Within major version `1`, readers in both Python and Rust ignore unknown fields at every level (`ReleaseManifest`, `ReleaseArtifact`, and `ModelAsset`) and refuse only `contract_version > 1`. Both languages validate `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`.
