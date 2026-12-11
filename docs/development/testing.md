# Testing Guide

> **Status:** Normative (Mandatory) · **Scope:** All Python packages and services

---

## 1. Test Markers

Every test function **MUST** have exactly one marker. Tests without a marker will be rejected in code review.

| Marker | Included in `just ci` | Target duration (guideline) |
| --- | --- | --- |
| `unit` | ✅ | < 1s/test |
| `integration` | ✅ | < 30s/test |
| `system` | ✅ | < 60s/test |
| `smoke` | ✅ | < 30s total |
| `e2e` | ✅ | < 60s/test |
| `system_hw_auto` | ❌ Never | < 60s/test |
| `system_hw_manual` | ❌ Never | < 60s/test |

> [!IMPORTANT]
> `system_hw_auto` and `system_hw_manual` tests are **never** included in CI or `just ci`.
> They require real USB microphone hardware. Run via `just test-hw` / `just test-hw-manual`.

---

## 2. Directory Structure

Test location **MUST** match the marker. Service-specific tests live inside the service package.
Only cross-cutting tests (multi-service, stack-level) belong in root `tests/`.

| Location | Markers |
| --- | --- |
| `packages/<pkg>/tests/unit/` | `@pytest.mark.unit` |
| `packages/<pkg>/tests/integration/` | `@pytest.mark.integration` |
| `services/<svc>/tests/unit/` | `@pytest.mark.unit` |
| `services/<svc>/tests/integration/` | `@pytest.mark.integration` |
| `tests/smoke/` | `@pytest.mark.smoke` |
| `tests/integration/` | `@pytest.mark.integration` (multi-service) |
| `tests/system/` | `.system`, `.system_hw_auto`, `.system_hw_manual` |
| `tests/e2e/` | `@pytest.mark.e2e` |

> [!IMPORTANT]
> Mixing markers in a single directory is **FORBIDDEN**.
> **Exception:** `tests/system/` contains `.system`, `.system_hw_auto` and `.system_hw_manual`
> because they share Podman socket, DB, and hardware-config fixtures via a common `conftest.py`.

The gate enforces this table: its stage **Test Tiers** (`scripts/tier_scan.py`, run by
`just check` and `just ci` with the project's Python, since test files use syntax the
system `python3` may not parse) fails unless every test carries exactly one tier marker
and sits in a directory that holds that tier. pytest runs with
`strict_markers`, so a misspelt marker fails collection instead of selecting nothing, and
a test stage that collects no test fails instead of passing empty.

---

## 3. Running Tests

### Individual Suites

```bash
just test-unit       # Unit tests only (no external deps)
just test-int        # Integration tests (Testcontainers)
just test-system     # System lifecycle tests (Podman + built images, no HW)
just test-hw         # Automated hardware tests (requires real USB microphone)
just test-hw-manual  # Interactive hardware tests (requires manual unplug/replug)
just test-hw-all     # All hardware tests (automated + manual)
just test-smoke      # Smoke tests (built images via Testcontainers)
just test-e2e        # End-to-end browser tests (Playwright)
just test            # Quick dev: Unit + Integration
just test-all        # All tests except hardware (Unit+Int+System+Smoke+E2E)
just test-cov-all    # Combined coverage map (Unit+Int+System+Smoke+E2E)
```

### Quality Gates

```bash
just c               # Fast dev check (~25s, run by pre-push on branch pushes):
                     #   Lock + Ruff + Type-ignore + Tiers + Release + ty + Unit Tests
just c --static      # Static checks only (~2–5s, run by the pre-commit hook)
just v               # Manual local verification:
                     #   Fast Check + DB-Integration Tests (Podman / Testcontainers)
just ci              # Full CI pipeline (> 4m):
                     #   Lock → Audit → Lint → Type → Web → Unit → Int
                     #   → Containerfile → Build → Recorder Image → System → Smoke → E2E
just attest          # Run `just ci` on a clean tree and post the `local-ci` commit status
just attest --dry-run  # Same full run, prints the `gh api` call without posting
```

