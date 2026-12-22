# Data Architecture & Filesystem Governance

> **Status:** Normative (Mandatory) · **Implemented:** Partial (since v0.1.0) — Two-Worlds separation and init script are AS-IS; full access control matrix is TO-BE
> **Scope:** System-wide (Host & Container)
> **OS Target:** Fedora Linux (SELinux Enforcing) with Rootless Podman

This document defines the strict governance rules for file storage, container access control, and directory structures within the Silvasonic ecosystem.

## 1. The "Two-Worlds" Architecture Principle

> See **[ADR-0005](../adr/0005-two-worlds-separation.md)** for the architectural decision behind this principle.

The system makes a strict distinction between immutable code (Repository) and mutable state (Workspace). These two worlds must never mix.

### World A: The Repository (Immutable Code)
*   **Path:** the repository checkout root (e.g., `/mnt/data/dev/apps/silvasonic`)
*   **Content:** Source code, scripts, configuration templates, Ansible playbooks.
*   **Access Rule:**
    *   Containers have **Read-Only** access.
    *   *Exception:* In "Development Mode" (Live-Reload), containers may temporarily have write access to source files.
    *   **Strict Prohibition:** Production data (WAVs, DB files) must NEVER be stored here.

### World B: The Workspace (Mutable State)
*   **Path:** `SILVASONIC_WORKSPACE_PATH` (Default: `/mnt/data/dev_workspaces/silvasonic`)
*   **Content:** Audio recordings, configuration files, service-specific data.
*   **Access Rule:**
    *   This is the **only** location where containers are permitted to persist data.
    *   Deleting this directory is equivalent to a "Factory Reset".

### The Runtime Directory (Volatile State)
*   **Path:** `SILVASONIC_RUNTIME_PATH` (Default: `/run/silvasonic`, matching `deploy/native/tmpfiles/silvasonic.conf`; on developer hosts where `/run/silvasonic` cannot be created and `SILVASONIC_RUNTIME_PATH` is unset, `scripts/compose.py` falls back quietly to `$XDG_RUNTIME_DIR/silvasonic`, a tmpfs); `/run/silvasonic` inside a container.
*   **Content:** One subdirectory per service instance with its `status.json` (ADR-0041 §5). Nothing in it reaches the storage medium or survives a reboot.
*   **Not a condition for a start:** Podman refuses a mount whose source is missing, so when the configured directory cannot be made, `scripts/compose.py` falls back quietly to `$XDG_RUNTIME_DIR/silvasonic` (for an unset default) and loudly to `silvasonic-runtime-<uid>` in the temporary directory and then to the checkout's `.tmp/runtime`. A missing runtime directory costs the status files their place in memory, not the start of the Controller or a Recorder, unless no candidate can be made at all (no runtime directory, an unusable temporary directory and a full checkout disk): the configured path is then exported anyway and Podman refuses the Tier 1 mounts as before. The native Recorder runs outside Podman and writes directly to `/run/silvasonic/<instance_id>/status.json` on a best-effort basis; the station's user unit (`deploy/prototype/station.yml`) starts the container stack with `just start`, which goes through `scripts/compose.py` at every boot.
*   **Access Rule:** On a station, `systemd-tmpfiles` creates `/run/silvasonic` (`0755`); `scripts/compose.py` creates the Tier 1 subdirectories (preserving `0755` on `/run/silvasonic`) before every compose command, and the Controller creates the Tier 2 worker subdirectories. A container service mounts only its own subdirectory read-write; the Controller mounts the whole directory read-write, the API reads it whole. It never holds data that must be kept.

---

## 2. Domain-Driven Workspace Structure

The Workspace directory must be strictly organized by service. There is no "common dumping ground". Each service owns a dedicated directory.

### Directory Standards
The root of the Workspace must contain only folders matching the service names defined in `compose.yml`. The `init.py` script creates only these top-level service directories. All internal structure within a service directory is created **dynamically at runtime** by the respective service or the Controller.

*   **`controller/`**:
    *   Orchestration state and configuration.
    *   Internal structure is created by the Controller at startup.

