# AGENTS.md

> **CRITICAL BUG WORKAROUND (VS Code Shell Integration):**
> You suffer from a known VS Code shell integration bug where reading stdout directly from the terminal hangs indefinitely.
>
> **RULE:** Whenever you run a terminal command, you **MUST** pipe the output to a unique named file in `/tmp` (including a datetime stamp) and then read that file to get the results.
>
> **Example:** `ls -la > /tmp/out_20241025_120000.txt` (then read `/tmp/out_20241025_120000.txt`)

> **AUTHORITY:** This document is the **single source of truth** for all AI agents working on this repository. `CLAUDE.md`, `.gemini/`, `.cursorrules` etc. are supplementary redirects that point here — never the reverse.

👤 **Human?** Read **[README.md](https://github.com/kyellsen/silvasonic/blob/main/README.md)** for overview, **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)** for vision/architecture, and **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)** for the milestone roadmap.

## 1. Core Directive: Data Capture Integrity
Silvasonic is a robust, autonomous bioacoustic monitoring device (Raspberry Pi 5 with an SD card or an NVMe SSD, ADR-0049).
*   **Primary Directive:** Silvasonic is a recording station, not just an analytics cluster. **Data Capture Integrity** is paramount.
*   **CRITICAL RULE:** Any operation that risks the continuity of Sound Recording is **FORBIDDEN**.
*   **Resource Limits & QoS:** You **MUST** specify memory, CPU limits, and `oom_score_adj` for every Tier 2 container. The Recorder is the most protected service, while analysis workers are expendable. See **[ADR-0020](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0020-resource-limits-qos.md)**.
*   **Container Runtime:** Stations run native systemd units with no containers, no Podman, and no Redis ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md), [ADR-0058](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0058-central-applications.md)); `compose.yml` stays only as a station development tool until the container lane removes it. Central applications (`central/`) run as rootless Podman containers (no `USER` directive inside; Quadlet in `deploy/<app>/`). See **[ADR-0004](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0004-use-podman.md)**, **[ADR-0007](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0007-rootless-os-compliance.md)**, **[ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)** and **[ADR-0058](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0058-central-applications.md)**.
*   **Services Architecture:** **Station services** (`services/`) run on a Raspberry Pi as native systemd units in **Tier 1 (Infrastructure)** and **Tier 2 (Application)** — the Recorder is a native Rust binary with **NO database access** ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md), [ADR-0051](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0051-rust-recorder-and-flac-first-storage.md)). **Central applications** (`central/`) run off-station in containers with their own database and share only interfaces and named building blocks from `packages/` ([ADR-0058](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0058-central-applications.md)). See **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)**.