> [!NOTE]
> The versioned Git hooks in `scripts/git-hooks/` (configured via `just install-hooks` / `core.hooksPath`) run `commit-msg` (Conventional Commits), `pre-commit` (`just fix` on staged Python files, `just check --static`, and — only when files under `web/` are staged — Biome lint + `svelte-check` via `scripts/web_check.py`), and `pre-push` (`just check`, ~25 s, Podman-free, on branch pushes; skips tag-only pushes `refs/tags/...`). On GitHub Actions, `Full Pipeline (ci)` runs in three tiers (`docs`, `fast`, or `full`; see *GitHub Actions CI Tiers* below) while `just check` (`just c`), `just verify` (`just v`), and `just ci` keep their full local suites.

### When to Run What

| Situation              | Command            | What it covers                                  |
| ---------------------- | ------------------ | ----------------------------------------------- |
| During development     | `just test`        | Unit + Integration (quick feedback)             |
| Before every push / PR | `just c`           | Lint, types, unit tests (no containers; pre-push) |
| Local DB/Redis check   | `just v`           | Code Quality + Integration Tests (Podman)       |
| Thorough test run      | `just test-all`    | All test suites except hardware                 |
| Verify Full CI         | `just ci`          | Full pipeline incl. build                       |
| Attest PR head locally | `just attest`      | Clean-tree `just ci` + `local-ci` commit status |
| Before release         | `just ci`          | All automated gates (see Release Checklist)     |
| Release test audit     | `just test-cov-all`| Combined coverage map for Changed-Path Audit    |
| With USB mic connected | `just test-hw-all` | Real hardware detection + spawning              |

### Memory and Runtime Cap

Every pytest stage of `just test-*`, `just c`, `just v` and `just ci` runs in
its own systemd user scope (`scripts/memory_cap.py`): `MemoryMax`
`SILVASONIC_TEST_MEMORY_MAX` (default `8G`, swap off) and `RuntimeMaxSec`
`SILVASONIC_TEST_RUNTIME_MAX_S` (default `3600`). The scope is stopped when
the stage returns, so no worker outlives it; a stage over the cap ends with a
message instead of the whole session being ended by systemd-oomd. Recorder
Image Tests (§6) runs its pytest in a container, which lives in Podman's
cgroup and not in the scope: the container gets the same cap (`--memory`,
no swap), a process limit and an init, and the stage removes it by name
however it ends. The cap is
off on CI, whose runner limits the job, and wherever `systemd-run --user
--scope` does not work; there the stage leads a process group of its own,
which is ended the same way, on Ctrl-C and on SIGTERM too.
`tests/integration/test_memory_cap_scope.py` reads the cap from the scope's
cgroup; its two tests that have the kernel kill a scope run only with
`SILVASONIC_TEST_MEMORY_CAP_KILL=1`, since every OOM kill raises a desktop
notification. Run them after a change to `scripts/memory_cap.py`. Run pytest
by hand the same way:

```bash
systemd-run --user --scope --quiet --collect -p MemoryMax=8G -p MemorySwapMax=0 -- timeout -k 30 <seconds> uv run pytest …
```

---

## 4. Writing Tests

### Unit Tests

- Use `unittest.mock` or `pytest-mock` for all external dependencies (DB, Redis, Podman, filesystem).
- No network calls, no containers, no filesystem side-effects.
- Each test should run in < 1 second.

### Architecture Rules

Unit tests in `tests/unit/test_gate_*.py` hold module boundaries that no
single service's tests see, so `just c` fails when one is crossed. Each lists
today's deviations by name with the reason; a new deviation is an edit to
that list, visible in review.

