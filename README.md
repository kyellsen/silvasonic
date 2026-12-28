# Silvasonic

**Autonomous Bioacoustic Recording Station for Raspberry Pi 5**

> **Status:** v0.9.7 — Stations from Blank Media ✅

---

## What is Silvasonic?

**AS-IS:** Silvasonic is a professional-grade, containerized recording system designed for long-term bioacoustic monitoring in the field. 

**TO-BE:** The goal for **v1.0.0** is to transform a Raspberry Pi 5 into a resilient recording station capable of capturing the entire soundscape — from avian vocalizations to ultrasonic bat calls.

**AS-IS:** **Target Audience:** Researchers, conservationists, and bioacoustic enthusiasts requiring robust, unsupervised data collection.

For the long-term vision and design philosophy see **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)**. For the milestone roadmap see **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)**.

---

## Quick Start

### Prerequisites

- Linux (Fedora, Debian, Ubuntu, Aurora DX, Raspberry Pi OS)
- **Python 3.14** (required, `>=3.14, <3.15`; why not 3.15: [ADR-0043](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0043-python-3-14.md))
- **uv** installed — Python package manager ([Installation](https://docs.astral.sh/uv/getting-started/installation/))
- **just** installed — command runner ([Installation](https://github.com/casey/just#installation))
- **Podman** & **podman-compose** installed

### One-Time Hardware Setup

If you plan to use real audio hardware (USB microphone), you need the `audio` group:

```bash
# 1. Add yourself to the audio group (once, requires sudo):
sudo usermod -aG audio $USER

# 2. Enable the Podman user socket (once, no sudo required):
systemctl --user enable --now podman.socket

# 3. Log out and back in (or reboot) to activate the group.
```

> **Note:** `just setup` will verify both requirements and tell you exactly what to fix if anything is missing. No other `sudo` commands are needed.

### Setup

```bash
git clone https://github.com/kyellsen/silvasonic.git
cd silvasonic
cp .env.example .env   # adjust settings as needed
just setup              # uv sync, pre-commit hooks, workspace, hardware checks
just build              # build all container images
just start              # start all services
```

---

## Configuration

Silvasonic employs a strictly tiered configuration architecture:

1. **Infrastructure (`.env`)**
   Created from `.env.example`. This handles container-level infrastructure only: database credentials, Podman socket paths, and network configurations. It *never* contains application business logic or tuning parameters.
2. **Application Defaults (`config/defaults.yml`)**
   Version-controlled factory defaults for internal application logic (e.g., BirdNET confidence thresholds, janitor cleanup limits, UI toggles). Seeded into the database by the Controller on first startup.
3. **Local Overrides (`config/defaults.override.yml`)**
   For local development or volatile databases (e.g. after `just nuke`), create this file (it is ignored by Git). The Controller will deep-merge any keys defined here over the factory defaults on startup. *Example: Setting your local `latitude` / `longitude` here temporarily to test BirdNET location filtering.*
4. **Container Overrides (`compose.override.yml`)**
   Only use this (via standard Podman Compose mechanism) if you need to radically alter Tier-1 infrastructure for debugging, such as mounting temporary host directories or exposing internal database ports directly to your host machine.

---

## Project Structure

```
silvasonic/
├── AGENTS.md            # AI agent rules (binding for all AI tools)
├── VISION.md            # Long-term vision & architecture
├── ROADMAP.md           # Milestone roadmap (version targets & status)
├── pyproject.toml       # Workspace root, tooling config (Ruff, ty, Pytest)
├── compose.yml          # Container orchestration (Podman Compose)
├── justfile             # Developer commands (init, build, start, stop, check, test, …)
├── mkdocs.yml           # Documentation site configuration (MkDocs Material)
├── conftest.py          # Pytest root configuration
├── .env.example         # Environment template (copy to .env)
├── docs/                # Single Source of Truth — architecture, ADRs, specs
│   └── index.md         # Documentation entry point
├── packages/            # Shared Python packages (namespace: silvasonic.*)
│   ├── analysis/        # silvasonic-analysis: the loop of the analysis workers
│   ├── core/            # silvasonic-core: service base class, DB, Redis, heartbeat
│   └── test-utils/      # silvasonic-test-utils: shared testcontainer fixtures
├── crates/              # Rust workspace crates
│   ├── silvasonic-dsp/            # Pure-Rust bat spectrogram & ultrasonic trigger kernels (ADR-0045)
│   ├── silvasonic-network-helper/ # Native Rust Wi-Fi host daemon (ADR-0048, ADR-0059 step 1)
│   └── silvasonic-recorder/       # Native ALSA + libsoxr + libFLAC Recorder (ADR-0051)
├── central/             # Central applications — off-station containers (ADR-0058)
│   └── fleet/           # Fleet server & Console image (ADR-0047)
├── services/            # Station services & service READMEs
│   ├── api/             # Station API (/api/v1, read-only slice)
│   ├── database/        # Station database docs (SQLite file, no container)
│   ├── controller/      # Hardware/config & analysis worker manager
│   ├── gateway/         # Caddy reverse proxy, HTTPS termination & routing
│   ├── processor/       # Data ingestion, indexing & retention (Janitor)
│   └── recorder/        # Native Recorder documentation (binary in crates/silvasonic-recorder)
├── scripts/             # Build & lifecycle scripts (Python)
└── tests/               # Cross-cutting tests (integration, system, smoke, e2e)
```

---

## Current Services

**AS-IS:** The architecture is organized into **Tier 1** (Infrastructure, managed by Podman Compose) and **Tier 2** (Application, managed by Controller, **immutable**). Currently implemented:

| Service        | Tier | Role                                                                                     | Status     |
| -------------- | ---- | ---------------------------------------------------------------------------------------- | ---------- |
| **database**   | 1    | SQLite file shared by all DB clients — central state management (ADR-0037)               | ✅ Running  |
| **redis**      | 1    | Status bus — Pub/Sub heartbeats, Key-Value status cache (ephemeral)                      | ✅ Running  |
| **controller** | 1    | Hardware/Container manager — health monitoring, placeholder orchestration                | ✅ Running  |
| **gateway**    | 1    | Caddy reverse proxy — HTTPS termination and internal routing                             | ✅ Running  |
| **processor**  | 1    | Data ingestion, metadata indexing, and retention management (Janitor)                    | ✅ Running  |
| **api**        | 1    | Station API — read-only slice of the `/api/v1` contract (ADR-0032), behind the Gateway's basic auth | 🚧 Partial  |
| **recorder**   | 2    | Audio Capture — Native Rust binary (`crates/silvasonic-recorder`), dual-stream FLAC output (ADR-0042, ADR-0051) | ✅ Running  |
| **network-helper** | Host | Wi-Fi management over NetworkManager D-Bus (ADR-0048, ADR-0059 step 1) — Stage 2 stations run the native Rust binary (`crates/silvasonic-network-helper`, opt-in, off by default); Python version (`services/network-helper`) stays in the repository and release venv for one more release (started by no Stage 2 unit) until the exchange is proved on a station | 🚧 Partial  |

> For the full target architecture (13 services across two tiers) see **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)**. For version milestones see **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)**.

---

## Developer Commands

All commands are run via **[just](https://github.com/casey/just)**. Use `just --list` for a full overview.

Here are the most common daily commands:

| Command                 | Description                                                    |
| ----------------------- | -------------------------------------------------------------- |
| `just setup` (`s`)      | Initialize project (uv sync, pre-commit hooks, workspace)      |
| `just build` (`b`)      | Build all container images                                     |
| `just start`            | Start all services                                             |
| `just stop`             | Stop all services                                              |
| `just logs`             | Show aggregated service logs                                   |
| `just status`           | Show service status                                            |
| `just check` (`c`)      | Static quality gate only (no tests; `--full` adds audit + containerfile lint) |
| `just test`             | Dev tests: Unit + Integration + Rust (honours `TIERS_BASE`)    |
| `just verify` (`v`)     | Static gate + Unit, Rust & Integration tests                   |
| `just ci`               | CI pipeline (obeys `TIERS_BASE`; `--full` runs every stage)    |
| `just push`             | Clean-tree selected `just ci`, `git push`, and `local-ci`      |
| `just pr`               | Push feature branch, open/reuse PR to `main` with auto-merge   |
| `just deploy-dev <svc>` | Fast arm64 single-service deploy to desk test Pi (0 s gap)     |
| `just docs`             | Start MkDocs live server (`localhost:8085`)                    |
| `just nuke`             | Full reset (delete containers, volumes, `.venv`, and images)   |

> **🧪 Testing:** For the full list of specific test commands (e.g., `just test-unit`, `just test-e2e`), see the **[Testing](#testing)** section below.

---

## Testing

**AS-IS:** Silvasonic uses a structured test pyramid with explicit markers. Every test must carry one of:

| Marker        | Scope                              | Command            |
| ------------- | ---------------------------------- | ------------------- |
| `unit`        | Fast, isolated, mocked             | `just test-unit`    |
| `integration` | External services (Testcontainers) | `just test-int`     |
| `system`      | Full Podman lifecycle              | `just test-system`  |
| `system_hw_auto` | Real USB hardware required         | `just test-hw`      |
| `system_hw_manual`| Interactive USB hardware required  | `just test-hw-manual`|
| `smoke`       | Quick health checks on images      | `just test-smoke`   |
| `e2e`         | Browser tests (Playwright)         | `just test-e2e`     |

Service-specific tests live inside `services/<svc>/tests/` and central application tests inside `central/<app>/tests/`. Cross-cutting tests in `tests/`.

---

## Key Documentation

| Document                           | Audience    | Purpose                                                           |
| ---------------------------------- | ----------- | ----------------------------------------------------------------- |
| **[README.md](https://github.com/kyellsen/silvasonic/blob/main/README.md)**         | 👤 Humans    | Project overview, quick start, structure                          |
| **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)**         | 👤 + 🤖       | Vision, services architecture, design philosophy                  |
| **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)**       | 👤 + 🤖       | Milestone roadmap (version targets & status)                      |
| **[AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)**         | 🤖 AI Agents | Binding rules, constraints & conventions for AI coding assistants |
| **[docs/index.md](https://github.com/kyellsen/silvasonic/blob/main/docs/index.md)** | 👤 + 🤖       | Full technical documentation (architecture, 24 ADRs, specs)       |

> **📚 Local Docs:** Run `just docs` to start the MkDocs live server at `http://localhost:8085`.

> **🤖 AI Agents:** Your instructions are in **[AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)**. Read it first before doing any work on this repository.

---

## Contributing & Domain Evaluation

Contributions and domain evaluation are explicitly welcome — whether in bioacoustics, ornithology, bat ecology, field testing, hardware, or software engineering.

- **Issues & Feature Requests:** Please open an issue on [GitHub Issues](https://github.com/kyellsen/silvasonic/issues) for bug reports, questions, or feature requests, or submit a pull request.
- **Direct Exchange:** For deeper domain evaluation or joint field deployments, feel free to get in touch directly at `io@arbosphere.de`.

---

## Contact

- 🌐 Website: [silvasonic.de](https://silvasonic.de/)

---

## Licence

Available under the [Apache 2.0 License](https://github.com/kyellsen/silvasonic/blob/main/LICENCE).