## 2. Language & Domain Policy
*   **Repository Content:** **ENGLISH ONLY** (Code, Docs, Commits, Configs).
*   **Chat Output:** **GERMAN ONLY** (Interaction with User).
*   **Localization (i18n):** Backend delivers `JSONB` dictionaries (e.g. `{"en": "Blackbird", "de": "Amsel"}`). Frontend resolves at runtime. Hardcoding UI strings is **FORBIDDEN**.
*   **Domain Language:** Strict adherence to **[Glossary](https://github.com/kyellsen/silvasonic/blob/main/docs/glossary.md)**.

## 3. Naming Conventions
Full details: **[ADR-0010](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0010-naming-conventions.md)**.
*   **PyPI Package:** `silvasonic-<service>` · **Python Import:** `silvasonic.<service>`
*   **Compose Service:** `<service>` · **Container Name:** `silvasonic-<service>`

## 4. Documentation & Filesystem

| Document                   | Role                              | Location          |
| -------------------------- | --------------------------------- | ----------------- |
| `README.md`                | AS-IS state + quickstart          | Root              |
| `VISION.md`                | TO-BE vision + architecture       | Root              |
| `ROADMAP.md`               | Milestone roadmap                 | Root              |
| `AGENTS.md`                | Agent rules (this file, SoT)      | Root              |
| `services/<svc>/README.md` | Implemented/partial service (SoT) | `services/<svc>/` |
| `central/<app>/README.md`  | Central application (SoT)         | `central/<app>/`  |
| `docs/services/<svc>.md`   | Planned service spec              | `docs/services/`  |
| `docs/adr/`                | Architecture Decision Records     | `docs/adr/`       |
| `docs/arch/`               | Architecture Patterns & Specs     | `docs/arch/`      |
| `docs/index.md`            | Entry point for all docs          | `docs/`           |

**Rules:**
- Every doc must label sections **AS-IS** or **TO-BE**. Service docs need a `Status:` line (`implemented` | `partial` | `planned`).
- No content duplication — link instead of copying.
- When a service moves to implementation: create `services/<svc>/README.md`, convert `docs/services/<svc>.md` to link-stub.
- Bind Mounts with `:z`. The station database is one SQLite file in the `database/` workspace directory, mounted read-write into every service with DB access (ADR-0037).
- Temporary artifacts → `.tmp/` (git-ignored).
- ⚠️ New root files/dirs → register in `.keep` or `just clear` deletes them.

## 5. Libraries

| Domain   | Use                                                                       |
| -------- | ------------------------------------------------------------------------- |
| Config   | `pydantic` V2, `pyYAML` (`safe_load` only)                                |
| Logging  | `structlog` (JSON) / `rich` (dev)                                         |
| DB       | `sqlalchemy` 2.0+ async, `aiosqlite` (SQLite, ADR-0037)                   |
| Redis    | `redis-py` async (ADR-0019)                                               |
| System   | `psutil` (process + host resource monitoring, ADR-0019)                   |
| Web      | `fastapi` (Station API, ADR-0032) |
| Frontend | SvelteKit (Svelte 5, TypeScript, static build), `tailwindcss` (v4), `shadcn-svelte` on `bits-ui`, Biome, Paraglide, `echarts`, `wavesurfer.js` (v7) (ADR-0036) |
| Notify   | `apprise`, in the fleet server (`central/fleet`) only: every channel is one URL (ADR-0047) |
| Agents   | `mcp` (the official MCP Python SDK): the MCP endpoint of the Station API and the fleet server, a projection of their contracts, never its own queries (ADR-0055) |
| Data     | `numpy`, `polars` (**no** `pandas`)                                       |
| Audio    | `ffmpeg` (capture & resample — ADR-0024), `soundfile` (analysis services only)    |
| Test     | `pytest`, `pytest-xdist`, `playwright`, `testcontainers`, `polyfactory`    |
| Tools    | `uv`, `hatchling`, `ruff`, `ty`, `pre-commit`                             |

## 6. Testing Rules
1. **Explicit Markers:** Every test MUST have `@pytest.mark.unit`, `.integration`, `.system`, `.system_hw_auto`, `.system_hw_manual`, `.e2e`, or `.smoke`.
2. **Directory Structure:** Tests in `tests/unit/`, `tests/integration/`, etc. matching their marker.
3. **Location:** Service-specific tests inside the service package. Only cross-cutting tests in root `tests/`.
4. **Hardware Tests:** `@pytest.mark.system_hw_auto` / `.system_hw_manual` tests require real USB microphone hardware and are **never** run in CI or `just ci`. Run manually via `just test-hw` or `just test-hw-manual`.

Full testing guide (anti-patterns, CI stages, writing rules, isolation): **[Testing Guide](https://github.com/kyellsen/silvasonic/blob/main/docs/development/testing.md)**.

## 7. Environment Variable Naming
*   **Prefix Rule:** Every project variable **MUST** use `SILVASONIC_` prefix (e.g. `SILVASONIC_DB_PORT`).
*   **Exceptions:** Third-party standards keep their names, e.g. `DOCKER_HOST`.

## 8. Data Contracts (Spec-Driven Development)
*   **Single Source of Truth:** All shared data structures, event payloads, and configurations **MUST** use the central Pydantic schemas located in `packages/core/src/silvasonic/core/schemas/`.
*   **No Duplication:** **Never** hardcode or duplicate these payloads inside individual Tier 2 services. Before writing code that exchanges data between services, check the core schemas first.

## 9. Work Packages (`workpack`)
A package built by a headless model runs through `workpack run <id>`; who builds and who reviews under each profile is `workpack`'s own default, printed by `workpack profiles`; [`workpack.toml`](https://github.com/kyellsen/silvasonic/blob/main/workpack.toml) holds only this project's paths and gate. The session that writes the brief picks the profile by what a defect in the package would cost and whether the gate or the first use would show it:

| Profile | The package |
| ------- | ------------------- |
| `--profile deep` | is one of the few where a defect is costly and would not show: it changes how the capture path records or keeps audio (the Recorder); it designs a contract or breaks one (`contracts/`, the core schemas); it deletes or rewrites stored data (a migration that does); it decides who gets in (sign-in, tokens) |
| none (the default) | is a feature or a fix, also where it adds a field to a contract, adds a migration or changes the installer, a systemd unit or `deploy/` |
| `--profile light` | changes wording, documentation, layout or tests only, and nothing that runs |
| `--profile plan` | is a design document — an ADR, an amendment, a plan of packages — written by Claude Fable and reviewed by Gemini Neon, the reverse of a code package; nothing that runs changes |

*   **In doubt, the default.** That a package touches a contract, a migration or privileged code does not make it `deep`. A continued run (`--resume`) keeps the profile it started with.
*   **Why:** `deep` costs three to four times the default review and a third round, and under the first wording of this table 49 of the first 96 packages ran as `deep` (2026-12-10 to 2026-12-13). A missed defect on the capture path still costs far more than that; one in an added column does not.

---

## See Also

- **[README.md](https://github.com/kyellsen/silvasonic/blob/main/README.md)** — Project overview, quick start
- **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)** — Vision, architecture, design principles
- **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)** — Milestone roadmap
- **[docs/index.md](https://github.com/kyellsen/silvasonic/blob/main/docs/index.md)** — Full technical documentation