| Test | Rule |
|---|---|
| `test_gate_orm_ddl.py` | The SQLAlchemy models of the station and the fleet database describe the tables their migrations build: columns in order, storage type, `NOT NULL`, primary, foreign and unique keys. It builds both databases in memory with the standard library's `sqlite3`, the one database a unit test may open. |
| `test_gate_table_writers.py` | Each table is written only by the modules listed for it (`TABLE_WRITERS`), found statically in the production code: ORM statements, new rows, attribute writes on rows loaded in the same function, raw SQL. The number of raw SQL data statements may only fall. |
| `test_gate_imports.py` | No service imports another, `core` no service, `core.schemas` not `core.database`; the Recorder reaches neither the database nor the Station API's schemas and the Fleet Agent not `core.database` through any chain of load-time imports; the fleet server imports no station model, settings schema or `core.redis`. Read with `ast`, nothing is imported. |

### Integration Tests

- Use the `station_db` fixture (a SQLite file per test process) for the database and `testcontainers` for Redis.
- Do **NOT** rely on the Compose stack — integration tests must be self-contained.
- Use `polyfactory` for generating Pydantic model instances as test data.
- **FFmpeg: the host's runs the tests, the image's proves the behaviour.** Integration tests that run FFmpeg use the host's, whose version every test run prints in its header. They must pass with FFmpeg 6.1 (the CI runner, Ubuntu 24.04), 7.1 (the Recorder and Processor images, which is the FFmpeg that records and encodes on a station) and 9.0 (the workstation); a case an older FFmpeg cannot run is skipped with the limit it hit in its reason, never left out silently. A host run shows that the code drives FFmpeg correctly; a statement about how FFmpeg behaves (what it loses, writes or reports under a condition) is proven only with the image's FFmpeg: in the Recorder's image, or in a system test that starts it. The product never uses the host's FFmpeg.

### System Tests (`@pytest.mark.system`)

- Test the full Controller lifecycle pipeline with **real Podman** but **mocked hardware**.
- Each test gets its own **isolated Podman network** (`silvasonic-test-{run_id}`) via the `system_network` fixture.
- Use the `system_db` fixture for the database (a directory mounted into the containers) and `testcontainers` or `podman_run()` for Redis.
- Mock `/proc/asound/cards` and sysfs to simulate device detection without hardware.
- Skip gracefully when Podman socket is absent or images aren't built.
- Tests cover: seeding, device scanning, profile matching, reconciliation, container start/stop, crash recovery.
- **Fully isolated from production** — no shared network with `just start`.

### Hardware System Tests (`@pytest.mark.system_hw_auto` / `.system_hw_manual`)

- Test device detection pipeline with **real USB microphone hardware**.
- Each test session gets its own **isolated Podman network** (`silvasonic-hw-test-{id}`) via the `hw_redis` fixture.
- Require a USB-Audio device connected (e.g., UltraMic 384K).
- Skip automatically when no USB-Audio device is detected.
- **Fully isolated via container network — but hardware-locked**. **Cannot** run while `just start` is active (ALSA device requires exclusive access).
- **Never** included in CI pipelines — run manually via `just test-hw` or `just test-hw-manual`.

### Smoke Tests

- Use `testcontainers` to start **built** container images in isolation (no `just start` needed).
- Require images to be built first (`just build` or pipeline Stage 9).
- Only test service health endpoints and basic connectivity (heartbeats in Redis).
- Must be idempotent — running them multiple times produces the same result.
- Do **NOT** test deep lifecycle behavior — that belongs in `system` tests.

### E2E Tests

- Use Playwright for browser automation.
- Test user-facing flows through the Web-Interface.
- Screenshots on failure for debugging.
- Planned for v0.9.0+ when the Web-Interface has sufficient coverage.

---

## 5. "Vertrauensanker" End-to-End Tests

To guarantee that the entire cross-container data pipeline remains unbroken from ingestion to deep-learning inference, the CI suite includes explicit "Vertrauensanker" (trust anchor) System Tests. These tests bypass unit-level mocking to confirm that real audio translates to real SQL insertions:

