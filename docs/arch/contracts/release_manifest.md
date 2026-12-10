# Contract: `release-manifest`

> **Status:** Normative (**TO-BE**, Stage 1–2) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.release.ReleaseManifest`
> **JSON Schema:** [`contracts/release-manifest/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/release-manifest/schema.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-4, D-8, D-9), [ADR-0044](../../adr/0044-rollout-and-updates.md)

## 1. Purpose

**AS-IS:** Station deployments push Git refs over SSH, build or pull multiple OCI container images per service, and run `just setup` on the station to install a development virtualenv.

**TO-BE:** CI builds one immutable, checksummed release bundle per tested commit and target architecture (`aarch64` in Debian 13, `x86_64`). Each release carries `/opt/silvasonic/releases/<version>/release-manifest.json`, describing exact commit provenance, every shipped file's SHA-256 digest, pinned ML model assets, the minimum database schema version, and the supported contract versions.

## 2. File Location & Verification Flow (TO-BE)

*   **Location:** `<release_root>/release-manifest.json` inside `/opt/silvasonic/releases/<version>/`.
*   **Install verification:**
    1. The station installer parses and validates `release-manifest.json` against the `release-manifest` schema.
    2. It checks `target_arch` against the host architecture (`uname -m`) and verifies every entry in `artifacts` exists at its relative path (no absolute paths, no `..` traversal), matches `size_bytes`, and matches `sha256`.
    3. For each entry in `models`, if `<data_root>/models/<path>` is missing or fails checksum verification, the installer fetches `source_url` over HTTPS and verifies `size_bytes` and `sha256` before renaming into place.
    4. It records the previous `/opt/silvasonic/current` target and pre-migration SQLite `PRAGMA user_version`, then invokes the **new** release's migration strictly as `User=silvasonic` via a systemd oneshot unit (`User=silvasonic`, `Group=silvasonic`, `EnvironmentFile=/etc/silvasonic/station.env`, passing `--database "${SILVASONIC_DATA_ROOT}/database/silvasonic.db"` explicitly to `/opt/silvasonic/releases/<version>/venv/bin/python -m silvasonic.core.database.migrate`). That step writes a dated `VACUUM INTO` backup beside `silvasonic.db` (owned by `silvasonic:silvasonic`) before applying pending SQL migrations so the database satisfies `min_schema_version` ([ADR-0039](../../adr/0039-schema-migrations.md)); a non-zero exit aborts with the previous release untouched.
    5. It switches `/opt/silvasonic/current` atomically, refreshes shipped systemd/udev/tmpfiles/journald drop-in files, runs `systemctl daemon-reload` and `systemd-tmpfiles --create`, restarts `silvasonic-database-migrate.service` and `silvasonic.target` (propagating via `PartOf=silvasonic.target` to running Tier 1 daemons), explicitly restarts active `silvasonic-recorder@*.service` instances plus active analysis workers (`silvasonic-birdnet.service`, `silvasonic-bats.service`), and reloads/restarts `caddy.service` when web or Caddyfile artifacts changed.
    6. It runs a strictly local automated acceptance check; on failure, it flips `/opt/silvasonic/current` back to the previous release, refreshes unit and Gateway files + `systemctl daemon-reload`, and — if `PRAGMA user_version` increased — stops all database-client units (`silvasonic.target`, `silvasonic-birdnet.service`, `silvasonic-bats.service`), **sets the current `silvasonic.db`, `-wal`, and `-shm` files aside under a dated name (never deletes them)**, and copies the dated pre-migration `VACUUM INTO` backup into place preserving `silvasonic:silvasonic` ownership and mode (`0644`); finally it restarts `silvasonic-database-migrate.service`, `silvasonic.target`, active `silvasonic-recorder@*.service` instances, enabled workers, and reloads/restarts `caddy.service` whenever Gateway or web files changed.

## 3. Semantics of Key Fields

*   **`version`**: Semantic Version string of the release (e.g., `"0.13.0"`, `"0.13.0-rc.1"`).
*   **`commit`**: Exact 40-character lowercase Git commit SHA tested by CI.
*   **`built_at`**: UTC RFC 3339 build timestamp.
*   **`target_arch`** (`"aarch64"` | `"x86_64"`) and **`target_os`** (default `"debian-13"`): Prevents installing binaries built against an incompatible CPU or glibc baseline.
*   **`min_schema_version`** (`integer >= 1`): Minimum SQLite `PRAGMA user_version` required by services in this release.
*   **`contracts`**: Non-empty map of `<contract-name> -> <semver>` (e.g., `{"recorder-config": "1.0.0", ...}`) recording the exact contract versions supported by this release.
*   **`artifacts`**: Non-empty list of shipped files (`path`, `kind`, `size_bytes`, `sha256`, optional `executable`). Paths are strictly relative POSIX paths without `.` or `..` segments.
*   **`models`** (optional, default `[]`): Pinned external ML assets (`id`, `path` relative to `<data_root>/models/`, HTTPS `source_url`, `size_bytes`, `sha256`, SPDX `license` per [ADR-0046](../../adr/0046-permissive-analysis-models.md)).

## 4. Compatibility

Within major version `1`, new manifest-level metadata fields are optional with defaults; older installers ignore unknown top-level keys. Individual `ReleaseArtifact` and `ModelAsset` entries forbid unknown keys so malformed checksum tables fail validation before installation proceeds.