*   **`recorder/`**:
    *   Internal structure is created **dynamically by the Controller** when a new microphone is registered.
    *   Creates a subdirectory per microphone: `recorder/{MIC_NAME}/`
    *   Must contain `.buffer/raw` inside the mic folder.
    *   Must contain `.buffer/processed` inside the mic folder.
    *   Must contain `data/raw` inside the mic folder.
    *   Must contain `data/processed` inside the mic folder.

*   **`birdnet/`**:
    *   Owned by the BirdNET analysis worker (Tier 2).
    *   Contains `clips/` — short audio excerpts of detections, extracted from processed recordings.
    *   Contains `wiki/img/` — cached Wikipedia species images (960 px raster: JPEG, PNG, GIF or WebP), downloaded by the `wiki_enricher` module (`silvasonic.core.enrichment`). The Bats worker keeps the pictures of its species the same way in `bats/wiki/img/`.
    *   Naming convention for clips: `{recording_id}_{start_ms}_{end_ms}_{label}.wav`
    *   Internal structure is created by the BirdNET service at startup.
    *   The Web-Interface (v0.9.0) mounts `birdnet/wiki/` as `:ro` for media serving (Consumer Principle, ADR-0009).

> **NOTE:** `database/` holds the station database (one SQLite file plus its `-wal` and `-shm` files, ADR-0037). Every service with DB access mounts the directory read-write; SQLite needs the directory, not only the file. Copy it only with `sqlite3 silvasonic.db ".backup …"` or `VACUUM INTO`, never with `cp` while services run.

### Logging Policy
*   Services must output structured JSON logs to `stdout`.
*   The container runtime (Podman) is responsible for capturing, rotating, and persisting logs.
*   There are **no** file-based log directories in the Workspace.

---

## 3. Access Control & Zero Trust (Shared Access)

Containers are not granted blanket access to the entire Workspace. The Controller, as the system orchestrator, has elevated privileges, while other services operate under strict scoping.

### The Controller Authority (System Orchestrator)
*   The **Controller** service is the "Boss" of the system.
*   It is explicitly granted **Read-Write** access to all service workspace directories (e.g., `recorder/`) to manage configuration, create directory structures (e.g., `{MIC_NAME}` folders), and orchestrate lifecycles.

### Service Scoping (The Worker Principle)
*   Worker services (like `recorder`) are scoped to their specific domain.
*   They have **Read-Write** access **only** to their own root folder.
*   *Example:* The `recorder` container writes its data into `/recorder/{MIC_NAME}/`, but the directory structure is provisioned by the Controller.

### The Consumer Principle (Read)
*   If a service needs data from another, that folder must be mounted **Read-Only**.
*   **Strict Rule:** A downstream service must **never** delete or modify original raw data.

---

## 4. OS-Compliance & Podman Configuration

As the host is Fedora with SELinux, all container definitions must adhere to the following technical requirements:

### Mount Strategy
*   **Host Bind Mounts** are mandatory for all User Data (Recordings, Configs).
*   Each service mounts its entire Workspace subdirectory as a single volume (e.g., `workspace/recorder:/app/workspace:z`).
*   **Named Volumes:** Are not used for application state; the database is a file in the workspace (ADR-0037).

### SELinux Labeling
*   All Bind Mounts in the Workspace must be suffixed with `:z` (lowercase).
*   This marks content as "Shared Content", readable by multiple containers (Writer and Reader) and the host.
*   **Prohibited:** The use of `:Z` (Private Content) is forbidden for shared data folders (like `data`) as it blocks access for other containers.

---

## 5. Lifecycle & Initialization

The filesystem state must not be left to chance ("container runtime creating folders as root").

### Init Process
*   An initialization script (`scripts/setup.py`) must run before containers start.
*   This script creates the **service root directories** only (`controller/`, `recorder/`).
*   Internal directory structures within each service are created dynamically by the Controller or the respective service at runtime.
*   It must ensure all folders are owned by the host user and have `755` (`rwxr-xr-x`) permissions.

### Clean-Up / Reset
*   A "Factory Reset" is defined as the deletion of all content within the Workspace path.
*   The folder structure should be immediately reconstructible by re-running the Init Script.