1. **`test_birdnet_full_pipeline.py` (Marker: `.system`)**:
   Runs automatically in the CI pipeline. It boots the `database` and `redis` containers, then starts the `recorder`, `processor`, and `birdnet` containers sequentially. It feeds a fixed fixture WAV into the recorder using a mock FFmpeg loop (`SILVASONIC_RECORDER_MOCK_SOURCE`), enforcing deterministic ingestion without hardware. It verifies the complete data flow: chunk creation, database indexation, BirdNET ML inference, label thresholding, and clip generation.

2. **`test_hw_birdnet_full_pipeline.py` (Marker: `.system_hw_manual`)**:
   An optional physical analog. Instead of mocking the file stream, it uses `ffplay` to output sound out of the workstation's physical speakers, capturing the waveform back through a connected USB microphone. This validates the host ALSA stack, hardware constraints, and the real-world acoustic transfer paths.

3. **`test_bats_full_pipeline.py` and `test_bats_real_inference.py` (Marker: `.system`)**:
   Run automatically in the CI pipeline. The first writes three Raw recordings into recorder workspaces (a common pipistrelle and white noise at 384 kHz, a bird microphone's recording at 48 kHz), lets the `processor` container index them and the `bats` container analyse them: one detection with its clip, the trigger's result for the noise, `skipped` for 48 kHz. The second runs the model inside the built `bats` image on the worker's golden fixtures and compares its logits with those of the authors' PyTorch checkpoint, so the 83 MB model file, which is not in the repository, is checked wherever the images are built.

---

## 6. Test Quality & Anti-Patterns

> **Status:** Normative (Mandatory)
> This section defines the qualitative boundaries for tests. It is especially critical for AI-generated code.

### 5.1 Anti-Patterns (What Tests Must NOT Do)

The following patterns are **FORBIDDEN** and will lead to test rejection:
- **Existence/Import Tests:** Tests that only verify imports or whether a function exists without asserting observable behavior.
- **Trivial Equality:** Tests that only assert constants or default values (unless the value itself is an explicit domain contract).
- **Call-Chain Mirroring:** Tests that identically replicate internal ORM/framework logic or helper structures instead of testing visible behavior.
  _Bad:_ `assert mock_session.execute.call_args == select(Model).where(...)` —
  mirrors the ORM query instead of testing the returned domain result.
- **Mock-Heavy Verification:** Tests whose primary logic consists of setting up mocks rather than verifying domain logic. If mocking is substantially larger than the assertion, the test design is flawed.
- **Fragile Async Control:** Async or loop tests that rely on brittle `call_count` checks, artificial `CancelledError` injections, or timing tricks when more robust alternatives exist.

### 5.2 Delete vs. Refactor Rule

Particularly for AI-generated tests, distinguish carefully between fixing and deleting:
- **DELETE** if a test provides no clear business or architectural value.
- **DELETE** if a test artificially inflates line coverage but would not catch a real regression.
- **REFACTOR** if a test covers a valuable domain contract but is written in a brittle way.

### 5.3 Layer-Specific Quality Rules

- **Unit Tests (`@pytest.mark.unit`):**
  - Must test the behavior of small units, not the implementation details.
  - Zero I/O, zero database access, zero framework internals.
  - Minimize mocking: use fakes or data structures where possible.
- **Integration Tests (`@pytest.mark.integration`):**
  - Must use a real station database file (`station_db`) and real Redis testcontainers. Mocking the database in integration tests is **FORBIDDEN**.
  - Must verify actual contracts between components and external dependencies.
- **System Tests (`@pytest.mark.system`):**
  - Must focus on full lifecycle effects and state transitions.
  - Must assert end results, not internal call sequences.

### 5.4 Guidelines for AI Agents

- **Check Before Adding:** Before an agent adds a new test, it must verify whether an existing higher-level test already covers the same failure space.
- **Prioritize Simplicity:** AI-generated tests must favor simplicity and readability over exhaustive completeness.
- **Avoid Coverage-Driven Bloat:** Do not generate tests solely to increase test coverage.
- **Document Intent:** New tests must clearly state (via naming or docstrings) the specific behavior or regression they are safeguarding.

---

## 6. `ci` Pipeline Stages

The `just ci` command runs these stages in order:

| Stage Name         | Critical | Description                                      |
| ------------------ | -------- | ------------------------------------------------ |
| Lock-File Check    | No       | `uv lock --check`                                |
| Dep Audit          | No       | `pip-audit` (skipped by default in dev)           |
| Containerfile Lint | No       | Hadolint, ansible-lint, Compose files, Caddyfiles |
| Ruff Lint          | Yes      | Linting + formatting                              |
| Type-ignore Syntax | Yes      | No `# type: ignore`; ty's is `# ty: ignore[rule]` |
| Test Tiers         | Yes      | One tier marker per test, in its directory (§2)   |
| Release Consistency | Yes     | Version, ROADMAP, README, milestone statuses      |
| ty                 | Yes      | Static type checking (`[tool.ty]`)                |
| Web Gate           | Yes      | `pnpm run gate` in `web/` (Station app)           |
| Unit Tests         | Yes      | `@pytest.mark.unit` (parallel)                    |
| Integration Tests  | Yes      | `@pytest.mark.integration` (testcontainers)       |
| Clear              | Always   | Clean workspace                                   |
| Build Images       | Always   | `just build`                                      |
| Recorder Image Tests | Yes    | Recorder integration tests in its image           |
| System Tests       | Yes      | `@pytest.mark.system` (real Podman, needs images) |
| Smoke Tests        | Yes      | `@pytest.mark.smoke` (testcontainers)             |
| E2E Tests          | Yes      | `@pytest.mark.e2e` (Playwright)                   |

The Containerfile Lint also runs `ansible-lint --offline` on the deploy
playbook (`deploy/prototype/station.yml`), `podman-compose config` on
`compose.yml` and `deploy/fleet/compose.yml` (with its profile `proxy`), and
`caddy validate` on `services/gateway/Caddyfile` and `deploy/fleet/Caddyfile`,
in the local `caddy:2-alpine` image without a pull or a network; a stand-in
bcrypt hash fills the logins. It shows **WARN** with the tool's name when
hadolint, ansible-lint, `podman-compose`, Podman or the Caddy image is missing here, counted
as a non-critical warning, never PASS; ansible-lint is also looked for in
Homebrew's `bin`, which not every PATH names. The Web Gate fails without
`pnpm` or `node`, when its install or gate fails, and when the install changes
`web/`'s manifests (`package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`);
only those are compared, since another session may edit the rest of a shared
checkout meanwhile.
`SILVASONIC_WEB_GATE=skip` skips it on purpose, which the summary shows as
WARN. On GitHub the job `ci` sets it, since the job `web` runs the same gate
from a fresh checkout and checks that no tracked file changed; the summary
there says "runs in the web job".
`just c` and `just v` have no Web Gate.

**Build Images** labels every image it builds with a build ID of this run
(`SILVASONIC_BUILD_ID`, label `org.silvasonic.build`) and removes the
unnamed images earlier runs left behind (only those with the label). It
also builds the Fleet-Agent, with or without a fleet URL, and the fleet
server, which no station runs (`localhost/silvasonic_fleet`), so that the
fleet's system tests run on this build. What the System and Smoke Tests then
check:

- **Fail** before their first test: an image this build made is missing or
  carries another build's ID.
- **Skip**, with the image's name and its build in the reason: an image a
  test starts that this build did not make, such as db-viewer when it is
  off, or an image an override such as `SILVASONIC_RECORDER_IMAGE` names.
- **Unchecked**: images pulled from a registry (Redis, MinIO, the SFTP
  server), which carry no build ID.

Run on their own (`just test-system`, `just test-smoke`), the stages check
no ID: they warn and give the images' age.

**External images** (every `FROM` and `COPY --from=` base in the
`Containerfile`s, plus Redis, MinIO, the SFTP server, and the pinned
Playwright browser image) are pulled by `scripts/pull_images.py` (standard
library only). It discovers every reference from its single source rather than
repeating tags, skips images already in the local store, and pulls missing
ones concurrently with up to three attempts each. Each attempt has a time
limit (default 600 s; killed and retried on timeout) and prints a progress
line every 30 s while it runs. Both pull steps of `.github/workflows/ci.yml`
call it (`--no-browser` before `just setup`, and the Playwright image
afterwards).

**Recorder Image Tests** proves the Recorder's FFmpeg statements with the
FFmpeg a station records with (§4). It builds the `test` target of
`services/recorder/Containerfile`, which shares its base (system, FFmpeg,
sources) with the `runtime` stage Build Images just made, from the build
cache, and installs the Recorder with the lockfile's `test` group, the root
`conftest.py` and the audio fixtures. It fails when the test image's
`ffmpeg -version` differs from the runtime image's. Then it runs the
Recorder's integration tests in it with `--network none` and four workers;
`test_recorder_lifecycle.py` needs Redis and stays in the host's Integration
Tests. A test that skips there fails the stage: a case the host's older
FFmpeg may skip is exactly what the image must run. `runtime` is the
Containerfile's last stage, which compose, the deploy playbook and the arm64
workflow build without naming a target (Buildah skips the unused `test`
stage by default, Podman 4.9 on the runners included), so no station image
holds the test group.

**E2E Tests** (`tests/e2e/`) starts Redis, the API and the gateway on an
isolated stack network and runs the Playwright browser container against it.
After each container starts, `tests/e2e/conftest.py` reads its live IP on that
network and writes two fixed host entries (`extra_hosts`): `api` in the
gateway container and `test-gateway` in the browser container, keeping the
Caddyfile and base URL unchanged. This avoids per-request lookups against the
test network's container DNS, which timed out under the load of four browser
workers. When Playwright exits non-zero, its 480 s wait raises, or a host-side
HTTP check fails before the browser starts, the failure text carries the stack
diagnostics: API and gateway log tails, `podman network inspect`, each stack
container's live address, and from the gateway container both the container's
`/etc/hosts` entry (`getent hosts api`) and one direct query against the
network's name service using whichever DNS tool the image carries (or a note
when none is present).

### GitHub Actions CI Tiers (AS-IS)

In `.github/workflows/ci.yml`, the required job `Full Pipeline (ci)` keeps its
name for branch ruleset compatibility and runs in one of three tiers chosen by
`scripts/ci_tier.py` before any heavy runner setup runs. The required job
`Station app (web gate)` is unchanged (it runs on every non-docs-only run).

- **`docs`** — docs-only pull request: `just check --static` and strict MkDocs
  build (`mkdocs build --strict`).
- **`fast`** — static stages and unit suite (`just check`): no Podman setup, no
  container image pulls, no Playwright browser image, and no container builds.
- **`full`** — full pipeline (`just ci`), with every stage in the same order as
  locally.

| Event | Tier |
| --- | --- |
| `schedule` (nightly at 02:30 UTC on `main`), `workflow_dispatch`, push of a tag `v*` | `full`, always |
| `pull_request`, docs-only | `docs` |
| `pull_request`, head commit carries a newest `local-ci` commit status of `success` | `fast` |
| `pull_request`, otherwise | `full` |
| `push` to `main` | `fast` (the nightly `schedule` run is the full one) |

#### Local Attestation (`just attest`)

A maintainer can run and attest the full pipeline for the current commit with
`just attest` (`scripts/attest.py`). It always executes the pipeline itself and
ignores any earlier run:

1. Refuses any working tree with uncommitted or untracked-unignored changes.
2. Records `HEAD` and resolves `owner/repo` from the `origin` remote.
3. Runs the full pipeline (`scripts/ci.py`, identically to `just ci`).
4. Only when the pipeline exits `0`, `HEAD` is still the same commit, and the
   working tree is still clean, posts the commit status `local-ci` = `success`
   for that SHA via `gh api` (`repos/{owner}/{repo}/statuses/{sha}`) with
   description `full pipeline green locally in <mm:ss>` (free of host name,
   user name, or local paths). On failure, nothing is posted and the pipeline's
   exit code is preserved.

`just attest --dry-run` runs the full pipeline with the same guards and prints
the `gh api` command without posting.

**Order of steps to get the `fast` tier:** GitHub accepts a commit status only
for a commit that is already on the remote, and `scripts/ci_tier.py` reads
statuses once when the workflow run starts (posting a status does not trigger a
run):

- **Before opening a PR:** push the branch (`git push -u origin <branch>`), run
  `just attest`, then open the PR (`just pr`). Running `just attest` before
  pushing runs the whole pipeline locally and then fails when `gh api` posts to
  an unknown commit; running `just pr` first starts an unattested `full` run.
- **On an already open PR:** push the commit, run `just attest`, and if an
  unattested `Full Pipeline (ci)` run is already in progress on GitHub, cancel
  it first and then re-run the workflow.

#### Trust Model & Neutral Proof

- **Why the attestation is trustworthy for fork PRs:** GitHub commit statuses
  can only be created by an account with write access to this repository, so a
  pull request cannot forge `local-ci` (no attestation file in the tree, label,
  or PR title/body is consulted). The workflow reads statuses for
  `github.event.pull_request.head.sha` with the job's own token
  (`statuses: read`, nothing wider). The newest `local-ci` status by timestamp
  decides, so a later `failure` or `error` withdraws an earlier `success`; any
  malformed payload or error while reading statuses falls back to `full`. As in
  every `pull_request` run, `.github/workflows/ci.yml`, `scripts/ci_tier.py`,
  and the tests themselves are checked out from the pull request's merge
  commit, so code review must still inspect edits to `.github/` and `scripts/`.
- **Neutral test bench on GitHub:** Local attestation covers the PR's head
  commit (while the `fast` tier tests the merge commit), so an integration,
  system, or E2E clash with a newer `main` is caught by the nightly run. Local
  attestation only speeds up pull requests from maintainers: the nightly
  `schedule` run on `main` (02:30 UTC) and every release tag (`v*`) always
  execute the `full` tier on GitHub's runners and are never cancelled by pushes.

---

## 7. Test Infrastructure

| Tool | Purpose |
| --- | --- |
| `pytest` | Test runner |
| `pytest-xdist` | Parallel test execution (`-n` workers) — see §10 |
| `testcontainers` | Disposable Redis and MinIO for integration tests    |
| `polyfactory` | Pydantic model factories for test data generation |
| `playwright` | Browser automation for E2E tests |
| `pytest-timeout` | Global timeout per test (default: 120s) |
| `pytest-asyncio` | Async test support (auto mode) |

A slow or hanging disk is `write_stall` in `silvasonic.test_utils.write_stall`: it holds
one rootless container's `fsync` through its cgroup's `io.max`, without root, and needs
the `io` controller delegated to the user session; without it the test fails with the
missing step. Its docstring states what it holds and what it does not.

---

## 8. Naming Conventions

| Element | Convention | Example |
| --- | --- | --- |
| Test file | `test_<module>.py` | `test_controller.py` |
| Test class | `Test<Feature>` | `TestDeviceEvaluation` |
| Test function | `test_<behavior>` | `test_missing_profile_stays_pending` |

Test names should describe the **expected behavior**, not the implementation detail.

---

## 9. Parallel Execution & Isolation

**Every test level is fully isolated.** Almost all combinations can run in parallel — with each other and with `just start` (production stack).
**Exception**: `system_hw_auto` and `system_hw_manual` **cannot** run in parallel with `just start` due to the exclusive kernel-level lock on the ALSA audio device.

### Isolation by Level

| Level | Container Infra | Network | ALSA Device |
| --- | --- | --- | --- |
| `unit` | None | None | Mocked |
| `integration` | `testcontainers` | Random (auto) | Mocked |
| `smoke` | `testcontainers` | `smoke_network` (random) | Mocked |
| `system` | Podman CLI | `silvasonic-test-{run_id}` (per test) | Mocked |
| `system_hw_auto` | Podman CLI | `silvasonic-hw-test-{session_id}` (per session) | **Locked (Exclusive)** |
| `system_hw_manual` | Podman CLI | `silvasonic-hw-test-{session_id}` (per session) | **Locked (Exclusive)** |
| `just start` | Compose | `silvasonic-net` (fixed) | **Locked (Exclusive)** |

### Key Fixtures & Mechanisms

- `system_network` fixture — creates per-test Podman network, prevents DNS alias collisions between parallel system tests.
- `hw_redis` fixture — creates per-session Podman network for hardware tests.
- `TEST_RUN_ID` (UUID per session) / `run_id` (UUID per test) — prevent container name collisions.
- Owner label `io.silvasonic.owner=controller-test-<ID>` prevents `just stop` from removing test containers.
- `podman_run(network=...)` and `make_test_spec(..., network=...)` require the network parameter (compile-time guarantee).
- The Controller's integration tests get their workspace under `tmp_path` from an autouse fixture (`services/controller/tests/integration/conftest.py`), and its `mount_dir_guard` fails a test that would make a mount directory outside the pytest temporary directory.

### Environment from `.env`

`pytest-dotenv` (0.5.2) loads `.env` (the ini option `env_files`) before the conftest files and fills only the variables the shell leaves unset: a value set in the shell wins, even an empty one. `--envfile FILE` loads `FILE` at session start and overrides the shell. `.env` is looked for from the working directory upward, so a git worktree inside the checkout (`.claude/worktrees/`) reads the main checkout's `.env`, and one outside it reads none. A test that depends on a path sets it itself with `monkeypatch.setenv` instead of taking the machine's `.env`.

---

## 10. Parallel Workers & DB Cleanup

Worker counts and their environment variable overrides are defined in [`scripts/test.py`](https://github.com/kyellsen/silvasonic/blob/main/scripts/test.py) — the **single source of truth**. Do **not** duplicate the defaults here.

Override example: `SILVASONIC_INTEGRATION_WORKERS=8 just test-int`

> [!WARNING]
> **System test hard ceiling:** The rootless Podman socket is a shared bottleneck.
> Too many workers cause `testcontainers` to hit 60s read timeouts on the Podman API.
> See `scripts/test.py` for current limits.

### Integration Test DB Cleanup

With `pytest-xdist`, each worker gets its own session-scoped `station_db` file. An **autouse** `_clean_db_tables` fixture calls a centralized `clean_database` helper from `silvasonic-test-utils`.

This helper dynamically queries the database for all application tables and truncates them using `RESTART IDENTITY CASCADE`. This automatically respects foreign key relationships and entirely removes the need to manually maintain cleanup lists when adding new tables to the schema.

### Open Database Connections

An aiosqlite connection belongs to the event loop that opened it. An integration test closes every engine it builds before its loop closes: `await engine.dispose()` (the synchronous `engine.sync_engine.dispose()` leaves the connections open), and `await dispose_default_engine()` for the engine behind `get_session` it pointed at a database of its own. A connection left open is collected later, during another test, and its worker thread then fails against a closed loop. The plugin `silvasonic.test_utils.connection_leaks`, loaded by the root `conftest.py`, collects the young generations after every integration test and fails the teardown of the test that left one open, naming its file and line. A connection that outlives that collection is found by one full collection after a worker's last test: the error then lands on that last test, but it names the test that created the connection.

---

## See Also

- [`scripts/test.py`](https://github.com/kyellsen/silvasonic/blob/main/scripts/test.py) — Single source of truth for test commands and worker counts
- [AGENTS.md §6](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) — Testing core rules (markers, directory structure)
- [AGENTS.md §5](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) — Approved test libraries
- [Release Checklist](release_checklist.md) — Quality gates per release type
